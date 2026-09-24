"""Tests for delete/list/info entity-spec parsing and argparse validation."""

import argparse
import contextlib
import io

import pytest

from cli.args import (
    ChannelTargetArg,
    EntityIdSpec,
    EntityKeySpec,
    RangeConstraintArg,
    ResolveEnvironmentArg,
    StoragePathSpec,
    StrConstraintArg,
    _split_platform_pair,  # pyright: ignore[reportPrivateUsage]
    parse_args,
    parse_artifact_spec,
    parse_entity_spec,
)
from cli.protocol import (
    build_channel_config,
    build_delete_config,
    build_info_config,
    build_list_config,
)


def test_parse_entity_spec_id_short_circuit() -> None:
    assert parse_entity_spec("42") == EntityIdSpec(42)
    assert parse_entity_spec("007") == EntityIdSpec(7)


def test_parse_entity_spec_rejects_non_ascii_digits_as_id() -> None:
    # `str.isdigit()` is true for many non-ASCII numerals that `int()` rejects.
    # They must not short-circuit to EntityIdSpec.
    parsed = parse_entity_spec("²")
    assert isinstance(parsed, EntityKeySpec)
    assert parsed.component == "²"
    art = parse_artifact_spec("²")
    assert isinstance(art, StoragePathSpec)
    assert art.path == "²"


def test_parse_entity_spec_component_only() -> None:
    assert parse_entity_spec("ffmpeg") == EntityKeySpec("ffmpeg", None)


def test_parse_entity_spec_release() -> None:
    assert parse_entity_spec("ffmpeg:7.1.1") == EntityKeySpec(
        "ffmpeg", "7.1.1"
    )


@pytest.mark.parametrize(
    ("spec", "os", "arch"),
    [
        ("ffmpeg:7.1.1@windows", "windows", None),
        ("ffmpeg:7.1.1@/amd64", None, "amd64"),
        ("ffmpeg:7.1.1@windows/amd64", "windows", "amd64"),
        ("ffmpeg:7.1.1@any/any", None, None),
        ("ffmpeg:7.1.1@any", None, None),
        ("ffmpeg:7.1.1@/any", None, None),
        ("ffmpeg:7.1.1@windows/any", "windows", None),
        ("ffmpeg:7.1.1@any/amd64", None, "amd64"),
    ],
)
def test_parse_entity_spec_target_platform_forms(
    spec: str,
    os: str | None,
    arch: str | None,
) -> None:
    parsed = parse_entity_spec(spec)
    assert parsed == EntityKeySpec(
        "ffmpeg", "7.1.1", (os, arch)
    )


def test_parse_entity_spec_constraints() -> None:
    assert parse_entity_spec(
        "ffmpeg:7.1.1@windows/amd64#windows_major:>=10#distro:=ubuntu"
    ) == EntityKeySpec(
        "ffmpeg",
        "7.1.1",
        ("windows", "amd64"),
        (
            RangeConstraintArg("windows_major", 10, None),
            StrConstraintArg("distro", "ubuntu"),
        ),
    )


def test_parse_entity_spec_rejects_empty_and_malformed() -> None:
    with pytest.raises(argparse.ArgumentTypeError, match="component is empty"):
        parse_entity_spec(":7.1.1")
    with pytest.raises(argparse.ArgumentTypeError, match="version is empty"):
        parse_entity_spec("ffmpeg:")
    with pytest.raises(argparse.ArgumentTypeError, match="platform scope is empty"):
        parse_entity_spec("ffmpeg:7.1.1@")
    with pytest.raises(argparse.ArgumentTypeError, match="at most one '@'"):
        parse_entity_spec("ffmpeg:7.1.1@windows@amd64")
    with pytest.raises(argparse.ArgumentTypeError, match="invalid entity constraint"):
        parse_entity_spec("ffmpeg:7.1.1@windows#not-a-constraint")
    with pytest.raises(argparse.ArgumentTypeError, match="platform scope"):
        parse_entity_spec("ffmpeg:7.1.1@windows/x64/extra")


def test_parse_artifact_spec() -> None:
    assert parse_artifact_spec("9001") == EntityIdSpec(9001)
    path = "ffmpeg/7.1.1/windows-amd64/base/bin/ffmpeg.exe.gz"
    assert parse_artifact_spec(path) == StoragePathSpec(path)
    with pytest.raises(argparse.ArgumentTypeError, match="empty"):
        parse_artifact_spec("   ")


def test_split_platform_pair_any_sentinel() -> None:
    assert _split_platform_pair("windows", "any") == ("windows", None)
    assert _split_platform_pair("any", "any") == (None, None)
    assert _split_platform_pair("/any", "any") == (None, None)
    assert _split_platform_pair("any/any", "any") == (None, None)
    assert _split_platform_pair("windows/any", "any") == ("windows", None)
    assert _split_platform_pair("ANY/AMD64", "any") == (None, "AMD64")


def test_split_platform_pair_rejects_extra_slash() -> None:
    with pytest.raises(argparse.ArgumentTypeError, match="<os>\\[/<arch>\\]"):
        _split_platform_pair("windows/x64/extra", "any")


def _parse_ok(argv: list[str]) -> argparse.Namespace:
    return parse_args(argv)


def _parse_err(argv: list[str]) -> str:
    buf_out = io.StringIO()
    buf_err = io.StringIO()
    with (
        contextlib.redirect_stdout(buf_out),
        contextlib.redirect_stderr(buf_err),
        pytest.raises(SystemExit),
    ):
        parse_args(argv)
    return buf_out.getvalue() + buf_err.getvalue()


def test_parse_args_delete_component_name() -> None:
    ns = _parse_ok(["delete", "component", "ffmpeg", "-y"])
    assert ns.command == "delete"
    assert ns.entity == "component"
    assert ns.spec == EntityKeySpec("ffmpeg", None)
    assert ns.spec_text == "ffmpeg"
    assert ns.yes is True
    assert ns.force is False


def test_parse_args_delete_force() -> None:
    ns = _parse_ok(["delete", "component", "ffmpeg", "-y", "--force"])
    assert ns.force is True
    assert build_delete_config(ns)["force"] is True


def test_parse_args_rejects_force_for_non_component() -> None:
    assert "--force is only valid" in _parse_err(
        ["delete", "release", "ffmpeg:1.0.0", "--force"]
    )


def test_parse_args_delete_id() -> None:
    ns = _parse_ok(["delete", "component", "42", "-y"])
    assert ns.spec == EntityIdSpec(42)


def test_parse_args_list_release() -> None:
    ns = _parse_ok(["list", "release", "ffmpeg:7.1.1", "--json"])
    assert ns.command == "list"
    assert ns.spec == EntityKeySpec("ffmpeg", "7.1.1")
    assert ns.json is True


def test_parse_args_list_all_components() -> None:
    ns = _parse_ok(["list", "--all", "component"])
    assert ns.command == "list"
    assert ns.entity == "component"
    assert ns.spec is None
    assert ns.spec_text is None
    assert ns.json is False
    assert build_list_config(ns) == {
        "command": "list",
        "entity": "component",
        "json": False,
    }
    json_ns = _parse_ok(["list", "--all", "component", "--json"])
    assert build_list_config(json_ns) == {
        "command": "list",
        "entity": "component",
        "json": True,
    }


def test_parse_args_all_requires_component_entity() -> None:
    assert "--all is only supported for entity 'component'" in _parse_err(
        ["list", "--all", "release"]
    )


def test_parse_args_all_takes_exactly_one_entity() -> None:
    assert "--all takes exactly one entity" in _parse_err(
        ["list", "--all", "component", "ffmpeg"]
    )


def test_parse_args_bare_entity_keyword_is_a_component_name() -> None:
    # Without --all, a bare token is always inferred from its shape, even
    # when it happens to spell an entity keyword like "component".
    ns = _parse_ok(["list", "component"])
    assert ns.entity == "component"
    assert ns.spec == EntityKeySpec("component", None)


def test_parse_args_info_target_and_artifact() -> None:
    ns = _parse_ok(["info", "target", "ffmpeg:7.1.1@windows/amd64"])
    assert ns.spec == EntityKeySpec(
        "ffmpeg", "7.1.1", ("windows", "amd64")
    )
    path = "ffmpeg/7.1.1/windows-amd64/base/bin/ffmpeg.exe.gz"
    art = _parse_ok(["info", "artifact", path])
    assert art.spec == StoragePathSpec(path)


def test_parse_args_info_target_resolve_environment() -> None:
    ns = _parse_ok([
        "info",
        "target",
        "app:1.4.0@windows/amd64",
        "--resolve",
        "windows/amd64#windows_version_major:=11",
    ])
    assert ns.resolve == ResolveEnvironmentArg(
        "windows",
        "amd64",
        (
            RangeConstraintArg("windows_version_major", 11, 11),
        ),
    )
    assert build_info_config(ns)["resolve"] == {
        "os": "windows",
        "arch": "amd64",
        "constraints": [
            {
                "type": "range",
                "name": "windows_version_major",
                "min": 11,
                "max": 11,
            },
        ],
    }


def test_parse_args_rejects_invalid_info_resolve_environment() -> None:
    assert "requires concrete <os>/<arch>" in _parse_err([
        "info", "target", "app:1.4.0@windows/amd64", "--resolve", "windows",
    ])
    assert "exact '=value' clauses" in _parse_err([
        "info",
        "target",
        "app:1.4.0@windows/amd64",
        "--resolve",
        "windows/amd64#windows_major:>=10",
    ])
    assert "--resolve is only valid for target info" in _parse_err([
        "info", "release", "app:1.4.0", "--resolve", "windows/amd64",
    ])


def test_parse_args_rejects_wrong_segments_per_entity() -> None:
    assert "component spec" in _parse_err(
        ["delete", "component", "ffmpeg:7.1.1"]
    )
    assert "release spec" in _parse_err(["list", "release", "ffmpeg"])
    assert "release spec" in _parse_err(
        ["list", "release", "ffmpeg:7.1.1@windows"]
    )
    assert "target spec" in _parse_err(["info", "target", "ffmpeg:7.1.1"])
    assert "target spec" in _parse_err(["delete", "target", "ffmpeg"])


def test_parse_args_accepts_target_any_any() -> None:
    ns = _parse_ok(["delete", "target", "ffmpeg:7.1.1@any/any", "-y"])
    assert ns.spec == EntityKeySpec("ffmpeg", "7.1.1", (None, None))
    # CLI sentinel is `any`; the framed JSON carries null; the DB stores NULL.
    assert build_delete_config(ns) == {
        "command": "delete",
        "entity": "target",
        "component": "ffmpeg",
        "version": "7.1.1",
        "os": None,
        "arch": None,
        "force": False,
    }


def test_build_delete_config_id_and_key() -> None:
    id_ns = _parse_ok(["delete", "component", "42", "-y"])
    assert build_delete_config(id_ns) == {
        "command": "delete",
        "entity": "component",
        "id": 42,
        "force": False,
    }
    key_ns = _parse_ok([
        "delete",
        "target",
        "ffmpeg:7.1.1@windows/amd64#windows_major:>=10",
        "-y",
    ])
    cfg = build_delete_config(key_ns)
    assert cfg["command"] == "delete"
    assert cfg["entity"] == "target"
    assert cfg["component"] == "ffmpeg"
    assert cfg["version"] == "7.1.1"
    assert cfg["os"] == "windows"
    assert cfg["arch"] == "amd64"
    assert cfg["constraints"] == [
        {"type": "range", "name": "windows_major", "min": 10, "max": None},
    ]
    assert cfg["force"] is False


def test_build_list_and_info_config() -> None:
    list_ns = _parse_ok(["list", "release", "ffmpeg:7.1.1", "--json"])
    assert build_list_config(list_ns) == {
        "command": "list",
        "entity": "release",
        "json": True,
        "component": "ffmpeg",
        "version": "7.1.1",
    }
    info_ns = _parse_ok(["info", "artifact", "ffmpeg/7.1.1/file.gz"])
    assert build_info_config(info_ns) == {
        "command": "info",
        "entity": "artifact",
        "json": False,
        "storage_path": "ffmpeg/7.1.1/file.gz",
    }
    info_json = _parse_ok([
        "info", "component", "ffmpeg", "--json",
    ])
    assert build_info_config(info_json)["json"] is True


def test_parse_args_infers_entity_from_one_token_spec() -> None:
    ns = _parse_ok(["list", "ffmpeg"])
    assert ns.entity == "component"
    assert ns.spec == EntityKeySpec("ffmpeg", None)

    ns = _parse_ok(["info", "ffmpeg:7.1.1"])
    assert ns.entity == "release"
    assert ns.spec == EntityKeySpec("ffmpeg", "7.1.1")

    ns = _parse_ok(["delete", "ffmpeg:7.1.1@windows/amd64", "-y"])
    assert ns.entity == "target"
    assert ns.spec == EntityKeySpec("ffmpeg", "7.1.1", ("windows", "amd64"))

    path = "ffmpeg/7.1.1/windows-amd64/base/bin/ffmpeg.exe.gz"
    ns = _parse_ok(["info", path])
    assert ns.entity == "artifact"
    assert ns.spec == StoragePathSpec(path)


def test_parse_args_ambiguous_bare_id_requires_explicit_entity() -> None:
    err = _parse_err(["list", "42"])
    assert "cannot infer entity kind for '42'" in err
    ns = _parse_ok(["list", "component", "42"])
    assert ns.spec == EntityIdSpec(42)


def test_parse_args_ambiguous_single_slash_requires_explicit_entity() -> None:
    err = _parse_err(["list", "a/b"])
    assert "cannot infer entity kind for 'a/b'" in err


def test_parse_args_artifact_shape_rejected_for_list_and_delete() -> None:
    path = "ffmpeg/7.1.1/windows-amd64/base/bin/ffmpeg.exe.gz"
    assert "does not support entity 'artifact'" in _parse_err(["list", path])
    assert "does not support entity 'artifact'" in _parse_err(
        ["delete", path, "-y"]
    )


def test_parse_args_too_many_tokens() -> None:
    assert "too many arguments" in _parse_err(
        ["list", "component", "ffmpeg", "extra"]
    )


def test_parse_args_channel_set() -> None:
    ns = _parse_ok(["channel", "set", "stable", "app:1.4.2"])
    assert ns.command == "channel"
    assert ns.channel_action == "set"
    assert ns.channel == "stable"
    assert ns.target == ChannelTargetArg("app", "1.4.2")
    assert build_channel_config(ns) == {
        "command": "channel",
        "action": "set",
        "channel": "stable",
        "component": "app",
        "version": "1.4.2",
    }


def test_parse_args_channel_set_rejects_missing_colon() -> None:
    assert "must be <component>:<version>" in _parse_err(
        ["channel", "set", "stable", "app"]
    )


def test_parse_args_channel_unset() -> None:
    ns = _parse_ok(["channel", "unset", "stable", "app"])
    assert build_channel_config(ns) == {
        "command": "channel",
        "action": "unset",
        "channel": "stable",
        "component": "app",
    }


def test_parse_args_channel_list() -> None:
    ns = _parse_ok(["channel", "list"])
    assert ns.component is None
    assert build_channel_config(ns) == {
        "command": "channel",
        "action": "list",
        "component": None,
        "json": False,
    }
    scoped_ns = _parse_ok(["channel", "list", "app", "--json"])
    assert build_channel_config(scoped_ns) == {
        "command": "channel",
        "action": "list",
        "component": "app",
        "json": True,
    }


def test_parse_args_channel_info() -> None:
    ns = _parse_ok(["channel", "info", "stable"])
    assert build_channel_config(ns) == {
        "command": "channel",
        "action": "info",
        "channel": "stable",
        "component": None,
        "json": False,
    }
    scoped_ns = _parse_ok(["channel", "info", "stable", "app", "--json"])
    assert build_channel_config(scoped_ns) == {
        "command": "channel",
        "action": "info",
        "channel": "stable",
        "component": "app",
        "json": True,
    }


def test_parse_args_channel_delete() -> None:
    ns = _parse_ok(["channel", "delete", "stable", "-y"])
    assert ns.yes is True
    assert build_channel_config(ns) == {
        "command": "channel",
        "action": "delete",
        "channel": "stable",
    }
    default_ns = _parse_ok(["channel", "delete", "stable"])
    assert default_ns.yes is False


def test_parse_args_channel_requires_action() -> None:
    assert _parse_err(["channel"]) != ""


def test_parse_args_channel_set_requires_positionals() -> None:
    err = _parse_err(["channel", "set", "stable"])
    assert "required" in err.lower()


def test_parse_args_channel_delete_requires_channel() -> None:
    err = _parse_err(["channel", "delete"])
    assert "required" in err.lower()
