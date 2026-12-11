"""
Edit the dependencies of already-uploaded targets in place.

An edge is identified by `(component, os, arch, constraint set)`. `set`
replaces matching edges as a whole (bounds are not merged) or adds one;
`unset` removes them. The caller owns the transaction (commit or dry-run
rollback).
"""

from collections import defaultdict
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import delete as sql_delete
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload, selectinload

from admin.config import (
    ConstraintKey,
    DependencyCommand,
    DependencyConfig,
    DependencyIdentity,
    constraint_key,
    dependency_identity,
)
from admin.errors import AdminError, DatabaseError, NotFoundError
from admin.format import (
    format_constraint,
    platform_label,
    release_canonical_version,
)
from admin.ingest import insert_dependency
from admin.lookup import get_component, get_release, get_target
from admin.query import dependency_spec
from core.models import Component, Release, Target, TargetDependency

type ChangeKind = Literal["added", "replaced", "removed", "unchanged", "skipped"]


@dataclass(frozen=True, slots=True)
class EdgeChange:
    kind: ChangeKind
    component: str
    before: tuple[str, ...]
    """Specs of the edges replaced or removed."""
    after: str | None
    """Spec of the edge now stored."""


@dataclass(frozen=True, slots=True)
class TargetChange:
    target_id: int
    target: str
    changes: tuple[EdgeChange, ...]


@dataclass(frozen=True, slots=True)
class DependencyResult:
    action: Literal["set", "unset"]
    dry_run: bool
    targets: tuple[TargetChange, ...]
    added: int
    replaced: int
    removed: int
    unchanged: int
    skipped: int


def _require_active_transaction(session: Session) -> None:
    if not session.in_transaction():
        raise RuntimeError("dependency edit requires an active database transaction")


def _selected_target_ids(session: Session, cmd: DependencyCommand) -> list[int]:
    """Ids of the targets the selector addresses."""
    match cmd.entity:
        case "target":
            return [get_target(session, cmd).id]
        case "release":
            release = get_release(session, cmd)
            statement = (
                select(Target.id)
                .where(Target.release_id == release.id)
                .order_by(Target.id)
            )
        case "component":
            component = get_component(session, cmd)
            statement = (
                select(Target.id)
                .join(Release, Release.id == Target.release_id)
                .where(Release.component_id == component.id)
                .order_by(Release.id, Target.id)
            )

    ids = list(session.scalars(statement))
    if not ids:
        raise NotFoundError("No targets match the given selector")
    return ids


def _load_targets(session: Session, ids: list[int]) -> list[Target]:
    rows = session.scalars(
        select(Target)
        .where(Target.id.in_(ids))
        .options(
            joinedload(Target.constraints),
            joinedload(Target.release).joinedload(Release.component),
            selectinload(Target.dependencies).selectinload(
                TargetDependency.constraints
            ),
        )
    ).unique().all()
    order = {target_id: index for index, target_id in enumerate(ids)}
    return sorted(rows, key=lambda target: order[target.id])


def _target_label(target: Target) -> str:
    constraints = "".join(
        f"#{format_constraint(c)}"
        for c in sorted(target.constraints, key=lambda row: row.kind)
    )
    return (
        f"{target.release.component.name}:"
        f"{release_canonical_version(target.release)}"
        f"@{platform_label(target.os, target.arch)}{constraints}"
    )


def _row_identity(
    row: TargetDependency,
    component_name: str,
) -> DependencyIdentity:
    keys: set[ConstraintKey] = {
        constraint_key(c.kind, c.min_int, c.max_int, c.value_str)
        for c in row.constraints
    }
    return (component_name, row.os, row.arch, frozenset(keys))


def _component_names(
    session: Session,
    targets: list[Target],
) -> dict[int, str]:
    ids = {
        row.component_id
        for target in targets
        for row in target.dependencies
    }
    if not ids:
        return {}
    return {
        component.id: component.name
        for component in session.scalars(
            select(Component).where(Component.id.in_(ids))
        )
    }


def _delete_rows(session: Session, rows: list[TargetDependency]) -> None:
    """Core DELETE so the cascade removes constraint rows."""
    if not rows:
        return
    session.execute(
        sql_delete(TargetDependency).where(
            TargetDependency.id.in_([row.id for row in rows])
        )
    )


def _edit_target(
    session: Session,
    cmd: DependencyCommand,
    target: Target,
    names: dict[int, str],
) -> TargetChange:
    edges: dict[DependencyIdentity, list[TargetDependency]] = defaultdict(list)
    for row in sorted(target.dependencies, key=lambda item: item.id):
        edges[_row_identity(row, names[row.component_id])].append(row)

    changes: list[EdgeChange] = []
    for dep in cmd.dependencies:
        existing = edges.get(dependency_identity(dep), [])
        before = tuple(dependency_spec(row, dep.component) for row in existing)

        if cmd.action == "unset":
            if not existing:
                changes.append(EdgeChange("skipped", dep.component, (), None))
                continue
            _delete_rows(session, existing)
            changes.append(EdgeChange("removed", dep.component, before, None))
            continue

        if not existing and cmd.no_add:
            changes.append(EdgeChange("skipped", dep.component, (), None))
            continue

        new_row, after = _insert_edge(session, target, dep)
        if not existing:
            changes.append(EdgeChange("added", dep.component, (), after))
        elif len(existing) == 1 and before == (after,):
            # Identical edge: keep the original row.
            _delete_rows(session, [new_row])
            changes.append(EdgeChange("unchanged", dep.component, before, after))
        else:
            _delete_rows(session, existing)
            changes.append(EdgeChange("replaced", dep.component, before, after))

    session.expire(target, ["dependencies"])
    return TargetChange(target.id, _target_label(target), tuple(changes))


def _insert_edge(
    session: Session,
    target: Target,
    dep: DependencyConfig,
) -> tuple[TargetDependency, str]:
    row = insert_dependency(session, target.id, dep)
    session.flush()
    return row, dependency_spec(row, dep.component)


def _count(targets: list[TargetChange], kind: ChangeKind) -> int:
    return sum(
        1
        for target in targets
        for change in target.changes
        if change.kind == kind
    )


def run_dependency(
    session: Session,
    cmd: DependencyCommand,
) -> DependencyResult:
    """
    Apply `cmd` to every selected target.

    Raises `NotFoundError` if the selector or every edge lookup matches
    nothing, `ValidationError` for an unknown dependency component.
    """
    _require_active_transaction(session)
    try:
        targets = _load_targets(session, _selected_target_ids(session, cmd))
        names = _component_names(session, targets)
        edited = [
            _edit_target(session, cmd, target, names) for target in targets
        ]
    except AdminError:
        raise
    except Exception as exc:
        raise DatabaseError(
            f"Unexpected database error during dependency {cmd.action}: {exc}"
        ) from exc

    added = _count(edited, "added")
    replaced = _count(edited, "replaced")
    removed = _count(edited, "removed")
    unchanged = _count(edited, "unchanged")
    skipped = _count(edited, "skipped")

    if not (added or replaced or removed or unchanged):
        raise NotFoundError(
            f"No matching dependency edge found on {len(edited)} target(s); "
            "nothing to change"
        )

    return DependencyResult(
        action=cmd.action,
        dry_run=cmd.dry_run,
        targets=tuple(edited),
        added=added,
        replaced=replaced,
        removed=removed,
        unchanged=unchanged,
        skipped=skipped,
    )
