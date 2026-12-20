import glob
import os
import re
import sqlite3
import time
from datetime import UTC, datetime

import serial

# from serial.tools import list_ports

PORT = "/dev/ttyUSB0"
BAUD = 9600
INTERVAL_SEC = 300  # 5 minutes
LIUDR_SERIAL_NUMBER = "D30GQN1R"
DB_FILE = "/home/f2f/Documents/wq_system/testing_scripts/db/exo2_data.db"

# Match these column names to the exact parameter order configured on your EXO2.
# Update to ["temp_c", "spcond_uscm", "cond_uscm", "tds_mgl", "salinity_psu", "odo_pct", "odo_mgl", "batt_v"]
# if you ran 'para 1 4 5 7 12 211 212 230'.
PARAM_COLUMNS = [
    "temp_f",
    "temp_c",
    "cond_uscm",
    "salinity_psu",
    "sonde_date",
    "sonde_time",
    "odo_pct",
]

# def find_liudr_adapter():
#     """Automatically locate the LiuDr SDI-12 USB adapter (FTDI VID 0x0403)."""
#     ports = list_ports.comports()
#     # 1. Prefer an FTDI device whose description/manufacturer matches SDI-12 or FT232
#     for port in ports:
#         if port.vid == 0x0403 and "SDI" in (port.description or "").upper():
#             return port.device
#     # 2. Fallback to any FTDI adapter (VID 0x0403)
#     for port in ports:
#         if port.vid == 0x0403:
#             return port.device
#     raise RuntimeError("LiuDr SDI-12 USB adapter (VID 0x0403) not found.")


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


def send_sdi12(ser, cmd, wait_sec=0.6):
    ser.reset_input_buffer()
    ser.write(cmd.encode("ascii"))
    time.sleep(wait_sec)
    lines = []
    while ser.in_waiting:
        line = ser.readline().decode("ascii", errors="ignore").strip()
        if line:
            lines.append(line)
    return lines


def discover_address(ser):
    resp = send_sdi12(ser, "?!", wait_sec=0.8)
    if resp and len(resp[0]) == 1:
        return resp[0]
    for addr in "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz":
        resp = send_sdi12(ser, f"{addr}!", wait_sec=0.2)
        if resp and resp[0] == addr:
            return addr
    return None


def poll_exo2(ser, addr):
    send_sdi12(ser, f"{addr}!", wait_sec=0.5)
    resp = send_sdi12(ser, f"{addr}C!", wait_sec=0.8)

    if not resp or len(resp[0]) < 5:
        raise RuntimeError(f"Unexpected C! response: {resp}")

    wait_time = int(resp[0][1:4])
    count_str = resp[0][4:]
    num_params = int(count_str) if count_str.isdigit() else 99

    time.sleep(wait_time + 2)

    values = []
    for d_cmd in range(10):
        if len(values) >= num_params:
            break
        data_resp = send_sdi12(ser, f"{addr}D{d_cmd}!", wait_sec=0.6)
        if not data_resp or len(data_resp[0]) <= 1:
            break
        for line in data_resp:
            parsed = re.findall(r"[+-]\d+(?:\.\d+)?", line[1:])
            values.extend([float(v) for v in parsed])

    if not values:
        raise RuntimeError("No values parsed from D0! buffers.")
    return values


def init_db(db_path, num_cols):
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    cols = PARAM_COLUMNS[:num_cols]
    if len(cols) < num_cols:
        cols += [f"param_{i + 1}" for i in range(len(cols), num_cols)]

    col_defs = ",\n        ".join(f"{col} REAL" for col in cols)
    create_sql = f"""
    CREATE TABLE IF NOT EXISTS exo2_readings (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        timestamp_local TEXT NOT NULL,
        timestamp_utc TEXT NOT NULL,
        {col_defs}
    );
    """
    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute(create_sql)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_exo2_ts ON exo2_readings(timestamp_local);"
        )
    return cols


def insert_reading(db_path, cols, ts_local, ts_utc, values):
    col_names = ", ".join(["timestamp_local", "timestamp_utc"] + cols)
    placeholders = ", ".join(["?"] * (2 + len(values)))
    sql = f"INSERT INTO exo2_readings ({col_names}) VALUES ({placeholders});"

    with sqlite3.connect(db_path) as conn:
        conn.execute(sql, [ts_local, ts_utc] + values)


def main():
    print(f"Starting EXO2 5-minute SQLite logger -> {DB_FILE}")
    cols = None

    while True:
        cycle_start = time.monotonic()
        now_local = datetime.now().astimezone()
        ts_local = now_local.strftime("%Y-%m-%d %H:%M:%S")
        ts_utc = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
        try:
            port = find_liudr_adapter()
            with serial.Serial(port, BAUD, timeout=1) as ser:
                time.sleep(2)
                addr = discover_address(ser)
                if not addr:
                    raise RuntimeError("No SDI-12 address discovered.")

                values = None
                for attempt in range(2):
                    try:
                        values = poll_exo2(ser, addr)
                        break
                    except (RuntimeError, ValueError, OSError, serial.SerialException):
                        if attempt == 0:
                            time.sleep(3)
                        else:
                            raise

                if values is None:
                    raise RuntimeError("No values received from EXO2.")

                if cols is None:
                    cols = init_db(DB_FILE, len(values))

                insert_reading(DB_FILE, cols, ts_local, ts_utc, values)
                print(f"[{ts_local}] Saved {len(values)} values to SQLite: {values}")

        except (
            RuntimeError,
            ValueError,
            OSError,
            sqlite3.Error,
            serial.SerialException,
        ) as exc:
            print(f"[{ts_local}] ERROR: {exc}")

        elapsed = time.monotonic() - cycle_start
        sleep_time = max(1.0, INTERVAL_SEC - elapsed)
        time.sleep(sleep_time)


if __name__ == "__main__":
    main()
