# Wiring:
# CS655:
#   Green wire  -- SDI-12 Data -> LiuDr S
#   Red wire    -- 12V Power   -> 14.3V external supply +
#   Black+Clear -- Ground      -> Shared ground (-)
#
# ClimaVUE 50 G2:
#   White wire  -- SDI-12 Data -> LiuDr S
#   Brown wire  -- 12V Power   -> 14.3V external supply +
#   Black+Clear -- Ground      -> Shared ground (-)
#
# LiuDr Adapter Options (configured via WS_LIUDR_MODE):
#   - "usb"  : LiuDr USB-to-SDI-12 adapter (FTDI FT231X, auto-detected via serial/VID 0x0403)
#   - "uart" : LiuDr miniUART SDI-12 module wired to Raspberry Pi UART (/dev/serial0 or /dev/ttyAMA0)
#   - "auto" : Prefer USB FTDI adapter if present, otherwise fall back to configured UART port

import csv
import errno
import fcntl
import glob
import os
import re
import sqlite3
import time
from collections import defaultdict
from datetime import datetime

import serial
import serial.tools.list_ports

# --- Station & Sensor Configuration ---
STATION_ID = os.getenv("WS_STATION_ID", "WS_L01")

BAUD_RATE = 9600
TIMEOUT = 2
INTERVAL_SECONDS = 300  # 5 minutes

# LiuDr Interface Mode: "auto" | "usb" | "uart"
LIUDR_MODE = os.getenv("WS_LIUDR_MODE", "auto").strip().lower()
LIUDR_SERIAL_NUMBER = os.getenv("WS_LIUDR_SERIAL", "D30GQN1R").strip()
LIUDR_UART_PORT = os.getenv("WS_LIUDR_UART_PORT", "/dev/serial0").strip()

CS655_ADDRESS = os.getenv("WS_CS655_ADDR", "1")
CLIMAVUE_ADDRESS = os.getenv("WS_CLIMAVUE_ADDR", "2")

# --- Storage Paths (1 TB External Drive Primary + microSD Fallback) ---
PRIMARY_MOUNT_POINT = "/mnt/ssd01"
PRIMARY_LOG_DIR = "/mnt/ssd01/wq_system/log_files"
FALLBACK_LOG_DIR = "/home/f2f/wq_logger/wq_system/ws_logger/log_files"

HEADERS = [
    "Station_ID",
    "Timestamp",
    # CS655 (6 parameters)
    "VWC_m3_m3",
    "EC_dS_m",
    "Soil_Temp_C",
    "Permittivity",
    "Period_us",
    "Voltage_Ratio",
    # ClimaVue 50 G2 (18 parameters)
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
USBDEVFS_RESET = 21780  # _IO('U', 20)


def ensure_csv_with_header(filepath: str, headers: list[str]) -> None:
    """Create parent directory and write header row if the CSV file does not exist or is empty."""
    parent_dir = os.path.dirname(filepath)
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)

    if not os.path.exists(filepath) or os.path.getsize(filepath) == 0:
        with open(filepath, mode="w", newline="") as f:
            csv.writer(f).writerow(headers)


def get_monthly_csv_paths(
    dt: datetime | None = None, base_dir: str | None = None
) -> tuple[str, str]:
    """Return monthly partitioned paths: <STATION>_log_YYYY-MM.csv and <STATION>_errors_YYYY-MM.csv."""
    active_dir = base_dir or FALLBACK_LOG_DIR
    target_dt = dt or datetime.now()
    month_tag = target_dt.strftime("%Y-%m")
    data_csv = os.path.join(active_dir, f"{STATION_ID}_log_{month_tag}.csv")
    error_csv = os.path.join(active_dir, f"{STATION_ID}_errors_{month_tag}.csv")
    return data_csv, error_csv


def get_annual_db_path(dt: datetime | None = None, base_dir: str | None = None) -> str:
    """Return annual SQLite path: <STATION>_data_YYYY.db."""
    active_dir = base_dir or FALLBACK_LOG_DIR
    target_dt = dt or datetime.now()
    return os.path.join(active_dir, f"{STATION_ID}_data_{target_dt.strftime('%Y')}.db")


def ensure_sqlite_schema(db_file: str) -> None:
    """Initialize WAL mode, sensor_readings table, and UNIQUE timestamp index."""
    os.makedirs(os.path.dirname(db_file), exist_ok=True)
    with sqlite3.connect(db_file, timeout=10.0) as conn:
        journal_mode = "DELETE" if db_file.startswith(PRIMARY_MOUNT_POINT) else "WAL"
        conn.execute(f"PRAGMA journal_mode={journal_mode};")
        conn.execute("PRAGMA synchronous=FULL;")
        # conn.execute("PRAGMA journal_mode=WAL;")
        # conn.execute("PRAGMA synchronous=NORMAL;")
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
        # Only run one-time deduplication if the unique index doesn't exist yet
        idx_exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_readings_station_ts_unique';"
        ).fetchone()
        if not idx_exists:
            conn.execute(
                """
                DELETE FROM sensor_readings
                WHERE id NOT IN (
                    SELECT MIN(id) FROM sensor_readings GROUP BY station_id, timestamp
                );
                """
            )
            conn.execute(
                "CREATE UNIQUE INDEX idx_readings_station_ts_unique "
                "ON sensor_readings(station_id, timestamp);"
            )

        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_readings_synced ON sensor_readings(synced);"
        )


def reconcile_fallback_to_primary() -> int:
    """Move buffered rows from all microSD <STATION>_data_*.db files into matching annual primary DBs."""
    fallback_dbs = sorted(
        glob.glob(os.path.join(FALLBACK_LOG_DIR, f"{STATION_ID}_data_*.db"))
    )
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
                primary_db = os.path.join(
                    PRIMARY_LOG_DIR, f"{STATION_ID}_data_{year_str}.db"
                )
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
            print(
                f"[STORAGE] Warning: Could not reconcile {fallback_db} yet: {err}",
                flush=True,
            )

    if total_reconciled > 0:
        print(
            f"[STORAGE] Reconciled {total_reconciled} buffered fallback row(s) -> {PRIMARY_LOG_DIR}",
            flush=True,
        )
    return total_reconciled


def get_active_log_dir(scheduled_timestamp: str | None = None) -> str:
    """Return PRIMARY_LOG_DIR if external drive is mounted & writable; otherwise FALLBACK_LOG_DIR."""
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
    """Append an error record to the active month's error CSV (with microSD fallback)."""
    now_dt = datetime.now()
    logged_at = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    print(
        f"[{logged_at}] [{STATION_ID}] ERROR ({component} - {error_type}): {details}",
        flush=True,
    )

    active_dir = get_active_log_dir(scheduled_timestamp=None)
    _, error_csv_file = get_monthly_csv_paths(now_dt, base_dir=active_dir)

    try:
        ensure_csv_with_header(error_csv_file, ERROR_HEADERS)
        with open(error_csv_file, mode="a", newline="") as f:
            csv.writer(f).writerow(
                [
                    STATION_ID,
                    logged_at,
                    scheduled_timestamp,
                    component,
                    error_type,
                    details,
                ]
            )
    except OSError:
        _, fb_error_csv = get_monthly_csv_paths(now_dt, base_dir=FALLBACK_LOG_DIR)
        try:
            ensure_csv_with_header(fb_error_csv, ERROR_HEADERS)
            with open(fb_error_csv, mode="a", newline="") as f:
                csv.writer(f).writerow(
                    [
                        STATION_ID,
                        logged_at,
                        scheduled_timestamp,
                        component,
                        error_type,
                        details,
                    ]
                )
        except OSError as fb_err:
            print(
                f"[{logged_at}] CRITICAL: Could not write error CSV: {fb_err}",
                flush=True,
            )


def init_storage() -> None:
    """Initialize monthly CSVs and annual SQLite DB on the currently active storage device."""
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
    """Write one row to the monthly CSV and annual SQLite DB inside target_dir."""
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
    """Write one unified row to the active storage device (with mid-write microSD failover)."""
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


# --- LiuDr USB & UART Adapter Discovery ---


def reset_usb_serial_device(port_path: str) -> bool:
    """Issue a kernel USBDEVFS_RESET to the parent USB device of a ttyUSB port."""
    try:
        real_tty = os.path.basename(os.path.realpath(port_path))
        sys_usb_path = os.path.realpath(f"/sys/class/tty/{real_tty}/device/../..")
        busnum_file = os.path.join(sys_usb_path, "busnum")
        devnum_file = os.path.join(sys_usb_path, "devnum")
        if not (os.path.exists(busnum_file) and os.path.exists(devnum_file)):
            return False

        with open(busnum_file) as f:
            busnum = int(f.read().strip())
        with open(devnum_file) as f:
            devnum = int(f.read().strip())

        usb_dev_node = f"/dev/bus/usb/{busnum:03d}/{devnum:03d}"
        with open(usb_dev_node, "wb") as usb_fd:
            fcntl.ioctl(usb_fd, USBDEVFS_RESET, 0)
        return True
    except OSError:
        return False


def find_liudr_usb_port(serial_number: str | None = LIUDR_SERIAL_NUMBER) -> str | None:
    """Locate a LiuDr USB-to-SDI-12 adapter by persistent FTDI serial ID or FTDI VID 0x0403."""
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
    """Verify and return the configured UART device path for a LiuDr miniUART SDI-12 adapter."""
    if uart_port and os.path.exists(uart_port):
        return uart_port
    for candidate in ("/dev/serial0", "/dev/ttyAMA0", "/dev/ttyS0"):
        if os.path.exists(candidate):
            return candidate
    return None


def resolve_liudr_adapter() -> tuple[str | None, str]:
    """
    Resolve the active serial port and settle delay based on LIUDR_MODE:
      - 'usb'  : FTDI USB adapter only (requires ~2.5s settle after DTR open)
      - 'uart' : Hardware/TTL UART miniUART module only (requires ~0.2s settle)
      - 'auto' : Try USB FTDI adapter first; fall back to UART device if no USB adapter is found
    Returns (port_path_or_None, adapter_kind).
    """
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
    """Send an SDI-12 command and read the <CR><LF> terminated response."""
    ser.reset_input_buffer()
    ser.write(command.encode("ascii"))
    return ser.readline().decode("ascii", errors="ignore").strip()


def parse_sdi12_values(response: str, expected_address: str) -> list[float]:
    """Extract signed floats from an SDI-12 D0!..D9! response string."""
    if not response.startswith(expected_address):
        return []
    payload = response[len(expected_address) :]
    return [float(x) for x in re.findall(r"[+-](?:\d+\.?\d*|\.\d+)", payload)]


def trigger_sdi12_measurement(
    ser: serial.Serial, address: str, cmd: str = "M!", default_wait: int = 2
) -> int | None:
    """Wake target sensor with a!, send aM! or aC!, and return expected parameter count."""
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

    wait_seconds = (
        int(resp[1:4]) if len(resp) >= 4 and resp[1:4].isdigit() else default_wait
    )
    expected_count = int(resp[4:]) if len(resp) >= 5 and resp[4:].isdigit() else 0

    time.sleep(wait_seconds + 0.5)
    return expected_count


def read_cs655(
    ser: serial.Serial, address: str
) -> tuple[list[float] | None, str | None]:
    """Read all 6 CS655 parameters using aM3! across D0!..D3!. Returns (values, error_reason)."""
    expected = trigger_sdi12_measurement(ser, address, cmd="M3!", default_wait=2)
    if expected is None:
        return None, f"No response to {address}M3! measurement command"

    target_count = expected if expected > 0 else 6
    values: list[float] = []
    last_raw = ""

    for d_idx in range(4):
        if len(values) >= target_count:
            break
        chunk: list[float] = []
        for _ in range(3):
            last_raw = send_sdi12_command(ser, f"{address}D{d_idx}!")
            chunk = parse_sdi12_values(last_raw, address)
            if chunk:
                break
            time.sleep(0.3)
        if not chunk:
            break
        values.extend(chunk)

    if len(values) < 6:
        return (
            None,
            f"Incomplete CS655 payload ({len(values)}/6 values); last response: {last_raw!r}",
        )

    return values[:6], None


def read_climavue50(
    ser: serial.Serial, address: str
) -> tuple[list[float] | None, str | None]:
    """Read all 18 ClimaVue 50 G2 parameters using aC!. Returns (values, error_reason)."""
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
    """Return the next exact wall-clock Unix timestamp aligned to interval_seconds."""
    now = time.time()
    return float(((int(now) // interval_seconds) + 1) * interval_seconds)


def main() -> None:
    try:
        init_storage()
    except (OSError, sqlite3.Error) as init_err:
        log_error("STARTUP", "StorageInit", type(init_err).__name__, str(init_err))
        raise

    active_dir = get_active_log_dir()
    detected_port, detected_kind = resolve_liudr_adapter()
    print(f"Logging Unified SDI-12 Station Data [{STATION_ID}]:")
    print(f"  CS655 Addr:      {CS655_ADDRESS}")
    print(f"  ClimaVue50 Addr: {CLIMAVUE_ADDRESS}")
    print(f"  Active Storage:  {active_dir}")
    print(f"  Fallback Dir:    {FALLBACK_LOG_DIR}")
    print(
        f"  LiuDr Mode:      {LIUDR_MODE} (detected: {detected_kind} -> {detected_port or 'NONE'})"
    )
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
                cs655_vals = None
                cs655_err = None
                climavue_vals = None
                climavue_err = None
                for attempt in range(2):
                    try:
                        with serial.Serial(port, BAUD_RATE, timeout=TIMEOUT) as ser:
                            # USB FTDI adapters reset/settle on DTR open (~2.5s); miniUART needs only ~0.2s
                            time.sleep(2.5 if adapter_kind == "usb" else 0.2)
                            ser.reset_input_buffer()

                            cs655_vals, cs655_err = read_cs655(ser, CS655_ADDRESS)
                            time.sleep(0.2)
                            climavue_vals, climavue_err = read_climavue50(
                                ser, CLIMAVUE_ADDRESS
                            )
                        break
                    except (serial.SerialException, OSError) as ser_err:
                        err_msg = str(ser_err)
                        is_eio = (
                            getattr(ser_err, "errno", None) == errno.EIO
                            or "[Errno 5]" in err_msg
                            or "Input/output error" in err_msg
                        )  
                        if (
                            attempt == 0
                            and is_eio
                            and adapter_kind == "usb"
                        ):
                            print(
                                f"[{timestamp}] [{STATION_ID}] Errno 5 on {port}; resetting USB device and retrying...",
                                flush=True,
                            )
                            reset_usb_serial_device(port)
                            time.sleep(2.5)
                            port, adapter_kind = resolve_liudr_adapter()
                            if not port:
                                raise
                        else:
                            raise


                if cs655_err:
                    log_error(
                        timestamp,
                        f"CS655_Addr_{CS655_ADDRESS}",
                        "SensorReadFailed",
                        cs655_err,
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

            except (serial.SerialException, OSError) as e:
                log_error(
                    timestamp,
                    "SerialPort",
                    type(e).__name__,
                    f"{adapter_kind}:{port}: {e}",
                )
            except sqlite3.Error as e:
                log_error(timestamp, "SQLiteDB", "SQLiteError", str(e))
            except (ValueError, TypeError, IndexError, KeyError, RuntimeError) as e:
                log_error(timestamp, "LoggerLoop", type(e).__name__, str(e))

    except KeyboardInterrupt:
        print("Logging stopped by user.")


if __name__ == "__main__":
    main()
