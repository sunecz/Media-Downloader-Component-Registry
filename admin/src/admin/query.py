from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload

from admin.config import InfoCommand, ListCommand, StrConstraintConfig
from admin.lookup import get_artifact, get_component, get_release, get_target
from core.models import (
    Artifact,
    Component,
    Release,
    Target,
    TargetConstraint,
    TargetDependency,
)
from core.parser import DatabaseVersionInfo, from_db_version
from core.resolver import (
    Env,
    resolve_target_tree_params,
    resolve_target_tree_query,
)
from core.version import format_version
from admin.format import (
    format_constraint_fields,
    format_target,
    release_canonical_version,
)
from admin.storage import platform_path_segment


@dataclass(frozen=True, slots=True)
class ConstraintInfo:
    kind: str
    min: int | None
    max: int | None
    value: str | None


@dataclass(frozen=True, slots=True)
class ComponentListItem:
    id: int
    name: str


@dataclass(frozen=True, slots=True)
class ReleaseListItem:
    id: int
    version: str


@dataclass(frozen=True, slots=True)
class TargetListItem:
    id: int
    os: str | None
    arch: str | None
    constraints: tuple[ConstraintInfo, ...]


@dataclass(frozen=True, slots=True)
class ArtifactListItem:
    id: int
    storage_path: str


@dataclass(frozen=True, slots=True)
class ComponentInfo:
    id: int
    name: str
    release_count: int


@dataclass(frozen=True, slots=True)
class ReleaseInfo:
    id: int
    version: str
    target_count: int


@dataclass(frozen=True, slots=True)
class ResolvedTargetInfo:
    id: int
    component: str
    version: str
    os: str | None
    arch: str | None
    constraints: tuple[ConstraintInfo, ...]
    artifact_count: int
    spec: str


@dataclass(frozen=True, slots=True)
class DependencyInfo:
    id: int
    component_id: int
    component: str
    spec: str


@dataclass(frozen=True, slots=True)
class ResolvedTreeItem:
    component_id: int
    component: str
    target: ResolvedTargetInfo | None


@dataclass(frozen=True, slots=True)
class TargetInfo:
    id: int
    component: str
    version: str
    os: str | None
    arch: str | None
    constraints: tuple[ConstraintInfo, ...]
    artifact_count: int
    dependencies: tuple[DependencyInfo, ...]
    resolved_targets: tuple[ResolvedTreeItem, ...]


@dataclass(frozen=True, slots=True)
class ArtifactInfo:
    id: int
    target_id: int
    target: str
    storage_path: str
    install_path: str
    url: str
    hash_alg: str
    hash_hex: str
    size_bytes: int
    encoded_size_bytes: int
    encoding: str
    is_executable: bool


type ListResult = (
    list[ComponentListItem]
    | list[ReleaseListItem]
    | list[TargetListItem]
    | list[ArtifactListItem]
)
type InfoResult = ComponentInfo | ReleaseInfo | TargetInfo | ArtifactInfo
type ResolvedRow = tuple[int, int | None, int | None]


def _require_active_transaction(session: Session) -> None:
    if not session.in_transaction():
        raise RuntimeError("query requires an active database transaction")


def _constraint_info(row: TargetConstraint) -> ConstraintInfo:
    return ConstraintInfo(
        kind=row.kind,
        min=row.min_int,
        max=row.max_int,
        value=row.value_str,
    )


def _dependency_bound_version(
    dependency: TargetDependency,
    prefix: str,
) -> str | None:
    major = getattr(dependency, f"{prefix}_major")
    if major is None:
        return None
    return format_version(
        from_db_version(
            DatabaseVersionInfo(
                major=major,
                minor=getattr(dependency, f"{prefix}_minor"),
                patch=getattr(dependency, f"{prefix}_patch"),
                extra=getattr(dependency, f"{prefix}_extra") or [],
                prerelease=getattr(dependency, f"{prefix}_prerelease"),
                build=None,
                original="",
            )
        )
    )


def _dependency_condition(dependency: TargetDependency) -> str:
    min_version = _dependency_bound_version(dependency, "min")
    max_version = _dependency_bound_version(dependency, "max")
    min_stable = dependency.min_require_stable is True
    max_stable = dependency.max_require_stable is True
    if (
        min_version is not None
        and min_version == max_version
        and min_stable == max_stable
    ):
        return f"={min_version}{':stable' if min_stable else ''}"

    clauses: list[str] = []
    if min_version is not None:
        clauses.append(f">={min_version}{':stable' if min_stable else ''}")
    elif min_stable:
        clauses.append(">=any:stable")
    if max_version is not None:
        clauses.append(f"<={max_version}{':stable' if max_stable else ''}")
    elif max_stable:
        clauses.append("<=any:stable")
    return ",".join(clauses) if clauses else "any"


def _compact_target(
    component: str,
    version: str,
    os: str | None,
    arch: str | None,
    constraints: tuple[ConstraintInfo, ...],
) -> str:
    constraint_text = "".join(
        f"#{format_constraint_fields(c.kind, min=c.min, max=c.max, value=c.value)}"
        for c in constraints
    )
    return (
        f"{component}:{version}@{platform_path_segment(os)}/"
        f"{platform_path_segment(arch)}{constraint_text}"
    )


def _dependency_spec(dependency: TargetDependency, component: str) -> str:
    constraints = sorted(dependency.constraints, key=lambda item: item.kind)
    constraint_text = "".join(
        f"#{format_constraint_fields(
            constraint.kind,
            min=constraint.min_int,
            max=constraint.max_int,
            value=constraint.value_str,
        )}"
        for constraint in constraints
    )
    return (
        f"{component}:{_dependency_condition(dependency)}@"
        f"{platform_path_segment(dependency.os)}/"
        f"{platform_path_segment(dependency.arch)}{constraint_text}"
    )


def _target_info(
    session: Session,
    target: Target,
) -> ResolvedTargetInfo:
    artifact_count = session.scalar(
        select(func.count())
        .select_from(Artifact)
        .where(Artifact.target_id == target.id)
    ) or 0
    constraints = tuple(
        _constraint_info(c)
        for c in sorted(target.constraints, key=lambda item: item.kind)
    )
    return ResolvedTargetInfo(
        id=target.id,
        component=target.release.component.name,
        version=release_canonical_version(target.release),
        os=target.os,
        arch=target.arch,
        constraints=constraints,
        artifact_count=artifact_count,
        spec=_compact_target(
            target.release.component.name,
            release_canonical_version(target.release),
            target.os,
            target.arch,
            constraints,
        ),
    )


def _load_target_for_info(session: Session, target_id: int) -> Target:
    return session.scalars(
        select(Target)
        .where(Target.id == target_id)
        .options(
            joinedload(Target.constraints),
            joinedload(Target.release).joinedload(Release.component),
            joinedload(Target.dependencies).joinedload(
                TargetDependency.constraints
            ),
        )
    ).unique().one()


def _component_names(
    session: Session,
    component_ids: set[int],
) -> dict[int, str]:
    if not component_ids:
        return {}
    return {
        component.id: component.name
        for component in session.scalars(
            select(Component).where(Component.id.in_(component_ids))
        )
    }


def _resolve_environment(cmd: InfoCommand) -> Env | None:
    if cmd.resolve is None:
        return None

    constraints: dict[str, int | str] = {}
    for constraint in cmd.resolve.constraints:
        if isinstance(constraint, StrConstraintConfig):
            constraints[constraint.name] = constraint.value
        else:
            assert constraint.min is not None and constraint.min == constraint.max
            constraints[constraint.name] = constraint.min
    return Env(cmd.resolve.os, cmd.resolve.arch, constraints)


def _resolved_tree_rows(
    session: Session,
    target_id: int,
    env: Env | None,
) -> list[ResolvedRow]:
    if env is None:
        return []
    return list(session.execute(
        resolve_target_tree_query(target_id, env),
        resolve_target_tree_params(env),
    ).tuples())


def _resolved_tree_items(
    session: Session,
    rows: list[ResolvedRow],
) -> tuple[ResolvedTreeItem, ...]:
    target_ids = {target_id for _, _,
                  target_id in rows if target_id is not None}
    target_info = {
        target.id: _target_info(session, target)
        for target in session.scalars(
            select(Target)
            .where(Target.id.in_(target_ids))
            .options(
                joinedload(Target.constraints),
                joinedload(Target.release).joinedload(Release.component),
            )
        ).unique()
    } if target_ids else {}
    component_names = _component_names(
        session, {component_id for component_id, _, _ in rows}
    )

    return tuple(
        ResolvedTreeItem(
            component_id=component_id,
            component=component_names[component_id],
            target=(
                target_info.get(target_id)
                if target_id is not None else None
            ),
        )
        for component_id, _, target_id in sorted(
            rows,
            key=lambda row: (
                component_names[row[0]],
                row[1] is None,
                row[1],
                row[2] is None,
                row[2],
            ),
        )
    )


def run_list(session: Session, cmd: ListCommand) -> ListResult:
    _require_active_transaction(session)
    match cmd.entity:
        case "component":
            return list_component(session, cmd)
        case "release":
            return list_release(session, cmd)
        case "target":
            return list_target(session, cmd)


def run_info(session: Session, cmd: InfoCommand) -> InfoResult:
    _require_active_transaction(session)
    match cmd.entity:
        case "component":
            return info_component(session, cmd)
        case "release":
            return info_release(session, cmd)
        case "target":
            return info_target(session, cmd)
        case "artifact":
            return info_artifact(session, cmd)


def list_all_components(session: Session) -> list[ComponentListItem]:
    components = session.scalars(
        select(Component).order_by(Component.name, Component.id)
    ).all()

    return [
        ComponentListItem(id=row.id, name=row.name)
        for row in components
    ]


def list_component(
    session: Session, cmd: ListCommand
) -> list[ComponentListItem] | list[ReleaseListItem]:
    if cmd.id is None and cmd.component is None:
        return list_all_components(session)

    component = get_component(session, cmd)
    releases = session.scalars(
        select(Release)
        .where(Release.component_id == component.id)
        .order_by(
            Release.major.desc(),
            Release.minor.desc(),
            Release.patch.desc(),
            Release.extra.desc(),
            (Release.prerelease.is_(None)).desc(),
            Release.prerelease.desc(),
        )
    ).all()

    return [
        ReleaseListItem(id=row.id, version=release_canonical_version(row))
        for row in releases
    ]


def list_release(session: Session, cmd: ListCommand) -> list[TargetListItem]:
    release = get_release(session, cmd)
    targets = session.scalars(
        select(Target)
        .where(Target.release_id == release.id)
        .options(joinedload(Target.constraints))
        .order_by(Target.os, Target.arch, Target.id)
    ).unique().all()

    return [
        TargetListItem(
            id=row.id,
            os=row.os,
            arch=row.arch,
            constraints=tuple(
                _constraint_info(c)
                for c in sorted(row.constraints, key=lambda item: item.kind)
            ),
        )
        for row in targets
    ]


def list_target(session: Session, cmd: ListCommand) -> list[ArtifactListItem]:
    target = get_target(session, cmd)
    artifacts = session.scalars(
        select(Artifact)
        .where(Artifact.target_id == target.id)
        .order_by(Artifact.storage_path, Artifact.id)
    ).all()

    return [
        ArtifactListItem(id=row.id, storage_path=row.storage_path)
        for row in artifacts
    ]


def info_component(session: Session, cmd: InfoCommand) -> ComponentInfo:
    component = get_component(session, cmd)
    release_count = session.scalar(
        select(func.count())
        .select_from(Release)
        .where(Release.component_id == component.id)
    ) or 0

    return ComponentInfo(
        id=component.id,
        name=component.name,
        release_count=release_count,
    )


def info_release(session: Session, cmd: InfoCommand) -> ReleaseInfo:
    release = get_release(session, cmd)
    target_count = session.scalar(
        select(func.count())
        .select_from(Target)
        .where(Target.release_id == release.id)
    ) or 0

    return ReleaseInfo(
        id=release.id,
        version=release_canonical_version(release),
        target_count=target_count,
    )


def info_target(session: Session, cmd: InfoCommand) -> TargetInfo:
    target = _load_target_for_info(session, get_target(session, cmd).id)
    base = _target_info(session, target)
    dependencies = sorted(
        target.dependencies,
        key=lambda item: (item.component_id, item.id),
    )
    component_names = _component_names(
        session,
        {dependency.component_id for dependency in dependencies},
    )
    resolved_rows = _resolved_tree_rows(
        session,
        target.id,
        _resolve_environment(cmd),
    )

    return TargetInfo(
        id=base.id,
        component=base.component,
        version=base.version,
        os=base.os,
        arch=base.arch,
        constraints=base.constraints,
        artifact_count=base.artifact_count,
        dependencies=tuple(
            DependencyInfo(
                id=dependency.id,
                component_id=dependency.component_id,
                component=component_names[dependency.component_id],
                spec=_dependency_spec(
                    dependency, component_names[dependency.component_id]
                ),
            )
            for dependency in dependencies
        ),
        resolved_targets=_resolved_tree_items(session, resolved_rows),
    )


def info_artifact(session: Session, cmd: InfoCommand) -> ArtifactInfo:
    artifact = get_artifact(session, cmd)
    return ArtifactInfo(
        id=artifact.id,
        target_id=artifact.target_id,
        target=format_target(artifact.target),
        storage_path=artifact.storage_path,
        install_path=artifact.install_path,
        url=artifact.url,
        hash_alg=artifact.hash_alg,
        hash_hex=artifact.hash_hex,
        size_bytes=artifact.size_bytes,
        encoded_size_bytes=artifact.encoded_size_bytes,
        encoding=artifact.encoding,
        is_executable=artifact.is_executable,
    )
