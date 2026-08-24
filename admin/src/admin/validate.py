"""
Input validation for the admin backend.

All validation raises `ValidationError` with a human-readable message.
Functions are deliberately stateless so they can be called in any order
and reused in tests.
"""

import re
from pathlib import Path

from admin.errors import ValidationError
from core.version import SemIdent, VersionInfo, parse_version

# ---------------------------------------------------------------------------
# Allowlists
# ---------------------------------------------------------------------------

_KNOWN_OS: frozenset[str] = frozenset({
    "windows",
    "linux",
    "macos",
})

_KNOWN_ARCH: frozenset[str] = frozenset({
    "amd64",
    "arm64",
})

# Component names: lowercase alphanumeric, dots, dashes, underscores.
# Must start with a letter or digit.
_COMPONENT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")

# ---------------------------------------------------------------------------
# Public validators
# ---------------------------------------------------------------------------


def validate_component_name(name: str) -> None:
    """
    Ensure `name` is a safe, lowercase component identifier.

    Raises `ValidationError` if it is empty or contains characters outside
    `[a-z0-9._-]`.
    """
    if not name:
        raise ValidationError("Component name must not be empty")
    if not _COMPONENT_NAME_RE.fullmatch(name):
        raise ValidationError(
            f"Invalid component name {name!r}: must match [a-z0-9][a-z0-9._-]*"
        )


def validate_version(version_str: str) -> VersionInfo:
    """
    Parse `version_str` and return the `VersionInfo`.

    Raises `ValidationError` if the string is empty or cannot be parsed
    into a meaningful version (`parsed_as == 'unknown'`).
    """
    if not version_str:
        raise ValidationError("Version string must not be empty")

    info = parse_version(version_str)

    if info.parsed_as == "unknown":
        raise ValidationError(
            f"Version string {version_str!r} could not be parsed into a "
            "recognisable version number"
        )

    return info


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


def validate_target(os_val: str | None, arch_val: str | None) -> None:
    """
    Ensure `os_val` and `arch_val` are known platform identifiers.

    `None` means a platform-agnostic wildcard (CLI token `any`, SQL NULL).
    Empty strings and the literal storage sentinel `any` are rejected.
    Raises `ValidationError` for unknown values.
    """
    _validate_platform_side(os_val, "OS", _KNOWN_OS)
    _validate_platform_side(arch_val, "arch", _KNOWN_ARCH)


def _validate_platform_side(
    value: str | None,
    label: str,
    known: frozenset[str],
) -> None:
    if value is None:
        return
    if not value:
        raise ValidationError(f"Target {label} must not be empty")
    if value == "any":
        raise ValidationError(
            f"Target {label} {value!r} is reserved for platform-agnostic "
            "storage paths; omit the field (CLI token: any) instead"
        )
    if value not in known:
        raise ValidationError(
            f"Unknown target {label} {value!r}. "
            f"Known values: {", ".join(sorted(known))}"
        )


def validate_artifact_path(path: str) -> None:
    """
    Ensure `path` is a safe relative file path suitable for storage.

    Rejects:
    - empty strings
    - absolute paths
    - paths containing `..`
    - paths containing null bytes
    - paths whose first component starts with `.`

    Raises `ValidationError` on any violation.
    """
    if not path:
        raise ValidationError("Artifact path must not be empty")

    if "\x00" in path:
        raise ValidationError(f"Artifact path contains null byte: {path!r}")

    p = Path(path)

    if p.is_absolute():
        raise ValidationError(f"Artifact path must be relative, got: {path!r}")

    if ".." in p.parts:
        raise ValidationError(
            f"Artifact path must not contain '..': {path!r}"
        )

    # Reject hidden entries at any level (e.g. ".hidden" or "dir/.hidden").
    for part in p.parts:
        if part.startswith("."):
            raise ValidationError(
                f"Artifact path must not contain hidden entries (starting with '.'): "
                f"{path!r}"
            )


def validate_base_install_path(base_path: str) -> str:
    """
    Validate and normalize optional base install path.

    Returns a normalized POSIX-style relative path without a trailing slash.
    Empty input is allowed and returned unchanged.
    """
    if not base_path:
        return ""

    if "\x00" in base_path:
        raise ValidationError(
            f"Base install path contains null byte: {base_path!r}"
        )

    normalized = Path(base_path.replace("\\", "/")).as_posix().strip("/")
    if not normalized:
        return ""

    validate_artifact_path(normalized)
    return normalized


def validate_filename(filename: str) -> str:
    """
    Validate and normalize an optional artifact filename override.

    Empty input is allowed and returned unchanged. Non-empty values must be
    a safe relative path (typically a single leaf name).
    """
    if not filename:
        return ""

    if "\x00" in filename:
        raise ValidationError(f"Filename contains null byte: {filename!r}")

    normalized = Path(filename.replace("\\", "/")).as_posix().strip("/")
    if not normalized:
        return ""

    validate_artifact_path(normalized)
    return normalized


def validate_has_artifacts(tmp_dir: Path) -> None:
    """
    Raise `ValidationError` if `tmp_dir` contains no files.

    An upload with zero regular files is never valid.
    """
    has_files = any(p.is_file() for p in tmp_dir.rglob("*"))
    if not has_files:
        raise ValidationError(
            "Upload contains no regular files - the tar archive was empty"
        )
