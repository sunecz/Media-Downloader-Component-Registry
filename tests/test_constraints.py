"""Tests for CLI constraint parsing, protocol JSON, and admin config validation."""

import argparse
import contextlib
import io

import pytest

from admin.config import (
    StrConstraintConfig,
    TargetConfig,
    UploadCommand,
    parse_command,
)
from admin.errors import ValidationError
from admin.storage import constraints_variant_segment
from admin.validate import validate_target
from cli.args import (
    RangeConstraintArg,
    StrConstraintArg,
    _split_unquoted,  # pyright: ignore[reportPrivateUsage]
    parse_args,
    parse_constraint,
)
from cli.protocol import build_upload_config


def _parse_upload(raw: bytes) -> UploadCommand:
    parsed = parse_command(raw)
    assert isinstance(parsed, UploadCommand)
    return parsed


def test_parse_constraint_lower_bound() -> None:
    r = parse_constraint("windows_major:>=10")
    assert isinstance(r, RangeConstraintArg)
    assert r.name == "windows_major"
    assert r.min == 10
    assert r.max is None


def test_parse_constraint_upper_and_exact_numeric_bounds() -> None:
    assert parse_constraint("windows_major:<=9") == RangeConstraintArg(
        "windows_major", None, 9
    )
    assert parse_constraint("windows_major:=10") == RangeConstraintArg(
        "windows_major", 10, 10
    )


def test_parse_constraint_exact_string() -> None:
    s = parse_constraint("distro:=ubuntu")
    assert isinstance(s, StrConstraintArg)
    assert s.name == "distro"
    assert s.value == "ubuntu"


def test_split_unquoted_ignores_quoted_separator() -> None:
    assert _split_unquoted('one:"two:three":four', ":") == [
        "one",
        '"two:three"',
        "four",
    ]
    assert _split_unquoted(r'one:"two\"three\\four":five', ":") == [
        "one",
        r'"two\"three\\four"',
        "five",
    ]


def test_split_unquoted_rejects_unterminated_quote() -> None:
    with pytest.raises(argparse.ArgumentTypeError, match="unterminated"):
        _split_unquoted('name:"unfinished', ":")


def test_parse_constraint_unquotes_string_delimiters_and_escapes() -> None:
    assert parse_constraint('channel:="desktop:preview#1"') == StrConstraintArg(
        "channel", "desktop:preview#1"
    )
    assert parse_constraint(r'channel:="desktop\"preview\\1"') == StrConstraintArg(
        "channel", 'desktop"preview\\1'
    )


def test_parse_constraint_rejects_bad_forms() -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        parse_constraint("onlyone")
    with pytest.raises(argparse.ArgumentTypeError):
        parse_constraint("a:b:c:d")
    with pytest.raises(argparse.ArgumentTypeError, match="requires an integer"):
        parse_constraint("device_class:>=desktop")


@pytest.mark.parametrize("operator", [">", "<"])
def test_parse_constraint_rejects_exclusive_bounds(operator: str) -> None:
    with pytest.raises(argparse.ArgumentTypeError, match="exclusive version bounds"):
        parse_constraint(f"windows_major:{operator}10")


def test_build_config_emits_range_and_string() -> None:
    args = argparse.Namespace(
        component="ffmpeg",
        version="1.0.0",
        target_os="linux",
        target_arch="amd64",
        base_install_path="",
        filename="",
        constraint=[
            RangeConstraintArg("windows_major", 10, None),
            StrConstraintArg("distro", "alpine"),
        ],
        dependency=[],
    )
    cfg = build_upload_config(args)
    assert cfg["target"]["constraints"] == [
        {"type": "range", "name": "windows_major", "min": 10, "max": None},
        {"type": "str", "name": "distro", "value": "alpine"},
    ]


def test_parse_config_accepts_string_constraint() -> None:
    raw = (
        b'{"command":"upload","component":"x","version":"1.0.0",'
        b'"target":{"os":"linux","arch":"amd64",'
        b'"constraints":[{"type":"str","name":"distro","value":"ubuntu"}]}}'
    )
    cfg = _parse_upload(raw)
    assert len(cfg.target.constraints) == 1
    assert isinstance(cfg.target.constraints[0], StrConstraintConfig)
    assert cfg.target.constraints[0].value == "ubuntu"


def test_parse_config_rejects_value_with_min_max() -> None:
    raw = (
        b'{"command":"upload","component":"x","version":"1.0.0",'
        b'"target":{"os":"linux","arch":"amd64",'
        b'"constraints":[{"type":"str","name":"distro","value":"x","min":1,"max":2}]}}'
    )
    with pytest.raises(ValidationError, match="Invalid config payload"):
        parse_command(raw)


def test_parse_config_rejects_duplicate_kind() -> None:
    raw = (
        b'{"command":"upload","component":"x","version":"1.0.0",'
        b'"target":{"os":"linux","arch":"amd64","constraints":['
        b'{"type":"str","name":"distro","value":"a"},'
        b'{"type":"str","name":"distro","value":"b"}'
        b"]}}"
    )
    with pytest.raises(ValidationError, match="Duplicate"):
        parse_command(raw)


def test_constraints_variant_differs_for_string_values() -> None:
    a = UploadCommand(
        component="ffmpeg",
        version="1.0.0",
        canonical_version="1.0.0",
        target=TargetConfig(
            os="linux",
            arch="amd64",
            constraints=[StrConstraintConfig(name="distro", value="ubuntu")],
        ),
    )
    b = UploadCommand(
        component="ffmpeg",
        version="1.0.0",
        canonical_version="1.0.0",
        target=TargetConfig(
            os="linux",
            arch="amd64",
            constraints=[StrConstraintConfig(name="distro", value="alpine")],
        ),
    )
    assert constraints_variant_segment(
        a.target.constraints) != constraints_variant_segment(
        b.target.constraints)


def test_parse_args_omits_os_arch() -> None:
    ns = parse_args([
        "upload", "--component", "x", "--version", "1.0.0", "file.bin",
    ])
    assert ns.target_os is None
    assert ns.target_arch is None


def test_parse_args_any_os_arch() -> None:
    ns = parse_args([
        "upload",
        "--component", "x",
        "--version", "1.0.0",
        "--os", "any",
        "--arch", "ANY",
        "file.bin",
    ])
    assert ns.target_os is None
    assert ns.target_arch is None


def test_parse_args_os_without_arch() -> None:
    ns = parse_args([
        "upload",
        "--component", "x",
        "--version", "1.0.0",
        "--os", "linux",
        "file.bin",
    ])
    assert ns.target_os == "linux"
    assert ns.target_arch is None


def test_parse_args_filename() -> None:
    ns = parse_args([
        "upload",
        "--component", "x",
        "--version", "1.0.0",
        "--filename", "concrete-name.jar",
        "plugin.jar",
    ])
    assert ns.filename == "concrete-name.jar"


def test_build_config_emits_unrestricted_os_arch() -> None:
    args = argparse.Namespace(
        component="plugin",
        version="1.0.0",
        target_os=None,
        target_arch=None,
        base_install_path="",
        filename="",
        constraint=[],
        dependency=[],
    )
    cfg = build_upload_config(args)
    assert cfg["target"]["os"] is None
    assert cfg["target"]["arch"] is None


def test_parse_config_accepts_unrestricted_os_arch() -> None:
    # Wire format uses JSON null; that is what CLI `--os any` / `--arch any`
    # serialize to, and what the DB stores as SQL NULL.
    raw = (
        b'{"command":"upload","component":"x","version":"1.0.0",'
        b'"target":{"os":null,"arch":null}}'
    )
    cfg = _parse_upload(raw)
    assert cfg.target.os is None
    assert cfg.target.arch is None


def test_parse_config_omitted_os_arch() -> None:
    raw = b'{"command":"upload","component":"x","version":"1.0.0","target":{}}'
    cfg = _parse_upload(raw)
    assert cfg.target.os is None
    assert cfg.target.arch is None


def test_validate_target_allows_none() -> None:
    validate_target(None, None)
    validate_target("linux", None)
    validate_target(None, "amd64")


def test_validate_target_rejects_empty_and_any() -> None:
    with pytest.raises(ValidationError, match="must not be empty"):
        validate_target("", "amd64")
    with pytest.raises(ValidationError, match="must not be empty"):
        validate_target("linux", "")
    with pytest.raises(ValidationError, match="reserved"):
        validate_target("any", "amd64")
    with pytest.raises(ValidationError, match="reserved"):
        validate_target("linux", "any")


def test_validate_target_rejects_unknown() -> None:
    with pytest.raises(ValidationError, match="Unknown target OS"):
        validate_target("freebsd", "amd64")
    with pytest.raises(ValidationError, match="Unknown target arch"):
        validate_target("linux", "riscv64")


def test_upload_help_mentions_constraint_forms() -> None:
    buf_out = io.StringIO()
    buf_err = io.StringIO()
    with (
        contextlib.redirect_stdout(buf_out),
        contextlib.redirect_stderr(buf_err),
        pytest.raises(SystemExit),
    ):
        parse_args(["upload", "--help"])
    out = buf_out.getvalue() + buf_err.getvalue()
    assert "name:>=integer" in out
    assert "name:=value" in out
    assert "--constraint" in out
