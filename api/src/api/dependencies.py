from litestar.params import Parameter
from sqlalchemy.ext.asyncio import AsyncSession

from api.schemas import (
    ReleaseDescriptor,
    TargetConstraintsDescriptor,
    TargetDescriptor,
)
from api.services.resolver import ResolveService
from api.settings import Settings, get_settings as _get_settings
from core.version import parse_version


async def get_settings() -> Settings:
    return _get_settings()


async def get_resolve_service(db_session: AsyncSession) -> ResolveService:
    return ResolveService(db_session=db_session)


async def get_release_descriptor(
    version: str | None = Parameter(
        default=None,
        description="Release version to resolve.",
    ),
) -> ReleaseDescriptor:
    parsed_version = parse_version(version) if version is not None else None
    return ReleaseDescriptor(version=parsed_version)


async def get_target_descriptor(
    os: str = Parameter(
        description="Target operating system (e.g. windows, linux, macos).",
    ),
    arch: str = Parameter(
        description="Target CPU architecture (e.g. amd64, arm64).",
    ),
) -> TargetDescriptor:
    return TargetDescriptor(os=os, arch=arch)


async def get_target_constraints_descriptor(
    windows_version_major: int | None = Parameter(
        default=None,
        description=(
            "Windows major version, used when the target has Windows version "
            "constraints."
        ),
    ),
) -> TargetConstraintsDescriptor:
    return TargetConstraintsDescriptor(
        windows_version_major=windows_version_major,
    )
