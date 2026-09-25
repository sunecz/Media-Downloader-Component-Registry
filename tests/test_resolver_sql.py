"""Behavioral resolver tests against a live throwaway Postgres."""

from typing import Any

from sqlalchemy import Select, literal, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session

from api.services.resolver import _to_artifacts  # pyright: ignore[reportPrivateUsage]
from core.models import Component, Release, Target
from core.parser import DatabaseVersionInfo
from core.resolver import (
    Env,
    QueryShape,
    _env_binds,  # pyright: ignore[reportPrivateUsage]
    _env_constraint_kinds,  # pyright: ignore[reportPrivateUsage]
    _env_params,  # pyright: ignore[reportPrivateUsage]
    _resolve_best_target_for_candidates,  # pyright: ignore[reportPrivateUsage]
    resolve_artifacts_params,
    resolve_artifacts_query,
)
from .db_factories import (
    ResolveRow,
    add_dependency_int_constraint,
    add_int_constraint,
    add_str_constraint,
    explain_plan,
    find_plan_nodes,
    make_artifact,
    make_component,
    make_dependency,
    make_release,
    make_target,
    resolve,
)

LINUX = Env(os="linux", arch="amd64", constraints={})

type VersionSpec = tuple[int, int,
                         int] | tuple[int, int, int, list[str] | None]


def _lib_with_releases(
    session: Session,
    versions: list[VersionSpec],
    *,
    os: str = "linux",
    arch: str = "amd64",
    lib_name: str = "lib",
) -> tuple[Component, list[tuple[Release, Target]]]:
    """
    Create `lib` with one target+artifact per release.

    Each `versions` entry is `(major, minor, patch)` or
    `(major, minor, patch, prerelease)` where `prerelease` is `list[str]` or `None`.
    """
    lib = make_component(session, lib_name)
    releases: list[tuple[Release, Target]] = []
    for entry in versions:
        if len(entry) == 4:
            major, minor, patch, prerelease = entry
        else:
            major, minor, patch = entry
            prerelease = None
        release = make_release(
            session, lib, major, minor, patch, prerelease=prerelease
        )
        target = make_target(session, release, os=os, arch=arch)
        make_artifact(session, target, f"{lib_name}-{release.original}")
        releases.append((release, target))
    return lib, releases


def _app_depending_on(
    session: Session,
    lib: Component,
    *,
    os: str = "linux",
    arch: str = "amd64",
    app_name: str = "app",
    **bounds: Any,
) -> Component:
    """Create root `app` with a single target that depends on `lib`."""
    app = make_component(session, app_name)
    app_release = make_release(session, app, 1, 0, 0)
    app_target = make_target(session, app_release, os=os, arch=arch)
    make_artifact(session, app_target, f"{app_name}-1.0.0")
    make_dependency(session, app_target, lib, **bounds)
    return app


def _lib_rows(rows: list[ResolveRow]) -> list[ResolveRow]:
    return [r for r in rows if r[0] == "lib"]


# ---------------------------------------------------------------------------
# Version bound coalescing
# ---------------------------------------------------------------------------


def test_min_major_only_matches_regardless_of_minor_patch(db_session: Session) -> None:
    lib, _ = _lib_with_releases(
        db_session, [(1, 9, 0), (2, 0, 0), (2, 5, 9)]
    )
    _app_depending_on(db_session, lib, min_major=2)

    rows = resolve(db_session, "app", LINUX)
    lib_rows = _lib_rows(rows)
    assert len(lib_rows) == 1
    assert lib_rows[0][1] == "2.5.9"


def test_max_major_excludes_newer_major(db_session: Session) -> None:
    lib, _ = _lib_with_releases(
        db_session, [(2, 0, 0), (2, 5, 0), (3, 0, 0)]
    )
    _app_depending_on(db_session, lib, max_major=2)

    rows = resolve(db_session, "app", LINUX)
    lib_rows = _lib_rows(rows)
    assert len(lib_rows) == 1
    assert lib_rows[0][1] == "2.5.0"


def test_unbounded_upper_allows_very_large_major(db_session: Session) -> None:
    lib, _ = _lib_with_releases(db_session, [(1, 0, 0), (999999, 0, 0)])
    _app_depending_on(db_session, lib, min_major=1)

    rows = resolve(db_session, "app", LINUX)
    lib_rows = _lib_rows(rows)
    assert len(lib_rows) == 1
    assert lib_rows[0][1] == "999999.0.0"


def test_min_require_stable_excludes_prerelease(db_session: Session) -> None:
    lib, _ = _lib_with_releases(
        db_session,
        [
            (2, 0, 0, None),
            (2, 1, 0, ["S:rc", "N:000000000001"]),
        ],
    )
    _app_depending_on(db_session, lib, min_major=2, min_require_stable=True)

    rows = resolve(db_session, "app", LINUX)
    lib_rows = _lib_rows(rows)
    assert len(lib_rows) == 1
    assert lib_rows[0][1] == "2.0.0"


def test_no_stability_opinion_allows_prerelease(db_session: Session) -> None:
    lib, _ = _lib_with_releases(
        db_session,
        [(2, 1, 0, ["S:rc", "N:000000000001"])],
    )
    _app_depending_on(db_session, lib, min_major=2)

    rows = resolve(db_session, "app", LINUX)
    lib_rows = _lib_rows(rows)
    assert len(lib_rows) == 1
    assert lib_rows[0][1] == "2.1.0-rc.1"


# ---------------------------------------------------------------------------
# Constraint matching
# ---------------------------------------------------------------------------


def test_undeclared_constraint_dimension_excludes_target(db_session: Session) -> None:
    # Target requires windows_version_major, but the request omits that dimension.
    app = make_component(db_session, "app")
    release = make_release(db_session, app, 1, 0, 0)
    target = make_target(db_session, release, os="windows", arch="amd64")
    add_int_constraint(db_session, target, "windows_version_major", min_int=7)
    make_artifact(db_session, target, "app-constrained")

    env = Env(os="windows", arch="amd64", constraints={})
    rows = resolve(db_session, "app", env)
    assert rows == []


def test_int_constraint_range_includes_and_excludes(db_session: Session) -> None:
    app = make_component(db_session, "app")
    release = make_release(db_session, app, 1, 0, 0)
    target = make_target(db_session, release, os="windows", arch="amd64")
    add_int_constraint(
        db_session, target, "windows_version_major", min_int=7, max_int=None
    )
    make_artifact(db_session, target, "app-win7+")

    ok = Env(
        os="windows",
        arch="amd64",
        constraints={"windows_version_major": 7},
    )
    bad = Env(
        os="windows",
        arch="amd64",
        constraints={"windows_version_major": 6},
    )

    ok_rows = resolve(db_session, "app", ok)
    assert len(ok_rows) == 1
    artifact = ok_rows[0][2]
    assert artifact is not None
    assert artifact.storage_path == "app-win7+"

    assert resolve(db_session, "app", bad) == []


def test_str_constraint_exact_match(db_session: Session) -> None:
    app = make_component(db_session, "app")
    release = make_release(db_session, app, 1, 0, 0)
    target = make_target(db_session, release, os="linux", arch="amd64")
    add_str_constraint(db_session, target, "distro", "alpine")
    make_artifact(db_session, target, "app-alpine")

    alpine = Env(os="linux", arch="amd64", constraints={"distro": "alpine"})
    ubuntu = Env(os="linux", arch="amd64", constraints={"distro": "ubuntu"})

    alpine_rows = resolve(db_session, "app", alpine)
    assert len(alpine_rows) == 1
    artifact = alpine_rows[0][2]
    assert artifact is not None
    assert artifact.storage_path == "app-alpine"

    assert resolve(db_session, "app", ubuntu) == []


# ---------------------------------------------------------------------------
# Target ranking
# ---------------------------------------------------------------------------


def test_newer_generic_outranks_older_exact_constraint_match(
    db_session: Session,
) -> None:
    app = make_component(db_session, "app")

    old = make_release(db_session, app, 1, 0, 0)
    old_target = make_target(db_session, old, os="windows", arch="amd64")
    add_int_constraint(
        db_session, old_target, "windows_version_major", min_int=7
    )
    make_artifact(db_session, old_target, "app-1.0.0-exact")

    new = make_release(db_session, app, 2, 0, 0)
    new_target = make_target(db_session, new, os="windows", arch="amd64")
    make_artifact(db_session, new_target, "app-2.0.0-generic")

    env = Env(
        os="windows",
        arch="amd64",
        constraints={"windows_version_major": 7},
    )
    rows = resolve(db_session, "app", env)
    assert len(rows) == 1
    assert rows[0][1] == "2.0.0"
    artifact = rows[0][2]
    assert artifact is not None
    assert artifact.storage_path == "app-2.0.0-generic"


def test_same_release_exact_platform_beats_wildcard(db_session: Session) -> None:
    app = make_component(db_session, "app")
    release = make_release(db_session, app, 1, 0, 0)

    wildcard = make_target(db_session, release, os=None, arch=None)
    make_artifact(db_session, wildcard, "app-wildcard")

    exact = make_target(db_session, release, os="linux", arch="amd64")
    make_artifact(db_session, exact, "app-exact")

    rows = resolve(db_session, "app", LINUX)
    assert len(rows) == 1
    artifact = rows[0][2]
    assert artifact is not None
    assert artifact.storage_path == "app-exact"


# ---------------------------------------------------------------------------
# Plan-shape tests (structured EXPLAIN)
# ---------------------------------------------------------------------------


def _seed_constrained_app(session: Session) -> Env:
    app = make_component(session, "app")
    release = make_release(session, app, 1, 0, 0)
    target = make_target(session, release, os="windows", arch="amd64")
    add_int_constraint(
        session, target, "windows_version_major", min_int=7
    )
    make_artifact(session, target, "app-win")
    # Also seed a failing target so the anti-join has something to exclude.
    other = make_release(session, app, 1, 1, 0)
    other_target = make_target(session, other, os="windows", arch="amd64")
    add_int_constraint(
        session, other_target, "windows_version_major", min_int=10
    )
    make_artifact(session, other_target, "app-win10")
    return Env(
        os="windows", arch="amd64", constraints={"windows_version_major": 7}
    )


def _best_target_stmt(env: Env) -> tuple[Select[Any], dict[str, Any]]:
    """Executable SELECT wrapping the best-target LATERAL (no DISTINCT aggregates)."""
    lateral = _resolve_best_target_for_candidates(
        candidate_cols=Release.__table__.c,
        env=_env_binds(_env_constraint_kinds(env)),
    )
    stmt = (
        select(lateral)
        .select_from(Release)
        .outerjoin(lateral, literal(True))
    )
    return stmt, _env_params(env)


def test_constraint_gate_uses_anti_join(db_session: Session) -> None:
    # EXPLAIN the best-target select alone - the full artifacts query's DISTINCT
    # introduces Aggregate nodes unrelated to the constraint gate.
    env = _seed_constrained_app(db_session)
    stmt, params = _best_target_stmt(env)
    plan = explain_plan(db_session, stmt, params)

    anti = find_plan_nodes(plan, lambda n: n.get("Join Type") == "Anti")
    assert anti, "expected an Anti join in the plan for the constraint gate"

    aggregates = find_plan_nodes(
        plan,
        lambda n: n.get("Node Type")
        in {"Aggregate", "HashAggregate", "GroupAggregate"}
        # Specificity's correlated COUNT is a SubPlan Aggregate - allowed.
        and n.get("Parent Relationship") != "SubPlan",
    )
    assert not aggregates, (
        "constraint gate must not use GROUP BY/HAVING aggregate; "
        f"found {[n.get("Node Type") for n in aggregates]}"
    )


def test_specificity_is_evaluated_as_subplan(db_session: Session) -> None:
    env = _seed_constrained_app(db_session)
    stmt, params = _best_target_stmt(env)
    plan = explain_plan(db_session, stmt, params)

    subplans = find_plan_nodes(
        plan, lambda n: n.get("Parent Relationship") == "SubPlan"
    )
    assert subplans, "expected specificity to appear as a SubPlan node"


# ---------------------------------------------------------------------------
# End-to-end resolution
# ---------------------------------------------------------------------------


def _wildcard_app_target(
    session: Session,
) -> Target:
    app = make_component(session, "app")
    release = make_release(session, app, 1, 0, 0)
    target = make_target(session, release)
    make_artifact(session, target, "app-1.0.0")
    return target


def test_platform_scoped_dependency_is_pruned_outside_its_environment(
    db_session: Session,
) -> None:
    lib, _ = _lib_with_releases(
        db_session,
        [(1, 0, 0)],
        os="windows",
        lib_name="mp4decrypt",
    )
    app_target = _wildcard_app_target(db_session)
    make_dependency(
        db_session,
        app_target,
        lib,
        os="windows",
        arch="amd64",
    )

    windows = Env(os="windows", arch="amd64", constraints={})
    assert {row[0] for row in resolve(db_session, "app", windows)} == {
        "app",
        "mp4decrypt",
    }
    assert [row[0] for row in resolve(db_session, "app", LINUX)] == ["app"]
    windows_arm = Env(os="windows", arch="arm64", constraints={})
    assert [row[0] for row in resolve(db_session, "app", windows_arm)] == ["app"]


def test_matching_scoped_dependency_still_reports_unresolved_target(
    db_session: Session,
) -> None:
    lib = make_component(db_session, "lib")
    release = make_release(db_session, lib, 1, 0, 0)
    target = make_target(db_session, release, os="linux", arch="amd64")
    make_artifact(db_session, target, "lib-linux")

    app_target = _wildcard_app_target(db_session)
    make_dependency(db_session, app_target, lib, os="windows")

    windows = Env(os="windows", arch="amd64", constraints={})
    rows = resolve(db_session, "app", windows)
    assert ("lib", None, None) in [row[:3] for row in rows]


def test_dependency_constraints_select_independent_version_ranges(
    db_session: Session,
) -> None:
    lib, _ = _lib_with_releases(
        db_session,
        [(1, 0, 0), (2, 0, 0)],
        os="windows",
    )
    app_target = _wildcard_app_target(db_session)

    old = make_dependency(db_session, app_target, lib, max_major=1)
    add_dependency_int_constraint(
        db_session,
        old,
        "windows_version_major",
        max_int=9,
    )
    new = make_dependency(db_session, app_target, lib, min_major=2)
    add_dependency_int_constraint(
        db_session,
        new,
        "windows_version_major",
        min_int=10,
    )

    windows_7 = Env(
        os="windows",
        arch="amd64",
        constraints={"windows_version_major": 7},
    )
    windows_10 = Env(
        os="windows",
        arch="amd64",
        constraints={"windows_version_major": 10},
    )
    assert _lib_rows(resolve(db_session, "app", windows_7))[0][1] == "1.0.0"
    assert _lib_rows(resolve(db_session, "app", windows_10))[0][1] == "2.0.0"


def test_overlapping_dependency_scopes_keep_conflicting_versions(
    db_session: Session,
) -> None:
    lib, _ = _lib_with_releases(
        db_session,
        [(1, 0, 0), (2, 0, 0)],
        os="windows",
    )
    app_target = _wildcard_app_target(db_session)

    old = make_dependency(db_session, app_target, lib, max_major=1)
    add_dependency_int_constraint(
        db_session,
        old,
        "windows_version_major",
        min_int=7,
    )
    new = make_dependency(db_session, app_target, lib, min_major=2)
    add_dependency_int_constraint(
        db_session,
        new,
        "windows_version_major",
        min_int=7,
    )

    env = Env(
        os="windows",
        arch="amd64",
        constraints={"windows_version_major": 10},
    )
    assert {row[1] for row in _lib_rows(resolve(db_session, "app", env))} == {
        "1.0.0",
        "2.0.0",
    }


def test_unscoped_dependencies_on_split_targets_resolve_unchanged(
    db_session: Session,
) -> None:
    lib, _ = _lib_with_releases(db_session, [(1, 0, 0)])
    app = make_component(db_session, "app")
    release = make_release(db_session, app, 1, 0, 0)
    linux_target = make_target(db_session, release, os="linux", arch="amd64")
    make_artifact(db_session, linux_target, "app-linux")
    make_dependency(db_session, linux_target, lib)

    rows = resolve(db_session, "app", LINUX)
    assert {row[0] for row in rows} == {"app", "lib"}


def test_diamond_dependency_resolves_shared_component_once(
    db_session: Session,
) -> None:
    # app → b, app → c; b → d, c → d
    d = make_component(db_session, "d")
    d_release = make_release(db_session, d, 1, 0, 0)
    d_target = make_target(db_session, d_release, os="linux", arch="amd64")
    make_artifact(db_session, d_target, "d-1.0.0")

    b = make_component(db_session, "b")
    b_release = make_release(db_session, b, 1, 0, 0)
    b_target = make_target(db_session, b_release, os="linux", arch="amd64")
    make_artifact(db_session, b_target, "b-1.0.0")
    make_dependency(db_session, b_target, d)

    c = make_component(db_session, "c")
    c_release = make_release(db_session, c, 1, 0, 0)
    c_target = make_target(db_session, c_release, os="linux", arch="amd64")
    make_artifact(db_session, c_target, "c-1.0.0")
    make_dependency(db_session, c_target, d)

    app = make_component(db_session, "app")
    app_release = make_release(db_session, app, 1, 0, 0)
    app_target = make_target(db_session, app_release, os="linux", arch="amd64")
    make_artifact(db_session, app_target, "app-1.0.0")
    make_dependency(db_session, app_target, b)
    make_dependency(db_session, app_target, c)

    rows = resolve(db_session, "app", LINUX)
    d_rows = [r for r in rows if r.component == "d"]
    # One row per incoming edge, all naming the same target.
    assert {r.parent_target_id for r in d_rows} == {b_target.id, c_target.id}
    assert {r.target_id for r in d_rows} == {d_target.id}
    # Its artifact rides on one of the edges only.
    assert [r.artifact.storage_path for r in d_rows if r.artifact is not None] == [
        "d-1.0.0"
    ]
    assert {r.component for r in rows} == {"app", "b", "c", "d"}


def test_diamond_conflict_settles_per_root_version(db_session: Session) -> None:
    # application 0.2.9 -> plugin.A <=0.1.0, plugin.B >=0.1.0
    # application 0.2.10 -> plugin.A, plugin.B >=0.1.0
    # plugin.B 0.1.0 -> plugin.A >=0.1.0
    plugin_a, _ = _lib_with_releases(
        db_session, [(0, 1, 0), (0, 1, 1)], lib_name="plugin.A",
    )
    plugin_b = make_component(db_session, "plugin.B")
    b_target = make_target(
        db_session, make_release(db_session, plugin_b, 0, 1, 0),
        os="linux", arch="amd64",
    )
    make_artifact(db_session, b_target, "plugin.B-0.1.0")
    make_dependency(
        db_session, b_target, plugin_a, min_major=0, min_minor=1, min_patch=0,
    )

    app = make_component(db_session, "application")
    for patch, a_bounds in (
        (9, {"max_major": 0, "max_minor": 1, "max_patch": 0}),
        (10, {}),
    ):
        target = make_target(
            db_session, make_release(db_session, app, 0, 2, patch),
            os="linux", arch="amd64",
        )
        make_artifact(db_session, target, f"application-0.2.{patch}")
        make_dependency(db_session, target, plugin_a, **a_bounds)
        make_dependency(
            db_session, target, plugin_b, min_major=0, min_minor=1, min_patch=0,
        )

    def settled(patch: int) -> dict[str, str]:
        pin = _bound(0, 2, patch)
        rows = resolve(db_session, "application", LINUX, pin, pin)
        return {a.component: a.version for a in _to_artifacts(rows, "https://cdn")}

    assert settled(9) == {
        "application": "0.2.9", "plugin.A": "0.1.0", "plugin.B": "0.1.0",
    }
    assert settled(10) == {
        "application": "0.2.10", "plugin.A": "0.1.1", "plugin.B": "0.1.0",
    }


def test_no_version_path_considers_all_releases(db_session: Session) -> None:
    # More than any plausible candidate cap; only the oldest satisfies the
    # request constraint.  Proves the uncapped candidate_releases scan.
    app = make_component(db_session, "app")
    env = Env(
        os="linux", arch="amd64", constraints={"distro": "alpine"}
    )

    for major in range(1, 26):
        release = make_release(db_session, app, major, 0, 0)
        target = make_target(db_session, release, os="linux", arch="amd64")
        if major == 1:
            add_str_constraint(db_session, target, "distro", "alpine")
            make_artifact(db_session, target, "app-old-alpine")
        else:
            add_str_constraint(db_session, target, "distro", "ubuntu")
            make_artifact(db_session, target, f"app-{major}.0.0-ubuntu")

    rows = resolve(db_session, "app", env)
    assert len(rows) == 1
    assert rows[0][1] == "1.0.0"
    artifact = rows[0][2]
    assert artifact is not None
    assert artifact.storage_path == "app-old-alpine"


# ---------------------------------------------------------------------------
# Root version range (?version=A.. / ..A / A..B, and the exact pin A..A)
# ---------------------------------------------------------------------------


def _bound(major: int, minor: int, patch: int) -> DatabaseVersionInfo:
    return DatabaseVersionInfo(
        major=major, minor=minor, patch=patch, extra=[],
        prerelease=None, build=None, original=f"{major}.{minor}.{patch}",
    )


def test_version_range_min_only_picks_newest_at_or_above(db_session: Session) -> None:
    _lib_with_releases(
        db_session, [(1, 0, 0), (2, 0, 0), (3, 0, 0)], lib_name="app",
    )

    rows = resolve(db_session, "app", LINUX, min_version=_bound(2, 0, 0))
    assert [r[1] for r in rows] == ["3.0.0"]


def test_version_range_max_only_picks_newest_at_or_below(db_session: Session) -> None:
    _lib_with_releases(
        db_session, [(1, 0, 0), (2, 0, 0), (3, 0, 0)], lib_name="app",
    )

    rows = resolve(db_session, "app", LINUX, max_version=_bound(2, 0, 0))
    assert [r[1] for r in rows] == ["2.0.0"]


def test_version_range_min_and_max_picks_newest_in_bounds(db_session: Session) -> None:
    _lib_with_releases(
        db_session, [(1, 0, 0), (2, 0, 0), (3, 0, 0), (4, 0, 0)], lib_name="app",
    )

    rows = resolve(
        db_session, "app", LINUX,
        min_version=_bound(2, 0, 0), max_version=_bound(3, 0, 0),
    )
    assert [r[1] for r in rows] == ["3.0.0"]


def test_version_range_exact_pin_matches_equality(db_session: Session) -> None:
    _lib_with_releases(
        db_session, [(1, 0, 0), (2, 0, 0), (3, 0, 0)], lib_name="app",
    )

    rows = resolve(
        db_session, "app", LINUX,
        min_version=_bound(2, 0, 0), max_version=_bound(2, 0, 0),
    )
    assert [r[1] for r in rows] == ["2.0.0"]


def test_version_range_outside_all_releases_returns_no_rows(db_session: Session) -> None:
    _lib_with_releases(db_session, [(1, 0, 0), (2, 0, 0)], lib_name="app")

    rows = resolve(db_session, "app", LINUX, min_version=_bound(3, 0, 0))
    assert rows == []


def _cosmetic_bound(major: int, minor: int, patch: int) -> DatabaseVersionInfo:
    """Same version tuple as `_bound`, differing only in build/original."""
    return DatabaseVersionInfo(
        major=major, minor=minor, patch=patch, extra=[], prerelease=None,
        build="b1", original=f"v{major}.{minor}.{patch}+b1",
    )


def test_version_range_pin_ignores_cosmetic_bound_differences(
    db_session: Session,
) -> None:
    _lib_with_releases(
        db_session, [(1, 0, 0), (2, 0, 0), (3, 0, 0)], lib_name="app",
    )

    rows = resolve(
        db_session, "app", LINUX,
        min_version=_bound(2, 0, 0), max_version=_cosmetic_bound(2, 0, 0),
    )
    assert [r[1] for r in rows] == ["2.0.0"]


def test_exact_pin_compiles_to_single_probe_path() -> None:
    """
    An exact pin must skip the two-phase best-version probe (no
    `best_version` lateral in the root anchor), including when the bounds
    differ only cosmetically; a genuine range keeps the two-phase shape.
    """
    def root_sql(
        min_version: DatabaseVersionInfo, max_version: DatabaseVersionInfo
    ) -> str:
        stmt = resolve_artifacts_query(
            QueryShape.for_request(LINUX, min_version, max_version)
        )
        # The dependency walk after UNION ALL legitimately keeps its own
        # best_version probe; only the root anchor's shape is under test.
        return str(stmt.compile(dialect=postgresql.dialect())).split("UNION ALL")[0]

    pin = _bound(2, 0, 0)
    cosmetic = _cosmetic_bound(2, 0, 0)

    assert "best_version" not in root_sql(pin, pin)
    assert "best_version" not in root_sql(pin, cosmetic)
    assert "best_version" in root_sql(pin, _bound(3, 0, 0))

    # Asserted on the shape too, so a classification regression for the
    # cosmetic case names itself instead of surfacing as missing SQL.
    assert QueryShape.for_request(LINUX, pin, cosmetic).root == "pin_stable"


def test_every_shape_supplies_exactly_the_binds_its_sql_declares() -> None:
    """
    The statement and its parameters are derived from the same request by
    two separate functions, so guard the invariant that ties them: every
    bind the SQL names gets a value, and no value is supplied for a bind
    the SQL does not name. A missing bind would fail at execute time; a
    surplus one is silently ignored by SQLAlchemy and would mean the shape
    and the parameters disagreed about which bounds apply.
    """
    prerelease_pin = DatabaseVersionInfo(
        major=1, minor=2, patch=3, extra=[], prerelease=["S:rc"],
        build=None, original="1.2.3-rc",
    )
    pin = _bound(1, 2, 3)
    bounds: list[tuple[DatabaseVersionInfo | None, DatabaseVersionInfo | None]] = [
        (None, None),                       # latest
        (pin, pin),                         # pin_stable
        (pin, _cosmetic_bound(1, 2, 3)),    # pin_stable, cosmetic difference
        (prerelease_pin, prerelease_pin),   # pin_prerelease
        (pin, None),                        # min
        (None, pin),                        # max
        (pin, _bound(9, 0, 0)),             # min_max
    ]
    envs = [
        LINUX,
        Env(os="windows", arch="amd64",
            constraints={"windows_version_major": 10}),
        Env(os="linux", arch="amd64", constraints={"distro": "alpine"}),
    ]

    for env in envs:
        for min_version, max_version in bounds:
            shape = QueryShape.for_request(env, min_version, max_version)
            compiled = resolve_artifacts_query(shape).compile(
                dialect=postgresql.dialect()
            )
            supplied = set(
                resolve_artifacts_params("app", env, min_version, max_version)
            )
            # A declared bind with no compiled value is one awaiting a
            # parameter; literals (LIMIT, flags) already carry theirs.
            awaiting = {
                name for name, value in compiled.params.items() if value is None
            }

            assert not awaiting - supplied, (
                f"{shape} declares binds nothing supplies: "
                f"{sorted(awaiting - supplied)}"
            )
            assert not supplied - set(compiled.params), (
                f"{shape} is given parameters its SQL never names: "
                f"{sorted(supplied - set(compiled.params))}"
            )
