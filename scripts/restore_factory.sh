#!/usr/bin/env bash
set -euo pipefail
# Restore a factory firmware backup onto a Spacelink / AI Passport (ESP32-C3).
# Leaves protected factory partitions nvs@0x9000 and cardid@0x356000 completely untouched.
# Usage: ./scripts/restore_factory.sh <factory_backup.bin> [serial_port]
if ! command -v esptool.py >/dev/null 2>&1 && ! python3 -c "import esptool" 2>/dev/null; then
  for idf in "${IDF_PATH:-}" "$HOME/esp-idf" "$HOME/esp/esp-idf" "/opt/esp-idf"; do
    if [[ -n "$idf" && -f "$idf/export.sh" ]]; then
      # shellcheck disable=SC1090
      source "$idf/export.sh" >/dev/null
      break
    fi
  done
fi

BACKUP="${1:-}"
PORT="${2:-/dev/ttyACM0}"
if [[ -z "$BACKUP" || ! -f "$BACKUP" ]]; then
  echo "Usage: $0 <path/to/factory.bin> [serial_port]"
  exit 1
fi

echo "Restoring $BACKUP to $PORT @ 0x10000 (nvs@0x9000 and cardid@0x356000 untouched)..."
python -m esptool --chip esp32c3 -p "$PORT" -b 921600 --after hard_reset write_flash 0x10000 "$BACKUP"
echo "Factory firmware restored!"
