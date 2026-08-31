from litestar import Controller, get

from api import schemas
from api.controllers.helpers import (
    CHANNEL_PARAMETER,
    resolve_artifacts_response,
)
from api.services.resolver import ResolveService
from api.settings import Settings


class RegistryController(Controller):
    path = ""
    tags = ["Registry"]

    @get(
        path="/artifacts",
        summary="Get artifacts for the registry default component",
        description=(
            "Returns a list of artifacts with download URLs and install metadata "
            "(path, digest, size, encoded size, executable flag) "
            "for this registry's default component on the requested platform. "
            "Clients can call this single endpoint without knowing the provider's "
            "component naming; whether the registry is this implementation, "
            "another implementation, or a static JSON document is up to the "
            "provider. "
            "Omit version to resolve the best matching release, pass an exact "
            "version to pin it, or pass an inclusive range using '..' "
            "('A..', '..A', or 'A..B') to resolve the newest release in bounds. "
            "Pass channel to resolve the version that channel currently points "
            "at for the default component instead; channel and version are "
            "mutually exclusive. "
            "Returns 404 if the component, channel, or platform has no match. "
            "Returns 422 if a declared dependency cannot be resolved "
            "or resolves to multiple targets."
        ),
    )
    async def get_artifacts(
        self,
        settings: Settings,
        resolve_service: ResolveService,
        release_descriptor: schemas.ReleaseDescriptor,
        target_descriptor: schemas.TargetDescriptor,
        target_constraints_descriptor: schemas.TargetConstraintsDescriptor,
        channel: str | None = CHANNEL_PARAMETER,
    ) -> list[schemas.Artifact]:
        return await resolve_artifacts_response(
            settings=settings,
            resolve_service=resolve_service,
            component_name=settings.default_component,
            release_descriptor=release_descriptor,
            target_descriptor=target_descriptor,
            target_constraints_descriptor=target_constraints_descriptor,
            channel=channel,
        )
