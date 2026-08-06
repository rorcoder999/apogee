"""
CelesTrak / SatNOGS client.

Politeness is enforced structurally, not by convention:

* Every response is written to a disk cache with a sidecar metadata file.
* `fetch_text()` refuses to touch the network at all if the cached copy is
  younger than `MIN_FETCH_INTERVAL_HOURS`. There is no flag to bypass this
  short of an explicit `force=True` used only by the manual refresh endpoint,
  which itself is rate limited.
* Conditional GET is used **where upstream supports it**. Measured behaviour:
    - `pub/satcat.csv` is a static file and returns ETag + Last-Modified, so
      `If-None-Match` / `If-Modified-Since` work and give us cheap 304s.
    - `NORAD/elements/gp.php` is generated per request and returns neither.
      Conditional headers are therefore useless there and the local TTL is the
      only throttle. This is why the TTL is a hard floor rather than a hint.
* On failure we serve stale cache. A stale tracker is useful; a blank one is
  not.

Validation happens before anything reaches the store. A corrupt TLE does not
make SGP4 raise -- it makes it return plausible nonsense, which is a far worse
failure mode than a crash.
"""

from __future__ import annotations

import json
import logging
import math
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

import httpx

import config

log = logging.getLogger("apogee.fetch")

# Alpha-5: NORAD IDs above 99999 are encoded with a leading letter, skipping
# I and O because they look like 1 and 0.
_ALPHA5 = "ABCDEFGHJKLMNPQRSTUVWXYZ"


class FetchError(RuntimeError):
    pass


class RateLimited(FetchError):
    """Upstream told us to back off. Never retried within the same cycle."""


# Global request pacing. CelesTrak serves this catalogue for free and a full
# refresh is ~30 requests; the throttle guarantees they arrive spaced out no
# matter which code path triggered them.
_throttle_lock = threading.Lock()
_last_request_at = 0.0
_cooldown_until = 0.0


def _pace_request() -> None:
    """Block until the minimum inter-request spacing has elapsed."""
    global _last_request_at
    with _throttle_lock:
        now = time.monotonic()
        if _cooldown_until > now:
            wait = _cooldown_until - now
            raise RateLimited(
                f"upstream rate limit in effect for another {wait / 60:.1f} min"
            )
        gap = now - _last_request_at
        if _last_request_at and gap < config.INTER_REQUEST_DELAY_SECONDS:
            time.sleep(config.INTER_REQUEST_DELAY_SECONDS - gap)
        _last_request_at = time.monotonic()


def _enter_cooldown() -> None:
    global _cooldown_until
    with _throttle_lock:
        _cooldown_until = time.monotonic() + config.RATE_LIMIT_COOLDOWN_SECONDS
    log.error("upstream rate limited us; standing down for %.0f min",
              config.RATE_LIMIT_COOLDOWN_SECONDS / 60)


@dataclass
class CachedResponse:
    text: str
    from_cache: bool
    fetched_at: datetime
    status: int | None = None

    @property
    def age_hours(self) -> float:
        return (datetime.now(timezone.utc) - self.fetched_at).total_seconds() / 3600.0


# --- disk cache ------------------------------------------------------------


def _cache_paths(key: str) -> tuple[Path, Path]:
    safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in key)
    config.CACHE_DIR.mkdir(parents=True, exist_ok=True)
    return config.CACHE_DIR / safe, config.CACHE_DIR / (safe + ".meta.json")


def _read_cache(key: str) -> tuple[str | None, dict[str, Any]]:
    body_path, meta_path = _cache_paths(key)
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        meta = {}
    try:
        # newline="" disables universal-newline translation. CelesTrak serves
        # TLE files with '\r\r\n' terminators, and letting Python rewrite line
        # endings on the way in or out means the cached copy is not the bytes
        # upstream sent.
        with open(body_path, "r", encoding="utf-8", errors="replace",
                  newline="") as fh:
            return fh.read(), meta
    except OSError:
        return None, meta


def _write_cache(key: str, text: str, headers: httpx.Headers | None = None) -> dict:
    body_path, meta_path = _cache_paths(key)
    meta = {
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "etag": headers.get("etag") if headers else None,
        "last_modified": headers.get("last-modified") if headers else None,
        "bytes": len(text),
    }
    # Write via a temp file so a crash mid-write cannot leave a truncated
    # catalogue that then validates as "fresh".
    tmp = body_path.with_suffix(body_path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="") as fh:
        fh.write(text)
    tmp.replace(body_path)
    meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return meta


def cache_age_hours(key: str) -> float | None:
    _, meta = _read_cache(key)
    stamp = meta.get("fetched_at")
    if not stamp:
        return None
    try:
        when = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - when).total_seconds() / 3600.0


# --- HTTP ------------------------------------------------------------------

_client: httpx.Client | None = None


def _http() -> httpx.Client:
    global _client
    if _client is None:
        _client = httpx.Client(
            timeout=config.HTTP_TIMEOUT_SECONDS,
            follow_redirects=True,
            headers={"User-Agent": config.USER_AGENT,
                     "Accept-Encoding": "gzip, deflate"},
        )
    return _client


def close_http() -> None:
    global _client
    if _client is not None:
        _client.close()
        _client = None


def fetch_text(url: str, cache_key: str, max_age_hours: float,
               params: dict[str, str] | None = None,
               force: bool = False, retries: int = 3) -> CachedResponse:
    """
    GET `url`, honouring the disk cache and the minimum fetch interval.

    Returns cached text without any network call when the cache is fresh.
    Falls back to stale cache on any network or server failure.
    """
    cached_text, meta = _read_cache(cache_key)
    age = cache_age_hours(cache_key)

    if cached_text is not None and age is not None and not force:
        if age < max_age_hours:
            log.debug("cache hit %s (age %.1f h < %.1f h)", cache_key, age, max_age_hours)
            return CachedResponse(cached_text, True, _meta_time(meta))

    # Even a forced refresh may not breach the politeness floor.
    if cached_text is not None and age is not None and age < config.MIN_FETCH_INTERVAL_HOURS:
        log.info("refusing network fetch for %s: cache is %.2f h old, floor is %.1f h",
                 cache_key, age, config.MIN_FETCH_INTERVAL_HOURS)
        return CachedResponse(cached_text, True, _meta_time(meta))

    headers: dict[str, str] = {}
    if cached_text is not None:
        # Only meaningful for static files; gp.php ignores these. Harmless to
        # send either way, and it saves ~7 MB per satcat refresh.
        if meta.get("etag"):
            headers["If-None-Match"] = meta["etag"]
        if meta.get("last_modified"):
            headers["If-Modified-Since"] = meta["last_modified"]

    delay = 5.0
    last_error: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            _pace_request()
            resp = _http().get(url, params=params, headers=headers)
            if resp.status_code in (403, 429):
                # Explicit "you are asking too often". Retrying now is what
                # escalates a temporary block into a lasting one.
                _enter_cooldown()
                raise RateLimited(f"HTTP {resp.status_code} from {url}")
            if resp.status_code == 304 and cached_text is not None:
                log.info("%s not modified (304); refreshing cache stamp", cache_key)
                _write_cache(cache_key, cached_text, resp.headers)
                return CachedResponse(cached_text, True, datetime.now(timezone.utc), 304)
            resp.raise_for_status()
            text = resp.text
            if not text.strip():
                raise FetchError("empty body")
            # CelesTrak returns a 200 with this body when it is rate limiting
            # or the group name is wrong. Treat as a failure, not as data.
            if "Invalid query" in text[:400] or "No GP data found" in text[:400]:
                raise FetchError("upstream reported: %s" % text[:120].strip())
            _write_cache(cache_key, text, resp.headers)
            log.info("fetched %s (%d bytes)", cache_key, len(text))
            return CachedResponse(text, False, datetime.now(timezone.utc), resp.status_code)
        except RateLimited as exc:
            # Do not burn retries against a closed door.
            last_error = exc
            log.warning("fetch %s aborted: %s", cache_key, exc)
            break
        except Exception as exc:  # noqa: BLE001 - all failures degrade the same way
            last_error = exc
            log.warning("fetch %s attempt %d/%d failed: %s",
                        cache_key, attempt, retries, exc)
            if attempt < retries:
                time.sleep(delay)
                delay *= 2  # exponential backoff

    if cached_text is not None:
        log.error("serving STALE cache for %s (age %.1f h) after %s",
                  cache_key, age or -1, last_error)
        return CachedResponse(cached_text, True, _meta_time(meta))

    # Preserve the rate-limit type. Collapsing it into a plain FetchError here
    # would let fetch_all_groups treat it as an ordinary per-group failure and
    # carry on to the next group -- hammering a host that has just told us to
    # stop. That only bites on a first run, when there is no cache to fall
    # back on, which is exactly when the group list is longest.
    if isinstance(last_error, RateLimited):
        raise RateLimited(f"could not fetch {cache_key}: {last_error}") from last_error
    raise FetchError(f"could not fetch {cache_key}: {last_error}")


def _meta_time(meta: dict[str, Any]) -> datetime:
    stamp = meta.get("fetched_at")
    if stamp:
        try:
            when = datetime.fromisoformat(stamp)
            return when if when.tzinfo else when.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return datetime.now(timezone.utc)


# --- TLE parsing and validation -------------------------------------------


def tle_checksum(line: str) -> int:
    """Modulo-10 sum of digits; '-' counts as 1, everything else as 0."""
    total = 0
    for ch in line[:68]:
        if ch.isdigit():
            total += int(ch)
        elif ch == "-":
            total += 1
    return total % 10


def decode_satnum(field: str) -> int | None:
    """Decode a 5-character catalogue number, including Alpha-5 encoding."""
    field = field.strip()
    if not field:
        return None
    if field.isdigit():
        return int(field)
    head, rest = field[0].upper(), field[1:]
    if head in _ALPHA5 and rest.isdigit():
        return (_ALPHA5.index(head) + 10) * 10000 + int(rest)
    return None


def parse_tle_epoch(line1: str) -> datetime | None:
    """Columns 19-32 of line 1: two-digit year plus fractional day-of-year."""
    raw = line1[18:32].strip()
    try:
        yy = int(raw[:2])
        doy = float(raw[2:])
    except (ValueError, IndexError):
        return None
    if doy < 1.0 or doy >= 367.0:
        return None
    year = 2000 + yy if yy < 57 else 1900 + yy
    try:
        return (datetime(year, 1, 1, tzinfo=timezone.utc)
                + timedelta(days=doy - 1.0))
    except (ValueError, OverflowError):
        return None


def validate_tle(name: str, line1: str, line2: str,
                 max_future_days: float = 3.0,
                 max_age_days: float = 60.0) -> dict[str, Any] | None:
    """
    Return a normalised record, or None if the element set is not trustworthy.

    Rejects on: wrong line markers, short lines, checksum mismatch, mismatched
    catalogue numbers between lines, unparseable or implausible epoch, and
    out-of-range mean motion. Each of these has been seen in the wild from a
    truncated download.
    """
    line1 = line1.rstrip()
    line2 = line2.rstrip()

    if len(line1) < 69 or len(line2) < 69:
        return None
    if line1[0] != "1" or line2[0] != "2":
        return None
    if not line1[68].isdigit() or not line2[68].isdigit():
        return None
    if tle_checksum(line1) != int(line1[68]) or tle_checksum(line2) != int(line2[68]):
        return None

    nid1 = decode_satnum(line1[2:7])
    nid2 = decode_satnum(line2[2:7])
    if nid1 is None or nid1 != nid2:
        return None

    epoch = parse_tle_epoch(line1)
    if epoch is None:
        return None
    now = datetime.now(timezone.utc)
    # A TLE from the future by more than a few days, or from before the
    # catalogue realistically covers, means the epoch field is corrupt.
    if epoch > now + timedelta(days=max_future_days):
        return None
    if epoch < now - timedelta(days=max_age_days * 6):
        return None

    try:
        mean_motion = float(line2[52:63])
        inclination = float(line2[8:16])
        eccentricity = float("0." + line2[26:33].strip())
        raan = float(line2[17:25])
        argp = float(line2[34:42])
        mean_anomaly = float(line2[43:51])
    except ValueError:
        return None

    # Bounds are set to catch a corrupt field, NOT to filter exotic orbits.
    # The floor must stay very low: Chandra (0.378 rev/day), Cluster II
    # (0.449) and MMS (0.284) are all real, valid, deep-space TLEs with
    # multi-day periods, and SDP4 handles them correctly. An earlier 0.5
    # floor here silently discarded exactly the HEO objects this tracker
    # colour-codes as their own regime. 0.01 rev/day is a 100-day period --
    # nothing real, but it still rejects an all-zeros field.
    if not (0.01 <= mean_motion <= 20.0):
        return None
    if not (0.0 <= inclination <= 180.0):
        return None
    if not (0.0 <= eccentricity < 1.0):
        return None
    if math.isnan(mean_motion) or math.isnan(eccentricity):
        return None

    intl = line1[9:17].strip() or None

    return {
        "norad_id": nid1,
        "name": (name or f"OBJECT {nid1}").strip() or f"OBJECT {nid1}",
        "intl_designator": intl,
        "tle_line1": line1,
        "tle_line2": line2,
        "epoch_utc": epoch.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "classification": line1[7] if len(line1) > 7 else "U",
        "mean_motion": mean_motion,
        "inclination": inclination,
        "eccentricity": eccentricity,
        "raan": raan,
        "arg_perigee": argp,
        "mean_anomaly": mean_anomaly,
    }


def parse_tle_bundle(text: str, source: str = "",
                     category: str | None = None) -> tuple[list[dict], int]:
    """
    Parse a 3-line-per-object TLE file. Returns (records, rejected_count).

    Tolerates blank lines and stray whitespace; upstream occasionally emits a
    trailing partial record when a transfer is cut short.
    """
    lines = [ln.rstrip("\r\n") for ln in text.splitlines()]
    lines = [ln for ln in lines if ln.strip()]
    records: list[dict] = []
    rejected = 0
    i = 0
    while i + 2 < len(lines) + 1:
        if i + 2 >= len(lines) + 1:
            break
        name = lines[i]
        if i + 2 >= len(lines):
            rejected += 1
            break
        l1, l2 = lines[i + 1], lines[i + 2]
        if not (l1.startswith("1 ") and l2.startswith("2 ")):
            # Desynchronised -- step one line and try to re-acquire.
            i += 1
            rejected += 1
            continue
        rec = validate_tle(name, l1, l2)
        if rec is None:
            rejected += 1
        else:
            rec["source"] = source
            rec["category"] = category
            records.append(rec)
        i += 3
    return records, rejected


# --- high-level fetches ----------------------------------------------------


def fetch_group(group: str, category: str, force: bool = False) -> tuple[list[dict], int]:
    """Fetch one CelesTrak GP group as TLE text and parse it."""
    resp = fetch_text(
        config.GP_URL,
        cache_key=f"gp_{group}.tle",
        max_age_hours=config.REFRESH_INTERVAL_HOURS,
        params={"GROUP": group, "FORMAT": "tle"},
        force=force,
    )
    records, rejected = parse_tle_bundle(resp.text, source=f"celestrak:{group}",
                                         category=category)
    if rejected:
        log.warning("group %s: rejected %d malformed records (kept %d)",
                    group, rejected, len(records))
    return records, rejected


def fetch_satcat(force: bool = False) -> list[dict[str, Any]]:
    """
    Fetch and parse SATCAT metadata.

    This one *does* support conditional GET, so a weekly refresh usually costs
    a 304 rather than ~6.7 MB.
    """
    from catalog import satcat  # local import: avoids a cycle at module load

    resp = fetch_text(
        config.SATCAT_URL,
        cache_key="satcat.csv",
        max_age_hours=config.SATCAT_REFRESH_HOURS,
        force=force,
    )
    return satcat.parse_satcat_csv(resp.text)


def fetch_transmitters(force: bool = False) -> list[dict[str, Any]]:
    """SatNOGS transmitter database -- downlink frequencies for Doppler."""
    resp = fetch_text(
        config.SATNOGS_TRANSMITTERS_URL,
        cache_key="satnogs_transmitters.json",
        max_age_hours=config.TRANSMITTERS_REFRESH_HOURS,
        params={"format": "json"},
        force=force,
    )
    try:
        raw = json.loads(resp.text)
    except ValueError as exc:
        log.error("SatNOGS transmitters: bad JSON (%s)", exc)
        return []
    if not isinstance(raw, list):
        return []

    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        nid = item.get("norad_cat_id")
        uuid = item.get("uuid")
        if not nid or not uuid:
            continue
        try:
            nid = int(nid)
        except (TypeError, ValueError):
            continue
        out.append({
            "uuid": str(uuid),
            "norad_id": nid,
            "downlink_hz": _as_float(item.get("downlink_low")),
            "uplink_hz": _as_float(item.get("uplink_low")),
            "mode": item.get("mode"),
            "description": item.get("description"),
            "status": item.get("status"),
            "baud": _as_float(item.get("baud")),
        })
    return out


def _as_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(out) else out


def fetch_all_groups(force: bool = False,
                     groups: Iterable[tuple[str, str]] | None = None
                     ) -> tuple[list[dict], dict[str, Any]]:
    """
    Fetch every configured group, de-duplicating by NORAD ID.

    First-seen wins, and config orders specific groups before the `active`
    catch-all, so each object keeps its most meaningful category label.
    """
    groups = list(groups if groups is not None else config.active_groups())
    seen: dict[int, dict] = {}
    report: dict[str, Any] = {"groups": {}, "rejected": 0, "failed_groups": []}

    for group, category in groups:
        try:
            records, rejected = fetch_group(group, category, force=force)
        except RateLimited as exc:
            # Abandon the rest of the cycle. Continuing would mean hammering a
            # host that has just asked us to stop, and every remaining group
            # would fail anyway. Whatever we already collected still gets
            # stored, and the next cycle picks up the rest.
            log.error("stopping refresh at group %s: %s", group, exc)
            report["failed_groups"].append(group)
            report["rate_limited"] = True
            break
        except FetchError as exc:
            # One bad group must not sink the whole refresh.
            log.error("group %s failed entirely: %s", group, exc)
            report["failed_groups"].append(group)
            continue
        new = 0
        for rec in records:
            if rec["norad_id"] not in seen:
                seen[rec["norad_id"]] = rec
                new += 1
        report["groups"][group] = {"fetched": len(records), "new": new,
                                   "category": category}
        report["rejected"] += rejected

    report["total_unique"] = len(seen)
    return list(seen.values()), report
