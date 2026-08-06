"""Solar geometry, Earth shadow and magnitude."""

from datetime import datetime, timezone

import numpy as np
import pytest

from astro.illumination import (
    AU_KM,
    EARTH_RADIUS_KM,
    apparent_magnitude,
    is_sunlit,
    phase_angle_deg,
    shadow_state,
    standard_magnitude,
    sun_elevation_deg,
    sun_vector_itrf,
    sun_vector_teme,
)


def _unix(y, m, d, hh=0, mm=0, ss=0):
    return datetime(y, m, d, hh, mm, ss, tzinfo=timezone.utc).timestamp()


def test_sun_distance_tracks_the_orbit():
    """Perihelion is in early January, aphelion in early July."""
    perihelion = np.linalg.norm(sun_vector_teme(np.array([_unix(2026, 1, 4)]))[0])
    aphelion = np.linalg.norm(sun_vector_teme(np.array([_unix(2026, 7, 5)]))[0])
    assert perihelion == pytest.approx(0.9833 * AU_KM, rel=2e-3)
    assert aphelion == pytest.approx(1.0167 * AU_KM, rel=2e-3)
    assert perihelion < aphelion


def test_solar_declination_at_solstices_and_equinoxes():
    """
    Declination reaches +/-23.44 at the solstices and 0 at the equinoxes.

    This is the single best check on the whole analytic sun: it exercises the
    obliquity, the mean longitude and the equation of the centre together.
    """
    def declination(ts):
        v = sun_vector_teme(np.array([ts]))[0]
        return np.degrees(np.arcsin(v[2] / np.linalg.norm(v)))

    assert declination(_unix(2026, 6, 21, 8)) == pytest.approx(23.44, abs=0.02)
    assert declination(_unix(2026, 12, 21, 15)) == pytest.approx(-23.44, abs=0.02)
    assert declination(_unix(2026, 3, 20, 14, 46)) == pytest.approx(0.0, abs=0.02)
    assert declination(_unix(2026, 9, 23, 0, 5)) == pytest.approx(0.0, abs=0.02)


def test_sun_is_overhead_at_local_noon_on_the_equator():
    """
    At the March equinox the subsolar point is on the equator.

    Checking elevation ~90 there ties the Earth-fixed sun vector to GMST, so a
    sidereal-time error would show up immediately.
    """
    ts = _unix(2026, 3, 20, 14, 46)
    r_sun = sun_vector_itrf(np.array([ts]))[0]
    sub_lon = np.degrees(np.arctan2(r_sun[1], r_sun[0]))
    el = sun_elevation_deg(np.array([ts]), 0.0, sub_lon)[0]
    assert el == pytest.approx(90.0, abs=0.1)


def test_sun_elevation_is_negative_at_local_midnight():
    """
    At the June solstice the subsolar point is at declination +23.44, so an
    equatorial observer at the antipodal longitude sees the sun 66.6 degrees
    below the horizon -- not 90. Asserting the exact figure checks the sign
    convention and the declination together.
    """
    ts = _unix(2026, 6, 21, 0, 0)
    r_sun = sun_vector_itrf(np.array([ts]))[0]
    sub_lon = np.degrees(np.arctan2(r_sun[1], r_sun[0]))
    antipode = ((sub_lon + 360.0) % 360.0) - 180.0
    el = sun_elevation_deg(np.array([ts]), 0.0, antipode)[0]
    assert el == pytest.approx(-(90.0 - 23.44), abs=0.2)


# --- shadow ---------------------------------------------------------------

SUN = np.array([[AU_KM, 0.0, 0.0]])


def test_satellite_on_the_sunward_side_is_lit():
    sat = np.array([[EARTH_RADIUS_KM + 400.0, 0.0, 0.0]])
    assert shadow_state(sat, SUN)[0] == 0
    assert is_sunlit(sat, SUN)[0]


def test_satellite_directly_behind_the_earth_is_in_umbra():
    sat = np.array([[-(EARTH_RADIUS_KM + 400.0), 0.0, 0.0]])
    assert shadow_state(sat, SUN)[0] == 2
    assert not is_sunlit(sat, SUN)[0]


def test_satellite_far_off_the_shadow_axis_is_lit():
    """Anti-sunward but well outside the cone -- a common polar-orbit case."""
    sat = np.array([[-1000.0, 7000.0, 0.0]])
    assert shadow_state(sat, SUN)[0] == 0


def test_penumbra_lies_between_umbra_and_sunlight():
    """
    Sweep across the shadow at LEO and confirm the three zones are ordered.

    A cylindrical shadow model produces only two zones, so finding a genuine
    penumbra band here is what proves the cone geometry is in use.
    """
    offsets = np.linspace(0.0, 12000.0, 4000)
    sats = np.stack([np.full_like(offsets, -7000.0), offsets,
                     np.zeros_like(offsets)], axis=-1)
    states = shadow_state(sats, SUN)

    assert states[0] == 2, "on-axis point should be in umbra"
    assert states[-1] == 0, "far off-axis point should be sunlit"
    assert np.any(states == 1), "no penumbra band found -- shadow is not conical"
    # Zones must appear in order and never come back.
    assert np.all(np.diff(states) <= 0)


def test_umbra_is_narrower_than_penumbra_and_converges():
    """
    The umbra is a converging cone: it shrinks with distance and closes at
    about 1.38 million km. Beyond that only penumbra can exist -- which is
    exactly why a lunar-distance object is never fully eclipsed by Earth.
    """
    near = np.array([[-7000.0, 0.0, 0.0]])
    far = np.array([[-1_500_000.0, 0.0, 0.0]])
    assert shadow_state(near, SUN)[0] == 2
    assert shadow_state(far, SUN)[0] == 1


def test_shadow_broadcasts_over_a_time_series():
    sats = np.zeros((5, 3))
    sats[:, 0] = -7000.0
    suns = np.repeat(SUN, 5, axis=0)
    assert shadow_state(sats, suns).shape == (5,)


def test_penumbra_counts_as_lit_by_default():
    """A partially eclipsed satellite is dimmed, not invisible."""
    penumbral = np.array([[-1_500_000.0, 0.0, 0.0]])
    assert is_sunlit(penumbral, SUN)[0]
    assert not is_sunlit(penumbral, SUN, penumbra_counts_as_lit=False)[0]


# --- magnitude ------------------------------------------------------------


def test_apparent_magnitude_reduces_to_standard_at_the_reference_point():
    """
    The -15.75 constant is defined so that a satellite at 1000 km and 90 deg
    phase shows exactly its standard magnitude. If this identity breaks, the
    constant and the phase function have gone out of step.
    """
    for std in (-1.8, 0.0, 3.5, 5.5):
        got = apparent_magnitude(std, np.array([1000.0]), np.array([90.0]))[0]
        assert got == pytest.approx(std, abs=0.01)


def test_magnitude_dims_with_range_by_the_inverse_square_law():
    near = apparent_magnitude(-1.8, np.array([1000.0]), np.array([90.0]))[0]
    far = apparent_magnitude(-1.8, np.array([2000.0]), np.array([90.0]))[0]
    # Doubling range is a factor of 4 in flux, which is 2.5*log10(4) = 1.505 mag.
    assert far - near == pytest.approx(1.505, abs=0.01)


def test_magnitude_brightens_towards_full_phase():
    full = apparent_magnitude(-1.8, np.array([1000.0]), np.array([0.0]))[0]
    half = apparent_magnitude(-1.8, np.array([1000.0]), np.array([90.0]))[0]
    back = apparent_magnitude(-1.8, np.array([1000.0]), np.array([170.0]))[0]
    assert full < half < back
    # Full vs half illuminated is a factor of 2 in flux: 0.753 mag.
    assert half - full == pytest.approx(0.753, abs=0.01)


def test_back_lit_magnitude_stays_finite():
    """Phase angle 180 divides by zero unless the fraction is clamped."""
    m = apparent_magnitude(-1.8, np.array([1000.0]), np.array([180.0]))[0]
    assert np.isfinite(m) and m > 10.0


def test_phase_angle_geometry():
    sat = np.array([[7000.0, 0.0, 0.0]])
    sun = np.array([[AU_KM, 0.0, 0.0]])
    # Observer beyond the satellite, so the sun is behind the observer's back
    # and the satellite shows a full disc -> phase 0.
    observer_lit = np.array([9000.0, 0.0, 0.0])
    assert phase_angle_deg(sat, sun, observer_lit)[0] == pytest.approx(0.0, abs=0.1)
    # Observer on the near side, with the satellite between them and the sun,
    # so it is back-lit -> phase 180.
    observer_back = np.array([6378.0, 0.0, 0.0])
    assert phase_angle_deg(sat, sun, observer_back)[0] == pytest.approx(180.0, abs=0.1)
    # Half illuminated: the angle is measured *at the satellite*, so the
    # observer must be offset perpendicular to the sun line from the
    # satellite's position, not from the Earth's centre.
    observer_side = np.array([7000.0, 9000.0, 0.0])
    assert phase_angle_deg(sat, sun, observer_side)[0] == pytest.approx(90.0, abs=0.1)


def test_standard_magnitude_sources_are_labelled_honestly():
    """Known objects are not estimates; everything else is."""
    mag, est = standard_magnitude(25544, "ISS (ZARYA)")
    assert mag == -1.8 and est is False

    mag, est = standard_magnitude(99999, "STARLINK-1234")
    assert mag == 5.5 and est is True

    mag, est = standard_magnitude(99999, "SOME UNKNOWN OBJECT", rcs_m2=1.0)
    assert mag is not None and est is True

    mag, est = standard_magnitude(99999, "SOME UNKNOWN OBJECT")
    assert mag is None and est is True


def test_rcs_derived_magnitude_is_monotonic_and_plausible():
    """Bigger objects must come out brighter, on a believable scale."""
    small, _ = standard_magnitude(99999, "X", rcs_m2=0.1)
    medium, _ = standard_magnitude(99999, "X", rcs_m2=5.0)
    large, _ = standard_magnitude(99999, "X", rcs_m2=100.0)
    assert large < medium < small
    # A 100 m^2 cross-section is a large spacecraft: naked-eye territory.
    assert 0.0 < large < 4.0
