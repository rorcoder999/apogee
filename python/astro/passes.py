"""
Pass prediction: AOS / TCA / LOS search and refinement.

Coarse-to-fine, never brute force:

    1. Sample elevation on a grid whose spacing is chosen per orbital regime.
    2. Detect sign changes across the 0 deg horizon to bracket AOS and LOS.
    3. Bisect each bracket to +/-1 s.
    4. Golden-section search between them for time of closest approach.

Steps 3 and 4 run vectorised across *all* brackets of a satellite at once, so
refinement costs a fixed number of array operations regardless of how many
passes the window contains.

AOS and LOS are reported at the geometric 0 deg horizon, which is the
convention n2yo uses. Passes are then filtered by their maximum elevation.
Refraction is not applied: it lifts a body at the horizon by about 0.57 deg,
but real horizons have buildings and trees in them, so a refraction correction
would imply a precision the observing situation does not have.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Sequence

import numpy as np
from sgp4.api import Satrec, SatrecArray

import config
from astro import illumination
from astro.propagate import (
    WGS84_A,
    above_horizon_mask,
    build_satrecs,
    elevation_only,
    gmst_from_jd,
    julian_day,
    observer_ecef,
    orbit_reachability_mask,
    teme_to_itrf,
    topocentric,
    to_datetime,
)

log = logging.getLogger("apogee.passes")

MU_EARTH = 398_600.4418  # km^3/s^2

# Refinement precision. 1 s is well inside SGP4's own error at any realistic
# TLE age, so refining further would be false precision.
BISECTION_TOLERANCE_S = 0.5
BISECTION_MAX_ITER = 24
GOLDEN_MAX_ITER = 22
GOLDEN_RATIO = (np.sqrt(5.0) - 1.0) / 2.0

# Samples taken across each pass to decide illumination and peak brightness.
ILLUMINATION_SAMPLES = 9


@dataclass
class Observer:
    id: str
    name: str
    lat_deg: float
    lon_deg: float
    alt_m: float = 0.0
    _ecef: np.ndarray | None = field(default=None, repr=False, compare=False)

    @property
    def ecef(self) -> np.ndarray:
        if self._ecef is None:
            self._ecef = observer_ecef(self.lat_deg, self.lon_deg, self.alt_m)
        return self._ecef

    @property
    def unit(self) -> np.ndarray:
        return self.ecef / np.linalg.norm(self.ecef)

    @classmethod
    def from_row(cls, row: Any) -> "Observer":
        get = (lambda k: row[k]) if hasattr(row, "keys") else (lambda k: getattr(row, k))
        return cls(str(get("id")), str(get("name")), float(get("lat_deg")),
                   float(get("lon_deg")), float(get("alt_m") or 0.0))


def orbit_geometry(mean_motion_rev_day: float, eccentricity: float
                   ) -> tuple[float, float, float]:
    """(period_seconds, perigee_altitude_km, apogee_altitude_km) from elements."""
    n_rad = mean_motion_rev_day * 2.0 * np.pi / 86400.0
    if n_rad <= 0:
        return 0.0, 0.0, 0.0
    a = (MU_EARTH / n_rad ** 2) ** (1.0 / 3.0)
    return (2.0 * np.pi / n_rad,
            a * (1.0 - eccentricity) - WGS84_A,
            a * (1.0 + eccentricity) - WGS84_A)


def coarse_step_seconds(period_s: float, perigee_alt_km: float) -> float:
    """
    Grid spacing for the coarse scan.

    Keyed on perigee altitude first, because that is what sets the maximum
    angular rate: a Molniya orbit has a 12-hour period but screams through
    perigee at nearly 10 km/s, and sampling it on a period-derived grid would
    step straight over the pass. Only orbits that cannot come close get the
    cheap wide spacing.
    """
    if perigee_alt_km < 2000.0:
        return 30.0
    if period_s < 20 * 3600.0:
        return 120.0
    return 300.0


# --- single-satellite refinement ------------------------------------------


def _elevations(sat: Satrec, times_unix: np.ndarray, obs: Observer) -> np.ndarray:
    """Elevation in degrees for one satellite over an arbitrary time array."""
    times = np.atleast_1d(np.asarray(times_unix, dtype=np.float64))
    jd, fr = julian_day(times)
    err, r, _ = sat.sgp4_array(jd, fr)
    r_itrf, _ = teme_to_itrf(np.asarray(r), gmst_from_jd(jd, fr))
    el = elevation_only(r_itrf, obs.ecef, obs.lat_deg, obs.lon_deg)
    # A propagation failure must never masquerade as a satellite below the
    # horizon that then brackets a spurious crossing.
    return np.where(np.asarray(err) == 0, el, np.nan)


def _bisect_crossings(sat: Satrec, obs: Observer, t_below: np.ndarray,
                      t_above: np.ndarray) -> np.ndarray:
    """
    Refine horizon crossings to BISECTION_TOLERANCE_S.

    `t_below` and `t_above` are matched arrays bracketing an elevation sign
    change; every bracket is bisected simultaneously.
    """
    lo = np.array(t_below, dtype=np.float64, copy=True)
    hi = np.array(t_above, dtype=np.float64, copy=True)
    for _ in range(BISECTION_MAX_ITER):
        if np.all(np.abs(hi - lo) <= BISECTION_TOLERANCE_S):
            break
        mid = 0.5 * (lo + hi)
        el_mid = _elevations(sat, mid, obs)
        # NaN (propagation error) collapses the bracket towards `hi` rather
        # than producing a bogus crossing time.
        positive = np.nan_to_num(el_mid, nan=1.0) > 0.0
        lo = np.where(positive, lo, mid)
        hi = np.where(positive, hi, mid)
    return 0.5 * (lo + hi)


def _golden_max(sat: Satrec, obs: Observer, t_lo: np.ndarray,
                t_hi: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """
    Golden-section search for peak elevation on each [t_lo, t_hi] interval.

    Elevation across a single pass is unimodal, which is what makes this
    valid; it converges on the interior maximum without needing derivatives.
    """
    a = np.array(t_lo, dtype=np.float64, copy=True)
    b = np.array(t_hi, dtype=np.float64, copy=True)
    c = b - GOLDEN_RATIO * (b - a)
    d = a + GOLDEN_RATIO * (b - a)
    fc = _elevations(sat, c, obs)
    fd = _elevations(sat, d, obs)

    for _ in range(GOLDEN_MAX_ITER):
        if np.all(np.abs(b - a) <= BISECTION_TOLERANCE_S):
            break
        take_left = np.nan_to_num(fc, nan=-90.0) > np.nan_to_num(fd, nan=-90.0)
        b = np.where(take_left, d, b)
        a = np.where(take_left, a, c)
        c = b - GOLDEN_RATIO * (b - a)
        d = a + GOLDEN_RATIO * (b - a)
        fc = _elevations(sat, c, obs)
        fd = _elevations(sat, d, obs)

    t_peak = 0.5 * (a + b)
    return t_peak, _elevations(sat, t_peak, obs)


def _find_brackets(el: np.ndarray, times: np.ndarray
                   ) -> list[tuple[float, float, float, float]]:
    """
    Pair rising and falling horizon crossings into passes.

    Returns (t_before_aos, t_after_aos, t_before_los, t_after_los) brackets.
    A pass already under way at the start of the window, or still running at
    the end, is dropped -- the caller pads the window so nothing of interest
    lands on a boundary.
    """
    above = np.nan_to_num(el, nan=-90.0) > 0.0
    if not np.any(above):
        return []

    transitions = np.diff(above.astype(np.int8))
    rise_idx = np.flatnonzero(transitions == 1)
    fall_idx = np.flatnonzero(transitions == -1)

    brackets: list[tuple[float, float, float, float]] = []
    for r in rise_idx:
        later = fall_idx[fall_idx > r]
        if later.size == 0:
            continue  # still up at the end of the window
        f = later[0]
        brackets.append((float(times[r]), float(times[r + 1]),
                         float(times[f]), float(times[f + 1])))
    return brackets


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def passes_for_satellite(sat: Satrec, meta: dict[str, Any], obs: Observer,
                         times: np.ndarray, min_elevation_deg: float,
                         std_mag: float | None, mag_is_estimate: bool
                         ) -> list[dict[str, Any]]:
    """Full coarse-to-fine search for one satellite on a prepared time grid."""
    el = _elevations(sat, times, obs)
    brackets = _find_brackets(el, times)
    if not brackets:
        return []

    b = np.array(brackets, dtype=np.float64)
    aos = _bisect_crossings(sat, obs, b[:, 0], b[:, 1])
    los = _bisect_crossings(sat, obs, b[:, 3], b[:, 2])
    tca, max_el = _golden_max(sat, obs, aos, los)

    keep = np.nan_to_num(max_el, nan=-90.0) >= min_elevation_deg
    if not np.any(keep):
        return []
    aos, los, tca, max_el = aos[keep], los[keep], tca[keep], max_el[keep]

    # Look angles at the three named instants, in one propagation call.
    stacked = np.concatenate([aos, tca, los])
    jd, fr = julian_day(stacked)
    err, r, v = sat.sgp4_array(jd, fr)
    r_itrf, v_itrf = teme_to_itrf(np.asarray(r), gmst_from_jd(jd, fr),
                                  np.asarray(v))
    look = topocentric(r_itrf, obs.ecef, obs.lat_deg, obs.lon_deg, v_itrf)
    n = len(aos)
    az_aos, az_tca, az_los = (look["az_deg"][:n], look["az_deg"][n:2 * n],
                              look["az_deg"][2 * n:])

    lit, magnitude = _pass_illumination(sat, obs, aos, los, std_mag)

    out: list[dict[str, Any]] = []
    for i in range(n):
        out.append({
            "norad_id": meta["norad_id"],
            "name": meta.get("name"),
            "category": meta.get("category"),
            "aos_utc": _iso(aos[i]),
            "tca_utc": _iso(tca[i]),
            "los_utc": _iso(los[i]),
            "duration_s": int(round(float(los[i] - aos[i]))),
            "max_elevation_deg": round(float(max_el[i]), 2),
            "aos_az": round(float(az_aos[i]), 1),
            "tca_az": round(float(az_tca[i]), 1),
            "los_az": round(float(az_los[i]), 1),
            "illuminated": bool(lit[i]),
            "magnitude": (None if magnitude[i] is None
                          else round(float(magnitude[i]), 1)),
            "magnitude_est": mag_is_estimate,
            "tle_epoch": meta.get("epoch_utc"),
        })
    return out


def _pass_illumination(sat: Satrec, obs: Observer, aos: np.ndarray,
                       los: np.ndarray, std_mag: float | None
                       ) -> tuple[np.ndarray, list[float | None]]:
    """
    Decide observability and peak brightness by sampling across each pass.

    Evaluating only at closest approach is not good enough: a satellite
    routinely enters Earth's shadow partway through a pass, so the instant of
    maximum elevation and the instant of best visibility are often different
    moments.
    """
    n = len(aos)
    fractions = np.linspace(0.0, 1.0, ILLUMINATION_SAMPLES)
    sample_times = (aos[:, None] + (los - aos)[:, None] * fractions[None, :])
    flat = sample_times.ravel()

    jd, fr = julian_day(flat)
    err, r, _ = sat.sgp4_array(jd, fr)
    gmst = gmst_from_jd(jd, fr)
    r_itrf, _ = teme_to_itrf(np.asarray(r), gmst)

    r_sun_itrf = illumination.sun_vector_itrf(flat)
    sat_lit = illumination.is_sunlit(r_itrf, r_sun_itrf)

    # Observer darkness, from the same sun vectors.
    sun_el = elevation_only(r_sun_itrf, obs.ecef, obs.lat_deg, obs.lon_deg)
    dark = sun_el < config.DARKNESS_SUN_ELEVATION_DEG

    look = topocentric(r_itrf, obs.ecef, obs.lat_deg, obs.lon_deg)
    above = look["el_deg"] > 0.0

    valid = above & (np.asarray(err) == 0)
    # Naked-eye visibility needs all three: satellite lit, sky dark, above the
    # horizon.
    observable = (sat_lit & dark & valid).reshape(n, ILLUMINATION_SAMPLES)
    any_observable = observable.any(axis=1)

    magnitudes: list[float | None] = [None] * n
    if std_mag is not None:
        phase = illumination.phase_angle_deg(r_itrf, r_sun_itrf, obs.ecef)
        mags = illumination.apparent_magnitude(std_mag, look["range_km"], phase)
        mags = mags.reshape(n, ILLUMINATION_SAMPLES)
        # Brightness is a property of the satellite and the geometry, not of
        # whether the observer's sky happens to be dark. Reporting it for
        # daylight passes too lets the UI say "mag 1.2, but the sun is up"
        # rather than a bare blank, and it is what a radio operator or a
        # daylight-ISS chaser actually wants to know. The `illuminated` flag
        # carries the naked-eye verdict separately.
        lit_and_up = (sat_lit & valid).reshape(n, ILLUMINATION_SAMPLES)
        masked = np.where(lit_and_up, mags, np.inf)
        best = masked.min(axis=1)
        for i in range(n):
            if np.isfinite(best[i]):
                magnitudes[i] = float(best[i])
    return any_observable, magnitudes


# --- catalogue-wide search -------------------------------------------------


def find_passes(rows: Sequence[Any], observer: Observer,
                start: datetime | None = None, hours: float | None = None,
                min_elevation_deg: float | None = None,
                progress: Any = None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """
    Search every supplied catalogue row for passes over `observer`.

    Returns (passes, report). Rows are anything with tle_line1/tle_line2 and
    the usual metadata -- sqlite3.Row works directly.
    """
    start = to_datetime(start) if start else datetime.now(timezone.utc)
    hours = float(hours if hours is not None else config.PASS_SEARCH_HOURS)
    min_el = float(min_elevation_deg if min_elevation_deg is not None
                   else config.PASS_MIN_ELEVATION_DEG)

    # Pad backwards so a pass already under way has its true AOS inside the
    # window rather than clipped against the boundary.
    window_start = start - timedelta(minutes=30)
    window_end = start + timedelta(hours=hours)
    t0, t1 = window_start.timestamp(), window_end.timestamp()

    sat_array, ids, meta = build_satrecs(rows)
    report: dict[str, Any] = {
        "objects_supplied": len(list(rows)) if hasattr(rows, "__len__") else None,
        "objects_propagated": len(meta),
        "window_start": _iso(t0),
        "window_end": _iso(t1),
        "min_elevation_deg": min_el,
    }
    if not meta:
        return [], report

    # Geometric pre-filter: orbits that can never reach this latitude.
    inclinations, apogees, perigees, periods = [], [], [], []
    satrecs = [Satrec.twoline2rv(_get(row, "tle_line1"), _get(row, "tle_line2"))
               for row in rows if _get(row, "tle_line1")]
    for sat in satrecs:
        mm_rev_day = sat.no_kozai * 1440.0 / (2.0 * np.pi)
        period_s, perigee, apogee = orbit_geometry(mm_rev_day, sat.ecco)
        inclinations.append(np.degrees(sat.inclo))
        apogees.append(apogee)
        perigees.append(perigee)
        periods.append(period_s)

    inclinations = np.array(inclinations)
    apogees = np.array(apogees)
    reachable = orbit_reachability_mask(inclinations, apogees, observer.lat_deg)
    report["objects_reachable"] = int(reachable.sum())
    report["objects_skipped_geometry"] = int((~reachable).sum())

    all_passes: list[dict[str, Any]] = []
    row_list = list(rows)
    checked = 0

    for idx, sat in enumerate(satrecs):
        if not reachable[idx]:
            continue
        step = coarse_step_seconds(periods[idx], perigees[idx])
        n_samples = int(np.ceil((t1 - t0) / step)) + 1
        times = t0 + np.arange(n_samples, dtype=np.float64) * step

        m = meta[idx] if idx < len(meta) else {"norad_id": int(ids[idx])}
        row = row_list[idx]
        std_mag, is_est = illumination.standard_magnitude(
            m["norad_id"], m.get("name"), _get(row, "rcs_m2"))

        try:
            found = passes_for_satellite(sat, m, observer, times, min_el,
                                         std_mag, is_est)
        except Exception as exc:  # noqa: BLE001 - one object must not stop the sweep
            log.warning("pass search failed for %s: %s", m.get("norad_id"), exc)
            continue
        all_passes.extend(found)
        checked += 1
        if progress and checked % 250 == 0:
            progress(checked, report["objects_reachable"], len(all_passes))

    all_passes.sort(key=lambda p: p["aos_utc"])
    report["passes_found"] = len(all_passes)
    return all_passes, report


def _get(row: Any, key: str) -> Any:
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return getattr(row, key, None)


# --- live look angles (used by the server and the LED matrix) -------------


def current_look(rows: Sequence[Any], observer: Observer,
                 when: datetime | None = None) -> list[dict[str, Any]]:
    """
    Az/el/range/range-rate right now for every supplied object.

    Applies the horizon pre-filter before the topocentric maths, which is what
    makes this cheap enough to run at a few hertz over the whole catalogue.
    """
    when = to_datetime(when) if when else datetime.now(timezone.utc)
    sat_array, ids, meta = build_satrecs(rows)
    if not meta:
        return []

    times = np.array([when.timestamp()])
    jd, fr = julian_day(times)
    err, r, v = sat_array.sgp4(jd, fr)
    gmst = gmst_from_jd(jd, fr)
    r_itrf, v_itrf = teme_to_itrf(r, gmst, v)

    # (nsat, 1, 3) -> (nsat, 3)
    r_now, v_now = r_itrf[:, 0, :], v_itrf[:, 0, :]
    ok = err[:, 0] == 0

    visible = above_horizon_mask(r_now, observer.ecef) & ok
    if not np.any(visible):
        return []

    idx = np.flatnonzero(visible)
    look = topocentric(r_now[idx], observer.ecef, observer.lat_deg,
                       observer.lon_deg, v_now[idx])
    r_sun = illumination.sun_vector_itrf(times)[0]
    lit = illumination.is_sunlit(r_now[idx], r_sun)

    out = []
    for k, i in enumerate(idx):
        if look["el_deg"][k] < 0:
            continue
        out.append({
            "norad_id": int(ids[i]),
            "name": meta[i].get("name"),
            "category": meta[i].get("category"),
            "az_deg": round(float(look["az_deg"][k]), 2),
            "el_deg": round(float(look["el_deg"][k]), 2),
            "range_km": round(float(look["range_km"][k]), 1),
            "range_rate_kms": round(float(look["range_rate_kms"][k]), 4),
            "sunlit": bool(lit[k]),
        })
    out.sort(key=lambda d: -d["el_deg"])
    return out
