#!/usr/bin/env python3
"""Unit tests for anti-stutter TTS streaming, concurrent prefetch, and page-flip priority."""
from __future__ import annotations

import asyncio
import base64
import importlib.util
import sys
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

# Stub optional runtime-only dependencies when running in minimal CI environments
for _mod_name in ("edge_tts", "miniaudio", "serial"):
    if _mod_name not in sys.modules and importlib.util.find_spec(_mod_name) is None:
        sys.modules[_mod_name] = types.ModuleType(_mod_name)
if "PIL" not in sys.modules and importlib.util.find_spec("PIL") is None:
    _pil = types.ModuleType("PIL")
    for _sub in ("Image", "ImageDraw", "ImageFont"):
        _sm = types.ModuleType(f"PIL.{_sub}")
        _sm.Image = object  # type: ignore[attr-defined]
        _sm.FreeTypeFont = object  # type: ignore[attr-defined]
        _sm.ImageFont = object  # type: ignore[attr-defined]
        setattr(_pil, _sub, _sm)
        sys.modules[f"PIL.{_sub}"] = _sm
    sys.modules["PIL"] = _pil

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "host"))

import tts_streamer  # noqa: E402
from tts_streamer import TTSStreamer, prepare_tts_sentences  # noqa: E402
from voice_daemon import PageStore  # noqa: E402

sys.path.insert(0, str(REPO_ROOT / "vps"))
import spacelink_router  # noqa: E402


class TestTTSAndPaging(unittest.TestCase):
    def test_prepare_sentences_splits_long_first_clause(self) -> None:
        text = (
            "这是一个很长的第一句话，里面包含多个逗号分隔的说明内容，用来测试首句切分是否能更快出声。"
            "第二句可以稍微长一点，保持自然连贯的朗读节奏，不会频繁切碎。"
        )
        chunks = prepare_tts_sentences(text)
        self.assertGreaterEqual(len(chunks), 2)
        self.assertLessEqual(len(chunks[0]), 48)

    def test_concurrent_prefetch_ordered_and_retries(self) -> None:
        # Three chunks (>42 / >120 chars so prepare_tts_sentences splits into 3 chunks) whose
        # mock synth times finish out-of-order:
        # chunk 0: fails once, retries and succeeds
        # chunk 1: 0.04s
        # chunk 2: 0.02s
        # Verify strict ordered delivery [0, 1, 2], retry works, and Wi-Fi 2-line batching works.
        s0 = "第一段测试语音内容足够长以独立成段，用来验证并行预取与自动重试机制。"
        s1 = "第二段内容同样超过一百二十个字符的上限，以便切分成独立的第二块并行合成，测试在第一段重试期间第二段已经提前完成并且仍然严格按顺序发送给卡片播放，不会乱序也不会出现句间停顿，确保远端链路稳定流畅无卡顿，这一段再补充几个字确保超过一百二十字阈值。"
        s2 = "第三段最后收尾用来验证全部音频块按顺序拼接完成并正常发送结束标记。"
        chunks = prepare_tts_sentences(s0 + s1 + s2)
        self.assertEqual(len(chunks), 3, f"Expected 3 chunks, got {chunks}")

        attempts = {"s0": 0}
        marker_map = {
            chunks[0]: bytes([0x11]) * 1440,
            chunks[1]: bytes([0x22]) * 1440,
            chunks[2]: bytes([0x33]) * 1440,
        }

        async def fake_synth(text: str, voice: str, rate: str) -> bytes:
            if text == chunks[0]:
                attempts["s0"] += 1
                if attempts["s0"] == 1:
                    raise RuntimeError("transient network error")
                await asyncio.sleep(0.08)
                return marker_map[text]
            if text == chunks[1]:
                await asyncio.sleep(0.04)
                return marker_map[text]
            await asyncio.sleep(0.02)
            return marker_map[text]

        sent_payloads: list[str] = []
        done_ev = threading.Event()

        def fake_send(line: str) -> None:
            sent_payloads.append(line)
            if line == "SLV:AE":
                done_ev.set()

        tts = TTSStreamer(auto_load_local=False)
        with mock.patch.object(tts_streamer, "_synth_ulaw_async", side_effect=fake_synth):
            t0 = time.monotonic()
            tts.speak_async(s0 + s1 + s2, fake_send, tag="Wi-Fi", big_buf=True)
            self.assertTrue(done_ev.wait(timeout=4.0), "TTS stream did not finish in time")
            elapsed = time.monotonic() - t0

        self.assertEqual(attempts["s0"], 2)
        self.assertLess(elapsed, 2.5)

        # Verify wire framing: every line < 1152 (ESP32 line buffer), Wi-Fi batches up to 2 SLV:AC lines
        self.assertEqual(sent_payloads[0], "SLV:A0")
        self.assertEqual(sent_payloads[-1], "SLV:AE")
        decoded = bytearray()
        saw_batched = False
        for pkt in sent_payloads[1:-1]:
            lines = pkt.split("\n")
            if len(lines) == 2:
                saw_batched = True
            for ln in lines:
                self.assertTrue(ln.startswith("SLV:AC:"))
                self.assertLess(len(ln), 1152)
                decoded.extend(base64.b64decode(ln[7:]))
        self.assertTrue(saw_batched, "Expected 2-line batching on big_buf Wi-Fi")

        # Verify strict ordered delivery: 0x11 comes before 0x22 comes before 0x33
        i1 = decoded.find(b"\x11" * 100)
        i2 = decoded.find(b"\x22" * 100)
        i3 = decoded.find(b"\x33" * 100)
        self.assertGreaterEqual(i1, 0)
        self.assertGreater(i2, i1)
        self.assertGreater(i3, i2)

    def test_page_priority_yields_tts_and_rechunks_v6(self) -> None:
        tts = TTSStreamer(auto_load_local=False)
        store = PageStore(tts)
        store.set_tts_enabled(True, big_buf=True, source_tag="Wi-Fi")

        # Create a synthetic multi-chunk page (simulating 160-char chunks from reply_renderer)
        raw_rle = bytes(range(256)) * 10  # 2560 bytes -> ~3416 base64 chars (~22 x 160-char chunks)
        full_b64 = base64.b64encode(raw_rle).decode("ascii")
        chunks_160 = [full_b64[i : i + 160] for i in range(0, len(full_b64), 160)]
        store.reply_pages = [chunks_160, chunks_160]

        sent: list[str] = []
        send_lock = threading.Lock()

        def record_send(line: str) -> None:
            with send_lock:
                sent.append(line)

        # Stream ~4 seconds of audio so TTS is actively pacing while we flip pages
        async def fake_long_audio(text: str, voice: str, rate: str) -> bytes:
            return b"\x55" * (16000 * 4)

        with mock.patch.object(tts_streamer, "_synth_ulaw_async", side_effect=fake_long_audio):
            tts.speak_async("测试边朗读边翻页优先级。", record_send, tag="Wi-Fi", big_buf=True)
            # Wait until streaming has started
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                with send_lock:
                    if any("SLV:AC:" in s for s in sent):
                        break
                time.sleep(0.01)

            # Hold priority and push page 2 -> no SLV:AC should interleave during hold
            sent_before_page = 0
            with tts.priority_hold(drain_s=0.15):
                time.sleep(0.05)
                with send_lock:
                    sent_before_page = len(sent)
                ok = store.push_page(False, 1, 0, sender_override=record_send, tag_override="Wi-Fi")
                self.assertTrue(ok)
                time.sleep(0.05)
                with send_lock:
                    during = sent[sent_before_page:]
            tts.stop()

        self.assertEqual(len(during), 1, f"Expected single coalesced page write, got {len(during)}")
        page_lines = during[0].split("\n")
        self.assertEqual(page_lines[0], "SLV:P0:1:2")
        self.assertEqual(page_lines[-1], "SLV:PE:0")
        pc_lines = page_lines[1:-1]
        # 3416 base64 chars -> 5 chunks of <=720 chars (instead of 22 x 160)
        self.assertEqual(len(pc_lines), 5)
        for ln in pc_lines[:-1]:
            self.assertTrue(ln.startswith("SLV:PC:"))
            self.assertEqual(len(ln[7:]), 720)
            self.assertLess(len(ln), 1152)
        rejoined = "".join(ln[7:] for ln in pc_lines)
        self.assertEqual(base64.b64decode(rejoined), raw_rle)

    def test_request_page_coalesces_rapid_presses(self) -> None:
        tts = TTSStreamer(auto_load_local=False)
        store = PageStore(tts)
        store.set_tts_enabled(True, big_buf=True, source_tag="Wi-Fi")
        store.reply_pages = [["AAAA"], ["BBBB"], ["CCCC"], ["DDDD"], ["EEEE"]]

        sent_pages: list[int] = []
        first_started = threading.Event()
        release_first = threading.Event()

        def slow_sender(payload: str) -> None:
            first_line = payload.split("\n", 1)[0]
            if first_line.startswith("SLV:P0:"):
                pg = int(first_line.split(":")[2])
                sent_pages.append(pg)
                if len(sent_pages) == 1:
                    first_started.set()
                    release_first.wait(timeout=2.0)

        store.request_page(False, 0, slow_sender, "Wi-Fi")
        self.assertTrue(first_started.wait(timeout=2.0))
        # Rapidly press DOWN 4 times while page 0 is still transmitting
        store.request_page(False, 1, slow_sender, "Wi-Fi")
        store.request_page(False, 2, slow_sender, "Wi-Fi")
        store.request_page(False, 3, slow_sender, "Wi-Fi")
        store.request_page(False, 4, slow_sender, "Wi-Fi")
        release_first.set()

        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and (len(sent_pages) < 2):
            time.sleep(0.02)
        time.sleep(0.1)

        # Must only send page 0 (in flight) and page 4 (latest), skipping 1, 2, 3!
        self.assertEqual(sent_pages, [0, 4])

        # Immediate duplicate request for page 4 (e.g. user double-pressed DOWN before RTT return)
        # must be suppressed so stale copies never jump the card back later.
        store.request_page(False, 4, slow_sender, "Wi-Fi")
        time.sleep(0.15)
        self.assertEqual(sent_pages, [0, 4])

    def test_usb_active_ignores_wifi_tts_heartbeat_conflict(self) -> None:
        tts = TTSStreamer(auto_load_local=False)
        store = PageStore(tts)
        store.set_sender("USB", lambda _: None)
        store.set_tts_enabled(True, big_buf=True, source_tag="USB")
        # Another card on Wi-Fi with MUTE must not override USB card's READ ALOUD
        store.set_tts_enabled(False, big_buf=True, source_tag="Wi-Fi")
        self.assertTrue(store.tts_enabled)
        # Once USB disconnects, Wi-Fi heartbeat works normally
        store.set_sender("USB", None)
        store.set_tts_enabled(False, big_buf=True, source_tag="Wi-Fi")
        self.assertFalse(store.tts_enabled)

    def test_vps_router_qos_sheds_audio_on_page_prio_and_congestion(self) -> None:
        user = spacelink_router.UserConfig(
            user_id="alice",
            token=b"0123456789abcdef",
            backends=(spacelink_router.BackendConfig("LNX", "127.0.0.1", 18804, True),),
        )
        sess = spacelink_router.CardRouterSession(
            card_r=None,  # type: ignore[arg-type]
            card_w=None,  # type: ignore[arg-type]
            user=user,
            auth_frame=b"",
            peer="1.2.3.4:1234",
        )
        lines = [
            b"SLV:AC:AAAA\n",
            b"SLV:P0:1:3\n",
            b"SLV:PC:BBBB\n",
            b"SLV:AC:CCCC\n",
            b"SLV:PE:0\n",
            b"SLV:PING\n",
        ]
        # When congested (Send-Q > cap), SLV:AC is dropped but page & PING lines ALWAYS pass
        out = sess._filter_backend_lines(lines, card_sendq=spacelink_router.TTS_MAX_CARD_SENDQ + 1024, now=100.0)
        self.assertNotIn(b"SLV:AC:", out)
        self.assertIn(b"SLV:P0:1:3\n", out)
        self.assertIn(b"SLV:PC:BBBB\n", out)
        self.assertIn(b"SLV:PE:0\n", out)
        self.assertIn(b"SLV:PING\n", out)

        # Even when Send-Q is 0, page_prio_until sheds SLV:AC immediately after page lines
        out_prio = sess._filter_backend_lines([b"SLV:AC:DDDD\n", b"SLV:PING\n"], card_sendq=0, now=100.1)
        self.assertEqual(out_prio, b"SLV:PING\n")

        # After page_prio window expires and Send-Q is healthy, SLV:AC flows normally
        out_ok = sess._filter_backend_lines([b"SLV:AC:EEEE\n"], card_sendq=0, now=101.0)
        self.assertEqual(out_ok, b"SLV:AC:EEEE\n")

    def test_v65_8khz_remote_mode_uses_a0_8000_and_half_bitrate(self) -> None:
        called_rates: list[int] = []

        async def fake_synth_sr(text: str, voice: str, rate: str, sample_rate: int = 16000) -> bytes:
            called_rates.append(sample_rate)
            return b"\x77" * sample_rate  # 1.0s of audio at requested rate

        sent: list[str] = []
        done = threading.Event()

        def rec(line: str) -> None:
            sent.append(line)
            if line == "SLV:AE":
                done.set()

        tts = TTSStreamer(auto_load_local=False)
        with mock.patch.object(tts_streamer, "_synth_ulaw_async", side_effect=fake_synth_sr):
            tts.speak_async("测试八千赫兹省流模式。", rec, tag="Wi-Fi", big_buf=True, allow_8k=True)
            self.assertTrue(done.wait(timeout=4.0))

        self.assertEqual(called_rates, [8000])
        self.assertEqual(sent[0], "SLV:A0:8000")
        self.assertEqual(sent[-1], "SLV:AE")
        # 1.0s + 0.12s breath = 8960 bytes @ 8kHz; 540B/line * 2 lines = 1080B/write -> ~9 writes
        self.assertLessEqual(len(sent) - 2, 10)
        for pkt in sent[1:-1]:
            for ln in pkt.split("\n"):
                self.assertTrue(ln.startswith("SLV:AC:"))
                self.assertLess(len(ln), 1152)

    def test_local_tts_fast_path_and_resample(self) -> None:
        import numpy as np

        # Verify 44100 -> 8000 anti-aliased resampling + gentle loudness leveling to comfortable medium volume
        t = np.linspace(0.0, 0.5, 22050, endpoint=False, dtype=np.float32)
        quiet_sine = 0.10 * np.sin(2.0 * np.pi * 440.0 * t)
        pcm = tts_streamer._resample_float32_to_pcm16(quiet_sine, 44100, 8000, normalize_loudness=True)
        self.assertEqual(pcm.dtype, np.int16)
        self.assertAlmostEqual(pcm.size, 4000, delta=2)
        peak = int(np.max(np.abs(pcm)))
        self.assertGreater(peak, 7000)
        self.assertLess(peak, 15000)

        # Verify VPS edge page cache captures reply pages and invalidates on new reply (SLV:PE:1)
        user = spacelink_router.UserConfig(
            user_id="alice",
            token=b"0123456789abcdef",
            backends=(spacelink_router.BackendConfig("LNX", "127.0.0.1", 18804, True),),
        )
        sess = spacelink_router.CardRouterSession(
            card_r=None,  # type: ignore[arg-type]
            card_w=None,  # type: ignore[arg-type]
            user=user,
            auth_frame=b"",
            peer="1.2.3.4:1234",
        )
        sess._filter_backend_lines([b"SLV:P0:0:2\n", b"SLV:PC:AAA\n", b"SLV:PE:1\n"], card_sendq=0, now=10.0)
        sess._filter_backend_lines([b"SLV:P0:1:2\n", b"SLV:PC:BBB\n", b"SLV:PE:0\n"], card_sendq=0, now=11.0)
        self.assertIn(0, sess.reply_page_cache)
        self.assertIn(1, sess.reply_page_cache)
        self.assertEqual(sess.reply_page_cache[0], b"SLV:P0:0:2\nSLV:PC:AAA\nSLV:PE:0\n")
        # New reply (SLV:PE:1) must clear old cached page 1
        sess._filter_backend_lines([b"SLV:P0:0:1\n", b"SLV:PC:CCC\n", b"SLV:PE:1\n"], card_sendq=0, now=20.0)
        self.assertNotIn(1, sess.reply_page_cache)
        self.assertEqual(sess.reply_page_cache[0], b"SLV:P0:0:1\nSLV:PC:CCC\nSLV:PE:0\n")

        class FakeLocalTTS:
            def __init__(self) -> None:
                self.calls: list[tuple[str, int]] = []

            def synth_ulaw(self, text: str, target_sr: int) -> bytes:
                self.calls.append((text, target_sr))
                return b"\x66" * (target_sr // 2)

        fake = FakeLocalTTS()
        sent: list[str] = []
        done = threading.Event()

        def rec(line: str) -> None:
            sent.append(line)
            if line == "SLV:AE":
                done.set()

        tts = TTSStreamer(local_tts=fake)  # type: ignore[arg-type]
        tts.speak_async("首句极速开声，后面继续流畅朗读。", rec, tag="Wi-Fi", big_buf=True, allow_8k=True)
        self.assertTrue(done.wait(timeout=3.0))
        self.assertEqual(sent[0], "SLV:A0:8000")
        self.assertEqual(sent[-1], "SLV:AE")
        self.assertGreaterEqual(len(fake.calls), 1)
        self.assertTrue(all(sr == 8000 for _, sr in fake.calls))


if __name__ == "__main__":
    unittest.main()
