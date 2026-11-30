import os
from enum import StrEnum
from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT_DIR = Path(__file__).resolve().parent.parent


class AppEnv(StrEnum):
    DEV = "dev"
    DEV_DOCKER = "dev_docker"
    PROD = "prod"


def _resolve_env_file() -> Path:
    env_name = os.getenv("ENV", AppEnv.DEV)
    env_file = ROOT_DIR / f".env.{env_name}"
    if not env_file.exists():
        raise FileNotFoundError(
            f"Environment file not found: {env_file}. "
            f"Set ENV to one of {[e.value for e in AppEnv]}."
        )
    print(f"env_file: {env_file}")
    return env_file


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(_resolve_env_file()),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    env: AppEnv = Field(alias="ENV")
    app_name: str = "GTFS Realtime"
    admin_email: str
    database_url: str = Field(alias="DATABASE_URL")
    secret_key: str = Field(alias="SECRET_KEY")
    debug: bool = False
    celery_broker_url: str = Field(
        default="redis://localhost:6379/0",
        alias="CELERY_BROKER_URL",
    )
    # Defaults on (prod's .env.prod doesn't need to set this) - dev/local
    # environments that don't want PostHog running set POSTHOG_ENABLED=false
    # explicitly, rather than just leaving the token/host blank, which would
    # otherwise look like a misconfiguration (see lifespan()/telemetry.py -
    # both raise in debug mode if enabled but unconfigured).
    posthog_enabled: bool = Field(default=True, alias="POSTHOG_ENABLED")
    posthog_project_token: str | None = Field(
        default=None,
        alias="POSTHOG_PROJECT_TOKEN",
    )
    posthog_host: str | None = Field(default=None, alias="POSTHOG_HOST")
    # 511.org Open Data API key, shared across every Bay Area system in the
    # "511.org" quota_group (see src/services/shared_feed_quota.py). NOT in
    # any committed .env.* file, same reasoning as POSTHOG_PROJECT_TOKEN
    # above - an earlier version of this key was hardcoded directly in
    # migration files and flagged by GitGuardian once this repo went public,
    # so it's since been rotated. Set as a real environment variable in every
    # environment: locally via your own shell (or an uncommitted .env), in
    # prod via Secrets Manager (see deployment/main.tf's api_key_511org data
    # source). A migration or script that needs a 511.org URL should read
    # this via get_settings().api_key_511_org, never write the literal value
    # into a file.
    api_key_511_org: str | None = Field(default=None, alias="API_KEY_511_ORG")
    # Password for the throwaway, session-scoped Docker Postgres container
    # the test suite spins up (see src/tests/common.py's db_engine fixture) -
    # not a real secret (the container only ever listens on localhost for
    # the duration of one pytest run), but kept out of the Python source and
    # read from .env.* like every other credential here, rather than
    # hardcoded in common.py.
    test_db_password: str = Field(default="postgres", alias="TEST_DB_PASSWORD")
    # Comma-separated extra CORS origins on top of the hardcoded local-dev
    # ones in main.py (e.g. "capacitor://localhost" for the native mobile
    # app's bundled WKWebView content). Empirically, WKWebView sends this as
    # the Origin header on cross-origin fetches regardless of
    # capacitor.config.ts's server.iosScheme setting - iosScheme changes
    # what scheme the page itself loads from (relevant to cookie secure-
    # context checks), but not the Origin header its own outgoing requests
    # carry. Kept env-driven so prod and dev don't have to share one literal
    # list in source.
    cors_extra_origins: str = Field(default="", alias="CORS_EXTRA_ORIGINS")


@lru_cache
def get_settings() -> Settings:
    return Settings(ENV="dev")
