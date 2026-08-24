from core.version import format_version, parse_version
import argparse
from pathlib import Path

import pytest

from admin.config import (
    RangeConstraintConfig,
    StrConstraintConfig,
    TargetConfig,
    UploadCommand,
    parse_command,
)
from admin.errors import StorageError, ValidationError
from admin.storage import (
    Algorithms,
    StagedArtifact,
    commit_artifacts,
    constraints_variant_segment,
    prepare_artifacts,
    rollback_artifacts,
    target_storage_dir,
    target_storage_relative_suffix,
)
from admin.validate import validate_base_install_path, validate_filename
from cli.protocol import build_upload_config


def _parse_upload(raw: bytes) -> UploadCommand:
    parsed = parse_command(raw)
    assert isinstance(parsed, UploadCommand)
    return parsed


def _suffix(cmd: UploadCommand) -> list[str]:
    return target_storage_relative_suffix(
        cmd.component,
        cmd.canonical_version,
        cmd.target.os,
        cmd.target.arch,
        cmd.target.constraints,
    )


def _variant(cmd: UploadCommand) -> str:
    return constraints_variant_segment(cmd.target.constraints)


_BASE = "ffmpeg/1.0.0/linux-amd64/base"


def _variant_dir(storage_base: Path, cmd: UploadCommand | None = None) -> Path:
    cfg = cmd if cmd is not None else _upload_config()
    return target_storage_dir(storage_base, _suffix(cfg))


def _rollback(
    staged: list[StagedArtifact],
    storage_base: Path,
    cmd: UploadCommand | None = None,
) -> None:
    rollback_artifacts(
        staged,
        _variant_dir(storage_base, cmd),
        storage_base
    )


def _gzip_header_filename(path: Path) -> str | None:
    data = path.read_bytes()
    if len(data) < 10 or data[0:2] != b"\x1f\x8b":
        return None
    flags = data[3]
    idx = 10
    if flags & 0x04:  # FEXTRA
        xlen = int.from_bytes(data[idx:idx + 2], "little")
        idx += 2 + xlen
    if flags & 0x08:  # FNAME
        end = data.find(b"\x00", idx)
        if end == -1:
            return None
        return data[idx:end].decode("latin-1")
    return None


def _upload_config(
    *,
    base_install_path: str = "",
    filename: str = "",
    version: str = "1.0.0",
) -> UploadCommand:
    return UploadCommand(
        component="ffmpeg",
        version=version,
        canonical_version=format_version(parse_version(version)),
        target=TargetConfig(os="linux", arch="amd64"),
        base_install_path=base_install_path,
        filename=filename,
    )


def test_cli_build_config_includes_base_install_path() -> None:
    args = argparse.Namespace(
        component="ffmpeg",
        version="1.0.0",
        target_os="linux",
        target_arch="amd64",
        base_install_path="resources",
        filename="",
        constraint=[],
        dependency=[],
    )

    config = build_upload_config(args)
    assert config["base_install_path"] == "resources"
    assert config["filename"] == ""


def test_cli_build_config_includes_filename() -> None:
    args = argparse.Namespace(
        component="ffmpeg",
        version="1.0.0",
        target_os="linux",
        target_arch="amd64",
        base_install_path="resources/plugin",
        filename="concrete-name.jar",
        constraint=[],
        dependency=[],
    )

    config = build_upload_config(args)
    assert config["filename"] == "concrete-name.jar"
    assert config["base_install_path"] == "resources/plugin"


def test_parse_config_defaults_base_install_path() -> None:
    raw = (
        b'{"command":"upload","component":"ffmpeg","version":"1.0.0",'
        b'"target":{"os":"linux","arch":"amd64"}}'
    )
    parsed = _parse_upload(raw)
    assert parsed.base_install_path == ""
    assert parsed.filename == ""
    assert parsed.canonical_version == "1.0.0"


def test_parse_config_accepts_filename() -> None:
    raw = (
        b'{"command":"upload","component":"ffmpeg","version":"1.0.0",'
        b'"target":{"os":"linux","arch":"amd64"},'
        b'"filename":"concrete-name.jar"}'
    )
    parsed = _parse_upload(raw)
    assert parsed.filename == "concrete-name.jar"


def test_parse_config_rejects_unparseable_version() -> None:
    raw = (
        b'{"command":"upload","component":"ffmpeg","version":"not-a-version",'
        b'"target":{"os":"linux","arch":"amd64"}}'
    )
    with pytest.raises(ValidationError, match="could not be parsed"):
        parse_command(raw)


def test_validate_base_install_path_normalizes_backslashes() -> None:
    assert validate_base_install_path(r"resources\\bin\\") == "resources/bin"


def test_validate_base_install_path_rejects_parent_segments() -> None:
    with pytest.raises(ValidationError):
        validate_base_install_path("../resources")


def test_validate_filename_normalizes_backslashes() -> None:
    assert validate_filename(r"foo\\bar.jar") == "foo/bar.jar"


def test_validate_filename_rejects_parent_segments() -> None:
    with pytest.raises(ValidationError):
        validate_filename("../x")


def test_validate_filename_rejects_hidden_entries() -> None:
    with pytest.raises(ValidationError):
        validate_filename(".hidden")


def test_prepare_artifacts_sets_storage_install_and_relative_url(tmp_path: Path) -> None:
    src = tmp_path / "input"
    (src / "bin").mkdir(parents=True)
    payload = src / "bin" / "ffmpeg.exe"
    payload.write_bytes(b"hello")

    storage_base = tmp_path / "storage"
    staged = prepare_artifacts(
        src,
        _upload_config(base_install_path="resources"),
        storage_base,
    )

    try:
        assert len(staged) == 1
        artifact = staged[0]
        assert artifact.storage_path == f"{_BASE}/bin/ffmpeg.exe.gz"
        assert artifact.install_path == "resources/bin/ffmpeg.exe"
        assert artifact.url == f"{_BASE}/bin/ffmpeg.exe.gz"
        assert artifact.encoded_size_bytes > 0
        assert artifact.is_executable is False
        assert artifact.staging_path.exists()
    finally:
        _rollback(staged, storage_base)


def test_prepare_artifacts_uses_filename_override_for_install_and_storage(
    tmp_path: Path,
) -> None:
    src = tmp_path / "input"
    src.mkdir(parents=True)
    (src / "plugin.jar").write_bytes(b"jar")

    storage_base = tmp_path / "storage"
    staged = prepare_artifacts(
        src,
        _upload_config(
            base_install_path="resources/plugin",
            filename="concrete-name.jar",
        ),
        storage_base,
    )
    try:
        assert len(staged) == 1
        artifact = staged[0]
        assert artifact.install_path == "resources/plugin/concrete-name.jar"
        assert artifact.storage_path == f"{_BASE}/concrete-name.jar.gz"
        assert artifact.url == artifact.storage_path
        assert _gzip_header_filename(
            artifact.staging_path) == "concrete-name.jar"
    finally:
        _rollback(staged, storage_base)


def test_prepare_artifacts_filename_override_without_base_install_path(
    tmp_path: Path,
) -> None:
    src = tmp_path / "input"
    src.mkdir(parents=True)
    (src / "plugin.jar").write_bytes(b"jar")

    storage_base = tmp_path / "storage"
    staged = prepare_artifacts(
        src,
        _upload_config(filename="concrete-name.jar"),
        storage_base,
    )
    try:
        assert len(staged) == 1
        artifact = staged[0]
        assert artifact.install_path == "concrete-name.jar"
        assert artifact.storage_path == f"{_BASE}/concrete-name.jar.gz"
        assert artifact.url == artifact.storage_path
    finally:
        _rollback(staged, storage_base)


def test_prepare_artifacts_rejects_filename_override_with_multiple_files(
    tmp_path: Path,
) -> None:
    src = tmp_path / "input"
    src.mkdir(parents=True)
    (src / "a.bin").write_bytes(b"a")
    (src / "b.bin").write_bytes(b"b")

    with pytest.raises(ValidationError, match="exactly one file"):
        prepare_artifacts(
            src,
            _upload_config(filename="concrete-name.jar"),
            tmp_path / "storage",
        )


def test_prepare_artifacts_sets_executable_flag_from_source_mode(tmp_path: Path) -> None:
    src = tmp_path / "input"
    (src / "bin").mkdir(parents=True)
    executable = src / "bin" / "tool"
    executable.write_bytes(b"run")
    executable.chmod(0o755)
    regular = src / "bin" / "data.txt"
    regular.write_bytes(b"data")
    regular.chmod(0o644)

    storage_base = tmp_path / "storage"
    staged = prepare_artifacts(src, _upload_config(), storage_base)

    try:
        by_path = {artifact.storage_path: artifact for artifact in staged}
        assert by_path[f"{_BASE}/bin/tool.gz"].is_executable is True
        assert by_path[f"{_BASE}/bin/data.txt.gz"].is_executable is False
        assert by_path[f"{_BASE}/bin/tool.gz"].encoded_size_bytes > 0
        assert by_path[f"{_BASE}/bin/data.txt.gz"].encoded_size_bytes > 0
    finally:
        _rollback(staged, storage_base)


def test_prepare_artifacts_sets_gzip_member_filename_to_original_name(
    tmp_path: Path,
) -> None:
    src = tmp_path / "input"
    src.mkdir(parents=True)
    payload = src / "ffmpeg"
    payload.write_bytes(b"binary")

    storage_base = tmp_path / "storage"
    staged = prepare_artifacts(src, _upload_config(), storage_base)
    try:
        assert len(staged) == 1
        artifact = staged[0]
        assert _gzip_header_filename(artifact.staging_path) == "ffmpeg"
    finally:
        _rollback(staged, storage_base)


def test_constraints_variant_segment_base_when_empty() -> None:
    assert _variant(_upload_config()) == "base"


def test_constraints_variant_segment_order_invariant() -> None:
    a = UploadCommand(
        component="ffmpeg",
        version="1.0.0",
        canonical_version="1.0.0",
        target=TargetConfig(
            os="linux",
            arch="amd64",
            constraints=[
                RangeConstraintConfig(name="windows_major", min=10, max=None),
                RangeConstraintConfig(name="other", min=1, max=2),
            ],
        ),
    )
    b = UploadCommand(
        component="ffmpeg",
        version="1.0.0",
        canonical_version="1.0.0",
        target=TargetConfig(
            os="linux",
            arch="amd64",
            constraints=[
                RangeConstraintConfig(name="other", min=1, max=2),
                RangeConstraintConfig(name="windows_major", min=10, max=None),
            ],
        ),
    )
    assert _variant(a) == _variant(b)


def test_constraints_variant_segment_differs_when_constraints_differ() -> None:
    loose = UploadCommand(
        component="ffmpeg",
        version="1.0.0",
        canonical_version="1.0.0",
        target=TargetConfig(
            os="linux",
            arch="amd64",
            constraints=[RangeConstraintConfig(
                name="windows_major", min=10, max=None)],
        ),
    )
    tight = UploadCommand(
        component="ffmpeg",
        version="1.0.0",
        canonical_version="1.0.0",
        target=TargetConfig(
            os="linux",
            arch="amd64",
            constraints=[RangeConstraintConfig(
                name="windows_major", min=11, max=None)],
        ),
    )
    assert (
        _variant(loose)
        != _variant(tight)
    )


def test_prepare_artifacts_constrained_path_uses_c_hash_segment(tmp_path: Path) -> None:
    src = tmp_path / "input"
    src.mkdir(parents=True)
    (src / "x.txt").write_bytes(b"x")

    cmd = UploadCommand(
        component="ffmpeg",
        version="1.0.0",
        canonical_version="1.0.0",
        target=TargetConfig(
            os="linux",
            arch="amd64",
            constraints=[RangeConstraintConfig(
                name="windows_major", min=10, max=None)],
        ),
    )
    expected_variant = _variant(cmd)
    assert expected_variant.startswith("c-")

    storage_base = tmp_path / "storage"
    staged = prepare_artifacts(src, cmd, storage_base)
    try:
        assert len(staged) == 1
        prefix = f"ffmpeg/1.0.0/linux-amd64/{expected_variant}/"
        assert staged[0].storage_path.startswith(prefix)
        assert staged[0].url == staged[0].storage_path
    finally:
        _rollback(staged, storage_base, cmd)


def test_parse_config_normalizes_canonical_version() -> None:
    raw = (
        b'{"command":"upload","component":"ffmpeg","version":"1.08","target":{"os":"linux","arch":"amd64"}}'
    )
    parsed = _parse_upload(raw)
    assert parsed.version == "1.08"
    assert parsed.canonical_version == "1.8.0"


def test_prepare_artifacts_uses_canonical_version_in_storage_path(
    tmp_path: Path,
) -> None:
    src = tmp_path / "input"
    src.mkdir(parents=True)
    (src / "pssuspend.exe").write_bytes(b"tool")

    cmd = _upload_config(version="1.08")
    assert cmd.canonical_version == "1.8.0"

    storage_base = tmp_path / "storage"
    staged = prepare_artifacts(src, cmd, storage_base)
    try:
        assert len(staged) == 1
        artifact = staged[0]
        expected_prefix = "ffmpeg/1.8.0/linux-amd64/base/"
        assert artifact.storage_path == f"{expected_prefix}pssuspend.exe.gz"
        assert artifact.url == artifact.storage_path
        assert _suffix(cmd) == [
            "ffmpeg",
            "1.8.0",
            "linux-amd64",
            "base",
        ]
    finally:
        _rollback(staged, storage_base, cmd)


def _wildcard_upload_config(
    *,
    os: str | None = None,
    arch: str | None = None,
) -> UploadCommand:
    return UploadCommand(
        component="plugin",
        version="1.0.0",
        canonical_version="1.0.0",
        target=TargetConfig(os=os, arch=arch),
    )


def test_target_storage_relative_suffix_any_any() -> None:
    assert _suffix(_wildcard_upload_config()) == [
        "plugin",
        "1.0.0",
        "any-any",
        "base",
    ]


def test_target_storage_relative_suffix_linux_any() -> None:
    assert _suffix(_wildcard_upload_config(os="linux")) == [
        "plugin",
        "1.0.0",
        "linux-any",
        "base",
    ]


def test_target_storage_relative_suffix_any_amd64() -> None:
    assert _suffix(_wildcard_upload_config(arch="amd64")) == [
        "plugin",
        "1.0.0",
        "any-amd64",
        "base",
    ]


def test_prepare_artifacts_uses_any_any_storage_path(tmp_path: Path) -> None:
    src = tmp_path / "input"
    src.mkdir(parents=True)
    (src / "plugin.jar").write_bytes(b"jar")

    cmd = _wildcard_upload_config()
    storage_base = tmp_path / "storage"
    staged = prepare_artifacts(src, cmd, storage_base)
    try:
        assert len(staged) == 1
        artifact = staged[0]
        assert artifact.storage_path == "plugin/1.0.0/any-any/base/plugin.jar.gz"
        assert artifact.url == artifact.storage_path
    finally:
        _rollback(staged, storage_base, cmd)


def test_prepare_artifacts_uses_mixed_any_storage_path(tmp_path: Path) -> None:
    src = tmp_path / "input"
    src.mkdir(parents=True)
    (src / "tool").write_bytes(b"bin")

    linux_any = _wildcard_upload_config(os="linux")
    any_amd64 = _wildcard_upload_config(arch="amd64")
    storage_base = tmp_path / "storage"

    staged_os = prepare_artifacts(src, linux_any, storage_base)
    staged_arch = prepare_artifacts(src, any_amd64, storage_base)
    try:
        assert staged_os[0].storage_path == "plugin/1.0.0/linux-any/base/tool.gz"
        assert staged_arch[0].storage_path == "plugin/1.0.0/any-amd64/base/tool.gz"
    finally:
        _rollback(staged_os, storage_base, linux_any)
        _rollback(staged_arch, storage_base, any_amd64)


def test_commit_artifacts_orphan_cleanup_only_within_variant(tmp_path: Path) -> None:
    """Re-committing `base` must not delete files under another variant directory."""
    storage_base = tmp_path / "storage"
    platform = storage_base / "ffmpeg" / "1.0.0" / "linux-amd64"
    base_dir = platform / "base"
    other_cfg = UploadCommand(
        component="ffmpeg",
        version="1.0.0",
        canonical_version="1.0.0",
        target=TargetConfig(
            os="linux",
            arch="amd64",
            constraints=[StrConstraintConfig(name="distro", value="other")],
        ),
    )
    other_variant = _variant(other_cfg)
    other_dir = platform / other_variant
    base_dir.mkdir(parents=True)
    other_dir.mkdir(parents=True)

    orphan = base_dir / "stale.gz"
    orphan.write_bytes(b"gone")
    preserved = other_dir / "preserved.gz"
    preserved.write_bytes(b"keep")

    src = tmp_path / "input"
    (src / "bin").mkdir(parents=True)
    (src / "bin" / "new.txt").write_bytes(b"new")

    cmd = _upload_config()
    staged = prepare_artifacts(src, cmd, storage_base)
    try:
        rel_suffix = _suffix(cmd)
        commit_artifacts(
            staged,
            target_storage_dir(storage_base, rel_suffix),
            storage_base,
        )
        assert preserved.read_bytes() == b"keep"
        assert not orphan.exists()
        assert (base_dir / "bin" / "new.txt.gz").exists()
    finally:
        _rollback(staged, storage_base)


def test_commit_artifacts_removes_nested_orphan_and_empty_dirs(tmp_path: Path) -> None:
    """A shrink from A+B to A removes B and empties leftover nested dirs."""
    storage_base = tmp_path / "storage"
    cmd = _upload_config()
    target_dir = _variant_dir(storage_base, cmd)

    src_ab = tmp_path / "input_ab"
    (src_ab / "bin").mkdir(parents=True)
    (src_ab / "lib").mkdir(parents=True)
    (src_ab / "bin" / "a.txt").write_bytes(b"a")
    (src_ab / "lib" / "b.txt").write_bytes(b"b")

    staged_ab = prepare_artifacts(src_ab, cmd, storage_base)
    commit_artifacts(staged_ab, target_dir, storage_base)
    assert (target_dir / "bin" / "a.txt.gz").exists()
    assert (target_dir / "lib" / "b.txt.gz").exists()

    src_a = tmp_path / "input_a"
    (src_a / "bin").mkdir(parents=True)
    (src_a / "bin" / "a.txt").write_bytes(b"a2")

    staged_a = prepare_artifacts(src_a, cmd, storage_base)
    commit_artifacts(staged_a, target_dir, storage_base)

    assert (target_dir / "bin" / "a.txt.gz").exists()
    assert not (target_dir / "lib" / "b.txt.gz").exists()
    assert not (target_dir / "lib").exists()


def test_commit_artifacts_removes_abandoned_staging_files(tmp_path: Path) -> None:
    storage_base = tmp_path / "storage"
    cmd = _upload_config()
    target_dir = _variant_dir(storage_base, cmd)
    target_dir.mkdir(parents=True)
    stale_staging = target_dir / "old.gz.staging.deadbeef"
    stale_staging.write_bytes(b"leftover")

    src = tmp_path / "input"
    src.mkdir(parents=True)
    (src / "keep.txt").write_bytes(b"keep")

    staged = prepare_artifacts(src, cmd, storage_base)
    commit_artifacts(staged, target_dir, storage_base)

    assert (target_dir / "keep.txt.gz").exists()
    assert not stale_staging.exists()
    assert not any(target_dir.rglob("*.staging.*"))


def test_rollback_artifacts_preserves_finals_and_prunes_empty_dirs(
    tmp_path: Path,
) -> None:
    storage_base = tmp_path / "storage"
    cmd = _upload_config()
    target_dir = _variant_dir(storage_base, cmd)

    # Existing live upload.
    src_old = tmp_path / "old"
    src_old.mkdir(parents=True)
    (src_old / "live.txt").write_bytes(b"live")
    staged_old = prepare_artifacts(src_old, cmd, storage_base)
    commit_artifacts(staged_old, target_dir, storage_base)
    live = target_dir / "live.txt.gz"
    assert live.exists()

    # Failed replacement attempt: stage then rollback.
    src_new = tmp_path / "new"
    (src_new / "nested").mkdir(parents=True)
    (src_new / "nested" / "next.txt").write_bytes(b"next")
    staged_new = prepare_artifacts(src_new, cmd, storage_base)
    staging_path = staged_new[0].staging_path
    assert staging_path.exists()

    _rollback(staged_new, storage_base, cmd)

    assert live.exists()
    assert live.read_bytes()
    assert not staging_path.exists()
    assert not (target_dir / "nested").exists()


def test_rollback_artifacts_clears_brand_new_variant_tree(tmp_path: Path) -> None:
    storage_base = tmp_path / "storage"
    cmd = _upload_config(version="9.9.9")
    target_dir = _variant_dir(storage_base, cmd)

    src = tmp_path / "input"
    (src / "bin").mkdir(parents=True)
    (src / "bin" / "tool").write_bytes(b"tool")
    staged = prepare_artifacts(src, cmd, storage_base)
    assert target_dir.exists()

    _rollback(staged, storage_base, cmd)

    assert not target_dir.exists()
    assert not (storage_base / "ffmpeg" / "9.9.9").exists()
    assert storage_base.exists()


def test_prepare_artifacts_validation_failure_creates_no_dirs(tmp_path: Path) -> None:
    src = tmp_path / "input"
    src.mkdir(parents=True)
    (src / "a.bin").write_bytes(b"a")
    (src / "b.bin").write_bytes(b"b")
    storage_base = tmp_path / "storage"

    with pytest.raises(ValidationError, match="exactly one file"):
        prepare_artifacts(
            src,
            _upload_config(filename="concrete-name.jar"),
            storage_base,
        )

    assert not storage_base.exists() or not any(storage_base.rglob("*"))


def test_prepare_artifacts_partial_failure_cleans_staging(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import admin.storage as storage_mod

    src = tmp_path / "input"
    (src / "bin").mkdir(parents=True)
    (src / "bin" / "first.txt").write_bytes(b"first")
    (src / "bin" / "second.txt").write_bytes(b"second")
    storage_base = tmp_path / "storage"
    cmd = _upload_config()
    target_dir = _variant_dir(storage_base, cmd)

    calls = {"n": 0}
    real_compress = getattr(storage_mod, "_compress_and_hash")

    def flaky_compress(
        source: Path,
        staging_path: Path,
        algo: Algorithms,
        gzip_filename: str | None = None,
    ) -> tuple[str, int]:
        calls["n"] += 1
        if calls["n"] >= 2:
            raise StorageError("simulated compress failure")
        return real_compress(source, staging_path, algo, gzip_filename)

    monkeypatch.setattr(storage_mod, "_compress_and_hash", flaky_compress)

    with pytest.raises(StorageError, match="simulated compress failure"):
        prepare_artifacts(src, cmd, storage_base)

    assert not any(storage_base.rglob("*.staging.*"))
    # Brand-new tree should be fully pruned after the failed prepare.
    assert not target_dir.exists()
    assert not (storage_base / "ffmpeg" / "1.0.0").exists()
