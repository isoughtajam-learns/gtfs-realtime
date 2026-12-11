import asyncio
from typing import Any

from fastapi import HTTPException
from starlette import status

from src.services.transit_system_detail import get_transit_system_config


async def get_transit_system_or_404(transit_system: str) -> dict[str, Any]:
    """Shared by every router keyed on {transit_system} in its path
    (src/routers/realtime.py, src/routers/saved_stations.py) - was a
    literal 3-line block repeated at 8 call sites across main.py before
    this existed. As a FastAPI dependency it resolves before the route
    body runs, preserving the short-circuit order
    src/routers/saved_stations.py's save_station() already relies on (its
    own comment explains why the config lookup can't run concurrently
    with ScheduleCache.get() there) - this makes that ordering explicit
    rather than incidental.

    Not used by transit_feed() (its own 404 branch also logs
    "GTFS URL not found", a detail this shared dependency doesn't need to
    carry for every other caller) - that one still calls
    get_transit_system_config directly."""
    config = await asyncio.to_thread(get_transit_system_config, transit_system)
    if not config:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Unknown transit system"
        )
    return config
