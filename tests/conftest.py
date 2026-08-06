"""
Test fixtures.

The data directory is redirected to a temporary path *before* `config` is
imported anywhere, so a test run can never touch the real catalogue, and no
test is allowed to reach the network.
"""

import os
import sys
import tempfile
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="apogee-tests-"))
os.environ["APOGEE_DATA_DIR"] = str(_TMP)

PYTHON_DIR = Path(__file__).resolve().parent.parent / "python"
if str(PYTHON_DIR) not in sys.path:
    sys.path.insert(0, str(PYTHON_DIR))

import pytest  # noqa: E402

import config  # noqa: E402
from catalog import store  # noqa: E402

# A real ISS element set, frozen so every expected value in the suite stays
# meaningful. Epoch 2026-08-06T01:17:37Z.
ISS_NAME = "ISS (ZARYA)"
ISS_L1 = "1 25544U 98067A   26218.05391056  .00003997  00000+0  79690-4 0  9990"
ISS_L2 = "2 25544  51.6321  53.3065 0007216  17.1615 342.9616 15.49359774579487"

# Greenwich Observatory.
OBS_LAT, OBS_LON, OBS_ALT = 51.4779, -0.0015, 45.0


@pytest.fixture
def iss_tle():
    return ISS_NAME, ISS_L1, ISS_L2


@pytest.fixture
def observer():
    from astro.passes import Observer
    return Observer("test", "Greenwich", OBS_LAT, OBS_LON, OBS_ALT)


@pytest.fixture
def db(tmp_path, monkeypatch):
    """A fresh, isolated SQLite catalogue per test."""
    path = tmp_path / "test.db"
    monkeypatch.setattr(config, "DB_PATH", path)
    store.close()
    conn = store.init_schema(store.connect(path))
    yield conn
    store.close()
