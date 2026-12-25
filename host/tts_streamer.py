#!/usr/bin/env python3
"""Sentence-prefetched Chinese/English neural TTS -> 16kHz G.711 u-law Base64 streamer
for Spacelink ESP32-C3 speaker playback.

Anti-stutter & page-priority upgrades:
- Concurrent ordered prefetch pipeline: synthesizes up to 3 sentences in parallel while
  streaming the current one in order (eliminates inter-sentence stalls on slow networks).
- Overflow-safe monotonic pacing: rebases playback clock after long stalls without throwing
  away normal jitter headroom, keeping ESP32-C3's 32 KB ring well-fed.
- Adaptive ring-size & high-RTT VPS support:
  * Legacy v5.x (4 KB / 256 ms ring): 180 B chunks, 140 ms lead buffer.
  * v6.0+ (32 KB / 2048 ms ring, FLAG_BIG_TTS_BUF): 720 B chunks (2-line Wi-Fi batching,
    ~11 TCP packets/s instead of 30/s), 1.25 s lead buffer (absorbs 600 ms trans-Pacific
    VPS RTT + Wi-Fi retransmits cleanly while leaving 0.80 s overflow headroom).
- Cooperative page-flip priority gate: yields new SLV:AC audio frames during page transfers
  so UP/DOWN page flips jump straight to the front of the TCP pipe while the card keeps
  playing smoothly from its ~1.0 s SRAM ring buffer.
"""
from __future__ import annotations

import asyncio
import base64
from contextlib import contextmanager
import queue
import re
import threading
import time
from typing import Callable, Iterator

import edge_tts
import miniaudio
import numpy as np

from reply_renderer import clean_markdown

DEFAULT_VOICE = "zh-CN-XiaoxiaoNeural"
DEFAULT_RATE = "+15%"
SAMPLE_RATE = 16000
REMOTE_SAMPLE_RATE = 8000
PREFETCH_CONCURRENCY = 3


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

    # Keep first chunk short (~30-42 chars) for fast first-audio start, and subsequent chunks
    # ~90-120 chars so fewer cloud TTS round-trips are needed and prosody flows naturally.
    raw_parts = re.split(r"(?<=[。！？!?；;])", text)
    # If the very first sentence is long, also allow splitting on comma/pause for faster TTFB.
    if raw_parts and len(raw_parts[0].strip()) > 48:
        head_parts = [p.strip() for p in re.split(r"(?<=[，,、：:])", raw_parts[0]) if p.strip()]
        if len(head_parts) > 1:
            raw_parts = head_parts + raw_parts[1:]

    chunks: list[str] = []
    cur = ""
    for part in raw_parts:
        part = part.strip()
        if not part:
            continue
        limit = 42 if not chunks else 120
        if cur and len(cur) + len(part) > limit:
            chunks.append(cur)
            cur = part
        else:
            cur = (cur + " " + part).strip() if cur else part
    if cur:
        chunks.append(cur)
    return chunks


async def _synth_ulaw_async(
    text: str,
    voice: str,
    rate: str,
    sample_rate: int = SAMPLE_RATE,
) -> bytes:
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
        sample_rate=sample_rate,
    )
    pcm = np.frombuffer(decoded.samples, dtype=np.int16)
    return pcm16_to_ulaw(pcm)


class TTSStreamer:
    """Streams prefetched AI reply speech to the Spacelink card with instant cancel
    and cooperative yield for high-priority page transfers."""

    def __init__(self, voice: str = DEFAULT_VOICE, rate: str = DEFAULT_RATE) -> None:
        self.voice = voice
        self.rate = rate
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._worker: threading.Thread | None = None
        # Cooperative priority gate so page flips jump ahead of SLV:AC audio chunks
        self._prio_cond = threading.Condition()
        self._prio_depth = 0
        self._prio_until = 0.0

    def stop(self) -> None:
        self._cancel.set()
        with self._prio_cond:
            self._prio_cond.notify_all()

    def pause_for_priority(self, duration_s: float = 0.25) -> None:
        """Briefly pause outgoing SLV:AC frames so a page-flip request/response wins the wire."""
        if duration_s <= 0:
            return
        deadline = time.monotonic() + duration_s
        with self._prio_cond:
            if deadline > self._prio_until:
                self._prio_until = deadline
            self._prio_cond.notify_all()

    @contextmanager
    def priority_hold(self, drain_s: float = 0.18) -> Iterator[None]:
        """Hold TTS output paused while a high-priority payload is sent + drains over TCP."""
        with self._prio_cond:
            self._prio_depth += 1
            self._prio_cond.notify_all()
        try:
            yield
        finally:
            with self._prio_cond:
                self._prio_depth = max(0, self._prio_depth - 1)
                if drain_s > 0:
                    deadline = time.monotonic() + drain_s
                    if deadline > self._prio_until:
                        self._prio_until = deadline
                self._prio_cond.notify_all()

    def _wait_priority_yield(self, cancel_ev: threading.Event) -> bool:
        """Wait if a high-priority page transfer is active. Returns True if canceled."""
        while not cancel_ev.is_set():
            with self._prio_cond:
                depth = self._prio_depth
                rem = self._prio_until - time.monotonic()
                if depth == 0 and rem <= 0.0:
                    return False
                timeout = 0.05 if depth > 0 else min(rem, 0.1)
                self._prio_cond.wait(timeout=max(0.005, timeout))
        return True

    def speak_async(
        self,
        markdown_text: str,
        send_line: Callable[[str], None],
        tag: str,
        big_buf: bool = False,
        allow_8k: bool = False,
    ) -> None:
        with self._lock:
            self._cancel.set()
            cancel_ev = threading.Event()
            self._cancel = cancel_ev
            with self._prio_cond:
                self._prio_cond.notify_all()
            t = threading.Thread(
                target=self._run,
                args=(markdown_text, send_line, tag, big_buf, allow_8k, cancel_ev),
                daemon=True,
            )
            self._worker = t
            t.start()

    def _put_with_cancel(
        self,
        out_q: queue.Queue[bytes | None],
        item: bytes | None,
        cancel_ev: threading.Event,
    ) -> bool:
        while not cancel_ev.is_set():
            try:
                out_q.put(item, timeout=0.1)
                return True
            except queue.Full:
                continue
        return False

    def _prefetch_worker(
        self,
        sentences: list[str],
        out_q: queue.Queue[bytes | None],
        cancel_ev: threading.Event,
        sample_rate: int = SAMPLE_RATE,
    ) -> None:
        async def _synth_one(sem: asyncio.Semaphore, sent: str) -> bytes:
            async with sem:
                for attempt in range(2):
                    if cancel_ev.is_set():
                        return b""
                    try:
                        if sample_rate == SAMPLE_RATE:
                            ulaw = await _synth_ulaw_async(sent, self.voice, self.rate)
                        else:
                            ulaw = await _synth_ulaw_async(sent, self.voice, self.rate, sample_rate)
                        if ulaw:
                            return ulaw
                    except Exception as exc:
                        if attempt == 0 and not cancel_ev.is_set():
                            await asyncio.sleep(0.25)
                            continue
                        print(f"[TTS][PREFETCH] Synth error: {exc}", flush=True)
                        return b""
                return b""

        async def _pipeline() -> None:
            sem = asyncio.Semaphore(PREFETCH_CONCURRENCY)
            tasks = [asyncio.create_task(_synth_one(sem, sent)) for sent in sentences]
            try:
                for task in tasks:
                    while not task.done():
                        if cancel_ev.is_set():
                            return
                        done, _ = await asyncio.wait({task}, timeout=0.1)
                        if done:
                            break
                    if cancel_ev.is_set():
                        return
                    ulaw = task.result()
                    if ulaw and not cancel_ev.is_set():
                        # Add a brief 120ms natural breath between chunks
                        payload = ulaw + (b"\xFF" * int(sample_rate * 0.12))
                        if not self._put_with_cancel(out_q, payload, cancel_ev):
                            return
            finally:
                for t in tasks:
                    if not t.done():
                        t.cancel()
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)

        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(_pipeline())
        finally:
            loop.close()
            try:
                out_q.put_nowait(None)
            except queue.Full:
                try:
                    out_q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    out_q.put_nowait(None)
                except queue.Full:
                    pass

    def _run(
        self,
        markdown_text: str,
        send_line: Callable[[str], None],
        tag: str,
        big_buf: bool,
        allow_8k: bool,
        cancel_ev: threading.Event,
    ) -> None:
        sentences = prepare_tts_sentences(markdown_text)
        if not sentences or cancel_ev.is_set():
            return

        # Adaptive framing, sample rate & jitter lead buffer:
        # - v6.5+ Wi-Fi/VPS (FLAG_TTS_8K): 8 kHz u-law -> 85 kbps wire rate (fits <100 kbps cross-ocean VPS!),
        #   32 KB ring = 4.096s, 2.40s lead (~2.1s buffered in card SRAM, 1.7s overflow headroom),
        #   540 B x 2 lines = ~135 ms/write (~7.4 TCP writes/s)!
        # - v6.0-v6.4 / USB (FLAG_BIG_TTS_BUF): 16 kHz u-law, 720 B chunks, 1.25s lead.
        # - Legacy v5.x (4 KB ring): 16 kHz u-law, 180 B chunks, 0.14s lead.
        use_8k = bool(allow_8k and big_buf and tag != "USB")
        sample_rate = REMOTE_SAMPLE_RATE if use_8k else SAMPLE_RATE
        if use_8k:
            chunk_bytes = 540
            lead_s = 2.40
            batch_lines = 2
            rebase_lag_s = -1.00
            start_cmd = "SLV:A0:8000"
            mode_lbl = "v6.5-8kHz-85kbps"
        elif big_buf:
            chunk_bytes = 720
            lead_s = 1.25
            batch_lines = 2 if tag != "USB" else 1
            rebase_lag_s = -0.55
            start_cmd = "SLV:A0"
            mode_lbl = "v6-32KB"
        else:
            chunk_bytes = 180
            lead_s = 0.14
            batch_lines = 1
            rebase_lag_s = -0.12
            start_cmd = "SLV:A0"
            mode_lbl = "v5-4KB"

        audio_q: queue.Queue[bytes | None] = queue.Queue(maxsize=8)
        prod = threading.Thread(
            target=self._prefetch_worker,
            args=(sentences, audio_q, cancel_ev, sample_rate),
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
                    if self._wait_priority_yield(cancel_ev):
                        break
                    send_line(start_cmd)
                    started = True
                    t_play0 = time.monotonic()
                    sent_bytes = 0
                    print(f"[TTS->{tag}] Streaming {len(sentences)} chunk(s) ({mode_lbl})...", flush=True)
                else:
                    # If prefetch ever lagged behind real-time, rebase t_play0 so we NEVER burst-overflow ESP32 ring!
                    now = time.monotonic()
                    audio_s = sent_bytes / float(sample_rate)
                    if (now - t_play0) > (audio_s - lead_s + abs(rebase_lag_s)):
                        t_play0 = now - max(audio_s - lead_s, 0.0)

                off = 0
                total_len = len(ulaw)
                while off < total_len:
                    if cancel_ev.is_set():
                        break
                    if self._wait_priority_yield(cancel_ev):
                        break

                    lines: list[str] = []
                    batch_bytes = 0
                    for _ in range(batch_lines):
                        if off >= total_len:
                            break
                        piece = ulaw[off : off + chunk_bytes]
                        off += len(piece)
                        batch_bytes += len(piece)
                        b64 = base64.b64encode(piece).decode("ascii")
                        lines.append(f"SLV:AC:{b64}")

                    if not lines:
                        break
                    send_line("\n".join(lines))
                    sent_bytes += batch_bytes

                    audio_s = sent_bytes / float(sample_rate)
                    now = time.monotonic()
                    wait = (audio_s - lead_s) - (now - t_play0)
                    if wait < rebase_lag_s:
                        # Long network stall recovery: gently rebase instead of flooding ESP32 buffer
                        t_play0 = now - max(audio_s - lead_s, 0.0)
                    elif wait > 0:
                        if cancel_ev.wait(wait):
                            break
        except Exception as exc:
            print(f"[TTS->{tag}] Error: {exc}", flush=True)
        finally:
            if started:
                send_line("SLV:AE")
                print(f"[TTS->{tag}] Finished ({sent_bytes / sample_rate:.2f}s, canceled={cancel_ev.is_set()})", flush=True)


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
