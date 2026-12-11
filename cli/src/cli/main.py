"""
Command orchestration for the Component Registry CLI.
"""

import argparse
import subprocess
import sys
from collections.abc import Callable
from typing import Any, BinaryIO, cast

from cli import args, protocol

_quiet = False


def is_quiet() -> bool:
    return _quiet


def set_quiet(value: bool) -> None:
    global _quiet
    _quiet = value


def print_progress(message: str) -> None:
    if not _quiet:
        print(message, file=sys.stderr)


from cli import ssh_transport, tar_stream  # noqa: E402


def main(argv: list[str] | None = None) -> None:
    """Parse arguments, build protocol stream, and send via SSH or local entrypoint."""
    parsed = args.parse_args(argv)
    dispatch: dict[str, Callable[[argparse.Namespace], None]] = {
        "upload": _run_upload,
        "delete": _run_delete,
        "list": _run_list,
        "info": _run_info,
        "channel": _run_channel,
        "dependency": _run_dependency,
    }
    dispatch[parsed.command](parsed)


def _open_admin_process(parsed: argparse.Namespace) -> subprocess.Popen[bytes]:
    set_quiet(parsed.quiet)
    sys_stderr = subprocess.DEVNULL if is_quiet() else sys.stderr

    if parsed.local:
        entry = parsed.remote_path
        assert entry is not None
        if not entry.is_file():
            print(
                f"Error: entrypoint not found or not a file: {entry}",
                file=sys.stderr,
            )
            sys.exit(1)
        return subprocess.Popen(
            [str(entry)],
            stdin=subprocess.PIPE,
            stdout=sys.stdout,
            stderr=sys_stderr,
        )

    try:
        host, remote_path = ssh_transport.load_server_config(parsed.server)
    except SystemExit as e:
        print(str(e), file=sys.stderr)
        sys.exit(1)

    return ssh_transport.run_ssh(host, remote_path)


def _wait_process(proc: subprocess.Popen[bytes]) -> None:
    code = proc.wait()
    if code != 0:
        sys.exit(code)


def _send_framed(
    parsed: argparse.Namespace,
    config: dict[str, Any],
    write_body: Callable[[BinaryIO], None] | None = None,
) -> None:
    header_and_config = protocol.frame_header_and_config(config)
    proc = _open_admin_process(parsed)
    if (stdin := proc.stdin) is None:
        sys.exit(1)
    try:
        stdin.write(header_and_config)
        if write_body is not None:
            write_body(cast(BinaryIO, stdin))
    except (tar_stream.UnsafePathError, FileNotFoundError) as e:
        print(f"Error: {e}", file=sys.stderr)
        proc.kill()
        sys.exit(1)
    finally:
        stdin.close()
    _wait_process(proc)


def _run_upload(parsed: argparse.Namespace) -> None:
    def write_tar(stdin: BinaryIO) -> None:
        tar_stream.write_tar_stream(stdin, parsed.inputs)

    _send_framed(parsed, protocol.build_upload_config(parsed), write_tar)


def _confirm_delete(parsed: argparse.Namespace) -> None:
    if parsed.yes:
        return
    reply = input(f"Delete {parsed.entity} {parsed.spec_text}? [y/N] ")
    if reply.strip().lower() not in {"y", "yes"}:
        sys.exit(1)


def _run_delete(parsed: argparse.Namespace) -> None:
    _confirm_delete(parsed)
    _send_framed(parsed, protocol.build_delete_config(parsed))


def _run_list(parsed: argparse.Namespace) -> None:
    _send_framed(parsed, protocol.build_list_config(parsed))


def _run_info(parsed: argparse.Namespace) -> None:
    _send_framed(parsed, protocol.build_info_config(parsed))


def _confirm_channel_delete(parsed: argparse.Namespace) -> None:
    if parsed.yes:
        return
    reply = input(
        f"Delete channel {parsed.channel!r} and all its pointers? [y/N] "
    )
    if reply.strip().lower() not in {"y", "yes"}:
        sys.exit(1)


def _run_channel(parsed: argparse.Namespace) -> None:
    if parsed.channel_action == "delete":
        _confirm_channel_delete(parsed)
    _send_framed(parsed, protocol.build_channel_config(parsed))


def _confirm_dependency_edit(parsed: argparse.Namespace) -> None:
    # Only multi-target edits are confirmed.
    if parsed.yes or parsed.dry_run or parsed.entity == "target":
        return
    reply = input(
        f"{parsed.dependency_action.capitalize()} dependencies on every "
        f"target of {parsed.entity} {parsed.spec_text}? "
        "(--dry-run previews) [y/N] "
    )
    if reply.strip().lower() not in {"y", "yes"}:
        sys.exit(1)


def _run_dependency(parsed: argparse.Namespace) -> None:
    _confirm_dependency_edit(parsed)
    _send_framed(parsed, protocol.build_dependency_config(parsed))


if __name__ == "__main__":
    main()
