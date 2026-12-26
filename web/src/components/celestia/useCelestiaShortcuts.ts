import { useEffect } from "react";
import { useWorkbenchStore } from "../../store";
import { resolveCelestiaShortcutAction } from "./celestiaCommandRegistry";
import { useCelestiaLayoutStore } from "./celestiaLayoutStore";

function isEditableTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  const tag = target.tagName;
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return true;
  if (target.isContentEditable) return true;
  return Boolean(target.closest("[contenteditable='true']"));
}

/**
 * Celestia-scoped keyboard shortcuts (active ONLY while CelestiaView is mounted).
 * - Uses e.code (Digit0..Digit8, BracketLeft/Right, KeyK/T/P/C) so shifted symbols and
 *   non-US keyboard layouts never break hotkeys.
 * - Ctrl/Cmd+K and Alt+K toggle the Celestia Quick-Switch Palette (Ctrl/Cmd+Shift+K is
 *   reserved for the global Workbench Command Palette).
 * - Ctrl/Cmd+Shift+1..8 jump directly between Celestia workspace modules.
 * - Guards non-modal shortcuts when typing in editable inputs/textareas/selects.
 * - Explicitly avoids global App.tsx shortcuts and native host hotkeys (Alt+Space, Alt+S).
 */
export function useCelestiaShortcuts(): void {
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      const editable = isEditableTarget(e.target);
      const inCelestiaDeck =
        e.target instanceof HTMLElement && Boolean(e.target.closest(".celestia-deck"));
      const layout = useCelestiaLayoutStore.getState();

      const action = resolveCelestiaShortcutAction(e, {
        editable,
        quickPaletteOpen: layout.quickPaletteOpen,
        hasActiveModal: layout.activeModal.kind !== "none",
        hasMobileDrawer: layout.mobileLeftDrawerOpen || layout.mobileRightDrawerOpen,
        bottomDrawerOpen: layout.bottomDrawerOpen,
        inCelestiaDeck,
      });

      if (!action) return;

      switch (action.type) {
        case "close_quick_palette":
          e.preventDefault();
          layout.setQuickPaletteOpen(false);
          return;
        case "close_modal":
          e.preventDefault();
          layout.setActiveModal({ kind: "none" });
          return;
        case "close_mobile_drawers":
          e.preventDefault();
          layout.closeMobileDrawers();
          return;
        case "close_bottom_drawer":
          e.preventDefault();
          layout.setBottomDrawerOpen(false);
          return;
        case "blur_editable":
          if (e.target instanceof HTMLElement) e.target.blur();
          return;
        case "toggle_quick_palette":
          e.preventDefault();
          layout.setQuickPaletteOpen(!layout.quickPaletteOpen);
          return;
        case "switch_tab":
          e.preventDefault();
          useWorkbenchStore.getState().setCelestiaTab(action.tab);
          return;
        case "apply_preset":
          e.preventDefault();
          layout.applyPreset(action.preset);
          return;
        case "reset_layout":
          e.preventDefault();
          layout.resetLayout();
          return;
        case "cycle_left_dock":
          e.preventDefault();
          layout.cycleLeftDock();
          return;
        case "toggle_right_inspector":
          e.preventDefault();
          layout.toggleRightInspector();
          return;
        case "toggle_bottom_drawer":
          e.preventDefault();
          layout.toggleBottomDrawer();
          return;
        case "open_chamber": {
          e.preventDefault();
          const wb = useWorkbenchStore.getState();
          const entity = wb.activeChamberEntity || layout.selectedShadeId || "heavenly_principles";
          wb.openChamberSession?.(entity);
          layout.openChamberFor(entity, "inspector");
          return;
        }
        case "toggle_split": {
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
          return;
        }
      }
    };

    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, []);
}
