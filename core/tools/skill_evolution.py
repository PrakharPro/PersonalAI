from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")
_CALL_TOOL_RE = re.compile(r"\b([a-z][a-z0-9]*(?:_[a-z0-9]+)+)\(")
_BACKTICK_TOOL_RE = re.compile(r"`([a-z][a-z0-9]*(?:_[a-z0-9]+)+)`")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _normalize_semver(version: str) -> str:
    m = _SEMVER_RE.fullmatch(str(version or "").strip())
    return f"{int(m.group(1))}.{int(m.group(2))}.{int(m.group(3))}" if m else "1.0.0"


def _bump_semver(version: str, level: str = "minor") -> str:
    major, minor, patch = (int(p) for p in _normalize_semver(version).split("."))
    lvl = str(level or "minor").strip().lower()
    if lvl == "major": return f"{major + 1}.0.0"
    if lvl == "patch": return f"{major}.{minor}.{patch + 1}"
    return f"{major}.{minor + 1}.0"


def _extract_tool_deps(text: str) -> tuple[str, ...]:
    raw = str(text or "")
    return tuple(sorted(set(_CALL_TOOL_RE.findall(raw)) | set(_BACKTICK_TOOL_RE.findall(raw))))


def _rewrite_call_args(text: str, tool_name: str, arg_renames: Mapping[str, str]) -> str:
    if not arg_renames or not tool_name:
        return text
    pattern = re.compile(rf"\b{re.escape(tool_name)}\(")
    out: list[str] = []
    pos, length = 0, len(text)
    while pos < length:
        m = pattern.search(text, pos)
        if not m:
            out.append(text[pos:])
            break
        out.append(text[pos : m.end()])
        idx, depth, quote = m.end(), 1, None
        while idx < length and depth > 0:
            ch = text[idx]
            if quote is not None:
                if ch == "\\" and idx + 1 < length:
                    idx += 2
                    continue
                if ch == quote:
                    quote = None
            elif ch in ("'", '"'):
                quote = ch
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            idx += 1
        if depth == 0:
            inner = text[m.end() : idx - 1]
            for old_arg, new_arg in arg_renames.items():
                inner = re.sub(rf"(?<![\w.]){re.escape(old_arg)}(\s*=)", rf"{new_arg}\1", inner)
                inner = re.sub(rf'(["\']){re.escape(old_arg)}\1(\s*:)', rf'\1{new_arg}\1\2', inner)
            out.extend((inner, ")"))
            pos = idx
        else:
            out.append(text[m.end() :])
            pos = length
    return "".join(out)


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(f"{path.suffix}.tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, path)


def _collect_tool_names(registry: Any) -> set[str]:
    if registry is None:
        return set()
    for attr in ("list_specs", "names"):
        fn = getattr(registry, attr, None)
        if callable(fn):
            try:
                return {str(getattr(x, "name", x)).strip() for x in fn() if str(getattr(x, "name", x)).strip()}
            except Exception:
                pass
    raw_tools = getattr(registry, "_tools", None)
    return {str(k).strip() for k in raw_tools if str(k).strip()} if isinstance(raw_tools, Mapping) else set()


@dataclass
class SkillVersionRecord:
    """Tracked semver and migration provenance for a single skill."""
    skill_slug: str
    version: str = "1.0.0"
    tool_deps: tuple[str, ...] = ()
    migrated_from: str | None = None
    applied_migrations: tuple[str, ...] = ()
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_slug": self.skill_slug, "version": _normalize_semver(self.version),
            "tool_deps": list(self.tool_deps), "migrated_from": self.migrated_from,
            "applied_migrations": list(self.applied_migrations), "updated_at": self.updated_at or _utc_now_iso(),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SkillVersionRecord:
        mig_from = data.get("migrated_from")
        return cls(
            skill_slug=str(data.get("skill_slug") or "").strip(),
            version=_normalize_semver(str(data.get("version") or "1.0.0")),
            tool_deps=tuple(sorted({str(d).strip() for d in (data.get("tool_deps") or ()) if str(d).strip()})),
            migrated_from=str(mig_from).strip() if mig_from else None,
            applied_migrations=tuple(str(r).strip() for r in (data.get("applied_migrations") or ()) if str(r).strip()),
            updated_at=str(data.get("updated_at") or "").strip(),
        )


@dataclass
class ToolMigrationRule:
    """Declarative rule describing how callers migrate when a tool evolves."""
    rule_id: str
    from_tool: str
    to_tool: str
    from_version: str = "1.0.0"
    to_version: str = "2.0.0"
    arg_renames: dict[str, str] = field(default_factory=dict)
    breaking: bool = False
    transform: Callable[[str], str] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id, "from_tool": self.from_tool, "to_tool": self.to_tool,
            "from_version": _normalize_semver(self.from_version), "to_version": _normalize_semver(self.to_version),
            "arg_renames": dict(self.arg_renames), "breaking": bool(self.breaking), "has_transform": self.transform is not None,
        }


@dataclass
class MigrationReport:
    """Summary returned by migrate_callers()."""
    ok: bool
    scanned_skills: int = 0
    migrated_skills: list[str] = field(default_factory=list)
    version_bumps: dict[str, tuple[str, str]] = field(default_factory=dict)
    applied_rules: list[str] = field(default_factory=list)
    registered_tools: int = 0
    errors: list[str] = field(default_factory=list)
    dry_run: bool = False
    pending_migrations: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": bool(self.ok), "scanned_skills": int(self.scanned_skills),
            "migrated_skills": list(self.migrated_skills),
            "version_bumps": {k: [v[0], v[1]] for k, v in self.version_bumps.items()},
            "applied_rules": list(self.applied_rules),
            "registered_tools": int(self.registered_tools), "errors": list(self.errors),
            "dry_run": bool(self.dry_run), "pending_migrations": list(self.pending_migrations),
        }


class SkillEvolutionRegistry:
    """Owns skill version records, tool migration rules, and caller auto-migration."""

    def __init__(self, state_path: Path | str | None = None, *, rules: Sequence[ToolMigrationRule] = ()) -> None:
        self._state_path: Path | None = Path(state_path) if state_path is not None else None
        self._versions: dict[str, SkillVersionRecord] = {}
        self._rules: dict[str, ToolMigrationRule] = {}
        self._history: list[dict[str, Any]] = []
        for rule in rules:
            self.register_migration(rule)
        if self._state_path is not None and self._state_path.is_file():
            self.load(self._state_path)

    def register_migration(self, rule: ToolMigrationRule) -> None:
        self._rules[rule.rule_id] = rule

    def list_migrations(self) -> list[dict[str, Any]]:
        return [r.to_dict() for r in self._rules.values()]

    def register_skill_version(
        self, slug: str, *, version: str = "1.0.0", tool_deps: Sequence[str] = (),
        migrated_from: str | None = None, applied_migrations: Sequence[str] = (),
    ) -> SkillVersionRecord:
        clean = str(slug or "").strip()
        rec = SkillVersionRecord(
            clean, _normalize_semver(version),
            tuple(sorted({str(d).strip() for d in tool_deps if str(d).strip()})),
            str(migrated_from).strip() if migrated_from else None,
            tuple(str(r).strip() for r in applied_migrations if str(r).strip()), _utc_now_iso(),
        )
        self._versions[clean] = rec
        return rec

    def get_version(self, slug: str) -> SkillVersionRecord | None:
        return self._versions.get(str(slug or "").strip())

    def bump_version(
        self, slug: str, *, level: str = "minor", reason: str = "",
        applied_rules: Sequence[str] = (), tool_deps: Sequence[str] | None = None,
    ) -> SkillVersionRecord:
        clean = str(slug or "").strip()
        existing = self.get_version(clean) or self.register_skill_version(clean)
        old_ver, new_ver = existing.version, _bump_semver(existing.version, level=level)
        merged = list(existing.applied_migrations)
        for rid in applied_rules:
            r_clean = str(rid).strip()
            if r_clean and r_clean not in merged:
                merged.append(r_clean)
        deps = tuple(sorted({str(d).strip() for d in tool_deps if str(d).strip()})) if tool_deps is not None else existing.tool_deps
        rec = SkillVersionRecord(clean, new_ver, deps, old_ver, tuple(merged), _utc_now_iso())
        self._versions[clean] = rec
        self._history.append({
            "skill_slug": clean, "from_version": old_ver, "to_version": new_ver,
            "level": str(level or "minor").strip().lower(), "reason": str(reason or "").strip(),
            "applied_rules": [str(r).strip() for r in applied_rules if str(r).strip()],
            "timestamp": rec.updated_at,
        })
        return rec

    def list_versions(self) -> dict[str, dict[str, Any]]:
        return {slug: rec.to_dict() for slug, rec in sorted(self._versions.items())}

    def list_history(self, slug: str | None = None) -> list[dict[str, Any]]:
        if slug is None: return list(self._history)
        return [entry for entry in self._history if entry.get("skill_slug") == str(slug).strip()]

    def save(self, path: Path | None = None) -> None:
        target = Path(path) if path is not None else self._state_path
        if target is not None:
            _atomic_write_json(target, {
                "schema_version": 1, "versions": self.list_versions(),
                "history": self.list_history(), "migrations": self.list_migrations(),
            })

    def load(self, path: Path | None = None) -> None:
        target = Path(path) if path is not None else self._state_path
        if target is None or not target.is_file():
            return
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(data, Mapping):
            return
        if isinstance(data.get("versions"), Mapping):
            for slug, item in data["versions"].items():
                if isinstance(item, Mapping) and slug not in self._versions:
                    self._versions[str(slug)] = SkillVersionRecord.from_dict(item)
        if isinstance(data.get("history"), list) and not self._history:
            self._history = [dict(h) for h in data["history"] if isinstance(h, Mapping)]

    def migrate_text(self, text: str, *, rules: Sequence[ToolMigrationRule] | None = None) -> tuple[str, list[str]]:
        current, applied = str(text or ""), []
        for rule in (rules if rules is not None else self._rules.values()):
            updated = current
            if rule.from_tool:
                updated = re.sub(rf"\b{re.escape(rule.from_tool)}\(", f"{rule.to_tool}(", updated)
                updated = re.sub(rf"`{re.escape(rule.from_tool)}`", f"`{rule.to_tool}`", updated)
            if rule.arg_renames and rule.to_tool:
                updated = _rewrite_call_args(updated, rule.to_tool, rule.arg_renames)
            if rule.transform is not None:
                updated = rule.transform(updated)
            if updated != current:
                current = updated
                applied.append(rule.rule_id)
        return current, applied

    def migrate_callers(
        self, registry: Any = None, skill_manager: Any = None,
        *, state_path: Path | str | None = None, persist: bool = True, dry_run: bool = False,
    ) -> MigrationReport:
        target_path = Path(state_path) if state_path is not None else self._state_path
        if target_path is not None and target_path != self._state_path and target_path.is_file(): self.load(target_path)
        tool_names = _collect_tool_names(registry)
        report = MigrationReport(ok=True, registered_tools=len(tool_names), dry_run=bool(dry_run))
        skills: list[Mapping[str, Any]] = []
        if skill_manager is not None and hasattr(skill_manager, "list_skills"):
            try:
                raw = skill_manager.list_skills()
                skills = [s for s in raw if isinstance(s, Mapping)] if isinstance(raw, list) else []
            except Exception as exc:
                report.ok = False; report.errors.append(f"list_skills failed: {exc}")
        report.scanned_skills = len(skills)
        applied_set: set[str] = set()
        for skill in skills:
            slug = str(skill.get("slug") or "").strip()
            if not slug: continue
            inst, rp = str(skill.get("instructions") or ""), str(skill.get("run_prompt") or "")
            rec = self.get_version(slug) or self.register_skill_version(
                slug, version=str(skill.get("version") or "1.0.0"), tool_deps=_extract_tool_deps(f"{inst}\n{rp}")
            )
            already = set(rec.applied_migrations)
            cands = [r for r in self._rules.values() if r.rule_id not in already and (not tool_names or r.to_tool in tool_names or r.from_tool not in tool_names)]
            if not cands: continue
            new_inst, inst_r = self.migrate_text(inst, rules=cands)
            new_rp, rp_r = self.migrate_text(rp, rules=cands)
            changed = list(dict.fromkeys([*inst_r, *rp_r]))
            if not changed: continue
            breaking = any(self._rules[rid].breaking for rid in changed if rid in self._rules)
            old_ver, level = rec.version, ("major" if breaking else "minor")
            if dry_run:
                report.pending_migrations.append({"slug": slug, "rules": changed, "from_version": old_ver, "to_version": _bump_semver(old_ver, level=level)})
                applied_set.update(changed)
                continue
            if hasattr(skill_manager, "edit_skill"):
                try: skill_manager.edit_skill(slug, instructions=new_inst, run_prompt=new_rp)
                except Exception as exc:
                    report.ok = False; report.errors.append(f"{slug}: {exc}"); continue
            bumped = self.bump_version(slug, level=level, reason=f"Auto-migrated via {', '.join(changed)}", applied_rules=changed, tool_deps=_extract_tool_deps(f"{new_inst}\n{new_rp}"))
            report.migrated_skills.append(slug); report.version_bumps[slug] = (old_ver, bumped.version); applied_set.update(changed)
        report.applied_rules = sorted(applied_set)
        if persist and not dry_run and target_path is not None:
            try: self.save(target_path)
            except Exception as exc: report.ok = False; report.errors.append(f"save failed: {exc}")
        return report


_DEFAULT_REGISTRY: SkillEvolutionRegistry | None = None


def get_skill_evolution_registry(state_path: Path | str | None = None) -> SkillEvolutionRegistry:
    global _DEFAULT_REGISTRY
    if _DEFAULT_REGISTRY is None:
        _DEFAULT_REGISTRY = SkillEvolutionRegistry(state_path=state_path)
    elif state_path is not None and _DEFAULT_REGISTRY._state_path != Path(state_path) and Path(state_path).is_file():
        _DEFAULT_REGISTRY.load(Path(state_path))
    return _DEFAULT_REGISTRY


def migrate_callers(
    registry: Any = None, skill_manager: Any = None, *,
    evolution_registry: SkillEvolutionRegistry | None = None,
    state_path: Path | str | None = None, persist: bool = True, dry_run: bool = False,
) -> MigrationReport:
    evo = evolution_registry if evolution_registry is not None else get_skill_evolution_registry(state_path=state_path)
    return evo.migrate_callers(registry=registry, skill_manager=skill_manager, state_path=state_path, persist=persist, dry_run=dry_run)
