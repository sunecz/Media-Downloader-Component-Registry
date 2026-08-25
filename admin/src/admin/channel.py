from dataclasses import dataclass

from sqlalchemy import delete as sql_delete
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from admin.config import ChannelCommand
from admin.errors import NotFoundError
from admin.format import release_canonical_version
from admin.ingest import match_release
from core.models import Channel, ChannelRelease, Component, Release


@dataclass(frozen=True, slots=True)
class ChannelListItem:
    id: int
    name: str


@dataclass(frozen=True, slots=True)
class ComponentChannelListItem:
    channel: str
    version: str


@dataclass(frozen=True, slots=True)
class ChannelInfo:
    id: int
    name: str
    component_count: int


@dataclass(frozen=True, slots=True)
class ComponentChannelInfo:
    channel: str
    component: str
    version: str
    release_id: int


@dataclass(frozen=True, slots=True)
class ChannelDeleteSummary:
    id: int
    name: str
    pointers: int


type ChannelListResult = list[ChannelListItem] | list[ComponentChannelListItem]
type ChannelInfoResult = ChannelInfo | ComponentChannelInfo
type ChannelResult = ChannelListResult | ChannelInfoResult | ChannelDeleteSummary


def _require_active_transaction(session: Session) -> None:
    if not session.in_transaction():
        raise RuntimeError("channel command requires an active database transaction")


def _get_component(session: Session, name: str) -> Component:
    component = session.scalars(
        select(Component).where(Component.name == name)
    ).one_or_none()

    if component is None:
        raise NotFoundError(f"Component {name!r} not found")

    return component


def _get_channel(session: Session, name: str) -> Channel:
    channel = session.scalars(
        select(Channel).where(Channel.name == name)
    ).one_or_none()

    if channel is None:
        raise NotFoundError(f"Channel {name!r} not found")

    return channel


def _get_or_create_channel(session: Session, name: str) -> Channel:
    channel = session.scalars(
        select(Channel).where(Channel.name == name)
    ).one_or_none()

    if channel is None:
        channel = Channel(name=name)
        session.add(channel)
        session.flush()

    return channel


def _pointer_info(channel: Channel, component: Component, release: Release) -> ComponentChannelInfo:
    return ComponentChannelInfo(
        channel=channel.name,
        component=component.name,
        version=release_canonical_version(release),
        release_id=release.id,
    )


def set_channel(session: Session, cmd: ChannelCommand) -> ComponentChannelInfo:
    """Point `cmd.component`'s `cmd.channel` at `cmd.version` (create or repoint)."""
    assert cmd.component is not None
    assert cmd.channel is not None
    assert cmd.version is not None

    component = _get_component(session, cmd.component)
    release = match_release(session, component.id, cmd.version)

    if release is None:
        raise NotFoundError(
            f"Release {cmd.version!r} of component {component.name!r} not found"
        )

    channel = _get_or_create_channel(session, cmd.channel)

    row = session.get(ChannelRelease, (channel.id, component.id))
    if row is None:
        row = ChannelRelease(
            channel_id=channel.id,
            component_id=component.id,
            release_id=release.id,
        )
        session.add(row)
    else:
        row.release_id = release.id
    session.flush()

    return _pointer_info(channel, component, release)


def unset_channel(session: Session, cmd: ChannelCommand) -> ComponentChannelInfo:
    """Remove `cmd.component`'s pointer for `cmd.channel`, if any."""
    assert cmd.component is not None
    assert cmd.channel is not None

    component = _get_component(session, cmd.component)
    channel = _get_channel(session, cmd.channel)

    row = session.get(ChannelRelease, (channel.id, component.id))
    if row is None:
        raise NotFoundError(
            f"Channel {cmd.channel!r} has no pointer for component {component.name!r}"
        )

    release = session.get(Release, row.release_id)
    assert release is not None
    info = _pointer_info(channel, component, release)

    session.delete(row)
    session.flush()
    return info


def list_channels(session: Session, cmd: ChannelCommand) -> ChannelListResult:
    if cmd.component is None:
        channels = session.scalars(
            select(Channel).order_by(Channel.name, Channel.id)
        ).all()
        return [ChannelListItem(id=row.id, name=row.name) for row in channels]

    component = _get_component(session, cmd.component)
    rows = session.execute(
        select(Channel.name, Release)
        .select_from(ChannelRelease)
        .join(Channel, Channel.id == ChannelRelease.channel_id)
        .join(Release, Release.id == ChannelRelease.release_id)
        .where(ChannelRelease.component_id == component.id)
        .order_by(Channel.name)
    ).all()

    return [
        ComponentChannelListItem(
            channel=name, version=release_canonical_version(release)
        )
        for name, release in rows
    ]


def info_channel(session: Session, cmd: ChannelCommand) -> ChannelInfoResult:
    assert cmd.channel is not None
    channel = _get_channel(session, cmd.channel)

    if cmd.component is None:
        component_count = session.scalar(
            select(func.count())
            .select_from(ChannelRelease)
            .where(ChannelRelease.channel_id == channel.id)
        ) or 0
        return ChannelInfo(
            id=channel.id, name=channel.name, component_count=component_count
        )

    component = _get_component(session, cmd.component)
    row = session.get(ChannelRelease, (channel.id, component.id))
    if row is None:
        raise NotFoundError(
            f"Channel {cmd.channel!r} has no pointer for component {component.name!r}"
        )

    release = session.get(Release, row.release_id)
    assert release is not None
    return _pointer_info(channel, component, release)


def delete_channel(session: Session, cmd: ChannelCommand) -> ChannelDeleteSummary:
    """
    Delete `cmd.channel` and every component's pointer for it.

    A Core DELETE against `channel` so PostgreSQL's `ON DELETE CASCADE` on
    `channel_release.channel_id` removes the pointers - no separate cleanup
    needed.
    """
    assert cmd.channel is not None
    channel = _get_channel(session, cmd.channel)

    pointers = session.scalar(
        select(func.count())
        .select_from(ChannelRelease)
        .where(ChannelRelease.channel_id == channel.id)
    ) or 0
    summary = ChannelDeleteSummary(
        id=channel.id, name=channel.name, pointers=pointers
    )

    session.execute(sql_delete(Channel).where(Channel.id == channel.id))
    session.expire_all()
    return summary


def run_channel(session: Session, cmd: ChannelCommand) -> ChannelResult:
    _require_active_transaction(session)
    match cmd.action:
        case "set":
            return set_channel(session, cmd)
        case "unset":
            return unset_channel(session, cmd)
        case "list":
            return list_channels(session, cmd)
        case "info":
            return info_channel(session, cmd)
        case "delete":
            return delete_channel(session, cmd)
