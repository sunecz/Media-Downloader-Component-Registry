"""
Argument parsing for the Component Registry CLI.
"""

import argparse
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal, NamedTuple
from argparse import _SubParsersAction  # type: ignore[reportPrivateImportUsage] # noqa: E501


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


type ConstraintArg = RangeConstraintArg | StrConstraintArg


class ResolveEnvironmentArg(NamedTuple):
    """Concrete runtime environment used to resolve target dependencies."""
    os: str
    arch: str
    constraints: tuple[ConstraintArg, ...]


def parse_resolve_environment(value: str) -> ResolveEnvironmentArg:
    """Parse `<os>/<arch>[#<name>:=<value>]...` into a concrete environment."""
    chunks = _split_unquoted(value, "#")
    scope = chunks[0]
    try:
        os, arch = _split_platform_pair(scope, "any")
    except argparse.ArgumentTypeError as exc:
        raise argparse.ArgumentTypeError(
            f"resolve environment must start with <os>/<arch> in {value!r}"
        ) from exc
    if os is None or arch is None or "/" not in scope:
        raise argparse.ArgumentTypeError(
            f"resolve environment requires concrete <os>/<arch> in {value!r}"
        )

    constraints = _parse_constraint_chunks(
        chunks[1:], value=value, label="resolve environment"
    )
    non_exact = [
        constraint
        for constraint in constraints
        if isinstance(constraint, RangeConstraintArg)
        and constraint.min != constraint.max
    ]
    if non_exact:
        raise argparse.ArgumentTypeError(
            "resolve environment constraints must use exact '=value' clauses"
        )

    return ResolveEnvironmentArg(os, arch, tuple(constraints))


def _parse_numeric_id(value: str) -> int | None:
    """Return an int id when `value` is an ASCII digit string, else None."""
    if value.isascii() and value.isdigit():
        return int(value)
    return None


def _infer_entity(value: str) -> str | None:
    """
    Infer entity kind from a spec's shape; None if ambiguous.

    A bare numeric id could belong to any entity kind. A single `/` with no
    other marker matches none of the defined shapes (component forbids `/`,
    release needs `:`, target needs `@`, artifact needs 2+ `/`), so it too is
    ambiguous. Both cases require the entity to be given explicitly.
    """
    if _parse_numeric_id(value) is not None:
        return None
    if "@" in value:
        return "target"
    if ":" in value:
        return "release"
    slashes = value.count("/")
    if slashes >= 2:
        return "artifact"
    if slashes == 1:
        return None
    return "component"


def _parse_constraint_chunks(
    chunks: list[str],
    *,
    value: str,
    label: str,
) -> list[ConstraintArg]:
    constraints: list[ConstraintArg] = []
    for chunk in chunks:
        try:
            constraints.append(parse_constraint(chunk))
        except argparse.ArgumentTypeError as exc:
            raise argparse.ArgumentTypeError(
                f"invalid {label} constraint {chunk!r} in {value!r}: {exc}"
            ) from exc
    return constraints


def parse_optional_platform(value: str) -> str | None:
    """Parse an optional OS/arch flag; the token `any` means no restriction."""
    return _optional_platform_slot(value, "any")


def _optional_platform_slot(value: str, none_token: str) -> str | None:
    if not value or value.lower() == none_token.lower():
        return None
    return value


def _split_platform_pair(
    scope: str,
    none_token: str,
) -> tuple[str | None, str | None]:
    """
    Split `<os>[/<arch>]` or `/<arch>` into optional sides.

    An empty slot or `none_token` (case-insensitive) means no restriction.
    """
    platform_parts = scope.split("/")
    if len(platform_parts) == 1:
        return _optional_platform_slot(platform_parts[0].strip(), none_token), None
    if len(platform_parts) != 2:
        raise argparse.ArgumentTypeError(
            f"platform scope must be <os>[/<arch>], got {scope!r}"
        )
    os_s, arch_s = (part.strip() for part in platform_parts)
    return (
        _optional_platform_slot(os_s, none_token),
        _optional_platform_slot(arch_s, none_token),
    )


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

    try:
        os, arch = _split_platform_pair(scope, "any")
    except argparse.ArgumentTypeError:
        raise argparse.ArgumentTypeError(
            f"dependency scope must be <os>[/<arch>]@ in {value!r}"
        ) from None
    return os, arch, remainder


class EntityIdSpec(NamedTuple):
    """Direct numeric id lookup."""
    id: int


class EntityKeySpec(NamedTuple):
    """Natural-key lookup through the component/release/target hierarchy."""
    component: str
    version: str | None
    platform: tuple[str | None, str | None] | None = None
    constraints: tuple[ConstraintArg, ...] = ()


class StoragePathSpec(NamedTuple):
    """Artifact lookup by storage path."""
    path: str


type EntitySpecArg = EntityIdSpec | EntityKeySpec
type ArtifactSpecArg = EntityIdSpec | StoragePathSpec

_ENTITY_SPEC = "COMPONENT[:VERSION[@OS[/ARCH]][#CONSTRAINT]...]"
_HIERARCHY_ENTITIES = ("component", "release", "target")


def parse_entity_spec(value: str) -> EntitySpecArg:
    """
    Parse a hierarchy spec: a numeric id, or
    `COMPONENT[:VERSION[@OS[/ARCH]][#CONSTRAINT]...]`.

    All-digit ASCII strings are ids (e.g. `"007"` → id 7). Leading/trailing
    spaces prevent id short-circuit so `" 42"` is not treated as an id.
    """
    numeric_id = _parse_numeric_id(value)
    if numeric_id is not None:
        return EntityIdSpec(numeric_id)

    chunks = _split_unquoted(value, "#")
    head = chunks[0]
    constraints = _parse_constraint_chunks(
        chunks[1:], value=value, label="entity"
    )

    at_parts = _split_unquoted(head, "@")
    if len(at_parts) > 2:
        raise argparse.ArgumentTypeError(
            f"entity spec must contain at most one '@' in {value!r}"
        )

    name_version = at_parts[0]
    platform: tuple[str | None, str | None] | None = None
    if len(at_parts) == 2:
        scope = at_parts[1]
        if not scope:
            raise argparse.ArgumentTypeError(
                f"entity spec platform scope is empty in {value!r}"
            )
        try:
            platform = _split_platform_pair(scope, "any")
        except argparse.ArgumentTypeError as exc:
            raise argparse.ArgumentTypeError(
                f"invalid entity spec platform scope in {value!r}: {exc}"
            ) from exc

    colon_parts = _split_unquoted(name_version, ":")
    if not colon_parts or not colon_parts[0].strip():
        raise argparse.ArgumentTypeError(
            f"entity spec component is empty in {value!r}"
        )
    component = colon_parts[0].strip()
    version: str | None = None
    if len(colon_parts) > 1:
        version = ":".join(colon_parts[1:]).strip()
        if not version:
            raise argparse.ArgumentTypeError(
                f"entity spec version is empty in {value!r}"
            )

    return EntityKeySpec(
        component, version, platform, tuple(constraints)
    )


def parse_artifact_spec(value: str) -> ArtifactSpecArg:
    """Parse an artifact spec: a numeric id or a storage path."""
    numeric_id = _parse_numeric_id(value)
    if numeric_id is not None:
        return EntityIdSpec(numeric_id)
    if not value.strip():
        raise argparse.ArgumentTypeError("artifact spec is empty")
    return StoragePathSpec(value)


class ChannelTargetArg(NamedTuple):
    """Parsed `<component>:<version>` target for `cr channel set`."""
    component: str
    version: str


def parse_channel_target(value: str) -> ChannelTargetArg:
    """Parse a `cr channel set` target: `<component>:<version>`."""
    component, sep, version = value.partition(":")
    if not sep:
        raise argparse.ArgumentTypeError(
            f"channel set target must be <component>:<version>, got {value!r}"
        )
    component = component.strip()
    version = version.strip()
    if not component:
        raise argparse.ArgumentTypeError(f"component is empty in {value!r}")
    if not version:
        raise argparse.ArgumentTypeError(f"version is empty in {value!r}")
    return ChannelTargetArg(component, version)


def _validate_spec_for_entity(
    parser: argparse.ArgumentParser,
    entity: str,
    spec: EntitySpecArg | ArtifactSpecArg,
) -> None:
    if isinstance(spec, EntityIdSpec):
        return
    if isinstance(spec, StoragePathSpec):
        if entity != "artifact":
            parser.error("storage path spec is only valid for artifact")
        return
    if entity == "artifact":
        parser.error("artifact spec must be an id or a storage path")
    if entity == "component":
        if spec.version is not None or spec.platform is not None or spec.constraints:
            parser.error(
                "component spec must be a name or id "
                "(no :version, @platform, or #constraint)"
            )
        return
    if entity == "release":
        if spec.version is None:
            parser.error("release spec must be component:version or an id")
        if spec.platform is not None or spec.constraints:
            parser.error(
                "release spec must be component:version or an id "
                "(no @platform or #constraint)"
            )
        return
    if entity == "target":
        if spec.version is None or spec.platform is None:
            parser.error(
                "target spec must be component:version@os[/arch] "
                "(optional #constraint) or an id"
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

    constraints = _parse_constraint_chunks(
        chunks[1:], value=value, label="dependency"
    )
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


def parse_dependency_key(value: str) -> ExactDependencyArg:
    """Parse an edge identity for `unset`; version clauses are rejected."""
    dep = parse_dependency(value)
    if not isinstance(dep, ExactDependencyArg) or dep.version is not None:
        raise argparse.ArgumentTypeError(
            f"dependency key must not carry version clauses in {value!r}; "
            "use [<os>[/<arch>]@]<component>[#<constraint>...]"
        )
    return dep


def _add_transport_flags(
    parser: argparse.ArgumentParser,
    *,
    inherit: bool = False,
) -> None:
    """Add the shared transport flags; `inherit` keeps a parent parser's values."""
    unset: Any = argparse.SUPPRESS if inherit else None
    parser.add_argument(
        "--server",
        default=unset,
        metavar="<server-name>",
        help="Server alias from config (ignored with --local)",
    )
    parser.add_argument(
        "--local",
        action="store_true",
        default=argparse.SUPPRESS if inherit else False,
        help="Run the admin entrypoint on this machine (no SSH)",
    )
    parser.add_argument(
        "--remote-path",
        default=unset,
        type=Path,
        metavar="<path>",
        help="Filesystem path to admin entrypoint.sh (required with --local)",
    )
    parser.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        default=argparse.SUPPRESS if inherit else False,
        help="Suppress progress output (CLI sending lines and admin stderr)",
    )


def _add_lookup_parser(
    subparsers: _SubParsersAction[argparse.ArgumentParser],
    name: str,
    *,
    help: str,
    entities: tuple[str, ...],
    spec_help: str,
    with_json: bool = False,
    with_yes: bool = False,
    with_force: bool = False,
    with_all: bool = False,
    with_resolve: bool = False,
) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(name, help=help)
    parser.set_defaults(_valid_entities=entities)
    parser.add_argument(
        "tokens",
        nargs="+",
        metavar="<entity> <spec> | <spec>",
        help=spec_help,
    )
    if with_yes:
        parser.add_argument(
            "-y",
            "--yes",
            action="store_true",
            help="Skip the interactive confirmation prompt",
        )
    if with_force:
        parser.add_argument(
            "--force",
            action="store_true",
            help=(
                "Allow deleting a component that other targets still "
                "depend on"
            ),
        )
    if with_all:
        parser.add_argument(
            "--all",
            action="store_true",
            help=(
                "List every entity of the given kind "
                "(only `component` is currently supported)"
            ),
        )
    if with_json:
        parser.add_argument(
            "--json",
            action="store_true",
            help="Print machine-readable JSON instead of text",
        )
    if with_resolve:
        parser.add_argument(
            "--resolve",
            metavar="<os>/<arch>[#<constraint>...]",
            type=parse_resolve_environment,
            help=(
                "Resolve the full dependency tree for this concrete runtime "
                "environment (target info only)"
            ),
        )
    _add_transport_flags(parser)
    return parser


def _resolve_entity_tokens(
    parser: argparse.ArgumentParser,
    ns: argparse.Namespace,
    label: str,
    valid_entities: tuple[str, ...],
) -> None:
    """Resolve `ns.tokens` into `ns.entity`, `ns.spec_text` and `ns.spec`."""
    tokens: list[str] = ns.tokens
    if len(tokens) > 2:
        parser.error(f"{label}: too many arguments")
    if len(tokens) == 1:
        entity = _infer_entity(tokens[0])
        if entity is None:
            parser.error(
                f"cannot infer entity kind for {tokens[0]!r}; "
                f"specify it explicitly, e.g. "
                f"`{label} component {tokens[0]}`"
            )
        if entity not in valid_entities:
            parser.error(
                f"{label} does not support entity {entity!r} "
                f"(inferred from {tokens[0]!r}); "
                f"valid: {', '.join(valid_entities)}"
            )
        raw_spec = tokens[0]
    else:
        entity, raw_spec = tokens
        if entity not in valid_entities:
            parser.error(
                f"invalid entity choice: {entity!r} "
                f"(choose from {', '.join(valid_entities)})"
            )

    ns.entity = entity
    ns.spec_text = raw_spec
    try:
        if label == "info" and entity == "artifact":
            ns.spec = parse_artifact_spec(raw_spec)
        else:
            ns.spec = parse_entity_spec(raw_spec)
    except argparse.ArgumentTypeError as exc:
        parser.error(str(exc))
    _validate_spec_for_entity(parser, entity, ns.spec)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse command-line arguments for the Component Registry CLI."""
    parser = argparse.ArgumentParser(
        prog="cr",
        description=(
            "Component Registry CLI - upload, delete, list, and inspect "
            "components via SSH or a local admin entrypoint."
        ),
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
            "Target OS. Omit or pass any for a platform-agnostic target."
        ),
    )
    upload.add_argument(
        "--arch",
        default=None,
        metavar="<target-arch>",
        dest="target_arch",
        type=parse_optional_platform,
        help=(
            "Target architecture. Omit or pass any for a platform-agnostic "
            "target."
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
    _add_transport_flags(upload)
    upload.add_argument(
        "inputs",
        nargs="+",
        type=Path,
        metavar="<inputs...>",
        help="Files, directories, or tar archives to upload",
    )

    _add_lookup_parser(
        subparsers,
        "delete",
        help="Delete a component, release, or target from the registry",
        entities=_HIERARCHY_ENTITIES,
        spec_help=(
            f"<entity> <spec>, or just <spec> when its shape (id aside) "
            f"unambiguously implies the entity kind. spec is a numeric id "
            f"or {_ENTITY_SPEC}"
        ),
        with_yes=True,
        with_force=True,
    )
    _add_lookup_parser(
        subparsers,
        "list",
        help=(
            "List all components, or child rows of a component, "
            "release, or target"
        ),
        entities=_HIERARCHY_ENTITIES,
        spec_help=(
            f"<entity> <spec>, or just <spec> when its shape (id aside) "
            f"unambiguously implies the entity kind. spec is a numeric id "
            f"or {_ENTITY_SPEC}. Use --all component to list every component"
        ),
        with_json=True,
        with_all=True,
    )
    _add_lookup_parser(
        subparsers,
        "info",
        help="Show details for a component, release, target, or artifact",
        entities=(*_HIERARCHY_ENTITIES, "artifact"),
        spec_help=(
            f"<entity> <spec>, or just <spec> when its shape (id aside) "
            f"unambiguously implies the entity kind. spec is a numeric id, "
            f"artifact storage path, or {_ENTITY_SPEC}"
        ),
        with_json=True,
        with_resolve=True,
    )

    channel = subparsers.add_parser(
        "channel",
        help="Manage release channel pointers (stable, beta, dev, ...)",
    )
    _add_transport_flags(channel)
    channel_subparsers = channel.add_subparsers(
        dest="channel_action", required=True
    )

    channel_set = channel_subparsers.add_parser(
        "set", help="Point a channel at a component's version"
    )
    channel_set.add_argument(
        "channel", metavar="<channel>", help="Channel name",
    )
    channel_set.add_argument(
        "target",
        metavar="<component>:<version>",
        type=parse_channel_target,
        help="Component and version to point the channel at "
        "(the version must already be uploaded)",
    )

    channel_unset = channel_subparsers.add_parser(
        "unset", help="Remove one component's pointer for a channel"
    )
    channel_unset.add_argument(
        "channel", metavar="<channel>", help="Channel name",
    )
    channel_unset.add_argument(
        "component", metavar="<component>", help="Component name",
    )

    channel_list = channel_subparsers.add_parser(
        "list",
        help="List every channel, or one component's channel pointers",
    )
    channel_list.add_argument(
        "component",
        nargs="?",
        default=None,
        metavar="<component>",
        help="Limit to this component's channel pointers",
    )
    channel_list.add_argument(
        "--json",
        action="store_true",
        help="Print machine-readable JSON instead of text",
    )

    channel_info = channel_subparsers.add_parser(
        "info",
        help="Show a channel, or one component's pointer for it",
    )
    channel_info.add_argument(
        "channel", metavar="<channel>", help="Channel name",
    )
    channel_info.add_argument(
        "component",
        nargs="?",
        default=None,
        metavar="<component>",
        help="Limit to this component's pointer",
    )
    channel_info.add_argument(
        "--json",
        action="store_true",
        help="Print machine-readable JSON instead of text",
    )

    channel_delete = channel_subparsers.add_parser(
        "delete", help="Delete a channel and every component's pointer for it"
    )
    channel_delete.add_argument(
        "channel", metavar="<channel>", help="Channel name",
    )
    channel_delete.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Skip the interactive confirmation prompt",
    )

    dependency = subparsers.add_parser(
        "dependency",
        help=(
            "Change the declared dependencies of already-uploaded "
            "targets, releases or components"
        ),
    )
    _add_transport_flags(dependency)
    dependency_subparsers = dependency.add_subparsers(
        dest="dependency_action", required=True
    )

    def add_dependency_action(
        name: str,
        *,
        help: str,
        dependency_type: Callable[[str], ExactDependencyArg | DependencyArg],
        dependency_metavar: str,
        dependency_help: str,
    ) -> argparse.ArgumentParser:
        action = dependency_subparsers.add_parser(name, help=help)
        action.add_argument(
            "tokens",
            nargs="+",
            metavar="<entity> <spec> | <spec>",
            help=(
                f"<entity> <spec>, or just <spec> when its shape (id aside) "
                f"unambiguously implies the entity kind. A release spec "
                f"addresses every target of that release, a component spec "
                f"every target of every release. spec is a numeric id or "
                f"{_ENTITY_SPEC}"
            ),
        )
        action.add_argument(
            "--dependency",
            action="append",
            required=True,
            default=[],
            metavar=dependency_metavar,
            type=dependency_type,
            help=dependency_help,
        )
        action.add_argument(
            "-y",
            "--yes",
            action="store_true",
            help=(
                "Skip the interactive confirmation prompt shown when "
                "editing every target of a release or component"
            ),
        )
        action.add_argument(
            "--dry-run",
            action="store_true",
            help="Show what would change without writing anything",
        )
        action.add_argument(
            "--json",
            action="store_true",
            help="Print machine-readable JSON instead of text",
        )
        _add_transport_flags(action, inherit=True)
        return action

    dependency_set = add_dependency_action(
        "set",
        help=(
            "Replace (or add) dependency edges; the given clauses become "
            "the stored bounds exactly"
        ),
        dependency_type=parse_dependency,
        dependency_metavar=_DEPENDENCY_FORMS,
        dependency_help=(
            "Dependency edge (repeatable), same syntax as `upload "
            "--dependency`. An existing edge with the same component, "
            "scope and #constraints is replaced as a whole: omitted bounds "
            "become unbounded. Without a matching edge one is added."
        ),
    )
    dependency_set.add_argument(
        "--no-add",
        action="store_true",
        help=(
            "Only replace existing edges; targets without a matching edge "
            "are skipped instead of gaining a new one"
        ),
    )
    add_dependency_action(
        "unset",
        help="Remove dependency edges",
        dependency_type=parse_dependency_key,
        dependency_metavar="[<os>[/<arch>]@]<component>[#<constraint>...]",
        dependency_help=(
            "Identity of the edge to remove (repeatable): component, "
            "optional platform scope and #constraints; no version clauses."
        ),
    )

    ns = parser.parse_args(argv)
    if ns.command in {"delete", "list", "info"}:
        tokens: list[str] = ns.tokens
        valid_entities: tuple[str, ...] = ns._valid_entities

        if ns.command == "list" and ns.all:
            if len(tokens) != 1:
                parser.error(
                    "--all takes exactly one entity, "
                    "e.g. `list --all component`"
                )
            entity = tokens[0]
            if entity not in valid_entities:
                parser.error(
                    f"invalid entity choice: {entity!r} "
                    f"(choose from {', '.join(valid_entities)})"
                )
            if entity != "component":
                parser.error("--all is only supported for entity 'component'")
            ns.entity = entity
            ns.spec = None
            ns.spec_text = None
        else:
            _resolve_entity_tokens(parser, ns, ns.command, valid_entities)
            if (
                ns.command == "delete"
                and ns.force
                and ns.entity != "component"
            ):
                parser.error("--force is only valid when deleting a component")
            if (
                ns.command == "info"
                and getattr(ns, "resolve", None) is not None
                and ns.entity != "target"
            ):
                parser.error("--resolve is only valid for target info")
    elif ns.command == "dependency":
        _resolve_entity_tokens(
            parser,
            ns,
            f"dependency {ns.dependency_action}",
            _HIERARCHY_ENTITIES,
        )
    if ns.local:
        if ns.remote_path is None:
            parser.error("--remote-path is required when using --local")
    elif ns.remote_path is not None:
        parser.error("--remote-path can only be used with --local")
    return ns
