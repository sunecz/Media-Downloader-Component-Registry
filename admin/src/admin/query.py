from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload

from admin.config import InfoCommand, ListCommand
from admin.lookup import get_artifact, get_component, get_release, get_target
from core.models import Artifact, Component, Release, Target, TargetConstraint
from admin.format import release_canonical_version, format_target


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
class TargetInfo:
    id: int
    component: str
    version: str
    os: str | None
    arch: str | None
    constraints: tuple[ConstraintInfo, ...]
    artifact_count: int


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
    target = get_target(session, cmd)
    artifact_count = session.scalar(
        select(func.count())
        .select_from(Artifact)
        .where(Artifact.target_id == target.id)
    ) or 0

    return TargetInfo(
        id=target.id,
        component=target.release.component.name,
        version=release_canonical_version(target.release),
        os=target.os,
        arch=target.arch,
        constraints=tuple(
            _constraint_info(c)
            for c in sorted(target.constraints, key=lambda item: item.kind)
        ),
        artifact_count=artifact_count,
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
