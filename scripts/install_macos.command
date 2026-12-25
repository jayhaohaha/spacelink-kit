#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

echo "============================================================"
echo "  Spacelink Kit - macOS Installer & Launcher"
echo "============================================================"

if ! command -v python3 >/dev/null 2>&1; then
  echo "[ERROR] python3 not found. Install via Homebrew (brew install python) or python.org."
  read -r -p "Press Enter to exit..."
  exit 1
fi

python3 "$ROOT/spacelink.py" setup-host

echo ""
echo "[TIP] Grant Terminal/iTerm Accessibility permission ONCE:"
echo "      System Settings -> Privacy & Security -> Accessibility -> enable Terminal"
echo ""
echo "[OK] Starting Spacelink Voice Daemon..."
exec "$ROOT/host/.venv/bin/python" "$ROOT/host/voice_daemon.py" "$@"
