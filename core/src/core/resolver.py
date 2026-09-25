"""
Resolve a component (and its dependencies) to environment-compatible artifacts.

Given a component name, an environment (OS, architecture, optional extra
constraints), and an optional inclusive version range (min/max), `resolve_
artifacts_query` builds a single SQL query that picks a root target, then
walks dependencies recursively. An exact pin is a range with `min == max`.

Among matching targets, newest release wins, then constraint specificity,
then a concrete platform over a wildcard, then target ID. Version comparison
is lexicographic across numeric fields, stability, and prerelease.

NULL os/arch means platform-agnostic for both targets and dependency edges;
an absent version bound means unbounded. A target is eligible only if every
extra constraint it declares is satisfied by the environment. More matching
constraints make a target more specific. Dependency edges whose platform or
constraints do not match are pruned before traversal.

Unresolved dependencies (NULL version and artifact) and conflicting
dependencies are kept in the result so the caller can treat them as
errors or not. A missing or incompatible root component yields no rows.
Each row also carries the edge that reached its target, so the caller can
resolve conflicts without another query - see `ArtifactRow`.

Best effort is made to keep the query fast. It uses a single SQL query with
a recursive CTE, lateral joins, an anti-join, and subqueries to minimize
unnecessary work, avoid cycles, and reduce data transfer.

All request-specific values are named bind parameters, so the SQL text
varies only with a `QueryShape`: `resolve_artifacts_query(shape)` builds
the statement and `resolve_artifacts_params(...)` supplies the values for
one request. Building costs far more than executing, so callers are
expected to keep one statement per shape - this module holds no cache.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal, NamedTuple, Self

from sqlalchemy import (
    BigInteger,
    Boolean,
    Integer,
    Text,
    Tuple,
    and_,
    any_,
    bindparam,
    cast,
    func,
    literal,
    not_,
    null,
    or_,
    select,
    tuple_,
)
from sqlalchemy.dialects.postgresql import ARRAY, array as pg_array
from sqlalchemy.orm import InstrumentedAttribute
from sqlalchemy.sql.base import ReadOnlyColumnCollection
from sqlalchemy.sql.elements import BindParameter, KeyedColumnElement
from sqlalchemy.sql.expression import ColumnElement
from sqlalchemy.sql.selectable import FromClause, LateralFromClause, Select, Subquery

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


class ArtifactRow(NamedTuple):
    """
    One row of `resolve_artifacts_query`: an edge into a resolved target,
    with one of the target's artifacts.

    A target appears once per incoming edge. Its artifacts ride on one edge
    only; the others have a NULL `artifact`. The root row has no parent or
    bound. `release_*` is the target's version in database encoding; it,
    `version` and `target_id` are NULL for an unresolved edge.

    Only the lower bound is carried: a version at or below an edge's pick
    is always within its upper bound.
    """
    component: str
    version: str | None
    artifact: Artifact | None
    target_id: int | None
    parent_target_id: int | None
    release_major: int | None
    release_minor: int | None
    release_patch: int | None
    release_extra: list[int] | None
    release_prerelease: list[str] | None
    min_major: int | None
    min_minor: int | None
    min_patch: int | None
    min_extra: list[int] | None
    min_require_stable: bool | None
    min_prerelease: list[str] | None


type ArtifactsSelect = Select[ArtifactRow]


class TreeRow(NamedTuple):
    """
    One row of `resolve_target_tree_query`: an edge into a target, as in
    `ArtifactRow` but without artifacts or versions. The root row has no
    parent; `release_id` and `target_id` are NULL for an unresolved edge.
    """
    component_id: int
    release_id: int | None
    target_id: int | None
    parent_target_id: int | None
    min_major: int | None
    min_minor: int | None
    min_patch: int | None
    min_extra: list[int] | None
    min_require_stable: bool | None
    min_prerelease: list[str] | None


# Edge lower-bound columns carried into `ArtifactRow`, with the type the
# root's NULL bound is cast to.
_MIN_BOUND_COLUMNS: tuple[tuple[str, Any], ...] = (
    ("min_major", Integer()),
    ("min_minor", Integer()),
    ("min_patch", Integer()),
    ("min_extra", ARRAY(Integer())),
    ("min_require_stable", Boolean()),
    ("min_prerelease", ARRAY(Text())),
)


@dataclass(slots=True, frozen=True)
class Env:
    """
    OS, architecture, and optional extra constraints that targets must satisfy.

    Integer values are numeric ranges; string values are exact matches.
    """
    os: str
    arch: str
    constraints: Mapping[str, int | str]


@dataclass(slots=True, frozen=True)
class _ConstraintBinds:
    """One environment constraint as named bind parameters."""
    kind: BindParameter[str]
    value: BindParameter[Any]
    is_int: bool


@dataclass(slots=True, frozen=True)
class _EnvBinds:
    """
    The bind-parameter mirror of `Env`, used while building a statement.

    Only the constraint COUNT and each value's int-vs-str kind shape the
    SQL; everything else (os, arch, constraint names and values) is data
    supplied at execution time, which is what lets one built statement be
    reused across requests.
    """
    os: BindParameter[str]
    arch: BindParameter[str]
    constraints: tuple[_ConstraintBinds, ...]


def _env_binds(constraint_kinds: tuple[bool, ...]) -> _EnvBinds:
    """Bind-parameter env for the given per-constraint is-int layout."""
    return _EnvBinds(
        os=bindparam("env_os", type_=Text()),
        arch=bindparam("env_arch", type_=Text()),
        constraints=tuple(
            _ConstraintBinds(
                kind=bindparam(f"constraint_kind_{i}", type_=Text()),
                value=bindparam(
                    f"constraint_value_{i}",
                    type_=Integer() if is_int else Text(),
                ),
                is_int=is_int,
            )
            for i, is_int in enumerate(constraint_kinds)
        ),
    )


def _env_constraint_kinds(env: Env) -> tuple[bool, ...]:
    """The shape-relevant part of `env.constraints`: is-int per value, in order."""
    return tuple(isinstance(value, int) for value in env.constraints.values())


def _env_params(env: Env) -> dict[str, Any]:
    """Execution-time parameter values matching `_env_binds`' names."""
    params: dict[str, Any] = {"env_os": env.os, "env_arch": env.arch}
    for i, (kind, value) in enumerate(env.constraints.items()):
        params[f"constraint_kind_{i}"] = kind
        params[f"constraint_value_{i}"] = value
    return params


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


def _bound_prefix_binds(prefix: str) -> tuple[
    BindParameter[int], BindParameter[int], BindParameter[int]
]:
    """(major, minor, patch) bind parameters for one version bound."""
    return (
        bindparam(f"{prefix}_major", type_=Integer()),
        bindparam(f"{prefix}_minor", type_=Integer()),
        bindparam(f"{prefix}_patch", type_=Integer()),
    )


def _bound_tuple(prefix: str) -> Tuple:
    """
    Comparison tuple of named bind parameters for one version bound,
    shaped like `_candidate_tuple` so the two compare directly. Values
    come from `_bound_params` at execution time.
    """
    return tuple_(
        *_bound_prefix_binds(prefix),
        bindparam(f"{prefix}_extra", type_=ARRAY(Integer())),
        bindparam(f"{prefix}_stable", type_=Boolean()),
        bindparam(f"{prefix}_prerelease", type_=ARRAY(Text())),
    )


def _bound_params(prefix: str, version: DatabaseVersionInfo) -> dict[str, Any]:
    """Execution-time parameter values matching `_bound_tuple`'s names."""
    return {
        f"{prefix}_major": version.major,
        f"{prefix}_minor": version.minor,
        f"{prefix}_patch": version.patch,
        f"{prefix}_extra": version.extra,
        f"{prefix}_stable": version.prerelease is None,
        f"{prefix}_prerelease": version.prerelease or [],
    }


def _version_gte_bound(
    r: ReadOnlyColumnCollection[str, KeyedColumnElement[Release]],
    prefix: str,
) -> ColumnElement[bool]:
    """True if `r` is at or above the named version bound."""
    return _candidate_tuple(r) >= _bound_tuple(prefix)


def _version_lte_bound(
    r: ReadOnlyColumnCollection[str, KeyedColumnElement[Release]],
    prefix: str,
) -> ColumnElement[bool]:
    """True if `r` is at or below the named version bound."""
    return _candidate_tuple(r) <= _bound_tuple(prefix)


def _version_prefix_gte_bound(
    r: ReadOnlyColumnCollection[str, KeyedColumnElement[Release]],
    prefix: str,
) -> ColumnElement[bool]:
    """Sargable relaxation of `_version_gte_bound` over (major, minor, patch)."""
    return tuple_(r.major, r.minor, r.patch) >= tuple_(
        *_bound_prefix_binds(prefix)
    )


def _version_prefix_lte_bound(
    r: ReadOnlyColumnCollection[str, KeyedColumnElement[Release]],
    prefix: str,
) -> ColumnElement[bool]:
    """Same as `_version_prefix_gte_bound`, for the upper bound."""
    return tuple_(r.major, r.minor, r.patch) <= tuple_(
        *_bound_prefix_binds(prefix)
    )


type ConstraintModel = type[TargetConstraint] | type[TargetDependencyConstraint]


def _constraint_match_num(
    constraint: ConstraintModel,
    kind: ColumnElement[str],
    value: ColumnElement[int],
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
    kind: ColumnElement[str],
    value: ColumnElement[str],
) -> ColumnElement[bool]:
    """True if this string constraint kind matches the value exactly."""
    c = constraint
    return and_(
        c.kind == kind,
        c.value_str == value,
    )


def _constraint_match_terms(
    env: _EnvBinds,
    constraint: ConstraintModel,
) -> list[ColumnElement[bool]]:
    """One match predicate per scoped-row constraint in the environment."""
    return [
        _constraint_match_num(constraint, term.kind, term.value)
        if term.is_int else
        _constraint_match_str(constraint, term.kind, term.value)
        for term in env.constraints
    ]


def _constraint_actively_satisfied(
    env: _EnvBinds,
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
    env: _EnvBinds,
) -> ColumnElement[bool]:
    """True when nullable OS/arch scope applies to the environment."""
    return and_(
        func.coalesce(os_column, env.os) == env.os,
        func.coalesce(arch_column, env.arch) == env.arch,
    )


def _best_target_lateral(env: _EnvBinds) -> LateralFromClause:
    """
    LATERAL picking the current `Release` row's best environment-compatible
    target: most matched constraints, then a concrete platform over a
    wildcard, then lowest target id. Produces no row when the release has
    no compatible target.
    """
    t = Target
    c = TargetConstraint
    r = Release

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

    return (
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
        .correlate(r)
        .limit(1)
        .lateral("best_target")
    )


def _resolve_best_target_for_candidates(
    candidate_cols: ReadOnlyColumnCollection[str, KeyedColumnElement[Release]],
    env: _EnvBinds,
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

    Phase 2 re-fetches from `Release` directly - by the winning row's own
    component_id and version tuple, both carried through phase 1's output -
    rather than re-scanning `candidate_cols`: the winning tuple is already
    guaranteed to satisfy whatever built `candidate_cols`, so re-applying
    that predicate here is redundant - and when it's a literal-bounded
    version range, PostgreSQL's selectivity estimate for the row-comparison
    predicate is bad enough (estimated from the leading column only) to
    lose the index entirely here, since unlike phase 1 there's no
    ORDER BY/LIMIT to force an index-ordered scan regardless of the
    estimate.
    """
    t = Target
    c = TargetConstraint
    r = candidate_cols

    sat = _constraint_actively_satisfied(env, c)

    # Gate: exclude any target that declares a constraint the request does not
    # actively satisfy. Expressed as NOT EXISTS so PostgreSQL uses an anti-join
    # that short-circuits on the first unsatisfied constraint.
    constraint_fail = select(1).where(c.target_id == t.id, not_(sat))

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
            r.component_id,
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

    # Phase 2: best (release, target) pair within the winning version's tie
    # group, re-fetched straight from Release (see docstring).
    r2 = Release
    best_target = _best_target_lateral(env)
    bt = best_target.c

    best_pair = (
        select(
            r2.component_id,
            r2.id.label("release_id"),
            bt.target_id,
        )
        .join(best_target, literal(True))
        .where(
            r2.component_id == bv.component_id,
            r2.major == bv.major,
            r2.minor == bv.minor,
            r2.patch == bv.patch,
            r2.extra == bv.extra,
            r2.prerelease.is_(None) == bv.stable,
            r2.prerelease.is_not_distinct_from(bv.prerelease),
        )
        .order_by(
            bt.spec.desc(),
            bt.has_os.desc(),
            bt.has_arch.desc(),
            bt.target_id.asc(),
        )
        # Release appears again in the enclosing artifacts query (the final
        # outer join that renders versions); keep this subquery's Release in
        # its own FROM instead of letting auto-correlation fold it into an
        # outer reference.
        .correlate_except(r2)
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
    env: _EnvBinds,
) -> LateralFromClause:
    """Best environment-compatible target across all releases of the component."""
    r = Release
    candidates = (
        select(r)
        .where(r.component_id == component_id_expr)
        .subquery("candidate_releases")
    )

    return _resolve_best_target_for_candidates(candidates.c, env)


def _is_exact_pin(
    min_version: DatabaseVersionInfo,
    max_version: DatabaseVersionInfo,
) -> bool:
    """
    True when the bounds pin one exact version: equal on every field the
    match predicates filter on. `build` and `original` are cosmetic here -
    resolution never filters on them - so bounds differing only there
    still pin.
    """
    return (
        min_version.major == max_version.major
        and min_version.minor == max_version.minor
        and min_version.patch == max_version.patch
        and min_version.extra == max_version.extra
        and min_version.prerelease == max_version.prerelease
    )


def _resolve_best_target_for_pin(
    component_id_expr: ColumnElement[int] | InstrumentedAttribute[int],
    env: _EnvBinds,
    stable: bool,
) -> LateralFromClause:
    """
    Best environment-compatible target for one exactly-pinned version
    (bind parameters `pin_major`..`pin_extra`, plus `pin_prerelease` when
    `stable` is False - `stable` shapes the SQL as `prerelease IS NULL`,
    which keeps the partial stable index eligible).

    Split from the range path twice over. Per-column equality predicates
    get accurate per-column selectivity, where the logically equivalent
    `>=`/`<=` row-comparison pair is estimated from its leading column only
    - bad enough to cost the scan its index on a large catalog. And with
    every candidate sharing the pinned version tuple, the two-phase
    best-version probe in `_resolve_best_target_for_candidates` cannot
    change the answer, so a single release probe with the same target
    tie-breaks replaces both phases.
    """
    r = Release
    best_target = _best_target_lateral(env)
    bt = best_target.c

    prerelease_match = (
        r.prerelease.is_(None)
        if stable
        else (r.prerelease == bindparam("pin_prerelease", type_=ARRAY(Text())))
    )

    return (
        select(
            r.component_id,
            r.id.label("release_id"),
            bt.target_id,
        )
        .join(best_target, literal(True))
        .where(
            r.component_id == component_id_expr,
            r.major == bindparam("pin_major", type_=Integer()),
            r.minor == bindparam("pin_minor", type_=Integer()),
            r.patch == bindparam("pin_patch", type_=Integer()),
            r.extra == bindparam("pin_extra", type_=ARRAY(Integer())),
            prerelease_match,
        )
        .order_by(
            bt.spec.desc(),
            bt.has_os.desc(),
            bt.has_arch.desc(),
            bt.target_id.asc(),
        )
        # Same as phase 2 of `_resolve_best_target_for_candidates`: Release
        # appears again in the enclosing artifacts query, so keep this
        # subquery's Release in its own FROM.
        .correlate_except(r)
        .limit(1)
        .lateral()
    )


def _resolve_best_target_for_release_range(
    component_id_expr: ColumnElement[int] | InstrumentedAttribute[int],
    env: _EnvBinds,
    has_min: bool,
    has_max: bool,
) -> LateralFromClause:
    """
    Best environment-compatible target among releases within the bounds
    named `min_*`/`max_*` (exact pins never reach here - they take the
    single-probe pin path, dispatched in `resolve_artifacts_query`).
    """
    r = Release
    conditions = [r.component_id == component_id_expr]

    if has_min:
        conditions.append(_version_prefix_gte_bound(r.__table__.c, "min"))
        conditions.append(_version_gte_bound(r.__table__.c, "min"))

    if has_max:
        conditions.append(_version_prefix_lte_bound(r.__table__.c, "max"))
        conditions.append(_version_lte_bound(r.__table__.c, "max"))

    candidates = (
        select(r)
        .where(*conditions)
        .subquery("candidate_release_range")
    )

    return _resolve_best_target_for_candidates(candidates.c, env)


def _resolve_best_target_for_dependency(
    component_id_expr: ColumnElement[int] | InstrumentedAttribute[int],
    env: _EnvBinds,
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


def _resolve_target_tree(
    root_target: FromClause,
    env: _EnvBinds,
) -> Subquery:
    """
    Walk the root target's dependency tree and return its unique edges:
    (component, release, target, parent target, lower bound). The root has
    a NULL parent and bound.

    Unresolved and conflicting dependencies are kept as separate rows.
    """
    d = TargetDependency
    dc = TargetDependencyConstraint

    resolved = (
        select(
            root_target.c.component_id,
            root_target.c.release_id,
            root_target.c.target_id,
            # Typed NULLs: this term fixes the CTE's column types.
            cast(null(), BigInteger()).label("parent_target_id"),
            *(
                cast(null(), type_).label(name)
                for name, type_ in _MIN_BOUND_COLUMNS
            ),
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
            resolved.c.target_id,
            *(getattr(d, name) for name, _ in _MIN_BOUND_COLUMNS),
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

    # The path only prevents cycles. DISTINCT collapses an edge repeated
    # because its parent was reached over several paths. Distinct edges,
    # conflicts and unresolved dependencies stay, for the caller to judge.
    resolved_unique = (
        select(
            resolved.c.component_id,
            resolved.c.release_id,
            resolved.c.target_id,
            resolved.c.parent_target_id,
            *(resolved.c[name] for name, _ in _MIN_BOUND_COLUMNS),
        )
        .distinct()
        .subquery("resolved_unique")
    )

    return resolved_unique


def _resolve_artifacts_query_for_target(
    root_target: LateralFromClause,
    env: _EnvBinds,
) -> ArtifactsSelect:
    """Walk a root target's dependency tree and select its artifacts."""
    comp = Component
    r = Release
    a = Artifact

    resolved_unique = _resolve_target_tree(root_target, env)

    # Join a target's artifacts onto one incoming edge only, so they are
    # not repeated per edge.
    ranked = (
        select(
            resolved_unique,
            func.row_number()
            .over(
                partition_by=resolved_unique.c.target_id,
                order_by=resolved_unique.c.parent_target_id.asc().nulls_first(),
            )
            .label("edge_rank"),
        )
        .subquery("resolved_ranked")
    )
    ru = ranked.c

    return (
        select(
            comp.name.label("component"),
            r.original.label("version"),
            a,
            ru.target_id,
            ru.parent_target_id,
            r.major.label("release_major"),
            r.minor.label("release_minor"),
            r.patch.label("release_patch"),
            r.extra.label("release_extra"),
            r.prerelease.label("release_prerelease"),
            *(ru[name] for name, _ in _MIN_BOUND_COLUMNS),
        )
        .select_from(ranked)
        .join(comp, comp.id == ru.component_id)
        .outerjoin(r, r.id == ru.release_id)
        .outerjoin(a, and_(a.target_id == ru.target_id, ru.edge_rank == 1))
        .order_by(comp.name, a.storage_path)
    )


def resolve_target_tree_query(
    target_id: int,
    env: Env,
) -> Select[TreeRow]:
    """Resolve a stored target and its full dependency tree for ``env``."""
    env_binds = _env_binds(_env_constraint_kinds(env))
    root_target = (
        select(
            Release.component_id,
            Target.release_id,
            Target.id.label("target_id"),
        )
        .join(Release, Release.id == Target.release_id)
        .where(Target.id == target_id)
        .subquery("root_target")
    )
    return select(_resolve_target_tree(root_target, env_binds))


def resolve_target_tree_params(env: Env) -> dict[str, Any]:
    """Return environment bind values for ``resolve_target_tree_query``."""
    return _env_params(env)


type RootMode = Literal[
    "latest",
    "pin_stable",
    "pin_prerelease",
    "min",
    "max",
    "min_max",
]


def _root_mode(
    min_version: DatabaseVersionInfo | None,
    max_version: DatabaseVersionInfo | None,
) -> RootMode:
    """
    Classify a request's version bounds into a root-pick strategy.

    The single place that decides pin-vs-range: `QueryShape.for_request`
    (which SQL to build) and `resolve_artifacts_params` (which binds to
    supply) both route through here, so a statement and its parameters can
    never disagree about which bounds the SQL names.
    """
    if min_version is None and max_version is None:
        return "latest"

    if (
        min_version is not None
        and max_version is not None
        and _is_exact_pin(min_version, max_version)
    ):
        return (
            "pin_stable" if min_version.prerelease is None else "pin_prerelease"
        )

    if min_version is not None:
        return "min_max" if max_version is not None else "min"

    return "max"


@dataclass(slots=True, frozen=True)
class QueryShape:
    """
    The discrete choices that shape the resolve query's SQL text.

    Everything else about a request - component name, os/arch, constraint
    names and values, version bound values - is a named bind parameter, so
    all requests sharing a shape can share one built statement. Building
    costs far more than executing, so callers serving many requests should
    keep one statement per shape; this type is hashable to be a map key.
    Caching is deliberately left to the caller, not done here.
    """
    root: RootMode
    constraint_kinds: tuple[bool, ...] = ()

    @classmethod
    def for_request(
        cls,
        env: Env,
        min_version: DatabaseVersionInfo | None = None,
        max_version: DatabaseVersionInfo | None = None,
    ) -> Self:
        """The shape needed for this environment and these version bounds."""
        return cls(
            root=_root_mode(min_version, max_version),
            constraint_kinds=_env_constraint_kinds(env),
        )


def resolve_artifacts_query(
    shape: QueryShape,
) -> ArtifactsSelect:
    """
    Build the statement for one query shape, resolving a component and its
    dependencies to `ArtifactRow`s, one per artifact and incoming edge. Execute it
    with `resolve_artifacts_params` for the same request, as
    `session.execute(statement, parameters)`.

    If the shape carries no version bounds the newest compatible release is
    chosen; otherwise the newest release within the bounds is chosen (an
    exact pin being equal bounds).

    Unresolved dependencies appear as rows with NULL version and artifact;
    conflicting dependencies are kept as well. A missing or incompatible
    root component yields an empty result.

    The result depends only on `shape` and is safe to reuse; callers that
    hold on to one must treat it as immutable.
    """
    env = _env_binds(shape.constraint_kinds)
    comp = Component

    # Scalar subquery, not a CTE joined against `release`: compiles to an
    # InitPlan Param (pseudoconstant), keeping `release` on the driving
    # side of the scan below instead of the inner side of a join, which
    # preserves ix_release_semver's order for ORDER BY ... LIMIT 1.
    root_component_id = (
        select(comp.id)
        .where(comp.name == bindparam("component_name", type_=Text()))
        .scalar_subquery()
    )

    root = shape.root
    match root:
        case "latest":
            root_target = _resolve_best_target_for_component(
                component_id_expr=root_component_id,
                env=env,
            )
        case "pin_stable" | "pin_prerelease":
            root_target = _resolve_best_target_for_pin(
                component_id_expr=root_component_id,
                env=env,
                stable=root == "pin_stable",
            )
        case _:
            root_target = _resolve_best_target_for_release_range(
                component_id_expr=root_component_id,
                env=env,
                has_min=root in ("min", "min_max"),
                has_max=root in ("max", "min_max"),
            )

    return _resolve_artifacts_query_for_target(root_target, env)


def resolve_artifacts_params(
    component_name: str,
    env: Env,
    min_version: DatabaseVersionInfo | None = None,
    max_version: DatabaseVersionInfo | None = None,
) -> dict[str, Any]:
    """
    Execution-time values for the statement built from
    `QueryShape.for_request(env, min_version, max_version)`. Pass the same
    arguments to both, or the statement will name binds this does not
    supply.
    """
    params: dict[str, Any] = {
        "component_name": component_name,
        **_env_params(env),
    }

    # Which binds the statement declares follows from the mode alone, so
    # select them by mode rather than by re-testing the bounds - that is
    # what keeps parameters and SQL from ever disagreeing. The `is not
    # None` guards are implied by the mode and only narrow types.
    root = _root_mode(min_version, max_version)

    if root in ("pin_stable", "pin_prerelease") and min_version is not None:
        params |= {
            "pin_major": min_version.major,
            "pin_minor": min_version.minor,
            "pin_patch": min_version.patch,
            "pin_extra": min_version.extra,
        }
        if root == "pin_prerelease":
            params["pin_prerelease"] = min_version.prerelease
    else:
        if root in ("min", "min_max") and min_version is not None:
            params |= _bound_params("min", min_version)
        if root in ("max", "min_max") and max_version is not None:
            params |= _bound_params("max", max_version)

    return params
