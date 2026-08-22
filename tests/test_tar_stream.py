import io
import tarfile
from pathlib import Path

import pytest

from cli.tar_stream import write_tar_stream


def _tar_names(stream: io.BytesIO) -> list[str]:
    stream.seek(0)
    with tarfile.open(fileobj=stream, mode="r:") as tar:
        return sorted(member.name for member in tar.getmembers())


def test_write_tar_stream_accepts_absolute_directory_input(tmp_path: Path) -> None:
    build = tmp_path / "build"
    nested = build / "nested"
    nested.mkdir(parents=True)
    payload = nested / "artifact.bin"
    payload.write_bytes(b"ok")

    stream = io.BytesIO()
    write_tar_stream(stream, [build.resolve()])

    names = _tar_names(stream)
    assert "nested/artifact.bin" in names


def test_write_tar_stream_accepts_parent_relative_file_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = tmp_path / "source"
    source.mkdir()
    payload = source / "file.txt"
    payload.write_text("hello", encoding="utf-8")

    monkeypatch.chdir(workspace)
    stream = io.BytesIO()
    write_tar_stream(stream, [Path("../source/file.txt")])

    names = _tar_names(stream)
    assert "file.txt" in names
