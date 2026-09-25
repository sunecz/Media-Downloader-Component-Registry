"""Tests for API mapping of resolver artifact rows."""

from types import SimpleNamespace
from typing import cast

import pytest

from api.exceptions import UnresolvableDependencyException
from api.services.resolver import _to_artifacts  # pyright: ignore[reportPrivateUsage] # noqa: F401
from core.models import Artifact
from core.resolver import ArtifactRow

_DIST = "https://cdn.example.test"

type _Version = tuple[int, int, int] | tuple[int, int, int, list[str]]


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


def _row(
    component: str,
    version: _Version | None,
    target_id: int | None,
    parent: int | None,
    *,
    artifact: Artifact | None = None,
    edge_only: bool = False,
    min_version: _Version | None = None,
    min_stable: bool | None = None,
) -> ArtifactRow:
    """
    One resolver row. `version=None` is an unresolved edge; `parent=None`
    is the root. An artifact is made up from the version unless given, or
    unless `edge_only` marks a further edge into an already-listed target -
    the query attaches a target's artifacts to one edge only.
    """
    if version is None:
        release: tuple[int | None, int | None, int | None, list[int] | None, list[str] | None] = (
            None, None, None, None, None,
        )
        text = None
    else:
        prerelease = version[3] if len(version) == 4 else None
        release = (version[0], version[1], version[2], [], prerelease)
        text = ".".join(str(part) for part in version[:3])
        if prerelease:
            text += "-" + ".".join(prerelease)
        if artifact is None and not edge_only:
            artifact = _artifact(storage_path=f"{component}/{text}/file")

    if min_version is None:
        bound = (None, None, None, None, None, None)
    else:
        min_prerelease = min_version[3] if len(min_version) == 4 else None
        bound = (
            min_version[0], min_version[1], min_version[2],
            None, min_stable, min_prerelease,
        )

    return ArtifactRow(
        component, text, artifact, target_id, parent, *release, *bound,
    )


def _versions(rows: list[ArtifactRow]) -> dict[str, str]:
    mapped = _to_artifacts(rows, _DIST)
    versions: dict[str, str] = {}
    for artifact in mapped:
        assert versions.setdefault(artifact.component, artifact.version) == artifact.version
    return versions


def _raises(rows: list[ArtifactRow]) -> str:
    with pytest.raises(UnresolvableDependencyException) as exc:
        _to_artifacts(rows, _DIST)
    assert exc.value.status_code == 422
    return exc.value.message


def test_to_artifacts_maps_populated_row() -> None:
    artifact = _artifact()
    mapped = _to_artifacts([_row("app", (1, 0, 0), 1, None, artifact=artifact)], _DIST)

    assert len(mapped) == 1
    assert mapped[0].url == f"{_DIST}/{artifact.storage_path}"
    assert mapped[0].install_path == "bin/app"
    assert mapped[0].digest == f"sha256:{"ab" * 32}"
    assert mapped[0].encoding == "gzip"
    assert mapped[0].size == 10
    assert mapped[0].encoded_size == 4
    assert mapped[0].executable is True


def test_to_artifacts_maps_no_rows_to_nothing() -> None:
    assert _to_artifacts([], _DIST) == []


def test_to_artifacts_raises_on_null_row() -> None:
    rows = [_row("app", (1, 0, 0), 1, None), _row("plugin", None, None, 1)]
    assert _raises(rows) == "Could not resolve dependency: plugin"


def test_to_artifacts_raises_on_target_without_artifacts() -> None:
    rows = [
        _row("app", (1, 0, 0), 1, None),
        _row("plugin", (1, 0, 0), 2, 1)._replace(artifact=None),
    ]
    assert _raises(rows) == "Could not resolve dependency: plugin"


def test_to_artifacts_raises_with_sorted_unique_names() -> None:
    rows = [
        _row("app", (1, 0, 0), 1, None),
        _row("plugin", None, None, 1),
        _row("ffmpeg", None, None, 1),
        _row("plugin", None, None, 1, min_version=(1, 0, 0)),
    ]
    assert _raises(rows) == "Could not resolve dependencies: ffmpeg, plugin"


def test_to_artifacts_maps_multiple_artifacts_for_one_version() -> None:
    first = _artifact(storage_path="plugin/1.0.0/linux-amd64/plugin.bin.gz")
    second = _artifact(
        storage_path="plugin/1.0.0/linux-amd64/plugin.dat.gz",
        install_path="share/plugin.dat",
        is_executable=False,
    )

    mapped = _to_artifacts(
        [
            _row("app", (1, 0, 0), 1, None),
            _row("plugin", (1, 0, 0), 2, 1, artifact=first),
            _row("plugin", (1, 0, 0), 2, 1, artifact=second),
        ],
        _DIST,
    )

    assert len(mapped) == 3
    assert mapped[1].url.endswith("plugin.bin.gz")
    assert mapped[2].url.endswith("plugin.dat.gz")
    assert mapped[2].install_path == "share/plugin.dat"
    assert mapped[2].executable is False


def test_to_artifacts_emits_diamond_target_once() -> None:
    # app -> b, app -> c; b -> d, c -> d: d arrives over two edges.
    rows = [
        _row("app", (1, 0, 0), 1, None),
        _row("b", (1, 0, 0), 2, 1),
        _row("c", (1, 0, 0), 3, 1),
        _row("d", (1, 0, 0), 4, 2),
        _row("d", (1, 0, 0), 4, 3, edge_only=True),
    ]
    assert [a.component for a in _to_artifacts(rows, _DIST)] == ["app", "b", "c", "d"]


def test_to_artifacts_settles_conflict_on_lowest_satisfying_version() -> None:
    # application 0.2.9 -> plugin.A <=0.1.0, plugin.B; plugin.B -> plugin.A >=0.1.0
    rows = [
        _row("application", (0, 2, 9), 1, None),
        _row("plugin.A", (0, 1, 0), 10, 1),
        _row("plugin.B", (0, 1, 0), 20, 1, min_version=(0, 1, 0)),
        _row("plugin.A", (0, 1, 1), 11, 20, min_version=(0, 1, 0)),
    ]
    assert _versions(rows) == {
        "application": "0.2.9",
        "plugin.A": "0.1.0",
        "plugin.B": "0.1.0",
    }


def test_to_artifacts_raises_when_lowest_version_misses_a_lower_bound() -> None:
    # app -> plugin >=2.0.0 picks 2.0.0, lib -> plugin <=1.0.0 picks 1.0.0.
    rows = [
        _row("app", (1, 0, 0), 1, None),
        _row("lib", (1, 0, 0), 2, 1),
        _row("plugin", (2, 0, 0), 30, 1, min_version=(2, 0, 0)),
        _row("plugin", (1, 0, 0), 31, 2),
    ]
    assert _raises(rows) == "Could not uniquely resolve dependency: plugin"


def test_to_artifacts_raises_on_conflicting_edges_from_one_target() -> None:
    rows = [
        _row("app", (1, 0, 0), 1, None),
        _row("plugin", (1, 0, 0), 30, 1),
        _row("plugin", (2, 0, 0), 31, 1, min_version=(2, 0, 0)),
    ]
    assert _raises(rows) == "Could not uniquely resolve dependency: plugin"


def test_to_artifacts_raises_with_sorted_unique_conflict_names() -> None:
    rows = [
        _row("app", (1, 0, 0), 1, None),
        _row("plugin", (1, 0, 0), 30, 1),
        _row("ffmpeg", (6, 0, 0), 40, 1),
        _row("plugin", (2, 0, 0), 31, 1, min_version=(2, 0, 0)),
        _row("ffmpeg", (6, 1, 0), 41, 1, min_version=(6, 1, 0)),
    ]
    assert _raises(rows) == "Could not uniquely resolve dependencies: ffmpeg, plugin"


def test_to_artifacts_prunes_the_losing_versions_subtree() -> None:
    # plugin 2.0.0 loses to 1.0.0. Only 2.0.0 depends on extra (unresolved)
    # and on codec 2.0.0, which conflicts with codec 1.0.0 >=1.5.0-bounded -
    # neither may matter once plugin 2.0.0 is gone.
    rows = [
        _row("app", (1, 0, 0), 1, None),
        _row("lib", (1, 0, 0), 2, 1),
        _row("plugin", (2, 0, 0), 30, 1),
        _row("plugin", (1, 0, 0), 31, 2),
        _row("extra", None, None, 30),
        _row("codec", (2, 0, 0), 50, 30, min_version=(2, 0, 0)),
        _row("codec", (1, 0, 0), 51, 1),
    ]
    assert _versions(rows) == {
        "app": "1.0.0",
        "lib": "1.0.0",
        "plugin": "1.0.0",
        "codec": "1.0.0",
    }


def test_to_artifacts_settles_conflicts_top_down() -> None:
    # plugin conflicts (2.0.0 vs 1.0.0); below them codec conflicts too:
    # plugin 2.0.0 -> codec >=2.0.0, plugin 1.0.0 -> codec 1.0.0. Settling
    # codec first would fail on plugin 2.0.0's lower bound; once plugin
    # settles on 1.0.0, codec is no longer in conflict at all.
    rows = [
        _row("app", (1, 0, 0), 1, None),
        _row("lib", (1, 0, 0), 2, 1),
        _row("plugin", (2, 0, 0), 30, 1),
        _row("plugin", (1, 0, 0), 31, 2),
        _row("codec", (2, 0, 0), 50, 30, min_version=(2, 0, 0)),
        _row("codec", (1, 0, 0), 51, 31),
    ]
    assert _versions(rows) == {
        "app": "1.0.0",
        "lib": "1.0.0",
        "plugin": "1.0.0",
        "codec": "1.0.0",
    }


def test_to_artifacts_settles_cascading_conflicts() -> None:
    # Settling plugin on 1.0.0 leaves a codec conflict between the root's
    # edge and plugin 1.0.0's edge, which settles in a second round.
    rows = [
        _row("app", (1, 0, 0), 1, None),
        _row("lib", (1, 0, 0), 2, 1),
        _row("plugin", (2, 0, 0), 30, 1),
        _row("plugin", (1, 0, 0), 31, 2),
        _row("codec", (3, 0, 0), 50, 1),
        _row("codec", (2, 0, 0), 51, 31),
        _row("codec", (3, 0, 0), 50, 30, edge_only=True),
    ]
    assert _versions(rows) == {
        "app": "1.0.0",
        "lib": "1.0.0",
        "plugin": "1.0.0",
        "codec": "2.0.0",
    }


def test_to_artifacts_orders_prerelease_below_its_release() -> None:
    rows = [
        _row("app", (1, 0, 0), 1, None),
        _row("lib", (1, 0, 0), 2, 1),
        _row("plugin", (1, 0, 0), 30, 1),
        _row("plugin", (1, 0, 0, ["S:rc", "N:000000000001"]), 31, 2),
    ]
    assert _versions(rows)["plugin"] == "1.0.0-S:rc.N:000000000001"


def test_to_artifacts_prerelease_satisfies_a_plain_lower_bound() -> None:
    # Like the SQL: without `require_stable`, `>=1.0.0` admits 1.0.0-rc.
    rows = [
        _row("app", (1, 0, 0), 1, None),
        _row("lib", (1, 0, 0), 2, 1),
        _row("plugin", (1, 0, 0), 30, 1, min_version=(1, 0, 0)),
        _row("plugin", (1, 0, 0, ["S:rc"]), 31, 2),
    ]
    assert _versions(rows)["plugin"] == "1.0.0-S:rc"


def test_to_artifacts_prerelease_misses_a_stable_lower_bound() -> None:
    rows = [
        _row("app", (1, 0, 0), 1, None),
        _row("lib", (1, 0, 0), 2, 1),
        _row("plugin", (1, 0, 0), 30, 1, min_version=(1, 0, 0), min_stable=True),
        _row("plugin", (1, 0, 0, ["S:rc"]), 31, 2),
    ]
    assert _raises(rows) == "Could not uniquely resolve dependency: plugin"


def test_to_artifacts_keeps_artifacts_when_their_carrier_edge_is_pruned() -> None:
    # d's artifact rides on the edge from plugin 2.0.0 (the lower parent
    # id), which loses to 1.0.0; d stays reachable through plugin 1.0.0.
    rows = [
        _row("app", (1, 0, 0), 1, None),
        _row("lib", (1, 0, 0), 2, 1),
        _row("plugin", (2, 0, 0), 3, 1),
        _row("plugin", (1, 0, 0), 31, 2),
        _row("d", (1, 0, 0), 40, 3),
        _row("d", (1, 0, 0), 40, 31, edge_only=True),
    ]
    assert _versions(rows) == {
        "app": "1.0.0",
        "lib": "1.0.0",
        "plugin": "1.0.0",
        "d": "1.0.0",
    }


def test_to_artifacts_counts_edges_from_targets_also_reached_directly() -> None:
    # x hangs below the losing codec 2.0.0 but is also reached from the
    # root, so its edge into codec is decided and must not hold codec back.
    rows = [
        _row("app", (1, 0, 0), 1, None),
        _row("lib", (1, 0, 0), 2, 1),
        _row("codec", (2, 0, 0), 30, 1),
        _row("codec", (1, 0, 0), 31, 2),
        _row("x", (1, 0, 0), 40, 1),
        _row("x", (1, 0, 0), 40, 30, edge_only=True),
        _row("codec", (1, 0, 0), 31, 40, edge_only=True, min_version=(1, 0, 0)),
    ]
    assert _versions(rows) == {
        "app": "1.0.0",
        "lib": "1.0.0",
        "codec": "1.0.0",
        "x": "1.0.0",
    }


def test_to_artifacts_sweeps_a_cycle_left_behind_by_losers() -> None:
    # a 2.0.0 -> p and b 2.0.0 -> q both lose; p -> q and q -> p (walked on
    # different paths) keep each other referenced. p's edge into k demands
    # >=2.0.0, which would block k or force the wrong answer - but p is
    # garbage, so k settles on 1.0.0.
    rows = [
        _row("app", (1, 0, 0), 1, None),
        _row("lib", (1, 0, 0), 2, 1),
        _row("a", (2, 0, 0), 10, 1),
        _row("a", (1, 0, 0), 11, 2),
        _row("b", (2, 0, 0), 20, 1),
        _row("b", (1, 0, 0), 21, 2),
        _row("p", (1, 0, 0), 30, 10),
        _row("p", (1, 0, 0), 30, 40, edge_only=True),
        _row("q", (1, 0, 0), 40, 20),
        _row("q", (1, 0, 0), 40, 30, edge_only=True),
        _row("k", (2, 0, 0), 50, 1),
        _row("k", (2, 0, 0), 50, 30, edge_only=True, min_version=(2, 0, 0)),
        _row("k", (1, 0, 0), 51, 2),
    ]
    assert _versions(rows) == {
        "app": "1.0.0",
        "lib": "1.0.0",
        "a": "1.0.0",
        "b": "1.0.0",
        "k": "1.0.0",
    }


def test_to_artifacts_raises_when_conflicts_wait_on_each_other() -> None:
    # c 1.0.0 -> d and d 2.0.0 -> c: each conflict has an edge from inside
    # the other's candidates, so neither can settle first.
    rows = [
        _row("app", (1, 0, 0), 1, None),
        _row("lib", (1, 0, 0), 2, 1),
        _row("c", (2, 0, 0), 10, 1),
        _row("c", (1, 0, 0), 11, 2),
        _row("d", (2, 0, 0), 20, 1),
        _row("d", (1, 0, 0), 21, 2),
        _row("d", (1, 0, 0), 21, 11, edge_only=True),
        _row("c", (1, 0, 0), 11, 20, edge_only=True),
    ]
    assert _raises(rows) == "Could not uniquely resolve dependencies: c, d"
