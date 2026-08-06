"""
Background jobs: pass computation.

Pass searching is the expensive thing this board does. Measured on a laptop, a
24-hour sweep of ~13,000 objects takes 44 seconds; on the UNO Q's Cortex-A53
expect several minutes. That is fine for something computed once per catalogue
refresh and then served from SQLite -- but only if it never blocks a request
and never runs twice concurrently.

Work is done in two waves so the UI is useful almost immediately:

    1. **Priority objects** -- stations, visual, amateur, and anything a client
       has explicitly asked about. A few hundred objects, done in seconds.
    2. **Everything else**, incrementally.

Objects whose TLE has not moved since their passes were computed are skipped
entirely, which is what makes a refresh cheap after the first run.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import config
from astro.passes import Observer, find_passes
from catalog import store

log = logging.getLogger("apogee.jobs")

# Categories worth computing first: the objects people actually go outside to
# look at, plus anything with a radio payload a club might listen to.
PRIORITY_CATEGORIES = ("stations", "visual", "amateur", "cubesat", "science",
                       "weather", "navigation")

# Objects per batch. Small enough that a stop request is honoured promptly and
# partial results reach the database early.
BATCH_SIZE = 400


class PassService:
    """
    Owns pass computation for every configured observer.

    Thread-safe and single-flight: concurrent requests to recompute collapse
    into one run.
    """

    def __init__(self, on_progress: Callable[[dict], None] | None = None):
        self._lock = threading.Lock()
        self._running = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._on_progress = on_progress
        self.status: dict[str, Any] = {
            "state": "idle",
            "observer_id": None,
            "done": 0,
            "total": 0,
            "passes": 0,
            "started_utc": None,
            "finished_utc": None,
            "elapsed_s": None,
            "error": None,
        }

    # -- public API ---------------------------------------------------------

    @property
    def is_running(self) -> bool:
        return self._running.is_set()

    def request_recompute(self, observer_id: str = "default",
                          hours: float | None = None, full: bool = False) -> bool:
        """
        Kick off a background recompute. Returns False if one is already going.

        `full=True` recomputes every object regardless of TLE staleness; the
        default only touches objects whose elements have actually moved.
        """
        with self._lock:
            if self._running.is_set():
                return False
            self._stop.clear()
            self._running.set()
            self._thread = threading.Thread(
                target=self._run, args=(observer_id, hours, full),
                name="apogee-passes", daemon=True)
            self._thread.start()
            return True

    def stop(self) -> None:
        self._stop.set()

    def ensure_fresh(self, observer_id: str = "default") -> None:
        """Recompute if the cached passes are stale or the window is running out."""
        if self._running.is_set():
            return
        if self._needs_work(observer_id):
            self.request_recompute(observer_id)

    # -- internals ----------------------------------------------------------

    def _needs_work(self, observer_id: str) -> bool:
        computed_at = store.parse_iso(store.passes_computed_at(observer_id))
        if computed_at is None:
            return True
        # Recompute well before the cached window actually expires, so the
        # schedule view never runs dry while a slow sweep is in flight.
        age_h = (datetime.now(timezone.utc) - computed_at).total_seconds() / 3600.0
        if age_h > max(1.0, config.PASS_SEARCH_HOURS / 4.0):
            return True
        return bool(store.stale_pass_objects(observer_id))

    def _select_objects(self, observer_id: str, full: bool) -> list[Any]:
        """Rows needing work, priority categories first."""
        rows = store.all_satellites()
        if full:
            todo = rows
        else:
            stale = set(store.stale_pass_objects(observer_id))
            have = {r["norad_id"] for r in store.query_passes(
                observer_id, "0000", "9999", limit=10 ** 7)}
            todo = [r for r in rows
                    if r["norad_id"] in stale or r["norad_id"] not in have]

        def rank(row: Any) -> int:
            cat = row["category"] or "other"
            return PRIORITY_CATEGORIES.index(cat) if cat in PRIORITY_CATEGORIES \
                else len(PRIORITY_CATEGORIES)

        todo.sort(key=rank)
        return todo

    def _run(self, observer_id: str, hours: float | None, full: bool) -> None:
        started = time.monotonic()
        self.status.update({"state": "running", "observer_id": observer_id,
                            "done": 0, "total": 0, "passes": 0,
                            "started_utc": store.utcnow_iso(),
                            "finished_utc": None, "error": None})
        try:
            observer_row = store.get_observer(observer_id)
            if observer_row is None:
                raise ValueError(f"unknown observer {observer_id!r}")
            observer = Observer.from_row(observer_row)

            todo = self._select_objects(observer_id, full)
            self.status["total"] = len(todo)
            if not todo:
                log.info("passes for %s already current", observer_id)
                return

            log.info("computing passes for %d objects (observer %s)",
                     len(todo), observer_id)
            window_hours = float(hours if hours is not None
                                 else config.PASS_SEARCH_HOURS)
            start = datetime.now(timezone.utc)
            total_passes = 0

            for offset in range(0, len(todo), BATCH_SIZE):
                if self._stop.is_set():
                    log.info("pass computation stopped after %d objects", offset)
                    self.status["state"] = "stopped"
                    return
                batch = todo[offset:offset + BATCH_SIZE]
                found, _ = find_passes(batch, observer, start=start,
                                       hours=window_hours,
                                       min_elevation_deg=0.0)
                store.replace_passes(observer_id, [r["norad_id"] for r in batch],
                                     found)
                total_passes += len(found)
                self.status.update({"done": min(offset + len(batch), len(todo)),
                                    "passes": total_passes})
                if self._on_progress:
                    try:
                        self._on_progress(dict(self.status))
                    except Exception:  # noqa: BLE001
                        log.exception("pass progress callback failed")

            self.status["state"] = "complete"
            log.info("pass computation done: %d passes for %d objects in %.1f s",
                     total_passes, len(todo), time.monotonic() - started)
        except Exception as exc:  # noqa: BLE001
            log.exception("pass computation failed")
            self.status.update({"state": "error", "error": str(exc)})
        finally:
            self.status["elapsed_s"] = round(time.monotonic() - started, 1)
            self.status["finished_utc"] = store.utcnow_iso()
            self._running.clear()
            if self._on_progress:
                try:
                    self._on_progress(dict(self.status))
                except Exception:  # noqa: BLE001
                    pass


def passes_for_object(norad_id: int, observer_id: str = "default",
                      hours: float | None = None) -> list[dict[str, Any]]:
    """
    Compute one object's passes right now, synchronously.

    Used when a client opens a satellite the background sweep has not reached
    yet. A single object over 48 hours is a few milliseconds, so this is safe
    to do inside a request.
    """
    row = store.get_satellite(norad_id)
    observer_row = store.get_observer(observer_id)
    if row is None or observer_row is None:
        return []
    observer = Observer.from_row(observer_row)
    found, _ = find_passes([row], observer,
                           hours=hours if hours is not None else config.PASS_SEARCH_HOURS,
                           min_elevation_deg=0.0)
    if found:
        store.replace_passes(observer_id, [norad_id], found)
    return found
