from __future__ import annotations

from core.brain import (
    BrainConfig,
    BrainContext,
    HybridBrain,
    SHADE_ARCHETYPE_DIALOGUE_TEMPLATES,
    normalize_shade_entity_id,
    select_shade_dialogue_template,
)
from core.shade_dialogue_rotator import ShadeDialogueRotator


def test_rotator_increments_per_canonical_entity_and_handles_empty() -> None:
    rotator = ShadeDialogueRotator()

    assert rotator.rotate("") == 0
    assert rotator.rotate("   ") == 0
    assert rotator.rotate("@") == 0

    assert rotator.rotate("reason") == 0
    assert rotator.rotate("@logos") == 1
    assert rotator.rotate("LOGOS") == 2

    assert rotator.rotate("Asmoday") == 0
    assert rotator.rotate("space") == 1

    assert rotator.rotate("@hp") == 0
    assert rotator.rotate("throne") == 1
    assert rotator.rotate("heavenly_principles") == 2


def test_rotator_reset_single_and_all() -> None:
    rotator = ShadeDialogueRotator()

    assert rotator.rotate("reason") == 0
    assert rotator.rotate("space") == 0
    assert rotator.rotate("time") == 0

    rotator.reset("@logos")
    assert rotator.rotate("reason") == 0
    assert rotator.rotate("space") == 1
    assert rotator.rotate("time") == 1

    rotator.reset()
    assert rotator.rotate("reason") == 0
    assert rotator.rotate("space") == 0
    assert rotator.rotate("time") == 0


def test_select_shade_dialogue_template_cycles_with_rotator() -> None:
    rotator = ShadeDialogueRotator()
    bank_size = len(SHADE_ARCHETYPE_DIALOGUE_TEMPLATES["legalistic_architect"])
    seen = [
        select_shade_dialogue_template(
            "reason",
            turn_index=rotator.rotate("reason"),
            relationship_flags=("clash_history:death",),
        )["id"]
        for _ in range(bank_size)
    ]
    assert len(set(seen)) == bank_size

    wrapped = select_shade_dialogue_template(
        "reason",
        turn_index=rotator.rotate("logos"),
        relationship_flags=("clash_history:death",),
    )["id"]
    assert wrapped == seen[0]


def test_hybrid_brain_delegates_reset_and_build_messages_to_rotator() -> None:
    brain = HybridBrain(BrainConfig())
    assert isinstance(brain._shade_dialogue_rotator, ShadeDialogueRotator)
    assert not hasattr(brain, "_shade_dialogue_turns")

    def _template_id_for(entity: str) -> str:
        msgs = brain.build_messages(
            "Respond to the council.",
            context=BrainContext(
                active_shade_id=entity,
                system_prompt_override="BASE",
                isolate_from_kiri_persona=True,
                shade_memory_enabled=True,
            ),
        )
        line = next(ln for ln in msgs[0]["content"].splitlines() if "template=" in ln)
        return line.split("template=")[1].split(" ")[0]

    first = _template_id_for("reason")
    second = _template_id_for("reason")
    assert second != first

    brain.reset_shade_dialogue_rotation("@logos")
    assert _template_id_for("reason") == first
    assert normalize_shade_entity_id("@logos") == "reason"


def test_clear_history_for_pantheon_chamber_resets_dialogue_rotation() -> None:
    brain = HybridBrain(BrainConfig())
    brain._shade_dialogue_rotator.rotate("reason")
    brain._shade_dialogue_rotator.rotate("reason")
    brain._shade_dialogue_rotator.rotate("space")

    brain.clear_history("pantheon_chamber_reason")

    assert brain._shade_dialogue_rotator.rotate("reason") == 0
    assert brain._shade_dialogue_rotator.rotate("space") == 1
