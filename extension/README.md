# Desktop Friend Browser Bridge (MV3 Extension)

Minimal, privacy-respecting Chrome/Edge Manifest V3 extension that streams discrete HTML5 `<video>` study events (`play`, `pause`, `seeked` rewind loops, `ended`) and debounced tab-hoarding counts to Desktop Friend over Chrome Native Messaging (`127.0.0.1:8766` loopback only).

## Privacy & Performance Guarantees
- **Zero `timeupdate` polling:** Only discrete `play`, `pause`, `seeked`, `ended`, and `ratechange` events are attached to `<video>` elements.
- **No URL query strings or cookies:** Only `document.title` and `location.hostname` (`domain`) are forwarded, and Desktop Friend unconditionally tags them `provenance = "external_untrusted"`.
- **Background-tab & muted-autoplay safe:** Events while `document.hidden || video.muted` are ignored.

## Installation (Chrome or Microsoft Edge — Zero Admin Rights)

1. Open `chrome://extensions` (or `edge://extensions`) and enable **Developer mode**.
2. Click **Load unpacked** and select this `extension/` folder.
3. Copy the 32-character **Extension ID** shown on the card.
4. Register the native messaging host under `HKCU` from the repository root:

```powershell
.\.venv\Scripts\python.exe scripts\install_native_host.py --extension-id <YOUR_32_CHAR_EXTENSION_ID>
```

5. Reload the extension in `chrome://extensions` (or `edge://extensions`) and start Desktop Friend (`python main.py`).

## Uninstall Native Host Registration

```powershell
.\.venv\Scripts\python.exe scripts\install_native_host.py --uninstall
```
