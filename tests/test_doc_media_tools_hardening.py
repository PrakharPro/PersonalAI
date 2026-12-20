from __future__ import annotations

import json
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from core.tools.doc_media_tools import (
    _doc_create_sync,
    _doc_read_sync,
    register_doc_media_tools,
)
from core.tools.registry import ToolContext, ToolRegistry


class _FakePage:
    def __init__(
        self,
        text: str = "",
        *,
        get_text_exc: Exception | None = None,
        insert_text_exc: Exception | None = None,
    ) -> None:
        self._text = text
        self._get_text_exc = get_text_exc
        self._insert_text_exc = insert_text_exc
        self.inserted: list[tuple[tuple[int, int], str, int]] = []

    def get_text(self, mode: str = "text") -> str:
        assert mode == "text"
        if self._get_text_exc is not None:
            raise self._get_text_exc
        return self._text

    def insert_text(self, point: tuple[int, int], content: str, fontsize: float = 11, fontname: str = "helv") -> None:
        if self._insert_text_exc is not None:
            raise self._insert_text_exc
        self.inserted.append((point, content, fontsize))


class _FakeDoc:
    def __init__(
        self,
        pages: list[_FakePage] | None = None,
        *,
        len_exc: Exception | None = None,
        new_page_exc: Exception | None = None,
        save_exc: Exception | None = None,
        page_factory: Any = None,
    ) -> None:
        self._pages = list(pages or [])
        self._len_exc = len_exc
        self._new_page_exc = new_page_exc
        self._save_exc = save_exc
        self._page_factory = page_factory
        self.close_calls = 0
        self.saved_paths: list[str] = []

    def __iter__(self):
        return iter(self._pages)

    def __getitem__(self, idx: int) -> _FakePage:
        return self._pages[idx]

    def __len__(self) -> int:
        if self._len_exc is not None:
            raise self._len_exc
        return len(self._pages)

    def new_page(self, **_kw: Any) -> _FakePage:
        if self._new_page_exc is not None:
            raise self._new_page_exc
        page = self._page_factory() if self._page_factory is not None else _FakePage()
        self._pages.append(page)
        return page

    def save(self, out_path: str) -> None:
        if self._save_exc is not None:
            raise self._save_exc
        self.saved_paths.append(out_path)

    def close(self) -> None:
        self.close_calls += 1


def _install_fake_fitz(monkeypatch: pytest.MonkeyPatch, open_fn: Any) -> None:
    fake_mod = types.ModuleType("fitz")
    fake_mod.open = open_fn  # type: ignore[attr-defined]
    fake_mod.Rect = lambda x0, y0, x1, y1: types.SimpleNamespace(  # type: ignore[attr-defined]
        x0=x0, y0=y0, x1=x1, y1=y1, width=x1 - x0, height=y1 - y0
    )
    monkeypatch.setitem(sys.modules, "fitz", fake_mod)


# ---------------------------------------------------------------------------
# _doc_read_sync PDF handle safety & error handling
# ---------------------------------------------------------------------------


def test_doc_read_pdf_closes_handle_on_mid_read_page_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pdf_path = tmp_path / "broken_page.pdf"
    pdf_path.write_bytes(b"%PDF-1.4 dummy")

    fake_doc = _FakeDoc(
        pages=[
            _FakePage("Page 1"),
            _FakePage(get_text_exc=RuntimeError("corrupt content stream")),
        ]
    )
    _install_fake_fitz(monkeypatch, lambda _p: fake_doc)

    res = _doc_read_sync(pdf_path)
    assert res["ok"] is False
    assert "corrupt content stream" in res["error"]
    assert fake_doc.close_calls == 1


def test_doc_read_pdf_closes_handle_on_len_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pdf_path = tmp_path / "broken_xref.pdf"
    pdf_path.write_bytes(b"%PDF-1.4 dummy")

    fake_doc = _FakeDoc(
        pages=[_FakePage("Valid page")],
        len_exc=RuntimeError("corrupt xref table"),
    )
    _install_fake_fitz(monkeypatch, lambda _p: fake_doc)

    res = _doc_read_sync(pdf_path)
    assert res["ok"] is False
    assert "corrupt xref table" in res["error"]
    assert fake_doc.close_calls == 1


def test_doc_read_pdf_returns_structured_error_on_open_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pdf_path = tmp_path / "unreadable.pdf"
    pdf_path.write_bytes(b"not a pdf")

    def _boom(_p: str) -> Any:
        raise RuntimeError("cannot open broken document")

    _install_fake_fitz(monkeypatch, _boom)

    res = _doc_read_sync(pdf_path)
    assert res["ok"] is False
    assert "cannot open broken document" in res["error"]


def test_doc_read_pdf_happy_path_closes_handle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pdf_path = tmp_path / "good.pdf"
    pdf_path.write_bytes(b"%PDF-1.4 dummy")

    fake_doc = _FakeDoc(pages=[_FakePage("Alpha"), _FakePage("Beta")])
    _install_fake_fitz(monkeypatch, lambda _p: fake_doc)

    res = _doc_read_sync(pdf_path)
    assert res["ok"] is True
    assert res["kind"] == "pdf"
    assert res["total_pages"] == 2
    assert res["read_pages"] == [1, 2]
    assert "--- Page 1/2 ---\nAlpha" in res["text"]
    assert "--- Page 2/2 ---\nBeta" in res["text"]
    assert fake_doc.close_calls == 1


def test_doc_read_pdf_paginates_with_page_range(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pdf_path = tmp_path / "paged.pdf"
    pdf_path.write_bytes(b"%PDF-1.4 dummy")
    fake_doc = _FakeDoc(pages=[_FakePage("P1"), _FakePage("P2"), _FakePage("P3"), _FakePage("P4")])
    _install_fake_fitz(monkeypatch, lambda _p: fake_doc)

    res = _doc_read_sync(pdf_path, pages="2-3")
    assert res["read_pages"] == [2, 3]
    assert "P2" in res["text"] and "P3" in res["text"]
    assert "P1" not in res["text"] and "P4" not in res["text"]
    assert fake_doc.close_calls == 1


# ---------------------------------------------------------------------------
# _doc_create_sync PDF handle safety & error handling
# ---------------------------------------------------------------------------


def test_doc_create_pdf_closes_handle_on_save_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out_pdf = tmp_path / "out_fail.pdf"
    fake_doc = _FakeDoc(save_exc=OSError("disk full"))
    _install_fake_fitz(monkeypatch, lambda: fake_doc)

    res = _doc_create_sync(out_pdf, "pdf", "hello world", None)
    assert res["ok"] is False
    assert "disk full" in res["error"]
    assert fake_doc.close_calls == 1


@pytest.mark.parametrize(
    ("stage", "doc_kwargs", "expected_msg"),
    [
        ("new_page", {"new_page_exc": RuntimeError("page alloc failed")}, "page alloc failed"),
        (
            "insert_text",
            {"page_factory": lambda: _FakePage(insert_text_exc=ValueError("bad font metrics"))},
            "bad font metrics",
        ),
    ],
)
def test_doc_create_pdf_closes_handle_on_render_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
    doc_kwargs: dict[str, Any],
    expected_msg: str,
) -> None:
    out_pdf = tmp_path / f"out_{stage}.pdf"
    fake_doc = _FakeDoc(**doc_kwargs)
    _install_fake_fitz(monkeypatch, lambda: fake_doc)

    res = _doc_create_sync(out_pdf, "pdf", "hello", None)
    assert res["ok"] is False
    assert expected_msg in res["error"]
    assert fake_doc.close_calls == 1


def test_doc_create_pdf_returns_structured_error_on_open_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out_pdf = tmp_path / "open_fail.pdf"

    def _boom() -> Any:
        raise RuntimeError("fitz init failed")

    _install_fake_fitz(monkeypatch, _boom)

    res = _doc_create_sync(out_pdf, "pdf", "hello", None)
    assert res["ok"] is False
    assert "fitz init failed" in res["error"]


# ---------------------------------------------------------------------------
# Async ToolRegistry handler integration & real PyMuPDF corrupt-file check
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_doc_read_and_create_handlers_propagate_structured_errors_and_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reg = ToolRegistry()
    register_doc_media_tools(reg)
    ctx = ToolContext()

    read_pdf = tmp_path / "bad_read.pdf"
    read_pdf.write_bytes(b"%PDF-1.4 dummy")
    read_doc = _FakeDoc(pages=[_FakePage(get_text_exc=RuntimeError("mid-read boom"))])
    _install_fake_fitz(monkeypatch, lambda _p: read_doc)

    r_read = await reg.execute("doc_read", {"path": str(read_pdf)}, ctx)
    assert r_read.ok is False
    read_payload = json.loads(r_read.output)
    assert read_payload["ok"] is False
    assert "mid-read boom" in read_payload["error"]
    assert read_doc.close_calls == 1

    write_pdf = tmp_path / "bad_write.pdf"
    write_doc = _FakeDoc(save_exc=OSError("permission denied"))
    _install_fake_fitz(monkeypatch, lambda: write_doc)

    r_create = await reg.execute(
        "doc_create",
        {"path": str(write_pdf), "kind": "pdf", "content": "hi", "rows": None},
        ctx,
    )
    assert r_create.ok is False
    write_payload = json.loads(r_create.output)
    assert write_payload["ok"] is False
    assert "permission denied" in write_payload["error"]
    assert write_doc.close_calls == 1


def test_real_fitz_corrupt_pdf_returns_error_and_leaves_file_unlocked(tmp_path: Path) -> None:
    corrupt_pdf = tmp_path / "corrupt.pdf"
    corrupt_pdf.write_bytes(b"definitely not a valid pdf header")

    res = _doc_read_sync(corrupt_pdf)
    assert res["ok"] is False
    assert isinstance(res.get("error"), str) and res["error"]

    # On Windows, an unclosed file handle would raise PermissionError on unlink.
    corrupt_pdf.unlink()
    assert not corrupt_pdf.exists()
