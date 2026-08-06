"""
Vectorised SGP4 propagation and coordinate transforms.

Everything here works on whole arrays. There is deliberately no code path that
loops over the catalogue in Python -- at 11,000 objects the interpreter
overhead alone dwarfs the orbital mechanics.

Frames
------
SGP4 emits TEME (True Equator, Mean Equinox) of date. To get ground
coordinates we rotate TEME → PEF by Greenwich Mean Sidereal Time (the IAU-1982
expression, which is the one TEME is defined against -- using the newer ERA
here is a real, ~0.1 arcsecond-per-decade error), then treat PEF as ITRF.

Error budget for what this module deliberately omits:

* **Polar motion** (PEF → ITRF) is under 0.5 arcsec, which is < 15 m at the
  Earth's surface and under 0.001 deg of azimuth for a LEO pass. Skyfield
  applies it; we do not, because it needs an IERS table that must be
  downloaded and kept current -- a network dependency this project explicitly
  refuses to take on for 15 m.
* **UT1-UTC** (|DUT1| < 0.9 s) shifts Earth rotation by up to 0.004 deg,
  i.e. ~415 m of longitude at the equator. Its effect on *pass timing* is
  ~0.05 s because the satellite moves 7.7 km/s while the ground moves 0.46
  km/s. Irrelevant to the stated exit criterion; relevant to sub-km ground
  track claims, which is why the API labels ground track accuracy accordingly.

Both are far smaller than SGP4's own error, which is roughly 1 km at epoch and
grows by 1-3 km/day. That is the number that actually matters, and it is
surfaced in the UI as TLE age.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Iterable, Sequence

import numpy as np
from sgp4.api import SatrecArray, Satrec

log = logging.getLogger("apogee.propagate")

# WGS-84
WGS84_A = 6378.137            # semi-major axis, km
WGS84_F = 1.0 / 298.257223563
WGS84_B = WGS84_A * (1.0 - WGS84_F)
WGS84_E2 = WGS84_F * (2.0 - WGS84_F)
EARTH_ROTATION_RATE = 7.292115146706979e-5  # rad/s

JD_UNIX_EPOCH = 2440587.5
SECONDS_PER_DAY = 86400.0


# --- time ------------------------------------------------------------------


def to_datetime(value: datetime | float | str) -> datetime:
    """Coerce to an aware UTC datetime. Naive input is assumed to be UTC."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    text = str(value).strip().replace("Z", "+00:00")
    dt = datetime.fromisoformat(text)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def julian_day(times: Sequence[datetime] | np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """
    Split Julian dates into (whole day, fraction).

    sgp4 wants the split so that the day number's magnitude does not eat the
    fraction's precision -- passing jd=2.4605e6 as a single float costs about
    0.4 ms of resolution, which is 3 m of along-track position.
    """
    if isinstance(times, np.ndarray) and times.dtype.kind == "f":
        unix = times.astype(np.float64)
    else:
        unix = np.array([to_datetime(t).timestamp() for t in times], dtype=np.float64)
    days = np.floor(unix / SECONDS_PER_DAY)
    frac = (unix - days * SECONDS_PER_DAY) / SECONDS_PER_DAY
    return JD_UNIX_EPOCH + days, frac


def unix_range(start: datetime, end: datetime, step_seconds: float) -> np.ndarray:
    """Uniform sample grid as Unix seconds, inclusive of both ends."""
    t0, t1 = to_datetime(start).timestamp(), to_datetime(end).timestamp()
    n = max(2, int(np.ceil((t1 - t0) / step_seconds)) + 1)
    return t0 + np.arange(n, dtype=np.float64) * step_seconds


def gmst_from_jd(jd: np.ndarray, fr: np.ndarray) -> np.ndarray:
    """
    Greenwich Mean Sidereal Time, radians, IAU-1982 expression.

    This is the sidereal angle TEME is referenced to. Evaluated at UTC rather
    than UT1; see the module docstring for why that is acceptable here.
    """
    tut1 = ((jd - 2451545.0) + fr) / 36525.0
    seconds = (67310.54841
               + (876600.0 * 3600.0 + 8640184.812866) * tut1
               + 0.093104 * tut1 ** 2
               - 6.2e-6 * tut1 ** 3)
    # 1 second of time = 1/240 degree of rotation.
    degrees = np.mod(seconds / 240.0, 360.0)
    return np.radians(degrees)


# --- satrec construction ---------------------------------------------------


def build_satrecs(rows: Iterable[Any]) -> tuple[SatrecArray, np.ndarray, list[dict]]:
    """
    Build a SatrecArray from catalogue rows (anything with tle_line1/2/norad_id).

    Returns (array, norad_ids, metadata). Rows that SGP4 refuses outright are
    dropped and logged -- validation already ran at fetch time, so this should
    be empty in practice, and if it is not that is worth knowing about.
    """
    satrecs: list[Satrec] = []
    ids: list[int] = []
    meta: list[dict] = []
    for row in rows:
        get = row.__getitem__ if hasattr(row, "keys") else lambda k, r=row: getattr(r, k)
        try:
            l1, l2 = get("tle_line1"), get("tle_line2")
            sat = Satrec.twoline2rv(l1, l2)
        except Exception as exc:  # noqa: BLE001
            log.warning("satrec build failed for %s: %s",
                        _safe(row, "norad_id"), exc)
            continue
        if sat.error != 0:
            log.warning("satrec %s reports error %d at init",
                        _safe(row, "norad_id"), sat.error)
            continue
        satrecs.append(sat)
        ids.append(int(get("norad_id")))
        meta.append({
            "norad_id": int(get("norad_id")),
            "name": _safe(row, "name") or f"OBJECT {get('norad_id')}",
            "category": _safe(row, "category"),
            "epoch_utc": _safe(row, "epoch_utc"),
            "intl_designator": _safe(row, "intl_designator"),
            "rcs_m2": _safe(row, "rcs_m2"),
            "decay_date": _safe(row, "decay_date"),
        })
    if not satrecs:
        return SatrecArray([]), np.array([], dtype=np.int64), []
    return SatrecArray(satrecs), np.array(ids, dtype=np.int64), meta


def _safe(row: Any, key: str) -> Any:
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return getattr(row, key, None)


# --- propagation -----------------------------------------------------------


def propagate(sat_array: SatrecArray, times_unix: np.ndarray
              ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """
    Propagate every satellite over every time.

    Returns (error_code, r_teme, v_teme) with shapes (nsat, ntime) and
    (nsat, ntime, 3). Positions are km, velocities km/s.
    """
    jd, fr = julian_day(times_unix)
    err, r, v = sat_array.sgp4(jd, fr)
    return err, r, v


def teme_to_itrf(r_teme: np.ndarray, gmst: np.ndarray,
                 v_teme: np.ndarray | None = None
                 ) -> tuple[np.ndarray, np.ndarray | None]:
    """
    Rotate TEME → ITRF (strictly PEF; see module docstring).

    `gmst` broadcasts against the time axis of `r_teme`, so a (nsat, ntime, 3)
    array pairs with a (ntime,) angle array.
    """
    cos_g = np.cos(gmst)
    sin_g = np.sin(gmst)
    x, y, z = r_teme[..., 0], r_teme[..., 1], r_teme[..., 2]
    r_itrf = np.empty_like(r_teme)
    r_itrf[..., 0] = cos_g * x + sin_g * y
    r_itrf[..., 1] = -sin_g * x + cos_g * y
    r_itrf[..., 2] = z

    if v_teme is None:
        return r_itrf, None

    vx, vy, vz = v_teme[..., 0], v_teme[..., 1], v_teme[..., 2]
    v_itrf = np.empty_like(v_teme)
    v_itrf[..., 0] = cos_g * vx + sin_g * vy
    v_itrf[..., 1] = -sin_g * vx + cos_g * vy
    v_itrf[..., 2] = vz
    # Subtract the frame's own rotation: omega x r, with omega along +Z.
    v_itrf[..., 0] += EARTH_ROTATION_RATE * r_itrf[..., 1]
    v_itrf[..., 1] -= EARTH_ROTATION_RATE * r_itrf[..., 0]
    return r_itrf, v_itrf


def itrf_to_geodetic(r_itrf: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """
    ITRF → WGS-84 geodetic (lat deg, lon deg, altitude km).

    Bowring's method, one Newton refinement. Sub-millimetre for any altitude
    a satellite occupies, and fully vectorised -- the iterative textbook
    formulation would need a Python loop.
    """
    x, y, z = r_itrf[..., 0], r_itrf[..., 1], r_itrf[..., 2]
    lon = np.arctan2(y, x)
    p = np.hypot(x, y)

    ep2 = (WGS84_A ** 2 - WGS84_B ** 2) / WGS84_B ** 2
    theta = np.arctan2(z * WGS84_A, p * WGS84_B)
    lat = np.arctan2(z + ep2 * WGS84_B * np.sin(theta) ** 3,
                     p - WGS84_E2 * WGS84_A * np.cos(theta) ** 3)

    sin_lat = np.sin(lat)
    n = WGS84_A / np.sqrt(1.0 - WGS84_E2 * sin_lat ** 2)
    # Near the poles p -> 0 and the p/cos(lat) form blows up; use the polar
    # expression there instead.
    with np.errstate(divide="ignore", invalid="ignore"):
        alt = p / np.cos(lat) - n
    polar = np.abs(np.cos(lat)) < 1e-9
    if np.any(polar):
        alt = np.where(polar, np.abs(z) - WGS84_B, alt)

    return np.degrees(lat), np.degrees(np.mod(lon + np.pi, 2 * np.pi) - np.pi), alt


def observer_ecef(lat_deg: float, lon_deg: float, alt_m: float = 0.0) -> np.ndarray:
    """Geodetic observer → ITRF position vector, km."""
    lat = np.radians(lat_deg)
    lon = np.radians(lon_deg)
    alt_km = alt_m / 1000.0
    n = WGS84_A / np.sqrt(1.0 - WGS84_E2 * np.sin(lat) ** 2)
    return np.array([
        (n + alt_km) * np.cos(lat) * np.cos(lon),
        (n + alt_km) * np.cos(lat) * np.sin(lon),
        (n * (1.0 - WGS84_E2) + alt_km) * np.sin(lat),
    ])


def topocentric(r_itrf: np.ndarray, obs_ecef: np.ndarray,
                lat_deg: float, lon_deg: float,
                v_itrf: np.ndarray | None = None) -> dict[str, np.ndarray]:
    """
    Topocentric look angles from an observer fixed in ITRF.

    Returns az/el in degrees, range in km, and range_rate in km/s when
    velocities are supplied. Azimuth is measured from true north, clockwise.
    """
    lat, lon = np.radians(lat_deg), np.radians(lon_deg)
    sin_lat, cos_lat = np.sin(lat), np.cos(lat)
    sin_lon, cos_lon = np.sin(lon), np.cos(lon)

    rho = r_itrf - obs_ecef
    rx, ry, rz = rho[..., 0], rho[..., 1], rho[..., 2]

    # SEZ: south, east, zenith.
    south = sin_lat * cos_lon * rx + sin_lat * sin_lon * ry - cos_lat * rz
    east = -sin_lon * rx + cos_lon * ry
    zenith = cos_lat * cos_lon * rx + cos_lat * sin_lon * ry + sin_lat * rz

    rng = np.sqrt(rx * rx + ry * ry + rz * rz)
    with np.errstate(divide="ignore", invalid="ignore"):
        elevation = np.degrees(np.arcsin(np.clip(zenith / rng, -1.0, 1.0)))
    azimuth = np.degrees(np.arctan2(east, -south)) % 360.0

    out = {"az_deg": azimuth, "el_deg": elevation, "range_km": rng}

    if v_itrf is not None:
        # Observer is stationary in ITRF, so relative velocity is the
        # satellite's ITRF velocity.
        with np.errstate(divide="ignore", invalid="ignore"):
            out["range_rate_kms"] = (
                (rx * v_itrf[..., 0] + ry * v_itrf[..., 1] + rz * v_itrf[..., 2]) / rng
            )
    return out


def elevation_only(r_itrf: np.ndarray, obs_ecef: np.ndarray,
                   lat_deg: float, lon_deg: float) -> np.ndarray:
    """
    Elevation in degrees, skipping azimuth and range-rate work.

    The coarse pass scan evaluates this tens of millions of times, so it is
    worth not computing three quantities we are going to throw away.
    """
    lat, lon = np.radians(lat_deg), np.radians(lon_deg)
    rho = r_itrf - obs_ecef
    rx, ry, rz = rho[..., 0], rho[..., 1], rho[..., 2]
    zenith = (np.cos(lat) * np.cos(lon) * rx
              + np.cos(lat) * np.sin(lon) * ry
              + np.sin(lat) * rz)
    rng = np.sqrt(rx * rx + ry * ry + rz * rz)
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.degrees(np.arcsin(np.clip(zenith / rng, -1.0, 1.0)))


# --- the cheap trick -------------------------------------------------------


# Angular slack applied to the horizon pre-filter. It must exceed the angle
# between the geodetic zenith (which real elevation is measured against) and
# the geocentric radius vector (which the cheap filter uses). That deflection
# peaks at about 0.19 deg near 45 deg latitude, so 0.5 deg is a comfortable
# margin without materially weakening the filter.
HORIZON_FILTER_MARGIN_DEG = 0.5


def above_horizon_mask(r_itrf: np.ndarray, obs_ecef: np.ndarray,
                       margin_deg: float = HORIZON_FILTER_MARGIN_DEG) -> np.ndarray:
    """
    Geometric horizon pre-filter.

    A satellite at geocentric radius r is above an observer's *geocentric*
    horizon only if the angle between their geocentric unit vectors is less
    than acos(R_obs / r). One dot product per satellite, no arccos, no
    subtraction of the observer vector -- it drops ~11k objects to a few
    hundred before any expensive topocentric work happens.

    The result must be a strict superset of the true visible set, because
    anything dropped here is never propagated further and would simply vanish
    from the sky. Two effects threaten that, and both are handled:

    * True elevation is measured from the **geodetic** zenith, which is tilted
      from the geocentric radius by up to 0.19 deg. `margin_deg` covers it.
    * The observer's geocentric radius varies from 6357 km at the poles to
      6378 km at the equator. Using the equatorial radius everywhere would
      make the test *stricter* than reality for any observer away from the
      equator, discarding genuinely visible satellites; the observer's own
      radius is used instead.

    The margin is folded in via the cosine addition formula so the whole test
    is still one dot product, one sqrt and no inverse trigonometry.
    """
    obs_radius = np.linalg.norm(obs_ecef)
    obs_unit = obs_ecef / obs_radius

    r_mag = np.linalg.norm(r_itrf, axis=-1)
    with np.errstate(divide="ignore", invalid="ignore"):
        cos_sep = (r_itrf @ obs_unit) / r_mag
        # Half-angle of the spherical cap visible from the observer.
        cos_theta = np.clip(obs_radius / r_mag, -1.0, 1.0)
        sin_theta = np.sqrt(np.maximum(1.0 - cos_theta ** 2, 0.0))
        margin = np.radians(margin_deg)
        # cos(theta + margin), i.e. widen the cap by the margin.
        cos_limit = cos_theta * np.cos(margin) - sin_theta * np.sin(margin)
    return cos_sep > cos_limit


def orbit_reachability_mask(inclinations_deg: np.ndarray, apogee_km: np.ndarray,
                            observer_lat_deg: float,
                            elevation_margin_deg: float = 0.0) -> np.ndarray:
    """
    Which orbits can *ever* be seen from this latitude.

    A satellite's ground track never exceeds its inclination in latitude
    (retrograde orbits fold to 180-i). Add the Earth-central coverage
    half-angle for its altitude and you have the maximum observer latitude
    that can ever see it. For a high-latitude site this discards whole
    equatorial constellations before any propagation at all.
    """
    incl = np.abs(np.asarray(inclinations_deg, dtype=np.float64))
    incl = np.where(incl > 90.0, 180.0 - incl, incl)
    r = WGS84_A + np.asarray(apogee_km, dtype=np.float64)
    with np.errstate(invalid="ignore", divide="ignore"):
        coverage = np.degrees(np.arccos(np.clip(WGS84_A / r, -1.0, 1.0)))
    reach = incl + coverage - elevation_margin_deg
    return np.abs(observer_lat_deg) <= reach
