"""
Opt-in performance regression tests for the resolver query.

Skipped by default (bulk-inserts hundreds of thousands of rows). Run with:

    pytest --run-perf -m perf [-s]

-s shows progress/timing live; not needed to run the tests.

Each test checks two things: the plan shape via a non-executing
`EXPLAIN (FORMAT JSON)` (catches any `release`/`target` seq scan - the
machine-independent half of "did this regress"), and real end-to-end
timing via an actual `resolve()` call, so a regression that only slows
PostgreSQL's planning phase doesn't slip through. Timing uses a generous
ceiling: good runs land in ~10-20ms, regressions in the hundreds of ms to
low seconds.

Optionally, add `--perf-stat` (requires `--run-perf` and `-s`) to also run
warmed-up timing loops after that regression check and print aggregate
statistics. Those samples are informational only and are not part of the
pass/fail threshold.

The million-row backlog is seeded once per session (committed, outside
the per-test rollback) and reused by every test below.

Logging goes through this module's own handler, not pytest's --log-cli:
that's session-wide and would change every other test's output too.
"""

from collections.abc import Generator
from dataclasses import dataclass
import logging
import statistics
import time

import pytest
from sqlalchemy import Select, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from core.models import Artifact, Component
from core.parser import DatabaseVersionInfo
from core.resolver import (
    Env,
    QueryShape,
    resolve_artifacts_params,
    resolve_artifacts_query,
)

from .db_factories import (
    ResolveRow,
    find_plan_nodes,
    make_component,
    make_dependency,
    make_release,
    make_target,
    resolve,
)

pytestmark = pytest.mark.perf

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)
# Own handler, no propagation: isolates this from pytest's --log-cli (see
# module docstring) and avoids double-printing through root's handlers.
logger.propagate = False
_handler = logging.StreamHandler()
_handler.setFormatter(logging.Formatter("PERF  %(message)s"))
logger.addHandler(_handler)

WINDOWS = Env(os="windows", arch="amd64", constraints={})
LINUX = Env(os="linux", arch="amd64", constraints={})

# Good runs: ~10-15ms. Verified regressions at this row count: 1.7-2.9s.
# Wide margin either way without being loose enough to stop catching them.
_FAST_SECONDS = 0.5

# Optional --perf-stat sampling (excluded from the regression assertion).
_STAT_WARMUPS = 3
_STAT_SAMPLES = 10

_BACKLOG_COUNT = 1_000_000
_BACKLOG_NAME = "perf-shared-backlog"


@dataclass(slots=True)
class _PerfStatState:
    """Mutable holder so --perf-stat can be toggled per test without globals."""
    enabled: bool = False


# Set by the autouse fixture below so helpers can see --perf-stat without
# threading pytestconfig through every call site.
_perf_stat = _PerfStatState()


@pytest.fixture(autouse=True)
def _capture_perf_stat(  # pyright: ignore[reportUnusedFunction]
    pytestconfig: pytest.Config,
) -> Generator[None, None, None]:
    previous = _perf_stat.enabled
    _perf_stat.enabled = bool(pytestconfig.getoption("--perf-stat"))
    try:
        yield
    finally:
        _perf_stat.enabled = previous


@dataclass(frozen=True, slots=True)
class PerfBacklog:
    """Stable identifiers for the session-scoped synthetic backlog."""
    component_id: int
    component_name: str


def _bulk_insert_releases(
    session: Session,
    component_id: int,
    count: int,
    major: int,
    minor: int,
) -> None:
    """
    Bulk-insert `count` synthetic releases via raw SQL - the ORM's
    per-row session.add() is far too slow at these row counts.
    """
    session.execute(
        text(
            """
            INSERT INTO release (component_id, original, major, minor, patch, extra, prerelease)
            SELECT :component_id, 'perf-synthetic-' || g, :major, :minor, g, ARRAY[]::int[], NULL
            FROM generate_series(1, :count) AS g
            """
        ),
        {
            "component_id": component_id,
            "major": major,
            "minor": minor,
            "count": count,
        },
    )


def _bulk_insert_targets(
    session: Session, component_id: int, os: str | None, arch: str | None
) -> None:
    """Give every synthetic release of `component_id` one target each."""
    session.execute(
        text(
            """
            INSERT INTO target (release_id, os, arch)
            SELECT r.id, :os, :arch FROM release r
            WHERE r.component_id = :component_id AND r.original LIKE 'perf-synthetic-%'
            """
        ),
        {"component_id": component_id, "os": os, "arch": arch},
    )


def _analyze(session: Session) -> None:
    session.execute(text("ANALYZE release, target"))


@pytest.fixture(scope="session")
def perf_backlog(pg_engine: Engine) -> Generator[PerfBacklog, None, None]:
    """
    One Linux/amd64 million-row backlog, committed once for the whole
    session (outside the per-test rollback) so every test can reuse it.
    """
    logger.info(
        "Preparing shared %s-row backlog (once for this session)...",
        f"{_BACKLOG_COUNT:,}",
    )
    start = time.perf_counter()
    with Session(pg_engine) as session:
        component = make_component(session, _BACKLOG_NAME)
        _bulk_insert_releases(
            session, component.id, count=_BACKLOG_COUNT, major=1, minor=0
        )
        _bulk_insert_targets(session, component.id, os="linux", arch="amd64")
        _analyze(session)
        session.commit()
        logger.info("Backlog ready in %.1fs", time.perf_counter() - start)
        yield PerfBacklog(
            component_id=component.id,
            component_name=component.name,
        )


def _shared_component(session: Session, backlog: PerfBacklog) -> Component:
    """Attach the committed shared component to the current test session."""
    component = session.get(Component, backlog.component_id)
    assert component is not None
    return component


def _plan_shape(
    session: Session,
    stmt: Select[tuple[str, str, Artifact]],
    params: dict[str, object],
) -> dict[str, object]:
    """
    EXPLAIN (FORMAT JSON), no ANALYZE - never executes the query, just asks
    PostgreSQL what it would do. Goes through the raw DBAPI cursor with real
    parameter binding rather than literal_binds text substitution, since a
    pinned version's empty `extra` array can't be literal-rendered with a
    type PostgreSQL can infer; binding sidesteps that entirely.

    No ANALYZE means no "Actual Rows", only the planner's "Plan Rows"
    estimate - still reliable here, since a bare Seq Scan always reads the
    whole table, so its estimate comes from table statistics regardless.
    """
    compiled = stmt.compile(dialect=postgresql.dialect())
    raw_cursor = session.connection().connection.cursor()
    raw_cursor.execute(
        f"EXPLAIN (FORMAT JSON) {compiled}", {**compiled.params, **params}
    )
    row = raw_cursor.fetchone()
    assert row is not None, "EXPLAIN returned no row"
    return row[0][0]["Plan"]


def _time_resolution(
    session: Session,
    component_name: str,
    env: Env,
    min_version: DatabaseVersionInfo | None,
    max_version: DatabaseVersionInfo | None,
) -> tuple[list[ResolveRow], float]:
    """
    Real end-to-end resolution - the cost an actual caller pays, not
    just PostgreSQL's internal execution-phase timer.
    """
    start = time.perf_counter()
    rows = resolve(
        session, component_name, env,
        min_version=min_version, max_version=max_version,
    )
    elapsed = time.perf_counter() - start
    return rows, elapsed


def _report_timing_stats(
    session: Session,
    component_name: str,
    env: Env,
    min_version: DatabaseVersionInfo | None,
    max_version: DatabaseVersionInfo | None,
) -> None:
    """
    Optional warmed-up multi-run timing summary for --perf-stat.

    Warm-ups are discarded; measured samples are kept in full (no outlier
    trimming). Informational only - does not assert against a threshold.
    """
    for _ in range(_STAT_WARMUPS):
        _time_resolution(
            session, component_name, env, min_version, max_version,
        )

    samples: list[float] = []
    for _ in range(_STAT_SAMPLES):
        _, elapsed = _time_resolution(
            session, component_name, env, min_version, max_version,
        )
        samples.append(elapsed)

    mean = statistics.fmean(samples)
    stdev = statistics.stdev(samples) if len(samples) > 1 else 0.0
    logger.info(
        "resolve(%r) stats over %d samples after %d warm-ups: "
        "mean=%.1fms stdev=%.1fms min=%.1fms max=%.1fms",
        component_name,
        len(samples),
        _STAT_WARMUPS,
        mean * 1000,
        stdev * 1000,
        min(samples) * 1000,
        max(samples) * 1000,
    )


def _assert_fast_and_narrow(
    session: Session,
    component_name: str,
    env: Env,
    min_version: DatabaseVersionInfo | None = None,
    max_version: DatabaseVersionInfo | None = None,
) -> list[ResolveRow]:
    # Built per call rather than via a map: this runs once per test for a
    # single non-executing EXPLAIN, and the timed path below goes through
    # `resolve()`, which does reuse statements.
    stmt = resolve_artifacts_query(
        QueryShape.for_request(env, min_version, max_version)
    )
    params = resolve_artifacts_params(
        component_name=component_name, env=env,
        min_version=min_version, max_version=max_version,
    )
    plan = _plan_shape(session, stmt, params)
    rows, elapsed = _time_resolution(
        session, component_name, env, min_version, max_version,
    )
    logger.info("resolve(%r) ran in %.1fms", component_name, elapsed * 1000)

    assert elapsed < _FAST_SECONDS, (
        f"resolving {component_name!r} took {elapsed:.3f}s, expected well "
        f"under {_FAST_SECONDS}s - looks like the query regressed to "
        "scanning proportional to catalog size rather than the winning row"
    )

    # Flag ANY seq scan on these tables - legitimate plans only ever reach
    # release/target through indexed per-row probes. Deliberately not
    # filtered on the estimated Plan Rows: a selectivity misestimate can
    # plan a full seq scan while estimating almost no rows survive its
    # filter, which is exactly the regression this guards against.
    seq_scans = find_plan_nodes(
        plan,
        lambda n: n.get("Node Type") in {"Seq Scan", "Parallel Seq Scan"}
        and n.get("Relation Name") in {"release", "target"},
    )
    assert not seq_scans, (
        f"resolving {component_name!r} would sequentially scan "
        f"{[n.get('Relation Name') for n in seq_scans]} - the fix that "
        "keeps target/release reachable only via an indexed, per-row "
        f"probe has regressed:\n{seq_scans}"
    )

    if _perf_stat.enabled:
        _report_timing_stats(
            session, component_name, env, min_version, max_version,
        )

    return rows


def _assert_resolved(
    rows: list[ResolveRow], component_name: str, expected_version: str
) -> None:
    """
    Alongside "fast": a query gone silently empty, or one that picked
    the wrong release, would still pass the timing/plan-shape checks -
    those only verify HOW the answer was found, not WHICH one.
    """
    versions = [version for name, version, _ in rows if name == component_name]
    assert versions == [expected_version], (
        f"expected {component_name!r} to resolve to {expected_version!r}, "
        f"got {versions!r} (full result: {rows!r})"
    )


def test_root_pick_stays_fast_despite_incompatible_target_backlog(
    db_session: Session,
    perf_backlog: PerfBacklog,
) -> None:
    """
    The bug this suite catches: a sort above the release<->target join can
    drain the whole backlog before LIMIT 1 stops it, when many newer
    releases lack a compatible target (see resolver.py's
    `_resolve_best_target_for_candidates`). Resolves under Windows against
    the (Linux-only) shared backlog, so targets are incompatible but still
    present in the join input.
    """
    app = _shared_component(db_session, perf_backlog)
    winner = make_release(db_session, app, major=1, minor=99, patch=0)
    make_target(db_session, winner, os=None, arch=None)

    rows = _assert_fast_and_narrow(db_session, app.name, WINDOWS)
    _assert_resolved(rows, app.name, winner.original)


def test_dependency_pick_stays_fast_despite_incompatible_target_backlog(
    db_session: Session,
    perf_backlog: PerfBacklog,
) -> None:
    """Same shape as the root-pick case above, through a dependency edge."""
    app = make_component(db_session, "perf-dep-app")
    app_release = make_release(db_session, app, 1, 0, 0)
    app_target = make_target(db_session, app_release,
                             os="windows", arch="amd64")

    lib = _shared_component(db_session, perf_backlog)
    make_dependency(db_session, app_target, lib, min_major=1)

    winner = make_release(db_session, lib, major=1, minor=99, patch=0)
    make_target(db_session, winner, os=None, arch=None)

    rows = _assert_fast_and_narrow(db_session, "perf-dep-app", WINDOWS)
    _assert_resolved(rows, lib.name, winner.original)


def test_bounded_dependency_growth_stays_fast(
    db_session: Session,
    perf_backlog: PerfBacklog,
) -> None:
    """
    Upper-bounded dependency (the realistic pattern this schema uses)
    shouldn't slow down as out-of-range releases pile up on the
    dependency.
    """
    app = make_component(db_session, "perf-bounded-app")
    app_release = make_release(db_session, app, 1, 0, 0)
    app_target = make_target(db_session, app_release,
                             os="windows", arch="amd64")

    lib = _shared_component(db_session, perf_backlog)
    make_dependency(
        db_session, app_target, lib, max_major=0, max_minor=2, max_patch=9
    )

    winner = make_release(db_session, lib, 0, 2, 9)
    make_target(db_session, winner, os=None, arch=None)

    # Backlog is major=1 (> max_major=0) - pruned by the index, not walked;
    # target platform is irrelevant once the bound excludes those rows.
    rows = _assert_fast_and_narrow(db_session, "perf-bounded-app", WINDOWS)
    _assert_resolved(rows, lib.name, winner.original)


def test_unbounded_dependency_growth_stays_fast(
    db_session: Session,
    perf_backlog: PerfBacklog,
) -> None:
    """
    A dependency with only a lower bound, so nothing prunes the range -
    early exit has to come from index order, not from narrowing.
    """
    app = make_component(db_session, "perf-unbounded-app")
    app_release = make_release(db_session, app, 1, 0, 0)
    app_target = make_target(db_session, app_release, os="linux", arch="amd64")

    lib = _shared_component(db_session, perf_backlog)
    make_dependency(db_session, app_target, lib, min_major=1)

    winner = make_release(db_session, lib, major=1, minor=99, patch=0)
    make_target(db_session, winner, os="linux", arch="amd64")

    rows = _assert_fast_and_narrow(db_session, "perf-unbounded-app", LINUX)
    _assert_resolved(rows, lib.name, winner.original)


def test_root_pick_growth_stays_fast(
    db_session: Session,
    perf_backlog: PerfBacklog,
) -> None:
    """
    Root component's release count growing, with compatible targets
    throughout (unlike the drain test above), shouldn't cost more.
    """
    app = _shared_component(db_session, perf_backlog)
    winner = make_release(db_session, app, major=1, minor=99, patch=0)
    make_target(db_session, winner, os="linux", arch="amd64")

    rows = _assert_fast_and_narrow(db_session, app.name, LINUX)
    _assert_resolved(rows, app.name, winner.original)


def test_pinned_version_pick_stays_fast(
    db_session: Session,
    perf_backlog: PerfBacklog,
) -> None:
    """
    Pinned version narrows to one release by equality before anything
    else runs - trivially fast regardless of history size.
    """
    app = _shared_component(db_session, perf_backlog)
    winner = make_release(db_session, app, major=1, minor=99, patch=0)
    make_target(db_session, winner, os="linux", arch="amd64")

    version = DatabaseVersionInfo(
        major=1, minor=99, patch=0, extra=[], prerelease=None, build=None,
        original=winner.original,
    )
    rows = _assert_fast_and_narrow(
        db_session, app.name, LINUX, min_version=version, max_version=version,
    )
    _assert_resolved(rows, app.name, winner.original)


def test_version_range_pick_stays_fast(
    db_session: Session,
    perf_backlog: PerfBacklog,
) -> None:
    """
    A genuine range (bounds differ, so no pin fast path). The
    row-comparison bounds carry poor selectivity estimates (PostgreSQL
    reads them from the leading column only), which must not cost any
    phase its index - phase 2 especially, which has no ORDER BY ... LIMIT
    to force an ordered index scan regardless of the estimate.
    """
    app = _shared_component(db_session, perf_backlog)

    def bound(patch: int) -> DatabaseVersionInfo:
        return DatabaseVersionInfo(
            major=1, minor=0, patch=patch, extra=[], prerelease=None,
            build=None, original=f"1.0.{patch}",
        )

    rows = _assert_fast_and_narrow(
        db_session, app.name, LINUX,
        min_version=bound(400_000), max_version=bound(600_000),
    )
    _assert_resolved(rows, app.name, "perf-synthetic-600000")
