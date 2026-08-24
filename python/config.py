"""
APOGEE configuration.

Every tunable lives here and is overridable by environment variable, so the
board and a development laptop can differ without code changes.
"""

from __future__ import annotations

import os
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
PYTHON_DIR = PROJECT_DIR / "python"
STATIC_DIR = PYTHON_DIR / "static"


def _env_path(name: str, default: Path) -> Path:
    raw = os.environ.get(name, "").strip()
    return Path(raw).expanduser() if raw else default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


# --- Storage ---------------------------------------------------------------


APP_LAB_MOUNT = Path("/app")


def _default_data_dir(app_mount: Path | None = None) -> Path:
    """
    Where the catalogue and HTTP cache live.

    Under Arduino App Lab the app runs in a container that is destroyed and
    recreated on every stop/start, so anything under $HOME is ephemeral. The
    app directory is bind-mounted read-write from the host at /app, and that
    is the only writable path that survives.

    Getting this wrong is not a small matter of losing a cache: every restart
    would re-fetch ~30 CelesTrak groups plus a 6.7 MB SATCAT and a 3.5 MB
    transmitter database. That is precisely the hammering the whole fetch
    layer exists to prevent, and it would leave the board useless offline
    after any restart. Observed on hardware before this was fixed.
    """
    mount = APP_LAB_MOUNT if app_mount is None else app_mount
    if mount.is_dir():
        try:
            probe = mount / ".apogee-write-probe"
            probe.touch()
            probe.unlink()
            return mount / "data"
        except OSError:
            pass
    return Path.home() / ".apogee"


DATA_DIR = _env_path("APOGEE_DATA_DIR", _default_data_dir())
DB_PATH = DATA_DIR / "apogee.db"
CACHE_DIR = DATA_DIR / "cache"

# --- Server ----------------------------------------------------------------
PORT = _env_int("APOGEE_PORT", 8090)
HOST = os.environ.get("APOGEE_HOST", "0.0.0.0")

# --- Catalogue -------------------------------------------------------------
CELESTRAK_BASE = "https://celestrak.org"
GP_URL = CELESTRAK_BASE + "/NORAD/elements/gp.php"
SATCAT_URL = CELESTRAK_BASE + "/pub/satcat.csv"
SATNOGS_TRANSMITTERS_URL = "https://db.satnogs.org/api/transmitters/"

# CelesTrak asks clients not to poll aggressively. This is a hard floor, not a
# suggestion -- fetch.py refuses to hit the network inside this window.
REFRESH_INTERVAL_HOURS = _env_float("APOGEE_REFRESH_HOURS", 8.0)
MIN_FETCH_INTERVAL_HOURS = _env_float("APOGEE_MIN_FETCH_HOURS", 8.0)

# SATCAT and SatNOGS change far more slowly than orbital elements.
SATCAT_REFRESH_HOURS = _env_float("APOGEE_SATCAT_REFRESH_HOURS", 168.0)  # weekly
TRANSMITTERS_REFRESH_HOURS = _env_float("APOGEE_TX_REFRESH_HOURS", 168.0)

HTTP_TIMEOUT_SECONDS = _env_float("APOGEE_HTTP_TIMEOUT", 90.0)

# Minimum spacing between consecutive upstream requests. A full refresh walks
# ~30 groups; firing those back to back gets you a 403 from CelesTrak partway
# through, which was observed during development. The whole refresh is a
# background job that runs every 8 hours, so spending an extra minute being
# polite costs nothing.
INTER_REQUEST_DELAY_SECONDS = _env_float("APOGEE_REQUEST_SPACING", 2.5)

# How long to stand down after upstream explicitly rate-limits us (403/429).
# Retrying a 403 immediately is what turns a soft block into a hard one.
RATE_LIMIT_COOLDOWN_SECONDS = _env_float("APOGEE_RATELIMIT_COOLDOWN", 900.0)
USER_AGENT = os.environ.get(
    "APOGEE_USER_AGENT",
    "APOGEE/1.0 (self-hosted satellite tracker; +https://github.com/local/apogee)",
)

# Include debris and rocket bodies (~28k objects instead of ~11k). Off by
# default: it roughly triples propagation cost for objects nobody observes.
INCLUDE_DEBRIS = _env_bool("APOGEE_INCLUDE_DEBRIS", False)

# Categorised groups are fetched individually so each object arrives already
# labelled; `active` then runs last as the catch-all. Order matters -- the
# first group an object appears in wins, so specific groups precede general
# ones.
CATEGORY_GROUPS: tuple[tuple[str, str], ...] = (
    ("stations", "stations"),
    ("visual", "visual"),
    ("amateur", "amateur"),
    ("cubesat", "cubesat"),
    ("weather", "weather"),
    ("goes", "weather"),
    ("resource", "earth-obs"),
    ("science", "science"),
    ("geodetic", "science"),
    ("engineering", "science"),
    ("education", "science"),
    ("gps-ops", "navigation"),
    ("glo-ops", "navigation"),
    ("galileo", "navigation"),
    ("beidou", "navigation"),
    ("sbas", "navigation"),
    ("starlink", "starlink"),
    ("oneweb", "comms"),
    ("iridium-NEXT", "comms"),
    ("geo", "geostationary"),
    ("intelsat", "comms"),
    ("ses", "comms"),
    ("orbcomm", "comms"),
    ("globalstar", "comms"),
    ("military", "military"),
    ("radar", "military"),
    ("tdrss", "comms"),
    ("argos", "earth-obs"),
    ("planet", "earth-obs"),
    ("spire", "earth-obs"),
)

# Catch-all groups, fetched after the categorised ones above.
FALLBACK_GROUPS: tuple[tuple[str, str], ...] = (("active", "other"),)

DEBRIS_GROUPS: tuple[tuple[str, str], ...] = (
    ("cosmos-1408-debris", "debris"),
    ("fengyun-1c-debris", "debris"),
    ("iridium-33-debris", "debris"),
    ("cosmos-2251-debris", "debris"),
)

# --- Debris tracker --------------------------------------------------------
# The debris subsystem answers two different questions and must not conflate
# them: how much debris *exists* (SATCAT census, covers everything ever
# catalogued) and how much we can actually *propagate* (objects we hold
# elements for). See catalog/debris.py.

# Altitude bin width for the debris shell histogram, km. 50 km is fine enough
# to resolve the Fengyun-1C and Iridium/Cosmos shells as separate features
# without turning the chart into noise.
DEBRIS_SHELL_KM = _env_float("APOGEE_DEBRIS_SHELL_KM", 50.0)
DEBRIS_SHELL_MAX_KM = _env_float("APOGEE_DEBRIS_SHELL_MAX_KM", 2000.0)

# Objects with a perigee under this are in the part of the atmosphere where
# drag dominates and reentry is months away at most.
DEBRIS_REENTRY_PERIGEE_KM = _env_float("APOGEE_REENTRY_PERIGEE_KM", 300.0)
# Altitude at which an orbit is treated as having reentered, for the
# time-to-reentry estimate. Below ~120 km the remaining lifetime is hours and
# the two-body-plus-drag approximation stops meaning anything.
DEBRIS_REENTRY_ALTITUDE_KM = _env_float("APOGEE_REENTRY_ALT_KM", 120.0)

# --- Conjunction screening -------------------------------------------------
# This is a geometric close-approach search over TLEs. It is NOT a collision
# probability and is not a substitute for an operator's CDM; the honesty note
# travels with every response.
CONJUNCTION_THRESHOLD_KM = _env_float("APOGEE_CONJUNCTION_KM", 10.0)
CONJUNCTION_HOURS = _env_float("APOGEE_CONJUNCTION_HOURS", 24.0)
CONJUNCTION_COARSE_STEP_S = _env_float("APOGEE_CONJUNCTION_STEP", 60.0)
# Ceiling on how many shell-overlapping objects get propagated. A LEO target
# in a crowded shell can overlap tens of thousands of objects, and the board
# has to stay responsive.
CONJUNCTION_MAX_CANDIDATES = _env_int("APOGEE_CONJUNCTION_MAX", 4000)
# Candidates propagated per batch. Memory is batch x samples x 3 x 8 bytes,
# so 250 x 1441 x 24 = 8.6 MB -- comfortable on a 2 GB board.
CONJUNCTION_BATCH = _env_int("APOGEE_CONJUNCTION_BATCH", 250)

# --- Observer --------------------------------------------------------------
# Sensible default so a fresh install shows something real immediately.
DEFAULT_OBSERVER = {
    "id": "default",
    "name": os.environ.get("APOGEE_SITE_NAME", "Home Station"),
    "lat_deg": _env_float("APOGEE_LAT", 51.4779),
    "lon_deg": _env_float("APOGEE_LON", -0.0015),
    "alt_m": _env_float("APOGEE_ALT_M", 45.0),
}

# --- Pass prediction -------------------------------------------------------
PASS_SEARCH_HOURS = _env_float("APOGEE_PASS_HOURS", 48.0)
PASS_COARSE_STEP_SECONDS = _env_float("APOGEE_PASS_STEP", 30.0)
PASS_MIN_ELEVATION_DEG = _env_float("APOGEE_PASS_MIN_EL", 10.0)
# Sun below this at the observer counts as "dark enough to see satellites".
# -6 is civil twilight; -12 (nautical) is the stricter "properly dark".
DARKNESS_SUN_ELEVATION_DEG = _env_float("APOGEE_DARK_SUN_EL", -6.0)

# --- Hardware --------------------------------------------------------------
MATRIX_ENABLED = _env_bool("APOGEE_MATRIX", True)
MATRIX_UPDATE_HZ = _env_float("APOGEE_MATRIX_HZ", 5.0)
MATRIX_WIDTH = 13
MATRIX_HEIGHT = 8


def ensure_dirs() -> None:
    """Create the runtime directories. Safe to call repeatedly."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)


def active_groups() -> tuple[tuple[str, str], ...]:
    """The group list to fetch, honouring the debris flag."""
    groups = CATEGORY_GROUPS + FALLBACK_GROUPS
    if INCLUDE_DEBRIS:
        groups = CATEGORY_GROUPS + DEBRIS_GROUPS + FALLBACK_GROUPS
    return groups
