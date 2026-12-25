# Hardware Safety & Flash Partition Layout

Target hardware: **FoloToy AI Passport / Spacelink**
- MCU: `ESP32-C3` (single-core RISC-V 160 MHz, 8 MB Flash, **no PSRAM**)
- Display: ST7789 240×320 SPI LCD
- Audio: ES8311 I2S codec (mic + speaker)
- Battery gauge: CW2017 (I2C)
- Buttons: 3 right-edge buttons on shared `GPIO0 / ADC1_CH0` resistor ladder (`UP` 0 Ω, `DOWN` 1 kΩ, `OK` 2.2 kΩ); left-edge switch is hardware power only.

## Protected Factory Partitions (NEVER Erase or Overwrite!)

| Partition | Offset | Size | Rule |
|---|---|---|---|
| `nvs` | `0x9000` | `0x6000` (24 KB) | **NEVER erase** — holds device NVS calibration & credentials |
| `cardid` | `0x356000` | `0x4000` (16 KB) | **NEVER erase or move** — holds unique factory device identity |

## Dual-Slot OTA Layout (`firmware/partitions.csv`)

| Partition | Offset | Size | Purpose |
|---|---|---|---|
| `bootloader` | `0x0` | ~21 KB | ESP-IDF 5.5 2nd-stage bootloader with rollback enabled |
| `partition-table` | `0x8000` | 3 KB | Partition map preserving `nvs` and `cardid` |
| `factory` | `0x10000` | 3 MB | Safe fallback image flashed once over USB |
| `otadata` | `0x310000` | 8 KB | Active OTA slot pointer |
| `cardid` | `0x356000` | 16 KB | **Untouched protected partition** |
| `ota_0` | `0x360000` | 2.3125 MB | Wireless OTA slot A |
| `ota_1` | `0x5b0000` | 2.3125 MB | Wireless OTA slot B |

## Safe Flashing Checklist
- **Never** run `esptool erase_flash`.
- Always use `python3 spacelink.py flash`, which:
  1. Reads and records the chip MAC.
  2. Backs up `nvs@0x9000` (24 KB) and `cardid@0x356000` (16 KB) with SHA-256 checksums into `~/.config/spacelink-voice/backups/`.
  3. Writes ONLY `0x0`, `0x8000`, `0x310000`, and `0x10000`.
  4. Boots the card and verifies `SLV:NET?` returns `ver=6.4`.
- Subsequent firmware upgrades do **not** need USB: run `python3 spacelink.py ota --prefer wifi` for SHA-256 verified wireless dual-slot OTA with automatic 6-second rollback protection.
