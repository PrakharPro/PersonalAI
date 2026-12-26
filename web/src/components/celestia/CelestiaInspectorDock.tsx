import {
  ArrowLeft,
  ExternalLink,
  FileCode2,
  MessageSquare,
  Pin,
  PinOff,
  Search,
  Shield,
  SlidersHorizontal,
  X,
} from "lucide-react";
import { useWorkbenchStore } from "../../store";
import { MarkdownRenderer } from "../MarkdownRenderer";
import { useCelestiaLayoutStore } from "./celestiaLayoutStore";
import { ConclaveMetaInspector } from "./modules/ConclaveMetaInspector";
import { EvolverLineageInspector } from "./modules/EvolverWorkspace";
import { ShadeAttributeBrowser } from "./modules/ShadeAttributeBrowser";
import { ShadeDetailInspector } from "./modules/ShadeDetailInspector";
import { TreeBranchInspector } from "./modules/TreeBranchInspector";
import { OversightBlackboardPane } from "./OversightBlackboardPane";
import { PantheonChamberPane } from "./PantheonChamberPane";
import type { CelestiaInspectorTab } from "./types";

interface CelestiaInspectorDockProps {
  width: number;
  isMobileDrawer?: boolean;
}

export function CelestiaInspectorDock({ width, isMobileDrawer = false }: CelestiaInspectorDockProps) {
  const celestiaTab = useWorkbenchStore((s) => s.celestiaTab);
  const activeChamberEntity = useWorkbenchStore((s) => s.activeChamberEntity);
  const selectedMeetingId = useWorkbenchStore((s) => s.selectedMeetingId);
  const selectedTreeNodeId = useWorkbenchStore((s) => s.selectedTreeNodeId);
  const chamberSessions = useWorkbenchStore((s) => s.chamberSessions);
  const autonomyStatus = useWorkbenchStore((s) => s.autonomyStatus);
  const shadesStatus = useWorkbenchStore((s) => s.shadesStatus);
  const openArtifact = useWorkbenchStore((s) => s.openArtifact);
  const setNav = useWorkbenchStore((s) => s.setNav);

  const inspectorTab = useCelestiaLayoutStore((s) => s.rightInspectorTab);
  const inspectorPinned = useCelestiaLayoutStore((s) => s.rightInspectorPinned);
  const selectedShadeId = useCelestiaLayoutStore((s) => s.selectedShadeId);
  const selectedEvolverDomain = useCelestiaLayoutStore((s) => s.selectedEvolverDomain);
  const detailFocus = useCelestiaLayoutStore((s) => s.detailFocus);
  const artifactPreview = useCelestiaLayoutStore((s) => s.artifactPreview);

  const setRightInspectorTab = useCelestiaLayoutStore((s) => s.setRightInspectorTab);
  const toggleRightInspectorPin = useCelestiaLayoutStore((s) => s.toggleRightInspectorPin);
  const setRightInspectorOpen = useCelestiaLayoutStore((s) => s.setRightInspectorOpen);
  const setDetailFocus = useCelestiaLayoutStore((s) => s.setDetailFocus);
  const selectShade = useCelestiaLayoutStore((s) => s.selectShade);
  const pinSplit = useCelestiaLayoutStore((s) => s.pinSplit);
  const setMobileRightDrawerOpen = useCelestiaLayoutStore((s) => s.setMobileRightDrawerOpen);

  const chamberEntity = activeChamberEntity || selectedShadeId || "heavenly_principles";
  const chamberBusy = Boolean(chamberSessions?.[chamberEntity]?.activeRunId);
  const autonomy = autonomyStatus ?? shadesStatus?.autonomy ?? null;
  const hasOversightBadge =
    (autonomy?.unaudited_actions ?? 0) > 0 || (autonomy?.pending_hp_accords ?? 0) > 0;

  const tabs: Array<{
    id: CelestiaInspectorTab;
    label: string;
    icon: typeof SlidersHorizontal;
    dot?: boolean;
  }> = [
    { id: "detail", label: "Detail", icon: SlidersHorizontal },
    { id: "browse", label: "Browse", icon: Search },
    { id: "chamber", label: "Chamber", icon: MessageSquare, dot: chamberBusy },
    { id: "oversight", label: "Oversight", icon: Shield, dot: hasOversightBadge },
    { id: "artifact", label: "Report", icon: FileCode2, dot: Boolean(artifactPreview) },
  ];

  const hasModuleInspector =
    celestiaTab === "conclaves" || celestiaTab === "tot" || celestiaTab === "evolver";

  const showShadeDetail = detailFocus === "shade" || !hasModuleInspector;

  const handleClose = () => {
    if (isMobileDrawer) setMobileRightDrawerOpen(false);
    else setRightInspectorOpen(false);
  };

  const effectiveWidth = isMobileDrawer ? 380 : width;
  const showTabIcons = effectiveWidth >= 420;

  return (
    <aside
      data-celestia-region="inspector"
      aria-label="Celestia Contextual Inspector"
      className="shrink-0 flex flex-col min-h-0 h-full"
      style={{
        width: isMobileDrawer ? "min(92vw, 380px)" : `${width}px`,
        backgroundColor: "var(--cel-surface)",
        borderLeft: "1px solid var(--cel-hairline)",
      }}
    >
      {/* Inspector Tab Header (36px) */}
      <div
        className="h-9 px-2 flex items-center gap-1.5 shrink-0 select-none overflow-hidden"
        style={{ borderBottom: "1px solid var(--cel-hairline)" }}
      >
        <div
          role="tablist"
          aria-label="Inspector views"
          className="flex items-center gap-0.5 min-w-0 flex-1 overflow-x-auto [scrollbar-width:none] [&::-webkit-scrollbar]:hidden"
        >
          {tabs.map((t) => {
            const Icon = t.icon;
            const active = inspectorTab === t.id;
            return (
              <button
                key={t.id}
                type="button"
                role="tab"
                data-inspector-tab={t.id}
                title={t.id === "browse" ? "Browse & filter shade attributes" : t.label}
                aria-selected={active}
                onClick={() => setRightInspectorTab(t.id, true)}
                className={`relative h-7 rounded-[var(--cel-r-control)] text-[11px] font-medium inline-flex items-center gap-1 transition whitespace-nowrap shrink-0 ${
                  showTabIcons ? "px-2" : "px-1.5"
                }`}
                style={{
                  backgroundColor: active ? "var(--cel-elevated)" : "transparent",
                  color: active ? "var(--cel-text-1)" : "var(--cel-text-3)",
                  boxShadow: active ? "inset 0 0 0 1px var(--cel-hairline-strong)" : undefined,
                }}
              >
                {showTabIcons && (
                  <Icon
                    className="w-3 h-3 shrink-0"
                    style={{ color: active ? "var(--cel-cyan)" : "var(--cel-text-3)" }}
                  />
                )}
                <span>{t.label}</span>
                {t.dot && (
                  <span
                    className="w-1.5 h-1.5 rounded-full shrink-0"
                    style={{
                      backgroundColor:
                        t.id === "chamber"
                          ? "var(--cel-cyan)"
                          : t.id === "oversight"
                          ? "var(--cel-state-warn)"
                          : "var(--cel-gold)",
                    }}
                  />
                )}
              </button>
            );
          })}
        </div>

        <div
          className="flex items-center gap-0.5 pl-1.5 shrink-0"
          style={{ borderLeft: "1px solid var(--cel-hairline)" }}
        >
          <button
            type="button"
            onClick={toggleRightInspectorPin}
            title={
              inspectorPinned
                ? "Unpin inspector (follow module switches)"
                : "Pin inspector tab across module switches"
            }
            aria-label={inspectorPinned ? "Unpin Inspector" : "Pin Inspector"}
            aria-pressed={inspectorPinned}
            className="w-6 h-6 rounded-[var(--cel-r-control)] inline-flex items-center justify-center transition"
            style={{
              backgroundColor: inspectorPinned ? "var(--cel-gold-soft)" : "transparent",
              color: inspectorPinned ? "var(--cel-gold)" : "var(--cel-text-3)",
            }}
          >
            {inspectorPinned ? <Pin className="w-3 h-3" /> : <PinOff className="w-3 h-3" />}
          </button>

          <button
            type="button"
            onClick={handleClose}
            title="Close Inspector (Ctrl+\ or Alt+])"
            aria-label="Close Inspector"
            className="w-6 h-6 rounded-[var(--cel-r-control)] inline-flex items-center justify-center transition hover:bg-[var(--cel-hover)]"
            style={{ color: "var(--cel-text-3)" }}
          >
            <X className="w-3.5 h-3.5" />
          </button>
        </div>
      </div>

      {/* Inspector Body — Full Height, Single Scroll Container */}
      <div className="flex-1 min-h-0 flex flex-col overflow-hidden">
        {inspectorTab === "detail" && (
          <div className="flex-1 min-h-0 flex flex-col overflow-hidden">
            {showShadeDetail && hasModuleInspector && (
              <div
                className="h-7 px-3 flex items-center justify-between shrink-0 font-mono text-[10px]"
                style={{
                  backgroundColor: "var(--cel-deck)",
                  borderBottom: "1px solid var(--cel-hairline)",
                  color: "var(--cel-text-3)",
                }}
              >
                <span>SHADE DOSSIER</span>
                <button
                  type="button"
                  onClick={() => setDetailFocus("module")}
                  className="inline-flex items-center gap-1 hover:underline"
                  style={{ color: "var(--cel-cyan)" }}
                >
                  <ArrowLeft className="w-3 h-3" />
                  Module Detail
                </button>
              </div>
            )}

            <div className="flex-1 min-h-0 overflow-y-auto">
              {showShadeDetail ? (
                <ShadeDetailInspector shadeId={selectedShadeId} />
              ) : celestiaTab === "conclaves" ? (
                <ConclaveMetaInspector meetingId={selectedMeetingId} />
              ) : celestiaTab === "tot" ? (
                <TreeBranchInspector nodeId={selectedTreeNodeId} />
              ) : (
                <EvolverLineageInspector domain={selectedEvolverDomain} />
              )}
            </div>
          </div>
        )}

        {inspectorTab === "browse" && (
          <ShadeAttributeBrowser
            selectedShadeId={selectedShadeId}
            onSelectShade={(shadeId) => selectShade(shadeId, false)}
            onOpenDetail={(shadeId) => {
              selectShade(shadeId, true);
              setRightInspectorTab("detail", true);
            }}
          />
        )}

        {inspectorTab === "chamber" && (
          <PantheonChamberPane
            entityId={chamberEntity}
            surface="inspector"
            onRequestExpandSplit={() => {
              pinSplit({ kind: "chamber", targetId: chamberEntity });
              if (isMobileDrawer) setMobileRightDrawerOpen(false);
            }}
          />
        )}

        {inspectorTab === "oversight" && (
          <div className="flex-1 min-h-0 overflow-y-auto">
            <OversightBlackboardPane />
          </div>
        )}

        {inspectorTab === "artifact" && (
          <div className="flex-1 min-h-0 flex flex-col overflow-hidden">
            {!artifactPreview ? (
              <div
                className="flex-1 flex flex-col items-center justify-center p-6 text-center gap-2"
                style={{ color: "var(--cel-text-3)" }}
              >
                <FileCode2 className="w-6 h-6 opacity-50" />
                <div className="text-[12px] font-medium" style={{ color: "var(--cel-text-2)" }}>
                  Inline Report Inspector
                </div>
                <p className="text-[11px] leading-relaxed max-w-[240px]">
                  Select <strong>Inspect Report</strong> in Tree of Thought or Red/Blue Arena to preview
                  interactive HTML and Markdown proofs right inside Celestia.
                </p>
              </div>
            ) : (
              <>
                <div
                  className="px-3 py-2 flex items-center justify-between gap-2 shrink-0"
                  style={{
                    backgroundColor: "var(--cel-deck)",
                    borderBottom: "1px solid var(--cel-hairline)",
                  }}
                >
                  <span
                    className="text-[11.5px] font-medium truncate"
                    style={{ color: "var(--cel-text-1)" }}
                    title={artifactPreview.title}
                  >
                    {artifactPreview.title}
                  </span>
                  <button
                    type="button"
                    onClick={() => {
                      setNav("chat");
                      openArtifact(
                        {
                          id: artifactPreview.id,
                          kind: artifactPreview.kind,
                          title: artifactPreview.title,
                          language: artifactPreview.kind,
                          file_path: "",
                          content: artifactPreview.content,
                        },
                        "preview"
                      );
                    }}
                    className="px-2 py-0.5 rounded-[var(--cel-r-chip)] border font-mono text-[10px] inline-flex items-center gap-1 shrink-0 transition hover:bg-[var(--cel-hover)]"
                    style={{
                      borderColor: "var(--cel-cyan-line)",
                      backgroundColor: "var(--cel-cyan-soft)",
                      color: "var(--cel-cyan)",
                    }}
                  >
                    <ExternalLink className="w-2.5 h-2.5" />
                    Canvas
                  </button>
                </div>

                {artifactPreview.kind === "html" ? (
                  <iframe
                    title={artifactPreview.title}
                    sandbox="allow-scripts"
                    srcDoc={artifactPreview.content}
                    className="flex-1 w-full bg-white border-0"
                  />
                ) : (
                  <div className="flex-1 overflow-y-auto p-3.5">
                    <MarkdownRenderer content={artifactPreview.content} />
                  </div>
                )}
              </>
            )}
          </div>
        )}
      </div>
    </aside>
  );
}
