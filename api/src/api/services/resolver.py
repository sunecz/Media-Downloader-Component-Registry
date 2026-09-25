from collections.abc import Iterable, Sequence
from dataclasses import dataclass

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


# Version key in database encoding, ordered like SQL `_candidate_tuple`.
type _VersionKey = tuple[int, int, int, list[int], bool, list[str]]


@dataclass(slots=True, frozen=True)
class _Target:
    component: str
    version: str
    key: _VersionKey


@dataclass(slots=True)
class _Edge:
    """One dependency edge; `child` is None when it did not resolve."""
    parent: int
    component: str
    child: int | None
    min_bound: tuple[
        int | None,
        int | None,
        int | None,
        list[int] | None,
        bool | None,
        list[str] | None,
    ]


def _satisfies_min(key: _VersionKey, edge: _Edge) -> bool:
    """Mirror of SQL `_version_gte_min`: a NULL bound field never decides."""
    major, minor, patch, extra, stable, prerelease = key
    b_major, b_minor, b_patch, b_extra, b_stable, b_prerelease = edge.min_bound

    return key >= (
        major if b_major is None else b_major,
        minor if b_minor is None else b_minor,
        patch if b_patch is None else b_patch,
        extra if b_extra is None else b_extra,
        stable if b_stable is None else b_stable,
        prerelease if b_prerelease is None else b_prerelease,
    )


def _to_target(row: ArtifactRow) -> _Target | None:
    """The row's target, or None for an unresolved edge."""
    if (
        row.version is None
        or row.release_major is None
        or row.release_minor is None
        or row.release_patch is None
        or row.release_extra is None
    ):
        return None

    return _Target(
        component=row.component,
        version=row.version,
        key=(
            row.release_major,
            row.release_minor,
            row.release_patch,
            row.release_extra,
            row.release_prerelease is None,
            row.release_prerelease or [],
        ),
    )


class _Tree:
    """
    The resolved tree, pruned in place as conflicts settle.

    `refs` counts live incoming edges; a target at zero is removed with its
    outgoing edges, so the tree stays reachable without re-walking it. An
    edge is live while its parent is not `removed`.

    `final` only grows: targets reachable from the root without passing a
    conflict. A conflict is ready once all its live edges come from `final`.
    """

    def __init__(self, root: int, rows: Sequence[ArtifactRow]) -> None:
        self.root = root
        self.targets: dict[int, _Target] = {}
        self.with_artifacts: set[int] = set()
        self.out_edges: dict[int, list[_Edge]] = {}
        self.in_edges: dict[str, list[_Edge]] = {}
        self.refs: dict[int, int] = {root: 1}
        self.removed: set[int] = set()
        self.final: set[int] = set()

        seen: set[tuple[object, ...]] = set()
        for row in rows:
            target = _to_target(row)
            target_id = None

            if target is not None and row.target_id is not None:
                target_id = row.target_id
                self.targets.setdefault(target_id, target)

                if row.artifact is not None:
                    self.with_artifacts.add(target_id)

            if row.parent_target_id is None:
                continue

            edge = _Edge(
                parent=row.parent_target_id,
                component=row.component,
                child=target_id,
                min_bound=(
                    row.min_major,
                    row.min_minor,
                    row.min_patch,
                    row.min_extra,
                    row.min_require_stable,
                    row.min_prerelease,
                ),
            )

            key = (edge.parent, edge.component, edge.child, repr(edge.min_bound))

            if key in seen:
                continue

            seen.add(key)
            self.out_edges.setdefault(edge.parent, []).append(edge)
            self.in_edges.setdefault(edge.component, []).append(edge)

            if edge.child is not None:
                self.refs[edge.child] = self.refs.get(edge.child, 0) + 1

    def edges_into(self, component: str) -> list[_Edge]:
        """Live edges into `component` that resolved to a target."""
        return [
            e for e in self.in_edges.get(component, ())
            if e.child is not None and e.parent not in self.removed
        ]

    def is_conflicting(self, component: str) -> bool:
        return len({e.child for e in self.edges_into(component)}) > 1

    def finalize(self, starts: Iterable[int], conflicting: set[str]) -> None:
        """Mark `starts` final and walk down, stopping at conflicts."""
        stack = [t for t in starts if t not in self.final]
        self.final.update(stack)

        while stack:
            for edge in self.out_edges.get(stack.pop(), ()):
                child = edge.child

                if (
                    child is not None
                    and child not in self.final
                    and self.targets[child].component not in conflicting
                ):
                    self.final.add(child)
                    stack.append(child)

    def settle(self, component: str) -> bool:
        """
        Point every edge into `component` at its lowest pick. False, with no
        change, if that pick misses an edge's lower bound.
        """
        edges = self.edges_into(component)
        winner = min(
            (e.child for e in edges if e.child is not None),
            key=lambda target_id: self.targets[target_id].key,
        )

        if not all(_satisfies_min(self.targets[winner].key, e) for e in edges):
            return False

        for edge in edges:
            loser = edge.child

            if loser is not None and loser != winner:
                edge.child = winner
                self.refs[winner] += 1
                self._release(loser)

        return True

    def _release(self, target_id: int) -> None:
        stack = [target_id]

        while stack:
            current = stack.pop()
            self.refs[current] -= 1

            if self.refs[current] > 0:
                continue

            self.removed.add(current)

            for edge in self.out_edges.get(current, ()):
                if edge.child is not None:
                    stack.append(edge.child)

    def sweep(self) -> bool:
        """
        Remove targets the root no longer reaches; True if any.

        Catches cycles refcounting misses (P -> Q, Q -> P from different
        paths). Such garbage never becomes final and can only block a
        conflict, so this runs only when stuck.
        """
        reached = {self.root}
        stack = [self.root]

        while stack:
            for edge in self.out_edges.get(stack.pop(), ()):
                if edge.child is not None and edge.child not in reached:
                    reached.add(edge.child)
                    stack.append(edge.child)

        dead = [
            t for t in self.targets
            if t not in reached and t not in self.removed
        ]

        self.removed.update(dead)

        for target_id in dead:
            for edge in self.out_edges.get(target_id, ()):
                if edge.child in reached:
                    self.refs[edge.child] -= 1

        return bool(dead)


def _settle_conflicts(
    rows: Sequence[ArtifactRow],
) -> list[tuple[str, str, models.Artifact]]:
    """
    Settle the tree to one version per component; return its (component,
    version, artifact) triples in row order.

    Each edge picks the newest release in its own range, so edges can
    disagree. The best common version is then the lowest pick: it is within
    every upper bound, so only lower bounds need checking. If it misses one,
    the conflict is real.

    Settling prunes the losers' subtrees, along with any conflicts and
    unresolved edges in them, so conflicts settle top-down (see `_Tree`).
    If none can settle, they are waiting on each other.
    """
    root = next(
        (row.target_id for row in rows if row.parent_target_id is None),
        None,
    )

    if root is None:
        return []

    tree = _Tree(root, rows)

    conflicting: set[str] = {c for c in tree.in_edges if tree.is_conflicting(c)}
    tree.finalize([tree.root], conflicting)

    while conflicting:
        ready = [
            c for c in conflicting
            if all(e.parent in tree.final for e in tree.edges_into(c))
        ]

        if ready:
            unsatisfiable = [c for c in ready if not tree.settle(c)]

            if unsatisfiable:
                raise UnresolvableDependencyException(
                    _dependency_message("Could not uniquely resolve", unsatisfiable),
                )
        elif not tree.sweep():
            raise UnresolvableDependencyException(
                _dependency_message("Could not uniquely resolve", list(conflicting)),
            )

        # Pruning only removes edges: conflicts vanish, never appear. A
        # component no longer conflicting is final where a final target reaches it.
        still = {c for c in conflicting if tree.is_conflicting(c)}
        left = conflicting - still
        conflicting = still

        tree.finalize(
            (
                e.child for c in left for e in tree.edges_into(c)
                if e.child is not None and e.parent in tree.final
            ),
            conflicting,
        )

    unresolved = [
        edge.component
        for target_id in tree.final
        for edge in tree.out_edges.get(target_id, ())
        if edge.child not in tree.with_artifacts
    ]

    if tree.root not in tree.with_artifacts:
        unresolved.append(tree.targets[tree.root].component)

    if unresolved:
        raise UnresolvableDependencyException(
            _dependency_message("Could not resolve", unresolved),
        )

    # Each artifact is on exactly one row (see `ArtifactRow`) and belongs to
    # the target, even if that row's edge was pruned.
    return [
        (
            tree.targets[row.target_id].component,
            tree.targets[row.target_id].version,
            row.artifact
        )
        for row in rows
        if (
            row.artifact is not None
            and row.target_id is not None
            and row.target_id in tree.final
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
        for component, version, artifact in _settle_conflicts(rows)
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
