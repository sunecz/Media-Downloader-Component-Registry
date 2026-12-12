"""Thin helpers for seeding resolver fixture rows and running queries."""

from collections.abc import Callable, Mapping, Sequence
from typing import Any, cast

from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session
from sqlalchemy.sql.expression import ClauseElement

from core.models import (
    Artifact,
    Channel,
    ChannelRelease,
    Component,
    Release,
    Target,
    TargetConstraint,
    TargetDependency,
    TargetDependencyConstraint,
)
from core.parser import DatabaseVersionInfo
from core.resolver import (
    ArtifactRow,
    ArtifactsSelect,
    Env,
    QueryShape,
    resolve_artifacts_params,
    resolve_artifacts_query,
)

type ResolveRow = ArtifactRow
type PlanNode = dict[str, Any]


def make_component(session: Session, name: str) -> Component:
    component = Component(name=name)
    session.add(component)
    session.flush()
    return component


def _default_original(
    major: int,
    minor: int,
    patch: int,
    extra: Sequence[int],
    prerelease: Sequence[str] | None,
) -> str:
    version = f"{major}.{minor}.{patch}"
    if extra:
        version = f"{version}.{".".join(str(e) for e in extra)}"
    if prerelease:
        # Display form: strip N:/S: encoding prefixes for a readable original.
        parts: list[str] = []
        for ident in prerelease:
            if ident.startswith("N:"):
                parts.append(str(int(ident[2:])))
            elif ident.startswith("S:"):
                parts.append(ident[2:])
            else:
                parts.append(ident)
        version = f"{version}-{".".join(parts)}"
    return version


def make_release(
    session: Session,
    component: Component,
    major: int,
    minor: int,
    patch: int,
    extra: Sequence[int] = (),
    prerelease: Sequence[str] | None = None,
    original: str | None = None,
    build: str | None = None,
) -> Release:
    extra_list = list(extra)
    prerelease_list = list(prerelease) if prerelease is not None else None
    release = Release(
        component_id=component.id,
        original=original
        or _default_original(major, minor, patch, extra_list, prerelease_list),
        major=major,
        minor=minor,
        patch=patch,
        extra=extra_list,
        prerelease=prerelease_list,
        build=build,
    )
    session.add(release)
    session.flush()
    return release


def make_target(
    session: Session,
    release: Release,
    os: str | None = None,
    arch: str | None = None,
) -> Target:
    target = Target(release_id=release.id, os=os, arch=arch)
    session.add(target)
    session.flush()
    return target


def add_int_constraint(
    session: Session,
    target: Target,
    kind: str,
    min_int: int | None = None,
    max_int: int | None = None,
) -> TargetConstraint:
    constraint = TargetConstraint(
        target_id=target.id,
        kind=kind,
        min_int=min_int,
        max_int=max_int,
        value_str=None,
    )
    session.add(constraint)
    session.flush()
    return constraint


def add_str_constraint(
    session: Session,
    target: Target,
    kind: str,
    value: str,
) -> TargetConstraint:
    constraint = TargetConstraint(
        target_id=target.id,
        kind=kind,
        min_int=None,
        max_int=None,
        value_str=value,
    )
    session.add(constraint)
    session.flush()
    return constraint


def make_dependency(
    session: Session,
    target: Target,
    component: Component,
    **bounds: Any,
) -> TargetDependency:
    dependency = TargetDependency(
        target_id=target.id,
        component_id=component.id,
        **bounds,
    )
    session.add(dependency)
    session.flush()
    return dependency


def add_dependency_int_constraint(
    session: Session,
    dependency: TargetDependency,
    kind: str,
    min_int: int | None = None,
    max_int: int | None = None,
) -> TargetDependencyConstraint:
    constraint = TargetDependencyConstraint(
        target_dependency_id=dependency.id,
        kind=kind,
        min_int=min_int,
        max_int=max_int,
        value_str=None,
    )
    session.add(constraint)
    session.flush()
    return constraint


def add_dependency_str_constraint(
    session: Session,
    dependency: TargetDependency,
    kind: str,
    value: str,
) -> TargetDependencyConstraint:
    constraint = TargetDependencyConstraint(
        target_dependency_id=dependency.id,
        kind=kind,
        min_int=None,
        max_int=None,
        value_str=value,
    )
    session.add(constraint)
    session.flush()
    return constraint


def make_channel(session: Session, name: str) -> Channel:
    channel = Channel(name=name)
    session.add(channel)
    session.flush()
    return channel


def make_channel_release(
    session: Session,
    channel: Channel,
    component: Component,
    release: Release,
) -> ChannelRelease:
    channel_release = ChannelRelease(
        channel_id=channel.id,
        component_id=component.id,
        release_id=release.id,
    )
    session.add(channel_release)
    session.flush()
    return channel_release


def make_artifact(
    session: Session,
    target: Target,
    storage_path: str,
    **overrides: Any,
) -> Artifact:
    defaults: dict[str, Any] = {
        "install_path": storage_path,
        "url": f"https://example.test/{storage_path}",
        "hash_alg": "sha256",
        "hash_hex": "0" * 64,
        "size_bytes": 1,
        "encoded_size_bytes": 1,
        "encoding": "identity",
        "is_executable": False,
    }
    defaults.update(overrides)
    artifact = Artifact(
        target_id=target.id,
        storage_path=storage_path,
        **defaults,
    )
    session.add(artifact)
    session.flush()
    return artifact


_ARTIFACTS_QUERIES: dict[QueryShape, ArtifactsSelect] = {}


def _artifacts_query(shape: QueryShape) -> ArtifactsSelect:
    """
    Mirror of the API's per-shape statement map.

    The perf suite times `resolve()`, so it has to reuse statements the way
    serving does; rebuilding per call would put statement construction back
    into every sample and the timings would stop measuring the query.
    """
    query = _ARTIFACTS_QUERIES.get(shape)
    if query is None:
        query = resolve_artifacts_query(shape)
        _ARTIFACTS_QUERIES[shape] = query
    return query


def resolve(
    session: Session,
    component_name: str,
    env: Env,
    min_version: DatabaseVersionInfo | None = None,
    max_version: DatabaseVersionInfo | None = None,
) -> list[ResolveRow]:
    stmt = _artifacts_query(
        QueryShape.for_request(env, min_version, max_version)
    )
    params = resolve_artifacts_params(
        component_name=component_name,
        env=env,
        min_version=min_version,
        max_version=max_version,
    )
    return [
        ArtifactRow(*row)
        for row in session.execute(stmt, params).tuples().all()
    ]


def explain_plan(
    session: Session,
    stmt: ClauseElement,
    params: Mapping[str, Any] | None = None,
) -> PlanNode:
    """Run EXPLAIN (FORMAT JSON, ANALYZE) and return the Plan subtree."""
    compiled = stmt.compile(dialect=postgresql.dialect())
    static_params = cast(Mapping[str, Any], compiled.params)
    merged = {**static_params, **(params or {})}
    raw_cursor = session.connection().connection.cursor()
    raw_cursor.execute(f"EXPLAIN (FORMAT JSON, ANALYZE) {compiled}", merged)
    row = raw_cursor.fetchone()
    assert row is not None, "EXPLAIN returned no row"
    # FORMAT JSON returns a list of one object with a "Plan" key.
    explain_rows = cast(list[dict[str, Any]], row[0])
    return cast(PlanNode, explain_rows[0]["Plan"])


def find_plan_nodes(
    plan: Mapping[str, Any],
    predicate: Callable[[Mapping[str, Any]], bool],
) -> list[PlanNode]:
    """Recursively collect plan nodes matching `predicate`."""
    found: list[PlanNode] = []
    if predicate(plan):
        found.append(dict(plan))
    raw_children = plan.get("Plans")
    if isinstance(raw_children, list):
        for child in cast(list[Any], raw_children):
            if isinstance(child, dict):
                found.extend(find_plan_nodes(cast(PlanNode, child), predicate))
    return found
