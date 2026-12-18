import { useEffect, useId, useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import remarkMath from "remark-math";
import rehypeKatex from "rehype-katex";
import mermaid from "mermaid";
import { Check, Copy, ExternalLink } from "lucide-react";
import { useWorkbenchStore } from "../store";

mermaid.initialize({ startOnLoad: false, theme: "dark", securityLevel: "strict" });

function MermaidBlock({ code }: { code: string }) {
  const uid = useId().replace(/:/g, "_");
  const [svg, setSvg] = useState<string>("");
  const [err, setErr] = useState<string>("");

  useEffect(() => {
    let active = true;
    mermaid
      .render(`mmd_${uid}`, code)
      .then((res) => {
        if (active) {
          setSvg(res.svg);
          setErr("");
        }
      })
      .catch((e) => {
        if (active) setErr(String(e));
      });
    return () => {
      active = false;
    };
  }, [code, uid]);

  if (err) {
    return (
      <pre className="p-3 rounded-lg bg-black/40 text-xs font-mono overflow-x-auto border border-[var(--border-subtle)]">
        {code}
      </pre>
    );
  }
  return (
    <div
      className="my-2 p-3 rounded-lg bg-black/30 border border-[var(--border-subtle)] overflow-x-auto"
      dangerouslySetInnerHTML={{ __html: svg }}
    />
  );
}

function CodeBlock({ language, code }: { language: string; code: string }) {
  const [copied, setCopied] = useState(false);
  const openArtifact = useWorkbenchStore((s) => s.openArtifact);

  if (language.toLowerCase() === "mermaid") {
    return <MermaidBlock code={code} />;
  }

  const copy = () => {
    void navigator.clipboard.writeText(code);
    setCopied(true);
    window.setTimeout(() => setCopied(false), 1400);
  };

  return (
    <div className="my-2.5 rounded-xl overflow-hidden border border-[var(--border-subtle)] bg-[#090c12]">
      <div className="flex items-center justify-between px-3 py-1.5 bg-white/[0.04] border-b border-[var(--border-subtle)] text-[11px] text-[var(--text-secondary)]">
        <span className="font-mono uppercase tracking-wider">{language || "text"}</span>
        <div className="flex items-center gap-1.5">
          <button
            onClick={() =>
              openArtifact({
                kind: language === "diff" ? "diff" : "code",
                title: `${language || "snippet"} block`,
                language: language || "text",
                file_path: "",
                content: code,
              })
            }
            className="px-2 py-0.5 rounded hover:bg-white/10 flex items-center gap-1"
            title="Open in Inspector"
          >
            <ExternalLink className="w-3 h-3" />
            Inspect
          </button>
          <button onClick={copy} className="px-2 py-0.5 rounded hover:bg-white/10 flex items-center gap-1">
            {copied ? <Check className="w-3 h-3 text-[var(--ok)]" /> : <Copy className="w-3 h-3" />}
            {copied ? "Copied" : "Copy"}
          </button>
        </div>
      </div>
      <pre className="p-3 text-xs font-mono leading-relaxed overflow-x-auto text-[#e2e8f0] select-text">
        <code>{code}</code>
      </pre>
    </div>
  );
}

export function MarkdownRenderer({ content }: { content: string }) {
  return (
    <div className="kiri-markdown text-[13.5px]">
      <ReactMarkdown
        remarkPlugins={[remarkGfm, remarkMath]}
        rehypePlugins={[rehypeKatex]}
        components={{
          code({ className, children, ...props }) {
            const match = /language-([\w-]+)/.exec(className || "");
            const raw = String(children || "").replace(/\n$/, "");
            const isBlock = Boolean(match) || raw.includes("\n");
            if (isBlock) {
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
        {content}
      </ReactMarkdown>
    </div>
  );
}
