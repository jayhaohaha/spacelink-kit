#!/usr/bin/env python3
"""Configure optional Cloud ASR (OpenAI / Groq / SiliconFlow / custom OpenAI-compatible)
with automatic local offline fallback.

Secrets are written ONLY to ~/.config/spacelink-voice/asr_cloud.json (chmod 600)
and are never printed to stdout or committed to git.
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from pathlib import Path

from asr_engine import CLOUD_ASR_CONFIG_FILE, CLOUD_PRESETS, load_cloud_asr_config


def save_cloud_config(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Configure Cloud ASR primary + automatic local fallback (OpenAI / Groq / SiliconFlow / custom)"
    )
    parser.add_argument(
        "--file",
        type=Path,
        default=CLOUD_ASR_CONFIG_FILE,
        help=f"Config path (default: {CLOUD_ASR_CONFIG_FILE})",
    )
    parser.add_argument(
        "--provider",
        choices=(*CLOUD_PRESETS.keys(), "custom"),
        help="Cloud ASR preset (openai, openai-mini, groq, groq-large, siliconflow, custom)",
    )
    parser.add_argument("--base-url", help="Override API base URL (e.g. https://api.openai.com/v1)")
    parser.add_argument("--model", help="Override transcription model name")
    parser.add_argument("--language", default="zh", help="Language hint (default: zh; or auto/en)")
    parser.add_argument("--timeout", type=float, default=12.0, help="HTTP timeout seconds before local fallback")
    parser.add_argument("--disable", action="store_true", help="Disable cloud ASR and use local offline only")
    parser.add_argument("--status", action="store_true", help="Show current cloud ASR configuration (hides API key)")
    args = parser.parse_args(argv)

    if args.status:
        cfg = load_cloud_asr_config(args.file)
        if cfg is None:
            print("Cloud ASR: OFF (local offline ASR only)")
        else:
            print(
                f"Cloud ASR: ON | provider={cfg.provider} | model={cfg.model} | "
                f"base_url={cfg.base_url} | lang={cfg.language} | timeout={cfg.timeout_s}s | api_key=***"
            )
        return 0

    if args.disable:
        if args.file.exists():
            args.file.unlink()
            print(f"[OK] Removed {args.file}; reverted to local offline ASR only.")
        else:
            print("[OK] Cloud ASR was already disabled.")
        return 0

    provider = args.provider
    if not provider:
        print("Select Cloud ASR provider:")
        print("  1) openai       - OpenAI gpt-4o-transcribe (highest ZH+EN accuracy)")
        print("  2) groq         - Groq whisper-large-v3-turbo (free tier, ~0.3s ultra-fast)")
        print("  3) groq-large   - Groq whisper-large-v3 (free tier, maximum Whisper accuracy)")
        print("  4) siliconflow  - SiliconFlow FunAudioLLM/SenseVoiceSmall (CN low-latency)")
        print("  5) custom       - Any OpenAI-compatible /v1/audio/transcriptions relay")
        choice = input("Choice [1-5, default 1]: ").strip() or "1"
        mapping = {"1": "openai", "2": "groq", "3": "groq-large", "4": "siliconflow", "5": "custom"}
        provider = mapping.get(choice, choice if choice in (*CLOUD_PRESETS.keys(), "custom") else "openai")

    def_url, def_model = CLOUD_PRESETS.get(provider, ("https://api.openai.com/v1", "gpt-4o-transcribe"))
    base_url = (args.base_url or "").strip()
    model = (args.model or "").strip()
    if provider == "custom":
        if not base_url:
            base_url = input(f"OpenAI-compatible Base URL [{def_url}]: ").strip() or def_url
        if not model:
            model = input(f"Model name [{def_model}]: ").strip() or def_model
    else:
        base_url = base_url or def_url
        model = model or def_model

    api_key = getpass.getpass(f"Paste API key for {provider} (hidden): ").strip()
    if not api_key:
        print("[ERROR] API key cannot be empty.", file=sys.stderr)
        return 1

    payload = {
        "enabled": True,
        "provider": provider,
        "base_url": base_url.rstrip("/"),
        "model": model,
        "language": args.language,
        "timeout_s": args.timeout,
        "api_key": api_key,
    }
    save_cloud_config(args.file, payload)
    print(
        f"[OK] Saved Cloud ASR config to {args.file} (chmod 600): "
        f"provider={provider}, model={model}, lang={args.language} (automatic local fallback enabled)."
    )
    print("Restart spacelink-voice (or your daemon) for the new cloud ASR to take effect.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
