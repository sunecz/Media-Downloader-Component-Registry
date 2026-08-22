"""
Resolve a component (and its dependencies) to environment-compatible artifacts.

Given a component name, an environment (OS, architecture, optional extra
constraints), and an optional version, `resolve_artifacts_query` builds a single
SQL query that picks a root target, then walks dependencies recursively.

Among matching targets, newest release wins, then constraint specificity,
then a concrete platform over a wildcard, then target ID. Version comparison
is lexicographic across numeric fields, stability, and prerelease.

NULL os/arch means platform-agnostic for both targets and dependency edges;
NULL version-bound columns mean unbounded. A target is eligible only if every
extra constraint it declares is satisfied by the environment. More matching
constraints make a target more specific. Dependency edges whose platform or
constraints do not match are pruned before traversal.

Unresolved dependencies (NULL version and artifact) and conflicting
dependencies are kept in the result so the caller can treat them as
errors or not. A missing or incompatible root component yields no rows.

Best effort is made to keep the query fast. It uses a single SQL query with
a recursive CTE, lateral joins, an anti-join, and subqueries to minimize
unnecessary work, avoid cycles, and reduce data transfer.
"""

from collections.abc import Mapping
from dataclasses import dataclass

from sqlalchemy import (
    Text,
    Tuple,
    and_,
    any_,
    func,
    literal,
    not_,
    or_,
    select,
    tuple_,
)
from sqlalchemy.dialects.postgresql import array as pg_array
from sqlalchemy.orm import InstrumentedAttribute
from sqlalchemy.sql.base import ReadOnlyColumnCollection
from sqlalchemy.sql.elements import KeyedColumnElement
from sqlalchemy.sql.expression import ColumnElement
from sqlalchemy.sql.selectable import LateralFromClause, Select

from core.models import (
    Artifact,
    Component,
    Release,
    Target,
    TargetConstraint,
    TargetDependency,
    TargetDependencyConstraint,
)
from core.parser import DatabaseVersionInfo


@dataclass(slots=True, frozen=True)
class Env:
    """
    OS, architecture, and optional extra constraints that targets must satisfy.

    Integer values are numeric ranges; string values are exact matches.
    """
    os: str
    arch: str
    constraints: Mapping[str, int | str]


def _candidate_tuple(
    r: ReadOnlyColumnCollection[str, KeyedColumnElement[Release]],
) -> Tuple:
    """Lexicographic version tuple; prerelease coalesced so the row is never NULL."""
    return tuple_(
        r.major,
        r.minor,
        r.patch,
        r.extra,
        r.prerelease.is_(None),
        func.coalesce(r.prerelease, pg_array([], type_=Text())),
    )


def _min_bound_tuple(
    r: ReadOnlyColumnCollection[str, KeyedColumnElement[Release]],
    d: type[TargetDependency],
) -> Tuple:
    """Lower bound with NULL-as-unbounded via COALESCE to the candidate."""
    return tuple_(
        func.coalesce(d.min_major, r.major),
        func.coalesce(d.min_minor, r.minor),
        func.coalesce(d.min_patch, r.patch),
        func.coalesce(d.min_extra, r.extra),
        func.coalesce(d.min_require_stable, r.prerelease.is_(None)),
        func.coalesce(d.min_prerelease, r.prerelease,
                      pg_array([], type_=Text())),
    )


def _max_bound_tuple(
    r: ReadOnlyColumnCollection[str, KeyedColumnElement[Release]],
    d: type[TargetDependency],
) -> Tuple:
    """Upper bound with NULL-as-unbounded via COALESCE to the candidate."""
    return tuple_(
        func.coalesce(d.max_major, r.major),
        func.coalesce(d.max_minor, r.minor),
        func.coalesce(d.max_patch, r.patch),
        func.coalesce(d.max_extra, r.extra),
        func.coalesce(d.max_require_stable, r.prerelease.is_(None)),
        func.coalesce(d.max_prerelease, r.prerelease,
                      pg_array([], type_=Text())),
    )


def _version_gte_min(
    r: ReadOnlyColumnCollection[str, KeyedColumnElement[Release]],
    d: type[TargetDependency],
) -> ColumnElement[bool]:
    """True if `r` satisfies the dependency `d`'s version lower bound. NULL bounds are unbounded."""
    return _candidate_tuple(r) >= _min_bound_tuple(r, d)


def _version_lte_max(
    r: ReadOnlyColumnCollection[str, KeyedColumnElement[Release]],
    d: type[TargetDependency],
) -> ColumnElement[bool]:
    """True if `r` satisfies the dependency `d`'s version upper bound. NULL bounds are unbounded."""
    return _candidate_tuple(r) <= _max_bound_tuple(r, d)


_UNBOUNDED_MIN = -(2**31)
_UNBOUNDED_MAX = 2**31 - 1


def _version_prefix_gte_min(
    r: ReadOnlyColumnCollection[str, KeyedColumnElement[Release]],
    d: type[TargetDependency],
) -> ColumnElement[bool]:
    """
    Sargable relaxation of `_version_gte_min` over (major, minor, patch):
    sentinel constants keep every element pseudoconstant, so PostgreSQL can
    use this as a real Index Cond on `ix_release_semver`. Redundant with
    the exact check, which still runs as the authoritative filter.
    """
    return tuple_(r.major, r.minor, r.patch) >= tuple_(
        func.coalesce(d.min_major, _UNBOUNDED_MIN),
        func.coalesce(d.min_minor, _UNBOUNDED_MIN),
        func.coalesce(d.min_patch, _UNBOUNDED_MIN),
    )


def _version_prefix_lte_max(
    r: ReadOnlyColumnCollection[str, KeyedColumnElement[Release]],
    d: type[TargetDependency],
) -> ColumnElement[bool]:
    """Same as `_version_prefix_gte_min`, for the upper bound."""
    return tuple_(r.major, r.minor, r.patch) <= tuple_(
        func.coalesce(d.max_major, _UNBOUNDED_MAX),
        func.coalesce(d.max_minor, _UNBOUNDED_MAX),
        func.coalesce(d.max_patch, _UNBOUNDED_MAX),
    )


type ConstraintModel = type[TargetConstraint] | type[TargetDependencyConstraint]


def _constraint_match_num(
    constraint: ConstraintModel,
    kind: str,
    value: int,
) -> ColumnElement[bool]:
    """True if this numeric constraint kind matches and value is in range."""
    c = constraint
    return and_(
        c.kind == kind,
        or_(c.min_int.is_(None), value >= c.min_int),
        or_(c.max_int.is_(None), value <= c.max_int),
    )


def _constraint_match_str(
    constraint: ConstraintModel,
    kind: str,
    value: str,
) -> ColumnElement[bool]:
    """True if this string constraint kind matches the value exactly."""
    c = constraint
    return and_(
        c.kind == kind,
        c.value_str == value,
    )


def _constraint_match_terms(
    env: Env,
    constraint: ConstraintModel,
) -> list[ColumnElement[bool]]:
    """One match predicate per scoped-row constraint in the environment."""
    return [
        _constraint_match_num(constraint, kind, value)
        if isinstance(value, int) else
        _constraint_match_str(constraint, kind, value)
        for kind, value in env.constraints.items()
    ]


def _constraint_actively_satisfied(
    env: Env,
    constraint: ConstraintModel,
) -> ColumnElement[bool]:
    """
    True when the environment has a value that satisfies this constraint row.

    With an empty environment, no constraint row can match, so targets that
    declare extra constraints are excluded.
    """
    terms = _constraint_match_terms(env, constraint)
    return or_(*terms) if terms else literal(False)


def _platform_matches(
    os_column: InstrumentedAttribute[str | None],
    arch_column: InstrumentedAttribute[str | None],
    env: Env,
) -> ColumnElement[bool]:
    """True when nullable OS/arch scope applies to the environment."""
    return and_(
        func.coalesce(os_column, env.os) == env.os,
        func.coalesce(arch_column, env.arch) == env.arch,
    )


def _candidate_release(
    component_id_expr: ColumnElement[int] | InstrumentedAttribute[int],
    version: DatabaseVersionInfo,
) -> Select[tuple[Release]]:
    """Select the single release of the component that matches version exactly."""
    r = Release

    prerelease_match = (
        r.prerelease.is_(None)
        if version.prerelease is None
        else (r.prerelease == version.prerelease)
    )

    return (
        select(r)
        .where(
            r.component_id == component_id_expr,
            r.major == version.major,
            r.minor == version.minor,
            r.patch == version.patch,
            r.extra == version.extra,
            prerelease_match,
        )
        .order_by(r.id.asc())
        .limit(1)
    )


def _resolve_best_target_for_candidates(
    candidate_cols: ReadOnlyColumnCollection[str, KeyedColumnElement[Release]],
    env: Env,
) -> LateralFromClause:
    """
    Pick the best environment-compatible target among the given candidate
    releases. Callers must have already restricted `candidate_cols` to the
    relevant component (and version range, if any).

    Two-phase: phase 1 picks the best VERSION via a bare existence probe
    (no ordering, so no sort node exists to stall) - ix_release_semver's
    order already matches ORDER BY, so LIMIT 1 stops at the first release
    with a compatible target. Phase 2 re-fetches that version's (near-
    always singleton) tie group by equality and picks the best target
    within it.

    A single-phase pick can drain the whole candidate set instead: a sort
    can't emit a row until it reads past the end of its current group, and
    releases without a compatible target are dropped by the join before
    reaching the sort - so if many in-range releases in a row lack one, it
    reads them all despite LIMIT 1. Splitting removes the sort from that
    path; phase 2's sort only ever sees the tiny group its equality
    condition bounds it to.

    Correct because max over (release, target) pairs equals max over each
    release's own best target: phase 1 finds the winning version, phase 2
    finds the best pair within it using the same tie-break keys.
    """
    t = Target
    c = TargetConstraint
    r = candidate_cols

    sat = _constraint_actively_satisfied(env, c)

    # Gate: exclude any target that declares a constraint the request does not
    # actively satisfy. Expressed as NOT EXISTS so PostgreSQL uses an anti-join
    # that short-circuits on the first unsatisfied constraint.
    constraint_fail = select(1).where(c.target_id == t.id, not_(sat))

    # Specificity score: among targets that pass the Gate, every declared
    # constraint is satisfied, so this counts how many constraint rows
    # the target declares. Correlated scalar subquery so PostgreSQL keeps
    # it as a SubPlan instead of aggregating in the main plan.
    specificity = (
        select(func.count(c.id))
        .where(c.target_id == t.id, sat)
        .correlate(t)
        .scalar_subquery()
    )

    # Phase 1: does this release have a compatible target?
    target_exists = (
        select(literal(1).label("x"))
        .where(
            t.release_id == r.id,
            _platform_matches(t.os, t.arch, env),
            ~constraint_fail.exists(),
        )
        .correlate(r.id.table)
        .limit(1)
        .lateral("target_exists")
    )

    best_version = (
        select(
            r.major,
            r.minor,
            r.patch,
            r.extra,
            r.prerelease.is_(None).label("stable"),
            r.prerelease.label("prerelease"),
        )
        .join(target_exists, literal(True))
        .order_by(
            r.major.desc(),
            r.minor.desc(),
            r.patch.desc(),
            r.extra.desc(),
            r.prerelease.is_(None).desc(),
            r.prerelease.desc(),
        )
        .limit(1)
        .lateral("best_version")
    )
    bv = best_version.c

    # Phase 2: best (release, target) pair within the winning version's tie group.
    best_target = (
        select(
            t.id.label("target_id"),
            specificity.label("spec"),
            t.os.isnot(None).label("has_os"),
            t.arch.isnot(None).label("has_arch"),
        )
        .where(
            t.release_id == r.id,
            _platform_matches(t.os, t.arch, env),
            ~constraint_fail.exists(),
        )
        .order_by(
            specificity.desc(),
            t.os.isnot(None).desc(),
            t.arch.isnot(None).desc(),
            t.id.asc(),
        )
        .correlate(r.id.table)
        .limit(1)
        .lateral("best_target")
    )
    bt = best_target.c

    best_pair = (
        select(
            r.component_id,
            r.id.label("release_id"),
            bt.target_id,
        )
        .join(best_target, literal(True))
        .where(
            r.major == bv.major,
            r.minor == bv.minor,
            r.patch == bv.patch,
            r.extra == bv.extra,
            r.prerelease.is_(None) == bv.stable,
            r.prerelease.is_not_distinct_from(bv.prerelease),
        )
        .order_by(
            bt.spec.desc(),
            bt.has_os.desc(),
            bt.has_arch.desc(),
            bt.target_id.asc(),
        )
        .limit(1)
        .lateral("best_pair")
    )

    query = (
        select(
            best_pair.c.component_id,
            best_pair.c.release_id,
            best_pair.c.target_id,
        )
        .select_from(best_version)
        .join(best_pair, literal(True))
    )

    return query.lateral()


def _resolve_best_target_for_component(
    component_id_expr: ColumnElement[int] | InstrumentedAttribute[int],
    env: Env,
) -> LateralFromClause:
    """Best environment-compatible target across all releases of the component."""
    r = Release
    candidates = (
        select(r)
        .where(r.component_id == component_id_expr)
        .subquery("candidate_releases")
    )

    return _resolve_best_target_for_candidates(candidates.c, env)


def _resolve_best_target_for_release(
    component_id_expr: ColumnElement[int] | InstrumentedAttribute[int],
    env: Env,
    version: DatabaseVersionInfo,
) -> LateralFromClause:
    """Best environment-compatible target for a pinned version of the component."""
    root_release = (
        _candidate_release(component_id_expr, version)
        .cte("candidate_release")
    )

    return _resolve_best_target_for_candidates(root_release.c, env)


def _resolve_best_target_for_dependency(
    component_id_expr: ColumnElement[int] | InstrumentedAttribute[int],
    env: Env,
    dependency: type[TargetDependency],
) -> LateralFromClause:
    """Best environment-compatible target for a dependency, within its version range."""
    r = Release

    candidates = (
        select(r)
        .where(
            r.component_id == component_id_expr,
            _version_prefix_gte_min(r.__table__.c, dependency),
            _version_prefix_lte_max(r.__table__.c, dependency),
            _version_gte_min(r.__table__.c, dependency),
            _version_lte_max(r.__table__.c, dependency),
        )
        .correlate(dependency)
        .cte("candidate_dependency_releases", nesting=True)
    )

    return _resolve_best_target_for_candidates(candidates.c, env)


def _resolve_artifacts_query_for_target(
    root_target: LateralFromClause,
    env: Env,
) -> Select[tuple[str, str, Artifact]]:
    """
    Walk the root target's dependency tree and select matching artifacts.

    Unresolved and conflicting dependencies are kept as separate rows.
    """
    comp = Component
    r = Release
    a = Artifact
    d = TargetDependency
    dc = TargetDependencyConstraint

    resolved = (
        select(
            root_target.c.component_id,
            root_target.c.release_id,
            root_target.c.target_id,
            pg_array([root_target.c.component_id]).label("path"),
        )
        .cte("resolved", recursive=True)
    )

    dep_target = _resolve_best_target_for_dependency(d.component_id, env, d)
    dep_sat = _constraint_actively_satisfied(env, dc)
    dep_constraint_fail = select(1).where(
        dc.target_dependency_id == d.id,
        not_(dep_sat),
    )

    recursive = (
        select(
            d.component_id,
            dep_target.c.release_id,
            dep_target.c.target_id,
            resolved.c.path.op("||")(d.component_id),
        )
        # Anchor the FROM at the recursive table explicitly; otherwise
        # SQLAlchemy can't correctly infer the leading table and fails.
        .select_from(resolved)
        .join(d, d.target_id == resolved.c.target_id)
        .outerjoin(dep_target, literal(True))
        .where(
            _platform_matches(d.os, d.arch, env),
            ~dep_constraint_fail.exists(),
            ~(d.component_id == any_(resolved.c.path)),
        )
    )

    resolved = resolved.union_all(recursive)

    # The path only prevents cycles. DISTINCT then collapses exact duplicates
    # (same component, release, and target) from diamond graphs. Conflicting
    # versions/targets and unresolved dependencies are kept so the caller can
    # decide whether they are errors.
    resolved_unique = (
        select(
            resolved.c.component_id,
            resolved.c.release_id,
            resolved.c.target_id,
        )
        .distinct()
        .subquery("resolved_unique")
    )

    return (
        select(
            comp.name.label("component"),
            r.original.label("version"),
            a,
        )
        .select_from(resolved_unique)
        .join(comp, comp.id == resolved_unique.c.component_id)
        .outerjoin(r, r.id == resolved_unique.c.release_id)
        .outerjoin(a, a.target_id == resolved_unique.c.target_id)
        .order_by(comp.name, a.storage_path)
    )


def resolve_artifacts_query(
    component_name: str,
    env: Env,
    version: DatabaseVersionInfo | None = None,
) -> Select[tuple[str, str, Artifact]]:
    """
    Build a query that resolves component_name and its dependencies to
    rows of (component name, version, artifact). If version is omitted,
    the newest compatible release is chosen.

    Unresolved dependencies appear as rows with NULL version and artifact;
    conflicting dependencies are kept as well. A missing or incompatible
    root component yields an empty result.
    """
    comp = Component

    # Scalar subquery, not a CTE joined against `release`: compiles to an
    # InitPlan Param (pseudoconstant), keeping `release` on the driving
    # side of the scan below instead of the inner side of a join, which
    # preserves ix_release_semver's order for ORDER BY ... LIMIT 1.
    root_component_id = (
        select(comp.id).where(comp.name == component_name).scalar_subquery()
    )

    if version is not None:
        root_target = _resolve_best_target_for_release(
            component_id_expr=root_component_id,
            env=env,
            version=version,
        )
    else:
        root_target = _resolve_best_target_for_component(
            component_id_expr=root_component_id,
            env=env,
        )

    return _resolve_artifacts_query_for_target(root_target, env)
