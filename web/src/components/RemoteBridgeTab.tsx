import { useCallback, useEffect, useState } from "react";
import { Check, Copy, Send, Smartphone } from "lucide-react";
import { api } from "../api";
import type { RemoteBridgeInfo } from "../types";

export function RemoteBridgeTab() {
  const [info, setInfo] = useState<RemoteBridgeInfo>({});
  const [tgToken, setTgToken] = useState("");
  const [tgChats, setTgChats] = useState("");
  const [discordUrl, setDiscordUrl] = useState("");
  const [copiedUrl, setCopiedUrl] = useState(false);
  const [statusMsg, setStatusMsg] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  const load = useCallback(async () => {
    try {
      const res = await api.remoteInfo();
      setInfo(res.info || {});
    } catch {
      // ignore
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const saveConfig = async () => {
    setSaving(true);
    setStatusMsg(null);
    try {
      const payload: Record<string, unknown> = {};
      if (tgToken.trim()) payload.telegram_bot_token = tgToken.trim();
      if (tgChats.trim()) {
        payload.telegram_allowed_chat_ids = tgChats
          .split(",")
          .map((s) => s.trim())
          .filter(Boolean);
      }
      if (discordUrl.trim()) payload.discord_webhook_url = discordUrl.trim();
      const res = await api.remoteConfig(payload);
      setInfo(res.info || {});
      setTgToken("");
      setDiscordUrl("");
      setStatusMsg("Remote bridge configuration saved.");
    } catch (e) {
      setStatusMsg(e instanceof Error ? e.message : "Save failed");
    } finally {
      setSaving(false);
    }
  };

  const sendTestAlert = async () => {
    setStatusMsg(null);
    try {
      await api.remoteNotify({
        title: "Kiri v8 Test Alert",
        message: "Your Remote Bridge connection is live!",
        level: "info",
      });
      setStatusMsg("Test alert dispatched.");
    } catch (e) {
      setStatusMsg(e instanceof Error ? e.message : "Alert failed");
    }
  };

  const copyMobileUrl = () => {
    if (!info.mobile_url) return;
    void navigator.clipboard.writeText(info.mobile_url);
    setCopiedUrl(true);
    window.setTimeout(() => setCopiedUrl(false), 1400);
  };

  return (
    <div className="space-y-4">
      {statusMsg && (
        <div className="px-3 py-2 rounded-lg bg-[var(--accent-soft)] text-[var(--accent)] text-xs font-medium">
          {statusMsg}
        </div>
      )}

      {/* Mobile PWA Pairing Card with QR SVG */}
      <div className="p-4 rounded-xl bg-[var(--bg-panel)] border border-[var(--border-subtle)] flex flex-col sm:flex-row items-center gap-4">
        <div
          aria-label="Mobile Remote QR Code"
          className="w-32 h-32 rounded-xl bg-white p-2 flex items-center justify-center shrink-0 overflow-hidden"
          dangerouslySetInnerHTML={{
            __html:
              info.qr_svg ||
              '<svg viewBox="0 0 64 64" width="112" height="112"><rect width="64" height="64" fill="#fff"/><rect x="8" y="8" width="18" height="18" fill="#090a0f"/><rect x="38" y="8" width="18" height="18" fill="#090a0f"/><rect x="8" y="38" width="18" height="18" fill="#090a0f"/></svg>',
          }}
        />
        <div className="flex-1 min-w-0 space-y-2 text-xs">
          <div className="font-semibold text-sm text-[var(--text-primary)] inline-flex items-center gap-1.5">
            <Smartphone className="w-4 h-4 text-[var(--accent)]" />
            Mobile Companion PWA (Wi-Fi LAN)
          </div>
          <p className="text-[var(--text-secondary)]">
            Scan on your phone or open the LAN URL below to chat with Kiri, check Missions, and view Recall summaries.
          </p>
          <div className="flex items-center gap-1.5">
            <input
              readOnly
              value={info.mobile_url || "http://127.0.0.1:8768/mobile"}
              className="flex-1 min-w-0 px-2.5 py-1.5 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] font-mono text-[11px]"
            />
            <button
              type="button"
              onClick={copyMobileUrl}
              className="px-2.5 py-1.5 rounded-lg bg-[var(--bg-base)] border border-[var(--border-strong)] inline-flex items-center gap-1"
            >
              {copiedUrl ? <Check className="w-3.5 h-3.5 text-[var(--ok)]" /> : <Copy className="w-3.5 h-3.5" />}
              Copy
            </button>
          </div>
          <div className="text-[10.5px] font-mono text-[var(--text-muted)]">
            Token: {info.pairing_token || "(auto-generated)"} • Telegram:{" "}
            {info.telegram_configured ? "Configured" : "Off"} • Discord:{" "}
            {info.discord_configured ? "Configured" : "Off"}
          </div>
        </div>
      </div>

      {/* Telegram & Discord Channels */}
      <div className="space-y-2.5">
        <label className="block space-y-1">
          <span className="font-medium text-[var(--text-secondary)]">Telegram Bot Token</span>
          <input
            type="password"
            value={tgToken}
            onChange={(e) => setTgToken(e.target.value)}
            placeholder={info.telegram_configured ? "•••••••• (leave blank to keep)" : "123456:ABC-DEF..."}
            className="w-full px-3 py-2 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] font-mono outline-none focus:border-[var(--accent)]"
          />
        </label>
        <label className="block space-y-1">
          <span className="font-medium text-[var(--text-secondary)]">Allowed Telegram Chat IDs (comma-separated)</span>
          <input
            value={tgChats}
            onChange={(e) => setTgChats(e.target.value)}
            placeholder="e.g. 987654321"
            className="w-full px-3 py-2 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] font-mono outline-none focus:border-[var(--accent)]"
          />
        </label>
        <label className="block space-y-1">
          <span className="font-medium text-[var(--text-secondary)]">Discord Webhook URL</span>
          <input
            type="password"
            value={discordUrl}
            onChange={(e) => setDiscordUrl(e.target.value)}
            placeholder={info.discord_configured ? "•••••••• (leave blank to keep)" : "https://discord.com/api/webhooks/..."}
            className="w-full px-3 py-2 rounded-lg bg-[var(--bg-base)] border border-[var(--border-subtle)] font-mono outline-none focus:border-[var(--accent)]"
          />
        </label>
        <div className="flex items-center justify-between pt-1">
          <button
            type="button"
            onClick={() => void sendTestAlert()}
            className="px-3 py-1.5 rounded-lg bg-[var(--bg-panel)] border border-[var(--border-strong)] hover:bg-[var(--bg-hover)] font-medium inline-flex items-center gap-1.5"
          >
            <Send className="w-3.5 h-3.5 text-[var(--accent)]" />
            Send Test Alert
          </button>
          <button
            type="button"
            disabled={saving}
            onClick={() => void saveConfig()}
            className="px-4 py-1.5 rounded-lg bg-[var(--accent)] text-white font-semibold disabled:opacity-40"
          >
            Save Remote Config
          </button>
        </div>
      </div>
    </div>
  );
}
