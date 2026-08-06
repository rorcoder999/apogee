"""
APOGEE HTTP + WebSocket server.

The division of labour is the whole design: this process owns the catalogue,
the clock and the hardware. It hands the browser a TLE bundle once and lets
the browser propagate. Nothing here streams per-satellite positions, because
doing so would cost ~130 KB/s per viewer and cap the frame rate at whatever
the board can manage.

Time discipline
---------------
The browser's clock is not trustworthy -- a 3 second error puts a LEO
satellite about 22 km off. `/api/time` and the WebSocket `time_sync` exchange
implement an NTP-style round trip so the client can measure and subtract its
own offset. The measured value is surfaced in the UI rather than hidden.
"""

from __future__ import annotations

import asyncio
import csv
import gzip
import io
import json
import logging
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    Response,
)
from fastapi.staticfiles import StaticFiles

import config
from astro import doppler
from astro.passes import Observer, current_look, orbit_geometry
from astro.propagate import (
    gmst_from_jd,
    itrf_to_geodetic,
    julian_day,
    teme_to_itrf,
    to_datetime,
)
from catalog import refresh as refresh_mod
from catalog import store
from catalog.satcat import classify_orbit
from jobs import PassService, passes_for_object

log = logging.getLogger("apogee.server")

SERVER_BOOT_MONOTONIC = time.monotonic()


# --- shared state ----------------------------------------------------------


class Hub:
    """Fan-out to connected WebSocket clients. Dead sockets are dropped."""

    def __init__(self) -> None:
        self._clients: set[WebSocket] = set()
        self._lock = asyncio.Lock()
        self.loop: asyncio.AbstractEventLoop | None = None

    async def add(self, ws: WebSocket) -> None:
        async with self._lock:
            self._clients.add(ws)

    async def remove(self, ws: WebSocket) -> None:
        async with self._lock:
            self._clients.discard(ws)

    async def broadcast(self, message: dict[str, Any]) -> None:
        async with self._lock:
            targets = list(self._clients)
        payload = json.dumps(message)
        for ws in targets:
            try:
                await ws.send_text(payload)
            except Exception:  # noqa: BLE001 - client vanished mid-send
                await self.remove(ws)

    def broadcast_threadsafe(self, message: dict[str, Any]) -> None:
        """Broadcast from a worker thread (refresh / pass jobs live there)."""
        if self.loop is None:
            return
        try:
            asyncio.run_coroutine_threadsafe(self.broadcast(message), self.loop)
        except RuntimeError:
            pass


hub = Hub()
pass_service = PassService(
    on_progress=lambda status: hub.broadcast_threadsafe(
        {"type": "passes_progress", "status": status}))
refresh_scheduler = refresh_mod.RefreshScheduler(
    on_complete=lambda result: _on_refresh_complete(result))

# The gzipped catalogue bundle is expensive to build and identical for every
# client, so it is built once per catalogue version and held in memory.
_bundle_cache: dict[str, Any] = {"etag": None, "body": None, "built_at": None,
                                 "count": 0, "raw_bytes": 0}

# LED matrix driver, attached at startup if hardware support is enabled.
matrix_driver: Any = None


def _on_refresh_complete(result: dict[str, Any]) -> None:
    _invalidate_bundle()
    hub.broadcast_threadsafe({"type": "catalog_refreshed", "result": {
        "ok": result.get("ok"), "errors": result.get("errors"),
        "upsert": result.get("upsert"),
    }})
    # New elements invalidate cached passes for anything that moved.
    pass_service.ensure_fresh("default")


def _invalidate_bundle() -> None:
    _bundle_cache["etag"] = None
    _bundle_cache["body"] = None


# --- lifespan --------------------------------------------------------------


@asynccontextmanager
async def lifespan(app: FastAPI):
    config.ensure_dirs()
    store.init_schema()
    hub.loop = asyncio.get_running_loop()

    log.info("APOGEE starting: data=%s port=%d", config.DATA_DIR, config.PORT)
    stats = store.catalog_stats()
    log.info("catalogue holds %d objects (last fetch %s)",
             stats["total"], stats["last_fetch"])

    refresh_scheduler.start()

    # Serve immediately from cache; compute passes in the background.
    if stats["total"]:
        pass_service.ensure_fresh("default")

    global matrix_driver
    if config.MATRIX_ENABLED:
        try:
            from matrix import MatrixDriver
            matrix_driver = MatrixDriver()
            matrix_driver.start()
        except Exception:  # noqa: BLE001 - hardware is optional, never fatal
            log.exception("LED matrix driver failed to start; continuing without it")

    try:
        yield
    finally:
        refresh_scheduler.stop()
        pass_service.stop()
        if matrix_driver is not None:
            matrix_driver.stop()


app = FastAPI(title="APOGEE", version="1.0", lifespan=lifespan)


# --- time ------------------------------------------------------------------


def _now_payload(client_t0: float | None = None) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    return {
        "server_utc": now.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
        "server_unix_ms": now.timestamp() * 1000.0,
        "monotonic_s": round(time.monotonic() - SERVER_BOOT_MONOTONIC, 6),
        "client_t0": client_t0,
    }


@app.get("/api/time")
def api_time(t0: float | None = Query(None, description="client send time, ms")):
    """
    Authoritative UTC, plus the client's own send timestamp echoed back.

    The client measures round-trip time and computes
    `offset = server_unix_ms - (t0 + rtt/2)`. Every propagation in the worker
    then applies that offset instead of trusting `Date.now()`.
    """
    return _now_payload(t0)


# --- catalogue -------------------------------------------------------------


def _eccentricity_from_tle(line2: str) -> float:
    """Columns 27-33 of line 2, with the implied leading decimal point."""
    try:
        return float("0." + line2[26:33].strip())
    except (ValueError, IndexError):
        return 0.0


def _build_bundle() -> tuple[bytes, str, int, int]:
    """
    Build the gzipped TLE bundle the browser worker propagates from.

    Columnar layout: parallel arrays compress far better than an array of
    objects, because each column is homogeneous. Measured at roughly half the
    gzipped size of the equivalent list-of-dicts.
    """
    rows = store.all_satellites()
    ids: list[int] = []
    names: list[str] = []
    l1: list[str] = []
    l2: list[str] = []
    cats: list[int] = []
    regimes: list[int] = []
    epochs: list[str] = []

    cat_index: dict[str, int] = {}
    regime_names = ["LEO", "MEO", "GEO", "HEO", "unknown"]

    for row in rows:
        cat = row["category"] or "other"
        if cat not in cat_index:
            cat_index[cat] = len(cat_index)

        # Prefer the SATCAT-derived regime; fall back to the elements when
        # SATCAT has no row for this object (common for very new launches).
        regime = row["orbit_class"] if "orbit_class" in row.keys() else None
        if not regime or regime == "unknown":
            mm = row["mean_motion"]
            if mm:
                # Eccentricity must come from the TLE, not be assumed zero:
                # a circular assumption collapses every Molniya and GTO object
                # into LEO or MEO, which is precisely the regime distinction
                # the GUI colours for.
                ecc = _eccentricity_from_tle(row["tle_line2"])
                period, perigee, apogee = orbit_geometry(mm, ecc)
                regime = classify_orbit(period / 60.0, apogee, perigee)
        if regime not in regime_names:
            regime = "unknown"

        ids.append(row["norad_id"])
        names.append(row["name"])
        l1.append(row["tle_line1"])
        l2.append(row["tle_line2"])
        cats.append(cat_index[cat])
        regimes.append(regime_names.index(regime))
        epochs.append(row["epoch_utc"])

    payload = {
        "generated_utc": store.utcnow_iso(),
        "count": len(ids),
        "categories": [c for c, _ in sorted(cat_index.items(), key=lambda kv: kv[1])],
        "regimes": regime_names,
        "ids": ids,
        "names": names,
        "cats": cats,
        "regime": regimes,
        "epochs": epochs,
        "l1": l1,
        "l2": l2,
        # Accuracy honesty: the client shows TLE age from these epochs, and
        # this note travels with the data rather than living only in the UI.
        "accuracy_note": (
            "SGP4 is roughly kilometre-accurate at epoch and degrades by "
            "1-3 km/day. Check the TLE age badge before trusting a position."),
    }
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    body = gzip.compress(raw, compresslevel=6)
    etag = f'W/"{len(ids)}-{hash(raw) & 0xFFFFFFFF:08x}"'
    return body, etag, len(ids), len(raw)


@app.get("/api/catalog/bundle")
def api_bundle(request: Request):
    """The whole catalogue, once, gzipped. The browser propagates from this."""
    if _bundle_cache["body"] is None:
        body, etag, count, raw_bytes = _build_bundle()
        _bundle_cache.update({"body": body, "etag": etag, "count": count,
                              "raw_bytes": raw_bytes,
                              "built_at": store.utcnow_iso()})
        log.info("catalogue bundle built: %d objects, %d KB gzipped (%d KB raw)",
                 count, len(body) // 1024, raw_bytes // 1024)

    etag = _bundle_cache["etag"]
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag})

    return Response(
        content=_bundle_cache["body"],
        media_type="application/json",
        headers={
            "Content-Encoding": "gzip",
            "ETag": etag,
            "Cache-Control": "no-cache",
            "X-Object-Count": str(_bundle_cache["count"]),
        },
    )


@app.get("/api/catalog/stats")
def api_stats():
    stats = store.catalog_stats()
    last = refresh_mod.last_refresh()
    stats["last_refresh_utc"] = last.strftime("%Y-%m-%dT%H:%M:%SZ") if last else None
    stats["next_refresh_due_utc"] = (
        (last + timedelta(hours=config.REFRESH_INTERVAL_HOURS)).strftime(
            "%Y-%m-%dT%H:%M:%SZ") if last else None)
    stats["refresh_interval_hours"] = config.REFRESH_INTERVAL_HOURS
    stats["passes"] = dict(pass_service.status)
    stats["bundle_built_at"] = _bundle_cache["built_at"]
    return stats


@app.post("/api/catalog/refresh")
def api_force_refresh():
    """
    Manual refresh. The fetch layer still enforces the politeness floor, so
    this cannot be used to hammer upstream -- it will simply return cached
    data if the last fetch was recent.
    """
    if refresh_mod.needs_refresh():
        result = refresh_mod.refresh_catalog()
        _invalidate_bundle()
        return result
    last = refresh_mod.last_refresh()
    return {"ok": True, "skipped": True,
            "reason": f"catalogue was refreshed at {last}; "
                      f"minimum interval is {config.MIN_FETCH_INTERVAL_HOURS} h"}


# --- satellites ------------------------------------------------------------


def _tle_age_days(epoch_utc: str | None) -> float | None:
    epoch = store.parse_iso(epoch_utc)
    if epoch is None:
        return None
    return round((datetime.now(timezone.utc) - epoch).total_seconds() / 86400.0, 2)


@app.get("/api/satellite/{norad_id}")
def api_satellite(norad_id: int, observer: str = "default"):
    row = store.get_satellite(norad_id)
    if row is None:
        raise HTTPException(404, f"NORAD {norad_id} not in catalogue")

    data = {k: row[k] for k in row.keys()}
    mm = row["mean_motion"] or 0.0
    from sgp4.api import Satrec
    sat = Satrec.twoline2rv(row["tle_line1"], row["tle_line2"])
    period_s, perigee_km, apogee_km = orbit_geometry(mm, sat.ecco)

    import numpy as np
    data["elements"] = {
        "inclination_deg": round(np.degrees(sat.inclo), 4),
        "eccentricity": round(sat.ecco, 7),
        "raan_deg": round(np.degrees(sat.nodeo), 4),
        "arg_perigee_deg": round(np.degrees(sat.argpo), 4),
        "mean_anomaly_deg": round(np.degrees(sat.mo), 4),
        "mean_motion_rev_day": round(mm, 8),
        "bstar": sat.bstar,
    }
    data["derived"] = {
        "period_min": round(period_s / 60.0, 2),
        "perigee_km": round(perigee_km, 1),
        "apogee_km": round(apogee_km, 1),
        "revs_per_day": round(mm, 4),
        "orbit_class": classify_orbit(period_s / 60.0, apogee_km, perigee_km),
    }

    # Accuracy honesty: age, and what it implies.
    age = _tle_age_days(row["epoch_utc"])
    data["tle_age_days"] = age
    data["accuracy"] = _accuracy_note(age)
    data["manoeuvre_suspected"] = bool(row["manoeuvre_at"])

    observer_row = store.get_observer(observer)
    live = None
    if observer_row is not None:
        obs = Observer.from_row(observer_row)
        found = current_look([row], obs)
        live = found[0] if found else None
    data["live"] = live

    rate = live["range_rate_kms"] if live else None
    data["transmitters"] = doppler.annotate_transmitters(
        [dict(t) for t in store.transmitters_for(norad_id)], rate)

    # Filter by NORAD in SQL, not afterwards: querying the observer's whole
    # schedule and then filtering would return this object's passes only if
    # they happened to fall inside the first page of everything.
    upcoming = store.query_passes(
        observer, store.utcnow_iso(),
        (datetime.now(timezone.utc) + timedelta(hours=config.PASS_SEARCH_HOURS)
         ).strftime("%Y-%m-%dT%H:%M:%SZ"), norad_id=norad_id, limit=20)
    if not upcoming:
        # Not reached by the background sweep yet -- one object is cheap.
        upcoming = passes_for_object(norad_id, observer)
    for p in upcoming:
        p["illuminated"] = bool(p.get("illuminated", 0))
        p["magnitude_est"] = bool(p.get("magnitude_est", 1))
    data["next_passes"] = upcoming[:10]
    return data


def _accuracy_note(age_days: float | None) -> dict[str, Any]:
    """
    Turn TLE age into an explicit, honest uncertainty statement.

    SGP4 is about 1 km at epoch and degrades by roughly 1-3 km/day. Rather
    than quote a single fabricated number, this reports a range and a plain
    verdict the UI can render as a badge.
    """
    if age_days is None:
        return {"level": "unknown", "estimated_error_km": None,
                "note": "No epoch available for this object."}
    low, high = 1.0 + 1.0 * age_days, 1.0 + 3.0 * age_days
    if age_days < 1:
        level = "good"
    elif age_days < 3:
        level = "fair"
    elif age_days < 7:
        level = "stale"
    else:
        level = "unreliable"
    return {
        "level": level,
        "age_days": age_days,
        "estimated_error_km": [round(low, 1), round(high, 1)],
        "note": (f"TLE is {age_days:.1f} days old. SGP4 error grows roughly "
                 f"1-3 km/day from epoch, so expect {low:.0f}-{high:.0f} km "
                 f"of along-track uncertainty."),
    }


@app.get("/api/search")
def api_search(q: str = Query("", min_length=0), limit: int = 50):
    """
    Server-side lookup by name, NORAD ID or international designator.

    The browser holds the whole catalogue and filters locally, so this exists
    for deep links and scripted access rather than for the main UI path.
    """
    term = q.strip()
    if not term:
        return {"results": []}
    conn = store.connect()
    like = f"%{term.upper()}%"
    rows = conn.execute(
        """SELECT norad_id, name, category, intl_designator, epoch_utc
           FROM satellites
           WHERE UPPER(name) LIKE ? OR CAST(norad_id AS TEXT) LIKE ?
                 OR UPPER(intl_designator) LIKE ?
           ORDER BY (CAST(norad_id AS TEXT) = ?) DESC, name LIMIT ?""",
        (like, f"%{term}%", like, term, limit)).fetchall()
    return {"results": [dict(r) | {"tle_age_days": _tle_age_days(r["epoch_utc"])}
                        for r in rows]}


# --- passes ----------------------------------------------------------------


@app.get("/api/passes")
def api_passes(observer: str = "default", hours: float = 24.0,
               min_el: float = 10.0, visible_only: bool = False,
               category: str | None = None, max_magnitude: float | None = None,
               norad_id: int | None = None, limit: int = 500):
    if store.get_observer(observer) is None:
        raise HTTPException(404, f"unknown observer {observer!r}")
    now = datetime.now(timezone.utc)
    end = now + timedelta(hours=hours)
    rows = store.query_passes(
        observer, now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        end.strftime("%Y-%m-%dT%H:%M:%SZ"),
        min_elevation=min_el, visible_only=visible_only, category=category,
        max_magnitude=max_magnitude, norad_id=norad_id, limit=limit)

    for row in rows:
        row["tle_age_days"] = _tle_age_days(row["epoch_utc"])
        row["magnitude_est"] = bool(row.get("magnitude_est", 1))
        row["illuminated"] = bool(row.get("illuminated", 0))

    return {
        "observer": observer,
        "window_hours": hours,
        "computed_at": store.passes_computed_at(observer),
        "computing": pass_service.is_running,
        "progress": dict(pass_service.status),
        "count": len(rows),
        "passes": rows,
    }


@app.post("/api/passes/recompute")
def api_recompute(observer: str = "default", full: bool = False):
    started = pass_service.request_recompute(observer, full=full)
    return {"started": started, "status": dict(pass_service.status)}


@app.get("/api/passes/export.csv")
def api_passes_csv(observer: str = "default", hours: float = 48.0,
                   min_el: float = 10.0, visible_only: bool = False):
    """Pass list as CSV, for a spreadsheet or an observing plan."""
    now = datetime.now(timezone.utc)
    rows = store.query_passes(
        observer, now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        (now + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        min_elevation=min_el, visible_only=visible_only, limit=5000)

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["norad_id", "name", "category", "aos_utc", "tca_utc",
                     "los_utc", "duration_s", "max_elevation_deg", "aos_az",
                     "tca_az", "los_az", "illuminated", "magnitude",
                     "magnitude_is_estimate", "tle_epoch", "tle_age_days"])
    for r in rows:
        aos = store.parse_iso(r["aos_utc"])
        los = store.parse_iso(r["los_utc"])
        writer.writerow([
            r["norad_id"], r["name"], r["category"], r["aos_utc"], r["tca_utc"],
            r["los_utc"], int((los - aos).total_seconds()) if aos and los else "",
            r["max_elevation_deg"], r["aos_az"], r["tca_az"], r["los_az"],
            bool(r["illuminated"]), r["magnitude"], bool(r["magnitude_est"]),
            r["epoch_utc"], _tle_age_days(r["epoch_utc"]),
        ])
    return PlainTextResponse(
        buf.getvalue(), media_type="text/csv",
        headers={"Content-Disposition":
                 f'attachment; filename="apogee-passes-{observer}.csv"'})


@app.get("/api/passes/export.ics")
def api_passes_ics(observer: str = "default", hours: float = 48.0,
                   min_el: float = 20.0, visible_only: bool = True):
    """
    Visible passes as an iCalendar feed.

    Defaults are deliberately stricter than the CSV export: nobody wants forty
    calendar entries a day, they want the handful worth going outside for.
    """
    now = datetime.now(timezone.utc)
    rows = store.query_passes(
        observer, now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        (now + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        min_elevation=min_el, visible_only=visible_only, limit=500)

    def ical_time(stamp: str) -> str:
        dt = store.parse_iso(stamp)
        return dt.strftime("%Y%m%dT%H%M%SZ") if dt else ""

    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//APOGEE//Satellite Tracker//EN",
             "CALSCALE:GREGORIAN", "METHOD:PUBLISH",
             "X-WR-CALNAME:APOGEE satellite passes"]
    for r in rows:
        mag = ("unknown" if r["magnitude"] is None
               else f"{r['magnitude']:.1f}" + (" (est)" if r["magnitude_est"] else ""))
        lines += [
            "BEGIN:VEVENT",
            f"UID:apogee-{r['norad_id']}-{ical_time(r['aos_utc'])}@apogee.local",
            f"DTSTAMP:{now.strftime('%Y%m%dT%H%M%SZ')}",
            f"DTSTART:{ical_time(r['aos_utc'])}",
            f"DTEND:{ical_time(r['los_utc'])}",
            f"SUMMARY:{r['name']} - max {r['max_elevation_deg']:.0f} deg, mag {mag}",
            f"DESCRIPTION:Rises {r['aos_az']:.0f} deg\\, peaks "
            f"{r['max_elevation_deg']:.0f} deg at {r['tca_utc']}\\, sets "
            f"{r['los_az']:.0f} deg. Magnitude {mag}. TLE epoch {r['epoch_utc']} "
            f"({_tle_age_days(r['epoch_utc'])} days old).",
            "END:VEVENT",
        ]
    lines.append("END:VCALENDAR")
    return PlainTextResponse(
        "\r\n".join(lines), media_type="text/calendar",
        headers={"Content-Disposition": 'attachment; filename="apogee-passes.ics"'})


# --- observers -------------------------------------------------------------


@app.get("/api/observers")
def api_observers():
    return {"observers": store.list_observers(), "default": "default"}


@app.post("/api/observers")
async def api_create_observer(request: Request):
    try:
        body = await request.json()
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(400, "request body must be JSON")
    if not isinstance(body, dict):
        raise HTTPException(400, "request body must be a JSON object")
    try:
        observer = {
            "id": str(body["id"]).strip()[:40],
            "name": str(body.get("name") or body["id"]).strip()[:80],
            "lat_deg": float(body["lat_deg"]),
            "lon_deg": float(body["lon_deg"]),
            # Metres, explicitly. Negligible for az/el, but it matters for
            # grazing passes, which is exactly when people are watching.
            "alt_m": float(body.get("alt_m", 0.0)),
        }
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(400, f"observer needs id, lat_deg, lon_deg: {exc}")

    if not -90.0 <= observer["lat_deg"] <= 90.0:
        raise HTTPException(400, "lat_deg must be between -90 and 90")
    if not -180.0 <= observer["lon_deg"] <= 180.0:
        raise HTTPException(400, "lon_deg must be between -180 and 180")
    if not -500.0 <= observer["alt_m"] <= 9000.0:
        raise HTTPException(400, "alt_m must be between -500 and 9000 metres")
    if not observer["id"]:
        raise HTTPException(400, "id must not be empty")

    saved = store.upsert_observer(observer)
    # Moving an observer invalidates its passes; start rebuilding at once.
    pass_service.request_recompute(saved["id"])
    await hub.broadcast({"type": "observer_changed", "observer": saved})
    return saved


@app.get("/api/sky")
def api_sky(observer: str = "default", min_el: float = 0.0):
    """
    Everything above the horizon right now.

    Cheap thanks to the geometric pre-filter, and useful as a server-side
    cross-check that the browser's own propagation agrees.
    """
    observer_row = store.get_observer(observer)
    if observer_row is None:
        raise HTTPException(404, f"unknown observer {observer!r}")
    obs = Observer.from_row(observer_row)
    rows = current_look(store.all_satellites(), obs)
    rows = [r for r in rows if r["el_deg"] >= min_el]
    return {"observer": observer, "utc": store.utcnow_iso(), "count": len(rows),
            "objects": rows}


# --- hardware --------------------------------------------------------------


@app.post("/api/track/{norad_id}")
def api_track(norad_id: int, observer: str = "default"):
    """Arm the LED matrix on this object."""
    row = store.get_satellite(norad_id)
    if row is None:
        raise HTTPException(404, f"NORAD {norad_id} not in catalogue")
    if matrix_driver is None:
        return {"armed": False, "reason": "matrix driver not available",
                "norad_id": norad_id, "name": row["name"]}
    matrix_driver.arm(norad_id, observer)
    return {"armed": True, "norad_id": norad_id, "name": row["name"],
            "observer": observer}


@app.delete("/api/track")
def api_untrack():
    if matrix_driver is not None:
        matrix_driver.disarm()
    return {"armed": False}


@app.get("/api/hardware")
def api_hardware():
    if matrix_driver is None:
        return {"available": False, "reason": "driver not started"}
    return matrix_driver.status()


# --- websocket -------------------------------------------------------------


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    await hub.add(ws)
    try:
        await ws.send_text(json.dumps({
            "type": "hello",
            "time": _now_payload(),
            "catalog": {"count": store.catalog_stats()["total"]},
            "passes": dict(pass_service.status),
        }))
        while True:
            raw = await ws.receive_text()
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            kind = msg.get("type")

            if kind == "time_sync":
                # Echo the client's send timestamp alongside ours so it can
                # compute round-trip time and offset without trusting its own
                # clock for anything but the interval measurement.
                await ws.send_text(json.dumps({
                    "type": "time_sync",
                    **_now_payload(msg.get("client_t0")),
                }))
            elif kind == "ping":
                await ws.send_text(json.dumps({"type": "pong"}))
            elif kind == "track":
                norad = msg.get("norad_id")
                if matrix_driver is not None and norad:
                    matrix_driver.arm(int(norad), msg.get("observer", "default"))
                    await ws.send_text(json.dumps({"type": "tracking",
                                                   "norad_id": int(norad)}))
    except WebSocketDisconnect:
        pass
    except Exception:  # noqa: BLE001
        log.debug("websocket closed unexpectedly", exc_info=True)
    finally:
        await hub.remove(ws)


# --- static ----------------------------------------------------------------

# Mounted unconditionally. Guarding on existence meant that a server started
# before the frontend was in place stayed permanently without a /static route
# even after the files appeared, which is a confusing way to lose a UI.
config.STATIC_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(config.STATIC_DIR)), name="static")


@app.get("/", response_class=HTMLResponse)
def index():
    index_path = config.STATIC_DIR / "index.html"
    if not index_path.exists():
        return HTMLResponse(
            "<h1>APOGEE</h1><p>Frontend not built. API is at "
            "<a href='/api/catalog/stats'>/api/catalog/stats</a>.</p>",
            status_code=200)
    return FileResponse(index_path)


@app.get("/healthz")
def healthz():
    """
    Liveness plus a blunt statement of whether the data is any good.

    A tracker serving a month-old catalogue is still up, but it is not
    healthy, and the difference should be visible to a monitor.
    """
    stats = store.catalog_stats()
    last = refresh_mod.last_refresh()
    age_h = ((datetime.now(timezone.utc) - last).total_seconds() / 3600.0
             if last else None)
    return {
        "ok": True,
        "objects": stats["total"],
        "catalog_age_hours": round(age_h, 2) if age_h is not None else None,
        "catalog_stale": bool(age_h is None or age_h > config.REFRESH_INTERVAL_HOURS * 3),
        "passes_computing": pass_service.is_running,
        "matrix": matrix_driver is not None,
    }
