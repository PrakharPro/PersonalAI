from __future__ import annotations

import base64
import os
import socket
import struct
import threading

_WS_MAGIC = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
DEFAULT_MAX_FRAME_SIZE = 8_388_608  # 8 MiB frame budget for high-DPI region snips & rich streams


def _mask_ws_payload(payload: bytes, mask_key: bytes) -> bytes:
    """XOR-mask RFC-6455 frame bytes at C speed via big-int word XOR (zero external deps)."""
    n = len(payload)
    if n == 0:
        return b""
    repeated_mask = (mask_key * ((n >> 2) + 1))[:n]
    masked_int = int.from_bytes(payload, "big") ^ int.from_bytes(repeated_mask, "big")
    return masked_int.to_bytes(n, "big")


def _sha1_digest(data: bytes) -> bytes:
    """Compute RFC-6455 SHA-1 digest without loading OpenSSL libcrypto (~5 MB RSS)."""
    try:
        import _sha1  # type: ignore[import-not-found]

        return _sha1.sha1(data).digest()
    except ImportError:
        import hashlib

        return hashlib.sha1(data).digest()


class WsClosed(Exception):
    """Raised when the WebSocket connection is closed or reset."""


def _parse_ws_url(url: str) -> tuple[str, int, str]:
    if not url.startswith("ws://"):
        raise ValueError(f"Only ws:// URLs are supported, got {url!r}")
    rest = url[5:]
    if "/" in rest:
        hostport, path_part = rest.split("/", 1)
        path = "/" + path_part
    else:
        hostport = rest
        path = "/"
    if ":" in hostport:
        host, port_str = hostport.rsplit(":", 1)
        port = int(port_str)
    else:
        host = hostport
        port = 80
    return host, port, path


class LiteWebSocketClient:
    """Zero-bloat stdlib RFC-6455 loopback WebSocket client for the overlay process."""

    def __init__(
        self,
        url: str,
        open_timeout: float = 5.0,
        *,
        max_frame_size: int = DEFAULT_MAX_FRAME_SIZE,
    ) -> None:
        self._host, self._port, self._path = _parse_ws_url(url)
        self._open_timeout = float(open_timeout)
        self._max_frame_size = max(1024, int(max_frame_size))
        self._sock: socket.socket | None = None
        self._buf = bytearray()
        self._send_lock = threading.Lock()
        self._closed = False

    @classmethod
    def from_socket(
        cls,
        sock: socket.socket,
        *,
        max_frame_size: int = DEFAULT_MAX_FRAME_SIZE,
    ) -> LiteWebSocketClient:
        """Attach directly to an already-connected socket (used in framing unit tests)."""
        client = cls("ws://127.0.0.1:80/", max_frame_size=max_frame_size)
        client._sock = sock
        client._closed = False
        return client

    def __enter__(self) -> LiteWebSocketClient:
        self.connect()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        del exc_type, exc, tb
        self.close()

    def connect(self) -> None:
        sock = socket.create_connection((self._host, self._port), timeout=self._open_timeout)
        self._sock = sock
        self._buf.clear()
        self._closed = False

        key = base64.b64encode(os.urandom(16)).decode("ascii")
        expected_accept = base64.b64encode(
            _sha1_digest((key + _WS_MAGIC).encode("ascii"))
        ).decode("ascii")

        host_header = f"{self._host}:{self._port}"
        request = (
            f"GET {self._path} HTTP/1.1\r\n"
            f"Host: {host_header}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n"
            f"\r\n"
        ).encode("ascii")
        sock.sendall(request)

        # Read HTTP upgrade response while preserving any trailing WebSocket frame bytes.
        while b"\r\n\r\n" not in self._buf:
            chunk = sock.recv(4096)
            if not chunk:
                self.close()
                raise WsClosed("Server closed during WebSocket handshake")
            self._buf.extend(chunk)
            if len(self._buf) > 16384:
                self.close()
                raise ValueError("WebSocket handshake header too large")

        header_end = self._buf.index(b"\r\n\r\n")
        raw_headers = bytes(self._buf[:header_end]).decode("latin-1")
        del self._buf[: header_end + 4]

        lines = raw_headers.split("\r\n")
        status_parts = lines[0].split(None, 2) if lines else []
        if len(status_parts) < 2 or status_parts[1] != "101":
            self.close()
            raise ConnectionError(f"WebSocket handshake rejected: {lines[0] if lines else ''}")

        headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()

        if headers.get("sec-websocket-accept") != expected_accept:
            self.close()
            raise ConnectionError("Invalid Sec-WebSocket-Accept header")

        # Switch to blocking recv for 0% idle CPU.
        sock.settimeout(None)

    def recv_exact(self, n: int) -> bytes:
        """Read exactly n bytes from the internal buffer/socket or raise WsClosed."""
        if n < 0:
            raise ValueError(f"recv_exact requires non-negative length, got {n}")
        if n == 0:
            return b""
        sock = self._sock
        if sock is None or self._closed:
            raise WsClosed("Socket closed")
        while len(self._buf) < n:
            need = n - len(self._buf)
            read_size = min(max(4096, need), 65536)
            try:
                chunk = sock.recv(read_size)
            except OSError as exc:
                raise WsClosed(str(exc)) from exc
            if not chunk:
                raise WsClosed("EOF on WebSocket")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _recv_exact(self, n: int) -> bytes:
        return self.recv_exact(n)

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        sock = self._sock
        if sock is None or self._closed:
            raise WsClosed("Socket closed")

        mask_key = os.urandom(4)
        length = len(payload)
        header = bytearray()
        header.append(0x80 | (opcode & 0x0F))
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask_key)

        masked = _mask_ws_payload(payload, mask_key)
        with self._send_lock:
            if self._sock is None or self._closed:
                raise WsClosed("Socket closed")
            try:
                self._sock.sendall(bytes(header) + masked)
            except OSError as exc:
                raise WsClosed(str(exc)) from exc

    def send_text(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def recv_text(self) -> str:
        fragments: list[bytes] = []
        collecting = False
        total_len = 0
        while True:
            b1, b2 = self.recv_exact(2)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F

            if length == 126:
                (length,) = struct.unpack("!H", self.recv_exact(2))
            elif length == 127:
                (length,) = struct.unpack("!Q", self.recv_exact(8))

            is_control = bool(opcode & 0x08)
            if is_control:
                if not fin or length > 125:
                    self.close()
                    raise WsClosed(f"Invalid control frame (fin={fin}, len={length})")
            elif length > self._max_frame_size or total_len + length > self._max_frame_size:
                self.close()
                raise WsClosed(f"WebSocket frame exceeds max size ({self._max_frame_size} bytes)")

            mask_key = self.recv_exact(4) if masked else b""
            payload = self.recv_exact(length) if length else b""
            if masked and payload:
                payload = _mask_ws_payload(payload, mask_key)

            if opcode == 0x9:  # PING -> reply with PONG immediately
                try:
                    self._send_frame(0xA, payload)
                except WsClosed:
                    raise
                continue
            if opcode == 0xA:  # PONG
                continue
            if opcode == 0x8:  # CLOSE
                try:
                    self._send_frame(0x8, payload[:2])
                except WsClosed:
                    pass
                self.close()
                raise WsClosed("Server sent CLOSE frame")

            if opcode == 0x1:
                if collecting:
                    self.close()
                    raise WsClosed("Unexpected text frame during fragmented message")
                if fin:
                    return payload.decode("utf-8")
                fragments = [payload]
                total_len = len(payload)
                collecting = True
            elif opcode == 0x0:
                if not collecting:
                    self.close()
                    raise WsClosed("Unexpected continuation frame")
                fragments.append(payload)
                total_len += len(payload)
                if fin:
                    return b"".join(fragments).decode("utf-8")
            elif opcode == 0x2:
                if collecting:
                    self.close()
                    raise WsClosed("Unexpected binary frame during fragmented message")
                if fin:
                    return payload.decode("utf-8")
                fragments = [payload]
                total_len = len(payload)
                collecting = True
            else:
                self.close()
                raise WsClosed(f"Unsupported WebSocket opcode 0x{opcode:X}")

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        sock = self._sock
        if sock is not None:
            try:
                sock.settimeout(0.2)
            except Exception:
                pass
            try:
                # Best-effort masked close frame without holding up teardown.
                mask_key = os.urandom(4)
                with self._send_lock:
                    sock.sendall(bytes([0x88, 0x80]) + mask_key)
            except Exception:
                pass
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                sock.close()
            except Exception:
                pass
            self._sock = None
