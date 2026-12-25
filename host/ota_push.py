#!/usr/bin/env python3
"""Push a compiled Spacelink firmware binary wirelessly (LAN Wi-Fi, VPS tunnel, or USB) via voice_daemon."""
from __future__ import annotations

import argparse
import json
import socket
import sys
from pathlib import Path


def main() -> int:
    default_bin = Path(__file__).resolve().parent.parent / "firmware" / "build" / "spacelink_voice.bin"
    parser = argparse.ArgumentParser(description="Wireless OTA push to Spacelink via running voice_daemon")
    parser.add_argument("binary", nargs="?", type=Path, default=default_bin, help="Path to spacelink_voice.bin")
    parser.add_argument("--prefer", choices=("auto", "wifi", "usb"), default="auto", help="Preferred transport")
    parser.add_argument("--port", type=int, default=18767, help="Local daemon OTA control port")
    args = parser.parse_args()

    bin_path = args.binary.resolve()
    if not bin_path.is_file():
        print(f"ERROR: Firmware binary not found: {bin_path}", file=sys.stderr)
        return 1

    req = json.dumps({"action": "ota", "path": str(bin_path), "prefer": args.prefer}).encode("utf-8")
    with socket.create_connection(("127.0.0.1", args.port), timeout=5.0) as s:
        s.settimeout(180.0)
        s.sendall(req)
        buf = b""
        ok = False
        while True:
            chunk = s.recv(1024)
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                text = line.decode("utf-8", errors="replace")
                print(text, flush=True)
                if text.startswith("OK "):
                    ok = True
                elif text.startswith("ERR "):
                    return 1
        return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
