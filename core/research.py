from __future__ import annotations

from collections import deque
import asyncio
import html
import json
import logging
import re
import time
import urllib.parse
import uuid
from typing import Any, Awaitable, Callable

from core.bus import Event, Priority
from core.tools.artifact_tools import emit_artifact_to_context, get_artifact_store
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

logger = logging.getLogger(__name__)

SearchFn = Callable[[str, int], Awaitable[list[dict[str, Any]]]]
FetchFn = Callable[[str, int], Awaitable[dict[str, Any]]]
ProgressFn = Callable[[dict[str, Any]], Any]
ArtifactFn = Callable[[dict[str, Any]], Any]


def _canonicalize_url(raw_url: str) -> str:
    url = str(raw_url or "").strip()
    if not url:
        return ""
    try:
        parsed = urllib.parse.urlsplit(url)
        scheme = parsed.scheme.lower()
        netloc = parsed.netloc.lower()
        if netloc.startswith("www."):
            netloc = netloc[4:]
        path = parsed.path.rstrip("/") or "/"
        # Strip tracking query params while preserving meaningful ones
        qs = [
            (k, v)
            for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=False)
            if not k.lower().startswith(("utm_", "fbclid", "gclid", "mc_", "ref"))
        ]
        query = urllib.parse.urlencode(sorted(qs))
        return urllib.parse.urlunsplit((scheme, netloc, path, query, ""))
    except Exception:
        return url


def _extract_domain(url: str) -> str:
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
        return host[4:] if host.startswith("www.") else host
    except Exception:
        return ""


def _tokenize(text: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9]{2,}", str(text or "").lower()) if len(t) >= 2}


def _heuristic_sub_queries(query: str, *, depth: str) -> list[str]:
    clean = " ".join(str(query or "").split()).strip()
    if not clean:
        return []
    candidates = [
        clean,
        f"{clean} architecture overview comparison",
        f"{clean} benchmarks performance evaluation",
        f"{clean} best practices limitations tradeoffs",
        f"{clean} official documentation guide",
        f"{clean} latest developments 2025 2026",
    ]
    target_n = 5 if str(depth or "standard").strip().lower() == "deep" else 3
    seen: set[str] = set()
    out: list[str] = []
    for q in candidates:
        k = q.lower()
        if k not in seen:
            seen.add(k)
            out.append(q)
        if len(out) >= target_n:
            break
    return out


async def _default_search(query: str, max_results: int = 8) -> list[dict[str, Any]]:
    from core.tools.web_tools import _handle_web_search

    res = await _handle_web_search({"query": query, "max_results": max_results}, ToolContext())
    if not res.ok:
        return []
    try:
        data = json.loads(res.output)
        items = data.get("results") or []
        return [dict(item) for item in items if isinstance(item, dict) and item.get("url")]
    except Exception:
        return []


async def _default_fetch(url: str, max_chars: int = 8000) -> dict[str, Any]:
    from core.tools.web_tools import _handle_web_fetch

    res = await _handle_web_fetch({"url": url, "max_chars": max_chars, "extract_links": False}, ToolContext())
    try:
        data = json.loads(res.output)
    except Exception:
        return {"ok": False, "url": url, "text": ""}
    if not isinstance(data, dict):
        return {"ok": False, "url": url, "text": ""}
    data.setdefault("url", url)
    return data


def _extract_snippet_paragraphs(text: str, query_tokens: set[str], *, max_chars: int = 1800) -> str:
    raw = str(text or "").strip()
    if not raw:
        return ""
    blocks = [b.strip() for b in re.split(r"\n{2,}", raw) if len(b.strip()) >= 30]
    if not blocks:
        return raw[:max_chars]
    scored: list[tuple[float, int, str]] = []
    for idx, blk in enumerate(blocks[:40]):
        toks = _tokenize(blk)
        overlap = len(toks & query_tokens)
        score = overlap * 2.0 + (1.0 / (1.0 + idx * 0.15))
        scored.append((score, idx, blk))
    scored.sort(key=lambda item: item[0], reverse=True)
    chosen = sorted(scored[:6], key=lambda item: item[1])
    joined = "\n\n".join(b for _, _, b in chosen)
    return joined[:max_chars]


def _build_heuristic_synthesis(query: str, sources: list[dict[str, Any]]) -> dict[str, Any]:
    if not sources:
        return {
            "executive_summary": f"No live sources could be retrieved for '{query}'. Try refining the query or checking network access.",
            "key_findings": [],
            "comparison_table": {"headers": ["Source", "Domain", "Highlight"], "rows": []},
            "recommendations": ["Broaden search terms or specify concrete frameworks/topics to compare."],
        }

    top_cites = " ".join(f"[{s['index']}]" for s in sources[: min(4, len(sources))])
    summary = (
        f"Synthesized {len(sources)} diverse sources investigating '{query}' {top_cites}. "
        f"Coverage spans {len({s['domain'] for s in sources if s.get('domain')})} distinct domains, "
        f"highlighting core capabilities, architectural tradeoffs, and practical evidence."
    )
    findings: list[dict[str, Any]] = []
    comp_rows: list[list[str]] = []
    for s in sources[:6]:
        excerpt = str(s.get("excerpt") or s.get("snippet") or "").strip()
        first_sent = re.split(r"(?<=[.!?])\s+", excerpt)[0][:260] if excerpt else s.get("title", "")
        findings.append(
            {
                "title": str(s.get("title") or s.get("domain") or f"Source {s['index']}")[:110],
                "detail": f"{first_sent} [{s['index']}]",
                "citations": [s["index"]],
            }
        )
        comp_rows.append(
            [
                f"[{s['index']}] {str(s.get('title') or '')[:55]}",
                str(s.get("domain") or "web"),
                first_sent[:140],
            ]
        )

    return {
        "executive_summary": summary,
        "key_findings": findings,
        "comparison_table": {
            "headers": ["Source", "Domain", "Key Takeaway"],
            "rows": comp_rows,
        },
        "recommendations": [
            f"Verify critical numbers directly against primary sources {top_cites}.",
            "Run a deep follow-up query if you want deeper code-level benchmarks or pricing comparisons.",
        ],
    }


def _render_markdown_report(query: str, synthesis: dict[str, Any], sources: list[dict[str, Any]]) -> str:
    lines: list[str] = [f"# Deep Research: {query}", ""]
    exec_sum = str(synthesis.get("executive_summary") or "").strip()
    if exec_sum:
        lines.extend(["## Executive Summary", "", exec_sum, ""])

    findings = synthesis.get("key_findings") or []
    if findings:
        lines.extend(["## Key Findings", ""])
        for item in findings:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "Finding").strip()
            detail = str(item.get("detail") or "").strip()
            cites = [int(c) for c in (item.get("citations") or []) if isinstance(c, int) or str(c).isdigit()]
            cite_str = "".join(f" [{c}]" for c in cites if f"[{c}]" not in detail)
            lines.append(f"- **{title}**: {detail}{cite_str}")
        lines.append("")

    table = synthesis.get("comparison_table")
    if isinstance(table, dict) and table.get("headers") and table.get("rows"):
        headers = [str(h) for h in table["headers"]]
        lines.extend(["## Comparison Matrix", ""])
        lines.append("| " + " | ".join(headers) + " |")
        lines.append("| " + " | ".join("---" for _ in headers) + " |")
        for row in table["rows"]:
            if isinstance(row, (list, tuple)):
                cells = [str(c).replace("|", "\\|").replace("\n", " ") for c in row]
                padded = cells + [""] * max(0, len(headers) - len(cells))
                lines.append("| " + " | ".join(padded[: len(headers)]) + " |")
        lines.append("")

    recs = synthesis.get("recommendations") or []
    if recs:
        lines.extend(["## Recommendations & Next Steps", ""])
        for r in recs:
            lines.append(f"- {str(r).strip()}")
        lines.append("")

    lines.extend(["## Sources", ""])
    for s in sources:
        lines.append(f"[{s['index']}] **{s['title']}** ({s['domain']}) — {s['url']}")
    return "\n".join(lines).strip()


def _linkify_citations_html(text: str, max_idx: int) -> str:
    escaped = html.escape(str(text or ""))

    def _repl(m: re.Match[str]) -> str:
        idx = int(m.group(1))
        if 1 <= idx <= max_idx:
            return f'<a class="cite-pill" href="#source-{idx}" onclick="highlightSource({idx})">[{idx}]</a>'
        return m.group(0)

    return re.sub(r"\[(\d{1,3})\]", _repl, escaped)


def _render_html_report(
    query: str,
    depth: str,
    sub_queries: list[str],
    synthesis: dict[str, Any],
    sources: list[dict[str, Any]],
) -> str:
    max_idx = len(sources)
    safe_q = html.escape(query)
    exec_html = _linkify_citations_html(str(synthesis.get("executive_summary") or ""), max_idx)

    finding_cards: list[str] = []
    for item in synthesis.get("key_findings") or []:
        if not isinstance(item, dict):
            continue
        t = html.escape(str(item.get("title") or "Finding"))
        d = _linkify_citations_html(str(item.get("detail") or ""), max_idx)
        cites = [int(c) for c in (item.get("citations") or []) if isinstance(c, int) or str(c).isdigit()]
        pills = "".join(
            f'<a class="cite-pill" href="#source-{c}" onclick="highlightSource({c})">[{c}]</a>'
            for c in cites
            if 1 <= c <= max_idx and f"#source-{c}" not in d
        )
        finding_cards.append(
            f'<div class="card finding"><h3>{t}</h3><p>{d} {pills}</p></div>'
        )

    table_html = ""
    table = synthesis.get("comparison_table")
    if isinstance(table, dict) and table.get("headers") and table.get("rows"):
        ths = "".join(f"<th>{html.escape(str(h))}</th>" for h in table["headers"])
        trs: list[str] = []
        for row in table["rows"]:
            if isinstance(row, (list, tuple)):
                tds = "".join(f"<td>{_linkify_citations_html(str(c), max_idx)}</td>" for c in row)
                trs.append(f"<tr>{tds}</tr>")
        table_html = (
            '<section class="block"><h2>Comparison Matrix</h2>'
            f'<div class="table-wrap"><table><thead><tr>{ths}</tr></thead><tbody>{"".join(trs)}</tbody></table></div>'
            "</section>"
        )

    rec_items = "".join(
        f"<li>{_linkify_citations_html(str(r), max_idx)}</li>"
        for r in (synthesis.get("recommendations") or [])
        if str(r).strip()
    )
    recs_html = f'<section class="block"><h2>Recommendations</h2><ul class="recs">{rec_items}</ul></section>' if rec_items else ""

    source_cards: list[str] = []
    for s in sources:
        idx = int(s["index"])
        s_title = html.escape(str(s.get("title") or f"Source {idx}"))
        s_dom = html.escape(str(s.get("domain") or "web"))
        s_url = html.escape(str(s.get("url") or "#"), quote=True)
        s_snip = html.escape(str(s.get("snippet") or s.get("excerpt") or "")[:240])
        source_cards.append(
            f'<article class="card source-card" id="source-{idx}">'
            f'<div class="src-head"><span class="badge">[{idx}]</span>'
            f'<a href="{s_url}" target="_blank" rel="noopener noreferrer">{s_title}</a>'
            f'<span class="domain">{s_dom}</span></div>'
            f'<p class="src-snip">{s_snip}</p>'
            f"</article>"
        )

    query_chips = "".join(f'<span class="chip">{html.escape(q)}</span>' for q in sub_queries)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>Kiri Deep Research — {safe_q}</title>
<style>
  :root {{
    --bg:#090A0F; --panel:#12141F; --panel2:#181B29; --border:rgba(255,255,255,0.09);
    --text:#F3F4F6; --muted:#9CA3AF; --accent:#7C6CFF; --accent2:#10B981;
  }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; padding:24px; background:var(--bg); color:var(--text); font-family:'Segoe UI',Inter,system-ui,sans-serif; line-height:1.55; }}
  .wrap {{ max-width:980px; margin:0 auto; }}
  header {{ background:linear-gradient(135deg,rgba(124,108,255,.18),rgba(16,185,129,.08)); border:1px solid var(--border); border-radius:16px; padding:22px 24px; margin-bottom:20px; }}
  .eyebrow {{ font-size:11px; letter-spacing:.12em; text-transform:uppercase; color:var(--accent); font-weight:700; }}
  h1 {{ margin:6px 0 10px; font-size:24px; }}
  h2 {{ font-size:16px; margin:0 0 12px; color:#E5E7EB; letter-spacing:.02em; }}
  h3 {{ font-size:14px; margin:0 0 6px; color:#F9FAFB; }}
  .meta {{ display:flex; flex-wrap:wrap; gap:8px; margin-top:10px; }}
  .chip {{ font-size:11px; padding:3px 9px; border-radius:999px; background:rgba(255,255,255,.06); border:1px solid var(--border); color:var(--muted); }}
  .block {{ margin-bottom:22px; }}
  .summary {{ background:var(--panel); border:1px solid var(--border); border-left:3px solid var(--accent); border-radius:12px; padding:16px 18px; font-size:14.5px; }}
  .grid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(280px,1fr)); gap:12px; }}
  .card {{ background:var(--panel); border:1px solid var(--border); border-radius:12px; padding:14px 16px; transition:border-color .2s,box-shadow .2s; }}
  .card p {{ margin:0; font-size:13.5px; color:#D1D5DB; }}
  .cite-pill {{ display:inline-block; padding:1px 6px; margin:0 2px; border-radius:6px; font-size:11px; font-weight:600; color:#C4B5FD; background:rgba(124,108,255,.2); text-decoration:none; }}
  .cite-pill:hover {{ background:rgba(124,108,255,.38); color:#fff; }}
  .table-wrap {{ overflow-x:auto; border:1px solid var(--border); border-radius:12px; background:var(--panel); }}
  table {{ width:100%; border-collapse:collapse; font-size:13px; }}
  th, td {{ text-align:left; padding:10px 12px; border-bottom:1px solid var(--border); vertical-align:top; }}
  th {{ background:var(--panel2); color:#E5E7EB; font-weight:600; }}
  .recs {{ margin:0; padding-left:20px; color:#D1D5DB; font-size:13.5px; }}
  .recs li {{ margin-bottom:6px; }}
  .src-head {{ display:flex; align-items:center; gap:8px; flex-wrap:wrap; margin-bottom:6px; }}
  .src-head a {{ color:#A5B4FC; text-decoration:none; font-weight:600; font-size:13.5px; }}
  .src-head a:hover {{ text-decoration:underline; }}
  .badge {{ font-size:11px; font-weight:700; color:#10B981; background:rgba(16,185,129,.15); padding:2px 7px; border-radius:6px; }}
  .domain {{ margin-left:auto; font-size:11px; color:var(--muted); }}
  .src-snip {{ font-size:12.5px; color:var(--muted); }}
  .source-card.flash {{ border-color:var(--accent); box-shadow:0 0 0 2px rgba(124,108,255,.35); }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="eyebrow">Kiri Deep Research &middot; {html.escape(depth.upper())} &middot; {len(sources)} Sources</div>
    <h1>{safe_q}</h1>
    <div class="meta">{query_chips}</div>
  </header>
  <section class="block">
    <h2>Executive Summary</h2>
    <div class="summary">{exec_html}</div>
  </section>
  <section class="block">
    <h2>Key Findings</h2>
    <div class="grid">{"".join(finding_cards)}</div>
  </section>
  {table_html}
  {recs_html}
  <section class="block">
    <h2>Sources ({len(sources)})</h2>
    <div class="grid">{"".join(source_cards)}</div>
  </section>
</div>
<script>
function highlightSource(idx) {{
  document.querySelectorAll('.source-card.flash').forEach(el => el.classList.remove('flash'));
  const el = document.getElementById('source-' + idx);
  if (el) {{
    el.classList.add('flash');
    el.scrollIntoView({{ behavior: 'smooth', block: 'center' }});
  }}
}}
</script>
</body>
</html>"""


class DeepResearchEngine:
    """Multi-stage async Deep Research pipeline with parallel search, concurrent fetch, and interactive HTML artifacts."""

    def __init__(self, *, max_concurrency: int = 6) -> None:
        self._max_concurrency = max(1, min(16, int(max_concurrency)))
        self._brief_queue: deque[dict[str, Any]] = deque(maxlen=64)
        self._brief_history: dict[str, dict[str, Any]] = {}
        self._brief_by_fingerprint: dict[str, str] = {}

    def enqueue_research_brief(
        self,
        query: str,
        *,
        source: str = "browser_bridge_research_synapse",
        reason: str = "",
        depth: str = "standard",
        max_sources: int = 6,
        priority: str = "key2_background",
        fingerprint: str = "",
        context: dict[str, Any] | None = None,
        bus: Any = None,
        thread_id: str = "default",
        auto_run: bool = False,
        brain: Any = None,
        search_fn: SearchFn | None = None,
        fetch_fn: FetchFn | None = None,
        on_artifact: ArtifactFn | None = None,
    ) -> dict[str, Any]:
        """Queue a Key-2 background research brief with fingerprint deduplication."""
        clean_q = " ".join(str(query or "").split()).strip()
        if not clean_q:
            return {"ok": False, "queued": False, "error": "Research brief query must not be empty."}
        eff_depth = "deep" if str(depth or "standard").strip().lower() == "deep" else "standard"
        fp = str(fingerprint or "").strip().lower() or " ".join(sorted(_tokenize(clean_q))[:6]) or clean_q.lower()[:80]
        prev_id = self._brief_by_fingerprint.get(fp)
        existing = self._brief_history.get(prev_id) if prev_id else None
        if existing is not None and existing.get("status") in ("queued", "running"):
            return {"ok": True, "queued": False, "deduplicated": True, "queue_depth": len(self._brief_queue), "brief": dict(existing)}

        record: dict[str, Any] = {
            "brief_id": f"brief_{uuid.uuid4().hex[:10]}", "query": clean_q,
            "source": str(source or "browser_bridge_research_synapse"), "reason": str(reason or "").strip(),
            "depth": eff_depth, "max_sources": max(2, min(20, int(max_sources or 6))),
            "priority": str(priority or "key2_background"), "fingerprint": fp,
            "context": dict(context or {}), "thread_id": str(thread_id or "default"),
            "status": "queued", "queued_at": time.time(), "result_artifact_id": "",
        }
        self._brief_queue.append(record)
        self._brief_history[record["brief_id"]] = record
        self._brief_by_fingerprint[fp] = record["brief_id"]
        if bus is not None and hasattr(bus, "emit_nowait"):
            try:
                bus.emit_nowait(Event(topic="research.brief.queued", payload=dict(record), source="deep_research", priority=Priority.NORMAL))
            except Exception:
                logger.debug("Failed to emit research.brief.queued", exc_info=True)
        if auto_run:
            try:
                asyncio.get_running_loop().create_task(
                    self.process_next_brief(brain=brain, search_fn=search_fn, fetch_fn=fetch_fn, on_artifact=on_artifact, bus=bus)
                )
            except RuntimeError:
                pass
        return {"ok": True, "queued": True, "deduplicated": False, "queue_depth": len(self._brief_queue), "brief": dict(record)}

    async def process_next_brief(
        self,
        *,
        brain: Any = None,
        search_fn: SearchFn | None = None,
        fetch_fn: FetchFn | None = None,
        on_artifact: ArtifactFn | None = None,
        bus: Any = None,
    ) -> dict[str, Any] | None:
        """Pop and execute the oldest queued background research brief."""
        if not self._brief_queue:
            return None
        brief = self._brief_queue.popleft()
        brief["status"] = "running"
        res = await self.run_research(
            brief["query"], depth=brief["depth"], max_sources=brief["max_sources"],
            brain=brain, search_fn=search_fn, fetch_fn=fetch_fn,
            on_artifact=on_artifact, bus=bus, thread_id=brief["thread_id"],
        )
        ok = bool(res.get("ok"))
        brief["status"] = "completed" if ok else "failed"
        brief["result_artifact_id"] = str(res.get("artifact_id") or "")
        brief["completed_at"] = time.time()
        if bus is not None and hasattr(bus, "emit_nowait"):
            try:
                bus.emit_nowait(Event(
                    topic="research.brief.completed",
                    payload={"brief_id": brief["brief_id"], "query": brief["query"], "status": brief["status"],
                             "ok": ok, "artifact_id": brief["result_artifact_id"], "source_count": int(res.get("source_count") or 0)},
                    source="deep_research", priority=Priority.NORMAL,
                ))
            except Exception:
                logger.debug("Failed to emit research.brief.completed", exc_info=True)
        return {"ok": ok, "brief": dict(brief), "research": res}

    async def _emit_progress(
        self,
        stage: str,
        message: str,
        *,
        pct: int,
        extra: dict[str, Any] | None = None,
        on_progress: ProgressFn | None = None,
        bus: Any = None,
    ) -> None:
        payload: dict[str, Any] = {"stage": stage, "message": message, "pct": int(pct)}
        if extra:
            payload.update(extra)
        if callable(on_progress):
            try:
                res = on_progress(payload)
                if asyncio.iscoroutine(res):
                    await res
            except Exception:
                pass
        if bus is not None and hasattr(bus, "emit_nowait"):
            try:
                bus.emit_nowait(
                    Event(
                        topic="research.progress",
                        payload=payload,
                        source="deep_research",
                        priority=Priority.NORMAL,
                    )
                )
            except Exception:
                pass

    async def _plan_sub_queries(self, query: str, *, depth: str, brain: Any = None) -> list[str]:
        target_min = 5 if depth == "deep" else 3
        target_max = 6 if depth == "deep" else 4
        if brain is not None and hasattr(brain, "call_structured_json"):
            try:
                resp = await brain.call_structured_json(
                    [
                        {
                            "role": "system",
                            "content": (
                                "You are a research query planner. Return JSON: "
                                '{"sub_queries": ["q1", "q2", ...]}. '
                                f"Generate {target_min} to {target_max} complementary, non-redundant web search queries."
                            ),
                        },
                        {"role": "user", "content": f"Research topic: {query}\nDepth: {depth}"},
                    ],
                    max_tokens=400,
                    timeout_s=20.0,
                    model_tier="fast",
                )
                data = resp.get("data") if isinstance(resp, dict) else resp
                raw_qs = data.get("sub_queries") if isinstance(data, dict) else None
                if isinstance(raw_qs, list):
                    cleaned = [str(q).strip() for q in raw_qs if str(q).strip()]
                    if len(cleaned) >= 2:
                        return cleaned[:target_max]
            except Exception as exc:
                logger.debug("Brain sub-query planning fallback: %s", exc)
        return _heuristic_sub_queries(query, depth=depth)

    async def _synthesize(
        self,
        query: str,
        sources: list[dict[str, Any]],
        *,
        depth: str,
        brain: Any = None,
    ) -> dict[str, Any]:
        if brain is not None and hasattr(brain, "call_structured_json") and sources:
            corpus_lines: list[str] = []
            for s in sources:
                corpus_lines.append(
                    f"[{s['index']}] {s['title']} ({s['domain']}) — {s['url']}\n"
                    f"{str(s.get('excerpt') or s.get('snippet') or '')[:1400]}\n"
                )
            corpus = "\n".join(corpus_lines)[:26_000]
            try:
                resp = await brain.call_structured_json(
                    [
                        {
                            "role": "system",
                            "content": (
                                "You are a principal research analyst. Synthesize the numbered sources into strict JSON:\n"
                                '{"executive_summary": "concise cited summary using [1], [2]...", '
                                '"key_findings": [{"title": "...", "detail": "... [1]", "citations": [1]}], '
                                '"comparison_table": {"headers": ["Dimension", ...], "rows": [["...", ...]]}, '
                                '"recommendations": ["..."]}'
                            ),
                        },
                        {
                            "role": "user",
                            "content": f"Query: {query}\nDepth: {depth}\n\nSources:\n{corpus}",
                        },
                    ],
                    max_tokens=2200 if depth == "deep" else 1400,
                    timeout_s=45.0,
                    model_tier="deep" if depth == "deep" else "agent",
                )
                data = resp.get("data") if isinstance(resp, dict) else resp
                if isinstance(data, dict) and data.get("executive_summary"):
                    return data
            except Exception as exc:
                logger.debug("Brain synthesis fallback: %s", exc)
        return _build_heuristic_synthesis(query, sources)

    async def run_research(
        self,
        query: str,
        *,
        depth: str = "standard",
        max_sources: int = 10,
        brain: Any = None,
        search_fn: SearchFn | None = None,
        fetch_fn: FetchFn | None = None,
        on_progress: ProgressFn | None = None,
        on_artifact: ArtifactFn | None = None,
        bus: Any = None,
        thread_id: str = "default",
    ) -> dict[str, Any]:
        t0 = time.monotonic()
        clean_q = str(query or "").strip()
        if not clean_q:
            return {"ok": False, "error": "Research query must not be empty."}
        eff_depth = "deep" if str(depth or "standard").strip().lower() == "deep" else "standard"
        cap = max(2, min(20, int(max_sources or 10)))
        do_search = search_fn or _default_search
        do_fetch = fetch_fn or _default_fetch

        # Stage 1: Plan sub-queries
        await self._emit_progress("plan", f"Planning {eff_depth} research sub-queries...", pct=10, on_progress=on_progress, bus=bus)
        sub_queries = await self._plan_sub_queries(clean_q, depth=eff_depth, brain=brain)
        await self._emit_progress(
            "search",
            f"Searching {len(sub_queries)} queries in parallel...",
            pct=25,
            extra={"sub_queries": sub_queries},
            on_progress=on_progress,
            bus=bus,
        )

        # Stage 2: Parallel search + URL dedup + domain diversity ranking
        per_q = max(4, min(10, cap))
        raw_batches = await asyncio.gather(
            *(do_search(sq, per_q) for sq in sub_queries),
            return_exceptions=True,
        )
        query_tokens = _tokenize(clean_q)
        by_canon: dict[str, dict[str, Any]] = {}
        for batch in raw_batches:
            if isinstance(batch, Exception) or not isinstance(batch, list):
                continue
            for rank, item in enumerate(batch):
                if not isinstance(item, dict):
                    continue
                url = str(item.get("url") or "").strip()
                canon = _canonicalize_url(url)
                if not canon or not url.startswith(("http://", "https://")):
                    continue
                title = str(item.get("title") or "").strip()
                snippet = str(item.get("snippet") or "").strip()
                toks = _tokenize(f"{title} {snippet}")
                rel_score = len(toks & query_tokens) * 2.5 + max(0.2, 3.0 - rank * 0.3)
                existing = by_canon.get(canon)
                if existing is None:
                    by_canon[canon] = {
                        "url": url,
                        "canon": canon,
                        "domain": _extract_domain(url),
                        "title": title or _extract_domain(url) or url,
                        "snippet": snippet,
                        "score": rel_score,
                        "hits": 1,
                    }
                else:
                    existing["hits"] += 1
                    existing["score"] += rel_score * 0.65
                    if len(snippet) > len(existing["snippet"]):
                        existing["snippet"] = snippet

        # Domain-diversity selection: penalize repeated domains so sources span many sites
        candidates = sorted(by_canon.values(), key=lambda c: c["score"], reverse=True)
        selected: list[dict[str, Any]] = []
        domain_counts: dict[str, int] = {}
        while candidates and len(selected) < cap:
            best_i = 0
            best_val = -1.0
            for i, c in enumerate(candidates):
                dom_pen = 1.0 / (1.0 + domain_counts.get(c["domain"], 0) * 1.4)
                val = c["score"] * dom_pen
                if val > best_val:
                    best_val = val
                    best_i = i
            chosen = candidates.pop(best_i)
            domain_counts[chosen["domain"]] = domain_counts.get(chosen["domain"], 0) + 1
            selected.append(chosen)

        await self._emit_progress(
            "fetch",
            f"Reading {len(selected)} deduplicated sources concurrently...",
            pct=55,
            extra={"candidate_count": len(by_canon), "selected_count": len(selected)},
            on_progress=on_progress,
            bus=bus,
        )

        # Stage 3: Concurrent fetch (bounded by Semaphore)
        sem = asyncio.Semaphore(self._max_concurrency)
        max_fetch_chars = 10_000 if eff_depth == "deep" else 6_000

        async def _fetch_one(cand: dict[str, Any]) -> dict[str, Any]:
            async with sem:
                try:
                    fetched = await do_fetch(cand["url"], max_fetch_chars)
                except Exception as exc:
                    fetched = {"ok": False, "error": str(exc), "text": ""}
                text = str(fetched.get("text") or "").strip() if isinstance(fetched, dict) else ""
                excerpt = _extract_snippet_paragraphs(text, query_tokens) if text else cand["snippet"]
                return {
                    "url": str((fetched.get("url") if isinstance(fetched, dict) else None) or cand["url"]),
                    "domain": cand["domain"],
                    "title": cand["title"],
                    "snippet": cand["snippet"],
                    "excerpt": excerpt,
                    "fetched_ok": bool(isinstance(fetched, dict) and fetched.get("ok", bool(text))),
                    "chars": len(text),
                }

        fetched_sources = list(await asyncio.gather(*(_fetch_one(c) for c in selected)))
        for idx, s in enumerate(fetched_sources, start=1):
            s["index"] = idx

        # Stage 4: Synthesize cited Markdown + standalone interactive HTML report
        await self._emit_progress(
            "synthesize",
            f"Synthesizing cited report across {len(fetched_sources)} sources...",
            pct=82,
            on_progress=on_progress,
            bus=bus,
        )
        synthesis = await self._synthesize(clean_q, fetched_sources, depth=eff_depth, brain=brain)
        report_md = _render_markdown_report(clean_q, synthesis, fetched_sources)
        report_html = _render_html_report(clean_q, eff_depth, sub_queries, synthesis, fetched_sources)

        artifact_id = f"research_{uuid.uuid4().hex[:8]}"
        art_record = get_artifact_store().publish(
            thread_id=thread_id,
            kind="html",
            title=f"Research: {clean_q[:72]}",
            content=report_html,
            artifact_id=artifact_id,
            language="html",
        )
        if callable(on_artifact):
            try:
                res_cb = on_artifact(art_record)
                if asyncio.iscoroutine(res_cb):
                    await res_cb
            except Exception:
                logger.debug("on_artifact callback failed", exc_info=True)
        elif bus is not None:
            emit_artifact_to_context(ToolContext(bus=bus, thread_id=thread_id), art_record)

        elapsed_ms = int((time.monotonic() - t0) * 1000)
        await self._emit_progress(
            "done",
            f"Completed research report ({len(fetched_sources)} sources) in {elapsed_ms / 1000:.1f}s.",
            pct=100,
            extra={"artifact_id": artifact_id, "source_count": len(fetched_sources)},
            on_progress=on_progress,
            bus=bus,
        )

        return {
            "ok": True,
            "query": clean_q,
            "depth": eff_depth,
            "sub_queries": sub_queries,
            "source_count": len(fetched_sources),
            "sources": [
                {
                    "index": s["index"],
                    "title": s["title"],
                    "domain": s["domain"],
                    "url": s["url"],
                    "snippet": s["snippet"][:200],
                    "fetched_ok": s["fetched_ok"],
                }
                for s in fetched_sources
            ],
            "report_markdown": report_md,
            "report_html": report_html,
            "artifact_id": artifact_id,
            "elapsed_ms": elapsed_ms,
        }


_GLOBAL_RESEARCH_ENGINE = DeepResearchEngine()


def get_research_engine() -> DeepResearchEngine:
    return _GLOBAL_RESEARCH_ENGINE


def enqueue_research_brief(
    query: str,
    *,
    source: str = "browser_bridge_research_synapse",
    reason: str = "",
    depth: str = "standard",
    max_sources: int = 6,
    priority: str = "key2_background",
    fingerprint: str = "",
    context: dict[str, Any] | None = None,
    bus: Any = None,
    thread_id: str = "default",
    auto_run: bool = False,
    brain: Any = None,
    search_fn: SearchFn | None = None,
    fetch_fn: FetchFn | None = None,
    on_artifact: ArtifactFn | None = None,
) -> dict[str, Any]:
    """Queue a Key-2 background research brief on the global DeepResearchEngine."""
    return _GLOBAL_RESEARCH_ENGINE.enqueue_research_brief(
        query,
        source=source,
        reason=reason,
        depth=depth,
        max_sources=max_sources,
        priority=priority,
        fingerprint=fingerprint,
        context=context,
        bus=bus,
        thread_id=thread_id,
        auto_run=auto_run,
        brain=brain,
        search_fn=search_fn,
        fetch_fn=fetch_fn,
        on_artifact=on_artifact,
    )


def register_research_tools(
    registry: ToolRegistry,
    engine: DeepResearchEngine | None = None,
) -> DeepResearchEngine:
    """Register the `deep_research` multi-source autonomous research tool."""
    eng = engine or _GLOBAL_RESEARCH_ENGINE

    async def _handle_deep_research(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        query = str(args.get("query") or "").strip()
        if not query:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "query is required."}), summary="empty query")
        depth = str(args.get("depth") or "standard").strip().lower()
        try:
            max_sources = max(2, min(20, int(args.get("max_sources") or 10)))
        except (TypeError, ValueError):
            max_sources = 10

        res = await eng.run_research(
            query,
            depth=depth,
            max_sources=max_sources,
            brain=getattr(ctx, "brain", None),
            on_artifact=ctx.on_artifact,
            bus=ctx.bus,
            thread_id=ctx.thread_id or "default",
        )
        # Keep tool return concise (omit full raw HTML blob since it is already published as an artifact)
        compact = {k: v for k, v in res.items() if k != "report_html"}
        compact["html_artifact_published"] = True
        return ToolResult(
            ok=bool(res.get("ok")),
            output=json.dumps(compact, ensure_ascii=False),
            summary=f"deep_research '{query[:36]}' ({res.get('source_count', 0)} sources)",
        )

    registry.register(
        ToolSpec(
            name="deep_research",
            description=(
                "Run a multi-stage autonomous Deep Research pipeline: generates complementary sub-queries, "
                "searches in parallel, deduplicates across diverse domains, reads up to max_sources pages concurrently, "
                "synthesizes a cited Markdown report, and publishes an interactive HTML Research Report artifact."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Research question or topic."},
                    "depth": {"type": ["string", "null"], "enum": ["standard", "deep", None]},
                    "max_sources": {"type": ["integer", "null"], "description": "Max sources to fetch (2..20, default 10)."},
                },
                "required": ["query"],
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_deep_research,
            mutating=False,
            worker_allowed=True,
            source="research",
        )
    )
    return eng
