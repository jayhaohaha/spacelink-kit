#!/usr/bin/env python3
"""High-precision bilingual (Mandarin + English + code-switching) ASR engine for Spacelink.

Features:
- Audio frontend cleanup: DC removal, 80Hz high-pass filter (removes button clicks/rub),
  smart AGC normalization (boosts quiet voices without amplifying pure noise),
  and 160ms leading/trailing silence padding (prevents clipped first/last syllables).
- Optional Cloud ASR primary backend (OpenAI gpt-4o-transcribe, Groq whisper-large-v3,
  SiliconFlow, or any OpenAI-compatible `/audio/transcriptions` endpoint) configured via
  `~/.config/spacelink-voice/asr_cloud.json` (mode 0600) or env vars.
- Seamless automatic fallback to local offline ASR (`faster-whisper` / `SenseVoice`)
  whenever cloud ASR is unconfigured, offline, rate-limited, or times out.
"""
from __future__ import annotations

import io
import json
import os
import re
import time
import urllib.error
import urllib.request
import uuid
import wave
from dataclasses import dataclass
from pathlib import Path

import numpy as np

CLOUD_ASR_CONFIG_FILE = Path.home() / ".config" / "spacelink-voice" / "asr_cloud.json"

CLOUD_PRESETS: dict[str, tuple[str, str]] = {
    "openai": ("https://api.openai.com/v1", "gpt-4o-transcribe"),
    "openai-mini": ("https://api.openai.com/v1", "gpt-4o-mini-transcribe"),
    "groq": ("https://api.groq.com/openai/v1", "whisper-large-v3-turbo"),
    "groq-large": ("https://api.groq.com/openai/v1", "whisper-large-v3"),
    "siliconflow": ("https://api.siliconflow.cn/v1", "FunAudioLLM/SenseVoiceSmall"),
}

# Bilingual prompt biases ASR toward Simplified Chinese + accurate English & technical terms
DEFAULT_INITIAL_PROMPT = (
    "以下是简体中文与英文混合的日常对话、技术交流与编程指令，请输出准确的简体中文和英文专有名词："
    "Spacelink, AI Passport, Wi-Fi, eduroam, OTA, VPS, SSH, GitHub, PR, Commit, "
    "Python, Linux, Ubuntu, macOS, Windows, iPhone, Type-C, Antigravity, Gemini, "
    "Codex, ChatGPT, Claude, Fail2Ban, 独立账号, 串屏, 翻页, 配网, 等会, 怎么."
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


@dataclass(frozen=True)
class CloudASRConfig:
    provider: str
    base_url: str
    api_key: str
    model: str
    language: str = "zh"
    timeout_s: float = 12.0


def load_cloud_asr_config(config_file: Path | None = None) -> CloudASRConfig | None:
    """Load optional cloud ASR config from env vars or ~/.config/spacelink-voice/asr_cloud.json."""
    env_key = os.environ.get("SPACELINK_ASR_API_KEY", "").strip()
    if env_key:
        provider = os.environ.get("SPACELINK_ASR_PROVIDER", "openai").strip().lower()
        def_url, def_model = CLOUD_PRESETS.get(provider, CLOUD_PRESETS["openai"])
        base_url = os.environ.get("SPACELINK_ASR_BASE_URL", def_url).strip().rstrip("/")
        model = os.environ.get("SPACELINK_ASR_MODEL", def_model).strip()
        language = os.environ.get("SPACELINK_ASR_LANG", "zh").strip()
        timeout_s = float(os.environ.get("SPACELINK_ASR_TIMEOUT", "12"))
        return CloudASRConfig(
            provider=provider,
            base_url=base_url,
            api_key=env_key,
            model=model,
            language=language,
            timeout_s=timeout_s,
        )

    cf = config_file if config_file is not None else CLOUD_ASR_CONFIG_FILE
    if not cf.is_file():
        return None
    try:
        data = json.loads(cf.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not data.get("enabled", True):
            return None
        api_key = str(data.get("api_key", "")).strip()
        if not api_key:
            return None
        provider = str(data.get("provider", "openai")).strip().lower()
        def_url, def_model = CLOUD_PRESETS.get(provider, CLOUD_PRESETS["openai"])
        base_url = str(data.get("base_url") or def_url).strip().rstrip("/")
        model = str(data.get("model") or def_model).strip()
        language = str(data.get("language", "zh")).strip()
        timeout_s = float(data.get("timeout_s", 12.0))
        return CloudASRConfig(
            provider=provider,
            base_url=base_url,
            api_key=api_key,
            model=model,
            language=language,
            timeout_s=timeout_s,
        )
    except Exception as exc:
        print(f"[ASR][CLOUD] Failed to parse {cf}: {exc}", flush=True)
        return None


def float32_to_wav_bytes(samples: np.ndarray, sample_rate: int = 16000) -> bytes:
    clipped = np.clip(samples, -1.0, 1.0)
    pcm16 = (clipped * 32767.0).astype("<i2").tobytes()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm16)
    return buf.getvalue()


def _build_multipart_form(
    fields: list[tuple[str, str]],
    file_field: tuple[str, str, str, bytes],
) -> tuple[bytes, str]:
    boundary = f"----SpacelinkASR{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for name, val in fields:
        chunks.append(f"--{boundary}\r\n".encode("ascii"))
        chunks.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("ascii"))
        chunks.append(val.encode("utf-8"))
        chunks.append(b"\r\n")

    fname_key, filename, content_type, data = file_field
    chunks.append(f"--{boundary}\r\n".encode("ascii"))
    chunks.append(
        f'Content-Disposition: form-data; name="{fname_key}"; filename="{filename}"\r\n'.encode("ascii")
    )
    chunks.append(f"Content-Type: {content_type}\r\n\r\n".encode("ascii"))
    chunks.append(data)
    chunks.append(f"\r\n--{boundary}--\r\n".encode("ascii"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def transcribe_cloud_openai_compat(
    cfg: CloudASRConfig,
    samples: np.ndarray,
    sample_rate: int,
    prompt: str,
) -> str:
    """POST cleaned WAV audio to an OpenAI-compatible /audio/transcriptions endpoint."""
    wav_bytes = float32_to_wav_bytes(samples, sample_rate=sample_rate)
    fields: list[tuple[str, str]] = [
        ("model", cfg.model),
        ("response_format", "json"),
        ("temperature", "0"),
    ]
    if cfg.language and cfg.language.lower() != "auto":
        fields.append(("language", cfg.language))
    if prompt:
        fields.append(("prompt", prompt))

    body, content_type = _build_multipart_form(
        fields=fields,
        file_field=("file", "speech.wav", "audio/wav", wav_bytes),
    )
    url = f"{cfg.base_url}/audio/transcriptions"
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {cfg.api_key}",
            "Content-Type": content_type,
            "User-Agent": "spacelink-kit/6.4",
        },
    )
    with urllib.request.urlopen(req, timeout=cfg.timeout_s) as resp:
        raw = resp.read().decode("utf-8", errors="replace").strip()
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict) and isinstance(parsed.get("text"), str):
            return parsed["text"]
    except json.JSONDecodeError:
        pass
    return raw


def preprocess_audio(pcm_bytes: bytes, sample_rate: int = 16000) -> tuple[np.ndarray, float, float]:
    """Clean and normalize 16-bit mono PCM for ASR."""
    raw = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0
    if raw.size == 0:
        return raw, 0.0, 0.0

    raw_peak = float(np.max(np.abs(raw)))

    # 1. Remove DC offset
    x = raw - float(np.mean(raw))

    # 2. First-order 80 Hz high-pass filter (removes button-press thump & low hum)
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
        language: str = "zh",
        cloud_config: CloudASRConfig | None = None,
        cloud_config_file: Path | None = None,
        disable_cloud: bool = False,
    ) -> None:
        self.models_root = models_root
        self.num_threads = num_threads
        self.initial_prompt = initial_prompt
        self.language = (language or os.environ.get("SPACELINK_ASR_LANG", "zh")).strip().lower()
        self.backend_name = ""
        self._whisper = None
        self._sensevoice = None
        self.cloud_cfg: CloudASRConfig | None = (
            None
            if disable_cloud
            else (cloud_config if cloud_config is not None else load_cloud_asr_config(cloud_config_file))
        )

        w_small = models_root / "faster-whisper-small"
        w_turbo = models_root / "faster-whisper-large-v3-turbo"
        s_dir = sensevoice_dir or (models_root / "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17")

        chosen = backend
        w_dir = whisper_model_dir
        if chosen == "auto":
            env_backend = os.environ.get("SPACELINK_ASR_BACKEND", "").strip().lower()
            if env_backend in ("sensevoice", "whisper", "whisper-small", "whisper-turbo"):
                chosen = env_backend
        if chosen == "auto":
            if w_dir and (w_dir / "model.bin").exists():
                chosen = "whisper"
            elif (w_turbo / "model.bin").exists():
                chosen = "whisper"
                w_dir = w_turbo
            elif (s_dir / "model.int8.onnx").exists():
                # Prefer SenseVoiceSmall over whisper-small when installed: 10x faster on CPU
                # and much stronger on Mandarin/English code-switching!
                chosen = "sensevoice"
            elif (w_small / "model.bin").exists():
                chosen = "whisper"
                w_dir = w_small
            else:
                chosen = "whisper"
                w_dir = w_small
        elif chosen == "whisper-small":
            chosen = "whisper"
            w_dir = w_small
        elif chosen == "whisper-turbo":
            chosen = "whisper"
            w_dir = w_turbo
        elif chosen == "whisper" and w_dir is None:
            w_dir = w_turbo if (w_turbo / "model.bin").exists() else w_small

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

        if self.cloud_cfg is not None:
            print(
                f"[ASR] Cloud primary enabled: {self.cloud_cfg.provider}:{self.cloud_cfg.model} "
                f"(lang={self.cloud_cfg.language}, fallback={self.backend_name})",
                flush=True,
            )

    def _load_whisper(self, model_dir: Path) -> None:
        from faster_whisper import WhisperModel

        print(
            f"[ASR] Loading faster-whisper model: {model_dir.name} (int8, threads={self.num_threads}, lang={self.language})...",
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

    def _transcribe_local(
        self,
        samples: np.ndarray,
        sample_rate: int,
        raw_peak: float,
        norm_peak: float,
        t0: float,
    ) -> ASRResult:
        if self._whisper is not None:
            lang_arg = None if self.language in ("", "auto") else self.language
            dur_s = samples.size / float(sample_rate) if sample_rate > 0 else 0.0
            # Push-to-talk clips (<20s) are already user-gated: disabling aggressive VAD avoids
            # slicing quiet syllables and dropping words mid-sentence; keep gentle VAD for >20s.
            use_vad = dur_s > 20.0
            segments, info = self._whisper.transcribe(
                samples,
                language=lang_arg,
                task="transcribe",
                beam_size=5,
                best_of=5,
                temperature=0.0,
                without_timestamps=True,
                condition_on_previous_text=True,
                initial_prompt=self.initial_prompt,
                vad_filter=use_vad,
                vad_parameters={
                    "threshold": 0.22,
                    "min_speech_duration_ms": 80,
                    "min_silence_duration_ms": 800,
                    "speech_pad_ms": 350,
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
                lang=getattr(info, "language", self.language or "auto") or "auto",
                lang_prob=float(getattr(info, "language_probability", 1.0) or 1.0),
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

    def transcribe(self, pcm_bytes: bytes, sample_rate: int = 16000) -> ASRResult:
        samples, raw_peak, norm_peak = preprocess_audio(pcm_bytes, sample_rate=sample_rate)
        t0 = time.monotonic()

        # Skip near-silent recordings immediately
        if samples.size == 0 or raw_peak < 0.004:
            return ASRResult("", "none", 0.0, 0.0, raw_peak, norm_peak, self.backend_name)

        # 1. Try cloud ASR primary if configured (fast + highest accuracy), fall back seamlessly on any error
        if self.cloud_cfg is not None:
            try:
                raw_txt = transcribe_cloud_openai_compat(
                    self.cloud_cfg,
                    samples,
                    sample_rate=sample_rate,
                    prompt=self.initial_prompt,
                )
                text = clean_asr_text(raw_txt)
                elapsed = time.monotonic() - t0
                return ASRResult(
                    text=text,
                    lang=self.cloud_cfg.language or "auto",
                    lang_prob=1.0,
                    elapsed_s=elapsed,
                    raw_peak=raw_peak,
                    norm_peak=norm_peak,
                    engine=f"cloud:{self.cloud_cfg.provider}:{self.cloud_cfg.model}",
                )
            except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError, ValueError) as exc:
                print(
                    f"[ASR][CLOUD] {self.cloud_cfg.provider} failed ({exc}); falling back to {self.backend_name}",
                    flush=True,
                )

        # 2. Local offline fallback
        return self._transcribe_local(samples, sample_rate, raw_peak, norm_peak, t0)
