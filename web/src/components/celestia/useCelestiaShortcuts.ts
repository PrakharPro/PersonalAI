import { useEffect } from "react";
import { useWorkbenchStore } from "../../store";
import type { CelestiaTab } from "../../types";
import { useCelestiaLayoutStore } from "./celestiaLayoutStore";

const MODULE_BY_DIGIT: Record<string, CelestiaTab> = {
  Digit1: "throne",
  Digit2: "conclaves",
  Digit3: "tot",
  Digit4: "foresight",
  Digit5: "evolver",
  Digit6: "arena",
  Digit7: "ouroboros",
  Digit8: "parliament",
};

function isEditableTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  const tag = target.tagName;
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return true;
  if (target.isContentEditable) return true;
  return Boolean(target.closest("[contenteditable='true']"));
}

/**
 * Celestia-scoped keyboard shortcuts (active ONLY while CelestiaView is mounted).
 * - Uses e.code (Digit0..Digit7, BracketLeft/Right, KeyK/T/P/C) so shifted symbols and
 *   non-US keyboard layouts never break hotkeys.
 * - Guards non-modal shortcuts when typing in editable inputs/textareas/selects.
 * - Explicitly avoids global App.tsx shortcuts and native host hotkeys (Alt+Space, Alt+S).
 */
export function useCelestiaShortcuts(): void {
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      const mod = e.ctrlKey || e.metaKey;
      const editable = isEditableTarget(e.target);
      const layout = useCelestiaLayoutStore.getState();

      // 1. Escape: layered dismiss (works even inside inputs)
      if (e.key === "Escape") {
        if (layout.quickPaletteOpen) {
          e.preventDefault();
          layout.setQuickPaletteOpen(false);
          return;
        }
        if (layout.activeModal.kind !== "none") {
          e.preventDefault();
          layout.setActiveModal({ kind: "none" });
          return;
        }
        if (layout.mobileLeftDrawerOpen || layout.mobileRightDrawerOpen) {
          e.preventDefault();
          layout.closeMobileDrawers();
          return;
        }
        if (layout.bottomDrawerOpen) {
          e.preventDefault();
          layout.setBottomDrawerOpen(false);
          return;
        }
        if (editable && e.target instanceof HTMLElement && e.target.closest(".celestia-deck")) {
          e.target.blur();
        }
        return;
      }

      // 2. Alt+K: Celestia Quick-Switch Palette (allowed even when focused in an input)
      if (e.altKey && !mod && !e.shiftKey && e.code === "KeyK") {
        e.preventDefault();
        layout.setQuickPaletteOpen(!layout.quickPaletteOpen);
        return;
      }

      // All remaining shortcuts are guarded while typing in inputs/textareas/selects
      if (editable) return;

      // 3. Ctrl/Cmd+Shift+1..7: Jump directly to Celestia module
      if (mod && e.shiftKey && !e.altKey && MODULE_BY_DIGIT[e.code]) {
        e.preventDefault();
        useWorkbenchStore.getState().setCelestiaTab(MODULE_BY_DIGIT[e.code]);
        return;
      }

      // 4. Alt-prefixed layout & workspace controls (never Alt+Space or Alt+S)
      if (e.altKey && !mod && !e.shiftKey) {
        if (e.code === "Digit1") {
          e.preventDefault();
          layout.applyPreset("focus");
          return;
        }
        if (e.code === "Digit2") {
          e.preventDefault();
          layout.applyPreset("command");
          return;
        }
        if (e.code === "Digit3") {
          e.preventDefault();
          layout.applyPreset("telemetry");
          return;
        }
        if (e.code === "Digit0") {
          e.preventDefault();
          layout.resetLayout();
          return;
        }
        if (e.code === "BracketLeft") {
          e.preventDefault();
          layout.cycleLeftDock();
          return;
        }
        if (e.code === "BracketRight") {
          e.preventDefault();
          layout.toggleRightInspector();
          return;
        }
        if (e.code === "KeyT") {
          e.preventDefault();
          layout.toggleBottomDrawer();
          return;
        }
        if (e.code === "KeyC") {
          e.preventDefault();
          const wb = useWorkbenchStore.getState();
          const entity = wb.activeChamberEntity || layout.selectedShadeId || "heavenly_principles";
          wb.openChamberSession?.(entity);
          layout.openChamberFor(entity, "inspector");
          return;
        }
        if (e.code === "KeyP") {
          e.preventDefault();
          if (layout.pinnedSplit.kind !== "none") {
            layout.clearSplit();
          } else {
            const wb = useWorkbenchStore.getState();
            const tab = wb.celestiaTab;
            if (wb.activeDecree?.running) {
              layout.pinSplit({ kind: "decree", targetId: wb.activeDecree.decree_id });
            } else if (tab === "tot" && wb.activeTree) {
              layout.pinSplit({ kind: "tot", targetId: wb.activeTree.run_id });
            } else if (tab === "arena" && wb.activeArena) {
              layout.pinSplit({ kind: "arena", targetId: wb.activeArena.run_id });
            } else if (tab === "conclaves" && wb.selectedMeetingId) {
              layout.pinSplit({ kind: "conclave", targetId: wb.selectedMeetingId });
            } else {
              const entity = wb.activeChamberEntity || layout.selectedShadeId || "heavenly_principles";
              wb.openChamberSession?.(entity);
              layout.pinSplit({ kind: "chamber", targetId: entity });
            }
          }
        }
      }
    };

    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, []);
}
