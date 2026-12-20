# Unified SDI-12 Weather & Soil Monitoring Station (`ws_system`)

Automated, fault-tolerant field datalogger and Google Sheets synchronization pipeline for Raspberry Pi Zero 2 W and Raspberry Pi 4 stations (`WS_L01`, `WS_H01`, `WS_L_Test`, `WS_H_Test`).

## Overview

* **`ws_main.py`**: Polls a **Campbell Scientific CS655** soil sensor (address `1`, `1M3!` -> 6 parameters) and a **ClimaVue 50 G2** weather sensor (address `2`, `2C!` -> 18 parameters) via either a **LiuDr USB-to-SDI-12 adapter** or a **LiuDr miniUART SDI-12 module** on exact 5-minute wall-clock boundaries (`:00`, `:05`, `:10`).
* **Dual-Storage Failover & Auto-Reconciliation**: Writes monthly CSVs (`<STATION>_log_YYYY-MM.csv`, `<STATION>_errors_YYYY-MM.csv`) and annual WAL-mode SQLite databases (`<STATION>_data_YYYY.db`) to an attached 1 TB external drive (`/mnt/data_drive/wq_system/log_files`), seamlessly falling back to the microSD card (`/home/f2f/wq_logger/wq_system/log_files`) if disconnected and merging buffered rows back when reconnected.
* **`ws_sync_sheets.py`**: Memory-tuned background sync daemon (optimized for the Pi Zero 2 W's 512 MB RAM) that uploads unsynced SQLite rows (`synced = 0 -> 1`) to `<STATION>` and streams error CSV rows to `<STATION>_Errors` in Google Sheets.

---

## Hardware Wiring Summary

### 1. SDI-12 Bus (Parallel Junction)
| Signal / Rail | LiuDr Adapter Terminal | Campbell CS655 | ClimaVue 50 G2 | Power Supply |
| :--- | :--- | :--- | :--- | :--- |
| **SDI-12 Data** | `S` (Signal) | Green | White | *Do not connect to power* |
| **12V Power (`+`)** | `+` *(Leave unconnected)* | Red | Brown | 12V / 14.3V Battery `+` |
| **Shared Ground (`-`)** | `-` (Ground) | Black + Clear | Black + Clear | 12V / 14.3V Battery `-` |

### 2. LiuDr miniUART Module Wiring (When Using `WS_LIUDR_MODE="uart"` or `"auto"`)
| LiuDr miniUART Pin | Raspberry Pi GPIO Pin | Function |
| :--- | :--- | :--- |
| `VCC` (`5V`) | Pin 2 or Pin 4 (`5V`) | Module power *(logic lines remain 3.3V safe)* |
| `GND` | Pin 6 (`GND`) | Shared ground |
| `TX` | Pin 10 (`GPIO 15 / RXD0`) | Module TX -> Pi UART RX |
| `RX` | Pin 8 (`GPIO 14 / TXD0`) | Module RX <- Pi UART TX |

*(Note: When using UART mode on a Raspberry Pi, ensure `enable_uart=1` is set in `/boot/firmware/config.txt` and the Linux login shell on `serial0` is disabled—both are automated in `Setup WS Ansible.sh`.)*

### 3. DS3231 Hardware RTC (3.3V I2C)
| DS3231 Pin | Raspberry Pi GPIO Pin | Function |
| :--- | :--- | :--- |
| `VCC` | Pin 1 (`3.3V`) | Power *(never connect to 5V)* |
| `GND` | Pin 6 (`GND`) | Ground |
| `SDA` | Pin 3 (`GPIO 2 / SDA1`) | I2C Data |
| `SCL` | Pin 5 (`GPIO 3 / SCL1`) | I2C Clock |

---

## Quick Start (Standalone Setup)

1. **Create and activate a Python virtual environment:**
   ```bash
   python3 -m venv ~/py315-env
   source ~/py315-env/bin/activate
   pip install -r requirements.txt
   ```

2. **Configure environment variables** (or set them in your `systemd` unit files):
   ```bash
   export WS_STATION_ID="WS_L01"
   export WS_LIUDR_MODE="auto"            # "auto", "usb", or "uart"
   export WS_LIUDR_SERIAL="D30GQN1R"      # Used when mode is "usb" or "auto"
   export WS_LIUDR_UART_PORT="/dev/serial0"  # Used when mode is "uart" or "auto"
   export WS_CS655_ADDR="1"
   export WS_CLIMAVUE_ADDR="2"
   export WS_SPREADSHEET_ID="your_google_spreadsheet_id"
   export WS_SERVICE_ACCOUNT_FILE="/home/f2f/wq_logger/wq_system/service_account.json"
   ```

3. **Run the logger and sync scripts:**
   ```bash
   python ws_main.py
   python ws_sync_sheets.py
   ```

---

## Multi-Station Production Deployment (Ansible)

Use `Setup WS Ansible.sh` to generate the `ws_ansible/` deployment bundle for all four stations (`WS_L01`, `WS_H01`, `WS_L_Test`, `WS_H_Test`), including hardware watchdog, DS3231 RTC overlays, hardware UART enablement + serial login console disablement, 512 MB swapfile, resilient `/etc/fstab` mounting, and memory-capped `systemd` units (`MemoryMax=80M` for `ws-logger.service` and `MemoryMax=160M` for `ws-sheets-sync.service`).

```bash
bash "Setup WS Ansible.sh"
cd ws_ansible
ansible-playbook -i inventory.ini deploy.yml --ask-become-pass
```

---

## Repository Contents

* `ws_main.py` — Unified SDI-12 polling (USB & UART), clock alignment, storage failover, and annual DB reconciliation daemon.
* `ws_sync_sheets.py` — Memory-tuned dual-tab Google Sheets sync daemon.
* `requirements.txt` — Python package dependencies (`pyserial`, `gspread`, `google-auth`).
* `Setup WS Ansible.sh` — Self-extracting multi-station Ansible playbook and template generator.
* `SDI12_Weather_Station_Complete_Setup_Guide.docx` — Complete hardware wiring manual and printable field commissioning checklist.
