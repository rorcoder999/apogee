"""
Close-approach screening between one target and a population of objects.

What this is
------------
A geometric search for the times at which two SGP4-propagated orbits come
within a stated distance of each other. It is the same coarse-to-fine shape as
the pass search: filter cheaply, propagate on a grid, bracket the minima,
refine.

What this is emphatically not
-----------------------------
A conjunction assessment. Real screening uses covariance from the orbit
determination and produces a probability of collision; TLEs carry no
covariance at all, and their own position error is kilometres -- comparable to
or larger than any miss distance worth reporting. A 2 km miss computed here is
consistent with anything from a direct hit to a 10 km clearance.

Every response therefore carries `ACCURACY_NOTE`, and the UI shows it. The
useful questions this can answer are "which objects share this orbit's shell
and phase near it" and "how crowded is the neighbourhood", not "will these
collide".

The filter chain
----------------
1. **Shell overlap** (the classic apogee--perigee filter). Two orbits cannot
   approach unless their radial ranges overlap. Computed from stored mean
   motion and eccentricity, so it costs no propagation at all and removes the
   overwhelming majority of the catalogue for any given target.
2. **Coarse grid.** Survivors are propagated in batches on a shared time grid
   and their separation from the target is measured.
3. **Bracketing.** Local minima below a gate distance are kept. The gate is
   the screening threshold plus the furthest two objects can move relative to
   each other between samples, so no true minimum can hide between grid
   points.
4. **Refinement.** Golden-section search on each bracket, vectorised across
   every bracket of a pair at once.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Sequence

import numpy as np
from sgp4.api import Satrec, SatrecArray

import config
from astro.propagate import WGS84_A, julian_day, to_datetime

log = logging.getLogger("apogee.conjunction")

MU_EARTH = 398_600.4418  # km^3/s^2

ACCURACY_NOTE = (
    "Geometric screening from TLEs. SGP4 position error is roughly 1 km at "
    "epoch and grows 1-3 km/day, and TLEs carry no covariance, so a miss "
    "distance below a few kilometres is not distinguishable from a hit. This "
    "is not a conjunction assessment and must not be used as one -- operators "
    "screen against the owner/operator catalogue with covariance and get a "
    "probability of collision."
)

# Maximum closing speed between two objects in Earth orbit: two LEO satellites
# meeting head-on at roughly 7.7 km/s each. Used to size the coarse gate so a
# true minimum cannot fall between grid samples unseen.
MAX_RELATIVE_SPEED_KMS = 15.6

# Slack on the shell-overlap test. Mean elements are not osculating: J2 makes
# the true radius oscillate about the mean by tens of kilometres over an
# orbit, so a strict comparison of mean perigee and apogee would discard real
# candidates near the edges of the shell.
SHELL_PAD_KM = 50.0

GOLDEN_RATIO = (np.sqrt(5.0) - 1.0) / 2.0
GOLDEN_MAX_ITER = 24
# Refining below a second is false precision against a kilometre-scale
# position error, and the miss distance is flat near the minimum anyway.
REFINE_TOLERANCE_S = 0.5


# --- geometry helpers ------------------------------------------------------


def _radii_km(mean_motion_rev_day: float | None, eccentricity: float
              ) -> tuple[float, float] | None:
    """Geocentric (perigee, apogee) radius in km from mean elements."""
    if not mean_motion_rev_day or mean_motion_rev_day <= 0:
        return None
    n_rad = mean_motion_rev_day * 2.0 * np.pi / 86400.0
    a = (MU_EARTH / n_rad ** 2) ** (1.0 / 3.0)
    return a * (1.0 - eccentricity), a * (1.0 + eccentricity)


def _eccentricity(line2: str) -> float:
    try:
        return float("0." + line2[26:33].strip())
    except (ValueError, IndexError):
        return 0.0


def _get(row: Any, key: str) -> Any:
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return getattr(row, key, None)


def shell_candidates(target_row: Any, rows: Iterable[Any], threshold_km: float,
                     max_candidates: int | None = None
                     ) -> tuple[list[Any], dict[str, Any]]:
    """
    Objects whose radial range overlaps the target's, closest shells first.

    Two orbits whose radial ranges do not overlap can never approach, whatever
    their phasing -- the cheapest possible filter and the only one applied
    before any propagation happens.

    When more objects survive than `max_candidates`, the list is truncated by
    semi-major-axis proximity and the count that was dropped is reported. A
    silently truncated screening would understate the neighbourhood.
    """
    target_mm = _get(target_row, "mean_motion")
    target = _radii_km(target_mm, _eccentricity(_get(target_row, "tle_line2") or ""))
    report: dict[str, Any] = {"considered": 0, "overlapping": 0, "dropped": 0}
    if target is None:
        return [], report

    pad = threshold_km + SHELL_PAD_KM
    t_perigee, t_apogee = target
    target_a = 0.5 * (t_perigee + t_apogee)
    target_id = _get(target_row, "norad_id")

    scored: list[tuple[float, Any]] = []
    for row in rows:
        report["considered"] += 1
        if _get(row, "norad_id") == target_id:
            continue
        radii = _radii_km(_get(row, "mean_motion"),
                          _eccentricity(_get(row, "tle_line2") or ""))
        if radii is None:
            continue
        perigee, apogee = radii
        if perigee > t_apogee + pad or apogee < t_perigee - pad:
            continue
        scored.append((abs(0.5 * (perigee + apogee) - target_a), row))

    report["overlapping"] = len(scored)
    limit = int(max_candidates if max_candidates is not None
                else config.CONJUNCTION_MAX_CANDIDATES)
    if len(scored) > limit:
        scored.sort(key=lambda pair: pair[0])
        report["dropped"] = len(scored) - limit
        scored = scored[:limit]
    return [row for _, row in scored], report


# --- refinement ------------------------------------------------------------


def _pair_separation(sat_a: Satrec, sat_b: Satrec, times_unix: np.ndarray
                     ) -> np.ndarray:
    """Separation in km at each time, with propagation failures as +inf."""
    times = np.atleast_1d(np.asarray(times_unix, dtype=np.float64))
    jd, fr = julian_day(times)
    err_a, r_a, _ = sat_a.sgp4_array(jd, fr)
    err_b, r_b, _ = sat_b.sgp4_array(jd, fr)
    separation = np.linalg.norm(np.asarray(r_a) - np.asarray(r_b), axis=-1)
    bad = (np.asarray(err_a) != 0) | (np.asarray(err_b) != 0)
    return np.where(bad, np.inf, separation)


def _refine_minima(sat_a: Satrec, sat_b: Satrec, t_lo: np.ndarray,
                   t_hi: np.ndarray) -> np.ndarray:
    """
    Golden-section search for the separation minimum on each bracket.

    Separation across a single close approach is unimodal, which is what makes
    this valid. Every bracket for the pair is refined simultaneously.
    """
    a = np.array(t_lo, dtype=np.float64, copy=True)
    b = np.array(t_hi, dtype=np.float64, copy=True)
    c = b - GOLDEN_RATIO * (b - a)
    d = a + GOLDEN_RATIO * (b - a)
    fc = _pair_separation(sat_a, sat_b, c)
    fd = _pair_separation(sat_a, sat_b, d)

    for _ in range(GOLDEN_MAX_ITER):
        if np.all(np.abs(b - a) <= REFINE_TOLERANCE_S):
            break
        take_left = fc < fd
        b = np.where(take_left, d, b)
        a = np.where(take_left, a, c)
        c = b - GOLDEN_RATIO * (b - a)
        d = a + GOLDEN_RATIO * (b - a)
        fc = _pair_separation(sat_a, sat_b, c)
        fd = _pair_separation(sat_a, sat_b, d)

    return 0.5 * (a + b)


def approach_runs(separation: np.ndarray, gate_km: float
                  ) -> list[tuple[int, int, int]]:
    """
    Contiguous stretches below the gate, as (min_index, first, last) per run.

    One entry per *approach event*, not per sample. This is the difference
    between a useful answer and an unusable one, and it was found by running
    the screening against the real catalogue: the ISS shares its orbit with
    docked modules whose element sets are effectively identical, so their
    separation sits at zero for the whole window. Picking every sample that is
    a local minimum returned 2,162 "conjunctions" with Poisk, one per grid
    point, because a flat series makes every point a minimum.

    A run is the right unit. A genuine fast conjunction occupies a handful of
    samples and yields its closest one; a co-orbital pair yields exactly one
    entry covering the whole window, which is the truth about that pair.

    Endpoints are included: an approach whose true minimum lies just outside
    the window still has its best in-window sample at an edge, and dropping it
    would silently shorten the reported window.
    """
    below = np.asarray(separation) < gate_km
    if not np.any(below):
        return []

    # Run boundaries from the transitions of the boolean mask.
    padded = np.concatenate(([False], below, [False]))
    edges = np.diff(padded.astype(np.int8))
    starts = np.flatnonzero(edges == 1)
    ends = np.flatnonzero(edges == -1) - 1

    runs: list[tuple[int, int, int]] = []
    for first, last in zip(starts, ends):
        segment = separation[first:last + 1]
        runs.append((int(first + np.argmin(segment)), int(first), int(last)))
    return runs


# --- the screening ---------------------------------------------------------


def screen(target_row: Any, rows: Sequence[Any], start: datetime | None = None,
           hours: float | None = None, threshold_km: float | None = None,
           step_seconds: float | None = None,
           max_candidates: int | None = None,
           limit: int = 100) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """
    Screen `target_row` against `rows` and return approaches within threshold.

    Returns (approaches, report). Approaches are sorted by miss distance, the
    closest first, because that is the ordering anyone reading this actually
    wants -- chronological order buries the one that matters.
    """
    start = to_datetime(start) if start else datetime.now(timezone.utc)
    hours = float(hours if hours is not None else config.CONJUNCTION_HOURS)
    threshold = float(threshold_km if threshold_km is not None
                      else config.CONJUNCTION_THRESHOLD_KM)
    step = float(step_seconds if step_seconds is not None
                 else config.CONJUNCTION_COARSE_STEP_S)

    t0 = start.timestamp()
    t1 = (start + timedelta(hours=hours)).timestamp()
    n_samples = int(np.ceil((t1 - t0) / step)) + 1
    times = t0 + np.arange(n_samples, dtype=np.float64) * step

    # No true minimum can hide between two samples that are both further away
    # than this, because neither object can move that far relative to the
    # other in half a step.
    gate = threshold + MAX_RELATIVE_SPEED_KMS * step / 2.0

    report: dict[str, Any] = {
        "target_norad_id": _get(target_row, "norad_id"),
        "target_name": _get(target_row, "name"),
        "window_start_utc": _iso(t0),
        "window_end_utc": _iso(t1),
        "threshold_km": threshold,
        "coarse_step_s": step,
        "gate_km": round(gate, 1),
        "samples": n_samples,
        "accuracy_note": ACCURACY_NOTE,
    }

    try:
        target_sat = Satrec.twoline2rv(_get(target_row, "tle_line1"),
                                       _get(target_row, "tle_line2"))
    except Exception as exc:  # noqa: BLE001
        report["error"] = f"target elements unusable: {exc}"
        return [], report

    candidates, filter_report = shell_candidates(target_row, rows, threshold,
                                                 max_candidates)
    report["filter"] = filter_report
    if not candidates:
        report["approaches"] = 0
        return [], report

    jd, fr = julian_day(times)
    err_t, r_target, v_target = target_sat.sgp4_array(jd, fr)
    r_target = np.asarray(r_target)
    target_ok = np.asarray(err_t) == 0
    if not np.any(target_ok):
        report["error"] = "target failed to propagate over the whole window"
        return [], report

    approaches: list[dict[str, Any]] = []
    batch_size = max(1, int(config.CONJUNCTION_BATCH))
    propagated = 0

    for offset in range(0, len(candidates), batch_size):
        batch = candidates[offset:offset + batch_size]
        sats: list[Satrec] = []
        kept: list[Any] = []
        for row in batch:
            try:
                sat = Satrec.twoline2rv(_get(row, "tle_line1"),
                                        _get(row, "tle_line2"))
            except Exception:  # noqa: BLE001 - one bad TLE must not stop the sweep
                continue
            if sat.error != 0:
                continue
            sats.append(sat)
            kept.append(row)
        if not sats:
            continue

        err, r, _ = SatrecArray(sats).sgp4(jd, fr)
        separation = np.linalg.norm(np.asarray(r) - r_target[None, :, :], axis=-1)
        separation = np.where((np.asarray(err) != 0) | (~target_ok)[None, :],
                              np.inf, separation)
        propagated += len(sats)

        for k, row in enumerate(kept):
            runs = approach_runs(separation[k], gate)
            if not runs:
                continue
            idx = np.array([r[0] for r in runs], dtype=np.int64)
            spans = np.array([(r[2] - r[1]) * step for r in runs],
                             dtype=np.float64)

            lo = times[np.maximum(idx - 1, 0)]
            hi = times[np.minimum(idx + 1, n_samples - 1)]
            # A minimum sitting on an endpoint has a degenerate bracket; widen
            # it by one step so the search has something to work with.
            degenerate = hi - lo < step
            lo = np.where(degenerate, lo - step, lo)
            hi = np.where(degenerate, hi + step, hi)

            tca = _refine_minima(target_sat, sats[k], lo, hi)
            miss = _pair_separation(target_sat, sats[k], tca)
            for j in np.flatnonzero(miss <= threshold):
                approaches.append(_approach_record(
                    target_sat, sats[k], row, float(tca[j]), float(miss[j]),
                    float(spans[j]), t1 - t0))

    approaches.sort(key=lambda a: a["miss_distance_km"])
    report["candidates_propagated"] = propagated
    report["approaches"] = len(approaches)
    report["co_orbital"] = sum(1 for a in approaches if a["co_orbital"])
    return approaches[:limit], report


# A pair that stays inside the gate for most of the window is not approaching
# and receding -- it is flying in formation. Docked modules, recently released
# rideshare payloads and the two halves of a deployment all look like this,
# and calling their permanent proximity a "close approach" would bury the real
# conjunctions underneath them.
CO_ORBITAL_WINDOW_FRACTION = 0.9


def _approach_record(target_sat: Satrec, other: Satrec, row: Any,
                     tca_unix: float, miss_km: float, span_s: float,
                     window_s: float) -> dict[str, Any]:
    jd, fr = julian_day(np.array([tca_unix]))
    _, r_a, v_a = target_sat.sgp4_array(jd, fr)
    _, r_b, v_b = other.sgp4_array(jd, fr)
    relative_speed = float(np.linalg.norm(np.asarray(v_a)[0] - np.asarray(v_b)[0]))
    altitude = float(np.linalg.norm(np.asarray(r_a)[0]) - WGS84_A)

    return {
        "norad_id": _get(row, "norad_id"),
        "name": _get(row, "name"),
        "category": _get(row, "category"),
        "object_type": _get(row, "object_type"),
        "tca_utc": _iso(tca_unix),
        "miss_distance_km": round(miss_km, 3),
        "relative_speed_kms": round(relative_speed, 3),
        "altitude_km": round(altitude, 1),
        "proximity_s": int(round(span_s)),
        "co_orbital": bool(window_s > 0
                           and span_s >= CO_ORBITAL_WINDOW_FRACTION * window_s),
        "epoch_utc": _get(row, "epoch_utc"),
    }


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
