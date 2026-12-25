from __future__ import annotations

import json
import re
import shutil
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

_SLUG_RE = re.compile(r"[^a-z0-9_-]+")
_SLASH_SKILL_RE = re.compile(r"(?:^|\s)/(?:skill:)?([a-zA-Z0-9_-]{2,60})\b")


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
            in_triggers_block = False
            for line in fm_lines:
                stripped = line.strip()
                if in_triggers_block and stripped.startswith("- "):
                    item_raw = stripped[2:].strip()
                    if item_raw:
                        item = _parse_frontmatter_scalar(item_raw).strip()
                        if item:
                            triggers.append(item)
                    continue
                if ":" not in line:
                    if stripped:
                        in_triggers_block = False
                    continue
                in_triggers_block = False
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
                        in_triggers_block = True

    return {
        "slug": default_slug,
        "name": name,
        "description": description,
        "triggers": triggers,
        "instructions": body,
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
        self._file_cache: dict[Path, tuple[int, dict[str, Any]]] = {}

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
        mtime_ns = int(st.st_mtime_ns)
        cached = self._file_cache.get(md_path)
        if cached is not None and cached[0] == mtime_ns:
            return dict(cached[1])
        try:
            text = md_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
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
        self._file_cache[md_path] = (mtime_ns, dict(parsed))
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
        skill_dir = self.root_dir / slug
        skill_dir.mkdir(parents=True, exist_ok=True)
        clean_name = name.strip() or slug.replace("-", " ").title()
        clean_description = str(description if description is not None else "").strip()
        clean_instructions = str(instructions if instructions is not None else "").strip()
        frontmatter = (
            "---\n"
            f"name: {_format_frontmatter_scalar(clean_name)}\n"
            f"description: {_format_frontmatter_scalar(clean_description)}\n"
            f"triggers: {_format_frontmatter_list(trig_list)}\n"
            "---\n\n"
            f"{clean_instructions}\n"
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
            "path": str(md_path),
            "builtin": False,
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
        return self.create_skill(
            name=eff_name,
            description=eff_desc,
            instructions=eff_body,
            triggers=eff_trigs,
            slug_override=str(existing["slug"]),
        )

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
    try:
        sk = mgr.create_skill(
            name=raw_name.strip(),
            description=str(safe_args.get("description") or ""),
            instructions=str(safe_args.get("instructions") or ""),
            triggers=raw_triggers,
        )
    except ValueError as exc:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary="invalid skill")
    return ToolResult(ok=True, output=json.dumps({"ok": True, "skill": sk}, ensure_ascii=False), summary=f"saved skill {sk['slug']}")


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
    return ToolResult(
        ok=False,
        output=json.dumps({"ok": False, "error": f"Unknown action {action!r} (expected list|read|create|edit|delete)."}),
        summary="invalid action",
    )


def _resolve_skill_manage_tier(args: dict[str, Any]) -> ToolTier:
    safe_args = args if isinstance(args, Mapping) else {}
    action = str(safe_args.get("action") or "list").strip().lower()
    if action in ("list", "read"):
        return ToolTier.READ_ONLY
    return ToolTier.SAFE_WRITE


def register_skill_tools(registry: ToolRegistry) -> None:
    """Register unified `skill_manage` tool plus hidden backward-compatible legacy skill tool aliases."""
    if registry is None:
        raise ValueError("registry must not be None.")
    registry.register(
        ToolSpec(
            name="skill_manage",
            description=(
                "Manage teachable workflow/SOP skills (`SKILL.md`): list, read, create, edit (full or old_text/new_text patch), or delete."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["list", "read", "create", "edit", "delete"],
                        "description": "Operation to perform.",
                    },
                    "slug": {"type": ["string", "null"], "description": "Skill slug (for read/edit/delete)."},
                    "name": {"type": ["string", "null"], "description": "Skill display name (required for create; optional for edit)."},
                    "description": {"type": ["string", "null"], "description": "Concise 1-line description."},
                    "instructions": {"type": ["string", "null"], "description": "Full Markdown SOP instructions."},
                    "triggers": {
                        "type": ["array", "null"],
                        "items": {"type": "string"},
                        "description": "Auto-activation phrases/keywords or /slash triggers.",
                    },
                    "old_text": {"type": ["string", "null"], "description": "Substring to replace when action='edit'."},
                    "new_text": {"type": ["string", "null"], "description": "Replacement text when action='edit'."},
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
