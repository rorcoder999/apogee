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

# Two separate stamps, because they answer different questions.
#
# `last_attempt` exists so a crash-looping process cannot turn into a retry
# storm against upstream. `last_success` is what freshness is measured
# against, and it is only written when a cycle completed with no errors.
#
# Collapsing these into one stamp is a real bug and was observed on the board:
# a run that was rate-limited partway through recorded itself as the last
# refresh, so after a restart the catalogue looked fresh, the short error
# backoff was forgotten, and an incomplete catalogue sat there for the full
# eight-hour interval.
_LAST_RUN_KEY = "last_refresh_utc"          # last SUCCESSFUL, complete cycle
_LAST_ATTEMPT_KEY = "last_refresh_attempt_utc"
_LAST_RESULT_KEY = "last_refresh_result"

# How soon to try again after a cycle that had errors. Short enough that a
# transient upstream problem heals quickly, long enough not to hammer.
RETRY_AFTER_ERROR_HOURS = 0.5

# Longest single `Event.wait()` the scheduler will issue.
#
# `wait()` converts its timeout to milliseconds for the underlying lock, and
# Windows rejects anything past 2**31 ms -- about 24.8 days -- with
# `OverflowError: timeout value is too large`. That is raised inside the
# refresh thread, which then dies, and the catalogue never refreshes again with
# nothing in the UI to say why. Any `APOGEE_REFRESH_HOURS` above ~595 triggers
# it, which is a perfectly reasonable setting for a station that spends months
# offline in a field.
#
# Waiting in bounded chunks fixes it and costs one no-op wake per hour. It also
# bounds how long a shutdown can block behind a sleeping scheduler.
MAX_SLEEP_SECONDS = 3600.0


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
    # A cycle counts as successful only if nothing errored AND no group was
    # skipped. A partial catalogue that calls itself complete is worse than an
    # obviously stale one, because nothing will go back for the rest.
    failed_groups = result.get("fetch", {}).get("failed_groups", [])
    result["failed_groups"] = failed_groups
    result["ok"] = not result["errors"] and not failed_groups

    now = store.utcnow_iso()
    store.set_meta(_LAST_ATTEMPT_KEY, now)
    if result["ok"]:
        store.set_meta(_LAST_RUN_KEY, now)
    else:
        log.warning("refresh incomplete (errors=%s, failed groups=%s); "
                    "freshness stamp not advanced",
                    result["errors"], failed_groups)
    import json
    store.set_meta(_LAST_RESULT_KEY, json.dumps(result)[:8000])
    return result


def last_refresh() -> datetime | None:
    """When the catalogue was last refreshed *completely*."""
    return store.parse_iso(store.get_meta(_LAST_RUN_KEY))


def last_attempt() -> datetime | None:
    return store.parse_iso(store.get_meta(_LAST_ATTEMPT_KEY))


def needs_refresh() -> bool:
    """
    Is it time to refresh?

    Freshness is measured from the last *complete* cycle, so an interrupted or
    rate-limited run is retried soon rather than being mistaken for success.
    The attempt stamp separately enforces a floor between tries, which is what
    stops a restart loop from becoming a request storm.
    """
    attempted = last_attempt()
    if attempted is not None:
        since_attempt_h = (datetime.now(timezone.utc) - attempted
                           ).total_seconds() / 3600.0
        if since_attempt_h < RETRY_AFTER_ERROR_HOURS:
            return False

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
                # Two reasons to be here: the catalogue is genuinely fresh, or
                # a recent attempt failed and we are inside the retry floor.
                # They need different sleeps, and the second case must NOT be
                # reported as "fresh".
                when = last_refresh()
                attempted = last_attempt()
                now = datetime.now(timezone.utc)
                if when is not None:
                    age_h = (now - when).total_seconds() / 3600.0
                    sleep_h = max(0.05, config.REFRESH_INTERVAL_HOURS - age_h)
                    log.info("catalogue fresh (%.1f h old); next check in %.1f h",
                             age_h, sleep_h)
                else:
                    since_h = ((now - attempted).total_seconds() / 3600.0
                               if attempted else 0.0)
                    sleep_h = max(0.05, RETRY_AFTER_ERROR_HOURS - since_h)
                    log.warning("catalogue has never refreshed completely; "
                                "retrying in %.2f h", sleep_h)
            # Wake early on stop so shutdown is not blocked for hours.
            self._sleep(sleep_h * 3600.0)

    def _sleep(self, seconds: float) -> None:
        """Wait, in chunks no single platform will refuse. See MAX_SLEEP_SECONDS."""
        remaining = max(0.0, float(seconds))
        while remaining > 0.0 and not self._stop.is_set():
            self._stop.wait(min(remaining, MAX_SLEEP_SECONDS))
            remaining -= MAX_SLEEP_SECONDS
