"""
Orchestrate the admin backend.

Reads a framed protocol stream from stdin, processes the upload, and exits
with a meaningful exit code. Intended to be invoked via SSH:

    ssh <host> /opt/cr/admin/entrypoint.py

Exit codes:

0   Success.
1   Unexpected internal error.
10  Protocol error (malformed stdin stream).
11  Validation error (bad component name, version, unsafe path, ...).
12  Storage error (filesystem failure).
13  Database error (DB insert failure).
"""

import os
import sys
import tarfile
import tempfile
from pathlib import Path

from sqlalchemy.orm import Session

from admin.config import parse_config
from admin.errors import AdminError
from admin.ingest import create_engine_from_env, ingest
from admin.protocol import read_protocol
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
    Run the complete upload pipeline.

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
    config = parse_config(config_bytes)

    validate_component_name(config.component)
    validate_target(config.target.os, config.target.arch)
    validate_base_install_path(config.base_install_path)
    validate_filename(config.filename)
    version_info = validate_version(config.version)
    db_version = to_db_version(version_info)

    # 3. Extract the tar stream into a temporary directory.
    #    Python 3.14 uses 'data' filter by default, stripping absolute
    #    paths, '..' traversal, and special file types.
    storage_base = Path(os.environ.get("STORAGE_PATH", _DEFAULT_STORAGE_PATH))

    rel_suffix = target_storage_relative_suffix(config)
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
        staged = prepare_artifacts(tmp_dir, config, storage_base)

    # 5. Database transaction.
    #    The session is committed; on failure the transaction rolls back
    #    automatically and we clean up the staging files / empty dirs.
    try:
        engine = create_engine_from_env()
        with Session(engine) as session, session.begin():
            ingest(session, config, db_version, staged)
        # session.begin()'s context manager commits here on clean exit.
    except Exception:
        rollback_artifacts(staged, target_dir, storage_base)
        raise

    # 6. Commit file placement: rename staging files to final paths and
    #    remove any orphaned artifacts / empty dirs from previous uploads.
    commit_artifacts(staged, target_dir, storage_base)

    print(
        f"ok: {config.component} {config.version} "
        f"({platform_path_segment(config.target.os)}/"
        f"{platform_path_segment(config.target.arch)}) - "
        f"{len(staged)} artifact(s) ingested",
        file=sys.stderr,
    )
    return 0
