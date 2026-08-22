"""
SSH subprocess: load server config and pipe the protocol stream to remote executor.
"""

import subprocess
import sys
import tomllib
from pathlib import Path

from cli.main import is_quiet

CONFIG_PATH = Path.home() / ".config" / "cr" / "config.toml"


def load_server_config(server_alias: str | None) -> tuple[str, str]:
    """
    Load host and remote path for the given server alias from `~/.config/cr/config.toml`.
    Returns `(host, path)`. If `server_alias` is `None`, use the default server.
    """
    if not CONFIG_PATH.exists():
        raise SystemExit("Config not found: " + str(CONFIG_PATH))

    with open(CONFIG_PATH, "rb") as f:
        data = tomllib.load(f)

    servers = data.get("servers")
    if not servers:
        raise SystemExit("No [servers] section in " + str(CONFIG_PATH))

    if server_alias is None:
        default = data.get("default")
        if default is not None:
            server_alias = default
        else:
            # Use first server as default
            server_alias = next(iter(servers))

    server = servers.get(server_alias)
    if not server:
        raise SystemExit(f"Server {server_alias!r} not found in config")

    host = server.get("host")
    path = server.get("path", "/opt/cr/admin/entrypoint.py")

    if not host:
        raise SystemExit(f"Server {server_alias!r} has no 'host' in config")

    return (str(host), str(path))


def run_ssh(host: str, remote_path: str) -> subprocess.Popen[bytes]:
    """
    Start `ssh <host> <remote_path>`. Return `(process, stdin)` so the caller can
    write the protocol stream and then close `stdin`. Caller should `proc.wait()`
    and `sys.exit(proc.returncode)`. Remote `stderr` is forwarded to local `stderr`
    unless the CLI is in quiet mode.
    """
    cmd = ["ssh", host, remote_path]
    ssh_stderr = subprocess.DEVNULL if is_quiet() else sys.stderr
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=sys.stdout,
        stderr=ssh_stderr,
    )
    return proc
