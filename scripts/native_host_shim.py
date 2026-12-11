from __future__ import annotations

import argparse
import json
import os
import socket
import struct
import sys
from collections.abc import Mapping
from typing import Any, BinaryIO

MAX_NATIVE_MSG_BYTES = 1024 * 1024
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _read_exact(stream: BinaryIO, count: int) -> bytes:
    chunks: list[bytes] = []
    remaining = count
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def encode_native_message(payload: Mapping[str, Any]) -> bytes:
    """Serialize a mapping into Chrome's 4-byte little-endian length-prefixed UTF-8 JSON frame."""
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    length = len(raw)
    if length <= 0 or length > MAX_NATIVE_MSG_BYTES:
        raise ValueError(f"Native message length out of bounds: {length}")
    return struct.pack("<I", length) + raw


def read_native_message(stream: BinaryIO) -> dict[str, Any] | None:
    """Read one 4-byte little-endian length-prefixed JSON dict from stream; None on clean EOF."""
    header = _read_exact(stream, 4)
    if not header:
        return None
    if len(header) < 4:
        raise ValueError("Truncated native messaging length header")

    (length,) = struct.unpack("<I", header)
    if length <= 0 or length > MAX_NATIVE_MSG_BYTES:
        raise ValueError(f"Invalid native message length: {length}")

    body = _read_exact(stream, length)
    if len(body) < length:
        raise ValueError("Truncated native messaging payload")

    data = json.loads(body.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Native messaging payload must be a JSON object")
    return data


def write_native_message(stream: BinaryIO, payload: Mapping[str, Any]) -> None:
    """Write a framed JSON response back to Chrome/Edge and flush immediately."""
    frame = encode_native_message(payload)
    stream.write(frame)
    stream.flush()


class LoopbackBridgeForwarder:
    """Stdlib TCP NDJSON forwarder targeting Desktop Friend's loopback browser_bridge."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 8766,
        connect_timeout: float = 1.5,
    ) -> None:
        clean_host = str(host).strip().lower()
        if clean_host not in _LOOPBACK_HOSTS:
            raise ValueError(f"LoopbackBridgeForwarder only permits loopback hosts, got {host!r}")
        self.host = clean_host
        self.port = int(port)
        self.connect_timeout = max(0.2, float(connect_timeout))
        self._sock: socket.socket | None = None

    def _connect(self) -> socket.socket:
        if self._sock is not None:
            return self._sock
        sock = socket.create_connection((self.host, self.port), timeout=self.connect_timeout)
        sock.settimeout(self.connect_timeout)
        self._sock = sock
        return sock

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def send_event(self, payload: Mapping[str, Any]) -> bool:
        """Forward payload as a single compact NDJSON line; reconnects once on broken pipe."""
        line = (json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
        for _attempt in range(2):
            try:
                sock = self._connect()
                sock.sendall(line)
                return True
            except OSError:
                self.close()
        return False


def run_shim(
    in_stream: BinaryIO,
    out_stream: BinaryIO,
    forwarder: LoopbackBridgeForwarder,
) -> int:
    """Pump framed stdin messages to loopback bridge until Chrome closes stdin."""
    try:
        while True:
            try:
                msg = read_native_message(in_stream)
            except ValueError:
                write_native_message(out_stream, {"ok": False, "reason": "invalid_message"})
                continue
            if msg is None:
                return 0
            ok = forwarder.send_event(msg)
            if ok:
                write_native_message(out_stream, {"ok": True})
            else:
                write_native_message(out_stream, {"ok": False, "reason": "bridge_offline"})
    finally:
        forwarder.close()


def _configure_windows_binary_stdio() -> None:
    if sys.platform != "win32":
        return
    import msvcrt

    for stream in (sys.stdin, sys.stdout):
        try:
            msvcrt.setmode(stream.fileno(), os.O_BINARY)
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Desktop Friend Chrome/Edge Native Messaging Host Shim")
    parser.add_argument("--host", default="127.0.0.1", help="Loopback bridge host (default 127.0.0.1)")
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("DESKTOP_FRIEND_BRIDGE_PORT", "8766")),
        help="Loopback bridge TCP port (default 8766)",
    )
    args = parser.parse_args(argv)

    _configure_windows_binary_stdio()
    forwarder = LoopbackBridgeForwarder(host=args.host, port=args.port)
    return run_shim(sys.stdin.buffer, sys.stdout.buffer, forwarder)


if __name__ == "__main__":
    raise SystemExit(main())
