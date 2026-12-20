#Install dependencies in py315-env (if needed):
#bash
# /home/f2f/py315-env/bin/pip install gspread google-auth

import csv
import json
import os
import sqlite3
import time
from datetime import datetime

import gspread
from google.oauth2.service_account import Credentials

# --- Configuration ---
BASE_DIR = "/home/f2f/wq_logger/wq_system/log_files"
DB_FILE = os.path.join(BASE_DIR, "ws_data.db")
ERROR_CSV_FILE = os.path.join(BASE_DIR, "ws_errors.csv")
ERROR_STATE_FILE = os.path.join(BASE_DIR, "ws_errors_sync_state.json")

# Update these two values to match your Google Cloud service account key & Sheet ID
SERVICE_ACCOUNT_FILE = "/home/f2f/wq_logger/wq_system/service_account.json"
SPREADSHEET_ID = "YOUR_SPREADSHEET_ID_HERE"

DATA_WORKSHEET_NAME = "Station_Data"
ERROR_WORKSHEET_NAME = "Error_Logs"

BATCH_SIZE = 100
SYNC_INTERVAL_SECONDS = 60  # Check for unsynced records every 60 seconds

SCOPES = [
    "https://googleapis.com",
    "https://googleapis.com",
]

DATA_HEADERS = [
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

DB_COLUMNS = [
    "id",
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


def get_or_create_worksheet(
    spreadsheet: gspread.Spreadsheet, title: str, headers: list[str]
) -> gspread.Worksheet:
    """Open an existing worksheet or create it with headers if missing."""
    try:
        worksheet = spreadsheet.worksheet(title)
    except gspread.WorksheetNotFound:
        worksheet = spreadsheet.add_worksheet(title=title, rows=1000, cols=len(headers))

    existing_first_row = worksheet.row_values(1)
    if not existing_first_row:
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


# --- 1. SQLite Sensor Data Sync ---


def fetch_unsynced_rows(limit: int = BATCH_SIZE) -> list[tuple]:
    """Fetch up to `limit` rows where synced = 0 ordered chronologically."""
    if not os.path.exists(DB_FILE):
        return []

    query = f"""
        SELECT {", ".join(DB_COLUMNS)}
        FROM sensor_readings
        WHERE synced = 0
        ORDER BY id ASC
        LIMIT ?;
    """
    with sqlite3.connect(DB_FILE, timeout=10.0) as conn:
        cursor = conn.execute(query, (limit,))
        return cursor.fetchall()


def mark_rows_synced(row_ids: list[int]) -> None:
    """Update synced = 1 for the given primary key IDs."""
    if not row_ids:
        return

    placeholders = ", ".join("?" for _ in row_ids)
    query = f"UPDATE sensor_readings SET synced = 1 WHERE id IN ({placeholders});"

    with sqlite3.connect(DB_FILE, timeout=10.0) as conn:
        conn.execute(query, row_ids)


def sync_sensor_data_batch(worksheet: gspread.Worksheet) -> int:
    """Sync one batch of unsynced SQLite rows to Station_Data. Returns count synced."""
    rows = fetch_unsynced_rows(BATCH_SIZE)
    if not rows:
        return 0

    row_ids = [row[0] for row in rows]
    sheet_rows = [["" if val is None else val for val in row[1:]] for row in rows]

    worksheet.append_rows(sheet_rows, value_input_option="USER_ENTERED")
    mark_rows_synced(row_ids)
    return len(row_ids)


# --- 2. Error CSV Sync ---


def load_error_sync_offset() -> int:
    """Read the count of data rows (excluding header) already synced from ws_errors.csv."""
    if not os.path.exists(ERROR_STATE_FILE):
        return 0
    try:
        with open(ERROR_STATE_FILE, mode="r", encoding="utf-8") as f:
            state = json.load(f)
            return int(state.get("synced_data_rows", 0))
    except (OSError, ValueError, json.JSONDecodeError):
        return 0


def save_error_sync_offset(synced_data_rows: int) -> None:
    """Persist the count of synced data rows atomically."""
    tmp_file = f"{ERROR_STATE_FILE}.tmp"
    with open(tmp_file, mode="w", encoding="utf-8") as f:
        json.dump({"synced_data_rows": synced_data_rows}, f)
    os.replace(tmp_file, ERROR_STATE_FILE)


def sync_error_csv(worksheet: gspread.Worksheet) -> int:
    """Append any new rows from ws_errors.csv to the Error_Logs tab. Returns count synced."""
    if not os.path.exists(ERROR_CSV_FILE):
        return 0

    with open(ERROR_CSV_FILE, mode="r", newline="", encoding="utf-8") as f:
        reader = csv.reader(f)
        all_rows = list(reader)

    if len(all_rows) <= 1:
        # Only header row (or empty file)
        return 0

    data_rows = all_rows[1:]
    offset = load_error_sync_offset()

    # Handle manual log rotation/truncation gracefully
    if offset > len(data_rows):
        offset = 0

    new_rows = data_rows[offset:]
    if not new_rows:
        return 0

    total_pushed = 0
    for i in range(0, len(new_rows), BATCH_SIZE):
        batch = new_rows[i : i + BATCH_SIZE]
        # Pad or trim rows to exactly 5 columns so Sheets alignment stays clean
        normalized_batch = [
            (row + [""] * len(ERROR_HEADERS))[: len(ERROR_HEADERS)] for row in batch
        ]
        worksheet.append_rows(normalized_batch, value_input_option="USER_ENTERED")
        total_pushed += len(batch)
        save_error_sync_offset(offset + total_pushed)

    return total_pushed


def main() -> None:
    print("Starting Dual-Tab Google Sheets Sync Service:")
    print(f"  SQLite DB:      {DB_FILE} -> '{DATA_WORKSHEET_NAME}'")
    print(f"  Error CSV:      {ERROR_CSV_FILE} -> '{ERROR_WORKSHEET_NAME}'")
    print(f"  Spreadsheet ID: {SPREADSHEET_ID}")
    print("Press Ctrl+C to stop.\n")

    data_ws: gspread.Worksheet | None = None
    error_ws: gspread.Worksheet | None = None

    try:
        while True:
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            try:
                if data_ws is None or error_ws is None:
                    data_ws, error_ws = connect_worksheets()

                # 1. Sync sensor readings
                total_data_synced = 0
                while True:
                    count = sync_sensor_data_batch(data_ws)
                    total_data_synced += count
                    if count < BATCH_SIZE:
                        break

                if total_data_synced > 0:
                    print(
                        f"[{now_str}] Synced {total_data_synced} row(s) to '{DATA_WORKSHEET_NAME}'.",
                        flush=True,
                    )

                # 2. Sync error logs
                total_errors_synced = sync_error_csv(error_ws)
                if total_errors_synced > 0:
                    print(
                        f"[{now_str}] Synced {total_errors_synced} error(s) to '{ERROR_WORKSHEET_NAME}'.",
                        flush=True,
                    )

            except gspread.exceptions.APIError as api_err:
                print(f"[{now_str}] Google Sheets API error: {api_err}", flush=True)
                data_ws = None
                error_ws = None
            except sqlite3.Error as db_err:
                print(f"[{now_str}] SQLite error: {db_err}", flush=True)
            except Exception as err:
                print(f"[{now_str}] Sync error: {err}", flush=True)
                data_ws = None
                error_ws = None

            time.sleep(SYNC_INTERVAL_SECONDS)

    except KeyboardInterrupt:
        print("\nSync service stopped by user.")


if __name__ == "__main__":
    main()
