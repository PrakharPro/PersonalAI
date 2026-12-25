from __future__ import annotations

import argparse
import json
import math
import os
import socket
import struct
import sys
import threading
import time
from collections.abc import Mapping
from typing import Any, BinaryIO

MAX_NATIVE_MSG_BYTES = 8 * 1024 * 1024  # 8 MB (supports full DOM Markdown + captureVisibleTab screenshots)
_CHROME_DOWNSTREAM_MAX_BYTES = 1024 * 1024  # Chrome native host -> extension limit is 1 MB
_RECV_CHUNK_BYTES = 65536
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _validate_readable_stream(stream: Any, *, name: str = "stream") -> BinaryIO:
    if stream is None or not callable(getattr(stream, "read", None)):
        raise ValueError(f"{name} must be a readable binary stream.")
    return stream


def _validate_writable_stream(stream: Any, *, name: str = "stream") -> BinaryIO:
    if stream is None or not callable(getattr(stream, "write", None)) or not callable(getattr(stream, "flush", None)):
        raise ValueError(f"{name} must be a writable binary stream.")
    return stream


def _validate_port(port: Any) -> int:
    if port is None or isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        raise ValueError(f"Invalid loopback port {port!r}; expected integer in 1..65535.")
    return port


def _validate_timeout(value: Any, *, name: str, allow_zero: bool = False) -> float:
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number.")
    val = float(value)
    if not math.isfinite(val) or (val < 0.0 if allow_zero else val <= 0.0):
        raise ValueError(f"{name} must be a finite {'non-negative' if allow_zero else 'positive'} number.")
    return val


def _read_exact(stream: BinaryIO, count: int) -> bytes:
    _validate_readable_stream(stream)
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        raise ValueError("count must be a non-negative integer.")
    if count == 0:
        return b""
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
    if not isinstance(payload, Mapping):
        raise ValueError("Native message payload must be a mapping.")
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
    length = len(raw)
    if length <= 0 or length > _CHROME_DOWNSTREAM_MAX_BYTES:
        raise ValueError(f"Native message length out of bounds: {length}")
    return struct.pack("<I", length) + raw


def read_native_message(stream: BinaryIO) -> dict[str, Any] | None:
    """Read one 4-byte little-endian length-prefixed JSON dict from stream; None on clean EOF."""
    _validate_readable_stream(stream)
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
    _validate_writable_stream(stream)
    frame = encode_native_message(payload)
    stream.write(frame)
    stream.flush()


class LoopbackBridgeForwarder:
    """Full-duplex 64 KB buffered TCP NDJSON forwarder targeting Kiri's loopback browser_bridge."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 8766,
        connect_timeout: float = 1.5,
    ) -> None:
        if not isinstance(host, str):
            raise ValueError(f"LoopbackBridgeForwarder only permits loopback hosts, got {host!r}")
        clean_host = host.strip().lower()
        if clean_host not in _LOOPBACK_HOSTS:
            raise ValueError(f"LoopbackBridgeForwarder only permits loopback hosts, got {host!r}")
        self.host = clean_host
        self.port = _validate_port(port)
        self.connect_timeout = max(0.2, _validate_timeout(connect_timeout, name="connect_timeout", allow_zero=False))
        self._sock: socket.socket | None = None
        self._send_lock = threading.Lock()
        self._conn_lock = threading.Lock()
        self._rx_buf = bytearray()

    def _connect(self) -> socket.socket:
        with self._conn_lock:
            if self._sock is not None:
                return self._sock
            sock = socket.create_connection((self.host, self.port), timeout=self.connect_timeout)
            sock.settimeout(None)
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            self._sock = sock
            self._rx_buf.clear()
            return sock

    def close(self) -> None:
        with self._conn_lock:
            sock = self._sock
            self._sock = None
            self._rx_buf.clear()
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    sock.close()
                except OSError:
                    pass

    def send_event(self, payload: Mapping[str, Any]) -> bool:
        """Forward payload as a single compact NDJSON line; reconnects once on broken pipe."""
        if not isinstance(payload, Mapping):
            raise ValueError("Event payload must be a mapping.")
        line = (json.dumps(payload, separators=(",", ":"), ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
        for _attempt in range(2):
            try:
                sock = self._connect()
                with self._send_lock:
                    sock.sendall(line)
                return True
            except OSError:
                self.close()
        return False

    def read_line(self, *, timeout_s: float | None = None) -> dict[str, Any] | None:
        """Read one complete NDJSON line using a persistent 64 KB buffer (never drops partial frames)."""
        if timeout_s is not None:
            timeout_s = _validate_timeout(timeout_s, name="timeout_s", allow_zero=True)
        while True:
            nl_idx = self._rx_buf.find(b"\n")
            if nl_idx != -1:
                raw_line = bytes(self._rx_buf[:nl_idx])
                del self._rx_buf[: nl_idx + 1]
                if not raw_line.strip():
                    continue
                try:
                    decoded = json.loads(raw_line.decode("utf-8"))
                    return decoded if isinstance(decoded, dict) else None
                except (UnicodeDecodeError, json.JSONDecodeError):
                    return None

            try:
                sock = self._connect()
            except OSError:
                return None

            try:
                if timeout_s is not None:
                    sock.settimeout(timeout_s)
                chunk = sock.recv(_RECV_CHUNK_BYTES)
                if timeout_s is not None:
                    sock.settimeout(None)
                if not chunk:
                    self.close()
                    return None
                self._rx_buf.extend(chunk)
                if len(self._rx_buf) > MAX_NATIVE_MSG_BYTES:
                    self._rx_buf.clear()
                    return None
            except TimeoutError:
                return None
            except OSError:
                self.close()
                return None


def run_shim(
    in_stream: BinaryIO,
    out_stream: BinaryIO,
    forwarder: LoopbackBridgeForwarder,
    *,
    enable_downstream_rpc: bool = True,
) -> int:
    """Full-duplex bridge between Chrome native messaging stdio and Kiri's loopback TCP bridge."""
    _validate_readable_stream(in_stream, name="in_stream")
    _validate_writable_stream(out_stream, name="out_stream")
    if (
        forwarder is None
        or not callable(getattr(forwarder, "send_event", None))
        or not callable(getattr(forwarder, "close", None))
    ):
        raise ValueError("forwarder must provide send_event() and close().")
    out_lock = threading.Lock()
    stop_ev = threading.Event()

    def _safe_write(payload: Mapping[str, Any]) -> None:
        with out_lock:
            write_native_message(out_stream, payload)

    def _downstream_pump() -> None:
        while not stop_ev.is_set():
            cmd = forwarder.read_line()
            if cmd is None:
                if not stop_ev.is_set():
                    time.sleep(0.25)
                continue
            try:
                _safe_write(cmd)
            except Exception:
                break

    pump_thread: threading.Thread | None = None
    if enable_downstream_rpc and hasattr(forwarder, "read_line"):
        pump_thread = threading.Thread(target=_downstream_pump, name="df-native-rpc-pump", daemon=True)
        pump_thread.start()

    try:
        while True:
            try:
                msg = read_native_message(in_stream)
            except ValueError:
                _safe_write({"ok": False, "reason": "invalid_message"})
                continue
            if msg is None:
                return 0
            ok = forwarder.send_event(msg)
            if str(msg.get("type", "")) in ("rpc_response", "ping", "active_tab"):
                continue
            if ok:
                _safe_write({"ok": True})
            else:
                _safe_write({"ok": False, "reason": "bridge_offline"})
    finally:
        stop_ev.set()
        forwarder.close()
        if pump_thread is not None:
            pump_thread.join(timeout=0.6)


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
    default_port = 8766
    raw_env_port = os.environ.get("DESKTOP_FRIEND_BRIDGE_PORT", "").strip()
    if raw_env_port:
        try:
            cand_port = int(raw_env_port)
            if 1 <= cand_port <= 65535:
                default_port = cand_port
        except ValueError:
            pass
    parser = argparse.ArgumentParser(description="Kiri Chrome/Edge Native Messaging Host Shim")
    parser.add_argument("--host", default="127.0.0.1", help="Loopback bridge host (default 127.0.0.1)")
    parser.add_argument(
        "--port",
        type=int,
        default=default_port,
        help="Loopback bridge TCP port (default 8766)",
    )
    args = parser.parse_args(argv)
    try:
        valid_port = _validate_port(args.port)
    except ValueError as exc:
        parser.error(str(exc))

    _configure_windows_binary_stdio()
    forwarder = LoopbackBridgeForwarder(host=args.host, port=valid_port)
    return run_shim(sys.stdin.buffer, sys.stdout.buffer, forwarder)


if __name__ == "__main__":
    raise SystemExit(main())
