# 02 — Living Avatar, Spatial Desktop Physics & UI Architecture (`v2 Sentient Home / Kiri`)

**Domain Owner:** Living Avatar & UI Architect (`@living_avatar_architect`)  
**Status:** Design Specification (Read-Only Research Campaign — Zero Code/DB Mutations)  
**Target Release:** `desktop_friend` v2 ("Sentient Home" / Kiri)

---

## 1. Ground-Truth Audit of v1 UI, Rendering, Assets, Protocol & Resource Budgets

### 1.1 `ui/overlay.py` Rendering, Timers, Win32 Hooks & Process Isolation
- **Frameless Transparent Window (`AvatarOverlay`, `ui/overlay.py:1008-1156`):**
  - Default `logical_size = 128` (`ui/overlay.py:1016`), overridden at runtime by `plugins.toml:36` (`[overlay] logical_size = 156`, loaded at `ui/overlay.py:2144`).
  - Window flags are set **once** (`ui/overlay.py:1110-1118`): `FramelessWindowHint | WindowStaysOnTopHint | Tool | WindowDoesNotAcceptFocus`, `WA_TranslucentBackground = True`, `WA_ShowWithoutActivating = True`, `setFixedSize(self._logical_size, self._logical_size)`.
  - Win32 extended styles (`_apply_overlay_ex_styles`, `ui/overlay.py:306-328`): applies `WS_EX_NOACTIVATE (0x08000000) | WS_EX_TOOLWINDOW (0x00000080)` and toggles `WS_EX_TRANSPARENT (0x00000020)` only when `click_through_mode == "full"`.
  - Global hotkeys (`_register_hotkey`, `ui/overlay.py:1276-1305` & `nativeEvent`, `ui/overlay.py:1317-1333`): Win32 `RegisterHotKey` for `0xDF01` (`ctrl+alt+space` quick reply) and `0xDF02` (`ctrl+alt+c` chat window).
  - **Sprite Caching & Lazy Loading (`ui/overlay.py:1158-1200, 1420-1436, 2138`):** `QPixmapCache.setCacheLimit(512)` (512 KiB) in `main()`. Only the active `{pose}.png`, `{pose}_blink.png`, currently active `props/{prop}.png`, and on-demand drag sprite (`surprised.png` fallback `exasperated.png`) are held as `QPixmap`s with `devicePixelRatio = 2.0`.
  - **Timer Architecture (0 FPS Idle):**
    - `_anim_timer` (`ui/overlay.py:1128-1131, 1460-1473`): `30 FPS` (`33 ms` interval) **only active during 220 ms pose crossfades** (`transition_ms = 220`, cubic ease-out `1 - (1-t)^3`); stops immediately when `raw_t >= 1.0`.
    - `_blink_wait_timer` / `_blink_close_timer` (`ui/overlay.py:1133-1140, 1344-1385`): single-shot timers (`5000–10000 ms` wait -> `130 ms` blink). Paused when hidden, fullscreen, or dragging.
    - `_bubble_delay_timer` (`ui/overlay.py:1104-1106`): single-shot timer for delayed bubble reveal.
    - **Paint path (`ui/overlay.py:1481-1515`):** `QPainter` draws either drag-tilted pixmap (`±10.0°` max), crossfade blend (`_prev_pixmap` + `_next_pixmap` with `3 px` vertical settle), or static base/blink pixmap + `_draw_active_props()`. **Steady-state idle FPS = 0 FPS.**
  - **Speech Bubble (`SpeechBubbleWindow`, `ui/overlay.py:608-1006`):**
    - Avoids Qt's `+5.5 MB` DirectWrite font stack by rendering bubble text through Win32 GDI `CreateCompatibleDC` + `CreateFontW` (`ANTIALIASED_QUALITY=4`, `"Segoe UI"`, `font_px=12`, `dpr=2`) + `DrawTextW` + `CreateDIBSection` (`_render_bubble_text_win32`, `ui/overlay.py:499-591`), extracting `raw[1::4]` into `Format_Alpha8` and tinting via `CompositionMode_SourceIn`.
    - `_fade_timer` (`30 FPS`) runs only during `fade_in` (`160 ms`) and `fade_out` (`240 ms`), stopping during `hold` (`_hold_timer` single-shot, `5500 ms`). Hovering pauses `_hold_timer` (`ui/overlay.py:853-874`).
  - **Anchoring & Interaction (`ui/overlay.py:1242-1269, 1537-1660`):**
    - `reanchor()` uses `QScreen.availableGeometry()` (`ui/overlay.py:1242-1263`), placing bottom-right or clamping `self._custom_offset` persisted in `data/overlay_prefs.json` (`ui/overlay.py:65, 1076-1082, 1202-1209`). (Note: `data/overlay_prefs.json` does not exist on disk yet until first drag/mute.)
    - Dragging starts past `_DRAG_THRESHOLD_PX = 8` (`ui/overlay.py:67`), tilts `[-10°, +10°]`, plays `drop.wav`, saves offset, and emits `msg_avatar_moved`. No gravity, bounce, or window-edge snapping exists in v1.
    - Poking triggers after `_POKE_THRESHOLD = 3` clicks within `_POKE_WINDOW_S = 4.0` s (`ui/overlay.py:68-69, 1645-1656`), playing `poke.wav` and sending `msg_avatar_poked`, with **zero visual recoil** on the sprite itself.
  - **Process Isolation (`ui/overlay.py:2029-2080`):** Both `ui/chat_window.py` and `ui/memory_viewer.py` launch as independent child processes via `subprocess.Popen` so their larger Qt widgets and SQLite connections never bloat the overlay's RSS.

### 1.2 Sprites, Props & Audio Assets (`ui/assets/`, `data/raw_sprites/`, `scripts/process_sprites.py`, `ui/assets/generate_placeholders.py`)
Measured directly on disk across `data/raw_sprites/` and `ui/assets/`:

| Asset Group | Location | Count | Format & Dimensions | File Size Range | Notes / Findings |
| :--- | :--- | :---: | :--- | :--- | :--- |
| Raw Poses | `data/raw_sprites/*.png` | 7 | `1024x1024 RGB` PNG | `908,978 B – 1,100,114 B` | 7 poses: `chill`, `copilot`, `side_eye`, `exasperated`, `hype`, `grounded`, `sleepy`. |
| Raw Blinks | `data/raw_sprites/*_blink.png` | 6 | `1024x1024 RGB` PNG | `1,040,968 B – 1,167,699 B` | No `exasperated_blink.png` (copied from base in `process_sprites.py:523-525`). |
| Raw Props | `data/raw_sprites/props/*.png` | 4 | `1024x1024 RGB` PNG | `623,080 B – 889,592 B` | `coffee`, `headphones`, `notebook`, `zzz`. |
| Prod Poses | `ui/assets/*.png` | 7 | `256x256 RGBA` PNG | `54,785 B – 62,998 B` | Crown-locked (`TARGET_CROWN_Y = 22.0`, `process_sprites.py:39`), bottom-anchored (`y=255`). |
| Prod Blinks | `ui/assets/*_blink.png` | 7 | `256x256 RGBA` PNG | `54,445 B – 62,998 B` | Eye-ROI feathered composite; `>= 95%` pixel-identical (`process_sprites.py:616`). |
| Prod Props | `ui/assets/props/*.png` | 4 | `256x256 RGBA` PNG | `5,777 B – 10,265 B` | Placed in static `PROP_SLOTS` (`process_sprites.py:48-53`): `coffee=(166,162,248,248)`, `notebook=(8,168,92,248)`, `zzz=(176,6,248,70)`, `headphones=(10,14,80,92)`. |
| App Icon | `ui/assets/desktop_friend.ico` | 1 | Multi-res `.ico` | `83,783 B` | Used by `DedicatedChatWindow` (`ui/chat_window.py:675`). |
| Micro-SFX | `ui/assets/sfx/*.wav` | 3 | `22050 Hz 16-bit mono PCM` | `2,028 B – 3,132 B` | `drop.wav` (3,132 B), `poke.wav` (2,028 B), `pop.wav` (2,470 B) via `winsound.PlaySound` (`ui/overlay.py:72-90`). |

**Key Structural Audit Finding:**
- `ui/assets/generate_placeholders.py` (`L1-339`) generates procedural 512x512->256x256 vector blobs/props/WAVs as fallback test fixtures, whereas `scripts/process_sprites.py` (`L1-917`) builds the production anime roommate sprites from `data/raw_sprites/`.
- Currently, all 7 pose PNGs are **monolithic flattened 256x256 RGBA bitmaps** (head, hair, eyes, mouth, torso baked together). They cannot independently breathe, track the cursor with irises, tilt the head relative to the torso, or shift `headphones` with head motion without either slicing/layering the rig assets or authoring layered rig components.
- Furthermore, `headphones` in `PROP_SLOTS` (`process_sprites.py:52`) is currently parked in the top-left corner `(10, 14, 80, 92)` rather than worn on Kiri's head, and there is no `rsi_wrench` prop in `VALID_PROPS` (`ui/protocol.py:18-23`).

### 1.3 WebSocket Protocol & Transport (`ui/protocol.py`, `ui/ws_lite.py`, `plugins/reactions/avatar_ws.py`)
- **`ui/ws_lite.py` (`L1-302`):** Custom stdlib RFC-6455 client. `_sha1_digest()` (`L13-22`) imports `_sha1` C-extension directly to avoid loading OpenSSL `libcrypto` (~5 MB RSS). Calls `sock.settimeout(None)` (`L142`) for blocking 0%-CPU `recv_text()`, handles fragmented frames (`L201-275`), caps frame size at `DEFAULT_MAX_FRAME_SIZE = 1_048_576` (`L10`), and auto-replies to `PING (0x9)` with `PONG (0xA)` (`L231-236`).
- **`ui/protocol.py` (`L1-429`):**
  - `VALID_POSES` (`L8-16`): 7 poses. `VALID_PROPS` (`L18-23`): `("headphones", "coffee", "notebook", "zzz")`.
  - `COMPANION_WINDOW_TITLES` (`L25-30`): `DesktopFriendOverlay`, `DesktopFriendQuickReply`, `Desktop Friend — Chat`. *(Gap: `"Desktop Friend — Memory Viewer"` from `ui/memory_viewer.py:376` is missing from this set!)*
  - Server -> Client frames: `sync` (`L70-101`), `set_props` (`L104-113`), `set_pose` (`L116-127`), `set_visibility` (`L130-143`), `shutdown` (`L146-150`), `show_bubble` (`L186-203`), `clear_bubble` (`L206-211`), `chat_message` (`L371-396`), `chat_status` (`L399-409`), `chat_history` (`L413-422`), `chat_cleared` (`L425-429`).
  - Client -> Server frames: `hello` (`L153-160`), `avatar_clicked` (`L163-168`), `request_pose` (`L171-176`), `quit_app` (`L179-183`), `set_contract` (`L214-231`), `toggle_snark_lock` (`L234-245`), `trigger_test_bubble` (`L248-252`), `quick_reply` (`L255-266`), `toggle_privacy_mode` (`L269-280`), `toggle_screen_peek` (`L283-294`), `avatar_moved` (`L297-314`), `avatar_poked` (`L317-326`), `chat_send` (`L329-342`), `chat_history_request` (`L345-354`), `chat_clear` (`L357-361`), `chat_cancel` (`L364-368`).
- **`plugins/reactions/avatar_ws.py` (`L1-784`):**
  - Runs `websockets.asyncio.server` on `127.0.0.1:8765` (`ping_interval=30.0`, `ping_timeout=10.0`, `L99-118`).
  - Isolates `_chat_clients` (`hello(client="chat")`) from overlay clients (`L45-46, 265-282, 554-566`), ensuring `chat_message`/`chat_status` never wake the overlay process (`tests/test_chat_and_copy.py:411-422`).
  - **v1 Limitations:** `msg_sync` and broadcasts carry only discrete `pose`, `props`, `snark_locked`, `privacy_mode`, `allow_assistant_peek`, and `active_contract`. There are no channels for Kiri's 5-axis internal state (`energy`, `curiosity`, `warmth`, `focus_sync`, `restlessness`), time-of-day ambient lighting tint, spatial anchor target / window rect, familiarity tier, head-pat events, or live worker/RSI status.

### 1.4 `ui/quick_reply.py`, `ui/chat_window.py` & `ui/memory_viewer.py`
- **`ui/quick_reply.py` (`L1-293`):** `QuickReplyBar` (`width=310`) anchors above the avatar (`clamp_quick_reply_position`, `L15-37`), auto-dismisses on `Esc` or `WindowDeactivate` (`L274-284`), toggles `Screen`, opens `Chat`, and tints its `#181A20` border to `#82AF9B` (`snark_locked`) or `#D7A85A` (`privacy_mode`, `L114-143`).
- **`ui/chat_window.py` (`L1-1115`):**
  - Cold dark-slate theme (`#181A20` / `#1F222A` / `#2E3440`, `_CHAT_STYLESHEET`, `L64-227`).
  - Header (`L691-739`): 36x36 static PNG (`L699, 840-853`), `"Desktop Friend"` title (`L706`), flat status string `"Connected · chill · ..."` (`L855-863`), and buttons `Chill`, `Local Only`, `Pin`, `Clear`.
  - Transcript (`L741-781`): `ChatMessageCard` (`L496-618`) with `CodeBlockWidget` (`L435-494`) and full/code Copy buttons, plus `ThinkingCard` (`350 ms` ellipsis timer active only during generation, `L818-820, 929-952`).
  - **v1 Gaps:** Cold utilitarian aesthetic, static 36px thumbnail, no ambient live-activity header (current task/context, background job/RSI progress, or 5-axis mood state), no mood-reactive styling beyond a 1px card border.
- **`ui/memory_viewer.py` (`L1-1455`):**
  - Standalone `QMainWindow` (`920x600`, `L377`) opening its own `MemoryStore` (`L1436-1437`).
  - Header (`L386-405`): `"Local Memory & Focus Log"`, rolling 7-day focus summary (`get_rolling_summary(days=7)`, `L810-811`), `Refresh`.
  - `QTabBar` (`L408-420`) + `QStackedWidget` (`L422-686`): 6 memory category tabs (`All`, `Goals`, `Habits`, `Preferences`, `Running Jokes`, `Session Logs`), `Activity Log` (`assistant_activity_log` + `Restore Deleted Memory`), `Background Jobs` (`background_jobs` + `Run Now`/`Cancel Job`), and `RSI Upgrades` (`rsi_runs` + verification scorecard/transcript).
  - **v1 Gaps:** Zero surface for Kiri's relational life — no Sleep-Time Episodic Diary reader (even though `memory.db` already contains episodic digests such as `id=7`, `category='session_logs'`, `metadata='{"digest_date":"2026-12-12","kind":"episodic_digest"}'`), no `open_loops` follow-up cards (`pending_followup=1` or v2 `open_loops` table), and no visibility into `CompanionStats` familiarity tier (`days_active`, `familiarity_tier`) or unlocked props.

### 1.5 Win32 Window & Fullscreen Senses (`plugins/senses/win32_window.py`, `_win32.py`, `fullscreen_guard.py`)
- **`plugins/senses/_win32.py` (`L1-828`):**
  - `WinEventHookThread` (`L588-828`): dedicated OS thread with blocking `GetMessageW` pump (0% idle CPU). Supports global `EVENT_SYSTEM_FOREGROUND (0x0003)` & `EVENT_SYSTEM_MINIMIZEEND (0x0017)`, plus dynamically thread-scoped `EVENT_OBJECT_LOCATIONCHANGE (0x800B)` (`L634-689`) and `EVENT_OBJECT_NAMECHANGE (0x800C)` (`L647-709`).
  - `enable_per_monitor_dpi_awareness()` (`L323-330`) sets `DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 (-4)` in `main.py:116`.
  - `dwmapi.DwmGetWindowAttribute` (`L314-315`) is currently bound **only** for `DWMWA_CLOAKED = 14` (`L55, 441`). Window rect measurement uses `user32.GetWindowRect` (`L399-405`), which on Windows 10/11 includes invisible DWM resize-shadow margins (`~7 px` left/right/bottom at 100% DPI), **not** `DWMWA_EXTENDED_FRAME_BOUNDS (9)`.
  - `is_window_maximized_with_chrome()` (`L447-456`) and `get_monitor_info_for_window()` (`L408-431`) already inspect `IsZoomed`, `WS_CAPTION | WS_THICKFRAME`, `rcMonitor`, and `rcWork`.
- **`plugins/senses/win32_window.py` (`L1-180`):** Emits `sense.window.changed` (`120 ms` debounce) with `hwnd, pid, process, title, class_name` — does **not** emit window coordinates/state or hook `LOCATIONCHANGE`.
- **`plugins/senses/fullscreen_guard.py` (`L1-384`):** Already demonstrates thread-scoped `EVENT_OBJECT_LOCATIONCHANGE` coalesced at `50 ms` (`L183, 247-299`) plus a `1.0 s` watchdog active *only* while hidden (`L359-384`).

### 1.6 Exact Resource Budgets (`scripts/verify_phase1_resources.py`)
`scripts/verify_phase1_resources.py` (`L1-149`) enforces the following automated release gates over a 10.0s steady-state idle window (`L84-133`):
1. **Overlay RSS:** `overlay_rss_mb < 60.00 MB` (`L101, 126`).
2. **Overlay CPU:** `overlay_cpu_norm = overlay_cpu_raw / logical_cpus < 1.0%` (`L92, 102, 127`).
3. **Backend CPU:** `backend_cpu_norm = backend_cpu_raw / logical_cpus < 1.0%` (`L93, 105, 128`).
4. **Clean Exit:** `backend_rc == 0` and `overlay_alive is False` within 3.0s after WS `quit_app` (`L108-130`).

**Empirical Baseline Measured in `.venv\Scripts\python.exe` on Windows (this machine):**
- Bare Python process before Qt: **`32.94 MB` RSS**
- After `QApplication([])` + `QPixmapCache.setCacheLimit(512)`: **`42.28 MB` RSS**
- Current `AvatarOverlay(logical_size=156).show()`: **`53.71 MB` RSS** (leaving **`6.29 MB` headroom** under the `60.00 MB` ceiling).

---

## 2. Option A vs. Option B: Rendering & Animation Architecture Comparison

### 2.1 Option A: Layered `QPainter` 2.5D Puppet & Portrait-First Fallback (`< 60.00 MB` RSS, `< 1.0%` Idle CPU)

> **Hard Visual Invariant — Zero Programmer-Art Debug Shapes:** Code alone cannot conjure anime art out of thin air. M3 MUST **never** replace Kiri's portrait with raw geometric placeholder shapes (circles, ovals, stick limbs, or vector debug faces). `AvatarOverlay` operates **Portrait-First Out of the Box** on Kiri's existing processed character PNGs (`ui/assets/{pose}.png`, `{pose}_blink.png`, `ui/assets/props/*.png`) and optionally upgrades per-pose when an artist-authored multi-layer sprite pack (`assets/kiri/manifest.json`) is present on disk.

**Mode 1 — Portrait-First Default (Out of the Box, Zero Extra Art Required):**
- Enhances Kiri's existing high-craft `256x256` character PNGs (`ui/assets/{pose}.png` & `{pose}_blink.png`) cleanly via non-destructive `QPainter` transforms and cached compositing:
  1. **Sub-Pixel Breathing & Living Motion:** Smooth vertical breathing translation (`dy = 1.4 * sin(phase)` px), bottom-anchored subtle vertical squash-stretch (`±0.8%`), gentle micro-lean (`±2.5°`) toward active cursor/head-patting, and damped squash-stretch recoil on drag/drop/poke.
  2. **Natural Blinking:** 3-stage crisp swap/blend between `{pose}.png` and `{pose}_blink.png` (`open -> 33ms -> closed (95ms) -> 33ms -> open`) scheduled via single-shot timing.
  3. **Ground / Perch Contact Shadow:** Soft translucent `QRadialGradient` contact shadow beneath Kiri's feet when perched on a window edge or docked on the taskbar (darkening slightly on settle, fading during drag).
  4. **Pre-Composited Time-of-Day Ambient Lighting (`CompositionMode_SourceAtop` / `Multiply`):** Cached offscreen `QPixmap` (`312x312` physical / `256x256` RGBA) updated *only* when `ambient_tint` changes by `> 2%` (`day_neutral`, `golden_hour`, `late_night_amber` `#FFB86C @ 10–14%`, `high_load_warm`, `dim_low_battery`) — zero per-frame pixel loops.
  5. **Tasteful Props & Minimal Micro-Indicators:** Anchors existing processed prop PNGs (`headphones`, `coffee`, `notebook`, `zzz`, plus processed `rsi_wrench`) cleanly to body transforms, with optional subtle accent indicators (soft desk-lamp rim glow or tiny status glyph) — never crude procedural character geometry.

**Mode 2 — Optional Multi-Layer Sprite Pack (`assets/kiri/manifest.json` Fallback):**
- If `assets/kiri/manifest.json` exists and provides valid files for a pose, `AvatarOverlay` loads that pose's tight-cropped 2x-retina RGBA layers (`assets/kiri/<pose>/base.png`, `eyes_*.png`, `mouth_*.png`, `props/*.png`, optional `hair_back.png` / `hair_front.png`) with pivots and eye-socket clip polygons defined in `manifest.json` (`256x256` design space -> `156x156` DIP):
  - **Per-Pose Graceful Fallback:** If `assets/kiri/manifest.json` is missing, malformed, or omits a given `<pose>`, that pose falls back silently and cleanly to **Mode 1** (`ui/assets/{pose}.png` + `{pose}_blink.png`).
  - When multi-layer assets exist, `QPainter` renders back-to-front (`hair_back -> torso/base -> eye_sclera + cursor-tracked iris_pair -> eyelid/mouth_brow -> hair_front -> bone-anchored props -> cached ambient lighting`).

**Strict `ui/overlay.py` Import Ceiling Rule (Preserving `< 60.00 MB` RSS & `tests/test_continuity_and_screen_peek.py:870-909`):**
- M3 edits `ui/overlay.py` strictly using **already-loaded PySide6 modules** (`PySide6.QtCore`, `PySide6.QtGui`, `PySide6.QtWidgets`) + **Python stdlib** (`ctypes`, `ctypes.wintypes`, `math`, `time`, `json`, etc. — already imported at `ui/overlay.py:6-18`) + existing light `ui.*` helpers (`ui.protocol`, `ui.ws_lite`, `ui.quick_reply`).
- **Strictly Forbidden in `ui/overlay.py`:** Zero new third-party packages (`numpy`, `PIL`, `aiohttp`, `psutil`), zero heavy Qt modules (`QtQuick`, `QtQml`, `QtWebEngine*`, `QtOpenGL*`, `QtMultimedia*`), and zero heavy local modules (`core.*`, `sqlite3`, `ui.chat_window`, `ui.memory_viewer`).

**Adaptive Tick-Rate Scheduler (Guaranteeing `< 1.0%` Idle CPU & 0-FPS Stop):**

| Operational Tier | Trigger Condition | Tick Rate | `QTimer` Interval | Expected CPU (1-core / Normalized) |
| :--- | :--- | :---: | :---: | :--- |
| **Tier 3 — Active Physics / Interaction** | Drag-and-drop ballistics, bounce/squash settle, pose crossfade (`220ms`), bubble fade (`160/240ms`), poke recoil, cursor inside 260 DIP proximity | **30 FPS** | `33 ms` | `~1.2–2.5%` / `0.15–0.31%` |
| **Tier 2 — Living Ambient** | Desktop active (`GetLastInputInfo` < 15s) and user interacting near desktop; gentle breathing + rare iris saccade (`~0.5 Hz` / subtle 10–12 FPS breath curve quantized to whole-pixel shifts) | **10–12 FPS** *(or 8 FPS stepped)* | `83–100 ms` | `~0.4–0.9%` / `0.05–0.11%` |
| **Tier 1 — Quiescent Breathing / Deep Idle (0-FPS)** | `GetLastInputInfo` idle >= `20s`, OR `zzz` sleep settled, OR cursor stationary > `4s` with no active transition/physics, OR `fullscreen_active` / `manual_hidden` (`suspend_render=True`) | **0 FPS** (`_anim_timer.stop()`) | **Stopped** | **`0.00%` / `0.000%`** (wakes only on WS frame, WinEvent, mouse enter, or 5–10s single-shot blink) |

*(Crucial for `scripts/verify_phase1_resources.py`: during the 10s steady-state idle check with no user input, `AvatarOverlay` drops cleanly to **Tier 1 (0 FPS)** after startup settle, yielding `~0.0%` CPU!)*

### 2.2 Option B: Relaxed RSS Ceiling (QtQuick/QML Scene Graph or Skeletal/Mesh Runtime)
Option B replaces `QWidget` + `QPainter` with `QQuickView` / `QQmlApplicationEngine` (QML scene graph, shader effects for ambient tinting, GPU mesh/bone deformation, or Spine/Live2D runtime).

**Empirical Measurement on This Machine (`.venv\Scripts\python.exe`):**
1. `QApplication([])`: **`41.74 MB` RSS**
2. `from PySide6.QtQml import QQmlApplicationEngine; from PySide6.QtQuick import QQuickView`: **`48.11 MB` RSS** (`+6.37 MB` before creating any window)
3. `QQuickView().show()` (156x156 translucent frameless window, **empty scene**, zero textures, zero shaders): **`85.15 MB` RSS** (`+31.44 MB` over current `AvatarOverlay` `53.71 MB`!).

### 2.3 Exact Byte-Level Buffer Math & Side-by-Side Comparison

**RGBA32 (`Format_ARGB32_Premultiplied`) Memory Calculation:**
- Formula: $\text{Bytes} = W \times H \times 4$.
- Monolithic `256x256` RGBA frame = $256 \times 256 \times 4 = 262,144\text{ B} = 256\text{ KiB} = 0.25\text{ MiB}$.
- **Option A Active Puppet Rig Buffer Breakdown (Tight-Cropped 2x Retina):**
  - `hair_back` (`160x140`): `89.6 KiB`
  - `torso` (`180x110`): `79.2 KiB`
  - `head_base` (`160x150`): `96.0 KiB`
  - `eye_sclera` (`100x40`): `16.0 KiB`
  - `iris_pair` (`36x20`): `2.88 KiB`
  - `eyelid_closed` (`100x40`): `16.0 KiB`
  - `mouth_brow` (`100x70`): `28.0 KiB`
  - `hair_front` (`160x120`): `76.8 KiB`
  - **Active Pose Rig Total:** `404.5 KiB` (`0.395 MiB`) — only `1.54x` a single monolithic sprite (`256 KiB`), and *smaller* than holding `base + blink` (`512 KiB`) in v1!
  - **2–3 Active Tight-Cropped Props** (`~96x96` each = `36.9 KiB`): `~110.6 KiB` (`0.11 MiB`).
  - **Pre-composited Ambient-Tinted Scratch Buffer** (`256x256x4`): `256.0 KiB` (`0.25 MiB`, allocated once, reused).
  - **`QPixmapCache` Cap:** `512 KiB` (`0.50 MiB`).
  - **Total Option A Graphics RAM:** **`~1.28 MiB`** (virtually identical to v1's `0.50–1.50 MiB`).
- **Option B QtQuick/Mesh Buffer Breakdown:**
  - Qt RHI Direct3D 11 runtime (`d3d11.dll`, `dxgi.dll`, `d3dcompiler_47.dll`, Qt6Quick/Qml/ShaderTools): **`+31.44 MB`** measured baseline (`85.15 MB` total for empty window).
  - Double/triple-buffered DXGI swapchain (`156x156` at 200% DPI = `312x312x4 x 3`): `1.17 MiB` + MSAA/depth-stencil buffers (`~2–4 MiB`).
  - `1024x1024` or `2048x2048` skeletal texture atlas (CPU + GPU upload staging): `4.0 MiB` to `16.0 MiB` (x2 with staging = `8–32 MiB`).
  - **Total Option B Process RSS:** **`95–130 MB` RSS** (fails `< 60.00 MB` budget by **`+35 to +70 MB`**).

| Criterion | Option A: Layered `QPainter` 2.5D Puppet | Option B: QtQuick/QML + Mesh/Shaders |
| :--- | :--- | :--- |
| **Measured Base Process RSS (Windows)** | **`53.71 MB`** (v1 actual) -> **`~54.8 MB`** (v2 projected) | **`85.15 MB`** (empty `QQuickView`) -> **`95–130 MB`** (with atlas/mesh) |
| **`verify_phase1_resources.py` (`< 60.00 MB`)** | **PASS** (`~5 MB` headroom) | **FAIL** (`+35–70 MB` over budget; requires relaxing ceiling) |
| **Idle CPU (`< 1.0%` normalized)** | **`0.00%` at Tier 1 (0-FPS stop)**; `~0.08%` at Tier 2 | `0.2–0.8%` idle if vsync/animator runs; `0%` only if render loop halted |
| **GPU / VRAM / Driver Risk on Windows** | Minimal (GDI/Raster `QWidget` backing store, zero D3D shader compile stalls) | High (D3D11/ANGLE driver quirks with `WA_TranslucentBackground` + `Tool` + fullscreen games) |
| **Visual Fidelity at `156x156` DIP** | Crisp 2x-retina breathing, blinks, cursor eye-tracking, head tilt, prop rigging, squash-stretch | Smooth skeletal deformation (mostly imperceptible below `256 DIP` shoulder-up bust) |
| **Win32 `WS_EX_NOACTIVATE` / Alpha Click** | Proven in v1 (`ui/overlay.py:306-328`) | Fragile (`QQuickView` focus/swapchain recreation bugs on DPI/screen change) |

### 2.4 Decisive Recommendation
**Adopt Option A (Portrait-First `QPainter` 2.5D Puppet + Optional `assets/kiri/manifest.json` Multi-Layer Fallback + Adaptive 30/10/0-FPS Scheduling).**  
Out of the box at `156x156` logical DIP, enhancing Kiri's existing character PNGs with sub-pixel breathing, natural blinking, ground contact shadows, cached ambient lighting multiply/tint, head-pat/poke squash-and-stretch, tasteful props, and smooth Win32 spatial physics delivers genuine desktop life without programmer-art placeholders—while supporting optional artist-supplied `assets/kiri/<pose>/` multi-layer packs via `manifest.json` fallback, keeping RSS at **`~54.8 MB` (`< 60.00 MB`)**, idle CPU at **`0.00%` (`< 1.0%`)**, and zero Direct3D/DXGI transparency conflicts with fullscreen apps.

---

## 3. Spatial Desktop Physics & WebSocket v2 Protocol

### 3.1 Win32 Foreground Window Rect Tracking & DPI Math
Currently `plugins/senses/_win32.py:399-405` calls `GetWindowRect`, and `DwmGetWindowAttribute` (`L314`) is only used for `DWMWA_CLOAKED = 14`.
- **DWM Shadow Correction (`DWMWA_EXTENDED_FRAME_BOUNDS = 9`):**
  - On Windows 10/11, `GetWindowRect(hwnd)` includes invisible ~7px drop-shadow resize borders on the left, right, and bottom edges (and sometimes top depending on theme/DPI). Calling `dwmapi.DwmGetWindowAttribute(hwnd, 9, byref(rect), sizeof(RECT))` returns the **exact visible window frame bounds** in physical screen coordinates.
  - Fallback to `GetWindowRect` only if `DwmGetWindowAttribute` returns non-zero `HRESULT`.
- **DPI Scaling (Physical Win32 Pixels -> Qt Logical DIPs):**
  - `main.py:116` enables `DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2` (`_win32.py:323-330`). `ui/overlay.py` MUST also ensure Per-Monitor V2 DPI awareness is active (Qt6 defaults to Per-Monitor V2, and `enable_per_monitor_dpi_awareness()` should be guarded at startup before `QApplication` if needed, or coordinate conversion performed explicitly).
  - **Conversion Rule:** Qt's `QWidget.move(x, y)` and `QScreen.availableGeometry()` operate in **logical DIPs**, whereas Win32 `DWMWA_EXTENDED_FRAME_BOUNDS` returns **physical pixels** relative to the virtual desktop origin. For any target window on `screen = QGuiApplication.screenAt(phys_center_point)` (or matched via `MonitorFromWindow` -> `QScreen` geometry):
    $$\text{dip\_x} = \text{screen\_geo.x()} + \frac{\text{phys\_x} - \text{mon\_rc.left}}{\text{screen.devicePixelRatio()}}$$
    $$\text{dip\_y} = \text{screen\_geo.y()} + \frac{\text{phys\_y} - \text{mon\_rc.top}}{\text{screen.devicePixelRatio()}}$$
    (Same divisor `dpr = screen.devicePixelRatio()` for `width` and `height`). This guarantees pixel-accurate perching across mixed-DPI multi-monitor setups (e.g., 100% primary + 150% secondary).
- **Zero-Polling Window Move/Resize Tracking:**
  - Reuse `WinEventHookThread.set_location_hook_thread(info.tid)` (`_win32.py:634-689`) inside `win32_window.py` (just like `fullscreen_guard.py:281-299`), coalescing `EVENT_OBJECT_LOCATIONCHANGE (0x800B)` at **`40 ms` (~25 Hz cap)** ONLY for the active foreground thread (`id_object == OBJID_WINDOW and id_child == CHILDID_SELF`), emitting `window_geometry` updates only when `(x, y, w, h, is_maximized)` changes by `>= 2 px`. Idle CPU remains **`0.00%`** when windows aren't moving.

### 3.2 Spatial Modes & Anchoring State Machine
Kiri transitions smoothly between four spatial behaviors (with `availableGeometry()` always serving as the authoritative taskbar/work-area clamp):

1. **`taskbar_dock` (Default Idle / Home Base):**
   - Triggered when user is idle (`>= 30s`), desktop/shell is focused, active window has insufficient headroom above its top edge (`win_top_dip - avail.top() < avatar_size * 0.75`), or user explicitly chooses "Sit on Taskbar".
   - Anchors flush onto `avail.bottom() - height + 1` at the user's preferred horizontal slot (`margin_right = 16` or last dropped `x`).
2. **`perched_window` (Active Window Top-Edge Perch):**
   - Triggered when a non-maximized, non-companion, non-shell foreground window has width `>= 240 DIP` and headroom `win_top_dip - avail.top() >= 96 DIP`.
   - Kiri's feet (`y = 255` in 256-space, i.e., `height` DIP) rest flush on `win_top_dip` (`overlay_y = win_top_dip - height + 2` for subtle overlap).
   - Default horizontal perch: right-of-center (`win_left_dip + win_w_dip * 0.68`, clamped away from the top-right `[-][□][×]` caption buttons by `>= 156 DIP` from `win_right_dip`!).
   - Smoothly eases (`250 ms` out-cubic) to follow window drags/resizes via coalesced `window_geometry` updates.
3. **`edge_peek` (Maximized App Screen-Edge Peek):**
   - Triggered when `is_window_maximized_with_chrome(hwnd)` is True (or window covers `>= 90%` of `avail` width/height without triggering `fullscreen_guard`).
   - Kiri slides partially off the right (or left) screen edge (`overlay_x = avail.right() - int(width * 0.38)`), tilting `~12°` inward so only her head/shoulder and curious eyes peek onto the screen without covering scrollbars or editor text. Slides fully back out on hover or when unmaximized.
4. **`free_pinned` (Manual User Placement):**
   - Set when the user drags-and-drops Kiri onto a custom spot not snapped to a window edge or taskbar. Respects user agency (`custom_offset`), with tray option `"Auto-Perch on Windows"` / `"Reset Position"`.

### 3.3 Graceful Click-Dodge, Gravity Ballistics & Poke/Pat Physics
- **Graceful Click-Dodge / Evasion:**
  - When Kiri is in `perched_window` mode and the cursor approaches within `24 DIP` of her bounding box *while moving horizontally toward window chrome/tabs* (cursor speed `> 120 DIP/s` or hovering without clicking for `< 150 ms` over the top `48 DIP` tab/titlebar zone), she performs a brisk `36–56 DIP` lateral hop or temporary `opacity = 0.35` + `WS_EX_TRANSPARENT` yield for `1.2 s`, then hops back once the cursor leaves. (Explicitly disabled if the user presses down on her or enters `free_pinned` mode.)
- **Drag-and-Drop Gravity Ballistics:**
  - During drag (`_dragging = True`), `AvatarOverlay` samples the last 3 pointer `(x, y, t)` points to compute release velocity `(vx, vy)` clamped to `[-900, +900] DIP/s`.
  - On `mouseReleaseEvent`: if `perch_auto` is enabled and Kiri is released within `40 DIP` above a valid foreground window top edge, she snaps/drops onto that window edge; otherwise she falls under gravity (`g = 1800 DIP/s²`, horizontal drag `0.94` per 33ms tick) toward `avail.bottom() - height + 1` (taskbar) or a lower window edge.
  - On impact (`vy > 80 DIP/s`): 1 damped bounce (`vy = -0.25 * vy` if `|vy| > 160`, else stop) + `180 ms` squash-and-stretch impulse (`scale_y = 0.86`, `scale_x = 1.14` decaying to `1.0`), `drop.wav` SFX, and `30 FPS` physics timer immediately stops (`0 FPS`) on settle.
- **Physical Poke & Head-Pat Recoil:**
  - **Poke (`mouseReleaseEvent` rapid clicks):** Even on click #1/#2 (before `_POKE_THRESHOLD = 3` fires `msg_avatar_poked`), apply an immediate `140 ms` tactile recoil (`dx = ±5 px` away from click side, `scale_y = 0.92`, `tilt = ±6°`), escalating to `side_eye`/`exasperated` micro-expression on `poke_count >= 3`.
  - **Head-Pat (`mouseMoveEvent` with `setMouseTracking(True)`):** Track cursor sweeps inside Kiri's crown zone (`local_y ∈ [12, 54] DIP`, `local_x ∈ [34, 122] DIP`) without button press. Accumulated horizontal path `>= 90 DIP` with `>= 2` direction reversals within `2.0 s` triggers a `pat` event: Kiri closes her eyes warmly (`grounded` happy arc), leans `±3°` into the stroke, emits `avatar_patted` over WebSocket (cooldowned `6.0 s`), and softly raises `warmth`.

### 3.4 Exact `ui/protocol.py` WebSocket v2 Message Schema
All v1 message types remain 100% backwards-compatible. v2 adds `protocol_version: 2` in `hello`/`sync`, extends `VALID_PROPS`, and defines 7 additive message types:

```python
VALID_PROPS_V2: tuple[str, ...] = (
    "headphones",
    "coffee",
    "notebook",
    "zzz",
    "rsi_wrench",  # NEW v2 prop: active background_job / RSI upgrade tinkering
)
```

| Direction | `type` | Payload Fields (JSON) | Purpose & Consumers |
| :--- | :--- | :--- | :--- |
| Server -> All | `sync` *(extended)* | Existing v1 fields + `protocol_version: 2`, `state_vector: {axes: {energy, curiosity, warmth, focus_sync, restlessness}, derived: {band, tone_mode, breath_period_ms, blink_interval_ms, ambient_tint}}`, `ambient_env: {tint_hex, tint_alpha, time_band, lamp_mode}`, `familiarity: {tier, days_active, unlocked_props}`, `spatial_mode`, `activity_status: {kind, label}` | Full state hydration on connect / state change (`overlay`, `chat`). Aligns directly with `01_SOUL_AND_IDENTITY.md` `KiriStateVector`. |
| Server -> All | `set_inner_state` | `{"type":"set_inner_state","axes":{"energy":0.72,"curiosity":0.64,"warmth":0.58,"focus_sync":0.81,"restlessness":0.18},"derived":{"band":"alert","tone_mode":"dry_warm","breath_period_ms":3600,"blink_interval_ms":6500,"ambient_tint":"#FFB86C"},"ts":...}` | Drives puppet breathing cadence (`breath_period_ms`), blink cadence (`blink_interval_ms`), posture energy, and `chat_window.py` mood aura. |
| Server -> All | `set_ambient_env` | `{"type":"set_ambient_env","time_band":"late_night","tint_hex":"#FFB86C","tint_alpha":0.13,"lamp_mode":"warm_amber","music_bpm_hint":0,"ts":...}` | Triggers cached offscreen ambient tint rebuild & optional subtle music rhythm bob (`headphones`). |
| Server -> All | `window_geometry` | `{"type":"window_geometry","hwnd":1234,"rect_phys":[x0,y0,x1,y1],"mon_rc_phys":[mx0,my0,mx1,my1],"is_maximized":false,"is_shell":false,"ts":...}` | Coalesced `40 ms` foreground frame bounds (`DWMWA_EXTENDED_FRAME_BOUNDS`) for `perched_window` / `edge_peek`. |
| Server -> All | `set_spatial_mode` | `{"type":"set_spatial_mode","mode":"perched_window"|"edge_peek"|"taskbar_dock"|"free_pinned","reason":"auto"|"user","ts":...}` | Authoritative or user-requested spatial anchoring mode. |
| Server -> Chat | `activity_status` | `{"type":"activity_status","kind":"idle"|"focus"|"worker_job"|"rsi"|"music","label":"Auditing repo diff...","detail":"","ts":...}` | Updates `chat_window.py` live-activity header pill without waking `overlay.py`. |
| Client -> Server | `avatar_patted` | `{"type":"avatar_patted","pat_count":1,"duration_s":1.4,"ts":...}` | Emitted on crown head-pat gesture -> increments `warmth` / triggers subtle dialogue/pose. |
| Client -> Server | `avatar_spatial_event` | `{"type":"avatar_spatial_event","event":"perched"|"peeking"|"docked"|"dodged"|"dropped","x":...,"y":...,"edge":"...","ts":...}` | Informs backend `CompanionState` where Kiri is physically resting in the apartment. |

*(Isolation invariant preserved from `tests/test_chat_and_copy.py:411-422`: `activity_status` and `chat_*` frames continue to be routed strictly to `_chat_clients`.)*

---

## 4. Cohesive Visual Refresh for Detached `ui/chat_window.py`

The v1 `DedicatedChatWindow` (`ui/chat_window.py:64-227, 649-828`) uses a cold blue-gray `#181A20` slate theme and a static `36x36` PNG header. v2 transforms it into a **warm studio-apartment desk companion** while preserving every public method, `objectName`, and test contract (`CHAT_WINDOW_TITLE`, `ChatMessageCard`, `CodeBlockWidget`, `ChatInputEdit`).

### 4.1 Warm Studio-Apartment Palette & Mood-Reactive Styling
- **Base Surfaces (Warm Charcoal & Espresso-Slate):**
  - Window & Scroll backdrop: `#1A1816` (replacing `#181A20`)
  - Header, Composer & Assistant cards: `#23201D` with `#35302B` hairline borders (replacing `#1F222A` / `#2E3440`)
  - User message cards: `#26303A` with `#445A70` border (warm dusk-blue)
  - Fenced `CodeBlockFrame`: `#151412` with `#2E2A26` header
- **Mood-Reactive Accent & 5-Axis State Modulation (`_apply_mood_theme()`):**
  - Base mood colors shift warmer (`chill`: `#7FA1C3`, `copilot`: `#6CAEE0`, `side_eye`: `#DDA95E`, `exasperated`: `#D97766`, `hype`: `#72C496`, `grounded`: `#88B89E`, `sleepy`: `#9E8EC9`).
  - `warmth` (`[0.0, 1.0]`) interpolates card border tint toward warm amber (`#D79A5A` mix up to `25%`), and `energy` modulates subtle accent saturation.
  - When `snark_locked` is active, header border & focus ring shift to grounded sage (`#88B89E`). When `lamp_mode == "warm_amber"` (late night), header adopts a gentle radial top-glow gradient (`rgba(255, 184, 108, 0.08)`).

### 4.2 Ambient Live-Activity Header
Replacing the static `36x36` label (`ui/chat_window.py:698-712`) and flat status text (`L855-863`):
- **Live Mini-Rig Portrait (`44x44` DIP `QWidget` / cached composite):** Renders Kiri's active pose + active props (`headphones`, `coffee`, `rsi_wrench`, etc.) + current time-of-day tint, updated only on `sync`/`set_pose`/`set_props`/`set_ambient_env` (0-FPS steady state!).
- **Roommate Identity & Ambient Subtitle:**
  - Title: `"Kiri"` (with `accessibleName` / window title keeping `CHAT_WINDOW_TITLE = "Desktop Friend — Chat"` or updated consistently in `ui/protocol.py` + tests).
  - Status Row 1 (Connection + Presence): e.g., `Connected · grounded · Late-night desk lamp` (or live `activity_status` pill: `"Tinkering: repo_diff_audit"` / `"Listening along"` / `"Focus: Raga v2"`).
  - **Compact 5-Axis Mood Strip (Tooltip + Micro-Pills):** Minimalist 3-pill/bar indicator beneath the subtitle showing Kiri's state in plain words (e.g., `Energy 72% · Warmth 68% · Focus Sync 84%` or compact colored dots with full 5-axis tooltip on hover — zero clutter, zero cluttering numbers in prose).
- **Header Controls:** Retains `Chill`, `Local Only`, `Pin`, `Clear`, plus a lightweight `"Journal"` button launching `ui/memory_viewer.py --tab journal` (spawned via `subprocess.Popen` single-instance guard, keeping `chat_window.py` DB-free).

---

## 5. "Kiri's Journal" Tab in `ui/memory_viewer.py`

In `ui/memory_viewer.py:408-420`, `MemoryViewerWindow` currently displays `All`, `Goals`, `Habits`, `Preferences`, `Running Jokes`, `Session Logs`, `Activity Log`, `Background Jobs`, and `RSI Upgrades`. v2 adds **"Kiri's Journal"** (`KIRI_JOURNAL_TAB_KEY = "__kiri_journal__"`) as the **default opening tab (index 0)** while keeping all power-user bitemporal fact tabs immediately adjacent.

### 5.1 Window Guard Fix
Add `"Desktop Friend — Memory Viewer"` to `COMPANION_WINDOW_TITLES` (`ui/protocol.py:28-30`) so interacting with Kiri's Journal never triggers `Win32WindowSense` window-switch chatter or `FullscreenGuard`.

### 5.2 Three-Zone Layout of `"Kiri's Journal"` Page
1. **Top Zone — Familiarity Tier & Desk Props Shelf (`QFrame#JournalFamiliarityCard`):**
   - Queries `MemoryStore.get_companion_stats()` (`core/memory.py:1650`) and v2 prop unlock metadata.
   - Displays current tier badge (`New Roommate` `< 7d` | `Settled In` `7–29d` | `Old Roommate` `30d+` from `compute_familiarity_tier`, `core/memory.py:315-322`), non-punitive cumulative stats (`days_active`, `sessions_completed`, `late_nights_shared`, `total_chats`), and a calm progress bar toward the next tier (**zero streak-break guilt**).
   - Displays a horizontal **Desk Props & Unlocks** row showing unlocked vs. locked visual props (`coffee`, `notebook`, `headphones`, `zzz`, `rsi_wrench`, plus tier-unlocked ambient items) with concise unlock criteria.
2. **Left/Primary Pane — Sleep-Time Episodic Diary Reader (`QScrollArea` of `DiaryEntryCard`s):**
   - Queries v2 `episodic_diary` table (from `01_SOUL_AND_IDENTITY.md`) **and** falls back cleanly to existing `memories` rows where `category = 'session_logs'` and `json_extract(metadata, '$.kind') = 'episodic_digest'` (preserving backwards compatibility with existing `memory.db` row `#7`!).
   - Each card renders: formatted date (`2026-12-12`), Kiri's diary reflection text, mood pill, provenance badge (`assistant_inferred` / `system_observed` — strictly verified non-`external_untrusted`), and a subtle `"Forget Entry"` / `"Pin Highlight"` secondary action.
3. **Right/Secondary Pane — Active `open_loops` Follow-up Cards (`QScrollArea` of `OpenLoopCard`s):**
   - Queries v2 `open_loops` table (status `open` / `snoozed`) **and** falls back to `MemoryStore.list_pending_followups()` (`core/memory.py:1584`, `pending_followup = 1`).
   - Each card shows the unresolved thread summary, origin context (e.g., `"From Focus Session"` / `"From Chat"`), age / cooldown status, and 2 clean buttons: **`Mark Resolved`** (clears `pending_followup` / sets `status='resolved'`) and **`Dismiss`** (`status='dismissed'`), emitting `memories_changed` so Kiri stops bringing up resolved items.

### 5.3 Power-User Bitemporal Inspection Preserved
All existing tabs (`All`, `Goals`, `Habits`, `Preferences`, `Running Jokes`, `Session Logs`, `Activity Log`, `Background Jobs`, `RSI Upgrades`), hybrid FTS5+vector search (`150 ms` debounce), `Show Superseded History`, `Add/Edit-Supersede/Forget/Purge`, and `Restore Deleted Memory` remain intact and share the refreshed warm-charcoal styling (`_DARK_SLATE_STYLESHEET` refreshed to `#1A1816` / `#23201D` with matching `#35302B` borders).

---

## 6. Implementation Manifest & Acceptance Criteria

| Target File | Planned v2 Changes | Verification / Gate |
| :--- | :--- | :--- |
| `scripts/process_sprites.py` | Process optional `assets/kiri/<pose>/{base,eyes_*,mouth_*}.png` + `props/*.png` into `assets/kiri/manifest.json` (and process `rsi_wrench` prop into `ui/assets/props/`) while keeping existing `ui/assets/{pose}.png` portraits primary | `--verify` passes corner alpha, halo & layer alignment checks |
| `ui/protocol.py` | Add `protocol_version: 2`, `rsi_wrench` to `VALID_PROPS`, `"Desktop Friend — Memory Viewer"` to `COMPANION_WINDOW_TITLES`, v2 payload builders (`set_inner_state`, `set_ambient_env`, `window_geometry`, `set_spatial_mode`, `activity_status`, `avatar_patted`, `avatar_spatial_event`) | `tests/test_avatar_ws.py` + new v2 schema unit tests |
| `plugins/senses/_win32.py` & `win32_window.py` | Bind `DWMWA_EXTENDED_FRAME_BOUNDS = 9`, add `get_extended_frame_bounds()`, emit `40 ms` coalesced `window_geometry` via thread-scoped `EVENT_OBJECT_LOCATIONCHANGE` | Unit tests with mock Win32 rects + multi-DPI conversion tests |
| `plugins/reactions/avatar_ws.py` | Broadcast `inner_state`, `ambient_env`, `window_geometry`, `activity_status` (chat-only), ingest `avatar_patted` & `avatar_spatial_event` | `tests/test_avatar_ws.py` + `tests/test_chat_and_copy.py` isolation check |
| `ui/overlay.py` | Option A portrait-first `QPainter` transforms + optional `assets/kiri/manifest.json` multi-layer loader (strictly using already-loaded `PySide6.{QtCore,QtGui,QtWidgets}` + stdlib `ctypes`/`math`/`time` only; zero new third-party imports), contact shadow, cached ambient tinting, adaptive 30/10/0-FPS timer, spatial perch/peek/taskbar physics, click-dodge, gravity ballistics, poke/pat recoil | `scripts/verify_phase1_resources.py` (`RSS < 60.00 MB`, `idle CPU < 1.0%`, `0 FPS` idle stop) + `tests/test_continuity_and_screen_peek.py:870-909` |
| `ui/chat_window.py` | Warm studio-apartment QSS refresh, live 44x44 mini-rig header, 5-axis mood strip, `activity_status` pill, mood-reactive card styling, Journal launcher | `tests/test_chat_and_copy.py` (100% existing + new UI tests pass) |
| `ui/memory_viewer.py` | Add `"Kiri's Journal"` tab (Familiarity & Props shelf, Episodic Diary reader, `open_loops` cards), warm theme refresh, keep all bitemporal CRUD | `tests/test_activity_log.py` + new Journal tab headless Qt tests |
