"""Tests for `cr dependency set|unset` against a live Postgres.

Setup goes through the real upload path (CLI args -> protocol config ->
admin parser -> ingest) so the stored dependency rows are exactly what an
upload produces; edits go through CLI args -> admin parser -> run_dependency.
"""

import json
from collections.abc import Iterator
from typing import cast

import pytest
from sqlalchemy import delete, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from admin import main as admin_main
from admin.config import DependencyCommand, UploadCommand, parse_command
from admin.dependency import DependencyResult, run_dependency
from admin.errors import AmbiguousError, NotFoundError, ValidationError
from admin.ingest import ingest
from admin.output import render_dependency_text, render_json
from cli.args import parse_args
from cli.protocol import build_dependency_config, build_upload_config
from core.models import (
    Component,
    Release,
    Target,
    TargetDependency,
    TargetDependencyConstraint,
)
from core.parser import to_db_version
from core.version import parse_version

from .db_factories import (
    Env,
    make_artifact,
    make_component,
    make_release,
    make_target,
    resolve,
)

LINUX = Env(os="linux", arch="amd64", constraints={})


def _upload(
    session: Session,
    *,
    version: str = "1.0.0",
    os: str = "linux",
    arch: str = "amd64",
    deps: tuple[str, ...] = (),
    constraints: tuple[str, ...] = (),
    component: str = "app",
) -> None:
    session.connection()  # ingest needs an active transaction
    argv = [
        "upload", "--component", component, "--version", version,
        "--os", os, "--arch", arch,
    ]
    for dep in deps:
        argv += ["--dependency", dep]
    for constraint in constraints:
        argv += ["--constraint", constraint]
    argv.append("file.bin")
    cmd = parse_command(json.dumps(build_upload_config(parse_args(argv))).encode())
    assert isinstance(cmd, UploadCommand)
    ingest(session, cmd, to_db_version(parse_version(cmd.version)), [])


def _edit_cmd(argv: list[str]) -> DependencyCommand:
    config = build_dependency_config(parse_args(["dependency", *argv]))
    cmd = parse_command(json.dumps(config).encode())
    assert isinstance(cmd, DependencyCommand)
    return cmd


def _edit(session: Session, *argv: str) -> DependencyResult:
    return run_dependency(session, _edit_cmd(list(argv)))


def _ffmpeg(session: Session) -> Component:
    ffmpeg = make_component(session, "ffmpeg")
    for major, minor, patch in ((7, 1, 1), (9, 1, 0)):
        release = make_release(session, ffmpeg, major, minor, patch)
        target = make_target(session, release, os="linux", arch="amd64")
        make_artifact(session, target, f"ffmpeg-{release.original}")
    return ffmpeg


def _picked(session: Session, component: str) -> str:
    rows = cast(
        list[tuple[str, str | None, object]],
        resolve(session, "app", LINUX),
    )
    versions = [row[1] for row in rows if row[0] == component]
    assert len(versions) == 1 and versions[0] is not None
    return versions[0]


def _edges(session: Session) -> list[tuple[int, str | None, str | None, int | None]]:
    """(target_id, os, arch, min_major) of stored edges, in id order."""
    return [
        (row.target_id, row.os, row.arch, row.min_major)
        for row in session.scalars(
            select(TargetDependency).order_by(TargetDependency.id)
        )
    ]


# ------------------------------------------------------------------ set


def test_set_caps_an_open_edge_without_reupload(db_session: Session) -> None:
    _ffmpeg(db_session)
    _upload(db_session, version="0.2.9", deps=("ffmpeg:>=7.0.0",))
    assert _picked(db_session, "ffmpeg") == "9.1.0"

    result = _edit(
        db_session, "set", "app:0.2.9",
        "--dependency", "ffmpeg:>=7.0.0,<=7.2",
    )

    assert (result.added, result.replaced, result.removed) == (0, 1, 0)
    (target,) = result.targets
    (change,) = target.changes
    assert change.kind == "replaced"
    assert change.before == ("ffmpeg:>=7.0.0@any/any",)
    assert change.after == "ffmpeg:>=7.0.0,<=7.2.0@any/any"
    assert _picked(db_session, "ffmpeg") == "7.1.1"


def test_set_replaces_the_whole_edge_dropping_omitted_bounds(
    db_session: Session,
) -> None:
    _ffmpeg(db_session)
    _upload(db_session, deps=("ffmpeg:>=7.0.0",))

    result = _edit(
        db_session, "set", "app:1.0.0", "--dependency", "ffmpeg:<=7.2",
    )

    (change,) = result.targets[0].changes
    assert change.after == "ffmpeg:<=7.2.0@any/any"
    (row,) = db_session.scalars(select(TargetDependency)).all()
    assert row.min_major is None
    assert (row.max_major, row.max_minor) == (7, 2)


def test_set_to_exact_pin_and_back_to_open(db_session: Session) -> None:
    _ffmpeg(db_session)
    _upload(db_session, deps=("ffmpeg",))

    _edit(db_session, "set", "app:1.0.0", "--dependency", "ffmpeg:=7.1.1")
    assert _picked(db_session, "ffmpeg") == "7.1.1"

    _edit(db_session, "set", "app:1.0.0", "--dependency", "ffmpeg")
    assert _picked(db_session, "ffmpeg") == "9.1.0"


def test_set_unchanged_edge_keeps_the_stored_row(db_session: Session) -> None:
    _ffmpeg(db_session)
    _upload(db_session, deps=("ffmpeg:>=7.0.0,<=7.2",))
    (before,) = db_session.scalars(select(TargetDependency)).all()
    before_id = before.id

    result = _edit(
        db_session, "set", "app:1.0.0",
        "--dependency", "ffmpeg:>=7.0.0,<=7.2",
    )

    assert (result.unchanged, result.replaced, result.added) == (1, 0, 0)
    (after,) = db_session.scalars(select(TargetDependency)).all()
    assert after.id == before_id


def test_set_adds_missing_edge_with_scope(db_session: Session) -> None:
    _ffmpeg(db_session)
    _upload(db_session)

    result = _edit(
        db_session, "set", "app:1.0.0",
        "--dependency", "linux@ffmpeg:<=7.2",
    )

    assert (result.added, result.replaced) == (1, 0)
    (change,) = result.targets[0].changes
    assert change.kind == "added"
    assert change.after == "ffmpeg:<=7.2.0@linux/any"
    assert _picked(db_session, "ffmpeg") == "7.1.1"


def test_set_scope_mismatch_adds_instead_of_replacing(
    db_session: Session,
) -> None:
    _ffmpeg(db_session)
    _upload(db_session, deps=("ffmpeg:>=7.0.0",))

    result = _edit(
        db_session, "set", "app:1.0.0",
        "--dependency", "windows@ffmpeg:<=7.2",
    )

    assert (result.added, result.replaced) == (1, 0)
    assert len(_edges(db_session)) == 2


def test_no_add_skips_targets_without_the_edge(db_session: Session) -> None:
    _ffmpeg(db_session)
    _upload(db_session, deps=("ffmpeg:>=7.0.0",))
    _upload(db_session, os="windows", arch="amd64")

    result = _edit(
        db_session, "set", "--no-add", "app:1.0.0",
        "--dependency", "ffmpeg:>=7.0.0,<=7.2",
    )

    assert (result.replaced, result.added, result.skipped) == (1, 0, 1)
    assert len(_edges(db_session)) == 1


def test_no_add_with_no_existing_edge_is_not_found(db_session: Session) -> None:
    _ffmpeg(db_session)
    _upload(db_session)

    with pytest.raises(NotFoundError, match="nothing to change"):
        _edit(
            db_session, "set", "--no-add", "app:1.0.0",
            "--dependency", "ffmpeg:<=7.2",
        )


def test_set_unknown_dependency_component_is_rejected(
    db_session: Session,
) -> None:
    _upload(db_session)
    with pytest.raises(ValidationError, match="does not exist"):
        _edit(db_session, "set", "app:1.0.0", "--dependency", "nope:>=1")


def test_set_matches_edges_by_constraint_set(db_session: Session) -> None:
    make_component(db_session, "plugin")
    _upload(
        db_session,
        deps=(
            "windows@plugin:>=1#windows_version_major:<=9",
            "windows@plugin:>=2#windows_version_major:>=10",
        ),
        os="windows",
    )

    result = _edit(
        db_session, "set", "app:1.0.0@windows/amd64",
        "--dependency", "windows@plugin:>=3#windows_version_major:>=10",
    )

    assert (result.replaced, result.added) == (1, 0)
    rows = db_session.scalars(
        select(TargetDependency).order_by(TargetDependency.id)
    ).all()
    # The <=9 edge is untouched; the >=10 edge was replaced (new row id).
    assert sorted(row.min_major or 0 for row in rows) == [1, 3]
    constraints = db_session.scalars(
        select(TargetDependencyConstraint).order_by(
            TargetDependencyConstraint.id
        )
    ).all()
    assert {(c.min_int, c.max_int) for c in constraints} == {
        (None, 9),
        (10, None),
    }


def test_constraint_edge_not_matched_without_constraint(
    db_session: Session,
) -> None:
    make_component(db_session, "plugin")
    _upload(
        db_session,
        deps=("plugin:>=1#windows_version_major:>=10",),
        os="windows",
    )

    result = _edit(
        db_session, "set", "app:1.0.0@windows/amd64",
        "--dependency", "plugin:>=3",
    )

    assert (result.added, result.replaced) == (1, 0)


# ---------------------------------------------------------------- unset


def test_unset_removes_edge_and_constraint_rows(db_session: Session) -> None:
    make_component(db_session, "plugin")
    _ffmpeg(db_session)
    _upload(
        db_session,
        deps=("ffmpeg:>=7", "plugin:>=1#windows_version_major:>=10"),
    )

    result = _edit(
        db_session, "unset", "app:1.0.0",
        "--dependency", "plugin#windows_version_major:>=10",
    )

    assert result.removed == 1
    assert result.targets[0].changes[0].before == (
        "plugin:>=1.0.0@any/any#windows_version_major:>=10",
    )
    assert len(_edges(db_session)) == 1
    assert db_session.scalars(select(TargetDependencyConstraint)).all() == []
    assert _picked(db_session, "ffmpeg") == "9.1.0"


def test_unset_lets_an_unconstrained_dependency_go(db_session: Session) -> None:
    _ffmpeg(db_session)
    _upload(db_session, deps=("ffmpeg:>=7.0.0",))

    _edit(db_session, "unset", "app:1.0.0", "--dependency", "ffmpeg")

    assert _edges(db_session) == []


def test_unset_without_matching_edge_is_not_found(db_session: Session) -> None:
    _ffmpeg(db_session)
    _upload(db_session, deps=("ffmpeg:>=7.0.0",))

    with pytest.raises(NotFoundError, match="nothing to change"):
        _edit(
            db_session, "unset", "app:1.0.0",
            "--dependency", "windows@ffmpeg",
        )
    assert len(_edges(db_session)) == 1


# --------------------------------------------------------------- scopes


def test_release_scope_edits_every_target(db_session: Session) -> None:
    _ffmpeg(db_session)
    _upload(db_session, deps=("ffmpeg:>=7.0.0",))
    _upload(db_session, os="windows", deps=("ffmpeg:>=7.0.0",))
    _upload(db_session, version="2.0.0", deps=("ffmpeg:>=7.0.0",))

    result = _edit(
        db_session, "set", "app:1.0.0",
        "--dependency", "ffmpeg:>=7.0.0,<=7.2",
    )

    assert len(result.targets) == 2
    assert result.replaced == 2
    capped = db_session.scalars(
        select(TargetDependency).where(TargetDependency.max_major.is_not(None))
    ).all()
    assert len(capped) == 2


def test_component_scope_edits_every_release(db_session: Session) -> None:
    _ffmpeg(db_session)
    for version in ("1.0.0", "1.1.0", "2.0.0"):
        _upload(db_session, version=version, deps=("ffmpeg:>=7.0.0",))
    other = make_component(db_session, "other")
    other_release = make_release(db_session, other, 1, 0, 0)
    other_target = make_target(db_session, other_release, "linux", "amd64")
    ffmpeg = db_session.scalars(
        select(Component).where(Component.name == "ffmpeg")
    ).one()
    db_session.add(TargetDependency(
        target_id=other_target.id, component_id=ffmpeg.id, min_major=7,
    ))
    db_session.flush()

    result = _edit(
        db_session, "set", "app", "--dependency", "ffmpeg:>=7.0.0,<=7.2",
    )

    assert len(result.targets) == 3
    assert result.replaced == 3
    untouched = db_session.scalars(
        select(TargetDependency).where(
            TargetDependency.target_id == other_target.id
        )
    ).one()
    assert untouched.max_major is None


def test_target_scope_by_id_and_natural_key(db_session: Session) -> None:
    _ffmpeg(db_session)
    _upload(db_session, deps=("ffmpeg:>=7.0.0",))
    _upload(db_session, os="windows", deps=("ffmpeg:>=7.0.0",))
    linux = db_session.scalars(
        select(Target)
        .join(Release, Release.id == Target.release_id)
        .join(Component, Component.id == Release.component_id)
        .where(Component.name == "app", Target.os == "linux")
    ).one()

    by_key = _edit(
        db_session, "set", "app:1.0.0@windows/amd64",
        "--dependency", "ffmpeg:<=7.2",
    )
    by_id = _edit(
        db_session, "set", "target", str(linux.id),
        "--dependency", "ffmpeg:<=7.2",
    )

    assert [t.target for t in by_key.targets] == ["app:1.0.0@windows/amd64"]
    assert [t.target_id for t in by_id.targets] == [linux.id]


def test_ambiguous_target_requires_id_or_constraints(
    db_session: Session,
) -> None:
    _ffmpeg(db_session)
    _upload(
        db_session, deps=("ffmpeg:>=7",), constraints=("channel:=alpha",),
    )
    _upload(
        db_session, deps=("ffmpeg:>=7",), constraints=("channel:=beta",),
    )

    with pytest.raises(AmbiguousError, match="Retry with an id"):
        _edit(
            db_session, "set", "app:1.0.0@linux/amd64",
            "--dependency", "ffmpeg:<=7.2",
        )

    result = _edit(
        db_session, "set", "app:1.0.0@linux/amd64#channel:=beta",
        "--dependency", "ffmpeg:<=7.2",
    )
    assert result.replaced == 1


def test_missing_selector_targets_are_not_found(db_session: Session) -> None:
    _ffmpeg(db_session)
    make_component(db_session, "empty")
    with pytest.raises(NotFoundError):
        _edit(db_session, "set", "ghost", "--dependency", "ffmpeg")
    with pytest.raises(NotFoundError):
        _edit(db_session, "set", "ffmpeg:3.0.0", "--dependency", "ffmpeg")
    with pytest.raises(NotFoundError, match="No targets"):
        _edit(db_session, "set", "empty", "--dependency", "ffmpeg")


# --------------------------------------------------------------- output


def test_text_and_json_rendering(db_session: Session) -> None:
    _ffmpeg(db_session)
    _upload(db_session, deps=("ffmpeg:>=7.0.0",))

    result = _edit(
        db_session, "set", "--dry-run", "app:1.0.0",
        "--dependency", "ffmpeg:>=7.0.0,<=7.2",
    )

    text = render_dependency_text(result)
    assert text.splitlines()[0].startswith("app:1.0.0@linux/amd64 (id ")
    assert (
        "  ~ ffmpeg:>=7.0.0@any/any -> ffmpeg:>=7.0.0,<=7.2.0@any/any" in text
    )
    assert text.splitlines()[-1] == (
        "1 target(s): 0 added, 1 replaced, 0 removed, 0 unchanged, "
        "0 skipped [dry run: nothing written]"
    )
    payload = json.loads(render_json(result))
    assert payload["dry_run"] is True
    assert payload["replaced"] == 1
    assert payload["targets"][0]["changes"][0]["kind"] == "replaced"


# ------------------------------------------- transaction handling (main)


@pytest.fixture
def committed_registry(pg_engine: Engine) -> Iterator[Engine]:
    """Real commits against the shared DB; the components are deleted after."""
    names = ("dryrun-app", "dryrun-ffmpeg")
    try:
        with Session(pg_engine) as session, session.begin():
            ffmpeg = make_component(session, "dryrun-ffmpeg")
            for major, minor, patch in ((7, 1, 1), (9, 1, 0)):
                release = make_release(session, ffmpeg, major, minor, patch)
                make_target(session, release, os="linux", arch="amd64")
            _upload(
                session,
                component="dryrun-app",
                deps=("dryrun-ffmpeg:>=7.0.0",),
            )
        yield pg_engine
    finally:
        with Session(pg_engine) as session, session.begin():
            session.execute(delete(Component).where(Component.name.in_(names)))


def _stored_max(engine: Engine) -> int | None:
    with Session(engine) as session:
        return session.scalars(
            select(TargetDependency.max_major)
            .join(Target, Target.id == TargetDependency.target_id)
        ).one()


def test_main_dry_run_rolls_back_and_real_run_commits(
    committed_registry: Engine,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        admin_main, "create_engine_from_env", lambda: committed_registry
    )
    argv = [
        "set", "dryrun-app:1.0.0",
        "--dependency", "dryrun-ffmpeg:>=7.0.0,<=7.2",
    ]

    assert admin_main._run_dependency(  # pyright: ignore[reportPrivateUsage]
        _edit_cmd([*argv, "--dry-run"])
    ) == 0
    out = capsys.readouterr().out
    assert "[dry run: nothing written]" in out
    assert "1 replaced" in out
    assert _stored_max(committed_registry) is None

    assert admin_main._run_dependency(  # pyright: ignore[reportPrivateUsage]
        _edit_cmd(argv)
    ) == 0
    out = capsys.readouterr().out
    assert "dry run" not in out
    assert _stored_max(committed_registry) == 7


def test_main_failed_edit_rolls_back_everything(
    committed_registry: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        admin_main, "create_engine_from_env", lambda: committed_registry
    )
    cmd = _edit_cmd([
        "set", "dryrun-app:1.0.0",
        "--dependency", "dryrun-ffmpeg:<=7.2",
        "--dependency", "windows@does-not-exist:>=1",
    ])

    with pytest.raises(ValidationError, match="does not exist"):
        admin_main._run_dependency(cmd)  # pyright: ignore[reportPrivateUsage]

    assert _stored_max(committed_registry) is None
