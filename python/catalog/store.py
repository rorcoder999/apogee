"""
SQLite catalogue store.

Design rules that the rest of the app depends on:

* **Never delete on refresh.** Objects are upserted by NORAD ID. An object that
  disappears from CelesTrak (decayed, regrouped, upstream hiccup) keeps its
  last known elements and simply grows a stale TLE age. A tracker that empties
  itself because upstream had a bad morning is worse than one showing old data
  clearly labelled as old.
* **The previous TLE is retained** on every update. That gives us TLE age, and
  a mean-motion delta large enough to imply a manoeuvre rather than natural
  decay.
* All timestamps are ISO-8601 UTC strings with a trailing 'Z'. SQLite has no
  date type and mixing naive/aware datetimes is the classic way to be three
  seconds wrong forever.
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS satellites (
    norad_id          INTEGER PRIMARY KEY,
    name              TEXT NOT NULL,
    intl_designator   TEXT,
    tle_line1         TEXT NOT NULL,
    tle_line2         TEXT NOT NULL,
    epoch_utc         TEXT NOT NULL,
    classification    TEXT,
    category          TEXT,
    source            TEXT,
    fetched_at        TEXT NOT NULL,
    first_seen        TEXT NOT NULL,
    mean_motion       REAL,
    prev_tle_line1    TEXT,
    prev_tle_line2    TEXT,
    prev_epoch_utc    TEXT,
    prev_mean_motion  REAL,
    manoeuvre_at      TEXT
);
CREATE INDEX IF NOT EXISTS idx_sat_category ON satellites(category);
CREATE INDEX IF NOT EXISTS idx_sat_epoch    ON satellites(epoch_utc);
CREATE INDEX IF NOT EXISTS idx_sat_name     ON satellites(name);

CREATE TABLE IF NOT EXISTS satcat (
    norad_id     INTEGER PRIMARY KEY,
    launch_date  TEXT,
    country      TEXT,
    rcs_m2       REAL,
    orbit_class  TEXT,
    decay_date   TEXT,
    object_type  TEXT,
    object_name  TEXT,
    period_min   REAL,
    inclination  REAL,
    apogee_km    REAL,
    perigee_km   REAL
);
CREATE INDEX IF NOT EXISTS idx_satcat_decay ON satcat(decay_date);

CREATE TABLE IF NOT EXISTS transmitters (
    uuid         TEXT PRIMARY KEY,
    norad_id     INTEGER NOT NULL,
    downlink_hz  REAL,
    uplink_hz    REAL,
    mode         TEXT,
    description  TEXT,
    status       TEXT,
    baud         REAL
);
CREATE INDEX IF NOT EXISTS idx_tx_norad ON transmitters(norad_id);

CREATE TABLE IF NOT EXISTS observers (
    id       TEXT PRIMARY KEY,
    name     TEXT NOT NULL,
    lat_deg  REAL NOT NULL,
    lon_deg  REAL NOT NULL,
    alt_m    REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS passes (
    norad_id          INTEGER NOT NULL,
    observer_id       TEXT NOT NULL,
    aos_utc           TEXT NOT NULL,
    tca_utc           TEXT NOT NULL,
    los_utc           TEXT NOT NULL,
    max_elevation_deg REAL NOT NULL,
    aos_az            REAL,
    tca_az            REAL,
    los_az            REAL,
    illuminated       INTEGER NOT NULL DEFAULT 0,
    magnitude         REAL,
    magnitude_est     INTEGER NOT NULL DEFAULT 1,
    tle_epoch         TEXT NOT NULL,
    computed_at       TEXT NOT NULL,
    PRIMARY KEY (norad_id, observer_id, aos_utc)
);
CREATE INDEX IF NOT EXISTS idx_pass_window ON passes(observer_id, aos_utc);
CREATE INDEX IF NOT EXISTS idx_pass_norad  ON passes(norad_id, observer_id);

-- Free-form key/value for scheduler bookkeeping (last fetch times, ETags).
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""

_local = threading.local()


def utcnow_iso() -> str:
    """Current UTC as an ISO-8601 'Z' string, second precision."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: str | None) -> datetime | None:
    """Parse our own timestamps back to aware datetimes. None-safe."""
    if not value:
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def connect(db_path: Path | None = None) -> sqlite3.Connection:
    """
    Thread-local connection. SQLite objects cannot cross threads, and the
    server, refresh scheduler and matrix loop all touch the DB.
    """
    path = Path(db_path) if db_path else config.DB_PATH
    cached = getattr(_local, "conn", None)
    if cached is not None and getattr(_local, "path", None) == str(path):
        return cached

    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    # WAL lets the pass computation write while the server reads.
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    _local.conn = conn
    _local.path = str(path)
    return conn


def close() -> None:
    """Drop this thread's connection (tests, shutdown)."""
    conn = getattr(_local, "conn", None)
    if conn is not None:
        conn.close()
    _local.conn = None
    _local.path = None


@contextmanager
def transaction(conn: sqlite3.Connection | None = None) -> Iterator[sqlite3.Connection]:
    c = conn or connect()
    try:
        yield c
        c.commit()
    except Exception:
        c.rollback()
        raise


def init_schema(conn: sqlite3.Connection | None = None) -> sqlite3.Connection:
    c = conn or connect()
    c.executescript(SCHEMA)
    c.commit()
    _seed_default_observer(c)
    return c


def _seed_default_observer(conn: sqlite3.Connection) -> None:
    obs = config.DEFAULT_OBSERVER
    conn.execute(
        """INSERT INTO observers (id, name, lat_deg, lon_deg, alt_m, created_at)
           VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT(id) DO NOTHING""",
        (obs["id"], obs["name"], obs["lat_deg"], obs["lon_deg"], obs["alt_m"],
         utcnow_iso()),
    )
    conn.commit()


# --- meta key/value --------------------------------------------------------


def get_meta(key: str, default: str | None = None,
             conn: sqlite3.Connection | None = None) -> str | None:
    c = conn or connect()
    row = c.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(key: str, value: str, conn: sqlite3.Connection | None = None) -> None:
    c = conn or connect()
    c.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, str(value)),
    )
    c.commit()


# --- satellites ------------------------------------------------------------

# A mean-motion jump larger than this between consecutive TLEs is far too big
# to be drag, so it implies a manoeuvre (or an upstream data error -- either
# way it is worth flagging rather than silently plotting).
MANOEUVRE_MEAN_MOTION_DELTA = 0.005  # revolutions/day


def upsert_satellites(records: Sequence[dict[str, Any]],
                      conn: sqlite3.Connection | None = None) -> dict[str, int]:
    """
    Insert or update satellites, preserving the prior TLE.

    `records` are validated dicts from fetch.py. Returns counts of inserted /
    updated / unchanged rows.
    """
    c = conn or connect()
    now = utcnow_iso()
    stats = {"inserted": 0, "updated": 0, "unchanged": 0, "manoeuvres": 0}

    ids = [r["norad_id"] for r in records]
    existing: dict[int, sqlite3.Row] = {}
    # Chunk the IN clause: SQLite's default variable limit is 999 on older
    # builds and this list runs to 28k.
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        placeholders = ",".join("?" * len(chunk))
        for row in c.execute(
            f"SELECT * FROM satellites WHERE norad_id IN ({placeholders})", chunk
        ):
            existing[row["norad_id"]] = row

    to_insert: list[tuple] = []
    to_update: list[tuple] = []

    for rec in records:
        nid = rec["norad_id"]
        prior = existing.get(nid)
        if prior is None:
            to_insert.append((
                nid, rec["name"], rec.get("intl_designator"),
                rec["tle_line1"], rec["tle_line2"], rec["epoch_utc"],
                rec.get("classification"), rec.get("category"),
                rec.get("source"), now, now, rec.get("mean_motion"),
            ))
            stats["inserted"] += 1
            continue

        if prior["tle_line1"] == rec["tle_line1"] and prior["tle_line2"] == rec["tle_line2"]:
            # Same elements. Refresh the category/name only -- a later group
            # should not clobber an earlier, more specific label, so only fill
            # a category that is currently the catch-all or missing.
            stats["unchanged"] += 1
            continue

        manoeuvre_at = prior["manoeuvre_at"]
        prev_mm, new_mm = prior["mean_motion"], rec.get("mean_motion")
        if prev_mm is not None and new_mm is not None:
            if abs(new_mm - prev_mm) > MANOEUVRE_MEAN_MOTION_DELTA:
                manoeuvre_at = now
                stats["manoeuvres"] += 1

        to_update.append((
            rec["name"], rec.get("intl_designator"),
            rec["tle_line1"], rec["tle_line2"], rec["epoch_utc"],
            rec.get("classification"), rec.get("category"), rec.get("source"),
            now, rec.get("mean_motion"),
            prior["tle_line1"], prior["tle_line2"], prior["epoch_utc"],
            prior["mean_motion"], manoeuvre_at, nid,
        ))
        stats["updated"] += 1

    with transaction(c):
        if to_insert:
            c.executemany(
                """INSERT INTO satellites
                   (norad_id, name, intl_designator, tle_line1, tle_line2,
                    epoch_utc, classification, category, source, fetched_at,
                    first_seen, mean_motion)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                to_insert,
            )
        if to_update:
            c.executemany(
                """UPDATE satellites SET
                     name = ?, intl_designator = ?, tle_line1 = ?,
                     tle_line2 = ?, epoch_utc = ?, classification = ?,
                     category = COALESCE(?, category), source = ?,
                     fetched_at = ?, mean_motion = ?,
                     prev_tle_line1 = ?, prev_tle_line2 = ?,
                     prev_epoch_utc = ?, prev_mean_motion = ?,
                     manoeuvre_at = ?
                   WHERE norad_id = ?""",
                to_update,
            )
    return stats


def assign_categories(pairs: Sequence[tuple[int, str]],
                      conn: sqlite3.Connection | None = None) -> int:
    """
    Set category for objects that do not have a specific one yet.

    Called per group during a fetch. `other` is the catch-all and always loses
    to a real category, so group order in config decides labelling.
    """
    if not pairs:
        return 0
    c = conn or connect()
    with transaction(c):
        cur = c.executemany(
            """UPDATE satellites SET category = ?
               WHERE norad_id = ?
                 AND (category IS NULL OR category = '' OR category = 'other')""",
            [(cat, nid) for nid, cat in pairs],
        )
    return cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0


def all_satellites(conn: sqlite3.Connection | None = None,
                   include_decayed: bool = False) -> list[sqlite3.Row]:
    c = conn or connect()
    sql = """SELECT s.*, sc.decay_date, sc.rcs_m2, sc.object_type,
                    sc.country, sc.launch_date, sc.orbit_class,
                    sc.apogee_km, sc.perigee_km
             FROM satellites s LEFT JOIN satcat sc USING (norad_id)"""
    if not include_decayed:
        sql += " WHERE sc.decay_date IS NULL OR sc.decay_date = ''"
    return list(c.execute(sql))


def get_satellite(norad_id: int,
                  conn: sqlite3.Connection | None = None) -> sqlite3.Row | None:
    c = conn or connect()
    return c.execute(
        """SELECT s.*, sc.launch_date, sc.country, sc.rcs_m2, sc.orbit_class,
                  sc.decay_date, sc.object_type, sc.period_min, sc.inclination,
                  sc.apogee_km, sc.perigee_km
           FROM satellites s LEFT JOIN satcat sc USING (norad_id)
           WHERE s.norad_id = ?""",
        (norad_id,),
    ).fetchone()


def transmitters_for(norad_id: int,
                     conn: sqlite3.Connection | None = None) -> list[sqlite3.Row]:
    c = conn or connect()
    return list(c.execute(
        """SELECT * FROM transmitters WHERE norad_id = ?
           ORDER BY (status = 'active') DESC, downlink_hz""",
        (norad_id,),
    ))


def catalog_stats(conn: sqlite3.Connection | None = None) -> dict[str, Any]:
    c = conn or connect()
    row = c.execute(
        """SELECT COUNT(*) AS total,
                  MIN(epoch_utc) AS oldest_epoch,
                  MAX(epoch_utc) AS newest_epoch,
                  MAX(fetched_at) AS last_fetch
           FROM satellites"""
    ).fetchone()
    by_cat = {r["category"] or "other": r["n"] for r in c.execute(
        "SELECT category, COUNT(*) AS n FROM satellites GROUP BY category "
        "ORDER BY n DESC"
    )}
    decayed = c.execute(
        "SELECT COUNT(*) AS n FROM satcat WHERE decay_date IS NOT NULL "
        "AND decay_date != ''"
    ).fetchone()["n"]
    tx = c.execute("SELECT COUNT(*) AS n FROM transmitters").fetchone()["n"]
    satcat_rows = c.execute("SELECT COUNT(*) AS n FROM satcat").fetchone()["n"]

    # TLE age distribution -- the honesty metric. Computed in SQL as whole
    # days so the payload stays small.
    now = utcnow_iso()
    ages = c.execute(
        """SELECT
             SUM(CASE WHEN julianday(?) - julianday(epoch_utc) <  1 THEN 1 ELSE 0 END) AS fresh,
             SUM(CASE WHEN julianday(?) - julianday(epoch_utc) >= 1
                       AND julianday(?) - julianday(epoch_utc) <  3 THEN 1 ELSE 0 END) AS recent,
             SUM(CASE WHEN julianday(?) - julianday(epoch_utc) >= 3
                       AND julianday(?) - julianday(epoch_utc) <  7 THEN 1 ELSE 0 END) AS aging,
             SUM(CASE WHEN julianday(?) - julianday(epoch_utc) >= 7 THEN 1 ELSE 0 END) AS stale
           FROM satellites""",
        (now, now, now, now, now, now),
    ).fetchone()

    return {
        "total": row["total"] or 0,
        "oldest_epoch": row["oldest_epoch"],
        "newest_epoch": row["newest_epoch"],
        "last_fetch": row["last_fetch"],
        "by_category": by_cat,
        "decayed": decayed,
        "satcat_rows": satcat_rows,
        "transmitters": tx,
        "tle_age_days": {
            "under_1": ages["fresh"] or 0,
            "1_to_3": ages["recent"] or 0,
            "3_to_7": ages["aging"] or 0,
            "over_7": ages["stale"] or 0,
        },
        "include_debris": config.INCLUDE_DEBRIS,
    }


def satcat_census(conn: sqlite3.Connection | None = None) -> dict[str, Any]:
    """
    Population census straight from SATCAT, split by type and by fate.

    This is the only honest source for "how much debris exists": SATCAT has a
    row for every object ever catalogued, including the ones that have
    reentered, and it does not depend on which GP groups we happen to fetch.
    The `satellites` table answers a different question -- what we can
    actually propagate -- and the two must never be added together.
    """
    c = conn or connect()
    alive = "(decay_date IS NULL OR decay_date = '')"

    # SATCAT publishes abbreviations -- PAY, R/B, DEB, UNK -- while older
    # exports use the long forms. Normalising in SQL means the API speaks one
    # vocabulary without a re-fetch being needed to reshape stored rows.
    canonical = """CASE UPPER(TRIM(COALESCE(object_type, '')))
                     WHEN 'PAY' THEN 'PAYLOAD'
                     WHEN 'R/B' THEN 'ROCKET BODY'
                     WHEN 'DEB' THEN 'DEBRIS'
                     WHEN ''    THEN 'UNKNOWN'
                     WHEN 'UNK' THEN 'UNKNOWN'
                     ELSE UPPER(TRIM(object_type)) END"""

    by_type = {}
    for row in c.execute(
        f"""SELECT {canonical} AS t,
                   SUM(CASE WHEN {alive} THEN 1 ELSE 0 END) AS in_orbit,
                   SUM(CASE WHEN {alive} THEN 0 ELSE 1 END) AS decayed,
                   COUNT(*) AS total
            FROM satcat GROUP BY t ORDER BY total DESC"""
    ):
        by_type[row["t"]] = {"in_orbit": row["in_orbit"] or 0,
                             "decayed": row["decayed"] or 0,
                             "total": row["total"] or 0}

    debris_types = ("DEB", "DEBRIS")
    placeholders = ",".join("?" * len(debris_types))
    by_country = [
        {"country": r["country"] or "unknown", "count": r["n"]}
        for r in c.execute(
            f"""SELECT country, COUNT(*) AS n FROM satcat
                WHERE UPPER(TRIM(object_type)) IN ({placeholders}) AND {alive}
                GROUP BY country ORDER BY n DESC LIMIT 12""",
            debris_types)
    ]
    by_orbit = {
        r["orbit_class"] or "unknown": r["n"]
        for r in c.execute(
            f"""SELECT orbit_class, COUNT(*) AS n FROM satcat
                WHERE UPPER(TRIM(object_type)) IN ({placeholders}) AND {alive}
                GROUP BY orbit_class ORDER BY n DESC""",
            debris_types)
    }

    debris = by_type.get("DEBRIS") or {"in_orbit": 0, "decayed": 0, "total": 0}
    return {
        "rows": sum(v["total"] for v in by_type.values()),
        "by_type": by_type,
        "debris": debris,
        "debris_by_country": by_country,
        "debris_by_orbit_class": by_orbit,
    }


# --- satcat ----------------------------------------------------------------


def upsert_satcat(rows: Iterable[dict[str, Any]],
                  conn: sqlite3.Connection | None = None) -> int:
    c = conn or connect()
    payload = [(
        r["norad_id"], r.get("launch_date"), r.get("country"), r.get("rcs_m2"),
        r.get("orbit_class"), r.get("decay_date"), r.get("object_type"),
        r.get("object_name"), r.get("period_min"), r.get("inclination"),
        r.get("apogee_km"), r.get("perigee_km"),
    ) for r in rows]
    if not payload:
        return 0
    with transaction(c):
        c.executemany(
            """INSERT INTO satcat (norad_id, launch_date, country, rcs_m2,
                                   orbit_class, decay_date, object_type,
                                   object_name, period_min, inclination,
                                   apogee_km, perigee_km)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(norad_id) DO UPDATE SET
                 launch_date = excluded.launch_date,
                 country     = excluded.country,
                 rcs_m2      = excluded.rcs_m2,
                 orbit_class = excluded.orbit_class,
                 decay_date  = excluded.decay_date,
                 object_type = excluded.object_type,
                 object_name = excluded.object_name,
                 period_min  = excluded.period_min,
                 inclination = excluded.inclination,
                 apogee_km   = excluded.apogee_km,
                 perigee_km  = excluded.perigee_km""",
            payload,
        )
    return len(payload)


def upsert_transmitters(rows: Iterable[dict[str, Any]],
                        conn: sqlite3.Connection | None = None) -> int:
    c = conn or connect()
    payload = [(
        r["uuid"], r["norad_id"], r.get("downlink_hz"), r.get("uplink_hz"),
        r.get("mode"), r.get("description"), r.get("status"), r.get("baud"),
    ) for r in rows]
    if not payload:
        return 0
    with transaction(c):
        c.executemany(
            """INSERT INTO transmitters (uuid, norad_id, downlink_hz, uplink_hz,
                                         mode, description, status, baud)
               VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT(uuid) DO UPDATE SET
                 norad_id    = excluded.norad_id,
                 downlink_hz = excluded.downlink_hz,
                 uplink_hz   = excluded.uplink_hz,
                 mode        = excluded.mode,
                 description = excluded.description,
                 status      = excluded.status,
                 baud        = excluded.baud""",
            payload,
        )
    return len(payload)


# --- observers -------------------------------------------------------------


def list_observers(conn: sqlite3.Connection | None = None) -> list[dict[str, Any]]:
    c = conn or connect()
    return [dict(r) for r in c.execute("SELECT * FROM observers ORDER BY name")]


def get_observer(observer_id: str,
                 conn: sqlite3.Connection | None = None) -> dict[str, Any] | None:
    c = conn or connect()
    row = c.execute("SELECT * FROM observers WHERE id = ?", (observer_id,)).fetchone()
    return dict(row) if row else None


def upsert_observer(observer: dict[str, Any],
                    conn: sqlite3.Connection | None = None) -> dict[str, Any]:
    c = conn or connect()
    with transaction(c):
        c.execute(
            """INSERT INTO observers (id, name, lat_deg, lon_deg, alt_m, created_at)
               VALUES (?,?,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET
                 name = excluded.name, lat_deg = excluded.lat_deg,
                 lon_deg = excluded.lon_deg, alt_m = excluded.alt_m""",
            (observer["id"], observer["name"], float(observer["lat_deg"]),
             float(observer["lon_deg"]), float(observer.get("alt_m", 0.0)),
             utcnow_iso()),
        )
    # Observer geometry changed, so every cached pass for it is now wrong.
    invalidate_passes(observer["id"], conn=c)
    return get_observer(observer["id"], conn=c)  # type: ignore[return-value]


# --- passes ----------------------------------------------------------------


def replace_passes(observer_id: str, norad_ids: Sequence[int],
                   passes: Sequence[dict[str, Any]],
                   conn: sqlite3.Connection | None = None) -> int:
    """
    Swap in freshly computed passes for the given objects.

    Scoped delete-then-insert per object: the caller recomputed exactly these
    NORAD IDs, so anything cached for them is superseded. Objects outside the
    list keep their cached passes.
    """
    c = conn or connect()
    now = utcnow_iso()
    with transaction(c):
        for start in range(0, len(norad_ids), 500):
            chunk = norad_ids[start:start + 500]
            placeholders = ",".join("?" * len(chunk))
            c.execute(
                f"DELETE FROM passes WHERE observer_id = ? "
                f"AND norad_id IN ({placeholders})",
                [observer_id, *chunk],
            )
        if passes:
            c.executemany(
                """INSERT OR REPLACE INTO passes
                   (norad_id, observer_id, aos_utc, tca_utc, los_utc,
                    max_elevation_deg, aos_az, tca_az, los_az, illuminated,
                    magnitude, magnitude_est, tle_epoch, computed_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                [(p["norad_id"], observer_id, p["aos_utc"], p["tca_utc"],
                  p["los_utc"], p["max_elevation_deg"], p.get("aos_az"),
                  p.get("tca_az"), p.get("los_az"), int(bool(p.get("illuminated"))),
                  p.get("magnitude"), int(bool(p.get("magnitude_est", True))),
                  p["tle_epoch"], now) for p in passes],
            )
    return len(passes)


def invalidate_passes(observer_id: str | None = None,
                      norad_ids: Sequence[int] | None = None,
                      conn: sqlite3.Connection | None = None) -> None:
    c = conn or connect()
    with transaction(c):
        if observer_id and norad_ids:
            placeholders = ",".join("?" * len(norad_ids))
            c.execute(
                f"DELETE FROM passes WHERE observer_id = ? AND norad_id IN ({placeholders})",
                [observer_id, *norad_ids],
            )
        elif observer_id:
            c.execute("DELETE FROM passes WHERE observer_id = ?", (observer_id,))
        else:
            c.execute("DELETE FROM passes")


def stale_pass_objects(observer_id: str,
                       conn: sqlite3.Connection | None = None) -> list[int]:
    """
    NORAD IDs whose cached passes were computed against a superseded TLE.

    This is the cache-invalidation key from the plan: (norad_id, observer,
    tle_epoch). If the epoch moved, the passes must be recomputed.
    """
    c = conn or connect()
    return [r["norad_id"] for r in c.execute(
        """SELECT DISTINCT p.norad_id
           FROM passes p JOIN satellites s USING (norad_id)
           WHERE p.observer_id = ? AND p.tle_epoch != s.epoch_utc""",
        (observer_id,),
    )]


def query_passes(observer_id: str, start_utc: str, end_utc: str,
                 min_elevation: float = 0.0, visible_only: bool = False,
                 category: str | None = None, max_magnitude: float | None = None,
                 norad_id: int | None = None, limit: int = 500,
                 conn: sqlite3.Connection | None = None) -> list[dict[str, Any]]:
    c = conn or connect()
    sql = ["""SELECT p.*, s.name, s.category, s.epoch_utc
              FROM passes p JOIN satellites s USING (norad_id)
              WHERE p.observer_id = ? AND p.los_utc >= ? AND p.aos_utc <= ?
                AND p.max_elevation_deg >= ?"""]
    args: list[Any] = [observer_id, start_utc, end_utc, min_elevation]
    if visible_only:
        sql.append("AND p.illuminated = 1")
    if category:
        sql.append("AND s.category = ?")
        args.append(category)
    if max_magnitude is not None:
        sql.append("AND p.magnitude IS NOT NULL AND p.magnitude <= ?")
        args.append(max_magnitude)
    if norad_id is not None:
        sql.append("AND p.norad_id = ?")
        args.append(norad_id)
    sql.append("ORDER BY p.aos_utc LIMIT ?")
    args.append(limit)
    return [dict(r) for r in c.execute(" ".join(sql), args)]


def passes_computed_at(observer_id: str,
                       conn: sqlite3.Connection | None = None) -> str | None:
    c = conn or connect()
    row = c.execute(
        "SELECT MAX(computed_at) AS t FROM passes WHERE observer_id = ?",
        (observer_id,),
    ).fetchone()
    return row["t"] if row else None
