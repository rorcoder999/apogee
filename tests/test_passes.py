"""
Pass prediction, checked against Heavens-Above.

This is the project's exit criterion for the astronomy core. The reference
values below were taken from Heavens-Above for the Royal Observatory,
Greenwich, using the same ISS element set that `conftest` pins, so the
comparison isolates *our* geometry rather than differences in input data.

Time of closest approach is the quantity compared, because it does not depend
on the elevation threshold each tool uses to declare AOS. Heavens-Above starts
and ends its passes at 10 degrees; APOGEE reports the 0 degree horizon.
"""

from datetime import datetime, timezone

import numpy as np
import pytest

from astro.passes import (
    Observer,
    coarse_step_seconds,
    current_look,
    find_passes,
    orbit_geometry,
)
from conftest import ISS_L1, ISS_L2, ISS_NAME

# (TCA UTC, max elevation degrees) as published by Heavens-Above.
HEAVENS_ABOVE_ISS = [
    ("2026-08-07T08:30:34Z", 13),
    ("2026-08-07T10:06:45Z", 47),
    ("2026-08-07T11:43:27Z", 86),
    ("2026-08-07T13:20:15Z", 68),
    ("2026-08-07T14:56:39Z", 21),
    ("2026-08-08T09:19:03Z", 35),
    ("2026-08-08T10:55:39Z", 87),
    ("2026-08-08T12:32:28Z", 82),
    ("2026-08-08T14:09:00Z", 29),
    ("2026-08-09T08:31:22Z", 25),
    ("2026-08-09T10:07:51Z", 76),
    ("2026-08-09T11:44:40Z", 89),
]


@pytest.fixture
def iss_row():
    return {
        "norad_id": 25544,
        "name": ISS_NAME,
        "tle_line1": ISS_L1,
        "tle_line2": ISS_L2,
        "epoch_utc": "2026-08-06T01:17:37Z",
        "category": "stations",
        "rcs_m2": 399.05,
        "decay_date": None,
        "intl_designator": "98067A",
    }


def _parse(stamp):
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def test_iss_pass_times_match_heavens_above(iss_row, observer):
    """The exit criterion: agreement to a few seconds against a reference."""
    found, _ = find_passes(
        [iss_row], observer,
        start=datetime(2026, 8, 6, 17, 30, tzinfo=timezone.utc),
        hours=72, min_elevation_deg=0.0,
    )
    by_time = {_parse(p["tca_utc"]): p for p in found}

    worst_dt = 0.0
    worst_el = 0.0
    for ref_tca, ref_el in HEAVENS_ABOVE_ISS:
        target = _parse(ref_tca)
        nearest = min(by_time, key=lambda t: abs((t - target).total_seconds()))
        delta = abs((nearest - target).total_seconds())
        assert delta <= 3.0, (
            f"pass at {ref_tca}: closest APOGEE TCA was {nearest.isoformat()}, "
            f"{delta:.1f} s away")
        worst_dt = max(worst_dt, delta)

        el_delta = abs(by_time[nearest]["max_elevation_deg"] - ref_el)
        # Heavens-Above publishes whole degrees, so 0.5 is quantisation alone.
        assert el_delta <= 1.0, f"pass at {ref_tca}: elevation off by {el_delta:.2f} deg"
        worst_el = max(worst_el, el_delta)

    assert worst_dt <= 3.0 and worst_el <= 1.0


def test_every_reference_pass_is_found(iss_row, observer):
    """No reference pass may be missing from our results."""
    found, _ = find_passes(
        [iss_row], observer,
        start=datetime(2026, 8, 6, 17, 30, tzinfo=timezone.utc),
        hours=72, min_elevation_deg=10.0,
    )
    tcas = [_parse(p["tca_utc"]) for p in found]
    for ref_tca, _ in HEAVENS_ABOVE_ISS:
        target = _parse(ref_tca)
        assert any(abs((t - target).total_seconds()) <= 3.0 for t in tcas), \
            f"reference pass {ref_tca} was not found at all"


def test_pass_structure_is_self_consistent(iss_row, observer):
    found, _ = find_passes(
        [iss_row], observer,
        start=datetime(2026, 8, 6, 17, 30, tzinfo=timezone.utc),
        hours=48, min_elevation_deg=0.0,
    )
    assert found
    for p in found:
        aos, tca, los = _parse(p["aos_utc"]), _parse(p["tca_utc"]), _parse(p["los_utc"])
        assert aos < tca < los, "closest approach must fall inside the pass"
        assert p["duration_s"] == pytest.approx((los - aos).total_seconds(), abs=1.5)
        # An ISS pass runs a few minutes; anything outside this is a bug.
        assert 30 <= p["duration_s"] <= 1200
        assert 0.0 <= p["max_elevation_deg"] <= 90.0
        for key in ("aos_az", "tca_az", "los_az"):
            assert 0.0 <= p[key] <= 360.0
    # Passes must come back sorted and must not overlap.
    for a, b in zip(found, found[1:]):
        assert _parse(a["los_utc"]) <= _parse(b["aos_utc"])


def test_min_elevation_filter_is_applied(iss_row, observer):
    kwargs = dict(start=datetime(2026, 8, 6, 17, 30, tzinfo=timezone.utc), hours=48)
    all_passes, _ = find_passes([iss_row], observer, min_elevation_deg=0.0, **kwargs)
    high, _ = find_passes([iss_row], observer, min_elevation_deg=40.0, **kwargs)
    assert len(high) < len(all_passes)
    assert all(p["max_elevation_deg"] >= 40.0 for p in high)


def test_daylight_passes_are_not_marked_visible(iss_row, observer):
    """
    Naked-eye visibility requires a dark sky, not merely a sunlit satellite.

    Every pass in this window falls in local daylight at Greenwich, so none
    may be flagged illuminated -- while magnitude is still reported, because
    brightness is a property of the geometry rather than of the observer's sky.
    """
    found, _ = find_passes(
        [iss_row], observer,
        start=datetime(2026, 8, 7, 6, 0, tzinfo=timezone.utc),
        hours=12, min_elevation_deg=10.0,
    )
    assert found
    assert not any(p["illuminated"] for p in found)
    assert any(p["magnitude"] is not None for p in found)
    assert all(p["magnitude_est"] is False for p in found)  # ISS is a known value


def test_orbit_geometry_for_a_circular_leo():
    period, perigee, apogee = orbit_geometry(15.49359774, 0.0007216)
    assert period == pytest.approx(5576.0, abs=5.0)      # ~93 minutes
    assert 400.0 < perigee < 430.0
    assert 410.0 < apogee < 440.0


def test_orbit_geometry_for_geostationary():
    period, perigee, apogee = orbit_geometry(1.0027, 0.0)
    assert period == pytest.approx(86164.0, rel=1e-3)
    assert perigee == pytest.approx(35786.0, abs=20.0)


def test_coarse_step_follows_perigee_not_period():
    """
    A Molniya orbit has a 12 hour period but a 500 km perigee, and rips
    through closest approach at nearly 10 km/s. Choosing the grid from the
    period alone would step straight over the pass.
    """
    molniya_period, molniya_perigee, _ = orbit_geometry(2.0057, 0.74)
    assert molniya_period > 10 * 3600
    assert coarse_step_seconds(molniya_period, molniya_perigee) == 30.0
    # A true GEO satellite never comes close, so it earns the cheap grid.
    assert coarse_step_seconds(86164.0, 35786.0) == 300.0
    assert coarse_step_seconds(5576.0, 410.0) == 30.0


def test_geometric_prefilter_reports_what_it_skipped(iss_row, observer):
    """A polar observer cannot see a 51.6 degree orbit; say so, do not guess."""
    from astro.passes import Observer as Obs
    pole = Obs("pole", "North Pole", 89.9, 0.0, 0.0)
    found, report = find_passes([iss_row], pole,
                                start=datetime(2026, 8, 6, tzinfo=timezone.utc),
                                hours=24)
    assert report["objects_skipped_geometry"] == 1
    assert found == []


def test_current_look_returns_only_objects_above_the_horizon(iss_row, observer):
    """Sweep a day; whenever the ISS is listed it must really be up."""
    for hour in range(0, 24, 2):
        when = datetime(2026, 8, 7, hour, tzinfo=timezone.utc)
        rows = current_look([iss_row], observer, when=when)
        for row in rows:
            assert row["el_deg"] >= 0.0
            assert 0.0 <= row["az_deg"] <= 360.0
            assert row["range_km"] > 0.0
            assert isinstance(row["sunlit"], bool)


def test_current_look_agrees_with_a_known_pass(iss_row, observer):
    """At the 86 degree pass on 7 August the ISS must be nearly overhead."""
    when = datetime(2026, 8, 7, 11, 43, 27, tzinfo=timezone.utc)
    rows = current_look([iss_row], observer, when=when)
    assert len(rows) == 1
    assert rows[0]["el_deg"] == pytest.approx(86.3, abs=0.5)
    assert rows[0]["range_km"] == pytest.approx(420.0, abs=25.0)


def test_empty_input_is_handled():
    obs = Observer("x", "x", 0.0, 0.0, 0.0)
    found, report = find_passes([], obs, hours=24)
    assert found == [] and report["objects_propagated"] == 0
    assert current_look([], obs) == []
