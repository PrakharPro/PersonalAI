import type { CelestiaTab } from "../../types";

export type CelestiaLayoutPreset = "focus" | "command" | "telemetry";
export type CelestiaInspectorTab = "detail" | "browse" | "chamber" | "oversight" | "artifact";
export type CelestiaDrawerTab = "operations" | "events" | "audit";
export type CelestiaSplitKind = "none" | "chamber" | "decree" | "conclave" | "tot" | "arena";
export type CelestiaDensity = "comfortable" | "compact";
export type CelestiaLeftDockOverride = "auto" | "compact" | "expanded";
export type CelestiaDetailFocus = "module" | "shade";

export interface CelestiaSplitTarget {
  kind: CelestiaSplitKind;
  targetId?: string;
  /** Fraction (0.30..0.70) allocated to the primary workstage when split is active. */
  ratio: number;
}

export interface CelestiaArtifactPreview {
  id: string;
  title: string;
  kind: "html" | "markdown";
  content: string;
  sourceTab: CelestiaTab;
}

export type CelestiaModalState =
  | { kind: "none" }
  | {
      kind: "strip";
      shadeId: string;
      authority: string;
      transferTo: string;
      reason: string;
    }
  | {
      kind: "trial";
      shadeId: string;
      customChallenge: string;
      runId?: string;
    }
  | {
      kind: "conclave_admin";
      meetingId: string;
    }
  | {
      kind: "convene";
    };

export interface CelestiaWorkspaceLayoutPrefs {
  version: 1;
  preset: CelestiaLayoutPreset;
  leftDockOpen: boolean;
  leftDockUserOverride: CelestiaLeftDockOverride;
  leftDockWidth: number;
  rightInspectorOpen: boolean;
  rightInspectorWidth: number;
  rightInspectorTab: CelestiaInspectorTab;
  rightInspectorPinned: boolean;
  bottomDrawerOpen: boolean;
  bottomDrawerHeight: number;
  bottomDrawerTab: CelestiaDrawerTab;
  pinnedSplit: CelestiaSplitTarget;
  density: CelestiaDensity;
}

export interface CelestiaLayoutStore extends CelestiaWorkspaceLayoutPrefs {
  // Ephemeral UI coordination state (not persisted to localStorage)
  quickPaletteOpen: boolean;
  adminMode: boolean;
  selectedShadeId: string;
  selectedEvolverDomain: string;
  detailFocus: CelestiaDetailFocus;
  artifactPreview: CelestiaArtifactPreview | null;
  activeModal: CelestiaModalState;
  isResizing: boolean;
  mobileLeftDrawerOpen: boolean;
  mobileRightDrawerOpen: boolean;
  selectedTelemetryOpId: string | null;

  // Layout actions
  applyPreset: (preset: CelestiaLayoutPreset) => void;
  resetLayout: () => void;
  cycleLeftDock: () => void;
  setLeftDockOpen: (open: boolean) => void;
  setLeftDockOverride: (mode: CelestiaLeftDockOverride) => void;
  setLeftDockWidth: (width: number, persist?: boolean) => void;
  toggleRightInspector: (tab?: CelestiaInspectorTab) => void;
  setRightInspectorOpen: (open: boolean) => void;
  setRightInspectorWidth: (width: number, persist?: boolean) => void;
  setRightInspectorTab: (tab: CelestiaInspectorTab, autoOpen?: boolean) => void;
  toggleRightInspectorPin: () => void;
  toggleBottomDrawer: (tab?: CelestiaDrawerTab) => void;
  setBottomDrawerOpen: (open: boolean) => void;
  setBottomDrawerHeight: (height: number, persist?: boolean) => void;
  setBottomDrawerTab: (tab: CelestiaDrawerTab, autoOpen?: boolean) => void;
  pinSplit: (target: Omit<CelestiaSplitTarget, "ratio"> & { ratio?: number }) => void;
  clearSplit: () => void;
  setSplitRatio: (ratio: number, persist?: boolean) => void;
  setDensity: (density: CelestiaDensity) => void;
  flushLayoutPrefs: () => void;

  // Ephemeral coordination actions
  setQuickPaletteOpen: (open: boolean) => void;
  setAdminMode: (enabled: boolean) => void;
  selectShade: (shadeId: string, openInspector?: boolean) => void;
  openShadeBrowser: () => void;
  selectEvolverDomain: (domain: string, openInspector?: boolean) => void;
  setDetailFocus: (focus: CelestiaDetailFocus) => void;
  openChamberFor: (entityId: string, mode?: "inspector" | "split") => void;
  openArtifactPreview: (preview: CelestiaArtifactPreview) => void;
  setActiveModal: (modal: CelestiaModalState) => void;
  setIsResizing: (resizing: boolean) => void;
  setMobileLeftDrawerOpen: (open: boolean) => void;
  setMobileRightDrawerOpen: (open: boolean) => void;
  closeMobileDrawers: () => void;
  openTelemetryForOp: (opId: string) => void;
  clearSelectedTelemetryOp: () => void;
}

export interface ResizeHandleProps {
  orientation: "vertical" | "horizontal";
  ariaLabel: string;
  value: number;
  min: number;
  max: number;
  defaultValue: number;
  /** Invert pointer delta for right-docked left edges and bottom-docked top edges. */
  invertDelta?: boolean;
  /** Keyboard step size in pixels (or units for ratio splitters). Default 16. */
  step?: number;
  onResize: (next: number) => void;
  onResizeEnd?: (finalValue: number) => void;
  className?: string;
}

/**
 * Shared contract implemented by all 7 Wave 2 module workspace components:
 * - modules/ThroneWorkspace.tsx -> export function ThroneWorkspace(props: CelestiaModuleSlotProps)
 * - modules/ConclavesWorkspace.tsx -> export function ConclavesWorkspace(props: CelestiaModuleSlotProps)
 * - modules/TreeOfThoughtWorkspace.tsx -> export function TreeOfThoughtWorkspace(props: CelestiaModuleSlotProps)
 * - modules/ForesightWorkspace.tsx -> export function ForesightWorkspace(props: CelestiaModuleSlotProps)
 * - modules/EvolverWorkspace.tsx -> export function EvolverWorkspace(props: CelestiaModuleSlotProps)
 * - modules/ArenaWorkspace.tsx -> export function ArenaWorkspace(props: CelestiaModuleSlotProps)
 * - modules/OuroborosWorkspace.tsx -> export function OuroborosWorkspace(props: CelestiaModuleSlotProps)
 */
export interface CelestiaModuleSlotProps {
  density: CelestiaDensity;
  /** True when rendered inside a narrow viewport (<640px) or Split-Stage half. */
  isCompactStage: boolean;
  /** When true on ThroneWorkspace, renders only the elevated Sovereign Decree Theatre (used by Split-Stage Pin). */
  onlyDecreeTheatre?: boolean;
}

export interface PantheonChamberPaneProps {
  entityId: string;
  surface: "inspector" | "split";
  onRequestExpandSplit?: () => void;
  onRequestClose?: () => void;
}

export interface OversightBlackboardPaneProps {
  compact?: boolean;
}

export interface ShadeDetailInspectorProps {
  shadeId: string;
}

export interface ShadeAttributeBrowserProps {
  selectedShadeId: string;
  onSelectShade: (shadeId: string) => void;
  onOpenDetail: (shadeId: string) => void;
}

export interface ConclaveMetaInspectorProps {
  meetingId?: string;
}

export interface TreeBranchInspectorProps {
  nodeId?: string | null;
}

export interface EvolverLineageInspectorProps {
  domain?: string;
}

export interface CelestiaModuleMeta {
  id: CelestiaTab;
  label: string;
  shortLabel: string;
  group: "governance" | "labs" | "vitality";
  shortcutDigit: number;
  rulingEntityId?: string;
  summonAlias?: string;
  domainNote?: string;
}

export const CELESTIA_MODULES: readonly CelestiaModuleMeta[] = [
  {
    id: "throne",
    label: "Throne & Shades",
    shortLabel: "Throne",
    group: "governance",
    shortcutDigit: 1,
  },
  {
    id: "conclaves",
    label: "Conclaves & Logs",
    shortLabel: "Conclaves",
    group: "governance",
    shortcutDigit: 2,
  },
  {
    id: "parliament",
    label: "Parliament & Petitions",
    shortLabel: "Parliament",
    group: "governance",
    shortcutDigit: 8,
    rulingEntityId: "heavenly_principles",
    summonAlias: "@heavenly_principles ",
    domainNote: "Legislature",
  },
  {
    id: "tot",
    label: "Tree of Thought",
    shortLabel: "Tree",
    group: "labs",
    shortcutDigit: 3,
    rulingEntityId: "reason",
    summonAlias: "@logos ",
    domainNote: "Reason",
  },
  {
    id: "foresight",
    label: "Neural Foresight",
    shortLabel: "Foresight",
    group: "labs",
    shortcutDigit: 4,
    rulingEntityId: "time",
    summonAlias: "@istaroth ",
    domainNote: "Time",
  },
  {
    id: "evolver",
    label: "Evolution Lab",
    shortLabel: "Evolver",
    group: "labs",
    shortcutDigit: 5,
    rulingEntityId: "life",
    summonAlias: "@naberius ",
    domainNote: "Life",
  },
  {
    id: "arena",
    label: "Red/Blue Arena",
    shortLabel: "Arena",
    group: "labs",
    shortcutDigit: 6,
    rulingEntityId: "death",
    summonAlias: "@ronova ",
    domainNote: "Death",
  },
  {
    id: "ouroboros",
    label: "Ouroboros",
    shortLabel: "Ouroboros",
    group: "vitality",
    shortcutDigit: 7,
    rulingEntityId: "heavenly_principles",
    summonAlias: "/decree ",
    domainNote: "Sovereign",
  },
] as const;

export const CELESTIA_SHADE_IDS = ["reason", "space", "time", "life", "death", "economy"] as const;
export const CELESTIA_PANTHEON_IDS = ["heavenly_principles", "athena", ...CELESTIA_SHADE_IDS] as const;

export const LAYOUT_LIMITS = {
  LEFT_MIN: 200,
  LEFT_MAX: 380,
  LEFT_DEFAULT: 236,
  LEFT_COMPACT: 48,
  RIGHT_MIN: 280,
  RIGHT_MAX: 560,
  RIGHT_DEFAULT: 336,
  BOTTOM_MIN: 140,
  BOTTOM_MAX: 420,
  BOTTOM_DEFAULT: 220,
  STAGE_MIN: 420,
  SPLIT_RATIO_MIN: 0.3,
  SPLIT_RATIO_MAX: 0.7,
  SPLIT_RATIO_DEFAULT: 0.5,
  AUTO_COMPACT_VIEWPORT_PX: 1520,
} as const;
