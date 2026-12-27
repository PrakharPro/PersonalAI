from __future__ import annotations

import json
import re
import shutil
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from core.synapses import skill_evolution_sibling
from core.synapses.skills_user_twin_synapse import promote_skill_to_shortcut
from core.tools import skill_compiler_executor
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

_SLUG_RE = re.compile(r"[^a-z0-9_-]+")
_SLASH_SKILL_RE = re.compile(r"(?:^|\s)/(?:skill:)?([a-zA-Z0-9_-]{2,60})\b")
_PARAM_NAME_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_-]{0,47}$")
_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("OpenAI/Anthropic API key", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")),
    ("GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("AWS access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b")),
    ("Slack token", re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b")),
    ("Private key block", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----")),
    (
        "Hardcoded credential",
        re.compile(
            r"(?i)(?:api[_-]?key|secret[_-]?key|access[_-]?token|password|passwd|bearer)\s*[:=]\s*[\"']?(?!\{\{)[A-Za-z0-9_./+=-]{12,}[\"']?"
        ),
    ),
)
_EPHEMERAL_SKILL_RE = re.compile(
    r"(?i)(?:\b(?:mtg|bb|ov|run|trial|ouro|job|sess|session|req|tmp)-[0-9a-f]{6,}\b"
    r"|\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"
    r"|\bexecute\s+accord\b"
    r"|\bobjective\s*:\s*audit\b"
    r"|\blockdown\s+l-?\d"
    r"|\bby\s+order\s+of\s+the\s+heavenly\s+principles\b)"
)
_STUB_STEP_RE = re.compile(
    r"^(?:follow learned sequence\.?|todo|tbd|placeholder|n/?a|none|\.{3,}|step\s*\d*)$",
    re.IGNORECASE,
)
_NON_STEP_SECTIONS: frozenset[str] = frozenset(
    {"parameters", "params", "inputs", "triggers", "quick run", "notes", "references", "metadata"}
)
_MARKDOWN_HEADING_RE = re.compile(r"^#{1,6}\s+(.+)$")
_NUMBERED_STEP_RE = re.compile(r"^\s*\d+[.)]\s+(.+)$")
_BULLET_STEP_RE = re.compile(r"^\s*[-*]\s+(.+)$")
_NUMBERED_HEADING_STEP_RE = re.compile(r"^\s*#{2,4}\s+\d+[.)]\s+(.+)$")
_SNAKE_TOOL_CALL_RE = re.compile(r"(?<![\w./\\\]])([a-z][a-z0-9]*(?:_[a-z0-9]+)+)\(")
_BACKTICK_TOOL_CALL_RE = re.compile(r"`([a-z][a-z0-9_.-]{1,63})\(")
_EXPLICIT_TOOL_MARKER_RE = re.compile(r"(?i)\b(?:tool|invoke|call)\s*[:`]\s*([a-z][a-z0-9_]{2,63})\b")
_BARE_SNAKE_STEP_RE = re.compile(r"^\s*\d+[.)]\s+`?([a-z][a-z0-9]*(?:_[a-z0-9]+)+)`?\s*$")
_SNAKE_NAME_RE = re.compile(r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)+$")
_GENERIC_TOOL_WORDS: frozenset[str] = frozenset(
    {"the", "this", "it", "skill", "step", "workflow", "all", "any", "and", "for", "with", "from", "into"}
)


_EPHEMERAL_SKILL_PATTERN_RE = re.compile(
    r"(?:\b(?:mtg|bb|ov|run|trial|cmp|bill|law|edict|disp|aud|prop|act)[-_][0-9a-f]{4,}\b"
    r"|\bexecute\s+accord\b"
    r"|\bobjective\s*:\s*audit\b"
    r"|\blockdown\s+l-?\d"
    r"|\bby\s+order\s+of\s+the\s+heavenly\s+principles\b"
    r"|\bpolitical\s+escalation\b"
    r"|\bautonomous\s+shade\b"
    r"|</?shade-"
    r"|\bbackground\s+agent\s+task\b"
    r"|\bcuriosity\s+wondering\b"
    r"|\bcrown\s+charter\b"
    r"|\bveto\s+override\b"
    r"|\bparliamentary\s+override\b"
    r"|\bstatutory\s+denominator\b)",
    re.IGNORECASE,
)


def _slugify(name: str) -> str:
    slug = _SLUG_RE.sub("-", str(name or "skill").strip().lower()).strip("-_")
    return slug[:60] or "skill"


def _normalize_lookup_slug(slug: Any) -> str:
    if not isinstance(slug, str):
        return ""
    return _SLUG_RE.sub("-", slug.strip().lower()).strip("-_")[:60]


def _validate_triggers(triggers: Any) -> list[str]:
    if triggers is None:
        return []
    if isinstance(triggers, (str, bytes)) or not isinstance(triggers, Iterable):
        raise ValueError("triggers must be an iterable of strings, not a bare string or scalar.")
    out: list[str] = []
    for item in triggers:
        if item is None:
            continue
        if not isinstance(item, str):
            raise ValueError("Each trigger must be a string.")
        cleaned = item.strip()
        if cleaned:
            out.append(cleaned)
    return out


def _validate_non_negative_int(value: Any, *, name: str) -> int:
    if value is None or isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer.")
    return value


def _validate_params(params: Any) -> list[str]:
    if params is None:
        return []
    if isinstance(params, (str, bytes)) or not isinstance(params, Iterable):
        raise ValueError("params must be an iterable of strings, not a bare string or scalar.")
    out: list[str] = []
    seen: set[str] = set()
    for item in params:
        if item is None:
            continue
        if not isinstance(item, str):
            raise ValueError("Each param name must be a string.")
        cleaned = item.strip()
        if not cleaned:
            continue
        if not _PARAM_NAME_RE.fullmatch(cleaned):
            raise ValueError(f"Invalid parameter name: {cleaned!r}")
        if cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return out


def _validate_optional_bool(value: Any, *, name: str) -> bool:
    if value is None:
        return False
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a boolean.")
    return value


def _validate_optional_automation_id(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError("automation_id must be a positive integer or null.")
    return value


def _parse_frontmatter_bool(raw_val: str) -> bool:
    return _parse_frontmatter_scalar(raw_val).strip().lower() in {"true", "1", "yes", "on"}


def _parse_frontmatter_optional_int(raw_val: str) -> int | None:
    val = _parse_frontmatter_scalar(raw_val).strip()
    if re.fullmatch(r"\d+", val):
        parsed = int(val)
        return parsed if parsed > 0 else None
    return None


def _render_skill_md(
    *,
    name: str,
    description: str,
    triggers: list[str],
    instructions: str,
    shortcut: bool = False,
    shortcut_label: str = "",
    source: str = "",
    verified: bool = False,
    run_prompt: str = "",
    automation_id: int | None = None,
    params: list[str] | None = None,
    playbook_signature: str = "",
) -> str:
    # Keep lines 1-3 strictly as name, description, triggers for full backward compatibility.
    fm_lines = [
        "---",
        f"name: {_format_frontmatter_scalar(name)}",
        f"description: {_format_frontmatter_scalar(description)}",
        f"triggers: {_format_frontmatter_list(triggers)}",
    ]
    if shortcut:
        fm_lines.append("shortcut: true")
    if shortcut_label:
        fm_lines.append(f"shortcut_label: {_format_frontmatter_scalar(shortcut_label)}")
    if source:
        fm_lines.append(f"source: {_format_frontmatter_scalar(source)}")
    if verified:
        fm_lines.append("verified: true")
    if run_prompt:
        fm_lines.append(f"run_prompt: {_format_frontmatter_scalar(run_prompt)}")
    if automation_id is not None:
        fm_lines.append(f"automation_id: {automation_id}")
    if params:
        fm_lines.append(f"params: {_format_frontmatter_list(params)}")
    if playbook_signature:
        fm_lines.append(f"playbook_signature: {_format_frontmatter_scalar(playbook_signature)}")
    fm_lines.append("---")
    return "\n".join(fm_lines) + f"\n\n{instructions}\n"


def _clean_step_text(raw: str) -> str:
    cleaned = raw.strip()
    if cleaned.startswith("**") and cleaned.endswith("**") and len(cleaned) > 4:
        cleaned = cleaned[2:-2].strip()
    if cleaned.startswith("`") and cleaned.endswith("`") and len(cleaned) > 2:
        cleaned = cleaned[1:-1].strip()
    return cleaned


def _is_actionable_step(step: str) -> bool:
    cleaned = _clean_step_text(step)
    if len(cleaned) < 4:
        return False
    if _STUB_STEP_RE.fullmatch(cleaned):
        return False
    if "(" in cleaned and ")" in cleaned:
        return True
    if _SNAKE_NAME_RE.fullmatch(cleaned):
        return True
    return len(cleaned.split()) >= 2


def _extract_actionable_steps(instructions: str) -> list[str]:
    numbered: list[str] = []
    bullets: list[str] = []
    headings: list[str] = []
    in_non_step_section = False

    for line in str(instructions or "").splitlines():
        hm = _MARKDOWN_HEADING_RE.match(line)
        if hm is not None:
            heading_txt = hm.group(1).strip()
            heading_low = re.sub(r"\s*\([^)]*\)\s*$", "", heading_txt).strip().lower()
            nhm = _NUMBERED_HEADING_STEP_RE.match(line)
            if nhm is not None:
                in_non_step_section = False
                cand = nhm.group(1).strip()
                if _is_actionable_step(cand):
                    headings.append(cand)
            else:
                in_non_step_section = heading_low in _NON_STEP_SECTIONS
            continue
        if in_non_step_section:
            continue
        nm = _NUMBERED_STEP_RE.match(line)
        if nm is not None:
            cand = nm.group(1).strip()
            if _is_actionable_step(cand):
                numbered.append(cand)
            continue
        bm = _BULLET_STEP_RE.match(line)
        if bm is not None:
            cand = bm.group(1).strip()
            if _is_actionable_step(cand):
                bullets.append(cand)

    if len(numbered) >= 2:
        return numbered
    if len(headings) >= 2:
        return headings
    if len(numbered) + len(bullets) >= 2:
        return numbered + bullets
    return numbered or headings or bullets


def _extract_referenced_tools(instructions: str, run_prompt: str = "") -> list[str]:
    found: list[str] = []
    seen: set[str] = set()

    def _add(name: str) -> None:
        clean = str(name or "").strip().lower()
        if not clean or clean in seen or clean in _GENERIC_TOOL_WORDS:
            return
        seen.add(clean)
        found.append(clean)

    combined = f"{instructions or ''}\n{run_prompt or ''}"
    for m in _SNAKE_TOOL_CALL_RE.finditer(combined):
        _add(m.group(1))
    for m in _BACKTICK_TOOL_CALL_RE.finditer(combined):
        _add(m.group(1))
    for m in _EXPLICIT_TOOL_MARKER_RE.finditer(combined):
        _add(m.group(1))
    for line in str(instructions or "").splitlines():
        bm = _BARE_SNAKE_STEP_RE.match(line)
        if bm is not None:
            _add(bm.group(1))
    return found


def _tool_exists_in_registry(tool_registry: Any, tool_name: str) -> tuple[bool, bool]:
    if hasattr(tool_registry, "get"):
        spec = tool_registry.get(tool_name)
        if spec is None:
            return False, False
        return True, getattr(spec, "tier", None) == ToolTier.BLOCKED
    if isinstance(tool_registry, Mapping):
        return (tool_name in tool_registry), False
    if isinstance(tool_registry, (set, frozenset, list, tuple)):
        return (tool_name in tool_registry), False
    return True, False


def _format_frontmatter_scalar(value: str) -> str:
    return json.dumps(str(value), ensure_ascii=False)


def _format_frontmatter_list(values: list[str]) -> str:
    return json.dumps([str(v) for v in values], ensure_ascii=False)


def _parse_frontmatter_scalar(raw_val: str) -> str:
    val = raw_val.strip()
    if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
        try:
            parsed = json.loads(val)
            if isinstance(parsed, str):
                return parsed
        except json.JSONDecodeError:
            inner = val[1:-1]
            if '"' not in inner.replace('\\"', ""):
                return inner
            return val
    if len(val) >= 2 and val[0] == "'" and val[-1] == "'":
        inner = val[1:-1]
        if "'" not in inner.replace("''", ""):
            return inner.replace("''", "'")
    return val


def _split_legacy_list(text: str) -> list[str]:
    items: list[str] = []
    buf: list[str] = []
    in_quote: str | None = None
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_quote is not None:
            if in_quote == '"' and ch == "\\" and i + 1 < n:
                buf.append(ch)
                buf.append(text[i + 1])
                i += 2
                continue
            if in_quote == "'" and ch == "'" and i + 1 < n and text[i + 1] == "'":
                buf.append("''")
                i += 2
                continue
            buf.append(ch)
            if ch == in_quote:
                in_quote = None
        else:
            if ch in ('"', "'") and not "".join(buf).strip():
                in_quote = ch
                buf.append(ch)
            elif ch == ",":
                items.append("".join(buf))
                buf = []
            else:
                buf.append(ch)
        i += 1
    if buf or items:
        items.append("".join(buf))
    return items


def _parse_frontmatter_list(raw_val: str) -> list[str]:
    val = raw_val.strip()
    if not val:
        return []
    if val.startswith("[") and val.endswith("]"):
        try:
            parsed = json.loads(val)
            if isinstance(parsed, list):
                return [str(t).strip() for t in parsed if str(t).strip()]
        except json.JSONDecodeError:
            pass
        inner = val[1:-1].strip()
        if not inner:
            return []
        tokens = _split_legacy_list(inner)
    else:
        tokens = _split_legacy_list(val)
    result: list[str] = []
    for tok in tokens:
        item = _parse_frontmatter_scalar(tok).strip()
        if item:
            result.append(item)
    return result


def _parse_skill_md(text: str, *, default_slug: str) -> dict[str, Any]:
    raw = str(text or "")
    name = default_slug.replace("-", " ").title()
    description = ""
    triggers: list[str] = []
    shortcut = False
    shortcut_label = ""
    source = ""
    verified = False
    run_prompt = ""
    automation_id: int | None = None
    params: list[str] = []
    playbook_signature = ""
    body = raw.strip()

    lines = raw.splitlines(keepends=True)
    if lines and lines[0].lstrip("\ufeff").strip() == "---":
        end_idx: int | None = None
        for idx in range(1, len(lines)):
            if lines[idx].strip() == "---":
                end_idx = idx
                break
        if end_idx is not None:
            fm_lines = lines[1:end_idx]
            body = "".join(lines[end_idx + 1 :]).strip()
            active_list_key: str | None = None
            for line in fm_lines:
                stripped = line.strip()
                if active_list_key is not None and stripped.startswith("- "):
                    item_raw = stripped[2:].strip()
                    if item_raw:
                        item = _parse_frontmatter_scalar(item_raw).strip()
                        if item:
                            if active_list_key == "triggers":
                                triggers.append(item)
                            elif active_list_key == "params":
                                params.append(item)
                    continue
                if ":" not in line:
                    if stripped:
                        active_list_key = None
                    continue
                active_list_key = None
                k, v = line.split(":", 1)
                key = k.strip().lower()
                if key == "name":
                    val = _parse_frontmatter_scalar(v)
                    if val:
                        name = val
                elif key == "description":
                    description = _parse_frontmatter_scalar(v)
                elif key == "triggers":
                    if v.strip():
                        triggers = _parse_frontmatter_list(v)
                    else:
                        triggers = []
                        active_list_key = "triggers"
                elif key == "shortcut":
                    shortcut = _parse_frontmatter_bool(v)
                elif key == "shortcut_label":
                    shortcut_label = _parse_frontmatter_scalar(v)
                elif key == "source":
                    source = _parse_frontmatter_scalar(v)
                elif key == "verified":
                    verified = _parse_frontmatter_bool(v)
                elif key == "run_prompt":
                    run_prompt = _parse_frontmatter_scalar(v)
                elif key == "automation_id":
                    automation_id = _parse_frontmatter_optional_int(v)
                elif key == "params":
                    if v.strip():
                        params = _parse_frontmatter_list(v)
                    else:
                        params = []
                        active_list_key = "params"
                elif key == "playbook_signature":
                    playbook_signature = _parse_frontmatter_scalar(v)

    return {
        "slug": default_slug,
        "name": name,
        "description": description,
        "triggers": triggers,
        "instructions": body,
        "shortcut": shortcut,
        "shortcut_label": shortcut_label,
        "source": source,
        "verified": verified,
        "run_prompt": run_prompt,
        "automation_id": automation_id,
        "params": params,
        "playbook_signature": playbook_signature,
    }


def _trigger_matches_text(trigger: str, text_low: str) -> bool:
    t = str(trigger or "").strip().lower()
    if not t:
        return False
    if t.startswith("/"):
        return bool(re.search(rf"(?:^|\s){re.escape(t)}(?:\b|\s|$)", text_low))
    if re.fullmatch(r"[a-z0-9_-]+", t):
        return bool(re.search(rf"\b{re.escape(t)}\b", text_low))
    return t in text_low


class SkillManager:
    """Manages teachable Markdown SOP skills with mtime caching, turn-0 trigger matching, and script discovery."""

    def __init__(self, root_dir: Path | None = None, *, builtin_dir: Path | None = None) -> None:
        if root_dir is not None:
            self.root_dir = Path(root_dir)
            self.builtin_dir: Path | None = Path(builtin_dir) if builtin_dir is not None else None
        else:
            repo_root = Path(__file__).resolve().parent.parent
            self.root_dir = repo_root / "data" / "skills"
            self.builtin_dir = Path(builtin_dir) if builtin_dir is not None else (repo_root / "skills")
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self._file_cache: dict[Path, tuple[tuple[int, int, int], dict[str, Any]]] = {}

    def _read_skill_file_cached(
        self,
        md_path: Path,
        *,
        default_slug: str,
        is_builtin: bool,
    ) -> dict[str, Any] | None:
        try:
            st = md_path.stat()
        except OSError:
            self._file_cache.pop(md_path, None)
            return None
        stat_sig = (int(st.st_mtime_ns), int(st.st_size), int(st.st_ctime_ns))
        cached = self._file_cache.get(md_path)
        if cached is not None and cached[0] == stat_sig:
            return dict(cached[1])
        try:
            text = md_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            self._file_cache.pop(md_path, None)
            return None
        parsed = _parse_skill_md(text, default_slug=default_slug)
        parsed["path"] = str(md_path)
        parsed["builtin"] = is_builtin
        scripts_dir = md_path.parent / "scripts"
        scripts: list[str] = []
        try:
            if scripts_dir.is_dir():
                scripts = [str(p) for p in sorted(scripts_dir.iterdir()) if p.is_file()]
        except OSError:
            scripts = []
        if scripts:
            parsed["scripts"] = scripts
        self._file_cache[md_path] = (stat_sig, dict(parsed))
        return parsed

    @staticmethod
    def _read_skill_file(
        md_path: Path,
        *,
        default_slug: str,
        is_builtin: bool,
    ) -> dict[str, Any] | None:
        try:
            text = md_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None
        parsed = _parse_skill_md(text, default_slug=default_slug)
        parsed["path"] = str(md_path)
        parsed["builtin"] = is_builtin
        return parsed

    def _scan_dir(self, directory: Path | None, *, is_builtin: bool) -> dict[str, dict[str, Any]]:
        found: dict[str, dict[str, Any]] = {}
        if directory is None:
            return found
        try:
            if not directory.is_dir():
                return found
            entries = sorted(directory.iterdir())
        except OSError:
            return found
        for entry in entries:
            try:
                if not entry.is_dir():
                    continue
                md_path = entry / "SKILL.md"
                if not md_path.is_file():
                    continue
            except OSError:
                continue
            parsed = self._read_skill_file_cached(md_path, default_slug=entry.name, is_builtin=is_builtin)
            if parsed is not None:
                found[parsed["slug"]] = parsed
        return found

    def list_skills(self) -> list[dict[str, Any]]:
        merged = self._scan_dir(self.builtin_dir, is_builtin=True)
        merged.update(self._scan_dir(self.root_dir, is_builtin=False))
        return [merged[k] for k in sorted(merged.keys())]

    def read_skill(self, slug: str) -> dict[str, Any] | None:
        clean = _normalize_lookup_slug(slug)
        if not clean:
            return None
        user_md = self.root_dir / clean / "SKILL.md"
        try:
            user_exists = user_md.is_file()
        except OSError:
            return None
        if user_exists:
            return self._read_skill_file_cached(user_md, default_slug=clean, is_builtin=False)
        if self.builtin_dir is not None:
            builtin_md = self.builtin_dir / clean / "SKILL.md"
            try:
                builtin_exists = builtin_md.is_file()
            except OSError:
                return None
            if builtin_exists:
                return self._read_skill_file_cached(builtin_md, default_slug=clean, is_builtin=True)
        return None

    def create_skill(
        self,
        *,
        name: str,
        description: str,
        instructions: str,
        triggers: list[str] | None = None,
        slug_override: str | None = None,
        shortcut: bool = False,
        shortcut_label: str | None = None,
        source: str | None = None,
        verified: bool = False,
        run_prompt: str | None = None,
        automation_id: int | None = None,
        params: list[str] | None = None,
        playbook_signature: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Skill name must be a non-empty string.")
        if slug_override is not None:
            if not isinstance(slug_override, str):
                raise ValueError("slug_override must be a non-empty valid slug string.")
            slug = _normalize_lookup_slug(slug_override)
            if not slug:
                raise ValueError("slug_override must be a non-empty valid slug string.")
        else:
            slug = _slugify(name)
        trig_list = _validate_triggers(triggers)
        eff_shortcut = _validate_optional_bool(shortcut, name="shortcut")
        eff_verified = _validate_optional_bool(verified, name="verified")
        eff_auto_id = _validate_optional_automation_id(automation_id)
        eff_params = _validate_params(params)
        eff_shortcut_label = str(shortcut_label).strip() if shortcut_label is not None else ""
        eff_source = str(source).strip() if source is not None else ""
        eff_run_prompt = str(run_prompt).strip() if run_prompt is not None else ""
        eff_sig = str(playbook_signature).strip() if playbook_signature is not None else ""

        skill_dir = self.root_dir / slug
        skill_dir.mkdir(parents=True, exist_ok=True)
        clean_name = name.strip() or slug.replace("-", " ").title()
        clean_description = str(description if description is not None else "").strip()
        clean_instructions = str(instructions if instructions is not None else "").strip()
        frontmatter = _render_skill_md(
            name=clean_name,
            description=clean_description,
            triggers=trig_list,
            instructions=clean_instructions,
            shortcut=eff_shortcut,
            shortcut_label=eff_shortcut_label,
            source=eff_source,
            verified=eff_verified,
            run_prompt=eff_run_prompt,
            automation_id=eff_auto_id,
            params=eff_params,
            playbook_signature=eff_sig,
        )
        md_path = skill_dir / "SKILL.md"
        md_path.write_text(frontmatter, encoding="utf-8")
        self._file_cache.pop(md_path, None)
        return self.read_skill(slug) or {
            "slug": slug,
            "name": clean_name,
            "description": clean_description,
            "triggers": trig_list,
            "instructions": clean_instructions,
            "shortcut": eff_shortcut,
            "shortcut_label": eff_shortcut_label,
            "source": eff_source,
            "verified": eff_verified,
            "run_prompt": eff_run_prompt,
            "automation_id": eff_auto_id,
            "params": eff_params,
            "playbook_signature": eff_sig,
            "path": str(md_path),
            "builtin": False,
        }

    def crystallize_from_pattern(
        self,
        *,
        name: str,
        description: str,
        steps: Sequence[str],
        triggers: Sequence[str] | None = None,
        slug_override: str | None = None,
        source: str = "steward",
        playbook_signature: str = "",
        shortcut: bool = True,
        shortcut_label: str | None = None,
        run_prompt: str | None = None,
        params: Sequence[str] | None = None,
        tool_registry: Any = None,
    ) -> dict[str, Any]:
        """Validate and idempotently crystallize a repeated workflow pattern into a verified SKILL.md."""
        if not isinstance(name, str) or not name.strip():
            return {
                "ok": False,
                "created": False,
                "error": "Skill name must be a non-empty string.",
                "validation": None,
            }
        clean_name = name.strip()
        if slug_override is not None:
            slug = _normalize_lookup_slug(slug_override)
            if not slug:
                return {
                    "ok": False,
                    "created": False,
                    "error": "slug_override must be a non-empty valid slug string.",
                    "validation": None,
                }
        else:
            slug = _slugify(clean_name)

        clean_desc = str(description if description is not None else "").strip()
        clean_sig = str(playbook_signature or "").strip()
        if _EPHEMERAL_SKILL_PATTERN_RE.search(f"{clean_name} {clean_desc} {clean_sig}"):
            return {
                "ok": False,
                "created": False,
                "error": "epistemic_quarantine: ephemeral or Celestia theater pattern blocked",
                "validation": None,
            }
        clean_steps = [str(s or "").strip() for s in (steps or ()) if str(s or "").strip()]
        numbered = "\n".join(f"{idx}. {step}" for idx, step in enumerate(clean_steps, start=1))
        instructions = f"# {clean_name}\n\n## Steps\n{numbered}" if numbered else f"# {clean_name}"

        trig_list: list[str] = []
        seen_trigs: set[str] = set()
        for raw_trig in list(triggers or ()) + [f"/{slug}"]:
            t = str(raw_trig or "").strip()
            if not t:
                continue
            low = t.lower()
            if low not in seen_trigs:
                seen_trigs.add(low)
                trig_list.append(t)

        eff_params = list(params) if params is not None else []
        eff_shortcut_label = (str(shortcut_label).strip() if shortcut_label is not None else "") or clean_name[:64]
        eff_run_prompt = (str(run_prompt).strip() if run_prompt is not None else "") or (
            f"Run workflow skill /{slug}: {clean_name}"
        )
        eff_source = str(source or "steward").strip()

        for existing in self.list_skills():
            if existing.get("slug") == slug or (
                clean_sig and str(existing.get("playbook_signature") or "").strip() == clean_sig
            ):
                val_existing = self.validate_skill(str(existing["slug"]), tool_registry=tool_registry)
                return {
                    "ok": True,
                    "created": False,
                    "skill": existing,
                    "validation": val_existing,
                }

        candidate_payload = {
            "slug": slug,
            "name": clean_name,
            "description": clean_desc,
            "triggers": trig_list,
            "instructions": instructions,
            "shortcut": bool(shortcut),
            "shortcut_label": eff_shortcut_label,
            "source": eff_source,
            "verified": True,
            "run_prompt": eff_run_prompt,
            "params": eff_params,
            "playbook_signature": clean_sig,
        }
        val_pre = self.validate_skill(candidate_payload, tool_registry=tool_registry)
        if not val_pre.get("valid", False):
            return {
                "ok": False,
                "created": False,
                "error": "; ".join(val_pre.get("errors") or ["Skill validation failed."]),
                "validation": val_pre,
            }

        try:
            created_skill = self.create_skill(
                name=clean_name,
                description=clean_desc,
                instructions=instructions,
                triggers=trig_list,
                slug_override=slug,
                shortcut=bool(shortcut),
                shortcut_label=eff_shortcut_label,
                source=eff_source,
                verified=True,
                run_prompt=eff_run_prompt,
                params=eff_params,
                playbook_signature=clean_sig,
            )
        except ValueError as exc:
            return {
                "ok": False,
                "created": False,
                "error": str(exc),
                "validation": val_pre,
            }

        val_post = self.validate_skill(slug, tool_registry=tool_registry)
        if not val_post.get("valid", False):
            self.delete_skill(slug)
            return {
                "ok": False,
                "created": False,
                "error": "; ".join(val_post.get("errors") or ["Post-write skill validation failed."]),
                "validation": val_post,
            }

        return {
            "ok": True,
            "created": True,
            "skill": created_skill,
            "validation": val_post,
        }

    def edit_skill(
        self,
        slug: str,
        *,
        name: str | None = None,
        description: str | None = None,
        instructions: str | None = None,
        triggers: list[str] | None = None,
        old_text: str | None = None,
        new_text: str | None = None,
        shortcut: bool | None = None,
        shortcut_label: str | None = None,
        source: str | None = None,
        verified: bool | None = None,
        run_prompt: str | None = None,
        automation_id: int | None = None,
        clear_automation_id: bool = False,
        params: list[str] | None = None,
        playbook_signature: str | None = None,
    ) -> dict[str, Any]:
        """Update metadata or patch instructions on an existing skill (creating a user override if built-in)."""
        existing = self.read_skill(slug)
        if existing is None:
            raise KeyError(f"Skill not found: {slug}")
        if old_text is not None and not isinstance(old_text, str):
            raise ValueError("old_text must be a string.")
        eff_name = str(name).strip() if (name is not None and str(name).strip()) else str(existing.get("name") or slug)
        eff_desc = str(description).strip() if description is not None else str(existing.get("description") or "")
        eff_trigs = (
            _validate_triggers(triggers)
            if triggers is not None
            else list(existing.get("triggers") or [])
        )
        cur_body = str(existing.get("instructions") or "")
        if instructions is not None:
            eff_body = str(instructions).strip()
        elif old_text is not None and old_text:
            if old_text not in cur_body:
                raise ValueError(f"old_text not found in skill '{existing['slug']}' instructions.")
            eff_body = cur_body.replace(old_text, str(new_text or ""), 1).strip()
        else:
            eff_body = cur_body
        eff_shortcut = bool(existing.get("shortcut", False)) if shortcut is None else _validate_optional_bool(shortcut, name="shortcut")
        eff_shortcut_label = str(existing.get("shortcut_label") or "") if shortcut_label is None else str(shortcut_label).strip()
        eff_source = str(existing.get("source") or "") if source is None else str(source).strip()
        eff_verified = bool(existing.get("verified", False)) if verified is None else _validate_optional_bool(verified, name="verified")
        eff_run_prompt = str(existing.get("run_prompt") or "") if run_prompt is None else str(run_prompt).strip()
        if clear_automation_id:
            eff_auto_id = None
        elif automation_id is not None:
            eff_auto_id = _validate_optional_automation_id(automation_id)
        else:
            eff_auto_id = existing.get("automation_id")
        eff_params = list(existing.get("params") or []) if params is None else _validate_params(params)
        eff_sig = str(existing.get("playbook_signature") or "") if playbook_signature is None else str(playbook_signature).strip()

        return self.create_skill(
            name=eff_name,
            description=eff_desc,
            instructions=eff_body,
            triggers=eff_trigs,
            slug_override=str(existing["slug"]),
            shortcut=eff_shortcut,
            shortcut_label=eff_shortcut_label,
            source=eff_source,
            verified=eff_verified,
            run_prompt=eff_run_prompt,
            automation_id=eff_auto_id,
            params=eff_params,
            playbook_signature=eff_sig,
        )

    def _locate_skill_file(self, slug: str) -> Path | None:
        clean = _normalize_lookup_slug(slug)
        if not clean:
            return None
        user_md = self.root_dir / clean / "SKILL.md"
        try:
            if user_md.is_file():
                return user_md
        except OSError:
            return None
        if self.builtin_dir is not None:
            builtin_md = self.builtin_dir / clean / "SKILL.md"
            try:
                if builtin_md.is_file():
                    return builtin_md
            except OSError:
                return None
        return None

    def validate_skill(
        self,
        slug_or_payload: str | Mapping[str, Any],
        *,
        tool_registry: Any = None,
    ) -> dict[str, Any]:
        """Validate skill frontmatter round-trip, actionable steps, trigger matching, safety, and tool references."""
        errors: list[str] = []
        warnings: list[str] = []
        checks: dict[str, bool] = {
            "frontmatter_roundtrip": False,
            "actionable_steps": False,
            "trigger_smoke_test": False,
            "no_secrets_or_ephemeral": False,
            "tool_references": False,
        }
        unknown_tools: list[str] = []
        referenced_tools: list[str] = []
        actionable_steps: list[str] = []
        slug = ""
        raw_fm_ok = True

        if isinstance(slug_or_payload, str):
            slug = _normalize_lookup_slug(slug_or_payload)
            if not slug:
                return {
                    "ok": False,
                    "valid": False,
                    "slug": "",
                    "errors": ["Invalid skill slug."],
                    "warnings": warnings,
                    "step_count": 0,
                    "referenced_tools": referenced_tools,
                    "unknown_tools": unknown_tools,
                    "checks": checks,
                }
            md_path = self._locate_skill_file(slug)
            if md_path is None:
                return {
                    "ok": False,
                    "valid": False,
                    "slug": slug,
                    "errors": [f"Skill not found: {slug}"],
                    "warnings": warnings,
                    "step_count": 0,
                    "referenced_tools": referenced_tools,
                    "unknown_tools": unknown_tools,
                    "checks": checks,
                }
            try:
                raw_text = md_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                return {
                    "ok": False,
                    "valid": False,
                    "slug": slug,
                    "errors": [f"Unreadable SKILL.md: {exc}"],
                    "warnings": warnings,
                    "step_count": 0,
                    "referenced_tools": referenced_tools,
                    "unknown_tools": unknown_tools,
                    "checks": checks,
                }
            raw_lines = raw_text.splitlines()
            if not raw_lines or raw_lines[0].lstrip("\ufeff").strip() != "---":
                raw_fm_ok = False
                errors.append("SKILL.md is missing opening YAML frontmatter delimiter '---'.")
            elif not any(ln.strip() == "---" for ln in raw_lines[1:]):
                raw_fm_ok = False
                errors.append("SKILL.md frontmatter is missing closing delimiter '---'.")
            payload = self.read_skill(slug)
            if payload is None:
                return {
                    "ok": False,
                    "valid": False,
                    "slug": slug,
                    "errors": errors or [f"Skill not found: {slug}"],
                    "warnings": warnings,
                    "step_count": 0,
                    "referenced_tools": referenced_tools,
                    "unknown_tools": unknown_tools,
                    "checks": checks,
                }
        elif isinstance(slug_or_payload, Mapping):
            payload = dict(slug_or_payload)
            raw_slug = payload.get("slug")
            if isinstance(raw_slug, str) and raw_slug.strip():
                slug = _normalize_lookup_slug(raw_slug)
            else:
                slug = _slugify(str(payload.get("name") or ""))
        else:
            return {
                "ok": False,
                "valid": False,
                "slug": "",
                "errors": ["slug_or_payload must be a skill slug string or payload mapping."],
                "warnings": warnings,
                "step_count": 0,
                "referenced_tools": referenced_tools,
                "unknown_tools": unknown_tools,
                "checks": checks,
            }

        # 1. Frontmatter round-trip check
        rt_ok = raw_fm_ok
        raw_name = payload.get("name")
        clean_name = raw_name.strip() if isinstance(raw_name, str) else ""
        if not clean_name:
            rt_ok = False
            errors.append("Skill name must be a non-empty string.")
        clean_desc = str(payload.get("description") if payload.get("description") is not None else "").strip()
        clean_inst = str(payload.get("instructions") if payload.get("instructions") is not None else "").strip()
        trig_list: list[str] = []
        eff_shortcut = False
        eff_verified = False
        eff_auto_id: int | None = None
        eff_params: list[str] = []
        eff_shortcut_label = str(payload.get("shortcut_label") or "").strip()
        eff_source = str(payload.get("source") or "").strip()
        eff_run_prompt = str(payload.get("run_prompt") or "").strip()
        eff_sig = str(payload.get("playbook_signature") or "").strip()
        try:
            trig_list = _validate_triggers(payload.get("triggers"))
            eff_shortcut = _validate_optional_bool(payload.get("shortcut"), name="shortcut")
            eff_verified = _validate_optional_bool(payload.get("verified"), name="verified")
            eff_auto_id = _validate_optional_automation_id(payload.get("automation_id"))
            eff_params = _validate_params(payload.get("params"))
        except ValueError as exc:
            rt_ok = False
            errors.append(f"Invalid frontmatter metadata: {exc}")

        if rt_ok:
            rendered = _render_skill_md(
                name=clean_name,
                description=clean_desc,
                triggers=trig_list,
                instructions=clean_inst,
                shortcut=eff_shortcut,
                shortcut_label=eff_shortcut_label,
                source=eff_source,
                verified=eff_verified,
                run_prompt=eff_run_prompt,
                automation_id=eff_auto_id,
                params=eff_params,
                playbook_signature=eff_sig,
            )
            reparsed = _parse_skill_md(rendered, default_slug=slug)
            expected_fields = {
                "name": clean_name,
                "description": clean_desc,
                "triggers": trig_list,
                "instructions": clean_inst,
                "shortcut": eff_shortcut,
                "shortcut_label": eff_shortcut_label,
                "source": eff_source,
                "verified": eff_verified,
                "run_prompt": eff_run_prompt,
                "automation_id": eff_auto_id,
                "params": eff_params,
                "playbook_signature": eff_sig,
            }
            for fk, fv in expected_fields.items():
                if reparsed.get(fk) != fv:
                    rt_ok = False
                    errors.append(f"Frontmatter round-trip mismatch on field '{fk}'.")
        checks["frontmatter_roundtrip"] = rt_ok

        # 2. Actionable steps check (>= 2 actionable steps)
        actionable_steps = _extract_actionable_steps(clean_inst)
        if len(actionable_steps) >= 2:
            checks["actionable_steps"] = True
        else:
            errors.append(f"Skill must contain at least 2 actionable steps (found {len(actionable_steps)}).")

        # 3. Trigger-matching smoke test
        if not trig_list:
            errors.append("Skill must define at least 1 trigger.")
        else:
            trig_ok = True
            for trig in trig_list:
                if len(trig) < 2 or not any(ch.isalnum() for ch in trig):
                    trig_ok = False
                    errors.append(f"Trigger {trig!r} is too short or non-alphanumeric.")
                    continue
                pos_probe = f"{trig} now".lower() if trig.startswith("/") else f"please run {trig} now".lower()
                if not _trigger_matches_text(trig, pos_probe):
                    trig_ok = False
                    errors.append(f"Trigger {trig!r} failed positive smoke match.")
                if _trigger_matches_text(trig, "completely unrelated zzqvxy message"):
                    trig_ok = False
                    errors.append(f"Trigger {trig!r} falsely matched unrelated input.")
            checks["trigger_smoke_test"] = trig_ok

        # 4. Secret & ephemeral-ID rejection
        combined_text = "\n".join([clean_name, clean_desc, " ".join(trig_list), clean_inst, eff_run_prompt])
        safety_ok = True
        for label, pat in _SECRET_PATTERNS:
            if pat.search(combined_text):
                safety_ok = False
                errors.append(f"Detected potential {label} in skill content.")
        if _EPHEMERAL_SKILL_RE.search(combined_text):
            safety_ok = False
            errors.append("Detected ephemeral/internal ID or accord marker in skill content.")
        checks["no_secrets_or_ephemeral"] = safety_ok

        # 5. Tool reference validation
        referenced_tools = _extract_referenced_tools(clean_inst, eff_run_prompt)
        tools_ok = True
        if tool_registry is not None and referenced_tools:
            for tname in referenced_tools:
                exists, is_blocked = _tool_exists_in_registry(tool_registry, tname)
                if not exists:
                    tools_ok = False
                    unknown_tools.append(tname)
                    errors.append(f"Referenced tool '{tname}' is not registered in ToolRegistry.")
                elif is_blocked:
                    tools_ok = False
                    unknown_tools.append(tname)
                    errors.append(f"Referenced tool '{tname}' is BLOCKED.")
        checks["tool_references"] = tools_ok

        is_valid = len(errors) == 0
        return {
            "ok": is_valid,
            "valid": is_valid,
            "slug": slug,
            "errors": errors,
            "warnings": warnings,
            "step_count": len(actionable_steps),
            "referenced_tools": referenced_tools,
            "unknown_tools": unknown_tools,
            "checks": checks,
        }

    def list_shortcuts(self, *, verified_only: bool = False) -> list[dict[str, Any]]:
        """Return structured 1-click Command Center shortcut metadata for shortcut-enabled skills."""
        shortcuts: list[dict[str, Any]] = []
        for s in self.list_skills():
            if not bool(s.get("shortcut", False)):
                continue
            if verified_only and not bool(s.get("verified", False)):
                continue
            slug = str(s["slug"])
            name = str(s["name"])
            shortcuts.append(
                {
                    "slug": slug,
                    "name": name,
                    "shortcut_label": str(s.get("shortcut_label") or name),
                    "description": str(s.get("description") or ""),
                    "triggers": list(s.get("triggers") or []),
                    "params": list(s.get("params") or []),
                    "run_prompt": str(s.get("run_prompt") or f"Run skill /{slug}"),
                    "automation_id": s.get("automation_id"),
                    "verified": bool(s.get("verified", False)),
                    "source": str(s.get("source") or ""),
                    "playbook_signature": str(s.get("playbook_signature") or ""),
                    "builtin": bool(s.get("builtin", False)),
                }
            )
        return shortcuts

    def delete_skill(self, slug: str) -> bool:
        clean = _normalize_lookup_slug(slug)
        if not clean:
            return False
        skill_dir = self.root_dir / clean
        if not skill_dir.is_dir():
            return False
        md_path = skill_dir / "SKILL.md"
        self._file_cache.pop(md_path, None)
        shutil.rmtree(skill_dir, ignore_errors=True)
        return True

    def match_triggered_skills(self, user_text: str, *, max_matches: int = 3) -> list[dict[str, Any]]:
        """Return full skill payloads triggered on Turn 0 by `/skill:<slug>`, `/<slug>`, or frontmatter `triggers`."""
        limit = _validate_non_negative_int(max_matches, name="max_matches")
        if limit == 0 or not isinstance(user_text, str):
            return []
        raw = user_text.strip()
        if not raw:
            return []
        text_low = raw.lower()
        all_skills = self.list_skills()
        if not all_skills:
            return []

        by_slug = {s["slug"]: s for s in all_skills}
        matched: list[dict[str, Any]] = []
        seen: set[str] = set()

        for m in _SLASH_SKILL_RE.finditer(raw):
            cand_slug = _slugify(m.group(1))
            if cand_slug in by_slug and cand_slug not in seen:
                seen.add(cand_slug)
                matched.append(by_slug[cand_slug])
                if len(matched) >= limit:
                    return matched

        for s in all_skills:
            slug = s["slug"]
            if slug in seen:
                continue
            for trig in (s.get("triggers") or ()):
                if _trigger_matches_text(str(trig), text_low):
                    seen.add(slug)
                    matched.append(s)
                    break
            if len(matched) >= limit:
                break
        return matched

    def build_prompt_summary(self, *, max_items: int | None = None) -> str:
        skills = self.list_skills()
        if max_items is not None:
            limit = _validate_non_negative_int(max_items, name="max_items")
            if limit == 0:
                return ""
            skills = skills[:limit]
        if not skills:
            return ""
        lines: list[str] = []
        for s in skills:
            trigs = s.get("triggers") or []
            trig_hint = f" [triggers: {', '.join(str(t) for t in trigs[:4])}]" if trigs else ""
            lines.append(
                f"- {s['slug']} ({s['name']}): {s['description'] or 'Custom workflow'}{trig_hint}"
            )
        return "\n".join(lines)

    def compile(
        self,
        slug_or_skill: str | Mapping[str, Any],
        *,
        source: str | None = None,
        test_cases: Sequence[Mapping[str, Any]] | None = None,
        evolver: Any = None,
        domain: str | None = None,
        workspace_root: Path | None = None,
        persist: bool = False,
    ) -> dict[str, Any]:
        """Compile and behaviorally verify a skill by slug or inline mapping."""
        skill_dir: Path | None = None
        if isinstance(slug_or_skill, str):
            skill = self.read_skill(slug_or_skill)
            if skill is None:
                raise KeyError(f"Skill not found: {slug_or_skill}")
            if persist and not skill.get("builtin"):
                skill_dir = self.root_dir / str(skill["slug"])
            target: Mapping[str, Any] = skill
        else:
            target = slug_or_skill
            if persist and target.get("slug"):
                skill_dir = self.root_dir / _slugify(str(target["slug"]))
        if persist:
            report = skill_compiler_executor.compile_and_persist_skill(
                target, skill_dir=skill_dir, source=source, test_cases=test_cases,
                evolver=evolver, domain=domain, workspace_root=workspace_root,
            )
        else:
            report = skill_compiler_executor.verify_synthesized_skill(
                target, source=source, test_cases=test_cases,
                evolver=evolver, domain=domain, workspace_root=workspace_root,
            )
        self.last_compile_report = report
        return report

    def register_skill_tools(
        self, registry: ToolRegistry, *, new_skills: Sequence[Mapping[str, Any]] | None = None,
        evolver: Any = None, workspace_root: Path | None = None, twin: Any = None,
        _already_registered: bool = False,
    ) -> list[dict[str, Any]]:
        """Register skill tools, verify entries, and return shortcut promotions with reports."""
        if not _already_registered:
            return register_skill_tools(registry, skill_manager=self, new_skills=new_skills, evolver=evolver, workspace_root=workspace_root, twin=twin)
        reports: list[dict[str, Any]] = []
        for e in new_skills or ():
            ver = dict(skill_compiler_executor.verify_synthesized_skill(e, evolver=evolver, workspace_root=workspace_root))
            promo = promote_skill_to_shortcut(e, twin=twin, skill_manager=self, tool_registry=registry)
            ver["shortcut_promotion"] = promo
            ver["shortcut"] = promo.get("shortcut")
            reports.append(ver)
        self.last_verification_reports = reports
        self.last_promoted_shortcuts = [r["shortcut_promotion"] for r in reports]
        return reports


def _get_skill_mgr(ctx: ToolContext) -> SkillManager:
    mgr = getattr(ctx, "skill_manager", None)
    if isinstance(mgr, SkillManager):
        return mgr
    st = getattr(ctx, "state", None)
    st_mgr = getattr(st, "skill_manager", None) if st is not None else None
    if isinstance(st_mgr, SkillManager):
        ctx.skill_manager = st_mgr
        return st_mgr
    mgr = SkillManager()
    ctx.skill_manager = mgr
    return mgr


async def _handle_skill_create(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    safe_args = args if isinstance(args, Mapping) else {}
    mgr = _get_skill_mgr(ctx)
    raw_name = safe_args.get("name")
    if not isinstance(raw_name, str) or not raw_name.strip():
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "name is required"}), summary="missing name")
    raw_triggers = safe_args.get("triggers")
    if raw_triggers is not None and not isinstance(raw_triggers, list):
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": "triggers must be a list of strings."}),
            summary="invalid triggers",
        )
    raw_params = safe_args.get("params")
    if raw_params is not None and not isinstance(raw_params, list):
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": "params must be a list of strings."}),
            summary="invalid params",
        )
    try:
        sk = mgr.create_skill(
            name=raw_name.strip(),
            description=str(safe_args.get("description") or ""),
            instructions=str(safe_args.get("instructions") or ""),
            triggers=raw_triggers,
            shortcut=bool(safe_args.get("shortcut")) if safe_args.get("shortcut") is not None else False,
            shortcut_label=safe_args.get("shortcut_label") if isinstance(safe_args.get("shortcut_label"), str) else None,
            source=safe_args.get("source") if isinstance(safe_args.get("source"), str) else None,
            verified=bool(safe_args.get("verified")) if safe_args.get("verified") is not None else False,
            run_prompt=safe_args.get("run_prompt") if isinstance(safe_args.get("run_prompt"), str) else None,
            automation_id=safe_args.get("automation_id") if safe_args.get("automation_id") is not None else None,
            params=raw_params,
            playbook_signature=safe_args.get("playbook_signature") if isinstance(safe_args.get("playbook_signature"), str) else None,
        )
    except ValueError as exc:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary="invalid skill")
    st = getattr(ctx, "state", None)
    evolver = getattr(st, "prompt_evolver", None) if st is not None else None
    ws_raw = getattr(ctx, "active_workspace_path", None)
    lab_verification = skill_compiler_executor.verify_synthesized_skill(
        sk, evolver=evolver, workspace_root=Path(ws_raw) if ws_raw else None,
    )
    promoted_auto: dict[str, Any] | None = None
    mem = getattr(ctx, "memory", None)
    if sk.get("verified") and sk.get("shortcut") and mem is not None and hasattr(mem, "create_automation"):
        try:
            promoted_auto, _ = skill_evolution_sibling.promote_workflow_to_automation(mem, sk, skill_manager=mgr)
        except Exception:
            promoted_auto = None
    payload: dict[str, Any] = {"ok": True, "skill": sk, "lab_verification": lab_verification}
    if promoted_auto is not None:
        payload["automation_id"] = promoted_auto.get("id")
    return ToolResult(ok=True, output=json.dumps(payload, ensure_ascii=False), summary=f"saved skill {sk['slug']}")


async def _handle_skill_list(_args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    mgr = _get_skill_mgr(ctx)
    items = mgr.list_skills()
    compact = [
        {
            "slug": s["slug"],
            "name": s["name"],
            "description": s["description"],
            "triggers": s.get("triggers", []),
            "builtin": bool(s.get("builtin", False)),
            "scripts": s.get("scripts", []),
            "shortcut": bool(s.get("shortcut", False)),
            "shortcut_label": s.get("shortcut_label", ""),
            "verified": bool(s.get("verified", False)),
            "automation_id": s.get("automation_id"),
            "source": s.get("source", ""),
            "params": s.get("params", []),
        }
        for s in items
    ]
    return ToolResult(ok=True, output=json.dumps({"ok": True, "count": len(compact), "skills": compact}, ensure_ascii=False), summary=f"{len(compact)} skill(s)")


async def _handle_skill_read(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    safe_args = args if isinstance(args, Mapping) else {}
    mgr = _get_skill_mgr(ctx)
    raw_slug = safe_args.get("slug")
    if not isinstance(raw_slug, str) or not raw_slug.strip():
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "slug is required"}), summary="missing slug")
    slug = raw_slug.strip()
    sk = mgr.read_skill(slug)
    if sk is None:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Skill not found: {slug}"}), summary="not found")
    return ToolResult(ok=True, output=json.dumps({"ok": True, "skill": sk}, ensure_ascii=False), summary=f"read skill {sk['slug']}")


async def _handle_skill_delete(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    safe_args = args if isinstance(args, Mapping) else {}
    mgr = _get_skill_mgr(ctx)
    raw_slug = safe_args.get("slug")
    if not isinstance(raw_slug, str) or not raw_slug.strip():
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "slug is required"}), summary="missing slug")
    slug = raw_slug.strip()
    ok = mgr.delete_skill(slug)
    return ToolResult(ok=ok, output=json.dumps({"ok": ok, "slug": slug}), summary=f"deleted skill {slug}" if ok else "not found")


async def _handle_skill_manage(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    safe_args = args if isinstance(args, Mapping) else {}
    mgr = _get_skill_mgr(ctx)
    action = str(safe_args.get("action") or "list").strip().lower()
    if action == "list":
        return await _handle_skill_list(dict(safe_args), ctx)
    if action == "read":
        return await _handle_skill_read(dict(safe_args), ctx)
    if action == "create":
        return await _handle_skill_create(dict(safe_args), ctx)
    if action == "delete":
        return await _handle_skill_delete(dict(safe_args), ctx)
    if action == "shortcuts":
        verified_only = bool(safe_args.get("verified_only", False))
        items = mgr.list_shortcuts(verified_only=verified_only)
        return ToolResult(
            ok=True,
            output=json.dumps({"ok": True, "count": len(items), "shortcuts": items}, ensure_ascii=False),
            summary=f"{len(items)} shortcut(s)",
        )
    if action == "validate":
        tool_reg = getattr(ctx, "registry", None)
        if tool_reg is None:
            st = getattr(ctx, "state", None)
            tool_reg = getattr(st, "tool_registry", None) if st is not None else None
        raw_slug = safe_args.get("slug")
        has_inline = any(
            safe_args.get(k) is not None
            for k in ("instructions", "name", "description", "triggers", "run_prompt", "params")
        )
        if isinstance(raw_slug, str) and raw_slug.strip() and not has_inline:
            target: str | Mapping[str, Any] = raw_slug.strip()
        elif has_inline:
            target = {
                "slug": raw_slug.strip() if isinstance(raw_slug, str) else "",
                "name": safe_args.get("name") or "",
                "description": safe_args.get("description") or "",
                "instructions": safe_args.get("instructions") or "",
                "triggers": safe_args.get("triggers"),
                "shortcut": bool(safe_args.get("shortcut")) if safe_args.get("shortcut") is not None else False,
                "shortcut_label": safe_args.get("shortcut_label") or "",
                "run_prompt": safe_args.get("run_prompt") or "",
                "params": safe_args.get("params"),
            }
        else:
            return ToolResult(
                ok=False,
                output=json.dumps({"ok": False, "error": "slug or inline skill payload is required for validate"}),
                summary="missing target",
            )
        report = mgr.validate_skill(target, tool_registry=tool_reg)
        return ToolResult(
            ok=bool(report.get("valid", False)),
            output=json.dumps(report, ensure_ascii=False),
            summary=f"validated {report.get('slug')}: {'ok' if report.get('valid') else 'invalid'}",
        )
    if action == "edit":
        raw_slug = safe_args.get("slug") if safe_args.get("slug") is not None else safe_args.get("name")
        if not isinstance(raw_slug, str) or not raw_slug.strip():
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "slug is required for edit"}), summary="missing slug")
        raw_triggers = safe_args.get("triggers")
        if raw_triggers is not None and not isinstance(raw_triggers, list):
            return ToolResult(
                ok=False,
                output=json.dumps({"ok": False, "error": "triggers must be a list of strings."}),
                summary="invalid triggers",
            )
        raw_params = safe_args.get("params")
        if raw_params is not None and not isinstance(raw_params, list):
            return ToolResult(
                ok=False,
                output=json.dumps({"ok": False, "error": "params must be a list of strings."}),
                summary="invalid params",
            )
        slug = raw_slug.strip()
        try:
            updated = mgr.edit_skill(
                slug,
                name=safe_args.get("name") if isinstance(safe_args.get("name"), str) else None,
                description=safe_args.get("description") if isinstance(safe_args.get("description"), str) else None,
                instructions=safe_args.get("instructions") if isinstance(safe_args.get("instructions"), str) else None,
                triggers=raw_triggers,
                old_text=safe_args.get("old_text") if isinstance(safe_args.get("old_text"), str) else None,
                new_text=safe_args.get("new_text") if isinstance(safe_args.get("new_text"), str) else None,
                shortcut=safe_args.get("shortcut") if isinstance(safe_args.get("shortcut"), bool) else None,
                shortcut_label=safe_args.get("shortcut_label") if isinstance(safe_args.get("shortcut_label"), str) else None,
                source=safe_args.get("source") if isinstance(safe_args.get("source"), str) else None,
                verified=safe_args.get("verified") if isinstance(safe_args.get("verified"), bool) else None,
                run_prompt=safe_args.get("run_prompt") if isinstance(safe_args.get("run_prompt"), str) else None,
                automation_id=safe_args.get("automation_id") if safe_args.get("automation_id") is not None else None,
                params=raw_params,
                playbook_signature=safe_args.get("playbook_signature") if isinstance(safe_args.get("playbook_signature"), str) else None,
            )
        except KeyError as exc:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary="not found")
        except ValueError as exc:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary="patch mismatch")
        return ToolResult(
            ok=True,
            output=json.dumps({"ok": True, "skill": updated}, ensure_ascii=False),
            summary=f"updated skill {updated['slug']}",
        )
    if action == "compile":
        st = getattr(ctx, "state", None)
        evolver = getattr(st, "prompt_evolver", None) if st is not None else None
        ws_raw = getattr(ctx, "active_workspace_path", None)
        raw_slug = safe_args.get("slug")
        persist = bool(safe_args.get("persist", False))
        raw_source = safe_args.get("source") if isinstance(safe_args.get("source"), str) else None
        raw_cases = safe_args.get("test_cases") if isinstance(safe_args.get("test_cases"), list) else None
        has_inline = any(
            safe_args.get(k) is not None
            for k in ("instructions", "name", "description", "prompt_text", "params")
        )
        if isinstance(raw_slug, str) and raw_slug.strip() and not has_inline:
            compile_target: str | Mapping[str, Any] = raw_slug.strip()
        elif has_inline:
            compile_target = {
                "slug": raw_slug.strip() if isinstance(raw_slug, str) else "",
                "name": safe_args.get("name") or "",
                "description": safe_args.get("description") or "",
                "instructions": safe_args.get("instructions") or safe_args.get("prompt_text") or "",
                "params": safe_args.get("params") or [],
            }
        else:
            return ToolResult(
                ok=False,
                output=json.dumps({"ok": False, "error": "slug or inline skill payload is required for compile"}),
                summary="missing target",
            )
        try:
            report = mgr.compile(
                compile_target, source=raw_source, test_cases=raw_cases,
                evolver=evolver, workspace_root=Path(ws_raw) if ws_raw else None, persist=persist,
            )
        except KeyError as exc:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary="not found")
        return ToolResult(
            ok=bool(report.get("verified", False)),
            output=json.dumps(report, ensure_ascii=False),
            summary=f"compiled {report.get('slug')}: {'verified' if report.get('verified') else 'rejected'}",
        )
    return ToolResult(
        ok=False,
        output=json.dumps({"ok": False, "error": f"Unknown action {action!r} (expected list|read|create|edit|delete|validate|shortcuts|compile)."}),
        summary="invalid action",
    )


def _resolve_skill_manage_tier(args: dict[str, Any]) -> ToolTier:
    safe_args = args if isinstance(args, Mapping) else {}
    action = str(safe_args.get("action") or "list").strip().lower()
    if action in ("list", "read", "validate", "shortcuts"):
        return ToolTier.READ_ONLY
    if action == "compile" and not bool(safe_args.get("persist", False)):
        return ToolTier.READ_ONLY
    return ToolTier.SAFE_WRITE


def register_skill_tools(
    registry: ToolRegistry, *, skill_manager: SkillManager | None = None,
    new_skills: Sequence[Mapping[str, Any]] | None = None,
    evolver: Any = None, workspace_root: Path | None = None, twin: Any = None,
) -> list[dict[str, Any]]:
    """Register unified `skill_manage` tool plus hidden backward-compatible legacy skill tool aliases."""
    if registry is None:
        raise ValueError("registry must not be None.")
    registry.register(
        ToolSpec(
            name="skill_manage",
            description=(
                "Manage teachable workflow/SOP skills (`SKILL.md`): list, read, create, edit (full or old_text/new_text patch), "
                "delete, validate (frontmatter/steps/triggers/safety/tool checks), or list 1-click shortcuts."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["list", "read", "create", "edit", "delete", "validate", "shortcuts", "compile"],
                        "description": "Operation to perform.",
                    },
                    "slug": {"type": ["string", "null"], "description": "Skill slug (for read/edit/delete/validate)."},
                    "name": {"type": ["string", "null"], "description": "Skill display name (required for create; optional for edit/validate)."},
                    "description": {"type": ["string", "null"], "description": "Concise 1-line description."},
                    "instructions": {"type": ["string", "null"], "description": "Full Markdown SOP instructions."},
                    "triggers": {
                        "type": ["array", "null"],
                        "items": {"type": "string"},
                        "description": "Auto-activation phrases/keywords or /slash triggers.",
                    },
                    "old_text": {"type": ["string", "null"], "description": "Substring to replace when action='edit'."},
                    "new_text": {"type": ["string", "null"], "description": "Replacement text when action='edit'."},
                    "shortcut": {"type": ["boolean", "null"], "description": "Expose skill as a 1-click Command Center shortcut."},
                    "shortcut_label": {"type": ["string", "null"], "description": "Short display label for the 1-click shortcut button."},
                    "run_prompt": {"type": ["string", "null"], "description": "Ready-to-run prompt template executed by the shortcut."},
                    "params": {
                        "type": ["array", "null"],
                        "items": {"type": "string"},
                        "description": "Reusable {{param}} placeholder names extracted for the workflow.",
                    },
                    "verified_only": {"type": ["boolean", "null"], "description": "Filter action='shortcuts' to verified skills only."},
                    "persist": {"type": ["boolean", "null"], "description": "When action='compile', write verified scripts/compiled_skill.py."},
                },
                "required": ["action"],
            },
            tier=ToolTier.SAFE_WRITE,
            tier_resolver=_resolve_skill_manage_tier,
            handler=_handle_skill_manage,
            mutating=False,
            worker_allowed=True,
            source="skills",
        )
    )
    # Hidden backward-compatible aliases for direct callers / tests
    registry.register(
        ToolSpec(
            name="skill_create",
            description="Create a teachable skill.",
            parameters={
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "description": {"type": "string"},
                    "instructions": {"type": "string"},
                    "triggers": {"type": ["array", "null"], "items": {"type": "string"}},
                },
                "required": ["name"],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_skill_create,
            mutating=True,
            worker_allowed=False,
            source="skills",
            hidden_from_llm=True,
        )
    )
    registry.register(
        ToolSpec(
            name="skill_list",
            description="List all installed teachable skills.",
            parameters={"type": "object", "properties": {}},
            tier=ToolTier.READ_ONLY,
            handler=_handle_skill_list,
            mutating=False,
            worker_allowed=True,
            source="skills",
            hidden_from_llm=True,
        )
    )
    registry.register(
        ToolSpec(
            name="skill_read",
            description="Read the full instructions of a teachable skill by slug.",
            parameters={"type": "object", "properties": {"slug": {"type": "string"}}, "required": ["slug"]},
            tier=ToolTier.READ_ONLY,
            handler=_handle_skill_read,
            mutating=False,
            worker_allowed=True,
            source="skills",
            hidden_from_llm=True,
        )
    )
    registry.register(
        ToolSpec(
            name="skill_delete",
            description="Delete a teachable skill by slug.",
            parameters={"type": "object", "properties": {"slug": {"type": "string"}}, "required": ["slug"]},
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_skill_delete,
            mutating=True,
            worker_allowed=False,
            source="skills",
            hidden_from_llm=True,
        )
    )
    mgr = skill_manager if isinstance(skill_manager, SkillManager) else SkillManager()
    return mgr.register_skill_tools(
        registry, new_skills=new_skills, evolver=evolver, workspace_root=workspace_root, twin=twin, _already_registered=True,
    )
