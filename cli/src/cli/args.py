"""
Argument parsing for the Component Registry CLI.
"""

import argparse
from pathlib import Path
from typing import Literal, NamedTuple


class RangeConstraintArg(NamedTuple):
    """Parsed numeric comparator constraint."""
    name: str
    min: int | None
    max: int | None


class StrConstraintArg(NamedTuple):
    """Parsed exact string constraint."""
    name: str
    value: str


def _split_unquoted(value: str, sep: str) -> list[str]:
    """Split on `sep` outside quoted spans, preserving their contents."""
    if len(sep) != 1:
        raise ValueError("separator must be a single character")

    if '"' not in value:
        return value.split(sep)

    parts: list[str] = []
    in_quotes = False
    length = len(value)
    part_start, i = 0, 0

    while i < length:
        ch = value[i]
        if ch == "\\" and in_quotes and i + 1 < length:
            i += 2
            continue
        if ch == '"':
            in_quotes = not in_quotes
            i += 1
            continue
        if ch == sep and not in_quotes:
            parts.append(value[part_start:i])
            part_start = i + 1
            i += 1
            continue
        i += 1

    if in_quotes:
        raise argparse.ArgumentTypeError(
            f"unterminated quoted value in {value!r}"
        )

    parts.append(value[part_start:])
    return parts


def _unquote(value: str) -> str:
    """Remove wrapping quotes and decode quote/backslash escapes."""
    if len(value) < 2 or not (value.startswith('"') and value.endswith('"')):
        return value

    inner = value[1:-1]
    if "\\" not in inner:
        return inner

    result: list[str] = []
    length = len(inner)
    part_start = 0
    search_start = 0

    while (escape := inner.find("\\", search_start)) != -1:
        if escape + 1 < length and inner[escape + 1] in {'"', "\\"}:
            result.append(inner[part_start:escape])
            result.append(inner[escape + 1])
            part_start = escape + 2
            search_start = part_start
        else:
            search_start = escape + 1

    result.append(inner[part_start:])
    return "".join(result)


type _ClauseOperator = Literal["=", ">=", "<="]

_EXCLUSIVE_BOUNDS_ERROR = (
    "exclusive version bounds ('<'/'>') are not supported; use >= / <="
)


def _parse_comparator_clause(
    token: str,
    value: str,
    *,
    context: str,
) -> tuple[_ClauseOperator, str]:
    """Parse one inclusive comparator clause and return its operator/value."""
    clause = token.strip()
    operator: str | None = None
    for candidate in (">=", "<=", "=", ">", "<"):
        if clause.startswith(candidate):
            operator = candidate
            break

    if operator is None:
        raise argparse.ArgumentTypeError(
            f"{context} clause must start with '=', '>=', or '<=' in {value!r}, "
            f"got {token!r}"
        )
    if operator == ">" or operator == "<":
        raise argparse.ArgumentTypeError(_EXCLUSIVE_BOUNDS_ERROR)

    clause_value = clause[len(operator):].strip()
    if not clause_value:
        raise argparse.ArgumentTypeError(
            f"{context} clause value is empty in {value!r}"
        )
    return operator, clause_value


def parse_constraint(
    value: str,
) -> RangeConstraintArg | StrConstraintArg:
    """Parse a numeric or exact-string comparator constraint."""
    parts = _split_unquoted(value, ":")
    if len(parts) != 2:
        raise argparse.ArgumentTypeError(
            f"constraint must be name:=value, name:>=integer, or "
            f"name:<=integer, got {value!r}"
        )

    name_s, clause_s = parts
    name = name_s.strip()
    if not name:
        raise argparse.ArgumentTypeError(
            f"constraint name is empty in {value!r}"
        )

    operator, clause_value = _parse_comparator_clause(
        clause_s, value, context="constraint"
    )
    try:
        numeric_value = int(clause_value)
    except ValueError:
        if operator != "=":
            raise argparse.ArgumentTypeError(
                f"constraint range operator {operator!r} requires an integer "
                f"value in {value!r}"
            ) from None
        return StrConstraintArg(name, _unquote(clause_value))

    match operator:
        case "=":
            return RangeConstraintArg(name, numeric_value, numeric_value)
        case ">=":
            return RangeConstraintArg(name, numeric_value, None)
        case "<=":
            return RangeConstraintArg(name, None, numeric_value)


class ExactDependencyArg(NamedTuple):
    """Parsed component-only dependency or exact comparator pin."""
    component: str
    version: str | None
    require_stable: bool | None
    os: str | None = None
    arch: str | None = None
    constraints: tuple[RangeConstraintArg | StrConstraintArg, ...] = ()


class RangeDependencyArg(NamedTuple):
    """Parsed inclusive comparator range."""
    component: str
    min: str | None
    max: str | None
    min_require_stable: bool | None
    max_require_stable: bool | None
    os: str | None = None
    arch: str | None = None
    constraints: tuple[RangeConstraintArg | StrConstraintArg, ...] = ()


type DependencyArg = ExactDependencyArg | RangeDependencyArg

_DEPENDENCY_FORMS = (
    "[<os>[/<arch>]@]<component>"
    "[:<op><version>[:stable|any][,<op><version>[:stable|any]]]"
    "[#<name>:<op><value>]..."
)


def parse_optional_platform(value: str) -> str | None:
    """Parse an optional OS/arch flag; the token `null` means any platform."""
    if value.lower() == "null":
        return None
    return value


def _parse_dependency_scope(value: str) -> tuple[str | None, str | None, str]:
    """Peel an optional `<os>[/<arch>]@` prefix from a dependency token."""
    parts = _split_unquoted(value, "@")
    if len(parts) == 1:
        return None, None, parts[0]
    if len(parts) != 2:
        raise argparse.ArgumentTypeError(
            f"dependency scope must contain a single '@' in {value!r}"
        )

    scope, remainder = parts
    if not scope:
        raise argparse.ArgumentTypeError(
            f"dependency scope prefix is empty in {value!r}"
        )
    if not remainder:
        raise argparse.ArgumentTypeError(
            f"dependency component is empty in {value!r}"
        )

    platform_parts = scope.split("/")
    if len(platform_parts) == 1:
        os_s = platform_parts[0].strip()
        return (
            parse_optional_platform(os_s) if os_s else None,
            None,
            remainder,
        )
    if len(platform_parts) != 2:
        raise argparse.ArgumentTypeError(
            f"dependency scope must be <os>[/<arch>]@ in {value!r}"
        )

    os_s, arch_s = (part.strip() for part in platform_parts)
    return (
        parse_optional_platform(os_s) if os_s else None,
        parse_optional_platform(arch_s) if arch_s else None,
        remainder,
    )


def _parse_stability_flag(token: str, value: str) -> bool | None:
    flag = token.strip().lower()
    if flag == "stable":
        return True
    if flag == "any":
        return None
    raise argparse.ArgumentTypeError(
        f"dependency stability flag must be 'stable' or 'any' in {value!r}, "
        f"got {token!r}"
    )


def parse_dependency(value: str) -> DependencyArg:
    """
    Parse a dependency pin, range, or component-only newest-version spec.

    Omitted comparator clauses are unbounded. `any` and an omitted flag mean
    no stability restriction; `stable` requires a stable release at a clause.
    """
    chunks = _split_unquoted(value, "#")
    dependency_chunk = chunks[0]
    os, arch, dependency_spec = _parse_dependency_scope(dependency_chunk)

    constraints: list[RangeConstraintArg | StrConstraintArg] = []
    for chunk in chunks[1:]:
        try:
            constraints.append(parse_constraint(chunk))
        except argparse.ArgumentTypeError as exc:
            raise argparse.ArgumentTypeError(
                f"invalid dependency constraint {chunk!r} in {value!r}: {exc}"
            ) from exc

    parts = _split_unquoted(dependency_spec, ":")
    if not parts or not parts[0].strip():
        raise argparse.ArgumentTypeError(
            f"dependency component is empty in {value!r}"
        )

    component = parts[0].strip()
    if len(parts) == 1:
        return ExactDependencyArg(
            component, None, None, os, arch, tuple(constraints)
        )

    version_spec = ":".join(parts[1:])
    parsed_clauses: list[tuple[_ClauseOperator, str, bool | None]] = []
    for clause_token in _split_unquoted(version_spec, ","):
        clause_parts = _split_unquoted(clause_token, ":")
        length_clause_parts = len(clause_parts)
        if length_clause_parts < 1 or length_clause_parts > 2:
            raise argparse.ArgumentTypeError(
                f"dependency clause must be <operator><version>"
                f"[:stable|any] in {value!r}, got {clause_token!r}"
            )
        operator, version = _parse_comparator_clause(
            clause_parts[0], value, context="dependency version"
        )
        stability = (
            _parse_stability_flag(clause_parts[1], value)
            if length_clause_parts == 2
            else None
        )
        parsed_clauses.append((operator, version, stability))

    exact_clauses = [
        clause for clause in parsed_clauses if clause[0] == "="
    ]
    if exact_clauses:
        if len(parsed_clauses) != 1:
            raise argparse.ArgumentTypeError(
                "cannot combine an exact pin (=) with a bound clause"
            )
        _, version, stability = exact_clauses[0]
        return ExactDependencyArg(
            component, version, stability, os, arch, tuple(constraints)
        )

    lower_clauses = [
        clause for clause in parsed_clauses if clause[0] == ">="
    ]
    upper_clauses = [
        clause for clause in parsed_clauses if clause[0] == "<="
    ]
    if len(lower_clauses) > 1:
        raise argparse.ArgumentTypeError(
            "duplicate lower-bound clause: at most one >= is allowed, "
            f"got {len(lower_clauses)}"
        )
    if len(upper_clauses) > 1:
        raise argparse.ArgumentTypeError(
            "duplicate upper-bound clause: at most one <= is allowed, "
            f"got {len(upper_clauses)}"
        )

    lower = lower_clauses[0] if lower_clauses else None
    upper = upper_clauses[0] if upper_clauses else None
    return RangeDependencyArg(
        component,
        lower[1] if lower else None,
        upper[1] if upper else None,
        lower[2] if lower else None,
        upper[2] if upper else None,
        os,
        arch,
        tuple(constraints),
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse command-line arguments for `cr upload`."""
    parser = argparse.ArgumentParser(
        prog="cr",
        description="Component Registry CLI - upload components via SSH or local admin entrypoint.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    upload = subparsers.add_parser(
        "upload",
        help="Upload component files to the registry",
    )
    upload.add_argument(
        "--component",
        required=True,
        metavar="<name>",
        help="Component name",
    )
    upload.add_argument(
        "--version",
        required=True,
        metavar="<version>",
        help="Component version",
    )
    upload.add_argument(
        "--os",
        default=None,
        metavar="<target-os>",
        dest="target_os",
        type=parse_optional_platform,
        help=(
            "Target OS. Omit or pass null for a platform-agnostic target."
        ),
    )
    upload.add_argument(
        "--arch",
        default=None,
        metavar="<target-arch>",
        dest="target_arch",
        type=parse_optional_platform,
        help=(
            "Target architecture. Omit or pass null for a platform-agnostic target."
        ),
    )
    upload.add_argument(
        "--constraint",
        action="append",
        default=[],
        metavar="<name>:(=|>=|<=)<value>",
        type=parse_constraint,
        help=(
            "Target constraint (repeatable). "
            "Use name:>=integer or name:<=integer for a numeric bound, "
            "name:=integer for an exact number, or name:=value for an exact "
            "string match."
        ),
    )
    upload.add_argument(
        "--dependency",
        action="append",
        default=[],
        metavar=_DEPENDENCY_FORMS,
        type=parse_dependency,
        help=(
            "Component dependency (repeatable). "
            "Optionally prefix with os@ or os/arch@ to scope an edge. "
            "Use a component name alone for the newest compatible version. "
            "Use component:=version for an exact pin; use >=version and/or "
            "<=version comma-separated for inclusive bounds. Append :stable "
            "or :any to a clause; any means no stability restriction. "
            "Append #name:<comparator><value> for dependency constraints."
        ),
    )
    upload.add_argument(
        "--base-install-path",
        default="",
        metavar="<relative-path>",
        help="Optional relative install path prefix for client extraction",
    )
    upload.add_argument(
        "--filename",
        default="",
        metavar="<name>",
        help=(
            "Override the artifact filename used for install_path and "
            "storage (single-file uploads only)"
        ),
    )
    upload.add_argument(
        "--server",
        default=None,
        metavar="<server-name>",
        help="Server alias from config (ignored with --local)",
    )
    upload.add_argument(
        "--local",
        action="store_true",
        help="Run the admin entrypoint on this machine (no SSH)",
    )
    upload.add_argument(
        "--remote-path",
        default=None,
        type=Path,
        metavar="<path>",
        help="Filesystem path to admin entrypoint.py (required with --local)",
    )
    upload.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="Suppress progress output (CLI sending lines and admin stderr)",
    )
    upload.add_argument(
        "inputs",
        nargs="+",
        type=Path,
        metavar="<inputs...>",
        help="Files, directories, or tar archives to upload",
    )

    ns = parser.parse_args(argv)
    if ns.local:
        if ns.remote_path is None:
            parser.error("--remote-path is required when using --local")
    elif ns.remote_path is not None:
        parser.error("--remote-path can only be used with --local")
    return ns
