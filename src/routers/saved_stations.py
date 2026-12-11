import asyncio

from fastapi import APIRouter, Depends, HTTPException
from starlette import status

from src.dependencies import get_transit_system_or_404
from src.models import SavedStationCreate, SavedStationOut, SavedStationUpdate
from src.services.auth import get_current_user_id
from src.services.saved_stations import (
    SavedStationAlreadyExists,
    SavedStationNotFound,
    UnknownStopName,
    UnknownUser,
    create_saved_station,
    delete_saved_station,
    list_all_saved_stations,
    list_saved_stations_for_system,
    update_saved_station,
)
from src.services.schedule_cache import ScheduleCache

router = APIRouter(prefix="/saved_stations")


@router.get("")
async def get_all_saved_stations(
    user_id: int = Depends(get_current_user_id),
) -> list[SavedStationOut]:
    rows = await asyncio.to_thread(list_all_saved_stations, user_id)
    return [SavedStationOut(**row) for row in rows]


@router.get("/{transit_system}")
async def get_saved_stations(
    transit_system: str,
    user_id: int = Depends(get_current_user_id),
) -> list[SavedStationOut]:
    config = await get_transit_system_or_404(transit_system)
    rows = await asyncio.to_thread(
        list_saved_stations_for_system, user_id, config["id"]
    )
    return [SavedStationOut(**row) for row in rows]


@router.post("/{transit_system}", status_code=status.HTTP_201_CREATED)
async def save_station(
    transit_system: str,
    body: SavedStationCreate,
    user_id: int = Depends(get_current_user_id),
) -> SavedStationOut:
    # NOT run concurrently with the config lookup below via asyncio.gather,
    # despite the two being independent once config is known good - tried
    # that, and it breaks this function's existing short-circuit: an
    # unknown transit_system would still call ScheduleCache.get() (and
    # thus _load(), a real DB query) before the 404 below ever has a
    # chance to skip it. Confirmed live in CI: a bogus-system test that
    # only mocks get_transit_system_config started failing with a real
    # connection error from the now-unconditional ScheduleCache.get() call.
    config = await get_transit_system_or_404(transit_system)
    (
        _trips,
        stops,
        _headsigns_by_route_dir,
        _colors_by_trip,
        _colors_by_route,
        _colors_by_stop,
        _short_names_by_trip,
        _short_names_by_route,
        _long_names_by_trip,
        _long_names_by_route,
        _route_id_by_trip,
        _intra_transfers_by_stop,
        _calendar_rows,
        _calendar_date_rows,
        _operating_windows_by_service_id,
    ) = await ScheduleCache.get(transit_system)
    known_stop_names = set(stops.values())

    try:
        row = await asyncio.to_thread(
            create_saved_station,
            user_id,
            config["id"],
            body.stop_name,
            known_stop_names,
            body.alert_enabled,
            body.alert_lead_minutes,
        )
    except UnknownStopName:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Unknown stop_name"
        )
    except SavedStationAlreadyExists:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="Station already saved"
        )
    except UnknownUser:
        # Same session-is-dead signal get_current_session itself raises
        # (src/services/auth.py) - a stateless JWT can still decode for a
        # user row that's since been deleted, and this is the first write
        # path that would ever notice.
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated"
        )
    return SavedStationOut(**row)


@router.patch("/{transit_system}")
async def patch_saved_station(
    transit_system: str,
    stop_name: str,
    body: SavedStationUpdate,
    user_id: int = Depends(get_current_user_id),
) -> SavedStationOut:
    """stop_name is a query param, not a path segment - a real stop_name
    can contain '/' (confirmed live: BART's own "12th Street / Oakland
    City Center"), which a plain {stop_name} path converter can't match
    regardless of percent-encoding."""
    config = await get_transit_system_or_404(transit_system)
    try:
        row = await asyncio.to_thread(
            update_saved_station,
            user_id,
            config["id"],
            stop_name,
            body.alert_enabled,
            body.alert_lead_minutes,
        )
    except SavedStationNotFound:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Saved station not found"
        )
    return SavedStationOut(**row)


@router.delete(
    "/{transit_system}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def remove_saved_station(
    transit_system: str,
    stop_name: str,
    user_id: int = Depends(get_current_user_id),
) -> None:
    """stop_name is a query param - see patch_saved_station above."""
    config = await get_transit_system_or_404(transit_system)
    try:
        await asyncio.to_thread(delete_saved_station, user_id, config["id"], stop_name)
    except SavedStationNotFound:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Saved station not found"
        )
