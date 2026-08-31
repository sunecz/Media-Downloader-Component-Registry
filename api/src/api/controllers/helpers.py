from litestar.exceptions import HTTPException
from litestar.params import Parameter

from api import schemas
from api.exceptions import ValidationException
from api.factories import create_env
from api.services.resolver import ResolveService
from api.settings import Settings

CHANNEL_PARAMETER = Parameter(
    default=None,
    description=(
        "Release channel to resolve (e.g. stable, beta, dev), in place "
        "of an explicit version. Mutually exclusive with version."
    ),
)


async def resolve_artifacts_response(
    *,
    settings: Settings,
    resolve_service: ResolveService,
    component_name: str,
    release_descriptor: schemas.ReleaseDescriptor,
    target_descriptor: schemas.TargetDescriptor,
    target_constraints_descriptor: schemas.TargetConstraintsDescriptor,
    channel: str | None,
) -> list[schemas.Artifact]:
    if channel is not None and (
        release_descriptor.min_version is not None
        or release_descriptor.max_version is not None
    ):
        raise ValidationException(
            "version and channel are mutually exclusive"
        )

    artifacts = await resolve_service.resolve_component_artifacts(
        component_name=component_name,
        min_version=release_descriptor.min_version,
        max_version=release_descriptor.max_version,
        channel=channel,
        env=create_env(target_descriptor, target_constraints_descriptor),
        dist_url_base=settings.dist_url_base,
    )

    if not artifacts:
        raise HTTPException(
            status_code=404,
            detail="Matching target was not found",
        )

    return artifacts
