from litestar.params import Parameter
from sqlalchemy.ext.asyncio import AsyncSession

from api.exceptions import ValidationException
from api.schemas import (
    ReleaseDescriptor,
    TargetConstraintsDescriptor,
    TargetDescriptor,
)
from api.services.resolver import ResolveService
from api.settings import Settings, get_settings as _get_settings
from core.version import parse_version_range, version_sort_key


async def get_settings() -> Settings:
    return _get_settings()


async def get_resolve_service(db_session: AsyncSession) -> ResolveService:
    return ResolveService(db_session=db_session)


async def get_release_descriptor(
    version: str | None = Parameter(
        default=None,
        description=(
            "Release version to resolve. An exact version pins that release "
            "(e.g. '1.2.3'). A range using '..' selects the newest release "
            "in bounds: 'A..' (>= A), '..A' (<= A), 'A..B' (>= A and <= B). "
            "Omit to resolve the best matching release."
        ),
    ),
) -> ReleaseDescriptor:
    if version is None:
        return ReleaseDescriptor()

    try:
        version_range = parse_version_range(version)
    except ValueError as exc:
        raise ValidationException(str(exc)) from exc

    if (
        version_range.min is not None
        and version_range.max is not None
        and version_sort_key(version_range.min) > version_sort_key(version_range.max)
    ):
        raise ValidationException(
            f"version range {version!r}: min is greater than max"
        )

    return ReleaseDescriptor(
        min_version=version_range.min,
        max_version=version_range.max,
    )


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
