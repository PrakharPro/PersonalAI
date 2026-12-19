from __future__ import annotations

import builtins
import errno
import shutil
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from core import web_server
from core.web_server import WorkbenchContext, build_workbench_app


class _TrackingHandle:
    """Thin file wrapper recording write/close calls and optional injected failures."""

    def __init__(
        self,
        raw: Any,
        path: Path,
        *,
        write_exc: Exception | None = None,
        close_exc: Exception | None = None,
    ) -> None:
        self._raw = raw
        self.path = path
        self._write_exc = write_exc
        self._close_exc = close_exc
        self.writes = 0
        self.close_calls = 0
        self.closed = False

    def write(self, data: bytes) -> int:
        self.writes += 1
        if self._write_exc is not None:
            raise self._write_exc
        return self._raw.write(data)

    def close(self) -> None:
        self.close_calls += 1
        self.closed = True
        try:
            self._raw.close()
        finally:
            if self._close_exc is not None:
                raise self._close_exc


def _make_client(uploads_dir: Path) -> TestClient:
    app = build_workbench_app(WorkbenchContext(config={"uploads_dir": str(uploads_dir)}))
    return TestClient(app)


def _patch_staging_open(
    monkeypatch: pytest.MonkeyPatch,
    uploads_dir: Path,
    *,
    write_exc: Exception | None = None,
    close_exc: Exception | None = None,
    open_exc: Exception | None = None,
    create_before_open_exc: bool = False,
) -> list[_TrackingHandle]:
    real_open = builtins.open
    opened: list[_TrackingHandle] = []
    uploads_resolved = uploads_dir.resolve()

    def _spy_open(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        try:
            p = Path(file).resolve()
            in_uploads = uploads_resolved in p.parents
        except Exception:
            p = None
            in_uploads = False

        if in_uploads and "w" in mode and p is not None:
            if open_exc is not None:
                if create_before_open_exc:
                    raw = real_open(file, mode, *args, **kwargs)
                    raw.write(b"partial-before-error")
                    raw.close()
                raise open_exc
            raw = real_open(file, mode, *args, **kwargs)
            handle = _TrackingHandle(raw, p, write_exc=write_exc, close_exc=close_exc)
            opened.append(handle)
            return handle

        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", _spy_open)
    return opened


def _assert_no_staging_dirs(uploads_dir: Path) -> None:
    if uploads_dir.exists():
        leftovers = [p for p in uploads_dir.iterdir() if p.name.startswith("_staging_")]
        assert leftovers == [], f"Leftover staging directories: {leftovers}"


def test_oversized_file_abort_closes_and_unlinks_before_rmtree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    uploads_dir = tmp_path / "uploads"
    monkeypatch.setattr(web_server, "_MAX_UPLOAD_FILE_BYTES", 16)
    handles = _patch_staging_open(monkeypatch, uploads_dir)

    rmtree_observations: list[tuple[bool, bool]] = []
    real_rmtree = shutil.rmtree

    def _spy_rmtree(path: Any, *args: Any, **kwargs: Any) -> Any:
        if "_staging_" in str(path):
            for h in handles:
                rmtree_observations.append((h.closed, h.path.exists()))
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(web_server.shutil, "rmtree", _spy_rmtree)

    client = _make_client(uploads_dir)
    resp = client.post(
        "/api/chat/upload",
        data={"thread_id": "thr_big"},
        files=[("files", ("big.txt", b"0123456789abcdefghijklmnopqrstuvwxyz", "text/plain"))],
    )

    assert resp.status_code == 413
    assert resp.json() == {"ok": False, "error": "File exceeds 20 MB limit"}
    assert len(handles) == 1
    assert handles[0].closed is True
    assert handles[0].close_calls == 1
    # Verify _cleanup_cur_file already closed the handle and unlinked the file BEFORE rmtree ran.
    assert rmtree_observations == [(True, False)]
    _assert_no_staging_dirs(uploads_dir)


def test_open_oserror_cleans_up_partial_file_and_returns_500(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    uploads_dir = tmp_path / "uploads"
    _patch_staging_open(
        monkeypatch,
        uploads_dir,
        open_exc=OSError(errno.ENOSPC, "No space left on device"),
        create_before_open_exc=True,
    )

    rmtree_file_counts: list[int] = []
    real_rmtree = shutil.rmtree

    def _spy_rmtree(path: Any, *args: Any, **kwargs: Any) -> Any:
        p = Path(path)
        if p.name.startswith("_staging_") and p.exists():
            rmtree_file_counts.append(len(list(p.iterdir())))
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(web_server.shutil, "rmtree", _spy_rmtree)

    client = _make_client(uploads_dir)
    resp = client.post(
        "/api/chat/upload",
        data={"thread_id": "thr_open_err"},
        files=[("files", ("note.txt", b"hello", "text/plain"))],
    )

    assert resp.status_code == 500
    body = resp.json()
    assert body["ok"] is False
    assert "Failed to open upload staging file" in body["error"]
    # Partial file created before open() failed must already be unlinked before rmtree.
    assert rmtree_file_counts == [0]
    _assert_no_staging_dirs(uploads_dir)


def test_write_oserror_closes_and_unlinks_and_returns_500(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    uploads_dir = tmp_path / "uploads"
    handles = _patch_staging_open(
        monkeypatch,
        uploads_dir,
        write_exc=OSError(errno.ENOSPC, "disk full"),
    )

    rmtree_observations: list[tuple[bool, bool]] = []
    real_rmtree = shutil.rmtree

    def _spy_rmtree(path: Any, *args: Any, **kwargs: Any) -> Any:
        if "_staging_" in str(path):
            for h in handles:
                rmtree_observations.append((h.closed, h.path.exists()))
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(web_server.shutil, "rmtree", _spy_rmtree)

    client = _make_client(uploads_dir)
    resp = client.post(
        "/api/chat/upload",
        data={"thread_id": "thr_write_err"},
        files=[("files", ("note.txt", b"some upload data", "text/plain"))],
    )

    assert resp.status_code == 500
    body = resp.json()
    assert body["ok"] is False
    assert "Failed to write upload staging file" in body["error"]
    assert len(handles) == 1
    assert handles[0].writes == 1
    assert handles[0].closed is True
    assert handles[0].close_calls == 1
    assert rmtree_observations == [(True, False)]
    _assert_no_staging_dirs(uploads_dir)


def test_malformed_truncated_multipart_stream_cleans_up_handle_and_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    uploads_dir = tmp_path / "uploads"
    handles = _patch_staging_open(monkeypatch, uploads_dir)

    rmtree_observations: list[tuple[bool, bool]] = []
    real_rmtree = shutil.rmtree

    def _spy_rmtree(path: Any, *args: Any, **kwargs: Any) -> Any:
        if "_staging_" in str(path):
            for h in handles:
                rmtree_observations.append((h.closed, h.path.exists()))
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(web_server.shutil, "rmtree", _spy_rmtree)

    boundary = "testbound123"
    # Truncated multipart body: valid headers + partial data, no closing boundary.
    truncated_body = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="files"; filename="cut.txt"\r\n'
        "Content-Type: text/plain\r\n"
        "\r\n"
        "partial content without closing boundary"
    ).encode("utf-8")

    client = _make_client(uploads_dir)
    resp = client.post(
        "/api/chat/upload",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        content=truncated_body,
    )

    assert resp.status_code == 400
    assert resp.json()["ok"] is False
    assert len(handles) == 1
    assert handles[0].closed is True
    assert rmtree_observations == [(True, False)]
    _assert_no_staging_dirs(uploads_dir)


def test_parser_exception_mid_file_closes_and_unlinks_before_rmtree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    uploads_dir = tmp_path / "uploads"
    handles = _patch_staging_open(monkeypatch, uploads_dir)

    rmtree_observations: list[tuple[bool, bool]] = []
    real_rmtree = shutil.rmtree

    def _spy_rmtree(path: Any, *args: Any, **kwargs: Any) -> Any:
        if "_staging_" in str(path):
            for h in handles:
                rmtree_observations.append((h.closed, h.path.exists()))
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(web_server.shutil, "rmtree", _spy_rmtree)

    class _CrashingParser:
        def __init__(self, boundary: bytes, callbacks: dict[str, Any], max_size: int) -> None:
            self.cb = callbacks

        def _emit_header(self, k: bytes, v: bytes) -> None:
            self.cb["on_header_field"](k, 0, len(k))
            self.cb["on_header_value"](v, 0, len(v))
            self.cb["on_header_end"]()

        def write(self, chunk: bytes) -> None:
            self.cb["on_part_begin"]()
            self._emit_header(b"Content-Disposition", b'form-data; name="files"; filename="mid.txt"')
            self._emit_header(b"Content-Type", b"text/plain")
            self.cb["on_headers_finished"]()
            data = b"partial-before-parse-error"
            self.cb["on_part_data"](data, 0, len(data))
            raise ValueError("corrupted multipart frame")

        def finalize(self) -> None:
            return None

    monkeypatch.setattr(web_server, "MultipartParser", _CrashingParser)

    client = _make_client(uploads_dir)
    resp = client.post(
        "/api/chat/upload",
        headers={"Content-Type": "multipart/form-data; boundary=crash"},
        content=b"ignored",
    )

    assert resp.status_code == 400
    assert "Invalid multipart upload" in resp.json()["error"]
    assert len(handles) == 1
    assert handles[0].closed is True
    assert rmtree_observations == [(True, False)]
    _assert_no_staging_dirs(uploads_dir)


def test_cleanup_errors_do_not_mask_original_abort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    uploads_dir = tmp_path / "uploads"
    monkeypatch.setattr(web_server, "_MAX_UPLOAD_FILE_BYTES", 8)
    handles = _patch_staging_open(
        monkeypatch,
        uploads_dir,
        close_exc=OSError("close failed"),
    )

    real_unlink = Path.unlink

    def _failing_unlink(self: Path, missing_ok: bool = False) -> None:
        if "_staging_" in str(self):
            raise OSError("unlink failed")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", _failing_unlink)

    client = _make_client(uploads_dir)
    resp = client.post(
        "/api/chat/upload",
        data={"thread_id": "thr_mask"},
        files=[("files", ("over.txt", b"0123456789abcdef", "text/plain"))],
    )

    assert resp.status_code == 413
    assert resp.json() == {"ok": False, "error": "File exceeds 20 MB limit"}
    assert len(handles) == 1
    assert handles[0].closed is True
    _assert_no_staging_dirs(uploads_dir)


def test_reentrant_on_headers_finished_cleans_up_previous_handle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    uploads_dir = tmp_path / "uploads"
    handles = _patch_staging_open(monkeypatch, uploads_dir)

    class _ReentrantParser:
        def __init__(self, boundary: bytes, callbacks: dict[str, Any], max_size: int) -> None:
            self.cb = callbacks
            self.state_seen: list[tuple[bool, bool]] = []

        def _emit_header(self, k: bytes, v: bytes) -> None:
            self.cb["on_header_field"](k, 0, len(k))
            self.cb["on_header_value"](v, 0, len(v))
            self.cb["on_header_end"]()

        def write(self, chunk: bytes) -> None:
            # First file part: open handle + write partial data, omit on_part_end.
            self.cb["on_part_begin"]()
            self._emit_header(b"Content-Disposition", b'form-data; name="files"; filename="first.txt"')
            self._emit_header(b"Content-Type", b"text/plain")
            self.cb["on_headers_finished"]()
            data = b"first-part-bytes"
            self.cb["on_part_data"](data, 0, len(data))

            # Second file part arrives before first ended (malformed stream).
            self.cb["on_part_begin"]()
            self._emit_header(b"Content-Disposition", b'form-data; name="files"; filename="second.txt"')
            self._emit_header(b"Content-Type", b"text/plain")
            self.cb["on_headers_finished"]()
            # First handle must already be closed and unlinked by _cleanup_cur_file().
            assert len(handles) == 2
            assert handles[0].closed is True
            assert not handles[0].path.exists()
            assert handles[1].closed is False
            data2 = b"second-part-bytes"
            self.cb["on_part_data"](data2, 0, len(data2))
            self.cb["on_part_end"]()

        def finalize(self) -> None:
            return None

    monkeypatch.setattr(web_server, "MultipartParser", _ReentrantParser)

    client = _make_client(uploads_dir)
    resp = client.post(
        "/api/chat/upload",
        headers={"Content-Type": "multipart/form-data; boundary=fake"},
        content=b"ignored",
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert len(body["attachments"]) == 1
    assert body["attachments"][0]["name"] == "second.txt"
    assert Path(body["attachments"][0]["path"]).read_bytes() == b"second-part-bytes"
    assert handles[0].closed is True
    assert handles[1].closed is True
    _assert_no_staging_dirs(uploads_dir)


def test_disallowed_second_part_and_normal_upload_non_regression(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    uploads_dir = tmp_path / "uploads"
    handles = _patch_staging_open(monkeypatch, uploads_dir)
    client = _make_client(uploads_dir)

    # First file valid, second file disallowed SVG -> 400, no files committed, staging cleaned.
    r_bad = client.post(
        "/api/chat/upload",
        data={"thread_id": "thr_reject"},
        files=[
            ("files", ("ok.txt", b"hello", "text/plain")),
            ("files", ("bad.svg", b"<svg/>", "image/svg+xml")),
        ],
    )
    assert r_bad.status_code == 400
    assert len(handles) == 1
    assert handles[0].closed is True
    assert not (uploads_dir / "thr_reject").exists()
    _assert_no_staging_dirs(uploads_dir)

    # Valid multi-file upload succeeds and closes all handles.
    r_ok = client.post(
        "/api/chat/upload",
        data={"thread_id": "thr_ok"},
        files=[
            ("files", ("a.txt", b"alpha", "text/plain")),
            ("files", ("b.json", b'{"k": 1}', "application/json")),
        ],
    )
    assert r_ok.status_code == 200
    data = r_ok.json()
    assert data["ok"] is True
    assert data["thread_id"] == "thr_ok"
    atts = data["attachments"]
    assert len(atts) == 2
    assert Path(atts[0]["path"]).read_bytes() == b"alpha"
    assert Path(atts[1]["path"]).read_bytes() == b'{"k": 1}'
    assert all(h.closed for h in handles)
    _assert_no_staging_dirs(uploads_dir)
