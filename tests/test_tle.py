"""TLE parsing and validation."""

from datetime import datetime, timezone

import pytest

from catalog.fetch import (
    decode_satnum,
    parse_tle_bundle,
    parse_tle_epoch,
    tle_checksum,
    validate_tle,
)
from conftest import ISS_L1, ISS_L2, ISS_NAME


def test_checksum_matches_published_digit():
    # The last character of a real TLE line is its own mod-10 checksum.
    assert tle_checksum(ISS_L1) == int(ISS_L1[68])
    assert tle_checksum(ISS_L2) == int(ISS_L2[68])


def test_checksum_counts_minus_as_one():
    line = "1 25544U 98067A   26218.05391056 -.00003997  00000+0  79690-4 0  999"
    # Two extra minus signs relative to the '.00003997' form.
    plain = line.replace("-", " ")
    assert (tle_checksum(line) - tle_checksum(plain)) % 10 == 2


def test_decode_satnum_plain_and_alpha5():
    assert decode_satnum("25544") == 25544
    assert decode_satnum("00005") == 5
    # Alpha-5: 'A' is the first letter and stands for the 10th ten-thousand.
    assert decode_satnum("A0000") == 100000
    assert decode_satnum("B1234") == 111234
    # I and O are skipped because they read as 1 and 0.
    assert decode_satnum("I0000") is None
    assert decode_satnum("O0000") is None
    assert decode_satnum("J0000") == 180000


def test_epoch_parsing_and_pivot():
    epoch = parse_tle_epoch(ISS_L1)
    assert epoch == datetime(2026, 8, 6, 1, 17, 37, 833984, tzinfo=timezone.utc).replace(
        microsecond=epoch.microsecond)
    assert epoch.year == 2026 and epoch.month == 8 and epoch.day == 6

    # Two-digit year pivots at 57: 56 -> 2056, 57 -> 1957 (Sputnik).
    l1_56 = "1 00005U 58002B   56001.00000000  .00000000  00000+0  00000+0 0  9990"
    l1_57 = "1 00005U 58002B   57001.00000000  .00000000  00000+0  00000+0 0  9990"
    assert parse_tle_epoch(l1_56).year == 2056
    assert parse_tle_epoch(l1_57).year == 1957


def test_validate_accepts_real_tle():
    rec = validate_tle(ISS_NAME, ISS_L1, ISS_L2)
    assert rec is not None
    assert rec["norad_id"] == 25544
    assert rec["intl_designator"] == "98067A"
    assert rec["classification"] == "U"
    assert rec["mean_motion"] == pytest.approx(15.49359774)
    assert rec["inclination"] == pytest.approx(51.6321)
    assert rec["eccentricity"] == pytest.approx(0.0007216)


def test_validate_rejects_corruption():
    # A corrupt TLE does not make SGP4 raise -- it makes it lie. These must
    # all be caught here, before anything reaches the store.
    wrong_digit = str((int(ISS_L1[68]) + 1) % 10)
    assert validate_tle("X", ISS_L1[:68] + wrong_digit, ISS_L2) is None, "bad checksum"
    assert validate_tle("X", ISS_L1[:50], ISS_L2) is None, "truncated line"
    assert validate_tle("X", ISS_L2, ISS_L1) is None, "swapped lines"
    mismatched = "2 25545" + ISS_L2[7:]
    assert validate_tle("X", ISS_L1, mismatched) is None, "catalogue number mismatch"


def test_validate_accepts_high_eccentricity_deep_space():
    """
    Chandra, Cluster and MMS are real objects with multi-day periods.

    A mean-motion floor set for LEO silently discards exactly the eccentric
    orbits this tracker gives their own regime colour, so this is a
    regression test for a real bug.
    """
    cxo1 = "1 25867U 99040B   26219.62335758  .00000859  00000+0  00000+0 0  9999"
    cxo2 = "2 25867  56.9010 115.2631 7761290 309.8051   0.4898  0.37804746 17510"
    rec = validate_tle("CXO", cxo1, cxo2)
    assert rec is not None
    assert rec["eccentricity"] == pytest.approx(0.776129)
    assert rec["mean_motion"] == pytest.approx(0.37804746)

    mms1 = "1 40482U 15011A   26218.33341435 -.00001592  00000+0  00000+0 0  9997"
    mms2 = "2 40482  72.6796 348.1822 8280645 168.5623  13.6745  0.28355951  1396"
    assert validate_tle("MMS 1", mms1, mms2) is not None


def test_parse_bundle_survives_desync_and_crlf():
    # CelesTrak serves these files with '\r\r\n' terminators.
    text = f"{ISS_NAME}\r\r\n{ISS_L1}\r\r\n{ISS_L2}\r\r\n"
    records, rejected = parse_tle_bundle(text, source="test")
    assert len(records) == 1 and rejected == 0
    assert records[0]["norad_id"] == 25544

    # A junk line in the middle must cost one record, not the whole file.
    text2 = (f"{ISS_NAME}\n{ISS_L1}\n{ISS_L2}\n"
             f"GARBAGE\nnot a tle line\n"
             f"{ISS_NAME}\n{ISS_L1}\n{ISS_L2}\n")
    records2, rejected2 = parse_tle_bundle(text2)
    assert len(records2) >= 1
    assert rejected2 >= 1


def test_parse_bundle_handles_truncated_tail():
    text = f"{ISS_NAME}\n{ISS_L1}\n{ISS_L2}\nTRUNCATED OBJECT\n{ISS_L1}\n"
    records, rejected = parse_tle_bundle(text)
    assert len(records) == 1
    assert rejected >= 1
