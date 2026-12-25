---
name: spacelink-setup
description: Zero-to-one setup, flashing, pairing, and Bring-Your-Own-VPS multi-user deployment for FoloToy AI Passport / Spacelink (ESP32-C3) hardware controllers using spacelink-kit. Use when a user wants to configure a Spacelink card, flash v6.4 firmware, install the voice daemon on Linux/macOS/Windows, set up their own VPS multi-device router, or create an isolated guest channel.
---

# Spacelink Zero-to-One Setup Skill

Follow the canonical runbook in [AGENTS.md](../../AGENTS.md) at the repository root.

## Mandatory Execution Order
1. **Diagnose first**: run `python3 spacelink.py doctor --json` and inspect OS, USB port permissions, venv, ESP-IDF, and available AI CLIs.
2. **Protect hardware identity**: never run `esptool erase_flash`. Always use `python3 spacelink.py flash`, which backs up `nvs@0x9000` (24 KB) and `cardid@0x356000` (16 KB) with SHA-256 before writing the dual-slot OTA layout.
3. **Never leak secrets or personal endpoints**: keep all tokens and SSH keys under `~/.config/spacelink-voice/` (`chmod 600`). Never sync the host's personal/campus Wi-Fi onto a guest card.
4. **Pick the exact workflow**:
   - Local USB/LAN only -> `setup-host` -> `pair` -> `run`
   - Personal multi-PC VPS -> `vps-setup` -> `setup-host` -> `pair --vps <HOST>:18765`
   - Isolated guest channel -> `vps-guest <id> <port> <vps_host>` -> `pair --token-file ~/.config/spacelink-voice/guests/<id>/auth_token --vps <HOST>:18765` (without `--sync-active-wifi`)
   - Firmware update over air -> `ota --prefer wifi`
5. **Verify**: confirm `python3 spacelink.py pair --status-only` returns `ver=6.4`, check host/VPS service status, and run `python3 spacelink.py test` if any code was modified.
