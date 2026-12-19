import { Children, isValidElement, useEffect, useId, useMemo, useState, type ReactNode } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import remarkMath from "remark-math";
import rehypeKatex from "rehype-katex";
import mermaid from "mermaid";
import { Check, Copy, ExternalLink } from "lucide-react";
import { useWorkbenchStore } from "../store";
import type { ThemeId } from "../types";

/**
 * Escape currency ($10, $1,000.50) and env-var ($PATH, $HOME, $(cmd), ${VAR})
 * dollar signs outside code blocks/spans so remark-math does not misinterpret
 * prose like "Costs $10 or $20" or "Check $PATH and $HOME" as LaTeX math.
 */
function preprocessProseDollars(src: string): string {
  // Split into fenced code blocks, inline code spans, and plain markdown segments
  const tokenRe = /(```[\s\S]*?```|~~~[\s\S]*?~~~|`[^`\n]+`)/g;
  const parts = src.split(tokenRe);
  return parts
    .map((part, idx) => {
      if (idx % 2 === 1) return part; // inside code fence or inline code
      // Escape $ followed by digit, or $ followed by 2+ uppercase/underscore chars (env var), or $( / ${
      return part.replace(
        /(?<![\\$])\$(?=(?:\d|[A-Z_][A-Z0-9_]{1,}\b|\(|\{))(?!\$)/g,
        "\\$"
      );
    })
    .join("");
}

function MermaidBlock({ code, theme }: { code: string; theme: ThemeId }) {
  const uid = useId().replace(/:/g, "_");
  const [svg, setSvg] = useState<string>("");
  const [err, setErr] = useState<string>("");

  useEffect(() => {
    let active = true;
    const mermaidTheme = theme === "paper" ? "default" : "dark";
    const timer = window.setTimeout(() => {
      try {
        mermaid.initialize({
          startOnLoad: false,
          theme: mermaidTheme,
          securityLevel: "strict",
        });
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
    }, 250);

    return () => {
      active = false;
      window.clearTimeout(timer);
    };
  }, [code, uid, theme]);

  if (err) {
    return (
      <pre className="p-3 rounded-lg bg-[var(--code-bg)] text-[var(--code-text)] text-xs font-mono overflow-x-auto border border-[var(--border-subtle)] select-text">
        {code}
      </pre>
    );
  }

  return (
    <div
      className="my-2 p-3 rounded-lg bg-[var(--code-bg)] border border-[var(--border-subtle)] overflow-x-auto"
      dangerouslySetInnerHTML={{ __html: svg }}
    />
  );
}

function CodeBlock({ language, code }: { language: string; code: string }) {
  const [copied, setCopied] = useState(false);
  const openArtifact = useWorkbenchStore((s) => s.openArtifact);
  const theme = useWorkbenchStore((s) => s.theme);

  if (language.toLowerCase() === "mermaid") {
    return <MermaidBlock code={code} theme={theme} />;
  }

  const copy = () => {
    void navigator.clipboard.writeText(code);
    setCopied(true);
    window.setTimeout(() => setCopied(false), 1400);
  };

  return (
    <div className="my-2.5 rounded-xl overflow-hidden border border-[var(--border-subtle)] bg-[var(--code-bg)]">
      <div className="flex items-center justify-between px-3 py-1.5 bg-[var(--code-header)] border-b border-[var(--border-subtle)] text-[11px] text-[var(--text-secondary)]">
        <span className="font-mono uppercase tracking-wider">{language || "text"}</span>
        <div className="flex items-center gap-1.5">
          <button
            type="button"
            onClick={() =>
              openArtifact({
                kind: language === "diff" ? "diff" : "code",
                title: `${language || "snippet"} block`,
                language: language || "text",
                file_path: "",
                content: code,
              })
            }
            className="px-2 py-0.5 rounded hover:bg-[var(--bg-hover)] flex items-center gap-1 text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
            title="Open in Inspector"
          >
            <ExternalLink className="w-3 h-3" />
            Inspect
          </button>
          <button
            type="button"
            onClick={copy}
            className="px-2 py-0.5 rounded hover:bg-[var(--bg-hover)] flex items-center gap-1 text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
          >
            {copied ? <Check className="w-3 h-3 text-[var(--ok)]" /> : <Copy className="w-3 h-3" />}
            {copied ? "Copied" : "Copy"}
          </button>
        </div>
      </div>
      <pre className="p-3 text-xs font-mono leading-relaxed overflow-x-auto text-[var(--code-text)] select-text">
        <code>{code}</code>
      </pre>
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

export function MarkdownRenderer({ content }: { content: string }) {
  const safeContent = useMemo(() => preprocessProseDollars(content || ""), [content]);

  return (
    <div className="kiri-markdown text-[13.5px]">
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
              const raw = extractText(first.props.children).replace(/\n$/, "");
              return <CodeBlock language={match?.[1] || "text"} code={raw} />;
            }
            return <CodeBlock language="text" code={extractText(children).replace(/\n$/, "")} />;
          },
          code({ className, children, ...props }) {
            const match = /language-([\w-]+)/.exec(className || "");
            const raw = String(children || "").replace(/\n$/, "");
            if (match || raw.includes("\n")) {
              return <CodeBlock language={match?.[1] || "text"} code={raw} />;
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
