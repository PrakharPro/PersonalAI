from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any

from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

_SLUG_RE = re.compile(r"[^a-z0-9_-]+")


def _slugify(name: str) -> str:
    slug = _SLUG_RE.sub("-", str(name or "skill").strip().lower()).strip("-_")
    return slug[:60] or "skill"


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


class SkillManager:
    """Manages teachable Markdown SOP skills under `data/skills/<slug>/SKILL.md` and optional built-ins."""

    def __init__(self, root_dir: Path | None = None, *, builtin_dir: Path | None = None) -> None:
        if root_dir is not None:
            self.root_dir = Path(root_dir)
            self.builtin_dir: Path | None = Path(builtin_dir) if builtin_dir is not None else None
        else:
            repo_root = Path(__file__).resolve().parent.parent
            self.root_dir = repo_root / "data" / "skills"
            self.builtin_dir = Path(builtin_dir) if builtin_dir is not None else (repo_root / "skills")
        self.root_dir.mkdir(parents=True, exist_ok=True)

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

    @staticmethod
    def _scan_dir(directory: Path | None, *, is_builtin: bool) -> dict[str, dict[str, Any]]:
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
            parsed = SkillManager._read_skill_file(md_path, default_slug=entry.name, is_builtin=is_builtin)
            if parsed is not None:
                found[parsed["slug"]] = parsed
        return found

    def list_skills(self) -> list[dict[str, Any]]:
        merged = self._scan_dir(self.builtin_dir, is_builtin=True)
        merged.update(self._scan_dir(self.root_dir, is_builtin=False))
        return [merged[k] for k in sorted(merged.keys())]

    def read_skill(self, slug: str) -> dict[str, Any] | None:
        clean = _slugify(slug)
        user_md = self.root_dir / clean / "SKILL.md"
        try:
            user_exists = user_md.is_file()
        except OSError:
            return None
        if user_exists:
            return self._read_skill_file(user_md, default_slug=clean, is_builtin=False)
        if self.builtin_dir is not None:
            builtin_md = self.builtin_dir / clean / "SKILL.md"
            try:
                builtin_exists = builtin_md.is_file()
            except OSError:
                return None
            if builtin_exists:
                return self._read_skill_file(builtin_md, default_slug=clean, is_builtin=True)
        return None

    def create_skill(
        self,
        *,
        name: str,
        description: str,
        instructions: str,
        triggers: list[str] | None = None,
    ) -> dict[str, Any]:
        slug = _slugify(name)
        skill_dir = self.root_dir / slug
        skill_dir.mkdir(parents=True, exist_ok=True)
        clean_name = str(name).strip()
        clean_description = str(description).strip()
        clean_instructions = str(instructions).strip()
        trig_list = [str(t).strip() for t in (triggers or []) if str(t).strip()]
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
        return {
            "slug": slug,
            "name": clean_name,
            "description": clean_description,
            "triggers": trig_list,
            "instructions": clean_instructions,
            "path": str(md_path),
        }

    def delete_skill(self, slug: str) -> bool:
        clean = _slugify(slug)
        skill_dir = self.root_dir / clean
        if not skill_dir.is_dir():
            return False
        shutil.rmtree(skill_dir, ignore_errors=True)
        return True

    def build_prompt_summary(self, *, max_items: int = 20) -> str:
        skills = self.list_skills()[:max_items]
        if not skills:
            return ""
        lines = [
            f"- {s['slug']} ({s['name']}): {s['description'] or 'Custom workflow'} — call skill_read('{s['slug']}') when relevant"
            for s in skills
        ]
        return "\n".join(lines)


def _get_skill_mgr(ctx: ToolContext) -> SkillManager:
    mgr = getattr(ctx, "skill_manager", None)
    if isinstance(mgr, SkillManager):
        return mgr
    mgr = SkillManager()
    ctx.skill_manager = mgr
    return mgr


async def _handle_skill_create(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    mgr = _get_skill_mgr(ctx)
    name = str(args.get("name") or "").strip()
    if not name:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "name is required"}), summary="missing name")
    sk = mgr.create_skill(
        name=name,
        description=str(args.get("description") or ""),
        instructions=str(args.get("instructions") or ""),
        triggers=args.get("triggers") if isinstance(args.get("triggers"), list) else [],
    )
    return ToolResult(ok=True, output=json.dumps({"ok": True, "skill": sk}, ensure_ascii=False), summary=f"saved skill {sk['slug']}")


async def _handle_skill_list(_args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    mgr = _get_skill_mgr(ctx)
    items = mgr.list_skills()
    return ToolResult(ok=True, output=json.dumps({"ok": True, "count": len(items), "skills": items}, ensure_ascii=False), summary=f"{len(items)} skill(s)")


async def _handle_skill_read(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    mgr = _get_skill_mgr(ctx)
    slug = str(args.get("slug") or "").strip()
    sk = mgr.read_skill(slug)
    if sk is None:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Skill not found: {slug}"}), summary="not found")
    return ToolResult(ok=True, output=json.dumps({"ok": True, "skill": sk}, ensure_ascii=False), summary=f"read skill {sk['slug']}")


async def _handle_skill_delete(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    mgr = _get_skill_mgr(ctx)
    slug = str(args.get("slug") or "").strip()
    ok = mgr.delete_skill(slug)
    return ToolResult(ok=ok, output=json.dumps({"ok": ok, "slug": slug}), summary=f"deleted skill {slug}" if ok else "not found")


def register_skill_tools(registry: ToolRegistry) -> None:
    """Register Pack 5 teachable skill management tools."""
    registry.register(
        ToolSpec(
            name="skill_create",
            description="Teach Kiri a new reusable workflow/SOP skill stored in data/skills/<slug>/SKILL.md.",
            parameters={
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "description": {"type": "string"},
                    "instructions": {"type": "string"},
                    "triggers": {"type": ["array", "null"], "items": {"type": "string"}},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_skill_create,
            mutating=True,
            worker_allowed=False,
            source="skills",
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
        )
    )
    registry.register(
        ToolSpec(
            name="skill_read",
            description="Read the full instructions of a teachable skill by slug.",
            parameters={"type": "object", "properties": {"slug": {"type": "string"}}},
            tier=ToolTier.READ_ONLY,
            handler=_handle_skill_read,
            mutating=False,
            worker_allowed=True,
            source="skills",
        )
    )
    registry.register(
        ToolSpec(
            name="skill_delete",
            description="Delete a teachable skill by slug.",
            parameters={"type": "object", "properties": {"slug": {"type": "string"}}},
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_skill_delete,
            mutating=True,
            worker_allowed=False,
            source="skills",
        )
    )
