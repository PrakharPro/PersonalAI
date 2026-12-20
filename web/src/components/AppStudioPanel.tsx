import { useEffect, useState } from "react";
import { LayoutGrid, Loader2, Plus, Sparkles, Trash2, X } from "lucide-react";
import { api } from "../api";
import { useWorkbenchStore } from "../store";
import type { MiniAppInfo } from "../types";

export function AppStudioPanel() {
  const miniApps = useWorkbenchStore((s) => s.miniApps);
  const refreshMiniApps = useWorkbenchStore((s) => s.refreshMiniApps);

  const [selectedSlug, setSelectedSlug] = useState<string | null>(null);
  const [loadedApp, setLoadedApp] = useState<MiniAppInfo | null>(null);
  const [loadingApp, setLoadingApp] = useState(false);
  const [modalOpen, setModalOpen] = useState(false);
  const [newSlug, setNewSlug] = useState("");
  const [newTitle, setNewTitle] = useState("");
  const [newDesc, setNewDesc] = useState("");
  const [newHtml, setNewHtml] = useState(
    "<!doctype html><html><body style='margin:0;padding:24px;background:#0b0d14;color:#f3f5fa;font-family:Inter,sans-serif;'><h2>Custom Kiri Mini-App</h2><p>Edit and persist state with window.kiriAppState.</p></body></html>"
  );
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    void refreshMiniApps();
  }, [refreshMiniApps]);

  useEffect(() => {
    const slug = selectedSlug || miniApps[0]?.slug || null;
    if (!slug) {
      setLoadedApp(null);
      return;
    }
    if (!selectedSlug) setSelectedSlug(slug);
    setLoadingApp(true);
    void api
      .getApp(slug)
      .then((res) => setLoadedApp(res.app))
      .catch(() => setLoadedApp(miniApps.find((a) => a.slug === slug) || null))
      .finally(() => setLoadingApp(false));
  }, [selectedSlug, miniApps]);

  const publishNewApp = async () => {
    if (!newSlug.trim() || !newTitle.trim() || !newHtml.trim() || saving) return;
    setSaving(true);
    try {
      const slugClean = newSlug.trim().toLowerCase().replace(/[^a-z0-9_]+/g, "_");
      await api.publishApp({
        slug: slugClean,
        title: newTitle.trim(),
        description: newDesc.trim(),
        html_code: newHtml,
      });
      setModalOpen(false);
      setNewSlug("");
      setNewTitle("");
      setNewDesc("");
      setSelectedSlug(slugClean);
      await refreshMiniApps();
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="flex-1 flex min-h-0">
      {/* Gallery Rail */}
      <div className="w-72 shrink-0 border-r border-[var(--border-subtle)] bg-[var(--bg-rail)] flex flex-col">
        <div className="p-2.5 border-b border-[var(--border-subtle)]">
          <button
            type="button"
            onClick={() => setModalOpen(true)}
            className="w-full h-8 rounded-lg bg-[var(--accent)] text-white text-xs font-semibold inline-flex items-center justify-center gap-1.5 hover:opacity-90"
          >
            <Plus className="w-3.5 h-3.5" /> New Mini-App
          </button>
        </div>
        <div className="flex-1 overflow-y-auto p-2 space-y-1">
          {miniApps.map((app) => {
            const active = selectedSlug === app.slug;
            return (
              <button
                key={app.slug}
                type="button"
                onClick={() => setSelectedSlug(app.slug)}
                className={`w-full p-2.5 rounded-xl text-left transition space-y-1 ${
                  active
                    ? "bg-[var(--bg-panel)] ring-1 ring-[var(--border-strong)]"
                    : "hover:bg-[var(--bg-hover)]"
                }`}
              >
                <div className="flex items-center justify-between gap-2">
                  <span className="text-xs font-semibold text-[var(--text-primary)] truncate inline-flex items-center gap-1.5">
                    <Sparkles className="w-3.5 h-3.5 text-[var(--accent)] shrink-0" />
                    {app.title}
                  </span>
                  {app.category && (
                    <span className="px-1.5 py-0.5 rounded bg-[var(--bg-base)] text-[9.5px] font-mono text-[var(--text-muted)] shrink-0">
                      {app.category}
                    </span>
                  )}
                </div>
                <div className="text-[10.5px] text-[var(--text-muted)] line-clamp-2">
                  {app.description || app.slug}
                </div>
              </button>
            );
          })}
          {miniApps.length === 0 && (
            <div className="p-6 text-center text-xs text-[var(--text-muted)]">
              No mini-apps installed yet.
            </div>
          )}
        </div>
      </div>

      {/* Live Sandboxed Mini-App Stage */}
      <div className="flex-1 flex flex-col min-w-0 bg-[var(--bg-base)]">
        {!loadedApp ? (
          <div className="flex-1 flex flex-col items-center justify-center text-xs text-[var(--text-muted)] gap-2">
            <LayoutGrid className="w-7 h-7 opacity-40" />
            <span>Select a persistent Mini-App to launch it live.</span>
          </div>
        ) : (
          <>
            <div className="px-4 py-2.5 border-b border-[var(--border-subtle)] bg-[var(--bg-elevated)] flex items-center justify-between gap-2 shrink-0">
              <div className="min-w-0">
                <div className="text-xs font-semibold text-[var(--text-primary)] truncate">
                  {loadedApp.title}
                  <span className="ml-2 font-mono text-[10.5px] text-[var(--text-muted)]">/{loadedApp.slug}</span>
                </div>
                {loadedApp.description && (
                  <div className="text-[11px] text-[var(--text-secondary)] truncate">{loadedApp.description}</div>
                )}
              </div>
              <button
                type="button"
                onClick={() =>
                  void api.deleteApp(loadedApp.slug).then(() => {
                    setSelectedSlug(null);
                    setLoadedApp(null);
                    return refreshMiniApps();
                  })
                }
                className="p-1.5 rounded-lg text-[var(--danger)] hover:bg-[var(--danger)]/15"
                title="Delete Mini-App"
              >
                <Trash2 className="w-3.5 h-3.5" />
              </button>
            </div>
            <div className="flex-1 min-h-0 p-3 bg-[var(--bg-panel)]">
              {loadingApp ? (
                <div className="h-full flex items-center justify-center text-xs text-[var(--text-muted)] gap-1.5">
                  <Loader2 className="w-4 h-4 animate-spin" /> Loading mini-app...
                </div>
              ) : (
                <iframe
                  title={loadedApp.title}
                  aria-label={`Live Mini-App ${loadedApp.title}`}
                  sandbox="allow-scripts allow-same-origin allow-forms"
                  srcDoc={loadedApp.html || ""}
                  className="w-full h-full rounded-xl border border-[var(--border-strong)] bg-[#0b0d14]"
                />
              )}
            </div>
          </>
        )}
      </div>

      {/* + New Mini-App Modal */}
      {modalOpen && (
        <div
          className="fixed inset-0 z-50 bg-black/65 flex items-center justify-center p-4"
          role="dialog"
          aria-modal="true"
          aria-label="New Mini-App"
          onClick={() => setModalOpen(false)}
        >
          <div className="w-full max-w-xl rounded-2xl glass-modal p-5 space-y-3 text-xs" onClick={(e) => e.stopPropagation()}>
            <div className="flex items-center justify-between">
              <h3 className="text-sm font-semibold">Publish Persistent Mini-App</h3>
              <button type="button" onClick={() => setModalOpen(false)}>
                <X className="w-4 h-4" />
              </button>
            </div>
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
              <input
                value={newSlug}
                onChange={(e) => setNewSlug(e.target.value)}
                placeholder="slug (e.g. sql_playground)"
                className="px-3 py-2 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] font-mono outline-none"
              />
              <input
                value={newTitle}
                onChange={(e) => setNewTitle(e.target.value)}
                placeholder="Display Title"
                className="px-3 py-2 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] outline-none"
              />
            </div>
            <input
              value={newDesc}
              onChange={(e) => setNewDesc(e.target.value)}
              placeholder="Short description..."
              className="w-full px-3 py-2 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] outline-none"
            />
            <textarea
              rows={8}
              value={newHtml}
              onChange={(e) => setNewHtml(e.target.value)}
              spellCheck={false}
              className="w-full p-3 rounded-lg bg-[var(--code-bg)] text-[var(--code-text)] border border-[var(--border-subtle)] font-mono text-[11.5px] outline-none"
            />
            <div className="flex justify-end gap-2">
              <button type="button" onClick={() => setModalOpen(false)} className="px-3 py-1.5 rounded-lg hover:bg-[var(--bg-hover)]">
                Cancel
              </button>
              <button
                type="button"
                disabled={saving || !newSlug.trim() || !newTitle.trim()}
                onClick={() => void publishNewApp()}
                className="px-4 py-1.5 rounded-lg bg-[var(--accent)] text-white font-semibold disabled:opacity-40"
              >
                Publish App
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
