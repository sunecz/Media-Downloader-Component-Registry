from litestar import Controller, get
from litestar.exceptions import HTTPException
from litestar.params import Parameter

from api import schemas
from api.exceptions import ValidationException
from api.factories import create_env
from api.services.resolver import ResolveService
from api.settings import Settings


class ComponentController(Controller):
    path = ""
    tags = ["Components"]

    @get(
        path="/components",
        summary="List all components",
        description=(
            "Returns a list of all components registered in the registry."
        ),
    )
    async def get_components(
        self,
        resolve_service: ResolveService,
    ) -> list[schemas.Component]:
        return await resolve_service.resolve_components()

    @get(
        path="/components/{component_name:str}/targets",
        summary="List supported platforms for a component",
        description=(
            "Returns a list of targets with OS, architecture, release version, "
            "and platform constraints published for each target of the component. "
            "Returns 404 if the component does not exist."
        ),
    )
    async def get_component_targets(
        self,
        resolve_service: ResolveService,
        component_name: str,
    ) -> list[schemas.Target]:
        targets = await resolve_service.resolve_component_targets(
            component_name=component_name,
        )

        if not targets:
            raise HTTPException(
                status_code=404,
                detail="Matching component was not found",
            )

        return targets

    @get(
        path="/components/{component_name:str}/artifacts",
        summary="Get artifacts for a component",
        description=(
            "Returns a list of artifacts with download URLs and install metadata "
            "(path, digest, size, encoded size, executable flag) "
            "for the given component on the requested platform. "
            "Omit version to resolve the best matching release, pass an exact "
            "version to pin it, or pass an inclusive range using '..' "
            "('A..', '..A', or 'A..B') to resolve the newest release in bounds. "
            "Pass channel to resolve the version that channel currently points "
            "at for this component instead; channel and version are mutually "
            "exclusive. "
            "Returns 404 if the component, channel, or platform has no match. "
            "Returns 422 if a declared dependency cannot be resolved "
            "or resolves to multiple targets."
        ),
    )
    async def get_component_artifacts(
        self,
        settings: Settings,
        resolve_service: ResolveService,
        component_name: str,
        release_descriptor: schemas.ReleaseDescriptor,
        target_descriptor: schemas.TargetDescriptor,
        target_constraints_descriptor: schemas.TargetConstraintsDescriptor,
        channel: str | None = Parameter(
            default=None,
            description=(
                "Release channel to resolve (e.g. stable, beta, dev), in place "
                "of an explicit version. Mutually exclusive with version."
            ),
        ),
    ) -> list[schemas.Artifact]:
        if channel is not None and (
            release_descriptor.min_version is not None
            or release_descriptor.max_version is not None
        ):
            raise ValidationException(
                "version and channel are mutually exclusive"
            )

        dist_url_base = settings.dist_url_base
        env = create_env(target_descriptor, target_constraints_descriptor)

        artifacts = await resolve_service.resolve_component_artifacts(
            component_name=component_name,
            min_version=release_descriptor.min_version,
            max_version=release_descriptor.max_version,
            channel=channel,
            env=env,
            dist_url_base=dist_url_base,
        )

        if not artifacts:
            raise HTTPException(
                status_code=404,
                detail="Matching target was not found",
            )

        return artifacts
