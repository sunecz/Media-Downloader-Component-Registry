"""Tests for admin entity resolution by id and natural key."""

from typing import Any, TypeVar

import pytest
from sqlalchemy.orm import Session

from admin.config import (
    DeleteCommand,
    InfoCommand,
    ListCommand,
    UploadCommand,
    parse_command,
)
from admin.errors import AmbiguousError, NotFoundError, ValidationError
from admin.lookup import get_artifact, get_component, get_release, get_target

from .db_factories import (
    add_int_constraint,
    make_artifact,
    make_component,
    make_release,
    make_target,
)

_CmdT = TypeVar("_CmdT", DeleteCommand, ListCommand, InfoCommand)


def _cmd(cls: type[_CmdT], entity: str, **kwargs: Any) -> _CmdT:
    import json
    body: dict[str, Any] = {
        "command": cls.__name__.removesuffix("Command").lower(),
        "entity": entity,
    }
    body.update(kwargs)
    parsed = parse_command(json.dumps(body).encode())
    assert isinstance(parsed, cls)
    return parsed


def test_get_component_by_id_and_name(db_session: Session) -> None:
    row = make_component(db_session, "ffmpeg")
    by_id = get_component(db_session, _cmd(DeleteCommand, "component", id=row.id))
    by_name = get_component(
        db_session, _cmd(DeleteCommand, "component", component="ffmpeg")
    )
    assert by_id.id == row.id
    assert by_name.id == row.id


def test_get_component_not_found(db_session: Session) -> None:
    with pytest.raises(NotFoundError, match="id 999"):
        get_component(db_session, _cmd(DeleteCommand, "component", id=999))
    with pytest.raises(NotFoundError, match="missing"):
        get_component(
            db_session, _cmd(DeleteCommand, "component", component="missing")
        )


def test_get_release_by_id_and_version(db_session: Session) -> None:
    component = make_component(db_session, "ffmpeg")
    release = make_release(db_session, component, 7, 1, 1, original="7.1.1")
    by_id = get_release(db_session, _cmd(ListCommand, "release", id=release.id))
    by_key = get_release(
        db_session,
        _cmd(ListCommand, "release", component="ffmpeg", version="7.1.1"),
    )
    assert by_id.id == release.id
    assert by_key.id == release.id
    assert by_key.component.name == "ffmpeg"


def test_get_release_matches_canonical_version(db_session: Session) -> None:
    component = make_component(db_session, "tool")
    release = make_release(db_session, component, 1, 8, 0, original="1.08")
    found = get_release(
        db_session,
        _cmd(ListCommand, "release", component="tool", version="1.8.0"),
    )
    assert found.id == release.id


def test_get_release_with_build_matches_that_build(db_session: Session) -> None:
    component = make_component(db_session, "ffmpeg")
    make_release(db_session, component, 9, 1, 0, original="9.1.0+a", build="a")
    release_b = make_release(
        db_session, component, 9, 1, 0, original="9.1.0+b", build="b"
    )
    found = get_release(
        db_session,
        _cmd(ListCommand, "release", component="ffmpeg", version="9.1.0+b"),
    )
    assert found.id == release_b.id
    with pytest.raises(NotFoundError):
        get_release(
            db_session,
            _cmd(ListCommand, "release", component="ffmpeg", version="9.1.0+c"),
        )


def test_get_release_without_build_matches_single_build(
    db_session: Session,
) -> None:
    component = make_component(db_session, "ffmpeg")
    release = make_release(
        db_session, component, 9, 1, 0, original="9.1.0+a", build="a"
    )
    found = get_release(
        db_session,
        _cmd(ListCommand, "release", component="ffmpeg", version="9.1.0"),
    )
    assert found.id == release.id


def test_get_release_without_build_is_ambiguous_for_several_builds(
    db_session: Session,
) -> None:
    component = make_component(db_session, "ffmpeg")
    make_release(db_session, component, 9, 1, 0, original="9.1.0+a", build="a")
    make_release(db_session, component, 9, 1, 0, original="9.1.0")
    with pytest.raises(AmbiguousError, match=r"9\.1\.0\+a"):
        get_release(
            db_session,
            _cmd(ListCommand, "release", component="ffmpeg", version="9.1.0"),
        )


def test_get_release_not_found(db_session: Session) -> None:
    make_component(db_session, "ffmpeg")
    with pytest.raises(NotFoundError, match="9.9.9"):
        get_release(
            db_session,
            _cmd(ListCommand, "release", component="ffmpeg", version="9.9.9"),
        )


def test_get_target_by_id_and_platform(db_session: Session) -> None:
    component = make_component(db_session, "ffmpeg")
    release = make_release(db_session, component, 7, 1, 1)
    target = make_target(db_session, release, "windows", "amd64")
    by_id = get_target(db_session, _cmd(DeleteCommand, "target", id=target.id))
    by_key = get_target(
        db_session,
        _cmd(
            DeleteCommand,
            "target",
            component="ffmpeg",
            version="7.1.1",
            os="windows",
            arch="amd64",
        ),
    )
    assert by_id.id == target.id
    assert by_key.id == target.id


def test_get_target_disambiguates_by_constraints(db_session: Session) -> None:
    component = make_component(db_session, "ffmpeg")
    release = make_release(db_session, component, 7, 1, 1)
    loose = make_target(db_session, release, "windows", "amd64")
    tight = make_target(db_session, release, "windows", "amd64")
    add_int_constraint(db_session, tight, "windows_major", min_int=10)

    found = get_target(
        db_session,
        _cmd(
            DeleteCommand,
            "target",
            component="ffmpeg",
            version="7.1.1",
            os="windows",
            arch="amd64",
            constraints=[
                {
                    "type": "range",
                    "name": "windows_major",
                    "min": 10,
                    "max": None,
                }
            ],
        ),
    )
    assert found.id == tight.id
    assert loose.id != tight.id

    with pytest.raises(AmbiguousError, match=r"id=.*constraints=") as exc:
        get_target(
            db_session,
            _cmd(
                DeleteCommand,
                "target",
                component="ffmpeg",
                version="7.1.1",
                os="windows",
                arch="amd64",
            ),
        )
    assert str(loose.id) in str(exc.value)
    assert str(tight.id) in str(exc.value)
    assert AmbiguousError.exit_code == 15


def test_get_target_constrained_still_ambiguous_lists_candidates(
    db_session: Session,
) -> None:
    """Identical constraint sets on the same platform remain ambiguous."""
    component = make_component(db_session, "ffmpeg")
    release = make_release(db_session, component, 7, 1, 1)
    first = make_target(db_session, release, "windows", "amd64")
    second = make_target(db_session, release, "windows", "amd64")
    add_int_constraint(db_session, first, "windows_major", min_int=10)
    add_int_constraint(db_session, second, "windows_major", min_int=10)

    with pytest.raises(AmbiguousError, match=r"id=.*constraints=") as exc:
        get_target(
            db_session,
            _cmd(
                DeleteCommand,
                "target",
                component="ffmpeg",
                version="7.1.1",
                os="windows",
                arch="amd64",
                constraints=[
                    {
                        "type": "range",
                        "name": "windows_major",
                        "min": 10,
                        "max": None,
                    }
                ],
            ),
        )
    message = str(exc.value)
    assert str(first.id) in message
    assert str(second.id) in message
    assert "windows_major" in message


def test_get_target_not_found(db_session: Session) -> None:
    component = make_component(db_session, "ffmpeg")
    make_release(db_session, component, 7, 1, 1)
    with pytest.raises(NotFoundError, match="linux/amd64"):
        get_target(
            db_session,
            _cmd(
                DeleteCommand,
                "target",
                component="ffmpeg",
                version="7.1.1",
                os="linux",
                arch="amd64",
            ),
        )


def test_get_artifact_by_id_and_path(db_session: Session) -> None:
    component = make_component(db_session, "ffmpeg")
    release = make_release(db_session, component, 7, 1, 1)
    target = make_target(db_session, release, "windows", "amd64")
    path = "ffmpeg/7.1.1/windows-amd64/base/bin/ffmpeg.exe.gz"
    artifact = make_artifact(db_session, target, path)

    by_id = get_artifact(db_session, _cmd(InfoCommand, "artifact", id=artifact.id))
    by_path = get_artifact(
        db_session, _cmd(InfoCommand, "artifact", storage_path=path)
    )
    assert by_id.id == artifact.id
    assert by_path.id == artifact.id


def test_get_artifact_not_found(db_session: Session) -> None:
    with pytest.raises(NotFoundError, match="missing"):
        get_artifact(
            db_session,
            _cmd(InfoCommand, "artifact", storage_path="missing/path"),
        )


def test_parse_config_rejects_mixed_id_and_name() -> None:
    with pytest.raises(ValidationError, match="id lookup"):
        parse_command(
            b'{"command":"delete","entity":"component","id":1,"component":"ffmpeg"}'
        )


def test_parse_config_rejects_id_combined_with_os_arch() -> None:
    with pytest.raises(ValidationError, match="id lookup"):
        parse_command(
            b'{"command":"delete","entity":"target","id":1,"os":"windows","arch":"amd64"}'
        )


def test_parse_config_accepts_target_unrestricted_platform() -> None:
    # CLI `@any/any` serializes as JSON null; admin stores that as SQL NULL.
    parsed = parse_command(
        b'{"command":"delete","entity":"target","component":"ffmpeg",'
        b'"version":"7.1.1","os":null,"arch":null}'
    )
    assert isinstance(parsed, DeleteCommand)
    assert parsed.os is None
    assert parsed.arch is None


def test_parse_config_omitted_target_platform_is_unrestricted() -> None:
    parsed = parse_command(
        b'{"command":"delete","entity":"target","component":"ffmpeg",'
        b'"version":"7.1.1"}'
    )
    assert isinstance(parsed, DeleteCommand)
    assert parsed.os is None
    assert parsed.arch is None


def test_parse_config_rejects_constraints_on_component() -> None:
    with pytest.raises(ValidationError, match="component lookup"):
        parse_command(
            b'{"command":"list","entity":"component","component":"ffmpeg",'
            b'"constraints":[{"type":"str","name":"distro","value":"ubuntu"}]}'
        )


def test_parse_config_list_all_components() -> None:
    parsed = parse_command(b'{"command":"list","entity":"component"}')
    assert isinstance(parsed, ListCommand)
    assert parsed.entity == "component"
    assert parsed.id is None
    assert parsed.component is None


def test_parse_config_rejects_delete_and_info_without_component() -> None:
    with pytest.raises(ValidationError, match="component name or id"):
        parse_command(b'{"command":"delete","entity":"component"}')
    with pytest.raises(ValidationError, match="component name or id"):
        parse_command(b'{"command":"info","entity":"component"}')


def test_parse_config_rejects_os_on_component() -> None:
    with pytest.raises(ValidationError, match="component lookup"):
        parse_command(
            b'{"command":"delete","entity":"component","component":"ffmpeg",'
            b'"os":"windows"}'
        )


def test_parse_config_requires_command_tag() -> None:
    with pytest.raises(ValidationError, match="Invalid config payload"):
        parse_command(
            b'{"component":"ffmpeg","version":"7.1.1",'
            b'"target":{"os":"windows","arch":"amd64"}}'
        )


def test_parse_config_tagged_upload() -> None:
    parsed = parse_command(
        b'{"command":"upload","component":"ffmpeg","version":"7.1.1",'
        b'"target":{"os":"windows","arch":"amd64"}}'
    )
    assert isinstance(parsed, UploadCommand)
    assert parsed.canonical_version == "7.1.1"


def test_parse_config_rejects_bad_release_shape() -> None:
    with pytest.raises(ValidationError, match="component and version"):
        parse_command(b'{"command":"list","entity":"release","component":"ffmpeg"}')


def test_parse_config_validates_version() -> None:
    with pytest.raises(ValidationError, match="could not be parsed"):
        parse_command(
            b'{"command":"info","entity":"release","component":"x","version":"nope"}'
        )
