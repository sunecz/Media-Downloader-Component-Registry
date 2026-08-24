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

Best effort is made to keep the query fast. It uses a single SQL query with
a recursive CTE, lateral joins, an anti-join, and subqueries to minimize
unnecessary work, avoid cycles, and reduce data transfer.
"""

from collections.abc import Mapping
from dataclasses import dataclass

from sqlalchemy import (
    Integer,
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


def _bound_tuple(version: DatabaseVersionInfo) -> Tuple:
    """
    Literal comparison tuple for a fully-specified version bound, shaped
    like `_candidate_tuple` so the two compare directly.
    """
    return tuple_(
        literal(version.major),
        literal(version.minor),
        literal(version.patch),
        pg_array(version.extra, type_=Integer()),
        literal(version.prerelease is None),
        pg_array(version.prerelease or [], type_=Text()),
    )


def _version_gte_bound(
    r: ReadOnlyColumnCollection[str, KeyedColumnElement[Release]],
    bound: DatabaseVersionInfo,
) -> ColumnElement[bool]:
    """True if `r` is at or above the literal version bound."""
    return _candidate_tuple(r) >= _bound_tuple(bound)


def _version_lte_bound(
    r: ReadOnlyColumnCollection[str, KeyedColumnElement[Release]],
    bound: DatabaseVersionInfo,
) -> ColumnElement[bool]:
    """True if `r` is at or below the literal version bound."""
    return _candidate_tuple(r) <= _bound_tuple(bound)


def _version_prefix_gte_bound(
    r: ReadOnlyColumnCollection[str, KeyedColumnElement[Release]],
    bound: DatabaseVersionInfo,
) -> ColumnElement[bool]:
    """Sargable relaxation of `_version_gte_bound` over (major, minor, patch)."""
    return tuple_(r.major, r.minor, r.patch) >= tuple_(
        literal(bound.major), literal(bound.minor), literal(bound.patch),
    )


def _version_prefix_lte_bound(
    r: ReadOnlyColumnCollection[str, KeyedColumnElement[Release]],
    bound: DatabaseVersionInfo,
) -> ColumnElement[bool]:
    """Same as `_version_prefix_gte_bound`, for the upper bound."""
    return tuple_(r.major, r.minor, r.patch) <= tuple_(
        literal(bound.major), literal(bound.minor), literal(bound.patch),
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


def _best_target_lateral(env: Env) -> LateralFromClause:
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
    env: Env,
    version: DatabaseVersionInfo,
) -> LateralFromClause:
    """
    Best environment-compatible target for one exactly-pinned version.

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
        if version.prerelease is None
        else (r.prerelease == version.prerelease)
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
            r.major == version.major,
            r.minor == version.minor,
            r.patch == version.patch,
            r.extra == version.extra,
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
    env: Env,
    min_version: DatabaseVersionInfo | None,
    max_version: DatabaseVersionInfo | None,
) -> LateralFromClause:
    """
    Best environment-compatible target among releases within [min, max].
    Equal bounds are an exact pin and take the single-probe pin path.
    """
    if (
        min_version is not None
        and max_version is not None
        and _is_exact_pin(min_version, max_version)
    ):
        return _resolve_best_target_for_pin(component_id_expr, env, min_version)

    r = Release
    conditions = [r.component_id == component_id_expr]

    if min_version is not None:
        conditions.append(_version_prefix_gte_bound(r.__table__.c, min_version))
        conditions.append(_version_gte_bound(r.__table__.c, min_version))

    if max_version is not None:
        conditions.append(_version_prefix_lte_bound(r.__table__.c, max_version))
        conditions.append(_version_lte_bound(r.__table__.c, max_version))

    candidates = (
        select(r)
        .where(*conditions)
        .subquery("candidate_release_range")
    )

    return _resolve_best_target_for_candidates(candidates.c, env)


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
    min_version: DatabaseVersionInfo | None = None,
    max_version: DatabaseVersionInfo | None = None,
) -> Select[tuple[str, str, Artifact]]:
    """
    Build a query that resolves component_name and its dependencies to
    rows of (component name, version, artifact). If both bounds are
    omitted, the newest compatible release is chosen; otherwise the newest
    release within [min_version, max_version] is chosen (an exact pin is
    min_version == max_version).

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

    if min_version is not None or max_version is not None:
        root_target = _resolve_best_target_for_release_range(
            component_id_expr=root_component_id,
            env=env,
            min_version=min_version,
            max_version=max_version,
        )
    else:
        root_target = _resolve_best_target_for_component(
            component_id_expr=root_component_id,
            env=env,
        )

    return _resolve_artifacts_query_for_target(root_target, env)
