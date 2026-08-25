"""Essential tests for CLI delete confirmation and header-only transport."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest

from cli import main as cli_main
from cli import protocol


def test_confirm_delete_decline_exits_without_opening_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened = {"count": 0}

    def boom(_parsed: object) -> Any:
        opened["count"] += 1
        raise AssertionError("transport must not open after decline")

    def decline(_prompt: str) -> str:
        return "n"

    monkeypatch.setattr(cli_main, "_open_admin_process", boom)
    monkeypatch.setattr("builtins.input", decline)

    with pytest.raises(SystemExit) as exc:
        cli_main.main([
            "delete",
            "component",
            "ffmpeg",
            "--local",
            "--remote-path",
            "/tmp/unused.py",
        ])

    assert exc.value.code == 1
    assert opened["count"] == 0


def test_confirm_delete_yes_flag_skips_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stdin = MagicMock()
    proc = MagicMock()
    proc.stdin = stdin
    proc.wait.return_value = 0

    def open_proc(_parsed: object) -> MagicMock:
        return proc

    def fail_input(_prompt: str) -> str:
        raise AssertionError("input must not be called with -y")

    monkeypatch.setattr(cli_main, "_open_admin_process", open_proc)
    monkeypatch.setattr("builtins.input", fail_input)

    cli_main.main([
        "delete",
        "component",
        "ffmpeg",
        "-y",
        "--local",
        "--remote-path",
        "/tmp/unused.py",
    ])

    stdin.write.assert_called_once()
    stdin.close.assert_called_once()
    proc.wait.assert_called_once()


def test_send_header_only_writes_frame_closes_stdin_and_propagates_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stdin = MagicMock()
    proc = MagicMock()
    proc.stdin = stdin
    proc.wait.return_value = 15

    captured: dict[str, Any] = {}

    def fake_open(parsed: object) -> MagicMock:
        captured["parsed"] = parsed
        return proc

    monkeypatch.setattr(cli_main, "_open_admin_process", fake_open)

    with pytest.raises(SystemExit) as exc:
        cli_main.main([
            "list",
            "component",
            "ffmpeg",
            "--local",
            "--remote-path",
            "/tmp/unused.py",
        ])

    assert exc.value.code == 15
    written = stdin.write.call_args.args[0]
    assert isinstance(written, bytes)
    assert written == protocol.frame_header_and_config(
        protocol.build_list_config(captured["parsed"])
    )
    stdin.close.assert_called_once()
    # No tar payload after the framed config.
    assert stdin.write.call_count == 1


def test_channel_dispatch_writes_frame_and_propagates_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stdin = MagicMock()
    proc = MagicMock()
    proc.stdin = stdin
    proc.wait.return_value = 7

    captured: dict[str, Any] = {}

    def fake_open(parsed: object) -> MagicMock:
        captured["parsed"] = parsed
        return proc

    monkeypatch.setattr(cli_main, "_open_admin_process", fake_open)

    with pytest.raises(SystemExit) as exc:
        cli_main.main([
            "channel", "--local", "--remote-path", "/tmp/unused.py",
            "set", "stable", "app:1.0.0",
        ])

    assert exc.value.code == 7
    written = stdin.write.call_args.args[0]
    assert written == protocol.frame_header_and_config(
        protocol.build_channel_config(captured["parsed"])
    )
    stdin.close.assert_called_once()


def test_channel_delete_decline_exits_without_opening_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened = {"count": 0}

    def boom(_parsed: object) -> Any:
        opened["count"] += 1
        raise AssertionError("transport must not open after decline")

    def decline(_prompt: str) -> str:
        return "n"

    monkeypatch.setattr(cli_main, "_open_admin_process", boom)
    monkeypatch.setattr("builtins.input", decline)

    with pytest.raises(SystemExit) as exc:
        cli_main.main([
            "channel", "--local", "--remote-path", "/tmp/unused.py",
            "delete", "stable",
        ])

    assert exc.value.code == 1
    assert opened["count"] == 0


def test_channel_delete_yes_flag_skips_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stdin = MagicMock()
    proc = MagicMock()
    proc.stdin = stdin
    proc.wait.return_value = 0

    def open_proc(_parsed: object) -> MagicMock:
        return proc

    def fail_input(_prompt: str) -> str:
        raise AssertionError("input must not be called with -y")

    monkeypatch.setattr(cli_main, "_open_admin_process", open_proc)
    monkeypatch.setattr("builtins.input", fail_input)

    cli_main.main([
        "channel", "--local", "--remote-path", "/tmp/unused.py",
        "delete", "stable", "-y",
    ])

    stdin.write.assert_called_once()
    stdin.close.assert_called_once()
    proc.wait.assert_called_once()
