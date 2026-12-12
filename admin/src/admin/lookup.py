from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from admin.config import InfoCommand, QueryCommand
from admin.errors import AmbiguousError, NotFoundError
from admin.ingest import find_releases, find_targets_with_matching_constraint_set
from core.models import Artifact, Component, Release, Target, TargetConstraint
from admin.format import component_label, format_constraint, platform_label


def constraint_summary(constraints: Sequence[TargetConstraint]) -> str:
    if not constraints:
        return "(none)"
    ordered = sorted(constraints, key=lambda row: row.kind)
    return ", ".join(format_constraint(row) for row in ordered)


def get_component(session: Session, cmd: QueryCommand) -> Component:
    if cmd.id is not None:
        component = session.get(Component, cmd.id)

        if component is None:
            raise NotFoundError(f"Component id {cmd.id} not found")

        return component

    component = session.scalars(
        select(Component)
        .where(Component.name == cmd.component)
    ).one_or_none()

    if component is None:
        raise NotFoundError(f"Component {cmd.component!r} not found")

    return component


def get_release(session: Session, cmd: QueryCommand) -> Release:
    if cmd.id is not None:
        release = session.scalars(
            select(Release)
            .where(Release.id == cmd.id)
            .options(joinedload(Release.component))
        ).one_or_none()

        if release is None:
            raise NotFoundError(f"Release id {cmd.id} not found")

        return release

    component = get_component(session, cmd)
    assert cmd.version is not None
    matches = find_releases(session, component.id, cmd.version)

    if not matches:
        raise NotFoundError(
            f"Release {cmd.version!r} of component {component.name!r} "
            "not found"
        )

    if len(matches) > 1:
        candidates = "; ".join(f"id={r.id} version={r.original}" for r in matches)
        raise AmbiguousError(
            f"Ambiguous release {cmd.version!r} of component "
            f"{component.name!r}: {candidates}. "
            "Retry with an id or the full version including the build."
        )

    release = matches[0]

    release.component = component
    return release


def get_target(session: Session, cmd: QueryCommand) -> Target:
    if cmd.id is not None:
        target = session.scalars(
            select(Target)
            .where(Target.id == cmd.id)
            .options(
                joinedload(Target.constraints),
                joinedload(Target.release).joinedload(Release.component),
            )
        ).unique().one_or_none()

        if target is None:
            raise NotFoundError(f"Target id {cmd.id} not found")

        return target

    release = get_release(session, cmd)

    if cmd.constraints:
        matches = find_targets_with_matching_constraint_set(
            session,
            release.id,
            cmd.os,
            cmd.arch,
            cmd.constraints,
        )

        if not matches:
            raise NotFoundError(
                f"Target {component_label(release)} "
                f"{platform_label(cmd.os, cmd.arch)} with the given "
                "constraints not found"
            )

        if len(matches) > 1:
            raise AmbiguousError(
                _ambiguous_target_message(
                    release, cmd.os, cmd.arch, matches, with_constraints=True
                )
            )

        target = matches[0]
    else:
        matches = list(session.scalars(
            select(Target)
            .where(
                Target.release_id == release.id,
                Target.os == cmd.os,
                Target.arch == cmd.arch,
            )
            .options(joinedload(Target.constraints))
        ).unique().all())

        if not matches:
            raise NotFoundError(
                f"Target {component_label(release)} "
                f"{platform_label(cmd.os, cmd.arch)} not found"
            )

        if len(matches) > 1:
            raise AmbiguousError(
                _ambiguous_target_message(
                    release, cmd.os, cmd.arch, matches, with_constraints=False
                )
            )

        target = matches[0]

    session.refresh(target, attribute_names=["constraints"])
    target.release = release
    return target


def get_artifact(session: Session, cmd: InfoCommand) -> Artifact:
    if cmd.id is not None:
        artifact = session.get(Artifact, cmd.id)

        if artifact is None:
            raise NotFoundError(f"Artifact id {cmd.id} not found")

        return artifact

    artifact = session.scalars(
        select(Artifact)
        .where(Artifact.storage_path == cmd.storage_path)
        .options(
            joinedload(Artifact.target)
            .joinedload(Target.release)
            .joinedload(Release.component)
        )
    ).one_or_none()

    if artifact is None:
        raise NotFoundError(f"Artifact {cmd.storage_path!r} not found")

    return artifact


def _ambiguous_target_message(
    release: Release,
    os: str | None,
    arch: str | None,
    matches: Sequence[Target],
    *,
    with_constraints: bool,
) -> str:
    candidates = "; ".join(
        f"id={row.id} constraints={constraint_summary(row.constraints)}"
        for row in matches
    )

    prefix = (
        f"Ambiguous target {component_label(release)} "
        f"{platform_label(os, arch)}"
    )

    if with_constraints:
        return (
            f"{prefix} with the given constraints: {candidates}. "
            "Retry with an id."
        )

    return (
        f"{prefix}: {candidates}. "
        "Retry with an id or explicit #CONSTRAINT segments."
    )
