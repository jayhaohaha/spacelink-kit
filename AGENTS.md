# AGENTS.md — AI Agent Zero-to-One Setup Runbook for Spacelink Kit

This repository is engineered so **any AI coding agent** (Antigravity, OpenAI Codex, Claude Code, Cursor, etc.) can set up a user's **FoloToy AI Passport / Spacelink (ESP32-C3, 8 MB Flash, no PSRAM)** from scratch—from raw factory hardware all the way to cross-platform voice input, headless Background AI (`AI BG`), and multi-PC / multi-user isolated Bring-Your-Own-VPS remote control.

---

## 1. Non-Negotiable Safety & Privacy Rules

1. **NEVER erase, overwrite, or relocate protected factory flash partitions**:
   - `nvs` at `0x9000` (`0x6000` / 24 KB)
   - `cardid` at `0x356000` (`0x4000` / 16 KB)
   - **NEVER** run `esptool erase_flash`.
   - **ALWAYS** back up `nvs` + `cardid` with SHA-256 verification before flashing (handled automatically by `python3 spacelink.py flash`).
2. **NEVER log, print, echo, or commit secrets or personal endpoints**:
   - Never commit `auth_token`, `*.token`, `users.json`, `state.json`, SSH private keys, or personal VPS IPs.
   - Keep all secrets in `~/.config/spacelink-voice/` with `0600` permissions.
3. **NEVER leak the host's personal/campus Wi-Fi onto a guest's card**:
   - When pairing a card for **another person** (`vps-guest`), stop local `spacelink-voice.service` first, pair ONLY with `--token-file ~/.config/spacelink-voice/guests/<id>/auth_token --vps <VPS>:18765` (omit `--sync-active-wifi`), and instruct the user to unplug the guest card before restarting local `spacelink-voice.service`.
4. **Never auto-overwrite a card's `auth_token` over USB**:
   - `host/voice_daemon.py` disables USB `SLV:AUTH:` auto-sync by default for multi-user safety. Always pair explicitly via `python3 spacelink.py pair`.

---

## 2. Step 0 — Always Inspect the Environment First

Run one single machine-readable diagnostic command:

```bash
python3 spacelink.py doctor --json
```

Inspect the JSON fields:
- `platform` (`linux`, `darwin`, `win32`)
- `host_venv_ready`
- `auth_token.present` & `auth_token.fingerprint`
- `usb_device.port` & `usb_device.readable_writable`
- `esp_idf_path`
- `tools` (`xclip`, `xdotool`, `xprop`, `agy`, `codex`, `claude`)
- `issues`

### Linux Prerequisites (if `issues` flags missing tools or USB permission)
Ask the user once for `sudo` (or use `pkexec` on X11 desktop if requested) to install missing packages and add a persistent udev rule for Espressif USB-JTAG/Serial (`303a:1001`):

```bash
sudo apt update && sudo apt install -y xclip xdotool x11-utils python3-venv fonts-noto-cjk
sudo usermod -aG dialout "$USER"
printf 'SUBSYSTEM=="tty", ATTRS{idVendor}=="303a", ATTRS{idProduct}=="1001", MODE="0666"\n' | sudo tee /etc/udev/rules.d/99-espressif-spacelink.rules
sudo udevadm control --reload-rules && sudo udevadm trigger --subsystem-match=tty
```

### macOS Prerequisites
Remind the user to grant Terminal/iTerm **Accessibility** permission once:
`System Settings -> Privacy & Security -> Accessibility -> enable Terminal`

---

## 3. Decision Tree — Choose the User's Goal

Ask the user which setup they need (or follow what they asked):

### Path A: Brand-New / Factory Card -> Flash Spacelink Voice v6.4 (Zero External Private Repos!)
First check if the plugged-in card is already running v6.4:
```bash
python3 spacelink.py pair --status-only
```
- If it prints `ver=6.4`, skip flashing!
- If it prints `(no response)` or older firmware:
  1. If `esp_idf_path` is `null`, install ESP-IDF 5.5.3 for `esp32c3`:
     ```bash
     git clone --depth=1 --branch v5.5.3 --recursive --shallow-submodules https://github.com/espressif/esp-idf.git ~/esp-idf
     cd ~/esp-idf && ./install.sh esp32c3
     ```
  2. Build & safely flash (uses the **bundled MIT FoloToy BSP** in `firmware/components/bsp/`, backs up `nvs` + `cardid`, writes `0x0`, `0x8000`, `0x310000`, `0x10000`, and verifies `ver=6.4`):
     ```bash
     python3 spacelink.py flash
     ```

### Path B: Local Host Setup (USB + LAN Wi-Fi, No VPS Required)
1. Install Python venv, dependencies, and personal `auth_token`:
   ```bash
   python3 spacelink.py setup-host
   # On Linux, add --install-service to enable systemd --user autostart:
   # python3 spacelink.py setup-host --install-service
   ```
2. Plug in the user's card and pair it with their personal token (+ optional Wi-Fi):
   ```bash
   python3 spacelink.py pair --sync-active-wifi --wait-wifi 12
   ```
3. Start the host daemon (if not installed as a service):
   ```bash
   python3 spacelink.py run
   ```

### Path C: Bring Your Own VPS (Remote Control Across Your Multiple Computers)
Ask the user for **their own** VPS IP/domain, SSH port (default `22`), username, and device list (e.g., `MAC:18801,LNX:18802,WIN:18803:opt`):
1. Run the self-serve VPS wizard:
   ```bash
   python3 spacelink.py vps-setup <VPS_HOST> <SSH_PORT> <USER_ID> <BACKENDS_CSV>
   ```
   - Deploys `vps/spacelink_router.py`, `vps/manage_users.py`, and `spacelink-router.service` onto **the user's own VPS**.
   - Creates their isolated entry in `/opt/spacelink-router/users.json`.
   - Saves their unique 32-char `auth_token` to `~/.config/spacelink-voice/auth_token` (`0600`).
2. Pair the user's card over USB:
   ```bash
   python3 spacelink.py pair --vps <VPS_HOST>:18765 --sync-active-wifi --wait-wifi 12
   ```
3. On Linux, optionally install both `spacelink-voice.service` and `spacelink-tunnel.service`:
   ```bash
   python3 spacelink.py setup-host --install-service \
     --vps-host <VPS_HOST> --vps-ssh-port <SSH_PORT> --tunnel-port <ASSIGNED_PORT>
   ```
4. On each additional computer owned by **the same user**:
   - Copy the **same** personal `~/.config/spacelink-voice/auth_token` (`chmod 600`).
   - Run `python3 spacelink.py setup-host` and start `voice_daemon.py`.
   - Open that computer's dedicated SSH reverse tunnel port:
     `ssh -N -o ServerAliveInterval=15 -p <SSH_PORT> -R 127.0.0.1:<ASSIGNED_PORT>:127.0.0.1:18765 root@<VPS_HOST>`
   - Long-pressing `DOWN` on the card switches strictly among **that user's own computers**.

### Path D: Share Your VPS With Another Person (Strict Zero-Crosstalk Guest Channel)
To give a friend/teammate their own isolated channel on your VPS **without giving them VPS shell access or exposing your computers**:
1. Pick a free port (e.g., `18805`) and run:
   ```bash
   python3 spacelink.py vps-guest <GUEST_ID> <FREE_PORT> <VPS_HOST> <SSH_PORT>
   ```
   - Creates isolated user `<GUEST_ID>` in `/opt/spacelink-router/users.json` with its own 32-char token.
   - Creates locked-down SSH user `slv-<GUEST_ID>` (`/usr/sbin/nologin`, `PermitListen 127.0.0.1:<FREE_PORT>`, `PermitOpen none`).
   - Hot-reloads `spacelink-router.service` via `SIGHUP` (zero downtime for existing users).
   - Verifies live that shell access and foreign ports are blocked while `<FREE_PORT>` succeeds.
   - Saves guest credentials separately in `~/.config/spacelink-voice/guests/<GUEST_ID>/`.
2. To pair the guest's card on your machine (without touching your own token or leaking your Wi-Fi):
   - Stop local `spacelink-voice.service`, run:
     ```bash
     python3 spacelink.py pair \
       --token-file ~/.config/spacelink-voice/guests/<GUEST_ID>/auth_token \
       --vps <VPS_HOST>:18765
     ```
   - Ask the user to unplug the guest card, then restart local `spacelink-voice.service`.
3. Hand the two files in `~/.config/spacelink-voice/guests/<GUEST_ID>/` (`auth_token` and `tunnel_ed25519`) and the printed `slv-<GUEST_ID>` tunnel command to the guest.

---

## 4. Verification & Troubleshooting Quick Reference

- Run automated tests anytime:
  ```bash
  python3 spacelink.py test
  ```
- Select headless Background AI (`AI BG`) engine (`auto`, `agy`, `codex`, `claude`):
  ```bash
  python3 spacelink.py run --bg-ai codex
  ```
- Wireless OTA after editing `firmware/main/voice_main.c`:
  ```bash
  python3 spacelink.py ota --prefer wifi
  ```
- Key-only VPS SSH: if `ssh-copy-id` fails with `Permission denied (publickey)`, print `~/.ssh/id_ed25519_spacelink.pub` and ask the user to append it to `~/.ssh/authorized_keys` on their VPS.
