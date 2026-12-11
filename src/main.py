import asyncio
import atexit
from contextlib import asynccontextmanager
import logging
from typing import Any, AsyncIterator, Awaitable, Callable

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse
from posthog import Posthog
from starlette import status

from src.routers import auth, realtime, saved_stations
from src.services.auth import SESSION_COOKIE_NAME
from src.services.feed_fetch import _fetch_feed
from src.services.quota_group_scheduler import (
    QuotaGroupScheduler,
    RegionalFeedScheduler,
)
from src.services.regional_feed import (
    REGIONAL_SERVICE_ALERTS_URL,
    REGIONAL_TRIP_UPDATES_URL,
)
from src.services.shared_feed_quota import QUOTA_GROUP_LIMITS
from src.services.transit_system_detail import (
    get_active_quota_groups,
    get_quota_group_members,
    get_regional_feed_members,
)
from src.settings import get_settings
from src.telemetry import configure_posthog_logging

configure_posthog_logging()
logger = logging.getLogger(__name__)


async def _start_quota_group_schedulers(app: FastAPI) -> list[asyncio.Task[None]]:
    """One background task per active quota_group (currently just
    "511.org") for each of its two possible member types: a
    QuotaGroupScheduler for any member still on its own direct
    realtime_url/alerts_url fetch, and/or a RegionalFeedScheduler for any
    member cut over to the combined agency=RG feed (see
    TransitSystem.realtime_feed_agency_code) - both draw from the same
    SharedFeedQuota budget, so running both at once for a quota_group
    that's mid-migration is safe, just not the steady state. Scheduler
    instances are kept on app.state so get_transit_system_detail() can
    read next_realtime_update_at off them; task handles are returned so
    lifespan() can cancel them cleanly on shutdown."""
    app.state.quota_group_schedulers = []
    tasks: list[asyncio.Task[None]] = []
    groups = await asyncio.to_thread(get_active_quota_groups)
    for group in groups:
        # Unconfigured groups (not in QUOTA_GROUP_LIMITS) have no real
        # budget to schedule against - SharedFeedQuota.try_consume already
        # treats them as unbounded, so there's nothing for a scheduler to
        # usefully pace here.
        budget = QUOTA_GROUP_LIMITS.get(group)
        if budget is None:
            logger.warning(
                f"quota_group {group!r} has no configured budget in "
                "QUOTA_GROUP_LIMITS - not starting a scheduler for it."
            )
            continue

        members = await asyncio.to_thread(get_quota_group_members, group)
        if members:
            scheduler = QuotaGroupScheduler(group, members, _fetch_feed, budget)
            app.state.quota_group_schedulers.append(scheduler)
            tasks.append(asyncio.create_task(scheduler.run()))

        # The regional feed is currently 511.org-specific - the only
        # source this app has a region-wide combined-fetch for (see
        # src/services/regional_feed.py).
        if group == "511.org":
            regional_members = await asyncio.to_thread(get_regional_feed_members, group)
            if regional_members:
                api_key = get_settings().api_key_511_org
                if not api_key:
                    logger.warning(
                        "API_KEY_511_ORG is not set - not starting the regional "
                        f"feed scheduler for {len(regional_members)} system(s) "
                        "cut over to it."
                    )
                else:
                    regional_scheduler = RegionalFeedScheduler(
                        group,
                        regional_members,
                        f"{REGIONAL_TRIP_UPDATES_URL}?api_key={api_key}&agency=RG",
                        f"{REGIONAL_SERVICE_ALERTS_URL}?api_key={api_key}&agency=RG",
                        _fetch_feed,
                        budget,
                    )
                    app.state.quota_group_schedulers.append(regional_scheduler)
                    tasks.append(asyncio.create_task(regional_scheduler.run()))
    return tasks


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Initialize and gracefully stop the shared PostHog client, and start
    (then cancel, on shutdown) one QuotaGroupScheduler task per active
    quota_group - see _start_quota_group_schedulers above. The latter runs
    regardless of PostHog settings, unlike the early-return path below for
    a disabled PostHog client."""
    settings = get_settings()
    posthog_client: Posthog | None = None

    if not settings.posthog_enabled:
        scheduler_tasks = await _start_quota_group_schedulers(app)
        yield
        for task in scheduler_tasks:
            task.cancel()
        return

    if not settings.posthog_project_token:
        if not settings.debug:
            raise RuntimeError(
                "POSTHOG_PROJECT_TOKEN variable required by PostHog is missing or "
                "un-configured, this causes events to be silently missed. This error "
                "stops appearing once POSTHOG_PROJECT_TOKEN is configured"
            )
    elif not settings.posthog_host:
        if not settings.debug:
            raise RuntimeError(
                "POSTHOG_HOST variable required by PostHog is missing or un-configured, "
                "this causes events to be silently missed. This error stops appearing "
                "once POSTHOG_HOST is configured"
            )
    else:
        posthog_client = Posthog(
            settings.posthog_project_token,
            host=settings.posthog_host,
            enable_exception_autocapture=True,
        )
        app.state.posthog_client = posthog_client
        atexit.register(posthog_client.shutdown)

    scheduler_tasks = await _start_quota_group_schedulers(app)

    yield

    for task in scheduler_tasks:
        task.cancel()

    if posthog_client:
        posthog_client.flush()
        posthog_client.shutdown()
        atexit.unregister(posthog_client.shutdown)


app = FastAPI(lifespan=lifespan)


@app.exception_handler(Exception)
async def capture_unhandled_exception(
    request: Request, exc: Exception
) -> PlainTextResponse:
    """Send unhandled server exceptions to PostHog before returning a 500 response."""
    posthog_client = getattr(request.app.state, "posthog_client", None)
    if posthog_client:
        posthog_client.capture_exception(exc)

    return PlainTextResponse("Internal Server Error", status_code=500)


# Define the origins that are allowed to make requests to your backend
origins = [
    "http://localhost:3000",  # Default Create React App port
    "http://localhost:5173",  # Default Vite port
    *[
        origin.strip()
        for origin in get_settings().cors_extra_origins.split(",")
        if origin.strip()
    ],
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,  # Allows specific origins
    allow_credentials=True,  # Allows cookies and credentials
    allow_methods=["*"],  # Allows all HTTP methods (GET, POST, etc.)
    allow_headers=["*"],  # Allows all headers
)

# CSRF guard: SameSite=None (needed for the native mobile app's cross-origin
# cookie auth - see src/routers/auth.py's _set_session_cookie) drops the CSRF
# protection that SameSite=Lax used to provide for free. Replace it with the
# standard "require a custom header" trick: a plain cross-site <form>
# submission can't set an arbitrary header, so its absence on a
# cookie-carrying mutation is what a forged request looks like. Only fires
# when the session cookie is actually present, so login/signup (no cookie
# yet) are naturally unaffected, matching SameSite=Lax's original scope.
CSRF_HEADER = "X-Requested-With"
CSRF_HEADER_VALUE = "XMLHttpRequest"


@app.middleware("http")
async def csrf_guard(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    if (
        request.method in {"POST", "PUT", "PATCH", "DELETE"}
        and request.cookies.get(SESSION_COOKIE_NAME)
        and request.headers.get(CSRF_HEADER) != CSRF_HEADER_VALUE
    ):
        return JSONResponse(
            status_code=status.HTTP_403_FORBIDDEN,
            content={"detail": "Missing CSRF header"},
        )
    return await call_next(request)


app.include_router(realtime.router)
app.include_router(auth.router)
app.include_router(saved_stations.router)


@app.get("/info")
async def info() -> dict[str, Any]:
    settings = get_settings()
    return {
        "app_name": settings.app_name,
        "admin_email": settings.admin_email,
        "env": settings.env,
        "debug_mode": settings.debug,
    }
