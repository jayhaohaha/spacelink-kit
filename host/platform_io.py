#!/usr/bin/env python3
"""Cross-platform OS integration for Spacelink Voice Daemon (Linux, macOS, Windows).
Handles clipboard paste + Enter, notifications, ESP32-C3 USB port discovery, LAN IP,
and active Wi-Fi profile reading (in memory only, never logs secrets).
"""
from __future__ import annotations

import glob
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

IS_LINUX = sys.platform.startswith("linux")
IS_MAC = sys.platform == "darwin"
IS_WIN = sys.platform == "win32"

LINUX_TERMINAL_CLASSES = {
    "gnome-terminal",
    "gnome-terminal-server",
    "xfce4-terminal",
    "konsole",
    "kitty",
    "alacritty",
    "wezterm",
    "org.wezfurlong.wezterm",
    "tilix",
    "terminator",
    "xterm",
    "uxterm",
    "urxvt",
    "mate-terminal",
    "lxterminal",
    "st-256color",
    "foot",
}


def find_device_port(explicit_port: str | None = None) -> str | None:
    if explicit_port:
        if IS_WIN:
            return explicit_port
        return explicit_port if os.path.exists(explicit_port) else None

    if IS_LINUX:
        by_id = sorted(glob.glob("/dev/serial/by-id/usb-Espressif*"))
        if by_id:
            return os.path.realpath(by_id[0])
        acm = sorted(glob.glob("/dev/ttyACM*"))
        if acm:
            return acm[0]
        return None

    # macOS & Windows: use pyserial's port scanner filtering Espressif VID 0x303A
    try:
        from serial.tools import list_ports

        ports = list(list_ports.comports())
        for p in ports:
            if p.vid == 0x303A or "espressif" in (p.manufacturer or "").lower() or "jtag" in (p.description or "").lower():
                return p.device
    except Exception:
        pass

    if IS_MAC:
        modems = sorted(glob.glob("/dev/cu.usbmodem*"))
        if modems:
            return modems[0]
    return None


def get_local_lan_ip() -> str:
    if IS_LINUX:
        try:
            out = subprocess.check_output(["nmcli", "-t", "-f", "DEVICE,TYPE,STATE", "dev"], text=True)
            for line in out.splitlines():
                parts = line.split(":")
                if len(parts) >= 3 and parts[1] == "wifi" and parts[2] == "connected":
                    aout = subprocess.check_output(["ip", "-4", "-o", "addr", "show", "dev", parts[0]], text=True)
                    m = re.search(r"\binet\s+(\d+\.\d+\.\d+\.\d+)/", aout)
                    if m and not m.group(1).startswith("198.18."):
                        return m.group(1)
        except Exception:
            pass
        try:
            out = subprocess.check_output(["ip", "-4", "-o", "addr", "show", "scope", "global"], text=True)
            for line in out.splitlines():
                if any(k in line for k in ("Mihomo", "docker", "tailscale", "veth")):
                    continue
                m = re.search(r"\binet\s+(\d+\.\d+\.\d+\.\d+)/", line)
                if m and not m.group(1).startswith(("198.18.", "127.")):
                    return m.group(1)
        except Exception:
            pass

    if IS_MAC:
        for iface in ("en0", "en1"):
            try:
                ip = subprocess.check_output(["ipconfig", "getifaddr", iface], text=True, stderr=subprocess.DEVNULL).strip()
                if ip and not ip.startswith(("198.18.", "127.")):
                    return ip
            except Exception:
                continue

    # Generic fallback (Windows / others)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            if ip and not ip.startswith(("198.18.", "127.")):
                return ip
    except Exception:
        pass
    return ""


def get_active_wifi_profile() -> dict[str, str]:
    """Read active Wi-Fi credentials in memory for USB Plug-to-Share (Linux & Windows).
    Never writes or prints passwords.
    """
    if IS_LINUX:
        try:
            out = subprocess.check_output(["nmcli", "-t", "-f", "NAME,TYPE", "con", "show", "--active"], text=True)
            for line in out.splitlines():
                parts = line.rsplit(":", 1)
                if len(parts) == 2 and parts[1] == "802-11-wireless":
                    con = parts[0]

                    def g(field: str) -> str:
                        try:
                            return subprocess.check_output(
                                ["nmcli", "-s", "-g", field, "con", "show", con],
                                text=True,
                                stderr=subprocess.DEVNULL,
                            ).strip()
                        except Exception:
                            return ""

                    ssid = g("802-11-wireless.ssid")
                    key_mgmt = g("802-11-wireless-security.key-mgmt")
                    if key_mgmt == "wpa-eap":
                        eap = g("802-1x.eap").lower()
                        p2 = g("802-1x.phase2-auth").lower()
                        method = "1" if eap == "peap" else ("2" if (eap == "ttls" and p2 == "pap") else "0")
                        return {
                            "type": "eap",
                            "ssid": ssid,
                            "identity": g("802-1x.identity"),
                            "password": g("802-1x.password"),
                            "method": method,
                        }
                    return {"type": "psk", "ssid": ssid, "password": g("802-11-wireless-security.psk")}
        except Exception:
            return {}

    if IS_WIN:
        try:
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            out = subprocess.check_output(
                ["netsh", "wlan", "show", "interfaces"],
                text=True,
                errors="replace",
                startupinfo=si,
            )
            m_ssid = re.search(r"^\s*SSID\s*:\s*(.+)$", out, re.MULTILINE)
            m_prof = re.search(r"^\s*(?:Profile|配置文件)\s*:\s*(.+)$", out, re.MULTILINE)
            if not m_ssid:
                return {}
            ssid = m_ssid.group(1).strip()
            prof = m_prof.group(1).strip() if m_prof else ssid
            pout = subprocess.check_output(
                ["netsh", "wlan", "show", "profile", f"name={prof}", "key=clear"],
                text=True,
                errors="replace",
                startupinfo=si,
            )
            m_key = re.search(r"(?:Key Content|关键内容)\s*:\s*(.+)$", pout, re.MULTILINE)
            psk = m_key.group(1).strip() if m_key else ""
            if re.search(r"802\.1X", pout, re.IGNORECASE):
                return {}  # Windows does not expose 802.1X password via netsh; use card's Spacelink-Setup portal
            return {"type": "psk", "ssid": ssid, "password": psk}
        except Exception:
            return {}

    return {}


# ============================================================================
# Clipboard + Paste + Notifications
# ============================================================================
def _get_x11_env() -> dict[str, str]:
    env = dict(os.environ)
    env.setdefault("DISPLAY", ":0.0")
    xauth = Path.home() / ".Xauthority"
    if "XAUTHORITY" not in env and xauth.exists():
        env["XAUTHORITY"] = str(xauth)
    return env


def notify_desktop(title: str, body: str) -> None:
    try:
        if IS_LINUX:
            subprocess.Popen(
                ["notify-send", "-t", "3000", title, body],
                env=_get_x11_env(),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        elif IS_MAC:
            safe_t = title.replace('"', '\\"')
            safe_b = body.replace('"', '\\"')[:160]
            subprocess.Popen(
                ["osascript", "-e", f'display notification "{safe_b}" with title "{safe_t}"'],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
    except Exception:
        pass


def _parse_xprop_wm_class(output: str) -> list[str]:
    """Parse quoted strings from `xprop -id <wid> WM_CLASS` output."""
    if "=" not in output:
        return []
    rhs = output.split("=", 1)[1]
    return [m.lower() for m in re.findall(r'"([^"]+)"', rhs)]


def _get_linux_window_classes(win_id: str, env: dict[str, str]) -> list[str]:
    """Return lowercase WM_CLASS values for an X11 window (xprop primary, xdotool fallback)."""
    try:
        out = subprocess.check_output(
            ["xprop", "-id", win_id, "WM_CLASS"],
            env=env,
            stderr=subprocess.DEVNULL,
            timeout=1.0,
        ).decode(errors="ignore")
        classes = _parse_xprop_wm_class(out)
        if classes:
            return classes
    except Exception:
        pass
    try:
        cls = subprocess.check_output(
            ["xdotool", "getwindowclassname", win_id],
            env=env,
            stderr=subprocess.DEVNULL,
            timeout=1.0,
        ).decode(errors="ignore").strip().lower()
        if cls:
            return [cls]
    except Exception:
        pass
    return []


def _paste_linux(text: str, auto_enter: bool) -> None:
    env = _get_x11_env()
    proc = subprocess.Popen(
        ["xclip", "-selection", "clipboard"],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
    )
    assert proc.stdin is not None
    proc.stdin.write(text.encode("utf-8"))
    proc.stdin.close()
    proc.wait(timeout=2.0)
    time.sleep(0.04)

    win_classes: list[str] = []
    try:
        win_id = subprocess.check_output(["xdotool", "getactivewindow"], env=env, stderr=subprocess.DEVNULL, timeout=1.5).decode().strip()
        if win_id:
            win_classes = _get_linux_window_classes(win_id, env)
    except Exception:
        pass

    paste_combo = "ctrl+shift+v" if any(c in LINUX_TERMINAL_CLASSES for c in win_classes) else "ctrl+v"
    subprocess.run(["xdotool", "key", "--clearmodifiers", paste_combo], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2.0, check=False)
    if auto_enter:
        time.sleep(0.06)
        subprocess.run(["xdotool", "key", "--clearmodifiers", "Return"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2.0, check=False)


def _paste_macos(text: str, auto_enter: bool) -> None:
    proc = subprocess.Popen(["pbcopy"], stdin=subprocess.PIPE)
    assert proc.stdin is not None
    proc.stdin.write(text.encode("utf-8"))
    proc.stdin.close()
    proc.wait(timeout=2.0)
    time.sleep(0.04)
    script = 'tell application "System Events" to keystroke "v" using command down'
    subprocess.run(["osascript", "-e", script], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3.0, check=False)
    if auto_enter:
        time.sleep(0.07)
        subprocess.run(
            ["osascript", "-e", 'tell application "System Events" to key code 36'],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3.0,
            check=False,
        )


def _paste_windows(text: str, auto_enter: bool) -> None:
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32

    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002

    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]

    data = (text + "\x00").encode("utf-16-le")
    for _ in range(5):
        if user32.OpenClipboard(None):
            try:
                user32.EmptyClipboard()
                hmem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
                ptr = kernel32.GlobalLock(hmem)
                ctypes.memmove(ptr, data, len(data))
                kernel32.GlobalUnlock(hmem)
                user32.SetClipboardData(CF_UNICODETEXT, hmem)
            finally:
                user32.CloseClipboard()
            break
        time.sleep(0.03)

    time.sleep(0.04)

    KEYEVENTF_KEYUP = 0x0002
    VK_CONTROL = 0x11
    VK_V = 0x56
    VK_RETURN = 0x0D

    user32.keybd_event(VK_CONTROL, 0, 0, 0)
    user32.keybd_event(VK_V, 0, 0, 0)
    user32.keybd_event(VK_V, 0, KEYEVENTF_KEYUP, 0)
    user32.keybd_event(VK_CONTROL, 0, KEYEVENTF_KEYUP, 0)

    if auto_enter:
        time.sleep(0.07)
        user32.keybd_event(VK_RETURN, 0, 0, 0)
        user32.keybd_event(VK_RETURN, 0, KEYEVENTF_KEYUP, 0)


AI_APP_KEYWORDS = (
    "antigravity",
    "codex",
    "claude",
    "cursor",
    "windsurf",
    "code",
    "zed",
    "terminal",
    "iterm",
    "warp",
    "ghostty",
    "kitty",
    "alacritty",
    "wezterm",
    "konsole",
    "tilix",
    "terminator",
    "tmux",
)


BROWSER_APP_KEYWORDS = (
    "google-chrome",
    "chromium",
    "firefox",
    "brave",
    "microsoft-edge",
    "msedge",
    "safari",
    "opera",
    "vivaldi",
)


def get_active_window_info() -> str:
    """Return lowercase foreground app/window name for smart AI-status detection."""
    try:
        if IS_LINUX:
            env = _get_x11_env()
            win_id = subprocess.check_output(
                ["xdotool", "getactivewindow"], env=env, stderr=subprocess.DEVNULL, timeout=1.0
            ).decode(errors="ignore").strip()
            if not win_id:
                return ""
            wcls = " ".join(_get_linux_window_classes(win_id, env))
            wname = ""
            try:
                wname = subprocess.check_output(
                    ["xdotool", "getwindowname", win_id], env=env, stderr=subprocess.DEVNULL, timeout=1.0
                ).decode(errors="ignore").strip()
            except Exception:
                pass
            return f"{wcls} {wname}".strip().lower()
        if IS_MAC:
            app = subprocess.check_output(
                ["osascript", "-e", 'tell application "System Events" to get name of first application process whose frontmost is true'],
                stderr=subprocess.DEVNULL,
                timeout=1.5,
            ).decode(errors="ignore").strip()
            return app.lower()
        if IS_WIN:
            import ctypes

            user32 = ctypes.windll.user32
            hwnd = user32.GetForegroundWindow()
            if not hwnd:
                return ""
            buf = ctypes.create_unicode_buffer(256)
            user32.GetWindowTextW(hwnd, buf, 256)
            return buf.value.lower()
    except Exception:
        return ""
    return ""


def is_ai_window_info(info: str) -> bool:
    if not info:
        return False
    low = info.lower()
    if any(k in low for k in AI_APP_KEYWORDS):
        return True
    # Native ChatGPT / Codex desktop app (avoid false THINK inside generic web browsers)
    if "chatgpt" in low and not any(b in low for b in BROWSER_APP_KEYWORDS):
        return True
    return False


def is_ai_app_focused() -> bool:
    return is_ai_window_info(get_active_window_info())


def type_text_to_os(text: str, source_tag: str, auto_enter: bool, dry_run: bool = False) -> None:
    if not text:
        return
    notify_desktop(f"Spacelink 语音 ({source_tag})", text)
    if dry_run:
        print(f"[DRY-RUN:{source_tag}] Would paste ({len(text)} chars, auto_enter={auto_enter}): {text}", flush=True)
        return
    if IS_LINUX:
        _paste_linux(text, auto_enter)
    elif IS_MAC:
        _paste_macos(text, auto_enter)
    elif IS_WIN:
        _paste_windows(text, auto_enter)
    else:
        print(f"[WARN] Unsupported OS {sys.platform}; text={text!r}", flush=True)
