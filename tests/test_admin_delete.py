"""Tests for admin delete: DB cascade and filesystem cleanup."""

from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from admin.config import DeleteCommand, parse_command
from admin.delete import delete, remove_storage
from admin.errors import StorageError
from core.models import (
    Artifact,
    Component,
    Release,
    Target,
    TargetConstraint,
    TargetDependency,
    TargetDependencyConstraint,
)
from admin.format import release_canonical_version

from .db_factories import (
    add_dependency_int_constraint,
    add_int_constraint,
    make_artifact,
    make_component,
    make_dependency,
    make_release,
    make_target,
)


def _cmd(entity: str, **kwargs: object) -> DeleteCommand:
    import json
    parsed = parse_command(json.dumps({
        "command": "delete",
        "entity": entity,
        **kwargs,
    }).encode())
    assert isinstance(parsed, DeleteCommand)
    return parsed


def _write_tree(root: Path, *parts: str) -> Path:
    path = root.joinpath(*parts)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"data")
    return path


def _delete(
    session: Session,
    storage_base: Path,
    cmd: DeleteCommand,
):
    """Execute database work, then mirror the committed cleanup ordering."""
    summary, path = delete(session, storage_base, cmd)
    remove_storage(path, storage_base)
    return summary


def test_delete_target_cascades_and_keeps_sibling(
    db_session: Session,
    tmp_path: Path,
) -> None:
    component = make_component(db_session, "ffmpeg")
    release = make_release(db_session, component, 7, 1, 1)
    windows = make_target(db_session, release, "windows", "amd64")
    linux = make_target(db_session, release, "linux", "amd64")
    make_artifact(db_session, windows, "ffmpeg/7.1.1/windows-amd64/base/a.gz")
    make_artifact(db_session, linux, "ffmpeg/7.1.1/linux-amd64/base/a.gz")

    version = release_canonical_version(release)
    win_file = _write_tree(
        tmp_path, "ffmpeg", version, "windows-amd64", "base", "a.gz"
    )
    linux_file = _write_tree(
        tmp_path, "ffmpeg", version, "linux-amd64", "base", "a.gz"
    )

    windows_id = windows.id
    linux_id = linux.id
    release_id = release.id
    component_id = component.id
    summary = _delete(
        db_session,
        tmp_path,
        _cmd(
            "target",
            component="ffmpeg",
            version="7.1.1",
            os="windows",
            arch="amd64",
        ),
    )
    assert summary.entity == "target"
    assert summary.targets == 1
    assert summary.artifacts == 1

    assert db_session.get(Target, windows_id) is None
    assert db_session.get(Target, linux_id) is not None
    remaining = db_session.scalars(select(Artifact)).all()
    assert [row.target_id for row in remaining] == [linux_id]
    assert db_session.get(Release, release_id) is not None
    assert db_session.get(Component, component_id) is not None

    assert not win_file.exists()
    assert linux_file.exists()
    assert not (tmp_path / "ffmpeg" / version / "windows-amd64").exists()
    assert (tmp_path / "ffmpeg" / version / "linux-amd64").exists()


def test_delete_release_removes_targets_and_version_dir(
    db_session: Session,
    tmp_path: Path,
) -> None:
    component = make_component(db_session, "ffmpeg")
    keep = make_release(db_session, component, 7, 1, 0)
    drop = make_release(db_session, component, 7, 1, 1)
    keep_target = make_target(db_session, keep, "linux", "amd64")
    drop_target = make_target(db_session, drop, "linux", "amd64")
    make_artifact(db_session, keep_target, "keep.gz")
    make_artifact(db_session, drop_target, "drop.gz")

    drop_version = release_canonical_version(drop)
    keep_version = release_canonical_version(keep)
    drop_file = _write_tree(
        tmp_path, "ffmpeg", drop_version, "linux-amd64", "base", "drop.gz"
    )
    keep_file = _write_tree(
        tmp_path, "ffmpeg", keep_version, "linux-amd64", "base", "keep.gz"
    )

    drop_id = drop.id
    drop_target_id = drop_target.id
    keep_id = keep.id
    keep_target_id = keep_target.id
    _delete(
        db_session,
        tmp_path,
        _cmd("release", component="ffmpeg", version="7.1.1"),
    )

    assert db_session.get(Release, drop_id) is None
    assert db_session.get(Target, drop_target_id) is None
    assert db_session.get(Release, keep_id) is not None
    assert db_session.get(Target, keep_target_id) is not None
    assert not drop_file.exists()
    assert keep_file.exists()
    assert not (tmp_path / "ffmpeg" / drop_version).exists()
    assert (tmp_path / "ffmpeg" / keep_version).exists()


def test_delete_component_prunes_storage_root_child(
    db_session: Session,
    tmp_path: Path,
) -> None:
    drop = make_component(db_session, "ffmpeg")
    keep = make_component(db_session, "plugin")
    drop_rel = make_release(db_session, drop, 1, 0, 0)
    keep_rel = make_release(db_session, keep, 1, 0, 0)
    make_target(db_session, drop_rel, "linux", "amd64")
    make_target(db_session, keep_rel, "linux", "amd64")

    drop_file = _write_tree(tmp_path, "ffmpeg", "1.0.0",
                            "linux-amd64", "base", "a.gz")
    keep_file = _write_tree(tmp_path, "plugin", "1.0.0",
                            "linux-amd64", "base", "a.gz")

    drop_id = drop.id
    keep_id = keep.id
    _delete(db_session, tmp_path, _cmd("component", component="ffmpeg"))

    assert db_session.get(Component, drop_id) is None
    assert [
        row.component_id for row in db_session.scalars(select(Release)).all()
    ] == [keep_id]
    assert not drop_file.exists()
    assert not (tmp_path / "ffmpeg").exists()
    assert keep_file.exists()


def test_delete_prunes_empty_ancestors(
    db_session: Session,
    tmp_path: Path,
) -> None:
    component = make_component(db_session, "ffmpeg")
    release = make_release(db_session, component, 7, 1, 1)
    target = make_target(db_session, release, "windows", "amd64")
    make_artifact(db_session, target, "a.gz")
    version = release_canonical_version(release)
    _write_tree(tmp_path, "ffmpeg", version, "windows-amd64", "base", "a.gz")

    _delete(db_session, tmp_path, _cmd("target", id=target.id))

    assert not (tmp_path / "ffmpeg").exists()


def test_delete_constrained_target_uses_variant_hash(
    db_session: Session,
    tmp_path: Path,
) -> None:
    component = make_component(db_session, "ffmpeg")
    release = make_release(db_session, component, 7, 1, 1)
    target = make_target(db_session, release, "windows", "amd64")
    add_int_constraint(db_session, target, "windows_major", min_int=10)
    make_artifact(db_session, target, "a.gz")

    from admin.config import RangeConstraintConfig
    from admin.storage import (
        constraints_variant_segment,
        target_storage_relative_suffix,
    )

    version = release_canonical_version(release)
    constraints = [
        RangeConstraintConfig(name="windows_major", min=10, max=None)
    ]
    variant = constraints_variant_segment(constraints)
    _write_tree(
        tmp_path,
        *target_storage_relative_suffix(
            "ffmpeg", version, "windows", "amd64", constraints
        ),
        "a.gz",
    )
    sibling = _write_tree(
        tmp_path, "ffmpeg", version, "windows-amd64", "base", "b.gz"
    )

    _delete(
        db_session,
        tmp_path,
        _cmd(
            "target",
            component="ffmpeg",
            version="7.1.1",
            os="windows",
            arch="amd64",
            constraints=[
                {
                    "type": "range",
                    "name": "windows_major",
                    "min": 10,
                    "max": None,
                }
            ],
        ),
    )
    assert not (tmp_path / "ffmpeg" / version /
                "windows-amd64" / variant).exists()
    assert sibling.exists()


def test_delete_rmtree_oserror_is_storage_error(
    db_session: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    component = make_component(db_session, "ffmpeg")
    (tmp_path / "ffmpeg").mkdir()

    def boom(*_args: object, **_kwargs: object) -> None:
        raise OSError("permission denied")

    monkeypatch.setattr("admin.delete.shutil.rmtree", boom)
    component_id = component.id
    with pytest.raises(StorageError, match="permission denied"):
        _delete(db_session, tmp_path, _cmd("component", component="ffmpeg"))

    assert db_session.get(Component, component_id) is None


def test_delete_target_cascades_constraints_dependencies_keeps_sibling(
    db_session: Session,
    tmp_path: Path,
) -> None:
    ffmpeg = make_component(db_session, "ffmpeg")
    plugin = make_component(db_session, "plugin")
    release = make_release(db_session, ffmpeg, 7, 1, 1)
    windows = make_target(db_session, release, "windows", "amd64")
    linux = make_target(db_session, release, "linux", "amd64")
    add_int_constraint(db_session, windows, "windows_major", min_int=10)
    dependency = make_dependency(db_session, windows, plugin, min_major=1)
    add_dependency_int_constraint(
        db_session, dependency, "plugin_api", min_int=2
    )
    make_artifact(db_session, windows, "ffmpeg/7.1.1/windows-amd64/base/a.gz")
    make_artifact(db_session, linux, "ffmpeg/7.1.1/linux-amd64/base/a.gz")

    version = release_canonical_version(release)
    from admin.config import RangeConstraintConfig
    from admin.storage import (
        constraints_variant_segment,
        target_storage_relative_suffix,
    )

    constraints = [
        RangeConstraintConfig(name="windows_major", min=10, max=None)
    ]
    variant = constraints_variant_segment(constraints)
    win_file = _write_tree(
        tmp_path,
        *target_storage_relative_suffix(
            "ffmpeg", version, "windows", "amd64", constraints
        ),
        "a.gz",
    )
    linux_file = _write_tree(
        tmp_path, "ffmpeg", version, "linux-amd64", "base", "a.gz"
    )

    windows_id = windows.id
    linux_id = linux.id
    dependency_id = dependency.id
    plugin_id = plugin.id
    _delete(
        db_session,
        tmp_path,
        _cmd(
            "target",
            component="ffmpeg",
            version="7.1.1",
            os="windows",
            arch="amd64",
            constraints=[
                {
                    "type": "range",
                    "name": "windows_major",
                    "min": 10,
                    "max": None,
                }
            ],
        ),
    )

    assert db_session.get(Target, windows_id) is None
    assert db_session.get(Target, linux_id) is not None
    assert db_session.get(TargetDependency, dependency_id) is None
    assert db_session.scalars(select(TargetConstraint)).all() == []
    assert db_session.scalars(select(TargetDependencyConstraint)).all() == []
    assert db_session.get(Component, plugin_id) is not None
    assert [
        row.target_id for row in db_session.scalars(select(Artifact)).all()
    ] == [linux_id]
    assert not win_file.exists()
    assert not (
        tmp_path / "ffmpeg" / version / "windows-amd64" / variant
    ).exists()
    assert linux_file.exists()


def test_delete_component_blocked_when_depended_on(
    db_session: Session,
    tmp_path: Path,
) -> None:
    from admin.errors import ValidationError

    plugin = make_component(db_session, "plugin")
    app = make_component(db_session, "app")
    release = make_release(db_session, app, 1, 0, 0)
    target = make_target(db_session, release, "linux", "amd64")
    make_dependency(db_session, target, plugin, min_major=1)
    (tmp_path / "plugin").mkdir()

    plugin_id = plugin.id
    with pytest.raises(ValidationError, match="depended on by"):
        _delete(db_session, tmp_path, _cmd("component", component="plugin"))

    assert db_session.get(Component, plugin_id) is not None
    assert (tmp_path / "plugin").exists()


def test_delete_component_force_removes_incoming_dependencies(
    db_session: Session,
    tmp_path: Path,
) -> None:
    from admin.output import render_delete_text

    plugin = make_component(db_session, "plugin")
    app = make_component(db_session, "app")
    release = make_release(db_session, app, 1, 0, 0)
    target = make_target(db_session, release, "linux", "amd64")
    dependency = make_dependency(db_session, target, plugin, min_major=1)
    (tmp_path / "plugin").mkdir()

    plugin_id = plugin.id
    dependency_id = dependency.id
    summary = _delete(
        db_session,
        tmp_path,
        _cmd("component", component="plugin", force=True),
    )
    assert summary.dependents == 1
    assert "dependents=1" in render_delete_text(summary)
    assert db_session.get(Component, plugin_id) is None
    assert db_session.get(TargetDependency, dependency_id) is None
    assert not (tmp_path / "plugin").exists()


def test_delete_component_allows_self_dependency(
    db_session: Session,
    tmp_path: Path,
) -> None:
    component = make_component(db_session, "plugin")
    release = make_release(db_session, component, 1, 0, 0)
    target = make_target(db_session, release, "linux", "amd64")
    make_dependency(db_session, target, component, min_major=1)
    (tmp_path / "plugin").mkdir()
    component_id = component.id

    summary = _delete(
        db_session,
        tmp_path,
        _cmd("component", component="plugin"),
    )

    assert summary.dependents == 0
    assert db_session.get(Component, component_id) is None


def test_delete_refuses_path_outside_storage_base(tmp_path: Path) -> None:
    from admin.delete import remove_storage

    outside = tmp_path / "outside"
    outside.mkdir()
    with pytest.raises(StorageError, match="outside storage root|not below"):
        remove_storage(outside, tmp_path / "storage")
