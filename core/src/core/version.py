"""
Parse, compare, and format version strings.

Supports strict SemVer, common real-world version formats, and renders
parsed versions back to a canonical string for storage paths and API output.
"""

import re
from dataclasses import dataclass
from typing import Literal

type SemIdent = int | str
type ParsedAs = Literal["semver", "realworld", "unknown"]


@dataclass(slots=True, frozen=True)
class VersionInfo:
    major: int
    minor: int
    patch: int
    extra: list[int]
    prerelease: list[SemIdent] | None
    build: str | None
    original: str
    parsed_as: ParsedAs


# ---------------------------------------------------------------------------
# Strict SemVer
# ---------------------------------------------------------------------------

_SEMVER_RE = re.compile(
    r"""
    ^
    (?P<major>0|[1-9]\d*)
    \.
    (?P<minor>0|[1-9]\d*)
    \.
    (?P<patch>0|[1-9]\d*)
    (?:-
        (?P<prerelease>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)
    )?
    (?:\+
        (?P<build>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)
    )?
    $
    """,
    re.VERBOSE,
)


def _valid_numeric_identifier(token: str) -> bool:
    return token == "0" or (token.isdigit() and not token.startswith("0"))


def _split_prerelease(value: str | None) -> list[SemIdent] | None:
    if value is None:
        return None

    out: list[SemIdent] = []

    for part in value.split("."):
        if part.isdigit():
            out.append(int(part))
        else:
            out.append(part.lower())

    return out if out else None


def _parse_semver(text: str) -> VersionInfo | None:
    match = _SEMVER_RE.fullmatch(text)
    if not match:
        return None

    prerelease_raw = match.group("prerelease")

    if prerelease_raw is not None:
        # Validate numeric identifiers (no leading zeros)
        for part in prerelease_raw.split("."):
            if part.isdigit() and not _valid_numeric_identifier(part):
                return None

    return VersionInfo(
        major=int(match.group("major")),
        minor=int(match.group("minor")),
        patch=int(match.group("patch")),
        extra=[],
        prerelease=_split_prerelease(prerelease_raw),
        build=match.group("build"),
        original=text,
        parsed_as="semver",
    )


# ---------------------------------------------------------------------------
# Real-world fallback
# ---------------------------------------------------------------------------

_PRERELEASE_CANON: dict[str, str] = {
    "a": "alpha",
    "alpha": "alpha",
    "b": "beta",
    "beta": "beta",
    "rc": "rc",
    "pre": "pre",
    "preview": "preview",
    "dev": "dev",
    "nightly": "nightly",
    "snapshot": "snapshot",
    "ea": "ea",
    "canary": "canary",
}


_REALWORLD_RE = re.compile(
    r"""
    (?ix)

    (?<!\d)
    v?

    (?P<core>
        (?:\d{4}[.-]\d{1,2}[.-]\d{1,2})        # date version
        |
        (?:\d+(?:[._-]\d+){0,12})              # numeric segments
    )

    (?P<ppatch>p\d+)?                          # OpenSSH patchlevel

    (?:
        [\s._-]?
        (?P<tag>alpha|beta|rc|pre|preview|canary|dev|nightly|snapshot|ea|a|b)
        [\s._-]?
        (?P<tagnum>\d+)?
    )?

    (?P<build>
        (?:\+|[\s._-](?:build|rev|revision|r)[\s._-]?)
        [0-9a-z]+(?:[._-][0-9a-z]+)*
    )?

    (?!\d)
    """,
    re.VERBOSE,
)


def parse_version(text: str) -> VersionInfo:
    raw = text.strip()

    # 1) Strict SemVer
    semver = _parse_semver(raw)
    if semver:
        return semver

    # 2) Real-world fallback
    match = _REALWORLD_RE.search(raw)

    # Text glued to the match (e.g. "-custom.1" in "9.1-custom.1") is part of
    # the version and would be dropped silently; only whitespace-separated
    # trailing text (e.g. " LTS") may be ignored.
    if match and raw[match.end():][:1].strip():
        match = None

    if not match:
        return VersionInfo(
            major=0,
            minor=0,
            patch=0,
            extra=[],
            prerelease=[raw.lower()],
            build=None,
            original=text,
            parsed_as="unknown",
        )

    core = match.group("core")
    ppatch = match.group("ppatch") or ""
    tag = (match.group("tag") or "").lower()
    tagnum = match.group("tagnum") or ""
    build_raw = (match.group("build") or "").strip()

    nums = [int(x) for x in re.split(r"[._-]", core) if x]

    # Date version: YYYY-M-D
    if (
        len(nums) == 3
        and nums[0] >= 1900
        and 1 <= nums[1] <= 12
        and 1 <= nums[2] <= 31
    ):
        major, minor, patch = nums
        extra: list[int] = []

    else:
        major = nums[0] if len(nums) > 0 else 0
        minor = nums[1] if len(nums) > 1 else 0
        patch = nums[2] if len(nums) > 2 else 0
        extra = nums[3:]

    # OpenSSH patchlevel
    if ppatch:
        extra.append(int(ppatch[1:]))

    prerelease: list[SemIdent] | None = None

    if tag:
        prerelease = []
        prerelease.append(_PRERELEASE_CANON.get(tag, tag))
        if tagnum:
            prerelease.append(int(tagnum))

    build = None
    if build_raw:
        build = build_raw[1:] if build_raw.startswith("+") else build_raw

    return VersionInfo(
        major=major,
        minor=minor,
        patch=patch,
        extra=extra,
        prerelease=prerelease,
        build=build,
        original=text,
        parsed_as="realworld",
    )

# ---------------------------------------------------------------------------
# Canonical formatting
# ---------------------------------------------------------------------------


@dataclass(slots=True, frozen=True)
class VersionRange:
    min: VersionInfo | None
    max: VersionInfo | None


def _parse_known_version(text: str) -> VersionInfo:
    """`parse_version`, but raises `ValueError` for an unparseable version."""
    version = parse_version(text)
    if version.parsed_as == "unknown":
        raise ValueError(
            f"invalid version {text!r}: expected "
            "MAJOR.MINOR.PATCH[-prerelease][+build]"
        )
    return version


def parse_version_range(text: str) -> VersionRange:
    """
    Parse a version or an inclusive range using `..`:
      "A"    -> min=A, max=A   (exact pin)
      "A.."  -> min=A, max=None
      "..A"  -> min=None, max=A
      "A..B" -> min=A, max=B

    Raises ValueError if the range syntax itself is malformed (a second
    `..` separator, or both bounds empty) or a bound is not a valid version.
    """
    if ".." not in text:
        version = _parse_known_version(text)
        return VersionRange(min=version, max=version)

    left, _, right = text.partition("..")
    if ".." in right:
        raise ValueError(
            f"invalid version range {text!r}: too many '..' separators"
        )

    min_version = _parse_known_version(left) if left else None
    max_version = _parse_known_version(right) if right else None

    if min_version is None and max_version is None:
        raise ValueError(
            f"invalid version range {text!r}: both bounds are empty"
        )

    return VersionRange(min=min_version, max=max_version)


def version_sort_key(version: VersionInfo) -> tuple[
    int, int, int, tuple[int, ...], bool, tuple[tuple[int, int | str], ...]
]:
    """Lexicographic key matching resolver order (numeric, then stable, then prerelease)."""
    prerelease: tuple[tuple[int, int | str], ...]
    if version.prerelease is None:
        prerelease = ()
    else:
        encoded: list[tuple[int, int | str]] = []
        for ident in version.prerelease:
            encoded.append(_prerelease_sort_ident(ident))
        prerelease = tuple(encoded)

    return (
        version.major,
        version.minor,
        version.patch,
        tuple(version.extra),
        version.prerelease is None,
        prerelease,
    )


def _prerelease_sort_ident(ident: SemIdent) -> tuple[int, int | str]:
    if isinstance(ident, int):
        return (0, ident)
    return (1, ident)


def format_version(version: VersionInfo) -> str:
    """
    Render a parsed version to its canonical string form.

    Numeric segments are written without leading zeros. Missing patch and
    extra segments are preserved as zero values (for example, ``1.08`` becomes
    ``1.8.0``).
    """
    result = f"{version.major}.{version.minor}.{version.patch}"

    if version.extra:
        extra = ".".join(str(segment) for segment in version.extra)
        result = f"{result}.{extra}"

    if version.prerelease:
        prerelease = ".".join(str(ident) for ident in version.prerelease)
        result = f"{result}-{prerelease}"

    if version.build:
        result = f"{result}+{version.build}"

    return result
