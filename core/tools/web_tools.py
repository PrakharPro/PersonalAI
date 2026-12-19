from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
import tempfile
import urllib.parse
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import httpx

from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

logger = logging.getLogger(__name__)

_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
DEFAULT_MAX_DOWNLOAD_BYTES = 100 * 1024 * 1024
HARD_MAX_DOWNLOAD_BYTES = 256 * 1024 * 1024
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")


class _DownloadSizeLimitExceeded(ValueError):
    """Raised when a streaming web download exceeds its configured byte cap."""


def _validate_http_url(raw_url: Any) -> tuple[str | None, str | None]:
    """Validate an HTTP/HTTPS URL strictly before any network or disk I/O."""
    if not isinstance(raw_url, str):
        return None, "url must be a non-empty http:// or https:// URL."
    if _CONTROL_CHAR_RE.search(raw_url):
        return None, "url must not contain control characters."
    url = raw_url.strip(" ")
    if not url:
        return None, "url must be a non-empty http:// or https:// URL."
    if any(ch.isspace() for ch in url):
        return None, "url must not contain whitespace."
    try:
        parsed = urllib.parse.urlsplit(url)
        _ = parsed.port
    except ValueError as exc:
        return None, f"Invalid url: {exc}"
    if parsed.scheme not in ("http", "https"):
        return None, "url must start with http:// or https://"
    if not parsed.netloc or not parsed.hostname:
        return None, "url must include a valid hostname."
    return url, None


def _parse_max_download_bytes(raw_value: Any) -> tuple[int | None, str | None]:
    if raw_value is None:
        return DEFAULT_MAX_DOWNLOAD_BYTES, None
    if isinstance(raw_value, (bool, float)):
        return None, "max_bytes must be a positive integer."
    try:
        parsed = int(raw_value)
    except (TypeError, ValueError):
        return None, "max_bytes must be a positive integer."
    if parsed <= 0:
        return None, "max_bytes must be greater than zero."
    return min(parsed, HARD_MAX_DOWNLOAD_BYTES), None


class _CleanTextHTMLParser(HTMLParser):
    _SKIP_TAGS = frozenset({"script", "style", "noscript", "svg", "head"})

    def __init__(self) -> None:
        super().__init__()
        self._skip_depth = 0
        self.chunks: list[str] = []
        self.links: list[dict[str, str]] = []
        self._cur_href: str | None = None
        self._cur_link_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if t in ("p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article"):
            self.chunks.append("\n")
        if t == "a":
            href = dict(attrs).get("href")
            if href:
                self._cur_href = str(href).strip()
                self._cur_link_text = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if t == "a" and self._cur_href is not None:
            txt = " ".join("".join(self._cur_link_text).split()).strip()
            if txt and self._cur_href.startswith(("http://", "https://")):
                self.links.append({"text": txt[:120], "url": self._cur_href})
            self._cur_href = None
            self._cur_link_text = []

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._cur_href is not None:
            self._cur_link_text.append(data)
        self.chunks.append(data)


def extract_readable_html(raw_html: str, *, max_chars: int = 24_000) -> tuple[str, list[dict[str, str]]]:
    parser = _CleanTextHTMLParser()
    parser.feed(raw_html)
    raw_text = html.unescape("".join(parser.chunks))
    lines = [" ".join(ln.split()) for ln in raw_text.splitlines()]
    cleaned = "\n".join(ln for ln in lines if ln)
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars].rstrip() + "\n... [truncated]"
    return cleaned, parser.links[:80]


def _parse_ddg_html(raw_html: str, *, max_results: int = 8) -> list[dict[str, str]]:
    results: list[dict[str, str]] = []
    # Match result links in DuckDuckGo HTML/Lite responses
    for match in re.finditer(
        r'<a[^>]+class="[^"]*result__a[^"]*"[^>]+href="([^"]+)"[^>]*>([\s\S]*?)</a>',
        raw_html,
        flags=re.IGNORECASE,
    ):
        raw_url = html.unescape(match.group(1)).strip()
        # Unwrap DDG redirect uddg=
        if "uddg=" in raw_url:
            parsed = urllib.parse.urlparse(raw_url)
            qs = urllib.parse.parse_qs(parsed.query)
            if qs.get("uddg"):
                raw_url = qs["uddg"][0]
        title = " ".join(re.sub(r"<[^>]+>", " ", html.unescape(match.group(2))).split()).strip()
        if not title or not raw_url.startswith(("http://", "https://")):
            continue
        # Look ahead briefly for snippet
        tail = raw_html[match.end() : match.end() + 1200]
        snip_m = re.search(r'class="[^"]*result__snippet[^"]*"[^>]*>([\s\S]*?)</(?:a|div|span)>', tail, flags=re.IGNORECASE)
        snippet = ""
        if snip_m:
            snippet = " ".join(re.sub(r"<[^>]+>", " ", html.unescape(snip_m.group(1))).split()).strip()
        results.append({"title": title[:200], "url": raw_url, "snippet": snippet[:320]})
        if len(results) >= max_results:
            break
    return results


async def _handle_web_search(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    query = str(args.get("query") or "").strip()
    if not query:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "query must not be empty."}), summary="empty query")
    try:
        max_results = max(1, min(20, int(args.get("max_results") or 8)))
    except (TypeError, ValueError):
        max_results = 8

    try:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True, headers={"User-Agent": _UA}) as client:
            resp = await client.post("https://html.duckduckgo.com/html/", data={"q": query})
            resp.raise_for_status()
            items = _parse_ddg_html(resp.text, max_results=max_results)
    except Exception as exc:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Web search failed: {exc}"}), summary="web_search failed")

    return ToolResult(
        ok=True,
        output=json.dumps({"ok": True, "query": query, "count": len(items), "results": items}, ensure_ascii=False),
        summary=f"web_search '{query[:40]}' ({len(items)} results)",
    )


async def _handle_web_fetch(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    url, url_err = _validate_http_url(args.get("url"))
    if url_err or not url:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": url_err or "Invalid url."}), summary="invalid url")
    try:
        max_chars = max(500, min(60_000, int(args.get("max_chars") or 24_000)))
    except (TypeError, ValueError):
        max_chars = 24_000
    extract_links = bool(args.get("extract_links", False))

    try:
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True, headers={"User-Agent": _UA}) as client:
            resp = await client.get(url)
            ctype = str(resp.headers.get("content-type", "")).lower()
            raw_text = resp.text
            if "html" in ctype or "<html" in raw_text[:400].lower():
                text, links = extract_readable_html(raw_text, max_chars=max_chars)
            else:
                text = raw_text[:max_chars]
                links = []
            payload: dict[str, Any] = {
                "ok": resp.status_code < 400,
                "status_code": resp.status_code,
                "url": str(resp.url),
                "content_type": ctype,
                "text": text,
            }
            if extract_links:
                payload["links"] = links
            return ToolResult(
                ok=payload["ok"],
                output=json.dumps(payload, ensure_ascii=False),
                summary=f"fetched {resp.status_code} ({len(text)} chars)",
            )
    except Exception as exc:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"web_fetch failed: {exc}"}), summary="web_fetch failed")


async def _handle_web_download(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    url, url_err = _validate_http_url(args.get("url"))
    if url_err or not url:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": url_err or "Invalid url."}), summary="invalid url")

    raw_save = str(args.get("save_path") or "").strip()
    if not raw_save:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Provide a valid save_path."}), summary="invalid args")

    max_bytes, cap_err = _parse_max_download_bytes(args.get("max_bytes"))
    if cap_err or max_bytes is None:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": cap_err or "Invalid max_bytes."}), summary="invalid args")

    dest = Path(os.path.expandvars(os.path.expanduser(raw_save))).resolve(strict=False)
    if dest.exists() and dest.is_dir():
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": f"save_path is a directory: {dest}"}),
            summary="invalid save_path",
        )

    tmp_path: Path | None = None
    tmp_fh: Any = None
    replaced = False
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        total = 0
        async with httpx.AsyncClient(timeout=60.0, follow_redirects=True, headers={"User-Agent": _UA}) as client:
            async with client.stream("GET", url) as resp:
                resp.raise_for_status()
                raw_cl = resp.headers.get("content-length")
                if raw_cl is not None:
                    try:
                        declared_size = int(str(raw_cl).strip())
                    except ValueError:
                        declared_size = -1
                    if declared_size > max_bytes:
                        raise _DownloadSizeLimitExceeded(
                            f"Download size ({declared_size} bytes) exceeds limit of {max_bytes} bytes."
                        )

                tmp_fh = tempfile.NamedTemporaryFile(
                    mode="wb",
                    dir=dest.parent,
                    prefix=f".{dest.name[:40]}.",
                    suffix=".tmp",
                    delete=False,
                )
                tmp_path = Path(tmp_fh.name)
                try:
                    async for chunk in resp.aiter_bytes(65_536):
                        if not chunk:
                            continue
                        if total + len(chunk) > max_bytes:
                            raise _DownloadSizeLimitExceeded(
                                f"Download exceeded limit of {max_bytes} bytes."
                            )
                        tmp_fh.write(chunk)
                        total += len(chunk)
                    tmp_fh.flush()
                finally:
                    tmp_fh.close()
                    tmp_fh = None

        os.replace(tmp_path, dest)
        replaced = True
        return ToolResult(
            ok=True,
            output=json.dumps({"ok": True, "url": url, "save_path": str(dest), "bytes": total}, ensure_ascii=False),
            summary=f"downloaded {dest.name} ({total} bytes)",
        )
    except Exception as exc:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Download failed: {exc}"}), summary="download failed")
    finally:
        if tmp_fh is not None:
            try:
                tmp_fh.close()
            except OSError:
                pass
        if not replaced and tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


async def _call_playwright_fallback(action: str, params: dict[str, Any]) -> ToolResult:
    from core.tools.browser_playwright import get_playwright_controller

    pw = get_playwright_controller()
    try:
        if action == "list_tabs":
            res = await pw.list_tabs()
        elif action in ("open_tab", "navigate"):
            res = await pw.navigate(str(params.get("url") or "about:blank"))
        elif action == "read_page":
            res = await pw.get_page_text(max_chars=int(params.get("max_chars") or 12_000))
        elif action == "click":
            sel = str(params.get("selector") or "").strip()
            if not sel and params.get("text"):
                sel = f"text={params['text']}"
            res = await pw.click(sel or "body")
        elif action == "type":
            sel = str(params.get("selector") or "input,textarea")
            res = await pw.type_text(sel, str(params.get("text") or ""), submit=bool(params.get("submit", False)))
        elif action == "eval":
            res = await pw.eval_js(str(params.get("code") or ""))
        elif action == "scroll":
            res = await pw.scroll(dy=int(params.get("dy") or 600), dx=int(params.get("dx") or 0))
        elif action == "screenshot":
            res = await pw.screenshot(full_page=bool(params.get("full_page", False)))
            img_b64 = res.pop("image_b64", None)
            return ToolResult(ok=True, output=json.dumps(res, ensure_ascii=False), summary="browser.screenshot (playwright)", image_b64=img_b64)
        elif action == "wait":
            res = await pw.wait_for(selector=params.get("selector"), timeout_ms=int(params.get("timeout_ms") or 10_000))
        else:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Unsupported Playwright fallback action: {action}"}), summary=f"unsupported {action}")
        return ToolResult(ok=bool(res.get("ok", True)), output=json.dumps(res, ensure_ascii=False), summary=f"browser.{action} (playwright)")
    except Exception as exc:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc), "backend": "playwright"}), summary=f"playwright {action} failed")


async def _call_browser_rpc(ctx: ToolContext, action: str, params: dict[str, Any] | None = None, *, timeout_s: float = 15.0) -> ToolResult:
    p = params or {}
    bridge = getattr(ctx, "browser_bridge", None)
    if bridge is None and isinstance(ctx.loaded_plugins, dict):
        entry = ctx.loaded_plugins.get("sense.browser_bridge")
        bridge = getattr(entry, "instance", entry) if entry is not None else None
    bridge_ready = bridge is not None and hasattr(bridge, "send_rpc") and bool(getattr(bridge, "is_connected", True))
    if bridge_ready and action not in ("scroll", "screenshot", "wait"):
        try:
            res = await bridge.send_rpc(action, p, timeout_s=timeout_s)
            ok = bool(res.get("ok", True))
            if ok or "not connected" not in str(res.get("error", "")).lower():
                return ToolResult(
                    ok=ok,
                    output=json.dumps(res, ensure_ascii=False),
                    summary=f"browser.{action} {'ok' if ok else 'err'}",
                )
        except Exception:
            pass
    return await _call_playwright_fallback(action, p)


def register_web_and_browser_tools(registry: ToolRegistry) -> None:
    """Register built-in web lookup tools + two-way live Chrome/Edge browser control tools."""
    registry.register(
        ToolSpec(
            name="web_search",
            description="Search the web quickly and return top titles, URLs, and snippets without opening a browser window.",
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "max_results": {"type": ["integer", "null"]},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_web_search,
            mutating=False,
            worker_allowed=True,
            source="web",
        )
    )
    registry.register(
        ToolSpec(
            name="web_fetch",
            description="Fetch a web page or API URL and return clean readable text (and optional extracted links).",
            parameters={
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                    "max_chars": {"type": ["integer", "null"]},
                    "extract_links": {"type": ["boolean", "null"]},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_web_fetch,
            mutating=False,
            worker_allowed=True,
            source="web",
        )
    )
    registry.register(
        ToolSpec(
            name="web_download",
            description="Download a file from an HTTP/HTTPS URL directly to any path on disk.",
            parameters={
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                    "save_path": {"type": "string"},
                    "max_bytes": {"type": ["integer", "null"]},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_web_download,
            mutating=True,
            worker_allowed=False,
            source="web",
        )
    )

    # Live two-way Chrome/Edge MV3 Browser Bridge tools
    async def _list_tabs(_args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return await _call_browser_rpc(ctx, "list_tabs", {})

    async def _open_tab(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return await _call_browser_rpc(ctx, "open_tab", {"url": str(args.get("url") or ""), "active": bool(args.get("active", True))})

    async def _close_tab(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return await _call_browser_rpc(ctx, "close_tab", {"tab_id": args.get("tab_id")})

    async def _focus_tab(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return await _call_browser_rpc(ctx, "focus_tab", {"tab_id": args.get("tab_id")})

    async def _navigate(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return await _call_browser_rpc(ctx, "navigate", {"tab_id": args.get("tab_id"), "url": str(args.get("url") or "")})

    async def _read_page(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return await _call_browser_rpc(
            ctx,
            "read_page",
            {"tab_id": args.get("tab_id"), "max_chars": int(args.get("max_chars") or 16_000)},
        )

    async def _click(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return await _call_browser_rpc(
            ctx,
            "click",
            {
                "tab_id": args.get("tab_id"),
                "kiri_id": args.get("kiri_id"),
                "selector": args.get("selector"),
                "text": args.get("text"),
            },
        )

    async def _type(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return await _call_browser_rpc(
            ctx,
            "type",
            {
                "tab_id": args.get("tab_id"),
                "kiri_id": args.get("kiri_id"),
                "selector": args.get("selector"),
                "text": str(args.get("text") or ""),
                "submit": bool(args.get("submit", False)),
            },
        )

    async def _eval(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return await _call_browser_rpc(
            ctx,
            "eval",
            {"tab_id": args.get("tab_id"), "code": str(args.get("code") or "")},
        )

    registry.register(ToolSpec(name="browser_list_tabs", description="List all open tabs in the user's live Chrome/Edge browser via Browser Bridge.", parameters={"type": "object", "properties": {}}, tier=ToolTier.READ_ONLY, handler=_list_tabs, mutating=False, worker_allowed=False, source="browser"))
    registry.register(ToolSpec(name="browser_open_tab", description="Open a new tab in the user's live Chrome/Edge browser.", parameters={"type": "object", "properties": {"url": {"type": "string"}, "active": {"type": ["boolean", "null"]}}}, tier=ToolTier.SAFE_WRITE, handler=_open_tab, mutating=True, worker_allowed=False, source="browser"))
    registry.register(ToolSpec(name="browser_close_tab", description="Close a tab by tab_id in the user's live browser.", parameters={"type": "object", "properties": {"tab_id": {"type": "integer"}}}, tier=ToolTier.SAFE_WRITE, handler=_close_tab, mutating=True, worker_allowed=False, source="browser"))
    registry.register(ToolSpec(name="browser_focus_tab", description="Switch focus to a tab by tab_id in the user's live browser.", parameters={"type": "object", "properties": {"tab_id": {"type": "integer"}}}, tier=ToolTier.SAFE_WRITE, handler=_focus_tab, mutating=True, worker_allowed=False, source="browser"))
    registry.register(ToolSpec(name="browser_navigate", description="Navigate an existing tab (or active tab when tab_id is null) to a URL.", parameters={"type": "object", "properties": {"tab_id": {"type": ["integer", "null"]}, "url": {"type": "string"}}}, tier=ToolTier.SAFE_WRITE, handler=_navigate, mutating=True, worker_allowed=False, source="browser"))
    registry.register(ToolSpec(name="browser_read_page", description="Extract clean visible text and numbered interactive elements ([kiri_id]) from a live signed-in browser tab.", parameters={"type": "object", "properties": {"tab_id": {"type": ["integer", "null"]}, "max_chars": {"type": ["integer", "null"]}}}, tier=ToolTier.READ_ONLY, handler=_read_page, mutating=False, worker_allowed=False, source="browser"))
    registry.register(ToolSpec(name="browser_click", description="Click an element inside a live browser tab by kiri_id (from browser_read_page), CSS selector, or visible text.", parameters={"type": "object", "properties": {"tab_id": {"type": ["integer", "null"]}, "kiri_id": {"type": ["integer", "null"]}, "selector": {"type": ["string", "null"]}, "text": {"type": ["string", "null"]}}}, tier=ToolTier.SAFE_WRITE, handler=_click, mutating=True, worker_allowed=False, source="browser"))
    registry.register(ToolSpec(name="browser_type", description="Type/fill text into an input inside a live browser tab by kiri_id or CSS selector, with optional Enter submit.", parameters={"type": "object", "properties": {"tab_id": {"type": ["integer", "null"]}, "kiri_id": {"type": ["integer", "null"]}, "selector": {"type": ["string", "null"]}, "text": {"type": "string"}, "submit": {"type": ["boolean", "null"]}}}, tier=ToolTier.SAFE_WRITE, handler=_type, mutating=True, worker_allowed=False, source="browser"))
    async def _scroll(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return await _call_browser_rpc(ctx, "scroll", {"dx": int(args.get("dx") or 0), "dy": int(args.get("dy") or 600)})

    async def _screenshot(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return await _call_browser_rpc(ctx, "screenshot", {"full_page": bool(args.get("full_page", False))})

    async def _wait(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return await _call_browser_rpc(ctx, "wait", {"selector": args.get("selector"), "timeout_ms": int(args.get("timeout_ms") or 10_000)})

    registry.register(ToolSpec(name="browser_eval", description="Evaluate a JavaScript expression inside a live browser tab and return its JSON-serializable result.", parameters={"type": "object", "properties": {"tab_id": {"type": ["integer", "null"]}, "code": {"type": "string"}}}, tier=ToolTier.SAFE_WRITE, handler=_eval, mutating=True, worker_allowed=False, source="browser"))
    registry.register(ToolSpec(name="browser_scroll", description="Scroll the active Playwright/CDP browser viewport vertically or horizontally.", parameters={"type": "object", "properties": {"dy": {"type": ["integer", "null"]}, "dx": {"type": ["integer", "null"]}}}, tier=ToolTier.SAFE_WRITE, handler=_scroll, mutating=True, worker_allowed=False, source="browser"))
    registry.register(ToolSpec(name="browser_screenshot", description="Capture a visual screenshot of the active Playwright/CDP browser page.", parameters={"type": "object", "properties": {"full_page": {"type": ["boolean", "null"]}}}, tier=ToolTier.READ_ONLY, handler=_screenshot, mutating=False, worker_allowed=False, source="browser"))
    registry.register(ToolSpec(name="browser_wait", description="Wait for a CSS selector or network idle state in the active browser page.", parameters={"type": "object", "properties": {"selector": {"type": ["string", "null"]}, "timeout_ms": {"type": ["integer", "null"]}}}, tier=ToolTier.READ_ONLY, handler=_wait, mutating=False, worker_allowed=False, source="browser"))
