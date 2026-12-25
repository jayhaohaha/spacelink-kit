#!/usr/bin/env python3
"""Sentence-prefetched Chinese/English neural TTS -> 16kHz G.711 u-law Base64 streamer
for Spacelink ESP32-C3 speaker playback.

Anti-stutter upgrades:
- Background prefetch pipeline: synthesizes upcoming sentences while streaming current one
  (eliminates inter-sentence pauses).
- Overflow-safe monotonic pacing: rebases playback clock if network stalls, preventing
  ring-buffer overflow bursts on ESP32-C3.
- Adaptive ring-size support:
  * Legacy v5.x (4 KB / 256 ms ring): 180 B chunks, 140 ms lead buffer.
  * v6.0+ (32 KB / 2048 ms ring, FLAG_BIG_TTS_BUF): 540 B chunks, 650 ms lead buffer
    (absorbs Wi-Fi & trans-Pacific VPS jitter cleanly).
"""
from __future__ import annotations

import asyncio
import base64
import queue
import re
import threading
import time
from typing import Callable

import edge_tts
import miniaudio
import numpy as np

from reply_renderer import clean_markdown

DEFAULT_VOICE = "zh-CN-XiaoxiaoNeural"
DEFAULT_RATE = "+15%"
SAMPLE_RATE = 16000


def pcm16_to_ulaw(pcm: np.ndarray) -> bytes:
    """Standard ITU-T G.711 u-law encoder matching ulaw_decode() in voice_main.c."""
    x = pcm.astype(np.int32)
    sign = np.where(x < 0, 0x80, 0x00)
    mag = np.minimum(np.abs(x), 32635) + 0x84

    exp = np.zeros_like(mag)
    for shift in range(7, 0, -1):
        mask = mag >= (1 << (shift + 7))
        exp = np.where((exp == 0) & mask, shift, exp)

    mant = (mag >> (exp + 3)) & 0x0F
    ulaw = (~(sign | (exp << 4) | mant)) & 0xFF
    return ulaw.astype(np.uint8).tobytes()


def prepare_tts_sentences(markdown_text: str, max_chars: int = 900) -> list[str]:
    """Clean markdown and split into natural chunks for fast start + smooth continuity."""
    text = clean_markdown(markdown_text)
    text = re.sub(r"https?://\S+", "", text)
    text = re.sub(r"[•●◆◇★☆▶▷✓✗→←↔|]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return []
    if len(text) > max_chars:
        text = text[:max_chars] + "，后面还有内容请在屏幕上翻页查看。"

    # Keep first chunk short (~30-55 chars) for low latency, subsequent chunks longer (~90-130 chars)
    # so fewer cloud TTS round-trips are needed and prosody flows naturally.
    raw_parts = re.split(r"(?<=[。！？!?；;])", text)
    chunks: list[str] = []
    cur = ""
    for part in raw_parts:
        part = part.strip()
        if not part:
            continue
        limit = 55 if not chunks else 120
        if cur and len(cur) + len(part) > limit:
            chunks.append(cur)
            cur = part
        else:
            cur = (cur + " " + part).strip() if cur else part
    if cur:
        chunks.append(cur)
    return chunks


async def _synth_ulaw_async(text: str, voice: str, rate: str) -> bytes:
    comm = edge_tts.Communicate(text, voice=voice, rate=rate)
    mp3 = bytearray()
    async for chunk in comm.stream():
        if chunk["type"] == "audio":
            mp3.extend(chunk["data"])
    if not mp3:
        return b""
    decoded = miniaudio.decode(
        bytes(mp3),
        output_format=miniaudio.SampleFormat.SIGNED16,
        nchannels=1,
        sample_rate=SAMPLE_RATE,
    )
    pcm = np.frombuffer(decoded.samples, dtype=np.int16)
    return pcm16_to_ulaw(pcm)


class TTSStreamer:
    """Streams prefetched AI reply speech to the Spacelink card with instant cancel."""

    def __init__(self, voice: str = DEFAULT_VOICE, rate: str = DEFAULT_RATE) -> None:
        self.voice = voice
        self.rate = rate
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._worker: threading.Thread | None = None

    def stop(self) -> None:
        self._cancel.set()

    def speak_async(
        self,
        markdown_text: str,
        send_line: Callable[[str], None],
        tag: str,
        big_buf: bool = False,
    ) -> None:
        with self._lock:
            self._cancel.set()
            cancel_ev = threading.Event()
            self._cancel = cancel_ev
            t = threading.Thread(
                target=self._run,
                args=(markdown_text, send_line, tag, big_buf, cancel_ev),
                daemon=True,
            )
            self._worker = t
            t.start()

    def _prefetch_worker(
        self,
        sentences: list[str],
        out_q: queue.Queue[bytes | None],
        cancel_ev: threading.Event,
    ) -> None:
        loop = asyncio.new_event_loop()
        try:
            for sent in sentences:
                if cancel_ev.is_set():
                    break
                try:
                    ulaw = loop.run_until_complete(_synth_ulaw_async(sent, self.voice, self.rate))
                except Exception as exc:
                    print(f"[TTS][PREFETCH] Synth error: {exc}", flush=True)
                    ulaw = b""
                if cancel_ev.is_set():
                    break
                if ulaw:
                    # Add a brief 120ms natural breath between chunks
                    out_q.put(ulaw + (b"\xFF" * int(SAMPLE_RATE * 0.12)))
        finally:
            loop.close()
            out_q.put(None)

    def _run(
        self,
        markdown_text: str,
        send_line: Callable[[str], None],
        tag: str,
        big_buf: bool,
        cancel_ev: threading.Event,
    ) -> None:
        sentences = prepare_tts_sentences(markdown_text)
        if not sentences or cancel_ev.is_set():
            return

        # Adaptive framing & jitter lead buffer:
        # - v6.0+ (32 KB = 2048 ms ring): 540 B chunks, 650 ms lead -> rock-solid over VPS
        # - v5.x  (4 KB  =  256 ms ring): 180 B chunks, 140 ms lead -> no overflow, minimal stutter
        chunk_bytes = 540 if big_buf else 180
        lead_s = 0.65 if big_buf else 0.14

        audio_q: queue.Queue[bytes | None] = queue.Queue(maxsize=6)
        prod = threading.Thread(
            target=self._prefetch_worker,
            args=(sentences, audio_q, cancel_ev),
            daemon=True,
        )
        prod.start()

        started = False
        sent_bytes = 0
        t_play0 = 0.0
        try:
            while not cancel_ev.is_set():
                try:
                    ulaw = audio_q.get(timeout=0.2)
                except queue.Empty:
                    continue
                if ulaw is None or cancel_ev.is_set():
                    break

                if not started:
                    send_line("SLV:A0")
                    started = True
                    t_play0 = time.monotonic()
                    sent_bytes = 0
                    mode_lbl = "v6-32KB" if big_buf else "v5-4KB"
                    print(f"[TTS->{tag}] Streaming {len(sentences)} chunk(s) ({mode_lbl})...", flush=True)
                else:
                    # If prefetch ever lagged behind real-time, rebase t_play0 so we NEVER burst-overflow ESP32 ring!
                    now = time.monotonic()
                    audio_s = sent_bytes / float(SAMPLE_RATE)
                    if (now - t_play0) > (audio_s - lead_s + 0.05):
                        t_play0 = now - max(audio_s - lead_s, 0.0)

                for off in range(0, len(ulaw), chunk_bytes):
                    if cancel_ev.is_set():
                        break
                    piece = ulaw[off : off + chunk_bytes]
                    b64 = base64.b64encode(piece).decode("ascii")
                    send_line(f"SLV:AC:{b64}")
                    sent_bytes += len(piece)

                    audio_s = sent_bytes / float(SAMPLE_RATE)
                    now = time.monotonic()
                    wait = (audio_s - lead_s) - (now - t_play0)
                    if wait < -0.15:
                        # Network stall recovery: gently rebase instead of flooding ESP32 buffer
                        t_play0 = now - max(audio_s - lead_s, 0.0)
                    elif wait > 0:
                        if cancel_ev.wait(wait):
                            break
        except Exception as exc:
            print(f"[TTS->{tag}] Error: {exc}", flush=True)
        finally:
            if started:
                send_line("SLV:AE")
                print(f"[TTS->{tag}] Finished ({sent_bytes / SAMPLE_RATE:.2f}s, canceled={cancel_ev.is_set()})", flush=True)


if __name__ == "__main__":
    def c_ulaw_decode(u: int) -> int:
        u = (~u) & 0xFF
        sign = u & 0x80
        exp = (u >> 4) & 0x07
        mant = u & 0x0F
        s = (((mant << 3) + 0x84) << exp) - 0x84
        return -s if sign else s

    test_pcm = np.array([0, 500, -500, 4000, -4000, 16000, -16000, 32000, -32000], dtype=np.int16)
    enc = pcm16_to_ulaw(test_pcm)
    dec = [c_ulaw_decode(b) for b in enc]
    max_err = max(abs(int(a) - int(b)) for a, b in zip(test_pcm, dec))
    print("u-law roundtrip:", list(zip(test_pcm.tolist(), dec)), "max_err=", max_err)
    assert max_err < 1100
    print("u-law codec test: PASS")
