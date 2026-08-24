import shutil
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import delete as sql_delete
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from admin.config import (
    ConstraintConfig,
    DeleteCommand,
    RangeConstraintConfig,
    StrConstraintConfig,
)
from admin.errors import AdminError, DatabaseError, StorageError, ValidationError
from admin.lookup import get_component, get_release, get_target
from admin.storage import (
    prune_empty_directories,
    target_storage_dir,
    target_storage_relative_suffix,
)
from core.models import (
    Artifact,
    Component,
    Release,
    Target,
    TargetConstraint,
    TargetDependency,
)
from admin.format import release_canonical_version


@dataclass(frozen=True, slots=True)
class DeleteSummary:
    entity: str
    id: int
    label: str
    releases: int
    targets: int
    artifacts: int
    dependents: int = 0


def _require_active_transaction(session: Session) -> None:
    if not session.in_transaction():
        raise RuntimeError("delete requires an active database transaction")


def delete(
    session: Session,
    storage_base: Path,
    cmd: DeleteCommand,
) -> tuple[DeleteSummary, Path]:
    """
    Delete the referenced entity inside the caller's active transaction.

    Returns `(summary, storage_path)`. The caller must commit before
    calling `remove_storage` so filesystem cleanup happens after the DB
    change is durable.
    """
    _require_active_transaction(session)
    try:
        row, path, counts, label, dependents = _plan_delete(
            session, storage_base, cmd
        )
        # Core DELETE so PostgreSQL ON DELETE CASCADE removes children.
        # session.delete() would NULL child FKs instead.
        session.execute(sql_delete(type(row)).where(type(row).id == row.id))
        session.expire_all()
        summary = DeleteSummary(
            entity=cmd.entity,
            id=row.id,
            label=label,
            releases=counts[0],
            targets=counts[1],
            artifacts=counts[2],
            dependents=dependents,
        )
        return summary, path
    except AdminError:
        raise
    except Exception as exc:
        raise DatabaseError(
            f"Unexpected database error during delete: {exc}"
        ) from exc


def remove_storage(path: Path, storage_base: Path) -> None:
    """Remove `path` and prune empty ancestors under `storage_base`."""
    try:
        resolved_base = storage_base.resolve()
        resolved_path = path.resolve()
        if resolved_path == resolved_base \
                or not resolved_path.is_relative_to(resolved_base):
            raise StorageError(
                f"Refusing to remove path outside storage root: {path}"
            )
        if path.exists():
            shutil.rmtree(path)
        prune_empty_directories(resolved_path, storage_base=resolved_base)
    except StorageError:
        raise
    except ValueError as exc:
        raise StorageError(str(exc)) from exc
    except OSError as exc:
        raise StorageError(
            f"Failed to remove storage directory {path}: {exc}"
        ) from exc


def _plan_delete(
    session: Session,
    storage_base: Path,
    cmd: DeleteCommand,
) -> tuple[Component | Release | Target, Path, tuple[int, int, int], str, int]:
    match cmd.entity:
        case "component":
            component = get_component(session, cmd)
            dependents = _incoming_dependent_labels(session, component.id)
            if dependents and not cmd.force:
                listed = ", ".join(dependents)
                raise ValidationError(
                    f"Component {component.name!r} is depended on by: "
                    f"{listed}. Pass --force to delete anyway."
                )
            path = storage_base / component.name
            counts = _counts_for_component(session, component.id)
            return component, path, counts, component.name, len(dependents)
        case "release":
            release = get_release(session, cmd)
            version = release_canonical_version(release)
            path = storage_base / release.component.name / version
            counts = _counts_for_release(session, release.id)
            label = f"{release.component.name} {version}"
            return release, path, counts, label, 0
        case "target":
            target = get_target(session, cmd)
            release = target.release
            component = release.component
            version = release_canonical_version(release)
            constraints = _constraints_from_rows(target.constraints)
            path = target_storage_dir(
                storage_base,
                target_storage_relative_suffix(
                    component.name,
                    version,
                    target.os,
                    target.arch,
                    constraints,
                ),
            )
            counts = _counts_for_target(session, target.id)
            os_arch = f"{target.os or "any"}/{target.arch or "any"}"
            label = f"{component.name} {version} {os_arch}"
            return target, path, counts, label, 0


def _incoming_dependent_labels(
    session: Session,
    component_id: int,
) -> list[str]:
    """
    Return sorted unique labels for targets that declare a dependency on
    `component_id`.
    """
    rows = session.execute(
        select(Component.name, Release, Target.os, Target.arch)
        .select_from(TargetDependency)
        .join(Target, Target.id == TargetDependency.target_id)
        .join(Release, Release.id == Target.release_id)
        .join(Component, Component.id == Release.component_id)
        .where(
            TargetDependency.component_id == component_id,
            Component.id != component_id,
        )
    ).all()
    labels: set[str] = set()
    for name, release, os, arch in rows:
        version = release_canonical_version(release)
        platform = f"{os or "any"}/{arch or "any"}"
        labels.add(f"{name} {version} {platform}")
    return sorted(labels)


def _constraints_from_rows(
    rows: list[TargetConstraint],
) -> list[ConstraintConfig]:
    configs: list[ConstraintConfig] = []
    for row in rows:
        if row.value_str is not None:
            configs.append(
                StrConstraintConfig(
                    name=row.kind,
                    value=row.value_str,
                )
            )
        else:
            configs.append(
                RangeConstraintConfig(
                    name=row.kind,
                    min=row.min_int,
                    max=row.max_int,
                )
            )
    return configs


def _counts_for_component(session: Session, component_id: int) -> tuple[int, int, int]:
    n_releases = session.scalar(
        select(func.count())
        .select_from(Release)
        .where(Release.component_id == component_id)
    ) or 0
    n_targets = session.scalar(
        select(func.count())
        .select_from(Target)
        .join(Release, Release.id == Target.release_id)
        .where(Release.component_id == component_id)
    ) or 0
    n_artifacts = session.scalar(
        select(func.count())
        .select_from(Artifact)
        .join(Target, Target.id == Artifact.target_id)
        .join(Release, Release.id == Target.release_id)
        .where(Release.component_id == component_id)
    ) or 0
    return n_releases, n_targets, n_artifacts


def _counts_for_release(session: Session, release_id: int) -> tuple[int, int, int]:
    n_targets = session.scalar(
        select(func.count())
        .select_from(Target)
        .where(Target.release_id == release_id)
    ) or 0
    n_artifacts = session.scalar(
        select(func.count())
        .select_from(Artifact)
        .join(Target, Target.id == Artifact.target_id)
        .where(Target.release_id == release_id)
    ) or 0
    return 1, n_targets, n_artifacts


def _counts_for_target(session: Session, target_id: int) -> tuple[int, int, int]:
    n_artifacts = session.scalar(
        select(func.count())
        .select_from(Artifact)
        .where(Artifact.target_id == target_id)
    ) or 0
    return 0, 1, n_artifacts
