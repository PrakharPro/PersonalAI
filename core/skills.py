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


def _parse_skill_md(text: str, *, default_slug: str) -> dict[str, Any]:
    raw = str(text or "")
    name = default_slug.replace("-", " ").title()
    description = ""
    triggers: list[str] = []
    body = raw.strip()

    if raw.startswith("---"):
        parts = raw.split("---", 2)
        if len(parts) == 3:
            fm, body_part = parts[1], parts[2]
            body = body_part.strip()
            for line in fm.splitlines():
                if ":" not in line:
                    continue
                k, v = line.split(":", 1)
                key = k.strip().lower()
                val = v.strip().strip('"').strip("'")
                if key == "name" and val:
                    name = val
                elif key == "description":
                    description = val
                elif key == "triggers":
                    triggers = [t.strip() for t in val.strip("[]").split(",") if t.strip()]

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
    def _scan_dir(directory: Path | None, *, is_builtin: bool) -> dict[str, dict[str, Any]]:
        found: dict[str, dict[str, Any]] = {}
        if directory is None or not directory.is_dir():
            return found
        for entry in sorted(directory.iterdir()):
            if not entry.is_dir():
                continue
            md_path = entry / "SKILL.md"
            if not md_path.is_file():
                continue
            try:
                parsed = _parse_skill_md(md_path.read_text(encoding="utf-8"), default_slug=entry.name)
                parsed["path"] = str(md_path)
                parsed["builtin"] = is_builtin
                found[parsed["slug"]] = parsed
            except OSError:
                continue
        return found

    def list_skills(self) -> list[dict[str, Any]]:
        merged = self._scan_dir(self.builtin_dir, is_builtin=True)
        merged.update(self._scan_dir(self.root_dir, is_builtin=False))
        return [merged[k] for k in sorted(merged.keys())]

    def read_skill(self, slug: str) -> dict[str, Any] | None:
        clean = _slugify(slug)
        user_md = self.root_dir / clean / "SKILL.md"
        if user_md.is_file():
            parsed = _parse_skill_md(user_md.read_text(encoding="utf-8"), default_slug=clean)
            parsed["path"] = str(user_md)
            parsed["builtin"] = False
            return parsed
        if self.builtin_dir is not None:
            builtin_md = self.builtin_dir / clean / "SKILL.md"
            if builtin_md.is_file():
                parsed = _parse_skill_md(builtin_md.read_text(encoding="utf-8"), default_slug=clean)
                parsed["path"] = str(builtin_md)
                parsed["builtin"] = True
                return parsed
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
        trig_list = [str(t).strip() for t in (triggers or []) if str(t).strip()]
        frontmatter = (
            "---\n"
            f"name: {str(name).strip()}\n"
            f"description: {str(description).strip()}\n"
            f"triggers: [{', '.join(trig_list)}]\n"
            "---\n\n"
            f"{str(instructions).strip()}\n"
        )
        md_path = skill_dir / "SKILL.md"
        md_path.write_text(frontmatter, encoding="utf-8")
        return {
            "slug": slug,
            "name": str(name).strip(),
            "description": str(description).strip(),
            "triggers": trig_list,
            "instructions": str(instructions).strip(),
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
