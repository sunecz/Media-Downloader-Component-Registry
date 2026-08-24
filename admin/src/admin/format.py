from core.models import Release, Target, TargetConstraint
from core.parser import from_db_version, DatabaseVersionInfo
from core.version import format_version
from admin.storage import platform_path_segment


def format_constraint_fields(
    kind: str,
    *,
    min: int | None = None,
    max: int | None = None,
    value: str | None = None,
) -> str:
    """Render one constraint as a CLI-style `name:opvalue` token."""
    if value is not None:
        return f"{kind}:={value}"
    if min is not None and max is not None:
        if min == max:
            return f"{kind}:={min}"
        return f"{kind}:>={min},<={max}"
    if min is not None:
        return f"{kind}:>={min}"
    if max is not None:
        return f"{kind}:<={max}"
    return kind


def format_constraint(constraint: TargetConstraint) -> str:
    """Render one stored constraint as a CLI-style `name:opvalue` token."""
    return format_constraint_fields(
        constraint.kind,
        min=constraint.min_int,
        max=constraint.max_int,
        value=constraint.value_str,
    )


def format_target(target: Target) -> str:
    component = target.release.component.name
    version = release_canonical_version(target.release)
    platform = f"{target.os}/{target.arch}"
    constraint_str = "".join(
        f"#{format_constraint(c)}" for c in target.constraints
    )
    return f"{component}:{version}@{platform}{constraint_str}"


def release_canonical_version(release: Release) -> str:
    """Return the canonical formatted version stored for `release`."""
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


def component_label(release: Release) -> str:
    return f"{release.component.name} {release_canonical_version(release)}"


def platform_label(os: str | None, arch: str | None) -> str:
    return f"{platform_path_segment(os)}/{platform_path_segment(arch)}"
