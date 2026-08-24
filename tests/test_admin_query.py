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
    add_str_constraint,
    make_artifact,
    make_component,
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
    add_int_constraint(db_session, windows, "windows_major", min_int=10)
    add_str_constraint(db_session, windows, "channel", "stable")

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
    assert kinds == ["channel", "windows_major"]

    text = render_text(items)
    assert "linux/amd64" in text
    assert "windows_major:>=10" in text
    assert "channel:=stable" in text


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
    add_int_constraint(db_session, target, "windows_major", min_int=10)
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
    assert "windows_major:>=10" in text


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
