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

# Pass-state colours for the four RGB LEDs. Hue carries the same meaning as
# the GUI: warm for a satellite you can actually see, cool for one that is up
# but eclipsed or the sky is too bright.
RGB_IDLE = (0, 0, 0)
RGB_SOON = (40, 25, 0)          # pass within 10 minutes
RGB_IMMINENT = (120, 60, 0)     # AOS within 60 seconds
RGB_UP_ECLIPSED = (0, 40, 60)   # overhead but not observable
RGB_UP_VISIBLE = (150, 130, 60) # overhead and naked-eye visible


class _StubBridge:
    """
    Off-board stand-in so the whole stack runs on a laptop.

    It records the last frame so tests and the /api/hardware endpoint can
    assert on what *would* have been drawn.
    """

    def __init__(self) -> None:
        self.frame = "0" * FRAME_LEN
        self.brightness = 128
        self.rgb = [(0, 0, 0)] * 4
        self.calls = 0

    def call(self, fn: str, arg: str = "") -> str:
        self.calls += 1
        if fn == "matrix_frame":
            if len(arg) != FRAME_LEN:
                return "ERR:len"
            self.frame = arg
            return "OK"
        if fn == "matrix_brightness":
            self.brightness = max(0, min(255, int(arg or 0)))
            return "OK"
        if fn == "rgb_set":
            parts = arg.split(",")
            if len(parts) != 4:
                return "ERR:args"
            i, r, g, b = (int(p) for p in parts)
            if 0 <= i < 4:
                self.rgb[i] = (r, g, b)
            return "OK"
        if fn == "rgb_all":
            r, g, b = (int(p) for p in arg.split(","))
            self.rgb = [(r, g, b)] * 4
            return "OK"
        if fn == "get_status":
            return f"STUB|{self.brightness}|0"
        return "ERR:unknown"


def _make_bridge() -> tuple[Any, bool]:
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
        self.bridge, self.hardware = _make_bridge()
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

        if not self.hardware:
            log.info("no Bridge available -- LED output goes to an in-memory stub")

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
        self._call("matrix_frame", "0" * FRAME_LEN)
        self._call("rgb_all", "0,0,0")

    def arm(self, norad_id: int, observer_id: str = "default") -> None:
        with self._lock:
            self.armed_norad = int(norad_id)
            self.observer_id = observer_id
            self._flash_until = 0.0
        log.info("matrix armed on NORAD %d", norad_id)

    def disarm(self) -> None:
        with self._lock:
            self.armed_norad = None
        self._call("matrix_frame", "0" * FRAME_LEN)
        self._call("rgb_all", "0,0,0")
        log.info("matrix disarmed")

    def status(self) -> dict[str, Any]:
        frame = getattr(self.bridge, "frame", None)
        return {
            "available": True,
            "hardware": self.hardware,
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

    def _call(self, fn: str, arg: str = "") -> str | None:
        try:
            with self._lock:
                return self.bridge.call(fn, arg)
        except Exception as exc:  # noqa: BLE001 - transport errors are non-fatal
            self.error_count += 1
            self.last_error = f"{fn}: {exc}"
            log.debug("bridge call %s failed: %s", fn, exc)
            return None

    def _send(self, grid: list[list[int]], brightness: int,
              rgb: tuple[int, int, int]) -> None:
        """Push a frame, skipping the Bridge entirely when nothing changed."""
        bits = to_bits(grid)
        state = (bits, brightness, rgb)
        if state == self._last_state:
            return
        if self._last_state is None or state[0] != self._last_state[0]:
            self._call("matrix_frame", bits)
            self.frames_sent += 1
        if self._last_state is None or state[1] != self._last_state[1]:
            self._call("matrix_brightness", str(brightness))
        if self._last_state is None or state[2] != self._last_state[2]:
            self._call("rgb_all", "%d,%d,%d" % rgb)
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
