"""Coordinate transforms, checked against closed-form and published values."""

from datetime import datetime, timezone

import numpy as np
import pytest

from astro.propagate import (
    WGS84_A,
    WGS84_B,
    above_horizon_mask,
    elevation_only,
    gmst_from_jd,
    itrf_to_geodetic,
    julian_day,
    observer_ecef,
    orbit_reachability_mask,
    teme_to_itrf,
    topocentric,
)
from conftest import OBS_ALT, OBS_LAT, OBS_LON


def test_gmst_at_j2000_matches_published_constant():
    """
    GMST at J2000.0 is 280.46061837 degrees (18h 41m 50.548s).

    This is the defining constant of the IAU-1982 expression, so it is an
    exact check rather than an approximate one.
    """
    jd = np.array([2451545.0])
    fr = np.array([0.0])
    assert np.degrees(gmst_from_jd(jd, fr))[0] == pytest.approx(280.46061837, abs=1e-7)


def test_gmst_advances_one_sidereal_day():
    """A sidereal day is 23h 56m 04.0905s; GMST must return to itself."""
    jd = np.array([2451545.0, 2451545.0])
    sidereal_day = 86164.0905 / 86400.0
    fr = np.array([0.0, sidereal_day])
    g = np.degrees(gmst_from_jd(jd, fr))
    # Wrap the residual into [-180, 180); a plain modulo would report a
    # near-perfect result as 359.9999 rather than as ~0.
    residual = (g[1] - g[0] + 180.0) % 360.0 - 180.0
    assert residual == pytest.approx(0.0, abs=1e-4)


def test_julian_day_split_is_exact_at_unix_epoch():
    jd, fr = julian_day(np.array([0.0]))
    assert jd[0] + fr[0] == pytest.approx(2440587.5, abs=1e-9)


def test_observer_ecef_on_the_axes():
    # Equator, prime meridian: straight out the +X axis at the equatorial radius.
    p = observer_ecef(0.0, 0.0, 0.0)
    assert p[0] == pytest.approx(WGS84_A, abs=1e-9)
    assert p[1] == pytest.approx(0.0, abs=1e-9)
    assert p[2] == pytest.approx(0.0, abs=1e-9)

    # North pole: the polar radius, which is 21.385 km shorter.
    p = observer_ecef(90.0, 0.0, 0.0)
    assert p[2] == pytest.approx(WGS84_B, abs=1e-6)
    assert np.hypot(p[0], p[1]) == pytest.approx(0.0, abs=1e-6)

    # Altitude adds along the ellipsoid normal, which at the equator is radial.
    p = observer_ecef(0.0, 0.0, 1000.0)
    assert p[0] == pytest.approx(WGS84_A + 1.0, abs=1e-9)


def test_geodetic_round_trip():
    """itrf_to_geodetic must invert observer_ecef across the whole globe."""
    lats = np.array([-89.0, -45.0, -0.5, 0.0, 12.3, 45.0, 51.4779, 89.0])
    lons = np.array([-179.0, -90.0, -0.0015, 0.0, 33.3, 90.0, 178.0, 12.0])
    alts_m = np.array([0.0, 100.0, 45.0, 0.0, 8848.0, 500.0, 45.0, 0.0])

    for lat, lon, alt in zip(lats, lons, alts_m):
        ecef = observer_ecef(lat, lon, alt)
        got_lat, got_lon, got_alt = itrf_to_geodetic(ecef)
        assert got_lat == pytest.approx(lat, abs=1e-8)
        assert got_lon == pytest.approx(lon, abs=1e-8)
        assert got_alt == pytest.approx(alt / 1000.0, abs=1e-6)


def test_geodetic_handles_the_poles_without_blowing_up():
    """The p/cos(lat) form is singular at the pole; the polar branch is not."""
    polar = np.array([0.0, 0.0, WGS84_B + 400.0])
    lat, lon, alt = itrf_to_geodetic(polar)
    assert lat == pytest.approx(90.0, abs=1e-6)
    assert alt == pytest.approx(400.0, abs=1e-6)
    assert np.isfinite(lon)


def test_teme_to_itrf_is_a_pure_z_rotation():
    r = np.array([[7000.0, 0.0, 1234.0]])
    gmst = np.array([np.pi / 2.0])
    out, _ = teme_to_itrf(r, gmst)
    # A quarter turn about Z maps +X onto -Y and leaves Z alone.
    assert out[0, 0] == pytest.approx(0.0, abs=1e-9)
    assert out[0, 1] == pytest.approx(-7000.0, abs=1e-9)
    assert out[0, 2] == pytest.approx(1234.0, abs=1e-12)
    # Rotation preserves length.
    assert np.linalg.norm(out) == pytest.approx(np.linalg.norm(r), rel=1e-12)


def test_teme_to_itrf_velocity_removes_frame_rotation():
    """
    A geostationary satellite is motionless in the Earth-fixed frame.

    Its TEME velocity is entirely the Earth's rotation carrying it round, so
    after the omega-cross-r correction the ITRF velocity must be ~zero. This
    is the check that catches a sign error in the Coriolis term, which would
    otherwise double the velocity instead of cancelling it.
    """
    from astro.propagate import EARTH_ROTATION_RATE
    r_geo = 42164.0
    r = np.array([[r_geo, 0.0, 0.0]])
    v = np.array([[0.0, EARTH_ROTATION_RATE * r_geo, 0.0]])
    _, v_itrf = teme_to_itrf(r, np.array([0.0]), v)
    assert np.linalg.norm(v_itrf) == pytest.approx(0.0, abs=1e-9)


def test_topocentric_straight_overhead():
    """
    A satellite on the observer's zenith line: elevation 90, range = altitude.

    The zenith is the **geodetic** normal, not the geocentric radius vector.
    Those differ by up to 0.19 deg on an oblate Earth, so building this test
    from obs/|obs| would quietly assert the wrong geometry.
    """
    obs = observer_ecef(OBS_LAT, OBS_LON, 0.0)
    lat, lon = np.radians(OBS_LAT), np.radians(OBS_LON)
    up = np.array([np.cos(lat) * np.cos(lon), np.cos(lat) * np.sin(lon), np.sin(lat)])
    sat = (obs + up * 500.0)[None, :]
    look = topocentric(sat, obs, OBS_LAT, OBS_LON)
    assert look["el_deg"][0] == pytest.approx(90.0, abs=1e-6)
    assert look["range_km"][0] == pytest.approx(500.0, abs=1e-9)

    # The geocentric radial direction is measurably *not* the zenith here.
    radial = obs / np.linalg.norm(obs)
    offset = np.degrees(np.arccos(np.clip(radial @ up, -1.0, 1.0)))
    assert 0.15 < offset < 0.20


def test_topocentric_azimuth_cardinals():
    """Azimuth is measured from true north, increasing clockwise."""
    lat, lon = 0.0, 0.0
    obs = observer_ecef(lat, lon, 0.0)
    # From a point on the equator at lon 0: +Z is north, +Y is east.
    north = (obs + np.array([0.0, 0.0, 500.0]))[None, :]
    east = (obs + np.array([0.0, 500.0, 0.0]))[None, :]
    south = (obs + np.array([0.0, 0.0, -500.0]))[None, :]
    west = (obs + np.array([0.0, -500.0, 0.0]))[None, :]

    assert topocentric(north, obs, lat, lon)["az_deg"][0] == pytest.approx(0.0, abs=1e-6)
    assert topocentric(east, obs, lat, lon)["az_deg"][0] == pytest.approx(90.0, abs=1e-6)
    assert topocentric(south, obs, lat, lon)["az_deg"][0] == pytest.approx(180.0, abs=1e-6)
    assert topocentric(west, obs, lat, lon)["az_deg"][0] == pytest.approx(270.0, abs=1e-6)


def test_elevation_only_agrees_with_full_topocentric():
    """The fast path used by the coarse scan must not drift from the real one."""
    rng = np.random.default_rng(20260806)
    sats = rng.normal(0.0, 1.0, size=(500, 3))
    sats *= (7000.0 / np.linalg.norm(sats, axis=1))[:, None]
    obs = observer_ecef(OBS_LAT, OBS_LON, OBS_ALT)
    full = topocentric(sats, obs, OBS_LAT, OBS_LON)["el_deg"]
    fast = elevation_only(sats, obs, OBS_LAT, OBS_LON)
    assert np.allclose(full, fast, atol=1e-12)


def test_range_rate_sign_convention():
    """Closing range must be negative; that sign drives the Doppler shift."""
    obs = observer_ecef(0.0, 0.0, 0.0)
    up = obs / np.linalg.norm(obs)
    sat = (obs + up * 800.0)[None, :]
    approaching = (-up * 5.0)[None, :]
    receding = (up * 5.0)[None, :]
    assert topocentric(sat, obs, 0.0, 0.0, approaching)["range_rate_kms"][0] < 0
    assert topocentric(sat, obs, 0.0, 0.0, receding)["range_rate_kms"][0] > 0


def test_horizon_filter_never_discards_a_visible_satellite():
    """
    The cheap pre-filter must be a strict superset of the true visible set.

    Anything it drops is never propagated further, so a false negative here
    would silently erase satellites from the sky.
    """
    rng = np.random.default_rng(7)
    sats = rng.normal(0.0, 1.0, size=(20000, 3))
    radii = rng.uniform(6600.0, 42200.0, size=20000)
    sats *= (radii / np.linalg.norm(sats, axis=1))[:, None]

    # Check at several latitudes: the geodetic/geocentric deflection peaks
    # near 45 deg and vanishes at the equator and the poles, so a filter that
    # is only correct at one latitude would slip through a single-site test.
    for lat in (0.0, 23.5, 45.0, OBS_LAT, 70.0, 89.0):
        obs = observer_ecef(lat, OBS_LON, OBS_ALT)
        cheap = above_horizon_mask(sats, obs)
        truth = elevation_only(sats, obs, lat, OBS_LON) > 0.0
        missed = int(np.sum(truth & ~cheap))
        assert missed == 0, f"filter discarded {missed} visible satellites at lat {lat}"
        # And it must actually be doing useful work.
        assert cheap.sum() < 0.5 * len(sats)


def test_horizon_filter_margin_is_tight_enough_to_be_useful():
    """The superset must not be so loose that it stops filtering anything."""
    rng = np.random.default_rng(11)
    sats = rng.normal(0.0, 1.0, size=(20000, 3))
    sats *= (rng.uniform(6800.0, 7200.0, size=20000)
             / np.linalg.norm(sats, axis=1))[:, None]
    obs = observer_ecef(OBS_LAT, OBS_LON, OBS_ALT)
    cheap = above_horizon_mask(sats, obs)
    truth = elevation_only(sats, obs, OBS_LAT, OBS_LON) > 0.0
    # A few false positives near the horizon are the price of safety; they
    # should be a small fraction of the objects that survive the filter.
    assert cheap.sum() - truth.sum() < 0.05 * cheap.sum()


def test_orbit_reachability_excludes_the_impossible():
    # An equatorial GEO satellite is never visible from the North Pole.
    assert not orbit_reachability_mask(np.array([0.0]), np.array([35786.0]), 89.9)[0]
    # But it is comfortably visible from mid latitudes.
    assert orbit_reachability_mask(np.array([0.0]), np.array([35786.0]), 51.5)[0]
    # A polar LEO orbit is reachable from anywhere.
    assert orbit_reachability_mask(np.array([98.0]), np.array([700.0]), 89.9)[0]
    # Retrograde inclinations fold: 145 deg covers the same latitudes as 35.
    assert (orbit_reachability_mask(np.array([145.0]), np.array([700.0]), 40.0)[0]
            == orbit_reachability_mask(np.array([35.0]), np.array([700.0]), 40.0)[0])


def test_propagation_matches_skyfield(iss_tle, observer):
    """
    End-to-end check of the whole chain against an independent implementation.

    Skyfield applies polar motion and UT1-UTC; this module deliberately does
    not. The tolerances below are therefore the *documented* size of those
    omissions, and this test is what keeps that documentation honest.
    """
    skyfield = pytest.importorskip("skyfield.api")
    from sgp4.api import Satrec

    _, l1, l2 = iss_tle
    sat = Satrec.twoline2rv(l1, l2)
    t0 = datetime(2026, 8, 6, 12, 0, 0, tzinfo=timezone.utc).timestamp()
    times = t0 + np.arange(0, 86400, 137.0)

    jd, fr = julian_day(times)
    err, r, v = sat.sgp4_array(jd, fr)
    assert not np.any(err)
    r_itrf, _ = teme_to_itrf(np.asarray(r), gmst_from_jd(jd, fr))
    mine = topocentric(r_itrf, observer.ecef, observer.lat_deg, observer.lon_deg)

    ts = skyfield.load.timescale()
    sf_sat = skyfield.EarthSatellite(l1, l2, "ISS", ts)
    site = skyfield.wgs84.latlon(observer.lat_deg, observer.lon_deg,
                                 elevation_m=observer.alt_m)
    t = ts.from_datetimes([datetime.fromtimestamp(x, tz=timezone.utc) for x in times])
    alt, az, dist = (sf_sat - site).at(t).altaz()

    d_el = mine["el_deg"] - alt.degrees
    d_az = (mine["az_deg"] - az.degrees + 180.0) % 360.0 - 180.0
    d_range = mine["range_km"] - dist.km

    assert np.abs(d_el).max() < 0.01, "elevation drift beyond the documented budget"
    assert np.abs(d_az).max() < 0.02, "azimuth drift beyond the documented budget"
    assert np.abs(d_range).max() < 0.1, "range drift beyond the documented budget"
