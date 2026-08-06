"""Doppler shift."""

import pytest

from astro.doppler import (
    SPEED_OF_LIGHT_KMS,
    annotate_transmitters,
    doppler_shift_hz,
    max_shift_hz,
    observed_frequency_hz,
    uplink_frequency_hz,
)

# The ISS voice downlink -- the frequency the astronomy club will actually
# point a handheld at.
ISS_VOICE_HZ = 145_800_000.0


def test_closing_satellite_shifts_high():
    """Approaching means negative range rate, which raises the frequency."""
    shift = doppler_shift_hz(ISS_VOICE_HZ, -7.5)
    assert shift > 0
    assert shift == pytest.approx(ISS_VOICE_HZ * 7.5 / SPEED_OF_LIGHT_KMS, rel=1e-12)
    assert shift == pytest.approx(3647.5, abs=1.0)


def test_receding_satellite_shifts_low():
    assert doppler_shift_hz(ISS_VOICE_HZ, 7.5) == pytest.approx(-3647.5, abs=1.0)


def test_no_shift_at_closest_approach():
    """Range rate passes through zero at TCA; so must the shift."""
    assert doppler_shift_hz(ISS_VOICE_HZ, 0.0) == 0.0
    assert observed_frequency_hz(ISS_VOICE_HZ, 0.0) == ISS_VOICE_HZ


def test_uplink_correction_is_the_opposite_sign():
    """
    Transmit low while the satellite closes, so the shift on the way up lands
    on its receiver. Getting this backwards doubles the error instead of
    cancelling it.
    """
    rate = -7.5
    assert observed_frequency_hz(ISS_VOICE_HZ, rate) > ISS_VOICE_HZ
    assert uplink_frequency_hz(ISS_VOICE_HZ, rate) < ISS_VOICE_HZ
    down = observed_frequency_hz(ISS_VOICE_HZ, rate) - ISS_VOICE_HZ
    up = ISS_VOICE_HZ - uplink_frequency_hz(ISS_VOICE_HZ, rate)
    assert down == pytest.approx(up, rel=1e-12)


def test_shift_scales_with_frequency():
    """A 435 MHz downlink swings three times as far as a 145 MHz one."""
    vhf = doppler_shift_hz(145_800_000.0, -7.5)
    uhf = doppler_shift_hz(437_000_000.0, -7.5)
    assert uhf / vhf == pytest.approx(437.0 / 145.8, rel=1e-9)


def test_total_excursion_across_a_pass():
    """~7.3 kHz on 2 m, which is why you retune during an overhead pass."""
    assert max_shift_hz(ISS_VOICE_HZ) == pytest.approx(7295.0, abs=5.0)


def test_annotate_transmitters_adds_live_tuning():
    rows = [
        {"uuid": "a", "norad_id": 25544, "downlink_hz": ISS_VOICE_HZ,
         "uplink_hz": 145_990_000.0, "mode": "FM", "description": "Voice"},
        {"uuid": "b", "norad_id": 25544, "downlink_hz": None, "uplink_hz": None,
         "mode": "unknown", "description": "No frequency on file"},
    ]
    out = annotate_transmitters(rows, range_rate_kms=-5.0)
    assert out[0]["downlink_observed_hz"] > ISS_VOICE_HZ
    assert out[0]["uplink_tune_hz"] < 145_990_000.0
    assert out[0]["max_shift_hz"] > 0
    # A row with no frequency is kept, not dropped: mode and description are
    # still worth showing.
    assert out[1]["uuid"] == "b"
    assert "downlink_observed_hz" not in out[1]


def test_annotate_without_a_range_rate_is_safe():
    """Before the first fix there is no range rate; nothing may be invented."""
    rows = [{"uuid": "a", "norad_id": 25544, "downlink_hz": ISS_VOICE_HZ,
             "uplink_hz": None}]
    out = annotate_transmitters(rows, range_rate_kms=None)
    assert "downlink_observed_hz" not in out[0]
    assert out[0]["max_shift_hz"] > 0
