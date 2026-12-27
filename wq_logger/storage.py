import csv
import glob
import json
import os
import sqlite3
import tempfile
import threading
from collections import defaultdict
from datetime import datetime
from typing import Any

from config import (
    DATA_COLUMNS,
    ERROR_HEADERS,
    FALLBACK_LOG_DIR,
    FLEET_STATE_FILE,
    HEADERS,
    PRIMARY_LOG_DIR,
    PRIMARY_MOUNT_POINT,
    SQLITE_SENSOR_COLUMNS,
    STATION_ID,
)

_using_fallback_storage = False
_storage_lock = threading.Lock()
_csv_write_lock = threading.Lock()

WS_LORA_COLUMNS = [
    "rx_utc",
    "ws_station_id",
    "ws_timestamp",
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


def ensure_csv_with_header(filepath: str, headers: list[str]) -> None:
    """Create parent directory and write header row if the CSV file does not exist or is empty."""
    parent_dir = os.path.dirname(filepath)
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)

    if not os.path.exists(filepath) or os.path.getsize(filepath) == 0:
        with open(filepath, mode="w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(headers)


def append_dict_csv(filepath: str, row: dict[str, Any]) -> None:
    """Thread-safe DictWriter append with automatic fallback to FALLBACK_LOG_DIR."""
    with _csv_write_lock:
        try:
            parent_dir = os.path.dirname(filepath)
            if parent_dir:
                os.makedirs(parent_dir, exist_ok=True)
            exists = os.path.isfile(filepath) and os.path.getsize(filepath) > 0
            with open(filepath, mode="a", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=list(row.keys()))
                if not exists:
                    writer.writeheader()
                writer.writerow(row)
        except OSError:
            fb_path = os.path.join(FALLBACK_LOG_DIR, os.path.basename(filepath))
            os.makedirs(FALLBACK_LOG_DIR, exist_ok=True)
            exists = os.path.isfile(fb_path) and os.path.getsize(fb_path) > 0
            with open(fb_path, mode="a", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=list(row.keys()))
                if not exists:
                    writer.writeheader()
                writer.writerow(row)


def save_json_atomic(filepath: str, payload: dict[str, Any]) -> None:
    """Atomically write JSON with fsync + os.replace."""
    out_dir = os.path.dirname(filepath) or "."
    os.makedirs(out_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=out_dir, prefix=".wq_state_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, filepath)
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


def load_json_state(filepath: str = FLEET_STATE_FILE) -> dict[str, Any] | None:
    if os.path.isfile(filepath):
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            return None
    return None


def get_monthly_csv_paths(
    dt: datetime | None = None, base_dir: str | None = None
) -> tuple[str, str]:
    active_dir = base_dir or FALLBACK_LOG_DIR
    target_dt = dt or datetime.now()
    month_tag = target_dt.strftime("%Y-%m")
    return (
        os.path.join(active_dir, f"{STATION_ID}_log_{month_tag}.csv"),
        os.path.join(active_dir, f"{STATION_ID}_errors_{month_tag}.csv"),
    )


def get_annual_db_path(dt: datetime | None = None, base_dir: str | None = None) -> str:
    active_dir = base_dir or FALLBACK_LOG_DIR
    target_dt = dt or datetime.now()
    return os.path.join(active_dir, f"{STATION_ID}_data_{target_dt.strftime('%Y')}.db")


def ensure_sqlite_schema(db_file: str) -> None:
    os.makedirs(os.path.dirname(db_file), exist_ok=True)
    col_defs = ", ".join(f"{name} {sql_type}" for name, sql_type in SQLITE_SENSOR_COLUMNS)

    with sqlite3.connect(db_file, timeout=10.0) as conn:
        journal_mode = "DELETE" if db_file.startswith(PRIMARY_MOUNT_POINT) else "WAL"
        conn.execute(f"PRAGMA journal_mode={journal_mode};")
        conn.execute("PRAGMA synchronous=FULL;")
        conn.execute("PRAGMA cache_size = -2000;")
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS sensor_readings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                station_id TEXT NOT NULL,
                timestamp TEXT NOT NULL,
                {col_defs},
                synced INTEGER NOT NULL DEFAULT 0
            );
            """
        )

        existing_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(sensor_readings);").fetchall()
        }
        for col_name, sql_type in SQLITE_SENSOR_COLUMNS:
            if col_name not in existing_cols:
                conn.execute(f"ALTER TABLE sensor_readings ADD COLUMN {col_name} {sql_type};")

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

        conn.execute("CREATE INDEX IF NOT EXISTS idx_readings_synced ON sensor_readings(synced);")

        # Dedicated table for WS_L01 weather packets received over LoRa
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ws_lora_readings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                rx_utc TEXT NOT NULL,
                ws_station_id TEXT NOT NULL,
                ws_timestamp TEXT NOT NULL,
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
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_ws_lora_station_ts_unique "
            "ON ws_lora_readings(ws_station_id, ws_timestamp);"
        )


def _insert_ws_lora_to_dir(target_dir: str, row: dict[str, Any]) -> None:
    ws_ts = str(row.get("ws_timestamp", "") or "")
    try:
        target_dt = datetime.strptime(ws_ts[:10], "%Y-%m-%d")
    except ValueError:
        target_dt = datetime.now()
    db_file = get_annual_db_path(target_dt, base_dir=target_dir)
    ensure_sqlite_schema(db_file)
    cols_sql = ", ".join(WS_LORA_COLUMNS)
    placeholders = ", ".join("?" for _ in WS_LORA_COLUMNS)
    values = [row.get(col) for col in WS_LORA_COLUMNS]
    with sqlite3.connect(db_file, timeout=10.0) as conn:
        conn.execute(
            f"INSERT OR REPLACE INTO ws_lora_readings ({cols_sql}, synced) VALUES ({placeholders}, 0);",
            values,
        )


def log_ws_lora_reading(row: dict[str, Any]) -> None:
    """Persist a received WS_L01 LoRa weather packet to both CSV and annual SQLite DB with failover."""
    ts_for_err = str(row.get("ws_timestamp") or row.get("rx_utc") or "")
    active_dir = get_active_log_dir(ts_for_err or None)
    csv_path = os.path.join(active_dir, "ws_l01_lora_rx.csv")
    append_dict_csv(csv_path, row)

    try:
        _insert_ws_lora_to_dir(active_dir, row)
    except (OSError, sqlite3.Error) as primary_err:
        if active_dir != FALLBACK_LOG_DIR:
            log_error(
                ts_for_err,
                "StorageManager",
                "WsLoraDbWriteFailed",
                f"SQLite write failed on {active_dir} ({primary_err}); failing over to microSD",
            )
            _insert_ws_lora_to_dir(FALLBACK_LOG_DIR, row)
        else:
            raise


def reconcile_fallback_to_primary() -> int:
    fallback_dbs = sorted(glob.glob(os.path.join(FALLBACK_LOG_DIR, f"{STATION_ID}_data_*.db")))
    if not fallback_dbs:
        return 0

    total_reconciled = 0
    cols_sql = ", ".join(DATA_COLUMNS)
    placeholders = ", ".join("?" for _ in DATA_COLUMNS)
    ws_cols_sql = ", ".join(WS_LORA_COLUMNS + ["synced"])
    ws_placeholders = ", ".join("?" for _ in (WS_LORA_COLUMNS + ["synced"]))

    for fallback_db in fallback_dbs:
        try:
            ensure_sqlite_schema(fallback_db)
            with sqlite3.connect(fallback_db, timeout=10.0) as fb_conn:
                rows = fb_conn.execute(
                    f"SELECT id, {cols_sql} FROM sensor_readings ORDER BY id ASC;"
                ).fetchall()
                ws_rows = fb_conn.execute(
                    f"SELECT id, {ws_cols_sql} FROM ws_lora_readings ORDER BY id ASC;"
                ).fetchall()

            if rows:
                rows_by_year: dict[str, list[tuple]] = defaultdict(list)
                for row in rows:
                    rows_by_year[str(row[2])[:4]].append(row)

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

            if ws_rows:
                ws_by_year: dict[str, list[tuple]] = defaultdict(list)
                for wrow in ws_rows:
                    yr = str(wrow[3])[:4] if len(str(wrow[3])) >= 4 else str(wrow[1])[:4]
                    ws_by_year[yr].append(wrow)

                reconciled_ws_ids: list[int] = []
                for year_str, year_wrows in ws_by_year.items():
                    primary_db = os.path.join(PRIMARY_LOG_DIR, f"{STATION_ID}_data_{year_str}.db")
                    ensure_sqlite_schema(primary_db)
                    payloads = [r[1:] for r in year_wrows]
                    with sqlite3.connect(primary_db, timeout=10.0) as pri_conn:
                        pri_conn.executemany(
                            f"INSERT OR IGNORE INTO ws_lora_readings ({ws_cols_sql}) VALUES ({ws_placeholders});",
                            payloads,
                        )
                    reconciled_ws_ids.extend(r[0] for r in year_wrows)

                if reconciled_ws_ids:
                    id_placeholders = ", ".join("?" for _ in reconciled_ws_ids)
                    with sqlite3.connect(fallback_db, timeout=10.0) as fb_conn:
                        fb_conn.execute(
                            f"DELETE FROM ws_lora_readings WHERE id IN ({id_placeholders});",
                            reconciled_ws_ids,
                        )
                    total_reconciled += len(reconciled_ws_ids)

        except sqlite3.Error as err:
            print(f"[STORAGE] Warning: Could not reconcile {fallback_db} yet: {err}", flush=True)

    if total_reconciled > 0:
        print(f"[STORAGE] Reconciled {total_reconciled} buffered fallback row(s) -> {PRIMARY_LOG_DIR}", flush=True)
    return total_reconciled


def get_active_log_dir(scheduled_timestamp: str | None = None) -> str:
    global _using_fallback_storage
    with _storage_lock:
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
            msg = f"External drive {PRIMARY_MOUNT_POINT} unavailable; falling back to microSD ({FALLBACK_LOG_DIR})"
            print(f"[STORAGE] WARNING: {msg}", flush=True)
            if scheduled_timestamp:
                _write_error_row(scheduled_timestamp, "StorageManager", "StorageFallback", msg)
        return FALLBACK_LOG_DIR


def _write_error_row(
    scheduled_timestamp: str,
    component: str,
    error_type: str,
    details: str,
    target_dir: str = FALLBACK_LOG_DIR,
) -> None:
    now_dt = datetime.now()
    logged_at = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    _, error_csv_file = get_monthly_csv_paths(now_dt, base_dir=target_dir)
    ensure_csv_with_header(error_csv_file, ERROR_HEADERS)
    with open(error_csv_file, mode="a", newline="", encoding="utf-8") as f:
        csv.writer(f).writerow([STATION_ID, logged_at, scheduled_timestamp, component, error_type, details])


def log_error(scheduled_timestamp: str, component: str, error_type: str, details: str) -> None:
    now_dt = datetime.now()
    logged_at = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{logged_at}] [{STATION_ID}] ERROR ({component} - {error_type}): {details}", flush=True)
    active_dir = get_active_log_dir(scheduled_timestamp=None)
    try:
        _write_error_row(scheduled_timestamp, component, error_type, details, target_dir=active_dir)
    except OSError:
        try:
            _write_error_row(scheduled_timestamp, component, error_type, details, target_dir=FALLBACK_LOG_DIR)
        except OSError as fb_err:
            print(f"[{logged_at}] CRITICAL: Could not write error CSV: {fb_err}", flush=True)


def init_storage() -> None:
    active_dir = get_active_log_dir("STARTUP")
    data_csv_file, error_csv_file = get_monthly_csv_paths(base_dir=active_dir)
    ensure_csv_with_header(data_csv_file, HEADERS)
    ensure_csv_with_header(error_csv_file, ERROR_HEADERS)
    ensure_sqlite_schema(get_annual_db_path(base_dir=active_dir))


def insert_reading_to_dir(target_dir: str, scheduled_dt: datetime, timestamp: str, all_values: list[Any]) -> None:
    data_csv_file, _ = get_monthly_csv_paths(scheduled_dt, base_dir=target_dir)
    db_file = get_annual_db_path(scheduled_dt, base_dir=target_dir)

    ensure_csv_with_header(data_csv_file, HEADERS)
    with open(data_csv_file, mode="a", newline="", encoding="utf-8") as f:
        csv.writer(f).writerow([STATION_ID, timestamp, *["" if v is None else v for v in all_values]])

    ensure_sqlite_schema(db_file)
    cols_sql = ", ".join(DATA_COLUMNS)
    placeholders = ", ".join("?" for _ in DATA_COLUMNS)
    with sqlite3.connect(db_file, timeout=10.0) as conn:
        conn.execute(
            f"INSERT OR REPLACE INTO sensor_readings ({cols_sql}) VALUES ({placeholders});",
            (STATION_ID, timestamp, *all_values, 0),
        )


def log_combined_reading(
    timestamp: str,
    exo2_vals: list[float] | None,
    cs451_vals: list[float] | None,
    isco_status_vals: list[Any] | None = None,
) -> None:
    exo_row: list[Any] = list(exo2_vals) if exo2_vals else [None] * 7
    cs_row: list[Any] = list(cs451_vals) if cs451_vals else [None] * 2
    isco_row: list[Any] = list(isco_status_vals) if isco_status_vals else [None] * 9
    all_values: list[Any] = exo_row + cs_row + isco_row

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
