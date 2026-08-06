"""
Doppler shift for satellite radio links.

    delta_f = -f * (range_rate / c)

Negative range rate (closing) gives a positive shift, which is why the sign is
there. The classical first-order expression is used throughout: an LEO
satellite's 7.7 km/s is 2.6e-5 c, so the relativistic correction is of order
3e-10 -- about 0.04 Hz on a 145 MHz downlink, which is far below the tuning
resolution of any radio you would point at it.
"""

from __future__ import annotations

from typing import Any, Iterable

SPEED_OF_LIGHT_KMS = 299_792.458


def doppler_shift_hz(frequency_hz: float, range_rate_kms: float) -> float:
    """Shift in hertz. Positive means the received signal is high of nominal."""
    return -float(frequency_hz) * float(range_rate_kms) / SPEED_OF_LIGHT_KMS


def observed_frequency_hz(frequency_hz: float, range_rate_kms: float) -> float:
    """Frequency to tune the receiver to right now."""
    return float(frequency_hz) + doppler_shift_hz(frequency_hz, range_rate_kms)


def uplink_frequency_hz(frequency_hz: float, range_rate_kms: float) -> float:
    """
    Frequency to transmit on so the satellite receives its nominal frequency.

    The correction is the opposite sign to the downlink: you tune *down* when
    approaching so that the shift on the way up lands on the satellite's
    receiver.
    """
    return float(frequency_hz) - doppler_shift_hz(frequency_hz, range_rate_kms)


def max_shift_hz(frequency_hz: float, max_range_rate_kms: float = 7.5) -> float:
    """
    Total width of the Doppler excursion across a pass, for tuning guidance.

    The default assumes a fast overhead LEO pass; a high pass sweeps the full
    range in under a minute around closest approach.
    """
    return 2.0 * abs(doppler_shift_hz(frequency_hz, max_range_rate_kms))


def annotate_transmitters(transmitters: Iterable[Any],
                          range_rate_kms: float | None) -> list[dict[str, Any]]:
    """
    Attach live Doppler-corrected frequencies to a satellite's transmitters.

    Rows without a usable downlink frequency are passed through untouched
    rather than dropped, so the UI can still show the mode and description.
    """
    out: list[dict[str, Any]] = []
    for tx in transmitters:
        row = dict(tx)
        down = row.get("downlink_hz")
        up = row.get("uplink_hz")
        if range_rate_kms is not None:
            if down:
                row["downlink_observed_hz"] = observed_frequency_hz(down, range_rate_kms)
                row["downlink_shift_hz"] = doppler_shift_hz(down, range_rate_kms)
            if up:
                row["uplink_tune_hz"] = uplink_frequency_hz(up, range_rate_kms)
                row["uplink_shift_hz"] = -doppler_shift_hz(up, range_rate_kms)
        if down:
            row["max_shift_hz"] = max_shift_hz(down)
        out.append(row)
    return out
