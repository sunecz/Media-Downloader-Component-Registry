"""Tests for admin channel set/unset/list/info."""

import json
from pathlib import Path
from typing import Any, cast

import pytest
from sqlalchemy.orm import Session

from admin.channel import (
    ChannelDeleteSummary,
    ChannelInfo,
    ChannelListItem,
    ComponentChannelInfo,
    ComponentChannelListItem,
    delete_channel,
    info_channel,
    list_channels,
    run_channel,
    set_channel,
    unset_channel,
)
from admin.config import ChannelCommand, DeleteCommand, parse_command
from admin.delete import delete
from admin.errors import NotFoundError, ValidationError
from admin.output import (
    render_channel_confirmation,
    render_channel_delete_text,
    render_channel_text,
    render_json,
)

from .db_factories import make_component, make_release


def _cmd(action: str, **kwargs: Any) -> ChannelCommand:
    body: dict[str, Any] = {"command": "channel", "action": action}
    body.update(kwargs)
    parsed = parse_command(json.dumps(body).encode())
    assert isinstance(parsed, ChannelCommand)
    return parsed


def _delete_cmd(entity: str, **kwargs: Any) -> DeleteCommand:
    body: dict[str, Any] = {"command": "delete", "entity": entity}
    body.update(kwargs)
    parsed = parse_command(json.dumps(body).encode())
    assert isinstance(parsed, DeleteCommand)
    return parsed


def test_set_channel_points_at_exact_build(db_session: Session) -> None:
    component = make_component(db_session, "app")
    make_release(db_session, component, 1, 4, 2, original="1.4.2+a", build="a")
    release_b = make_release(
        db_session, component, 1, 4, 2, original="1.4.2+b", build="b"
    )

    info = set_channel(
        db_session,
        _cmd("set", component="app", channel="stable", version="1.4.2+b"),
    )
    assert info.release_id == release_b.id

    with pytest.raises(NotFoundError):
        set_channel(
            db_session,
            _cmd("set", component="app", channel="stable", version="1.4.2"),
        )


def test_set_channel_creates_pointer_and_channel(db_session: Session) -> None:
    component = make_component(db_session, "app")
    release = make_release(db_session, component, 1, 4, 2)

    info = set_channel(
        db_session,
        _cmd("set", component="app", channel="stable", version="1.4.2"),
    )

    assert isinstance(info, ComponentChannelInfo)
    assert info.component == "app"
    assert info.channel == "stable"
    assert info.version == "1.4.2"
    assert info.release_id == release.id


def test_set_channel_repoints_existing_channel(db_session: Session) -> None:
    component = make_component(db_session, "app")
    make_release(db_session, component, 1, 0, 0)
    new = make_release(db_session, component, 2, 0, 0)

    set_channel(
        db_session,
        _cmd("set", component="app", channel="stable", version="1.0.0"),
    )
    info = set_channel(
        db_session,
        _cmd("set", component="app", channel="stable", version="2.0.0"),
    )

    assert info.release_id == new.id
    items = cast(
        list[ComponentChannelListItem],
        list_channels(db_session, _cmd("list", component="app")),
    )
    assert [(item.channel, item.version) for item in items] == [("stable", "2.0.0")]


def test_set_channel_shared_across_components(db_session: Session) -> None:
    app = make_component(db_session, "app")
    plugin = make_component(db_session, "plugin")
    make_release(db_session, app, 1, 0, 0)
    make_release(db_session, plugin, 2, 0, 0)

    set_channel(
        db_session, _cmd("set", component="app", channel="stable", version="1.0.0")
    )
    set_channel(
        db_session,
        _cmd("set", component="plugin", channel="stable", version="2.0.0"),
    )

    channels = cast(
        list[ChannelListItem], list_channels(db_session, _cmd("list"))
    )
    assert [item.name for item in channels] == ["stable"]

    info = info_channel(db_session, _cmd("info", channel="stable"))
    assert isinstance(info, ChannelInfo)
    assert info.component_count == 2


def test_set_channel_unknown_component_raises_not_found(db_session: Session) -> None:
    with pytest.raises(NotFoundError):
        set_channel(
            db_session,
            _cmd("set", component="missing", channel="stable", version="1.0.0"),
        )


def test_set_channel_unknown_version_raises_not_found(db_session: Session) -> None:
    make_component(db_session, "app")
    with pytest.raises(NotFoundError):
        set_channel(
            db_session,
            _cmd("set", component="app", channel="stable", version="9.9.9"),
        )


def test_unset_channel_removes_pointer_but_keeps_channel(db_session: Session) -> None:
    app = make_component(db_session, "app")
    plugin = make_component(db_session, "plugin")
    make_release(db_session, app, 1, 0, 0)
    make_release(db_session, plugin, 2, 0, 0)
    set_channel(
        db_session, _cmd("set", component="app", channel="stable", version="1.0.0")
    )
    set_channel(
        db_session,
        _cmd("set", component="plugin", channel="stable", version="2.0.0"),
    )

    unset_channel(db_session, _cmd("unset", component="app", channel="stable"))

    assert list_channels(db_session, _cmd("list", component="app")) == []
    remaining = cast(
        list[ComponentChannelListItem],
        list_channels(db_session, _cmd("list", component="plugin")),
    )
    assert [item.channel for item in remaining] == ["stable"]
    channels = cast(
        list[ChannelListItem], list_channels(db_session, _cmd("list"))
    )
    assert [item.name for item in channels] == ["stable"]


def test_unset_channel_missing_pointer_raises_not_found(db_session: Session) -> None:
    make_component(db_session, "app")
    with pytest.raises(NotFoundError):
        unset_channel(db_session, _cmd("unset", component="app", channel="stable"))


def test_info_channel_with_component(db_session: Session) -> None:
    component = make_component(db_session, "app")
    release = make_release(db_session, component, 1, 4, 2)
    set_channel(
        db_session, _cmd("set", component="app", channel="stable", version="1.4.2")
    )

    info = info_channel(db_session, _cmd("info", component="app", channel="stable"))
    assert isinstance(info, ComponentChannelInfo)
    assert info.version == "1.4.2"
    assert info.release_id == release.id


def test_info_channel_missing_pointer_raises_not_found(db_session: Session) -> None:
    make_component(db_session, "app")
    other = make_component(db_session, "other")
    make_release(db_session, other, 1, 0, 0)
    set_channel(
        db_session, _cmd("set", component="other", channel="stable", version="1.0.0")
    )

    with pytest.raises(NotFoundError):
        info_channel(db_session, _cmd("info", component="app", channel="stable"))


def test_info_channel_unknown_channel_raises_not_found(db_session: Session) -> None:
    with pytest.raises(NotFoundError):
        info_channel(db_session, _cmd("info", channel="missing"))


def test_deleting_release_cascades_channel_release_but_keeps_channel(
    db_session: Session,
    tmp_path: Path,
) -> None:
    component = make_component(db_session, "app")
    make_release(db_session, component, 1, 0, 0)
    set_channel(
        db_session, _cmd("set", component="app", channel="stable", version="1.0.0")
    )

    delete(db_session, tmp_path, _delete_cmd("release", component="app", version="1.0.0"))

    assert list_channels(db_session, _cmd("list", component="app")) == []
    channels = cast(
        list[ChannelListItem], list_channels(db_session, _cmd("list"))
    )
    assert [item.name for item in channels] == ["stable"]


def test_delete_channel_removes_channel_and_cascades_pointers(
    db_session: Session,
) -> None:
    app = make_component(db_session, "app")
    plugin = make_component(db_session, "plugin")
    make_release(db_session, app, 1, 0, 0)
    make_release(db_session, plugin, 2, 0, 0)
    set_channel(
        db_session, _cmd("set", component="app", channel="stable", version="1.0.0")
    )
    set_channel(
        db_session,
        _cmd("set", component="plugin", channel="stable", version="2.0.0"),
    )

    summary = delete_channel(db_session, _cmd("delete", channel="stable"))

    assert isinstance(summary, ChannelDeleteSummary)
    assert summary.name == "stable"
    assert summary.pointers == 2
    assert list_channels(db_session, _cmd("list")) == []
    with pytest.raises(NotFoundError):
        info_channel(db_session, _cmd("info", channel="stable"))


def test_delete_channel_unknown_raises_not_found(db_session: Session) -> None:
    with pytest.raises(NotFoundError):
        delete_channel(db_session, _cmd("delete", channel="missing"))


def test_run_channel_dispatches_each_action(db_session: Session) -> None:
    component = make_component(db_session, "app")
    make_release(db_session, component, 1, 0, 0)

    set_result = run_channel(
        db_session, _cmd("set", component="app", channel="stable", version="1.0.0")
    )
    assert isinstance(set_result, ComponentChannelInfo)

    list_result = run_channel(db_session, _cmd("list", component="app"))
    assert list_result == list_channels(db_session, _cmd("list", component="app"))

    info_result = run_channel(db_session, _cmd("info", component="app", channel="stable"))
    assert isinstance(info_result, ComponentChannelInfo)

    unset_result = run_channel(db_session, _cmd("unset", component="app", channel="stable"))
    assert isinstance(unset_result, ComponentChannelInfo)

    set_channel(
        db_session, _cmd("set", component="app", channel="stable", version="1.0.0")
    )
    delete_result = run_channel(db_session, _cmd("delete", channel="stable"))
    assert isinstance(delete_result, ChannelDeleteSummary)


def test_render_channel_text_and_json(db_session: Session) -> None:
    component = make_component(db_session, "app")
    make_release(db_session, component, 1, 4, 2)
    info = set_channel(
        db_session, _cmd("set", component="app", channel="stable", version="1.4.2")
    )

    assert render_channel_confirmation("set", info) == "app channel 'stable' -> 1.4.2"

    items = list_channels(db_session, _cmd("list", component="app"))
    text = render_channel_text(items)
    assert "stable  1.4.2" in text
    payload = json.loads(render_json(items))
    assert payload == [{"channel": "stable", "version": "1.4.2"}]


def test_render_channel_delete_text(db_session: Session) -> None:
    component = make_component(db_session, "app")
    make_release(db_session, component, 1, 0, 0)
    set_channel(
        db_session, _cmd("set", component="app", channel="stable", version="1.0.0")
    )

    summary = delete_channel(db_session, _cmd("delete", channel="stable"))

    assert render_channel_delete_text(summary) == "deleted channel 'stable' (pointers=1)"


def test_channel_command_validation_errors() -> None:
    with pytest.raises(ValidationError):
        parse_command(json.dumps(
            {"command": "channel", "action": "set", "component": "app"}).encode())
    with pytest.raises(ValidationError):
        parse_command(
            json.dumps(
                {
                    "command": "channel",
                    "action": "unset",
                    "component": "app",
                    "channel": "stable",
                    "version": "1.0.0",
                }
            ).encode()
        )
    with pytest.raises(ValidationError):
        parse_command(json.dumps(
            {"command": "channel", "action": "list", "channel": "stable"}).encode())
    with pytest.raises(ValidationError):
        parse_command(json.dumps(
            {"command": "channel", "action": "delete"}).encode())
    with pytest.raises(ValidationError):
        parse_command(json.dumps(
            {"command": "channel", "action": "delete", "channel": "stable", "component": "app"}
        ).encode())
    with pytest.raises(ValidationError):
        parse_command(json.dumps(
            {"command": "channel", "action": "delete", "channel": "stable", "version": "1.0.0"}
        ).encode())
