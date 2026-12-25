#!/usr/bin/env python3
"""Spacelink v4 Dual-Mode (USB + Wi-Fi) Voice Input + On-Card Review + AI Reply Display + Speaker TTS Daemon."""
from __future__ import annotations

import argparse
import base64
import glob
import hashlib
import hmac
import json
import os
import re
import signal
import socket
import struct
import sys
import tempfile
import threading
import time
import wave
from pathlib import Path
from typing import Callable

import numpy as np
import serial

from agent_watcher import MultiAgentWatcher
from asr_engine import ASREngine
from bg_ai import BackgroundAIRunner
from platform_io import (
    find_device_port,
    get_active_wifi_profile,
    get_local_lan_ip,
    is_ai_app_focused,
    notify_desktop,
    type_text_to_os as type_text_to_x11,
)
from reply_renderer import render_reply_pages
from tts_streamer import TTSStreamer

MAGIC = b"SLV1"
PKT_START = 0x01
PKT_AUDIO = 0x02
PKT_END = 0x03
PKT_CANCEL = 0x04
PKT_HEARTBEAT = 0x05
PKT_PAGE_REQ = 0x06
PKT_CONFIRM = 0x07
PKT_TTS_STOP = 0x08
PKT_TTS_REPLAY = 0x09
PKT_AUTH = 0x0A
PKT_NET_INFO = 0x0B
PKT_OTA_ACK = 0x0C

FLAG_AUTO_ENTER = 0x01
FLAG_REVIEW_MODE = 0x02
FLAG_TTS_ON = 0x04
FLAG_BIG_TTS_BUF = 0x08
FLAG_BG_AI = 0x10
FLAG_TTS_8K = 0x20

DEFAULT_TCP_PORT = 18765
DEFAULT_UDP_PORT = 18766
DEFAULT_OTA_CTRL_PORT = 18767

TERMINAL_CLASSES = {
    "gnome-terminal",
    "gnome-terminal-server",
    "xfce4-terminal",
    "konsole",
    "kitty",
    "alacritty",
    "wezterm",
    "org.wezfurlong.wezterm",
    "tilix",
    "terminator",
    "xterm",
    "uxterm",
    "urxvt",
    "mate-terminal",
    "lxterminal",
    "st-256color",
    "foot",
}


def crc16_ccitt(data: bytes) -> int:
    crc = 0xFFFF
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc


def load_auth_token() -> str:
    candidates = [
        Path.home() / ".config" / "spacelink-voice" / "auth_token",
        Path(__file__).resolve().parent.parent / "auth_token",
    ]
    for p in candidates:
        if p.exists():
            tok = p.read_text(encoding="utf-8").strip()
            if tok:
                return tok
    return ""


def resolve_default_model_dir() -> Path:
    models_root = Path(__file__).resolve().parent.parent / "models"
    preferred = models_root / "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17"
    if (preferred / "model.int8.onnx").exists():
        return preferred
    return models_root / "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2025-09-09"


class PageStore:
    """Stores rendered AI Reply pages, Draft Review pages, and drives speaker TTS."""

    def __init__(self, tts: TTSStreamer) -> None:
        self.lock = threading.Lock()
        self.tts = tts
        self.tts_enabled = True
        self.big_tts_buf = False
        self.tts_8k_supported = False
        self.last_reply_md: str = ""
        self.last_reply_ts: float = 0.0
        self.reply_pages: list[list[str]] = []
        self.draft_text: str = ""
        self.draft_bg_ai: bool = False
        self.draft_pages: list[list[str]] = []
        self.usb_sender: Callable[[str], None] | None = None
        self.wifi_sender: Callable[[str], None] | None = None
        self.ota_active = False
        self.ota_ack_ev = threading.Event()
        self.ota_ack_status: int = -1
        self.ota_ack_offset: int = 0
        self.ai_activity_seq: int = 0
        self._think_watchdog: threading.Timer | None = None
        # Only forward watcher AI status/replies to card when the turn started FROM the card!
        self.card_turn_armed_until: float = 0.0
        self.card_turn_active: bool = False
        self.card_turn_got_reply: bool = False
        # Latest-wins page flip coalescer so rapid button presses never snowball over congested TCP
        self._page_cond = threading.Condition()
        self._pending_page_req: tuple[bool, int, Callable[[str], None] | None, str | None] | None = None
        self._page_worker: threading.Thread | None = None
        self._last_sent_page: tuple[bool, int, float] | None = None

    def on_ota_ack(self, status: int, offset: int) -> None:
        self.ota_ack_status = status
        self.ota_ack_offset = offset
        self.ota_ack_ev.set()

    def push_ai_status(self, state: str, detail: str = "") -> None:
        if self.ota_active:
            return
        with self.lock:
            self.ai_activity_seq += 1
            if self._think_watchdog is not None:
                self._think_watchdog.cancel()
                self._think_watchdog = None
        tag, sender = self._active_sender()
        if sender is None:
            return
        clean = re.sub(r"[\r\n]+", " ", detail).strip()[:56]
        if state == "THINK":
            sender(f"SLV:AI:THINK:{clean or 'AI Thinking...'}")
        elif state == "WORK":
            sender(f"SLV:AI:WORK:{clean or 'AI Working...'}")
        else:
            sender("SLV:AI:IDLE")

    def notify_user_message_sent(self, send_line: Callable[[str], None], send_enter: bool) -> None:
        """Only arm card reply tracking & tentative THINK when the card sends to an AI app."""
        with self.lock:
            if self._think_watchdog is not None:
                self._think_watchdog.cancel()
                self._think_watchdog = None
            seq_snapshot = self.ai_activity_seq

        if not send_enter or not is_ai_app_focused():
            with self.lock:
                self.card_turn_armed_until = 0.0
                self.card_turn_active = False
                self.card_turn_got_reply = False
            send_line("SLV:AI:IDLE")
            return

        with self.lock:
            self.card_turn_armed_until = time.monotonic() + 15.0
            self.card_turn_active = False
            self.card_turn_got_reply = False
        send_line("SLV:AI:THINK:Waiting for AI...")

        def _clear_if_stale() -> None:
            with self.lock:
                if self.ai_activity_seq != seq_snapshot or self.ota_active:
                    return
                self._think_watchdog = None
                if not self.card_turn_active:
                    self.card_turn_armed_until = 0.0
            send_line("SLV:AI:IDLE")

        t = threading.Timer(12.0, _clear_if_stale)
        t.daemon = True
        with self.lock:
            self._think_watchdog = t
        t.start()

    def handle_watcher_events(
        self,
        new_replies: list[tuple[str, str]],
        status_push: tuple[str, str] | None,
    ) -> None:
        """Forward MultiAgentWatcher events ONLY if a card-initiated AI turn is armed/active."""
        now = time.monotonic()
        with self.lock:
            allowed = self.card_turn_active or (now <= self.card_turn_armed_until)
            if not allowed:
                return
            if status_push is not None:
                st = status_push[0]
                if st in ("THINK", "WORK"):
                    self.card_turn_active = True
                    self.card_turn_armed_until = max(self.card_turn_armed_until, now + 180.0)
            if new_replies:
                self.card_turn_got_reply = True
                # Keep brief grace for multi-part final replies, then auto-disarm
                self.card_turn_armed_until = max(self.card_turn_armed_until, now + 4.0)
            should_disarm = (
                status_push is not None
                and status_push[0] == "IDLE"
                and self.card_turn_got_reply
            )
            if should_disarm:
                self.card_turn_active = False
                self.card_turn_armed_until = 0.0
                self.card_turn_got_reply = False

        if status_push is not None:
            self.push_ai_status(status_push[0], status_push[1])
        for kind, text in new_replies:
            print(f"[WATCH][{kind}] Card-triggered reply ({len(text)} chars)", flush=True)
            self.update_reply(text)

    def set_tts_enabled(
        self,
        enabled: bool,
        big_buf: bool | None = None,
        source_tag: str | None = None,
        tts_8k: bool | None = None,
    ) -> None:
        with self.lock:
            # When USB is actively connected, ignore heartbeats from another card on Wi-Fi
            # so two devices never fight over the global MUTE / READ ALOUD switch.
            if source_tag == "Wi-Fi" and self.usb_sender is not None:
                return
            changed = (self.tts_enabled != enabled)
            self.tts_enabled = enabled
            if big_buf is not None:
                self.big_tts_buf = big_buf
            if tts_8k is not None:
                self.tts_8k_supported = tts_8k
        if changed:
            print(f"[TTS] Device switch -> {'READ ALOUD' if enabled else 'MUTE'}", flush=True)
        if not enabled:
            self.tts.stop()

    def set_sender(
        self,
        source_tag: str,
        sender: Callable[[str], None] | None,
        expected: Callable[[str], None] | None = None,
    ) -> None:
        with self.lock:
            if source_tag == "USB":
                if sender is None and expected is not None and self.usb_sender is not expected:
                    return
                self.usb_sender = sender
            else:
                if sender is None and expected is not None and self.wifi_sender is not expected:
                    return
                self.wifi_sender = sender

    def _active_sender(self) -> tuple[str, Callable[[str], None]] | tuple[None, None]:
        with self.lock:
            if self.usb_sender is not None:
                return ("USB", self.usb_sender)
            if self.wifi_sender is not None:
                return ("Wi-Fi", self.wifi_sender)
            return (None, None)

    def request_page(
        self,
        is_review: bool,
        page_idx: int,
        sender_override: Callable[[str], None] | None = None,
        tag_override: str | None = None,
    ) -> None:
        """Coalesced latest-wins page-flip dispatcher with immediate TTS priority yield."""
        # Yield TTS immediately so no more SLV:AC frames queue ahead of this page
        self.tts.pause_for_priority(0.30)
        with self._page_cond:
            self._pending_page_req = (is_review, page_idx, sender_override, tag_override)
            if self._page_worker is None or not self._page_worker.is_alive():
                self._page_worker = threading.Thread(target=self._page_worker_loop, daemon=True)
                self._page_worker.start()
            self._page_cond.notify()

    def _page_worker_loop(self) -> None:
        while True:
            with self._page_cond:
                while self._pending_page_req is None:
                    self._page_cond.wait(timeout=5.0)
                req = self._pending_page_req
                self._pending_page_req = None
            is_review, page_idx, sender_override, tag_override = req
            # Suppress stale duplicate page requests sent while the previous identical page
            # was still crossing a high-RTT VPS link (prevents screen jumping back to an older page!).
            with self.lock:
                prev = self._last_sent_page
            if prev is not None and prev[0] == is_review and prev[1] == page_idx and (time.monotonic() - prev[2]) < 1.2:
                continue
            try:
                self.push_page(
                    is_review=is_review,
                    page_idx=page_idx,
                    commit_kind=0,
                    sender_override=sender_override,
                    tag_override=tag_override,
                )
            except Exception as exc:
                print(f"[PAGE] Push error: {exc}", flush=True)

    def push_page(
        self,
        is_review: bool,
        page_idx: int,
        commit_kind: int,
        sender_override: Callable[[str], None] | None = None,
        tag_override: str | None = None,
    ) -> bool:
        with self.lock:
            pages = self.draft_pages if is_review else self.reply_pages
            if not pages:
                return False
            page_idx = max(0, min(page_idx, len(pages) - 1))
            chunks = list(pages[page_idx])
            total = len(pages)
            big_buf = self.big_tts_buf

        if sender_override is not None:
            tag, sender = (tag_override or "REQ"), sender_override
        else:
            tag, sender = self._active_sender()
        if sender is None:
            return False

        drain_s = 0.02 if tag == "USB" else 0.35
        with self.tts.priority_hold(drain_s=drain_s):
            if tag == "USB":
                sender(f"SLV:P0:{page_idx}:{total}")
                for chunk in chunks:
                    sender(f"SLV:PC:{chunk}")
                    time.sleep(0.002)
                sender(f"SLV:PE:{commit_kind}")
            else:
                # Re-chunk Base64 into 720-char lines for v6.0+ firmware (line[1152]),
                # cutting ~60 SLV:PC lines down to ~13 and shrinking wire overhead + mutex ops.
                if big_buf:
                    full_b64 = "".join(chunks)
                    wire_chunks = [full_b64[i : i + 720] for i in range(0, len(full_b64), 720)]
                else:
                    wire_chunks = chunks
                # Coalesce the full page into a single TCP write to avoid dozens of small
                # TCP_NODELAY packets stalling on high-RTT VPS / high-DTIM Wi-Fi links.
                lines = [f"SLV:P0:{page_idx}:{total}"]
                lines.extend(f"SLV:PC:{chunk}" for chunk in wire_chunks)
                lines.append(f"SLV:PE:{commit_kind}")
                sender("\n".join(lines))
                chunks = wire_chunks
        with self.lock:
            self._last_sent_page = (is_review, page_idx, time.monotonic())
        label = "REVIEW" if is_review else "REPLY"
        print(f"[{label}->{tag}] Sent page {page_idx + 1}/{total} ({len(chunks)} chunks, kind={commit_kind})", flush=True)
        return True

    def set_draft(self, text: str, sender: Callable[[str], None], tag: str, bg_ai: bool = False) -> None:
        self.tts.stop()
        header = "【发给后台 AI】" if bg_ai else "【确认发送】"
        pages = render_reply_pages(f"{header}\n\n{text}", font_size=18, max_pages=6)
        with self.lock:
            self.draft_text = text
            self.draft_bg_ai = bg_ai
            self.draft_pages = pages
            self._last_sent_page = None
        notify_desktop("Spacelink 后台AI待审核 (按OK发送)" if bg_ai else "Spacelink 待审核 (按OK发送)", text)
        self.push_page(is_review=True, page_idx=0, commit_kind=2, sender_override=sender, tag_override=tag)

    def pop_draft(self) -> tuple[str, bool]:
        with self.lock:
            text = self.draft_text
            bg_ai = self.draft_bg_ai
            self.draft_text = ""
            self.draft_bg_ai = False
            self.draft_pages = []
            return text, bg_ai

    def replay_tts(self, sender: Callable[[str], None], tag: str) -> None:
        with self.lock:
            md = self.last_reply_md
            enabled = self.tts_enabled
            big_buf = self.big_tts_buf
            allow_8k = self.tts_8k_supported
        if enabled and md:
            self.tts.speak_async(md, sender, tag, big_buf=big_buf, allow_8k=allow_8k)

    def update_reply(self, markdown_text: str) -> None:
        if self.ota_active:
            return
        now = time.monotonic()
        with self.lock:
            if (
                markdown_text.strip()
                and markdown_text.strip() == self.last_reply_md.strip()
                and (now - self.last_reply_ts) < 30.0
            ):
                return
            self.last_reply_md = markdown_text
            self.last_reply_ts = now
            self.ai_activity_seq += 1
            if self._think_watchdog is not None:
                self._think_watchdog.cancel()
                self._think_watchdog = None
        self.tts.stop()
        t0 = time.monotonic()
        pages = render_reply_pages(markdown_text, font_size=17, max_pages=12)
        dt = time.monotonic() - t0
        with self.lock:
            self.reply_pages = pages
            self._last_sent_page = None
            speak_now = self.tts_enabled
            big_buf = self.big_tts_buf
            allow_8k = self.tts_8k_supported
        print(f"[REPLY] Rendered {len(pages)} page(s) in {dt:.2f}s ({len(markdown_text)} chars)", flush=True)
        tag, sender = self._active_sender()
        if sender is None or tag is None:
            return
        self.push_page(is_review=False, page_idx=0, commit_kind=1, sender_override=sender, tag_override=tag)
        if speak_now:
            self.tts.speak_async(markdown_text, sender, tag, big_buf=big_buf, allow_8k=allow_8k)


def extract_latest_reply(transcript_path: Path) -> tuple[int, str] | None:
    try:
        lines = transcript_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None

    for line_no in range(len(lines) - 1, -1, -1):
        line = lines[line_no].strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if obj.get("type") != "PLANNER_RESPONSE" or obj.get("status") != "DONE":
            continue
        content = obj.get("content", "")
        if not isinstance(content, str) or not content.strip():
            continue
        step_idx = int(obj.get("step_index", line_no))
        if "content" in (obj.get("truncated_fields") or []):
            full_path = transcript_path.with_name("transcript_full.jsonl")
            if full_path.exists():
                try:
                    full_lines = full_path.read_text(encoding="utf-8", errors="replace").splitlines()
                    if line_no < len(full_lines):
                        full_obj = json.loads(full_lines[line_no])
                        full_content = full_obj.get("content", "")
                        if isinstance(full_content, str) and full_content.strip():
                            content = full_content
                except Exception:
                    pass
        return (step_idx, content)
    return None


def extract_ai_activity(transcript_path: Path) -> tuple[str, str]:
    """Inspect latest transcript entry to report live AI state: THINK / WORK / IDLE."""
    try:
        st = transcript_path.stat()
        if (time.time() - st.st_mtime) > 180.0:
            return ("IDLE", "")
        lines = transcript_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ("IDLE", "")

    for ln in reversed(lines):
        ln = ln.strip()
        if not ln:
            continue
        try:
            obj = json.loads(ln)
        except json.JSONDecodeError:
            continue
        t = obj.get("type", "")
        status = obj.get("status", "")
        if t == "USER_INPUT":
            return ("THINK", "AI Thinking...")
        if t == "GENERIC":
            return ("THINK", "AI Analyzing...")
        if t == "PLANNER_RESPONSE":
            tcs = obj.get("tool_calls") or []
            if tcs:
                names = [str(c.get("name", "")) for c in tcs if isinstance(c, dict)]
                # Check if update_focus gave a nice concise ASCII summary
                for c in tcs:
                    if isinstance(c, dict) and c.get("name") == "update_focus":
                        args = c.get("args") or {}
                        foc = str(args.get("focus", "")).strip('" ')
                        if foc and all(32 <= ord(ch) < 127 for ch in foc):
                            return ("WORK", foc[:48])
                if any(n == "run_command" for n in names):
                    return ("WORK", "Running command...")
                if any(n in ("edit_file", "write_file") for n in names):
                    return ("WORK", "Editing code...")
                if any(n == "read_file" for n in names):
                    return ("WORK", "Reading files...")
                if any(n == "search_web" for n in names):
                    return ("WORK", "Searching web...")
                if any(n in ("invoke_subagent", "send_message") for n in names):
                    return ("WORK", "Running agent...")
                return ("WORK", "AI Working...")
            if status == "DONE":
                return ("IDLE", "")
            return ("THINK", "AI Thinking...")
        return ("THINK", "AI Working...")
    return ("IDLE", "")


def find_latest_transcripts(brain_roots: list[Path]) -> list[Path]:
    found: list[tuple[float, Path]] = []
    for root in brain_roots:
        if not root.is_dir():
            continue
        for p in root.glob("*/.system_generated/logs/transcript.jsonl"):
            try:
                found.append((p.stat().st_mtime, p))
            except OSError:
                continue
    found.sort(key=lambda item: item[0], reverse=True)
    return [p for _, p in found[:3]]


class SLVSession:
    def __init__(
        self,
        source_tag: str,
        asr_engine: ASREngine,
        asr_lock: threading.Lock,
        page_store: PageStore,
        send_line: Callable[[str], None],
        force_auto_enter: bool,
        dry_run: bool,
        save_wav: Path | None,
        bg_ai: BackgroundAIRunner | None = None,
        expected_token: str = "",
    ) -> None:
        self.source_tag = source_tag
        self.asr_engine = asr_engine
        self.asr_lock = asr_lock
        self.page_store = page_store
        self.send_line = send_line
        self.force_auto_enter = force_auto_enter
        self.dry_run = dry_run
        self.save_wav = save_wav
        self.bg_ai = bg_ai
        self.expected_token = expected_token
        self.authenticated = (source_tag == "USB") or (not expected_token)
        self.rx_buf = bytearray()
        self.recording = False
        self.pcm_chunks: list[bytes] = []
        self.sample_rate = 16000
        self.auto_enter = False
        self.review_mode = True
        self.bg_ai_mode = False

    def feed(self, data: bytes) -> None:
        self.rx_buf.extend(data)
        buf = self.rx_buf
        while True:
            idx = buf.find(MAGIC)
            if idx < 0:
                if len(buf) > 3:
                    del buf[:-3]
                return
            if idx > 0:
                del buf[:idx]
            if len(buf) < 7:
                return
            ptype = buf[4]
            plen = buf[5] | (buf[6] << 8)
            if plen > 2048:
                del buf[:1]
                continue
            total = 4 + 1 + 2 + plen + 2
            if len(buf) < total:
                return
            body = bytes(buf[4 : 7 + plen])
            rx_crc = buf[7 + plen] | (buf[8 + plen] << 8)
            if rx_crc != crc16_ccitt(body):
                del buf[:1]
                continue
            payload = bytes(buf[7 : 7 + plen])
            del buf[:total]
            self.handle_packet(ptype, payload)

    def handle_packet(self, ptype: int, payload: bytes) -> None:
        if ptype == PKT_AUTH:
            token = payload.decode("ascii", errors="ignore").strip()
            if self.expected_token and hmac.compare_digest(token, self.expected_token):
                self.authenticated = True
                print(f"[{self.source_tag}][AUTH] Verified!", flush=True)
                self.send_line("SLV:PING")
            else:
                print(f"[{self.source_tag}][AUTH] Rejected invalid token!", flush=True)
            return

        if not self.authenticated:
            return

        if ptype == PKT_HEARTBEAT:
            if len(payload) >= 1:
                self.page_store.set_tts_enabled(
                    bool(payload[0] & FLAG_TTS_ON),
                    big_buf=bool(payload[0] & FLAG_BIG_TTS_BUF),
                    source_tag=self.source_tag,
                    tts_8k=bool(payload[0] & FLAG_TTS_8K),
                )
            self.send_line("SLV:PING")
            return

        if ptype == PKT_TTS_STOP:
            self.page_store.tts.stop()
            print(f"[{self.source_tag}][TTS] Interrupted by device", flush=True)
            return

        if ptype == PKT_TTS_REPLAY:
            self.page_store.set_tts_enabled(True, source_tag=self.source_tag)
            self.page_store.replay_tts(self.send_line, self.source_tag)
            return

        if ptype == PKT_PAGE_REQ:
            target = payload[0] if len(payload) >= 1 else 0
            is_review = bool(payload[1]) if len(payload) >= 2 else False
            self.page_store.request_page(is_review, target, self.send_line, self.source_tag)
            return

        if ptype == PKT_CONFIRM:
            action = payload[0] if len(payload) >= 1 else 0
            draft, is_bg_ai = self.page_store.pop_draft()
            if action == 0:
                print(f"[{self.source_tag}][REVIEW] Draft discarded", flush=True)
                return
            if not draft:
                self.send_line("SLV:ERR:No draft")
                return
            if is_bg_ai and self.bg_ai is not None:
                print(f"[{self.source_tag}][BG-AI] Confirmed! Sending ({len(draft)}ch): {draft!r}", flush=True)
                self.bg_ai.submit(draft, self.send_line, self.page_store, source_tag=self.source_tag)
                return
            send_enter = (action == 1)
            print(f"[{self.source_tag}][REVIEW] Confirmed! Sending ({len(draft)}ch, enter={send_enter}): {draft!r}", flush=True)
            threading.Thread(
                target=self._send_confirmed,
                args=(draft, send_enter),
                daemon=True,
            ).start()
            return

        if ptype == PKT_START:
            self.page_store.tts.stop()
            flags = payload[0] if len(payload) >= 1 else 0
            sr = struct.unpack_from("<I", payload, 1)[0] if len(payload) >= 5 else 16000
            self.auto_enter = bool(flags & FLAG_AUTO_ENTER) or self.force_auto_enter
            self.review_mode = bool(flags & FLAG_REVIEW_MODE)
            self.bg_ai_mode = bool(flags & FLAG_BG_AI)
            self.page_store.set_tts_enabled(
                bool(flags & FLAG_TTS_ON),
                big_buf=bool(flags & FLAG_BIG_TTS_BUF),
                source_tag=self.source_tag,
                tts_8k=bool(flags & FLAG_TTS_8K),
            )
            self.sample_rate = sr if 8000 <= sr <= 48000 else 16000
            self.pcm_chunks = []
            self.recording = True
            print(
                f"[{self.source_tag}] REC started (sr={self.sample_rate}, review={self.review_mode}, enter={self.auto_enter}, bg_ai={self.bg_ai_mode})",
                flush=True,
            )
            return

        if ptype == PKT_AUDIO:
            if self.recording:
                self.pcm_chunks.append(payload)
            return

        if ptype == PKT_CANCEL:
            self.recording = False
            self.pcm_chunks = []
            print(f"[{self.source_tag}] REC canceled", flush=True)
            return

        if ptype == PKT_NET_INFO:
            info = payload.decode("utf-8", errors="replace")
            print(f"[{self.source_tag}][NET] {info}", flush=True)
            return

        if ptype == PKT_OTA_ACK:
            if len(payload) >= 5:
                st = payload[0]
                off = struct.unpack_from("<I", payload, 1)[0]
                self.page_store.on_ota_ack(st, off)
            return

        if ptype == PKT_END:
            flags = payload[0] if len(payload) >= 1 else 0
            expected_frames = struct.unpack_from("<I", payload, 1)[0] if len(payload) >= 5 else 0
            self.auto_enter = bool(flags & FLAG_AUTO_ENTER) or self.force_auto_enter
            self.review_mode = bool(flags & FLAG_REVIEW_MODE)
            self.bg_ai_mode = bool(flags & FLAG_BG_AI)
            self.page_store.set_tts_enabled(
                bool(flags & FLAG_TTS_ON),
                big_buf=bool(flags & FLAG_BIG_TTS_BUF),
                source_tag=self.source_tag,
                tts_8k=bool(flags & FLAG_TTS_8K),
            )
            pcm = b"".join(self.pcm_chunks)
            got_frames = len(self.pcm_chunks)
            self.recording = False
            self.pcm_chunks = []

            dur_s = len(pcm) / (2.0 * self.sample_rate)
            print(
                f"[{self.source_tag}] REC stopped: {dur_s:.2f}s ({got_frames}/{expected_frames} frames)",
                flush=True,
            )

            if dur_s < 0.25:
                self.send_line("SLV:ERR:Too short")
                return

            if self.save_wav:
                try:
                    with wave.open(str(self.save_wav), "wb") as wf:
                        wf.setnchannels(1)
                        wf.setsampwidth(2)
                        wf.setframerate(self.sample_rate)
                        wf.writeframes(pcm)
                except Exception as exc:
                    print(f"[WAV] Save failed: {exc}", flush=True)

            self.send_line("SLV:ASR")
            threading.Thread(
                target=self._transcribe_and_dispatch,
                args=(pcm, self.sample_rate, self.review_mode, self.auto_enter, self.bg_ai_mode),
                daemon=True,
            ).start()

    def _send_confirmed(self, text: str, send_enter: bool) -> None:
        try:
            type_text_to_x11(text, source_tag=self.source_tag, auto_enter=send_enter, dry_run=self.dry_run)
            self.send_line(f"SLV:OK:{len(text)}ch")
            self.page_store.notify_user_message_sent(self.send_line, send_enter)
        except Exception as exc:
            print(f"[{self.source_tag}][ERR] Confirmed send failed: {exc}", flush=True)
            self.send_line("SLV:ERR:Send fail")

    def _transcribe_and_dispatch(
        self, pcm: bytes, sample_rate: int, review_mode: bool, auto_enter: bool, bg_ai_mode: bool = False
    ) -> None:
        try:
            with self.asr_lock:
                res = self.asr_engine.transcribe(pcm, sample_rate=sample_rate)
            text = res.text
            print(
                f"[{self.source_tag}][ASR] ({res.elapsed_s:.2f}s, {res.engine}, lang={res.lang}({res.lang_prob:.2f}), "
                f"peak={res.raw_peak:.2f}->{res.norm_peak:.2f}, review={review_mode}, bg_ai={bg_ai_mode}) -> {text!r}",
                flush=True,
            )

            if not text:
                self.send_line("SLV:ERR:No speech")
                return

            if review_mode:
                self.page_store.set_draft(text, self.send_line, self.source_tag, bg_ai=bg_ai_mode)
            elif bg_ai_mode and self.bg_ai is not None:
                self.bg_ai.submit(text, self.send_line, self.page_store, source_tag=self.source_tag)
            else:
                type_text_to_x11(text, source_tag=self.source_tag, auto_enter=auto_enter, dry_run=self.dry_run)
                self.send_line(f"SLV:OK:{len(text)}ch")
                self.page_store.notify_user_message_sent(self.send_line, auto_enter)
        except Exception as exc:
            print(f"[{self.source_tag}][ERR] Transcribe/dispatch failed: {exc}", flush=True)
            self.send_line("SLV:ERR:Host error")


class DualModeVoiceDaemon:
    def __init__(
        self,
        asr_engine: ASREngine,
        explicit_port: str | None,
        tcp_port: int,
        udp_port: int,
        force_auto_enter: bool,
        dry_run: bool,
        save_wav: Path | None,
        bg_ai_engine: str = "auto",
        sync_auth_usb: bool = False,
    ) -> None:
        self.asr_engine = asr_engine
        self.explicit_port = explicit_port
        self.tcp_port = tcp_port
        self.udp_port = udp_port
        self.force_auto_enter = force_auto_enter
        self.dry_run = dry_run
        self.save_wav = save_wav
        self.sync_auth_usb = sync_auth_usb
        self.asr_lock = threading.Lock()
        self.auth_token = load_auth_token()
        self.tts = TTSStreamer()
        self.page_store = PageStore(self.tts)
        self.bg_ai = BackgroundAIRunner(preferred=bg_ai_engine)
        self.running = True

    def usb_loop(self) -> None:
        while self.running:
            port = find_device_port(self.explicit_port)
            if not port:
                time.sleep(0.5)
                continue
            ser: serial.Serial | None = None
            send_usb: Callable[[str], None] | None = None
            tx_lock = threading.Lock()
            try:
                ser = serial.Serial(port=None, baudrate=115200, timeout=0.05, write_timeout=0.5)
                ser.dtr = False
                ser.rts = False
                ser.port = port
                ser.open()

                def send_usb(line: str) -> None:
                    with tx_lock:
                        try:
                            if ser and ser.is_open:
                                ser.write((line + "\n").encode("utf-8", errors="ignore"))
                                ser.flush()
                        except Exception:
                            pass

                self.page_store.set_sender("USB", send_usb)
                session = SLVSession(
                    "USB",
                    self.asr_engine,
                    self.asr_lock,
                    self.page_store,
                    send_usb,
                    self.force_auto_enter,
                    self.dry_run,
                    self.save_wav,
                    bg_ai=self.bg_ai,
                )
                print(f"[USB] Connected to {port}", flush=True)
                send_usb("SLV:PING")
                last_ping = time.monotonic()
                connected_at = last_ping
                last_wifi_check = 0.0
                last_wifi_sig = ""
                net_probe_at = 0.0

                while self.running and ser.is_open:
                    data = ser.read(4096)
                    if data:
                        session.feed(data)
                    now = time.monotonic()
                    if not session.recording and not self.page_store.ota_active and (now - last_ping) >= 2.0:
                        send_usb("SLV:PING")
                        last_ping = now
                    # Automatic Plug-to-Share Wi-Fi: sync laptop's active Wi-Fi on plug-in & on network switch
                    if not session.recording and not self.page_store.ota_active and (now - connected_at) >= 1.2 and (now - last_wifi_check) >= 5.0:
                        last_wifi_check = now
                        new_sig = self._auto_sync_wifi(send_usb, last_wifi_sig)
                        if new_sig and new_sig != last_wifi_sig:
                            last_wifi_sig = new_sig
                            net_probe_at = now + 10.0
                    if net_probe_at > 0 and now >= net_probe_at and not session.recording:
                        net_probe_at = 0.0
                        send_usb("SLV:NET?")
            except (serial.SerialException, OSError) as exc:
                print(f"[USB] Disconnected ({exc}); waiting...", flush=True)
                time.sleep(1.0)
            finally:
                if send_usb is not None:
                    self.page_store.set_sender("USB", None, expected=send_usb)
                if ser:
                    try:
                        ser.close()
                    except Exception:
                        pass

    def _auto_sync_wifi(self, send_usb: Callable[[str], None], prev_sig: str) -> str:
        """Share laptop's currently active Wi-Fi (PSK/Open or 802.1X Enterprise) to card over USB.
        Never prints or logs passwords or tokens.
        """
        try:
            prof = get_active_wifi_profile()
            lan_ip = get_local_lan_ip()
            if not prof or not prof.get("ssid"):
                return prev_sig
            raw_key = "|".join([
                prof.get("type", ""),
                prof.get("ssid", ""),
                prof.get("identity", ""),
                prof.get("password", ""),
                prof.get("method", ""),
                lan_ip,
                self.auth_token if self.sync_auth_usb else "",
            ])
            sig = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
            if sig == prev_sig:
                return prev_sig

            if lan_ip:
                send_usb(f"SLV:HOST:{lan_ip}")
                time.sleep(0.04)
            # Multi-user safety: do NOT silently overwrite a plugged-in card's auth_token
            # unless explicitly enabled via --sync-auth-usb (use provision_remote.py to pair).
            if self.sync_auth_usb and self.auth_token:
                send_usb(f"SLV:AUTH:{self.auth_token}")
                time.sleep(0.04)

            if prof.get("type") == "eap" and prof.get("identity") and prof.get("password"):
                send_usb(f"SLV:EAP:{prof['ssid']}\t{prof['identity']}\t{prof['password']}\t{prof.get('method', '0')}")
                print(f"[USB][WIFI-SYNC] Auto-shared Enterprise Wi-Fi {prof['ssid']!r} (host={lan_ip or '-'})", flush=True)
            elif prof.get("type") == "psk":
                send_usb(f"SLV:AUTOWIFI:{prof['ssid']}\t{prof.get('password', '')}")
                print(f"[USB][WIFI-SYNC] Auto-shared Wi-Fi {prof['ssid']!r} (host={lan_ip or '-'})", flush=True)
            return sig
        except Exception as exc:
            print(f"[USB][WIFI-SYNC] Skipped ({exc})", flush=True)
            return prev_sig

    def udp_discovery_loop(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("0.0.0.0", self.udp_port))
        sock.settimeout(1.0)
        reply = f"SLV1_HOST:{self.tcp_port}".encode("ascii")
        print(f"[Wi-Fi] UDP discovery listening on :{self.udp_port}", flush=True)
        try:
            while self.running:
                try:
                    data, addr = sock.recvfrom(128)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if data.strip() == b"SLV1_DISCOVER":
                    try:
                        sock.sendto(reply, addr)
                    except OSError:
                        pass
        finally:
            sock.close()

    def _handle_tcp_client(self, conn: socket.socket, addr: tuple[str, int]) -> None:
        peer = f"{addr[0]}:{addr[1]}"
        print(f"[Wi-Fi] Client connected: {peer}", flush=True)
        tx_lock = threading.Lock()
        conn.settimeout(0.2)
        try:
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            if hasattr(socket, "TCP_KEEPIDLE"):
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 15)
            elif hasattr(socket, "TCP_KEEPALIVE"):
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPALIVE, 15)
            if hasattr(socket, "TCP_KEEPINTVL"):
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 5)
            if hasattr(socket, "TCP_KEEPCNT"):
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 3)
        except OSError:
            pass

        def send_tcp(line: str) -> None:
            with tx_lock:
                try:
                    payload = line if line.endswith("\n") else (line + "\n")
                    conn.sendall(payload.encode("ascii", errors="ignore"))
                except OSError:
                    pass

        session = SLVSession(
            "Wi-Fi",
            self.asr_engine,
            self.asr_lock,
            self.page_store,
            send_tcp,
            self.force_auto_enter,
            self.dry_run,
            self.save_wav,
            bg_ai=self.bg_ai,
            expected_token=self.auth_token,
        )
        connected_at = time.monotonic()
        registered = False
        last_ping = time.monotonic()

        try:
            while self.running:
                if session.authenticated and not registered:
                    self.page_store.set_sender("Wi-Fi", send_tcp)
                    send_tcp("SLV:PING")
                    last_ping = time.monotonic()
                    registered = True
                elif not session.authenticated and (time.monotonic() - connected_at) > 4.0:
                    print(f"[Wi-Fi] Closing unauthenticated client: {peer}", flush=True)
                    break
                try:
                    data = conn.recv(4096)
                except socket.timeout:
                    data = None
                if data is not None:
                    if not data:
                        break
                    session.feed(data)
                # Always keep heartbeats flowing (even during long speeches / continuous RX)
                # so the VPS router's 15s backend freeze detector never drops an active turn.
                now = time.monotonic()
                if session.authenticated and not self.page_store.ota_active and (now - last_ping) >= 2.5:
                    send_tcp("SLV:PING")
                    last_ping = now
        except OSError as exc:
            print(f"[Wi-Fi] Client {peer} error: {exc}", flush=True)
        finally:
            if registered:
                self.page_store.set_sender("Wi-Fi", None, expected=send_tcp)
            print(f"[Wi-Fi] Client disconnected: {peer}", flush=True)
            try:
                conn.close()
            except OSError:
                pass

    def tcp_server_loop(self) -> None:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("0.0.0.0", self.tcp_port))
        srv.listen(4)
        srv.settimeout(1.0)
        print(f"[Wi-Fi] TCP server listening on :{self.tcp_port}", flush=True)
        try:
            while self.running:
                try:
                    conn, addr = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                threading.Thread(target=self._handle_tcp_client, args=(conn, addr), daemon=True).start()
        finally:
            srv.close()

    def ota_control_loop(self) -> None:
        """Localhost-only control socket (127.0.0.1:18767) for wireless/USB OTA firmware pushes."""
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            srv.bind(("127.0.0.1", DEFAULT_OTA_CTRL_PORT))
            srv.listen(2)
            srv.settimeout(1.0)
        except OSError as exc:
            print(f"[OTA] Control server failed on :{DEFAULT_OTA_CTRL_PORT}: {exc}", flush=True)
            srv.close()
            return
        print(f"[OTA] Local control server listening on 127.0.0.1:{DEFAULT_OTA_CTRL_PORT}", flush=True)
        try:
            while self.running:
                try:
                    conn, _addr = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                with conn:
                    self._handle_ota_request(conn)
        finally:
            srv.close()

    def _handle_ota_request(self, conn: socket.socket) -> None:
        def report(msg: str) -> None:
            print(msg, flush=True)
            try:
                conn.sendall((msg + "\n").encode("utf-8"))
            except OSError:
                pass

        try:
            conn.settimeout(5.0)
            req_raw = conn.recv(2048).decode("utf-8", errors="replace").strip()
            req = json.loads(req_raw)
        except Exception as exc:
            report(f"ERR bad request: {exc}")
            return

        bin_path = Path(req.get("path", ""))
        prefer = str(req.get("prefer", "auto"))
        if not bin_path.is_file():
            report(f"ERR firmware not found: {bin_path}")
            return

        data = bin_path.read_bytes()
        total = len(data)
        sha = hashlib.sha256(data).hexdigest()

        with self.page_store.lock:
            if prefer == "wifi":
                tag, sender = ("Wi-Fi", self.page_store.wifi_sender) if self.page_store.wifi_sender else (None, None)
            elif prefer == "usb":
                tag, sender = ("USB", self.page_store.usb_sender) if self.page_store.usb_sender else (None, None)
            else:
                if self.page_store.wifi_sender is not None:
                    tag, sender = ("Wi-Fi", self.page_store.wifi_sender)
                elif self.page_store.usb_sender is not None:
                    tag, sender = ("USB", self.page_store.usb_sender)
                else:
                    tag, sender = (None, None)

        if sender is None or tag is None:
            report("ERR no Spacelink card connected (neither Wi-Fi/VPS nor USB)")
            return

        self.page_store.tts.stop()
        self.page_store.ota_active = True
        try:
            report(f"[OTA->{tag}] Starting update: {bin_path.name} ({total} bytes, sha256={sha[:12]}...)")
            self.page_store.ota_ack_ev.clear()
            sender(f"SLV:O0:{total}:{sha}")
            if not self.page_store.ota_ack_ev.wait(timeout=8.0) or self.page_store.ota_ack_status != 0:
                report(f"ERR OTA start rejected (status={self.page_store.ota_ack_status})")
                return

            chunk_size = 768
            window_chunks = 32  # 24 KB per ACK window (resilient over high-RTT/lossy VPS)
            sent = 0
            chunks_in_win = 0
            last_pct = -1
            t0 = time.monotonic()

            while sent < total:
                chunk = data[sent : sent + chunk_size]
                b64 = base64.b64encode(chunk).decode("ascii")
                sender(f"SLV:OC:{b64}")
                sent += len(chunk)
                chunks_in_win += 1
                if tag == "USB":
                    time.sleep(0.002)

                if chunks_in_win >= window_chunks or sent >= total:
                    self.page_store.ota_ack_ev.clear()
                    sender("SLV:OS")
                    if not self.page_store.ota_ack_ev.wait(timeout=25.0):
                        sender("SLV:OA")
                        report(f"ERR OTA sync timeout at {sent}/{total} bytes")
                        return
                    if self.page_store.ota_ack_status != 0 or self.page_store.ota_ack_offset != sent:
                        sender("SLV:OA")
                        report(
                            f"ERR OTA ack mismatch (status={self.page_store.ota_ack_status}, "
                            f"card={self.page_store.ota_ack_offset}, expected={sent})"
                        )
                        return
                    chunks_in_win = 0
                    pct = (sent * 100) // total
                    if pct >= last_pct + 5 or sent >= total:
                        last_pct = pct
                        dt = max(time.monotonic() - t0, 0.01)
                        kbps = (sent / 1024.0) / dt
                        report(f"[OTA->{tag}] {pct:3d}% ({sent // 1024}/{total // 1024} KB, {kbps:.1f} KB/s)")

            self.page_store.ota_ack_ev.clear()
            sender("SLV:OE")
            if not self.page_store.ota_ack_ev.wait(timeout=25.0) or self.page_store.ota_ack_status != 2:
                report(f"ERR OTA finalize failed (status={self.page_store.ota_ack_status})")
                return
            dt = time.monotonic() - t0
            report(f"OK OTA verified & committed in {dt:.1f}s! Card is rebooting into new firmware...")
        finally:
            self.page_store.ota_active = False

    def transcript_watch_loop(self) -> None:
        watcher = MultiAgentWatcher()
        while self.running:
            try:
                new_replies, status_push = watcher.poll()
                if new_replies or status_push is not None:
                    self.page_store.handle_watcher_events(new_replies, status_push)
            except Exception as exc:
                print(f"[WATCH] Error: {exc}", flush=True)
            time.sleep(0.45)

    def run(self) -> None:
        threads = [
            threading.Thread(target=self.usb_loop, name="usb-loop", daemon=True),
            threading.Thread(target=self.udp_discovery_loop, name="udp-disc", daemon=True),
            threading.Thread(target=self.tcp_server_loop, name="tcp-srv", daemon=True),
            threading.Thread(target=self.ota_control_loop, name="ota-ctrl", daemon=True),
            threading.Thread(target=self.transcript_watch_loop, name="reply-watch", daemon=True),
        ]
        for t in threads:
            t.start()
        while self.running:
            time.sleep(0.25)


def main() -> int:
    parser = argparse.ArgumentParser(description="Spacelink v4 Voice Input + Review + AI Reply + Speaker TTS Daemon")
    parser.add_argument("--port", help="Explicit serial port (default: auto-detect Espressif USB)")
    parser.add_argument("--tcp-port", type=int, default=DEFAULT_TCP_PORT)
    parser.add_argument("--udp-port", type=int, default=DEFAULT_UDP_PORT)
    parser.add_argument(
        "--asr-engine",
        choices=("auto", "whisper", "whisper-small", "whisper-turbo", "sensevoice"),
        default="auto",
    )
    parser.add_argument(
        "--asr-lang",
        default=os.environ.get("SPACELINK_ASR_LANG", "zh"),
        help="Preferred ASR language ('zh' handles Mandarin+English code-switching best; use 'auto' or 'en' if needed)",
    )
    parser.add_argument(
        "--no-cloud-asr",
        action="store_true",
        help="Force local offline ASR only (ignore ~/.config/spacelink-voice/asr_cloud.json)",
    )
    parser.add_argument("--model-dir", type=Path, default=resolve_default_model_dir())
    parser.add_argument("--threads", type=int, default=6)
    parser.add_argument(
        "--bg-ai",
        choices=("auto", "agy", "codex", "claude"),
        default="auto",
        help="Headless CLI engine for card AI BG mode (default: auto -> agy on Linux, codex on macOS)",
    )
    parser.add_argument("--auto-enter", action="store_true", help="Always press Enter after pasting")
    parser.add_argument("--dry-run", action="store_true", help="Print text only, do not paste into X11")
    parser.add_argument(
        "--sync-auth-usb",
        action="store_true",
        default=os.environ.get("SPACELINK_SYNC_AUTH_USB", "").strip().lower() in ("1", "true", "yes"),
        help="Push this computer's auth_token to any USB-connected card (disabled by default to prevent overwriting another user's card)",
    )
    parser.add_argument(
        "--save-wav",
        type=Path,
        default=Path(tempfile.gettempdir()) / "spacelink_last.wav",
        help="Save most recent recording for inspection",
    )
    args = parser.parse_args()

    models_root = Path(__file__).resolve().parent.parent / "models"
    asr_engine = ASREngine(
        models_root=models_root,
        backend=args.asr_engine,
        num_threads=args.threads,
        sensevoice_dir=args.model_dir,
        language=args.asr_lang,
        disable_cloud=args.no_cloud_asr,
    )
    daemon = DualModeVoiceDaemon(
        asr_engine=asr_engine,
        explicit_port=args.port,
        tcp_port=args.tcp_port,
        udp_port=args.udp_port,
        force_auto_enter=args.auto_enter,
        dry_run=args.dry_run,
        save_wav=args.save_wav,
        bg_ai_engine=args.bg_ai,
        sync_auth_usb=args.sync_auth_usb,
    )

    def stop_handler(_sig, _frame):
        daemon.running = False
        daemon.tts.stop()

    signal.signal(signal.SIGINT, stop_handler)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, stop_handler)

    print(
        f"[HOST] Ready v6.5 ({sys.platform}, USB + Wi-Fi/VPS + 8kHz Remote TTS + Wireless OTA + Antigravity/Codex/Claude, "
        f"TCP auth={'ON' if daemon.auth_token else 'OFF'}, "
        f"USB auth auto-sync={'ON' if daemon.sync_auth_usb else 'OFF'})!",
        flush=True,
    )
    daemon.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
