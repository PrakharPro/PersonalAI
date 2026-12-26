from __future__ import annotations

import html
import json
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from typing import Any

_TIER_STYLES: dict[str, dict[str, str]] = {
    "surgical": {"label": "SURGICAL", "bg": "#11322B", "fg": "#34D399", "accent": "#10B981"},
    "imperious": {"label": "IMPERIOUS", "bg": "#2B224C", "fg": "#C4B5FD", "accent": "#8B5CF6"},
    "final_verdict": {"label": "FINAL VERDICT", "bg": "#451A22", "fg": "#FDA4AF", "accent": "#F43F5E"},
}
_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9]+")


def _slug_part(raw: str, max_len: int) -> str:
    return _SLUG_CLEAN_RE.sub("_", str(raw or "").strip().lower()).strip("_")[:max_len] or "item"


def _build_diagnostic_slug(friction_kind: str, target_key: str) -> str:
    return f"diag_{_slug_part(friction_kind, 16)}_{_slug_part(target_key, 24)}"[:48].strip("_")


def _diagnostic_commands(
    friction_kind: str, *, port: int = 0, pid: int = 0, process_name: str = "", workspace: str = ""
) -> list[dict[str, str]]:
    cmds: list[dict[str, str]] = []
    if port > 0:
        cmds.append({"label": f"Inspect port :{port}", "cmd": f"netstat -ano | findstr :{int(port)}"})
    if pid > 0:
        cmds.extend([
            {"label": f"Process details (PID {pid})", "cmd": f'tasklist /FI "PID eq {int(pid)}" /V'},
            {"label": f"Command line (PID {pid})", "cmd": f"wmic process where ProcessId={int(pid)} get CommandLine"},
            {"label": f"Force-stop PID {pid}", "cmd": f"taskkill /PID {int(pid)} /F"},
        ])
    elif process_name:
        cmds.append({"label": f"Find {process_name}", "cmd": f'tasklist /FI "IMAGENAME eq {process_name}"'})
    if friction_kind in ("visual_diagnosis", "apply_shadow_patch") or workspace:
        cmds.extend([
            {"label": "Git status", "cmd": "git status --short"},
            {"label": "Git diff stat", "cmd": "git diff --stat"},
        ])
    if not cmds:
        cmds.append({"label": "List listening ports", "cmd": "netstat -ano | findstr LISTENING"})
    return cmds


def _render_diagnostic_html(
    *,
    slug: str,
    title: str,
    summary: str,
    friction_kind: str,
    drama_tier: str,
    occurrences: int,
    proposal_id: str,
    port: int,
    pid: int,
    process_name: str,
    ram_percent: float,
    commands: Sequence[Mapping[str, str]],
) -> str:
    st = _TIER_STYLES.get(drama_tier) or _TIER_STYLES["imperious"]
    esc = html.escape
    chips = [f'<span class="chip">Occurrences: {int(occurrences)}</span>']
    if port > 0:
        chips.append(f'<span class="chip">Port: :{int(port)}</span>')
    if pid > 0:
        chips.append(f'<span class="chip">PID: {int(pid)}</span>')
    if process_name:
        chips.append(f'<span class="chip">Process: {esc(process_name)}</span>')
    if ram_percent > 0.0:
        chips.append(f'<span class="chip">RAM: {float(ram_percent):.1f}%</span>')
    cmds_html = "".join(
        f'<div class="cmd-row"><div><div class="muted">{esc(str(c.get("label") or "Command"))}</div>'
        f'<code id="cmd-{i}">{esc(str(c.get("cmd") or ""))}</code></div>'
        f'<button class="btn" onclick="copyCmd({i},this)">Copy</button></div>'
        for i, c in enumerate(commands)
    )
    approve_html = (
        f'<button id="approve-btn" class="btn primary" onclick="approveRescue()">'
        f'Approve Ring-1 Rescue ({esc(proposal_id)})</button><span id="approve-st" class="muted"></span>'
        if proposal_id
        else ""
    )
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>{esc(title)}</title>
<style>
:root{{--bg:#090A0F;--panel:#12141F;--border:rgba(255,255,255,.1);--text:#F3F4F6;--muted:#9CA3AF;--accent:{st["accent"]};}}
*{{box-sizing:border-box}}body{{margin:0;padding:18px;background:var(--bg);color:var(--text);font-family:'Segoe UI',Inter,sans-serif}}
.card{{background:var(--panel);border:1px solid var(--border);border-radius:12px;padding:14px;margin-bottom:12px}}
.hdr,.row,.cmd-row{{display:flex;gap:8px;align-items:center;flex-wrap:wrap;justify-content:space-between}}
.row{{justify-content:flex-start;margin-top:10px}}.chips{{display:flex;gap:8px;flex-wrap:wrap;margin-top:10px}}
.badge{{font-size:11px;font-weight:700;padding:4px 10px;border-radius:999px;background:{st["bg"]};color:{st["fg"]};letter-spacing:.08em}}
.chip{{font-size:12px;padding:3px 9px;border-radius:8px;background:rgba(255,255,255,.06);color:#E5E7EB}}
.btn{{padding:7px 12px;border-radius:8px;border:1px solid var(--border);background:#1B1F30;color:#fff;cursor:pointer;font-weight:600;font-size:12px}}
.btn.primary{{background:var(--accent);border-color:var(--accent)}}.muted{{font-size:12px;color:var(--muted)}}
.cmd-row{{padding:8px;border-radius:8px;background:#0B0D14;margin-top:8px;flex-wrap:nowrap}}
code{{font-family:Consolas,monospace;font-size:12px;color:#E5E7EB;word-break:break-all}}
textarea{{width:100%;background:#0B0D14;color:var(--text);border:1px solid var(--border);border-radius:8px;padding:8px;font-family:Consolas,monospace;font-size:12.5px}}
ul{{list-style:none;margin:8px 0 0;padding:0;font-size:12px;color:var(--muted)}}li{{padding:5px 0;border-bottom:1px solid var(--border)}}
</style></head><body>
<div class="card">
  <div class="hdr"><div><div class="muted">{esc(friction_kind)}</div><h2 style="margin:2px 0 0;font-size:18px">{esc(title)}</h2></div><span class="badge">{st["label"]}</span></div>
  <p style="margin:10px 0 0;font-size:13px;color:#D1D5DB">{esc(summary)}</p>
  <div class="chips">{"".join(chips)}</div>
  <div class="row">{approve_html}<label class="muted"><input type="checkbox" id="resolved-chk" onchange="saveState()"> Mark resolved</label></div>
</div>
<div class="card"><div style="font-size:12px;font-weight:700;color:{st["fg"]}">Diagnostic Commands</div>{cmds_html}</div>
<div class="card"><div style="font-size:12px;font-weight:700;color:#A5B4FC">Incident Timeline</div><ul id="history-list"></ul></div>
<div class="card"><div style="font-size:12px;font-weight:700;color:#A5B4FC;margin-bottom:6px">Operator Triage Notes</div>
  <textarea id="notes" rows="4" placeholder="Record findings..." oninput="scheduleSave()"></textarea><div id="save-st" class="muted" style="margin-top:6px">Synced</div></div>
<script>
const SLUG={json.dumps(slug)},PROPOSAL_ID={json.dumps(proposal_id)};let appState={{notes:'',resolved:false,history:[]}},saveT=null;
function esc(s){{return String(s||'').replace(/[&<>]/g,c=>({{'&':'&amp;','<':'&lt;','>':'&gt;'}}[c]));}}
function copyCmd(i,b){{const t=(document.getElementById('cmd-'+i)||{{}}).textContent||'';if(navigator.clipboard&&t)navigator.clipboard.writeText(t).catch(()=>{{}});b.textContent='Copied';setTimeout(()=>b.textContent='Copy',1200);}}
async function approveRescue(){{const s=document.getElementById('approve-st');if(!PROPOSAL_ID||!s)return;s.textContent='Approving...';try{{const r=await fetch('/api/steward/proposals/'+encodeURIComponent(PROPOSAL_ID)+'/approve',{{method:'POST'}});s.textContent=r.ok?'Approved':'Failed ('+r.status+')';}}catch(e){{s.textContent='Error: '+String(e);}}}}
function renderHistory(){{const r=Array.isArray(appState.history)?appState.history.slice().reverse():[];document.getElementById('history-list').innerHTML=r.length?r.map(h=>'<li>'+esc(h.ts||'')+' — '+esc(h.summary||h.title||SLUG)+'</li>').join(''):'<li>No history recorded.</li>';}}
async function saveState(){{appState.notes=document.getElementById('notes').value;appState.resolved=Boolean(document.getElementById('resolved-chk').checked);if(window.kiriAppState){{await window.kiriAppState.save(appState);document.getElementById('save-st').textContent='Saved';}}}}
function scheduleSave(){{document.getElementById('save-st').textContent='Saving...';clearTimeout(saveT);saveT=setTimeout(saveState,300);}}
(async()=>{{if(window.kiriAppState){{const l=await window.kiriAppState.load();if(l&&typeof l==='object')appState=Object.assign(appState,l);}}document.getElementById('notes').value=appState.notes||'';document.getElementById('resolved-chk').checked=Boolean(appState.resolved);renderHistory();}})();
</script></body></html>"""


class StewardMiniAppsSynapse:
    """Bridges recurring Steward friction alerts into live, interactive diagnostic Mini-Apps."""

    def __init__(
        self,
        *,
        app_studio: Any = None,
        registry: Any = None,
        recurrence_threshold: int = 2,
        window_s: float = 1800.0,
        clock: Callable[[], float] = time.monotonic,
        drama_tier_resolver: Callable[..., str] | None = None,
    ) -> None:
        self._app_studio = app_studio
        self._registry = registry
        self._recurrence_threshold = max(1, int(recurrence_threshold))
        self._window_s = max(1.0, float(window_s))
        self._clock = clock
        self._drama_tier_resolver = drama_tier_resolver
        self._lock = threading.RLock()
        self._events: dict[str, deque[float]] = {}
        self._spawned: dict[str, dict[str, Any]] = {}

    def _resolve_drama_tier(
        self, *, kind: str, occurrences: int, ram_percent: float,
        vagus_regime: str, error_streak: int, drama_override: str,
    ) -> str:
        resolver = self._drama_tier_resolver
        if resolver is None:
            from core.steward import resolve_ronova_drama_tier
            resolver = resolve_ronova_drama_tier
        return str(resolver(
            kind, ring=1, count=occurrences, ram_percent=ram_percent,
            vagus_regime=vagus_regime, error_streak=error_streak, drama_override=drama_override,
        ))

    def _resolve_app_studio(self) -> Any:
        if self._app_studio is not None:
            return self._app_studio
        from core.miniapps import get_app_studio_engine
        return get_app_studio_engine()

    def _ensure_tools_registered(self, engine: Any) -> None:
        if self._registry is not None and hasattr(engine, "register_miniapp_tools"):
            engine.register_miniapp_tools(self._registry)

    def record_and_maybe_spawn(
        self,
        *,
        friction_kind: str,
        target_key: str,
        title: str,
        summary: str,
        proposal_id: str = "",
        pid: int = 0,
        port: int = 0,
        process_name: str = "",
        ram_percent: float = 0.0,
        vagus_regime: str = "baseline",
        error_streak: int = 0,
        drama_override: str = "",
        metadata: Mapping[str, Any] | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Record a friction event and spawn/update a diagnostic Mini-App once recurring."""
        now = float(self._clock())
        norm_key = f"{str(friction_kind).strip().lower()}:{str(target_key).strip().lower()}"
        with self._lock:
            bucket = self._events.setdefault(norm_key, deque())
            while bucket and (now - bucket[0]) > self._window_s:
                bucket.popleft()
            bucket.append(now)
            occurrences = len(bucket)

        drama_tier = self._resolve_drama_tier(
            kind=friction_kind, occurrences=occurrences, ram_percent=ram_percent,
            vagus_regime=vagus_regime, error_streak=error_streak, drama_override=drama_override,
        )
        if occurrences < self._recurrence_threshold and not force:
            return {
                "ok": True, "spawned": False, "occurrences": occurrences,
                "threshold": self._recurrence_threshold, "drama_tier": drama_tier,
                "slug": "", "app": None, "url": "",
            }

        engine = self._resolve_app_studio()
        self._ensure_tools_registered(engine)
        slug = _build_diagnostic_slug(friction_kind, target_key)
        meta = dict(metadata or {})
        commands = _diagnostic_commands(
            friction_kind, port=int(port or 0), pid=int(pid or 0),
            process_name=str(process_name or ""), workspace=str(meta.get("workspace") or ""),
        )
        html_code = _render_diagnostic_html(
            slug=slug, title=str(title or slug), summary=str(summary or ""),
            friction_kind=str(friction_kind), drama_tier=drama_tier, occurrences=occurrences,
            proposal_id=str(proposal_id or ""), port=int(port or 0), pid=int(pid or 0),
            process_name=str(process_name or ""), ram_percent=float(ram_percent or 0.0),
            commands=commands,
        )
        incident = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "kind": str(friction_kind), "target_key": str(target_key),
            "title": str(title or slug), "summary": str(summary or "")[:240],
            "proposal_id": str(proposal_id or ""), "pid": int(pid or 0),
            "port": int(port or 0), "process_name": str(process_name or ""),
            "drama_tier": drama_tier, "occurrences": occurrences,
        }
        pub = engine.publish_diagnostic_app(
            slug, str(title or slug), html_code,
            description=str(summary or "")[:240], icon="activity",
            incident=incident, drama_tier=drama_tier,
        )
        url = str(pub.get("url") or f"/api/apps/{slug}")
        if pub.get("ok"):
            with self._lock:
                self._spawned[slug] = {
                    "slug": slug, "url": url, "drama_tier": drama_tier,
                    "occurrences": occurrences, "proposal_id": str(proposal_id or ""),
                }
        return {
            "ok": bool(pub.get("ok")), "spawned": bool(pub.get("ok")),
            "occurrences": occurrences, "threshold": self._recurrence_threshold,
            "drama_tier": drama_tier, "slug": slug, "app": pub.get("app"),
            "url": url, "state": pub.get("state"),
        }

    def build_proposal_attachment(self, res: Mapping[str, Any]) -> dict[str, Any]:
        """Build the interactive Mini-App reference attached to Ring-1 Steward proposals."""
        return {
            "slug": str(res["slug"]),
            "url": str(res["url"]),
            "drama_tier": str(res["drama_tier"]),
            "occurrences": int(res["occurrences"]),
            "interactive_tool": True,
        }

    def parse_friction_event(self, topic: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Normalize an EventBus friction event into record_and_maybe_spawn kwargs."""
        t = str(topic or "").strip().lower()
        pid = int(payload.get("pid") or 0)
        port = int(payload.get("port") or 0)
        proc = str(payload.get("process_name") or payload.get("name") or payload.get("process") or "")
        ram_pct = float(payload.get("ram_percent") or 0.0)
        ws = str(payload.get("workspace") or payload.get("workspace_path") or "")
        if t == "steward.dev_port.collision":
            kind, target = "reap_process", f"dev_port:{port or pid}"
            title = str(payload.get("title") or f"Dev Port :{port} Rescue Console")
            summary = str(payload.get("summary") or f"Orphaned listener {proc or 'dev_server'} (PID {pid}) holding localhost:{port}.")
        elif t == "steward.process.reaped":
            kind, target = "reap_orphan", f"{proc.lower() or 'proc'}:{pid}"
            title = str(payload.get("title") or f"Orphan Process Diagnostics ({proc or pid})")
            summary = str(payload.get("summary") or f"Recurring reap of {proc or 'process'} (PID {pid}).")
        elif t == "steward.visual.diagnosis":
            kind = "visual_diagnosis"
            target = str(payload.get("target_key") or f"visual:{ws or proc or 'desktop'}")
            title = str(payload.get("title") or f"Visual Diagnosis Console ({proc or ws or 'desktop'})")
            summary = str(payload.get("summary") or payload.get("diagnosis") or "Recurring visual struggle diagnosis.")
        else:
            kind = str(payload.get("friction_kind") or payload.get("kind") or "reap_process")
            target = str(payload.get("target_key") or (f"dev_port:{port}" if port > 0 else f"{proc.lower() or 'sys'}:{pid}"))
            title = str(payload.get("title") or f"Diagnostic Rescue ({target})")
            summary = str(payload.get("summary") or payload.get("reason") or "Recurring system friction detected.")
        prop = payload.get("proposal") if isinstance(payload.get("proposal"), dict) else None
        return {
            "friction_kind": kind, "target_key": target, "title": title, "summary": summary,
            "proposal": prop, "pid": pid, "port": port, "process_name": proc,
            "ram_percent": ram_pct, "metadata": {"workspace": ws, "topic": t},
            "force": bool(payload.get("force", False)),
        }

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "tracked_keys": len(self._events),
                "apps_spawned": len(self._spawned),
                "spawned_slugs": sorted(self._spawned.keys()),
            }
