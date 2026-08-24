"""
Debris classification, B* parsing, decay estimation and aggregation.

Expected values are computed from the element sets by hand (Kepler's third law
and the a ∝ n^(-2/3) relation), not read back from the implementation.
"""

from __future__ import annotations

import pytest

import config
from catalog import debris
from catalog.store import satcat_census, upsert_satcat
from conftest import ISS_L1, ISS_L2

# TDRS 3: a real geostationary element set, used wherever the test needs an
# orbit that cannot possibly interact with a LEO one.
GEO_L1 = "1 19548U 88091B   26218.21810377 -.00000294  00000+0  00000+0 0  9995"
GEO_L2 = "2 19548  12.5645 340.6613 0037197 353.6490  10.1567  1.00272498125890"


# --- B* --------------------------------------------------------------------


def test_bstar_implied_decimal_exponent():
    """` 79690-4` is 0.79690e-4, not 79690 and not 0.7969."""
    assert debris.parse_bstar(ISS_L1) == pytest.approx(7.9690e-5, rel=1e-9)


def test_bstar_zero_field_is_zero_not_missing():
    """A zero B* is a real value for a high orbit; None means unreadable."""
    assert debris.parse_bstar(GEO_L1) == 0.0
    assert debris.parse_bstar("") is None


def test_bstar_negative_sign_is_preserved():
    line = ISS_L1[:53] + "-79690-4" + ISS_L1[61:]
    assert debris.parse_bstar(line) == pytest.approx(-7.9690e-5, rel=1e-9)


# --- classification --------------------------------------------------------


@pytest.mark.parametrize("object_type,expected", [
    ("DEBRIS", debris.DEBRIS),
    ("DEB", debris.DEBRIS),
    ("ROCKET BODY", debris.ROCKET_BODY),
    ("R/B", debris.ROCKET_BODY),
    ("PAYLOAD", debris.PAYLOAD),
])
def test_satcat_type_wins(object_type, expected):
    # The name says payload; SATCAT is curated and must override it.
    assert debris.classify_object("SOME SATELLITE", object_type) == expected


def test_undecided_satcat_types_fall_through_to_the_name():
    """
    TBA means 'to be assigned', which every freshly catalogued object gets,
    and UNK is SATCAT's own admission that it does not know.

    Neither may be read as debris, and neither is evidence of a payload
    either -- the name is the only thing left to go on.
    """
    assert debris.classify_object("STARLINK-9999", "TBA") == debris.PAYLOAD
    assert debris.classify_object("COSMOS 1408 DEB", "UNK") == debris.DEBRIS
    assert debris.classify_object(None, "UNK") == debris.UNKNOWN


@pytest.mark.parametrize("name,expected", [
    ("COSMOS 1408 DEB", debris.DEBRIS),
    ("FENGYUN 1C DEB", debris.DEBRIS),
    ("SL-16 R/B", debris.ROCKET_BODY),
    ("COSMOS 1220 COOLANT", debris.DEBRIS),
    ("ISS (ZARYA)", debris.PAYLOAD),
])
def test_name_fallback_when_satcat_is_silent(name, expected):
    assert debris.classify_object(name, None) == expected


def test_deb_must_be_a_whole_word():
    """`DEB` inside a name is not a debris marker."""
    assert debris.classify_object("DEBDEN 1", None) == debris.PAYLOAD


# --- event attribution -----------------------------------------------------


@pytest.mark.parametrize("name,key", [
    ("COSMOS 1408 DEB", "cosmos-1408"),
    ("FENGYUN 1C DEB", "fengyun-1c"),
    ("IRIDIUM 33 DEB", "iridium-33"),
    ("COSMOS 2251 DEB", "cosmos-2251"),
    ("COSMOS 2251", "cosmos-2251"),       # the parent object itself
    ("IRIDIUM 34", None),
    ("COSMOS 1409 DEB", None),
])
def test_event_attribution(name, key):
    assert debris.event_for(name) == key


def test_every_event_has_a_group_we_actually_fetch():
    """
    The event registry and the fetch config must not drift apart.

    A registry entry whose group is not in DEBRIS_GROUPS would show up in the
    UI as an event with permanently zero tracked fragments, which reads as
    'this never happened'.
    """
    configured = {group for group, _ in config.DEBRIS_GROUPS}
    for event in debris.BREAKUP_EVENTS:
        assert event["group"] in configured, event["key"]


# --- orbit geometry --------------------------------------------------------


def test_iss_altitudes():
    """ISS perigee/apogee from its own element set: roughly 410-430 km."""
    mm = float(ISS_L2[52:63])
    ecc = debris.eccentricity_from_tle(ISS_L2)
    perigee, apogee = debris.altitudes_km(mm, ecc)
    assert 405.0 < perigee < 425.0
    assert 415.0 < apogee < 435.0
    assert apogee > perigee


def test_geostationary_altitude():
    """One revolution per sidereal day puts the semi-major axis at ~42164 km."""
    a = debris.semi_major_axis_km(1.00272498)
    assert a == pytest.approx(42164.0, abs=5.0)


def test_eccentricity_has_an_implied_decimal_point():
    assert debris.eccentricity_from_tle(ISS_L2) == pytest.approx(0.0007216)


# --- decay estimation ------------------------------------------------------


def test_decay_from_measured_mean_motion_drift():
    """
    A 0.01 rev/day rise over a 10 day baseline.

    a ≈ 6794.9 km at n = 15.5, so da/dt = -(2/3)(a/n)(dn/dt) = -0.2922 km/day.
    Dropping from a 416.8 km perigee to the 120 km reentry altitude at that
    rate takes about 1015 days.
    """
    out = debris.decay_estimate(
        mean_motion=15.5, prev_mean_motion=15.49,
        epoch_utc="2026-08-11T00:00:00Z", prev_epoch_utc="2026-08-01T00:00:00Z",
        eccentricity=0.0)
    assert out["mean_motion_rate_rev_day2"] == pytest.approx(1e-3, rel=1e-6)
    assert out["days_to_reentry"] == pytest.approx(1015.0, rel=0.02)
    assert out["verdict"] == "years"
    assert "measured dn/dt" in out["basis"]


def test_fast_decay_is_called_imminent():
    """A large drift on a low object: days, not years."""
    out = debris.decay_estimate(
        mean_motion=16.2, prev_mean_motion=16.0,
        epoch_utc="2026-08-11T00:00:00Z", prev_epoch_utc="2026-08-09T00:00:00Z",
        eccentricity=0.0)
    assert out["days_to_reentry"] is not None
    assert out["days_to_reentry"] < 14.0
    assert out["verdict"] == "imminent"


def test_short_baseline_is_refused_not_reported():
    """
    Six hours between element sets measures fit noise, not drag.

    The estimate must be withheld rather than quoted with a decimal point.
    """
    out = debris.decay_estimate(
        mean_motion=15.5, prev_mean_motion=15.49,
        epoch_utc="2026-08-11T06:00:00Z", prev_epoch_utc="2026-08-11T00:00:00Z")
    assert out["days_to_reentry"] is None
    assert "apart" in out["basis"]


def test_raised_orbit_is_not_a_decay():
    """Mean motion falling means the orbit went up. Never extrapolate that."""
    out = debris.decay_estimate(
        mean_motion=15.48, prev_mean_motion=15.50,
        epoch_utc="2026-08-11T00:00:00Z", prev_epoch_utc="2026-08-01T00:00:00Z")
    assert out["days_to_reentry"] is None
    assert out["basis"] == "mean motion not increasing"


def test_eccentric_orbits_get_no_reentry_date():
    """
    Drag circularises an ellipse before it decays it.

    It acts almost entirely at perigee, lowering apogee while leaving perigee
    nearly fixed, so projecting perigee downwards at da/dt is the wrong model.
    Measured against the live catalogue this was not academic: the unfiltered
    version put Cluster II at the top of the reentry watch on the strength of
    a 21 km perigee attached to a 131,000 km apogee.
    """
    out = debris.decay_estimate(
        mean_motion=2.0, prev_mean_motion=1.99,
        epoch_utc="2026-08-11T00:00:00Z", prev_epoch_utc="2026-08-01T00:00:00Z",
        eccentricity=0.72)
    assert out["days_to_reentry"] is None
    assert out["verdict"] == "unknown"
    assert "eccentricity" in out["basis"]
    # The measured rate is still reported; only the extrapolation is refused.
    assert out["mean_motion_rate_rev_day2"] == pytest.approx(1e-3, rel=1e-6)


def test_eccentric_orbit_with_no_rate_is_unknown_not_imminent():
    out = debris.decay_estimate(
        mean_motion=2.0, prev_mean_motion=None,
        epoch_utc="2026-08-11T00:00:00Z", prev_epoch_utc=None,
        eccentricity=0.75)
    assert out["perigee_km"] < 300.0        # grazes the atmosphere
    assert out["verdict"] == "unknown"      # but is not coming down


def test_no_previous_element_set_falls_back_to_perigee():
    out = debris.decay_estimate(
        mean_motion=15.5, prev_mean_motion=None,
        epoch_utc="2026-08-11T00:00:00Z", prev_epoch_utc=None)
    assert out["days_to_reentry"] is None
    assert out["verdict"] == "years"          # ~417 km perigee
    assert out["perigee_km"] == pytest.approx(416.8, abs=2.0)


def test_below_reentry_altitude_is_imminent():
    # n = 16.8 rev/day puts perigee near 60 km -- inside the atmosphere, and
    # below the altitude at which the extrapolation means anything.
    out = debris.decay_estimate(
        mean_motion=16.8, prev_mean_motion=16.7,
        epoch_utc="2026-08-11T00:00:00Z", prev_epoch_utc="2026-08-01T00:00:00Z")
    assert out["verdict"] == "imminent"
    assert out["days_to_reentry"] == 0.0


# --- profiles and aggregation ---------------------------------------------


def _row(norad, name, l1=ISS_L1, l2=ISS_L2, **extra):
    row = {
        "norad_id": norad, "name": name, "tle_line1": l1, "tle_line2": l2,
        "mean_motion": float(l2[52:63]), "epoch_utc": "2026-08-06T01:17:37Z",
        "prev_mean_motion": None, "prev_epoch_utc": None,
        "object_type": None, "country": None, "launch_date": None,
        "rcs_m2": None, "decay_date": None,
    }
    row.update(extra)
    return row


def test_profile_carries_class_event_and_geometry():
    p = debris.profile(_row(90001, "COSMOS 1408 DEB", object_type="DEBRIS"))
    assert p["object_class"] == debris.DEBRIS
    assert p["event"] == "cosmos-1408"
    assert p["perigee_km"] == pytest.approx(413.9, abs=3.0)
    assert p["bstar"] == pytest.approx(7.9690e-5, rel=1e-6)
    assert p["decayed"] is False


def test_profile_marks_decayed_objects():
    p = debris.profile(_row(90002, "OLD THING", decay_date="2024-03-01"))
    assert p["decayed"] is True


def _shell(perigee, apogee=None, cls=debris.DEBRIS):
    return {"perigee_km": perigee,
            "apogee_km": perigee if apogee is None else apogee,
            "object_class": cls}


def test_shell_histogram_bins_on_perigee():
    out = debris.shell_histogram([
        _shell(410.0), _shell(449.0), _shell(451.0, cls=debris.ROCKET_BODY),
        _shell(None),
    ], shell_km=50.0)
    bins = {s["altitude_km"]: s for s in out["bins"]}
    assert bins[400.0]["debris"] == 2
    assert bins[400.0]["total"] == 2
    assert bins[450.0]["rocket-body"] == 1
    # An object with no usable perigee must be dropped, never binned at zero.
    assert sum(s["total"] for s in out["bins"]) == 3
    assert out["excluded_no_perigee"] == 1


def test_shell_histogram_emits_empty_bins_between_occupied_ones():
    """
    The gaps between constellation shells are part of the shape.

    A histogram that only lists its occupied bins draws a chart in which two
    shells 600 km apart look adjacent.
    """
    out = debris.shell_histogram([_shell(400.0), _shell(1000.0)], shell_km=50.0)
    altitudes = [s["altitude_km"] for s in out["bins"]]
    assert altitudes == [400.0 + 50.0 * i for i in range(13)]
    assert out["bins"][0]["total"] == 1
    assert out["bins"][-1]["total"] == 1
    assert all(s["total"] == 0 for s in out["bins"][1:-1])


def test_shell_histogram_excludes_orbits_that_only_pass_through():
    """
    A transfer orbit with a 300 km perigee is not a resident of that shell.

    It is there for minutes per revolution, and counting it would inflate
    exactly the low shells people read first.
    """
    out = debris.shell_histogram(
        [_shell(300.0, apogee=300.0), _shell(300.0, apogee=35_800.0)],
        shell_km=50.0, max_km=2000.0)
    assert sum(s["total"] for s in out["bins"]) == 1
    assert out["excluded_above_ceiling"] == 1


def test_group_by_event_lists_events_with_no_tracked_fragments():
    """
    An event we hold no elements for must still appear, with tracked = 0.

    Omitting it would read as 'this breakup never happened' rather than 'the
    debris groups are not being fetched'.
    """
    events = debris.group_by_event([])
    assert len(events) == len(debris.BREAKUP_EVENTS)
    assert all(e["tracked"] == 0 for e in events)
    assert all("name_pattern" not in e for e in events)


def test_group_by_event_counts_fragments():
    profiles = [debris.profile(_row(90010 + i, "FENGYUN 1C DEB",
                                    object_type="DEBRIS")) for i in range(3)]
    profiles.append(debris.profile(_row(90020, "IRIDIUM 33 DEB",
                                        object_type="DEBRIS")))
    events = {e["key"]: e for e in debris.group_by_event(profiles)}
    assert events["fengyun-1c"]["tracked"] == 3
    assert events["iridium-33"]["tracked"] == 1
    assert events["cosmos-1408"]["tracked"] == 0


# --- census ----------------------------------------------------------------


def test_census_separates_in_orbit_from_decayed(db):
    upsert_satcat([
        {"norad_id": 1, "object_type": "DEBRIS", "decay_date": None,
         "country": "CIS", "orbit_class": "LEO"},
        {"norad_id": 2, "object_type": "DEBRIS", "decay_date": "2020-01-01",
         "country": "CIS", "orbit_class": "LEO"},
        {"norad_id": 3, "object_type": "PAYLOAD", "decay_date": None,
         "country": "US", "orbit_class": "LEO"},
        {"norad_id": 4, "object_type": "ROCKET BODY", "decay_date": None,
         "country": "US", "orbit_class": "LEO"},
    ], conn=db)

    census = satcat_census(conn=db)
    assert census["debris"]["in_orbit"] == 1
    assert census["debris"]["decayed"] == 1
    assert census["debris"]["total"] == 2
    assert census["by_type"]["PAYLOAD"]["in_orbit"] == 1
    assert census["by_type"]["ROCKET BODY"]["in_orbit"] == 1
    # Only in-orbit debris is attributed to a country; the decayed one is gone.
    assert census["debris_by_country"] == [{"country": "CIS", "count": 1}]
    assert census["debris_by_orbit_class"] == {"LEO": 1}


def test_census_of_an_empty_catalogue_is_zero_not_an_error(db):
    census = satcat_census(conn=db)
    assert census["rows"] == 0
    assert census["debris"]["in_orbit"] == 0
