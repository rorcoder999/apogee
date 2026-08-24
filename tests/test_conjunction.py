"""
Close-approach screening: the filter chain, bracketing and refinement.

The screening is checked against cases whose answer is known exactly rather
than against previously recorded output:

* Two objects propagated from the *same* element set are separated by exactly
  zero at all times, so a screening must find an approach at 0 km.
* A LEO orbit and a geostationary one have radial ranges that cannot overlap,
  so the shell filter must discard the pair before any propagation happens.
"""

from __future__ import annotations

from datetime import datetime, timezone

import numpy as np
import pytest

from astro import conjunction
from conftest import ISS_L1, ISS_L2, ISS_NAME

# TDRS 3, geostationary: perigee radius ~42000 km against the ISS's ~6790 km.
GEO_NAME = "TDRS 3"
GEO_L1 = "1 19548U 88091B   26218.21810377 -.00000294  00000+0  00000+0 0  9995"
GEO_L2 = "2 19548  12.5645 340.6613 0037197 353.6490  10.1567  1.00272498125890"

# A fixed epoch keeps every expected value in this module reproducible. It sits
# close to the ISS element set's own epoch so the propagation is well
# conditioned.
WHEN = datetime(2026, 8, 6, 12, 0, 0, tzinfo=timezone.utc)


def row(norad, name, l1, l2, **extra):
    try:
        mean_motion = float(l2[52:63])
    except ValueError:
        mean_motion = None
    out = {
        "norad_id": norad, "name": name, "tle_line1": l1, "tle_line2": l2,
        "mean_motion": mean_motion, "epoch_utc": "2026-08-06T01:17:37Z",
        "category": "test", "object_type": None,
    }
    out.update(extra)
    return out


ISS = row(25544, ISS_NAME, ISS_L1, ISS_L2)
GEO = row(19548, GEO_NAME, GEO_L1, GEO_L2)
# The same orbit under a different catalogue number: separation is identically
# zero, which is the one answer that needs no tolerance.
CO_ORBITAL = row(99999, "TWIN", ISS_L1, ISS_L2)


# --- the shell filter ------------------------------------------------------


def test_geostationary_cannot_overlap_a_leo_shell():
    kept, report = conjunction.shell_candidates(ISS, [GEO], threshold_km=10.0)
    assert kept == []
    assert report["considered"] == 1
    assert report["overlapping"] == 0


def test_co_orbital_object_survives_the_filter():
    kept, report = conjunction.shell_candidates(ISS, [CO_ORBITAL],
                                                threshold_km=10.0)
    assert [k["norad_id"] for k in kept] == [99999]
    assert report["overlapping"] == 1


def test_the_target_never_screens_against_itself():
    kept, _ = conjunction.shell_candidates(ISS, [ISS], threshold_km=10.0)
    assert kept == []


def test_candidate_ceiling_truncates_by_shell_proximity_and_says_so():
    """
    Truncation must be principled and reported, never silent.

    Nine co-orbital twins with one candidate slot means eight dropped, and the
    caller has to be able to see that the neighbourhood was understated.
    """
    twins = [row(90000 + i, f"TWIN {i}", ISS_L1, ISS_L2) for i in range(9)]
    kept, report = conjunction.shell_candidates(ISS, twins, threshold_km=10.0,
                                                max_candidates=1)
    assert len(kept) == 1
    assert report["overlapping"] == 9
    assert report["dropped"] == 8


def test_unusable_mean_motion_is_skipped_not_crashed():
    broken = row(90100, "BROKEN", ISS_L1, ISS_L2, mean_motion=0.0)
    kept, report = conjunction.shell_candidates(ISS, [broken], threshold_km=10.0)
    assert kept == []
    assert report["considered"] == 1


# --- bracketing ------------------------------------------------------------


def test_each_run_below_the_gate_yields_one_approach():
    series = np.array([100.0, 40.0, 5.0, 40.0, 100.0, 30.0, 90.0])
    runs = conjunction.approach_runs(series, gate_km=50.0)
    assert [r[0] for r in runs] == [2, 5]
    assert runs[0][1:] == (1, 3)      # the run spans indices 1..3
    assert runs[1][1:] == (5, 5)


def test_dips_above_the_gate_are_ignored():
    series = np.array([100.0, 80.0, 100.0])
    assert conjunction.approach_runs(series, gate_km=50.0) == []


def test_a_flat_series_is_one_approach_not_one_per_sample():
    """
    The defect this replaced, found against the real catalogue.

    The ISS shares its orbit with docked modules whose element sets are
    effectively identical, so their separation is a flat zero across the whole
    window. Treating every local minimum as an approach made every sample of a
    flat series a minimum, and screening the ISS returned 2,162 "conjunctions"
    with Poisk -- one per grid point. One run is one approach.
    """
    flat = np.zeros(500)
    runs = conjunction.approach_runs(flat, gate_km=50.0)
    assert len(runs) == 1
    assert runs[0][1:] == (0, 499)


def test_runs_keep_endpoints():
    """
    An approach whose true minimum lies just outside the window still has its
    best in-window sample at an edge. Dropping it would silently shorten the
    reported window.
    """
    rising = np.array([5.0, 40.0, 100.0])
    assert [r[0] for r in conjunction.approach_runs(rising, 50.0)] == [0]
    falling = np.array([100.0, 40.0, 5.0])
    assert [r[0] for r in conjunction.approach_runs(falling, 50.0)] == [2]


# --- end to end ------------------------------------------------------------


def test_identical_orbits_are_found_at_zero_separation():
    approaches, report = conjunction.screen(
        ISS, [CO_ORBITAL], start=WHEN, hours=2.0, threshold_km=10.0)
    assert approaches, report
    closest = approaches[0]
    assert closest["norad_id"] == 99999
    assert closest["miss_distance_km"] == pytest.approx(0.0, abs=1e-6)
    assert closest["relative_speed_kms"] == pytest.approx(0.0, abs=1e-6)
    # The ISS orbits at roughly 415 km; the record should say so.
    assert 380.0 < closest["altitude_km"] < 460.0


def test_geostationary_object_produces_no_approaches():
    approaches, report = conjunction.screen(
        ISS, [GEO], start=WHEN, hours=2.0, threshold_km=10.0)
    assert approaches == []
    assert report["filter"]["overlapping"] == 0
    # Filtered before propagation, which is the whole point of the shell test.
    assert report.get("candidates_propagated") is None


def test_report_states_the_window_threshold_and_gate():
    _, report = conjunction.screen(ISS, [CO_ORBITAL], start=WHEN, hours=1.0,
                                   threshold_km=25.0, step_seconds=60.0)
    assert report["threshold_km"] == 25.0
    assert report["coarse_step_s"] == 60.0
    # Gate = threshold + the furthest two objects can close in half a step.
    assert report["gate_km"] == pytest.approx(
        25.0 + conjunction.MAX_RELATIVE_SPEED_KMS * 30.0, abs=0.1)
    assert report["window_start_utc"] == "2026-08-06T12:00:00Z"
    assert report["window_end_utc"] == "2026-08-06T13:00:00Z"


def test_every_response_carries_the_accuracy_note():
    """
    The caveat is not optional decoration.

    A miss distance of a few kilometres from TLEs is inside the position error
    of the elements it was computed from, and any consumer of this endpoint
    has to be told so.
    """
    _, report = conjunction.screen(ISS, [], start=WHEN, hours=1.0)
    assert "not a conjunction assessment" in report["accuracy_note"]


def test_a_co_orbital_pair_is_one_row_and_is_labelled():
    """
    Permanent proximity is not a series of conjunctions.

    A twin of the target never leaves the threshold, so it must produce a
    single labelled row rather than one row per grid sample -- otherwise real
    approaches are buried under thousands of entries for a docked module.
    """
    approaches, report = conjunction.screen(
        ISS, [CO_ORBITAL], start=WHEN, hours=3.0, threshold_km=10.0)
    assert len(approaches) == 1
    assert approaches[0]["co_orbital"] is True
    assert approaches[0]["proximity_s"] >= 3 * 3600 * 0.9
    assert report["co_orbital"] == 1


def test_unusable_target_elements_report_rather_than_raise():
    broken = row(1, "BROKEN", "not a tle", "not a tle either", mean_motion=15.5)
    approaches, report = conjunction.screen(broken, [ISS], start=WHEN, hours=1.0)
    assert approaches == []
    assert "error" in report
