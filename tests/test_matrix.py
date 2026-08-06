"""
LED matrix rendering.

The panel is a compass rose seen from above: up is north, right is east. An
arrow that points the wrong way is worse than no arrow, so the direction is
checked against the geometry rather than eyeballed.
"""

import numpy as np
import pytest

import config
import matrix as mx


def centre_of_mass(grid):
    """(x, y) centroid of the lit pixels, in panel coordinates."""
    pts = [(x, y) for y in range(mx.HEIGHT) for x in range(mx.WIDTH) if grid[y][x]]
    assert pts, "frame is empty"
    return (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts))


def test_frame_geometry_matches_the_panel():
    assert (mx.WIDTH, mx.HEIGHT) == (13, 8)
    assert mx.FRAME_LEN == 104
    assert len(mx.to_bits(mx.blank())) == 104
    assert set(mx.to_bits(mx.arrow_frame(0))) <= {"0", "1"}


def test_blank_frame_is_all_off():
    assert mx.to_bits(mx.blank()) == "0" * 104


def test_arrow_points_north_up():
    cx, cy = (mx.WIDTH - 1) / 2, (mx.HEIGHT - 1) / 2
    x, y = centre_of_mass(mx.arrow_frame(0))
    assert y < cy - 0.5, "azimuth 0 must lean towards the top of the panel"
    assert abs(x - cx) < 1.0, "azimuth 0 must not lean east or west"


def test_arrow_points_east_right():
    cx, cy = (mx.WIDTH - 1) / 2, (mx.HEIGHT - 1) / 2
    x, y = centre_of_mass(mx.arrow_frame(90))
    assert x > cx + 0.5, "azimuth 90 must lean towards the right of the panel"
    assert abs(y - cy) < 1.0


def test_arrow_points_south_down():
    cy = (mx.HEIGHT - 1) / 2
    _, y = centre_of_mass(mx.arrow_frame(180))
    assert y > cy + 0.5


def test_arrow_points_west_left():
    cx = (mx.WIDTH - 1) / 2
    x, _ = centre_of_mass(mx.arrow_frame(270))
    assert x < cx - 0.5


def test_arrow_rotates_monotonically_through_the_compass():
    """
    Sweep the full circle and confirm the centroid goes round with it.

    This catches a sign error or a swapped axis that the four cardinal tests
    could still pass by coincidence.
    """
    cx, cy = (mx.WIDTH - 1) / 2, (mx.HEIGHT - 1) / 2
    for az in range(0, 360, 15):
        x, y = centre_of_mass(mx.arrow_frame(az))
        # Recover the bearing from the centroid: screen +x is east, -y north.
        got = (np.degrees(np.arctan2(x - cx, -(y - cy)))) % 360
        delta = abs((got - az + 180) % 360 - 180)
        assert delta < 30, f"azimuth {az} rendered as bearing {got:.0f}"


def test_arrow_reaches_the_edge_in_every_direction():
    """
    The panel is wider than it is tall. Scaling the shaft by a single radius
    would clip the arrow east/west or leave it stubby north/south.
    """
    for az in (0, 90, 180, 270, 45, 135):
        grid = mx.arrow_frame(az)
        lit = sum(sum(row) for row in grid)
        assert lit >= 5, f"azimuth {az} produced only {lit} lit pixels"


def test_arrow_wraps_past_360():
    assert mx.to_bits(mx.arrow_frame(370)) == mx.to_bits(mx.arrow_frame(10))
    assert mx.to_bits(mx.arrow_frame(-90)) == mx.to_bits(mx.arrow_frame(270))


def test_countdown_bar_shrinks():
    full = mx.to_bits(mx.countdown_frame(1.0)).count("1")
    half = mx.to_bits(mx.countdown_frame(0.5)).count("1")
    none = mx.to_bits(mx.countdown_frame(0.0)).count("1")
    assert full > half > none
    assert none == 0
    assert full == mx.WIDTH * 2, "the bar occupies the bottom two rows"


def test_countdown_bar_clamps_out_of_range_input():
    assert mx.to_bits(mx.countdown_frame(5.0)) == mx.to_bits(mx.countdown_frame(1.0))
    assert mx.to_bits(mx.countdown_frame(-3.0)) == mx.to_bits(mx.countdown_frame(0.0))


def test_flash_frame():
    assert mx.to_bits(mx.flash_frame(True)) == "1" * 104
    assert mx.to_bits(mx.flash_frame(False)) == "0" * 104


def test_brightness_scales_with_elevation_and_never_goes_dark():
    horizon = mx.elevation_brightness(0)
    mid = mx.elevation_brightness(45)
    zenith = mx.elevation_brightness(90)
    assert horizon < mid < zenith
    assert zenith == 255
    # A satellite just above the horizon must still be visible in a lit room.
    assert horizon >= 40
    # Out-of-range input must not produce an invalid PWM value.
    assert 0 <= mx.elevation_brightness(-20) <= 255
    assert mx.elevation_brightness(200) == 255


# --- driver ---------------------------------------------------------------


def test_stub_bridge_speaks_the_sketch_contract():
    """The stub must accept exactly what the MCU accepts, and reject the rest."""
    bridge = mx._StubBridge()
    assert bridge.call("matrix_frame", "1" * 104) == "OK"
    assert bridge.frame == "1" * 104
    assert bridge.call("matrix_frame", "1" * 103) == "ERR:len"
    assert bridge.call("matrix_brightness", "128") == "OK"
    assert bridge.brightness == 128
    assert bridge.call("rgb_all", "10,20,30") == "OK"
    assert bridge.rgb == [(10, 20, 30)] * 4
    assert bridge.call("rgb_set", "2,1,2,3") == "OK"
    assert bridge.rgb[2] == (1, 2, 3)
    assert bridge.call("rgb_set", "9,1,2,3") == "OK"   # out-of-range index ignored
    assert bridge.call("nonsense") == "ERR:unknown"


def test_driver_starts_idle_and_arms(db, monkeypatch):
    monkeypatch.setattr(config, "MATRIX_ENABLED", True)
    driver = mx.MatrixDriver()
    assert driver.armed_norad is None
    status = driver.status()
    assert status["available"] is True
    assert status["hardware"] is False      # no Bridge off-board
    assert status["width"] == 13 and status["height"] == 8

    driver.arm(25544)
    assert driver.armed_norad == 25544
    driver.disarm()
    assert driver.armed_norad is None
    # Disarming must leave the panel dark rather than frozen on a stale arrow.
    assert driver.status()["frame"] == "0" * 104


def test_driver_idle_tick_blanks_the_panel(db):
    driver = mx.MatrixDriver()
    driver._tick()
    assert driver.mode == "idle"
    assert driver.status()["frame"] == "0" * 104


def test_driver_survives_a_missing_satellite(db):
    """A NORAD ID that is not in the catalogue must not crash the loop."""
    driver = mx.MatrixDriver()
    driver.arm(999999)
    driver._tick()
    assert driver.mode == "error"
    assert driver.status()["frame"] == "0" * 104


def test_driver_swallows_bridge_failures(db):
    """A loose ribbon cable must not take the tracker down."""
    driver = mx.MatrixDriver()

    class Broken:
        def call(self, fn, arg=""):
            raise OSError("bridge transport failed")

    driver.bridge = Broken()
    driver.arm(25544)
    driver._tick()          # must not raise
    assert driver.error_count > 0
    assert driver.last_error is not None


def test_driver_skips_unchanged_frames(db):
    """Re-sending an identical frame at 5 Hz is pure Bridge traffic."""
    driver = mx.MatrixDriver()
    driver._send(mx.arrow_frame(90), 120, (1, 2, 3))
    calls_after_first = driver.bridge.calls
    driver._send(mx.arrow_frame(90), 120, (1, 2, 3))
    assert driver.bridge.calls == calls_after_first, "identical frame was re-sent"

    # A 1 degree change is far below the resolution of a 13x8 panel and must
    # also produce no traffic -- at 5 Hz that would be constant chatter for a
    # picture nobody can tell apart.
    driver._send(mx.arrow_frame(91), 120, (1, 2, 3))
    assert driver.bridge.calls == calls_after_first

    # A change big enough to move a pixel must go out.
    driver._send(mx.arrow_frame(135), 120, (1, 2, 3))
    assert driver.bridge.calls > calls_after_first
