"""
Tests for the API edge that maps typed request fields into the core Env.

The concrete constraint catalogue and required-dimension rules live here (not in
core), so this is where the windows ``windows_version_major`` rule is enforced.
"""

import pytest

from api import schemas
from api.exceptions import ValidationException
from api.factories import create_env
from core.resolver import Env


def _env(
    os: str,
    arch: str = "amd64",
    windows_version_major: int | None = None,
) -> Env:
    return create_env(
        schemas.TargetDescriptor(os=os, arch=arch),
        schemas.TargetConstraintsDescriptor(
            windows_version_major=windows_version_major,
        ),
    )


def test_windows_without_version_is_rejected() -> None:
    with pytest.raises(ValidationException) as exc:
        _env(os="windows", windows_version_major=None)
    assert exc.value.status_code == 400


def test_windows_with_version_maps_to_constraint() -> None:
    env = _env(os="windows", windows_version_major=7)
    assert dict(env.constraints) == {"windows_version_major": 7}


def test_non_windows_omits_constraint() -> None:
    env = _env(os="linux", windows_version_major=None)
    assert dict(env.constraints) == {}


def test_non_windows_still_maps_a_provided_version() -> None:
    # The field is only REQUIRED on windows; if supplied elsewhere it still maps.
    env = _env(os="linux", windows_version_major=10)
    assert dict(env.constraints) == {"windows_version_major": 10}
