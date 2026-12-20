# Wiring:
# CS655
# Green wire -- SDI-12 Data -- connects to LiuDr S,
# Red wire -- 12V Power -- connects to your 14.3V external supply +,
# Black + Clear connects to shared ground (-)

# ClimaVUE 50 G2
# White wire is SDI-12 Data (connect to LiuDr S ),
# Brown is 12V Power (3.6–15.0 VDC—connect to your 14.3V external supply +),
# Black + Clear connect to shared ground (-)


import csv
import glob
import os
import re
import sqlite3
import time
from datetime import datetime

import serial
import serial.tools.list_ports

# --- Configuration ---
BAUD_RATE = 9600
TIMEOUT = 2
INTERVAL_SECONDS = 300  # 5 minutes
LIUDR_SERIAL_NUMBER = "D30GQN1R"

CS655_ADDRESS = "1"
CLIMAVUE_ADDRESS = "2"

# with only one sensor connected, the CSV and DB will have empty placeholders for the other sensor's columns
# To change the SDI-12 address for one sensor only attach one sensor and run the script once to discover the address, then change the CS655_ADDRESS or CLIMAVUE_ADDRESS variable accordingly.
# script to change the address of the CS655 or Climavue sensor:
# /home/f2f/py315-env/bin/python -c 'import serial, time; s=serial.Serial("/dev/serial/by-id/usb-FTDI_FT231X_USB_UART_D30GQN1R-if00-port0", 9600, timeout=2); time.sleep(2.5); s.reset_input_buffer(); s.write(b"0A2!"); time.sleep(0.5); print("New addr:", repr(s.read_all()))'

BASE_DIR = "/home/f2f/wq_logger/wq_system/log_files"
CSV_FILE = os.path.join(BASE_DIR, "ws_log.csv")
ERROR_CSV_FILE = os.path.join(BASE_DIR, "ws_errors.csv")
DB_FILE = os.path.join(BASE_DIR, "ws_data.db")

HEADERS = [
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
    "Logged_At",
    "Scheduled_Timestamp",
    "Component",
    "Error_Type",
    "Details",
]


def find_liudr_adapter(serial_number: str | None = LIUDR_SERIAL_NUMBER) -> str | None:
    """Locate the LiuDr adapter by persistent serial ID or FTDI VID 0x0403."""
    if serial_number:
        by_id_matches = glob.glob(f"/dev/serial/by-id/*{serial_number}*")
        if by_id_matches:
            return by_id_matches[0]

    ftdi_ports = [p for p in serial.tools.list_ports.comports() if p.vid == 0x0403]

    if serial_number:
        for port in ftdi_ports:
            if port.serial_number == serial_number:
                return port.device

    if not serial_number and ftdi_ports:
        return ftdi_ports[0].device

    return None


def log_error(
    scheduled_timestamp: str,
    component: str,
    error_type: str,
    details: str,
) -> None:
    """Append an error record to ERROR_CSV_FILE and print it to stdout."""
    logged_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{logged_at}] ERROR ({component} - {error_type}): {details}", flush=True)

    try:
        parent_dir = os.path.dirname(ERROR_CSV_FILE)
        if parent_dir:
            os.makedirs(parent_dir, exist_ok=True)

        file_exists = os.path.exists(ERROR_CSV_FILE)
        with open(ERROR_CSV_FILE, mode="a", newline="") as f:
            writer = csv.writer(f)
            if not file_exists:
                writer.writerow(ERROR_HEADERS)
            writer.writerow(
                [logged_at, scheduled_timestamp, component, error_type, details]
            )
    except OSError as file_err:
        print(
            f"[{logged_at}] CRITICAL: Could not write to {ERROR_CSV_FILE}: {file_err}",
            flush=True,
        )


def send_sdi12_command(ser: serial.Serial, command: str) -> str:
    """Send an SDI-12 command and read the <CR><LF> terminated response."""
    ser.reset_input_buffer()
    ser.write(command.encode("ascii"))
    return ser.readline().decode("ascii", errors="ignore").strip()


def init_storage() -> None:
    """Create parent directories, initialize the unified CSV, and create the SQLite table."""
    for path in (CSV_FILE, ERROR_CSV_FILE, DB_FILE):
        parent_dir = os.path.dirname(path)
        if parent_dir:
            os.makedirs(parent_dir, exist_ok=True)

    if not os.path.exists(CSV_FILE):
        with open(CSV_FILE, mode="w", newline="") as f:
            csv.writer(f).writerow(HEADERS)

    if not os.path.exists(ERROR_CSV_FILE):
        with open(ERROR_CSV_FILE, mode="w", newline="") as f:
            csv.writer(f).writerow(ERROR_HEADERS)

    with sqlite3.connect(DB_FILE, timeout=10.0) as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sensor_readings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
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
            "CREATE INDEX IF NOT EXISTS idx_readings_timestamp ON sensor_readings(timestamp);"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_readings_synced ON sensor_readings(synced);"
        )


def parse_sdi12_values(response: str, expected_address: str) -> list[float]:
    """Extract signed floats from an SDI-12 D0!..D9! response string."""
    if not response.startswith(expected_address):
        return []
    payload = response[len(expected_address) :]
    return [float(x) for x in re.findall(r"[+-](?:\d+\.?\d*|\.\d+)", payload)]


def trigger_sdi12_measurement(
    ser: serial.Serial, address: str, cmd: str = "M!", default_wait: int = 2
) -> int | None:
    """Send aM! or aC!, wake the bus if needed, and return the expected parameter count."""
    full_cmd = f"{address}{cmd}"
    resp = send_sdi12_command(ser, full_cmd)

    if not resp:
        send_sdi12_command(ser, "?!")
        time.sleep(0.5)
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
    """Read all 6 CS655 parameters from D0! and D1!. Returns (values, error_reason)."""
    if trigger_sdi12_measurement(ser, address, cmd="M!", default_wait=2) is None:
        return None, f"No response to {address}M! measurement command"

    d0_resp = send_sdi12_command(ser, f"{address}D0!")
    d0_vals = parse_sdi12_values(d0_resp, address)
    if len(d0_vals) < 3:
        return (
            None,
            f"Incomplete {address}D0! response ({len(d0_vals)}/3 values): {d0_resp!r}",
        )

    d1_resp = send_sdi12_command(ser, f"{address}D1!")
    d1_vals = parse_sdi12_values(d1_resp, address)
    if len(d1_vals) < 3:
        return (
            None,
            f"Incomplete {address}D1! response ({len(d1_vals)}/3 values): {d1_resp!r}",
        )

    return d0_vals[:3] + d1_vals[:3], None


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


def log_combined_reading(
    timestamp: str,
    cs655_vals: list[float] | None,
    climavue_vals: list[float] | None,
) -> None:
    """Write one unified row (with NULL/empty placeholders for any missing sensor) to CSV and SQLite."""
    cs_row = cs655_vals if cs655_vals else [None] * 6
    cv_row = climavue_vals if climavue_vals else [None] * 18
    all_values = cs_row + cv_row

    with open(CSV_FILE, mode="a", newline="") as f:
        csv.writer(f).writerow(
            [timestamp, *["" if v is None else v for v in all_values]]
        )

    with sqlite3.connect(DB_FILE, timeout=10.0) as conn:
        conn.execute(
            """
            INSERT INTO sensor_readings (
                timestamp,
                vwc_m3_m3, ec_ds_m, soil_temp_c, permittivity, period_us, voltage_ratio,
                solar_w_m2, precip_mm, lightning_strikes, lightning_dist_km,
                wind_speed_m_s, wind_dir_deg, max_wind_speed_m_s,
                air_temp_c, vapor_pressure_kpa, baro_pressure_kpa,
                rel_humidity_frac, humidity_temp_c,
                tilt_ns_deg, tilt_we_deg, compass_heading_deg,
                north_wind_m_s, east_wind_m_s, gust_10s_m_s,
                synced
            ) VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0
            );
            """,
            (timestamp, *all_values),
        )


def get_next_interval_epoch(interval_seconds: int = INTERVAL_SECONDS) -> float:
    """Return the next exact wall-clock Unix timestamp aligned to interval_seconds."""
    now = time.time()
    return float(((int(now) // interval_seconds) + 1) * interval_seconds)


def main() -> None:
    try:
        init_storage()
    except Exception as init_err:
        log_error("STARTUP", "StorageInit", type(init_err).__name__, str(init_err))
        raise
    print("Logging Unified SDI-12 Station Data:")
    print(f"  CS655 Addr:      {CS655_ADDRESS}")
    print(f"  ClimaVue50 Addr: {CLIMAVUE_ADDRESS}")
    print(f"  CSV File:        {CSV_FILE}")
    print(f"  SQLite DB:       {DB_FILE} (table: sensor_readings)")
    print(f"  Adapter Serial:  {LIUDR_SERIAL_NUMBER}")
    print("Press Ctrl+C to stop.\n")

    try:
        while True:
            next_run = get_next_interval_epoch(INTERVAL_SECONDS)
            scheduled_dt = datetime.fromtimestamp(next_run)
            timestamp = scheduled_dt.strftime("%Y-%m-%d %H:%M:%S")
            print(f"Next poll aligned to {timestamp}...", flush=True)

            while True:
                remaining = next_run - time.time()
                if remaining <= 0:
                    break
                time.sleep(min(remaining, 1.0))

            port = find_liudr_adapter()
            if not port:
                log_error(
                    timestamp,
                    "LiuDrAdapter",
                    "AdapterNotFound",
                    f"LiuDr adapter ({LIUDR_SERIAL_NUMBER}) not detected on USB bus",
                )
                continue

            try:
                with serial.Serial(port, BAUD_RATE, timeout=TIMEOUT) as ser:
                    time.sleep(2.5)
                    ser.reset_input_buffer()

                    cs655_vals, cs655_err = read_cs655(ser, CS655_ADDRESS)
                    time.sleep(0.2)
                    climavue_vals, climavue_err = read_climavue50(ser, CLIMAVUE_ADDRESS)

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
                        f"[{timestamp}] Logged -> {cs_summary} | {cv_summary}",
                        flush=True,
                    )

            except serial.SerialException as e:
                log_error(timestamp, "SerialPort", "SerialException", f"{port}: {e}")
            except sqlite3.Error as e:
                log_error(timestamp, "SQLiteDB", "SQLiteError", f"{DB_FILE}: {e}")
            except OSError as e:
                log_error(timestamp, "FileSystem", "OSError", str(e))
            except Exception as e:
                log_error(timestamp, "LoggerLoop", type(e).__name__, str(e))

    except KeyboardInterrupt:
        print("\nLogging stopped by user.")


if __name__ == "__main__":
    main()
