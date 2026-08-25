"""Tests for the API's channel -> release lookup query."""

from sqlalchemy.orm import Session

from api.services.resolver import _channel_release_query  # pyright: ignore[reportPrivateUsage] # noqa: F401

from .db_factories import make_channel, make_channel_release, make_component, make_release


def test_channel_release_query_resolves_pointer(db_session: Session) -> None:
    component = make_component(db_session, "app")
    release = make_release(db_session, component, 1, 4, 2)
    channel = make_channel(db_session, "stable")
    make_channel_release(db_session, channel, component, release)

    stmt = _channel_release_query("app", "stable")
    matched = db_session.execute(stmt).scalar_one_or_none()

    assert matched is not None
    assert matched.id == release.id
    assert (matched.major, matched.minor, matched.patch) == (1, 4, 2)


def test_channel_release_query_scoped_per_component(db_session: Session) -> None:
    app = make_component(db_session, "app")
    plugin = make_component(db_session, "plugin")
    app_release = make_release(db_session, app, 1, 0, 0)
    plugin_release = make_release(db_session, plugin, 2, 0, 0)
    channel = make_channel(db_session, "stable")
    make_channel_release(db_session, channel, app, app_release)
    make_channel_release(db_session, channel, plugin, plugin_release)

    app_match = db_session.execute(_channel_release_query("app", "stable")).scalar_one_or_none()
    plugin_match = db_session.execute(
        _channel_release_query("plugin", "stable")
    ).scalar_one_or_none()

    assert app_match is not None and app_match.id == app_release.id
    assert plugin_match is not None and plugin_match.id == plugin_release.id


def test_channel_release_query_returns_none_when_unset(db_session: Session) -> None:
    component = make_component(db_session, "app")
    make_release(db_session, component, 1, 0, 0)
    make_channel(db_session, "stable")

    matched = db_session.execute(
        _channel_release_query("app", "stable")
    ).scalar_one_or_none()

    assert matched is None


def test_channel_release_query_returns_none_for_unknown_channel(db_session: Session) -> None:
    component = make_component(db_session, "app")
    release = make_release(db_session, component, 1, 0, 0)
    channel = make_channel(db_session, "stable")
    make_channel_release(db_session, channel, component, release)

    matched = db_session.execute(
        _channel_release_query("app", "beta")
    ).scalar_one_or_none()

    assert matched is None
