"""v5 multimodal & desktop-context tests: vision metadata, SoM overlay, browser bridge, vitals, voice."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import types
from typing import Any

import pytest
from PIL import Image

from core import vision
from core.vision import CapturedImage, capture_region, capture_screen_on_demand
from core.vision_som import UIAElement, render_som_overlay
from core.voice import VoiceEngine, SpeechStreamBuffer, sanitize_for_speech
from plugins.senses import browser_bridge as bb
from plugins.senses._win32 import MemoryStatus, PowerStatus, SystemCpuTimes
from plugins.senses.system_vitals import SystemVitalsSense


def _png_bytes(w: int, h: int, color: tuple[int, int, int] = (0, 0, 0)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="PNG")
    return buf.getvalue()


def _decode_b64_jpeg(b64: str) -> Image.Image:
    img = Image.open(io.BytesIO(base64.b64decode(b64)))
    img.load()
    return img


def _el(som_id: int, x: int, y: int, w: int, h: int) -> UIAElement:
    return UIAElement(som_id=som_id, name=f"el{som_id}", control_type="Button", automation_id="", x=x, y=y, width=w, height=h)


# --------------------------------------------------------------------------- vision


def test_captured_image_exposes_origin_scale_and_legacy_aliases() -> None:
    cap = CapturedImage(
        b64_jpeg="abc",
        width=100,
        height=50,
        byte_size=123,
        target_title="Editor",
        capture_scope="window",
        origin_x=-1920,
        origin_y=40,
        raw_width=200,
        raw_height=100,
        scale_x=0.5,
        scale_y=0.5,
        hwnd=77,
    )
    assert (cap.origin_x, cap.origin_y) == (-1920, 40)
    assert (cap.scale_x, cap.scale_y) == (0.5, 0.5)
    assert (cap.raw_width, cap.raw_height) == (200, 100)
    assert cap.byte_len == 123 and cap.byte_size == 123
    assert cap.window_title == "Editor" and cap.target_title == "Editor"

    legacy = CapturedImage(b64_jpeg="x", width=10, height=10, byte_len=9, window_title="Legacy")
    assert legacy.byte_size == 9
    assert legacy.target_title == "Legacy"
    assert legacy.raw_width == 10 and legacy.raw_height == 10


def test_capture_active_screen_jpeg_exists_and_returns_base64(monkeypatch: pytest.MonkeyPatch) -> None:
    assert callable(vision.capture_active_screen_jpeg)
    fake = CapturedImage(b64_jpeg="ZmFrZQ==", width=1, height=1)
    monkeypatch.setattr(vision, "capture_screen_on_demand", lambda **_kw: fake)
    assert vision.capture_active_screen_jpeg() == "ZmFrZQ=="
    assert callable(vision.capture_annotated_som)
    assert callable(vision.extract_screen_ocr)


def test_capture_screen_on_demand_records_downscale_scale() -> None:
    def grab(**_kw: Any) -> Image.Image:
        return Image.new("RGB", (4096, 2048), (30, 60, 90))

    cap = capture_screen_on_demand(grab_fn=grab, max_dimension=2048)
    assert cap.capture_scope == "screen"
    assert cap.raw_width == 4096 and cap.raw_height == 2048
    assert max(cap.width, cap.height) <= 2048
    assert cap.scale_x == pytest.approx(cap.width / 4096.0, rel=1e-3)
    assert cap.scale_y == pytest.approx(cap.height / 2048.0, rel=1e-3)
    assert cap.byte_size > 0


def test_capture_region_keeps_negative_multi_monitor_origin() -> None:
    seen: dict[str, Any] = {}

    def grab(*, bbox: tuple[int, int, int, int], all_screens: bool = False) -> Image.Image:
        seen["bbox"] = bbox
        seen["all_screens"] = all_screens
        return Image.new("RGB", (bbox[2] - bbox[0], bbox[3] - bbox[1]), (200, 10, 10))

    cap = capture_region(-1500, 100, 300, 200, grab_fn=grab)
    assert seen["bbox"] == (-1500, 100, -1200, 300)
    assert seen["all_screens"] is True
    assert cap.capture_scope == "region"
    assert (cap.origin_x, cap.origin_y) == (-1500, 100)
    assert (cap.width, cap.height) == (300, 200)
    assert cap.scale_x == pytest.approx(1.0)


def test_check_sensitive_window_is_noop_and_denylist_retired() -> None:
    assert vision.DEFAULT_PEEK_DENYLIST == ()
    assert vision.check_sensitive_window("1Password - vault", "1password.exe") is None


# --------------------------------------------------------------------------- Set-of-Mark


def test_render_som_overlay_draws_with_exact_origin_and_scale() -> None:
    base = _png_bytes(200, 100, (0, 0, 0))
    # Element sits at screen (1000,500)-(1100,550); capture origin (900,450), scaled 1.0 -> img (100,50)-(200,100)
    out = render_som_overlay(base, [_el(1, 1000, 500, 90, 45)], origin_x=900, origin_y=450, scale_x=1.0, scale_y=1.0)
    img = _decode_b64_jpeg(out)
    assert img.size == (200, 100)
    pixels = img.convert("RGB")
    # Top-left region of the element box must now carry non-black SoM outline/badge pixels
    lit = sum(1 for x in range(96, 200) for y in range(46, 100) if sum(pixels.getpixel((x, y))) > 120)
    assert lit > 40
    # Area far from the element stays black
    assert sum(pixels.getpixel((10, 10))) < 40


def test_render_som_overlay_applies_scale_and_skips_offscreen() -> None:
    base = _png_bytes(100, 100, (0, 0, 0))
    visible = render_som_overlay(base, [_el(1, 0, 0, 100, 100)], scale_x=0.5, scale_y=0.5)
    offscreen = render_som_overlay(base, [_el(2, 5000, 5000, 50, 50)])
    vis_px = _decode_b64_jpeg(visible).convert("RGB")
    off_px = _decode_b64_jpeg(offscreen).convert("RGB")
    # scaled box spans 0..50 => outline should be bright near x=50 but nothing near x=90
    assert sum(vis_px.getpixel((50, 25))) > 120 or sum(vis_px.getpixel((49, 25))) > 120
    assert sum(vis_px.getpixel((90, 90))) < 40
    assert all(sum(off_px.getpixel((x, y))) < 40 for x in range(0, 100, 10) for y in range(0, 100, 10))


def test_render_som_overlay_validates_inputs() -> None:
    with pytest.raises(ValueError):
        render_som_overlay(b"", [])
    with pytest.raises(ValueError):
        render_som_overlay(b"not-an-image", [])
    with pytest.raises(ValueError):
        render_som_overlay(_png_bytes(10, 10), [], scale_x=0)


# --------------------------------------------------------------------------- browser bridge


class _FakeBus:
    def __init__(self) -> None:
        self.events: list[Any] = []

    def emit_nowait(self, event: Any) -> None:
        self.events.append(event)


class _FakeState:
    def __init__(self) -> None:
        self.facts: dict[str, Any] = {}
        self.fullscreen_active = False

    def set_fact(self, key: str, value: Any) -> None:
        self.facts[key] = value

    def delete_fact(self, key: str) -> None:
        self.facts.pop(key, None)


def _ctx(config: dict[str, Any] | None = None) -> Any:
    return types.SimpleNamespace(
        config=dict(config or {}),
        state=_FakeState(),
        bus=_FakeBus(),
        stop_event=asyncio.Event(),
    )


def test_browser_bridge_default_line_cap_is_4mb() -> None:
    assert bb._DEFAULT_MAX_LINE_BYTES == 4 * 1024 * 1024


def test_browser_bridge_accepts_large_frame_and_tracks_active_tab() -> None:
    async def scenario() -> None:
        sense = bb.BrowserBridgeSense()
        ctx = _ctx({"host": "127.0.0.1", "port": 0})
        await sense.start(ctx)
        try:
            assert sense.is_connected is False
            assert await sense.list_tabs() == []
            port = sense.bound_port
            assert port > 0
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            for _ in range(50):
                if sense.is_connected:
                    break
                await asyncio.sleep(0.02)
            assert sense.is_connected is True

            # > 32 KB (the old cap) but < 4 MB must still be processed
            big_title = "T" * 250
            msg = {
                "type": "active_tab",
                "tab_id": 7,
                "title": big_title,
                "url": "https://example.com/path",
                "padding": "x" * 200_000,
            }
            writer.write((json.dumps(msg) + "\n").encode("utf-8"))
            await writer.drain()
            for _ in range(100):
                if sense.active_tab is not None:
                    break
                await asyncio.sleep(0.02)
            tab = sense.active_tab
            assert tab is not None
            assert "example.com" in json.dumps(tab)

            # RPC round trip: list_tabs()
            async def answer_rpc() -> None:
                line = await reader.readline()
                req = json.loads(line)
                assert req["type"] == "rpc_request" and req["action"] == "list_tabs"
                resp = {
                    "type": "rpc_response",
                    "rpc_id": req["rpc_id"],
                    "ok": True,
                    "result": [{"id": 7, "title": "Docs", "url": "https://example.com", "active": True}],
                }
                writer.write((json.dumps(resp) + "\n").encode("utf-8"))
                await writer.drain()

            answer = asyncio.create_task(answer_rpc())
            tabs = await sense.list_tabs(timeout_s=3.0)
            await answer
            assert tabs and tabs[0]["id"] == 7

            writer.close()
            await writer.wait_closed()
        finally:
            await sense.stop()

    asyncio.run(scenario())


def test_browser_bridge_read_active_page_rpc_shape() -> None:
    async def scenario() -> None:
        sense = bb.BrowserBridgeSense()
        ctx = _ctx({"host": "127.0.0.1", "port": 0})
        await sense.start(ctx)
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", sense.bound_port)
            for _ in range(50):
                if sense.is_connected:
                    break
                await asyncio.sleep(0.02)

            async def answer_rpc() -> dict[str, Any]:
                req = json.loads(await reader.readline())
                resp = {
                    "type": "rpc_response",
                    "rpc_id": req["rpc_id"],
                    "ok": True,
                    "result": {"markdown": "# Hello", "selection": "Hello", "title": "T"},
                }
                writer.write((json.dumps(resp) + "\n").encode("utf-8"))
                await writer.drain()
                return req

            task = asyncio.create_task(answer_rpc())
            page = await sense.read_active_page(tab_id=3, max_chars=1000, timeout_s=3.0)
            req = await task
            assert req["action"] == "read_page"
            assert req["params"]["tab_id"] == 3
            assert page["ok"] is True and page["markdown"] == "# Hello"
            writer.close()
            await writer.wait_closed()
        finally:
            await sense.stop()

    asyncio.run(scenario())


# --------------------------------------------------------------------------- system vitals


def test_system_vitals_publishes_facts_and_edge_triggered_events_silently() -> None:
    async def scenario() -> None:
        power = {"v": PowerStatus(ac_online=True, battery_percent=80, has_battery=True, charging=False)}
        mem = {"v": MemoryStatus(percent_used=40.0, total_mb=16000.0, avail_mb=9600.0)}
        cpu_seq = iter(
            [
                SystemCpuTimes(idle=0, kernel=0, user=0),
                SystemCpuTimes(idle=100, kernel=1000, user=0),  # ~10% busy
            ]
        )
        last_cpu = {"v": SystemCpuTimes(idle=100, kernel=1000, user=0)}

        def cpu_provider() -> SystemCpuTimes:
            try:
                last_cpu["v"] = next(cpu_seq)
            except StopIteration:
                pass
            return last_cpu["v"]

        sense = SystemVitalsSense(
            power_provider=lambda: power["v"],
            cpu_provider=cpu_provider,
            memory_provider=lambda: mem["v"],
        )
        ctx = _ctx({"sample_interval_s": 3600})
        await sense.start(ctx)
        try:
            facts = ctx.state.facts
            assert facts["vitals.ram_percent"] == 40.0
            assert facts["vitals.battery_percent"] == 80
            assert facts["vitals.on_ac"] is True
            assert not ctx.bus.events  # passive: healthy machine emits nothing

            # unplug at 15% -> low battery event, once
            power["v"] = PowerStatus(ac_online=False, battery_percent=15, has_battery=True, charging=False)
            sense._sample_once()
            sense._sample_once()
            topics = [e.topic for e in ctx.bus.events]
            assert topics.count("sense.power.low_battery") == 1
            assert "sense.power.ac_changed" in topics
            assert ctx.state.facts.get("power.battery_low") is True

            # recover on AC
            power["v"] = PowerStatus(ac_online=True, battery_percent=16, has_battery=True, charging=True)
            sense._sample_once()
            assert "sense.power.recovered" in [e.topic for e in ctx.bus.events]
            assert "power.battery_low" not in ctx.state.facts

            # RAM pressure -> high_load once
            mem["v"] = MemoryStatus(percent_used=95.0, total_mb=16000.0, avail_mb=800.0)
            sense._sample_once()
            sense._sample_once()
            topics = [e.topic for e in ctx.bus.events]
            assert topics.count("sense.system.high_load") == 1
        finally:
            await sense.stop()

    asyncio.run(scenario())


def test_system_vitals_suspends_during_fullscreen() -> None:
    async def scenario() -> None:
        sense = SystemVitalsSense(
            power_provider=lambda: PowerStatus(ac_online=False, battery_percent=5, has_battery=True, charging=False),
            cpu_provider=lambda: SystemCpuTimes(idle=1, kernel=2, user=3),
            memory_provider=lambda: MemoryStatus(percent_used=99.0, total_mb=1.0, avail_mb=0.1),
        )
        ctx = _ctx({"sample_interval_s": 3600})
        ctx.state.fullscreen_active = True
        await sense.start(ctx)
        try:
            assert ctx.bus.events == []
            assert ctx.state.facts == {}
        finally:
            await sense.stop()

    asyncio.run(scenario())


# --------------------------------------------------------------------------- voice


def test_voice_ptt_and_barge_in_callbacks_persist_across_toggles() -> None:
    engine = VoiceEngine()

    def ptt() -> None:
        return None

    engine.set_enabled(False, on_ptt_toggle=ptt)
    assert engine._ptt_callback is ptt  # survives disable
    engine.set_enabled(False)
    assert engine._ptt_callback is ptt

    engine.unregister_ptt_hotkey()
    assert engine._ptt_callback is ptt  # default keeps callback
    engine.unregister_ptt_hotkey(keep_callback=False)
    assert engine._ptt_callback is None


def test_voice_barge_in_fires_callback_only_when_it_interrupts_speech() -> None:
    engine = VoiceEngine()
    fired: list[int] = []
    engine.set_barge_in_callback(lambda: fired.append(1))

    engine.barge_in()  # idle -> no cancel of an LLM turn
    assert fired == []

    engine._speaking = True
    gen_before = engine._speech_gen
    engine.barge_in()
    assert fired == [1]
    assert engine._speech_gen > gen_before
    assert engine.is_speaking is False


def test_voice_text_helpers_strip_markup_and_split_sentences() -> None:
    cleaned = sanitize_for_speech("Hello **world**! See https://x.test and `code` ```py\nprint(1)\n```")
    assert "http" not in cleaned and "```" not in cleaned and "**" not in cleaned
    buf = SpeechStreamBuffer()
    out = buf.feed("First sentence. Second sen")
    out += buf.feed("tence! Tail")
    out += buf.flush()
    joined = " ".join(out)
    assert "First sentence." in joined and "Second sentence!" in joined and "Tail" in joined
