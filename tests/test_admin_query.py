"""Tests for admin list/info query builders and text/JSON rendering."""

import json
from typing import Any, TypeVar, cast

from sqlalchemy.orm import Session

from admin.config import InfoCommand, ListCommand, parse_command
from admin.output import render_json, render_text
from admin.query import (
    ArtifactInfo,
    ArtifactListItem,
    ComponentInfo,
    ComponentListItem,
    ReleaseInfo,
    ReleaseListItem,
    TargetInfo,
    TargetListItem,
    run_info,
    run_list,
)

from .db_factories import (
    add_int_constraint,
    add_dependency_int_constraint,
    make_artifact,
    make_component,
    make_dependency,
    make_release,
    make_target,
)

_CmdT = TypeVar("_CmdT", ListCommand, InfoCommand)


def _cmd(cls: type[_CmdT], entity: str, **kwargs: Any) -> _CmdT:
    body: dict[str, Any] = {
        "command": cls.__name__.removesuffix("Command").lower(),
        "entity": entity,
    }
    body.update(kwargs)
    parsed = parse_command(json.dumps(body).encode())
    assert isinstance(parsed, cls)
    return parsed


def test_list_all_components(db_session: Session) -> None:
    plugin = make_component(db_session, "plugin")
    ffmpeg = make_component(db_session, "ffmpeg")
    items = cast(
        list[ComponentListItem],
        run_list(db_session, _cmd(ListCommand, "component")),
    )
    assert [(item.id, item.name) for item in items] == [
        (ffmpeg.id, "ffmpeg"),
        (plugin.id, "plugin"),
    ]
    text = render_text(items)
    assert f"{ffmpeg.id}  ffmpeg" in text
    assert f"{plugin.id}  plugin" in text
    payload = json.loads(render_json(items))
    assert payload == [
        {"id": ffmpeg.id, "name": "ffmpeg"},
        {"id": plugin.id, "name": "plugin"},
    ]


def test_list_component_releases_decoded_version(db_session: Session) -> None:
    component = make_component(db_session, "ffmpeg")
    older = make_release(db_session, component, 7, 1, 0)
    newer = make_release(db_session, component, 1, 8, 0, original="1.08")
    # 7.1.0 sorts above 1.8.0
    items = cast(
        list[ReleaseListItem],
        run_list(db_session, _cmd(ListCommand, "component", component="ffmpeg")),
    )
    assert [(item.id, item.version) for item in items] == [
        (older.id, "7.1.0"),
        (newer.id, "1.8.0"),
    ]
    text = render_text(items)
    assert f"{older.id}  7.1.0" in text
    assert f"{newer.id}  1.8.0" in text
    payload = json.loads(render_json(items))
    assert payload[1]["version"] == "1.8.0"


def test_list_release_targets(db_session: Session) -> None:
    component = make_component(db_session, "ffmpeg")
    release = make_release(db_session, component, 7, 1, 1)
    linux = make_target(db_session, release, "linux", "amd64")
    windows = make_target(db_session, release, "windows", "amd64")
    add_int_constraint(db_session, windows, "windows_version_major", min_int=10)

    items = cast(
        list[TargetListItem],
        run_list(
            db_session,
            _cmd(ListCommand, "release", component="ffmpeg", version="7.1.1"),
        ),
    )
    by_id = {item.id: item for item in items}
    assert by_id[linux.id].os == "linux"
    assert by_id[linux.id].constraints == ()
    assert by_id[windows.id].arch == "amd64"
    kinds = [c.kind for c in by_id[windows.id].constraints]
    assert kinds == ["windows_version_major"]

    text = render_text(items)
    assert "linux/amd64" in text
    assert "windows_version_major:>=10" in text


def test_list_target_artifacts(db_session: Session) -> None:
    component = make_component(db_session, "ffmpeg")
    release = make_release(db_session, component, 7, 1, 1)
    target = make_target(db_session, release, "windows", "amd64")
    first = make_artifact(db_session, target, "ffmpeg/a.gz")
    second = make_artifact(db_session, target, "ffmpeg/b.gz")

    items = cast(
        list[ArtifactListItem],
        run_list(db_session, _cmd(ListCommand, "target", id=target.id)),
    )
    assert [(item.id, item.storage_path) for item in items] == [
        (first.id, "ffmpeg/a.gz"),
        (second.id, "ffmpeg/b.gz"),
    ]


def test_info_component(db_session: Session) -> None:
    component = make_component(db_session, "ffmpeg")
    make_release(db_session, component, 7, 1, 0)
    make_release(db_session, component, 7, 1, 1)
    info = run_info(
        db_session, _cmd(InfoCommand, "component", component="ffmpeg")
    )
    assert isinstance(info, ComponentInfo)
    assert info.id == component.id
    assert info.name == "ffmpeg"
    assert info.release_count == 2
    assert "release_count: 2" in render_text(info)


def test_info_release_uses_canonical_version(db_session: Session) -> None:
    component = make_component(db_session, "tool")
    release = make_release(db_session, component, 1, 8, 0, original="1.08")
    make_target(db_session, release, "linux", "amd64")
    make_target(db_session, release, "windows", "amd64")

    info = run_info(
        db_session,
        _cmd(InfoCommand, "release", component="tool", version="1.08"),
    )
    assert isinstance(info, ReleaseInfo)
    assert info.id == release.id
    assert info.version == "1.8.0"
    assert info.target_count == 2
    text = render_text(info)
    assert "version: 1.8.0" in text
    assert "original" not in text
    payload = json.loads(render_json(info))
    assert payload["version"] == "1.8.0"
    assert "original" not in payload


def test_info_target(db_session: Session) -> None:
    component = make_component(db_session, "ffmpeg")
    release = make_release(db_session, component, 7, 1, 1)
    target = make_target(db_session, release, None, None)
    add_int_constraint(db_session, target, "windows_version_major", min_int=10)
    make_artifact(db_session, target, "a.gz")
    make_artifact(db_session, target, "b.gz")

    info = run_info(
        db_session,
        _cmd(
            InfoCommand,
            "target",
            component="ffmpeg",
            version="7.1.1",
            os=None,
            arch=None,
        ),
    )
    assert isinstance(info, TargetInfo)
    assert info.component == "ffmpeg"
    assert info.version == "7.1.1"
    assert info.os is None
    assert info.arch is None
    assert info.artifact_count == 2
    text = render_text(info)
    assert "os: any" in text
    assert "windows_version_major:>=10" in text


def test_info_target_includes_dependency_declarations(db_session: Session) -> None:
    app = make_component(db_session, "app")
    app_release = make_release(db_session, app, 1, 4, 0)
    target = make_target(db_session, app_release, "linux", "amd64")
    lib = make_component(db_session, "lib")
    dependency = make_dependency(
        db_session,
        target,
        lib,
        min_major=1,
        min_minor=2,
        min_patch=3,
        min_extra=[],
        min_prerelease=None,
        max_major=2,
        max_minor=0,
        max_patch=0,
        max_extra=[],
        max_prerelease=None,
    )
    add_dependency_int_constraint(
        db_session, dependency, "windows_version_major", min_int=11, max_int=11
    )

    info = run_info(db_session, _cmd(InfoCommand, "target", id=target.id))

    assert isinstance(info, TargetInfo)
    assert len(info.dependencies) == 1
    declared = info.dependencies[0]
    assert declared.component_id == lib.id
    assert declared.component == "lib"
    assert declared.spec == (
        "lib:>=1.2.3,<=2.0.0@any/any#windows_version_major:=11"
    )
    text = render_text(info)
    assert "dependencies:" in text
    assert (
        "  lib:>=1.2.3,<=2.0.0@any/any#windows_version_major:=11"
    ) in text
    payload = json.loads(render_json(info))
    assert payload["dependencies"][0]["component"] == "lib"
    assert payload["dependencies"][0]["spec"] == (
        "lib:>=1.2.3,<=2.0.0@any/any#windows_version_major:=11"
    )


def test_info_target_resolves_full_dependency_tree(db_session: Session) -> None:
    app = make_component(db_session, "app")
    app_release = make_release(db_session, app, 1, 4, 0)
    root = make_target(db_session, app_release, "linux", "amd64")
    lib = make_component(db_session, "lib")
    lib_release = make_release(db_session, lib, 2, 0, 0)
    generic = make_target(db_session, lib_release, None, None)
    specific = make_target(db_session, lib_release, "linux", "amd64")
    add_int_constraint(
        db_session, specific, "windows_version_major", min_int=11, max_int=11
    )
    make_artifact(db_session, specific, "lib.gz")
    dependency = make_dependency(db_session, root, lib)
    skipped = make_dependency(db_session, root, lib, os="windows")
    unavailable = make_component(db_session, "unavailable")
    unresolved = make_dependency(db_session, root, unavailable)
    plugin = make_component(db_session, "plugin")
    plugin_release = make_release(db_session, plugin, 1, 0, 0)
    plugin_target = make_target(db_session, plugin_release, "linux", "amd64")
    make_dependency(db_session, specific, plugin)

    info = run_info(
        db_session,
        _cmd(
            InfoCommand,
            "target",
            id=root.id,
            resolve={
                "os": "linux",
                "arch": "amd64",
                "constraints": [
                    {
                        "type": "range",
                        "name": "windows_version_major",
                        "min": 11,
                        "max": 11,
                    },
                ],
            },
        ),
    )

    assert isinstance(info, TargetInfo)
    by_id = {item.id: item for item in info.dependencies}
    assert by_id[dependency.id].spec == "lib:any@any/any"
    assert by_id[skipped.id].spec == "lib:any@windows/any"
    assert by_id[unresolved.id].spec == "unavailable:any@any/any"
    resolved = {
        item.component: item.target
        for item in info.resolved_targets
        if item.target is not None
    }
    assert resolved["app"] is not None
    assert resolved["lib"] is not None
    assert resolved["lib"].id == specific.id
    assert resolved["lib"].id != generic.id
    assert resolved["plugin"] is not None
    assert resolved["plugin"].id == plugin_target.id
    assert any(
        item.component == "unavailable" and item.target is None
        for item in info.resolved_targets
    )
    text = render_text(info)
    assert "dependencies:\n  lib:any@any/any" in text
    assert "resolved_targets:" in text
    assert "  lib:2.0.0@linux/amd64#windows_version_major:=11 (picked)" in text
    assert "  plugin:1.0.0@linux/amd64 (picked)" in text
    assert "  unavailable:unresolved\n" in f"{text}\n"


def _info_tree(session: Session, target_id: int) -> tuple[TargetInfo, str]:
    info = run_info(
        session,
        _cmd(
            InfoCommand,
            "target",
            id=target_id,
            resolve={"os": "linux", "arch": "amd64", "constraints": []},
        ),
    )
    assert isinstance(info, TargetInfo)
    return info, render_text(info)


def _tree_lines(text: str) -> list[str]:
    return text.split("resolved_targets:\n", 1)[1].splitlines()


def test_info_target_marks_the_settled_version_picked(db_session: Session) -> None:
    # app -> plugin (newest, 2.0.0), app -> lib -> plugin <=1.0.0. Settling
    # picks plugin 1.0.0; 2.0.0 and its dependency codec stay listed unpicked.
    app = make_component(db_session, "app")
    root = make_target(db_session, make_release(db_session, app, 1, 0, 0), "linux", "amd64")
    lib = make_component(db_session, "lib")
    lib_target = make_target(db_session, make_release(db_session, lib, 1, 0, 0), None, None)
    plugin = make_component(db_session, "plugin")
    old = make_target(db_session, make_release(db_session, plugin, 1, 0, 0), None, None)
    new = make_target(db_session, make_release(db_session, plugin, 2, 0, 0), None, None)
    codec = make_component(db_session, "codec")
    make_target(db_session, make_release(db_session, codec, 1, 0, 0), None, None)
    make_dependency(db_session, root, plugin)
    make_dependency(db_session, root, lib)
    make_dependency(db_session, lib_target, plugin, max_major=1)
    make_dependency(db_session, new, codec)

    info, text = _info_tree(db_session, root.id)

    picked = {
        item.target.id: item.picked
        for item in info.resolved_targets if item.target is not None
    }
    assert picked[old.id] is True
    assert picked[new.id] is False
    assert not any(item.conflict for item in info.resolved_targets)
    assert _tree_lines(text) == [
        "  app:1.0.0@linux/amd64 (picked)",
        "  codec:1.0.0@any/any",
        "  lib:1.0.0@any/any (picked)",
        "  plugin:1.0.0@any/any (picked)",
        "  plugin:2.0.0@any/any",
    ]
    assert json.loads(render_json(info))["resolved_targets"][0]["picked"] is True


def test_info_target_marks_unsettleable_versions_conflict(db_session: Session) -> None:
    # app -> plugin >=2.0.0 and app -> lib -> plugin <=1.0.0: no version fits.
    app = make_component(db_session, "app")
    root = make_target(db_session, make_release(db_session, app, 1, 0, 0), "linux", "amd64")
    lib = make_component(db_session, "lib")
    lib_target = make_target(db_session, make_release(db_session, lib, 1, 0, 0), None, None)
    plugin = make_component(db_session, "plugin")
    make_target(db_session, make_release(db_session, plugin, 1, 0, 0), None, None)
    make_target(db_session, make_release(db_session, plugin, 2, 0, 0), None, None)
    make_dependency(db_session, root, plugin, min_major=2)
    make_dependency(db_session, root, lib)
    make_dependency(db_session, lib_target, plugin, max_major=1)

    _, text = _info_tree(db_session, root.id)

    assert _tree_lines(text) == [
        "  app:1.0.0@linux/amd64 (picked)",
        "  lib:1.0.0@any/any (picked)",
        "  plugin:1.0.0@any/any (conflict)",
        "  plugin:2.0.0@any/any (conflict)",
    ]


def test_info_artifact(db_session: Session) -> None:
    component = make_component(db_session, "ffmpeg")
    release = make_release(db_session, component, 7, 1, 1)
    target = make_target(db_session, release, "linux", "amd64")
    artifact = make_artifact(
        db_session,
        target,
        "ffmpeg/7.1.1/linux-amd64/base/bin/ffmpeg.gz",
        install_path="bin/ffmpeg",
        hash_alg="sha256",
        hash_hex="abc",
        size_bytes=10,
        encoded_size_bytes=4,
        encoding="gzip",
        is_executable=True,
    )
    info = run_info(db_session, _cmd(InfoCommand, "artifact", id=artifact.id))
    assert isinstance(info, ArtifactInfo)
    assert info.target == f"ffmpeg:7.1.1@linux/amd64"
    assert info.storage_path == artifact.storage_path
    assert info.is_executable is True
    text = render_text(info)
    assert "is_executable: true" in text
    assert "hash_hex: abc" in text
