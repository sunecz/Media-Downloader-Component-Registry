"""CLI parsing, protocol config, admin config validation and confirmation
prompts for `cr dependency set|unset`. No database needed."""

import contextlib
import io
import json
from typing import Any
from unittest.mock import MagicMock

import pytest

from admin.config import DependencyCommand, parse_command
from admin.errors import ValidationError
from cli import main as cli_main
from cli.args import (
    EntityIdSpec,
    EntityKeySpec,
    ExactDependencyArg,
    RangeConstraintArg,
    RangeDependencyArg,
    parse_args,
    parse_dependency_key,
)
from cli.protocol import build_dependency_config


def _config(argv: list[str]) -> dict[str, Any]:
    return build_dependency_config(parse_args(argv))


def _command(**body: Any) -> DependencyCommand:
    payload: dict[str, Any] = {"command": "dependency"}
    payload.update(body)
    parsed = parse_command(json.dumps(payload).encode())
    assert isinstance(parsed, DependencyCommand)
    return parsed


def _parse_fails(argv: list[str]) -> str:
    err = io.StringIO()
    with contextlib.redirect_stderr(err), pytest.raises(SystemExit) as exc:
        parse_args(argv)
    assert exc.value.code == 2
    return err.getvalue()


# --------------------------------------------------------------- argparse


def test_set_infers_release_and_parses_range() -> None:
    ns = parse_args([
        "dependency", "set", "app:0.2.9-dev.26.alpha.3",
        "--dependency", "ffmpeg:>=7.0.0,<=7.2",
    ])
    assert ns.command == "dependency"
    assert ns.dependency_action == "set"
    assert ns.entity == "release"
    assert ns.spec == EntityKeySpec("app", "0.2.9-dev.26.alpha.3")
    assert ns.dependency == [
        RangeDependencyArg("ffmpeg", "7.0.0", "7.2", None, None)
    ]
    assert not ns.dry_run and not ns.no_add and not ns.yes


def test_set_infers_target_and_component() -> None:
    target = parse_args([
        "dependency", "set", "app:1.0.0@linux/amd64",
        "--dependency", "ffmpeg",
    ])
    assert target.entity == "target"
    component = parse_args([
        "dependency", "set", "app", "--dependency", "ffmpeg",
    ])
    assert component.entity == "component"


def test_set_accepts_explicit_entity_with_numeric_id() -> None:
    ns = parse_args([
        "dependency", "set", "target", "42", "--dependency", "ffmpeg",
    ])
    assert ns.entity == "target"
    assert ns.spec == EntityIdSpec(42)


def test_set_bare_id_needs_explicit_entity() -> None:
    assert "cannot infer entity kind" in _parse_fails(
        ["dependency", "set", "42", "--dependency", "ffmpeg"]
    )


def test_set_rejects_artifact_entity() -> None:
    assert "invalid entity choice" in _parse_fails([
        "dependency", "set", "artifact", "x/y/z", "--dependency", "ffmpeg",
    ])


def test_dependency_flag_is_required() -> None:
    assert "--dependency" in _parse_fails(["dependency", "set", "app:1.0.0"])
    assert "--dependency" in _parse_fails(["dependency", "unset", "app:1.0.0"])


def test_set_flags_and_transport_options() -> None:
    ns = parse_args([
        "dependency", "set", "app:1.0.0", "--dry-run", "--no-add", "-y",
        "--json", "--local", "--remote-path", "/tmp/entry.sh",
        "--dependency", "windows/amd64@ffmpeg:=7.1.1",
    ])
    assert ns.dry_run and ns.no_add and ns.yes and ns.json and ns.local
    assert ns.dependency == [
        ExactDependencyArg("ffmpeg", "7.1.1", None, "windows", "amd64")
    ]


def test_transport_flags_accepted_before_or_after_the_action() -> None:
    before = parse_args([
        "dependency", "--local", "--remote-path", "/tmp/e.sh", "-q",
        "set", "app:1.0.0", "--dependency", "ffmpeg",
    ])
    after = parse_args([
        "dependency", "set", "app:1.0.0", "--dependency", "ffmpeg",
        "--local", "--remote-path", "/tmp/e.sh", "-q",
    ])
    for ns in (before, after):
        assert ns.local and ns.quiet
        assert str(ns.remote_path) == "/tmp/e.sh"
    plain = parse_args(["dependency", "set", "app:1.0.0", "--dependency", "ffmpeg"])
    assert not plain.local and not plain.quiet and plain.server is None


def test_unset_has_no_no_add_flag() -> None:
    assert "--no-add" in _parse_fails([
        "dependency", "unset", "app:1.0.0", "--no-add",
        "--dependency", "ffmpeg",
    ])


def test_dependency_key_accepts_scope_and_constraints() -> None:
    key = parse_dependency_key("windows@plugin#windows_version_major:<=9")
    assert key == ExactDependencyArg(
        "plugin",
        None,
        None,
        "windows",
        None,
        (RangeConstraintArg("windows_version_major", None, 9),),
    )


@pytest.mark.parametrize("value", ["ffmpeg:>=7", "ffmpeg:=7.1.1", "ffmpeg:<=7"])
def test_dependency_key_rejects_version_clauses(value: str) -> None:
    import argparse

    with pytest.raises(argparse.ArgumentTypeError, match="version clauses"):
        parse_dependency_key(value)


def test_unset_rejects_version_clause_through_parse_args() -> None:
    assert "version clauses" in _parse_fails([
        "dependency", "unset", "app:1.0.0", "--dependency", "ffmpeg:>=7",
    ])


def test_dependency_requires_action() -> None:
    _parse_fails(["dependency"])


# ------------------------------------------------------------- protocol


def test_set_config_shape() -> None:
    config = _config([
        "dependency", "set", "app:0.2.9", "--dry-run",
        "--dependency", "ffmpeg:>=7.0.0,<=7.2",
        "--dependency", "windows@plugin#windows_version_major:>=10",
    ])
    assert config == {
        "command": "dependency",
        "action": "set",
        "entity": "release",
        "component": "app",
        "version": "0.2.9",
        "dependencies": [
            {"component": "ffmpeg", "min": "7.0.0", "max": "7.2"},
            {
                "component": "plugin",
                "os": "windows",
                "arch": None,
                "constraints": [
                    {
                        "type": "range",
                        "name": "windows_version_major",
                        "min": 10,
                        "max": None,
                    }
                ],
            },
        ],
        "dry_run": True,
        "json": False,
        "no_add": False,
    }


def test_unset_config_has_identity_only_and_no_no_add() -> None:
    config = _config([
        "dependency", "unset", "target", "7", "--dependency", "ffmpeg",
    ])
    assert config == {
        "command": "dependency",
        "action": "unset",
        "entity": "target",
        "id": 7,
        "dependencies": [{"component": "ffmpeg"}],
        "dry_run": False,
        "json": False,
    }


def test_target_config_carries_platform() -> None:
    config = _config([
        "dependency", "set", "app:1.0.0@linux/amd64",
        "--dependency", "ffmpeg",
    ])
    assert config["entity"] == "target"
    assert (config["os"], config["arch"]) == ("linux", "amd64")


def test_config_round_trips_through_admin_parser() -> None:
    cmd = parse_command(json.dumps(_config([
        "dependency", "set", "--no-add", "app:0.2.9",
        "--dependency", "ffmpeg:>=7.0.0,<=7.2",
    ])).encode())
    assert isinstance(cmd, DependencyCommand)
    assert cmd.action == "set" and cmd.entity == "release"
    assert cmd.no_add
    assert [(d.component, d.min, d.max) for d in cmd.dependencies] == [
        ("ffmpeg", "7.0.0", "7.2")
    ]


# ------------------------------------------------ admin config validation


def test_admin_requires_dependencies() -> None:
    with pytest.raises(ValidationError, match="at least one dependency"):
        _command(action="set", entity="release", component="app", version="1")


def test_admin_unset_rejects_version_bounds() -> None:
    with pytest.raises(ValidationError, match="identity"):
        _command(
            action="unset",
            entity="release",
            component="app",
            version="1.0.0",
            dependencies=[{"component": "ffmpeg", "min": "7.0.0"}],
        )
    with pytest.raises(ValidationError, match="identity"):
        _command(
            action="unset",
            entity="release",
            component="app",
            version="1.0.0",
            dependencies=[{"component": "ffmpeg", "version": "7.1.1"}],
        )


def test_admin_unset_rejects_no_add() -> None:
    with pytest.raises(ValidationError, match="--no-add"):
        _command(
            action="unset",
            entity="release",
            component="app",
            version="1.0.0",
            no_add=True,
            dependencies=[{"component": "ffmpeg"}],
        )


def test_admin_rejects_duplicate_edge_identity() -> None:
    with pytest.raises(ValidationError, match="duplicate edge"):
        _command(
            action="set",
            entity="release",
            component="app",
            version="1.0.0",
            dependencies=[
                {"component": "ffmpeg", "min": "7"},
                {"component": "ffmpeg", "max": "8"},
            ],
        )


def test_admin_allows_same_component_with_different_scope() -> None:
    cmd = _command(
        action="set",
        entity="release",
        component="app",
        version="1.0.0",
        dependencies=[
            {"component": "ffmpeg", "os": "linux", "arch": None, "min": "7"},
            {"component": "ffmpeg", "os": "windows", "arch": None, "min": "7"},
        ],
    )
    assert len(cmd.dependencies) == 2


def test_admin_validates_selector_and_bounds() -> None:
    with pytest.raises(ValidationError, match="release lookup requires"):
        _command(
            action="set",
            entity="release",
            component="app",
            dependencies=[{"component": "ffmpeg"}],
        )
    with pytest.raises(ValidationError, match="greater than max"):
        _command(
            action="set",
            entity="release",
            component="app",
            version="1.0.0",
            dependencies=[{"component": "ffmpeg", "min": "8", "max": "7"}],
        )
    with pytest.raises(ValidationError):
        _command(
            action="set",
            entity="artifact",
            component="app",
            dependencies=[{"component": "ffmpeg"}],
        )


# --------------------------------------------------------- confirmation


def _stub_transport(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    stdin = MagicMock()
    proc = MagicMock()
    proc.stdin = stdin
    proc.wait.return_value = 0

    def open_proc(_parsed: object) -> MagicMock:
        return proc

    monkeypatch.setattr(cli_main, "_open_admin_process", open_proc)
    return stdin


def _run(args: list[str]) -> None:
    cli_main.main([
        "dependency", *args, "--local", "--remote-path", "/tmp/unused.sh",
    ])


def test_release_scope_prompts_and_decline_does_not_connect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(_parsed: object) -> Any:
        raise AssertionError("transport must not open after decline")

    monkeypatch.setattr(cli_main, "_open_admin_process", boom)
    prompts: list[str] = []

    def decline(prompt: str) -> str:
        prompts.append(prompt)
        return "n"

    monkeypatch.setattr("builtins.input", decline)
    with pytest.raises(SystemExit) as exc:
        _run(["set", "app:1.0.0", "--dependency", "ffmpeg:>=7"])
    assert exc.value.code == 1
    assert len(prompts) == 1
    assert "release app:1.0.0" in prompts[0]


def test_component_scope_prompt_accepts_yes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stdin = _stub_transport(monkeypatch)

    def accept(_prompt: str) -> str:
        return "y"

    monkeypatch.setattr("builtins.input", accept)
    _run(["unset", "app", "--dependency", "ffmpeg"])
    stdin.write.assert_called_once()
    stdin.close.assert_called_once()


@pytest.mark.parametrize(
    "args",
    [
        ["set", "app:1.0.0@linux/amd64", "--dependency", "ffmpeg"],
        ["set", "app:1.0.0", "-y", "--dependency", "ffmpeg"],
        ["set", "app:1.0.0", "--dry-run", "--dependency", "ffmpeg"],
        ["unset", "app", "--dry-run", "--dependency", "ffmpeg"],
    ],
)
def test_no_prompt_for_target_yes_or_dry_run(
    monkeypatch: pytest.MonkeyPatch,
    args: list[str],
) -> None:
    stdin = _stub_transport(monkeypatch)

    def fail_input(_prompt: str) -> str:
        raise AssertionError("must not prompt")

    monkeypatch.setattr("builtins.input", fail_input)
    _run(args)
    stdin.write.assert_called_once()
