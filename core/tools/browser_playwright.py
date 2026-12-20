from __future__ import annotations

import asyncio
import base64
from collections import deque
import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_TAG_AND_EXTRACT_JS = r"""
(maxChars) => {
  const isVisible = (el) => {
    if (!el || !el.getBoundingClientRect) return false;
    const style = window.getComputedStyle(el);
    if (!style || style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity || '1') === 0) {
      return false;
    }
    const r = el.getBoundingClientRect();
    if (r.width <= 1 || r.height <= 1) return false;
    return true;
  };

  // Clear stale tags first so IDs stay fresh per read
  document.querySelectorAll('[data-kiri-id]').forEach((el) => el.removeAttribute('data-kiri-id'));

  const selector = [
    'a[href]',
    'button',
    'input:not([type="hidden"])',
    'textarea',
    'select',
    '[role="button"]',
    '[role="link"]',
    '[role="tab"]',
    '[role="checkbox"]',
    '[role="radio"]',
    '[role="menuitem"]',
    '[role="option"]',
    '[role="switch"]',
    '[contenteditable="true"]',
    'summary'
  ].join(',');

  const nodes = Array.from(document.querySelectorAll(selector));
  const elements = [];
  let nextId = 1;
  const maxElements = 180;

  for (const el of nodes) {
    if (elements.length >= maxElements) break;
    if (!isVisible(el)) continue;
    const r = el.getBoundingClientRect();
    const id = nextId++;
    el.setAttribute('data-kiri-id', String(id));
    const tag = (el.tagName || '').toLowerCase();
    const role = el.getAttribute('role') || '';
    const type = el.getAttribute('type') || '';
    const label = (
      el.getAttribute('aria-label') ||
      el.getAttribute('title') ||
      el.getAttribute('placeholder') ||
      el.innerText ||
      el.textContent ||
      el.value ||
      ''
    ).replace(/\s+/g, ' ').trim().slice(0, 120);
    const info = {
      kiri_id: id,
      tag,
      text: label,
      x: Math.round(r.left + r.width / 2),
      y: Math.round(r.top + r.height / 2),
    };
    if (role) info.role = role;
    if (type) info.type = type;
    if (el.getAttribute('href')) info.href = String(el.href || el.getAttribute('href')).slice(0, 200);
    if (el.disabled) info.disabled = true;
    if (tag === 'input' || tag === 'textarea' || tag === 'select') {
      const val = el.value;
      if (val !== undefined && val !== null && String(val) !== '') {
        info.value = String(val).slice(0, 120);
      }
      if (el.placeholder) info.placeholder = String(el.placeholder).slice(0, 80);
    }
    elements.push(info);
  }

  const selection = String(window.getSelection ? window.getSelection().toString() : '').trim().slice(0, 2000);
  const rawText = document.body ? (document.body.innerText || '') : '';
  const text = rawText.replace(/\n{3,}/g, '\n\n').trim().slice(0, maxChars);

  return {
    url: location.href,
    title: document.title || '',
    text,
    selection,
    elements,
    element_count: elements.length,
  };
}
"""

_DEFAULT_PROFILE_DIR = Path("data") / "browser_profile"


class PlaywrightController:
    """Lazy persistent Playwright browser controller (CDP :9222 -> Edge -> Chrome -> Chromium)."""

    def __init__(
        self,
        *,
        cdp_url: str = "http://127.0.0.1:9222",
        profile_dir: Path | str = _DEFAULT_PROFILE_DIR,
    ) -> None:
        self._cdp_url = cdp_url
        self._profile_dir = Path(profile_dir)
        self._pw: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._page: Any = None
        self._attached_cdp: bool = False
        self._persistent_context: bool = False
        self._lock = asyncio.Lock()
        self._console_logs: deque[dict[str, Any]] = deque(maxlen=250)
        self._network_errors: deque[dict[str, Any]] = deque(maxlen=250)
        self._hooked_pages: set[int] = set()

    @property
    def is_running(self) -> bool:
        return self._context is not None or self._browser is not None

    def _attach_page_observers(self, page: Any) -> None:
        pid = id(page)
        if pid in self._hooked_pages:
            return
        self._hooked_pages.add(pid)

        def _on_console(msg: Any) -> None:
            try:
                loc = msg.location or {}
                self._console_logs.append(
                    {
                        "type": str(msg.type),
                        "text": str(msg.text)[:1000],
                        "url": str(loc.get("url") or page.url or "")[:300],
                        "line": loc.get("lineNumber"),
                    }
                )
            except Exception:
                pass

        def _on_pageerror(err: Any) -> None:
            try:
                self._console_logs.append(
                    {
                        "type": "pageerror",
                        "text": str(err)[:1500],
                        "url": str(page.url or "")[:300],
                    }
                )
            except Exception:
                pass

        def _on_response(resp: Any) -> None:
            try:
                status = int(resp.status)
                if status >= 400:
                    req = resp.request
                    self._network_errors.append(
                        {
                            "status": status,
                            "method": str(getattr(req, "method", "GET")),
                            "url": str(resp.url)[:400],
                            "resource_type": str(getattr(req, "resource_type", "")),
                        }
                    )
            except Exception:
                pass

        def _on_request_failed(req: Any) -> None:
            try:
                failure = req.failure
                self._network_errors.append(
                    {
                        "status": 0,
                        "method": str(getattr(req, "method", "GET")),
                        "url": str(req.url)[:400],
                        "resource_type": str(getattr(req, "resource_type", "")),
                        "error": str(failure)[:300] if failure else "requestfailed",
                    }
                )
            except Exception:
                pass

        try:
            page.on("console", _on_console)
            page.on("pageerror", _on_pageerror)
            page.on("response", _on_response)
            page.on("requestfailed", _on_request_failed)
        except Exception:
            pass

    def _alive_pages(self) -> list[Any]:
        if self._context is None:
            return []
        alive: list[Any] = []
        for p in list(self._context.pages):
            try:
                if not p.is_closed():
                    self._attach_page_observers(p)
                    alive.append(p)
            except Exception:
                continue
        return alive

    async def _ensure_context(self) -> Any:
        if self._context is not None:
            try:
                _ = self._context.pages
                return self._context
            except Exception:
                self._context = None
                self._page = None
                self._browser = None
                self._hooked_pages.clear()

        if self._pw is None:
            from playwright.async_api import async_playwright

            self._pw = await async_playwright().start()

        # 1) Try attaching to an existing Edge/Chrome CDP debugging session first.
        try:
            self._browser = await self._pw.chromium.connect_over_cdp(self._cdp_url, timeout=1500)
            self._attached_cdp = True
            self._persistent_context = False
            contexts = self._browser.contexts
            self._context = contexts[0] if contexts else await self._browser.new_context(viewport={"width": 1280, "height": 840})
            logger.info("Playwright attached to existing browser via CDP (%s)", self._cdp_url)
            return self._context
        except Exception:
            self._attached_cdp = False
            self._browser = None

        # 2) Launch persistent context (preserves cookies/logins across restarts): Edge -> Chrome -> Chromium.
        self._profile_dir.mkdir(parents=True, exist_ok=True)
        user_data_dir = str(self._profile_dir.resolve())
        last_err: Exception | None = None
        for launch_kw in (
            {"channel": "msedge", "headless": False},
            {"channel": "chrome", "headless": False},
            {"headless": True},
        ):
            try:
                self._context = await self._pw.chromium.launch_persistent_context(
                    user_data_dir=user_data_dir,
                    viewport={"width": 1280, "height": 840},
                    **launch_kw,
                )
                self._persistent_context = True
                logger.info("Playwright launched persistent browser (%s) at %s", launch_kw, user_data_dir)
                return self._context
            except Exception as exc:
                last_err = exc

        # 3) Fallback to ephemeral browser launch if persistent profile is locked by another process.
        for launch_kw in (
            {"channel": "msedge", "headless": False},
            {"channel": "chrome", "headless": False},
            {"headless": True},
        ):
            try:
                self._browser = await self._pw.chromium.launch(**launch_kw)
                self._context = await self._browser.new_context(viewport={"width": 1280, "height": 840})
                self._persistent_context = False
                logger.info("Playwright launched fallback browser (%s): profile lock bypass", launch_kw)
                return self._context
            except Exception as exc:
                last_err = exc

        raise RuntimeError(f"Could not launch Playwright browser: {last_err}")

    async def _ensure_page(self, tab_id: int | None = None) -> Any:
        async with self._lock:
            ctx = await self._ensure_context()
            pages = self._alive_pages()
            if tab_id is not None:
                try:
                    idx = int(tab_id)
                except (TypeError, ValueError):
                    idx = -1
                if 0 <= idx < len(pages):
                    self._page = pages[idx]
                    return self._page
                raise IndexError(f"Invalid tab_id {tab_id}; open tabs: 0..{max(0, len(pages) - 1)}")

            if self._page is not None:
                try:
                    if not self._page.is_closed():
                        self._attach_page_observers(self._page)
                        return self._page
                except Exception:
                    self._page = None

            if pages:
                self._page = pages[-1]
            else:
                self._page = await ctx.new_page()
                self._attach_page_observers(self._page)
            return self._page

    def _resolve_locator(
        self,
        page: Any,
        *,
        kiri_id: int | str | None = None,
        selector: str | None = None,
        text: str | None = None,
    ) -> tuple[Any, str]:
        if kiri_id is not None and str(kiri_id).strip() != "":
            desc = f'[data-kiri-id="{kiri_id}"]'
            return page.locator(desc).first, desc
        sel = str(selector or "").strip()
        if sel:
            return page.locator(sel).first, sel
        txt = str(text or "").strip()
        if txt:
            desc = f"text={txt}"
            return page.get_by_text(txt).first, desc
        raise ValueError("Provide one of kiri_id, selector, or text.")

    async def list_tabs(self) -> dict[str, Any]:
        page = await self._ensure_page()
        tabs: list[dict[str, Any]] = []
        for idx, p in enumerate(self._alive_pages()):
            try:
                tabs.append({"id": idx, "url": p.url, "title": await p.title(), "active": p == page})
            except Exception:
                continue
        return {"ok": True, "tabs": tabs, "count": len(tabs), "backend": "playwright"}

    async def open_tab(self, url: str = "about:blank", *, active: bool = True, timeout_ms: int = 20_000) -> dict[str, Any]:
        async with self._lock:
            ctx = await self._ensure_context()
            new_page = await ctx.new_page()
            self._attach_page_observers(new_page)
            if active or self._page is None:
                self._page = new_page
            if url and url != "about:blank":
                await new_page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            if active:
                try:
                    await new_page.bring_to_front()
                except Exception:
                    pass
            pages = self._alive_pages()
            tab_id = pages.index(new_page) if new_page in pages else len(pages) - 1
            return {
                "ok": True,
                "tab_id": tab_id,
                "url": new_page.url,
                "title": await new_page.title(),
                "backend": "playwright",
            }

    async def focus_tab(self, tab_id: int) -> dict[str, Any]:
        page = await self._ensure_page(tab_id=tab_id)
        try:
            await page.bring_to_front()
        except Exception:
            pass
        return {"ok": True, "tab_id": int(tab_id), "url": page.url, "title": await page.title(), "backend": "playwright"}

    async def close_tab(self, tab_id: int | None = None) -> dict[str, Any]:
        page = await self._ensure_page(tab_id=tab_id)
        url = page.url
        await page.close()
        pages = self._alive_pages()
        self._page = pages[-1] if pages else None
        return {"ok": True, "closed_url": url, "remaining_tabs": len(pages), "backend": "playwright"}

    async def navigate(
        self,
        url: str,
        *,
        tab_id: int | None = None,
        wait_for: str | None = None,
        timeout_ms: int = 25_000,
    ) -> dict[str, Any]:
        page = await self._ensure_page(tab_id=tab_id)
        resp = await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
        if wait_for:
            if wait_for in ("load", "domcontentloaded", "networkidle"):
                await page.wait_for_load_state(wait_for, timeout=timeout_ms)
            else:
                await page.wait_for_selector(wait_for, timeout=timeout_ms)
        return {
            "ok": True,
            "url": page.url,
            "title": await page.title(),
            "status": resp.status if resp is not None else None,
            "backend": "playwright",
        }

    async def go_back(self, *, tab_id: int | None = None, timeout_ms: int = 15_000) -> dict[str, Any]:
        page = await self._ensure_page(tab_id=tab_id)
        await page.go_back(timeout=timeout_ms)
        return {"ok": True, "url": page.url, "title": await page.title(), "backend": "playwright"}

    async def go_forward(self, *, tab_id: int | None = None, timeout_ms: int = 15_000) -> dict[str, Any]:
        page = await self._ensure_page(tab_id=tab_id)
        await page.go_forward(timeout=timeout_ms)
        return {"ok": True, "url": page.url, "title": await page.title(), "backend": "playwright"}

    async def reload(self, *, tab_id: int | None = None, timeout_ms: int = 20_000) -> dict[str, Any]:
        page = await self._ensure_page(tab_id=tab_id)
        await page.reload(wait_until="domcontentloaded", timeout=timeout_ms)
        return {"ok": True, "url": page.url, "title": await page.title(), "backend": "playwright"}

    async def get_page_text(self, *, tab_id: int | None = None, max_chars: int = 16_000) -> dict[str, Any]:
        page = await self._ensure_page(tab_id=tab_id)
        data = await page.evaluate(_TAG_AND_EXTRACT_JS, max_chars)
        if not isinstance(data, dict):
            title = await page.title()
            return {"ok": True, "url": page.url, "title": title, "text": str(data or "")[:max_chars], "elements": [], "backend": "playwright"}
        data["ok"] = True
        data["backend"] = "playwright"
        return data

    async def click(
        self,
        selector: str | None = None,
        *,
        kiri_id: int | str | None = None,
        text: str | None = None,
        tab_id: int | None = None,
        timeout_ms: int = 10_000,
    ) -> dict[str, Any]:
        page = await self._ensure_page(tab_id=tab_id)
        loc, desc = self._resolve_locator(page, kiri_id=kiri_id, selector=selector, text=text)
        await loc.click(timeout=timeout_ms)
        return {"ok": True, "target": desc, "url": page.url, "backend": "playwright"}

    async def hover(
        self,
        selector: str | None = None,
        *,
        kiri_id: int | str | None = None,
        text: str | None = None,
        tab_id: int | None = None,
        timeout_ms: int = 10_000,
    ) -> dict[str, Any]:
        page = await self._ensure_page(tab_id=tab_id)
        loc, desc = self._resolve_locator(page, kiri_id=kiri_id, selector=selector, text=text)
        await loc.hover(timeout=timeout_ms)
        return {"ok": True, "target": desc, "url": page.url, "backend": "playwright"}

    async def type_text(
        self,
        selector: str | None = None,
        text: str = "",
        *,
        kiri_id: int | str | None = None,
        tab_id: int | None = None,
        clear: bool = True,
        submit: bool = False,
        timeout_ms: int = 10_000,
    ) -> dict[str, Any]:
        page = await self._ensure_page(tab_id=tab_id)
        loc, desc = self._resolve_locator(page, kiri_id=kiri_id, selector=selector or "input,textarea,[contenteditable=true]")
        if clear:
            await loc.fill(text, timeout=timeout_ms)
        else:
            await loc.press_sequentially(text, timeout=timeout_ms)
        if submit:
            await loc.press("Enter")
        return {"ok": True, "target": desc, "submitted": submit, "backend": "playwright"}

    async def select_option(
        self,
        value: str,
        *,
        kiri_id: int | str | None = None,
        selector: str | None = None,
        tab_id: int | None = None,
        timeout_ms: int = 10_000,
    ) -> dict[str, Any]:
        page = await self._ensure_page(tab_id=tab_id)
        loc, desc = self._resolve_locator(page, kiri_id=kiri_id, selector=selector or "select")
        selected = await loc.select_option(value, timeout=timeout_ms)
        return {"ok": True, "target": desc, "selected": selected, "backend": "playwright"}

    async def press_key(
        self,
        key: str,
        *,
        kiri_id: int | str | None = None,
        selector: str | None = None,
        tab_id: int | None = None,
    ) -> dict[str, Any]:
        page = await self._ensure_page(tab_id=tab_id)
        if kiri_id is not None or selector:
            loc, desc = self._resolve_locator(page, kiri_id=kiri_id, selector=selector)
            await loc.press(key)
            return {"ok": True, "target": desc, "key": key, "backend": "playwright"}
        await page.keyboard.press(key)
        return {"ok": True, "key": key, "backend": "playwright"}

    async def upload_files(
        self,
        files: list[str],
        *,
        kiri_id: int | str | None = None,
        selector: str | None = None,
        tab_id: int | None = None,
    ) -> dict[str, Any]:
        page = await self._ensure_page(tab_id=tab_id)
        loc, desc = self._resolve_locator(page, kiri_id=kiri_id, selector=selector or 'input[type="file"]')
        resolved = [str(Path(f).expanduser().resolve()) for f in files]
        await loc.set_input_files(resolved)
        return {"ok": True, "target": desc, "files": resolved, "backend": "playwright"}

    async def eval_js(self, code: str, *, tab_id: int | None = None) -> dict[str, Any]:
        page = await self._ensure_page(tab_id=tab_id)
        stripped = str(code or "").strip()
        if not stripped:
            return {"ok": True, "result": None, "backend": "playwright"}
        try:
            res = await page.evaluate(stripped)
        except Exception as exc:
            err_msg = str(exc)
            if any(marker in err_msg for marker in ("SyntaxError", "Illegal return", "Unexpected token", "Unexpected identifier")):
                res = await page.evaluate(f"async () => {{ {stripped} }}")
            else:
                raise
        return {"ok": True, "result": res, "backend": "playwright"}

    async def scroll(self, *, dy: int = 600, dx: int = 0, tab_id: int | None = None) -> dict[str, Any]:
        page = await self._ensure_page(tab_id=tab_id)
        await page.mouse.wheel(dx, dy)
        return {"ok": True, "dx": dx, "dy": dy, "backend": "playwright"}

    async def screenshot(self, *, full_page: bool = False, tab_id: int | None = None) -> dict[str, Any]:
        page = await self._ensure_page(tab_id=tab_id)
        raw = await page.screenshot(type="jpeg", quality=80, full_page=bool(full_page))
        b64 = base64.b64encode(raw).decode("ascii")
        return {
            "ok": True,
            "url": page.url,
            "title": await page.title(),
            "full_page": bool(full_page),
            "image_b64": b64,
            "backend": "playwright",
        }

    async def wait_for(
        self,
        *,
        selector: str | None = None,
        tab_id: int | None = None,
        timeout_ms: int = 10_000,
    ) -> dict[str, Any]:
        page = await self._ensure_page(tab_id=tab_id)
        if selector:
            await page.wait_for_selector(selector, timeout=timeout_ms)
        else:
            await page.wait_for_load_state("networkidle", timeout=timeout_ms)
        return {"ok": True, "url": page.url, "backend": "playwright"}

    async def get_console_errors(self, *, clear: bool = False, level: str = "all") -> dict[str, Any]:
        await self._ensure_page()
        lvl = str(level or "all").lower()
        entries = list(self._console_logs)
        if lvl == "error":
            entries = [e for e in entries if e.get("type") in ("error", "pageerror")]
        elif lvl == "warning":
            entries = [e for e in entries if e.get("type") in ("error", "pageerror", "warning")]
        if clear:
            self._console_logs.clear()
        return {"ok": True, "count": len(entries), "entries": entries[-100:], "backend": "playwright"}

    async def get_network_errors(self, *, clear: bool = False) -> dict[str, Any]:
        await self._ensure_page()
        entries = list(self._network_errors)
        if clear:
            self._network_errors.clear()
        return {"ok": True, "count": len(entries), "entries": entries[-100:], "backend": "playwright"}

    async def close(self) -> None:
        async with self._lock:
            if self._persistent_context and self._context is not None:
                try:
                    await self._context.close()
                except Exception:
                    pass
            elif self._browser is not None and not self._attached_cdp:
                try:
                    await self._browser.close()
                except Exception:
                    pass
            if self._pw is not None:
                try:
                    await self._pw.stop()
                except Exception:
                    pass
            self._page = None
            self._context = None
            self._browser = None
            self._pw = None
            self._attached_cdp = False
            self._persistent_context = False
            self._hooked_pages.clear()


_GLOBAL_PW = PlaywrightController()


def get_playwright_controller() -> PlaywrightController:
    return _GLOBAL_PW
