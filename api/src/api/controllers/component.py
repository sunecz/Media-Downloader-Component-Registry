from litestar import Controller, get
from litestar.exceptions import HTTPException

from api import schemas
from api.controllers.helpers import (
    CHANNEL_PARAMETER,
    resolve_artifacts_response,
)
from api.services.resolver import ResolveService
from api.settings import Settings


class ComponentController(Controller):
    path = "/components"
    tags = ["Components"]

    @get(
        path="",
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
        path="/{component_name:str}/targets",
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
        path="/{component_name:str}/artifacts",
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
        channel: str | None = CHANNEL_PARAMETER,
    ) -> list[schemas.Artifact]:
        return await resolve_artifacts_response(
            settings=settings,
            resolve_service=resolve_service,
            component_name=component_name,
            release_descriptor=release_descriptor,
            target_descriptor=target_descriptor,
            target_constraints_descriptor=target_constraints_descriptor,
            channel=channel,
        )
