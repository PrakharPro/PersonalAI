from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest

from core.tools.registry import ToolContext, ToolRegistry
from core.tools.web_tools import (
    DEFAULT_MAX_DOWNLOAD_BYTES,
    HARD_MAX_DOWNLOAD_BYTES,
    _parse_max_download_bytes,
    _validate_http_url,
    register_web_and_browser_tools,
)


class _MockStreamResponse:
    def __init__(
        self,
        *,
        chunks: list[bytes] | None = None,
        status_code: int = 200,
        headers: dict[str, str] | None = None,
        fail_after_chunks: int | None = None,
        fail_exc: BaseException | None = None,
    ) -> None:
        self._chunks = list(chunks or [])
        self.status_code = status_code
        self.headers = httpx.Headers(headers or {})
        self._fail_after_chunks = fail_after_chunks
        self._fail_exc = fail_exc
        self.chunks_yielded = 0

    async def __aenter__(self) -> _MockStreamResponse:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        return False

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            req = httpx.Request("GET", "https://example.org/file.bin")
            resp = httpx.Response(self.status_code, request=req)
            raise httpx.HTTPStatusError("HTTP error", request=req, response=resp)

    async def aiter_bytes(self, chunk_size: int = 65_536) -> AsyncIterator[bytes]:
        for idx, chunk in enumerate(self._chunks):
            if self._fail_after_chunks is not None and idx >= self._fail_after_chunks:
                raise self._fail_exc or httpx.ReadError("stream interrupted")
            self.chunks_yielded += 1
            yield chunk
        if self._fail_after_chunks is not None and len(self._chunks) <= self._fail_after_chunks:
            raise self._fail_exc or httpx.ReadError("stream interrupted")


class _MockAsyncClient:
    def __init__(self, stream_response: _MockStreamResponse) -> None:
        self._stream_response = stream_response
        self.stream_calls: list[tuple[str, str]] = []

    async def __aenter__(self) -> _MockAsyncClient:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        return False

    def stream(self, method: str, url: str) -> _MockStreamResponse:
        self.stream_calls.append((method, url))
        return self._stream_response


def _build_registry() -> tuple[ToolRegistry, ToolContext]:
    reg = ToolRegistry()
    register_web_and_browser_tools(reg)
    return reg, ToolContext()


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "http://",
        "https://",
        "https:///path/to/file",
        "http://:80/file",
        "http://user@/path",
        "ftp://example.com/file.txt",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "https://example.com/my file.txt",
        "https://example.com/\tfile.txt",
        "https://example.com/\r\nX-Injected: 1",
        "https://example.com/file\n",
        "https://example.com/file\x00.txt",
        "https://example.com/file\x7f.txt",
        "https://example.com:99999/file",
        "https://example.com:abc/file",
        "http://[::1/bad-ipv6",
    ],
)
@pytest.mark.asyncio
async def test_malformed_urls_rejected_locally_without_network(bad_url: str, tmp_path: Path) -> None:
    valid_url, err = _validate_http_url(bad_url)
    assert valid_url is None
    assert err

    reg, ctx = _build_registry()
    client_ctor = MagicMock(side_effect=AssertionError("httpx.AsyncClient must not be called for invalid URLs"))
    dest = tmp_path / "out.bin"

    with patch("core.tools.web_tools.httpx.AsyncClient", client_ctor):
        r_fetch = await reg.execute("web_fetch", {"url": bad_url}, ctx)
        r_dl = await reg.execute("web_download", {"url": bad_url, "save_path": str(dest)}, ctx)

    assert not r_fetch.ok
    assert json.loads(r_fetch.output)["ok"] is False
    assert not r_dl.ok
    assert json.loads(r_dl.output)["ok"] is False
    assert not dest.exists()
    assert list(tmp_path.iterdir()) == []
    client_ctor.assert_not_called()


@pytest.mark.parametrize(
    "good_url",
    [
        "http://example.com",
        "https://example.org/files/archive.tar.gz?token=abc#v1",
        "http://localhost:8080/health",
        "http://127.0.0.1:9000/data",
        "http://[::1]:8000/item",
        "HTTPS://Example.COM/CaseScheme",
    ],
)
def test_valid_http_urls_accepted(good_url: str) -> None:
    validated, err = _validate_http_url(good_url)
    assert err is None
    assert validated == good_url


def test_parse_max_download_bytes_bounds() -> None:
    assert _parse_max_download_bytes(None) == (DEFAULT_MAX_DOWNLOAD_BYTES, None)
    assert _parse_max_download_bytes(4096) == (4096, None)
    assert _parse_max_download_bytes(HARD_MAX_DOWNLOAD_BYTES + 12345) == (HARD_MAX_DOWNLOAD_BYTES, None)
    for bad in (0, -1, True, False, 1.5, "not-a-number"):
        val, err = _parse_max_download_bytes(bad)
        assert val is None
        assert err


@pytest.mark.asyncio
async def test_web_download_atomic_success_and_exact_bytes(tmp_path: Path) -> None:
    reg, ctx = _build_registry()
    dest = tmp_path / "nested" / "payload.bin"
    chunks = [b"hello ", b"atomic ", b"download!"]
    expected = b"".join(chunks)

    stream_resp = _MockStreamResponse(chunks=chunks, headers={"content-length": str(len(expected))})
    mock_client = _MockAsyncClient(stream_resp)

    with patch("core.tools.web_tools.httpx.AsyncClient", return_value=mock_client):
        res = await reg.execute(
            "web_download",
            {"url": "https://example.org/payload.bin", "save_path": str(dest)},
            ctx,
        )

    assert res.ok
    payload = json.loads(res.output)
    assert payload["ok"] is True
    assert payload["bytes"] == len(expected)
    assert Path(payload["save_path"]) == dest.resolve()
    assert dest.read_bytes() == expected
    assert [p.name for p in dest.parent.iterdir()] == ["payload.bin"]


@pytest.mark.asyncio
async def test_web_download_atomic_overwrite_existing_file(tmp_path: Path) -> None:
    reg, ctx = _build_registry()
    dest = tmp_path / "existing.bin"
    dest.write_bytes(b"old-content")

    new_bytes = b"brand-new-verified-bytes"
    stream_resp = _MockStreamResponse(chunks=[new_bytes[:10], new_bytes[10:]])
    mock_client = _MockAsyncClient(stream_resp)

    with patch("core.tools.web_tools.httpx.AsyncClient", return_value=mock_client):
        res = await reg.execute(
            "web_download",
            {"url": "https://example.org/new.bin", "save_path": str(dest)},
            ctx,
        )

    assert res.ok
    assert json.loads(res.output)["bytes"] == len(new_bytes)
    assert dest.read_bytes() == new_bytes
    assert [p.name for p in tmp_path.iterdir()] == ["existing.bin"]


@pytest.mark.asyncio
async def test_web_download_interrupted_stream_never_creates_dest_and_cleans_temp(tmp_path: Path) -> None:
    reg, ctx = _build_registry()
    dest = tmp_path / "partial.bin"
    stream_resp = _MockStreamResponse(
        chunks=[b"chunk-1", b"chunk-2"],
        fail_after_chunks=1,
        fail_exc=httpx.ReadError("connection reset"),
    )
    mock_client = _MockAsyncClient(stream_resp)

    with patch("core.tools.web_tools.httpx.AsyncClient", return_value=mock_client):
        res = await reg.execute(
            "web_download",
            {"url": "https://example.org/partial.bin", "save_path": str(dest)},
            ctx,
        )

    assert not res.ok
    assert json.loads(res.output)["ok"] is False
    assert not dest.exists()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_web_download_interrupted_stream_preserves_existing_dest(tmp_path: Path) -> None:
    reg, ctx = _build_registry()
    dest = tmp_path / "important.bin"
    dest.write_bytes(b"original-good-data")

    stream_resp = _MockStreamResponse(
        chunks=[b"corrupt-partial", b"never-reached"],
        fail_after_chunks=1,
        fail_exc=RuntimeError("mid-stream failure"),
    )
    mock_client = _MockAsyncClient(stream_resp)

    with patch("core.tools.web_tools.httpx.AsyncClient", return_value=mock_client):
        res = await reg.execute(
            "web_download",
            {"url": "https://example.org/important.bin", "save_path": str(dest)},
            ctx,
        )

    assert not res.ok
    assert dest.read_bytes() == b"original-good-data"
    assert [p.name for p in tmp_path.iterdir()] == ["important.bin"]


@pytest.mark.asyncio
async def test_web_download_http_error_leaves_no_files(tmp_path: Path) -> None:
    reg, ctx = _build_registry()
    dest = tmp_path / "missing.bin"
    stream_resp = _MockStreamResponse(status_code=500)
    mock_client = _MockAsyncClient(stream_resp)

    with patch("core.tools.web_tools.httpx.AsyncClient", return_value=mock_client):
        res = await reg.execute(
            "web_download",
            {"url": "https://example.org/missing.bin", "save_path": str(dest)},
            ctx,
        )

    assert not res.ok
    assert not dest.exists()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_web_download_oversized_stream_aborts_and_cleans_temp(tmp_path: Path) -> None:
    reg, ctx = _build_registry()
    dest = tmp_path / "too_big.bin"
    dest.write_bytes(b"keep-me")

    stream_resp = _MockStreamResponse(chunks=[b"a" * 60, b"b" * 60, b"c" * 60])
    mock_client = _MockAsyncClient(stream_resp)

    with patch("core.tools.web_tools.httpx.AsyncClient", return_value=mock_client):
        res = await reg.execute(
            "web_download",
            {"url": "https://example.org/big.bin", "save_path": str(dest), "max_bytes": 100},
            ctx,
        )

    assert not res.ok
    err_payload = json.loads(res.output)
    assert err_payload["ok"] is False
    assert "limit" in err_payload["error"].lower()
    assert stream_resp.chunks_yielded == 2
    assert dest.read_bytes() == b"keep-me"
    assert [p.name for p in tmp_path.iterdir()] == ["too_big.bin"]


@pytest.mark.asyncio
async def test_web_download_oversized_content_length_rejected_before_staging(tmp_path: Path) -> None:
    reg, ctx = _build_registry()
    dest = tmp_path / "declared_huge.bin"
    stream_resp = _MockStreamResponse(chunks=[b"tiny"], headers={"content-length": "500"})
    mock_client = _MockAsyncClient(stream_resp)

    with patch("core.tools.web_tools.httpx.AsyncClient", return_value=mock_client):
        res = await reg.execute(
            "web_download",
            {"url": "https://example.org/huge.bin", "save_path": str(dest), "max_bytes": 100},
            ctx,
        )

    assert not res.ok
    assert stream_resp.chunks_yielded == 0
    assert not dest.exists()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_web_download_exact_size_boundary_succeeds(tmp_path: Path) -> None:
    reg, ctx = _build_registry()
    dest = tmp_path / "exact.bin"
    stream_resp = _MockStreamResponse(chunks=[b"12345", b"67890"])
    mock_client = _MockAsyncClient(stream_resp)

    with patch("core.tools.web_tools.httpx.AsyncClient", return_value=mock_client):
        res = await reg.execute(
            "web_download",
            {"url": "https://example.org/exact.bin", "save_path": str(dest), "max_bytes": 10},
            ctx,
        )

    assert res.ok
    assert json.loads(res.output)["bytes"] == 10
    assert dest.read_bytes() == b"1234567890"
    assert [p.name for p in tmp_path.iterdir()] == ["exact.bin"]


@pytest.mark.asyncio
async def test_web_download_invalid_max_bytes_and_directory_dest_rejected_locally(tmp_path: Path) -> None:
    reg, ctx = _build_registry()
    client_ctor = MagicMock(side_effect=AssertionError("httpx.AsyncClient must not be called"))

    with patch("core.tools.web_tools.httpx.AsyncClient", client_ctor):
        r_zero = await reg.execute(
            "web_download",
            {"url": "https://example.org/a.bin", "save_path": str(tmp_path / "a.bin"), "max_bytes": 0},
            ctx,
        )
        r_dir = await reg.execute(
            "web_download",
            {"url": "https://example.org/a.bin", "save_path": str(tmp_path)},
            ctx,
        )

    assert not r_zero.ok
    assert not r_dir.ok
    client_ctor.assert_not_called()


@pytest.mark.asyncio
async def test_web_download_replace_failure_and_cancellation_cleanup_temp(tmp_path: Path) -> None:
    reg, ctx = _build_registry()
    dest = tmp_path / "replace_fail.bin"
    stream_resp = _MockStreamResponse(chunks=[b"payload"])
    mock_client = _MockAsyncClient(stream_resp)

    with (
        patch("core.tools.web_tools.httpx.AsyncClient", return_value=mock_client),
        patch("core.tools.web_tools.os.replace", side_effect=OSError("disk full")),
    ):
        res = await reg.execute(
            "web_download",
            {"url": "https://example.org/f.bin", "save_path": str(dest)},
            ctx,
        )

    assert not res.ok
    assert not dest.exists()
    assert list(tmp_path.iterdir()) == []

    cancel_dest = tmp_path / "cancelled.bin"
    cancel_resp = _MockStreamResponse(
        chunks=[b"part1", b"part2"],
        fail_after_chunks=1,
        fail_exc=asyncio.CancelledError(),
    )
    cancel_client = _MockAsyncClient(cancel_resp)

    with patch("core.tools.web_tools.httpx.AsyncClient", return_value=cancel_client):
        with pytest.raises(asyncio.CancelledError):
            await reg.execute(
                "web_download",
                {"url": "https://example.org/cancel.bin", "save_path": str(cancel_dest)},
                ctx,
            )

    assert not cancel_dest.exists()
    assert list(tmp_path.iterdir()) == []
