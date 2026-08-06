"""
Failure modes the station has to survive unattended.

Every test here describes something that will actually happen to a board left
running for a week: the network is down at boot, CelesTrak has a bad morning,
a download is cut short, or upstream decides we are asking too often.

The governing rule throughout: **serve stale data rather than nothing**. A
tracker showing a two-day-old catalogue with the age clearly flagged is useful.
One showing an empty sky is not.
"""

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

import config
from catalog import fetch, refresh, store
from conftest import ISS_L1, ISS_L2, ISS_NAME


@pytest.fixture(autouse=True)
def isolated_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CACHE_DIR", tmp_path / "cache")
    config.CACHE_DIR.mkdir(parents=True, exist_ok=True)
    # Reset the global throttle so one test's cooldown cannot leak into another.
    monkeypatch.setattr(fetch, "_cooldown_until", 0.0)
    monkeypatch.setattr(fetch, "_last_request_at", 0.0)
    monkeypatch.setattr(config, "INTER_REQUEST_DELAY_SECONDS", 0.0)
    yield


class _Transport(httpx.BaseTransport):
    """Scripted transport so no test ever touches the real network."""

    def __init__(self, handler):
        self.handler = handler
        self.calls = 0

    def handle_request(self, request):
        self.calls += 1
        return self.handler(request, self.calls)


def _client(handler):
    transport = _Transport(handler)
    client = httpx.Client(transport=transport)
    return client, transport


GOOD_TLE = f"{ISS_NAME}\r\n{ISS_L1}\r\n{ISS_L2}\r\n"


def test_no_network_at_boot_serves_the_cached_catalogue(monkeypatch):
    """The board is carried into a field with no uplink. It must still work."""
    fetch._write_cache("gp_stations.tle", GOOD_TLE)

    def dead(request, n):
        raise httpx.ConnectError("network is unreachable")

    client, transport = _client(dead)
    monkeypatch.setattr(fetch, "_http", lambda: client)
    # Force the cache past its TTL so the code genuinely tries the network.
    monkeypatch.setattr(fetch, "cache_age_hours", lambda key: 99.0)
    monkeypatch.setattr(config, "MIN_FETCH_INTERVAL_HOURS", 0.0)

    resp = fetch.fetch_text("https://celestrak.org/x", "gp_stations.tle",
                            max_age_hours=8.0)
    assert resp.from_cache
    assert "ISS" in resp.text
    records, rejected = fetch.parse_tle_bundle(resp.text)
    assert len(records) == 1


def test_upstream_5xx_falls_back_to_stale_cache(monkeypatch):
    fetch._write_cache("gp_stations.tle", GOOD_TLE)

    def broken(request, n):
        return httpx.Response(503, text="Service Unavailable")

    client, transport = _client(broken)
    monkeypatch.setattr(fetch, "_http", lambda: client)
    monkeypatch.setattr(fetch, "cache_age_hours", lambda key: 99.0)
    monkeypatch.setattr(config, "MIN_FETCH_INTERVAL_HOURS", 0.0)
    monkeypatch.setattr("time.sleep", lambda s: None)

    resp = fetch.fetch_text("https://celestrak.org/x", "gp_stations.tle", 8.0)
    assert resp.from_cache and "ISS" in resp.text
    assert transport.calls == 3, "a 5xx should be retried with backoff"


def test_no_cache_and_no_network_raises_rather_than_inventing_data(monkeypatch):
    """With nothing to serve, fail loudly. Never fabricate a catalogue."""
    def dead(request, n):
        raise httpx.ConnectError("no route to host")

    client, _ = _client(dead)
    monkeypatch.setattr(fetch, "_http", lambda: client)
    monkeypatch.setattr("time.sleep", lambda s: None)
    with pytest.raises(fetch.FetchError):
        fetch.fetch_text("https://celestrak.org/x", "never_seen.tle", 8.0)


def test_rate_limit_stops_the_cycle_instead_of_hammering(monkeypatch):
    """
    A 403 means "you are asking too often". Retrying immediately is what turns
    a soft block into a hard one, so the whole refresh must stand down.
    """
    def limited(request, n):
        return httpx.Response(403, text="Forbidden")

    client, transport = _client(limited)
    monkeypatch.setattr(fetch, "_http", lambda: client)
    monkeypatch.setattr("time.sleep", lambda s: None)

    with pytest.raises(fetch.RateLimited):
        fetch.fetch_text("https://celestrak.org/x", "gp_active.tle", 8.0)
    assert transport.calls == 1, "a 403 must not be retried"

    # And the cooldown must block the next request without a network call.
    with pytest.raises(fetch.RateLimited):
        fetch.fetch_text("https://celestrak.org/y", "gp_other.tle", 8.0)
    assert transport.calls == 1


def test_rate_limit_abandons_remaining_groups(monkeypatch):
    """Whatever was collected before the block still gets stored."""
    call_log = []

    def handler(request, n):
        group = request.url.params.get("GROUP")
        call_log.append(group)
        if group == "stations":
            return httpx.Response(200, text=GOOD_TLE)
        return httpx.Response(429, text="Too Many Requests")

    client, _ = _client(handler)
    monkeypatch.setattr(fetch, "_http", lambda: client)
    monkeypatch.setattr("time.sleep", lambda s: None)

    records, report = fetch.fetch_all_groups(groups=[
        ("stations", "stations"), ("visual", "visual"), ("active", "other"),
    ])
    assert report["rate_limited"] is True
    assert len(records) == 1, "results gathered before the block are kept"
    assert "active" not in call_log, "must not keep walking the group list"


def test_the_politeness_floor_cannot_be_bypassed(monkeypatch):
    """
    Even an explicit forced refresh will not breach the minimum interval.

    This is the guardrail that stops a UI button, a stuck scheduler or an
    over-eager script from turning into a poll loop against a free service.
    """
    fetch._write_cache("gp_stations.tle", GOOD_TLE)

    def unexpected(request, n):
        raise AssertionError("network must not be touched inside the floor")

    client, transport = _client(unexpected)
    monkeypatch.setattr(fetch, "_http", lambda: client)
    monkeypatch.setattr(config, "MIN_FETCH_INTERVAL_HOURS", 8.0)
    monkeypatch.setattr(fetch, "cache_age_hours", lambda key: 0.5)

    resp = fetch.fetch_text("https://celestrak.org/x", "gp_stations.tle",
                            max_age_hours=0.0, force=True)
    assert resp.from_cache
    assert transport.calls == 0


def test_fresh_cache_makes_zero_network_requests(monkeypatch):
    """Phase 1 exit criterion: a restart must not re-fetch."""
    fetch._write_cache("gp_stations.tle", GOOD_TLE)

    def unexpected(request, n):
        raise AssertionError("fresh cache must not hit the network")

    client, transport = _client(unexpected)
    monkeypatch.setattr(fetch, "_http", lambda: client)
    resp = fetch.fetch_text("https://celestrak.org/x", "gp_stations.tle",
                            max_age_hours=8.0)
    assert resp.from_cache and transport.calls == 0


def test_truncated_download_does_not_poison_the_catalogue(db, monkeypatch):
    """
    A transfer cut mid-record must cost that record, not the file.

    This is the case that motivates validating before storing: SGP4 accepts a
    mangled element set and returns confident nonsense rather than an error.
    """
    truncated = GOOD_TLE + "PARTIAL OBJECT\r\n1 25545U 98067A   26218.0539105\r\n"
    records, rejected = fetch.parse_tle_bundle(truncated)
    assert len(records) == 1
    assert rejected >= 1

    store.upsert_satellites(records, conn=db)
    assert store.catalog_stats(conn=db)["total"] == 1
    assert store.get_satellite(25545, conn=db) is None


def test_corrupt_body_is_rejected_and_cache_left_intact(monkeypatch):
    """CelesTrak answers 200 with an error string when a group name is wrong."""
    fetch._write_cache("gp_stations.tle", GOOD_TLE)

    def invalid(request, n):
        return httpx.Response(200, text='Invalid query: "GROUP=nope" (not found)')

    client, _ = _client(invalid)
    monkeypatch.setattr(fetch, "_http", lambda: client)
    monkeypatch.setattr(fetch, "cache_age_hours", lambda key: 99.0)
    monkeypatch.setattr(config, "MIN_FETCH_INTERVAL_HOURS", 0.0)
    monkeypatch.setattr("time.sleep", lambda s: None)

    resp = fetch.fetch_text("https://celestrak.org/x", "gp_stations.tle", 8.0)
    # The good cached copy survives; the error body is never written over it.
    assert "ISS" in resp.text
    cached, _ = fetch._read_cache("gp_stations.tle")
    assert "Invalid query" not in cached


def test_empty_body_is_treated_as_failure(monkeypatch):
    fetch._write_cache("gp_stations.tle", GOOD_TLE)

    def empty(request, n):
        return httpx.Response(200, text="   \n")

    client, _ = _client(empty)
    monkeypatch.setattr(fetch, "_http", lambda: client)
    monkeypatch.setattr(fetch, "cache_age_hours", lambda key: 99.0)
    monkeypatch.setattr(config, "MIN_FETCH_INTERVAL_HOURS", 0.0)
    monkeypatch.setattr("time.sleep", lambda s: None)

    resp = fetch.fetch_text("https://celestrak.org/x", "gp_stations.tle", 8.0)
    assert "ISS" in resp.text


def test_conditional_get_refreshes_the_stamp_without_refetching(monkeypatch):
    """
    satcat.csv is a static file with an ETag, so a 304 saves ~6.7 MB a week.

    The cached body must be kept and its timestamp updated, otherwise the next
    cycle would download the whole thing again.
    """
    fetch._write_cache("satcat.csv", "NORAD_CAT_ID\n25544\n",
                       httpx.Headers({"etag": '"abc"',
                                      "last-modified": "Wed, 05 Aug 2026 23:16:15 GMT"}))
    seen = {}

    def not_modified(request, n):
        seen["inm"] = request.headers.get("if-none-match")
        seen["ims"] = request.headers.get("if-modified-since")
        return httpx.Response(304)

    client, _ = _client(not_modified)
    monkeypatch.setattr(fetch, "_http", lambda: client)
    monkeypatch.setattr(fetch, "cache_age_hours", lambda key: 999.0)
    monkeypatch.setattr(config, "MIN_FETCH_INTERVAL_HOURS", 0.0)

    resp = fetch.fetch_text(config.SATCAT_URL, "satcat.csv", 168.0)
    assert seen["inm"] == '"abc"'
    assert seen["ims"] == "Wed, 05 Aug 2026 23:16:15 GMT"
    assert resp.status == 304
    assert "25544" in resp.text


def test_refresh_reports_errors_without_wiping_the_catalogue(db, monkeypatch):
    """A completely failed cycle must leave the previous data in place."""
    store.upsert_satellites([{
        "norad_id": 25544, "name": ISS_NAME, "tle_line1": ISS_L1,
        "tle_line2": ISS_L2, "epoch_utc": "2026-08-06T01:17:37Z",
        "category": "stations", "mean_motion": 15.49359774,
    }], conn=db)

    def boom(**kwargs):
        raise fetch.FetchError("upstream is down")

    monkeypatch.setattr(fetch, "fetch_all_groups", boom)
    monkeypatch.setattr(fetch, "fetch_satcat", lambda force=False: [])
    monkeypatch.setattr(fetch, "fetch_transmitters", lambda force=False: [])

    result = refresh.refresh_catalog()
    assert result["ok"] is False
    assert result["errors"]
    assert store.catalog_stats(conn=db)["total"] == 1, "catalogue was wiped"


def test_stale_catalogue_is_reported_as_stale(db, monkeypatch):
    """
    Being up and being healthy are different things.

    A month-old catalogue still serves, but a monitor must be able to see the
    difference rather than reading a bare 200 as everything being fine.
    """
    store.set_meta("last_refresh_utc",
                   (datetime.now(timezone.utc) - timedelta(days=30))
                   .strftime("%Y-%m-%dT%H:%M:%SZ"), conn=db)
    last = refresh.last_refresh()
    assert last is not None
    age_h = (datetime.now(timezone.utc) - last).total_seconds() / 3600.0
    assert age_h > config.REFRESH_INTERVAL_HOURS * 3
    assert refresh.needs_refresh() is True


def test_cache_write_is_atomic(monkeypatch):
    """
    A crash mid-write must not leave a truncated file that then reads as fresh.

    The write goes to a temp file and is renamed, so the cache is either the
    old copy or the new one and never half of either.
    """
    fetch._write_cache("gp_stations.tle", GOOD_TLE)
    body, _ = fetch._cache_paths("gp_stations.tle")
    assert body.exists()
    assert not body.with_suffix(body.suffix + ".tmp").exists()
    text, meta = fetch._read_cache("gp_stations.tle")
    assert text == GOOD_TLE
    assert meta["bytes"] == len(GOOD_TLE)
