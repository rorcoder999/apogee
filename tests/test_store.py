"""Catalogue persistence rules."""

import pytest

from catalog import store
from catalog.satcat import classify_orbit, parse_satcat_csv
from conftest import ISS_L1, ISS_L2, ISS_NAME


def _record(**overrides):
    rec = {
        "norad_id": 25544,
        "name": ISS_NAME,
        "intl_designator": "98067A",
        "tle_line1": ISS_L1,
        "tle_line2": ISS_L2,
        "epoch_utc": "2026-08-06T01:17:37Z",
        "classification": "U",
        "category": "stations",
        "source": "celestrak:stations",
        "mean_motion": 15.49359774,
    }
    rec.update(overrides)
    return rec


def test_insert_then_update_keeps_the_previous_tle(db):
    """TLE age and manoeuvre detection both depend on retaining the old set."""
    store.upsert_satellites([_record()], conn=db)

    newer = _record(
        tle_line1="1 25544U 98067A   26219.05391056  .00003997  00000+0  79690-4 0  9990",
        epoch_utc="2026-08-07T01:17:37Z",
        mean_motion=15.49361000,
    )
    counts = store.upsert_satellites([newer], conn=db)
    assert counts["updated"] == 1

    row = store.get_satellite(25544, conn=db)
    assert row["epoch_utc"] == "2026-08-07T01:17:37Z"
    assert row["prev_epoch_utc"] == "2026-08-06T01:17:37Z"
    assert row["prev_tle_line1"] == ISS_L1


def test_identical_elements_are_a_no_op(db):
    store.upsert_satellites([_record()], conn=db)
    counts = store.upsert_satellites([_record()], conn=db)
    assert counts == {"inserted": 0, "updated": 0, "unchanged": 1, "manoeuvres": 0}
    # An unchanged refresh must not destroy the retained history.
    assert store.get_satellite(25544, conn=db)["prev_tle_line1"] is None


def test_manoeuvre_detected_on_a_large_mean_motion_jump(db):
    store.upsert_satellites([_record()], conn=db)
    boosted = _record(
        tle_line1="1 25544U 98067A   26219.05391056  .00003997  00000+0  79690-4 0  9990",
        epoch_utc="2026-08-07T01:17:37Z",
        mean_motion=15.45,  # a reboost, far too large to be drag
    )
    counts = store.upsert_satellites([boosted], conn=db)
    assert counts["manoeuvres"] == 1
    assert store.get_satellite(25544, conn=db)["manoeuvre_at"] is not None


def test_natural_decay_is_not_flagged_as_a_manoeuvre(db):
    store.upsert_satellites([_record()], conn=db)
    drifted = _record(
        tle_line1="1 25544U 98067A   26219.05391056  .00003997  00000+0  79690-4 0  9990",
        epoch_utc="2026-08-07T01:17:37Z",
        mean_motion=15.49361000,  # a day of ordinary drag
    )
    store.upsert_satellites([drifted], conn=db)
    assert store.get_satellite(25544, conn=db)["manoeuvre_at"] is None


def test_refresh_never_deletes(db):
    """
    An object absent from a later fetch keeps its elements.

    Upstream regroups objects and occasionally serves a short file; emptying
    the catalogue in response would turn a bad morning at CelesTrak into a
    blank sky here.
    """
    store.upsert_satellites([_record(), _record(norad_id=99999, name="OTHER")],
                            conn=db)
    store.upsert_satellites([_record()], conn=db)  # second fetch omits 99999
    assert store.get_satellite(99999, conn=db) is not None
    assert store.catalog_stats(conn=db)["total"] == 2


def test_specific_category_beats_the_catch_all(db):
    """Group order decides labelling; `other` must always lose."""
    store.upsert_satellites([_record(category="other")], conn=db)
    store.assign_categories([(25544, "stations")], conn=db)
    assert store.get_satellite(25544, conn=db)["category"] == "stations"

    # And a later catch-all pass must not undo it.
    store.assign_categories([(25544, "other")], conn=db)
    assert store.get_satellite(25544, conn=db)["category"] == "stations"


def test_stats_bucket_tle_ages(db):
    store.upsert_satellites([
        _record(norad_id=1, epoch_utc=store.utcnow_iso()),
        _record(norad_id=2, epoch_utc="2020-01-01T00:00:00Z"),
    ], conn=db)
    ages = store.catalog_stats(conn=db)["tle_age_days"]
    assert ages["under_1"] == 1
    assert ages["over_7"] == 1


def test_passes_are_invalidated_when_the_tle_moves(db):
    """The cache key is (norad, observer, tle_epoch) -- prove it is enforced."""
    store.upsert_satellites([_record()], conn=db)
    store.replace_passes("default", [25544], [{
        "norad_id": 25544, "aos_utc": "2026-08-07T10:00:00Z",
        "tca_utc": "2026-08-07T10:05:00Z", "los_utc": "2026-08-07T10:10:00Z",
        "max_elevation_deg": 47.0, "aos_az": 237.0, "tca_az": 180.0,
        "los_az": 76.0, "illuminated": True, "magnitude": -1.2,
        "magnitude_est": False, "tle_epoch": "2026-08-06T01:17:37Z",
    }], conn=db)
    assert store.stale_pass_objects("default", conn=db) == []

    store.upsert_satellites([_record(
        tle_line1="1 25544U 98067A   26219.05391056  .00003997  00000+0  79690-4 0  9990",
        epoch_utc="2026-08-07T01:17:37Z")], conn=db)
    assert store.stale_pass_objects("default", conn=db) == [25544]


def test_moving_an_observer_drops_its_cached_passes(db):
    """Every cached pass is tied to the site geometry that produced it."""
    store.upsert_observer({"id": "site", "name": "A", "lat_deg": 51.0,
                           "lon_deg": 0.0, "alt_m": 0.0}, conn=db)
    store.upsert_satellites([_record()], conn=db)
    store.replace_passes("site", [25544], [{
        "norad_id": 25544, "aos_utc": "2026-08-07T10:00:00Z",
        "tca_utc": "2026-08-07T10:05:00Z", "los_utc": "2026-08-07T10:10:00Z",
        "max_elevation_deg": 47.0, "tle_epoch": "2026-08-06T01:17:37Z",
    }], conn=db)
    assert store.query_passes("site", "2026-08-01T00:00:00Z",
                              "2026-08-30T00:00:00Z", conn=db)

    store.upsert_observer({"id": "site", "name": "A", "lat_deg": 40.0,
                           "lon_deg": -74.0, "alt_m": 10.0}, conn=db)
    assert store.query_passes("site", "2026-08-01T00:00:00Z",
                              "2026-08-30T00:00:00Z", conn=db) == []


def test_pass_queries_filter_as_advertised(db):
    store.upsert_satellites([_record(), _record(norad_id=2, name="DIM",
                                                category="starlink")], conn=db)
    base = {"tca_utc": "2026-08-07T10:05:00Z", "los_utc": "2026-08-07T10:10:00Z",
            "tle_epoch": "2026-08-06T01:17:37Z"}
    store.replace_passes("default", [25544, 2], [
        {"norad_id": 25544, "aos_utc": "2026-08-07T10:00:00Z",
         "max_elevation_deg": 80.0, "illuminated": True, "magnitude": -1.2, **base},
        {"norad_id": 2, "aos_utc": "2026-08-07T10:01:00Z",
         "max_elevation_deg": 15.0, "illuminated": False, "magnitude": 5.5, **base},
    ], conn=db)

    window = ("2026-08-01T00:00:00Z", "2026-08-30T00:00:00Z")
    assert len(store.query_passes("default", *window, conn=db)) == 2
    assert len(store.query_passes("default", *window, min_elevation=50.0, conn=db)) == 1
    assert len(store.query_passes("default", *window, visible_only=True, conn=db)) == 1
    assert len(store.query_passes("default", *window, category="starlink", conn=db)) == 1
    assert len(store.query_passes("default", *window, max_magnitude=0.0, conn=db)) == 1


def test_default_observer_is_seeded(db):
    observers = store.list_observers(conn=db)
    assert any(o["id"] == "default" for o in observers)


# --- SATCAT ---------------------------------------------------------------

SATCAT_CSV = (
    "OBJECT_NAME,OBJECT_ID,NORAD_CAT_ID,OBJECT_TYPE,OPS_STATUS_CODE,OWNER,"
    "LAUNCH_DATE,LAUNCH_SITE,DECAY_DATE,PERIOD,INCLINATION,APOGEE,PERIGEE,RCS\n"
    "ISS (ZARYA),1998-067A,25544,PAY,+,ISS,1998-11-20,TTMTR,,92.9,51.63,417,408,399.05\n"
    "DECAYED THING,1998-067Z,99998,DEB,D,US,1998-11-20,TTMTR,2005-01-01,90.0,51.6,300,290,\n"
    ",,,,,,,,,,,,,\n"
)


def test_satcat_parsing_and_decay_flag():
    rows = parse_satcat_csv(SATCAT_CSV)
    assert len(rows) == 2  # the blank line is skipped, not crashed on
    iss = next(r for r in rows if r["norad_id"] == 25544)
    assert iss["country"] == "ISS"
    assert iss["launch_date"] == "1998-11-20"
    assert iss["rcs_m2"] == pytest.approx(399.05)
    assert iss["decay_date"] is None
    assert iss["orbit_class"] == "LEO"

    dead = next(r for r in rows if r["norad_id"] == 99998)
    assert dead["decay_date"] == "2005-01-01"
    assert dead["rcs_m2"] is None


def test_satcat_survives_a_missing_header():
    assert parse_satcat_csv("") == []
    assert parse_satcat_csv("A,B,C\n1,2,3\n") == []


def test_orbit_classification():
    assert classify_orbit(92.9, 417, 408) == "LEO"
    assert classify_orbit(1436.0, 35800, 35780) == "GEO"
    assert classify_orbit(718.0, 20200, 20180) == "MEO"
    # Molniya: the apogee/perigee spread is what defines it.
    assert classify_orbit(717.0, 39800, 500) == "HEO"
    assert classify_orbit(None, None, None) == "unknown"


def test_decayed_objects_are_excluded_by_default(db):
    store.upsert_satellites([_record(), _record(norad_id=99998, name="DEAD")],
                            conn=db)
    store.upsert_satcat(parse_satcat_csv(SATCAT_CSV), conn=db)
    live_ids = {r["norad_id"] for r in store.all_satellites(conn=db)}
    assert 25544 in live_ids
    assert 99998 not in live_ids, "an object with a decay date is not in orbit"
    assert 99998 in {r["norad_id"] for r in
                     store.all_satellites(conn=db, include_decayed=True)}
