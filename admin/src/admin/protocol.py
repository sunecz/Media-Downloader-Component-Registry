"""
Read the framed protocol stream from `stdin`.

Wire format (from the CLI):
    [8 bytes big-endian uint64 = JSON length][JSON config bytes][tar stream bytes]
"""

import struct
from typing import BinaryIO

from admin.errors import ProtocolError

_MAX_JSON_BYTES = 50 * 1024 * 1024  # 50 MiB
_HEADER_SIZE = 8  # bytes for the uint64 length prefix


def _read_exact(stream: BinaryIO, n: int) -> bytes:
    """Read exactly `n` bytes from `stream`, raising `ProtocolError` on short reads."""
    data = stream.read(n)
    if len(data) != n:
        raise ProtocolError(
            f"Unexpected end of stream: expected {n} bytes, got {len(data)}"
        )
    return data


def read_protocol(stream: BinaryIO) -> tuple[bytes, BinaryIO]:
    """
    Read the framed protocol header from `stream`.

    Returns `(config_bytes, stream)` where `config_bytes` is the raw JSON
    payload and `stream` is positioned at the start of the tar data.

    Raises `ProtocolError` if the stream is truncated or the declared JSON
    length exceeds the limit.
    """
    header = _read_exact(stream, _HEADER_SIZE)
    (json_length,) = struct.unpack(">Q", header)

    if json_length == 0:
        raise ProtocolError("Protocol error: JSON config length is zero")

    if json_length > _MAX_JSON_BYTES:
        raise ProtocolError(
            f"Protocol error: JSON config length {json_length} exceeds limit "
            f"of {_MAX_JSON_BYTES} bytes"
        )

    config_bytes = _read_exact(stream, json_length)
    # The stream is now positioned immediately after the JSON at the tar data.
    return config_bytes, stream
