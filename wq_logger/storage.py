import csv
import glob
import os
import sqlite3
import threading
from collections import defaultdict
from datetime import datetime
from typing import Any

from config import (
    DATA_COLUMNS,
    ERROR_HEADERS,
    FALLBACK_LOG_DIR,
    HEADERS,
    PRIMARY_LOG_DIR,
    PRIMARY_MOUNT_POINT,
    SQLITE_SENSOR_COLUMNS,
    STATION_ID,
)

_using_fallback_storage = False
_storage_lock = threading.Lock()


def ensure_csv_with_header(filepath: str, headers: list[str]) -> None:
    """Create parent directory and write header row if the CSV file does not exist or is empty."""
    parent_dir = os.path.dirname(filepath)
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)

    if not os.path.exists(filepath) or os.path.getsize(filepath) == 0:
        with open(filepath, mode="w", newline="", encoding="utf-8") as f:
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
    """Initialize journal mode, sensor_readings table, auto-migrate new columns, and create indexes."""
    os.makedirs(os.path.dirname(db_file), exist_ok=True)
    col_defs = ", ".join(
        f"{name} {sql_type}" for name, sql_type in SQLITE_SENSOR_COLUMNS
    )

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
                conn.execute(
                    f"ALTER TABLE sensor_readings ADD COLUMN {col_name} {sql_type};"
                )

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
            ensure_sqlite_schema(fallback_db)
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
                print(
                    f"[STORAGE] External drive restored -> {PRIMARY_LOG_DIR}",
                    flush=True,
                )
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
                _write_error_row(
                    scheduled_timestamp, "StorageManager", "StorageFallback", msg
                )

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
    try:
        _write_error_row(
            scheduled_timestamp, component, error_type, details, target_dir=active_dir
        )
    except OSError:
        try:
            _write_error_row(
                scheduled_timestamp,
                component,
                error_type,
                details,
                target_dir=FALLBACK_LOG_DIR,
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
    all_values: list[Any],
) -> None:
    """Write one row to the monthly CSV and annual SQLite DB inside target_dir."""
    data_csv_file, _ = get_monthly_csv_paths(scheduled_dt, base_dir=target_dir)
    db_file = get_annual_db_path(scheduled_dt, base_dir=target_dir)

    ensure_csv_with_header(data_csv_file, HEADERS)
    with open(data_csv_file, mode="a", newline="", encoding="utf-8") as f:
        csv.writer(f).writerow(
            [STATION_ID, timestamp, *["" if v is None else v for v in all_values]]
        )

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
    """Write one unified row (EXO2 + CS451 + AS1/AS2/AS3 status) with mid-write microSD failover."""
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
