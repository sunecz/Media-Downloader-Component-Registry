"""
Command orchestration for the Component Registry CLI.
"""

import subprocess
import sys
from typing import BinaryIO, cast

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
    if parsed.command != "upload":
        sys.exit("Unsupported command")

    set_quiet(parsed.quiet)

    config = protocol.build_config(parsed)
    header_and_config = protocol.frame_header_and_config(config)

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
        proc = subprocess.Popen(
            [sys.executable, str(entry)],
            stdin=subprocess.PIPE,
            stdout=sys.stdout,
            stderr=sys_stderr,
        )
    else:
        try:
            host, remote_path = ssh_transport.load_server_config(parsed.server)
        except SystemExit as e:
            print(str(e), file=sys.stderr)
            sys.exit(1)

        proc = ssh_transport.run_ssh(host, remote_path)

    if (stdin := proc.stdin) is None:
        sys.exit(1)

    try:
        stdin.write(header_and_config)
        tar_stream.write_tar_stream(cast(BinaryIO, stdin), parsed.inputs)
    except (tar_stream.UnsafePathError, FileNotFoundError) as e:
        print(f"Error: {e}", file=sys.stderr)
        proc.kill()
        sys.exit(1)
    finally:
        stdin.close()

    code = proc.wait()
    if code != 0:
        sys.exit(code)


if __name__ == "__main__":
    main()
