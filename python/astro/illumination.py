"""
Solar geometry, Earth shadow, and visual magnitude.

Naked-eye visibility is a conjunction of two conditions, and this module exists
to evaluate both honestly:

    1. the observer is in darkness (sun below the twilight threshold), and
    2. the satellite is *not* in Earth's shadow.

The sun position is analytic (Astronomical Almanac low-precision series),
accurate to about 0.01 degrees. That is deliberate: Skyfield's rigorous sun
needs a JPL ephemeris kernel downloaded from the internet, and a tracker that
cannot draw the terminator without a network connection is a bad tracker. At
0.01 deg the terminator is placed to within ~1 km on the ground, which is far
finer than the twilight thresholds it feeds.

The shadow model is **conical**, not cylindrical. The cylindrical
approximation misclassifies satellites near the terminator -- which is exactly
where every good pass happens, so the cheap approximation is wrong precisely
where it matters most.
"""

from __future__ import annotations

import numpy as np

from astro.propagate import WGS84_A, gmst_from_jd, julian_day, teme_to_itrf

AU_KM = 149_597_870.7
SUN_RADIUS_KM = 696_000.0
EARTH_RADIUS_KM = WGS84_A

# Cone half-angles, from the sun and Earth radii at 1 AU. Recomputed per
# sample from the true sun distance, but these are the nominal values:
#   umbra   ~ 0.264 deg      penumbra ~ 0.269 deg


def sun_vector_teme(times_unix: np.ndarray) -> np.ndarray:
    """
    Geocentric sun position in km, referred to the mean equinox of date.

    Astronomical Almanac low-precision formulae. Treated as TEME-compatible:
    the residual (nutation in longitude plus aberration, ~0.011 deg combined)
    is comfortably inside the series' own error.
    """
    jd, fr = julian_day(np.asarray(times_unix, dtype=np.float64))
    n = (jd - 2451545.0) + fr

    mean_long = np.radians(np.mod(280.460 + 0.9856474 * n, 360.0))
    mean_anom = np.radians(np.mod(357.528 + 0.9856003 * n, 360.0))

    # Equation of the centre.
    ecliptic_long = (mean_long
                     + np.radians(1.915) * np.sin(mean_anom)
                     + np.radians(0.020) * np.sin(2.0 * mean_anom))
    obliquity = np.radians(23.439 - 4.0e-7 * n)
    distance = (1.00014
                - 0.01671 * np.cos(mean_anom)
                - 0.00014 * np.cos(2.0 * mean_anom)) * AU_KM

    out = np.empty(np.shape(n) + (3,), dtype=np.float64)
    out[..., 0] = distance * np.cos(ecliptic_long)
    out[..., 1] = distance * np.cos(obliquity) * np.sin(ecliptic_long)
    out[..., 2] = distance * np.sin(obliquity) * np.sin(ecliptic_long)
    return out


def sun_vector_itrf(times_unix: np.ndarray) -> np.ndarray:
    """Sun position in Earth-fixed coordinates -- what the terminator needs."""
    times = np.asarray(times_unix, dtype=np.float64)
    jd, fr = julian_day(times)
    r_sun, _ = teme_to_itrf(sun_vector_teme(times), gmst_from_jd(jd, fr))
    return r_sun


def sun_elevation_deg(times_unix: np.ndarray, lat_deg: float,
                      lon_deg: float) -> np.ndarray:
    """
    Sun elevation at an observer, degrees. Geometric -- no refraction.

    Twilight thresholds (-6 civil, -12 nautical, -18 astronomical) are
    themselves defined geometrically, so refraction would be wrong to add here.
    """
    from astro.propagate import elevation_only, observer_ecef

    r_sun = sun_vector_itrf(times_unix)
    obs = observer_ecef(lat_deg, lon_deg, 0.0)
    return elevation_only(r_sun, obs, lat_deg, lon_deg)


def shadow_state(r_sat_km: np.ndarray, r_sun_km: np.ndarray) -> np.ndarray:
    """
    Classify each satellite position against Earth's conical shadow.

    Returns an integer array: 0 = sunlit, 1 = penumbra, 2 = umbra.
    Positions and sun vectors must be in the same frame and broadcast against
    each other.

    Vallado's geometric construction: project the satellite onto the
    anti-solar axis, then compare its perpendicular offset against the radius
    of each cone at that distance.
    """
    r_sat = np.asarray(r_sat_km, dtype=np.float64)
    r_sun = np.asarray(r_sun_km, dtype=np.float64)

    sun_dist = np.linalg.norm(r_sun, axis=-1)
    sun_hat = r_sun / sun_dist[..., None]

    sat_dist = np.linalg.norm(r_sat, axis=-1)

    # Component of the satellite along the anti-sun direction. Positive means
    # it is on the shadow side of the Earth.
    along_antisun = -np.sum(r_sat * sun_hat, axis=-1)
    # Perpendicular distance from the shadow axis.
    perp_sq = sat_dist ** 2 - along_antisun ** 2
    perp = np.sqrt(np.maximum(perp_sq, 0.0))

    state = np.zeros(np.broadcast_shapes(r_sat.shape[:-1], r_sun.shape[:-1]),
                     dtype=np.int8)

    # Anything sunward of the terminator plane is lit, no cone maths needed.
    on_shadow_side = along_antisun > 0.0

    with np.errstate(invalid="ignore", divide="ignore"):
        alpha_pen = np.arcsin(np.clip((SUN_RADIUS_KM + EARTH_RADIUS_KM) / sun_dist,
                                      -1.0, 1.0))
        alpha_umb = np.arcsin(np.clip((SUN_RADIUS_KM - EARTH_RADIUS_KM) / sun_dist,
                                      -1.0, 1.0))

        # Penumbra: a diverging cone opening away from the Earth.
        x_pen = EARTH_RADIUS_KM / np.sin(alpha_pen)
        pen_radius = np.tan(alpha_pen) * (x_pen + along_antisun)
        # Umbra: a converging cone that closes at ~1.38 million km.
        x_umb = EARTH_RADIUS_KM / np.sin(alpha_umb)
        umb_radius = np.tan(alpha_umb) * (x_umb - along_antisun)

    in_pen = on_shadow_side & (perp <= pen_radius)
    in_umb = in_pen & (perp <= umb_radius) & (umb_radius > 0.0)

    state = np.where(in_pen, np.int8(1), state)
    state = np.where(in_umb, np.int8(2), state)
    return state


def is_sunlit(r_sat_km: np.ndarray, r_sun_km: np.ndarray,
              penumbra_counts_as_lit: bool = True) -> np.ndarray:
    """
    Boolean sunlit test.

    Penumbra counts as lit by default: a satellite in partial eclipse is
    dimmed, sometimes dramatically, but it is still reflecting sunlight and is
    still observable. Treating it as dark would drop real sightings.
    """
    state = shadow_state(r_sat_km, r_sun_km)
    return state == 0 if not penumbra_counts_as_lit else state != 2


# --- visual magnitude ------------------------------------------------------

# Standard magnitudes: apparent magnitude at 1000 km range and 90 deg phase
# angle (half illuminated). These are the only ones we claim any confidence
# in; everything else is derived from radar cross-section and is flagged as an
# estimate throughout the API and UI.
#
# Values are the widely used observer-community figures (McCants' standard
# magnitude file conventions). They are empirical, and even for these objects
# a tumbling attitude or a specular flare can beat them by several magnitudes.
INTRINSIC_MAGNITUDE: dict[int, float] = {
    25544: -1.8,   # ISS (ZARYA)
    48274: -0.8,   # CSS (TIANHE) -- Chinese space station core
    20580: 2.0,    # HST
    27386: 3.0,    # ENVISAT (tumbling, highly variable)
    25994: 3.0,    # TERRA
    27424: 3.0,    # AQUA
    28654: 3.5,    # NOAA 18
    33591: 3.5,    # NOAA 19
    25338: 3.5,    # NOAA 15
    36411: 3.0,    # COSMOS 2455
    39679: 2.5,    # SL-16 R/B class reference
}

# Name-prefix fallbacks, tried in order. First match wins, so longer and more
# specific prefixes must come first.
NAME_MAGNITUDE_RULES: tuple[tuple[str, float], ...] = (
    ("STARLINK", 5.5),     # post-visor v1.5; v2 Mini run brighter, ~4.5
    ("ONEWEB", 6.5),
    ("IRIDIUM", 6.0),      # NEXT generation -- no flares, unlike the originals
    ("GLOBALSTAR", 6.0),
    ("COSMOS", 4.0),
    ("SL-", 3.0),          # Soviet/Russian rocket bodies, reliably bright
    ("ATLAS", 3.0),
    ("DELTA", 3.5),
    ("CZ-", 3.5),          # Chang Zheng upper stages
    ("FALCON", 3.5),
    ("H-2A", 3.5),
    ("ARIANE", 3.5),
    ("NOAA", 3.5),
    ("METEOR", 3.5),
    ("LACROSSE", 3.0),
    ("ONYX", 3.0),
    ("TIANGONG", -0.5),
    ("PROGRESS", 2.5),
    ("SOYUZ", 2.5),
    ("CYGNUS", 2.5),
    ("DRAGON", 2.5),
)


def standard_magnitude(norad_id: int, name: str | None = None,
                       rcs_m2: float | None = None) -> tuple[float | None, bool]:
    """
    Best available standard magnitude, and whether it is an estimate.

    Returns (magnitude, is_estimate). The caller is expected to propagate
    `is_estimate` all the way to the UI -- a magnitude derived from radar
    cross-section can easily be two magnitudes out, and presenting that with
    the same confidence as the ISS figure would be teaching people something
    false.
    """
    known = INTRINSIC_MAGNITUDE.get(int(norad_id))
    if known is not None:
        return known, False

    if name:
        upper = name.upper().strip()
        for prefix, mag in NAME_MAGNITUDE_RULES:
            if upper.startswith(prefix):
                return mag, True

    if rcs_m2 and rcs_m2 > 0:
        return _magnitude_from_rcs(float(rcs_m2)), True

    return None, True


def _magnitude_from_rcs(rcs_m2: float, albedo: float = 0.2) -> float:
    """
    Crude size-to-brightness estimate.

    Treats the radar cross-section as a projected optical area, converts to an
    equivalent Lambertian sphere, and evaluates the standard magnitude
    geometry at 1000 km / 90 deg phase.

    Radar cross-section is emphatically *not* optical area -- it depends on
    geometry, material and wavelength, and can differ from the optical area by
    an order of magnitude either way. This is a last resort, and it is why
    everything that comes out of here is tagged as an estimate.
    """
    radius_m = np.sqrt(max(rcs_m2, 1e-4) / np.pi)
    range_m = 1.0e6  # 1000 km
    # Lambertian sphere at full phase reflects (2/3) p a^2 / d^2 of the solar
    # flux ratio; the 0.5 is the F(90 deg) phase factor.
    flux_ratio = (2.0 / 3.0) * albedo * radius_m ** 2 / range_m ** 2 * 0.5
    return float(-26.74 - 2.5 * np.log10(flux_ratio))


def phase_angle_deg(r_sat: np.ndarray, r_sun: np.ndarray,
                    r_obs: np.ndarray) -> np.ndarray:
    """
    Sun-satellite-observer angle, degrees.

    0 deg means fully illuminated as seen from the observer (sun behind the
    observer's back); 180 deg means back-lit.
    """
    to_sun = np.asarray(r_sun, dtype=np.float64) - r_sat
    to_obs = np.asarray(r_obs, dtype=np.float64) - r_sat
    to_sun /= np.linalg.norm(to_sun, axis=-1)[..., None]
    to_obs /= np.linalg.norm(to_obs, axis=-1)[..., None]
    cos_phase = np.clip(np.sum(to_sun * to_obs, axis=-1), -1.0, 1.0)
    return np.degrees(np.arccos(cos_phase))


def apparent_magnitude(std_mag: float, range_km: np.ndarray,
                       phase_deg: np.ndarray) -> np.ndarray:
    """
    Apparent visual magnitude.

        m = m0 - 15.75 + 2.5 log10( range_km^2 / F(phase) )

    with F(phase) = (1 + cos phase) / 2, the illuminated fraction of the disc.
    The -15.75 constant is exactly what makes this identity hold at the
    standard-magnitude reference point of 1000 km and 90 deg phase, which is
    the definition m0 is quoted against.
    """
    phase = np.radians(np.asarray(phase_deg, dtype=np.float64))
    fraction = (1.0 + np.cos(phase)) / 2.0
    # A satellite exactly back-lit reflects nothing towards us; clamp so the
    # logarithm stays finite and the result reads as "effectively invisible".
    fraction = np.maximum(fraction, 1e-6)
    rng = np.maximum(np.asarray(range_km, dtype=np.float64), 1.0)
    return std_mag - 15.75 + 2.5 * np.log10(rng ** 2 / fraction)
