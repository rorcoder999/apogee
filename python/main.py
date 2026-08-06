#!/usr/bin/env python3
"""
APOGEE entry point.

Runs the same way in three environments:

* Under Arduino App Lab, where `arduino.app_utils.App.run()` owns the process
  lifecycle and the Bridge to the MCU is live.
* As a plain systemd service on the board.
* On a development laptop with no hardware at all, where the matrix driver
  falls back to a stub and everything else behaves identically.
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

# Make the package importable whether launched as `python main.py`, as
# `python -m main`, or by App Lab from an arbitrary working directory.
HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import config  # noqa: E402


def configure_logging() -> None:
    level = os.environ.get("APOGEE_LOG_LEVEL", "INFO").upper()
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)-18s %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stdout,
    )
    # httpx logs every request at INFO; a refresh is ~30 of them.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def serve() -> None:
    import uvicorn
    config.ensure_dirs()
    log = logging.getLogger("apogee")
    log.info("APOGEE listening on http://%s:%d", config.HOST, config.PORT)
    log.info("data directory: %s", config.DATA_DIR)
    uvicorn.run(
        "server:app",
        host=config.HOST,
        port=config.PORT,
        log_level=os.environ.get("APOGEE_UVICORN_LOG", "warning"),
        access_log=False,
        # A single worker is required: the catalogue, the pass service and the
        # matrix driver are all in-process singletons holding SQLite handles
        # and hardware state. Scaling here would mean several processes
        # fighting over one LED panel.
        workers=1,
    )


def main() -> int:
    configure_logging()
    log = logging.getLogger("apogee")

    try:
        from arduino.app_utils import App
    except ImportError:
        log.info("arduino.app_utils not present -- running standalone")
        serve()
        return 0

    log.info("running under Arduino App Lab")
    try:
        # App Lab supervises the process; hand it the server as the main task.
        App.run(main_task=serve)
    except TypeError:
        # Older App Lab builds take no arguments and expect the app to have
        # registered its own tasks; start the server ourselves and let App.run
        # own the lifecycle afterwards.
        import threading
        threading.Thread(target=serve, name="apogee-http", daemon=True).start()
        App.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
