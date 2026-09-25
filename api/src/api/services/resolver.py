from collections.abc import Sequence

from sqlalchemy import Select, and_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from api import schemas
from api.exceptions import ChannelNotFoundException, UnresolvableDependencyException
from api.utils import artifact_url
from core import models
from core.parser import DatabaseVersionInfo, from_db_version, to_db_version
from core.resolver import (
    ArtifactRow,
    ArtifactsSelect,
    Env,
    QueryShape,
    resolve_artifacts_params,
    resolve_artifacts_query,
)
from core.conflicts import (
    ConflictEdge,
    ConflictTarget,
    MinBound,
    resolve_conflicts,
    version_key,
)
from core.version import VersionInfo, format_version

# One built statement per SQL shape. Construction costs several times more
# than execution, and the shapes are a handful of discrete combinations, so
# a plain map is enough - no eviction, no pre-compute.
#
# Module level, not an instance attribute: `ResolveService` is constructed
# per request by the dependency provider, so an instance map would never be
# reused. Two concurrent misses can build the same shape twice; the results
# are equivalent and immutable and the dict write is atomic, so the race is
# benign and needs no lock.
#
# Bounded by code, not by request payload: `root` has six values and
# `constraint_kinds` follows `api.factories.KNOWN_CONSTRAINTS`, which is a
# hardcoded list. Keep it that way - a constraint set built from request
# input would turn this into unbounded growth.
_ARTIFACTS_QUERIES: dict[QueryShape, ArtifactsSelect] = {}


def _artifacts_query(shape: QueryShape) -> ArtifactsSelect:
    query = _ARTIFACTS_QUERIES.get(shape)
    if query is None:
        query = resolve_artifacts_query(shape)
        _ARTIFACTS_QUERIES[shape] = query
    return query


def _dependency_message(prefix: str, names: Sequence[str]) -> str:
    unique = sorted(set(names))
    label = "dependency" if len(unique) == 1 else "dependencies"
    return f"{prefix} {label}: {", ".join(unique)}"


def _conflict_target(row: ArtifactRow) -> ConflictTarget | None:
    """The row's target for conflict resolution; None for an unresolved edge."""
    if (
        row.release_major is None
        or row.release_minor is None
        or row.release_patch is None
        or row.release_extra is None
    ):
        return None

    return ConflictTarget(
        row.component,
        version_key(
            row.release_major,
            row.release_minor,
            row.release_patch,
            row.release_extra,
            row.release_prerelease,
        ),
    )


def _resolve_conflicts(
    rows: Sequence[ArtifactRow],
) -> list[tuple[str, str, models.Artifact]]:
    """
    Resolve the tree's conflicts (see `core.conflicts`) and return its
    (component, version, artifact) triples in row order.
    """
    root = next(
        (row.target_id for row in rows if row.parent_target_id is None),
        None,
    )

    if root is None:
        return []

    targets = {
        row.target_id: target
        for row in rows
        if row.target_id is not None and (target := _conflict_target(row))
    }
    edges = [
        ConflictEdge(row.parent_target_id, row.component, row.target_id, MinBound.of(row))
        for row in rows
        if row.parent_target_id is not None
    ]
    resolution = resolve_conflicts(root, targets, edges)

    if resolution.conflicts:
        raise UnresolvableDependencyException(
            _dependency_message("Could not uniquely resolve", resolution.conflicts),
        )

    # A picked target without artifacts cannot be installed either.
    with_artifacts = {row.target_id for row in rows if row.artifact is not None}
    unresolved = [
        *resolution.unresolved,
        *(targets[t].component for t in resolution.final if t not in with_artifacts),
    ]

    if unresolved:
        raise UnresolvableDependencyException(
            _dependency_message("Could not resolve", unresolved),
        )

    # Each artifact is on exactly one row (see `ArtifactRow`) and belongs to
    # the target, even if that row's edge was pruned.
    return [
        (row.component, row.version, row.artifact)
        for row in rows
        if (
            row.artifact is not None
            and row.version is not None
            and row.target_id in resolution.final
        )
    ]


def _to_artifacts(
    rows: Sequence[ArtifactRow],
    dist_url_base: str,
) -> list[schemas.Artifact]:
    return [
        schemas.Artifact(
            component=component,
            version=version,
            url=artifact_url(dist_url_base, artifact.storage_path),
            install_path=artifact.install_path,
            digest=f"{artifact.hash_alg}:{artifact.hash_hex}",
            encoding=artifact.encoding,
            size=artifact.size_bytes,
            encoded_size=artifact.encoded_size_bytes,
            executable=artifact.is_executable,
        )
        for component, version, artifact in _resolve_conflicts(rows)
    ]


def _channel_release_query(
    component_name: str,
    channel_name: str,
) -> Select[tuple[models.Release]]:
    """
    The statement matching `component_name`'s `channel_name` pointer, if any.

    A pure statement builder (no session, no execution) so it can be tested
    directly against a sync session, the same way `core.resolver`'s
    statement builders are - the join/filter logic is what's worth testing,
    not the async plumbing around it.
    """
    c = models.Channel
    cr = models.ChannelRelease
    comp = models.Component
    r = models.Release

    return (
        select(r)
        .select_from(cr)
        .join(c, c.id == cr.channel_id)
        .join(comp, comp.id == cr.component_id)
        .join(r, and_(r.id == cr.release_id, r.component_id == cr.component_id))
        .where(c.name == channel_name, comp.name == component_name)
    )


def _to_release_version(release: models.Release) -> str:
    return format_version(
        from_db_version(
            DatabaseVersionInfo(
                major=release.major,
                minor=release.minor,
                patch=release.patch,
                extra=release.extra or [],
                prerelease=release.prerelease,
                build=release.build,
                original=release.original,
            )
        )
    )


def _to_targets(
    rows: Sequence[tuple[models.Release, models.Target]],
) -> list[schemas.Target]:
    return [
        schemas.Target(
            release_version=_to_release_version(release),
            os=target.os,
            arch=target.arch,
            constraints=[
                schemas.TargetConstraint(
                    kind=constraint.kind,
                    min=constraint.min_int,
                    max=constraint.max_int,
                    value=constraint.value_str,
                )
                for constraint in target.constraints
            ]
            if target.constraints else None,
        )
        for release, target in rows
    ]


def _to_components(
    rows: Sequence[str],
) -> list[schemas.Component]:
    return [schemas.Component(name=row) for row in rows]


class ResolveService:

    def __init__(self, db_session: AsyncSession) -> None:
        self._db_session = db_session

    async def resolve_component_artifacts(
        self,
        component_name: str,
        min_version: VersionInfo | None,
        max_version: VersionInfo | None,
        channel: str | None,
        env: Env,
        dist_url_base: str,
    ) -> list[schemas.Artifact]:
        if channel is not None:
            db_min_version = db_max_version = await self._resolve_channel_version(
                component_name, channel
            )
        else:
            db_min_version = (
                to_db_version(min_version) if min_version is not None else None
            )
            db_max_version = (
                to_db_version(max_version) if max_version is not None else None
            )

        stmt = _artifacts_query(
            QueryShape.for_request(env, db_min_version, db_max_version)
        )
        params = resolve_artifacts_params(
            component_name=component_name,
            env=env,
            min_version=db_min_version,
            max_version=db_max_version,
        )

        rows = (await self._db_session.execute(stmt, params)).tuples().all()
        return _to_artifacts([ArtifactRow(*row) for row in rows], dist_url_base)

    async def _resolve_channel_version(
        self,
        component_name: str,
        channel: str,
    ) -> DatabaseVersionInfo:
        """
        The release `component_name`'s `channel` currently points at, as a
        `DatabaseVersionInfo` built straight from the matched row - the
        caller feeds this into the same exact-pin path an explicit `version=`
        request takes, so channels never need `core.resolver` to know they
        exist.
        """
        stmt = _channel_release_query(component_name, channel)
        release = (await self._db_session.execute(stmt)).scalar_one_or_none()

        if release is None:
            raise ChannelNotFoundException(
                f"Channel {channel!r} not found for component {component_name!r}"
            )

        return DatabaseVersionInfo(
            major=release.major,
            minor=release.minor,
            patch=release.patch,
            extra=release.extra or [],
            prerelease=release.prerelease,
            build=release.build,
            original=release.original,
        )

    async def resolve_component_targets(
        self,
        component_name: str,
    ) -> list[schemas.Target]:
        c = models.Component
        r = models.Release
        t = models.Target

        stmt = (
            select(r, t)
            .join(r, r.id == t.release_id)
            .join(c, c.id == r.component_id)
            .where(c.name == component_name)
            .order_by(
                r.major.desc(),
                r.minor.desc(),
                r.patch.desc(),
                r.extra.desc(),
                (r.prerelease.is_(None)).desc(),
                r.prerelease.desc(),
            )
            .options(joinedload(t.constraints))
        )

        rows = (await self._db_session.execute(stmt)).unique().tuples().all()
        return _to_targets(rows)

    async def resolve_components(self) -> list[schemas.Component]:
        c = models.Component
        stmt = select(c.name).order_by(c.name)

        rows = (await self._db_session.execute(stmt)).scalars().all()
        return _to_components(rows)
