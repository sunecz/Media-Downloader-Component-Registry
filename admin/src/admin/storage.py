"""
Artifact staging: single-pass compress + hash, then atomic file placement.

The `Algorithms` dataclass controls which hash function and compression
codec are used. The default `GZIP_SHA256` uses SHA-256 and gzip but
can be swapped - e.g. to SHA-384 + zstd - without touching the pipeline.

Two-phase commit strategy:
Phase 1 - `prepare_artifacts`:
    Each file from the extracted tar is compressed into a `staging`
    temporary file that lives in the same directory as its final path (so
    the subsequent rename is guaranteed to be atomic). The hash and
    original uncompressed size are computed in the same single read pass. Old
    files at the final paths are not touched.

Phase 2a - `commit_artifacts`:
    Called only after the database transaction has committed. Each staging
    file is renamed over its final path (atomic replace). Orphaned compressed
    files left over from a previous upload of the same target (including
    abandoned staging temps and empty directories) are deleted.

Phase 2b - `rollback_artifacts`:
    Called if the database transaction fails. Staging files are deleted and
    empty directories created for this attempt are pruned. Old files at the
    final paths remain untouched, keeping the previous upload fully intact.
"""

import gzip
import hashlib
import io
import os
import sys
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

import msgspec

from admin.config import ConstraintConfig, UploadCommand
from admin.errors import StorageError, ValidationError
from admin.validate import (
    validate_artifact_path,
    validate_base_install_path,
    validate_filename,
)

_CHUNK_SIZE = 1 * 1024 * 1024  # 1 MiB

# Version prefix for canonical constraint JSON hashed into constrained variant segments.
_CONSTRAINT_VARIANT_VERSION = "constraints-v1"
_CONSTRAINT_JSON = msgspec.json.Encoder(order="deterministic")


# ---------------------------------------------------------------------------
# Algorithm configuration
# ---------------------------------------------------------------------------

@dataclass(slots=True, frozen=True)
class Algorithms:
    """
    Selects the hash and compression algorithms used by the pipeline.

    `hash_name` is passed to `hashlib.new` and stored in the artifact's
    `hash_alg` database column.

    `compression_name` is stored in the artifact's `encoding` column and
    dispatches the compressor in `_open_compressor`.

    `compressed_suffix` is appended to artifact filenames on disk and in URLs
    (e.g. `".gz"` for gzip, `".zst"` for zstandard).
    """
    hash_name: str
    compression_name: str
    compressed_suffix: str


GZIP_SHA256 = Algorithms(
    hash_name="sha256",
    compression_name="gzip",
    compressed_suffix=".gz",
)
"""Default algorithm set: `SHA-256` hash, `gzip` compression."""


@dataclass(slots=True)
class StagedArtifact:
    """Represents a single compressed artifact ready to be committed to storage."""
    storage_path: str
    """Relative path in storage, e.g. `ffmpeg/7.1.1/windows-amd64/base/bin/ffmpeg.exe.gz`."""

    install_path: str
    """Relative install path to be used by clients, e.g. `resources/bin/ffmpeg.exe`."""

    staging_path: Path
    """Absolute path of the temporary compressed file, e.g. `.../bin/ffmpeg.exe.gz.staging.abc`."""

    final_path: Path
    """Absolute path after commit, e.g. `.../linux-amd64/base/bin/ffmpeg.exe.gz`."""

    url: str
    """Relative URL stored in the database, e.g. `ffmpeg/7.1.1/windows-amd64/base/bin/ffmpeg.exe.gz`."""

    hash_alg: str
    """Hash algorithm name, e.g. `"sha256"`. Stored in `artifact.hash_alg`."""

    hash_hex: str
    """Hex digest of the original uncompressed data."""

    encoding: str
    """Compression codec name, e.g. `"gzip"`. Stored in `artifact.encoding`."""

    size_bytes: int
    """Size of the original uncompressed file in bytes."""

    encoded_size_bytes: int
    """Size of the encoded artifact file in bytes."""

    is_executable: bool
    """Whether the original file had any execute bit set."""


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _open_compressor(
    algo: Algorithms,
    out: io.BufferedWriter,
    source_name: str,
) -> gzip.GzipFile:
    """
    Return a compressor context manager that writes to `out`.

    Currently supports `"gzip"` only.

    Raises `StorageError` for unknown codecs.
    """
    if algo.compression_name == "gzip":
        return gzip.GzipFile(
            fileobj=out,
            mode="wb",
            filename=source_name,  # Filename recorded in the gzip header
            mtime=0,
            compresslevel=9,
        )

    raise StorageError(
        f"Unsupported compression algorithm: {algo.compression_name!r}"
    )


def _compress_and_hash(
    source: Path,
    staging_path: Path,
    algo: Algorithms,
    gzip_filename: str | None = None,
) -> tuple[str, int]:
    """
    Compress `source` to `staging_path` in a single read pass.

    Hashes the original uncompressed bytes while writing the compressed output.
    The hash function and compressor are selected by `algo`.
    `gzip_filename` overrides the gzip header name; defaults to `source.name`.

    Returns `(hash_hex, original_size_bytes)`.

    Raises `StorageError` on any I/O failure.
    """
    hasher = hashlib.new(algo.hash_name)
    original_size = 0
    header_name = gzip_filename if gzip_filename is not None else source.name

    try:
        with open(source, "rb") as src:
            with open(staging_path, "wb") as out:
                with _open_compressor(algo, out, header_name) as compressor:
                    while True:
                        chunk = src.read(_CHUNK_SIZE)
                        if not chunk:
                            break
                        hasher.update(chunk)
                        original_size += len(chunk)
                        compressor.write(chunk)
    except OSError as exc:
        raise StorageError(
            f"I/O error while processing {source}: {exc}"
        ) from exc

    return hasher.hexdigest(), original_size


def _constraint_dict(c: ConstraintConfig) -> dict[str, object]:
    return msgspec.to_builtins(c, str_keys=True, order="deterministic")


def constraints_variant_segment(constraints: Sequence[ConstraintConfig]) -> str:
    """
    Return the path segment that distinguishes constraint sets on disk.

    Unconstrained uploads use `base`. When constraints are present, returns
    `c-` followed by the first 16 hex chars of `SHA-256` over a canonical JSON
    payload with stable ordering and versioned schema.
    """
    if not constraints:
        return "base"

    items = sorted(
        (_constraint_dict(c) for c in constraints),
        key=lambda d: _CONSTRAINT_JSON.encode(d),
    )

    payload = _CONSTRAINT_JSON.encode(
        {"v": _CONSTRAINT_VARIANT_VERSION, "constraints": items},
    )
    digest = hashlib.sha256(payload).hexdigest()
    return f"c-{digest[:16]}"


def platform_path_segment(value: str | None) -> str:
    """Storage/URL token for one OS or arch side; SQL NULL becomes `any`."""
    return "any" if value is None else value


def target_storage_relative_suffix(
    component: str,
    canonical_version: str,
    os: str | None,
    arch: str | None,
    constraints: Sequence[ConstraintConfig],
) -> list[str]:
    """
    Posix path under the storage root to this upload's variant directory.

    Return `<component>/<version>/<os-arch>/<variant>` where `version` is the
    canonical parsed form, each unrestricted OS/arch side (SQL NULL / CLI
    `any`) becomes the path token `any`, and `variant` is from
    `constraints_variant_segment`.
    """
    os_seg = platform_path_segment(os)
    arch_seg = platform_path_segment(arch)
    return [
        component,
        canonical_version,
        f"{os_seg}-{arch_seg}",
        constraints_variant_segment(constraints),
    ]


def target_storage_dir(storage_base: Path, relative_suffix: list[str]) -> Path:
    """Absolute directory under `storage_base` for this upload's target variant."""
    return storage_base.joinpath(*relative_suffix)


def prune_empty_directories(
    target_dir: Path,
    *,
    storage_base: Path,
) -> None:
    """
    Remove empty directories inside `target_dir`, then its empty ancestors.

    The bottom-up walk removes empty artifact subdirectories. The ancestor
    walk then removes an empty variant/platform/version/component chain,
    stopping before `storage_base`.
    """
    if target_dir == storage_base or not target_dir.is_relative_to(storage_base):
        raise ValueError(
            f"{target_dir} is not below storage root {storage_base}"
        )

    for root, _dirs, _files in os.walk(target_dir, topdown=False):
        try:
            Path(root).rmdir()
        except FileNotFoundError:
            pass
        except OSError:
            return  # Can't prune the whole tree

    if target_dir.exists():
        return  # Can't prune ancestors

    current = target_dir.parent
    while current != storage_base:
        try:
            current.rmdir()
        except FileNotFoundError:
            pass
        except OSError:
            break
        current = current.parent


def _unlink_staging_paths(paths: Iterable[Path]) -> None:
    """Best-effort deletion of staging files."""
    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            print(
                f"warning: could not remove staging file {path}",
                file=sys.stderr,
            )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def prepare_artifacts(
    tmp_dir: Path,
    cmd: UploadCommand,
    storage_base: Path,
    algo: Algorithms = GZIP_SHA256,
) -> list[StagedArtifact]:
    """
    Compress and hash all files in `tmp_dir`, staging them for atomic commit.

    Each file is written to a unique temporary name (`<final>.staging.<uuid>`)
    inside the target variant directory (`.../<os>-<arch>/base/...` or
    `.../<os>-<arch>/c-<hash>/...` when constraints apply; NULL OS/arch
    sides use `any`). Old files at the final paths are not modified.

    Validations that do not require filesystem writes run before any
    directories are created. On failure after partial staging, created
    staging files are removed and empty directories under `storage_base`
    are pruned.

    `algo` selects the hash function and compression codec.

    When `cmd.filename` is set, the upload must contain exactly one file.
    That name replaces the tar-relative path for both `install_path` and
    `storage_path`.

    Returns the list of `StagedArtifact` instances to be passed to
    `commit_artifacts` or `rollback_artifacts`.

    Raises `ValidationError` if any artifact path is unsafe or if a
    filename override is used with more than one file.
    Raises `StorageError` on filesystem errors.
    """
    rel_suffix = target_storage_relative_suffix(
        cmd.component,
        cmd.canonical_version,
        cmd.target.os,
        cmd.target.arch,
        cmd.target.constraints,
    )
    target_dir = target_storage_dir(storage_base, rel_suffix)
    suffix = algo.compressed_suffix

    base_install_path = validate_base_install_path(cmd.base_install_path)
    filename = validate_filename(cmd.filename)
    sources = [path for path in sorted(tmp_dir.rglob("*")) if path.is_file()]
    if filename and len(sources) != 1:
        raise ValidationError(
            "filename override requires exactly one file in the upload, "
            f"got {len(sources)}"
        )

    planned: list[tuple[Path, str, str]] = []
    for source in sources:
        # Compute the path relative to tmp_dir (this is the artifact path).
        relative = source.relative_to(tmp_dir).as_posix()

        # Validate even though tarfile already sanitized.
        validate_artifact_path(relative)
        artifact_relative = filename if filename else relative
        install_path = (
            f"{base_install_path}/{artifact_relative}"
            if base_install_path
            else artifact_relative
        )
        validate_artifact_path(install_path)
        planned.append((source, artifact_relative, install_path))

    staged: list[StagedArtifact] = []
    created_staging: list[Path] = []

    try:
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise StorageError(
                f"Cannot create storage directory {target_dir}: {exc}"
            ) from exc

        for source, artifact_relative, install_path in planned:
            final_path = target_dir / (artifact_relative + suffix)
            staging_path = final_path.with_suffix(
                final_path.suffix + f".staging.{uuid.uuid4().hex}"
            )

            # Ensure the sub-directory for this artifact exists.
            try:
                staging_path.parent.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise StorageError(
                    f"Cannot create directory {staging_path.parent}: {exc}"
                ) from exc

            # Track before writing so a mid-compress failure still cleans up.
            created_staging.append(staging_path)

            print(f"processing {artifact_relative}", file=sys.stderr)
            gzip_name = Path(artifact_relative).name if filename else None
            hash_hex, size_bytes = _compress_and_hash(
                source, staging_path, algo, gzip_name,
            )
            try:
                encoded_size_bytes = staging_path.stat().st_size
                is_executable = bool(source.stat().st_mode & 0o111)
            except OSError as exc:
                raise StorageError(
                    f"I/O error while reading artifact metadata for {source}: {exc}"
                ) from exc

            # Relative encoded artifact path in storage and URL namespace.
            encoded_relative_path = "/".join([
                *rel_suffix,
                artifact_relative + suffix
            ])

            staged.append(StagedArtifact(
                storage_path=encoded_relative_path,
                install_path=install_path,
                staging_path=staging_path,
                final_path=final_path,
                url=encoded_relative_path,
                hash_alg=algo.hash_name,
                hash_hex=hash_hex,
                size_bytes=size_bytes,
                encoded_size_bytes=encoded_size_bytes,
                encoding=algo.compression_name,
                is_executable=is_executable,
            ))
    except Exception:
        _unlink_staging_paths(created_staging)
        prune_empty_directories(target_dir, storage_base=storage_base)
        raise

    return staged


def commit_artifacts(
    staged: list[StagedArtifact],
    target_dir: Path,
    storage_base: Path,
) -> None:
    """
    Atomically move staging files to their final paths.

    Must be called only after the database transaction has committed
    successfully. After renaming all new files, orphaned artifact files in
    `target_dir` that are not part of the new artifact set are removed,
    including abandoned `.staging.*` temps. Empty directories left behind
    by removed members are pruned up to (but not beyond) `storage_base`.
    This handles mixed-suffix scenarios (e.g. a previous upload used gzip but
    the new one uses zstd).

    Raises `StorageError` on rename or orphan-removal failure.
    """
    new_final_paths: set[Path] = {a.final_path for a in staged}

    for artifact in staged:
        try:
            os.rename(artifact.staging_path, artifact.final_path)
        except OSError as exc:
            raise StorageError(
                f"Failed to commit {artifact.staging_path} → "
                f"{artifact.final_path}: {exc}"
            ) from exc

    # Remove orphan artifact files from previous uploads. The target
    # directory only contains files placed by the admin backend, so any
    # file not in the new set is an orphan (including abandoned staging).
    for existing in target_dir.rglob("*"):
        if not existing.is_file():
            continue
        if existing in new_final_paths:
            continue
        try:
            existing.unlink(missing_ok=True)
        except OSError as exc:
            raise StorageError(
                f"Failed to remove orphan artifact {existing}: {exc}"
            ) from exc

    prune_empty_directories(target_dir, storage_base=storage_base)


def rollback_artifacts(
    staged: list[StagedArtifact],
    target_dir: Path,
    storage_base: Path,
) -> None:
    """
    Delete all staging files and prune empty directories created for this attempt.

    Leaves old final-path files untouched. Safe to call even if some staging
    files were never created (e.g. if `prepare_artifacts` raised partway
    through before its own cleanup completed).
    """
    staging_paths = [artifact.staging_path for artifact in staged]
    _unlink_staging_paths(staging_paths)
    prune_empty_directories(target_dir, storage_base=storage_base)
