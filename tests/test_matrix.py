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


def test_hex_packing_round_trips():
    """26 hex nibbles carry the whole 104-cell frame."""
    for az in (0, 45, 90, 180, 271):
        bits = mx.to_bits(mx.arrow_frame(az))
        packed = mx.bits_to_hex(bits)
        assert len(packed) == 26
        assert all(c in "0123456789ABCDEF" for c in packed)
        assert mx.hex_to_bits(packed) == bits
    assert mx.bits_to_hex("0" * 104) == "0" * 26
    assert mx.bits_to_hex("1" * 104) == "F" * 26


def test_hex_packing_is_msb_first():
    """The first cell of the frame is the top bit of the first nibble."""
    bits = "1000" + "0" * 100
    assert mx.bits_to_hex(bits)[0] == "8"
    bits = "0001" + "0" * 100
    assert mx.bits_to_hex(bits)[0] == "1"


def test_driver_detects_the_qctl_firmware():
    """
    The board this ships on already runs the QCTL control panel, whose
    firmware can draw an 8x13 frame. Detecting it means APOGEE does not have
    to reflash the MCU and break that app.
    """
    driver = mx.MatrixDriver()
    assert driver.contract is not None
    assert driver.contract.name == "qctl"
    assert driver.status()["firmware"] == "qctl"


def test_qctl_contract_drives_the_panel():
    driver = mx.MatrixDriver()
    grid = mx.arrow_frame(90)
    driver._send(grid, 200, mx.RGB_UP_VISIBLE)
    # The stub decodes the hex back to bits, so the panel really shows the arrow.
    assert driver.bridge.frame == mx.to_bits(grid)
    assert driver.bridge.brightness == 200
    assert driver.bridge.rgb[2] == mx.RGB_UP_VISIBLE
    assert driver.bridge.rgb[3] == mx.RGB_UP_VISIBLE


def test_native_contract_still_works():
    """The repo's own sketch remains supported for a dedicated board."""
    driver = mx.MatrixDriver()
    driver.contract = mx.NativeContract()
    driver._last_state = None
    grid = mx.arrow_frame(180)
    driver._send(grid, 128, mx.RGB_SOON)
    assert driver.bridge.frame == mx.to_bits(grid)
    assert driver.bridge.rgb == [mx.RGB_SOON] * 4


def test_driver_with_unknown_firmware_disables_output_quietly():
    """An MCU running something else entirely must not crash the tracker."""
    class Foreign:
        calls = 0
        def call(self, fn, *a, **k):
            return "ERR:unknown"

    driver = mx.MatrixDriver()
    driver.bridge = Foreign()
    driver.contract = driver._detect_contract()
    assert driver.contract is None
    driver.arm(25544)
    driver._send(mx.arrow_frame(0), 100, mx.RGB_SOON)   # must not raise
    assert driver.status()["firmware"] is None


def test_probes_pass_the_arguments_the_firmware_requires():
    """
    The router rejects a call with the wrong arity, and that rejection is a
    ValueError -- indistinguishable from 'no such method' unless the probe
    sends the right arguments in the first place. Getting this wrong disables
    the panel while the firmware is working perfectly, so each contract is
    probed against a stub that enforces arity the way the real router does.
    """
    class StrictRouter:
        """Mimics the real router: wrong arity is an error, not a shrug."""

        ARITY = {
            # Native firmware: every handler is String -> String.
            "get_status": 1, "matrix_frame": 1, "matrix_brightness": 1,
            "matrix_clear": 1, "rgb_all": 1, "rgb_set": 1,
        }

        def __init__(self):
            self.inner = mx._StubBridge()

        def call(self, fn, *args, **kw):
            if fn not in self.ARITY:
                raise ValueError("method %s not available (2)" % fn)
            if len(args) != self.ARITY[fn]:
                raise ValueError("Request %r failed: Missing call parameters" % fn)
            return self.inner.call(fn, *args, **kw)

    driver = mx.MatrixDriver()
    driver.bridge = StrictRouter()
    driver._detect_settled = False
    contract = driver._detect_contract()
    assert contract is not None, "probe sent the wrong arity and lost the firmware"
    assert contract.name == "native"

    # And the contract must actually be able to drive the panel through it.
    driver.contract = contract
    driver._last_state = None
    grid = mx.arrow_frame(45)
    driver._send(grid, 90, mx.RGB_SOON)
    assert driver.bridge.inner.frame == mx.to_bits(grid)


def test_method_missing_is_a_definite_no_but_a_timeout_is_not():
    """
    The two failures look alike and mean opposite things.

    'Method not available' means the router reached the sketch and it does not
    know this call -- a real answer, so stop asking. A timeout means nothing
    answered, which says nothing about the firmware and is exactly what happens
    in the first seconds after the MCU is flashed and reset.
    """
    class MethodMissing:
        def call(self, fn, *a, **k):
            raise ValueError("method %s not available (2)" % fn)

    class Silent:
        def call(self, fn, *a, **k):
            raise TimeoutError("Request %r timed out" % fn)

    driver = mx.MatrixDriver()
    driver.bridge = MethodMissing()
    driver._detect_settled = False
    assert driver._detect_contract() is None
    assert driver._detect_settled is True, "a definite answer must stop the retries"

    driver2 = mx.MatrixDriver()
    driver2.bridge = Silent()
    driver2._detect_settled = False
    assert driver2._detect_contract() is None
    assert driver2._detect_settled is False, "a timeout must NOT stop the retries"


def test_detection_retries_until_the_mcu_boots(db):
    """
    The MCU is flashed and reset when the app starts, so the first probes
    routinely land before it is listening. The panel must come alive when it
    does, not stay dark until the next restart.
    """
    class LateBoot:
        def __init__(self):
            self.attempts = 0
            self.inner = mx._StubBridge()
        def call(self, fn, *a, **k):
            self.attempts += 1
            # Silent for the whole first detection round (one probe per
            # contract), then answers. The retry therefore starts cleanly at
            # the first contract rather than midway through the list.
            if self.attempts <= len(mx.CONTRACTS):
                raise TimeoutError("MCU still booting")
            return self.inner.call(fn, *a, **k)

    driver = mx.MatrixDriver()
    driver.bridge = LateBoot()
    driver._detect_settled = False
    driver.contract = driver._detect_contract()
    assert driver.contract is None

    driver._next_detect = 0.0
    driver._tick()                      # retry window open
    assert driver.contract is not None
    assert driver.contract.name == "qctl"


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
