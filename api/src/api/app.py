from typing import Any

from litestar import Litestar, Request, Response
from litestar.di import Provide
from litestar.openapi.config import OpenAPIConfig, Server
from litestar.openapi.plugins import SwaggerRenderPlugin
from litestar.plugins.sqlalchemy import (
    AsyncSessionConfig,
    EngineConfig,
    SQLAlchemyAsyncConfig,
    SQLAlchemyInitPlugin,
)

from api.controllers.component import ComponentController
from api.controllers.registry import RegistryController
from api.dependencies import (
    get_release_descriptor,
    get_resolve_service,
    get_settings,
    get_target_constraints_descriptor,
    get_target_descriptor,
)
from api.exceptions import ApiException
from api.logging_config import LOGGING_CONFIG
from api.settings import get_settings as _get_settings


def handle_api_exception(
    _: Request[Any, Any, Any],
    exception: ApiException,
) -> Response[dict[str, Any]]:
    return Response(
        status_code=exception.status_code,
        content={"error": exception.message},
    )


settings = _get_settings()
app = Litestar(
    route_handlers=[ComponentController, RegistryController],
    logging_config=LOGGING_CONFIG,
    openapi_config=OpenAPIConfig(
        title="MDCR API",
        description="Media Downloader Component Registry API for resolving component releases and artifacts for a target platform.",
        version="0.0.1",
        path="/docs",
        render_plugins=[SwaggerRenderPlugin(path="/docs")],
        servers=[*(
            [Server(url=settings.openapi_server_url)]
            if settings.openapi_server_url else []
        )],
    ),
    plugins=[
        SQLAlchemyInitPlugin(
            config=SQLAlchemyAsyncConfig(
                connection_string=settings.database_url,
                engine_config=EngineConfig(
                    execution_options={
                        "postgresql_readonly": True,
                    },
                ),
                session_config=AsyncSessionConfig(
                    autoflush=False,
                    expire_on_commit=False,
                ),
            ),
        ),
    ],
    dependencies={
        "settings": Provide(get_settings),
        "resolve_service": Provide(get_resolve_service),
        "release_descriptor": Provide(get_release_descriptor),
        "target_descriptor": Provide(get_target_descriptor),
        "target_constraints_descriptor": Provide(get_target_constraints_descriptor),
    },
    exception_handlers={
        ApiException: handle_api_exception,
    },
)
