# Spacelink Kit

**Zero-to-one, AI-agent-ready toolkit** that turns a **FoloToy AI Passport / Spacelink (ESP32-C3, 8 MB Flash, no PSRAM)** into a pocket wireless bidirectional AI voice controller, headless agent trigger (`AI BG`), and speech reader — working across **Linux, macOS, and Windows**, over USB, LAN Wi-Fi, or **your own multi-PC / multi-user isolated VPS**.

- **中文完整指南**: [README.zh-CN.md](README.zh-CN.md)
- **AI Agent Runbook**: [AGENTS.md](AGENTS.md) / [CLAUDE.md](CLAUDE.md) / [SKILL.md](skills/spacelink-setup/SKILL.md)
- **Hardware Safety**: [docs/HARDWARE_SAFETY.md](docs/HARDWARE_SAFETY.md)
- **Multi-User BYO-VPS Guide**: [docs/MULTI_USER_VPS.md](docs/MULTI_USER_VPS.md)
- **License**: [MIT](LICENSE) (includes bundled MIT-licensed FoloToy ESP32-C3 BSP — **zero private repo dependencies!**)

---

## 30-Second AI-Assisted Setup (Recommended)

Point **Antigravity, OpenAI Codex, Claude Code, or Cursor** directly at this repository and paste:

> **Prompt for your AI Agent:**
>
> *"Clone `https://github.com/jayhaohaha/spacelink-kit.git`, read `AGENTS.md`, run `python3 spacelink.py doctor --json`, and guide me through setting up my Spacelink card and computer (and optionally my own VPS)."*

Because `spacelink-kit` bundles the MIT ESP32-C3 BSP, a unified CLI (`spacelink.py`), structured `doctor --json` diagnostics, and explicit hardware safety contracts in `AGENTS.md`, any AI coding agent can take a brand-new factory card all the way to live voice control without guessing.

---

## What Makes This Kit Standalone & Production-Ready

- **Truly Self-Contained Firmware Build**: Bundles the MIT-licensed FoloToy ESP32-C3 BSP (`firmware/components/bsp/`), so anyone can compile and flash v6.4 from scratch with ESP-IDF 5.5 — no external private SDK required.
- **Hardware-Guarded Flashing (`spacelink.py flash`)**: Automatically backs up unique factory `nvs@0x9000` (24 KB) and `cardid@0x356000` (16 KB) with SHA-256 verification before writing the dual-slot A/B OTA layout (`factory` + `ota_0` + `ota_1`, 6s rollback guard).
- **One Unified CLI (`spacelink.py`)**: Replaces scattered scripts with `doctor`, `setup-host`, `flash`, `pair`, `vps-setup`, `vps-guest`, `ota`, `run`, and `test`.
- **Bring Your Own VPS + Strict Multi-User Isolation**:
  - Zero hardcoded VPS addresses or secrets in this repository.
  - Each user gets a unique 32-char `auth_token` and an exclusive list of personal computers (`users.json`).
  - Long-press `DOWN` switches freely among **your own** computers (`MAC` ↔ `LNX` ↔ `WIN`) while never seeing or reaching anyone else's machines.
  - Built-in `vps-guest` command mints **sandboxed tunnel-only SSH users** (`slv-<name>`, `/usr/sbin/nologin`, `PermitListen 127.0.0.1:<port>`, `PermitOpen none`) so you can safely share one VPS with friends without granting shell access or risking cross-talk.
- **Rock-Solid Remote Experience**:
  - Instant stale-session eviction + TCP keepalive on Wi-Fi switches (zero ghost-session stutter).
  - Active recording heartbeats + single-write coalesced Wi-Fi/VPS page flips.
  - Native Linux `xprop` window detection supporting **Antigravity**, **Codex CLI / ChatGPT Desktop**, and **Claude Code**.
  - Background USB Wi-Fi Plug-to-Share never overwrites another user's `auth_token` by default.

---

## Architecture

```mermaid
flowchart LR
    Card["Spacelink Card (ESP32-C3 v6.4)\nUSB / Wi-Fi / 802.1X / SoftAP"]
    VPS["Your Own VPS (:18765)\nvps/spacelink_router.py\nPer-User Token Routing (users.json)"]
    PC1["Your Mac (:18801)\nhost/voice_daemon.py"]
    PC2["Your Linux (:18802)\nhost/voice_daemon.py"]
    Guest["Guest PC (:18805)\nslv-guest SSH Sandbox"]

    Card -- "SLV1 + PKT_AUTH(user_token)" --> VPS
    VPS -- "User A only" --> PC1
    VPS -- "User A only" --> PC2
    VPS -- "Guest token only" --> Guest
```

---

## Manual Quick Start

### 1. Clone & Inspect
```bash
git clone https://github.com/jayhaohaha/spacelink-kit.git
cd spacelink-kit
python3 spacelink.py doctor
```

### 2. Install Host Suite (Linux / macOS / Windows)
```bash
# Cross-platform unified command:
python3 spacelink.py setup-host

# Or use the OS launcher scripts:
#   Linux:   bash scripts/install_linux.sh
#   macOS:   bash scripts/install_macos.command
#   Windows: scripts\install_windows.bat
```
- **Linux X11 dependencies**: `sudo apt install -y xclip xdotool x11-utils python3-venv fonts-noto-cjk`
- **macOS permission**: `System Settings -> Privacy & Security -> Accessibility -> enable Terminal`

### 3. (Brand-New Card Only) Build & Safely Flash v6.4 Firmware
Requires [ESP-IDF 5.5.3](https://docs.espressif.com/projects/esp-idf/) installed at `~/esp-idf` (or pass `--idf-path`):
```bash
python3 spacelink.py flash
```
*(Automatically backs up `nvs@0x9000` + `cardid@0x356000` before flashing and verifies `ver=6.4` on boot.)*

### 4. Pair Your Card (Local LAN or Your Own VPS)
- **Local USB / LAN Wi-Fi only**:
  ```bash
  python3 spacelink.py pair --sync-active-wifi --wait-wifi 12
  python3 spacelink.py run
  ```
- **Bring Your Own VPS (Multi-PC Remote Control)**:
  ```bash
  # Interactive wizard deploys the router onto YOUR VPS and creates your account
  python3 spacelink.py vps-setup
  ```
- **Add an Isolated Guest Channel on Your VPS**:
  ```bash
  python3 spacelink.py vps-guest alice 18805 <YOUR_VPS_IP> <SSH_PORT>
  ```
  See [docs/MULTI_USER_VPS.md](docs/MULTI_USER_VPS.md) for the full multi-PC and guest handover guide.

---

## Card Controls (Right Edge Buttons, Top to Bottom)

| Button | Home (`VOICE`) | Review (`CHECK`) | Reply (`AI`) | Wi-Fi Setup |
|---|---|---|---|---|
| **`UP` (Top)** | Tap: Mute / Read-Aloud (or exit `THINK`)<br>Hold: Cycle mode (`REVIEW` → `DIRECT` → `INSTANT` → `AI BG`)<br>Double-tap: Reopen last reply<br>During REC: Cancel | Tap: Cancel draft | Tap: Prev page (or Mute on page 1)<br>Hold: Back to Home | Exit portal |
| **`DOWN` (Middle)** | Click: Hands-free talk<br>**Double-click**: Open `Spacelink-Setup` phone portal<br>**Hold**: Switch among **your own** PCs on VPS (or Mic Gain locally) | Tap: Next page / Re-record | Tap: Next page<br>**Hold**: Mute / Read-Aloud anytime | Exit portal |
| **`OK` (Bottom)** | Hold to talk (release to transcribe) | Tap: Confirm & send<br>Hold: Discard & re-record | Hold: Interrupt TTS & reply by voice | Exit portal |

---

## Testing & Verification

```bash
python3 spacelink.py test
```

## Acknowledgments
- Upstream voice firmware & host daemon architecture: [cnsunfishegg/spacelink-voice](https://github.com/cnsunfishegg/spacelink-voice)
- MIT-licensed ESP32-C3 hardware BSP: FoloToy AI Passport / Spacelink
- Offline ASR & TTS: [faster-whisper](https://github.com/SYSTRAN/faster-whisper), [edge-tts](https://github.com/rany2/edge-tts)
