"""Tests for settings and the component-agnostic artifacts endpoint."""

import asyncio
from collections.abc import Coroutine
from typing import Any, cast

import pytest
from litestar.exceptions import HTTPException

from api import schemas
from api.controllers.helpers import resolve_artifacts_response
from api.controllers.registry import RegistryController
from api.exceptions import ValidationException
from api.settings import Settings, get_settings
from core.version import VersionInfo

_GetArtifacts = cast(
    Any,
    RegistryController.get_artifacts.fn,
)


def _settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "database_url": "postgresql+asyncpg://example",
        "dist_url_base": "https://cdn.example.test",
        "default_component": "application",
        "openapi_server_url": "/",
    }
    values.update(overrides)
    return Settings(**cast(dict[str, str], values))


def _version(original: str = "1.0.0") -> VersionInfo:
    return VersionInfo(
        major=1,
        minor=0,
        patch=0,
        extra=[],
        prerelease=None,
        build=None,
        original=original,
        parsed_as="semver",
    )


def _artifact() -> schemas.Artifact:
    return schemas.Artifact(
        component="application",
        version="1.0.0",
        url="https://cdn.example.test/app.bin",
        install_path="bin/app",
        digest="sha256:" + ("ab" * 32),
        encoding="gzip",
        size=10,
        encoded_size=4,
        executable=True,
    )


def _run(coro: Coroutine[Any, Any, list[schemas.Artifact]]) -> list[schemas.Artifact]:
    return asyncio.run(coro)


def test_get_settings_requires_default_component(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://example")
    monkeypatch.setenv("DIST_URL_BASE", "https://cdn.example.test")
    monkeypatch.delenv("DEFAULT_COMPONENT", raising=False)
    monkeypatch.setenv("OPENAPI_SERVER_URL", "/")

    with pytest.raises(ValueError, match="DEFAULT_COMPONENT is not set"):
        get_settings()


def test_get_settings_reads_default_component(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://example")
    monkeypatch.setenv("DIST_URL_BASE", "https://cdn.example.test")
    monkeypatch.setenv("DEFAULT_COMPONENT", "application")
    monkeypatch.setenv("OPENAPI_SERVER_URL", "/")

    settings = get_settings()

    assert settings.default_component == "application"
    assert settings.database_url == "postgresql+asyncpg://example"
    assert settings.dist_url_base == "https://cdn.example.test"


def test_registry_artifacts_uses_default_component(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    async def fake_resolve(**kwargs: Any) -> list[schemas.Artifact]:
        calls.append(kwargs)
        return [_artifact()]

    monkeypatch.setattr(
        "api.controllers.registry.resolve_artifacts_response",
        fake_resolve,
    )

    artifacts = _run(
        cast(
            Coroutine[Any, Any, list[schemas.Artifact]],
            _GetArtifacts(
                cast(RegistryController, None),
                settings=_settings(default_component="application"),
                resolve_service=cast(Any, None),
                release_descriptor=schemas.ReleaseDescriptor(),
                target_descriptor=schemas.TargetDescriptor(
                    os="linux", arch="amd64"),
                target_constraints_descriptor=schemas.TargetConstraintsDescriptor(
                    windows_version_major=None,
                ),
                channel=None,
            ),
        )
    )

    assert len(artifacts) == 1
    assert artifacts[0].component == "application"
    assert len(calls) == 1
    assert calls[0]["component_name"] == "application"
    assert calls[0]["channel"] is None


def test_registry_artifacts_forwards_channel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    async def fake_resolve(**kwargs: Any) -> list[schemas.Artifact]:
        calls.append(kwargs)
        return [_artifact()]

    monkeypatch.setattr(
        "api.controllers.registry.resolve_artifacts_response",
        fake_resolve,
    )

    _run(
        cast(
            Coroutine[Any, Any, list[schemas.Artifact]],
            _GetArtifacts(
                cast(RegistryController, None),
                settings=_settings(),
                resolve_service=cast(Any, None),
                release_descriptor=schemas.ReleaseDescriptor(),
                target_descriptor=schemas.TargetDescriptor(
                    os="linux", arch="amd64"),
                target_constraints_descriptor=schemas.TargetConstraintsDescriptor(
                    windows_version_major=None,
                ),
                channel="stable",
            ),
        )
    )

    assert calls[0]["component_name"] == "application"
    assert calls[0]["channel"] == "stable"


def test_resolve_artifacts_response_rejects_channel_with_version() -> None:
    called = False

    async def boom(**_kwargs: Any) -> list[schemas.Artifact]:
        nonlocal called
        called = True
        return []

    class _Service:
        resolve_component_artifacts = staticmethod(boom)

    with pytest.raises(ValidationException) as exc:
        _run(
            resolve_artifacts_response(
                settings=_settings(),
                resolve_service=cast(Any, _Service()),
                component_name="application",
                release_descriptor=schemas.ReleaseDescriptor(
                    min_version=_version(),
                    max_version=_version(),
                ),
                target_descriptor=schemas.TargetDescriptor(
                    os="linux", arch="amd64"),
                target_constraints_descriptor=schemas.TargetConstraintsDescriptor(
                    windows_version_major=None,
                ),
                channel="stable",
            )
        )

    assert exc.value.status_code == 400
    assert "mutually exclusive" in exc.value.message
    assert called is False


def test_resolve_artifacts_response_404_when_empty() -> None:
    async def empty(**_kwargs: Any) -> list[schemas.Artifact]:
        return []

    class _Service:
        resolve_component_artifacts = staticmethod(empty)

    with pytest.raises(HTTPException) as exc:
        _run(
            resolve_artifacts_response(
                settings=_settings(),
                resolve_service=cast(Any, _Service()),
                component_name="application",
                release_descriptor=schemas.ReleaseDescriptor(),
                target_descriptor=schemas.TargetDescriptor(
                    os="linux", arch="amd64"),
                target_constraints_descriptor=schemas.TargetConstraintsDescriptor(
                    windows_version_major=None,
                ),
                channel=None,
            )
        )

    assert exc.value.status_code == 404
    assert exc.value.detail == "Matching target was not found"
