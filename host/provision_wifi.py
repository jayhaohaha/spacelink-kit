#!/usr/bin/env python3
"""Provision the laptop's active Wi-Fi credentials to Spacelink over USB.

Reads SSID and PSK directly from NetworkManager in memory (never prints or
stores the password on disk) and sends SLV:WIFI + SLV:HOST over USB serial.
"""
from __future__ import annotations

import argparse
import glob
import os
import socket
import subprocess
import sys
import time

import serial


def get_active_wifi_connection() -> str:
    out = subprocess.check_output(
        ["nmcli", "-t", "-f", "NAME,TYPE", "con", "show", "--active"],
        text=True,
    )
    for line in out.splitlines():
        parts = line.rsplit(":", 1)
        if len(parts) == 2 and parts[1] == "802-11-wireless":
            return parts[0]
    raise RuntimeError("No active Wi-Fi connection found in NetworkManager")


def get_wifi_ssid_and_psk(con_name: str) -> tuple[str, str]:
    ssid = subprocess.check_output(
        ["nmcli", "-s", "-g", "802-11-wireless.ssid", "con", "show", con_name],
        text=True,
    ).strip()
    psk = subprocess.check_output(
        ["nmcli", "-s", "-g", "802-11-wireless-security.psk", "con", "show", con_name],
        text=True,
    ).strip()
    if not ssid:
        raise RuntimeError(f"Could not read SSID for connection {con_name!r}")
    return ssid, psk


def get_local_lan_ip() -> str:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect(("192.168.10.1", 80))
        return s.getsockname()[0]


def find_port(explicit: str | None) -> str:
    if explicit:
        return explicit
    by_id = sorted(glob.glob("/dev/serial/by-id/usb-Espressif*"))
    if by_id:
        return os.path.realpath(by_id[0])
    acm = sorted(glob.glob("/dev/ttyACM*"))
    if acm:
        return acm[0]
    raise RuntimeError("No Spacelink USB serial device found")


def main() -> int:
    parser = argparse.ArgumentParser(description="Provision Wi-Fi to Spacelink over USB")
    parser.add_argument("--port", help="Serial port (default: auto-detect)")
    parser.add_argument("--connection", help="NetworkManager connection name (default: active Wi-Fi)")
    args = parser.parse_args()

    con_name = args.connection or get_active_wifi_connection()
    ssid, psk = get_wifi_ssid_and_psk(con_name)
    host_ip = get_local_lan_ip()
    port = find_port(args.port)

    ser = serial.Serial(port=None, baudrate=115200, timeout=0.2, write_timeout=1.0)
    ser.dtr = False
    ser.rts = False
    ser.port = port
    with ser:
        time.sleep(0.2)
        ser.write(f"SLV:HOST:{host_ip}\n".encode("ascii"))
        ser.flush()
        time.sleep(0.1)
        ser.write(f"SLV:WIFI:{ssid}\t{psk}\n".encode("utf-8"))
        ser.flush()
        time.sleep(0.3)

    print(f"Provisioned Wi-Fi SSID={ssid!r} and Host IP={host_ip} to {port} (password not logged).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
