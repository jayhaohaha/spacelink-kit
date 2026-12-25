#!/usr/bin/env bash
# Safe ESP32-C3 build + backup (nvs@0x9000 + cardid@0x356000) + dual-slot OTA flash wrapper.
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
exec python3 "$ROOT/spacelink.py" flash "$@"
