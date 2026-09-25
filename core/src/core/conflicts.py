"""
Resolve version conflicts in a resolved dependency tree, down to one version
per component.

The resolver picks the newest release per edge, so edges into one component
can disagree. The best common version is then the lowest pick: it is within
every upper bound, so only lower bounds need checking. If it misses one, the
conflict is real.

Resolving a conflict prunes the losers' subtrees, along with any conflicts
and unresolved edges in them, so conflicts are resolved top-down (see
`_Tree`). If none can be resolved, they are waiting on each other.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import NamedTuple, Protocol

# Version key in database encoding, ordered like SQL `_candidate_tuple`.
type VersionKey = tuple[int, int, int, list[int], bool, list[str]]


def version_key(
    major: int,
    minor: int,
    patch: int,
    extra: list[int],
    prerelease: list[str] | None,
) -> VersionKey:
    return (major, minor, patch, extra, prerelease is None, prerelease or [])


class _HasMinBound(Protocol):
    @property
    def min_major(self) -> int | None: ...
    @property
    def min_minor(self) -> int | None: ...
    @property
    def min_patch(self) -> int | None: ...
    @property
    def min_extra(self) -> list[int] | None: ...
    @property
    def min_require_stable(self) -> bool | None: ...
    @property
    def min_prerelease(self) -> list[str] | None: ...


class MinBound(NamedTuple):
    """An edge's lower bound; NULL fields are unbounded."""
    major: int | None = None
    minor: int | None = None
    patch: int | None = None
    extra: list[int] | None = None
    require_stable: bool | None = None
    prerelease: list[str] | None = None

    @classmethod
    def of(cls, row: _HasMinBound) -> "MinBound":
        return cls(
            row.min_major,
            row.min_minor,
            row.min_patch,
            row.min_extra,
            row.min_require_stable,
            row.min_prerelease,
        )

    def admits(self, key: VersionKey) -> bool:
        """Mirror of SQL `_version_gte_min`: a NULL bound field never decides."""
        major, minor, patch, extra, stable, prerelease = key
        return key >= (
            major if self.major is None else self.major,
            minor if self.minor is None else self.minor,
            patch if self.patch is None else self.patch,
            extra if self.extra is None else self.extra,
            stable if self.require_stable is None else self.require_stable,
            prerelease if self.prerelease is None else self.prerelease,
        )


@dataclass(slots=True, frozen=True)
class ConflictTarget:
    component: str
    key: VersionKey


@dataclass(slots=True, frozen=True)
class ConflictEdge:
    """A dependency edge; `child` is None when it did not resolve."""
    parent: int
    component: str
    child: int | None
    min_bound: MinBound


@dataclass(slots=True, frozen=True)
class ConflictResolution:
    """
    `final`: the picked targets, root included. `conflicts`: components that
    could not be resolved - `final` is then partial. `unresolved`: components of
    unresolved edges out of `final` targets.
    """
    final: frozenset[int]
    conflicts: tuple[str, ...]
    unresolved: tuple[str, ...]


@dataclass(slots=True)
class _Edge:
    parent: int
    component: str
    child: int | None
    min_bound: MinBound


class _Tree:
    """
    The resolved tree, pruned in place as conflicts are resolved.

    `refs` counts live incoming edges; a target at zero is removed with its
    outgoing edges, so the tree stays reachable without re-walking it. An
    edge is live while its parent is not `removed`.

    `final` only grows: targets reachable from the root without passing a
    conflict. A conflict is ready once all its live edges come from `final`.
    """

    def __init__(
        self,
        root: int,
        targets: Mapping[int, ConflictTarget],
        edges: Iterable[ConflictEdge],
    ) -> None:
        self.root = root
        self.targets = targets
        self.out_edges: dict[int, list[_Edge]] = {}
        self.in_edges: dict[str, list[_Edge]] = {}
        self.refs: dict[int, int] = {root: 1}
        self.removed: set[int] = set()
        self.final: set[int] = set()

        seen: set[tuple[object, ...]] = set()
        for e in edges:
            key = (e.parent, e.component, e.child, repr(e.min_bound))
            if key in seen:
                continue
            seen.add(key)

            edge = _Edge(e.parent, e.component, e.child, e.min_bound)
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

    def resolve(self, component: str) -> bool:
        """
        Point every edge into `component` at its lowest pick. False, with no
        change, if that pick misses an edge's lower bound.
        """
        edges = self.edges_into(component)
        winner = min(
            (e.child for e in edges if e.child is not None),
            key=lambda target_id: self.targets[target_id].key,
        )
        winner_key = self.targets[winner].key

        if not all(e.min_bound.admits(winner_key) for e in edges):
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

    def resolution(self, conflicts: Iterable[str] = ()) -> ConflictResolution:
        return ConflictResolution(
            final=frozenset(self.final),
            conflicts=tuple(sorted(set(conflicts))),
            unresolved=tuple(sorted({
                edge.component
                for target_id in self.final
                for edge in self.out_edges.get(target_id, ())
                if edge.child is None
            })),
        )


def resolve_conflicts(
    root: int,
    targets: Mapping[int, ConflictTarget],
    edges: Iterable[ConflictEdge],
) -> ConflictResolution:
    """
    Resolve the conflicts in the tree rooted at `root`. Never raises: the
    caller decides what `conflicts` and `unresolved` mean.
    """
    tree = _Tree(root, targets, edges)

    conflicting: set[str] = {c for c in tree.in_edges if tree.is_conflicting(c)}
    tree.finalize([root], conflicting)

    while conflicting:
        ready = [
            c for c in conflicting
            if all(e.parent in tree.final for e in tree.edges_into(c))
        ]

        if ready:
            unsatisfiable = [c for c in ready if not tree.resolve(c)]

            if unsatisfiable:
                return tree.resolution(unsatisfiable)
        elif not tree.sweep():
            return tree.resolution(conflicting)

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

    return tree.resolution()
