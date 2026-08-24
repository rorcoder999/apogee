"""
Debris classification, breakup-event attribution and decay estimation.

Two populations, deliberately never merged:

* **Catalogued** -- every object in SATCAT, including the 35,000-odd that have
  already reentered. This is the census: how much debris exists, who made it,
  and how much of it is gone. It needs no element sets, so it is complete
  whether or not the debris groups are being fetched.
* **Tracked** -- objects we hold a current TLE for and can therefore
  propagate. With `APOGEE_INCLUDE_DEBRIS` off this is close to empty, and the
  UI says so rather than reporting zero debris in orbit.

Conflating the two is the obvious way to be confidently wrong here: a station
that fetches no debris groups would otherwise announce that low Earth orbit is
clean.

Decay estimates come from the *measured* change in mean motion between the
current element set and the previous one, which the store keeps for exactly
this kind of question. Nothing here models the atmosphere; see
`decay_estimate` for what that costs.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Iterable

import config
from catalog.store import parse_iso

# Earth equatorial radius, km. Local copy so this module stays importable
# without dragging in numpy or the propagator.
EARTH_RADIUS_KM = 6378.137
MU_EARTH = 398_600.4418  # km^3/s^2


# --- object class ----------------------------------------------------------

PAYLOAD = "payload"
ROCKET_BODY = "rocket-body"
DEBRIS = "debris"
UNKNOWN = "unknown"

# SATCAT OBJECT_TYPE is authoritative when present. The published file uses
# abbreviations -- PAY, R/B, DEB, UNK -- and older exports use the long forms,
# so both are mapped. Verified against the live satcat.csv: 27,348 PAY, 35,834
# DEB, 6,875 R/B, 160 UNK.
_SATCAT_TYPES = {
    "PAY": PAYLOAD,
    "PAYLOAD": PAYLOAD,
    "R/B": ROCKET_BODY,
    "ROCKET BODY": ROCKET_BODY,
    "DEB": DEBRIS,
    "DEBRIS": DEBRIS,
}

# Values that mean "we do not know yet", not "this is a payload". TBA is what
# every freshly catalogued object carries until it is analysed, so reading it
# as anything definite would silently misclassify every new launch.
_SATCAT_UNDECIDED = {"UNK", "UNKNOWN", "TBA", "TBD"}

# Name-based fallback, used only when SATCAT has no row -- common for objects
# catalogued in the last few weeks. Ordered: the first match wins.
_NAME_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bDEB\b|\bDEBRIS\b|\bFRAGMENT\b|\bSHRAPNEL\b"), DEBRIS),
    # Cosmos RORSAT reactor coolant: hundreds of frozen sodium-potassium
    # droplets, catalogued individually and unambiguously debris.
    (re.compile(r"\bCOOLANT\b|\bWESTFORD NEEDLES\b"), DEBRIS),
    (re.compile(r"\bR/B\b|\bAKM\b|\bPKM\b|\bROCKET BODY\b"), ROCKET_BODY),
)


def classify_object(name: str | None, object_type: str | None = None) -> str:
    """
    Payload / rocket body / debris, from SATCAT type first and the name second.

    SATCAT wins because it is curated; the name is a guess and is only reached
    when SATCAT has nothing to say about this NORAD ID, which is common for
    objects catalogued in the last few weeks.

    When neither source is decisive the answer is `unknown`, not `payload`.
    Guessing "payload" would quietly inflate the healthy-population figure
    with objects nobody has classified.
    """
    if object_type:
        cleaned = object_type.strip().upper()
        mapped = _SATCAT_TYPES.get(cleaned)
        if mapped:
            return mapped
        if cleaned not in _SATCAT_UNDECIDED:
            return UNKNOWN
    upper = (name or "").upper()
    for pattern, verdict in _NAME_RULES:
        if pattern.search(upper):
            return verdict
    # A named object from a CelesTrak payload group with no SATCAT row yet is
    # far more likely to be a payload than anything else, and calling every
    # new launch "unknown" would be its own kind of wrong. But an object with
    # neither a name nor a type gets no verdict at all.
    return PAYLOAD if name else UNKNOWN


def is_debris(name: str | None, object_type: str | None = None) -> bool:
    return classify_object(name, object_type) == DEBRIS


# --- breakup events --------------------------------------------------------

# The four events CelesTrak publishes as their own GP groups, plus the ones
# large enough that their fragments dominate a shell. `fragments_catalogued`
# is the historical peak count reported by CelesTrak/ESA and is *context*, not
# a measurement -- the live count from our own catalogue is reported alongside
# it and the two will differ, because fragments decay and because we only hold
# elements for what we fetch.
BREAKUP_EVENTS: tuple[dict[str, Any], ...] = (
    {
        "key": "fengyun-1c",
        "name": "Fengyun-1C",
        "name_pattern": r"^FENGYUN 1C",
        "group": "fengyun-1c-debris",
        "date": "2007-01-11",
        "cause": "Chinese anti-satellite weapon test",
        "altitude_km": 863,
        "fragments_catalogued": 3535,
        "note": ("The single largest debris-generating event on record. Its "
                 "fragments were thrown into orbits from 200 km to well over "
                 "3500 km, so it pollutes far more than the shell it happened "
                 "in."),
    },
    {
        "key": "cosmos-2251",
        "name": "Cosmos 2251",
        "name_pattern": r"^COSMOS 2251",
        "group": "cosmos-2251-debris",
        "date": "2009-02-10",
        "cause": "Collision with Iridium 33",
        "altitude_km": 789,
        "fragments_catalogued": 1668,
        "note": ("A derelict Russian communications satellite. The first "
                 "accidental hypervelocity collision between two intact "
                 "satellites."),
    },
    {
        "key": "iridium-33",
        "name": "Iridium 33",
        "name_pattern": r"^IRIDIUM 33",
        "group": "iridium-33-debris",
        "date": "2009-02-10",
        "cause": "Collision with Cosmos 2251",
        "altitude_km": 789,
        "fragments_catalogued": 628,
        "note": ("An operational satellite at the time of the collision. It "
                 "produced fewer catalogued fragments than Cosmos 2251 "
                 "despite being the lighter of the two."),
    },
    {
        "key": "cosmos-1408",
        "name": "Cosmos 1408",
        "name_pattern": r"^COSMOS 1408",
        "group": "cosmos-1408-debris",
        "date": "2021-11-15",
        "cause": "Russian anti-satellite weapon test",
        "altitude_km": 480,
        "fragments_catalogued": 1784,
        "note": ("Low enough that drag has already removed most of the "
                 "trackable fragments -- which is exactly why the same test "
                 "at Fengyun-1C's altitude was so much worse."),
    },
)

_EVENT_PATTERNS = tuple(
    (event["key"], re.compile(event["name_pattern"])) for event in BREAKUP_EVENTS
)
EVENTS_BY_KEY = {event["key"]: event for event in BREAKUP_EVENTS}


def event_for(name: str | None) -> str | None:
    """Which known breakup produced this fragment, if any."""
    if not name:
        return None
    upper = name.strip().upper()
    for key, pattern in _EVENT_PATTERNS:
        if pattern.search(upper):
            return key
    return None


# --- element helpers -------------------------------------------------------


def parse_bstar(line1: str) -> float | None:
    """
    B* drag term from columns 54-61 of TLE line 1.

    The field is an implied-decimal exponential: ` 79690-4` means 0.79690e-4.
    A zero field is a real value (many high orbits have it) and is returned as
    0.0 rather than None; None means the field could not be read at all.
    """
    raw = line1[53:61].strip() if len(line1) >= 61 else ""
    if not raw:
        return None
    sign = -1.0 if raw[0] == "-" else 1.0
    body = raw.lstrip("+-")
    # The exponent is the trailing signed digit, e.g. '79690-4'.
    match = re.fullmatch(r"(\d+)([+-]\d)", body)
    if match:
        mantissa, exponent = match.group(1), int(match.group(2))
    elif body.isdigit():
        mantissa, exponent = body, 0
    else:
        return None
    try:
        return sign * float("0." + mantissa) * (10.0 ** exponent)
    except ValueError:
        return None


def semi_major_axis_km(mean_motion_rev_day: float) -> float | None:
    """Semi-major axis from mean motion, via Kepler's third law."""
    if not mean_motion_rev_day or mean_motion_rev_day <= 0:
        return None
    n_rad = mean_motion_rev_day * 2.0 * 3.141592653589793 / 86400.0
    return (MU_EARTH / n_rad ** 2) ** (1.0 / 3.0)


def eccentricity_from_tle(line2: str) -> float:
    """Columns 27-33 of line 2, with the implied leading decimal point."""
    try:
        return float("0." + line2[26:33].strip())
    except (ValueError, IndexError):
        return 0.0


def altitudes_km(mean_motion_rev_day: float, eccentricity: float
                 ) -> tuple[float | None, float | None]:
    """(perigee, apogee) altitude above the equatorial radius, km."""
    a = semi_major_axis_km(mean_motion_rev_day)
    if a is None:
        return None, None
    return (a * (1.0 - eccentricity) - EARTH_RADIUS_KM,
            a * (1.0 + eccentricity) - EARTH_RADIUS_KM)


# --- decay -----------------------------------------------------------------


# Above this eccentricity the orbit is not "a circle that is coming down".
# Drag acts almost entirely at perigee, so it lowers *apogee* while leaving
# perigee nearly fixed -- the orbit circularises before it decays. Projecting
# perigee downwards at da/dt is then simply the wrong model, and for a Molniya
# or a GTO object it produces a confident reentry date for something that will
# be up there for decades.
#
# This is not hypothetical: measured against the live catalogue, the top of
# the reentry watch was Cluster II, whose element set implies a perigee of
# 21 km alongside an apogee of 131,000 km.
MAX_ECCENTRICITY_FOR_DECAY = 0.1


def decay_estimate(mean_motion: float | None, prev_mean_motion: float | None,
                   epoch_utc: str | None, prev_epoch_utc: str | None,
                   eccentricity: float = 0.0) -> dict[str, Any]:
    """
    Days to reentry, from the measured drift in mean motion.

    Mean motion rises as an orbit decays. With `a` from Kepler and
    `a ∝ n^(-2/3)`, a measured `dn/dt` gives `da/dt = -(2/3)(a/n)(dn/dt)`
    directly, with no atmosphere model at all. Extrapolating that rate down to
    `DEBRIS_REENTRY_ALTITUDE_KM` is the estimate.

    What this deliberately does not do, and what it costs:

    * Drag *accelerates* as the orbit drops into denser air, so a linear
      extrapolation of the current rate is systematically **too long** -- by a
      factor of roughly two for an object already inside a few hundred km.
      Reported as an upper bound rather than dressed up with a fudge factor.
    * Solar activity changes atmospheric density by an order of magnitude over
      a cycle. No forecast is applied.
    * Two element sets a few hours apart measure `dn/dt` against the noise in
      each fit. Very short baselines are rejected outright.
    * Eccentric orbits are refused entirely; see
      `MAX_ECCENTRICITY_FOR_DECAY`.

    The verdict is therefore coarse on purpose: `imminent`, `weeks`, `months`,
    `years`, `stable`, or `unknown`. Returning a single confident day count
    from this data would be a lie with a decimal point in it.
    """
    out: dict[str, Any] = {
        "days_to_reentry": None,
        "basis": None,
        "verdict": "unknown",
        "perigee_km": None,
        "apogee_km": None,
        "mean_motion_rate_rev_day2": None,
    }
    if not mean_motion or mean_motion <= 0:
        return out

    perigee, apogee = altitudes_km(mean_motion, eccentricity)
    out["perigee_km"] = None if perigee is None else round(perigee, 1)
    out["apogee_km"] = None if apogee is None else round(apogee, 1)

    eccentric = eccentricity > MAX_ECCENTRICITY_FOR_DECAY

    epoch = parse_iso(epoch_utc)
    prev_epoch = parse_iso(prev_epoch_utc)
    if (prev_mean_motion is None or epoch is None or prev_epoch is None
            or prev_mean_motion <= 0):
        out["basis"] = "no previous element set"
        out["verdict"] = _fallback_verdict(perigee, eccentric)
        return out

    baseline_days = (epoch - prev_epoch).total_seconds() / 86400.0
    # Under a day of baseline, the difference is mostly fit noise. Six hours of
    # separation on a LEO object is a genuine dn/dt of the same order as the
    # residual scatter between consecutive TLEs.
    if baseline_days < 1.0:
        out["basis"] = f"element sets only {baseline_days * 24:.1f} h apart"
        out["verdict"] = _fallback_verdict(perigee, eccentric)
        return out

    dn_dt = (mean_motion - prev_mean_motion) / baseline_days  # rev/day/day
    out["mean_motion_rate_rev_day2"] = round(dn_dt, 8)
    if dn_dt <= 0:
        # Raised orbit or a station-keeping burn; not decaying on this sample.
        out["basis"] = "mean motion not increasing"
        out["verdict"] = _fallback_verdict(perigee, eccentric)
        return out

    if eccentric:
        out["basis"] = (
            f"eccentricity {eccentricity:.3f} is too high for this method: "
            "drag lowers apogee and leaves perigee nearly fixed, so "
            "extrapolating perigee downwards would be the wrong model")
        return out

    a = semi_major_axis_km(mean_motion)
    if a is None or perigee is None:
        return out
    da_dt = -(2.0 / 3.0) * (a / mean_motion) * dn_dt  # km/day, negative
    if da_dt >= 0:
        return out

    drop_km = perigee - config.DEBRIS_REENTRY_ALTITUDE_KM
    if drop_km <= 0:
        out.update({"days_to_reentry": 0.0, "basis": "already below the "
                    "reentry altitude", "verdict": "imminent"})
        return out

    days = drop_km / abs(da_dt)
    out["days_to_reentry"] = round(days, 1)
    out["basis"] = (f"measured dn/dt over a {baseline_days:.1f} day baseline; "
                    f"linear extrapolation, so this is an upper bound")
    out["verdict"] = _decay_verdict(days)
    return out


def _decay_verdict(days: float) -> str:
    if days < 14:
        return "imminent"
    if days < 90:
        return "weeks"
    if days < 730:
        return "months"
    return "years"


def _fallback_verdict(perigee_km: float | None, eccentric: bool) -> str:
    """
    Verdict from perigee alone, when no rate could be measured.

    Refuses to answer for an eccentric orbit: a satellite on a 12-hour ellipse
    passes through 200 km for a couple of minutes per revolution and picks up
    a small fraction of the drag a circular orbit at that altitude would, so
    perigee on its own says nothing useful about its lifetime.
    """
    if perigee_km is None:
        return "unknown"
    if eccentric:
        return "unknown"
    if perigee_km < config.DEBRIS_REENTRY_ALTITUDE_KM:
        return "imminent"
    if perigee_km < 200:
        return "weeks"
    if perigee_km < config.DEBRIS_REENTRY_PERIGEE_KM:
        return "months"
    if perigee_km < 600:
        return "years"
    return "stable"


# --- per-object profile ----------------------------------------------------


def profile(row: Any) -> dict[str, Any]:
    """
    Everything the debris views need about one catalogue row.

    `row` is a `sqlite3.Row` from `store.all_satellites()` (satellites joined
    to satcat), or any mapping with the same keys.
    """
    get = _getter(row)
    name = get("name")
    line1, line2 = get("tle_line1") or "", get("tle_line2") or ""
    mean_motion = get("mean_motion")
    ecc = eccentricity_from_tle(line2)
    perigee, apogee = altitudes_km(mean_motion or 0.0, ecc)

    decay = decay_estimate(mean_motion, get("prev_mean_motion"),
                           get("epoch_utc"), get("prev_epoch_utc"), ecc)

    return {
        "norad_id": get("norad_id"),
        "name": name,
        "object_class": classify_object(name, get("object_type")),
        "event": event_for(name),
        "country": get("country"),
        "launch_date": get("launch_date"),
        "rcs_m2": get("rcs_m2"),
        "epoch_utc": get("epoch_utc"),
        "perigee_km": None if perigee is None else round(perigee, 1),
        "apogee_km": None if apogee is None else round(apogee, 1),
        "eccentricity": round(ecc, 7),
        "bstar": parse_bstar(line1),
        "decay": decay,
        "decayed": bool((get("decay_date") or "").strip()),
    }


def _getter(row: Any):
    if hasattr(row, "keys"):
        keys = set(row.keys())
        return lambda k: row[k] if k in keys else None
    if isinstance(row, dict):
        return row.get
    return lambda k: getattr(row, k, None)


# --- aggregation -----------------------------------------------------------


def shell_histogram(profiles: Iterable[dict[str, Any]],
                    shell_km: float | None = None,
                    max_km: float | None = None) -> dict[str, Any]:
    """
    Count objects per altitude shell, binned on **perigee**.

    Perigee rather than mean altitude because a fragment does all of its
    decaying, and all of its damage, at perigee. Binning on the mean would
    smear the Fengyun-1C and Iridium/Cosmos shells into each other.

    Two rules keep the chart honest:

    * **Only orbits that stay inside the ceiling are binned.** An object with
      a 200 km perigee and a 36,000 km apogee is a transfer orbit, not a
      resident of the 200 km shell -- it is there for minutes per revolution.
      Counting it would inflate exactly the low shells people look at first.
      Excluded objects are counted and reported rather than dropped silently.
    * **Empty shells between occupied ones are emitted as zeros.** A histogram
      that omits its empty bins is not a histogram; the gaps between the
      constellation shells are part of the shape.
    """
    width = float(shell_km or config.DEBRIS_SHELL_KM)
    ceiling = float(max_km or config.DEBRIS_SHELL_MAX_KM)
    bins: dict[int, dict[str, int]] = {}
    excluded_eccentric = 0
    excluded_unusable = 0

    for item in profiles:
        perigee = item.get("perigee_km")
        apogee = item.get("apogee_km")
        if perigee is None or perigee < 0:
            excluded_unusable += 1
            continue
        if perigee > ceiling or (apogee is not None and apogee > ceiling):
            excluded_eccentric += 1
            continue
        index = int(perigee // width)
        bucket = bins.setdefault(index, {"debris": 0, "rocket-body": 0,
                                         "payload": 0, "unknown": 0})
        cls = item.get("object_class", UNKNOWN)
        bucket[cls] = bucket.get(cls, 0) + 1

    out: list[dict[str, Any]] = []
    if bins:
        for index in range(min(bins), max(bins) + 1):
            counts = bins.get(index, {"debris": 0, "rocket-body": 0,
                                      "payload": 0, "unknown": 0})
            out.append({
                "altitude_km": round(index * width, 1),
                "width_km": width,
                "total": sum(counts.values()),
                **counts,
            })
    return {
        "bins": out,
        "shell_km": width,
        "ceiling_km": ceiling,
        "excluded_above_ceiling": excluded_eccentric,
        "excluded_no_perigee": excluded_unusable,
    }


def group_by_event(profiles: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    Live fragment counts per known breakup, joined to the historical context.

    Every event in `BREAKUP_EVENTS` appears in the output even when we hold no
    elements for it, with `tracked: 0` -- an event silently missing from the
    list would read as "this never happened" rather than "we are not fetching
    that group".
    """
    tracked: dict[str, list[dict[str, Any]]] = {e["key"]: [] for e in BREAKUP_EVENTS}
    for item in profiles:
        key = item.get("event")
        if key in tracked:
            tracked[key].append(item)

    out = []
    for event in BREAKUP_EVENTS:
        members = tracked[event["key"]]
        perigees = [m["perigee_km"] for m in members if m["perigee_km"] is not None]
        out.append({
            **{k: v for k, v in event.items() if k != "name_pattern"},
            "tracked": len(members),
            "decaying": sum(1 for m in members
                            if m["decay"]["verdict"] in ("imminent", "weeks")),
            "perigee_km_min": round(min(perigees), 1) if perigees else None,
            "perigee_km_median": (round(sorted(perigees)[len(perigees) // 2], 1)
                                  if perigees else None),
        })
    out.sort(key=lambda e: (-e["tracked"], e["date"]))
    return out


def age_years(launch_date: str | None, now: datetime | None = None) -> float | None:
    when = parse_iso(launch_date)
    if when is None:
        return None
    reference = now or datetime.now(when.tzinfo)
    return round((reference - when).total_seconds() / (365.25 * 86400.0), 1)
