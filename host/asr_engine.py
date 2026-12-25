#!/usr/bin/env python3
"""High-precision bilingual (Mandarin + English + code-switching) ASR engine for Spacelink.

Features:
- Audio frontend cleanup: DC removal, 80Hz high-pass filter (removes button clicks/rub),
  smart AGC normalization (boosts quiet voices without amplifying pure noise),
  and 160ms leading/trailing silence padding (prevents clipped first/last syllables).
- Primary backend: faster-whisper large-v3-turbo (CTranslate2 int8, AVX-512 VNNI accelerated)
  with Silero VAD, Simplified Chinese + English technical hotword prompting, and hallucination guard.
- Fallback backend: sherpa-onnx SenseVoice (int8).
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np

# Bilingual prompt biases Whisper toward Simplified Chinese + accurate English & technical terms
DEFAULT_INITIAL_PROMPT = (
    "以下是简体中文和英文的日常对话与编程指令："
    "Spacelink, AI Passport, Wi-Fi, eduroam, OTA, VPS, SSH, GitHub, "
    "Python, Linux, Ubuntu, iPhone, AirTag, NFC, Type-C, Antigravity, Gemini."
)

# Exact-match Whisper silence hallucinations to drop safely
HALLUCINATION_EXACT = {
    "谢谢观看",
    "感谢观看",
    "请不吝点赞订阅转发打赏支持明镜与点点栏目",
    "字幕由索兰娅提供",
    "中文字幕由",
    "谢谢大家",
    "Thank you for watching.",
    "Thanks for watching.",
    "Thank you.",
    "You",
    "you",
    "Bye.",
    "Subtitles by the Amara.org community",
}

HALLUCINATION_SUBSTRINGS = (
    "请不吝点赞",
    "明镜与点点",
    "字幕由",
    "Amara.org",
    "MBC 뉴스",
    "ご視聴ありがとうございました",
)


@dataclass
class ASRResult:
    text: str
    lang: str
    lang_prob: float
    elapsed_s: float
    raw_peak: float
    norm_peak: float
    engine: str


def preprocess_audio(pcm_bytes: bytes, sample_rate: int = 16000) -> tuple[np.ndarray, float, float]:
    """Clean and normalize 16-bit mono PCM for ASR."""
    raw = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0
    if raw.size == 0:
        return raw, 0.0, 0.0

    raw_peak = float(np.max(np.abs(raw)))

    # 1. Remove DC offset
    x = raw - float(np.mean(raw))

    # 2. First-order 80 Hz high-pass filter (removes button-press thump & low hum)
    # y[n] = a * (y[n-1] + x[n] - x[n-1])
    # Vectorized via simple difference + short moving baseline subtraction (fast & phase-clean)
    win = max(int(sample_rate / 80), 32)
    if x.size > win:
        csum = np.cumsum(np.insert(x, 0, 0.0))
        ma = (csum[win:] - csum[:-win]) / float(win)
        pad_l = win // 2
        pad_r = x.size - ma.size - pad_l
        baseline = np.pad(ma, (pad_l, max(pad_r, 0)), mode="edge")[: x.size]
        x = x - baseline

    # 3. Smart AGC: gently lift quiet speech toward 0.72 peak (cap gain at 8x so noise stays low)
    p995 = float(np.percentile(np.abs(x), 99.5))
    rms = float(np.sqrt(np.mean(x * x)))
    if p995 > 0.008 and rms > 0.002:
        gain = min(0.72 / p995, 8.0)
        if gain > 1.05 or gain < 0.95:
            x = x * gain
        # Soft-limit any transient spikes (button clicks) without harsh clipping
        max_abs = float(np.max(np.abs(x)))
        if max_abs > 0.92:
            x = np.tanh(x * 1.1) / np.tanh(1.1)
        x = np.clip(x, -0.95, 0.95)

    norm_peak = float(np.max(np.abs(x)))

    # 4. Pad 160ms silence before & after so first/last syllable is never truncated
    pad_n = int(sample_rate * 0.16)
    x = np.pad(x, (pad_n, pad_n), mode="constant").astype(np.float32)
    return x, raw_peak, norm_peak


def clean_asr_text(raw: str) -> str:
    text = re.sub(r"<\|[^|]+\|>", "", raw).strip()
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return ""
    if text in HALLUCINATION_EXACT:
        return ""
    for bad in HALLUCINATION_SUBSTRINGS:
        if bad in text:
            return ""
    if not re.search(r"[\w\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]", text):
        return ""
    return text


class ASREngine:
    def __init__(
        self,
        models_root: Path,
        backend: str = "auto",
        num_threads: int = 4,
        whisper_model_dir: Path | None = None,
        sensevoice_dir: Path | None = None,
        initial_prompt: str = DEFAULT_INITIAL_PROMPT,
    ) -> None:
        self.models_root = models_root
        self.num_threads = num_threads
        self.initial_prompt = initial_prompt
        self.backend_name = ""
        self._whisper = None
        self._sensevoice = None

        w_small = models_root / "faster-whisper-small"
        w_turbo = models_root / "faster-whisper-large-v3-turbo"
        s_dir = sensevoice_dir or (models_root / "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17")

        chosen = backend
        w_dir = whisper_model_dir
        if chosen == "auto":
            if w_dir and (w_dir / "model.bin").exists():
                chosen = "whisper"
            elif (w_small / "model.bin").exists():
                chosen = "whisper"
                w_dir = w_small
            elif (w_turbo / "model.bin").exists():
                chosen = "whisper"
                w_dir = w_turbo
            elif (s_dir / "model.int8.onnx").exists():
                chosen = "sensevoice"
            else:
                # Fresh Windows/macOS/Linux machine: auto-download faster-whisper-small!
                chosen = "whisper"
                w_dir = w_small
        elif chosen == "whisper-small":
            chosen = "whisper"
            w_dir = w_small
        elif chosen == "whisper-turbo":
            chosen = "whisper"
            w_dir = w_turbo
        elif chosen == "whisper" and w_dir is None:
            w_dir = w_small if (w_small / "model.bin").exists() else w_turbo

        if chosen == "whisper":
            assert w_dir is not None
            if not (w_dir / "model.bin").exists():
                repo = (
                    "mobiuslabsgmbh/faster-whisper-large-v3-turbo"
                    if "turbo" in w_dir.name
                    else "Systran/faster-whisper-small"
                )
                print(f"[ASR] Downloading {repo} to {w_dir} (first-time setup)...", flush=True)
                from huggingface_hub import snapshot_download

                w_dir.mkdir(parents=True, exist_ok=True)
                snapshot_download(repo, local_dir=str(w_dir))
            self._load_whisper(w_dir)
        else:
            self._load_sensevoice(s_dir)

    def _load_whisper(self, model_dir: Path) -> None:
        from faster_whisper import WhisperModel

        print(
            f"[ASR] Loading faster-whisper model: {model_dir.name} (int8, threads={self.num_threads})...",
            flush=True,
        )
        t0 = time.monotonic()
        self._whisper = WhisperModel(
            str(model_dir),
            device="cpu",
            compute_type="int8",
            cpu_threads=self.num_threads,
            num_workers=1,
            local_files_only=True,
        )
        self.backend_name = f"whisper:{model_dir.name}"
        print(f"[ASR] {self.backend_name} ready in {time.monotonic() - t0:.2f}s", flush=True)

    def _load_sensevoice(self, model_dir: Path) -> None:
        import sherpa_onnx

        model_int8 = model_dir / "model.int8.onnx"
        model_fp32 = model_dir / "model.onnx"
        model_path = model_int8 if model_int8.exists() else model_fp32
        tokens_path = model_dir / "tokens.txt"
        if not model_path.exists() or not tokens_path.exists():
            raise FileNotFoundError(f"SenseVoice model files not found in {model_dir}")

        print(
            f"[ASR] Loading SenseVoice model: {model_dir.name}/{model_path.name} (threads={self.num_threads})...",
            flush=True,
        )
        t0 = time.monotonic()
        self._sensevoice = sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=str(model_path),
            tokens=str(tokens_path),
            num_threads=self.num_threads,
            use_itn=True,
            language="auto",
            debug=False,
        )
        self.backend_name = f"sensevoice:{model_dir.name}"
        print(f"[ASR] {self.backend_name} ready in {time.monotonic() - t0:.2f}s", flush=True)

    def transcribe(self, pcm_bytes: bytes, sample_rate: int = 16000) -> ASRResult:
        samples, raw_peak, norm_peak = preprocess_audio(pcm_bytes, sample_rate=sample_rate)
        t0 = time.monotonic()

        # Skip near-silent recordings immediately
        if samples.size == 0 or raw_peak < 0.004:
            return ASRResult("", "none", 0.0, 0.0, raw_peak, norm_peak, self.backend_name)

        if self._whisper is not None:
            segments, info = self._whisper.transcribe(
                samples,
                language=None,  # Auto-detect Mandarin, English, or code-switching
                task="transcribe",
                beam_size=3,
                best_of=3,
                temperature=0.0,
                without_timestamps=True,
                condition_on_previous_text=False,
                initial_prompt=self.initial_prompt,
                vad_filter=True,
                vad_parameters={
                    "threshold": 0.40,
                    "min_speech_duration_ms": 120,
                    "min_silence_duration_ms": 350,
                    "speech_pad_ms": 200,
                },
                no_speech_threshold=0.60,
                log_prob_threshold=-1.0,
                compression_ratio_threshold=2.2,
            )
            parts = [seg.text.strip() for seg in segments if seg.text and seg.text.strip()]
            text = clean_asr_text(" ".join(parts))
            elapsed = time.monotonic() - t0
            return ASRResult(
                text=text,
                lang=getattr(info, "language", "auto") or "auto",
                lang_prob=float(getattr(info, "language_probability", 0.0) or 0.0),
                elapsed_s=elapsed,
                raw_peak=raw_peak,
                norm_peak=norm_peak,
                engine=self.backend_name,
            )

        assert self._sensevoice is not None
        stream = self._sensevoice.create_stream()
        stream.accept_waveform(sample_rate, samples)
        self._sensevoice.decode_stream(stream)
        text = clean_asr_text(stream.result.text)
        elapsed = time.monotonic() - t0
        return ASRResult(
            text=text,
            lang="auto",
            lang_prob=1.0,
            elapsed_s=elapsed,
            raw_peak=raw_peak,
            norm_peak=norm_peak,
            engine=self.backend_name,
        )
