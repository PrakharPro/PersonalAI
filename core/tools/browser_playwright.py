from __future__ import annotations

import asyncio
import base64
import logging
from typing import Any

logger = logging.getLogger(__name__)


class PlaywrightController:
    """Lazy dual-mode Playwright browser controller (CDP :9222 -> Edge -> Chrome -> Chromium)."""

    def __init__(self, *, cdp_url: str = "http://127.0.0.1:9222") -> None:
        self._cdp_url = cdp_url
        self._pw: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._page: Any = None
        self._attached_cdp: bool = False
        self._lock = asyncio.Lock()

    @property
    def is_running(self) -> bool:
        return self._browser is not None

    async def _ensure_page(self) -> Any:
        async with self._lock:
            if self._page is not None:
                try:
                    if not self._page.is_closed():
                        return self._page
                except Exception:
                    self._page = None

            if self._pw is None:
                from playwright.async_api import async_playwright

                self._pw = await async_playwright().start()

            if self._browser is None:
                # 1) Try attaching to an existing Edge/Chrome CDP debugging session first
                try:
                    self._browser = await self._pw.chromium.connect_over_cdp(self._cdp_url, timeout=1500)
                    self._attached_cdp = True
                    logger.info("Playwright attached to existing browser via CDP (%s)", self._cdp_url)
                except Exception:
                    self._attached_cdp = False
                    # 2) Launch system Edge, then Chrome, then bundled Chromium
                    last_err: Exception | None = None
                    for launch_kw in (
                        {"channel": "msedge", "headless": False},
                        {"channel": "chrome", "headless": False},
                        {"headless": True},
                    ):
                        try:
                            self._browser = await self._pw.chromium.launch(**launch_kw)
                            logger.info("Playwright launched browser with %s", launch_kw)
                            break
                        except Exception as exc:
                            last_err = exc
                    if self._browser is None:
                        raise RuntimeError(f"Could not launch Playwright browser: {last_err}")

            contexts = self._browser.contexts
            if contexts:
                self._context = contexts[0]
            else:
                self._context = await self._browser.new_context(viewport={"width": 1280, "height": 840})

            pages = self._context.pages
            if pages:
                self._page = pages[0]
            else:
                self._page = await self._context.new_page()
            return self._page

    async def navigate(self, url: str, *, timeout_ms: int = 20_000) -> dict[str, Any]:
        page = await self._ensure_page()
        await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
        return {"ok": True, "url": page.url, "title": await page.title(), "backend": "playwright"}

    async def get_page_text(self, *, max_chars: int = 12_000) -> dict[str, Any]:
        page = await self._ensure_page()
        title = await page.title()
        text = await page.evaluate("() => document.body ? document.body.innerText : ''")
        return {
            "ok": True,
            "url": page.url,
            "title": title,
            "text": str(text or "")[:max_chars],
            "backend": "playwright",
        }

    async def click(self, selector: str, *, timeout_ms: int = 8_000) -> dict[str, Any]:
        page = await self._ensure_page()
        await page.locator(selector).first.click(timeout=timeout_ms)
        return {"ok": True, "selector": selector, "url": page.url, "backend": "playwright"}

    async def type_text(self, selector: str, text: str, *, clear: bool = True, submit: bool = False) -> dict[str, Any]:
        page = await self._ensure_page()
        loc = page.locator(selector).first
        if clear:
            await loc.fill(text, timeout=8_000)
        else:
            await loc.type(text, timeout=8_000)
        if submit:
            await loc.press("Enter")
        return {"ok": True, "selector": selector, "backend": "playwright"}

    async def eval_js(self, code: str) -> dict[str, Any]:
        page = await self._ensure_page()
        res = await page.evaluate(f"() => {{ {code} }}")
        return {"ok": True, "result": res, "backend": "playwright"}

    async def scroll(self, *, dy: int = 600, dx: int = 0) -> dict[str, Any]:
        page = await self._ensure_page()
        await page.mouse.wheel(dx, dy)
        return {"ok": True, "dx": dx, "dy": dy, "backend": "playwright"}

    async def screenshot(self, *, full_page: bool = False) -> dict[str, Any]:
        page = await self._ensure_page()
        raw = await page.screenshot(type="jpeg", quality=78, full_page=bool(full_page))
        b64 = base64.b64encode(raw).decode("ascii")
        return {"ok": True, "url": page.url, "title": await page.title(), "image_b64": b64, "backend": "playwright"}

    async def wait_for(self, *, selector: str | None = None, timeout_ms: int = 10_000) -> dict[str, Any]:
        page = await self._ensure_page()
        if selector:
            await page.wait_for_selector(selector, timeout=timeout_ms)
        else:
            await page.wait_for_load_state("networkidle", timeout=timeout_ms)
        return {"ok": True, "url": page.url, "backend": "playwright"}

    async def list_tabs(self) -> dict[str, Any]:
        page = await self._ensure_page()
        tabs: list[dict[str, Any]] = []
        if self._context is not None:
            for idx, p in enumerate(self._context.pages):
                try:
                    tabs.append({"id": idx, "url": p.url, "title": await p.title(), "active": p == page})
                except Exception:
                    pass
        return {"ok": True, "tabs": tabs, "backend": "playwright"}

    async def close(self) -> None:
        async with self._lock:
            if self._browser is not None and not self._attached_cdp:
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


_GLOBAL_PW = PlaywrightController()


def get_playwright_controller() -> PlaywrightController:
    return _GLOBAL_PW
