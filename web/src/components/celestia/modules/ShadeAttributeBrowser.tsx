import { useMemo, useState } from "react";
import { ArrowUpRight, Filter, RotateCcw, Search, X } from "lucide-react";
import { useWorkbenchStore } from "../../../store";
import { EntityMedallion, EntitySigil, resolveEntityVisual } from "../../EntityVisuals";
import { StatusChip, type CelestiaTone } from "../CelestiaPrimitives";
import type { ShadeAttributeBrowserProps } from "../types";
import {
  buildShadeBrowserRows,
  createEmptyBrowserFilters,
  extractShadeBrowserFacets,
  filterShadeBrowserRows,
  hasActiveBrowserFilters,
  resolveSelectedShadeRow,
  toggleFilterChip,
  type ShadeBrowserFilterState,
  type ShadeFacetOption,
} from "./shadeAttributeBrowserLogic";

const statusTone = (status: string): CelestiaTone =>
  status === "active" ? "ok" : status === "censured" ? "warn" : status === "stripped" ? "err" : "neutral";

export function ShadeAttributeBrowser({
  selectedShadeId,
  onSelectShade,
  onOpenDetail,
}: ShadeAttributeBrowserProps) {
  const shadesStatus = useWorkbenchStore((s) => s.shadesStatus);
  const meetingsCache = useWorkbenchStore((s) => s.meetingsCache);
  const [filters, setFilters] = useState<ShadeBrowserFilterState>(createEmptyBrowserFilters);

  const allRows = useMemo(() => buildShadeBrowserRows(shadesStatus?.shades, meetingsCache), [shadesStatus?.shades, meetingsCache]);
  const facets = useMemo(() => extractShadeBrowserFacets(allRows), [allRows]);
  const filteredRows = useMemo(() => filterShadeBrowserRows(allRows, filters), [allRows, filters]);
  const selectedRow = useMemo(() => resolveSelectedShadeRow(filteredRows, selectedShadeId), [filteredRows, selectedShadeId]);
  const filtersActive = hasActiveBrowserFilters(filters);

  const renderChipGroup = (label: string, options: readonly ShadeFacetOption[], selected: readonly string[], onToggle: (v: string) => void) =>
    options.length === 0 ? null : (
      <div className="space-y-1">
        <div className="text-[10px] font-mono uppercase tracking-[0.06em] text-[var(--cel-text-3)]">{label}</div>
        <div className="flex flex-wrap gap-1">
          {options.map((opt) => {
            const active = selected.includes(opt.value);
            return (
              <button
                key={`${label}:${opt.value}`}
                type="button"
                aria-pressed={active}
                onClick={() => onToggle(opt.value)}
                title={opt.label}
                className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded-[var(--cel-r-chip)] border text-[10.5px] font-medium transition max-w-full"
                style={{
                  backgroundColor: active ? "var(--cel-cyan-soft)" : "var(--cel-elevated)",
                  borderColor: active ? "var(--cel-cyan-line)" : "var(--cel-hairline)",
                  color: active ? "var(--cel-cyan)" : "var(--cel-text-2)",
                }}
              >
                <span className="truncate max-w-[130px]">{opt.label}</span>
                <span className="font-mono text-[9.5px] opacity-75 tabular-nums">{opt.count}</span>
              </button>
            );
          })}
        </div>
      </div>
    );

  return (
    <div className="flex-1 min-h-0 flex flex-col overflow-hidden">
      <div className="p-2.5 space-y-2 shrink-0" style={{ backgroundColor: "var(--cel-deck)", borderBottom: "1px solid var(--cel-hairline)" }}>
        <div className="flex items-center gap-1.5">
          <div className="relative flex-1 min-w-0">
            <Search className="w-3.5 h-3.5 absolute left-2 top-1/2 -translate-y-1/2 pointer-events-none" style={{ color: "var(--cel-text-3)" }} />
            <input
              type="search"
              aria-label="Search shades and attributes"
              value={filters.query}
              onChange={(e) => setFilters((prev) => ({ ...prev, query: e.target.value }))}
              placeholder="Search name, role, bias, authority..."
              className="w-full h-7 pl-7 pr-6 rounded-[var(--cel-r-control)] border text-[11px] outline-none transition"
              style={{ backgroundColor: "var(--cel-surface)", borderColor: "var(--cel-hairline)", color: "var(--cel-text-1)" }}
            />
            {filters.query && (
              <button type="button" aria-label="Clear search" onClick={() => setFilters((prev) => ({ ...prev, query: "" }))} className="absolute right-1.5 top-1/2 -translate-y-1/2 p-0.5 rounded hover:bg-[var(--cel-hover)]" style={{ color: "var(--cel-text-3)" }}>
                <X className="w-3 h-3" />
              </button>
            )}
          </div>
          <span className="text-[10px] font-mono tabular-nums shrink-0 px-1.5 py-0.5 rounded-[var(--cel-r-chip)] border" style={{ backgroundColor: "var(--cel-elevated)", borderColor: "var(--cel-hairline)", color: "var(--cel-text-2)" }}>
            {filteredRows.length}/{allRows.length}
          </span>
        </div>

        <div className="space-y-1.5">
          {renderChipGroup("Role", facets.roles, filters.roles, (v) => setFilters((p) => ({ ...p, roles: toggleFilterChip(p.roles, v) })))}
          {renderChipGroup("Status", facets.statuses, filters.statuses, (v) => setFilters((p) => ({ ...p, statuses: toggleFilterChip(p.statuses, v) })))}
          {renderChipGroup("Conclave", facets.conclaves.slice(0, 6), filters.conclaves, (v) => setFilters((p) => ({ ...p, conclaves: toggleFilterChip(p.conclaves, v) })))}
        </div>

        {filtersActive && (
          <div className="flex items-center justify-between pt-0.5">
            <span className="inline-flex items-center gap-1 text-[10px] text-[var(--cel-text-3)]">
              <Filter className="w-2.5 h-2.5" />
              Filters active
            </span>
            <button type="button" onClick={() => setFilters(createEmptyBrowserFilters())} className="inline-flex items-center gap-1 text-[10px] font-medium hover:underline" style={{ color: "var(--cel-cyan)" }}>
              <RotateCcw className="w-2.5 h-2.5" />
              Reset
            </button>
          </div>
        )}
      </div>

      <div className="flex-1 min-h-0 overflow-y-auto p-2.5 space-y-3">
        {allRows.length === 0 ? (
          <div className="cel-panel p-4 text-center text-[11px] text-[var(--cel-text-3)]">Awaiting Pantheon shade data.</div>
        ) : filteredRows.length === 0 ? (
          <div className="cel-panel p-4 text-center space-y-2">
            <div className="text-[11.5px] font-medium text-[var(--cel-text-2)]">No shades match the active filters</div>
            <button type="button" onClick={() => setFilters(createEmptyBrowserFilters())} className="cel-btn cel-btn-cyan h-6 px-2.5 text-[10.5px]">Clear filters</button>
          </div>
        ) : (
          <div role="listbox" aria-label="Filtered shades" className="space-y-1.5">
            {filteredRows.map((row) => {
              const isSelected = selectedRow?.id === row.id;
              const vis = resolveEntityVisual(row.id);
              return (
                <button
                  key={row.id}
                  type="button"
                  role="option"
                  aria-selected={isSelected}
                  onClick={() => onSelectShade(row.id)}
                  className="w-full text-left p-2 rounded-[var(--cel-r-control)] border transition flex items-start gap-2"
                  style={{
                    backgroundColor: isSelected ? "var(--cel-elevated)" : "var(--cel-surface)",
                    borderColor: isSelected ? "var(--cel-cyan-line)" : "var(--cel-hairline)",
                  }}
                >
                  <EntitySigil entityId={row.id} size={16} className="shrink-0 mt-0.5" />
                  <div className="min-w-0 flex-1 space-y-0.5">
                    <div className="flex items-center justify-between gap-1.5">
                      <span className="text-[12px] font-semibold truncate" style={{ color: isSelected ? vis.accentVar : "var(--cel-text-1)" }}>{row.name}</span>
                      <StatusChip label={row.status} tone={statusTone(row.status)} size="sm" />
                    </div>
                    <div className="text-[10.5px] text-[var(--cel-text-3)] truncate">{row.role} · {row.title}</div>
                    <div className="flex items-center gap-2 font-mono text-[10px] tabular-nums text-[var(--cel-text-2)]">
                      <span>M:{row.merit}</span>
                      <span>L:{row.loyalty}</span>
                      <span>C:{row.conclaves.length}</span>
                    </div>
                  </div>
                </button>
              );
            })}
          </div>
        )}

        {selectedRow && (
          <section aria-label="Selected shade attributes" className="cel-panel p-2.5 space-y-2.5">
            <div className="flex items-start gap-2.5">
              <EntityMedallion entityId={selectedRow.id} size="sm" variant="orbital" />
              <div className="min-w-0 flex-1">
                <div className="flex items-center justify-between gap-1.5">
                  <h4 className="text-[12.5px] font-semibold truncate" style={{ color: resolveEntityVisual(selectedRow.id).accentVar }}>{selectedRow.name}</h4>
                  <button type="button" onClick={() => onOpenDetail(selectedRow.id)} className="inline-flex items-center gap-0.5 text-[10px] font-medium shrink-0 hover:underline" style={{ color: "var(--cel-cyan)" }}>
                    Full Dossier
                    <ArrowUpRight className="w-3 h-3" />
                  </button>
                </div>
                <div className="text-[10.5px] text-[var(--cel-text-3)] truncate">{selectedRow.title}</div>
              </div>
            </div>
            {selectedRow.motto && <p className="text-[10.5px] italic text-[var(--cel-text-2)] leading-snug">&ldquo;{selectedRow.motto}&rdquo;</p>}
            <dl className="divide-y text-[10.5px]" style={{ borderTop: "1px solid var(--cel-hairline)" }}>
              {selectedRow.attributes.map((attr) => (
                <div key={attr.key} className="py-1.5 flex items-start justify-between gap-2" style={{ borderColor: "var(--cel-hairline)" }}>
                  <dt className="text-[var(--cel-text-3)] shrink-0">{attr.label}</dt>
                  <dd className="text-right font-mono text-[var(--cel-text-1)] break-words min-w-0">{attr.value}</dd>
                </div>
              ))}
            </dl>
          </section>
        )}
      </div>
    </div>
  );
}
