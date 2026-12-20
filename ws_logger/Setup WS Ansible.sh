#!/usr/bin/env bash
set -euo pipefail

TARGET_DIR="ws_ansible"
echo "Unpacking multi-station SDI-12 Ansible deployment package into ./${TARGET_DIR}/ ..."

mkdir -p "${TARGET_DIR}/group_vars"
mkdir -p "${TARGET_DIR}/host_vars"
mkdir -p "${TARGET_DIR}/files"
mkdir -p "${TARGET_DIR}/templates"

# ------------------------------------------------------------------------------
# 1. inventory.ini
# ------------------------------------------------------------------------------
cat << 'EOF' > "${TARGET_DIR}/inventory.ini"
[sdi12_stations]
WS_L01 ansible_host=192.168.1.51 ansible_user=f2f
WS_H01 ansible_host=192.168.1.52 ansible_user=f2f
WS_L_Test ansible_host=192.168.1.53 ansible_user=f2f
WS_H_Test ansible_host=192.168.1.54 ansible_user=f2f
EOF

# ------------------------------------------------------------------------------
# 2. group_vars/all.yml
# ------------------------------------------------------------------------------
cat << 'EOF' > "${TARGET_DIR}/group_vars/all.yml"
---
station_user: "f2f"
station_group: "f2f"

# Default station_id uses the Ansible inventory hostname (WS_L01, WS_H01, WS_L_Test, WS_H_Test)
station_id: "{{ inventory_hostname }}"

# Python & Project Paths
python_venv_dir: "/home/{{ station_user }}/py315-env"
python_bin: "{{ python_venv_dir }}/bin/python"
project_dir: "/home/{{ station_user }}/wq_logger/wq_system"
fallback_log_dir: "{{ project_dir }}/log_files"

# External 1 TB Drive Configuration (override per station in host_vars/<STATION>.yml)
primary_mount_point: "/mnt/data_drive"
primary_log_dir: "{{ primary_mount_point }}/wq_system/log_files"
external_drive_uuid: ""
external_drive_fstype: "ext4"

# LiuDr SDI-12 Interface Configuration ("auto", "usb", or "uart")
liudr_mode: "auto"
liudr_serial_number: ""
liudr_uart_port: "/dev/serial0"
enable_hardware_uart: true

# SDI-12 Sensor Addresses & Polling Interval
cs655_address: "1"
climavue_address: "2"
poll_interval_seconds: 300

# Google Sheets Sync Configuration
service_account_dest: "{{ project_dir }}/service_account.json"
spreadsheet_id: "YOUR_SPREADSHEET_ID_HERE"
data_worksheet_name: "{{ station_id }}"
error_worksheet_name: "{{ station_id }}_Errors"
sync_batch_size: 25
sync_interval_seconds: 60

# Hardware Watchdog, RTC & Swap (Pi Zero 2 W Safe)
enable_hardware_watchdog: true
enable_ds3231_rtc: true
swap_size_mb: 512
EOF

# ------------------------------------------------------------------------------
# 3. host_vars/<STATION>.yml
# ------------------------------------------------------------------------------
for STATION in WS_L01 WS_H01 WS_L_Test WS_H_Test; do
cat << EOF > "${TARGET_DIR}/host_vars/${STATION}.yml"
---
station_id: "${STATION}"
external_drive_uuid: "YOUR-${STATION}-DRIVE-UUID-HERE"
external_drive_fstype: "ext4"
liudr_mode: "auto"
liudr_serial_number: ""
liudr_uart_port: "/dev/serial0"
EOF
done

# ------------------------------------------------------------------------------
# 4. Placeholder files/service_account.json
# ------------------------------------------------------------------------------
if [ ! -f "${TARGET_DIR}/files/service_account.json" ]; then
cat << 'EOF' > "${TARGET_DIR}/files/service_account.json"
{
  "REPLACE_ME": "Paste your Google Cloud Service Account JSON credentials here before running deploy.yml"
}
EOF
fi

# ------------------------------------------------------------------------------
# 5. deploy.yml
# ------------------------------------------------------------------------------
cat << 'EOF' > "${TARGET_DIR}/deploy.yml"
---
- name: Deploy Unified SDI-12 Station Logger & Google Sheets Sync
  hosts: sdi12_stations
  become: true

  vars:
    boot_config_path: "/boot/firmware/config.txt"
    boot_cmdline_path: "/boot/firmware/cmdline.txt"

  tasks:
    # ---------------------------------------------------------
    # 1. System Packages, User Groups & Swap (Pi Zero 2 W Safe)
    # ---------------------------------------------------------
    - name: Install required OS packages
      ansible.builtin.apt:
        name:
          - python3-venv
          - python3-pip
          - sqlite3
          - i2c-tools
          - dphys-swapfile
        state: present
        update_cache: true

    - name: Ensure station user is in dialout and i2c groups
      ansible.builtin.user:
        name: "{{ station_user }}"
        groups:
          - dialout
          - i2c
        append: true

    - name: Check if swapfile is currently active
      ansible.builtin.command: swapon --show
      register: swap_status
      changed_when: false

    - name: Configure swapfile size in /etc/dphys-swapfile
      ansible.builtin.lineinfile:
        path: /etc/dphys-swapfile
        regexp: '^#?CONF_SWAPSIZE='
        line: "CONF_SWAPSIZE={{ swap_size_mb }}"
      register: swap_cfg

    - name: Apply swapfile configuration
      ansible.builtin.shell: |
        dphys-swapfile swapoff || true
        dphys-swapfile setup
        dphys-swapfile swapon
      when: swap_cfg.changed or swap_status.stdout == ""

    # ---------------------------------------------------------
    # 2. Boot Config Detection, UART, Watchdog & DS3231 RTC
    # ---------------------------------------------------------
    - name: Detect active boot firmware directory
      ansible.builtin.stat:
        path: /boot/firmware/config.txt
      register: firmware_cfg

    - name: Set boot config and cmdline paths
      ansible.builtin.set_fact:
        boot_config_path: "{{ '/boot/firmware/config.txt' if firmware_cfg.stat.exists else '/boot/config.txt' }}"
        boot_cmdline_path: "{{ '/boot/firmware/cmdline.txt' if firmware_cfg.stat.exists else '/boot/cmdline.txt' }}"

    - name: Enable hardware UART in boot config (for LiuDr miniUART support)
      ansible.builtin.lineinfile:
        path: "{{ boot_config_path }}"
        regexp: '^#?enable_uart='
        line: "enable_uart=1"
      when: enable_hardware_uart or liudr_mode in ['uart', 'auto']
      notify: Reboot Raspberry Pi

    - name: Disable serial getty console services so UART is free for SDI-12
      ansible.builtin.systemd:
        name: "{{ item }}"
        enabled: false
        state: stopped
      loop:
        - serial-getty@ttyAMA0.service
        - serial-getty@ttyS0.service
      failed_when: false
      when: enable_hardware_uart or liudr_mode in ['uart', 'auto']

    - name: Remove serial console kernel parameter from cmdline.txt
      ansible.builtin.replace:
        path: "{{ boot_cmdline_path }}"
        regexp: 'console=(serial0|ttyAMA0|ttyS0),\d+\s*'
        replace: ''
      when: enable_hardware_uart or liudr_mode in ['uart', 'auto']
      notify: Reboot Raspberry Pi

    - name: Enable BCM2835 hardware watchdog in boot config
      ansible.builtin.lineinfile:
        path: "{{ boot_config_path }}"
        regexp: '^#?dtparam=watchdog='
        line: "dtparam=watchdog=on"
      when: enable_hardware_watchdog
      notify: Reboot Raspberry Pi

    - name: Configure systemd RuntimeWatchdogSec and RebootWatchdogSec
      ansible.builtin.lineinfile:
        path: /etc/systemd/system.conf
        regexp: "{{ item.regexp }}"
        line: "{{ item.line }}"
      loop:
        - { regexp: '^#?RuntimeWatchdogSec=', line: 'RuntimeWatchdogSec=15s' }
        - { regexp: '^#?RebootWatchdogSec=', line: 'RebootWatchdogSec=2min' }
      when: enable_hardware_watchdog
      notify: Reload systemd daemon

    - name: Enable I2C and DS3231 RTC overlay in boot config
      ansible.builtin.lineinfile:
        path: "{{ boot_config_path }}"
        regexp: "{{ item.regexp }}"
        line: "{{ item.line }}"
      loop:
        - { regexp: '^#?dtparam=i2c_arm=', line: 'dtparam=i2c_arm=on' }
        - { regexp: '^#?dtoverlay=i2c-rtc', line: 'dtoverlay=i2c-rtc,ds3231' }
      when: enable_ds3231_rtc
      notify: Reboot Raspberry Pi

    - name: Remove fake-hwclock when hardware RTC is enabled
      ansible.builtin.apt:
        name: fake-hwclock
        state: absent
        purge: true
      when: enable_ds3231_rtc

    - name: Enable hardware clock sync in /lib/udev/hwclock-set
      ansible.builtin.replace:
        path: /lib/udev/hwclock-set
        regexp: '^(if \[ -e /run/systemd/system \] ; then
\s+exit 0
fi)'
        replace: '#if [ -e /run/systemd/system ] ; then
#    exit 0
#fi'
      when: enable_ds3231_rtc

    # ---------------------------------------------------------
    # 3. External Drive Mount (/etc/fstab with nofail)
    # ---------------------------------------------------------
    - name: Create primary mount point directory
      ansible.builtin.file:
        path: "{{ primary_mount_point }}"
        state: directory
        owner: "{{ station_user }}"
        group: "{{ station_group }}"
        mode: "0755"

    - name: Configure resilient external drive mount in /etc/fstab
      ansible.posix.mount:
        path: "{{ primary_mount_point }}"
        src: "UUID={{ external_drive_uuid }}"
        fstype: "{{ external_drive_fstype }}"
        opts: "{{ 'defaults,nofail,x-systemd.device-timeout=5s,uid=1000,gid=1000' if external_drive_fstype in ['exfat', 'vfat'] else 'defaults,nofail,x-systemd.device-timeout=5s' }}"
        dump: "0"
        passno: "2"
        state: present
      when: external_drive_uuid != "" and ("YOUR-" not in external_drive_uuid)

    - name: Attempt to mount /etc/fstab entries (non-fatal if drive unplugged)
      ansible.builtin.command: mount -a
      register: mount_res
      failed_when: false
      changed_when: false

    # ---------------------------------------------------------
    # 4. Project Directories, Python Venv & Application Files
    # ---------------------------------------------------------
    - name: Create project and fallback log directories
      ansible.builtin.file:
        path: "{{ item }}"
        state: directory
        owner: "{{ station_user }}"
        group: "{{ station_group }}"
        mode: "0755"
      loop:
        - "{{ project_dir }}"
        - "{{ fallback_log_dir }}"

    - name: Create Python virtual environment if missing
      ansible.builtin.command: "python3 -m venv {{ python_venv_dir }}"
      args:
        creates: "{{ python_bin }}"
      become_user: "{{ station_user }}"

    - name: Install Python dependencies into virtual environment
      ansible.builtin.pip:
        name:
          - pyserial
          - gspread
          - google-auth
        virtualenv: "{{ python_venv_dir }}"
        state: present
      become_user: "{{ station_user }}"

    - name: Deploy Google Cloud service_account.json
      ansible.builtin.copy:
        src: files/service_account.json
        dest: "{{ service_account_dest }}"
        owner: "{{ station_user }}"
        group: "{{ station_group }}"
        mode: "0600"

    - name: Deploy ws_main.py from template
      ansible.builtin.template:
        src: templates/ws_main.py.j2
        dest: "{{ project_dir }}/ws_main.py"
        owner: "{{ station_user }}"
        group: "{{ station_group }}"
        mode: "0755"
      notify: Restart station services

    - name: Deploy ws_sync_sheets.py from template
      ansible.builtin.template:
        src: templates/ws_sync_sheets.py.j2
        dest: "{{ project_dir }}/ws_sync_sheets.py"
        owner: "{{ station_user }}"
        group: "{{ station_group }}"
        mode: "0755"
      notify: Restart station services

    # ---------------------------------------------------------
    # 5. Memory-Tuned Systemd Services
    # ---------------------------------------------------------
    - name: Deploy ws-logger.service
      ansible.builtin.template:
        src: templates/ws-logger.service.j2
        dest: /etc/systemd/system/ws-logger.service
        owner: root
        group: root
        mode: "0644"
      notify:
        - Reload systemd daemon
        - Restart station services

    - name: Deploy ws-sheets-sync.service
      ansible.builtin.template:
        src: templates/ws-sheets-sync.service.j2
        dest: /etc/systemd/system/ws-sheets-sync.service
        owner: root
        group: root
        mode: "0644"
      notify:
        - Reload systemd daemon
        - Restart station services

    - name: Enable and start station systemd services
      ansible.builtin.systemd:
        name: "{{ item }}"
        enabled: true
        state: started
        daemon_reload: true
      loop:
        - ws-logger.service
        - ws-sheets-sync.service

  handlers:
    - name: Reload systemd daemon
      ansible.builtin.systemd:
        daemon_reload: true

    - name: Restart station services
      ansible.builtin.systemd:
        name: "{{ item }}"
        state: restarted
      loop:
        - ws-logger.service
        - ws-sheets-sync.service

    - name: Reboot Raspberry Pi
      ansible.builtin.reboot:
        reboot_timeout: 300
EOF

# ------------------------------------------------------------------------------
# 6. templates/ws_main.py.j2 (Supports LiuDr USB & UART)
# ------------------------------------------------------------------------------
cat << 'EOF' > "${TARGET_DIR}/templates/ws_main.py.j2"
# Managed by Ansible - Unified SDI-12 Station Logger ({{ station_id }})

from collections import defaultdict
import csv
import glob
import os
import re
import sqlite3
import time
from datetime import datetime

import serial
import serial.tools.list_ports

# --- Station & Sensor Configuration ---
STATION_ID = os.getenv("WS_STATION_ID", "{{ station_id }}")

BAUD_RATE = 9600
TIMEOUT = 2
INTERVAL_SECONDS = {{ poll_interval_seconds }}

# LiuDr Interface Mode: "auto" | "usb" | "uart"
LIUDR_MODE = os.getenv("WS_LIUDR_MODE", "{{ liudr_mode }}").strip().lower()
LIUDR_SERIAL_NUMBER = os.getenv("WS_LIUDR_SERIAL", "{{ liudr_serial_number }}").strip()
LIUDR_UART_PORT = os.getenv("WS_LIUDR_UART_PORT", "{{ liudr_uart_port }}").strip()

CS655_ADDRESS = os.getenv("WS_CS655_ADDR", "{{ cs655_address }}")
CLIMAVUE_ADDRESS = os.getenv("WS_CLIMAVUE_ADDR", "{{ climavue_address }}")

# --- Storage Paths (1 TB External Drive Primary + microSD Fallback) ---
PRIMARY_MOUNT_POINT = "{{ primary_mount_point }}"
PRIMARY_LOG_DIR = "{{ primary_log_dir }}"
FALLBACK_LOG_DIR = "{{ fallback_log_dir }}"

HEADERS = [
    "Station_ID",
    "Timestamp",
    "VWC_m3_m3",
    "EC_dS_m",
    "Soil_Temp_C",
    "Permittivity",
    "Period_us",
    "Voltage_Ratio",
    "Solar_W_m2",
    "Precip_mm",
    "Lightning_Strikes",
    "Lightning_Dist_km",
    "Wind_Speed_m_s",
    "Wind_Dir_deg",
    "Max_Wind_Speed_m_s",
    "Air_Temp_C",
    "Vapor_Pressure_kpa",
    "Baro_Pressure_kpa",
    "Rel_Humidity_frac",
    "Humidity_Temp_C",
    "Tilt_NS_deg",
    "Tilt_WE_deg",
    "Compass_Heading_deg",
    "North_Wind_m_s",
    "East_Wind_m_s",
    "Gust_10s_m_s",
]

ERROR_HEADERS = [
    "Station_ID",
    "Logged_At",
    "Scheduled_Timestamp",
    "Component",
    "Error_Type",
    "Details",
]

DATA_COLUMNS = [
    "station_id",
    "timestamp",
    "vwc_m3_m3",
    "ec_ds_m",
    "soil_temp_c",
    "permittivity",
    "period_us",
    "voltage_ratio",
    "solar_w_m2",
    "precip_mm",
    "lightning_strikes",
    "lightning_dist_km",
    "wind_speed_m_s",
    "wind_dir_deg",
    "max_wind_speed_m_s",
    "air_temp_c",
    "vapor_pressure_kpa",
    "baro_pressure_kpa",
    "rel_humidity_frac",
    "humidity_temp_c",
    "tilt_ns_deg",
    "tilt_we_deg",
    "compass_heading_deg",
    "north_wind_m_s",
    "east_wind_m_s",
    "gust_10s_m_s",
    "synced",
]

_using_fallback_storage = False


def ensure_csv_with_header(filepath: str, headers: list[str]) -> None:
    parent_dir = os.path.dirname(filepath)
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)
    if not os.path.exists(filepath) or os.path.getsize(filepath) == 0:
        with open(filepath, mode="w", newline="") as f:
            csv.writer(f).writerow(headers)


def get_monthly_csv_paths(
    dt: datetime | None = None, base_dir: str | None = None
) -> tuple[str, str]:
    active_dir = base_dir or FALLBACK_LOG_DIR
    target_dt = dt or datetime.now()
    month_tag = target_dt.strftime("%Y-%m")
    data_csv = os.path.join(active_dir, f"{STATION_ID}_log_{month_tag}.csv")
    error_csv = os.path.join(active_dir, f"{STATION_ID}_errors_{month_tag}.csv")
    return data_csv, error_csv


def get_annual_db_path(dt: datetime | None = None, base_dir: str | None = None) -> str:
    active_dir = base_dir or FALLBACK_LOG_DIR
    target_dt = dt or datetime.now()
    return os.path.join(active_dir, f"{STATION_ID}_data_{target_dt.strftime('%Y')}.db")


def ensure_sqlite_schema(db_file: str) -> None:
    os.makedirs(os.path.dirname(db_file), exist_ok=True)
    with sqlite3.connect(db_file, timeout=10.0) as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA cache_size = -2000;")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sensor_readings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                station_id TEXT NOT NULL,
                timestamp TEXT NOT NULL,
                vwc_m3_m3 REAL,
                ec_ds_m REAL,
                soil_temp_c REAL,
                permittivity REAL,
                period_us REAL,
                voltage_ratio REAL,
                solar_w_m2 REAL,
                precip_mm REAL,
                lightning_strikes REAL,
                lightning_dist_km REAL,
                wind_speed_m_s REAL,
                wind_dir_deg REAL,
                max_wind_speed_m_s REAL,
                air_temp_c REAL,
                vapor_pressure_kpa REAL,
                baro_pressure_kpa REAL,
                rel_humidity_frac REAL,
                humidity_temp_c REAL,
                tilt_ns_deg REAL,
                tilt_we_deg REAL,
                compass_heading_deg REAL,
                north_wind_m_s REAL,
                east_wind_m_s REAL,
                gust_10s_m_s REAL,
                synced INTEGER NOT NULL DEFAULT 0
            );
            """
        )
        conn.execute(
            """
            DELETE FROM sensor_readings
            WHERE id NOT IN (
                SELECT MIN(id) FROM sensor_readings GROUP BY station_id, timestamp
            );
            """
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_readings_station_ts_unique "
            "ON sensor_readings(station_id, timestamp);"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_readings_synced ON sensor_readings(synced);"
        )


def reconcile_fallback_to_primary() -> int:
    fallback_dbs = sorted(glob.glob(os.path.join(FALLBACK_LOG_DIR, f"{STATION_ID}_data_*.db")))
    if not fallback_dbs:
        return 0

    total_reconciled = 0
    cols_sql = ", ".join(DATA_COLUMNS)
    placeholders = ", ".join("?" for _ in DATA_COLUMNS)

    for fallback_db in fallback_dbs:
        try:
            with sqlite3.connect(fallback_db, timeout=10.0) as fb_conn:
                rows = fb_conn.execute(
                    f"SELECT id, {cols_sql} FROM sensor_readings ORDER BY id ASC;"
                ).fetchall()

            if not rows:
                continue

            rows_by_year: dict[str, list[tuple]] = defaultdict(list)
            for row in rows:
                year_str = str(row[2])[:4]
                rows_by_year[year_str].append(row)

            reconciled_ids: list[int] = []
            for year_str, year_rows in rows_by_year.items():
                primary_db = os.path.join(PRIMARY_LOG_DIR, f"{STATION_ID}_data_{year_str}.db")
                ensure_sqlite_schema(primary_db)

                payloads = [r[1:] for r in year_rows]
                with sqlite3.connect(primary_db, timeout=10.0) as pri_conn:
                    pri_conn.executemany(
                        f"INSERT OR IGNORE INTO sensor_readings ({cols_sql}) VALUES ({placeholders});",
                        payloads,
                    )
                reconciled_ids.extend(r[0] for r in year_rows)

            if reconciled_ids:
                id_placeholders = ", ".join("?" for _ in reconciled_ids)
                with sqlite3.connect(fallback_db, timeout=10.0) as fb_conn:
                    fb_conn.execute(
                        f"DELETE FROM sensor_readings WHERE id IN ({id_placeholders});",
                        reconciled_ids,
                    )
                total_reconciled += len(reconciled_ids)

        except sqlite3.Error as err:
            print(f"[STORAGE] Warning: Could not reconcile {fallback_db} yet: {err}", flush=True)

    if total_reconciled > 0:
        print(
            f"[STORAGE] Reconciled {total_reconciled} buffered fallback row(s) -> {PRIMARY_LOG_DIR}",
            flush=True,
        )
    return total_reconciled


def get_active_log_dir(scheduled_timestamp: str | None = None) -> str:
    global _using_fallback_storage

    drive_ready = False
    if os.path.ismount(PRIMARY_MOUNT_POINT):
        try:
            os.makedirs(PRIMARY_LOG_DIR, exist_ok=True)
            if os.access(PRIMARY_LOG_DIR, os.W_OK):
                drive_ready = True
        except OSError:
            drive_ready = False

    if drive_ready:
        if _using_fallback_storage:
            print(f"[STORAGE] External drive restored -> {PRIMARY_LOG_DIR}", flush=True)
            _using_fallback_storage = False
        reconcile_fallback_to_primary()
        return PRIMARY_LOG_DIR

    os.makedirs(FALLBACK_LOG_DIR, exist_ok=True)
    if not _using_fallback_storage:
        _using_fallback_storage = True
        msg = (
            f"External drive {PRIMARY_MOUNT_POINT} unavailable; "
            f"falling back to microSD ({FALLBACK_LOG_DIR})"
        )
        print(f"[STORAGE] WARNING: {msg}", flush=True)
        if scheduled_timestamp:
            log_error(scheduled_timestamp, "StorageManager", "StorageFallback", msg)

    return FALLBACK_LOG_DIR


def log_error(
    scheduled_timestamp: str,
    component: str,
    error_type: str,
    details: str,
) -> None:
    now_dt = datetime.now()
    logged_at = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{logged_at}] [{STATION_ID}] ERROR ({component} - {error_type}): {details}", flush=True)

    active_dir = get_active_log_dir(scheduled_timestamp=None)
    _, error_csv_file = get_monthly_csv_paths(now_dt, base_dir=active_dir)

    try:
        ensure_csv_with_header(error_csv_file, ERROR_HEADERS)
        with open(error_csv_file, mode="a", newline="") as f:
            csv.writer(f).writerow(
                [STATION_ID, logged_at, scheduled_timestamp, component, error_type, details]
            )
    except OSError:
        _, fb_error_csv = get_monthly_csv_paths(now_dt, base_dir=FALLBACK_LOG_DIR)
        try:
            ensure_csv_with_header(fb_error_csv, ERROR_HEADERS)
            with open(fb_error_csv, mode="a", newline="") as f:
                csv.writer(f).writerow(
                    [STATION_ID, logged_at, scheduled_timestamp, component, error_type, details]
                )
        except OSError as fb_err:
            print(f"[{logged_at}] CRITICAL: Could not write error CSV: {fb_err}", flush=True)


def init_storage() -> None:
    active_dir = get_active_log_dir("STARTUP")
    data_csv_file, error_csv_file = get_monthly_csv_paths(base_dir=active_dir)
    ensure_csv_with_header(data_csv_file, HEADERS)
    ensure_csv_with_header(error_csv_file, ERROR_HEADERS)
    ensure_sqlite_schema(get_annual_db_path(base_dir=active_dir))


def insert_reading_to_dir(
    target_dir: str,
    scheduled_dt: datetime,
    timestamp: str,
    all_values: list[float | None],
) -> None:
    data_csv_file, _ = get_monthly_csv_paths(scheduled_dt, base_dir=target_dir)
    db_file = get_annual_db_path(scheduled_dt, base_dir=target_dir)

    ensure_csv_with_header(data_csv_file, HEADERS)
    with open(data_csv_file, mode="a", newline="") as f:
        csv.writer(f).writerow(
            [STATION_ID, timestamp, *["" if v is None else v for v in all_values]]
        )

    ensure_sqlite_schema(db_file)
    with sqlite3.connect(db_file, timeout=10.0) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO sensor_readings (
                station_id, timestamp,
                vwc_m3_m3, ec_ds_m, soil_temp_c, permittivity, period_us, voltage_ratio,
                solar_w_m2, precip_mm, lightning_strikes, lightning_dist_km,
                wind_speed_m_s, wind_dir_deg, max_wind_speed_m_s,
                air_temp_c, vapor_pressure_kpa, baro_pressure_kpa,
                rel_humidity_frac, humidity_temp_c,
                tilt_ns_deg, tilt_we_deg, compass_heading_deg,
                north_wind_m_s, east_wind_m_s, gust_10s_m_s,
                synced
            ) VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0
            );
            """,
            (STATION_ID, timestamp, *all_values),
        )


def log_combined_reading(
    timestamp: str,
    cs655_vals: list[float] | None,
    climavue_vals: list[float] | None,
) -> None:
    cs_row = cs655_vals if cs655_vals else [None] * 6
    cv_row = climavue_vals if climavue_vals else [None] * 18
    all_values: list[float | None] = cs_row + cv_row

    scheduled_dt = datetime.strptime(timestamp, "%Y-%m-%d %H:%M:%S")
    active_dir = get_active_log_dir(timestamp)

    try:
        insert_reading_to_dir(active_dir, scheduled_dt, timestamp, all_values)
    except (OSError, sqlite3.Error) as primary_err:
        if active_dir != FALLBACK_LOG_DIR:
            log_error(
                timestamp,
                "StorageManager",
                "DriveWriteFailed",
                f"Write failed on {active_dir} ({primary_err}); failing over to microSD",
            )
            insert_reading_to_dir(FALLBACK_LOG_DIR, scheduled_dt, timestamp, all_values)
        else:
            raise


def find_liudr_usb_port(serial_number: str | None = LIUDR_SERIAL_NUMBER) -> str | None:
    if serial_number:
        by_id_matches = glob.glob(f"/dev/serial/by-id/*{serial_number}*")
        if by_id_matches:
            return by_id_matches[0]

    ftdi_ports = [p for p in serial.tools.list_ports.comports() if p.vid == 0x0403]

    if serial_number:
        for port in ftdi_ports:
            if port.serial_number == serial_number:
                return port.device
        return None

    if ftdi_ports:
        return ftdi_ports[0].device

    return None


def find_liudr_uart_port(uart_port: str = LIUDR_UART_PORT) -> str | None:
    if uart_port and os.path.exists(uart_port):
        return uart_port
    for candidate in ("/dev/serial0", "/dev/ttyAMA0", "/dev/ttyS0"):
        if os.path.exists(candidate):
            return candidate
    return None


def resolve_liudr_adapter() -> tuple[str | None, str]:
    mode = LIUDR_MODE if LIUDR_MODE in ("usb", "uart", "auto") else "auto"

    if mode in ("usb", "auto"):
        usb_port = find_liudr_usb_port(LIUDR_SERIAL_NUMBER or None)
        if usb_port:
            return usb_port, "usb"
        if mode == "usb":
            return None, "usb"

    if mode in ("uart", "auto"):
        uart_port = find_liudr_uart_port(LIUDR_UART_PORT)
        if uart_port:
            return uart_port, "uart"

    return None, mode


def send_sdi12_command(ser: serial.Serial, command: str) -> str:
    ser.reset_input_buffer()
    ser.write(command.encode("ascii"))
    return ser.readline().decode("ascii", errors="ignore").strip()


def parse_sdi12_values(response: str, expected_address: str) -> list[float]:
    if not response.startswith(expected_address):
        return []
    payload = response[len(expected_address) :]
    return [float(x) for x in re.findall(r"[+-](?:\d+\.?\d*|\.\d+)", payload)]


def trigger_sdi12_measurement(
    ser: serial.Serial, address: str, cmd: str = "M!", default_wait: int = 2
) -> int | None:
    send_sdi12_command(ser, f"{address}!")
    time.sleep(0.3)

    full_cmd = f"{address}{cmd}"
    resp = send_sdi12_command(ser, full_cmd)

    if not resp.startswith(address):
        time.sleep(0.5)
        send_sdi12_command(ser, f"{address}!")
        time.sleep(0.3)
        resp = send_sdi12_command(ser, full_cmd)

    if not resp.startswith(address):
        return None

    wait_seconds = int(resp[1:4]) if len(resp) >= 4 and resp[1:4].isdigit() else default_wait
    expected_count = int(resp[4:]) if len(resp) >= 5 and resp[4:].isdigit() else 0

    time.sleep(wait_seconds + 0.5)
    return expected_count


def read_cs655(ser: serial.Serial, address: str) -> tuple[list[float] | None, str | None]:
    expected = trigger_sdi12_measurement(ser, address, cmd="M3!", default_wait=2)
    if expected is None:
        return None, f"No response to {address}M3! measurement command"

    target_count = expected if expected > 0 else 6
    values: list[float] = []
    last_raw = ""

    for d_idx in range(4):
        if len(values) >= target_count:
            break
        last_raw = send_sdi12_command(ser, f"{address}D{d_idx}!")
        chunk = parse_sdi12_values(last_raw, address)
        if not chunk:
            break
        values.extend(chunk)

    if len(values) < 6:
        return (
            None,
            f"Incomplete CS655 payload ({len(values)}/6 values); last response: {last_raw!r}",
        )

    return values[:6], None


def read_climavue50(ser: serial.Serial, address: str) -> tuple[list[float] | None, str | None]:
    expected = trigger_sdi12_measurement(ser, address, cmd="C!", default_wait=2)
    if expected is None:
        return None, f"No response to {address}C! concurrent measurement command"

    target_count = expected if expected > 0 else 18
    values: list[float] = []
    last_raw = ""

    for d_idx in range(10):
        if len(values) >= target_count:
            break
        chunk: list[float] = []
        for _ in range(3):
            last_raw = send_sdi12_command(ser, f"{address}D{d_idx}!")
            chunk = parse_sdi12_values(last_raw, address)
            if chunk:
                break
            time.sleep(0.5)
        if not chunk:
            break
        values.extend(chunk)

    if len(values) < 18:
        return (
            None,
            f"Incomplete ClimaVue50 payload ({len(values)}/18 values); last response: {last_raw!r}",
        )

    return values[:18], None


def get_next_interval_epoch(interval_seconds: int = INTERVAL_SECONDS) -> float:
    now = time.time()
    return float(((int(now) // interval_seconds) + 1) * interval_seconds)


def main() -> None:
    try:
        init_storage()
    except Exception as init_err:
        log_error("STARTUP", "StorageInit", type(init_err).__name__, str(init_err))
        raise

    active_dir = get_active_log_dir()
    detected_port, detected_kind = resolve_liudr_adapter()
    print(f"Logging Unified SDI-12 Station Data [{STATION_ID}]:")
    print(f"  CS655 Addr:      {CS655_ADDRESS}")
    print(f"  ClimaVue50 Addr: {CLIMAVUE_ADDRESS}")
    print(f"  Active Storage:  {active_dir}")
    print(f"  Fallback Dir:    {FALLBACK_LOG_DIR}")
    print(f"  LiuDr Mode:      {LIUDR_MODE} (detected: {detected_kind} -> {detected_port or 'NONE'})")
    print(f"  USB Serial ID:   {LIUDR_SERIAL_NUMBER or 'AUTO'}")
    print(f"  UART Port:       {LIUDR_UART_PORT}", flush=True)

    try:
        while True:
            next_run = get_next_interval_epoch(INTERVAL_SECONDS)
            scheduled_dt = datetime.fromtimestamp(next_run)
            timestamp = scheduled_dt.strftime("%Y-%m-%d %H:%M:%S")
            print(f"[{STATION_ID}] Next poll aligned to {timestamp}...", flush=True)

            while True:
                remaining = next_run - time.time()
                if remaining <= 0:
                    break
                time.sleep(min(remaining, 1.0))

            port, adapter_kind = resolve_liudr_adapter()
            if not port:
                log_error(
                    timestamp,
                    "LiuDrAdapter",
                    "AdapterNotFound",
                    f"LiuDr adapter not detected (mode={LIUDR_MODE}, "
                    f"usb_serial={LIUDR_SERIAL_NUMBER or 'AUTO'}, uart={LIUDR_UART_PORT})",
                )
                continue

            try:
                with serial.Serial(port, BAUD_RATE, timeout=TIMEOUT) as ser:
                    time.sleep(2.5 if adapter_kind == "usb" else 0.2)
                    ser.reset_input_buffer()

                    cs655_vals, cs655_err = read_cs655(ser, CS655_ADDRESS)
                    time.sleep(0.2)
                    climavue_vals, climavue_err = read_climavue50(ser, CLIMAVUE_ADDRESS)

                if cs655_err:
                    log_error(
                        timestamp, f"CS655_Addr_{CS655_ADDRESS}", "SensorReadFailed", cs655_err
                    )

                if climavue_err:
                    log_error(
                        timestamp,
                        f"ClimaVue50_Addr_{CLIMAVUE_ADDRESS}",
                        "SensorReadFailed",
                        climavue_err,
                    )

                if cs655_vals or climavue_vals:
                    log_combined_reading(timestamp, cs655_vals, climavue_vals)

                    cs_summary = (
                        f"VWC={cs655_vals[0]:.4f} m³/m³, SoilT={cs655_vals[2]:.2f}°C"
                        if cs655_vals
                        else "CS655=FAILED"
                    )
                    cv_summary = (
                        f"AirT={climavue_vals[7]:.1f}°C, Wind={climavue_vals[4]:.2f}m/s, "
                        f"Rain={climavue_vals[1]:.3f}mm"
                        if climavue_vals
                        else "ClimaVue50=FAILED"
                    )
                    print(
                        f"[{timestamp}] [{STATION_ID}] ({adapter_kind}:{port}) Logged -> "
                        f"{cs_summary} | {cv_summary}",
                        flush=True,
                    )

            except serial.SerialException as e:
                log_error(
                    timestamp, "SerialPort", "SerialException", f"{adapter_kind}:{port}: {e}"
                )
            except sqlite3.Error as e:
                log_error(timestamp, "SQLiteDB", "SQLiteError", str(e))
            except OSError as e:
                log_error(timestamp, "FileSystem", "OSError", str(e))
            except Exception as e:
                log_error(timestamp, "LoggerLoop", type(e).__name__, str(e))

    except KeyboardInterrupt:
        print("
Logging stopped by user.")


if __name__ == "__main__":
    main()
EOF

# ------------------------------------------------------------------------------
# 7. templates/ws_sync_sheets.py.j2
# ------------------------------------------------------------------------------
cat << 'EOF' > "${TARGET_DIR}/templates/ws_sync_sheets.py.j2"
# Managed by Ansible - Memory-Tuned Dual-Tab Google Sheets Sync Service ({{ station_id }})

import csv
import gc
import glob
import itertools
import json
import os
import sqlite3
import time
from datetime import datetime

import gspread
from google.oauth2.service_account import Credentials

STATION_ID = os.getenv("WS_STATION_ID", "{{ station_id }}")

PRIMARY_MOUNT_POINT = "{{ primary_mount_point }}"
PRIMARY_LOG_DIR = "{{ primary_log_dir }}"
FALLBACK_LOG_DIR = "{{ fallback_log_dir }}"

ERROR_STATE_FILE = os.path.join(FALLBACK_LOG_DIR, f"{STATION_ID}_errors_sync_state.json")

SERVICE_ACCOUNT_FILE = os.getenv("WS_SERVICE_ACCOUNT_FILE", "{{ service_account_dest }}")
SPREADSHEET_ID = os.getenv("WS_SPREADSHEET_ID", "{{ spreadsheet_id }}")

DATA_WORKSHEET_NAME = os.getenv("WS_DATA_WORKSHEET", "{{ data_worksheet_name }}")
ERROR_WORKSHEET_NAME = os.getenv("WS_ERROR_WORKSHEET", "{{ error_worksheet_name }}")

BATCH_SIZE = {{ sync_batch_size }}
SYNC_INTERVAL_SECONDS = {{ sync_interval_seconds }}

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]

DATA_HEADERS = [
    "Station_ID",
    "Timestamp",
    "VWC_m3_m3",
    "EC_dS_m",
    "Soil_Temp_C",
    "Permittivity",
    "Period_us",
    "Voltage_Ratio",
    "Solar_W_m2",
    "Precip_mm",
    "Lightning_Strikes",
    "Lightning_Dist_km",
    "Wind_Speed_m_s",
    "Wind_Dir_deg",
    "Max_Wind_Speed_m_s",
    "Air_Temp_C",
    "Vapor_Pressure_kpa",
    "Baro_Pressure_kpa",
    "Rel_Humidity_frac",
    "Humidity_Temp_C",
    "Tilt_NS_deg",
    "Tilt_WE_deg",
    "Compass_Heading_deg",
    "North_Wind_m_s",
    "East_Wind_m_s",
    "Gust_10s_m_s",
]

ERROR_HEADERS = [
    "Station_ID",
    "Logged_At",
    "Scheduled_Timestamp",
    "Component",
    "Error_Type",
    "Details",
]

DB_COLUMNS = [
    "id",
    "station_id",
    "timestamp",
    "vwc_m3_m3",
    "ec_ds_m",
    "soil_temp_c",
    "permittivity",
    "period_us",
    "voltage_ratio",
    "solar_w_m2",
    "precip_mm",
    "lightning_strikes",
    "lightning_dist_km",
    "wind_speed_m_s",
    "wind_dir_deg",
    "max_wind_speed_m_s",
    "air_temp_c",
    "vapor_pressure_kpa",
    "baro_pressure_kpa",
    "rel_humidity_frac",
    "humidity_temp_c",
    "tilt_ns_deg",
    "tilt_we_deg",
    "compass_heading_deg",
    "north_wind_m_s",
    "east_wind_m_s",
    "gust_10s_m_s",
]


def get_candidate_log_dirs() -> list[str]:
    dirs = [FALLBACK_LOG_DIR]
    if os.path.ismount(PRIMARY_MOUNT_POINT) and os.path.exists(PRIMARY_LOG_DIR):
        dirs.append(PRIMARY_LOG_DIR)
    return dirs


def get_or_create_worksheet(
    spreadsheet: gspread.Spreadsheet, title: str, headers: list[str]
) -> gspread.Worksheet:
    try:
        worksheet = spreadsheet.worksheet(title)
    except gspread.WorksheetNotFound:
        worksheet = spreadsheet.add_worksheet(title=title, rows=1000, cols=len(headers))

    if not worksheet.row_values(1):
        worksheet.append_row(headers, value_input_option="USER_ENTERED")

    return worksheet


def connect_worksheets() -> tuple[gspread.Worksheet, gspread.Worksheet]:
    creds = Credentials.from_service_account_file(SERVICE_ACCOUNT_FILE, scopes=SCOPES)
    client = gspread.authorize(creds)
    spreadsheet = client.open_by_key(SPREADSHEET_ID)

    data_ws = get_or_create_worksheet(spreadsheet, DATA_WORKSHEET_NAME, DATA_HEADERS)
    error_ws = get_or_create_worksheet(spreadsheet, ERROR_WORKSHEET_NAME, ERROR_HEADERS)
    return data_ws, error_ws


def fetch_unsynced_rows(db_file: str, limit: int = BATCH_SIZE) -> list[tuple]:
    if not os.path.exists(db_file):
        return []

    query = f"""
        SELECT {", ".join(DB_COLUMNS)}
        FROM sensor_readings
        WHERE synced = 0
        ORDER BY id ASC
        LIMIT ?;
    """
    with sqlite3.connect(db_file, timeout=10.0) as conn:
        conn.execute("PRAGMA cache_size = -2000;")
        return conn.execute(query, (limit,)).fetchall()


def mark_rows_synced(db_file: str, row_ids: list[int]) -> None:
    if not row_ids:
        return

    placeholders = ", ".join("?" for _ in row_ids)
    query = f"UPDATE sensor_readings SET synced = 1 WHERE id IN ({placeholders});"

    with sqlite3.connect(db_file, timeout=10.0) as conn:
        conn.execute("PRAGMA cache_size = -2000;")
        conn.execute(query, row_ids)


def sync_sensor_data_batch(db_file: str, worksheet: gspread.Worksheet) -> int:
    rows = fetch_unsynced_rows(db_file, BATCH_SIZE)
    if not rows:
        return 0

    row_ids = [row[0] for row in rows]
    sheet_rows = [["" if val is None else val for val in row[1:]] for row in rows]

    worksheet.append_rows(sheet_rows, value_input_option="USER_ENTERED")
    mark_rows_synced(db_file, row_ids)
    return len(row_ids)


def load_error_sync_state() -> dict[str, int]:
    if not os.path.exists(ERROR_STATE_FILE):
        return {}
    try:
        with open(ERROR_STATE_FILE, mode="r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict):
                return {str(k): int(v) for k, v in data.items() if isinstance(v, int)}
    except (OSError, ValueError, json.JSONDecodeError):
        pass
    return {}


def save_error_sync_state(state: dict[str, int]) -> None:
    os.makedirs(os.path.dirname(ERROR_STATE_FILE), exist_ok=True)
    tmp_file = f"{ERROR_STATE_FILE}.tmp"
    with open(tmp_file, mode="w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp_file, ERROR_STATE_FILE)


def sync_error_csvs_in_dir(log_dir: str, worksheet: gspread.Worksheet) -> int:
    error_files = sorted(glob.glob(os.path.join(log_dir, f"{STATION_ID}_errors_*.csv")))
    if not error_files:
        return 0

    state = load_error_sync_state()
    total_pushed = 0

    for filepath in error_files:
        offset = state.get(filepath, 0)
        try:
            with open(filepath, mode="r", newline="", encoding="utf-8") as f:
                reader = csv.reader(f)
                if next(reader, None) is None:
                    continue

                remaining_iter = itertools.islice(reader, offset, None)
                first_batch = list(itertools.islice(remaining_iter, BATCH_SIZE))

                if not first_batch and offset > 0:
                    f.seek(0)
                    reader = csv.reader(f)
                    next(reader, None)
                    offset = 0
                    remaining_iter = reader
                    first_batch = list(itertools.islice(remaining_iter, BATCH_SIZE))

                batch = first_batch
                while batch:
                    normalized_batch = [
                        (row + [""] * len(ERROR_HEADERS))[: len(ERROR_HEADERS)]
                        for row in batch
                    ]
                    worksheet.append_rows(normalized_batch, value_input_option="USER_ENTERED")
                    offset += len(batch)
                    total_pushed += len(batch)
                    state[filepath] = offset
                    save_error_sync_state(state)

                    batch = list(itertools.islice(remaining_iter, BATCH_SIZE))
                    time.sleep(0.5)

        except OSError:
            continue

    return total_pushed


def main() -> None:
    print(f"Starting Memory-Tuned Google Sheets Sync Service [{STATION_ID}]:", flush=True)
    data_ws: gspread.Worksheet | None = None
    error_ws: gspread.Worksheet | None = None

    try:
        while True:
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            try:
                if data_ws is None or error_ws is None:
                    data_ws, error_ws = connect_worksheets()

                for log_dir in get_candidate_log_dirs():
                    for db_file in sorted(glob.glob(os.path.join(log_dir, f"{STATION_ID}_data_*.db"))):
                        total_data_synced = 0
                        while True:
                            count = sync_sensor_data_batch(db_file, data_ws)
                            total_data_synced += count
                            if count < BATCH_SIZE:
                                break
                            time.sleep(0.5)

                        if total_data_synced > 0:
                            print(
                                f"[{now_str}] [{STATION_ID}] Synced {total_data_synced} row(s) "
                                f"from {db_file} -> '{DATA_WORKSHEET_NAME}'.",
                                flush=True,
                            )

                    total_errors_synced = sync_error_csvs_in_dir(log_dir, error_ws)
                    if total_errors_synced > 0:
                        print(
                            f"[{now_str}] [{STATION_ID}] Synced {total_errors_synced} error(s) "
                            f"from {log_dir} -> '{ERROR_WORKSHEET_NAME}'.",
                            flush=True,
                        )

            except gspread.exceptions.APIError as api_err:
                print(f"[{now_str}] [{STATION_ID}] Google Sheets API error: {api_err}", flush=True)
                data_ws = None
                error_ws = None
            except sqlite3.Error as db_err:
                print(f"[{now_str}] [{STATION_ID}] SQLite error: {db_err}", flush=True)
            except Exception as err:
                print(f"[{now_str}] [{STATION_ID}] Sync error: {err}", flush=True)
                data_ws = None
                error_ws = None
            finally:
                gc.collect()

            time.sleep(SYNC_INTERVAL_SECONDS)

    except KeyboardInterrupt:
        print("
Sync service stopped by user.")


if __name__ == "__main__":
    main()
EOF

# ------------------------------------------------------------------------------
# 8. templates/ws-logger.service.j2
# ------------------------------------------------------------------------------
cat << 'EOF' > "${TARGET_DIR}/templates/ws-logger.service.j2"
[Unit]
Description=Unified SDI-12 Weather & Soil Station Logger ({{ station_id }})
After=local-fs.target systemd-udev-settle.service time-sync.target
Wants=systemd-udev-settle.service time-sync.target

[Service]
Type=simple
User={{ station_user }}
Group={{ station_group }}
SupplementaryGroups=dialout
WorkingDirectory={{ project_dir }}
Environment=PYTHONUNBUFFERED=1
Environment=MALLOC_TRIM_THRESHOLD_=65536
Environment=WS_STATION_ID={{ station_id }}
Environment=WS_LIUDR_MODE={{ liudr_mode }}
Environment=WS_LIUDR_SERIAL={{ liudr_serial_number }}
Environment=WS_LIUDR_UART_PORT={{ liudr_uart_port }}
Environment=WS_CS655_ADDR={{ cs655_address }}
Environment=WS_CLIMAVUE_ADDR={{ climavue_address }}
MemoryHigh=60M
MemoryMax=80M
OOMScoreAdjust=-500
ExecStart={{ python_bin }} {{ project_dir }}/ws_main.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF

# ------------------------------------------------------------------------------
# 9. templates/ws-sheets-sync.service.j2
# ------------------------------------------------------------------------------
cat << 'EOF' > "${TARGET_DIR}/templates/ws-sheets-sync.service.j2"
[Unit]
Description=Google Sheets Sync Service for SDI-12 Station ({{ station_id }})
After=network-online.target ws-logger.service
Wants=network-online.target

[Service]
Type=simple
User={{ station_user }}
Group={{ station_group }}
WorkingDirectory={{ project_dir }}
Environment=PYTHONUNBUFFERED=1
Environment=MALLOC_TRIM_THRESHOLD_=65536
Environment=WS_STATION_ID={{ station_id }}
Environment=WS_SERVICE_ACCOUNT_FILE={{ service_account_dest }}
Environment=WS_SPREADSHEET_ID={{ spreadsheet_id }}
Environment=WS_DATA_WORKSHEET={{ data_worksheet_name }}
Environment=WS_ERROR_WORKSHEET={{ error_worksheet_name }}
MemoryHigh=130M
MemoryMax=160M
OOMScoreAdjust=200
ExecStart={{ python_bin }} {{ project_dir }}/ws_sync_sheets.py
Restart=always
RestartSec=15

[Install]
WantedBy=multi-user.target
EOF

chmod +x "${TARGET_DIR}/templates/ws_main.py.j2" "${TARGET_DIR}/templates/ws_sync_sheets.py.j2"

echo ""
echo "Successfully unpacked ./${TARGET_DIR}/ for WS_L01, WS_H01, WS_L_Test, and WS_H_Test."
echo "Next steps:"
echo "  1. cd ${TARGET_DIR}"
echo "  2. Update station IPs in inventory.ini"
echo "  3. Set spreadsheet_id in group_vars/all.yml and copy your JSON key to files/service_account.json"
echo "  4. Set each station's drive UUID and liudr_mode ('auto', 'usb', or 'uart') in host_vars/<STATION>.yml"
echo "  5. Run: ansible-playbook -i inventory.ini deploy.yml --ask-become-pass"
