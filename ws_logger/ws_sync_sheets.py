# Memory-Tuned Dual-Tab Google Sheets Sync Service (Multi-Station + Annual DB Support)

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

STATION_ID = os.getenv("WS_STATION_ID", "WS_L01")

PRIMARY_MOUNT_POINT = "/mnt/data_drive"
PRIMARY_LOG_DIR = "/mnt/data_drive/wq_system/log_files"
FALLBACK_LOG_DIR = "/home/f2f/wq_logger/wq_system/log_files"

ERROR_STATE_FILE = os.path.join(FALLBACK_LOG_DIR, f"{STATION_ID}_errors_sync_state.json")

SERVICE_ACCOUNT_FILE = os.getenv(
    "WS_SERVICE_ACCOUNT_FILE", "/home/f2f/wq_logger/wq_system/service_account.json"
)
SPREADSHEET_ID = os.getenv("WS_SPREADSHEET_ID", "YOUR_SPREADSHEET_ID_HERE")

DATA_WORKSHEET_NAME = os.getenv("WS_DATA_WORKSHEET", STATION_ID)
ERROR_WORKSHEET_NAME = os.getenv("WS_ERROR_WORKSHEET", f"{STATION_ID}_Errors")

BATCH_SIZE = 25
SYNC_INTERVAL_SECONDS = 60

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]

DATA_HEADERS = [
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
    """Return active storage directories to drain (microSD fallback + mounted external drive)."""
    dirs = [FALLBACK_LOG_DIR]
    if os.path.ismount(PRIMARY_MOUNT_POINT) and os.path.exists(PRIMARY_LOG_DIR):
        dirs.append(PRIMARY_LOG_DIR)
    return dirs


def get_or_create_worksheet(
    spreadsheet: gspread.Spreadsheet, title: str, headers: list[str]
) -> gspread.Worksheet:
    """Open an existing worksheet or create it with headers if missing."""
    try:
        worksheet = spreadsheet.worksheet(title)
    except gspread.WorksheetNotFound:
        worksheet = spreadsheet.add_worksheet(title=title, rows=1000, cols=len(headers))

    if not worksheet.row_values(1):
        worksheet.append_row(headers, value_input_option="USER_ENTERED")

    return worksheet


def connect_worksheets() -> tuple[gspread.Worksheet, gspread.Worksheet]:
    """Authenticate and return (data_worksheet, error_worksheet)."""
    creds = Credentials.from_service_account_file(SERVICE_ACCOUNT_FILE, scopes=SCOPES)
    client = gspread.authorize(creds)
    spreadsheet = client.open_by_key(SPREADSHEET_ID)

    data_ws = get_or_create_worksheet(spreadsheet, DATA_WORKSHEET_NAME, DATA_HEADERS)
    error_ws = get_or_create_worksheet(spreadsheet, ERROR_WORKSHEET_NAME, ERROR_HEADERS)
    return data_ws, error_ws


def fetch_unsynced_rows(db_file: str, limit: int = BATCH_SIZE) -> list[tuple]:
    """Fetch up to `limit` rows where synced = 0 ordered chronologically."""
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
    """Update synced = 1 for the given primary key IDs."""
    if not row_ids:
        return

    placeholders = ", ".join("?" for _ in row_ids)
    query = f"UPDATE sensor_readings SET synced = 1 WHERE id IN ({placeholders});"

    with sqlite3.connect(db_file, timeout=10.0) as conn:
        conn.execute("PRAGMA cache_size = -2000;")
        conn.execute(query, row_ids)


def sync_sensor_data_batch(db_file: str, worksheet: gspread.Worksheet) -> int:
    """Sync one compact batch of unsynced rows from db_file to Google Sheets."""
    rows = fetch_unsynced_rows(db_file, BATCH_SIZE)
    if not rows:
        return 0

    row_ids = [row[0] for row in rows]
    sheet_rows = [["" if val is None else val for val in row[1:]] for row in rows]

    worksheet.append_rows(sheet_rows, value_input_option="USER_ENTERED")
    mark_rows_synced(db_file, row_ids)
    return len(row_ids)


def load_error_sync_state() -> dict[str, int]:
    """Return mapping of {full_filepath: synced_data_rows}."""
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
    """Persist per-file error sync offsets atomically."""
    os.makedirs(os.path.dirname(ERROR_STATE_FILE), exist_ok=True)
    tmp_file = f"{ERROR_STATE_FILE}.tmp"
    with open(tmp_file, mode="w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp_file, ERROR_STATE_FILE)


def sync_error_csvs_in_dir(log_dir: str, worksheet: gspread.Worksheet) -> int:
    """Stream unread rows in batches from <STATION>_errors_*.csv files."""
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
                    # 1. Sync unsynced rows from all annual SQLite DBs in this directory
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

                    # 2. Stream new error CSV rows from this directory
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
