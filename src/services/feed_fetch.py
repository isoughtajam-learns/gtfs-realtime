import asyncio

import requests

from generated import gtfs_realtime_pb2


async def _fetch_feed(gtfs_url: str) -> gtfs_realtime_pb2.FeedMessage:
    """Fetches and parses one GTFS-Realtime poll. Raises
    requests.exceptions.RequestException on any network/HTTP failure
    (including a non-2xx status, via raise_for_status()) or
    google.protobuf.message.DecodeError on malformed protobuf bytes - both
    are source errors callers (src/routers/realtime.py's transit_feed(),
    the quota-group schedulers in quota_group_scheduler.py) must catch
    without ending their own loop for connected clients/other members.

    Shared across main.py's background schedulers and src/routers/
    realtime.py's on-demand routes - both need the exact same fetch, and
    putting it here (rather than in either call site) avoids a circular
    import between main.py and the router it includes."""
    response = await asyncio.to_thread(requests.get, gtfs_url, timeout=30)
    response.raise_for_status()
    feed = gtfs_realtime_pb2.FeedMessage()
    feed.ParseFromString(response.content)
    return feed
