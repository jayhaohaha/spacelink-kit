#!/usr/bin/env bash
# One-command wireless dual-slot A/B OTA upgrade (over LAN Wi-Fi or remote VPS).
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
PREFER="${1:-auto}"

if ! command -v idf.py >/dev/null 2>&1; then
  for idf in "${IDF_PATH:-}" "$HOME/esp-idf" "$HOME/esp/esp-idf" "/opt/esp-idf"; do
    if [[ -n "$idf" && -f "$idf/export.sh" ]]; then
      # shellcheck disable=SC1090
      source "$idf/export.sh" >/dev/null
      break
    fi
  done
fi

(cd "$ROOT/firmware" && idf.py build)
PY_BIN="$ROOT/host/.venv/bin/python"
[[ -x "$PY_BIN" ]] || PY_BIN="python3"
exec "$PY_BIN" "$ROOT/host/ota_push.py" --prefer "$PREFER" "$ROOT/firmware/build/spacelink_voice.bin"
