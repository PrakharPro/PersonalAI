from __future__ import annotations

import json
from pathlib import Path

import pytest

from core.skills import SkillManager, _parse_skill_md, register_skill_tools
from core.tools.registry import ToolContext, ToolRegistry


def test_create_skill_round_trip_special_characters(tmp_path: Path) -> None:
    mgr = SkillManager(root_dir=tmp_path / "skills")
    name = 'Deploy: "Prod" & \'Staging\'\nLine 2, v2'
    description = 'Step 1: run tests, check "status", handle \'quotes\', keep \\slashes\\ --- and\nmultiline notes — 日本語'
    triggers = [
        "deploy, prod",
        "key: value",
        'say "hello"',
        "it's live",
        "line1\nline2",
        "[brackets]",
        "---",
    ]
    instructions = "1. Check config\n\n---\n\n2. Ship cleanly"

    created = mgr.create_skill(
        name=name,
        description=description,
        instructions=instructions,
        triggers=triggers,
    )

    md_path = Path(created["path"])
    raw = md_path.read_text(encoding="utf-8")
    # Frontmatter fields must be quoted/escaped onto single lines
    fm_lines = raw.splitlines()[1:4]
    assert fm_lines[0].startswith('name: "')
    assert fm_lines[1].startswith('description: "')
    assert fm_lines[2].startswith('triggers: [')
    assert "\\n" in fm_lines[0]
    assert "\\n" in fm_lines[1]
    assert '\\"' in fm_lines[1]

    loaded = mgr.read_skill(created["slug"])
    assert loaded is not None
    assert loaded["slug"] == created["slug"]
    assert loaded["name"] == name
    assert loaded["description"] == description
    assert loaded["triggers"] == triggers
    assert loaded["instructions"] == instructions
    assert loaded["builtin"] is False

    listed = mgr.list_skills()
    assert len(listed) == 1
    assert listed[0]["name"] == name
    assert listed[0]["description"] == description
    assert listed[0]["triggers"] == triggers
    assert listed[0]["instructions"] == instructions


def test_create_skill_empty_description_and_triggers(tmp_path: Path) -> None:
    mgr = SkillManager(root_dir=tmp_path / "skills")
    created = mgr.create_skill(
        name="Minimal Skill",
        description="",
        instructions="Do the thing.",
        triggers=["", "   "],
    )
    loaded = mgr.read_skill(created["slug"])
    assert loaded is not None
    assert loaded["name"] == "Minimal Skill"
    assert loaded["description"] == ""
    assert loaded["triggers"] == []
    assert loaded["instructions"] == "Do the thing."


def test_parse_skill_md_legacy_unquoted_and_bracket_lists() -> None:
    legacy = (
        "---\n"
        "name: RSI Self-Improvement Playbook\n"
        'description: Mandatory guide: run checks & keep "quotes"\n'
        "triggers: [rsi, self-improvement, upgrade yourself, rsi_start_upgrade, improve codebase]\n"
        "---\n\n"
        "# Heading\n\n"
        "---\n\n"
        "Body after horizontal rule.\n"
    )
    parsed = _parse_skill_md(legacy, default_slug="rsi-playbook")
    assert parsed["slug"] == "rsi-playbook"
    assert parsed["name"] == "RSI Self-Improvement Playbook"
    assert parsed["description"] == 'Mandatory guide: run checks & keep "quotes"'
    assert parsed["triggers"] == [
        "rsi",
        "self-improvement",
        "upgrade yourself",
        "rsi_start_upgrade",
        "improve codebase",
    ]
    assert "# Heading" in parsed["instructions"]
    assert "Body after horizontal rule." in parsed["instructions"]


def test_parse_skill_md_single_quoted_mixed_lists_and_block_lists() -> None:
    text = (
        "---\n"
        "name: 'It''s a: Skill'\n"
        "description: \"alpha\" and \"beta\"\n"
        "triggers: ['a, b', \"c: d\", plain item]\n"
        "---\n\n"
        "Steps here.\n"
    )
    parsed = _parse_skill_md(text, default_slug="its-a-skill")
    assert parsed["name"] == "It's a: Skill"
    assert parsed["description"] == '"alpha" and "beta"'
    assert parsed["triggers"] == ["a, b", "c: d", "plain item"]
    assert parsed["instructions"] == "Steps here."

    unbracketed = (
        "---\n"
        "name: Unbracketed\n"
        "description: 'foo' and 'bar'\n"
        "triggers: deploy, release\n"
        "---\n\n"
        "Run release.\n"
    )
    parsed_unb = _parse_skill_md(unbracketed, default_slug="unbracketed")
    assert parsed_unb["description"] == "'foo' and 'bar'"
    assert parsed_unb["triggers"] == ["deploy", "release"]

    block_list = (
        "---\n"
        "name: Block Triggers\n"
        "description: Uses YAML block list\n"
        "triggers:\n"
        '  - "comma, trigger"\n'
        "  - plain: trigger\n"
        "---\n\n"
        "Block body.\n"
    )
    parsed_blk = _parse_skill_md(block_list, default_slug="block-triggers")
    assert parsed_blk["triggers"] == ["comma, trigger", "plain: trigger"]
    assert parsed_blk["instructions"] == "Block body."


def test_parse_skill_md_missing_unclosed_bom_and_embedded_dashes() -> None:
    plain = _parse_skill_md("# Just Markdown\nNo frontmatter.", default_slug="plain-doc")
    assert plain["name"] == "Plain Doc"
    assert plain["description"] == ""
    assert plain["triggers"] == []
    assert plain["instructions"] == "# Just Markdown\nNo frontmatter."

    unclosed = _parse_skill_md("---\nname: Broken\nNo closing marker", default_slug="broken-doc")
    assert unclosed["name"] == "Broken Doc"
    assert "No closing marker" in unclosed["instructions"]

    bom_and_dashes = (
        "\ufeff---\n"
        'name: "Dash --- Skill"\n'
        'description: "Keep --- inside frontmatter"\n'
        'triggers: ["a --- b"]\n'
        "---\n\n"
        "Actual body\n"
    )
    parsed = _parse_skill_md(bom_and_dashes, default_slug="dash-skill")
    assert parsed["name"] == "Dash --- Skill"
    assert parsed["description"] == "Keep --- inside frontmatter"
    assert parsed["triggers"] == ["a --- b"]
    assert parsed["instructions"] == "Actual body"


def test_list_skills_skips_non_utf8_and_unreadable_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_root = tmp_path / "user_skills"
    builtin_root = tmp_path / "builtin_skills"
    mgr = SkillManager(root_dir=user_root, builtin_dir=builtin_root)

    # Healthy user & builtin skills
    mgr.create_skill(name="Good User", description="Valid user skill", instructions="Run user SOP")
    good_builtin = builtin_root / "good-builtin"
    good_builtin.mkdir(parents=True, exist_ok=True)
    (good_builtin / "SKILL.md").write_text(
        "---\nname: Good Builtin\ndescription: Valid builtin\ntriggers: [builtin]\n---\n\nBuiltin SOP\n",
        encoding="utf-8",
    )

    # Non-UTF-8 files in both user and builtin dirs
    bad_utf8_user = user_root / "bad-utf8-user"
    bad_utf8_user.mkdir(parents=True, exist_ok=True)
    (bad_utf8_user / "SKILL.md").write_bytes(b"\xff\xfe\x80\x81invalid-utf8")

    bad_utf8_builtin = builtin_root / "bad-utf8-builtin"
    bad_utf8_builtin.mkdir(parents=True, exist_ok=True)
    (bad_utf8_builtin / "SKILL.md").write_bytes(b"\xc3\x28not-utf8")

    # Unreadable files raising PermissionError via monkeypatch
    unreadable_user = user_root / "unreadable-user" / "SKILL.md"
    unreadable_user.parent.mkdir(parents=True, exist_ok=True)
    unreadable_user.write_text("---\nname: Hidden\n---\n\nBody\n", encoding="utf-8")

    unreadable_builtin = builtin_root / "unreadable-builtin" / "SKILL.md"
    unreadable_builtin.parent.mkdir(parents=True, exist_ok=True)
    unreadable_builtin.write_text("---\nname: Hidden Builtin\n---\n\nBody\n", encoding="utf-8")

    blocked = {unreadable_user.resolve(), unreadable_builtin.resolve()}
    orig_read_text = Path.read_text

    def fake_read_text(self: Path, *args, **kwargs) -> str:
        if self.resolve() in blocked:
            raise PermissionError(f"Access denied: {self}")
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fake_read_text)

    skills = mgr.list_skills()
    slugs = [s["slug"] for s in skills]
    assert slugs == ["good-builtin", "good-user"]
    assert skills[0]["builtin"] is True
    assert skills[1]["builtin"] is False


def test_list_skills_handles_unreadable_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_root = tmp_path / "user_skills"
    mgr = SkillManager(root_dir=user_root)

    orig_iterdir = Path.iterdir

    def fake_iterdir(self: Path):
        if self.resolve() == user_root.resolve():
            raise PermissionError("Cannot list directory")
        return orig_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", fake_iterdir)
    assert mgr.list_skills() == []


def test_read_skill_returns_none_for_non_utf8_and_unreadable_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_root = tmp_path / "user_skills"
    builtin_root = tmp_path / "builtin_skills"
    mgr = SkillManager(root_dir=user_root, builtin_dir=builtin_root)

    # 1. Non-UTF-8 user skill
    bad_user = user_root / "corrupt-user" / "SKILL.md"
    bad_user.parent.mkdir(parents=True, exist_ok=True)
    bad_user.write_bytes(b"\xff\xfe\x80\x81")
    assert mgr.read_skill("corrupt-user") is None

    # 2. Non-UTF-8 builtin skill
    bad_builtin = builtin_root / "corrupt-builtin" / "SKILL.md"
    bad_builtin.parent.mkdir(parents=True, exist_ok=True)
    bad_builtin.write_bytes(b"\x80\x81\x82")
    assert mgr.read_skill("corrupt-builtin") is None

    # 3. Unreadable user skill (even if a builtin of the same slug exists)
    locked_user = user_root / "locked-skill" / "SKILL.md"
    locked_user.parent.mkdir(parents=True, exist_ok=True)
    locked_user.write_text("---\nname: Locked\n---\n\nUser body\n", encoding="utf-8")
    shadowed_builtin = builtin_root / "locked-skill" / "SKILL.md"
    shadowed_builtin.parent.mkdir(parents=True, exist_ok=True)
    shadowed_builtin.write_text("---\nname: Builtin\n---\n\nBuiltin body\n", encoding="utf-8")

    # 4. Unreadable builtin skill
    locked_builtin = builtin_root / "locked-builtin" / "SKILL.md"
    locked_builtin.parent.mkdir(parents=True, exist_ok=True)
    locked_builtin.write_text("---\nname: Locked Builtin\n---\n\nBody\n", encoding="utf-8")

    blocked = {locked_user.resolve(), locked_builtin.resolve()}
    orig_read_text = Path.read_text

    def fake_read_text(self: Path, *args, **kwargs) -> str:
        if self.resolve() in blocked:
            raise OSError(f"Unreadable: {self}")
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fake_read_text)

    assert mgr.read_skill("locked-skill") is None
    assert mgr.read_skill("locked-builtin") is None


async def test_skill_tools_round_trip_and_unreadable_handling(tmp_path: Path) -> None:
    mgr = SkillManager(root_dir=tmp_path / "skills")
    reg = ToolRegistry()
    register_skill_tools(reg)
    ctx = ToolContext(skill_manager=mgr)

    res_create = await reg.execute(
        "skill_create",
        {
            "name": 'Release: "v1.0"\nNotes',
            "description": 'Check: A, B, and "C"\nVerify',
            "instructions": "1. Run tests\n2. Tag release",
            "triggers": ["release, prod", 'tag: "v1.0"'],
        },
        ctx,
    )
    assert res_create.ok is True
    slug = json.loads(res_create.output)["skill"]["slug"]

    res_read = await reg.execute("skill_read", {"slug": slug}, ctx)
    assert res_read.ok is True
    read_skill = json.loads(res_read.output)["skill"]
    assert read_skill["name"] == 'Release: "v1.0"\nNotes'
    assert read_skill["description"] == 'Check: A, B, and "C"\nVerify'
    assert read_skill["triggers"] == ["release, prod", 'tag: "v1.0"']

    # Corrupt the skill file with non-UTF-8 bytes; tools must degrade gracefully
    (tmp_path / "skills" / slug / "SKILL.md").write_bytes(b"\xff\xfe\xfd")
    res_read_corrupt = await reg.execute("skill_read", {"slug": slug}, ctx)
    assert res_read_corrupt.ok is False

    res_list_corrupt = await reg.execute("skill_list", {}, ctx)
    assert res_list_corrupt.ok is True
    assert json.loads(res_list_corrupt.output)["count"] == 0
