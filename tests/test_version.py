import pytest

from core.version import (
    ParsedAs,
    SemIdent,
    VersionInfo,
    format_version,
    parse_version,
    parse_version_range,
)


def check(
    v: VersionInfo,
    *,
    major: int,
    minor: int,
    patch: int,
    extra: list[int] | None = None,
    prerelease: list[SemIdent] | None = None,
    build: str | None = None,
    parsed_as: ParsedAs | None = None,
) -> None:
    if extra is None:
        extra = []

    assert v.major == major
    assert v.minor == minor
    assert v.patch == patch
    assert v.extra == extra
    assert v.prerelease == prerelease
    assert v.build == build

    if parsed_as is not None:
        assert v.parsed_as == parsed_as


# ------------------------------------------------------------------
# Strict SemVer tests
# ------------------------------------------------------------------


def test_semver_basic():
    v = parse_version("1.2.3")

    check(
        v,
        major=1,
        minor=2,
        patch=3,
        parsed_as="semver",
    )


def test_semver_prerelease():
    v = parse_version("1.2.3-alpha.1")

    check(
        v,
        major=1,
        minor=2,
        patch=3,
        prerelease=["alpha", 1],
        parsed_as="semver",
    )


def test_semver_build():
    v = parse_version("1.2.3+build.7")

    check(
        v,
        major=1,
        minor=2,
        patch=3,
        build="build.7",
        parsed_as="semver",
    )


def test_semver_full():
    v = parse_version("1.2.3-rc.1+build.45")

    check(
        v,
        major=1,
        minor=2,
        patch=3,
        prerelease=["rc", 1],
        build="build.45",
        parsed_as="semver",
    )


def test_semver_numeric_prerelease():
    v = parse_version("1.2.3-1")

    check(
        v,
        major=1,
        minor=2,
        patch=3,
        prerelease=[1],
        parsed_as="semver",
    )


# ------------------------------------------------------------------
# Real-world version formats
# ------------------------------------------------------------------


def test_chrome_style():
    v = parse_version("122.0.6261.111")

    check(
        v,
        major=122,
        minor=0,
        patch=6261,
        extra=[111],
        parsed_as="realworld",
    )


def test_firefox_beta():
    v = parse_version("123.0b9")

    check(
        v,
        major=123,
        minor=0,
        patch=0,
        prerelease=["beta", 9],
        parsed_as="realworld",
    )


def test_openssh_patchlevel():
    v = parse_version("OpenSSH_9.9p2")

    check(
        v,
        major=9,
        minor=9,
        patch=0,
        extra=[2],
        parsed_as="realworld",
    )


def test_ubuntu_version():
    v = parse_version("Ubuntu 22.04.4 LTS")

    check(
        v,
        major=22,
        minor=4,
        patch=4,
        parsed_as="realworld",
    )


def test_node_prefix_v():
    v = parse_version("v20.11.0")

    check(
        v,
        major=20,
        minor=11,
        patch=0,
        parsed_as="realworld",
    )


def test_debian_revision():
    v = parse_version("24.0.7-1")

    check(
        v,
        major=24,
        minor=0,
        patch=7,
        prerelease=[1],
        parsed_as="semver",
    )


# ------------------------------------------------------------------
# Date-style versions
# ------------------------------------------------------------------


def test_date_version():
    v = parse_version("2025-02-01")

    check(
        v,
        major=2025,
        minor=2,
        patch=1,
        parsed_as="realworld",
    )


def test_date_with_prefix():
    v = parse_version("release-2025-02-01")

    check(
        v,
        major=2025,
        minor=2,
        patch=1,
        parsed_as="realworld",
    )


# ------------------------------------------------------------------
# Weird / fallback inputs
# ------------------------------------------------------------------


def test_no_version_found():
    v = parse_version("version unknown")

    check(
        v,
        major=0,
        minor=0,
        patch=0,
        prerelease=["version unknown"],
        parsed_as="unknown",
    )


def test_empty_string():
    v = parse_version("")

    check(
        v,
        major=0,
        minor=0,
        patch=0,
        prerelease=[""],
        parsed_as="unknown",
    )

# ------------------------------------------------------------------
# Unconsumed version text must fail, not be dropped
# ------------------------------------------------------------------


def test_semver_custom_prerelease_with_build():
    v = parse_version("9.1.0-custom.1+local")

    check(
        v,
        major=9,
        minor=1,
        patch=0,
        prerelease=["custom", 1],
        build="local",
        parsed_as="semver",
    )
    assert format_version(v) == "9.1.0-custom.1+local"


@pytest.mark.parametrize(
    "text",
    ["9.1-custom.1+local", "9.1-foo", "1.2.3-foo!bar", "9.1-", "9.1+"],
)
def test_unconsumed_suffix_is_unknown(text: str):
    assert parse_version(text).parsed_as == "unknown"


def test_real_world_build_and_known_tags_still_parse():
    check(
        parse_version("9.1+custom"),
        major=9, minor=1, patch=0, build="custom", parsed_as="realworld",
    )
    check(
        parse_version("9.1-dev.1+local"),
        major=9, minor=1, patch=0, prerelease=["dev", 1], build="local",
        parsed_as="realworld",
    )
    check(
        parse_version("1.2-rc1"),
        major=1, minor=2, patch=0, prerelease=["rc", 1], parsed_as="realworld",
    )
    check(
        parse_version("1.08"),
        major=1, minor=8, patch=0, parsed_as="realworld",
    )


# ------------------------------------------------------------------
# Identifier typing checks
# ------------------------------------------------------------------


def test_prerelease_numeric_type():
    v = parse_version("1.2.3-rc.2")

    assert v.prerelease is not None
    assert isinstance(v.prerelease[1], int)


def test_prerelease_string_type():
    v = parse_version("1.2.3-alpha")

    assert v.prerelease is not None
    assert isinstance(v.prerelease[0], str)


# ------------------------------------------------------------------
# Canonical formatting
# ------------------------------------------------------------------


def test_format_version_basic() -> None:
    assert format_version(parse_version("1.2.3")) == "1.2.3"


def test_format_version_normalizes_two_segment_input() -> None:
    assert format_version(parse_version("1.08")) == "1.8.0"


def test_format_version_includes_prerelease_and_build() -> None:
    assert (
        format_version(parse_version("1.2.3-rc.1+build.45"))
        == "1.2.3-rc.1+build.45"
    )


def test_format_version_includes_extra_segments() -> None:
    assert format_version(parse_version("122.0.6261.111")) == "122.0.6261.111"


# ------------------------------------------------------------------
# Version range tests
# ------------------------------------------------------------------


def test_version_range_exact_pin() -> None:
    r = parse_version_range("1.2.3")
    assert r.min == parse_version("1.2.3")
    assert r.max == parse_version("1.2.3")


def test_version_range_min_only() -> None:
    r = parse_version_range("1.2.3..")
    assert r.min == parse_version("1.2.3")
    assert r.max is None


def test_version_range_max_only() -> None:
    r = parse_version_range("..1.2.3")
    assert r.min is None
    assert r.max == parse_version("1.2.3")


def test_version_range_min_and_max() -> None:
    r = parse_version_range("1.0.0..2.0.0")
    assert r.min == parse_version("1.0.0")
    assert r.max == parse_version("2.0.0")


def test_version_range_rejects_empty_range() -> None:
    with pytest.raises(ValueError, match="both bounds are empty"):
        parse_version_range("..")


def test_version_range_rejects_too_many_separators() -> None:
    with pytest.raises(ValueError, match="too many '..' separators"):
        parse_version_range("1.0.0..2.0.0..3.0.0")


def test_version_range_accepts_semver_prerelease_with_build() -> None:
    r = parse_version_range("9.1.0-custom.1+local..")
    assert r.min == parse_version("9.1.0-custom.1+local")
    assert r.max is None


@pytest.mark.parametrize(
    "text", ["1.2.3-foo!bar", "9.1-custom.1..", "..9.1-custom.1", "nonsense"]
)
def test_version_range_rejects_unparseable_version(text: str) -> None:
    with pytest.raises(ValueError, match="invalid version"):
        parse_version_range(text)
