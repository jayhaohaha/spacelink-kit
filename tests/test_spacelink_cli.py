#!/usr/bin/env python3
"""Unit tests for spacelink.py unified CLI, doctor JSON output, and repo hygiene."""
from __future__ import annotations

import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

import spacelink  # noqa: E402


class SpacelinkCliTests(unittest.TestCase):
    def test_doctor_json_has_expected_schema(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = spacelink.main(["doctor", "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertIn("platform", data)
        self.assertIn("python", data)
        self.assertTrue(data["bundled_bsp_present"])
        self.assertIn("auth_token", data)
        self.assertIn("usb_device", data)
        self.assertIn("tools", data)
        self.assertIn("issues", data)
        # Never leak raw auth_token content in doctor output
        self.assertNotIn("token_value", data["auth_token"])

    def test_required_ai_onboarding_and_bsp_files_exist(self) -> None:
        required = [
            "AGENTS.md",
            "CLAUDE.md",
            "README.md",
            "README.zh-CN.md",
            "LICENSE",
            "spacelink.py",
            "skills/spacelink-setup/SKILL.md",
            "firmware/CMakeLists.txt",
            "firmware/components/bsp/CMakeLists.txt",
            "firmware/components/bsp/LICENSE",
            "vps/spacelink_router.py",
            "vps/manage_users.py",
            "vps/provision_guest.sh",
            "vps/users.example.json",
            "scripts/setup_vps.sh",
            ".github/workflows/ci.yml",
        ]
        for rel in required:
            self.assertTrue((REPO_ROOT / rel).is_file(), f"Missing required file: {rel}")


if __name__ == "__main__":
    unittest.main()
