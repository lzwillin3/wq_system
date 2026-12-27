# Main Entry Point: Unified Water Quality & Three-Autosampler Station Logger
#
# Folder Structure:
#   wq_logger/
#   ├── config.py           # Station ID, GPIO pins, IPs, SDI-12 addresses, CSV/DB headers
#   ├── storage.py          # Monthly CSVs, annual SQLite DB, auto-migration, SSD/microSD failover
#   ├── sdi12_sensors.py    # LiuDr adapter discovery, USB reset, EXO2 & CS451 polling
#   ├── autosamplers.py     # TcpSerialBridge, ISCO 6712 commands, STS,1 status, GPIO buttons/LEDs
#   └── wq_main.py          # Main daemon loop tying all modules together
#   |___lora_link.py        # LoRa Weather Station receiver (ClimaVue + CS655)

import argparse
import os
import sqlite3
import threading
import time
from datetime import UTC, datetime

import serial
from autosamplers import (
    AutosamplerController,
    FleetStateCoordinator,
    get_utc_slot_keys,
    poll_all_autosampler_statuses,
)
from config import (
    AUTOSAMPLER_CONFIGS,
    BUBBLER_HYDRO_CSV,
    CS451_ADDRESS,
    DISCRETE_ALIQUOT_ML,
    EXO2_ADDRESS,
    FALLBACK_LOG_DIR,
    FLOW_PACED_ALIQUOT_ML,
    HACH_MODBUS_HOST,
    HACH_WQ_CSV,
    LIUDR_MODE,
    LOCAL_TZ,
    LOG_INTERVAL_SECONDS,
    POLL_INTERVAL_SECONDS,
    PULSE_VOLUME_CUFT,
    RATING_CSV,
    STATION_ID,
    STORM_START_STAGE_FT,
)
from lora_link import LoRaWeatherReceiver
from sdi12_sensors import (
    compute_flow_weighted_aliquot_ml,
    interpolate_discharge,
    load_rating_table,
    make_bubbler_client,
    make_hach_client,
    poll_sdi12_sensors,
    read_amazon_bubbler_stage,
    read_hach_sc4500_sensors,
    resolve_liudr_adapter,
)
from storage import (
    append_dict_csv,
    get_active_log_dir,
    init_storage,
    log_combined_reading,
    log_error,
    log_ws_lora_reading,
)


def get_next_interval_epoch(interval_seconds: int = POLL_INTERVAL_SECONDS) -> float:
    now = time.time()
    return float(((int(now) // interval_seconds) + 1) * interval_seconds)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Unified Water Quality & 3-ISCO Fleet Controller"
    )
    parser.add_argument(
        "--as3-mode", choices=["time_weighted", "flow_paced"], default="time_weighted"
    )
    parser.add_argument(
        "--reset",
        action="store_true",
        help="Reset all 3 samplers and fleet state on startup",
    )
    parser.add_argument(
        "--test-bubbler",
        action="store_true",
        help="Read YSI Amazon Bubbler once and exit",
    )
    parser.add_argument(
        "--test-hach",
        action="store_true",
        help="Read Hach Nitratax & Solitax once and exit",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    bubbler_client = make_bubbler_client()
    hach_client = make_hach_client()

    if args.test_bubbler:
        stage_ft, src = read_amazon_bubbler_stage(bubbler_client)
        print(f"YSI Bubbler OK via {src}: Stage = {stage_ft:.4f} ft")
        return

    if args.test_hach:
        wq = read_hach_sc4500_sensors(hach_client)
        print(f"Hach SC4500 ({HACH_MODBUS_HOST}) -> {wq}")
        return

    try:
        init_storage()
    except (OSError, sqlite3.Error) as init_err:
        log_error("STARTUP", "StorageInit", type(init_err).__name__, str(init_err))
        raise

    rating_stages, rating_flows = (
        load_rating_table(RATING_CSV) if os.path.isfile(RATING_CSV) else ([], [])
    )
    samplers_list = [
        AutosamplerController(cfg, bind_gpio=True) for cfg in AUTOSAMPLER_CONFIGS
    ]
    samplers_by_id = {s.id: s for s in samplers_list}
    coordinator = FleetStateCoordinator(samplers_by_id)

    if args.reset:
        coordinator.reset_all()

    active_dir = get_active_log_dir()
    detected_port, detected_kind = resolve_liudr_adapter()
    active_sampler_threads: dict[str, threading.Thread] = {}

    def _spawn_sampler_thread(
        sampler_id: str, target, kwargs: dict | None = None, ts: str = ""
    ) -> None:
        existing = active_sampler_threads.get(sampler_id)
        if existing and existing.is_alive():
            log_error(
                ts,
                sampler_id,
                "BusySkip",
                f"Previous {sampler_id} trigger thread still running; skipping duplicate",
            )
            return
        t = threading.Thread(target=target, kwargs=kwargs or {}, daemon=True)
        active_sampler_threads[sampler_id] = t
        t.start()

    def _on_ws_lora_data(frame: dict) -> None:
        cs = frame.get("cs655") or [None] * 6
        cv = frame.get("climavue") or [None] * 18
        log_ws_lora_reading(
            {
                "rx_utc": datetime.now(UTC).isoformat(timespec="seconds"),
                "ws_station_id": frame.get("station_id", "WS_L01"),
                "ws_timestamp": frame.get("timestamp", ""),
                "vwc_m3_m3": cs[0],
                "ec_ds_m": cs[1],
                "soil_temp_c": cs[2],
                "permittivity": cs[3],
                "period_us": cs[4],
                "voltage_ratio": cs[5],
                "solar_w_m2": cv[0],
                "precip_mm": cv[1],
                "lightning_strikes": cv[2],
                "lightning_dist_km": cv[3],
                "wind_speed_m_s": cv[4],
                "wind_dir_deg": cv[5],
                "max_wind_speed_m_s": cv[6],
                "air_temp_c": cv[7],
                "vapor_pressure_kpa": cv[8],
                "baro_pressure_kpa": cv[9],
                "rel_humidity_frac": cv[10],
                "humidity_temp_c": cv[11],
                "tilt_ns_deg": cv[12],
                "tilt_we_deg": cv[13],
                "compass_heading_deg": cv[14],
                "north_wind_m_s": cv[15],
                "east_wind_m_s": cv[16],
                "gust_10s_m_s": cv[17],
            }
        )

    ws_lora_rx = LoRaWeatherReceiver(
        local_station_id=STATION_ID, on_reading=_on_ws_lora_data
    )

    def _poll_ws_lora(ts: str) -> None:
        res = ws_lora_rx.poll_for_reading(target_timestamp=ts, timeout_sec=45.0)
        if res is None:
            log_error(
                ts,
                "LoRaReceiver",
                "RxTimeout",
                "No valid WS_L01 LoRa packet received within 45s",
            )

    print(
        f"Logging Unified Water Quality & Autosampler Station [{STATION_ID}] (AS#3={args.as3_mode}):"
    )
    print(f"  Active Storage: {active_dir} | Fallback: {FALLBACK_LOG_DIR}")
    print(
        f"  LiuDr Mode:     {LIUDR_MODE} ({detected_kind} -> {detected_port or 'NONE'})"
    )

    try:
        while True:
            next_run = get_next_interval_epoch(POLL_INTERVAL_SECONDS)
            scheduled_epoch = round(next_run)
            now_utc = datetime.fromtimestamp(scheduled_epoch, tz=UTC)
            now_local = now_utc.astimezone(LOCAL_TZ)
            timestamp = now_local.strftime("%Y-%m-%d %H:%M:%S")
            win_90_key, slot_15_key, base_12h_key, win_label = get_utc_slot_keys(
                now_utc
            )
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
                        f"mode={LIUDR_MODE}",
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

                try:
                    stage_ft, bubbler_source = read_amazon_bubbler_stage(bubbler_client)
                except (ConnectionError, OSError, RuntimeError, serial.SerialException, ValueError):
                    stage_ft = cs451_vals[0] if cs451_vals else 0.0
                    bubbler_source = "CS451_FALLBACK"

                q_cfs = interpolate_discharge(stage_ft, rating_stages, rating_flows)
                stage_is_elevated = stage_ft >= STORM_START_STAGE_FT
                stage_in_storm = coordinator.evaluate_stage_storm_state(
                    stage_ft, float(scheduled_epoch), now_utc
                )
                if stage_in_storm:
                    coordinator.sync_as3_utc_bottle_window(now_utc)

                with coordinator.lock:
                    last_ep = coordinator.state.get("last_poll_epoch")
                    dt_sec = (
                        min(max(float(scheduled_epoch) - last_ep, 0.0), 300.0)
                        if last_ep
                        else float(POLL_INTERVAL_SECONDS)
                    )
                    coordinator.state["last_poll_epoch"] = float(scheduled_epoch)
                    as3_fleet = coordinator.state["AS3_fleet"]
                    interval_cuft = q_cfs * dt_sec if stage_in_storm else 0.0
                    if stage_in_storm:
                        as3_fleet["accumulated_cuft"] += interval_cuft
                        as3_fleet.setdefault("interval_flow_samples", []).append(q_cfs)
                    accum_cuft = as3_fleet["accumulated_cuft"]
                    coordinator.save()

                if (
                    base_12h_key
                    and coordinator.state.get("last_base_12h_key") != base_12h_key
                ):
                    with coordinator.lock:
                        coordinator.state["last_base_12h_key"] = base_12h_key
                        coordinator.save()
                    _spawn_sampler_thread(
                        "AS1",
                        samplers_by_id["AS1"].trigger_sample,
                        {
                            "trigger_source": f"BASE_12H({base_12h_key})",
                            "volume_ml_override": DISCRETE_ALIQUOT_ML,
                            "window_label": win_label,
                        },
                        ts=timestamp,
                    )

                if slot_15_key != coordinator.state.get("last_15m_eval_key"):
                    with coordinator.lock:
                        coordinator.state["last_15m_eval_key"] = slot_15_key
                        coordinator.save()
                    wq = read_hach_sc4500_sensors(hach_client)
                    turb_fnu = wq["solitax_val"]
                    with coordinator.lock:
                        as2_eval = coordinator.as2_storm_ctrl.evaluate_step(
                            now_utc, turb_fnu, stage_is_elevated
                        )
                        already_sampled = slot_15_key == coordinator.state.get(
                            "last_event_15m_key"
                        )
                        fire_as2 = bool(as2_eval["take_sample"] and not already_sampled)
                        if fire_as2:
                            coordinator.state["last_event_15m_key"] = slot_15_key
                        coordinator.save()

                    append_dict_csv(
                        HACH_WQ_CSV,
                        {
                            "timestamp_utc": now_utc.isoformat(timespec="seconds"),
                            "timestamp_local": now_local.isoformat(timespec="seconds"),
                            "slot_15m_utc": slot_15_key,
                            "stage_in_storm": int(stage_in_storm),
                            "as2_turb_in_storm": int(
                                coordinator.as2_storm_ctrl.in_storm
                            ),
                            "stage_ft": round(stage_ft, 3),
                            "discharge_cfs": round(q_cfs, 3),
                            "nitratax_unit1_val": wq["nitratax_val"],
                            "solitax_unit2_val": turb_fnu,
                            "solitax_unit2_ss_val": wq["solitax_ss_val"],
                            "as2_t_base_fnu": as2_eval["t_base"],
                            "as2_delta_t_fnu": as2_eval["delta_t"],
                            "as2_interval_min": as2_eval["interval_min"],
                            "as2_event_bottles": as2_eval["bottles_used"],
                            "as2_triggered": int(fire_as2),
                            "hach_status": wq["hach_status"],
                        },
                    )

                    if fire_as2:
                        _spawn_sampler_thread(
                            "AS2",
                            samplers_by_id["AS2"].trigger_sample,
                            {
                                "trigger_source": f"TURB_EVENT_{as2_eval['interval_min']}M",
                                "volume_ml_override": DISCRETE_ALIQUOT_ML,
                                "window_label": win_label,
                            },
                            ts=timestamp,
                        )

                as3_triggered_ml = 0
                if stage_in_storm:
                    if args.as3_mode == "flow_paced":
                        pulses_to_fire = 0
                        with coordinator.lock:
                            while (
                                coordinator.state["AS3_fleet"]["accumulated_cuft"]
                                >= PULSE_VOLUME_CUFT
                            ):
                                coordinator.state["AS3_fleet"]["accumulated_cuft"] -= (
                                    PULSE_VOLUME_CUFT
                                )
                                pulses_to_fire += 1
                            accum_cuft = coordinator.state["AS3_fleet"][
                                "accumulated_cuft"
                            ]
                            if pulses_to_fire > 0:
                                coordinator.save()
                        if pulses_to_fire > 0:
                            total_vol_ml = pulses_to_fire * FLOW_PACED_ALIQUOT_ML
                            as3_triggered_ml = total_vol_ml

                            def _run_as3_flow_paced(
                                n_pulses: int = pulses_to_fire, w_label: str = win_label
                            ) -> None:
                                for _ in range(n_pulses):
                                    samplers_by_id["AS3"].trigger_sample(
                                        trigger_source="FLOW_PACED",
                                        volume_ml_override=FLOW_PACED_ALIQUOT_ML,
                                        composite_mode=True,
                                        window_label=w_label,
                                    )

                            _spawn_sampler_thread(
                                "AS3", _run_as3_flow_paced, ts=timestamp
                            )
                    else:
                        with coordinator.lock:
                            as3_fleet = coordinator.state["AS3_fleet"]
                            should_sample = slot_15_key != as3_fleet.get(
                                "active_time_slot_key"
                            )
                            if should_sample:
                                as3_fleet["active_time_slot_key"] = slot_15_key
                                q_list = as3_fleet.get(
                                    "interval_flow_samples", [q_cfs]
                                ) or [q_cfs]
                                mean_q = sum(q_list) / len(q_list)
                                as3_fleet["interval_flow_samples"] = []
                                coordinator.save()
                            else:
                                mean_q = q_cfs
                        if should_sample:
                            aliquot_ml = compute_flow_weighted_aliquot_ml(mean_q)
                            as3_triggered_ml = aliquot_ml
                            _spawn_sampler_thread(
                                "AS3",
                                samplers_by_id["AS3"].trigger_sample,
                                {
                                    "trigger_source": f"TIME_WEIGHTED({mean_q:.1f}cfs)",
                                    "volume_ml_override": aliquot_ml,
                                    "composite_mode": True,
                                    "window_label": win_label,
                                },
                                ts=timestamp,
                            )

                append_dict_csv(
                    BUBBLER_HYDRO_CSV,
                    {
                        "timestamp_utc": now_utc.isoformat(timespec="seconds"),
                        "timestamp_local": now_local.isoformat(timespec="seconds"),
                        "bottle_window_utc": win_label,
                        "bubbler_source": bubbler_source,
                        "as3_mode": args.as3_mode,
                        "stage_in_storm": int(stage_in_storm),
                        "storm_count": coordinator.state.get("storm_count", 0),
                        "as1_bottle": samplers_by_id["AS1"].state["current_bottle"],
                        "as2_bottle": samplers_by_id["AS2"].state["current_bottle"],
                        "as3_bottle": samplers_by_id["AS3"].state["current_bottle"],
                        "as3_vol_ml": samplers_by_id["AS3"].state["current_volume_ml"],
                        "stage_ft": round(stage_ft, 3),
                        "discharge_cfs": round(q_cfs, 3),
                        "interval_cuft": round(interval_cuft, 1),
                        "accumulated_cuft": round(accum_cuft, 1),
                        "as3_triggered_ml": as3_triggered_ml,
                    },
                )

                cs_summary = (
                    f"Level={cs451_vals[0]:.3f}ft, WaterT={cs451_vals[1]:.2f}°C"
                    if cs451_vals
                    else "CS451=FAILED"
                )
                if is_log_cycle:
                    threading.Thread(
                        target=_poll_ws_lora, args=(timestamp,), daemon=True
                    ).start()
                    isco_vals, isco_summary = poll_all_autosampler_statuses(
                        samplers_list, timestamp
                    )
                    if exo2_vals or cs451_vals or any(v is not None for v in isco_vals):
                        log_combined_reading(
                            timestamp, exo2_vals, cs451_vals, isco_vals
                        )
                        print(
                            f"[{timestamp}] [{STATION_ID}] ({adapter_kind}:{port}) LOGGED (5m) -> {cs_summary} | {isco_summary}",
                            flush=True,
                        )
                else:
                    print(
                        f"[{timestamp}] [{STATION_ID}] ({adapter_kind}:{port}) LIVE (1m) -> {cs_summary} | Bubbler={stage_ft:.3f}ft",
                        flush=True,
                    )
            except (serial.SerialException, OSError) as e:
                log_error(timestamp, "SerialPort", type(e).__name__, str(e))
            except sqlite3.Error as e:
                log_error(timestamp, "SQLiteDB", "SQLiteError", str(e))
            except (ValueError, TypeError, IndexError, KeyError, RuntimeError) as e:
                log_error(timestamp, "LoggerLoop", type(e).__name__, str(e))
    except KeyboardInterrupt:
        print("Logging stopped by user.")
    finally:
        ws_lora_rx.close()
        for s in samplers_list:
            s.cleanup()


if __name__ == "__main__":
    main()
