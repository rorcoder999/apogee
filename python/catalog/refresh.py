"""
Catalogue refresh orchestration.

Runs the fetch → validate → upsert cycle, on start and then every
`REFRESH_INTERVAL_HOURS`. Failures back off exponentially and never clear the
existing catalogue.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable

import config
from catalog import fetch, store

log = logging.getLogger("apogee.refresh")

_LAST_RUN_KEY = "last_refresh_utc"
_LAST_RESULT_KEY = "last_refresh_result"


def refresh_catalog(force: bool = False) -> dict[str, Any]:
    """
    One full refresh cycle. Safe to call at any time; the fetch layer enforces
    the politeness floor, so an over-eager caller costs nothing upstream.
    """
    started = time.monotonic()
    result: dict[str, Any] = {"started_utc": store.utcnow_iso(), "errors": []}

    # --- orbital elements --------------------------------------------------
    try:
        records, report = fetch.fetch_all_groups(force=force)
        result["fetch"] = report
        if records:
            counts = store.upsert_satellites(records)
            result["upsert"] = counts
            log.info("catalogue: +%d new, %d updated, %d unchanged, %d manoeuvres",
                     counts["inserted"], counts["updated"], counts["unchanged"],
                     counts["manoeuvres"])
            # Apply per-group labels for objects that arrived under the
            # catch-all first in an earlier run.
            labels = [(r["norad_id"], r["category"]) for r in records
                      if r.get("category") and r["category"] != "other"]
            store.assign_categories(labels)
        else:
            result["errors"].append("no valid TLE records returned")
    except Exception as exc:  # noqa: BLE001
        log.exception("element refresh failed")
        result["errors"].append(f"elements: {exc}")

    # --- SATCAT metadata ---------------------------------------------------
    try:
        rows = fetch.fetch_satcat(force=force)
        if rows:
            result["satcat_rows"] = store.upsert_satcat(rows)
    except Exception as exc:  # noqa: BLE001
        log.exception("SATCAT refresh failed")
        result["errors"].append(f"satcat: {exc}")

    # --- transmitters ------------------------------------------------------
    try:
        tx = fetch.fetch_transmitters(force=force)
        if tx:
            result["transmitters"] = store.upsert_transmitters(tx)
    except Exception as exc:  # noqa: BLE001
        log.exception("transmitter refresh failed")
        result["errors"].append(f"transmitters: {exc}")

    result["elapsed_s"] = round(time.monotonic() - started, 2)
    result["ok"] = not result["errors"]
    store.set_meta(_LAST_RUN_KEY, store.utcnow_iso())
    import json
    store.set_meta(_LAST_RESULT_KEY, json.dumps(result)[:8000])
    return result


def last_refresh() -> datetime | None:
    return store.parse_iso(store.get_meta(_LAST_RUN_KEY))


def needs_refresh() -> bool:
    when = last_refresh()
    if when is None:
        return True
    age_h = (datetime.now(timezone.utc) - when).total_seconds() / 3600.0
    return age_h >= config.REFRESH_INTERVAL_HOURS


class RefreshScheduler:
    """
    Background refresh loop.

    Exponential backoff on failure, capped, so a night-long upstream outage
    does not turn into a retry storm.
    """

    def __init__(self, on_complete: Callable[[dict], None] | None = None):
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._on_complete = on_complete
        self.last_result: dict[str, Any] | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="apogee-refresh",
                                        daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        backoff_h = 0.25
        while not self._stop.is_set():
            if needs_refresh():
                try:
                    result = refresh_catalog()
                except Exception as exc:  # noqa: BLE001
                    log.exception("refresh cycle crashed")
                    result = {"ok": False, "errors": [str(exc)]}
                self.last_result = result
                if self._on_complete:
                    try:
                        self._on_complete(result)
                    except Exception:  # noqa: BLE001
                        log.exception("refresh callback failed")
                if result.get("ok"):
                    backoff_h = 0.25
                    sleep_h = config.REFRESH_INTERVAL_HOURS
                else:
                    backoff_h = min(backoff_h * 2, config.REFRESH_INTERVAL_HOURS)
                    sleep_h = backoff_h
                    log.warning("refresh had errors; retrying in %.2f h", sleep_h)
            else:
                when = last_refresh()
                assert when is not None
                age_h = (datetime.now(timezone.utc) - when).total_seconds() / 3600.0
                sleep_h = max(0.05, config.REFRESH_INTERVAL_HOURS - age_h)
                log.info("catalogue fresh (%.1f h old); next check in %.1f h",
                         age_h, sleep_h)
            # Wake early on stop so shutdown is not blocked for hours.
            self._stop.wait(sleep_h * 3600.0)
