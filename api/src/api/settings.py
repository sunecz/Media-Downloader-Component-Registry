import os
from dataclasses import dataclass


@dataclass(slots=True, frozen=True)
class Settings:
    database_url: str
    dist_url_base: str
    default_component: str
    openapi_server_url: str


def _get_database_url() -> str:
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        raise ValueError("DATABASE_URL is not set")
    return database_url.replace("postgresql://", "postgresql+asyncpg://")


def _get_dist_url_base() -> str:
    dist_url_base = os.environ.get("DIST_URL_BASE")
    if not dist_url_base:
        raise ValueError("DIST_URL_BASE is not set")
    return dist_url_base


def _get_default_component() -> str:
    default_component = os.environ.get("DEFAULT_COMPONENT")
    if not default_component:
        raise ValueError("DEFAULT_COMPONENT is not set")
    return default_component


def _get_openapi_server_url() -> str:
    openapi_server_url = os.environ.get("OPENAPI_SERVER_URL")
    if not openapi_server_url:
        raise ValueError("OPENAPI_SERVER_URL is not set")
    return openapi_server_url


def get_settings() -> Settings:
    return Settings(
        database_url=_get_database_url(),
        dist_url_base=_get_dist_url_base(),
        default_component=_get_default_component(),
        openapi_server_url=_get_openapi_server_url(),
    )
