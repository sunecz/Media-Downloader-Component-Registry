"""
Insert component, release, target and artifacts atomically.

All work is performed inside a single SQLAlchemy session that the caller is
responsible for committing. If the caller rolls back (or the commit raises),
no rows are written.

The caller must ensure that all storage artifacts have been STAGED (but not
yet renamed to their final paths) before calling `ingest`, and must
call `commit_artifacts` only after a successful commit.
"""

import os
from typing import Any

from sqlalchemy import (
    ColumnElement,
    and_,
    create_engine,
    delete,
    func,
    literal,
    or_,
    select,
)
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from admin.config import (
    ConstraintConfig,
    DependencyConfig,
    RangeConstraintConfig,
    StrConstraintConfig,
    UploadCommand,
)
from admin.errors import DatabaseError, ValidationError
from admin.storage import StagedArtifact
from core.models import (
    Artifact,
    Component,
    Release,
    Target,
    TargetConstraint,
    TargetDependency,
    TargetDependencyConstraint,
)
from core.parser import DatabaseVersionInfo, to_db_version
from core.version import parse_version

# ---------------------------------------------------------------------------
# Engine factory
# ---------------------------------------------------------------------------


def create_engine_from_env() -> Engine:
    """
    Create a synchronous SQLAlchemy engine from environment variables.

    Reads `DATABASE_URL` directly, or constructs the DSN from the individual
    `POSTGRES_*` variables used by the Docker Compose setup.

    Raises `DatabaseError` if neither is set.
    """
    url = os.environ.get("DATABASE_URL")

    if not url:
        raise DatabaseError("DATABASE_URL is not set")

    url = url.replace("postgresql://", "postgresql+psycopg://")

    try:
        return create_engine(url)
    except Exception as exc:
        raise DatabaseError(
            f"Failed to create database engine: {exc}"
        ) from exc


# ---------------------------------------------------------------------------
# Constraint helpers
# ---------------------------------------------------------------------------

def _constraint_columns(constraint: ConstraintConfig) -> dict[str, Any]:
    """Map a constraint config to shared constraint value columns."""
    match constraint:
        case StrConstraintConfig(name=name, value=value):
            return {
                "kind": name,
                "min_int": None,
                "max_int": None,
                "value_str": value,
            }
        case RangeConstraintConfig(name=name, min=min, max=max):
            return {
                "kind": name,
                "min_int": min,
                "max_int": max,
                "value_str": None,
            }


def _insert_constraint(
    session: Session,
    target_id: int,
    constraint: ConstraintConfig,
) -> None:
    """Insert a single `TargetConstraint` row."""
    db_constraint = TargetConstraint(
        target_id=target_id,
        **_constraint_columns(constraint),
    )

    session.add(db_constraint)


def _insert_dependency_constraint(
    session: Session,
    target_dependency_id: int,
    constraint: ConstraintConfig,
) -> None:
    """Insert a single `TargetDependencyConstraint` row."""
    session.add(TargetDependencyConstraint(
        target_dependency_id=target_dependency_id,
        **_constraint_columns(constraint),
    ))


def _constraint_match_predicate(c: ConstraintConfig) -> ColumnElement[bool]:
    """SQL predicate for one exact constraint row match."""
    match c:
        case StrConstraintConfig(name=name, value=value):
            return and_(
                TargetConstraint.kind == name,
                TargetConstraint.min_int.is_(None),
                TargetConstraint.max_int.is_(None),
                TargetConstraint.value_str == value,
            )
        case RangeConstraintConfig(name=name, min=min, max=max):
            return and_(
                TargetConstraint.kind == name,
                TargetConstraint.min_int == min,
                TargetConstraint.max_int == max,
                TargetConstraint.value_str.is_(None),
            )


def _constraint_set_match_filters(
    constraints: list[ConstraintConfig],
) -> tuple[ColumnElement[bool], ColumnElement[bool]]:
    """
    Correlated predicates on `Target` for exact constraint-set equality.

    Returns `(no_unmatched_row, count_equals_expected)`.
    """
    expected_count = len(constraints)
    expected_match = (
        or_(*(_constraint_match_predicate(c) for c in constraints))
        if constraints
        else literal(False)
    )

    mismatch_exists = (
        select(1)
        .where(
            TargetConstraint.target_id == Target.id,
            ~expected_match,
        )
    )

    row_count = (
        select(func.count())
        .select_from(TargetConstraint)
        .where(TargetConstraint.target_id == Target.id)
        .scalar_subquery()
    )
    return ~mismatch_exists.exists(), row_count == expected_count


def _delete_targets_with_matching_constraint_set(
    session: Session,
    release_id: int,
    os: str | None,
    arch: str | None,
    constraints: list[ConstraintConfig],
) -> None:
    """
    Delete targets whose constraint set exactly equals the incoming set.

    Set equality is enforced purely in SQL:
    - every existing row must match one expected constraint
    - and row count must equal expected count
    """
    no_mismatch, count_ok = _constraint_set_match_filters(constraints)
    session.execute(
        delete(Target)
        .where(
            Target.release_id == release_id,
            Target.os == os,
            Target.arch == arch,
            no_mismatch,
            count_ok,
        )
    )


def find_targets_with_matching_constraint_set(
    session: Session,
    release_id: int,
    os: str | None,
    arch: str | None,
    constraints: list[ConstraintConfig],
) -> list[Target]:
    """Return targets whose constraint set exactly equals `constraints`."""
    no_mismatch, count_ok = _constraint_set_match_filters(constraints)
    return list(session.scalars(
        select(Target)
        .where(
            Target.release_id == release_id,
            Target.os == os,
            Target.arch == arch,
            no_mismatch,
            count_ok,
        )
    ).all())


def _release_filters(
    component_id: int,
    db_version: DatabaseVersionInfo,
    *,
    any_build: bool,
) -> list[ColumnElement[bool]]:
    prerelease_filter = (
        Release.prerelease.is_(None)
        if db_version.prerelease is None
        else Release.prerelease == db_version.prerelease
    )
    filters = [
        Release.component_id == component_id,
        Release.major == db_version.major,
        Release.minor == db_version.minor,
        Release.patch == db_version.patch,
        Release.extra == (db_version.extra or []),
        prerelease_filter,
    ]
    if not any_build:
        filters.append(
            Release.build.is_(None)
            if db_version.build is None
            else Release.build == db_version.build
        )
    return filters


def match_release(
    session: Session,
    component_id: int,
    version_str: str,
) -> Release | None:
    """
    Return the release of `component_id` whose parsed version equals `version_str`.

    The release key is major/minor/patch/extra/prerelease plus the build:
    `1.0.0+a` and `1.0.0+b` are different releases, and `1.0.0` (no build)
    matches only a release without a build. The original string is ignored.
    """
    db_version = to_db_version(parse_version(version_str))
    return session.scalars(
        select(Release).where(
            *_release_filters(component_id, db_version, any_build=False)
        )
    ).one_or_none()


def find_releases(
    session: Session,
    component_id: int,
    version_str: str,
) -> list[Release]:
    """
    Return the releases of `component_id` matching `version_str`, by id.

    Like `match_release`, except that a `version_str` without a build matches
    every build of that version.
    """
    db_version = to_db_version(parse_version(version_str))
    return list(session.scalars(
        select(Release)
        .where(*_release_filters(
            component_id, db_version, any_build=db_version.build is None
        ))
        .order_by(Release.id)
    ))


# ---------------------------------------------------------------------------
# Dependency helpers
# ---------------------------------------------------------------------------

def _parse_dependency_version(component: str, version: str) -> DatabaseVersionInfo:
    try:
        parsed = parse_version(version)
        if parsed.parsed_as == "unknown":
            raise ValueError(
                "expected MAJOR.MINOR.PATCH[-prerelease][+build]"
            )
        return to_db_version(parsed)
    except Exception as exc:
        raise ValidationError(
            f"Cannot parse version {version!r} for dependency "
            f"{component!r}: {exc}"
        ) from exc


def _bound_columns(
    prefix: str,
    version: DatabaseVersionInfo | None,
    require_stable: bool | None,
    *,
    exact: bool,
) -> dict[str, Any]:
    """Map one parsed bound onto min_* or max_* TargetDependency columns."""
    stability = True if require_stable is True else None
    if version is None:
        return {
            f"{prefix}_major": None,
            f"{prefix}_minor": None,
            f"{prefix}_patch": None,
            f"{prefix}_extra": None,
            f"{prefix}_prerelease": None,
            f"{prefix}_require_stable": stability,
        }

    if exact:
        extra = version.extra or []
    else:
        extra = version.extra or None

    return {
        f"{prefix}_major": version.major,
        f"{prefix}_minor": version.minor,
        f"{prefix}_patch": version.patch,
        f"{prefix}_extra": extra,
        f"{prefix}_prerelease": version.prerelease,
        f"{prefix}_require_stable": stability,
    }


def insert_dependency(
    session: Session,
    target_id: int,
    dep: DependencyConfig,
) -> TargetDependency:
    """
    Resolve `dep`'s component and insert a `TargetDependency` row.

    Exact pins copy the same version onto both bounds. Range sides and
    omitted/null versions are stored independently; NULL means unbounded.
    `any` / omitted stability is stored as NULL (no restriction).

    Raises `ValidationError` if the dependency component does not exist
    in the registry yet or a bound version string cannot be parsed.
    """
    dep_component = session.scalars(
        select(Component).where(Component.name == dep.component)
    ).one_or_none()

    if dep_component is None:
        raise ValidationError(
            f"Dependency component {dep.component!r} does not exist in the registry. "
            "Upload it first."
        )

    if dep.is_range:
        min_version = (
            _parse_dependency_version(dep.component, dep.min)
            if dep.min is not None
            else None
        )
        max_version = (
            _parse_dependency_version(dep.component, dep.max)
            if dep.max is not None
            else None
        )
        bounds = {
            **_bound_columns(
                "min", min_version, dep.min_require_stable, exact=False
            ),
            **_bound_columns(
                "max", max_version, dep.max_require_stable, exact=False
            ),
        }
    else:
        pin = (
            _parse_dependency_version(dep.component, dep.version)
            if dep.version is not None
            else None
        )
        bounds = {
            **_bound_columns("min", pin, dep.require_stable, exact=True),
            **_bound_columns("max", pin, dep.require_stable, exact=True),
        }

    db_dependency = TargetDependency(
        target_id=target_id,
        component_id=dep_component.id,
        os=dep.os,
        arch=dep.arch,
        **bounds,
    )
    session.add(db_dependency)
    session.flush()

    for constraint in dep.constraints:
        _insert_dependency_constraint(session, db_dependency.id, constraint)

    return db_dependency


# ---------------------------------------------------------------------------
# Main ingest function
# ---------------------------------------------------------------------------

def _require_active_transaction(session: Session) -> None:
    if not session.in_transaction():
        raise RuntimeError("ingest requires an active database transaction")


def ingest(
    session: Session,
    cmd: UploadCommand,
    db_version: DatabaseVersionInfo,
    staged: list[StagedArtifact],
) -> None:
    """
    Insert all registry metadata for one upload inside `session`.

    The caller must have an active transaction (`session.begin()`). On any
    error an exception is raised and the caller's transaction rolls back; no
    partial state is committed.

    Steps performed (all within the caller's transaction):

    1. Upsert `Component` (idempotent by name).
    2. Upsert `Release` (idempotent by `(component_id, original)`).
    3. Replace `Target` only if an existing target has the same
       `(release_id, os, arch)` and the same constraint set
       (DB cascade removes the old constraints, dependencies, and artifacts
       automatically).
    4. Insert `TargetConstraint` rows.
    5. Insert `TargetDependency` rows.
    6. Insert `Artifact` rows.

    Raises `ValidationError` for semantic problems (e.g. unknown dependency).
    Raises `DatabaseError` for unexpected DB errors.
    """
    _require_active_transaction(session)
    try:
        _ingest_impl(session, cmd, db_version, staged)
    except (ValidationError, DatabaseError):
        raise
    except Exception as exc:
        raise DatabaseError(
            f"Unexpected database error during ingest: {exc}"
        ) from exc


def _ingest_impl(
    session: Session,
    cmd: UploadCommand,
    db_version: DatabaseVersionInfo,
    staged: list[StagedArtifact],
) -> None:
    # 1. Fetch the component first so routine uploads do not consume a
    #    sequence value.
    component = session.scalars(
        select(Component)
        .where(Component.name == cmd.component)
    ).one_or_none()

    if component is None:
        component = Component(name=cmd.component)
        session.add(component)
        session.flush()

    # 2. Find release that has the same parsed version, regardless of
    #    the original string.
    release = match_release(session, component.id, cmd.version)

    if release is None:
        release = Release(
            component_id=component.id,
            original=db_version.original,
            major=db_version.major,
            minor=db_version.minor,
            patch=db_version.patch,
            extra=db_version.extra or [],
            prerelease=db_version.prerelease,
            build=db_version.build,
        )
        session.add(release)
        session.flush()

    # 3. Delete target with the same constraint set.
    _delete_targets_with_matching_constraint_set(
        session,
        release.id,
        cmd.target.os,
        cmd.target.arch,
        cmd.target.constraints,
    )
    session.flush()

    # 4. Insert target.
    target = Target(
        release_id=release.id,
        os=cmd.target.os,
        arch=cmd.target.arch,
    )
    session.add(target)
    session.flush()

    # 5. Insert constraints.
    for constraint in cmd.target.constraints:
        _insert_constraint(session, target.id, constraint)

    # 6. Insert dependencies.
    for dep in cmd.dependencies:
        insert_dependency(session, target.id, dep)

    # 7. Insert artifacts.
    for artifact in staged:
        session.add(Artifact(
            target_id=target.id,
            storage_path=artifact.storage_path,
            install_path=artifact.install_path,
            url=artifact.url,
            hash_alg=artifact.hash_alg,
            hash_hex=artifact.hash_hex,
            size_bytes=artifact.size_bytes,
            encoded_size_bytes=artifact.encoded_size_bytes,
            encoding=artifact.encoding,
            is_executable=artifact.is_executable,
        ))

    session.flush()
