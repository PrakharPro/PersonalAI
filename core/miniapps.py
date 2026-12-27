from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Mapping

from core.bus import Event, Priority
from core.synapses.win32_window_miniapps_synapse import (
    Win32WindowMiniappsSynapse,
    inject_window_context_shim,
    register_window_miniapps_synapse,
)
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

logger = logging.getLogger(__name__)

_VALID_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,48}$")


def _clean_slug(raw: str) -> str:
    s = re.sub(r"[^a-z0-9_-]+", "_", str(raw or "").strip().lower()).strip("_-")
    return s[:48]


def _build_state_shim(slug: str) -> str:
    safe_slug = json.dumps(slug)
    return (
        "<script data-kiri-state-shim=\"1\">\n"
        "(function(){\n"
        "  if (window.kiriAppState) return;\n"
        f"  const SLUG = {safe_slug};\n"
        "  const LS_KEY = 'kiri_miniapp_state_' + SLUG;\n"
        "  window.kiriAppState = {\n"
        "    slug: SLUG,\n"
        "    async load() {\n"
        "      try {\n"
        "        const r = await fetch('/api/apps/' + encodeURIComponent(SLUG) + '/state');\n"
        "        if (r.ok) { const j = await r.json(); return (j && typeof j.state === 'object') ? j.state : {}; }\n"
        "      } catch (_) {}\n"
        "      try { return JSON.parse(localStorage.getItem(LS_KEY) || '{}'); } catch (_) { return {}; }\n"
        "    },\n"
        "    async save(data) {\n"
        "      const obj = (data && typeof data === 'object') ? data : {};\n"
        "      try { localStorage.setItem(LS_KEY, JSON.stringify(obj)); } catch (_) {}\n"
        "      try {\n"
        "        const r = await fetch('/api/apps/' + encodeURIComponent(SLUG) + '/state', {\n"
        "          method: 'PUT', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({ state: obj })\n"
        "        });\n"
        "        return r.ok;\n"
        "      } catch (_) { return false; }\n"
        "    }\n"
        "  };\n"
        "})();\n"
        "</script>\n"
    )


def inject_kiri_state_shim(slug: str, html_code: str) -> str:
    """Inject window.kiriAppState helper into standalone mini-app HTML idempotently."""
    src = str(html_code or "")
    if "data-kiri-state-shim" in src or "window.kiriAppState =" in src:
        return src
    shim = _build_state_shim(slug)
    low = src.lower()
    head_idx = low.find("</head>")
    if head_idx != -1:
        return src[:head_idx] + shim + src[head_idx:]
    body_idx = low.find("<body")
    if body_idx != -1:
        return src[:body_idx] + shim + src[body_idx:]
    return shim + src


_BUILTIN_REGEX_JSON_HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Regex &amp; JSON Studio</title>
<style>
  :root{--bg:#090A0F;--panel:#12141F;--border:rgba(255,255,255,.1);--text:#F3F4F6;--muted:#9CA3AF;--accent:#7C6CFF;--ok:#10B981;--err:#EF4444;}
  *{box-sizing:border-box} body{margin:0;padding:18px;background:var(--bg);color:var(--text);font-family:'Segoe UI',Inter,sans-serif}
  .tabs{display:flex;gap:8px;margin-bottom:14px} .tab{padding:7px 14px;border-radius:8px;border:1px solid var(--border);background:var(--panel);color:var(--muted);cursor:pointer;font-weight:600}
  .tab.active{background:rgba(124,108,255,.22);border-color:var(--accent);color:#fff}
  .card{background:var(--panel);border:1px solid var(--border);border-radius:12px;padding:14px;margin-bottom:12px}
  input,textarea{width:100%;background:#0B0D14;color:var(--text);border:1px solid var(--border);border-radius:8px;padding:9px;font-family:Consolas,monospace;font-size:13px}
  .row{display:flex;gap:8px;margin-bottom:8px;align-items:center} button{padding:7px 12px;border-radius:8px;border:1px solid var(--border);background:var(--accent);color:#fff;cursor:pointer;font-weight:600}
  mark{background:rgba(124,108,255,.45);color:#fff;border-radius:3px;padding:0 2px} pre{margin:0;white-space:pre-wrap;font-family:Consolas,monospace;font-size:12.5px}
  .chips{display:flex;flex-wrap:wrap;gap:6px;margin-top:8px} .chip{font-size:11px;padding:3px 8px;border-radius:999px;background:rgba(255,255,255,.07);cursor:pointer;color:#D1D5DB}
</style></head><body>
<div class="tabs">
  <button class="tab active" onclick="showTab('regex',this)">Regex Lab</button>
  <button class="tab" onclick="showTab('json',this)">JSON Formatter</button>
</div>
<div id="pane-regex" class="card">
  <div class="row"><input id="re-pat" placeholder="Regex pattern (e.g. (\\w+)@(\\w+\\.\\w+))" oninput="runRegex()" /><input id="re-flags" style="width:76px" value="g" oninput="runRegex()" /><button onclick="savePattern()">Save</button></div>
  <textarea id="re-text" rows="5" placeholder="Test text..." oninput="runRegex()">Contact kiri@local.ai or ops@kiri.dev for alerts.</textarea>
  <div id="re-out" class="card" style="margin-top:10px;background:#0B0D14"></div>
  <div id="re-saved" class="chips"></div>
</div>
<div id="pane-json" class="card" style="display:none">
  <div class="row"><button onclick="fmtJson(2)">Pretty</button><button onclick="fmtJson(0)">Minify</button><span id="json-status" style="font-size:12px;color:var(--muted)"></span></div>
  <textarea id="json-in" rows="10">{"kiri":"singularity","version":8,"features":["miniapps","remote","planner"]}</textarea>
</div>
<script>
let savedPatterns = [];
function showTab(id, btn){ document.getElementById('pane-regex').style.display=id==='regex'?'block':'none'; document.getElementById('pane-json').style.display=id==='json'?'block':'none'; document.querySelectorAll('.tab').forEach(b=>b.classList.remove('active')); btn.classList.add('active'); }
function esc(s){ return s.replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c])); }
function runRegex(){
  const pat=document.getElementById('re-pat').value, fl=document.getElementById('re-flags').value||'g', txt=document.getElementById('re-text').value;
  const out=document.getElementById('re-out'); if(!pat){ out.innerHTML='<pre>'+esc(txt)+'</pre>'; return; }
  try{
    const rx=new RegExp(pat, fl.includes('g')?fl:fl+'g'); let html='', last=0, count=0;
    for(const m of txt.matchAll(rx)){ count++; html+=esc(txt.slice(last,m.index))+'<mark>'+esc(m[0])+'</mark>'; last=m.index+m[0].length; if(!m[0].length) break; }
    html+=esc(txt.slice(last)); out.innerHTML='<div style="font-size:11px;color:#10B981;margin-bottom:6px">'+count+' match(es)</div><pre>'+html+'</pre>';
  }catch(e){ out.innerHTML='<div style="color:#EF4444">'+esc(String(e))+'</div>'; }
}
async function savePattern(){ const p=document.getElementById('re-pat').value.trim(); if(!p) return; savedPatterns=[p,...savedPatterns.filter(x=>x!==p)].slice(0,10); renderSaved(); if(window.kiriAppState) await window.kiriAppState.save({patterns:savedPatterns}); }
function renderSaved(){ document.getElementById('re-saved').innerHTML=savedPatterns.map(p=>'<span class="chip" onclick="usePat('+JSON.stringify(p)+')">'+esc(p)+'</span>').join(''); }
function usePat(p){ document.getElementById('re-pat').value=p; runRegex(); }
function fmtJson(sp){ const el=document.getElementById('json-in'), st=document.getElementById('json-status'); try{ const v=JSON.parse(el.value); el.value=JSON.stringify(v,null,sp); st.style.color='#10B981'; st.textContent='Valid JSON'; }catch(e){ st.style.color='#EF4444'; st.textContent=String(e); } }
(async()=>{ if(window.kiriAppState){ const st=await window.kiriAppState.load(); if(Array.isArray(st.patterns)){ savedPatterns=st.patterns; renderSaved(); } } document.getElementById('re-pat').value='(\\\\w+)@(\\\\w+\\\\.\\\\w+)'; runRegex(); })();
</script></body></html>"""

_BUILTIN_DEEP_WORK_HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Deep Work Command Timer</title>
<style>
  :root{--bg:#090A0F;--panel:#12141F;--border:rgba(255,255,255,.1);--text:#F3F4F6;--muted:#9CA3AF;--accent:#7C6CFF;--ok:#10B981;}
  *{box-sizing:border-box} body{margin:0;padding:22px;background:var(--bg);color:var(--text);font-family:'Segoe UI',Inter,sans-serif;text-align:center}
  .card{max-width:460px;margin:0 auto 14px;background:var(--panel);border:1px solid var(--border);border-radius:16px;padding:20px}
  .clock{font-size:62px;font-weight:700;letter-spacing:.04em;margin:12px 0;font-variant-numeric:tabular-nums}
  .row{display:flex;gap:8px;justify-content:center;flex-wrap:wrap;margin:10px 0}
  button{padding:8px 16px;border-radius:10px;border:1px solid var(--border);background:#1B1F30;color:#fff;cursor:pointer;font-weight:600}
  button.primary{background:var(--accent);border-color:var(--accent)}
  input{background:#0B0D14;color:#fff;border:1px solid var(--border);border-radius:8px;padding:7px 10px;width:100%;margin-bottom:8px}
  ul{list-style:none;padding:0;margin:8px 0 0;text-align:left;font-size:12.5px;color:var(--muted)} li{padding:5px 0;border-bottom:1px solid var(--border)}
</style></head><body>
<div class="card">
  <div id="mode-lbl" style="font-size:12px;color:#A5B4FC;text-transform:uppercase;letter-spacing:.12em;font-weight:700">Deep Focus</div>
  <div class="clock" id="clock">25:00</div>
  <input id="task-label" placeholder="Focus session objective..." />
  <div class="row">
    <button class="primary" id="btn-toggle" onclick="toggle()">Start</button>
    <button onclick="reset(25,'Deep Focus')">25m</button>
    <button onclick="reset(50,'Deep Sprint')">50m</button>
    <button onclick="reset(5,'Short Break')">5m Break</button>
  </div>
</div>
<div class="card" style="text-align:left">
  <div style="font-size:12px;font-weight:700;color:#10B981">Completed Sessions (<span id="cnt">0</span>)</div>
  <ul id="log"></ul>
</div>
<script>
let secs=1500, running=false, timer=null, mode='Deep Focus', sessions=[];
function render(){ const m=String(Math.floor(secs/60)).padStart(2,'0'), s=String(secs%60).padStart(2,'0'); document.getElementById('clock').textContent=m+':'+s; document.getElementById('mode-lbl').textContent=mode; document.getElementById('btn-toggle').textContent=running?'Pause':'Start'; }
function chime(){ try{ const ctx=new (window.AudioContext||window.webkitAudioContext)(); const o=ctx.createOscillator(); o.frequency.value=587; o.connect(ctx.destination); o.start(); setTimeout(()=>{o.stop();ctx.close();},260); }catch(_){} }
async function finish(){ running=false; clearInterval(timer); chime(); const lbl=document.getElementById('task-label').value.trim()||mode; sessions.unshift({label:lbl,at:new Date().toLocaleTimeString()}); sessions=sessions.slice(0,20); renderLog(); if(window.kiriAppState) await window.kiriAppState.save({sessions}); }
function toggle(){ if(running){ running=false; clearInterval(timer); } else { running=true; timer=setInterval(()=>{ if(secs>0){ secs--; render(); } else finish(); },1000); } render(); }
function reset(mins,lbl){ running=false; clearInterval(timer); secs=mins*60; mode=lbl; render(); }
function renderLog(){ document.getElementById('cnt').textContent=sessions.length; document.getElementById('log').innerHTML=sessions.map(x=>'<li>'+x.at+' — '+x.label.replace(/[&<>]/g,'')+'</li>').join(''); }
(async()=>{ if(window.kiriAppState){ const st=await window.kiriAppState.load(); if(Array.isArray(st.sessions)){ sessions=st.sessions; renderLog(); } } render(); })();
</script></body></html>"""

_BUILTIN_SCRATCHPAD_HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Live Engineering Scratchpad &amp; Calc</title>
<style>
  :root{--bg:#090A0F;--panel:#12141F;--border:rgba(255,255,255,.1);--text:#F3F4F6;--muted:#9CA3AF;--accent:#7C6CFF;--ok:#10B981;}
  *{box-sizing:border-box} body{margin:0;padding:18px;background:var(--bg);color:var(--text);font-family:'Segoe UI',Inter,sans-serif}
  .grid{display:grid;grid-template-columns:1fr 1fr;gap:12px} @media(max-width:700px){.grid{grid-template-columns:1fr}}
  .card{background:var(--panel);border:1px solid var(--border);border-radius:12px;padding:14px}
  h3{margin:0 0 10px;font-size:13px;color:#A5B4FC;text-transform:uppercase;letter-spacing:.08em}
  input,textarea{width:100%;background:#0B0D14;color:#fff;border:1px solid var(--border);border-radius:8px;padding:8px;font-family:Consolas,monospace;font-size:13px}
  .row{display:flex;gap:6px;flex-wrap:wrap;margin:8px 0} button{padding:6px 10px;border-radius:8px;border:1px solid var(--border);background:#1B1F30;color:#fff;cursor:pointer;font-size:12px}
  .res{margin-top:8px;padding:8px;border-radius:8px;background:#0B0D14;color:#10B981;font-family:Consolas,monospace;font-size:13px;word-break:break-all}
</style></head><body>
<div class="grid">
  <div class="card">
    <h3>Quick Calc &amp; Encoders</h3>
    <input id="calc-in" placeholder="Expression or text (e.g. (1024*64)/8)" oninput="evalCalc()" />
    <div class="row">
      <button onclick="toB64()">Base64 Enc</button>
      <button onclick="fromB64()">Base64 Dec</button>
      <button onclick="genUuid()">UUID v4</button>
      <button onclick="nowTs()">Unix TS</button>
    </div>
    <div id="calc-out" class="res">Ready</div>
  </div>
  <div class="card">
    <h3>Persistent Engineering Notes</h3>
    <textarea id="notes" rows="10" placeholder="Scratch notes auto-saved..." oninput="scheduleSave()"></textarea>
    <div id="save-st" style="font-size:11px;color:var(--muted);margin-top:6px">Synced</div>
  </div>
</div>
<script>
let saveT=null;
function setOut(v){ document.getElementById('calc-out').textContent=String(v); }
function evalCalc(){ const v=document.getElementById('calc-in').value.trim(); if(!v) return setOut('Ready'); if(/^[0-9+\\-*/().%\\s^]+$/.test(v)){ try{ setOut(Function('return ('+v.replace(/\\^/g,'**')+')')()); return; }catch(_){} } setOut('Length: '+v.length+' chars'); }
function toB64(){ try{ setOut(btoa(unescape(encodeURIComponent(document.getElementById('calc-in').value)))); }catch(e){ setOut(e); } }
function fromB64(){ try{ setOut(decodeURIComponent(escape(atob(document.getElementById('calc-in').value.trim())))); }catch(e){ setOut(e); } }
function genUuid(){ setOut((crypto.randomUUID && crypto.randomUUID()) || 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g,c=>{const r=Math.random()*16|0;return(c==='x'?r:(r&3|8)).toString(16);})); }
function nowTs(){ setOut(Math.floor(Date.now()/1000)+' ('+new Date().toISOString()+')'); }
function scheduleSave(){ document.getElementById('save-st').textContent='Saving...'; clearTimeout(saveT); saveT=setTimeout(async()=>{ if(window.kiriAppState) await window.kiriAppState.save({notes:document.getElementById('notes').value}); document.getElementById('save-st').textContent='Saved'; },350); }
(async()=>{ if(window.kiriAppState){ const st=await window.kiriAppState.load(); if(typeof st.notes==='string') document.getElementById('notes').value=st.notes; } })();
</script></body></html>"""

BUILTIN_MINIAPPS: tuple[dict[str, Any], ...] = (
    {
        "slug": "regex_json_studio",
        "title": "Regex & JSON Studio",
        "description": "Live regex matcher with match highlights and JSON validator/formatter with saved patterns.",
        "icon": "braces",
        "category": "Developer",
        "html": _BUILTIN_REGEX_JSON_HTML,
        "initial_state": {"patterns": [r"(\w+)@(\w+\.\w+)", r"https?://[^\s]+"]},
    },
    {
        "slug": "deep_work_timer",
        "title": "Deep Work Command Timer",
        "description": "Customizable focus/break intervals with audio chime and persistent session history.",
        "icon": "timer",
        "category": "Productivity",
        "html": _BUILTIN_DEEP_WORK_HTML,
        "initial_state": {"sessions": []},
    },
    {
        "slug": "command_scratchpad",
        "title": "Live Engineering Scratchpad & Calc",
        "description": "Interactive expression calculator, Base64/UUID/timestamp utilities, and persistent notes.",
        "icon": "calculator",
        "category": "Utility",
        "html": _BUILTIN_SCRATCHPAD_HTML,
        "initial_state": {"notes": ""},
    },
)


class AppStudioEngine:
    """Persistent Generative Mini-App Studio with automatic window.kiriAppState storage shim."""

    def __init__(
        self,
        *,
        apps_dir: Path | str = Path("skills/miniapps"),
        bus: Any = None,
        seed_builtins: bool = True,
        attach_window_synapse: bool = True,
    ) -> None:
        self._apps_dir = Path(apps_dir)
        self._bus = bus
        self._lock = threading.RLock()
        self._win32_window_synapse: Win32WindowMiniappsSynapse | None = None
        self._last_window_context: dict[str, Any] = {}
        self._window_shim_overlays: dict[str, dict[str, Any]] = {}
        if seed_builtins:
            self._seed_builtins()
        if attach_window_synapse:
            self._attach_window_synapse()

    @property
    def apps_dir(self) -> Path:
        return self._apps_dir

    def bind_bus(self, bus: Any) -> None:
        self._bus = bus
        if self._win32_window_synapse is not None:
            self._win32_window_synapse.bind_bus(bus)

    def _on_window_context_update(self, context: dict[str, Any]) -> None:
        with self._lock:
            self._last_window_context = dict(context)

    def _attach_window_synapse(self) -> Win32WindowMiniappsSynapse:
        if self._win32_window_synapse is not None:
            self.detach_window_synapse()
        syn = register_window_miniapps_synapse(self, bus=self._bus)
        syn.register_callback(self._on_window_context_update, slug="*")
        self._win32_window_synapse = syn
        return syn

    def detach_window_synapse(self) -> None:
        if self._win32_window_synapse is not None:
            self._win32_window_synapse.detach()
            self._win32_window_synapse = None

    def get_window_context(self) -> dict[str, Any]:
        if isinstance(self._win32_window_synapse, Win32WindowMiniappsSynapse):
            return self._win32_window_synapse.current_context()
        return {}

    def update_window_context_overlay(
        self,
        slug: str,
        context: Mapping[str, Any],
        *,
        command: Mapping[str, Any] | None = None,
    ) -> bool:
        """Store an in-memory window-context/command shim overlay without mutating index.html on disk."""
        clean = _clean_slug(slug)
        if not clean:
            return False
        with self._lock:
            existing = dict(self._window_shim_overlays.get(clean) or {})
            existing["context"] = dict(context)
            if command is not None:
                existing["command"] = dict(command)
            self._window_shim_overlays[clean] = existing
            return True

    def get_window_context_overlay(self, slug: str) -> dict[str, Any]:
        """Return the in-memory shim overlay for slug, falling back to live window context."""
        clean = _clean_slug(slug)
        with self._lock:
            ov = self._window_shim_overlays.get(clean)
            if ov is not None:
                return {
                    "context": dict(ov.get("context") or {}),
                    "command": dict(ov["command"]) if isinstance(ov.get("command"), Mapping) else None,
                }
        return {"context": self.get_window_context(), "command": None}

    def _seed_builtins(self) -> None:
        with self._lock:
            self._apps_dir.mkdir(parents=True, exist_ok=True)
            for item in BUILTIN_MINIAPPS:
                slug = str(item["slug"])
                app_dir = self._apps_dir / slug
                if (app_dir / "app.json").is_file() and (app_dir / "index.html").is_file():
                    continue
                self._write_app_unlocked(
                    slug=slug,
                    title=str(item["title"]),
                    html_code=str(item["html"]),
                    description=str(item["description"]),
                    icon=str(item["icon"]),
                    category=str(item["category"]),
                    initial_state=dict(item.get("initial_state") or {}),
                    builtin=True,
                )

    def _write_app_unlocked(
        self,
        *,
        slug: str,
        title: str,
        html_code: str,
        description: str,
        icon: str,
        category: str,
        initial_state: Mapping[str, Any] | None,
        builtin: bool = False,
    ) -> dict[str, Any]:
        app_dir = self._apps_dir / slug
        app_dir.mkdir(parents=True, exist_ok=True)
        meta_path = app_dir / "app.json"
        html_path = app_dir / "index.html"
        state_path = app_dir / "state.json"

        now = time.time()
        existing_meta: dict[str, Any] = {}
        if meta_path.is_file():
            try:
                existing_meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except Exception:
                existing_meta = {}

        final_html = inject_kiri_state_shim(slug, html_code)
        tmp_html = html_path.with_suffix(".tmp")
        tmp_html.write_text(final_html, encoding="utf-8")
        os.replace(tmp_html, html_path)

        if not state_path.is_file():
            state_obj = dict(initial_state) if isinstance(initial_state, Mapping) else {}
            tmp_st = state_path.with_suffix(".tmp")
            tmp_st.write_text(json.dumps(state_obj, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp_st, state_path)
        elif initial_state is not None:
            tmp_st = state_path.with_suffix(".tmp")
            tmp_st.write_text(json.dumps(dict(initial_state), ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp_st, state_path)

        meta = {
            "slug": slug,
            "title": str(title or slug).strip(),
            "description": str(description or "").strip(),
            "icon": str(icon or "sparkles").strip(),
            "category": str(category or "Utility").strip(),
            "builtin": bool(existing_meta.get("builtin", builtin)),
            "created_at": float(existing_meta.get("created_at", now)),
            "updated_at": now,
        }
        tmp_meta = meta_path.with_suffix(".tmp")
        tmp_meta.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp_meta, meta_path)
        return meta

    def list_apps(self) -> list[dict[str, Any]]:
        with self._lock:
            if not self._apps_dir.is_dir():
                return []
            out: list[dict[str, Any]] = []
            for child in sorted(self._apps_dir.iterdir()):
                if not child.is_dir():
                    continue
                meta_path = child / "app.json"
                if not meta_path.is_file():
                    continue
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    if isinstance(meta, dict):
                        meta.setdefault("slug", child.name)
                        out.append(meta)
                except Exception:
                    continue
            out.sort(key=lambda a: (bool(a.get("builtin", False)), -float(a.get("updated_at", 0.0))))
            return out

    def get_app(self, slug: str) -> dict[str, Any] | None:
        clean = _clean_slug(slug)
        if not clean:
            return None
        with self._lock:
            app_dir = self._apps_dir / clean
            meta_path = app_dir / "app.json"
            html_path = app_dir / "index.html"
            if not meta_path.is_file() or not html_path.is_file():
                return None
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            raw_html = html_path.read_text(encoding="utf-8")
            overlay = self.get_window_context_overlay(clean)
            meta["html"] = inject_window_context_shim(
                clean,
                raw_html,
                overlay.get("context") or None,
                command=overlay.get("command"),
            )
            meta["state"] = self.get_state(clean)
            return meta

    def publish_app(
        self,
        slug: str,
        title: str,
        html_code: str,
        *,
        description: str = "",
        icon: str = "sparkles",
        category: str = "Utility",
        initial_state: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        clean = _clean_slug(slug)
        if not _VALID_SLUG_RE.match(clean):
            return {"ok": False, "error": f"Invalid app slug: {slug!r}"}
        if not str(html_code or "").strip():
            return {"ok": False, "error": "html_code must not be empty."}
        with self._lock:
            meta = self._write_app_unlocked(
                slug=clean,
                title=title,
                html_code=html_code,
                description=description,
                icon=icon,
                category=category,
                initial_state=initial_state,
                builtin=False,
            )
        if self._bus is not None and hasattr(self._bus, "emit_nowait"):
            try:
                self._bus.emit_nowait(
                    Event(topic="miniapp.published", payload=dict(meta), source="miniapps", priority=Priority.NORMAL)
                )
            except Exception:
                pass
        return {"ok": True, "app": meta}

    def delete_app(self, slug: str) -> bool:
        clean = _clean_slug(slug)
        if not clean:
            return False
        with self._lock:
            app_dir = self._apps_dir / clean
            if not app_dir.is_dir():
                return False
            shutil.rmtree(app_dir, ignore_errors=True)
            self._window_shim_overlays.pop(clean, None)
            return not app_dir.exists()

    def get_state(self, slug: str) -> dict[str, Any]:
        clean = _clean_slug(slug)
        if not clean:
            return {}
        with self._lock:
            st_path = self._apps_dir / clean / "state.json"
            if not st_path.is_file():
                return {}
            try:
                raw = json.loads(st_path.read_text(encoding="utf-8"))
                return dict(raw) if isinstance(raw, dict) else {}
            except Exception:
                return {}

    def set_state(self, slug: str, state: Mapping[str, Any]) -> dict[str, Any]:
        clean = _clean_slug(slug)
        if not clean:
            return {"ok": False, "error": "Invalid slug."}
        with self._lock:
            app_dir = self._apps_dir / clean
            if not app_dir.is_dir():
                return {"ok": False, "error": f"Mini-app not found: {clean!r}"}
            st_obj = dict(state) if isinstance(state, Mapping) else {}
            st_path = app_dir / "state.json"
            tmp = st_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(st_obj, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, st_path)
            return {"ok": True, "slug": clean, "state": st_obj}

    def register_miniapp_tools(self, registry: ToolRegistry) -> AppStudioEngine:
        """Register Mini-App tools bound to this engine idempotently."""
        if hasattr(registry, "get") and registry.get("app_studio_publish") is not None:
            return self
        return register_miniapp_tools(registry, engine=self)

    def publish_diagnostic_app(
        self,
        slug: str,
        title: str,
        html_code: str,
        *,
        description: str = "",
        icon: str = "activity",
        incident: Mapping[str, Any] | None = None,
        drama_tier: str = "imperious",
        max_history: int = 20,
    ) -> dict[str, Any]:
        """Publish or update a diagnostic Mini-App while preserving notes and incident history."""
        clean = _clean_slug(slug)
        if not _VALID_SLUG_RE.match(clean):
            return {"ok": False, "error": f"Invalid app slug: {slug!r}"}
        existing = self.get_state(clean)
        history = list(existing.get("history") or [])
        if incident is not None:
            history.append(dict(incident))
        cap = max(1, int(max_history))
        if len(history) > cap:
            history = history[-cap:]
        merged_state: dict[str, Any] = {
            **existing,
            "notes": str(existing.get("notes") or ""),
            "resolved": False,
            "drama_tier": str(drama_tier or "imperious"),
            "occurrences": len(history),
            "history": history,
            "last_updated": time.time(),
        }
        res = self.publish_app(
            clean,
            title,
            html_code,
            description=description,
            icon=icon,
            category="Diagnostics",
            initial_state=merged_state,
        )
        if res.get("ok") and self._bus is not None and hasattr(self._bus, "emit_nowait"):
            try:
                self._bus.emit_nowait(
                    Event(
                        topic="miniapp.diagnostic.spawned",
                        payload={
                            **dict(res.get("app") or {}),
                            "drama_tier": merged_state["drama_tier"],
                            "occurrences": merged_state["occurrences"],
                        },
                        source="miniapps",
                        priority=Priority.NORMAL,
                    )
                )
            except Exception:
                pass
        if res.get("ok"):
            res["state"] = merged_state
            res["url"] = f"/api/apps/{clean}"
        return res


_GLOBAL_APP_STUDIO: AppStudioEngine | None = None


def get_app_studio_engine() -> AppStudioEngine:
    global _GLOBAL_APP_STUDIO
    if _GLOBAL_APP_STUDIO is None:
        _GLOBAL_APP_STUDIO = AppStudioEngine()
    return _GLOBAL_APP_STUDIO


def register_miniapp_tools(
    registry: ToolRegistry,
    engine: AppStudioEngine | None = None,
) -> AppStudioEngine:
    """Register `app_studio_publish` and `app_studio_manage` for Kiri's Generative Mini-App Studio."""
    eng = engine or get_app_studio_engine()
    if eng._win32_window_synapse is None:
        register_window_miniapps_synapse(eng, bus=eng._bus)

    async def _handle_publish(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        if ctx.bus is not None and eng._bus is None:
            eng.bind_bus(ctx.bus)
        res = await asyncio.to_thread(
            eng.publish_app,
            str(args.get("slug") or ""),
            str(args.get("title") or ""),
            str(args.get("html_code") or args.get("html") or ""),
            description=str(args.get("description") or ""),
            icon=str(args.get("icon") or "sparkles"),
            category=str(args.get("category") or "Utility"),
            initial_state=args.get("initial_state") if isinstance(args.get("initial_state"), Mapping) else None,
        )
        return ToolResult(ok=bool(res.get("ok")), output=json.dumps(res, ensure_ascii=False), summary=f"publish miniapp {args.get('slug')}")

    async def _handle_manage(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
        action = str(args.get("action") or "list").strip().lower()
        slug = str(args.get("slug") or "").strip()
        if action == "list":
            apps = eng.list_apps()
            return ToolResult(ok=True, output=json.dumps({"ok": True, "count": len(apps), "apps": apps}, ensure_ascii=False), summary=f"{len(apps)} mini-app(s)")
        if action == "get":
            app = eng.get_app(slug)
            if app is None:
                return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Mini-app not found: {slug!r}"}), summary="not found")
            return ToolResult(ok=True, output=json.dumps({"ok": True, "app": app}, ensure_ascii=False), summary=f"loaded miniapp {slug}")
        if action == "delete":
            ok = eng.delete_app(slug)
            return ToolResult(ok=ok, output=json.dumps({"ok": ok, "deleted": slug}), summary=f"delete miniapp {slug}")
        if action == "get_state":
            return ToolResult(ok=True, output=json.dumps({"ok": True, "slug": slug, "state": eng.get_state(slug)}, ensure_ascii=False), summary=f"state {slug}")
        if action == "set_state":
            st = args.get("state") if isinstance(args.get("state"), Mapping) else {}
            res = eng.set_state(slug, st)
            return ToolResult(ok=bool(res.get("ok")), output=json.dumps(res, ensure_ascii=False), summary=f"set_state {slug}")
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Unknown app_studio_manage action: {action!r}"}), summary="invalid action")

    def _manage_tier(args: dict[str, Any]) -> ToolTier:
        act = str(args.get("action") or "list").strip().lower()
        return ToolTier.READ_ONLY if act in ("list", "get", "get_state") else ToolTier.SAFE_WRITE

    async def _handle_window_context(_args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
        payload = {"ok": True, "window_context": eng.get_window_context()}
        return ToolResult(ok=True, output=json.dumps(payload, ensure_ascii=False), summary="window_context")

    async def _handle_desktop_action(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        if ctx.bus is not None and eng._bus is None:
            eng.bind_bus(ctx.bus)
        syn = eng._win32_window_synapse
        if not isinstance(syn, Win32WindowMiniappsSynapse):
            syn = register_window_miniapps_synapse(eng, bus=eng._bus)
        cmd = str(args.get("command") or "").strip().lower()
        if cmd == "bind_trigger":
            res = syn.bind_desktop_trigger(
                slug=str(args.get("slug") or ""),
                event_kind=str(args.get("event_kind") or "fullscreen_enter"),
                action_name=str(args.get("action_name") or ""),
                payload=args.get("payload") if isinstance(args.get("payload"), Mapping) else None,
                process_pattern=str(args.get("process_pattern") or ""),
                title_pattern=str(args.get("title_pattern") or ""),
                trigger_id=str(args.get("trigger_id") or ""),
            )
        elif cmd == "clear_trigger":
            res = syn.clear_desktop_trigger(
                trigger_id=str(args.get("trigger_id") or ""),
                slug=str(args.get("slug") or ""),
            )
        else:
            res = syn.dispatch_desktop_action(
                slug=str(args.get("slug") or ""),
                command=cmd,
                action_name=str(args.get("action_name") or ""),
                payload=args.get("payload") if isinstance(args.get("payload"), Mapping) else None,
                persist=bool(args.get("persist", False)),
                confirm=bool(args.get("confirm", False)),
            )
        return ToolResult(ok=bool(res.get("ok")), output=json.dumps(res, ensure_ascii=False), summary=f"desktop_action {cmd}")

    def _desktop_action_tier(args: dict[str, Any]) -> ToolTier:
        cmd = str(args.get("command") or "").strip().lower()
        if cmd in ("adapt_layout", "dispatch_command") and not bool(args.get("persist", False)):
            return ToolTier.READ_ONLY
        return ToolTier.SAFE_WRITE

    registry.register(
        ToolSpec(
            name="app_studio_publish",
            description=(
                "Build and persist a standalone interactive HTML/JS Mini-App inside Kiri's App Studio. "
                "Automatically injects `window.kiriAppState = { load(), save(data) }` for durable state."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "slug": {"type": "string"},
                    "title": {"type": "string"},
                    "html_code": {"type": "string"},
                    "description": {"type": ["string", "null"]},
                    "icon": {"type": ["string", "null"]},
                    "category": {"type": ["string", "null"]},
                    "initial_state": {"type": ["object", "null"]},
                },
                "required": ["slug", "title", "html_code"],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_publish,
            mutating=True,
            worker_allowed=False,
            source="miniapps",
        )
    )
    registry.register(
        ToolSpec(
            name="app_studio_manage",
            description="Manage Kiri Mini-Apps: list, get, delete, get_state, or set_state.",
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["list", "get", "delete", "get_state", "set_state"]},
                    "slug": {"type": ["string", "null"]},
                    "state": {"type": ["object", "null"]},
                },
                "required": ["action"],
            },
            tier=ToolTier.SAFE_WRITE,
            tier_resolver=_manage_tier,
            handler=_handle_manage,
            mutating=True,
            worker_allowed=False,
            source="miniapps",
        )
    )
    registry.register(
        ToolSpec(
            name="app_studio_window_context",
            description="Read-only inspection of the current live desktop window and fullscreen context.",
            parameters={"type": "object", "properties": {}},
            tier=ToolTier.READ_ONLY,
            handler=_handle_window_context,
            mutating=False,
            worker_allowed=True,
            source="miniapps",
        )
    )
    registry.register(
        ToolSpec(
            name="app_studio_desktop_action",
            description=(
                "Send a bounded desktop layout adaptation or command into a mini-app's in-memory overlay, "
                "or bind/clear reactive window-transition triggers. Persisting to state.json requires confirm=true."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "command": {"type": "string", "enum": ["adapt_layout", "dispatch_command", "bind_trigger", "clear_trigger"]},
                    "slug": {"type": ["string", "null"]},
                    "action_name": {"type": ["string", "null"]},
                    "payload": {"type": ["object", "null"]},
                    "event_kind": {"type": ["string", "null"], "enum": ["fullscreen_enter", "fullscreen_exit", "window_focus", None]},
                    "process_pattern": {"type": ["string", "null"]},
                    "title_pattern": {"type": ["string", "null"]},
                    "trigger_id": {"type": ["string", "null"]},
                    "persist": {"type": ["boolean", "null"]},
                    "confirm": {"type": ["boolean", "null"]},
                },
                "required": ["command"],
            },
            tier=ToolTier.SAFE_WRITE,
            tier_resolver=_desktop_action_tier,
            handler=_handle_desktop_action,
            mutating=True,
            worker_allowed=False,
            source="miniapps",
        )
    )
    return eng
