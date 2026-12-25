#!/usr/bin/env python3
"""Spacelink Kit — Unified CLI Orchestrator (stdlib-only, cross-platform).

Designed for BOTH humans and AI coding agents (Antigravity, Codex, Claude Code, Cursor)
to set up a Spacelink / FoloToy AI Passport (ESP32-C3) end-to-end from scratch:

  ./spacelink.py doctor [--json]      Inspect OS, USB card, deps, ESP-IDF, AI CLIs & services
  ./spacelink.py setup-host           Create host/.venv, install deps, init personal auth_token
  ./spacelink.py flash                Backup nvs+cardid, build v6.5 (bundled BSP), flash safely
  ./spacelink.py pair                 Pair USB card with personal token, BYO-VPS, and Wi-Fi
  ./spacelink.py vps-setup            Deploy isolated multi-user router onto YOUR OWN VPS
  ./spacelink.py vps-guest            Create a zero-crosstalk guest channel + tunnel-only SSH user
  ./spacelink.py ota                  Build and push wireless dual-slot A/B OTA update
  ./spacelink.py run                  Start host/voice_daemon.py
  ./spacelink.py test                 Run automated unit & isolation test suite
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import secrets
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
HOST_DIR = ROOT / "host"
FW_DIR = ROOT / "firmware"
VPS_DIR = ROOT / "vps"
SCRIPTS_DIR = ROOT / "scripts"
DEFAULT_CONFIG_DIR = Path.home() / ".config" / "spacelink-voice"
DEFAULT_TOKEN_FILE = DEFAULT_CONFIG_DIR / "auth_token"

IS_LINUX = sys.platform.startswith("linux")
IS_MAC = sys.platform == "darwin"
IS_WIN = sys.platform == "win32"


def venv_python() -> Path:
    if IS_WIN:
        return HOST_DIR / ".venv" / "Scripts" / "python.exe"
    return HOST_DIR / ".venv" / "bin" / "python"


def resolve_python() -> str:
    vp = venv_python()
    return str(vp) if vp.exists() else sys.executable


def find_idf_path(explicit: str | None = None) -> Path | None:
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    if os.environ.get("IDF_PATH"):
        candidates.append(Path(os.environ["IDF_PATH"]).expanduser())
    candidates.extend(
        [
            Path.home() / "esp-idf",
            Path.home() / "esp" / "esp-idf",
            Path("/opt/esp-idf"),
        ]
    )
    for p in candidates:
        if (p / "export.sh").is_file() or (p / "export.ps1").is_file():
            return p
    return None


def token_fingerprint(token_file: Path) -> str | None:
    if not token_file.is_file():
        return None
    try:
        tok = token_file.read_text(encoding="utf-8").strip()
        if len(tok) < 16:
            return None
        return hashlib.sha256(tok.encode("ascii")).hexdigest()[:8]
    except Exception:
        return None


def _detect_serial_port() -> tuple[str | None, bool | None]:
    sys.path.insert(0, str(HOST_DIR))
    try:
        from platform_io import find_device_port

        port = find_device_port()
    except Exception:
        port = None
    if not port:
        return None, None
    if IS_WIN:
        return port, True
    return port, os.access(port, os.R_OK | os.W_OK)


def _systemd_user_state(unit: str) -> str | None:
    if not IS_LINUX or not shutil.which("systemctl"):
        return None
    res = subprocess.run(
        ["systemctl", "--user", "is-active", unit],
        capture_output=True,
        text=True,
        check=False,
    )
    return (res.stdout.strip() or res.stderr.strip() or "unknown")


def collect_doctor_report(idf_override: str | None = None) -> dict:
    port, port_rw = _detect_serial_port()
    idf = find_idf_path(idf_override)
    vp = venv_python()
    fp = token_fingerprint(DEFAULT_TOKEN_FILE)

    tools = {}
    check_cmds = ["git", "python3", "ssh", "ssh-keygen", "agy", "codex", "claude"]
    if IS_LINUX:
        check_cmds.extend(["xclip", "xdotool", "xprop", "notify-send", "nmcli"])
    for cmd in check_cmds:
        tools[cmd] = shutil.which(cmd)

    report: dict = {
        "platform": sys.platform,
        "os_release": platform.platform(),
        "python": platform.python_version(),
        "repo_root": str(ROOT),
        "bundled_bsp_present": (FW_DIR / "components" / "bsp" / "CMakeLists.txt").is_file(),
        "host_venv_ready": vp.is_file(),
        "auth_token": {
            "path": str(DEFAULT_TOKEN_FILE),
            "present": fp is not None,
            "fingerprint": fp,
        },
        "usb_device": {
            "port": port,
            "readable_writable": port_rw,
        },
        "esp_idf_path": str(idf) if idf else None,
        "tools": tools,
        "services": {},
        "issues": [],
    }

    if IS_LINUX:
        report["services"]["spacelink-voice"] = _systemd_user_state("spacelink-voice.service")
        report["services"]["spacelink-tunnel"] = _systemd_user_state("spacelink-tunnel.service")
        for req in ("xclip", "xdotool", "xprop"):
            if not tools.get(req):
                report["issues"].append(f"Missing Linux X11 tool '{req}' (install via apt: xclip xdotool x11-utils)")

    if not report["host_venv_ready"]:
        report["issues"].append("Host venv not installed yet (run: python3 spacelink.py setup-host)")
    if port and port_rw is False:
        report["issues"].append(
            f"USB port {port} lacks read/write permission (add user to dialout group or install udev rule)"
        )
    if not report["auth_token"]["present"]:
        report["issues"].append(
            "Personal auth_token not created yet (run: python3 spacelink.py setup-host)"
        )
    return report


def cmd_doctor(args: argparse.Namespace) -> int:
    report = collect_doctor_report(args.idf_path)
    if args.json:
        print(json.dumps(report, indent=2))
        return 0

    print("=== Spacelink Kit Doctor ===")
    print(f"OS / Python     : {report['platform']} / Python {report['python']}")
    print(f"Repo Root       : {report['repo_root']}")
    print(f"Bundled BSP     : {'OK' if report['bundled_bsp_present'] else 'MISSING'}")
    print(f"Host Venv       : {'READY' if report['host_venv_ready'] else 'NOT INSTALLED'}")
    tok = report["auth_token"]
    print(f"Auth Token      : {'READY (fp=' + tok['fingerprint'] + ')' if tok['present'] else 'MISSING'}")
    usb = report["usb_device"]
    if usb["port"]:
        perm = "RW OK" if usb["readable_writable"] else "PERMISSION DENIED"
        print(f"USB Card        : {usb['port']} ({perm})")
    else:
        print("USB Card        : Not connected")
    print(f"ESP-IDF 5.5     : {report['esp_idf_path'] or 'Not installed (only needed for firmware build/flash)'}")
    ai_found = [k for k in ("agy", "codex", "claude") if report["tools"].get(k)]
    print(f"AI CLIs Found   : {', '.join(ai_found) if ai_found else 'None detected on PATH'}")
    if report["services"]:
        s = ", ".join(f"{k}={v}" for k, v in report["services"].items())
        print(f"Systemd Services: {s}")
    if report["issues"]:
        print("\nAction Items:")
        for item in report["issues"]:
            print(f"  - {item}")
    else:
        print("\nAll core checks passed!")
    return 0


def _ensure_token_file(token_file: Path) -> tuple[str, bool]:
    if token_file.is_file():
        existing = token_file.read_text(encoding="utf-8").strip()
        if len(existing) >= 16:
            return existing, False
    token_file.parent.mkdir(parents=True, exist_ok=True)
    tok = secrets.token_hex(16)
    tmp = token_file.with_suffix(".tmp")
    tmp.write_text(tok + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, token_file)
    try:
        os.chmod(token_file, 0o600)
    except OSError:
        pass
    return tok, True


def _install_linux_systemd_services(args: argparse.Namespace) -> None:
    if not IS_LINUX or not shutil.which("systemctl"):
        print("[INFO] systemd --user installation is only applicable on Linux.")
        return

    unit_dir = Path.home() / ".config" / "systemd" / "user"
    unit_dir.mkdir(parents=True, exist_ok=True)
    display = os.environ.get("DISPLAY", ":0.0")
    py = str(venv_python())

    voice_unit = unit_dir / "spacelink-voice.service"
    bg_arg = f" --bg-ai {args.bg_ai}" if args.bg_ai and args.bg_ai != "auto" else ""
    voice_unit.write_text(
        f"""[Unit]
Description=Spacelink Voice Host Daemon (USB + Wi-Fi/VPS)
After=network-online.target

[Service]
Type=simple
WorkingDirectory={ROOT}
Environment=DISPLAY={display}
Environment=XAUTHORITY=%h/.Xauthority
ExecStart={py} {HOST_DIR / 'voice_daemon.py'}{bg_arg}
Restart=always
RestartSec=3

[Install]
WantedBy=default.target
""",
        encoding="utf-8",
    )
    units_to_enable = ["spacelink-voice.service"]

    if args.vps_host and args.tunnel_port:
        ssh_key = args.ssh_key or str(Path.home() / ".ssh" / "id_ed25519_spacelink")
        tunnel_unit = unit_dir / "spacelink-tunnel.service"
        tunnel_unit.write_text(
            f"""[Unit]
Description=Spacelink VPS SSH Reverse Tunnel ({args.tunnel_port} -> 18765)
After=network-online.target

[Service]
Type=simple
ExecStart=/usr/bin/ssh -N -o BatchMode=yes -o ServerAliveInterval=15 -o ServerAliveCountMax=3 -o ExitOnForwardFailure=yes -i {ssh_key} -p {args.vps_ssh_port} -R 127.0.0.1:{args.tunnel_port}:127.0.0.1:18765 {args.vps_ssh_user}@{args.vps_host}
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
""",
            encoding="utf-8",
        )
        units_to_enable.append("spacelink-tunnel.service")

    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "--user", "enable", "--now", *units_to_enable], check=True)
    print(f"[OK] Installed & started systemd user service(s): {', '.join(units_to_enable)}")


def cmd_setup_host(args: argparse.Namespace) -> int:
    vp = venv_python()
    if not vp.is_file() or args.recreate_venv:
        print(f"[1/3] Creating Python virtual environment in {HOST_DIR / '.venv'} ...")
        subprocess.run([sys.executable, "-m", "venv", str(HOST_DIR / ".venv")], check=True)
        subprocess.run([str(vp), "-m", "pip", "install", "--upgrade", "pip"], check=True)
        subprocess.run([str(vp), "-m", "pip", "install", "-r", str(HOST_DIR / "requirements.txt")], check=True)
    else:
        print(f"[1/3] Host venv already exists ({vp}); installing/updating requirements...")
        subprocess.run([str(vp), "-m", "pip", "install", "-r", str(HOST_DIR / "requirements.txt")], check=True)

    tok, created = _ensure_token_file(args.token_file)
    fp = hashlib.sha256(tok.encode("ascii")).hexdigest()[:8]
    action = "Generated new" if created else "Kept existing"
    print(f"[2/3] {action} personal auth_token at {args.token_file} (mode 0600, fp={fp})")

    if args.install_service:
        print("[3/3] Installing background user service(s)...")
        _install_linux_systemd_services(args)
    else:
        print(f"[3/3] Host ready! Start manually with: python3 {Path(__file__).name} run")
    return 0


def cmd_flash(args: argparse.Namespace) -> int:
    if IS_WIN:
        print(
            "[INFO] On Windows, open an ESP-IDF 5.5 PowerShell prompt and run:\n"
            "  cd firmware && idf.py set-target esp32c3 && idf.py build\n"
            "Then back up 0x9000 (0x6000) & 0x356000 (0x4000) before flashing 0x0, 0x8000, 0x310000, 0x10000.",
            file=sys.stderr,
        )
        return 1

    idf = find_idf_path(args.idf_path)
    if idf is None:
        print(
            "[ERROR] ESP-IDF 5.5 not found. Install it once:\n"
            "  git clone --depth=1 --branch v5.5.3 --recursive --shallow-submodules "
            "https://github.com/espressif/esp-idf.git ~/esp-idf && cd ~/esp-idf && ./install.sh esp32c3",
            file=sys.stderr,
        )
        return 1

    build_snippet = ""
    if not args.skip_build:
        build_snippet = f"""
cd "{FW_DIR}"
if ! command -v cmake >/dev/null 2>&1 || ! command -v ninja >/dev/null 2>&1; then
  python -m pip install -q cmake ninja
fi
if [ ! -f build/spacelink_voice.bin ] || [ "{int(args.clean)}" = "1" ]; then
  idf.py set-target esp32c3
fi
idf.py build
"""

    if args.build_only:
        script = f'set -euo pipefail\nsource "{idf}/export.sh" >/dev/null\n{build_snippet}\necho "[OK] Build complete: {FW_DIR}/build/spacelink_voice.bin"\n'
        return subprocess.run(["bash", "-c", script], check=False).returncode

    port = args.port
    if not port:
        detected, rw = _detect_serial_port()
        if not detected:
            print("[ERROR] No Espressif USB serial device found. Plug in card or pass --port.", file=sys.stderr)
            return 1
        if rw is False:
            print(f"[ERROR] Permission denied on {detected}. Run: sudo chmod 666 {detected}", file=sys.stderr)
            return 1
        port = detected

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_dir = Path(args.backup_dir).expanduser() if args.backup_dir else (DEFAULT_CONFIG_DIR / "backups" / f"card_{stamp}")
    backup_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(backup_dir, 0o700)
    except OSError:
        pass

    was_active = IS_LINUX and _systemd_user_state("spacelink-voice.service") == "active"
    if was_active:
        subprocess.run(["systemctl", "--user", "stop", "spacelink-voice.service"], check=False)
        time.sleep(0.4)

    try:
        script = f"""set -euo pipefail
source "{idf}/export.sh" >/dev/null
{build_snippet}
echo "=== [1/3] Backing up protected factory identity (nvs@0x9000 + cardid@0x356000) ==="
python -m esptool --chip esp32c3 -p "{port}" read_mac | tee "{backup_dir}/chip_mac.txt"
python -m esptool --chip esp32c3 -p "{port}" -b 460800 read_flash 0x9000 0x6000 "{backup_dir}/nvs_0x9000.bin"
python -m esptool --chip esp32c3 -p "{port}" -b 460800 read_flash 0x356000 0x4000 "{backup_dir}/cardid_0x356000.bin"
sha256sum "{backup_dir}/nvs_0x9000.bin" "{backup_dir}/cardid_0x356000.bin" | tee "{backup_dir}/sha256.txt"

echo "=== [2/3] Flashing Spacelink Voice v6.5 dual-slot OTA layout (nvs & cardid untouched!) ==="
python -m esptool --chip esp32c3 -p "{port}" -b 921600 --after hard_reset write_flash \\
  --flash_mode dio --flash_size 8MB --flash_freq 80m \\
  0x0 "{FW_DIR}/build/bootloader/bootloader.bin" \\
  0x8000 "{FW_DIR}/build/partition_table/partition-table.bin" \\
  0x310000 "{FW_DIR}/build/ota_data_initial.bin" \\
  0x10000 "{FW_DIR}/build/spacelink_voice.bin"

echo "=== [3/3] Waiting for card boot ==="
sleep 3.5
"""
        rc = subprocess.run(["bash", "-c", script], check=False).returncode
        if rc != 0:
            return rc

        # Verify card responds with SLV:NET?
        verify_rc = subprocess.run(
            [resolve_python(), str(HOST_DIR / "provision_remote.py"), "--port", port, "--status-only"],
            check=False,
        ).returncode
        print(f"[OK] Factory identity backup saved to: {backup_dir}")
        return verify_rc
    finally:
        if was_active and not args.keep_daemon_stopped:
            subprocess.run(["systemctl", "--user", "start", "spacelink-voice.service"], check=False)


def cmd_pair(args: argparse.Namespace) -> int:
    cmd = [resolve_python(), str(HOST_DIR / "provision_remote.py"), *args.extra]
    return subprocess.run(cmd, check=False).returncode


def cmd_vps_setup(args: argparse.Namespace) -> int:
    return subprocess.run(["bash", str(SCRIPTS_DIR / "setup_vps.sh"), *args.extra], check=False).returncode


def cmd_vps_guest(args: argparse.Namespace) -> int:
    return subprocess.run(["bash", str(VPS_DIR / "provision_guest.sh"), *args.extra], check=False).returncode


def cmd_ota(args: argparse.Namespace) -> int:
    return subprocess.run(["bash", str(SCRIPTS_DIR / "ota_upgrade.sh"), args.prefer], check=False).returncode


def cmd_run(args: argparse.Namespace) -> int:
    cmd = [resolve_python(), str(HOST_DIR / "voice_daemon.py"), *args.extra]
    return subprocess.run(cmd, check=False).returncode


def cmd_setup_asr(args: argparse.Namespace) -> int:
    cmd = [resolve_python(), str(HOST_DIR / "configure_asr.py"), *args.extra]
    return subprocess.run(cmd, check=False).returncode


def cmd_test(_args: argparse.Namespace) -> int:
    cmd = [resolve_python(), "-m", "unittest", "discover", "-s", str(ROOT / "tests"), "-v"]
    return subprocess.run(cmd, cwd=str(ROOT), check=False).returncode


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="spacelink.py",
        description="Spacelink Kit — Zero-to-One Unified CLI for Humans & AI Agents",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_doc = sub.add_parser("doctor", help="Check OS, USB card, venv, ESP-IDF, AI CLIs & services")
    p_doc.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    p_doc.add_argument("--idf-path", help="Explicit ESP-IDF directory")
    p_doc.set_defaults(func=cmd_doctor)

    p_sh = sub.add_parser("setup-host", help="Install host venv, dependencies, and personal auth_token")
    p_sh.add_argument("--token-file", type=Path, default=DEFAULT_TOKEN_FILE)
    p_sh.add_argument("--recreate-venv", action="store_true")
    p_sh.add_argument("--install-service", action="store_true", help="Install systemd --user service(s) on Linux")
    p_sh.add_argument("--bg-ai", choices=("auto", "agy", "codex", "claude"), default="auto")
    p_sh.add_argument("--vps-host", default="", help="Optional VPS host to also install spacelink-tunnel.service")
    p_sh.add_argument("--vps-ssh-port", type=int, default=22)
    p_sh.add_argument("--vps-ssh-user", default="root")
    p_sh.add_argument("--tunnel-port", type=int, default=0, help="Assigned VPS loopback port (e.g. 18802)")
    p_sh.add_argument("--ssh-key", default="", help="SSH private key path for tunnel")
    p_sh.set_defaults(func=cmd_setup_host)

    p_fl = sub.add_parser("flash", help="Backup nvs+cardid, build v6.5 (bundled BSP), and flash safely")
    p_fl.add_argument("--port", help="Explicit USB serial port")
    p_fl.add_argument("--idf-path", help="Path to ESP-IDF 5.5")
    p_fl.add_argument("--backup-dir", help="Directory for 40KB nvs+cardid backup")
    p_fl.add_argument("--build-only", action="store_true", help="Only compile firmware without flashing")
    p_fl.add_argument("--skip-build", action="store_true", help="Flash existing firmware/build artifacts")
    p_fl.add_argument("--clean", action="store_true", help="Re-run idf.py set-target esp32c3 before building")
    p_fl.add_argument("--keep-daemon-stopped", action="store_true", help="Do not restart local daemon after flash (useful when flashing a guest card)")
    p_fl.set_defaults(func=cmd_flash)

    p_pr = sub.add_parser("pair", help="Provision personal auth_token, VPS, and Wi-Fi onto USB card")
    p_pr.add_argument("extra", nargs=argparse.REMAINDER, help="Flags passed through to host/provision_remote.py")
    p_pr.set_defaults(func=cmd_pair)

    p_vs = sub.add_parser("vps-setup", help="Deploy multi-user isolated router onto YOUR OWN VPS")
    p_vs.add_argument("extra", nargs=argparse.REMAINDER, help="Args passed to scripts/setup_vps.sh")
    p_vs.set_defaults(func=cmd_vps_setup)

    p_vg = sub.add_parser("vps-guest", help="Create an isolated guest channel + tunnel-only SSH sandbox on your VPS")
    p_vg.add_argument("extra", nargs=argparse.REMAINDER, help="Args passed to vps/provision_guest.sh")
    p_vg.set_defaults(func=cmd_vps_guest)

    p_ota = sub.add_parser("ota", help="Build firmware and push wireless dual-slot A/B OTA update")
    p_ota.add_argument("--prefer", choices=("auto", "wifi", "usb"), default="auto")
    p_ota.set_defaults(func=cmd_ota)

    p_run = sub.add_parser("run", help="Start host/voice_daemon.py")
    p_run.add_argument("extra", nargs=argparse.REMAINDER, help="Flags passed through to host/voice_daemon.py")
    p_run.set_defaults(func=cmd_run)

    p_asr = sub.add_parser("setup-asr", help="Configure optional Cloud ASR (OpenAI/Groq/SiliconFlow) with local fallback")
    p_asr.add_argument("extra", nargs=argparse.REMAINDER, help="Flags passed through to host/configure_asr.py")
    p_asr.set_defaults(func=cmd_setup_asr)

    p_t = sub.add_parser("test", help="Run automated unit & multi-user isolation tests")
    p_t.set_defaults(func=cmd_test)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
