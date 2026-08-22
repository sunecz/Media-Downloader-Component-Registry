from dataclasses import dataclass

from core.version import SemIdent, VersionInfo

DEFAULT_NUMERIC_WIDTH = 12


@dataclass(slots=True, frozen=True)
class DatabaseVersionInfo:
    major: int
    minor: int
    patch: int
    extra: list[int]
    prerelease: list[str] | None
    build: str | None
    original: str


def encode_prerelease(
    prerelease: list[SemIdent] | None,
    numeric_width: int = DEFAULT_NUMERIC_WIDTH,
) -> list[str] | None:
    if not prerelease:
        return None

    encoded: list[str] = []

    for ident in prerelease:
        if isinstance(ident, int):
            if ident < 0:
                raise ValueError(
                    "Prerelease numeric identifiers must be non-negative"
                )

            encoded.append(f"N:{ident:0{numeric_width}d}")
        else:
            encoded.append(f"S:{ident.lower()}")

    return encoded


def decode_prerelease(prerelease: list[str] | None) -> list[SemIdent]:
    if prerelease is None:
        return []

    decoded: list[SemIdent] = []

    for element in prerelease:
        if element.startswith("N:"):
            decoded.append(int(element[2:]))
        elif element.startswith("S:"):
            decoded.append(element[2:])
        else:
            raise ValueError(
                f"Invalid encoded prerelease element: {element}"
            )

    return decoded


def to_db_version(version: VersionInfo) -> DatabaseVersionInfo:
    return DatabaseVersionInfo(
        major=version.major,
        minor=version.minor,
        patch=version.patch,
        extra=version.extra,
        prerelease=encode_prerelease(version.prerelease),
        build=version.build,
        original=version.original,
    )


def from_db_version(version: DatabaseVersionInfo) -> VersionInfo:
    return VersionInfo(
        major=version.major,
        minor=version.minor,
        patch=version.patch,
        extra=version.extra,
        prerelease=decode_prerelease(version.prerelease),
        build=version.build,
        original=version.original,
        parsed_as="unknown",
    )
