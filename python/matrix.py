"""
LED matrix and RGB output -- the part no web tracker can do.

Division of labour, matching the QCTL / LED Matrix Studio contract already
used on this board: **Python does the geometry, the MCU does the driving.**
This module computes what the panel should show and pushes complete frames
over the Router Bridge at a few hertz; the sketch owns timing, refresh and
current limiting.

Bridge RPC contract (implemented in sketch/sketch.ino):

    matrix_frame(bits)      104 characters of '0'/'1', row-major, 13 wide by
                            8 tall. Returns "OK".
    matrix_brightness(n)    0-255. Returns "OK".
    rgb_set(i,r,g,b)        one LED, 0-3, components 0-255. Returns "OK".
    rgb_all(r,g,b)          all four at once, saving three round trips.
    get_status()            "<mode>|<brightness>|<armed>" for the UI.

The frame is a bit string rather than packed bytes deliberately: it is what
the existing sketch on this board already speaks, it survives the Bridge's
text transport without escaping, and 104 characters at 5 Hz is 520 B/s.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import config
from astro.passes import Observer, current_look
from catalog import store

log = logging.getLogger("apogee.matrix")

WIDTH = config.MATRIX_WIDTH    # 13
HEIGHT = config.MATRIX_HEIGHT  # 8
FRAME_LEN = WIDTH * HEIGHT     # 104

# Pass-state colours for the RGB indicators. Hue carries the same meaning as
# the GUI: warm for a satellite you can actually see, cool for one that is up
# but eclipsed or the sky is too bright.
#
# Values are full-scale rather than dimmed, because the firmware actually on
# this board drives its RGB pins digitally (`value != 0`), so any non-zero
# component is simply "on". Using 0 or 255 means the indicator reads the same
# whether the firmware does PWM or not.
RGB_IDLE = (0, 0, 0)
RGB_SOON = (255, 255, 0)          # amber: pass within 10 minutes
RGB_IMMINENT = (255, 0, 0)        # red:   AOS within 60 seconds
RGB_UP_ECLIPSED = (0, 0, 255)     # blue:  overhead but not observable
RGB_UP_VISIBLE = (255, 255, 255)  # white: overhead and observable


def bits_to_hex(bits: str) -> str:
    """
    Pack a 104-character bit string into 26 hex nibbles, MSB first.

    The wire format the QCTL firmware expects: each hex digit carries four
    matrix cells, so a whole 8x13 frame costs 26 bytes rather than 104.
    """
    return "".join("%X" % int(bits[i:i + 4], 2) for i in range(0, FRAME_LEN, 4))


def hex_to_bits(hex26: str) -> str:
    """Inverse of bits_to_hex, so the stub and the UI can mirror the panel."""
    return "".join(bin(int(c, 16))[2:].zfill(4) for c in hex26)


# ---------------------------------------------------------------------------
# Firmware contracts
#
# Two different sketches can be on the MCU, and the driver works with either:
#
#   qctl    the control-panel firmware already flashed on this board. Typed
#           positional RPC -- mtx_frame(hex26), mtx_bright(int),
#           rgb3/rgb4(r,g,b) -- returning an integer status.
#   native  sketch/sketch.ino from this repo, for a board dedicated to APOGEE.
#           The String->String provide_safe style.
#
# Detecting rather than assuming matters. Reflashing the MCU would silently
# break whatever else on the board depends on the firmware already there, and
# if that firmware can draw what we need, using it is strictly better than
# replacing it.
# ---------------------------------------------------------------------------


class QctlContract:
    """The QCTL control-panel firmware."""

    name = "qctl"

    def probe(self, call):
        return call("fw_info")

    def frame(self, call, bits):
        return call("mtx_frame", bits_to_hex(bits))

    def brightness(self, call, level):
        return call("mtx_bright", int(level))

    def clear(self, call):
        return call("mtx_clear")

    def rgb(self, call, colour):
        r, g, b = (int(c) for c in colour)
        # Two addressable indicators on this firmware; drive both so the pass
        # state is visible from either side of the board.
        last = None
        for fn in ("rgb3", "rgb4"):
            last = call(fn, r, g, b)
        return last


class NativeContract:
    """sketch/sketch.ino from this repository."""

    name = "native"

    def probe(self, call):
        # The argument is not optional. This firmware's handlers are
        # String->String, so calling with no argument makes the router reject
        # it as "missing call parameters" -- which looks exactly like "wrong
        # firmware" and silently disables the panel.
        return call("get_status", "")

    def frame(self, call, bits):
        return call("matrix_frame", bits)

    def brightness(self, call, level):
        return call("matrix_brightness", str(int(level)))

    def clear(self, call):
        return call("matrix_clear", "")

    def rgb(self, call, colour):
        return call("rgb_all", "%d,%d,%d" % tuple(colour))


CONTRACTS = (QctlContract(), NativeContract())


class _StubBridge:
    """
    Off-board stand-in so the whole stack runs on a laptop.

    Answers both firmware contracts, and records the last frame so tests and
    /api/hardware can assert on what would have been drawn.
    """

    def __init__(self) -> None:
        self.frame = "0" * FRAME_LEN
        self.brightness = 128
        self.rgb = [(0, 0, 0)] * 4
        self.calls = 0

    def call(self, fn, *args, **kwargs):
        self.calls += 1
        arg = args[0] if args else ""
        if fn == "fw_info":
            return "stub"
        if fn == "mtx_frame":
            if not isinstance(arg, str) or len(arg) != FRAME_LEN // 4:
                return -1
            self.frame = hex_to_bits(arg)
            return 0
        if fn == "mtx_bright":
            self.brightness = max(0, min(255, int(arg or 0)))
            return 0
        if fn == "mtx_clear":
            self.frame = "0" * FRAME_LEN
            return 0
        if fn in ("rgb3", "rgb4"):
            if len(args) != 3:
                return -1
            self.rgb[2 if fn == "rgb3" else 3] = tuple(int(a) for a in args)
            return 0
        if fn == "matrix_frame":
            if len(arg) != FRAME_LEN:
                return "ERR:len"
            self.frame = arg
            return "OK"
        if fn == "matrix_brightness":
            self.brightness = max(0, min(255, int(arg or 0)))
            return "OK"
        if fn == "matrix_clear":
            self.frame = "0" * FRAME_LEN
            return "OK"
        if fn == "rgb_all":
            r, g, b = (int(v) for v in str(arg).split(","))
            self.rgb = [(r, g, b)] * 4
            return "OK"
        if fn == "rgb_set":
            parts = [int(v) for v in str(arg).split(",")]
            if len(parts) != 4:
                return "ERR:args"
            i, r, g, b = parts
            if 0 <= i < 4:
                self.rgb[i] = (r, g, b)
            return "OK"
        if fn == "get_status":
            return "STUB|%d|0" % self.brightness
        return "ERR:unknown"


def _open_bridge():
    """Real Bridge on the board, in-memory stub anywhere else."""
    try:
        from arduino.app_utils import Bridge
        return Bridge, True
    except ImportError:
        return _StubBridge(), False


# --- frame construction ----------------------------------------------------


def blank() -> list[list[int]]:
    return [[0] * WIDTH for _ in range(HEIGHT)]


def to_bits(grid: list[list[int]]) -> str:
    return "".join("1" if grid[y][x] else "0"
                   for y in range(HEIGHT) for x in range(WIDTH))


def arrow_frame(azimuth_deg: float) -> list[list[int]]:
    """
    An arrow pointing at the target's azimuth.

    The panel is treated as a compass rose seen from above: up is north, right
    is east. The arrow is drawn from the centre outwards, with a chevron head,
    so it reads correctly at 13x8 where anything more detailed turns to mush.
    """
    grid = blank()
    # Integer centre. With 8 rows the true midpoint is 3.5, and half-pixel
    # centres make the shaft straddle two rows and the two barbs land at
    # different distances -- Python's round() uses banker's rounding, so 3.5
    # and 4.5 go opposite ways. Snapping to a pixel keeps the arrow symmetric.
    cx, cy = (WIDTH - 1) // 2, (HEIGHT - 1) // 2
    theta = math.radians(azimuth_deg % 360.0)
    # Screen coordinates: +x east, -y north (row 0 is the top).
    dx, dy = math.sin(theta), -math.cos(theta)

    # The panel is wider than it is tall, so scale the shaft to whichever edge
    # this bearing actually runs into. A single radius would clip the arrow
    # east/west and leave it stubby north/south.
    extent_x = (WIDTH - 1 - cx) if dx >= 0 else cx
    extent_y = (HEIGHT - 1 - cy) if dy >= 0 else cy
    length = min(extent_x / max(abs(dx), 1e-6), extent_y / max(abs(dy), 1e-6))

    steps = max(2, int(length * 3))
    for i in range(steps + 1):
        t = length * i / steps
        _plot(grid, cx + dx * t, cy + dy * t)

    # Chevron head: two barbs swept back from the tip.
    tip_x, tip_y = cx + dx * length, cy + dy * length
    for barb in (math.radians(140.0), math.radians(-140.0)):
        bx = dx * math.cos(barb) - dy * math.sin(barb)
        by = dx * math.sin(barb) + dy * math.cos(barb)
        for t in (1.0, 2.0):
            _plot(grid, tip_x + bx * t, tip_y + by * t)
    return grid


def _plot(grid: list[list[int]], x: float, y: float) -> None:
    """
    Light one pixel, rounding half-values consistently.

    `round()` is banker's rounding and sends .5 towards the nearest even
    integer, which breaks the symmetry of anything drawn about a centre line.
    """
    ix, iy = math.floor(x + 0.5), math.floor(y + 0.5)
    if 0 <= ix < WIDTH and 0 <= iy < HEIGHT:
        grid[iy][ix] = 1


def countdown_frame(fraction_remaining: float) -> list[list[int]]:
    """
    A shrinking bar for the run-up to AOS.

    Drawn on the bottom two rows so it can coexist with an arrow above it if
    a future mode wants both.
    """
    grid = blank()
    fraction = max(0.0, min(1.0, fraction_remaining))
    lit = int(round(fraction * WIDTH))
    for x in range(lit):
        grid[HEIGHT - 1][x] = 1
        grid[HEIGHT - 2][x] = 1
    return grid


def flash_frame(on: bool) -> list[list[int]]:
    """Full-panel flash to mark AOS."""
    return [[1] * WIDTH for _ in range(HEIGHT)] if on else blank()


def elevation_brightness(elevation_deg: float) -> int:
    """
    Brightness scaled by elevation: low on the horizon, full overhead.

    Floored at 40 so a satellite just above the horizon is still visible in a
    lit room, and squared so the ramp feels linear to the eye rather than to
    the arithmetic.
    """
    fraction = max(0.0, min(1.0, elevation_deg / 90.0))
    return int(40 + 215 * fraction ** 2)


# --- driver ----------------------------------------------------------------


class MatrixDriver:
    """
    Background loop that keeps the panel in step with the sky.

    Runs at `MATRIX_UPDATE_HZ` (default 5). Every Bridge call is serialised
    and every failure is swallowed and counted -- the tracker must not fall
    over because a ribbon cable is loose.
    """

    def __init__(self) -> None:
        self.bridge, self.hardware = _open_bridge()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

        self.armed_norad: int | None = None
        self.observer_id: str = "default"
        self.mode: str = "idle"
        self.last_error: str | None = None
        self.error_count: int = 0
        self.frames_sent: int = 0
        self._last_state: tuple | None = None
        self._flash_until: float = 0.0

        self._detect_settled = False
        self._next_detect = 0.0
        self.contract = self._detect_contract()

        if not self.hardware:
            log.info("no Bridge available -- LED output goes to an in-memory stub")
        log.info("matrix firmware contract: %s",
                 self.contract.name if self.contract else "none")

    def _detect_contract(self):
        """
        Ask the MCU which firmware it is running.

        Two failures look alike but mean opposite things, and telling them
        apart is the whole point of this method:

          * **method not available** -- the router reached the sketch and the
            sketch does not know this call. That is a definite answer: this is
            the wrong contract, so move on to the next one.
          * **timeout** -- nothing answered at all. That says nothing about
            which firmware is loaded; the MCU may simply not have finished
            booting, which is normal for the first seconds after the container
            starts. Giving up permanently here would leave the panel dark for
            the rest of the session over a race we lost by half a second.

        Returns None when detection is inconclusive, and the caller retries.
        """
        transport_silent = False

        def _probe_call(fn, *args):
            with self._lock:
                return self.bridge.call(fn, *args)
        self._probe_call = _probe_call
        for contract in CONTRACTS:
            try:
                reply = contract.probe(self._probe_call)
            except ValueError:
                # The router knows the sketch but not this method: wrong
                # contract, and a definite answer. Keep looking.
                continue
            except Exception as exc:  # noqa: BLE001
                # Timeout or transport error -- inconclusive, not negative.
                transport_silent = True
                self.last_error = "%s: %s" % (type(exc).__name__, exc)
                continue
            if reply is not None and not str(reply).startswith("ERR:"):
                return contract

        if transport_silent:
            log.info("MCU has not answered yet; will keep probing")
        else:
            log.warning("MCU is running firmware APOGEE does not recognise; "
                        "LED output disabled")
            self._detect_settled = True
        return None

    # -- lifecycle ----------------------------------------------------------

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="apogee-matrix",
                                        daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        # Leave the panel dark rather than frozen on a stale arrow.
        self._blank()

    def arm(self, norad_id: int, observer_id: str = "default") -> None:
        with self._lock:
            self.armed_norad = int(norad_id)
            self.observer_id = observer_id
            self._flash_until = 0.0
        log.info("matrix armed on NORAD %d", norad_id)

    def disarm(self) -> None:
        with self._lock:
            self.armed_norad = None
        self._blank()
        log.info("matrix disarmed")

    def _blank(self) -> None:
        """
        Dark panel, dark indicators, whichever firmware is listening.

        Routed through _send so the recorded state matches what the panel is
        actually showing. Leaving the state unset would report the panel as
        "unknown" when we know perfectly well it is blank.
        """
        if self.contract is None:
            return
        self._last_state = None          # force the write through
        self._send(blank(), 0, RGB_IDLE)

    def status(self) -> dict[str, Any]:
        # Mirror what we last sent, rather than reading it back from the MCU.
        # The real Bridge exposes no frame attribute (only the off-board stub
        # does), so relying on one meant the UI could never show the panel on
        # actual hardware -- exactly where seeing it matters.
        frame = self._last_state[0] if self._last_state else None
        return {
            "available": True,
            "hardware": self.hardware,
            "firmware": self.contract.name if self.contract else None,
            "armed_norad": self.armed_norad,
            "observer": self.observer_id,
            "mode": self.mode,
            "frames_sent": self.frames_sent,
            "errors": self.error_count,
            "last_error": self.last_error,
            "width": WIDTH,
            "height": HEIGHT,
            # Handy for the UI to mirror the panel, and for tests off-board.
            "frame": frame,
        }

    # -- bridge -------------------------------------------------------------

    def _call(self, fn: str, *args):
        try:
            with self._lock:
                return self.bridge.call(fn, *args)
        except Exception as exc:  # noqa: BLE001 - transport errors are non-fatal
            self.error_count += 1
            self.last_error = f"{fn}: {exc}"
            log.debug("bridge call %s failed: %s", fn, exc)
            return None

    def _send(self, grid: list[list[int]], brightness: int,
              rgb: tuple[int, int, int]) -> None:
        """Push a frame, skipping the Bridge entirely when nothing changed."""
        if self.contract is None:
            return
        bits = to_bits(grid)
        state = (bits, brightness, rgb)
        if state == self._last_state:
            return
        if self._last_state is None or state[0] != self._last_state[0]:
            self.contract.frame(self._call, bits)
            self.frames_sent += 1
        if self._last_state is None or state[1] != self._last_state[1]:
            self.contract.brightness(self._call, brightness)
        if self._last_state is None or state[2] != self._last_state[2]:
            self.contract.rgb(self._call, rgb)
        self._last_state = state

    # -- main loop ----------------------------------------------------------

    def _loop(self) -> None:
        period = 1.0 / max(0.5, config.MATRIX_UPDATE_HZ)
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                self._tick()
            except Exception:  # noqa: BLE001
                self.error_count += 1
                log.exception("matrix tick failed")
            elapsed = time.monotonic() - started
            self._stop.wait(max(0.0, period - elapsed))

    def _tick(self) -> None:
        # Keep probing while detection was inconclusive. The MCU is flashed and
        # reset when the app starts, so the first few probes routinely land
        # before it is listening.
        if self.contract is None and not self._detect_settled:
            now = time.monotonic()
            if now >= self._next_detect:
                self._next_detect = now + 5.0
                self.contract = self._detect_contract()
                if self.contract is not None:
                    log.info("MCU answered: firmware contract %s",
                             self.contract.name)
                    self._last_state = None

        norad = self.armed_norad
        if norad is None:
            self.mode = "idle"
            self._send(blank(), 0, RGB_IDLE)
            return

        row = store.get_satellite(norad)
        observer_row = store.get_observer(self.observer_id)
        if row is None or observer_row is None:
            self.mode = "error"
            self._send(blank(), 0, RGB_IDLE)
            return

        observer = Observer.from_row(observer_row)
        look = current_look([row], observer)

        if look:
            self._render_up(look[0])
            return

        self._render_waiting(norad)

    def _render_up(self, look: dict[str, Any]) -> None:
        """Satellite is above the horizon: point at it."""
        now = time.monotonic()
        if now < self._flash_until:
            # AOS just happened -- flash at 4 Hz before settling into the arrow.
            self.mode = "aos"
            self._send(flash_frame(int(now * 4) % 2 == 0), 255, RGB_UP_VISIBLE)
            return

        self.mode = "tracking"
        grid = arrow_frame(look["az_deg"])
        brightness = elevation_brightness(look["el_deg"])
        rgb = RGB_UP_VISIBLE if look.get("sunlit") else RGB_UP_ECLIPSED
        self._send(grid, brightness, rgb)

    def _render_waiting(self, norad: int) -> None:
        """
        Below the horizon: show the countdown to the next AOS.

        Passes come from the cached table rather than being recomputed, so
        this loop stays cheap enough to run at 5 Hz.
        """
        now = datetime.now(timezone.utc)
        upcoming = store.query_passes(
            self.observer_id, now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            (now + timedelta(hours=12)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            norad_id=norad, limit=1)

        if not upcoming:
            self.mode = "waiting"
            self._send(blank(), 0, RGB_IDLE)
            return

        aos = store.parse_iso(upcoming[0]["aos_utc"])
        if aos is None:
            self.mode = "waiting"
            self._send(blank(), 0, RGB_IDLE)
            return

        seconds = (aos - now).total_seconds()
        visible = bool(upcoming[0].get("illuminated"))

        if seconds <= 0:
            # The pass has begun but the object is not up yet by our own
            # geometry; arm the flash so AOS is unmistakable when it arrives.
            self._flash_until = time.monotonic() + 3.0
            self.mode = "aos"
            self._send(flash_frame(True), 255, RGB_IMMINENT)
            return

        if seconds <= 60:
            self.mode = "imminent"
            self._send(countdown_frame(seconds / 60.0), 200, RGB_IMMINENT)
            return

        if seconds <= 600:
            self.mode = "soon"
            rgb = RGB_SOON if not visible else RGB_UP_VISIBLE
            self._send(countdown_frame(seconds / 600.0), 90, rgb)
            return

        self.mode = "waiting"
        self._send(blank(), 0, RGB_IDLE)
