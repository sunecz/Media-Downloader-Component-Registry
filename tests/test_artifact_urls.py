"""Tests for artifact download URL construction in the API resolver."""

from api.utils import artifact_url


def test_artifact_url_encodes_plus_in_version_segment() -> None:
    url = artifact_url(
        "https://cdn.example.test",
        "ffmpeg/1.2.3+9/linux-amd64/base/bin/ffmpeg.exe.gz",
    )
    assert url == (
        "https://cdn.example.test/ffmpeg/1.2.3+9/linux-amd64/base/bin/ffmpeg.exe.gz"
    )


def test_artifact_url_encodes_unsafe_filename_characters() -> None:
    url = artifact_url(
        "https://cdn.example.test",
        "ffmpeg/1.0.0/linux-amd64/base/bin/file #1?.gz",
    )
    assert url == (
        "https://cdn.example.test/ffmpeg/1.0.0/linux-amd64/base/bin/file%20%231%3F.gz"
    )


def test_artifact_url_preserves_path_separators() -> None:
    url = artifact_url(
        "https://cdn.example.test",
        "ffmpeg/1.0.0/linux-amd64/base/bin/ffmpeg.exe.gz",
    )
    assert url == (
        "https://cdn.example.test/ffmpeg/1.0.0/linux-amd64/base/bin/ffmpeg.exe.gz"
    )


def test_artifact_url_strips_trailing_slash_from_base() -> None:
    url = artifact_url(
        "https://cdn.example.test/",
        "ffmpeg/1.0.0/linux-amd64/base/bin/ffmpeg.exe.gz",
    )
    assert url == (
        "https://cdn.example.test/ffmpeg/1.0.0/linux-amd64/base/bin/ffmpeg.exe.gz"
    )
