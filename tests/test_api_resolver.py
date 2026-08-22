"""Tests for API mapping of resolver artifact rows."""

from types import SimpleNamespace
from typing import cast

import pytest

from api.exceptions import UnresolvableDependencyException
from api.services.resolver import _to_artifacts  # pyright: ignore[reportPrivateUsage] # noqa: F401
from core.models import Artifact

_DIST = "https://cdn.example.test"


def _artifact(**overrides: object) -> Artifact:
    values: dict[str, object] = {
        "storage_path": "app/1.0.0/linux-amd64/base/app.bin.gz",
        "install_path": "bin/app",
        "hash_alg": "sha256",
        "hash_hex": "ab" * 32,
        "encoding": "gzip",
        "size_bytes": 10,
        "encoded_size_bytes": 4,
        "is_executable": True,
    }
    values.update(overrides)
    return cast(Artifact, SimpleNamespace(**values))


def test_to_artifacts_maps_populated_row() -> None:
    artifact = _artifact()
    mapped = _to_artifacts([("app", "1.0.0", artifact)], _DIST)

    assert len(mapped) == 1
    assert mapped[0].url == f"{_DIST}/{artifact.storage_path}"
    assert mapped[0].install_path == "bin/app"
    assert mapped[0].digest == f"sha256:{"ab" * 32}"
    assert mapped[0].encoding == "gzip"
    assert mapped[0].size == 10
    assert mapped[0].encoded_size == 4
    assert mapped[0].executable is True


def test_to_artifacts_raises_on_null_row() -> None:
    with pytest.raises(UnresolvableDependencyException) as exc:
        _to_artifacts([("plugin", None, None)], _DIST)

    assert exc.value.status_code == 422
    assert exc.value.message == "Could not resolve dependency: plugin"


def test_to_artifacts_raises_with_sorted_unique_names() -> None:
    artifact = _artifact()
    rows = [
        ("app", "1.0.0", artifact),
        ("plugin", None, None),
        ("ffmpeg", None, None),
        ("plugin", None, None),
    ]

    with pytest.raises(UnresolvableDependencyException) as exc:
        _to_artifacts(rows, _DIST)

    assert exc.value.status_code == 422
    assert exc.value.message == "Could not resolve dependencies: ffmpeg, plugin"


def test_to_artifacts_maps_multiple_artifacts_for_one_version() -> None:
    first = _artifact(storage_path="plugin/1.0.0/linux-amd64/plugin.bin.gz")
    second = _artifact(
        storage_path="plugin/1.0.0/linux-amd64/plugin.dat.gz",
        install_path="share/plugin.dat",
        is_executable=False,
    )

    mapped = _to_artifacts(
        [
            ("plugin", "1.0.0", first),
            ("plugin", "1.0.0", second),
        ],
        _DIST,
    )

    assert len(mapped) == 2
    assert mapped[0].url.endswith("plugin.bin.gz")
    assert mapped[1].url.endswith("plugin.dat.gz")
    assert mapped[1].install_path == "share/plugin.dat"
    assert mapped[1].executable is False


def test_to_artifacts_raises_on_conflicting_versions() -> None:
    first = _artifact(storage_path="plugin/1.0.0/linux-amd64/plugin.bin.gz")
    second = _artifact(storage_path="plugin/2.0.0/linux-amd64/plugin.bin.gz")

    with pytest.raises(UnresolvableDependencyException) as exc:
        _to_artifacts(
            [
                ("app", "1.0.0", _artifact()),
                ("plugin", "1.0.0", first),
                ("plugin", "2.0.0", second),
            ],
            _DIST,
        )

    assert exc.value.status_code == 422
    assert exc.value.message == "Could not uniquely resolve dependency: plugin"


def test_to_artifacts_raises_with_sorted_unique_conflict_names() -> None:
    rows = [
        ("plugin", "1.0.0", _artifact()),
        ("ffmpeg", "6.0.0", _artifact()),
        ("plugin", "2.0.0", _artifact()),
        ("ffmpeg", "6.1.0", _artifact()),
        ("ffmpeg", "6.0.0", _artifact()),
    ]

    with pytest.raises(UnresolvableDependencyException) as exc:
        _to_artifacts(rows, _DIST)

    assert exc.value.status_code == 422
    assert exc.value.message == "Could not uniquely resolve dependencies: ffmpeg, plugin"
