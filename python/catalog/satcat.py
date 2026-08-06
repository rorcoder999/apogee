"""
SATCAT metadata enrichment.

CelesTrak's `satcat.csv` carries the things a TLE cannot: launch date, owner,
radar cross-section, and -- critically -- decay date. An object with a decay
date is no longer in orbit, and plotting it because a stale TLE still exists is
exactly the kind of confident wrongness this project is trying to avoid.

RCS also gives us a fallback for visual magnitude when the object is not in the
intrinsic-magnitude table. That estimate is crude and is always labelled as an
estimate downstream.
"""

from __future__ import annotations

import csv
import io
import logging
from typing import Any

log = logging.getLogger("apogee.satcat")

# Header names as published. Parsing is done by name via DictReader so a column
# reorder upstream cannot silently shift every field.
_COLUMN_ALIASES = {
    "norad_id": ("NORAD_CAT_ID",),
    "object_name": ("OBJECT_NAME", "SATNAME"),
    "object_id": ("OBJECT_ID", "INTLDES"),
    "object_type": ("OBJECT_TYPE",),
    "country": ("OWNER", "COUNTRY"),
    "launch_date": ("LAUNCH_DATE", "LAUNCH"),
    "decay_date": ("DECAY_DATE", "DECAY"),
    "period_min": ("PERIOD",),
    "inclination": ("INCLINATION",),
    "apogee_km": ("APOGEE",),
    "perigee_km": ("PERIGEE",),
    "rcs_m2": ("RCS", "RCSVALUE"),
}


def _pick(row: dict[str, str], key: str) -> str | None:
    for alias in _COLUMN_ALIASES[key]:
        if alias in row:
            value = (row[alias] or "").strip()
            return value or None
    return None


def _as_float(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return float(value)
    except ValueError:
        return None


def classify_orbit(period_min: float | None, apogee_km: float | None,
                   perigee_km: float | None) -> str:
    """
    Orbital regime, used for colour coding in the GUI.

    Deliberately coarse. The GUI uses this to carry physics through colour, so
    the boundaries match the conventional regime names rather than anything
    more precise.
    """
    if apogee_km is None or perigee_km is None:
        if period_min is None:
            return "unknown"
        if period_min < 128:
            return "LEO"
        if period_min < 1400:
            return "MEO"
        return "GEO"

    # A large apogee/perigee spread is the defining feature of HEO (Molniya,
    # Tundra, GTO), regardless of where the apogee lands.
    if apogee_km - perigee_km > 5000:
        return "HEO"
    if apogee_km < 2000:
        return "LEO"
    if period_min is not None and 1400 <= period_min <= 1480 and apogee_km > 30000:
        return "GEO"
    if apogee_km < 35000:
        return "MEO"
    if apogee_km < 37000:
        return "GEO"
    return "HEO"


def parse_satcat_csv(text: str) -> list[dict[str, Any]]:
    """Parse the SATCAT CSV into store-ready dicts, skipping unusable rows."""
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        log.error("SATCAT: no header row")
        return []

    missing = [k for k, aliases in _COLUMN_ALIASES.items()
               if not any(a in reader.fieldnames for a in aliases)]
    if "norad_id" in missing:
        log.error("SATCAT: no NORAD_CAT_ID column; header was %s", reader.fieldnames)
        return []
    if missing:
        log.warning("SATCAT: columns absent, those fields will be null: %s", missing)

    out: list[dict[str, Any]] = []
    skipped = 0
    for row in reader:
        raw_id = _pick(row, "norad_id")
        if not raw_id:
            skipped += 1
            continue
        try:
            norad_id = int(raw_id)
        except ValueError:
            skipped += 1
            continue

        period = _as_float(_pick(row, "period_min"))
        apogee = _as_float(_pick(row, "apogee_km"))
        perigee = _as_float(_pick(row, "perigee_km"))

        out.append({
            "norad_id": norad_id,
            "object_name": _pick(row, "object_name"),
            "object_type": _pick(row, "object_type"),
            "country": _pick(row, "country"),
            "launch_date": _pick(row, "launch_date"),
            "decay_date": _pick(row, "decay_date"),
            "period_min": period,
            "inclination": _as_float(_pick(row, "inclination")),
            "apogee_km": apogee,
            "perigee_km": perigee,
            "rcs_m2": _as_float(_pick(row, "rcs_m2")),
            "orbit_class": classify_orbit(period, apogee, perigee),
        })

    if skipped:
        log.info("SATCAT: skipped %d rows without a usable NORAD ID", skipped)
    log.info("SATCAT: parsed %d rows", len(out))
    return out
