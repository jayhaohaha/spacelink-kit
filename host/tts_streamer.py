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
import os
from pathlib import Path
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
DEFAULT_LOCAL_TTS_SPEED = float(os.environ.get("SPACELINK_TTS_SPEED", "0.92"))
DEFAULT_LOCAL_TARGET_P99 = float(os.environ.get("SPACELINK_TTS_TARGET_P99", "0.30"))


def _resample_float32_to_pcm16(
    samples: np.ndarray,
    src_sr: int,
    dst_sr: int,
    normalize_loudness: bool = False,
    target_p99: float = DEFAULT_LOCAL_TARGET_P99,
) -> np.ndarray:
    """Anti-aliased resample from float32 [-1, 1] at src_sr to int16 PCM at dst_sr.

    When normalize_loudness=True, gently levels loudness to target_p99 (~0.46 default,
    comfortable medium speaker volume) with soft tanh limiting so quiet models aren't
    inaudible and loud passages never clip or blare.
    """
    arr = np.asarray(samples, dtype=np.float32)
    if arr.size == 0:
        return np.zeros(0, dtype=np.int16)
    if normalize_loudness:
        arr = arr - float(np.mean(arr))
        p99 = float(np.percentile(np.abs(arr), 99.0))
        if p99 > 0.005:
            gain = min(target_p99 / p99, 6.0)
            arr = arr * gain
            # Gentle tanh soft limiter prevents clipping while keeping warm dynamic range
            arr = np.tanh(arr * 1.1) / np.tanh(1.1)
    if src_sr != dst_sr and src_sr > 0 and dst_sr > 0:
        # Boxcar anti-alias low-pass before decimation
        if src_sr > dst_sr:
            k = max(1, int(round(src_sr / float(dst_sr))))
            if k > 1 and arr.size > k:
                kernel = np.ones(k, dtype=np.float32) / float(k)
                arr = np.convolve(arr, kernel, mode="same")
        out_len = max(1, int(round(arr.size * (float(dst_sr) / float(src_sr)))))
        old_x = np.linspace(0.0, 1.0, num=arr.size, endpoint=False)
        new_x = np.linspace(0.0, 1.0, num=out_len, endpoint=False)
        arr = np.interp(new_x, old_x, arr).astype(np.float32)
    return (np.clip(arr, -1.0, 1.0) * 32767.0).astype(np.int16)


class LocalSherpaTTS:
    """Ultra-fast offline bilingual (zh/en) neural TTS powered by sherpa-onnx.

    Supports Matcha-TTS + Vocos (preferred: ~0.23s first-sentence latency, RTF ~0.07,
    warm natural prosody) and VITS MeloTTS as fallback.
    """

    def __init__(
        self,
        model_dir: Path,
        kind: str = "matcha",
        num_threads: int = 6,
        speed: float = DEFAULT_LOCAL_TTS_SPEED,
        target_p99: float = DEFAULT_LOCAL_TARGET_P99,
    ) -> None:
        import sherpa_onnx

        self.model_dir = model_dir
        self.kind = kind
        self.speed = speed
        self.target_p99 = target_p99
        self._gen_lock = threading.Lock()
        t0 = time.monotonic()
        fsts = ",".join(str(p) for p in sorted(model_dir.glob("*.fst")))

        if kind == "matcha":
            vocoder = model_dir / "vocos-16khz-univ.onnx"
            if not vocoder.is_file():
                vocoder = model_dir.parent / "vocos-16khz-univ.onnx"
            lexicons = ",".join(str(p) for p in sorted(model_dir.glob("lexicon*.txt")))
            model_cfg = sherpa_onnx.OfflineTtsModelConfig(
                matcha=sherpa_onnx.OfflineTtsMatchaModelConfig(
                    acoustic_model=str(model_dir / "model-steps-3.onnx"),
                    vocoder=str(vocoder),
                    lexicon=lexicons,
                    tokens=str(model_dir / "tokens.txt"),
                    data_dir=str(model_dir / "espeak-ng-data"),
                ),
                num_threads=num_threads,
            )
        else:
            model_cfg = sherpa_onnx.OfflineTtsModelConfig(
                vits=sherpa_onnx.OfflineTtsVitsModelConfig(
                    model=str(model_dir / "model.onnx"),
                    lexicon=str(model_dir / "lexicon.txt"),
                    tokens=str(model_dir / "tokens.txt"),
                    dict_dir=str(model_dir / "dict"),
                ),
                num_threads=num_threads,
            )

        cfg = sherpa_onnx.OfflineTtsConfig(
            model=model_cfg,
            rule_fsts=fsts,
            max_num_sentences=1,
        )
        self._tts = sherpa_onnx.OfflineTts(cfg)
        self.sample_rate = int(self._tts.sample_rate)
        print(
            f"[TTS] Local {kind} TTS ready in {time.monotonic() - t0:.2f}s "
            f"({model_dir.name}, sr={self.sample_rate}, speed={self.speed:.2f}, p99={self.target_p99:.2f})",
            flush=True,
        )

    def synth_ulaw(self, text: str, target_sr: int) -> bytes:
        # Clean punctuation & expand common tech acronyms/compounds for clean zh+en pronunciation
        clean = text.replace("+", "加").replace("/", "和")
        clean = re.sub(r"(?i)\bwi-?fi\b", "wifi", clean)
        clean = re.sub(r"(?i)\bspacelink\b", "space link", clean)
        clean = re.sub(r"(?i)\bchatgpt\b", "chat G P T", clean)
        clean = re.sub(r"(?i)\bmacos\b", "mac O S", clean)
        clean = re.sub(r"\b(VPS|OTA|SSH|TTS|ASR|API|PR|USB|CPU|GPU|URL|IP|AI|UI)\b", lambda m: " ".join(m.group(1)), clean)
        clean = re.sub(r"[（）()「」『』【】\[\]<>《》]", "，", clean)
        clean = re.sub(r"[，,]{2,}", "，", clean).strip("，, ")
        if not clean:
            return b""
        with self._gen_lock:
            audio = self._tts.generate(clean, sid=0, speed=self.speed)
        if not audio.samples:
            return b""
        pcm = _resample_float32_to_pcm16(
            audio.samples,
            int(audio.sample_rate),
            target_sr,
            normalize_loudness=True,
            target_p99=self.target_p99,
        )
        return pcm16_to_ulaw(pcm)


def try_load_local_tts(models_root: Path | None = None) -> LocalSherpaTTS | None:
    """Auto-detect local sherpa-onnx TTS (Matcha-TTS preferred, MeloTTS fallback) unless SPACELINK_TTS_ENGINE=edge."""
    engine_pref = os.environ.get("SPACELINK_TTS_ENGINE", "auto").strip().lower()
    if engine_pref in ("edge", "cloud", "edge-tts"):
        return None
    root = models_root if models_root is not None else (Path(__file__).resolve().parent.parent / "models")
    threads = max(2, min(6, (os.cpu_count() or 4)))

    matcha_dir = root / "matcha-icefall-zh-en"
    vocoder_ok = (matcha_dir / "vocos-16khz-univ.onnx").is_file() or (root / "vocos-16khz-univ.onnx").is_file()
    if (matcha_dir / "model-steps-3.onnx").is_file() and vocoder_ok:
        try:
            return LocalSherpaTTS(matcha_dir, kind="matcha", num_threads=threads)
        except Exception as exc:
            print(f"[TTS] Local Matcha-TTS unavailable ({exc})", flush=True)

    melo_dir = root / "vits-melo-tts-zh_en"
    if (melo_dir / "model.onnx").is_file() and (melo_dir / "tokens.txt").is_file():
        try:
            return LocalSherpaTTS(melo_dir, kind="melo", num_threads=threads)
        except Exception as exc:
            print(f"[TTS] Local MeloTTS unavailable ({exc}); falling back to edge-tts", flush=True)
    return None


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


def prepare_tts_sentences(
    markdown_text: str,
    max_chars: int = 900,
    first_limit: int = 42,
    next_limit: int = 120,
) -> list[str]:
    """Clean markdown and split into natural chunks for fast start + smooth continuity."""
    text = clean_markdown(markdown_text)
    text = re.sub(r"https?://\S+", "", text)
    text = re.sub(r"[•●◆◇★☆▶▷✓✗→←↔|]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return []
    if len(text) > max_chars:
        text = text[:max_chars] + "，后面还有内容请在屏幕上翻页查看。"

    # Keep first chunk short for fast first-audio start, and subsequent chunks longer
    # so prosody flows naturally.
    raw_parts = re.split(r"(?<=[。！？!?；;])", text)
    # If the very first sentence is longer than first_limit, also split on comma/pause for faster TTFB.
    if raw_parts and len(raw_parts[0].strip()) > first_limit:
        head_parts = [p.strip() for p in re.split(r"(?<=[，,、：:])", raw_parts[0]) if p.strip()]
        if len(head_parts) > 1:
            raw_parts = head_parts + raw_parts[1:]

    chunks: list[str] = []
    cur = ""
    for part in raw_parts:
        part = part.strip()
        if not part:
            continue
        limit = first_limit if not chunks else next_limit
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

    def __init__(
        self,
        voice: str = DEFAULT_VOICE,
        rate: str = DEFAULT_RATE,
        local_tts: LocalSherpaTTS | None = None,
        auto_load_local: bool = True,
    ) -> None:
        self.voice = voice
        self.rate = rate
        self.local_tts: LocalSherpaTTS | None = (
            local_tts if local_tts is not None else (try_load_local_tts() if auto_load_local else None)
        )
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
        # Fast path: local offline MeloTTS (~0.7s first clause, RTF ~0.45, zero cloud latency!)
        if self.local_tts is not None:
            try:
                for sent in sentences:
                    if cancel_ev.is_set():
                        break
                    try:
                        ulaw = self.local_tts.synth_ulaw(sent, target_sr=sample_rate)
                    except Exception as exc:
                        print(f"[TTS][LOCAL] Synth error: {exc}", flush=True)
                        ulaw = b""
                    if cancel_ev.is_set():
                        break
                    if ulaw:
                        payload = ulaw + (b"\xFF" * int(sample_rate * 0.10))
                        if not self._put_with_cancel(out_q, payload, cancel_ev):
                            break
            finally:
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
            return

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
        if self.local_tts is not None:
            # Short first clause (~14ch -> ~0.8s synth!) for near-instant speech start
            sentences = prepare_tts_sentences(markdown_text, first_limit=16, next_limit=52)
        else:
            sentences = prepare_tts_sentences(markdown_text, first_limit=36, next_limit=120)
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
        eng_lbl = f"local-{getattr(self.local_tts, 'kind', 'sherpa')}" if self.local_tts is not None else "edge"
        if use_8k:
            chunk_bytes = 540
            lead_s = 1.35
            batch_lines = 2
            rebase_lag_s = -0.65
            start_cmd = "SLV:A0:8000"
            mode_lbl = f"v6.5-8kHz-85kbps/{eng_lbl}"
        elif big_buf:
            chunk_bytes = 720
            lead_s = 1.25
            batch_lines = 2 if tag != "USB" else 1
            rebase_lag_s = -0.55
            start_cmd = "SLV:A0"
            mode_lbl = f"v6-32KB/{eng_lbl}"
        else:
            chunk_bytes = 180
            lead_s = 0.14
            batch_lines = 1
            rebase_lag_s = -0.12
            start_cmd = "SLV:A0"
            mode_lbl = f"v5-4KB/{eng_lbl}"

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
