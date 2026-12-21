import { CheckCircle2, GitFork, XCircle } from "lucide-react";
import { useWorkbenchStore } from "../../../store";
import { CodeBlock } from "../../CodeBlock";
import { MarkdownRenderer } from "../../MarkdownRenderer";
import { StatusChip } from "../CelestiaPrimitives";
import type { TreeBranchInspectorProps } from "../types";

export function TreeBranchInspector({ nodeId }: TreeBranchInspectorProps) {
  const activeTree = useWorkbenchStore((s) => s.activeTree);
  const selectedTreeNodeId = useWorkbenchStore((s) => s.selectedTreeNodeId);

  const effectiveId = nodeId ?? selectedTreeNodeId;
  const node =
    activeTree?.nodes?.find((n) => n.id === effectiveId) ||
    activeTree?.nodes?.find((n) => n.id === activeTree.winner_id) ||
    activeTree?.nodes?.[0] ||
    null;

  if (!activeTree || !node) {
    return (
      <div
        className="p-6 text-center space-y-2"
        style={{ color: "var(--cel-text-3)" }}
      >
        <GitFork className="w-6 h-6 mx-auto opacity-45" />
        <div className="text-[12px] font-medium" style={{ color: "var(--cel-text-2)" }}>
          Branch Inspector
        </div>
        <p className="text-[11px] leading-relaxed">
          Select any node on the branching reasoning tree to inspect its proposal, rubric scores, code snippet, and verification log.
        </p>
      </div>
    );
  }

  const isWinner = node.id === activeTree.winner_id;
  const isPruned = Boolean(node.pruned);
  const scoreEntries = Object.entries(node.scores || {}).filter(
    ([, val]) => typeof val === "number" && Number.isFinite(val)
  );
  const maxRubricScore = scoreEntries.reduce(
    (acc, [, val]) => Math.max(acc, val > 10 ? 100 : 10),
    10
  );

  return (
    <div className="p-3.5 space-y-4">
      {/* Branch Header */}
      <div className="space-y-2">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-1.5">
            {isWinner ? (
              <StatusChip label="WINNER" tone="gold" dot size="sm" />
            ) : isPruned ? (
              <StatusChip label="PRUNED" tone="neutral" size="sm" />
            ) : (
              <StatusChip label="EXPLORED" tone="iris" size="sm" />
            )}
            {node.verification_ok === true && (
              <StatusChip label="VERIFIED" tone="ok" size="sm" />
            )}
            {node.verification_ok === false && (
              <StatusChip label="FAILED" tone="err" size="sm" />
            )}
          </div>
          <span
            className="font-mono text-[12px] font-semibold tabular-nums"
            style={{ color: isWinner ? "var(--cel-gold)" : "var(--cel-cyan)" }}
          >
            Score {Math.round(node.score ?? 0)}
          </span>
        </div>

        <div
          className="text-[13.5px] font-semibold leading-snug"
          style={{ color: "var(--cel-text-1)" }}
        >
          {node.title || node.id}
        </div>

        <div className="flex flex-wrap items-center gap-2 font-mono text-[10.5px]" style={{ color: "var(--cel-text-3)" }}>
          <span>ID: {node.id}</span>
          {typeof node.depth === "number" && <span>· Depth {node.depth}</span>}
          {node.strategy && (
            <span style={{ color: "var(--cel-iris)" }}>· {node.strategy}</span>
          )}
        </div>
      </div>

      {/* Rubric Scores Breakdown */}
      {scoreEntries.length > 0 && (
        <div
          className="p-2.5 rounded-[var(--cel-r-control)] border space-y-2"
          style={{
            backgroundColor: "var(--cel-deck)",
            borderColor: "var(--cel-hairline)",
          }}
        >
          <div className="cel-telemetry">Rubric Scores</div>
          <div className="space-y-2">
            {scoreEntries.map(([label, val]) => {
              const pct = Math.max(0, Math.min(100, (val / maxRubricScore) * 100));
              const barColor =
                pct >= 80
                  ? "var(--cel-state-ok)"
                  : pct >= 55
                  ? "var(--cel-cyan)"
                  : "var(--cel-state-warn)";
              return (
                <div key={label} className="space-y-1">
                  <div className="flex items-center justify-between gap-2 text-[11px]">
                    <span className="capitalize truncate" style={{ color: "var(--cel-text-2)" }}>
                      {label.replace(/_/g, " ")}
                    </span>
                    <span
                      className="font-mono tabular-nums font-medium shrink-0"
                      style={{ color: "var(--cel-text-1)" }}
                    >
                      {Number.isInteger(val) ? val : val.toFixed(1)}
                    </span>
                  </div>
                  <div
                    className="h-[3px] w-full rounded-full overflow-hidden"
                    style={{ backgroundColor: "var(--cel-hairline)" }}
                  >
                    <div
                      className="h-full rounded-full transition-all"
                      style={{ width: `${pct}%`, backgroundColor: barColor }}
                    />
                  </div>
                </div>
              );
            })}
          </div>
        </div>
      )}

      {/* Proposal Markdown */}
      {node.proposal && (
        <div className="space-y-1.5">
          <div className="cel-telemetry">Proposal</div>
          <div
            className="p-3 rounded-[var(--cel-r-control)] border"
            style={{
              backgroundColor: "var(--cel-deck)",
              borderColor: "var(--cel-hairline)",
            }}
          >
            <MarkdownRenderer content={node.proposal} />
          </div>
        </div>
      )}

      {/* Code Snippet */}
      {node.code_snippet && node.code_snippet.trim() && (
        <div className="space-y-1.5">
          <div className="cel-telemetry">Candidate Implementation</div>
          <CodeBlock language="python" code={node.code_snippet} />
        </div>
      )}

      {/* Verification Output */}
      {node.verification_output && (
        <div className="space-y-1.5">
          <div className="flex items-center gap-1.5 cel-telemetry">
            {node.verification_ok === true ? (
              <CheckCircle2 className="w-3.5 h-3.5" style={{ color: "var(--cel-state-ok)" }} />
            ) : node.verification_ok === false ? (
              <XCircle className="w-3.5 h-3.5" style={{ color: "var(--cel-state-err)" }} />
            ) : null}
            <span>Verification Output</span>
          </div>
          <pre
            className="p-2.5 rounded-[var(--cel-r-control)] border font-mono text-[11px] leading-relaxed whitespace-pre-wrap overflow-x-auto"
            style={{
              backgroundColor: "var(--cel-code-surface)",
              borderColor:
                node.verification_ok === false
                  ? "var(--cel-state-err-line)"
                  : "var(--cel-state-ok-line)",
              color:
                node.verification_ok === false
                  ? "var(--cel-state-err)"
                  : "var(--cel-state-ok)",
            }}
          >
            {node.verification_output}
          </pre>
        </div>
      )}
    </div>
  );
}
