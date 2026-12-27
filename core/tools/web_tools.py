from __future__ import annotations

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
HARD_MAX_DOWNLOAD_BYTES = 512 * 1024 * 1024
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")


class _DownloadSizeLimitExceeded(ValueError):
    """Raised when a streaming web download exceeds its configured byte cap."""


def _validate_http_url(raw_url: Any) -> tuple[str | None, str | None]:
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


class _MarkdownHTMLParser(HTMLParser):
    """Converts HTML into readable Markdown preserving headings, links, lists, tables, and code."""

    _SKIP_TAGS = frozenset({"script", "style", "noscript", "svg", "head", "iframe"})
    _HEADINGS = {"h1": "#", "h2": "##", "h3": "###", "h4": "####", "h5": "#####", "h6": "######"}

    def __init__(self, *, base_url: str = "") -> None:
        super().__init__()
        self._base_url = base_url
        self._skip_depth = 0
        self._in_pre = False
        self._in_code = False
        self._in_table = False
        self._table_rows: list[list[str]] = []
        self._cur_row: list[str] | None = None
        self._cur_cell: list[str] | None = None
        self._cur_href: str | None = None
        self._cur_link_text: list[str] = []
        self.chunks: list[str] = []
        self.links: list[dict[str, str]] = []

    def _emit(self, text: str) -> None:
        if self._cur_cell is not None:
            self._cur_cell.append(text)
        else:
            self.chunks.append(text)

    def _resolve_url(self, href: str) -> str:
        if self._base_url and href and not href.startswith(("http://", "https://", "mailto:", "javascript:", "#")):
            return urllib.parse.urljoin(self._base_url, href)
        return href

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        attr_map = dict(attrs)
        if t in self._HEADINGS:
            self._emit(f"\n\n{self._HEADINGS[t]} ")
        elif t == "pre":
            self._in_pre = True
            self._emit("\n\n```\n")
        elif t == "code" and not self._in_pre:
            self._in_code = True
            self._emit("`")
        elif t == "li":
            self._emit("\n- ")
        elif t in ("p", "div", "section", "article", "blockquote", "header", "footer"):
            self._emit("\n")
        elif t == "br":
            self._emit("\n")
        elif t == "hr":
            self._emit("\n---\n")
        elif t == "table":
            self._in_table = True
            self._table_rows = []
        elif t == "tr" and self._in_table:
            self._cur_row = []
        elif t in ("th", "td") and self._cur_row is not None:
            self._cur_cell = []
        elif t == "a":
            href = (attr_map.get("href") or "").strip()
            if href and not href.startswith(("javascript:", "#")):
                resolved = self._resolve_url(href)
                self._cur_href = resolved
                self._cur_link_text = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth > 0:
            return
        if t == "pre" and self._in_pre:
            self._in_pre = False
            self._emit("\n```\n\n")
        elif t == "code" and self._in_code:
            self._in_code = False
            self._emit("`")
        elif t in self._HEADINGS:
            self._emit("\n")
        elif t in ("th", "td") and self._cur_cell is not None and self._cur_row is not None:
            cell_txt = " ".join("".join(self._cur_cell).split()).replace("|", "\\|").strip()
            self._cur_row.append(cell_txt)
            self._cur_cell = None
        elif t == "tr" and self._cur_row is not None:
            if any(c for c in self._cur_row):
                self._table_rows.append(self._cur_row)
            self._cur_row = None
        elif t == "table" and self._in_table:
            self._in_table = False
            if self._table_rows:
                cols = max(len(r) for r in self._table_rows)
                lines: list[str] = ["\n"]
                for i, row in enumerate(self._table_rows):
                    padded = row + [""] * (cols - len(row))
                    lines.append("| " + " | ".join(padded) + " |")
                    if i == 0:
                        lines.append("| " + " | ".join("---" for _ in range(cols)) + " |")
                lines.append("\n")
                self.chunks.append("\n".join(lines))
            self._table_rows = []
        elif t == "a" and self._cur_href is not None:
            txt = " ".join("".join(self._cur_link_text).split()).strip()
            href = self._cur_href
            self._cur_href = None
            self._cur_link_text = []
            if txt and href.startswith(("http://", "https://")):
                self.links.append({"text": txt[:120], "url": href})
                if not self._in_pre and self._cur_cell is None:
                    self._emit(f" ({href})" if txt.lower() == href.lower() else "")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._cur_href is not None:
            self._cur_link_text.append(data)
        self._emit(data)


def extract_readable_html(
    raw_html: str,
    *,
    max_chars: int = 24_000,
    base_url: str = "",
) -> tuple[str, list[dict[str, str]]]:
    parser = _MarkdownHTMLParser(base_url=base_url)
    parser.feed(raw_html)
    raw_text = html.unescape("".join(parser.chunks))
    out_lines: list[str] = []
    in_fence = False
    for ln in raw_text.splitlines():
        if ln.strip().startswith("```"):
            in_fence = not in_fence
            out_lines.append(ln.strip())
            continue
        if in_fence:
            out_lines.append(ln.rstrip())
        else:
            collapsed = " ".join(ln.split())
            if collapsed:
                out_lines.append(collapsed)
            elif out_lines and out_lines[-1] != "":
                out_lines.append("")
    cleaned = "\n".join(out_lines).strip()
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars].rstrip() + "\n... [truncated]"
    return cleaned, parser.links[:100]


def _is_ddg_challenge(status_code: int, body: str) -> bool:
    if status_code in (202, 403, 429):
        return True
    low = body[:4000].lower()
    return any(tok in low for tok in ("anomaly-modal", "challenge-form", "cc=botnet", "unusual traffic", "captcha"))


def _unwrap_ddg_url(raw_url: str) -> str:
    url = html.unescape(raw_url).strip()
    if "uddg=" in url:
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        if qs.get("uddg"):
            return qs["uddg"][0]
    return url


def _parse_ddg_html(raw_html: str, *, max_results: int = 8) -> list[dict[str, str]]:
    results: list[dict[str, str]] = []
    for match in re.finditer(
        r'<a[^>]+class="[^"]*(?:result__a|result-link)[^"]*"[^>]+href="([^"]+)"[^>]*>([\s\S]*?)</a>',
        raw_html,
        flags=re.IGNORECASE,
    ):
        raw_url = _unwrap_ddg_url(match.group(1))
        title = " ".join(re.sub(r"<[^>]+>", " ", html.unescape(match.group(2))).split()).strip()
        if not title or not raw_url.startswith(("http://", "https://")):
            continue
        tail = raw_html[match.end() : match.end() + 1400]
        snip_m = re.search(
            r'class="[^"]*(?:result__snippet|result-snippet)[^"]*"[^>]*>([\s\S]*?)</(?:a|div|span|td)>',
            tail,
            flags=re.IGNORECASE,
        )
        snippet = ""
        if snip_m:
            snippet = " ".join(re.sub(r"<[^>]+>", " ", html.unescape(snip_m.group(1))).split()).strip()
        results.append({"title": title[:200], "url": raw_url, "snippet": snippet[:360]})
        if len(results) >= max_results:
            break
    return results


def _parse_bing_html(raw_html: str, *, max_results: int = 8) -> list[dict[str, str]]:
    results: list[dict[str, str]] = []
    for block in re.findall(r'<li[^>]+class="[^"]*b_algo[^"]*"[^>]*>([\s\S]*?)</li>', raw_html, flags=re.IGNORECASE):
        link_m = re.search(r'<h2[^>]*>[\s\S]*?<a[^>]+href="([^"]+)"[^>]*>([\s\S]*?)</a>', block, flags=re.IGNORECASE)
        if not link_m:
            continue
        raw_url = html.unescape(link_m.group(1)).strip()
        title = " ".join(re.sub(r"<[^>]+>", " ", html.unescape(link_m.group(2))).split()).strip()
        if not title or not raw_url.startswith(("http://", "https://")):
            continue
        snip_m = re.search(r'<div[^>]+class="[^"]*b_caption[^"]*"[^>]*>[\s\S]*?<p[^>]*>([\s\S]*?)</p>', block, flags=re.IGNORECASE)
        snippet = ""
        if snip_m:
            snippet = " ".join(re.sub(r"<[^>]+>", " ", html.unescape(snip_m.group(1))).split()).strip()
        results.append({"title": title[:200], "url": raw_url, "snippet": snippet[:360]})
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

    items: list[dict[str, str]] = []
    engine_used = "duckduckgo_html"
    notes: list[str] = []
    headers = {"User-Agent": _UA, "Accept-Language": "en-US,en;q=0.9"}

    try:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True, headers=headers) as client:
            # 1) DuckDuckGo HTML
            try:
                resp = await client.post("https://html.duckduckgo.com/html/", data={"q": query})
                if _is_ddg_challenge(resp.status_code, resp.text):
                    notes.append(f"ddg_html challenge (HTTP {resp.status_code})")
                elif resp.status_code == 200:
                    items = _parse_ddg_html(resp.text, max_results=max_results)
            except Exception as exc:
                notes.append(f"ddg_html error: {exc}")

            # 2) DuckDuckGo Lite fallback
            if not items:
                try:
                    resp2 = await client.post("https://lite.duckduckgo.com/lite/", data={"q": query})
                    if _is_ddg_challenge(resp2.status_code, resp2.text):
                        notes.append(f"ddg_lite challenge (HTTP {resp2.status_code})")
                    elif resp2.status_code == 200:
                        items = _parse_ddg_html(resp2.text, max_results=max_results)
                        if items:
                            engine_used = "duckduckgo_lite"
                except Exception as exc:
                    notes.append(f"ddg_lite error: {exc}")

            # 3) Bing HTML fallback
            if not items:
                try:
                    resp3 = await client.get(
                        "https://www.bing.com/search",
                        params={"q": query, "count": str(max_results + 2)},
                    )
                    if resp3.status_code == 200 and not _is_ddg_challenge(resp3.status_code, resp3.text):
                        items = _parse_bing_html(resp3.text, max_results=max_results)
                        if items:
                            engine_used = "bing_html"
                    else:
                        notes.append(f"bing status {resp3.status_code}")
                except Exception as exc:
                    notes.append(f"bing error: {exc}")
    except Exception as exc:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Web search failed: {exc}"}), summary="web_search failed")

    payload: dict[str, Any] = {
        "ok": True,
        "query": query,
        "engine": engine_used if items else "none",
        "count": len(items),
        "results": items,
    }
    if notes and not items:
        payload["notes"] = notes
        payload["hint"] = "Search engines returned bot challenges; try browser_navigate/browser_inspect on a search URL or documentation site."
    return ToolResult(
        ok=True,
        output=json.dumps(payload, ensure_ascii=False),
        summary=f"web_search '{query[:40]}' ({len(items)} results via {payload['engine']})",
    )


async def _handle_web_fetch(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    url, url_err = _validate_http_url(args.get("url"))
    if url_err or not url:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": url_err or "Invalid url."}), summary="invalid url")
    try:
        max_chars = max(500, min(80_000, int(args.get("max_chars") or 24_000)))
    except (TypeError, ValueError):
        max_chars = 24_000
    extract_links = bool(args.get("extract_links", False))
    render_js = bool(args.get("render_js", False))

    if render_js:
        try:
            from core.tools.browser_playwright import get_playwright_controller

            pw = get_playwright_controller()
            await pw.navigate(url)
            res = await pw.get_page_text(max_chars=max_chars)
            payload: dict[str, Any] = {
                "ok": True,
                "status_code": 200,
                "url": res.get("url", url),
                "title": res.get("title", ""),
                "rendered_js": True,
                "text": res.get("text", ""),
            }
            if extract_links:
                payload["links"] = [
                    {"text": e.get("text", ""), "url": e["href"]}
                    for e in (res.get("elements") or [])
                    if e.get("href")
                ][:100]
            return ToolResult(
                ok=True,
                output=json.dumps(payload, ensure_ascii=False),
                summary=f"fetched (JS) ({len(payload['text'])} chars)",
            )
        except Exception as exc:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"web_fetch render_js failed: {exc}"}), summary="web_fetch JS failed")

    try:
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True, headers={"User-Agent": _UA}) as client:
            resp = await client.get(url)
            ctype = str(resp.headers.get("content-type", "")).lower()
            raw_text = resp.text
            if "html" in ctype or "<html" in raw_text[:400].lower():
                text, links = extract_readable_html(raw_text, max_chars=max_chars, base_url=str(resp.url))
            else:
                text = raw_text[:max_chars]
                links = []
            payload = {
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


def _resolve_browser_bridge(ctx: ToolContext) -> Any | None:
    bridge = getattr(ctx, "browser_bridge", None)
    if bridge is None and isinstance(ctx.loaded_plugins, dict):
        entry = ctx.loaded_plugins.get("sense.browser_bridge")
        bridge = getattr(entry, "instance", entry) if entry is not None else None
    if bridge is not None and hasattr(bridge, "send_rpc") and bool(getattr(bridge, "is_connected", False)):
        return bridge
    return None


async def _call_playwright_fallback(action: str, params: dict[str, Any]) -> ToolResult:
    from core.tools.browser_playwright import get_playwright_controller

    pw = get_playwright_controller()
    tab_id = params.get("tab_id")
    try:
        if action == "list_tabs":
            res = await pw.list_tabs()
        elif action == "open_tab":
            res = await pw.open_tab(str(params.get("url") or "about:blank"), active=bool(params.get("active", True)))
        elif action == "close_tab":
            res = await pw.close_tab(tab_id=tab_id)
        elif action == "focus_tab":
            res = await pw.focus_tab(int(tab_id or 0))
        elif action == "navigate":
            res = await pw.navigate(str(params.get("url") or "about:blank"), tab_id=tab_id, wait_for=params.get("wait_for"))
        elif action == "back":
            res = await pw.go_back(tab_id=tab_id)
        elif action == "forward":
            res = await pw.go_forward(tab_id=tab_id)
        elif action == "reload":
            res = await pw.reload(tab_id=tab_id)
        elif action == "read_page":
            res = await pw.get_page_text(tab_id=tab_id, max_chars=int(params.get("max_chars") or 16_000))
        elif action == "click":
            res = await pw.click(
                selector=params.get("selector"),
                kiri_id=params.get("kiri_id"),
                text=params.get("text"),
                tab_id=tab_id,
            )
        elif action == "hover":
            res = await pw.hover(
                selector=params.get("selector"),
                kiri_id=params.get("kiri_id"),
                text=params.get("text"),
                tab_id=tab_id,
            )
        elif action == "type":
            res = await pw.type_text(
                selector=params.get("selector"),
                text=str(params.get("text") or ""),
                kiri_id=params.get("kiri_id"),
                tab_id=tab_id,
                clear=bool(params.get("clear", True)),
                submit=bool(params.get("submit", False)),
            )
        elif action == "select":
            res = await pw.select_option(
                str(params.get("value") if params.get("value") is not None else params.get("text") or ""),
                kiri_id=params.get("kiri_id"),
                selector=params.get("selector"),
                tab_id=tab_id,
            )
        elif action == "press_key":
            res = await pw.press_key(
                str(params.get("key") or "Enter"),
                kiri_id=params.get("kiri_id"),
                selector=params.get("selector"),
                tab_id=tab_id,
            )
        elif action == "upload":
            raw_files = params.get("files") or []
            if isinstance(raw_files, str):
                raw_files = [raw_files]
            res = await pw.upload_files(
                list(raw_files),
                kiri_id=params.get("kiri_id"),
                selector=params.get("selector"),
                tab_id=tab_id,
            )
        elif action == "eval":
            res = await pw.eval_js(str(params.get("code") or ""), tab_id=tab_id)
        elif action == "scroll":
            res = await pw.scroll(dy=int(params.get("dy") or 600), dx=int(params.get("dx") or 0), tab_id=tab_id)
        elif action == "screenshot":
            res = await pw.screenshot(full_page=bool(params.get("full_page", False)), tab_id=tab_id)
            img_b64 = res.pop("image_b64", None)
            return ToolResult(ok=True, output=json.dumps(res, ensure_ascii=False), summary="browser.screenshot (playwright)", image_b64=img_b64)
        elif action == "wait":
            res = await pw.wait_for(selector=params.get("selector"), tab_id=tab_id, timeout_ms=int(params.get("timeout_ms") or 10_000))
        elif action == "console":
            res = await pw.get_console_errors(clear=bool(params.get("clear", False)), level=str(params.get("level") or "all"))
        elif action == "network":
            res = await pw.get_network_errors(clear=bool(params.get("clear", False)))
        else:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Unsupported browser action: {action}"}), summary=f"unsupported {action}")
        return ToolResult(ok=bool(res.get("ok", True)), output=json.dumps(res, ensure_ascii=False), summary=f"browser.{action} (playwright)")
    except Exception as exc:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc), "backend": "playwright"}), summary=f"playwright {action} failed")


_PLAYWRIGHT_ONLY_ACTIONS = frozenset({"console", "network", "upload", "hover", "back", "forward", "reload"})


async def _call_browser_rpc(
    ctx: ToolContext,
    action: str,
    params: dict[str, Any] | None = None,
    *,
    timeout_s: float = 18.0,
    backend: str = "auto",
) -> ToolResult:
    p = {k: v for k, v in (params or {}).items() if k != "backend"}
    mode = str(backend or (params or {}).get("backend") or "auto").strip().lower()

    if mode == "playwright":
        return await _call_playwright_fallback(action, p)

    bridge = _resolve_browser_bridge(ctx)
    if bridge is not None and (mode == "extension" or action not in _PLAYWRIGHT_ONLY_ACTIONS):
        try:
            res = await bridge.send_rpc(action, p, timeout_s=timeout_s)
            if isinstance(res, dict):
                ok = bool(res.get("ok", True))
                err_low = str(res.get("error", "")).lower()
                # Fall back to Playwright when extension doesn't support the action or isn't connected.
                if not ok and mode == "auto" and any(
                    tok in err_low for tok in ("not connected", "unknown action", "unsupported")
                ):
                    return await _call_playwright_fallback(action, p)
                img_b64 = res.pop("image_b64", None)
                res.setdefault("backend", "extension")
                return ToolResult(
                    ok=ok,
                    output=json.dumps(res, ensure_ascii=False),
                    summary=f"browser.{action} ({'ok' if ok else 'err'}, ext)",
                    image_b64=img_b64,
                )
        except Exception as exc:
            if mode == "extension":
                return ToolResult(
                    ok=False,
                    output=json.dumps({"ok": False, "error": f"Browser Bridge RPC failed: {exc}", "backend": "extension"}),
                    summary=f"browser.{action} ext err",
                )

    if mode == "extension":
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": "Browser Bridge extension is not connected.", "backend": "extension"}),
            summary="bridge disconnected",
        )
    return await _call_playwright_fallback(action, p)


def register_web_and_browser_tools(registry: ToolRegistry) -> None:
    """Register web lookup tools and consolidated live Chrome/Edge + Playwright browser tools."""
    registry.register(
        ToolSpec(
            name="web_search",
            description="Search the web quickly (DuckDuckGo HTML/Lite with Bing fallback) returning titles, URLs, and snippets.",
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "max_results": {"type": ["integer", "null"]},
                },
                "required": ["query"],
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
            description="Fetch a web page or API URL as clean Markdown (headings, tables, links, code). Set render_js=true for SPAs.",
            parameters={
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                    "max_chars": {"type": ["integer", "null"]},
                    "extract_links": {"type": ["boolean", "null"]},
                    "render_js": {"type": ["boolean", "null"]},
                },
                "required": ["url"],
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
            description="Stream-download a file from an HTTP/HTTPS URL directly to disk.",
            parameters={
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                    "save_path": {"type": "string"},
                    "max_bytes": {"type": ["integer", "null"]},
                },
                "required": ["url", "save_path"],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_web_download,
            mutating=True,
            worker_allowed=False,
            source="web",
        )
    )

    async def _launch_desktop_browser(browser_family: str, raw_url: str) -> ToolResult:
        import asyncio as _asyncio
        import os as _os
        import subprocess as _sp
        from core.tools.os_tools import resolve_desktop_app_executable

        url = str(raw_url or "").strip() or "about:blank"
        if url != "about:blank" and "://" not in url:
            cand_p = Path(_os.path.expandvars(_os.path.expanduser(url))).resolve(strict=False)
            if cand_p.exists():
                url = cand_p.as_uri()
        fam = str(browser_family or "").strip().lower()
        if fam == "system":
            try:
                _os.startfile(url)  # type: ignore[attr-defined]
                return ToolResult(ok=True, output=json.dumps({"ok": True, "browser": "system", "url": url}), summary=f"opened {url} in system browser")
            except Exception as exc:
                return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary=f"system browser launch failed: {exc}")
        exe = resolve_desktop_app_executable(fam)
        if exe is None:
            return ToolResult(
                ok=False,
                output=json.dumps({"ok": False, "error": f"BROWSER_NOT_INSTALLED: Could not locate {fam} executable on disk."}),
                summary=f"{fam} not installed",
            )
        try:
            proc = await _asyncio.to_thread(_sp.Popen, [str(exe), url])
            return ToolResult(
                ok=True,
                output=json.dumps({"ok": True, "browser": fam, "executable": str(exe), "pid": proc.pid, "url": url}),
                summary=f"opened {url} in {fam}",
            )
        except Exception as exc:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary=f"{fam} launch failed: {exc}")

    # ── Consolidated 4 LLM-visible browser tools ──────────────────────────────
    async def _browser_tabs(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        action = str(args.get("action") or "list").strip().lower()
        backend = str(args.get("backend") or "auto")
        browser_fam = str(args.get("browser") or "auto").strip().lower()
        if action == "open":
            if browser_fam in ("chrome", "edge", "brave", "firefox", "system"):
                return await _launch_desktop_browser(browser_fam, str(args.get("url") or "about:blank"))
            return await _call_browser_rpc(ctx, "open_tab", {"url": str(args.get("url") or "about:blank"), "active": bool(args.get("active", True))}, backend=backend)
        if action == "close":
            return await _call_browser_rpc(ctx, "close_tab", {"tab_id": args.get("tab_id")}, backend=backend)
        if action == "focus":
            return await _call_browser_rpc(ctx, "focus_tab", {"tab_id": args.get("tab_id")}, backend=backend)
        return await _call_browser_rpc(ctx, "list_tabs", {}, backend=backend)

    async def _browser_navigate(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        action = str(args.get("action") or "goto").strip().lower()
        backend = str(args.get("backend") or "auto")
        browser_fam = str(args.get("browser") or "auto").strip().lower()
        tab_id = args.get("tab_id")
        if action in ("back", "forward", "reload"):
            return await _call_browser_rpc(ctx, action, {"tab_id": tab_id}, backend=backend)
        if browser_fam in ("chrome", "edge", "brave", "firefox", "system"):
            return await _launch_desktop_browser(browser_fam, str(args.get("url") or ""))
        return await _call_browser_rpc(
            ctx,
            "navigate",
            {"tab_id": tab_id, "url": str(args.get("url") or ""), "wait_for": args.get("wait_for")},
            backend=backend,
        )

    async def _browser_inspect(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        mode = str(args.get("mode") or "dom").strip().lower()
        backend = str(args.get("backend") or "auto")
        tab_id = args.get("tab_id")
        if mode == "screenshot":
            return await _call_browser_rpc(ctx, "screenshot", {"tab_id": tab_id, "full_page": bool(args.get("full_page", False))}, backend=backend)
        if mode == "console":
            return await _call_browser_rpc(ctx, "console", {"clear": bool(args.get("clear", False)), "level": str(args.get("level") or "all")}, backend="playwright" if backend == "auto" else backend)
        if mode == "network":
            return await _call_browser_rpc(ctx, "network", {"clear": bool(args.get("clear", False))}, backend="playwright" if backend == "auto" else backend)
        if mode == "wait":
            return await _call_browser_rpc(ctx, "wait", {"tab_id": tab_id, "selector": args.get("selector"), "timeout_ms": int(args.get("timeout_ms") or 10_000)}, backend=backend)
        return await _call_browser_rpc(ctx, "read_page", {"tab_id": tab_id, "max_chars": int(args.get("max_chars") or 16_000)}, backend=backend)

    async def _browser_act(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        action = str(args.get("action") or "").strip().lower()
        backend = str(args.get("backend") or "auto")
        if action not in ("click", "type", "select", "press", "press_key", "hover", "scroll", "eval", "upload"):
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Unknown browser_act action: {action}"}), summary="invalid action")
        rpc_action = "press_key" if action == "press" else action
        params = dict(args)
        params.pop("action", None)
        return await _call_browser_rpc(ctx, rpc_action, params, backend=backend)

    registry.register(
        ToolSpec(
            name="browser_tabs",
            description="List, open, focus, or close browser tabs. Set browser='chrome' (or 'edge'/'brave'/'firefox'/'system') whenever the user names a specific desktop browser; 'playwright' uses Playwright's bundled Chromium.",
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["list", "open", "close", "focus"]},
                    "tab_id": {"type": ["integer", "null"]},
                    "url": {"type": ["string", "null"]},
                    "active": {"type": ["boolean", "null"]},
                    "browser": {"type": ["string", "null"], "enum": ["auto", "chrome", "edge", "brave", "firefox", "system", "playwright", None]},
                    "backend": {"type": ["string", "null"], "enum": ["auto", "extension", "playwright", None]},
                },
                "required": ["action"],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_browser_tabs,
            mutating=True,
            worker_allowed=False,
            source="browser",
        )
    )
    registry.register(
        ToolSpec(
            name="browser_navigate",
            description="Navigate a browser tab to a URL or local HTML file, or go back/forward/reload. Set browser='chrome' (or 'edge'/'brave'/'firefox'/'system') whenever the user names a specific desktop browser; 'playwright' uses Playwright's bundled Chromium.",
            parameters={
                "type": "object",
                "properties": {
                    "url": {"type": ["string", "null"]},
                    "action": {"type": ["string", "null"], "enum": ["goto", "back", "forward", "reload", None]},
                    "tab_id": {"type": ["integer", "null"]},
                    "wait_for": {"type": ["string", "null"], "description": "Optional CSS selector or networkidle/load"},
                    "browser": {"type": ["string", "null"], "enum": ["auto", "chrome", "edge", "brave", "firefox", "system", "playwright", None]},
                    "backend": {"type": ["string", "null"], "enum": ["auto", "extension", "playwright", None]},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_browser_navigate,
            mutating=True,
            worker_allowed=False,
            source="browser",
        )
    )
    registry.register(
        ToolSpec(
            name="browser_inspect",
            description="Inspect a browser tab: 'dom' (text + numbered [kiri_id] interactive elements), 'screenshot', 'console' errors/logs, 'network' failed HTTP requests, or 'wait'.",
            parameters={
                "type": "object",
                "properties": {
                    "mode": {"type": "string", "enum": ["dom", "screenshot", "console", "network", "wait"]},
                    "tab_id": {"type": ["integer", "null"]},
                    "max_chars": {"type": ["integer", "null"]},
                    "full_page": {"type": ["boolean", "null"]},
                    "selector": {"type": ["string", "null"]},
                    "timeout_ms": {"type": ["integer", "null"]},
                    "level": {"type": ["string", "null"], "enum": ["all", "warning", "error", None]},
                    "clear": {"type": ["boolean", "null"]},
                    "backend": {"type": ["string", "null"], "enum": ["auto", "extension", "playwright", None]},
                },
                "required": ["mode"],
            },
            tier=ToolTier.READ_ONLY,
            handler=_browser_inspect,
            mutating=False,
            worker_allowed=False,
            source="browser",
        )
    )
    registry.register(
        ToolSpec(
            name="browser_act",
            description="Act inside a browser tab: click, type, select, press (key), hover, scroll, eval (JavaScript), or upload files.",
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["click", "type", "select", "press", "hover", "scroll", "eval", "upload"]},
                    "tab_id": {"type": ["integer", "null"]},
                    "kiri_id": {"type": ["integer", "null"]},
                    "selector": {"type": ["string", "null"]},
                    "text": {"type": ["string", "null"]},
                    "value": {"type": ["string", "null"]},
                    "key": {"type": ["string", "null"]},
                    "submit": {"type": ["boolean", "null"]},
                    "clear": {"type": ["boolean", "null"]},
                    "dx": {"type": ["integer", "null"]},
                    "dy": {"type": ["integer", "null"]},
                    "code": {"type": ["string", "null"]},
                    "files": {"type": ["array", "null"], "items": {"type": "string"}},
                    "backend": {"type": ["string", "null"], "enum": ["auto", "extension", "playwright", None]},
                },
                "required": ["action"],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_browser_act,
            mutating=True,
            worker_allowed=False,
            source="browser",
        )
    )

    # ── Backward-compatible hidden aliases ────────────────────────────────────
    async def _list_tabs(_args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return await _call_browser_rpc(ctx, "list_tabs", {})

    async def _open_tab(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return await _call_browser_rpc(ctx, "open_tab", {"url": str(args.get("url") or ""), "active": bool(args.get("active", True))})

    async def _close_tab(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return await _call_browser_rpc(ctx, "close_tab", {"tab_id": args.get("tab_id")})

    async def _focus_tab(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return await _call_browser_rpc(ctx, "focus_tab", {"tab_id": args.get("tab_id")})

    async def _read_page(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return await _call_browser_rpc(ctx, "read_page", {"tab_id": args.get("tab_id"), "max_chars": int(args.get("max_chars") or 16_000)})

    async def _click(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return await _call_browser_rpc(ctx, "click", {"tab_id": args.get("tab_id"), "kiri_id": args.get("kiri_id"), "selector": args.get("selector"), "text": args.get("text")})

    async def _type(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return await _call_browser_rpc(ctx, "type", {"tab_id": args.get("tab_id"), "kiri_id": args.get("kiri_id"), "selector": args.get("selector"), "text": str(args.get("text") or ""), "submit": bool(args.get("submit", False))})

    async def _eval(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return await _call_browser_rpc(ctx, "eval", {"tab_id": args.get("tab_id"), "code": str(args.get("code") or "")})

    async def _scroll(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return await _call_browser_rpc(ctx, "scroll", {"tab_id": args.get("tab_id"), "dx": int(args.get("dx") or 0), "dy": int(args.get("dy") or 600)})

    async def _screenshot(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return await _call_browser_rpc(ctx, "screenshot", {"tab_id": args.get("tab_id"), "full_page": bool(args.get("full_page", False))})

    async def _wait(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return await _call_browser_rpc(ctx, "wait", {"tab_id": args.get("tab_id"), "selector": args.get("selector"), "timeout_ms": int(args.get("timeout_ms") or 10_000)})

    for alias_name, fn, tier, mut in (
        ("browser_list_tabs", _list_tabs, ToolTier.READ_ONLY, False),
        ("browser_open_tab", _open_tab, ToolTier.SAFE_WRITE, True),
        ("browser_close_tab", _close_tab, ToolTier.SAFE_WRITE, True),
        ("browser_focus_tab", _focus_tab, ToolTier.SAFE_WRITE, True),
        ("browser_read_page", _read_page, ToolTier.READ_ONLY, False),
        ("browser_click", _click, ToolTier.SAFE_WRITE, True),
        ("browser_type", _type, ToolTier.SAFE_WRITE, True),
        ("browser_eval", _eval, ToolTier.SAFE_WRITE, True),
        ("browser_scroll", _scroll, ToolTier.SAFE_WRITE, True),
        ("browser_screenshot", _screenshot, ToolTier.READ_ONLY, False),
        ("browser_wait", _wait, ToolTier.READ_ONLY, False),
    ):
        registry.register(
            ToolSpec(
                name=alias_name,
                description=f"Legacy alias for {alias_name}.",
                parameters={"type": "object", "properties": {}},
                tier=tier,
                handler=fn,
                mutating=mut,
                worker_allowed=False,
                source="browser",
                hidden_from_llm=True,
            )
        )
