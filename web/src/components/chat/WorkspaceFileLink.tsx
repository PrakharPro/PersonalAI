import { FileText } from "lucide-react";
import { api } from "../../api";
import { useWorkbenchStore } from "../../store";

const KNOWN_EXT_RE =
  /\.(?:py|ts|tsx|js|jsx|mjs|cjs|json|toml|yaml|yml|md|html|htm|css|scss|sql|ps1|sh|bat|cmd|txt|env|rs|go|java|cpp|c|h)$/i;

export interface ParsedFileRef {
  path: string;
  line?: number;
}

export function parseWorkspaceFileRef(raw: string): ParsedFileRef | null {
  const s = String(raw || "").trim();
  if (!s || s.length > 180 || /\s/.test(s)) return null;
  if (s.includes("://") || s.startsWith("-") || s.startsWith("--") || s.startsWith("$")) return null;
  if (s.includes("*") || s.includes("?") || s.includes("<") || s.includes(">") || s.includes("=")) return null;

  let pathPart = s;
  let line: number | undefined;
  const hashMatch = /^(.*)#L(\d+)(?:-L?\d+)?$/i.exec(pathPart);
  if (hashMatch) {
    pathPart = hashMatch[1];
    line = Number(hashMatch[2]);
  } else {
    const colonMatch = /^([A-Za-z]:\\.+|[^:]+):(\d+)(?::\d+)?$/.exec(pathPart);
    if (colonMatch) {
      pathPart = colonMatch[1];
      line = Number(colonMatch[2]);
    }
  }
  const norm = pathPart.replace(/\\/g, "/");
  if (!KNOWN_EXT_RE.test(norm)) return null;
  return { path: norm, line };
}

function inferLang(filePath: string): string {
  const low = filePath.toLowerCase();
  if (low.endsWith(".tsx")) return "tsx";
  if (low.endsWith(".ts")) return "typescript";
  if (low.endsWith(".jsx")) return "jsx";
  if (low.endsWith(".js") || low.endsWith(".mjs")) return "javascript";
  if (low.endsWith(".py")) return "python";
  if (low.endsWith(".html") || low.endsWith(".htm")) return "html";
  if (low.endsWith(".css")) return "css";
  if (low.endsWith(".json")) return "json";
  if (low.endsWith(".md")) return "markdown";
  if (low.endsWith(".toml")) return "toml";
  if (low.endsWith(".yaml") || low.endsWith(".yml")) return "yaml";
  return "text";
}

export function WorkspaceFileLink({
  fileRef,
  label,
}: {
  fileRef: ParsedFileRef;
  label: string;
}) {
  const activeWorkspace = useWorkbenchStore((s) => s.runtime.active_workspace_path || "");
  const openArtifact = useWorkbenchStore((s) => s.openArtifact);

  const handleClick = async () => {
    try {
      const res = await api.workspaceFile(fileRef.path, activeWorkspace);
      if (!res.ok) return;
      const lang = inferLang(fileRef.path);
      openArtifact(
        {
          kind: lang === "html" ? "html" : "code",
          title: fileRef.line ? `${fileRef.path}:${fileRef.line}` : fileRef.path,
          language: lang,
          file_path: res.rel_path || fileRef.path,
          content: res.content || "",
        },
        lang === "html" ? "preview" : "code"
      );
    } catch {
      // ignore unreadable references
    }
  };

  return (
    <button
      type="button"
      onClick={() => void handleClick()}
      title={`Open ${fileRef.path} in Canvas`}
      className="inline-flex items-center gap-1 px-1.5 py-0 rounded bg-[var(--accent-soft)]/70 hover:bg-[var(--accent-soft)] border border-[var(--accent)]/25 font-mono text-[0.86em] text-[var(--accent)] transition align-baseline cursor-pointer"
    >
      <FileText className="w-2.5 h-2.5 shrink-0 opacity-80" />
      <span>{label}</span>
    </button>
  );
}
