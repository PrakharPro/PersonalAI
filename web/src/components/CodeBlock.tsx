import { useEffect, useMemo, useState } from "react";
import {
  Check,
  Copy,
  ExternalLink,
  FileCode2,
  FileDiff,
  Loader2,
  Play,
  Sparkles,
  Terminal,
} from "lucide-react";
import { api } from "../api";
import { useWorkbenchStore } from "../store";
import type { ThemeId } from "../types";

const PREVIEWABLE_LANGS = new Set(["html", "htm", "jsx", "tsx", "svg", "mermaid", "markdown", "md"]);
const RUNNABLE_LANGS = new Set(["bash", "sh", "shell", "powershell", "pwsh", "ps1", "cmd", "python", "py"]);
const SUPPORTED_SHIKI_LANGS = new Set([
  "typescript",
  "ts",
  "tsx",
  "javascript",
  "js",
  "jsx",
  "python",
  "py",
  "rust",
  "rs",
  "go",
  "json",
  "jsonc",
  "bash",
  "sh",
  "shell",
  "powershell",
  "ps1",
  "html",
  "css",
  "scss",
  "sql",
  "yaml",
  "yml",
  "toml",
  "markdown",
  "md",
  "diff",
  "xml",
  "svg",
  "c",
  "cpp",
  "csharp",
  "java",
  "graphql",
]);

function normalizeLang(raw: string): string {
  const l = (raw || "text").trim().toLowerCase();
  if (l === "py") return "python";
  if (l === "ts") return "typescript";
  if (l === "js") return "javascript";
  if (l === "sh" || l === "shell" || l === "zsh") return "bash";
  if (l === "ps1" || l === "pwsh") return "powershell";
  if (l === "yml") return "yaml";
  if (l === "rs") return "rust";
  if (l === "md") return "markdown";
  if (l === "htm") return "html";
  if (l === "svg") return "xml";
  if (l === "cs") return "csharp";
  if (l === "patch") return "diff";
  return l;
}

// Lazy singleton Shiki highlighter using only bundled themes & supported grammars (avoids 280+ unused chunks & WASM)
const SHIKI_LANG_LOADERS: Record<string, () => Promise<unknown>> = {
  typescript: () => import("shiki/langs/typescript.mjs"), tsx: () => import("shiki/langs/tsx.mjs"),
  javascript: () => import("shiki/langs/javascript.mjs"), jsx: () => import("shiki/langs/jsx.mjs"),
  python: () => import("shiki/langs/python.mjs"), json: () => import("shiki/langs/json.mjs"),
  jsonc: () => import("shiki/langs/jsonc.mjs"), bash: () => import("shiki/langs/bash.mjs"),
  html: () => import("shiki/langs/html.mjs"), css: () => import("shiki/langs/css.mjs"),
  scss: () => import("shiki/langs/scss.mjs"), diff: () => import("shiki/langs/diff.mjs"),
  markdown: () => import("shiki/langs/markdown.mjs"), sql: () => import("shiki/langs/sql.mjs"),
  yaml: () => import("shiki/langs/yaml.mjs"), toml: () => import("shiki/langs/toml.mjs"),
  powershell: () => import("shiki/langs/powershell.mjs"), rust: () => import("shiki/langs/rust.mjs"),
  go: () => import("shiki/langs/go.mjs"), xml: () => import("shiki/langs/xml.mjs"),
  c: () => import("shiki/langs/c.mjs"), cpp: () => import("shiki/langs/cpp.mjs"),
  csharp: () => import("shiki/langs/csharp.mjs"), java: () => import("shiki/langs/java.mjs"),
  graphql: () => import("shiki/langs/graphql.mjs"),
};
const BASE_SHIKI_LANGS = ["typescript", "tsx", "javascript", "jsx", "python", "json", "bash", "html", "css", "diff", "markdown", "sql", "yaml", "toml", "powershell"] as const;

let highlighterPromise: Promise<{
  codeToHtml: (code: string, opts: { lang: string; theme: string }) => string;
  getLoadedLanguages: () => string[];
  loadLanguage: (lang: string) => Promise<void>;
}> | null = null;

async function getHighlighter() {
  if (!highlighterPromise) {
    highlighterPromise = Promise.all([
      import("shiki/core"), import("shiki/engine/javascript"),
      import("shiki/themes/github-dark-default.mjs"), import("shiki/themes/github-light-default.mjs"),
      ...BASE_SHIKI_LANGS.map((l) => SHIKI_LANG_LOADERS[l]()),
    ]).then(async ([{ createHighlighterCore }, { createJavaScriptRegexEngine }, darkTheme, lightTheme, ...baseLangs]) => {
      const hl = await createHighlighterCore({
        themes: [darkTheme.default, lightTheme.default],
        langs: baseLangs.map((m) => (m as { default: unknown }).default as never),
        engine: createJavaScriptRegexEngine(),
      });
      return {
        codeToHtml: (code: string, opts: { lang: string; theme: string }) => hl.codeToHtml(code, opts),
        getLoadedLanguages: () => hl.getLoadedLanguages(),
        loadLanguage: async (lang: string) => {
          const loader = SHIKI_LANG_LOADERS[lang];
          if (!loader) throw new Error(`Unsupported language: ${lang}`);
          const mod = (await loader()) as { default: unknown };
          await hl.loadLanguage(mod.default as never);
        },
      };
    });
  }
  return highlighterPromise;
}

function detectFilePath(code: string): string {
  const firstLine = (code.split("\n")[0] || "").trim();
  const patterns = [
    /^(?:\/\/|#|<!--|--|\/\*)\s*(?:file|filepath|path)?\s*[:=]?\s*([A-Za-z0-9_./\\-]+\.[A-Za-z0-9]{1,8})\s*(?:-->|\*\/)?$/i,
    /^\+\+\+\s+b\/(.+)$/,
  ];
  for (const re of patterns) {
    const m = re.exec(firstLine);
    if (m?.[1] && (m[1].includes("/") || m[1].includes("\\") || m[1].includes("."))) {
      return m[1].trim().replace(/\\/g, "/");
    }
  }
  return "";
}

export function DiffLinesView({ diffText, compact = false }: { diffText: string; compact?: boolean }) {
  const lines = useMemo(() => diffText.split("\n"), [diffText]);
  return (
    <div className={`font-mono text-[11.5px] leading-[1.52] overflow-x-auto select-text ${compact ? "max-h-60 overflow-y-auto" : ""}`}>
      {lines.map((line, i) => {
        const isAdd = line.startsWith("+") && !line.startsWith("+++");
        const isDel = line.startsWith("-") && !line.startsWith("---");
        const isHunk = line.startsWith("@@");
        const isMeta = line.startsWith("diff --git") || line.startsWith("index ") || line.startsWith("---") || line.startsWith("+++");
        return (
          <div
            key={i}
            style={{
              background: isAdd
                ? "var(--diff-add-bg)"
                : isDel
                ? "var(--diff-del-bg)"
                : isHunk
                ? "var(--diff-hunk-bg)"
                : "transparent",
              color: isAdd
                ? "var(--diff-add-text)"
                : isDel
                ? "var(--diff-del-text)"
                : isHunk
                ? "var(--diff-hunk-text)"
                : isMeta
                ? "var(--text-muted)"
                : "var(--code-text)",
            }}
            className="px-3 whitespace-pre min-w-max"
          >
            <span className="inline-block w-7 mr-2 text-right opacity-40 select-none text-[10px]">
              {i + 1}
            </span>
            {line || " "}
          </div>
        );
      })}
    </div>
  );
}

export function useShikiHtml(code: string, language: string, theme: ThemeId): string | null {
  const [html, setHtml] = useState<string | null>(null);
  const norm = normalizeLang(language);

  useEffect(() => {
    let active = true;
    if (!code || norm === "text" || norm === "plain" || norm === "diff" || !SUPPORTED_SHIKI_LANGS.has(norm)) {
      setHtml(null);
      return;
    }
    if (code.length > 80_000) {
      setHtml(null);
      return;
    }
    const shikiTheme = theme === "daylight" ? "github-light-default" : "github-dark-default";
    void getHighlighter()
      .then(async (hl) => {
        if (!active) return;
        const loaded = hl.getLoadedLanguages();
        let langToUse = norm;
        if (!loaded.includes(norm)) {
          try {
            await hl.loadLanguage(norm);
          } catch {
            langToUse = "text";
          }
        }
        if (!active) return;
        const out = hl.codeToHtml(code, { lang: langToUse, theme: shikiTheme });
        if (active) setHtml(out);
      })
      .catch(() => {
        if (active) setHtml(null);
      });
    return () => {
      active = false;
    };
  }, [code, norm, theme]);

  return html;
}

interface CodeBlockProps {
  language: string;
  code: string;
  filePath?: string;
  showLineNumbers?: boolean;
  hideHeader?: boolean;
}

export function CodeBlock({
  language,
  code,
  filePath: explicitFilePath,
  showLineNumbers = false,
  hideHeader = false,
}: CodeBlockProps) {
  const theme = useWorkbenchStore((s) => s.theme);
  const openArtifact = useWorkbenchStore((s) => s.openArtifact);
  const sendMessage = useWorkbenchStore((s) => s.sendMessage);
  const activeWorkspace = useWorkbenchStore((s) => s.runtime.active_workspace_path);

  const [copied, setCopied] = useState(false);
  const [applying, setApplying] = useState(false);
  const [applyStatus, setApplyStatus] = useState<string | null>(null);

  const rawLang = (language || "text").trim().toLowerCase();
  const isDiff = rawLang === "diff" || rawLang === "patch";
  const detectedPath = useMemo(() => explicitFilePath || detectFilePath(code), [explicitFilePath, code]);
  const shikiHtml = useShikiHtml(isDiff ? "" : code, rawLang, theme);
  const lineCount = useMemo(() => code.split("\n").length, [code]);
  const canPreview = PREVIEWABLE_LANGS.has(rawLang);
  const canRun = RUNNABLE_LANGS.has(rawLang);
  const canApply = Boolean(detectedPath) && !isDiff && lineCount > 0;

  const copy = () => {
    void navigator.clipboard.writeText(code);
    setCopied(true);
    window.setTimeout(() => setCopied(false), 1400);
  };

  const openInCanvas = (mode?: "preview" | "code" | "diff") => {
    const kind = isDiff
      ? "diff"
      : rawLang === "html" || rawLang === "htm"
      ? "html"
      : rawLang === "jsx" || rawLang === "tsx"
      ? "react"
      : rawLang === "svg"
      ? "svg"
      : rawLang === "mermaid"
      ? "mermaid"
      : rawLang === "markdown" || rawLang === "md"
      ? "markdown"
      : "code";
    openArtifact(
      {
        kind,
        title: detectedPath || `${rawLang || "snippet"} (${lineCount}L)`,
        language: rawLang || "text",
        file_path: detectedPath,
        content: code,
      },
      mode
    );
  };

  const handleApply = async () => {
    if (!detectedPath || applying) return;
    setApplying(true);
    setApplyStatus(null);
    try {
      await api.workspaceApply({
        path: detectedPath,
        content: code,
        workspace: activeWorkspace || undefined,
      });
      setApplyStatus("Applied");
      window.setTimeout(() => setApplyStatus(null), 2400);
    } catch (err) {
      setApplyStatus(err instanceof Error ? "Error" : "Failed");
      window.setTimeout(() => setApplyStatus(null), 3000);
    } finally {
      setApplying(false);
    }
  };

  const handleRun = () => {
    void sendMessage({
      text: `Please run this ${rawLang} snippet and report the output:\n\`\`\`${rawLang}\n${code}\n\`\`\``,
    });
  };

  return (
    <div className="my-2.5 rounded-xl overflow-hidden border border-[var(--border-subtle)] bg-[var(--code-bg)] shadow-sm">
      {!hideHeader && (
        <div className="flex items-center justify-between gap-2 px-3 py-1.5 bg-[var(--code-header)] border-b border-[var(--border-subtle)] text-[11px] text-[var(--text-secondary)]">
          <div className="flex items-center gap-2 min-w-0">
            {isDiff ? (
              <FileDiff className="w-3.5 h-3.5 text-[var(--accent-2)] shrink-0" />
            ) : canRun ? (
              <Terminal className="w-3.5 h-3.5 text-[var(--ok)] shrink-0" />
            ) : (
              <FileCode2 className="w-3.5 h-3.5 text-[var(--text-muted)] shrink-0" />
            )}
            <span className="font-mono uppercase tracking-wider text-[10px] text-[var(--text-muted)] shrink-0">
              {rawLang || "text"}
            </span>
            {detectedPath && (
              <span className="font-mono text-[11px] text-[var(--text-primary)] truncate" title={detectedPath}>
                {detectedPath}
              </span>
            )}
            <span className="text-[10px] text-[var(--text-muted)] shrink-0">{lineCount}L</span>
          </div>

          <div className="flex items-center gap-1 shrink-0">
            {canPreview && (
              <button
                type="button"
                onClick={() => openInCanvas("preview")}
                className="px-2 py-0.5 rounded-md bg-[var(--accent-soft)] text-[var(--accent)] hover:opacity-90 flex items-center gap-1 font-medium transition"
                title="Live preview in Canvas"
              >
                <Sparkles className="w-3 h-3" />
                Preview
              </button>
            )}

            {canApply && (
              <button
                type="button"
                disabled={applying}
                onClick={() => void handleApply()}
                className="px-2 py-0.5 rounded-md hover:bg-[var(--bg-hover)] text-[var(--ok)] flex items-center gap-1 transition disabled:opacity-50"
                title={`Apply directly to ${detectedPath}`}
              >
                {applying ? <Loader2 className="w-3 h-3 animate-spin" /> : <Check className="w-3 h-3" />}
                {applyStatus || "Apply"}
              </button>
            )}

            {canRun && (
              <button
                type="button"
                onClick={handleRun}
                className="px-2 py-0.5 rounded-md hover:bg-[var(--bg-hover)] text-[var(--accent-2)] flex items-center gap-1 transition"
                title="Ask Kiri to run this snippet"
              >
                <Play className="w-3 h-3" />
                Run
              </button>
            )}

            <button
              type="button"
              onClick={() => openInCanvas(isDiff ? "diff" : "code")}
              className="px-2 py-0.5 rounded-md hover:bg-[var(--bg-hover)] flex items-center gap-1 text-[var(--text-secondary)] hover:text-[var(--text-primary)] transition"
              title="Open in Canvas Split-Pane"
            >
              <ExternalLink className="w-3 h-3" />
              <span className="hidden sm:inline">Canvas</span>
            </button>

            <button
              type="button"
              onClick={copy}
              className="px-2 py-0.5 rounded-md hover:bg-[var(--bg-hover)] flex items-center gap-1 text-[var(--text-secondary)] hover:text-[var(--text-primary)] transition"
              title="Copy code"
            >
              {copied ? <Check className="w-3 h-3 text-[var(--ok)]" /> : <Copy className="w-3 h-3" />}
              <span className="hidden sm:inline">{copied ? "Copied" : "Copy"}</span>
            </button>
          </div>
        </div>
      )}

      {isDiff ? (
        <DiffLinesView diffText={code} />
      ) : shikiHtml ? (
        <div
          className={`kiri-shiki select-text ${showLineNumbers || lineCount > 4 ? "with-line-numbers" : ""}`}
          dangerouslySetInnerHTML={{ __html: shikiHtml }}
        />
      ) : (
        <pre className="p-3 text-[12px] font-mono leading-[1.58] overflow-x-auto text-[var(--code-text)] select-text">
          <code>{code}</code>
        </pre>
      )}
    </div>
  );
}
