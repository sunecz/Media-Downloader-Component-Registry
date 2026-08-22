"""
Normalize inputs (files, directories, archives) into a single tar stream.
"""

import tarfile
from pathlib import Path
from typing import BinaryIO

from cli.main import print_progress


class UnsafePathError(Exception):
    """Raised when a path is absolute or contains `..`."""


def _check_safe_arcname(path: Path) -> None:
    """Reject unsafe tar member paths."""
    if path.is_absolute():
        raise UnsafePathError(f"Rejected absolute path: {path}")
    if ".." in path.parts:
        raise UnsafePathError(f"Rejected path containing '..': {path}")


def _prefix_for_input() -> str:
    """Use paths relative to each input's own base directory."""
    return ""


def _add_path_to_tar(tar: tarfile.TarFile, path: Path, prefix: str) -> None:
    """Add a file or directory to the tar with a safe prefix."""
    path = path.resolve()
    if not path.exists():
        raise FileNotFoundError(path)
    if path.is_file():
        arcname = (Path(prefix) / path.name).as_posix()
        _check_safe_arcname(Path(arcname))
        print_progress(f"sending {arcname}")
        tar.add(path, arcname=arcname)
    else:
        for p in sorted(path.rglob("*")):
            rel = p.relative_to(path)
            arcname = (Path(prefix) / rel).as_posix()
            if p.is_dir():
                arcname = arcname.rstrip("/") + "/"
            _check_safe_arcname(Path(arcname.rstrip("/") or "."))
            if p.is_file():
                print_progress(f"sending {arcname}")
            tar.add(p, arcname=arcname)


def _add_archive_to_tar(tar: tarfile.TarFile, path: Path, prefix: str) -> None:
    """Stream an existing tar/archive into our tar with a prefix."""
    with tarfile.open(path, "r|*") as src:
        for member in src:
            name = member.name
            if name.startswith("/") or ".." in Path(name).parts:
                raise UnsafePathError(
                    f"Rejected unsafe member in archive: {name}"
                )
            arcname = (Path(prefix) / name).as_posix() if prefix else name
            if ".." in Path(arcname).parts:
                raise UnsafePathError(f"Rejected unsafe arcname: {arcname}")
            if member.isfile():
                print_progress(f"sending {arcname}")
                info = tarfile.TarInfo(name=arcname)
                info.size = member.size
                info.mode = member.mode
                info.mtime = member.mtime
                info.type = tarfile.REGTYPE
                f = src.extractfile(member)
                tar.addfile(info, f)
            elif member.isdir():
                info = tarfile.TarInfo(name=arcname.rstrip("/") + "/")
                info.type = tarfile.DIRTYPE
                info.mode = member.mode
                info.mtime = member.mtime
                tar.addfile(info)


def _is_archive(path: Path) -> bool:
    """Return True if the path looks like a tar archive."""
    try:
        return path.is_file() and tarfile.is_tarfile(path)
    except (OSError, tarfile.ReadError):
        return False


def write_tar_stream(stream: BinaryIO, inputs: list[Path]) -> None:
    """
    Write a single tar stream to `stream` from the given inputs
    (files, directories, archives). Preserves file permissions and directory
    structure. Validates tar member names for path safety.

    Raises `UnsafePathError` if a path is absolute or contains `..`.
    Raises `FileNotFoundError` if a path does not exist.
    Raises `OSError` if the tar stream cannot be created.
    Raises `tarfile.ReadError` if the tar archive cannot be read.
    """
    with tarfile.open(fileobj=stream, mode="w|") as tar:
        for input_path in inputs:
            path = input_path.resolve()
            if not path.exists():
                raise FileNotFoundError(path)
            is_archive = _is_archive(path)
            prefix = _prefix_for_input()
            if is_archive:
                _add_archive_to_tar(tar, path, prefix)
            else:
                _add_path_to_tar(tar, path, prefix)
