import { Children, isValidElement, useEffect, useId, useMemo, useState, type ReactNode } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import remarkMath from "remark-math";
import rehypeKatex from "rehype-katex";
import mermaid from "mermaid";
import { Code2, Maximize2 } from "lucide-react";
import { useWorkbenchStore } from "../store";
import type { ThemeId } from "../types";
import { CodeBlock } from "./CodeBlock";
import { parseWorkspaceFileRef, WorkspaceFileLink } from "./chat/WorkspaceFileLink";

function preprocessProseDollars(src: string): string {
  const tokenRe = /(```[\s\S]*?```|~~~[\s\S]*?~~~|`[^`\n]+`)/g;
  const parts = src.split(tokenRe);
  return parts
    .map((part, idx) => {
      if (idx % 2 === 1) return part;
      return part.replace(
        /(?<![\\$])\$(?=(?:\d|[A-Z_][A-Z0-9_]{1,}\b|\(|\{))(?!\$)/g,
        "\\$"
      );
    })
    .join("");
}

let lastMermaidTheme: string | null = null;

function MermaidBlock({ code, theme }: { code: string; theme: ThemeId }) {
  const uid = useId().replace(/:/g, "_");
  const openArtifact = useWorkbenchStore((s) => s.openArtifact);
  const [svg, setSvg] = useState<string>("");
  const [err, setErr] = useState<string>("");
  const [showSource, setShowSource] = useState(false);

  useEffect(() => {
    let active = true;
    const mermaidTheme = theme === "daylight" ? "default" : "dark";
    const timer = window.setTimeout(() => {
      try {
        if (lastMermaidTheme !== mermaidTheme) {
          mermaid.initialize({
            startOnLoad: false,
            theme: mermaidTheme,
            securityLevel: "strict",
          });
          lastMermaidTheme = mermaidTheme;
        }
        mermaid
          .render(`mmd_${uid}_${mermaidTheme}`, code)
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
    }, 200);

    return () => {
      active = false;
      window.clearTimeout(timer);
    };
  }, [code, uid, theme]);

  if (err || showSource) {
    return (
      <div className="my-2.5 rounded-xl overflow-hidden border border-[var(--border-subtle)] bg-[var(--code-bg)]">
        <div className="flex items-center justify-between px-3 py-1.5 bg-[var(--code-header)] border-b border-[var(--border-subtle)] text-[11px] text-[var(--text-secondary)]">
          <span className="font-mono uppercase tracking-wider text-[10px]">mermaid</span>
          <div className="flex items-center gap-1">
            {!err && (
              <button
                type="button"
                onClick={() => setShowSource(false)}
                className="px-2 py-0.5 rounded hover:bg-[var(--bg-hover)] text-[var(--accent)]"
              >
                Diagram
              </button>
            )}
            <button
              type="button"
              onClick={() =>
                openArtifact(
                  { kind: "mermaid", title: "Mermaid Diagram", language: "mermaid", file_path: "", content: code },
                  "preview"
                )
              }
              className="px-2 py-0.5 rounded hover:bg-[var(--bg-hover)] inline-flex items-center gap-1"
            >
              <Maximize2 className="w-3 h-3" /> Canvas
            </button>
          </div>
        </div>
        <pre className="p-3 text-xs font-mono overflow-x-auto text-[var(--code-text)] select-text">{code}</pre>
      </div>
    );
  }

  return (
    <div className="my-2.5 rounded-xl overflow-hidden border border-[var(--border-subtle)] bg-[var(--code-bg)] group">
      <div className="flex items-center justify-between px-3 py-1.5 bg-[var(--code-header)] border-b border-[var(--border-subtle)] text-[11px] text-[var(--text-secondary)]">
        <span className="font-mono uppercase tracking-wider text-[10px]">mermaid diagram</span>
        <div className="flex items-center gap-1">
          <button
            type="button"
            onClick={() => setShowSource(true)}
            className="px-2 py-0.5 rounded hover:bg-[var(--bg-hover)] inline-flex items-center gap-1"
          >
            <Code2 className="w-3 h-3" /> Source
          </button>
          <button
            type="button"
            onClick={() =>
              openArtifact(
                { kind: "mermaid", title: "Mermaid Diagram", language: "mermaid", file_path: "", content: code },
                "preview"
              )
            }
            className="px-2 py-0.5 rounded hover:bg-[var(--bg-hover)] inline-flex items-center gap-1 text-[var(--accent)]"
          >
            <Maximize2 className="w-3 h-3" /> Canvas
          </button>
        </div>
      </div>
      <div className="p-4 overflow-x-auto flex justify-center" dangerouslySetInnerHTML={{ __html: svg }} />
    </div>
  );
}

function extractText(node: ReactNode): string {
  if (typeof node === "string" || typeof node === "number") return String(node);
  if (Array.isArray(node)) return node.map(extractText).join("");
  if (isValidElement<{ children?: ReactNode }>(node)) {
    return extractText(node.props.children);
  }
  return "";
}

export function MarkdownRenderer({ content, streaming = false }: { content: string; streaming?: boolean }) {
  const theme = useWorkbenchStore((s) => s.theme);
  const activeWorkspace = useWorkbenchStore((s) => s.runtime.active_workspace_path || "");
  const safeContent = useMemo(() => preprocessProseDollars(content || ""), [content]);

  return (
    <div className={`kiri-markdown text-[13.75px] ${streaming ? "kiri-stream-cursor" : ""}`}>
      <ReactMarkdown
        remarkPlugins={[remarkGfm, remarkMath]}
        rehypePlugins={[rehypeKatex]}
        components={{
          pre({ children }) {
            const arr = Children.toArray(children);
            const first = arr[0];
            if (isValidElement<{ className?: string; children?: ReactNode }>(first)) {
              const cls = first.props.className || "";
              const match = /language-([\w-]+)/.exec(cls);
              const lang = match?.[1] || "text";
              const raw = extractText(first.props.children).replace(/\n$/, "");
              if (lang.toLowerCase() === "mermaid") {
                return <MermaidBlock code={raw} theme={theme} />;
              }
              return <CodeBlock language={lang} code={raw} />;
            }
            return <CodeBlock language="text" code={extractText(children).replace(/\n$/, "")} />;
          },
          code({ className, children, ...props }) {
            const match = /language-([\w-]+)/.exec(className || "");
            const raw = String(children || "").replace(/\n$/, "");
            if (match || raw.includes("\n")) {
              const lang = match?.[1] || "text";
              if (lang.toLowerCase() === "mermaid") {
                return <MermaidBlock code={raw} theme={theme} />;
              }
              return <CodeBlock language={lang} code={raw} />;
            }
            if (activeWorkspace && !streaming) {
              const fileRef = parseWorkspaceFileRef(raw);
              if (fileRef) {
                return <WorkspaceFileLink fileRef={fileRef} label={raw} />;
              }
            }
            return (
              <code className={className} {...props}>
                {children}
              </code>
            );
          },
        }}
      >
        {safeContent}
      </ReactMarkdown>
    </div>
  );
}
