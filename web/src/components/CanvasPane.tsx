import { useEffect, useId, useMemo, useRef, useState } from "react";
import mermaid from "mermaid";
import {
  Check,
  Code2,
  Copy,
  Download,
  Eye,
  FileDiff,
  Maximize2,
  Minimize2,
  Monitor,
  Pencil,
  Save,
  Smartphone,
  X,
  ZoomIn,
  ZoomOut,
  RotateCcw,
} from "lucide-react";
import { api } from "../api";
import { useWorkbenchStore } from "../store";
import type { CanvasMode, ThemeId, ThreadArtifact } from "../types";
import { CodeBlock, DiffLinesView } from "./CodeBlock";
import { MarkdownRenderer } from "./MarkdownRenderer";

function computeSimpleLineDiff(oldText: string, newText: string, filePath: string): string {
  const a = oldText.replace(/\r\n/g, "\n").split("\n");
  const b = newText.replace(/\r\n/g, "\n").split("\n");
  if (oldText === newText) {
    return `--- a/${filePath}\n+++ b/${filePath}\n(No differences — matches workspace file)`;
  }
  const out: string[] = [`--- a/${filePath}`, `+++ b/${filePath}`, `@@ -1,${a.length} +1,${b.length} @@`];
  const maxLen = Math.max(a.length, b.length);
  for (let i = 0; i < Math.min(maxLen, 600); i += 1) {
    const la = a[i];
    const lb = b[i];
    if (la === lb) {
      out.push(` ${la ?? ""}`);
    } else {
      if (la !== undefined) out.push(`-${la}`);
      if (lb !== undefined) out.push(`+${lb}`);
    }
  }
  return out.join("\n");
}

function buildSandboxedSrcDoc(art: ThreadArtifact): string {
  const k = String(art.kind || "").toLowerCase();
  const lang = String(art.language || "").toLowerCase();
  const raw = art.content || "";

  if (k === "react" || lang === "jsx" || lang === "tsx") {
    const safeJson = JSON.stringify(raw).replace(/<\//g, "<\\/");
    return `<!doctype html>
<html>
<head>
<meta charset="utf-8" />
<script src="https://cdn.tailwindcss.com"></script>
<script crossorigin src="https://unpkg.com/react@18/umd/react.production.min.js"></script>
<script crossorigin src="https://unpkg.com/react-dom@18/umd/react-dom.production.min.js"></script>
<script src="https://unpkg.com/@babel/standalone/babel.min.js"></script>
<style>body{margin:0;padding:16px;font-family:Inter,system-ui,sans-serif;background:#fff;color:#0f172a;}</style>
</head>
<body>
<div id="app"></div>
<pre id="err" style="color:#dc2626;font-size:12px;white-space:pre-wrap;display:none;"></pre>
<script>
try {
  const src = ${safeJson};
  const transformed = Babel.transform(src, { presets: ["react", "typescript"], filename: "Artifact.tsx" }).code;
  const wrapped = transformed
    .replace(/export\\s+default\\s+function\\s+(\\w+)/g, "function $1; window.__App = $1;")
    .replace(/export\\s+default\\s+/g, "window.__App = ");
  const fn = new Function("React", "ReactDOM", wrapped + "\\nreturn window.__App || (typeof App !== 'undefined' ? App : null);");
  const Comp = fn(React, ReactDOM);
  if (Comp) {
    ReactDOM.createRoot(document.getElementById("app")).render(React.createElement(Comp));
  } else {
    document.getElementById("err").style.display = "block";
    document.getElementById("err").textContent = "No default exported React component found.";
  }
} catch (e) {
  document.getElementById("err").style.display = "block";
  document.getElementById("err").textContent = String(e && e.stack || e);
}
</script>
</body>
</html>`;
  }

  if (k === "svg" || lang === "svg") {
    return `<!doctype html><html><body style="margin:0;display:flex;align-items:center;justify-content:center;min-height:100vh;background:#0b0d14;">${raw}</body></html>`;
  }

  if (/<html[\s>]/i.test(raw) || /<!doctype/i.test(raw)) {
    return raw;
  }

  return `<!doctype html>
<html>
<head>
<meta charset="utf-8" />
<script src="https://cdn.tailwindcss.com"></script>
<style>body{margin:0;padding:16px;font-family:Inter,system-ui,sans-serif;}</style>
</head>
<body>${raw}</body>
</html>`;
}

function ZoomableDiagram({
  content,
  isMermaid,
  theme,
}: {
  content: string;
  isMermaid: boolean;
  theme: ThemeId;
}) {
  const uid = useId().replace(/:/g, "_");
  const [svg, setSvg] = useState(isMermaid ? "" : content);
  const [err, setErr] = useState("");
  const [zoom, setZoom] = useState(1);

  useEffect(() => {
    if (!isMermaid) {
      setSvg(content);
      setErr("");
      return;
    }
    let active = true;
    const mermaidTheme = theme === "daylight" ? "default" : "dark";
    try {
      mermaid.initialize({ startOnLoad: false, theme: mermaidTheme, securityLevel: "strict" });
      mermaid
        .render(`canvas_mmd_${uid}_${mermaidTheme}`, content)
        .then((res) => {
          if (active) {
            setSvg(res.svg);
            setErr("");
          }
        })
        .catch((e) => {
          if (active) setErr(String(e));
        });
    } catch (e) {
      if (active) setErr(String(e));
    }
    return () => {
      active = false;
    };
  }, [content, isMermaid, theme, uid]);

  return (
    <div className="h-full flex flex-col">
      <div className="px-3 py-1.5 border-b border-[var(--border-subtle)] flex items-center gap-1.5 text-[11px] bg-[var(--bg-subtle)]">
        <button
          type="button"
          onClick={() => setZoom((z) => Math.max(0.4, +(z - 0.2).toFixed(2)))}
          className="p-1 rounded hover:bg-[var(--bg-hover)]"
          title="Zoom out"
        >
          <ZoomOut className="w-3.5 h-3.5" />
        </button>
        <span className="font-mono w-11 text-center text-[var(--text-secondary)]">
          {Math.round(zoom * 100)}%
        </span>
        <button
          type="button"
          onClick={() => setZoom((z) => Math.min(3, +(z + 0.2).toFixed(2)))}
          className="p-1 rounded hover:bg-[var(--bg-hover)]"
          title="Zoom in"
        >
          <ZoomIn className="w-3.5 h-3.5" />
        </button>
        <button
          type="button"
          onClick={() => setZoom(1)}
          className="p-1 rounded hover:bg-[var(--bg-hover)]"
          title="Reset zoom"
        >
          <RotateCcw className="w-3.5 h-3.5" />
        </button>
      </div>
      <div className="flex-1 overflow-auto p-6 flex items-center justify-center bg-[var(--code-bg)]">
        {err ? (
          <pre className="text-xs text-[var(--danger)] font-mono whitespace-pre-wrap">{err}</pre>
        ) : (
          <div
            style={{ transform: `scale(${zoom})`, transformOrigin: "center center" }}
            className="transition-transform duration-150"
            dangerouslySetInnerHTML={{ __html: svg }}
          />
        )}
      </div>
    </div>
  );
}

export function CanvasPane() {
  const canvasOpen = useWorkbenchStore((s) => s.canvasOpen);
  const canvasWidth = useWorkbenchStore((s) => s.canvasWidth);
  const canvasMode = useWorkbenchStore((s) => s.canvasMode);
  const artifacts = useWorkbenchStore((s) => s.artifacts);
  const activeArtifact = useWorkbenchStore((s) => s.activeArtifact);
  const theme = useWorkbenchStore((s) => s.theme);
  const activeWorkspace = useWorkbenchStore((s) => s.runtime.active_workspace_path);
  const setCanvasOpen = useWorkbenchStore((s) => s.setCanvasOpen);
  const setCanvasWidth = useWorkbenchStore((s) => s.setCanvasWidth);
  const setCanvasMode = useWorkbenchStore((s) => s.setCanvasMode);
  const openArtifact = useWorkbenchStore((s) => s.openArtifact);
  const updateActiveArtifactContent = useWorkbenchStore((s) => s.updateActiveArtifactContent);

  const [fullscreen, setFullscreen] = useState(false);
  const [viewport, setViewport] = useState<"desktop" | "mobile">("desktop");
  const [copied, setCopied] = useState(false);
  const [applying, setApplying] = useState(false);
  const [applyMsg, setApplyMsg] = useState<string | null>(null);
  const [workspaceDiff, setWorkspaceDiff] = useState<string>("");
  const [imgZoom, setImgZoom] = useState(1);
  const [editDraft, setEditDraft] = useState<string>("");
  const [isDirty, setIsDirty] = useState(false);

  const dragStateRef = useRef<{ startX: number; startW: number } | null>(null);

  const shown = activeArtifact || artifacts[0] || null;

  useEffect(() => {
    setEditDraft(shown?.content || "");
    setIsDirty(false);
  }, [shown?.id, shown?.file_path, shown?.content]);
  const kind = String(shown?.kind || "").toLowerCase();
  const lang = String(shown?.language || "").toLowerCase();
  const isImage = kind === "image" || Boolean(shown?.preview_url && !shown?.content);
  const isHtmlOrReact = kind === "html" || kind === "react" || lang === "html" || lang === "jsx" || lang === "tsx";
  const isMermaid = kind === "mermaid" || lang === "mermaid";
  const isSvg = kind === "svg" || lang === "svg";
  const isMarkdown = kind === "markdown" || lang === "markdown" || lang === "md";
  const isRawDiff = kind === "diff" || lang === "diff" || lang === "patch";

  const srcDoc = useMemo(() => {
    if (!shown || !isHtmlOrReact) return "";
    return buildSandboxedSrcDoc(shown);
  }, [shown, isHtmlOrReact]);

  // Compute live workspace diff when Diff tab is active and artifact targets a file path
  useEffect(() => {
    if (!canvasOpen || canvasMode !== "diff" || !shown || isRawDiff || !shown.file_path) {
      setWorkspaceDiff("");
      return;
    }
    let active = true;
    void api
      .workspaceFile(shown.file_path, activeWorkspace)
      .then((res) => {
        if (!active) return;
        const diff = computeSimpleLineDiff(res.exists ? res.content : "", shown.content || "", shown.file_path);
        setWorkspaceDiff(diff);
      })
      .catch(() => {
        if (active) setWorkspaceDiff("");
      });
    return () => {
      active = false;
    };
  }, [canvasOpen, canvasMode, shown, isRawDiff, activeWorkspace]);

  const startResize = (e: React.MouseEvent<HTMLDivElement>) => {
    e.preventDefault();
    dragStateRef.current = { startX: e.clientX, startW: canvasWidth };
    const onMove = (ev: MouseEvent) => {
      if (!dragStateRef.current) return;
      const delta = dragStateRef.current.startX - ev.clientX;
      setCanvasWidth(dragStateRef.current.startW + delta);
    };
    const onUp = () => {
      dragStateRef.current = null;
      window.removeEventListener("mousemove", onMove);
      window.removeEventListener("mouseup", onUp);
    };
    window.addEventListener("mousemove", onMove);
    window.addEventListener("mouseup", onUp);
  };

  if (!canvasOpen) return null;

  const copyContent = () => {
    if (!shown?.content) return;
    void navigator.clipboard.writeText(shown.content);
    setCopied(true);
    window.setTimeout(() => setCopied(false), 1400);
  };

  const downloadContent = () => {
    if (!shown) return;
    const blob = new Blob([shown.content || ""], { type: "text/plain;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = shown.file_path?.split("/").pop() || `${shown.title || "artifact"}.${shown.language || "txt"}`;
    a.click();
    URL.revokeObjectURL(url);
  };

  const applyToWorkspace = async (overrideContent?: string) => {
    if (!shown?.file_path || applying) return;
    const contentToSave = overrideContent !== undefined ? overrideContent : isDirty ? editDraft : shown.content;
    setApplying(true);
    setApplyMsg(null);
    try {
      await api.workspaceApply({
        path: shown.file_path,
        content: contentToSave,
        workspace: activeWorkspace || undefined,
      });
      updateActiveArtifactContent(contentToSave);
      setIsDirty(false);
      setApplyMsg("Saved");
      window.setTimeout(() => setApplyMsg(null), 2200);
    } catch {
      setApplyMsg("Failed");
      window.setTimeout(() => setApplyMsg(null), 2600);
    } finally {
      setApplying(false);
    }
  };

  const modeButtons: Array<{ id: CanvasMode; label: string; icon: typeof Eye }> = [
    { id: "preview", label: "Preview", icon: Eye },
    { id: "code", label: "Code", icon: Code2 },
    { id: "edit", label: "Edit", icon: Pencil },
    { id: "diff", label: "Diff", icon: FileDiff },
  ];

  const containerClass = fullscreen
    ? "fixed inset-3 z-50 rounded-2xl glass-modal flex flex-col overflow-hidden"
    : "fixed inset-y-0 right-0 z-40 w-full sm:w-[460px] md:static md:z-auto shrink-0 border-l border-[var(--border-subtle)] bg-[var(--bg-elevated)] flex flex-col h-full relative";

  return (
    <aside
      aria-label="Live Canvas and Artifacts"
      className={containerClass}
      style={!fullscreen && typeof window !== "undefined" && window.innerWidth >= 768 ? { width: canvasWidth } : undefined}
    >
      {/* Drag Resize Handle */}
      {!fullscreen && (
        <div
          onMouseDown={startResize}
          title="Drag to resize Canvas"
          className="hidden md:block absolute left-0 top-0 bottom-0 w-1.5 -ml-0.5 cursor-col-resize hover:bg-[var(--accent)]/60 transition z-20"
        />
      )}

      {/* Header */}
      <div className="h-10 px-3 border-b border-[var(--border-subtle)] flex items-center justify-between gap-2 shrink-0 bg-[var(--bg-elevated)]">
        <div className="flex items-center gap-2 min-w-0 flex-1">
          {artifacts.length > 0 ? (
            <select
              value={String(shown?.id ?? artifacts.indexOf(shown!))}
              onChange={(e) => {
                const picked = artifacts.find(
                  (a, idx) => String(a.id ?? idx) === e.target.value
                );
                if (picked) openArtifact(picked);
              }}
              aria-label="Select artifact"
              className="text-xs font-medium bg-[var(--select-bg)] text-[var(--select-text)] border border-[var(--border-subtle)] rounded-md px-2 py-1 max-w-[200px] truncate outline-none"
            >
              {artifacts.map((a, idx) => (
                <option key={String(a.id ?? idx)} value={String(a.id ?? idx)}>
                  {a.title || a.file_path || a.kind} {a.version ? `(v${a.version})` : ""}
                </option>
              ))}
            </select>
          ) : (
            <span className="text-xs font-semibold text-[var(--text-secondary)]">Live Canvas</span>
          )}

          {shown?.version && (
            <span className="px-1.5 py-0.5 rounded bg-[var(--accent-soft)] text-[var(--accent)] font-mono text-[10px] font-semibold shrink-0">
              v{shown.version}
            </span>
          )}
        </div>

        <div className="flex items-center gap-1 shrink-0">
          {shown && !isImage && (
            <div className="flex items-center p-0.5 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-subtle)] mr-1">
              {modeButtons.map((m) => {
                const Icon = m.icon;
                const active = canvasMode === m.id;
                return (
                  <button
                    key={m.id}
                    type="button"
                    onClick={() => setCanvasMode(m.id)}
                    className={`px-2 py-0.5 rounded-md text-[11px] font-medium flex items-center gap-1 transition ${
                      active
                        ? "bg-[var(--bg-elevated)] text-[var(--text-primary)] shadow-sm"
                        : "text-[var(--text-muted)] hover:text-[var(--text-primary)]"
                    }`}
                  >
                    <Icon className="w-3 h-3" />
                    <span className="hidden lg:inline">{m.label}</span>
                  </button>
                );
              })}
            </div>
          )}

          {shown?.content && (
            <>
              {shown.file_path && !isRawDiff && (
                <button
                  type="button"
                  disabled={applying}
                  onClick={() => void applyToWorkspace()}
                  className="px-2 py-1 rounded-md text-[11px] font-medium bg-[var(--ok)]/15 text-[var(--ok)] hover:bg-[var(--ok)]/25 transition disabled:opacity-50"
                  title={`Apply to ${shown.file_path}`}
                >
                  {applyMsg || (applying ? "Saving..." : "Apply")}
                </button>
              )}
              <button
                type="button"
                onClick={copyContent}
                className="p-1.5 rounded-md hover:bg-[var(--bg-hover)] text-[var(--text-secondary)]"
                title="Copy content"
              >
                {copied ? <Check className="w-3.5 h-3.5 text-[var(--ok)]" /> : <Copy className="w-3.5 h-3.5" />}
              </button>
              <button
                type="button"
                onClick={downloadContent}
                className="p-1.5 rounded-md hover:bg-[var(--bg-hover)] text-[var(--text-secondary)]"
                title="Download artifact"
              >
                <Download className="w-3.5 h-3.5" />
              </button>
            </>
          )}

          <button
            type="button"
            onClick={() => setFullscreen((f) => !f)}
            className="p-1.5 rounded-md hover:bg-[var(--bg-hover)] text-[var(--text-secondary)]"
            title={fullscreen ? "Exit fullscreen" : "Expand Canvas"}
          >
            {fullscreen ? <Minimize2 className="w-3.5 h-3.5" /> : <Maximize2 className="w-3.5 h-3.5" />}
          </button>
          <button
            type="button"
            onClick={() => {
              setFullscreen(false);
              setCanvasOpen(false);
            }}
            aria-label="Close Canvas"
            className="p-1.5 rounded-md hover:bg-[var(--bg-hover)] text-[var(--text-secondary)]"
          >
            <X className="w-4 h-4" />
          </button>
        </div>
      </div>

      {/* Body */}
      <div className="flex-1 overflow-auto min-h-0 bg-[var(--bg-base)]">
        {!shown ? (
          <div className="h-full flex flex-col items-center justify-center p-8 text-center space-y-2">
            <Code2 className="w-8 h-8 text-[var(--text-muted)] opacity-50" />
            <div className="text-sm font-medium text-[var(--text-secondary)]">Live Canvas Ready</div>
            <p className="text-xs text-[var(--text-muted)] max-w-xs">
              Click <strong>Preview</strong> or <strong>Canvas</strong> on any code block, diff, HTML/React widget,
              Mermaid diagram, or Vision screenshot to inspect it side-by-side.
            </p>
          </div>
        ) : isImage ? (
          <div className="h-full flex flex-col">
            <div className="px-3 py-1.5 border-b border-[var(--border-subtle)] flex items-center justify-between text-[11px] bg-[var(--bg-subtle)]">
              <span className="truncate font-mono text-[var(--text-secondary)]">{shown.title || "Screenshot / Vision"}</span>
              <div className="flex items-center gap-1">
                <button type="button" onClick={() => setImgZoom((z) => Math.max(0.5, +(z - 0.25).toFixed(2)))} className="p-1 rounded hover:bg-[var(--bg-hover)]"><ZoomOut className="w-3.5 h-3.5" /></button>
                <span className="font-mono w-10 text-center">{Math.round(imgZoom * 100)}%</span>
                <button type="button" onClick={() => setImgZoom((z) => Math.min(4, +(z + 0.25).toFixed(2)))} className="p-1 rounded hover:bg-[var(--bg-hover)]"><ZoomIn className="w-3.5 h-3.5" /></button>
              </div>
            </div>
            <div className="flex-1 overflow-auto p-4 flex items-center justify-center bg-[var(--code-bg)]">
              <img
                src={shown.preview_url || shown.content}
                alt={shown.title || "Vision capture"}
                style={{ transform: `scale(${imgZoom})`, transformOrigin: "center center" }}
                className="max-w-full rounded-lg border border-[var(--border-strong)] transition-transform"
              />
            </div>
          </div>
        ) : canvasMode === "edit" ? (
          <div className="h-full flex flex-col">
            <div className="px-3 py-1.5 border-b border-[var(--border-subtle)] bg-[var(--bg-subtle)] flex items-center justify-between gap-2 text-[11px]">
              <span className="font-mono text-[var(--text-secondary)] truncate">
                {shown.file_path || shown.title}
                {isDirty ? " • unsaved" : ""}
              </span>
              <button
                type="button"
                disabled={applying || (!shown.file_path && !isDirty)}
                onClick={() => {
                  if (shown.file_path) {
                    void applyToWorkspace(editDraft);
                  } else {
                    updateActiveArtifactContent(editDraft);
                    setIsDirty(false);
                  }
                }}
                className="px-2.5 py-0.5 rounded-md bg-[var(--accent)] text-white font-semibold inline-flex items-center gap-1 disabled:opacity-40"
              >
                <Save className="w-3 h-3" />
                {applyMsg || (applying ? "Saving..." : "Save (Ctrl+S)")}
              </button>
            </div>
            <textarea
              aria-label="Live inline file editor"
              value={editDraft}
              onChange={(e) => {
                setEditDraft(e.target.value);
                setIsDirty(true);
              }}
              onKeyDown={(e) => {
                if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s") {
                  e.preventDefault();
                  if (shown.file_path) {
                    void applyToWorkspace(editDraft);
                  } else {
                    updateActiveArtifactContent(editDraft);
                    setIsDirty(false);
                  }
                }
              }}
              spellCheck={false}
              className="flex-1 w-full p-4 bg-[var(--code-bg)] text-[var(--code-text)] font-mono text-[12.5px] leading-relaxed outline-none resize-none select-text"
            />
          </div>
        ) : canvasMode === "diff" ? (
          <div className="p-3">
            {isRawDiff ? (
              <div className="rounded-xl overflow-hidden border border-[var(--border-subtle)] bg-[var(--code-bg)]">
                <DiffLinesView diffText={shown.content || ""} />
              </div>
            ) : workspaceDiff ? (
              <div className="rounded-xl overflow-hidden border border-[var(--border-subtle)] bg-[var(--code-bg)]">
                <DiffLinesView diffText={workspaceDiff} />
              </div>
            ) : (
              <div className="p-6 text-center text-xs text-[var(--text-muted)]">
                No workspace file path associated with this artifact to diff against.
              </div>
            )}
          </div>
        ) : canvasMode === "preview" && isHtmlOrReact ? (
          <div className="h-full flex flex-col">
            <div className="px-3 py-1.5 border-b border-[var(--border-subtle)] flex items-center justify-between text-[11px] bg-[var(--bg-subtle)]">
              <span className="text-[var(--text-muted)]">Sandboxed Live Preview</span>
              <div className="flex items-center gap-1">
                <button
                  type="button"
                  onClick={() => setViewport("desktop")}
                  className={`p-1 rounded ${viewport === "desktop" ? "bg-[var(--accent-soft)] text-[var(--accent)]" : "text-[var(--text-muted)] hover:bg-[var(--bg-hover)]"}`}
                  title="Desktop viewport"
                >
                  <Monitor className="w-3.5 h-3.5" />
                </button>
                <button
                  type="button"
                  onClick={() => setViewport("mobile")}
                  className={`p-1 rounded ${viewport === "mobile" ? "bg-[var(--accent-soft)] text-[var(--accent)]" : "text-[var(--text-muted)] hover:bg-[var(--bg-hover)]"}`}
                  title="Mobile viewport (390px)"
                >
                  <Smartphone className="w-3.5 h-3.5" />
                </button>
              </div>
            </div>
            <div className="flex-1 p-3 flex justify-center overflow-auto bg-[var(--bg-panel)]">
              <iframe
                title={shown.title || "Live Preview"}
                sandbox="allow-scripts"
                srcDoc={srcDoc}
                className={`bg-white rounded-xl border border-[var(--border-strong)] shadow-md h-full min-h-[380px] transition-all ${
                  viewport === "mobile" ? "w-[390px]" : "w-full"
                }`}
              />
            </div>
          </div>
        ) : canvasMode === "preview" && (isMermaid || isSvg) ? (
          <ZoomableDiagram content={shown.content || ""} isMermaid={isMermaid} theme={theme} />
        ) : canvasMode === "preview" && isMarkdown ? (
          <div className="p-6 max-w-2xl mx-auto">
            <MarkdownRenderer content={shown.content || ""} />
          </div>
        ) : (
          <div className="p-3">
            <CodeBlock
              language={shown.language || (isRawDiff ? "diff" : "text")}
              code={shown.content || ""}
              filePath={shown.file_path}
              showLineNumbers
              hideHeader
            />
          </div>
        )}
      </div>
    </aside>
  );
}
