"""Release identity on upload: the build is part of the release key."""

import json

from sqlalchemy import select
from sqlalchemy.orm import Session

from admin.config import UploadCommand, parse_command
from admin.ingest import find_releases, ingest, match_release
from cli.args import parse_args
from cli.protocol import build_upload_config
from core.models import Component, Release, Target
from core.parser import to_db_version
from core.version import parse_version


def _upload(session: Session, version: str, os: str = "linux") -> None:
    session.connection()  # ingest needs an active transaction
    argv = [
        "upload", "--component", "ffmpeg", "--version", version,
        "--os", os, "--arch", "amd64", "file.bin",
    ]
    cmd = parse_command(json.dumps(build_upload_config(parse_args(argv))).encode())
    assert isinstance(cmd, UploadCommand)
    ingest(session, cmd, to_db_version(parse_version(cmd.version)), [])


def _component_id(session: Session) -> int:
    return session.scalars(
        select(Component.id).where(Component.name == "ffmpeg")
    ).one()


def _releases(session: Session) -> list[Release]:
    return list(session.scalars(select(Release).order_by(Release.id)))


def test_builds_are_separate_releases(db_session: Session) -> None:
    _upload(db_session, "9.1.0+b1")
    _upload(db_session, "9.1.0+b2")
    _upload(db_session, "9.1.0")
    releases = _releases(db_session)
    assert [r.build for r in releases] == ["b1", "b2", None]
    assert [r.original for r in releases] == ["9.1.0+b1", "9.1.0+b2", "9.1.0"]


def test_reupload_replaces_only_its_own_build(db_session: Session) -> None:
    _upload(db_session, "9.1.0+b1")
    _upload(db_session, "9.1.0+b2")
    _upload(db_session, "9.1.0+b1")
    releases = _releases(db_session)
    assert len(releases) == 2
    counts = {
        r.build: db_session.scalars(
            select(Target).where(Target.release_id == r.id)
        ).all()
        for r in releases
    }
    assert {build: len(targets) for build, targets in counts.items()} == {
        "b1": 1,
        "b2": 1,
    }


def test_match_release_is_strict_about_build(db_session: Session) -> None:
    _upload(db_session, "9.1.0+b1")
    component_id = _component_id(db_session)
    assert match_release(db_session, component_id, "9.1.0+b1") is not None
    assert match_release(db_session, component_id, "9.1.0+b2") is None
    assert match_release(db_session, component_id, "9.1.0") is None


def test_find_releases_without_build_matches_every_build(
    db_session: Session,
) -> None:
    _upload(db_session, "9.1.0+b1")
    _upload(db_session, "9.1.0+b2")
    component_id = _component_id(db_session)
    assert len(find_releases(db_session, component_id, "9.1.0")) == 2
    assert len(find_releases(db_session, component_id, "9.1.0+b2")) == 1
    assert find_releases(db_session, component_id, "9.1.1") == []
