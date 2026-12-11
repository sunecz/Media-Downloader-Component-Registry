"""
Orchestrate the admin backend.

Reads a framed protocol stream from stdin, processes the command, and exits
with a meaningful exit code. Intended to be invoked via SSH:

    ssh <host> /opt/cr/admin/entrypoint.sh

Exit codes:

0   Success.
1   Unexpected internal error.
10  Protocol error (malformed stdin stream).
11  Validation error (bad component name, version, unsafe path, ...).
12  Storage error (filesystem failure).
13  Database error (DB insert failure).
14  Not found (no row matches the given id or natural key).
15  Ambiguous target lookup (multiple rows match the natural key).
"""

from typing import BinaryIO
import os
import sys
import tarfile
import tempfile
from pathlib import Path

from sqlalchemy.orm import Session

from admin.channel import (
    ChannelInfoResult,
    ChannelListResult,
    delete_channel,
    info_channel,
    list_channels,
    set_channel,
    unset_channel,
)
from admin.config import (
    ChannelCommand,
    DeleteCommand,
    DependencyCommand,
    InfoCommand,
    ListCommand,
    UploadCommand,
    parse_command,
)
from admin.delete import delete, remove_storage
from admin.dependency import run_dependency
from admin.errors import AdminError
from admin.ingest import create_engine_from_env, ingest
from admin.output import (
    render_channel_confirmation,
    render_channel_delete_text,
    render_channel_text,
    render_delete_text,
    render_dependency_text,
    render_json,
    render_text,
)
from admin.protocol import read_protocol
from admin.query import InfoResult, ListResult, run_info, run_list
from admin.storage import (
    commit_artifacts,
    platform_path_segment,
    prepare_artifacts,
    rollback_artifacts,
    target_storage_dir,
    target_storage_relative_suffix,
)
from admin.validate import (
    validate_base_install_path,
    validate_component_name,
    validate_filename,
    validate_has_artifacts,
    validate_target,
    validate_version,
)
from core.parser import to_db_version

_DEFAULT_STORAGE_PATH = "/var/lib/cr/storage"


def run() -> int:
    """
    Run the admin backend for one framed protocol request.

    Returns an integer exit code (`0` = success).
    """
    try:
        return _run()
    except AdminError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return exc.exit_code
    except Exception as exc:  # noqa: BLE001
        print(f"internal error: {exc}", file=sys.stderr)
        return 1


def _run() -> int:
    # 1. Read the framed protocol from stdin.
    config_bytes, stream = read_protocol(sys.stdin.buffer)

    # 2. Parse and validate the JSON configuration.
    cmd = parse_command(config_bytes)

    match cmd:
        case UploadCommand():
            return _run_upload(cmd, stream)
        case DeleteCommand():
            return _run_delete(cmd)
        case ListCommand():
            return _run_list(cmd)
        case InfoCommand():
            return _run_info(cmd)
        case ChannelCommand():
            return _run_channel(cmd)
        case DependencyCommand():
            return _run_dependency(cmd)


def _storage_base() -> Path:
    return Path(os.environ.get("STORAGE_PATH", _DEFAULT_STORAGE_PATH))


def _run_upload(cmd: UploadCommand, stream: BinaryIO) -> int:
    validate_component_name(cmd.component)
    validate_target(cmd.target.os, cmd.target.arch)
    validate_base_install_path(cmd.base_install_path)
    validate_filename(cmd.filename)
    version_info = validate_version(cmd.version)
    db_version = to_db_version(version_info)

    # 3. Extract the tar stream into a temporary directory.
    #    Python 3.14 uses 'data' filter by default, stripping absolute
    #    paths, '..' traversal, and special file types.
    storage_base = _storage_base()

    rel_suffix = target_storage_relative_suffix(
        cmd.component,
        cmd.canonical_version,
        cmd.target.os,
        cmd.target.arch,
        cmd.target.constraints,
    )
    target_dir = target_storage_dir(storage_base, rel_suffix)
    staged = []

    with tempfile.TemporaryDirectory(prefix="cr-admin-") as _tmp:
        tmp_dir = Path(_tmp)

        with tarfile.open(fileobj=stream, mode="r|") as tar:
            tar.extractall(path=tmp_dir, filter="data")

        validate_has_artifacts(tmp_dir)

        # 4. Stage artifacts: single-pass compress + hash.
        #    Files are written to temporary names inside the storage dir.
        #    prepare_artifacts cleans up its own partial staging on failure.
        staged = prepare_artifacts(tmp_dir, cmd, storage_base)

    # 5. Database transaction.
    #    The session is committed; on failure the transaction rolls back
    #    automatically and we clean up the staging files / empty dirs.
    try:
        engine = create_engine_from_env()
        with Session(engine) as session, session.begin():
            ingest(session, cmd, db_version, staged)
        # session.begin()'s context manager commits here on clean exit.
    except Exception:
        rollback_artifacts(staged, target_dir, storage_base)
        raise

    # 6. Commit file placement: rename staging files to final paths and
    #    remove any orphaned artifacts / empty dirs from previous uploads.
    commit_artifacts(staged, target_dir, storage_base)

    print(
        f"ok: {cmd.component} {cmd.version} "
        f"({platform_path_segment(cmd.target.os)}/"
        f"{platform_path_segment(cmd.target.arch)}) - "
        f"{len(staged)} artifact(s) ingested",
        file=sys.stderr,
    )
    return 0


def _run_delete(cmd: DeleteCommand) -> int:
    storage_base = _storage_base()
    engine = create_engine_from_env()
    with Session(engine) as session:
        with session.begin():
            summary, path = delete(session, storage_base, cmd)
        remove_storage(path, storage_base)
    print(render_delete_text(summary))
    return 0


def _render_query_result(result: ListResult | InfoResult, as_json: bool) -> int:
    rendered = render_json(result) if as_json else render_text(result)
    if rendered:
        print(rendered)
    return 0


def _run_list(cmd: ListCommand) -> int:
    engine = create_engine_from_env()
    with Session(engine) as session, session.begin():
        result = run_list(session, cmd)
    return _render_query_result(result, cmd.json)


def _run_info(cmd: InfoCommand) -> int:
    engine = create_engine_from_env()
    with Session(engine) as session, session.begin():
        result = run_info(session, cmd)
    return _render_query_result(result, cmd.json)


def _render_channel_result(
    result: ChannelListResult | ChannelInfoResult, as_json: bool
) -> int:
    rendered = render_json(result) if as_json else render_channel_text(result)
    if rendered:
        print(rendered)
    return 0


def _run_channel(cmd: ChannelCommand) -> int:
    engine = create_engine_from_env()
    with Session(engine) as session, session.begin():
        match cmd.action:
            case "set":
                print(render_channel_confirmation("set", set_channel(session, cmd)))
                return 0
            case "unset":
                print(render_channel_confirmation("unset", unset_channel(session, cmd)))
                return 0
            case "list":
                return _render_channel_result(list_channels(session, cmd), cmd.json)
            case "info":
                return _render_channel_result(info_channel(session, cmd), cmd.json)
            case "delete":
                print(render_channel_delete_text(delete_channel(session, cmd)))
                return 0


def _run_dependency(cmd: DependencyCommand) -> int:
    engine = create_engine_from_env()
    with Session(engine) as session:
        # Dry run: apply, render, then roll back.
        transaction = session.begin()
        try:
            result = run_dependency(session, cmd)
        except BaseException:
            transaction.rollback()
            raise
        if cmd.dry_run:
            transaction.rollback()
        else:
            transaction.commit()
    rendered = render_json(result) if cmd.json else render_dependency_text(result)
    print(rendered)
    return 0
