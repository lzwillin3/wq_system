# Main Entry Point: Unified Water Quality & Three-Autosampler Station Logger
#
# Folder Structure:
#   wq_logger/
#   ├── config.py           # Station ID, GPIO pins, IPs, SDI-12 addresses, CSV/DB headers
#   ├── storage.py          # Monthly CSVs, annual SQLite DB, auto-migration, SSD/microSD failover
#   ├── sdi12_sensors.py    # LiuDr adapter discovery, USB reset, EXO2 & CS451 polling
#   ├── autosamplers.py     # TcpSerialBridge, ISCO 6712 commands, STS,1 status, GPIO buttons/LEDs
#   └── wq_main.py          # Main daemon loop tying all modules together

import sqlite3
import time
from datetime import datetime

import serial
from autosamplers import AutosamplerController, poll_all_autosampler_statuses
from config import (
    AUTOSAMPLER_CONFIGS,
    CS451_ADDRESS,
    EXO2_ADDRESS,
    FALLBACK_LOG_DIR,
    LIUDR_MODE,
    LOG_INTERVAL_SECONDS,
    POLL_INTERVAL_SECONDS,
    STATION_ID,
)
from sdi12_sensors import poll_sdi12_sensors, resolve_liudr_adapter
from storage import get_active_log_dir, init_storage, log_combined_reading, log_error


def get_next_interval_epoch(interval_seconds: int = POLL_INTERVAL_SECONDS) -> float:
    """Return the next exact wall-clock Unix timestamp aligned to interval_seconds."""
    now = time.time()
    return float(((int(now) // interval_seconds) + 1) * interval_seconds)


def main() -> None:
    try:
        init_storage()
    except (OSError, sqlite3.Error) as init_err:
        log_error("STARTUP", "StorageInit", type(init_err).__name__, str(init_err))
        raise

    samplers = [
        AutosamplerController(cfg, bind_gpio=True) for cfg in AUTOSAMPLER_CONFIGS
    ]

    active_dir = get_active_log_dir()
    detected_port, detected_kind = resolve_liudr_adapter()
    print(f"Logging Unified Water Quality & Autosampler Station [{STATION_ID}]:")
    print(
        f"  YSI EXO2 Addr:   {EXO2_ADDRESS} (polled & logged every {LOG_INTERVAL_SECONDS // 60} min)"
    )
    print(
        f"  CS451 Addr:      {CS451_ADDRESS} (console readout every {POLL_INTERVAL_SECONDS // 60} min, "
        f"logged every {LOG_INTERVAL_SECONDS // 60} min)"
    )
    print(f"  Active Storage:  {active_dir}")
    print(f"  Fallback Dir:    {FALLBACK_LOG_DIR}")
    print(
        f"  LiuDr Mode:      {LIUDR_MODE} (detected: {detected_kind} -> {detected_port or 'NONE'})"
    )
    print("  Autosamplers (Manual Button Trigger + 5-Min STS,1 Status Poll):")
    for s in samplers:
        print(
            f"    - {s.name} ({s.ip}:{s.port}) | Btn=GPIO {s.button.pin.number}, "
            f"LED=GPIO {s.indicator.led.pin.number} | "
            f"{s.sample_volume_ml} mL x {s.aliquots_per_bottle} | "
            f"Current Bottle=#{s.state['current_bottle']}, "
            f"Uncollected={s.state['uncollected_bottles']}/{s.total_bottles}"
        )
    print(flush=True)

    try:
        while True:
            next_run = get_next_interval_epoch(POLL_INTERVAL_SECONDS)
            scheduled_epoch = round(next_run)
            scheduled_dt = datetime.fromtimestamp(scheduled_epoch)
            timestamp = scheduled_dt.strftime("%Y-%m-%d %H:%M:%S")
            is_log_cycle = (scheduled_epoch % LOG_INTERVAL_SECONDS) == 0

            while True:
                remaining = next_run - time.time()
                if remaining <= 0:
                    break
                time.sleep(min(remaining, 1.0))

            try:
                sensor_data = poll_sdi12_sensors(timestamp, include_exo2=is_log_cycle)

                if not sensor_data["adapter_found"]:
                    log_error(
                        timestamp,
                        "LiuDrAdapter",
                        "AdapterNotFound",
                        f"LiuDr adapter not detected (mode={LIUDR_MODE})",
                    )

                if sensor_data["cs451_err"]:
                    log_error(
                        timestamp,
                        f"CS451_Addr_{CS451_ADDRESS}",
                        "SensorReadFailed",
                        sensor_data["cs451_err"],
                    )

                if is_log_cycle and sensor_data["exo2_err"]:
                    log_error(
                        timestamp,
                        f"EXO2_Addr_{EXO2_ADDRESS}",
                        "SensorReadFailed",
                        sensor_data["exo2_err"],
                    )

                cs451_vals = sensor_data["cs451_vals"]
                exo2_vals = sensor_data["exo2_vals"]
                port = sensor_data["port"] or "NONE"
                adapter_kind = sensor_data["adapter_kind"]

                cs_summary = (
                    f"Level={cs451_vals[0]:.3f}ft, WaterT={cs451_vals[1]:.2f}°C"
                    if cs451_vals
                    else "CS451=FAILED"
                )

                if is_log_cycle:
                    isco_vals, isco_summary = poll_all_autosampler_statuses(
                        samplers, timestamp
                    )

                    if exo2_vals or cs451_vals or any(v is not None for v in isco_vals):
                        log_combined_reading(
                            timestamp, exo2_vals, cs451_vals, isco_vals
                        )

                        exo_summary = (
                            f"Temp={exo2_vals[0]:.2f}°C, SpCond={exo2_vals[1]:.1f}µS/cm, "
                            f"pH={exo2_vals[2]:.2f}, ODO={exo2_vals[3]:.2f}mg/L, "
                            f"Turb={exo2_vals[4]:.2f}FNU, fDOM={exo2_vals[5]:.2f}QSU, "
                            f"Batt={exo2_vals[6]:.2f}V"
                            if exo2_vals
                            else "EXO2=FAILED"
                        )
                        print(
                            f"[{timestamp}] [{STATION_ID}] ({adapter_kind}:{port}) LOGGED (5m) -> "
                            f"{cs_summary} | {exo_summary} | {isco_summary}",
                            flush=True,
                        )
                else:
                    print(
                        f"[{timestamp}] [{STATION_ID}] ({adapter_kind}:{port}) LIVE (1m)   -> "
                        f"{cs_summary}",
                        flush=True,
                    )

            except (serial.SerialException, OSError) as e:
                log_error(
                    timestamp,
                    "SerialPort",
                    type(e).__name__,
                    str(e),
                )
            except sqlite3.Error as e:
                log_error(timestamp, "SQLiteDB", "SQLiteError", str(e))
            except (ValueError, TypeError, IndexError, KeyError, RuntimeError) as e:
                log_error(timestamp, "LoggerLoop", type(e).__name__, str(e))

    except KeyboardInterrupt:
        print("Logging stopped by user.")
    finally:
        for s in samplers:
            s.cleanup()


if __name__ == "__main__":
    main()
