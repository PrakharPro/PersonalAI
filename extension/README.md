# Kiri Browser Bridge (MV3 Extension v1.0)

Zero-polling, high-bandwidth Chrome/Edge Manifest V3 bridge providing instant `@tab` active-page context, structured DOM-to-Markdown reading, user text-selection capture, DOM Set-of-Mark `captureVisibleTab` screenshots, and React/SPA-compatible live DOM actions over Chrome Native Messaging (`127.0.0.1:8766` loopback only).

## Capabilities
- **Zero Permanent Content Scripts**: No background `MutationObserver` injected into visited web pages; scripts execute strictly on-demand via `chrome.scripting.executeScript` when you ask Kiri to read or act on a tab.
- **Structured Active-Page Reader (`read_page`)**: Converts live signed-in pages (including Shadow DOM, headings, fenced code blocks, Markdown tables, and links) to clean Markdown, captures `window.getSelection()`, and tags visible interactive elements (`[data-kiri-id]`) ranked viewport-first.
- **Full Live DOM Action Suite**: `list_tabs`, `open_tab`, `close_tab`, `focus_tab`, `navigate`, `click` (full pointer sequence), `type` (React/Next.js native prototype setter + `contenteditable`), `scroll`, `wait_for`, `select_option`, `press_key`, `screenshot` (with optional DOM Set-of-Mark badges), and `eval`.

## Installation (Chrome or Microsoft Edge — Zero Admin Rights)

1. Open `chrome://extensions` (or `edge://extensions`) and enable **Developer mode**.
2. Click **Load unpacked** and select this `extension/` folder.
3. Copy the 32-character **Extension ID** shown on the card.
4. Register the native messaging host under `HKCU` from the repository root:

```powershell
.\.venv\Scripts\python.exe scripts\install_native_host.py --extension-id <YOUR_32_CHAR_EXTENSION_ID>
```

5. Reload the extension in `chrome://extensions` (or `edge://extensions`) and start Kiri (`python launcher.py`).

## Uninstall Native Host Registration

```powershell
.\.venv\Scripts\python.exe scripts\install_native_host.py --uninstall
```
