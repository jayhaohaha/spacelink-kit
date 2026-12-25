#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

echo "============================================================"
echo "  Spacelink Kit - Linux Installer & Launcher"
echo "============================================================"

if command -v apt-get >/dev/null 2>&1; then
  MISSING=()
  for pkg in xclip xdotool xprop; do
    command -v "$pkg" >/dev/null 2>&1 || MISSING+=("$pkg")
  done
  if [[ "${#MISSING[@]}" -gt 0 ]]; then
    echo "[INFO] Recommended X11 packages missing: ${MISSING[*]}"
    echo "       Install once: sudo apt install -y xclip xdotool x11-utils python3-venv fonts-noto-cjk"
  fi
fi

python3 "$ROOT/spacelink.py" setup-host
echo "[OK] Starting Spacelink Voice Daemon..."
exec "$ROOT/host/.venv/bin/python" "$ROOT/host/voice_daemon.py" "$@"
