import asyncio
from datetime import date, datetime
from typing import Any, Generator
from unittest.mock import AsyncMock, Mock

import pytest
import requests
from fastapi import HTTPException, Response
from fastapi.sse import ServerSentEvent
from google.protobuf.message import DecodeError

from generated import gtfs_realtime_pb2
from src.routers.auth import login, logout, me, signup
from src.routers.realtime import (
    _entity_trip_id,
    get_lines,
    get_stops,
    get_transit_system_detail,
    get_transit_systems,
    service_alerts,
    transit_feed,
    trip_detail,
)
from src.routers.saved_stations import (
    get_all_saved_stations,
    get_saved_stations,
    patch_saved_station,
    remove_saved_station,
    save_station,
)
from src.services.feed_fetch import _fetch_feed
from src.models import (
    AffectedRoute,
    AffectedTrip,
    AlertActivePeriod,
    AuthUser,
    LoginRequest,
    SavedStationCreate,
    SavedStationUpdate,
    SignupRequest,
    Status,
    TripPosition,
)
from src.services.saved_stations import (
    SavedStationAlreadyExists,
    SavedStationNotFound,
    UnknownStopName,
    UnknownUser,
)
from src.services.users import EmailAlreadyRegistered, UsernameAlreadyRegistered
from src.services.realtime_feed_cache import RealtimeFeedCache
from src.services.recent_events_cache import RecentEventsCache
from src.services.schedule_cache import ScheduleCache
from src.services.schedule_utils import CalendarRow
from src.services.transfer_cache import TransferCache


@pytest.fixture(autouse=True)  # type: ignore[misc]
def _clear_recent_events_cache() -> Generator[None, None, None]:
    # RecentEventsCache and RealtimeFeedCache are both class-level global
    # state - unlike RealtimeFeedCache's own test file (which sidesteps
    # this with a unique transit_system name per test), several tests
    # below reuse the same name (e.g. "BART"), so without clearing both,
    # a later test's burst/live-feed-peek could pick up an earlier test's
    # cached data instead of exercising a clean stream. transit_feed()'s
    # burst is now filtered against RealtimeFeedCache.peek() (see
    # main.py), so leftover feed state from an earlier test can silently
    # change which burst entries pass the filter - clearing both here,
    # not just RecentEventsCache, is what actually fixes that.
    RecentEventsCache._events.clear()
    RealtimeFeedCache._feed.clear()
    RealtimeFeedCache._fetched_at.clear()
    yield
    RecentEventsCache._events.clear()
    RealtimeFeedCache._feed.clear()
    RealtimeFeedCache._fetched_at.clear()


@pytest.fixture(autouse=True)  # type: ignore[misc]
def _stub_transfer_lookups(
    monkeypatch: pytest.MonkeyPatch,
) -> Generator[None, None, None]:
    # Phase 3 transfers (see .claude/plans/development.md) - transit_feed()/
    # trip_detail() both now call these; stubbed to harmless empty defaults
    # here so every test in this file reaches the code paths it actually
    # tests without separately wiring up Transfer/StopArea fixtures -
    # transfer behavior itself is covered by
    # src/tests/services/test_transfers.py and test_transfer_cache.py.
    monkeypatch.setattr(TransferCache, "get", AsyncMock(return_value=({}, {}, {}, {})))
    monkeypatch.setattr(
        "src.routers.realtime.get_transfers_for_stops", lambda *a, **k: {}
    )
    yield


def _mock_request() -> Mock:
    """transit_feed()/get_transit_systems()/get_transit_system_detail() all
    take `request: Request` now (src/routers/realtime.py) - just to reach
    `request.app.state.posthog_client`/`.quota_group_schedulers`, same as
    before the router split used the module-level `app` directly. `spec=[]`
    means any attribute access that isn't explicitly set below raises
    AttributeError, which getattr(..., default) turns into that default -
    exactly "nothing configured" for every test that doesn't care about
    posthog/scheduler behavior specifically."""
    request = Mock()
    request.app.state = Mock(spec=[])
    return request


async def _first_event(transit_system: str) -> ServerSentEvent:
    agen = transit_feed(transit_system, _mock_request())
    try:
        return await agen.__anext__()
    finally:
        await agen.aclose()


def _mock_transit_system_config(**overrides: Any) -> dict[str, Any]:
    config: dict[str, Any] = {
        "id": 1,
        "realtime_url": "http://example.com/feed",
        "schedule_url": "http://example.com/gtfs.zip",
        "timezone": None,
        "default_schedule_url": None,
        "auth_required": False,
        "min_poll_interval_seconds": 0,
        "alerts_url": None,
        "quota_group": None,
    }
    config.update(overrides)
    return config


def _active_for(*names: str) -> Any:
    """monkeypatch target for get_transit_system_config - patched either as
    src.routers.realtime.get_transit_system_config (transit_feed(), which
    calls it directly) or src.dependencies.get_transit_system_config
    (every other route below, via the shared get_transit_system_or_404
    dependency) depending which endpoint the test exercises. Returns a
    config for any of `names`, None (unknown/inactive system) otherwise."""
    return lambda name: _mock_transit_system_config() if name in names else None


def _active_for_with(**overrides: Any) -> Any:
    """Like _active_for, but for the single-system operating-hours tests
    that need a real `timezone` (every other test's config deliberately
    leaves it None, which skips the operating-hours feature entirely)."""
    return lambda name: _mock_transit_system_config(**overrides)


def _mock_response(content: bytes, status_code: int = 200) -> Mock:
    response = Mock()
    response.content = content
    response.status_code = status_code
    if status_code >= 400:
        response.raise_for_status.side_effect = requests.exceptions.HTTPError(
            f"{status_code} error", response=response
        )
    else:
        response.raise_for_status.side_effect = None
    return response


def _valid_feed_bytes() -> bytes:
    feed = gtfs_realtime_pb2.FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    entity = feed.entity.add()
    entity.id = "e1"
    entity.trip_update.trip.trip_id = "T1"
    entity.trip_update.trip.route_id = "R1"
    return bytes(feed.SerializeToString())


def test_fetch_feed_raises_request_exception_on_connection_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A source that's unreachable (DNS failure, connection refused, etc.)
    # must surface as a RequestException - transit_feed() relies on this to
    # distinguish "retry the poll" from "the bytes we got don't parse".
    def boom(*args: object, **kwargs: object) -> None:
        raise requests.exceptions.ConnectionError("connection refused")

    monkeypatch.setattr(requests, "get", boom)

    with pytest.raises(requests.exceptions.RequestException):
        asyncio.run(_fetch_feed("http://example.com/feed"))


def test_fetch_feed_raises_request_exception_on_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(*args: object, **kwargs: object) -> None:
        raise requests.exceptions.Timeout("timed out")

    monkeypatch.setattr(requests, "get", boom)

    with pytest.raises(requests.exceptions.RequestException):
        asyncio.run(_fetch_feed("http://example.com/feed"))


def test_fetch_feed_raises_request_exception_on_http_error_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A non-2xx status (e.g. the source is down or the URL is wrong) must
    # not be silently handed to ParseFromString as if it were feed bytes -
    # raise_for_status() turns it into a RequestException instead.
    monkeypatch.setattr(
        requests,
        "get",
        lambda *a, **k: _mock_response(b"<html>error page</html>", status_code=500),
    )

    with pytest.raises(requests.exceptions.RequestException):
        asyncio.run(_fetch_feed("http://example.com/feed"))


def test_fetch_feed_raises_decode_error_on_malformed_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        requests,
        "get",
        lambda *a, **k: _mock_response(
            b"not a protobuf at all, just plain text garbage"
        ),
    )

    with pytest.raises(DecodeError):
        asyncio.run(_fetch_feed("http://example.com/feed"))


def test_fetch_feed_empty_body_parses_to_zero_entities_not_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Protobuf treats an empty payload as a valid, all-defaults message
    # rather than a parse error - this is a real GTFS-RT edge case (a source
    # with nothing new to report), not a source error transit_feed() should
    # log or retry over.
    monkeypatch.setattr(requests, "get", lambda *a, **k: _mock_response(b""))

    feed = asyncio.run(_fetch_feed("http://example.com/feed"))

    assert list(feed.entity) == []


def test_fetch_feed_returns_parsed_feed_on_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        requests, "get", lambda *a, **k: _mock_response(_valid_feed_bytes())
    )

    feed = asyncio.run(_fetch_feed("http://example.com/feed"))

    assert len(feed.entity) == 1
    assert feed.entity[0].trip_update.trip.trip_id == "T1"
    assert feed.entity[0].trip_update.trip.route_id == "R1"


def _feed_with_one_active_trip_update() -> bytes:
    feed = gtfs_realtime_pb2.FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    entity = feed.entity.add()
    entity.id = "e1"
    entity.trip_update.trip.trip_id = "T1"
    entity.trip_update.trip.route_id = "R1"
    now = int(datetime.now().timestamp())
    stop = entity.trip_update.stop_time_update.add()
    stop.stop_id = "S1"
    stop.arrival.time = now - 30
    stop.departure.time = now + 30
    return bytes(feed.SerializeToString())


def _feed_with_one_active_trip_update_blank_route_id() -> bytes:
    """Mirrors the real BART scenario (confirmed live elsewhere in this
    codebase): the live feed's TripDescriptor.route_id is left unset -
    route_short_name resolution has to fall back through the trip's own
    stored route_id rather than the live entity's (blank) one."""
    feed = gtfs_realtime_pb2.FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    entity = feed.entity.add()
    entity.id = "e1"
    entity.trip_update.trip.trip_id = "T1"
    now = int(datetime.now().timestamp())
    stop = entity.trip_update.stop_time_update.add()
    stop.stop_id = "S1"
    stop.arrival.time = now - 30
    stop.departure.time = now + 30
    return bytes(feed.SerializeToString())


def test_transit_feed_survives_a_request_error_and_keeps_streaming(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The end-to-end case behind the request: a single bad poll (network
    # blip, source flaking) must not end the SSE stream for connected
    # clients - transit_feed() should log it, wait, and pick back up on the
    # next poll rather than letting the exception propagate out of the
    # generator.
    call_count = {"n": 0}

    def flaky_get(*args: object, **kwargs: object) -> Mock:
        call_count["n"] += 1
        if call_count["n"] == 1:
            raise requests.exceptions.ConnectionError("connection refused")
        return _mock_response(_feed_with_one_active_trip_update())

    monkeypatch.setattr(requests, "get", flaky_get)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock(return_value=None))
    monkeypatch.setattr(
        ScheduleCache,
        "get",
        AsyncMock(
            return_value=({}, {}, {}, {}, {}, {}, {}, {}, {}, {}, {}, {}, [], [], {})
        ),
    )
    monkeypatch.setattr(
        "src.routers.realtime.get_transit_system_config", _active_for("BART")
    )

    event = asyncio.run(_first_event("BART"))

    assert call_count["n"] == 2
    assert event.data.trip_id == "T1"


class _FrozenDatetime:
    """Stand-in for src.main's `datetime` import, so
    datetime.now(ZoneInfo(...)) returns a fixed instant instead of the real
    wall clock - the only call site in main.py (see is_outside_operating_hours
    tests below)."""

    def __init__(self, fixed: datetime) -> None:
        self._fixed = fixed

    def now(self, tz: Any = None) -> datetime:
        return self._fixed


def test_transit_feed_emits_operating_hours_outside_and_skips_poll(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 02:00 local, with a service that only runs 05:00-23:00 (today and
    # yesterday both) - clearly outside operating hours.
    monkeypatch.setattr(
        "src.routers.realtime.datetime", _FrozenDatetime(datetime(2026, 11, 16, 2, 0))
    )
    always_on = CalendarRow(
        service_id="S1",
        weekdays=(True, True, True, True, True, True, True),
        start_date=date(2020, 1, 1),
        end_date=date(2030, 12, 31),
    )
    monkeypatch.setattr(
        ScheduleCache,
        "get",
        AsyncMock(
            return_value=(
                {},
                {},
                {},
                {},
                {},
                {},
                {},
                {},
                {},
                {},
                {},
                {},
                [always_on],  # calendar_rows
                [],  # calendar_date_rows
                {"S1": [(5 * 3600, 23 * 3600)]},  # operating_windows_by_service_id
            )
        ),
    )
    fetch_mock = Mock(side_effect=AssertionError("should not poll while closed"))
    monkeypatch.setattr(requests, "get", fetch_mock)
    monkeypatch.setattr(
        "src.routers.realtime.get_transit_system_config",
        _active_for_with(timezone="America/Los_Angeles"),
    )

    event = asyncio.run(_first_event("SF_Bay_Ferry"))

    assert event.event == "operating_hours"
    assert event.data.outside_operating_hours is True
    fetch_mock.assert_not_called()


def test_transit_feed_emits_operating_hours_in_service_then_polls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "src.routers.realtime.datetime", _FrozenDatetime(datetime(2026, 11, 16, 12, 0))
    )
    always_on = CalendarRow(
        service_id="S1",
        weekdays=(True, True, True, True, True, True, True),
        start_date=date(2020, 1, 1),
        end_date=date(2030, 12, 31),
    )
    monkeypatch.setattr(
        ScheduleCache,
        "get",
        AsyncMock(
            return_value=(
                {},
                {},
                {},
                {},
                {},
                {},
                {},
                {},
                {},
                {},
                {},
                {},
                [always_on],
                [],
                {"S1": [(0, 24 * 3600)]},
            )
        ),
    )
    monkeypatch.setattr(
        requests,
        "get",
        lambda *a, **k: _mock_response(_feed_with_one_active_trip_update()),
    )
    monkeypatch.setattr(
        "src.routers.realtime.get_transit_system_config",
        _active_for_with(timezone="America/Los_Angeles"),
    )

    first, second = asyncio.run(_first_two_events("SF_Bay_Ferry"))

    assert first.event == "operating_hours"
    assert first.data.outside_operating_hours is False
    assert second.event == "trip_update"
    assert second.data.trip_id == "T1"


def test_transit_feed_resolves_route_short_name_from_route_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Confirmed live: SF-MTA's own service alerts refer to routes by
    # short_name ("48 RRT STOP CLOSED"), not trip_headsign - without this,
    # a live event had no visible connection to the alerts about it.
    monkeypatch.setattr(
        requests,
        "get",
        lambda *a, **k: _mock_response(_feed_with_one_active_trip_update()),
    )
    monkeypatch.setattr(
        ScheduleCache,
        "get",
        AsyncMock(
            return_value=(
                {},
                {},
                {},
                {},
                {},
                {},
                {},
                {"R1": "2"},
                {},
                {"R1": "TARAVAL"},
                {},
                {},
                [],
                [],
                {},
            )
        ),
    )
    monkeypatch.setattr(
        "src.routers.realtime.get_transit_system_config", _active_for("SF-MTA")
    )

    event = asyncio.run(_first_event("SF-MTA"))

    assert event.data.route_id == "R1"
    assert event.data.route_short_name == "2"
    assert event.data.route_long_name == "TARAVAL"


def test_transit_feed_route_short_name_falls_back_to_trip_level_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Same trip-then-route fallback as colors_by_trip - covers a source
    # that leaves the live entity's route_id blank (confirmed live: BART),
    # by resolving through the trip's own stored route_id instead. Also
    # covers TripPosition.route_id itself resolving the same way (it's
    # blank on the live entity here too) - see route_id_by_trip.
    monkeypatch.setattr(
        requests,
        "get",
        lambda *a, **k: _mock_response(
            _feed_with_one_active_trip_update_blank_route_id()
        ),
    )
    monkeypatch.setattr(
        ScheduleCache,
        "get",
        AsyncMock(
            return_value=(
                {},
                {},
                {},
                {},
                {},
                {},
                {"T1": "2"},
                {},
                {"T1": "TARAVAL"},
                {},
                {"T1": "R1"},
                {},
                [],
                [],
                {},
            )
        ),
    )
    monkeypatch.setattr(
        "src.routers.realtime.get_transit_system_config", _active_for("SF-MTA")
    )

    event = asyncio.run(_first_event("SF-MTA"))

    assert event.data.route_id == "R1"
    assert event.data.route_short_name == "2"
    assert event.data.route_long_name == "TARAVAL"


def test_transit_feed_yields_cached_recent_events_before_polling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A newly-connected client shouldn't have to wait out a real poll (let
    # alone this system's rate-limit window) to see anything - the first
    # event(s) come from RecentEventsCache, before requests.get is ever
    # called.
    RecentEventsCache.update(
        "BART",
        [
            TripPosition(
                trip_id="CachedTrip",
                stop_id="S9",
                previous=100,
                next=200,
                status=Status.IN_TRANSIT,
                timestamp=42,
            )
        ],
    )

    def boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("requests.get should not be called for the cached burst")

    monkeypatch.setattr(requests, "get", boom)
    monkeypatch.setattr(
        "src.routers.realtime.get_transit_system_config", _active_for("BART")
    )

    event = asyncio.run(_first_event("BART"))

    assert event.data.trip_id == "CachedTrip"


def test_transit_feed_filters_burst_entries_not_in_cached_live_feed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Confirmed live in prod: a RecentEventsCache trip whose run has already
    # ended (no longer in the live feed) still got served in the burst,
    # and clicking it 404'd from trip_detail() - indistinguishable from a
    # real error to a client. Filtering against RealtimeFeedCache.peek()
    # closes that gap.
    #
    # Seeds RealtimeFeedCache._feed directly rather than via .get() - two
    # separate top-level asyncio.run() calls (one to seed, one for
    # _first_event below) are two separate event loops, and an
    # asyncio.Lock created in one hangs forever if awaited from another;
    # .get()'s per-system lock only gets touched on an actual cache-miss
    # fetch, so writing the cache directly sidesteps that entirely.
    live_feed = gtfs_realtime_pb2.FeedMessage()
    live_entity = live_feed.entity.add()
    live_entity.id = "e1"
    live_entity.trip_update.trip.trip_id = "StillLiveTrip"
    RealtimeFeedCache._feed["PeekFilterSystem"] = live_feed

    RecentEventsCache.update(
        "PeekFilterSystem",
        [
            TripPosition(
                trip_id="EndedTrip",
                stop_id="S9",
                previous=100,
                next=200,
                status=Status.IN_TRANSIT,
                timestamp=1,
            )
        ],
    )

    # EndedTrip isn't in the live feed above, so the burst loop should
    # yield nothing for it - the first real event comes from the normal
    # poll loop instead, which (min_poll_interval_seconds=0, so always a
    # "fresh" fetch) reuses this same mocked response.
    monkeypatch.setattr(
        requests,
        "get",
        lambda *a, **k: _mock_response(_feed_with_one_active_trip_update()),
    )
    monkeypatch.setattr(
        ScheduleCache,
        "get",
        AsyncMock(
            return_value=({}, {}, {}, {}, {}, {}, {}, {}, {}, {}, {}, {}, [], [], {})
        ),
    )
    monkeypatch.setattr(
        "src.routers.realtime.get_transit_system_config",
        _active_for("PeekFilterSystem"),
    )

    event = asyncio.run(_first_event("PeekFilterSystem"))

    assert event.data.trip_id != "EndedTrip"
    assert event.data.trip_id == "T1"  # from _feed_with_one_active_trip_update()


def test_transit_feed_keeps_burst_entries_still_in_cached_live_feed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live_feed = gtfs_realtime_pb2.FeedMessage()
    live_entity = live_feed.entity.add()
    live_entity.id = "e1"
    live_entity.trip_update.trip.trip_id = "StillLiveTrip"
    RealtimeFeedCache._feed["PeekKeepSystem"] = live_feed

    RecentEventsCache.update(
        "PeekKeepSystem",
        [
            TripPosition(
                trip_id="StillLiveTrip",
                stop_id="S9",
                previous=100,
                next=200,
                status=Status.IN_TRANSIT,
                timestamp=1,
            )
        ],
    )

    def boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("requests.get should not be called for the cached burst")

    monkeypatch.setattr(requests, "get", boom)
    monkeypatch.setattr(
        "src.routers.realtime.get_transit_system_config", _active_for("PeekKeepSystem")
    )

    event = asyncio.run(_first_event("PeekKeepSystem"))

    assert event.data.trip_id == "StillLiveTrip"


def test_transit_feed_populates_recent_events_cache_after_a_poll(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # RecentEventsCache.update() runs after a poll's whole entity loop - a
    # single grabbed event (_first_event) closes the generator before that
    # point is ever reached, so this needs a second event to force the
    # generator to resume past it (into the update call, the sleep, and the
    # next poll iteration).
    monkeypatch.setattr(
        requests,
        "get",
        lambda *a, **k: _mock_response(_feed_with_one_active_trip_update()),
    )
    monkeypatch.setattr(
        ScheduleCache,
        "get",
        AsyncMock(
            return_value=({}, {}, {}, {}, {}, {}, {}, {}, {}, {}, {}, {}, [], [], {})
        ),
    )
    monkeypatch.setattr(asyncio, "sleep", AsyncMock(return_value=None))
    monkeypatch.setattr(
        "src.routers.realtime.get_transit_system_config", _active_for("BART")
    )

    asyncio.run(_first_two_events("BART"))

    cached = RecentEventsCache.get("BART")
    assert [p.trip_id for p in cached] == ["T1"]


def test_entity_trip_id_uses_descriptor_trip_id_when_present() -> None:
    feed = gtfs_realtime_pb2.FeedMessage()
    entity = feed.entity.add()
    entity.id = "e1"
    entity.trip_update.trip.trip_id = "T1"

    assert _entity_trip_id(entity) == "T1"


def test_entity_trip_id_falls_back_to_entity_id_when_trip_id_blank() -> None:
    # Real HSL case: trip_update.trip.trip_id is an empty string on every
    # entity - FeedEntity.id is the only thing that actually distinguishes
    # one vehicle from another.
    feed = gtfs_realtime_pb2.FeedMessage()
    entity = feed.entity.add()
    entity.id = "e1"

    assert _entity_trip_id(entity) == "e1"


def _feed_with_two_blank_trip_id_entities() -> bytes:
    # Mirrors HSL: every entity's trip_id is blank, but each has its own
    # distinct FeedEntity.id and is independently positionable.
    feed = gtfs_realtime_pb2.FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    now = int(datetime.now().timestamp())
    for entity_id, stop_id in (("e1", "S1"), ("e2", "S2")):
        entity = feed.entity.add()
        entity.id = entity_id
        # TripUpdate.trip is a required submessage in the gtfs-realtime
        # proto2 schema - explicitly setting trip_id to "" (not just leaving
        # trip untouched) is what marks it present, mirroring real HSL
        # entities which do include this submessage, just with a blank
        # trip_id inside it.
        entity.trip_update.trip.trip_id = ""
        stop = entity.trip_update.stop_time_update.add()
        stop.stop_id = stop_id
        stop.arrival.time = now - 30
        stop.departure.time = now + 30
    return bytes(feed.SerializeToString())


async def _first_two_events(transit_system: str) -> list[ServerSentEvent]:
    agen = transit_feed(transit_system, _mock_request())
    try:
        return [await agen.__anext__(), await agen.__anext__()]
    finally:
        await agen.aclose()


def test_transit_feed_falls_back_to_entity_id_for_blank_trip_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Without the fallback, both entities below would emit trip_id="" and
    # the frontend (which keys live rows by trip_id) would collapse them
    # into a single row - see project memory on the Helsinki live-feed bug.
    monkeypatch.setattr(
        requests,
        "get",
        lambda *a, **k: _mock_response(_feed_with_two_blank_trip_id_entities()),
    )
    monkeypatch.setattr(
        ScheduleCache,
        "get",
        AsyncMock(
            return_value=({}, {}, {}, {}, {}, {}, {}, {}, {}, {}, {}, {}, [], [], {})
        ),
    )
    monkeypatch.setattr(
        "src.routers.realtime.get_transit_system_config",
        _active_for("Helsinki_Regional_Transport"),
    )

    events = asyncio.run(_first_two_events("Helsinki_Regional_Transport"))

    trip_ids = {event.data.trip_id for event in events}
    assert trip_ids == {"e1", "e2"}


EMPTY_SCHEDULE_CONTEXT: dict[str, Any] = {"trip": None, "route": None, "stops": {}}


def _feed_with_trip_detail_entity() -> bytes:
    """Deliberately mirrors the real BART bug this endpoint was built
    against: the live feed's TripDescriptor.route_id is left unset, even
    though the trip is real and has a route in our own stored Schedule
    data - trip_detail() must fall back to the DB's route_id, not just
    trust (or silently drop) whatever the live feed does or doesn't say."""
    feed = gtfs_realtime_pb2.FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    entity = feed.entity.add()
    entity.id = "e1"
    entity.trip_update.trip.trip_id = "T1"
    entity.trip_update.trip.direction_id = 1
    entity.trip_update.trip.start_time = "08:00:00"
    entity.trip_update.trip.start_date = "20260901"
    entity.trip_update.vehicle.id = "V1"
    entity.trip_update.vehicle.label = "Vehicle One"
    entity.trip_update.delay = 120
    entity.trip_update.timestamp = 1_700_000_000

    stop1 = entity.trip_update.stop_time_update.add()
    stop1.stop_sequence = 1
    stop1.stop_id = "S1"
    stop1.arrival.time = 1_700_000_100
    stop1.arrival.delay = 60
    stop1.departure.time = 1_700_000_130
    stop1.departure.delay = 60

    stop2 = entity.trip_update.stop_time_update.add()
    stop2.stop_sequence = 2
    stop2.stop_id = "S2"
    stop2.schedule_relationship = gtfs_realtime_pb2.TripUpdate.StopTimeUpdate.SKIPPED

    return bytes(feed.SerializeToString())


def _mock_schedule_context() -> dict[str, Any]:
    return {
        "trip": {
            "route_id": "R1",
            "trip_headsign": "Downtown",
            "direction_id": 1,
            "trip_short_name": "509",
            "wheelchair_accessible": 1,
            "bikes_allowed": 2,
        },
        "route": {
            "route_short_name": "Red",
            "route_long_name": "Red Line",
            "route_url": "https://agency.example/red",
            "route_color": "FF0000",
            "route_text_color": "FFFFFF",
            "route_type": 1,
        },
        "stops": {
            "S1": {
                "stop_name": "First St",
                "stop_lat": 37.1,
                "stop_lon": -122.1,
                "platform_code": "1",
                "platform_name": None,
                "wheelchair_boarding": 1,
            },
        },
    }


def test_trip_detail_404s_for_unknown_transit_system(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("src.dependencies.get_transit_system_config", _active_for())

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(trip_detail("NotASystem", "T1"))
    assert exc_info.value.status_code == 404


def test_trip_detail_502s_on_request_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*args: object, **kwargs: object) -> None:
        raise requests.exceptions.ConnectionError("connection refused")

    monkeypatch.setattr(requests, "get", boom)
    monkeypatch.setattr(
        "src.dependencies.get_transit_system_config", _active_for("BART")
    )

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(trip_detail("BART", "T1"))
    assert exc_info.value.status_code == 502


def test_trip_detail_502s_on_parse_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        requests,
        "get",
        lambda *a, **k: _mock_response(b"not a protobuf, just garbage"),
    )
    monkeypatch.setattr(
        "src.dependencies.get_transit_system_config", _active_for("BART")
    )

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(trip_detail("BART", "T1"))
    assert exc_info.value.status_code == 502


def test_trip_detail_404s_when_trip_not_in_current_feed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        requests, "get", lambda *a, **k: _mock_response(_valid_feed_bytes())
    )
    monkeypatch.setattr(
        "src.dependencies.get_transit_system_config", _active_for("BART")
    )

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(trip_detail("BART", "some-other-trip-id"))
    assert exc_info.value.status_code == 404


def test_trip_detail_matches_entity_by_fallback_id_when_trip_id_blank(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Real HSL case: trip_update.trip.trip_id is blank, so /trip_detail has
    # to be looked up by the same entity-id fallback transit_feed() emits -
    # matching on the raw (blank) descriptor trip_id would just grab
    # whichever blank-trip_id entity happens to come first in the feed.
    monkeypatch.setattr(
        requests,
        "get",
        lambda *a, **k: _mock_response(_feed_with_two_blank_trip_id_entities()),
    )
    monkeypatch.setattr(
        "src.routers.realtime.get_trip_schedule_context",
        lambda *a, **k: EMPTY_SCHEDULE_CONTEXT,
    )
    monkeypatch.setattr(
        "src.routers.realtime.get_scheduled_tail_stops", lambda *a, **k: []
    )
    monkeypatch.setattr(
        "src.dependencies.get_transit_system_config",
        _active_for("Helsinki_Regional_Transport"),
    )

    detail = asyncio.run(trip_detail("Helsinki_Regional_Transport", "e2"))

    assert detail.trip_id == "e2"
    assert detail.stops[0].stop_id == "S2"


def test_trip_detail_merges_live_feed_with_schedule_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        requests,
        "get",
        lambda *a, **k: _mock_response(_feed_with_trip_detail_entity()),
    )
    monkeypatch.setattr(
        "src.routers.realtime.get_trip_schedule_context",
        lambda *a, **k: _mock_schedule_context(),
    )
    # This test isn't about the tail-stop backfill - stub it out so it can't
    # accidentally pass or fail based on whatever real stop_times.txt happens
    # to be sitting in src/metadata/BART/ on whichever machine runs it.
    monkeypatch.setattr(
        "src.routers.realtime.get_scheduled_tail_stops", lambda *a, **k: []
    )
    monkeypatch.setattr(
        "src.dependencies.get_transit_system_config", _active_for("BART")
    )

    detail = asyncio.run(trip_detail("BART", "T1"))

    assert detail.trip_id == "T1"
    # TripDescriptor.route_id was never set on the live entity - this is
    # only non-None because it fell back to the DB's stored route_id.
    assert detail.route_id == "R1"
    assert detail.direction_id == 1
    assert detail.trip_headsign == "Downtown"
    assert detail.trip_short_name == "509"
    assert detail.wheelchair_accessible == 1
    assert detail.bikes_allowed == 2
    assert detail.start_time == "08:00:00"
    assert detail.start_date == "20260901"
    assert detail.schedule_relationship == "SCHEDULED"
    assert detail.delay == 120
    assert detail.timestamp == 1_700_000_000
    assert detail.vehicle_id == "V1"
    assert detail.vehicle_label == "Vehicle One"
    assert detail.route_short_name == "Red"
    assert detail.route_long_name == "Red Line"
    assert detail.route_color == "FF0000"
    assert detail.route_type == 1

    assert len(detail.stops) == 2
    first, second = detail.stops

    assert first.stop_id == "S1"
    assert first.stop_sequence == 1
    assert first.stop_name == "First St"
    assert first.stop_lat == 37.1
    assert first.stop_lon == -122.1
    assert first.platform_code == "1"
    assert first.wheelchair_boarding == 1
    assert first.arrival_time == 1_700_000_100
    assert first.arrival_delay == 60
    assert first.departure_time == 1_700_000_130
    assert first.departure_delay == 60
    assert first.schedule_relationship == "SCHEDULED"

    # S2 has no Schedule-side match and no arrival/departure - every
    # Schedule-derived field should degrade to None rather than error,
    # and the live SKIPPED status must come through correctly.
    assert second.stop_id == "S2"
    assert second.stop_name is None
    assert second.arrival_time is None
    assert second.departure_time is None
    assert second.schedule_relationship == "SKIPPED"


def test_trip_detail_missing_schedule_context_degrades_gracefully(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A trip that's live right now but wasn't in our last Schedule fetch
    (e.g. newly added) should still return a usable response - just
    without the Schedule-derived fields, not a crash."""
    monkeypatch.setattr(
        requests,
        "get",
        lambda *a, **k: _mock_response(_feed_with_trip_detail_entity()),
    )
    monkeypatch.setattr(
        "src.routers.realtime.get_trip_schedule_context",
        lambda *a, **k: EMPTY_SCHEDULE_CONTEXT,
    )
    monkeypatch.setattr(
        "src.routers.realtime.get_scheduled_tail_stops", lambda *a, **k: []
    )
    monkeypatch.setattr(
        "src.dependencies.get_transit_system_config", _active_for("BART")
    )

    detail = asyncio.run(trip_detail("BART", "T1"))

    assert detail.trip_id == "T1"
    assert detail.route_id is None
    assert detail.trip_headsign is None
    assert detail.route_short_name is None
    assert detail.stops[0].stop_name is None


def test_trip_detail_backfills_tail_stops_missing_from_live_feed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the live feed stops short of the end of the line (confirmed
    live: BART), the response should still cover the rest of the route
    from our stored Schedule data - each backfilled stop marked NO_DATA
    with no arrival/departure info, since none was ever published."""
    monkeypatch.setattr(
        requests,
        "get",
        lambda *a, **k: _mock_response(_feed_with_trip_detail_entity()),
    )
    monkeypatch.setattr(
        "src.routers.realtime.get_scheduled_tail_stops",
        lambda transit_system, trip_id, live_stop_ids: (
            [(3, "S3"), (4, "S4")] if live_stop_ids == ["S1", "S2"] else []
        ),
    )

    def _schedule_context(
        transit_system: str, trip_id: str, stop_ids: list[str]
    ) -> dict[str, Any]:
        context = _mock_schedule_context()
        # The endpoint must ask for tail stops too, not just the live ones.
        assert set(stop_ids) == {"S1", "S2", "S3", "S4"}
        context["stops"]["S3"] = {
            "stop_name": "Third St",
            "stop_lat": 37.3,
            "stop_lon": -122.3,
            "platform_code": "3",
            "platform_name": None,
            "wheelchair_boarding": 1,
        }
        return context

    monkeypatch.setattr(
        "src.routers.realtime.get_trip_schedule_context", _schedule_context
    )
    monkeypatch.setattr(
        "src.dependencies.get_transit_system_config", _active_for("BART")
    )

    detail = asyncio.run(trip_detail("BART", "T1"))

    assert len(detail.stops) == 4
    third, fourth = detail.stops[2], detail.stops[3]

    assert third.stop_id == "S3"
    assert third.stop_sequence == 3
    assert third.stop_name == "Third St"
    assert third.stop_lat == 37.3
    assert third.arrival_time is None
    assert third.arrival_delay is None
    assert third.departure_time is None
    assert third.departure_delay is None
    assert third.schedule_relationship == "NO_DATA"

    # S4 has no Schedule-side match either - should degrade to None, not error.
    assert fourth.stop_id == "S4"
    assert fourth.stop_sequence == 4
    assert fourth.stop_name is None
    assert fourth.schedule_relationship == "NO_DATA"


def test_transit_system_detail_404s_for_unknown_system(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("src.dependencies.get_transit_system_config", _active_for())

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(get_transit_system_detail("NotASystem", _mock_request()))
    assert exc_info.value.status_code == 404


def test_transit_system_detail_returns_full_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "src.dependencies.get_transit_system_config",
        lambda name: (
            _mock_transit_system_config(
                timezone="America/Los_Angeles",
                default_schedule_url="https://www.bart.gov/schedules",
                auth_required=True,
            )
            if name == "BART"
            else None
        ),
    )

    detail = asyncio.run(get_transit_system_detail("BART", _mock_request()))

    assert detail.name == "BART"
    assert detail.timezone == "America/Los_Angeles"
    assert detail.default_schedule_url == "https://www.bart.gov/schedules"
    assert detail.auth_required is True


def test_transit_system_detail_degrades_gracefully_when_fields_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A system that's configured but hasn't had a successful Schedule fetch
    # yet (or whose agency.txt didn't parse) should degrade to None/False,
    # not error - matches how every other Schedule-derived field behaves.
    monkeypatch.setattr(
        "src.dependencies.get_transit_system_config", _active_for("BART")
    )

    detail = asyncio.run(get_transit_system_detail("BART", _mock_request()))

    assert detail.name == "BART"
    assert detail.timezone is None
    assert detail.default_schedule_url is None
    assert detail.auth_required is False


def test_get_transit_systems_returns_active_system_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "src.routers.realtime.get_active_transit_systems",
        lambda: [
            {
                "name": "BART",
                "realtime_url": "http://example.com/bart",
                "schedule_url": "http://example.com/bart.zip",
                "auth_required": False,
            },
            {
                "name": "MBTA",
                "realtime_url": "http://example.com/mbta",
                "schedule_url": "http://example.com/mbta.zip",
                "auth_required": False,
            },
        ],
    )

    request = Mock()
    request.app.state = Mock(spec=[])
    systems = asyncio.run(get_transit_systems(request))

    assert systems == ["BART", "MBTA"]


def _active_with_alerts(*names: str) -> Any:
    """monkeypatch target for src.dependencies.get_transit_system_config -
    like _active_for, but with alerts_url populated, since service_alerts()
    404s on a system with no alerts feed configured even if it's otherwise
    active."""
    return lambda name: (
        _mock_transit_system_config(alerts_url="http://example.com/alerts")
        if name in names
        else None
    )


def _valid_alerts_feed_bytes() -> bytes:
    feed = gtfs_realtime_pb2.FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    entity = feed.entity.add()
    entity.id = "A1"
    alert = entity.alert
    alert.cause = gtfs_realtime_pb2.Alert.MAINTENANCE
    alert.effect = gtfs_realtime_pb2.Alert.DETOUR
    alert.severity_level = gtfs_realtime_pb2.Alert.WARNING
    alert.header_text.translation.add(text="Weekend maintenance", language="en")
    alert.description_text.translation.add(
        text="Trains replaced by shuttle buses", language="en"
    )
    alert.url.translation.add(text="http://example.com/alert-details", language="en")
    period = alert.active_period.add()
    period.start = 1_700_000_000
    period.end = 1_700_100_000
    informed = alert.informed_entity.add()
    informed.trip.trip_id = "T1"
    return feed.SerializeToString()


def test_service_alerts_404s_for_unknown_transit_system(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "src.dependencies.get_transit_system_config", _active_with_alerts()
    )

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(service_alerts("NotASystem"))
    assert exc_info.value.status_code == 404


def test_service_alerts_404s_when_no_alerts_url_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # BART is active and has a realtime_url, but _active_for's default
    # config leaves alerts_url unset - same 404 as an unknown system, since
    # there's nothing for this endpoint to fetch either way.
    monkeypatch.setattr(
        "src.dependencies.get_transit_system_config", _active_for("BART")
    )

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(service_alerts("BART"))
    assert exc_info.value.status_code == 404


def test_service_alerts_502s_on_request_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*args: object, **kwargs: object) -> None:
        raise requests.exceptions.ConnectionError("connection refused")

    monkeypatch.setattr(requests, "get", boom)
    monkeypatch.setattr(
        "src.dependencies.get_transit_system_config", _active_with_alerts("BART")
    )

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(service_alerts("BART"))
    assert exc_info.value.status_code == 502


def test_service_alerts_502s_on_parse_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        requests,
        "get",
        lambda *a, **k: _mock_response(b"not a protobuf, just garbage"),
    )
    monkeypatch.setattr(
        "src.dependencies.get_transit_system_config", _active_with_alerts("BART")
    )

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(service_alerts("BART"))
    assert exc_info.value.status_code == 502


def test_service_alerts_returns_hydrated_alerts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        requests, "get", lambda *a, **k: _mock_response(_valid_alerts_feed_bytes())
    )
    monkeypatch.setattr(
        "src.dependencies.get_transit_system_config", _active_with_alerts("BART")
    )
    monkeypatch.setattr(
        "src.routers.realtime.get_alert_hydration_data",
        lambda transit_system, trip_ids, route_ids: (
            {"T1": {"trip_headsign": "Downtown", "route_id": "R1"}},
            {"R1": {"route_short_name": "Red", "route_long_name": "Red Line"}},
        ),
    )

    alerts = asyncio.run(service_alerts("BART"))

    assert len(alerts) == 1
    alert = alerts[0]
    assert alert.alert_id == "A1"
    assert alert.cause == "MAINTENANCE"
    assert alert.effect == "DETOUR"
    assert alert.severity_level == "WARNING"
    assert alert.header_text == "Weekend maintenance"
    assert alert.description_text == "Trains replaced by shuttle buses"
    assert alert.url == "http://example.com/alert-details"
    assert alert.active_period == [
        AlertActivePeriod(start=1_700_000_000, end=1_700_100_000)
    ]
    assert alert.affected_trips == [
        AffectedTrip(trip_id="T1", trip_headsign="Downtown", route_id="R1")
    ]
    # R1 was only referenced through T1's own route_id, not directly in
    # any informed_entity - still expected to show up, hydrated.
    assert alert.affected_routes == [
        AffectedRoute(route_id="R1", route_short_name="Red", route_long_name="Red Line")
    ]


def test_service_alerts_degrades_gracefully_without_hydration_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A trip_id/route_id the live alert names but we have no Schedule data
    for should still show up, just without the hydrated fields - not get
    dropped or error."""
    monkeypatch.setattr(
        requests, "get", lambda *a, **k: _mock_response(_valid_alerts_feed_bytes())
    )
    monkeypatch.setattr(
        "src.dependencies.get_transit_system_config", _active_with_alerts("BART")
    )
    monkeypatch.setattr(
        "src.routers.realtime.get_alert_hydration_data", lambda *a, **k: ({}, {})
    )

    alerts = asyncio.run(service_alerts("BART"))

    assert len(alerts) == 1
    assert alerts[0].affected_trips == [
        AffectedTrip(trip_id="T1", trip_headsign=None, route_id=None)
    ]
    assert alerts[0].affected_routes == []


def test_get_lines_404s_for_unknown_system(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("src.dependencies.get_transit_system_config", _active_for())

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(get_lines("NotASystem"))
    assert exc_info.value.status_code == 404


def test_get_lines_dedupes_by_route_and_headsign(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Mirrors BART's own Line identity (see LineSummary's docstring):
    # route_short_name/route_long_name alone can't distinguish direction,
    # so two trips on the same route but different headsigns (T1/T2) stay
    # distinct, while two trips that share both (T1/T3) collapse to one row.
    monkeypatch.setattr(
        ScheduleCache,
        "get",
        AsyncMock(
            return_value=(
                {"T1": "Richmond", "T2": "Daly City", "T3": "Richmond"},  # trips
                {},  # stops
                {},  # headsigns_by_route_dir
                {},  # colors_by_trip
                {},  # colors_by_route
                {},  # colors_by_stop
                {},  # short_names_by_trip
                {"R1": "Yellow-N"},  # short_names_by_route
                {},  # long_names_by_trip
                {"R1": "Antioch to SFO/Millbrae"},  # long_names_by_route
                {"T1": "R1", "T2": "R1", "T3": "R1"},  # route_id_by_trip
                {},  # intra_transfers_by_stop
                [],  # calendar_rows
                [],  # calendar_date_rows
                {},  # operating_windows_by_service_id
            )
        ),
    )
    monkeypatch.setattr(
        "src.dependencies.get_transit_system_config", _active_for("BART")
    )

    lines = asyncio.run(get_lines("BART"))

    assert sorted((line.route_id, line.trip_headsign) for line in lines) == [
        ("R1", "Daly City"),
        ("R1", "Richmond"),
    ]
    assert all(line.route_short_name == "Yellow-N" for line in lines)
    assert all(line.route_long_name == "Antioch to SFO/Millbrae" for line in lines)


def test_get_lines_skips_trips_with_no_resolved_route_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A trip_id with no entry in route_id_by_trip (schedule data never
    # resolved a route for it) contributes nothing, rather than a
    # LineSummary with route_id=None.
    monkeypatch.setattr(
        ScheduleCache,
        "get",
        AsyncMock(
            return_value=(
                {"T1": "Richmond"},
                {},
                {},
                {},
                {},
                {},
                {},
                {},
                {},
                {},
                {},  # route_id_by_trip - empty, T1 unresolved
                {},
                [],
                [],
                {},
            )
        ),
    )
    monkeypatch.setattr(
        "src.dependencies.get_transit_system_config", _active_for("BART")
    )

    assert asyncio.run(get_lines("BART")) == []


def test_get_stops_404s_for_unknown_system(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("src.dependencies.get_transit_system_config", _active_for())

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(get_stops("NotASystem"))
    assert exc_info.value.status_code == 404


def test_get_stops_returns_distinct_sorted_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Two different stop_ids sharing one display name (e.g. two platforms
    # both named "Richmond") collapse to a single filter-checklist entry.
    monkeypatch.setattr(
        ScheduleCache,
        "get",
        AsyncMock(
            return_value=(
                {},
                {"S1": "Richmond", "S2": "Daly City", "S3": "Richmond"},  # stops
                {},
                {},
                {},
                {},
                {},
                {},
                {},
                {},
                {},
                {},
                [],
                [],
                {},
            )
        ),
    )
    monkeypatch.setattr(
        "src.dependencies.get_transit_system_config", _active_for("BART")
    )

    assert asyncio.run(get_stops("BART")) == ["Daly City", "Richmond"]


# --- Phase 4 (.claude/plans/development.md): auth + saved stations ---


def _stops_schedule_cache_return(stops: dict[str, str]) -> AsyncMock:
    return AsyncMock(
        return_value=(
            {},
            stops,
            {},
            {},
            {},
            {},
            {},
            {},
            {},
            {},
            {},
            {},
            [],
            [],
            {},
        )
    )


def test_signup_request_rejects_password_over_72_bytes() -> None:
    # bcrypt's own hard limit - confirmed live this PR to otherwise raise
    # an uncaught ValueError inside signup() (an unhandled 500) rather
    # than a clean 422 here at the request-validation boundary.
    with pytest.raises(ValueError):
        SignupRequest(email="rider@example.com", username="rider", password="x" * 73)


def test_signup_request_rejects_password_under_8_chars() -> None:
    with pytest.raises(ValueError):
        SignupRequest(email="rider@example.com", username="rider", password="short")


def test_signup_request_rejects_malformed_email() -> None:
    with pytest.raises(ValueError):
        SignupRequest(email="not-an-email", username="rider", password="password123")


def test_signup_request_strips_username_and_email_whitespace() -> None:
    body = SignupRequest(
        email="  rider@example.com  ", username="  rider  ", password="password123"
    )
    assert body.email == "rider@example.com"
    assert body.username == "rider"


def test_signup_request_strips_before_enforcing_username_min_length() -> None:
    # Stripped first, then length-checked - "  ab  " (6 chars) must not
    # pass min_length=3 only to be trimmed down to "ab" (2 chars)
    # afterward and stored under that too-short value.
    with pytest.raises(ValueError):
        SignupRequest(
            email="rider@example.com", username="  ab  ", password="password123"
        )


def test_signup_request_rejects_non_ascii_username() -> None:
    # get_user_by_username matches case-insensitively via SQL lower()
    # (Postgres) vs. Python's str.lower() - two case-folding tables that
    # can disagree on non-ASCII input on this project's musl-based
    # Postgres image. ASCII-only sidesteps the mismatch entirely.
    with pytest.raises(ValueError):
        SignupRequest(
            email="rider@example.com", username="Émile", password="password123"
        )


def test_login_request_strips_username_whitespace() -> None:
    body = LoginRequest(username="  rider  ", password="password123")
    assert body.username == "rider"


def test_login_request_rejects_password_over_72_bytes() -> None:
    with pytest.raises(ValueError):
        LoginRequest(username="rider", password="x" * 73)


def test_signup_sets_cookie_and_returns_email(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "src.routers.auth.create_user", lambda email, username, password_hash: 1
    )
    response = Response()

    result = asyncio.run(
        signup(
            SignupRequest(
                email="rider@example.com", username="rider", password="password123"
            ),
            response,
        )
    )

    assert result == AuthUser(email="rider@example.com", username="rider")
    set_cookie_values = [
        value for name, value in response.raw_headers if name == b"set-cookie"
    ]
    assert any(b"session=" in value for value in set_cookie_values)
    # Derived from SESSION_TTL (see main.py's _set_session_cookie) - not a
    # separately-maintained literal that could silently drift from the
    # JWT's own exp claim.
    from src.services.auth import SESSION_TTL

    expected_max_age = f"max-age={int(SESSION_TTL.total_seconds())}".encode()
    assert any(expected_max_age in value.lower() for value in set_cookie_values)


def test_signup_rejects_duplicate_email(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(email: str, username: str, password_hash: str) -> int:
        raise EmailAlreadyRegistered(email)

    monkeypatch.setattr("src.routers.auth.create_user", _boom)

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            signup(
                SignupRequest(
                    email="dup@example.com", username="rider", password="password123"
                ),
                Response(),
            )
        )
    assert exc_info.value.status_code == 409


def test_signup_rejects_duplicate_username(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(email: str, username: str, password_hash: str) -> int:
        raise UsernameAlreadyRegistered(username)

    monkeypatch.setattr("src.routers.auth.create_user", _boom)

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            signup(
                SignupRequest(
                    email="rider@example.com",
                    username="dupname",
                    password="password123",
                ),
                Response(),
            )
        )
    assert exc_info.value.status_code == 409


def test_login_succeeds_with_correct_password(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.services.auth import hash_password

    monkeypatch.setattr(
        "src.routers.auth.get_user_by_username",
        lambda username: {
            "id": 1,
            "email": "rider@example.com",
            "username": username,
            "password_hash": hash_password("password123"),
        },
    )

    result = asyncio.run(
        login(LoginRequest(username="rider", password="password123"), Response())
    )
    assert result == AuthUser(email="rider@example.com", username="rider")


def test_login_rejects_wrong_password(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.services.auth import hash_password

    monkeypatch.setattr(
        "src.routers.auth.get_user_by_username",
        lambda username: {
            "id": 1,
            "email": "rider@example.com",
            "username": username,
            "password_hash": hash_password("pw"),
        },
    )

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(login(LoginRequest(username="rider", password="wrong"), Response()))
    assert exc_info.value.status_code == 401


def test_login_rejects_unknown_username(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("src.routers.auth.get_user_by_username", lambda username: None)

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            login(LoginRequest(username="nobody", password="password123"), Response())
        )
    assert exc_info.value.status_code == 401


def test_logout_clears_cookie() -> None:
    response = Response()
    result = asyncio.run(logout(response))
    assert result == {"ok": True}
    set_cookie_values = [
        value for name, value in response.raw_headers if name == b"set-cookie"
    ]
    assert any(b"session=" in value for value in set_cookie_values)
    # Must match _set_session_cookie's own attributes (httponly/samesite,
    # and secure in prod) - a browser silently ignores a delete attempt
    # for an existing Secure cookie unless the deleting response is itself
    # marked Secure too, so a mismatch here would make logout a no-op in
    # prod while looking like it worked.
    assert any(b"httponly" in value.lower() for value in set_cookie_values)
    assert any(b"samesite=lax" in value.lower() for value in set_cookie_values)


def test_me_returns_current_user() -> None:
    user = AuthUser(email="rider@example.com", username="rider")
    result = asyncio.run(me(user=user))
    assert result == user


def test_save_station_404s_for_unknown_system(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("src.dependencies.get_transit_system_config", _active_for())

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            save_station("NotASystem", SavedStationCreate(stop_name="X"), user_id=1)
        )
    assert exc_info.value.status_code == 404


def test_save_station_404s_for_unknown_stop_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "src.dependencies.get_transit_system_config", _active_for("BART")
    )
    monkeypatch.setattr(
        ScheduleCache, "get", _stops_schedule_cache_return({"S1": "Embarcadero"})
    )

    def _boom(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise UnknownStopName("Nowhere")

    monkeypatch.setattr("src.routers.saved_stations.create_saved_station", _boom)

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            save_station("BART", SavedStationCreate(stop_name="Nowhere"), user_id=1)
        )
    assert exc_info.value.status_code == 404


def test_save_station_409s_on_duplicate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "src.dependencies.get_transit_system_config", _active_for("BART")
    )
    monkeypatch.setattr(
        ScheduleCache, "get", _stops_schedule_cache_return({"S1": "Embarcadero"})
    )

    def _boom(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise SavedStationAlreadyExists("Embarcadero")

    monkeypatch.setattr("src.routers.saved_stations.create_saved_station", _boom)

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            save_station("BART", SavedStationCreate(stop_name="Embarcadero"), user_id=1)
        )
    assert exc_info.value.status_code == 409


def test_save_station_401s_for_unknown_user(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "src.dependencies.get_transit_system_config", _active_for("BART")
    )
    monkeypatch.setattr(
        ScheduleCache, "get", _stops_schedule_cache_return({"S1": "Embarcadero"})
    )

    def _boom(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise UnknownUser(1)

    monkeypatch.setattr("src.routers.saved_stations.create_saved_station", _boom)

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            save_station("BART", SavedStationCreate(stop_name="Embarcadero"), user_id=1)
        )
    assert exc_info.value.status_code == 401


def test_save_station_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "src.dependencies.get_transit_system_config", _active_for("BART")
    )
    monkeypatch.setattr(
        ScheduleCache, "get", _stops_schedule_cache_return({"S1": "Embarcadero"})
    )
    monkeypatch.setattr(
        "src.routers.saved_stations.create_saved_station",
        lambda *args, **kwargs: {
            "stop_name": "Embarcadero",
            "alert_enabled": True,
            "alert_lead_minutes": 5,
        },
    )

    result = asyncio.run(
        save_station("BART", SavedStationCreate(stop_name="Embarcadero"), user_id=1)
    )
    assert result.stop_name == "Embarcadero"
    assert result.alert_enabled is True


def test_get_saved_stations_404s_for_unknown_system(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("src.dependencies.get_transit_system_config", _active_for())

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(get_saved_stations("NotASystem", user_id=1))
    assert exc_info.value.status_code == 404


def test_get_saved_stations_returns_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "src.dependencies.get_transit_system_config", _active_for("BART")
    )
    monkeypatch.setattr(
        "src.routers.saved_stations.list_saved_stations_for_system",
        lambda user_id, transit_system_id: [
            {"stop_name": "Embarcadero", "alert_enabled": True, "alert_lead_minutes": 5}
        ],
    )

    result = asyncio.run(get_saved_stations("BART", user_id=1))
    assert len(result) == 1
    assert result[0].stop_name == "Embarcadero"


def test_get_all_saved_stations_returns_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "src.routers.saved_stations.list_all_saved_stations",
        lambda user_id: [
            {
                "stop_name": "Embarcadero",
                "alert_enabled": True,
                "alert_lead_minutes": 5,
                "transit_system": "BART",
            }
        ],
    )

    result = asyncio.run(get_all_saved_stations(user_id=1))
    assert result[0].transit_system == "BART"


def test_patch_saved_station_404s_when_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "src.dependencies.get_transit_system_config", _active_for("BART")
    )

    def _boom(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise SavedStationNotFound("Nowhere")

    monkeypatch.setattr("src.routers.saved_stations.update_saved_station", _boom)

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            patch_saved_station(
                "BART", "Nowhere", SavedStationUpdate(alert_enabled=False), user_id=1
            )
        )
    assert exc_info.value.status_code == 404


def test_patch_saved_station_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "src.dependencies.get_transit_system_config", _active_for("BART")
    )
    monkeypatch.setattr(
        "src.routers.saved_stations.update_saved_station",
        lambda *args, **kwargs: {
            "stop_name": "Embarcadero",
            "alert_enabled": False,
            "alert_lead_minutes": 10,
        },
    )

    result = asyncio.run(
        patch_saved_station(
            "BART",
            "Embarcadero",
            SavedStationUpdate(alert_enabled=False, alert_lead_minutes=10),
            user_id=1,
        )
    )
    assert result.alert_enabled is False
    assert result.alert_lead_minutes == 10


def test_remove_saved_station_404s_when_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "src.dependencies.get_transit_system_config", _active_for("BART")
    )

    def _boom(*args: Any, **kwargs: Any) -> None:
        raise SavedStationNotFound("Nowhere")

    monkeypatch.setattr("src.routers.saved_stations.delete_saved_station", _boom)

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(remove_saved_station("BART", "Nowhere", user_id=1))
    assert exc_info.value.status_code == 404


def test_remove_saved_station_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "src.dependencies.get_transit_system_config", _active_for("BART")
    )
    monkeypatch.setattr(
        "src.routers.saved_stations.delete_saved_station", lambda *args, **kwargs: None
    )

    assert asyncio.run(remove_saved_station("BART", "Embarcadero", user_id=1)) is None
