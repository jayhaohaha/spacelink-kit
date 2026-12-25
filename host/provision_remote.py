#!/usr/bin/env python3
"""Provision Auth Token, VPS endpoint, and Wi-Fi (PSK + Enterprise 802.1X eduroam) to Spacelink over USB.
Cross-platform (Linux / macOS / Windows). Never logs or prints passwords or tokens.
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import os
import secrets
import shutil
import struct
import subprocess
import sys
import time
from pathlib import Path

from platform_io import (
    IS_LINUX,
    find_device_port,
    get_active_wifi_profile,
    get_local_lan_ip,
)

MAGIC = b"SLV1"
PKT_NET_INFO = 0x0B
MIN_TOKEN_LEN = 16
MAX_TOKEN_LEN = 47


def crc16_ccitt(data: bytes) -> int:
    crc = 0xFFFF
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc


def token_fingerprint(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()[:8]


def validate_token(token: str) -> str:
    cleaned = token.strip()
    try:
        raw = cleaned.encode("ascii")
    except UnicodeEncodeError as exc:
        raise ValueError("Auth token must be ASCII") from exc
    if not (MIN_TOKEN_LEN <= len(raw) <= MAX_TOKEN_LEN):
        raise ValueError(
            f"Auth token length must be {MIN_TOKEN_LEN}..{MAX_TOKEN_LEN} chars (got {len(raw)})"
        )
    return cleaned


def save_token_file(token_file: Path, token: str) -> None:
    token_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = token_file.with_suffix(".tmp")
    tmp.write_text(token + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, token_file)
    try:
        os.chmod(token_file, 0o600)
    except OSError:
        pass


def resolve_token(
    token_file: Path,
    init_token: bool = False,
    rotate_token: bool = False,
    prompt_token: bool = False,
) -> tuple[str, bool]:
    """Return (token, created_or_updated)."""
    if prompt_token:
        entered = getpass.getpass("Paste your personal Spacelink auth token (hidden): ")
        tok = validate_token(entered)
        save_token_file(token_file, tok)
        return tok, True

    if rotate_token or (init_token and not token_file.exists()):
        tok = secrets.token_hex(16)
        save_token_file(token_file, tok)
        return tok, True

    if not token_file.exists():
        raise RuntimeError(
            f"Missing auth token file: {token_file}\n"
            f"Run with --init-token to generate a new personal token, or --prompt-token to install one issued by your VPS admin."
        )
    return validate_token(token_file.read_text(encoding="utf-8")), False


def query_net_info(ser, timeout_s: float = 1.5) -> str:
    ser.reset_input_buffer()
    ser.write(b"SLV:NET?\n")
    ser.flush()
    buf = bytearray()
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        chunk = ser.read(256)
        if chunk:
            buf.extend(chunk)
            while True:
                idx = buf.find(MAGIC)
                if idx < 0:
                    if len(buf) > 3:
                        del buf[:-3]
                    break
                if idx > 0:
                    del buf[:idx]
                if len(buf) < 9:
                    break
                ptype = buf[4]
                plen = struct.unpack_from("<H", buf, 5)[0]
                total = 9 + plen
                if len(buf) < total:
                    break
                frame = bytes(buf[:total])
                del buf[:total]
                got_crc = struct.unpack_from("<H", frame, 7 + plen)[0]
                if crc16_ccitt(frame[4 : 7 + plen]) != got_crc:
                    continue
                if ptype == PKT_NET_INFO:
                    return frame[7 : 7 + plen].decode("utf-8", errors="replace")
    return ""


def _linux_service_is_active() -> bool:
    if not IS_LINUX or not shutil.which("systemctl"):
        return False
    return (
        subprocess.run(
            ["systemctl", "--user", "is-active", "--quiet", "spacelink-voice.service"],
            check=False,
        ).returncode
        == 0
    )


def normalize_vps_endpoint(raw: str, default_port: int = 18765) -> str:
    cleaned = raw.strip()
    if not cleaned:
        return ""
    if ":" not in cleaned:
        return f"{cleaned}:{default_port}"
    return cleaned


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Provision personal Auth Token, VPS endpoint, and Wi-Fi to Spacelink over USB"
    )
    parser.add_argument("--port", help="Serial port (auto-detected if omitted)")
    parser.add_argument(
        "--token-file",
        type=Path,
        default=Path.home() / ".config" / "spacelink-voice" / "auth_token",
        help="Path to personal auth_token file (default: ~/.config/spacelink-voice/auth_token)",
    )
    parser.add_argument(
        "--init-token",
        action="store_true",
        help="Generate a unique 32-char personal auth_token if missing",
    )
    parser.add_argument(
        "--rotate-token",
        action="store_true",
        help="Generate and save a brand-new 32-char personal auth_token (replaces existing)",
    )
    parser.add_argument(
        "--prompt-token",
        action="store_true",
        help="Securely prompt (hidden input) to save an admin-issued personal auth_token",
    )
    parser.add_argument(
        "--host-only",
        action="store_true",
        help="Only initialize/save local auth_token on this computer without writing to USB card",
    )
    parser.add_argument("--vps", default=os.environ.get("SPACELINK_VPS", ""), help="Your VPS host[:port] (default port 18765)")
    parser.add_argument("--prompt-vps", action="store_true", help="Interactively prompt for your own VPS host[:port]")
    parser.add_argument("--sync-home-wifi", action="store_true", help="Alias for --sync-active-wifi")
    parser.add_argument("--sync-active-wifi", action="store_true", help="Sync active laptop Wi-Fi (PSK or Enterprise eduroam)")
    parser.add_argument("--iphone-ssid", help="Hotspot SSID for slot 1")
    parser.add_argument("--iphone-pass", help="Hotspot password (or omit to prompt securely)")
    parser.add_argument("--prompt-iphone", action="store_true", help="Prompt for hotspot SSID & hidden password")
    parser.add_argument("--wait-wifi", type=int, default=0, help="Wait up to N seconds for card Wi-Fi IP and print status")
    parser.add_argument("--status-only", action="store_true", help="Only query SLV:NET? status without writing NVS")
    args = parser.parse_args()

    token = ""
    if not args.status_only:
        token, updated = resolve_token(
            args.token_file,
            init_token=args.init_token,
            rotate_token=args.rotate_token,
            prompt_token=args.prompt_token,
        )
        fp = token_fingerprint(token)
        if updated:
            print(f"Saved personal auth_token to {args.token_file} (mode 0600, fingerprint={fp})")
        else:
            print(f"Loaded personal auth_token from {args.token_file} (fingerprint={fp})")
        if args.host_only:
            return 0

    vps_endpoint = normalize_vps_endpoint(args.vps)
    if args.prompt_vps and not vps_endpoint and not args.status_only and not args.host_only:
        vps_endpoint = normalize_vps_endpoint(
            input("Your VPS IP or domain (e.g. 203.0.113.10:18765, Enter to skip): ")
        )

    import serial

    iphone_ssid = args.iphone_ssid or ""
    iphone_pass = args.iphone_pass or ""
    if args.prompt_iphone and not iphone_ssid:
        iphone_ssid = input("Hotspot SSID: ").strip()
    if iphone_ssid and not iphone_pass:
        iphone_pass = getpass.getpass(f"Password for {iphone_ssid!r} (hidden): ")

    port = find_device_port(args.port)
    if not port:
        raise RuntimeError("No Spacelink USB serial device found (plug in card or pass --port)")
    lan_ip = get_local_lan_ip()

    was_active = _linux_service_is_active()
    if was_active:
        subprocess.run(["systemctl", "--user", "stop", "spacelink-voice.service"], check=False)
        time.sleep(0.4)

    try:
        ser = serial.Serial(port=None, baudrate=115200, timeout=0.2, write_timeout=1.0)
        ser.dtr = False
        ser.rts = False
        ser.port = port
        with ser:
            time.sleep(0.25)
            if not args.status_only:
                if lan_ip:
                    ser.write(f"SLV:HOST:{lan_ip}\n".encode("ascii"))
                    ser.flush()
                    time.sleep(0.08)
                    print(f"Synced LAN Host IP: {lan_ip}")
                ser.write(f"SLV:AUTH:{token}\n".encode("ascii"))
                ser.flush()
                time.sleep(0.08)
                if vps_endpoint:
                    ser.write(f"SLV:VPS:{vps_endpoint}\n".encode("ascii"))
                    ser.flush()
                    time.sleep(0.08)
                if args.sync_active_wifi or args.sync_home_wifi:
                    prof = get_active_wifi_profile()
                    if prof.get("type") == "eap" and prof.get("ssid") and prof.get("identity") and prof.get("password"):
                        cmd = f"SLV:EAP:{prof['ssid']}\t{prof['identity']}\t{prof['password']}\t{prof['method']}\n"
                        ser.write(cmd.encode("utf-8"))
                        ser.flush()
                        time.sleep(0.2)
                        print(f"Synced Enterprise Wi-Fi slot 2: {prof['ssid']!r} (identity={prof['identity']!r}, password not logged)")
                    elif prof.get("type") == "psk" and prof.get("ssid"):
                        cmd = f"SLV:WIFI:{prof['ssid']}\t{prof['password']}\n"
                        ser.write(cmd.encode("utf-8"))
                        ser.flush()
                        time.sleep(0.2)
                        print(f"Synced Home Wi-Fi slot 0: {prof['ssid']!r} (password not logged)")
                    else:
                        print("Warning: Could not read active Wi-Fi profile on this OS.")
                if iphone_ssid:
                    ser.write(f"SLV:WIFI2:{iphone_ssid}\t{iphone_pass}\n".encode("utf-8"))
                    ser.flush()
                    time.sleep(0.15)
                    print(f"Synced Hotspot slot 1: {iphone_ssid!r} (password not logged)")
                vps_label = vps_endpoint or "(unchanged)"
                print(
                    f"Provisioned personal Auth Token (fingerprint={token_fingerprint(token)}) "
                    f"+ VPS ({vps_label}) to {port}!"
                )

            if args.status_only or args.wait_wifi > 0:
                deadline = time.monotonic() + max(args.wait_wifi, 2)
                last_info = ""
                while True:
                    info = query_net_info(ser, timeout_s=1.2)
                    if info:
                        last_info = info
                        if args.status_only or "got_ip=1" in info:
                            break
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(1.0)
                print(f"Card Net Status: {last_info or '(no response)'}")
    finally:
        if was_active:
            subprocess.run(["systemctl", "--user", "start", "spacelink-voice.service"], check=False)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
