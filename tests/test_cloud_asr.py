#!/usr/bin/env python3
"""Unit tests for Cloud ASR (OpenAI-compatible multipart upload) + automatic local fallback."""
from __future__ import annotations

import http.server
import json
import os
import stat
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "host"))

import asr_engine  # noqa: E402
import configure_asr  # noqa: E402


class _MockASRHandler(http.server.BaseHTTPRequestHandler):
    mode = "ok"
    last_auth = ""
    last_body = b""

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        _MockASRHandler.last_auth = self.headers.get("Authorization", "")
        _MockASRHandler.last_body = self.rfile.read(length)
        if self.path != "/v1/audio/transcriptions":
            self.send_response(404)
            self.end_headers()
            return
        if _MockASRHandler.mode == "error":
            self.send_response(503)
            self.end_headers()
            self.wfile.write(b'{"error": "overloaded"}')
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"text": "测试云端识别 Spacelink VPS 独立账号"}).encode("utf-8"))


class CloudASRTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name)
        self.server = http.server.HTTPServer(("127.0.0.1", 0), _MockASRHandler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.tmpdir.cleanup()

    def _make_tone_pcm(self, dur_s: float = 0.5, sr: int = 16000) -> bytes:
        t = np.linspace(0, dur_s, int(sr * dur_s), endpoint=False)
        sig = (0.3 * np.sin(2.0 * np.pi * 440.0 * t) * 32767.0).astype("<i2")
        return sig.tobytes()

    def test_cloud_primary_success_and_automatic_local_fallback(self) -> None:
        cfg_file = self.tmp / "asr_cloud.json"
        configure_asr.save_cloud_config(
            cfg_file,
            {
                "enabled": True,
                "provider": "openai",
                "base_url": f"http://127.0.0.1:{self.port}/v1",
                "model": "gpt-4o-transcribe",
                "language": "zh",
                "timeout_s": 5.0,
                "api_key": "sk-test-secret-key-1234",
            },
        )
        self.assertEqual(stat.S_IMODE(os.stat(cfg_file).st_mode), 0o600)

        cfg = asr_engine.load_cloud_asr_config(cfg_file)
        self.assertIsNotNone(cfg)
        assert cfg is not None

        # Construct ASREngine bypassing real WhisperModel weight load
        fake_local = mock.MagicMock()
        seg = mock.MagicMock()
        seg.text = "本地兜底识别结果"
        info = mock.MagicMock()
        info.language = "zh"
        info.language_probability = 0.99
        fake_local.transcribe.return_value = ([seg], info)

        eng = asr_engine.ASREngine.__new__(asr_engine.ASREngine)
        eng.models_root = self.tmp
        eng.num_threads = 2
        eng.initial_prompt = "test prompt"
        eng.language = "zh"
        eng.backend_name = "whisper:faster-whisper-small"
        eng._whisper = fake_local
        eng._sensevoice = None
        eng.cloud_cfg = cfg

        pcm = self._make_tone_pcm()

        # 1) Cloud succeeds -> uses cloud response, never calls local model
        _MockASRHandler.mode = "ok"
        res_ok = eng.transcribe(pcm, sample_rate=16000)
        self.assertEqual(res_ok.text, "测试云端识别 Spacelink VPS 独立账号")
        self.assertEqual(res_ok.engine, "cloud:openai:gpt-4o-transcribe")
        self.assertEqual(_MockASRHandler.last_auth, "Bearer sk-test-secret-key-1234")
        self.assertIn(b"RIFF", _MockASRHandler.last_body)
        self.assertIn(b"gpt-4o-transcribe", _MockASRHandler.last_body)
        fake_local.transcribe.assert_not_called()

        # 2) Cloud returns HTTP 503 -> seamlessly falls back to local Whisper!
        _MockASRHandler.mode = "error"
        res_fb = eng.transcribe(pcm, sample_rate=16000)
        self.assertEqual(res_fb.text, "本地兜底识别结果")
        self.assertEqual(res_fb.engine, "whisper:faster-whisper-small")
        fake_local.transcribe.assert_called_once()


if __name__ == "__main__":
    unittest.main()
