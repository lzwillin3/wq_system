# ISCO 6712 Autosampler Controller (TCP-to-RS232 via ADnet AN-IP-2-RS232-485-M)
#
# Wiring Reference:
#   AS#1 (Blue   - Base Discrete, 800 mL):      192.168.4.24 | Btn: GPIO 17 (Pin 11) | LED: GPIO 27 (Pin 13)
#   AS#2 (Orange - Event Discrete, 800 mL):     192.168.4.25 | Btn: GPIO 22 (Pin 15) | LED: GPIO 23 (Pin 16)
#   AS#3 (Green  - Event Composite, 125 mL x6): 192.168.4.26 | Btn: GPIO 5  (Pin 29) | LED: GPIO 6  (Pin 31)
#   * Wire each button between its GPIO pin and GND; wire each LED via a 330Ω resistor to GND.
#   * Short press (<3s): Trigger sample | Hold (>=3s): Reset uncollected bottle count (keeps current bottle #)
#   * LED States: Solid ON = Ready (0 new bottles) | Slow Blink = New bottles waiting | Fast Blink = Error / Full

import csv
import json
import os
import socket
import threading
import time
from datetime import datetime
from typing import Any, Self

from config import (
    AUTOSAMPLER_CONFIGS,
    BOTTLE_CAPACITY_ML,
    FALLBACK_LOG_DIR,
    HOLD_RESET_SECONDS,
    ISCO_CSV_HEADERS,
    STATION_ID,
    TOTAL_BOTTLES,
)
from gpiozero import LED, Button
from storage import ensure_csv_with_header, get_active_log_dir, log_error

SOR_CODES = {
    0: ("Sample OK", False),
    1: ("No liquid detected", True),
    2: ("Liquid lost during sample", True),
    3: ("Pump timeout", True),
    4: ("Power failed during sample", True),
    5: ("Pump jammed (Hardware fault - check pump)", False),
    6: ("Distributor arm jammed (Hardware fault - check arm)", False),
    7: ("No distributor detected", False),
    8: ("Pump latch open (Hardware fault - close latch)", False),
    9: ("Sample disabled / Program stopped", False),
    10: ("Bottle full", False),
    11: ("User stopped sample", False),
    12: ("Invalid bottle or volume parameter", False),
}


class TcpSerialBridge:
    """Provides a pyserial-like interface over a raw TCP socket to an ADnet serial server."""

    def __init__(
        self,
        host: str,
        port: int,
        timeout: float = 90.0,
        connect_timeout: float = 5.0,
    ):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.connect_timeout = connect_timeout
        self.sock: socket.socket | None = None

    def __enter__(self) -> Self:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.sock.settimeout(self.connect_timeout)
        self.sock.connect((self.host, self.port))
        self.sock.settimeout(self.timeout)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None

    def reset_input_buffer(self):
        if not self.sock:
            return
        self.sock.setblocking(False)
        try:
            while self.sock.recv(1024):
                pass
        except (BlockingIOError, InterruptedError):
            pass
        finally:
            self.sock.setblocking(True)
            self.sock.settimeout(self.timeout)

    def write(self, data: bytes):
        if not self.sock:
            raise OSError("TCP serial socket is not connected")
        self.sock.sendall(data)

    def read_until(self, terminator: bytes = b"\r") -> bytes:
        if not self.sock:
            raise OSError("TCP serial socket is not connected")
        buf = bytearray()
        deadline = time.monotonic() + self.timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            self.sock.settimeout(remaining)
            try:
                chunk = self.sock.recv(1)
            except TimeoutError:
                break
            if not chunk:
                break
            buf.extend(chunk)
            if buf.endswith(terminator):
                break
        self.sock.settimeout(self.timeout)
        return bytes(buf)

    def read_available(self, wait_sec: float = 0.5) -> bytes:
        if not self.sock:
            return b""
        time.sleep(wait_sec)
        buf = bytearray()
        self.sock.setblocking(False)
        try:
            while True:
                chunk = self.sock.recv(1024)
                if not chunk:
                    break
                buf.extend(chunk)
        except (BlockingIOError, InterruptedError):
            pass
        finally:
            self.sock.setblocking(True)
            self.sock.settimeout(self.timeout)
        return bytes(buf)


class SingleLedIndicator:
    """
    Single color-coded LED per autosampler:
      - Solid ON   : Latest status good AND 0 uncollected bottles
      - Slow Blink : New uncollected bottle(s) present (1.0s on / 1.0s off)
      - Fast Blink : Error occurred or rack full (0.2s on / 0.2s off)
    """

    def __init__(self, pin: int):
        self.led = LED(pin)
        self.mode = "off"

    def update(self, has_error: bool, uncollected_bottles: int):
        if has_error:
            new_mode = "fast_blink"
        elif uncollected_bottles > 0:
            new_mode = "slow_blink"
        else:
            new_mode = "solid"

        if new_mode == self.mode:
            return

        self.mode = new_mode
        if new_mode == "solid":
            self.led.on()
        elif new_mode == "slow_blink":
            self.led.blink(on_time=1.0, off_time=1.0, background=True)
        elif new_mode == "fast_blink":
            self.led.blink(on_time=0.2, off_time=0.2, background=True)

    def cleanup(self):
        self.led.off()


def calc_isco_checksum(payload: str) -> int:
    return sum(payload.encode("ascii"))


def parse_isco_response(raw: str) -> dict:
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    parsed = {}
    for i in range(0, len(parts) - 1, 2):
        key = parts[i]
        val = parts[i + 1]
        parsed[key] = int(val) if val.isdigit() else val
    return parsed


def send_isco_command(
    conn: TcpSerialBridge, cmd_body: str, use_checksum: bool = True
) -> tuple[dict, str]:
    if use_checksum:
        prefix = f"{cmd_body},CS,"
        cs = calc_isco_checksum(prefix)
        full_cmd = f"{prefix}{cs}\r"
    else:
        full_cmd = f"{cmd_body}\r"

    conn.reset_input_buffer()
    conn.write(full_cmd.encode("ascii"))
    raw_response = conn.read_until(b"\r").decode("ascii", errors="replace").strip()

    if not raw_response:
        raise TimeoutError(f"Timed out waiting for response to command: {cmd_body}")

    return parse_isco_response(raw_response), raw_response


def wake_isco_sampler(
    conn: TcpSerialBridge,
    sampler_name: str,
    max_attempts: int = 10,
    quiet: bool = False,
) -> bool:
    conn.reset_input_buffer()
    for attempt in range(1, max_attempts + 1):
        conn.write(b"?")
        raw_banner = conn.read_available(wait_sec=0.5)
        if raw_banner:
            if not quiet:
                banner = raw_banner.decode("ascii", errors="replace").strip()
                print(
                    f"[{datetime.now():%Y-%m-%d %H:%M:%S}] [{sampler_name}] Awake (attempt {attempt}): {banner}",
                    flush=True,
                )
            return True
    return False


class AutosamplerController:
    """Manages one ISCO 6712 sampler, its persistent bottle state, GPIO button, and LED."""

    def __init__(self, cfg: dict, bind_gpio: bool = True):
        self.id: str = cfg["id"]
        self.name: str = cfg["name"]
        self.color: str = cfg["color"]
        self.mode: str = cfg["mode"]
        self.ip: str = cfg["ip"]
        self.port: int = cfg["port"]
        self.sample_volume_ml: int = cfg["sample_volume_ml"]
        self.aliquots_per_bottle: int = cfg["aliquots_per_bottle"]
        self.total_bottles: int = TOTAL_BOTTLES
        self.bottle_capacity_ml: int = BOTTLE_CAPACITY_ML

        os.makedirs(FALLBACK_LOG_DIR, exist_ok=True)
        self.state_file = os.path.join(
            FALLBACK_LOG_DIR, f"{STATION_ID}_{self.id}_bottle_state.json"
        )

        self.lock = threading.Lock()
        self.busy_lock = threading.Lock()
        self.indicator: SingleLedIndicator | None = None
        self.button: Button | None = None
        self.state = self._load_state()

        if bind_gpio:
            self.indicator = SingleLedIndicator(cfg["led_gpio"])
            self._refresh_led()
            self.button = Button(
                cfg["button_gpio"],
                pull_up=True,
                bounce_time=0.15,
                hold_time=HOLD_RESET_SECONDS,
            )
            self._hold_triggered = False
            self.button.when_held = self._on_button_held
            self.button.when_released = self._on_button_released

    def _load_state(self) -> dict:
        if os.path.isfile(self.state_file):
            try:
                with open(self.state_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if "current_bottle" in data and "uncollected_bottles" in data:
                    data.setdefault("aliquots_in_current_bottle", 0)
                    data.setdefault("current_volume_ml", 0)
                    data.setdefault("has_error", False)
                    return data
            except (json.JSONDecodeError, OSError) as err:
                print(
                    f"[{self.name}] Warning: Corrupt state file, reinitializing: {err}",
                    flush=True,
                )

        default_state = {
            "current_bottle": 1,
            "aliquots_in_current_bottle": 0,
            "current_volume_ml": 0,
            "uncollected_bottles": 0,
            "has_error": False,
            "last_reset": datetime.now().isoformat(timespec="seconds"),
        }
        self._save_state(default_state)
        return default_state

    def _save_state(self, state_data: dict) -> None:
        tmp_file = f"{self.state_file}.tmp"
        with open(tmp_file, "w", encoding="utf-8") as f:
            json.dump(state_data, f, indent=2)
        os.replace(tmp_file, self.state_file)

    def _refresh_led(self) -> None:
        if not self.indicator:
            return
        is_full = self.state["uncollected_bottles"] >= self.total_bottles
        self.indicator.update(
            has_error=bool(self.state.get("has_error", False)) or is_full,
            uncollected_bottles=int(self.state.get("uncollected_bottles", 0)),
        )

    def _on_button_held(self) -> None:
        """Triggered when user holds button >= 3s: resets uncollected bottle count & error, keeps current bottle #."""
        self._hold_triggered = True
        if self.busy_lock.locked():
            print(
                f"[{datetime.now():%Y-%m-%d %H:%M:%S}] [{self.name}] "
                "Ignored 3s reset hold: sampler is currently busy.",
                flush=True,
            )
            return

        with self.lock:
            kept_bottle = self.state["current_bottle"]
            self.state["aliquots_in_current_bottle"] = 0
            self.state["current_volume_ml"] = 0
            self.state["uncollected_bottles"] = 0
            self.state["has_error"] = False
            self.state["last_reset"] = datetime.now().isoformat(timespec="seconds")
            self._save_state(self.state)
            self._refresh_led()

        print(
            f"[{datetime.now():%Y-%m-%d %H:%M:%S}] [{self.name}] "
            f"BOTTLE COUNT RESET (3s hold): Uncollected bottles = 0, Error cleared. "
            f"Staying on Bottle #{kept_bottle} (all other 23 positions marked empty).",
            flush=True,
        )

    def _on_button_released(self) -> None:
        """Short press (< 3s) triggers a sample; release after a 3s hold does not trigger a sample."""
        if self._hold_triggered:
            self._hold_triggered = False
            return

        threading.Thread(
            target=self.trigger_sample,
            kwargs={"trigger_source": f"{self.color.upper()}_BUTTON"},
            daemon=True,
        ).start()

    def _log_sample_csv(self, row: dict) -> None:
        active_dir = get_active_log_dir()
        month_tag = datetime.now().strftime("%Y-%m")
        csv_path = os.path.join(
            active_dir, f"{STATION_ID}_isco_samples_{month_tag}.csv"
        )
        try:
            ensure_csv_with_header(csv_path, ISCO_CSV_HEADERS)
            with open(csv_path, mode="a", newline="", encoding="utf-8") as f:
                csv.DictWriter(f, fieldnames=ISCO_CSV_HEADERS).writerow(row)
        except OSError:
            fb_csv = os.path.join(
                FALLBACK_LOG_DIR, f"{STATION_ID}_isco_samples_{month_tag}.csv"
            )
            ensure_csv_with_header(fb_csv, ISCO_CSV_HEADERS)
            with open(fb_csv, mode="a", newline="", encoding="utf-8") as f:
                csv.DictWriter(f, fieldnames=ISCO_CSV_HEADERS).writerow(row)

    def _set_error_state(self, ts: str, err_type: str, details: str) -> None:
        with self.lock:
            self.state["has_error"] = True
            self._save_state(self.state)
            self._refresh_led()
        log_error(ts, self.name, err_type, details)

    def poll_status(
        self, timestamp: str, timeout_sec: float = 8.0
    ) -> tuple[int | None, int | None, str | None]:
        """
        Query sampler status every 5 minutes using 'STS,1,CS,581\r'.
        Returns (sts_code, bottle_num, raw_sts_response).
        If the sampler is actively pumping a button-triggered sample, returns tracked status without interrupting.
        """
        if not self.busy_lock.acquire(blocking=False):
            with self.lock:
                tracked_btl = int(self.state["current_bottle"])
            return 4, tracked_btl, "BUSY_PUMPING"

        try:
            with TcpSerialBridge(
                host=self.ip, port=self.port, timeout=timeout_sec, connect_timeout=3.0
            ) as conn:
                if not wake_isco_sampler(conn, self.name, max_attempts=5, quiet=True):
                    self._set_error_state(
                        timestamp,
                        "StatusPollNoWake",
                        f"No wake banner from {self.name} ({self.ip}:{self.port}) during 5-min STS,1 poll",
                    )
                    return None, None, None

                resp, raw_resp = send_isco_command(conn, "STS,1", use_checksum=True)
                sts_raw = resp.get("STS")
                sts_code = sts_raw if isinstance(sts_raw, int) else None

                btl_raw = resp.get("BTL")
                with self.lock:
                    bottle_num = (
                        btl_raw
                        if isinstance(btl_raw, int)
                        else int(self.state["current_bottle"])
                    )
                    # Clear transient communication error if STS,1 succeeded and SOR is 0 or absent
                    sor_raw = resp.get("SOR")
                    if sts_code is not None and (sor_raw is None or sor_raw == 0):
                        if self.state.get("has_error"):
                            self.state["has_error"] = False
                            self._save_state(self.state)
                            self._refresh_led()
                    elif isinstance(sor_raw, int) and sor_raw > 0:
                        self.state["has_error"] = True
                        self._save_state(self.state)
                        self._refresh_led()

                return sts_code, bottle_num, raw_resp

        except (TimeoutError, OSError) as err:
            self._set_error_state(
                timestamp,
                "StatusPollFailed",
                f"STS,1 poll failed for {self.name} ({self.ip}:{self.port}): {err}",
            )
            return None, None, None
        finally:
            self.busy_lock.release()

    def trigger_sample(
        self,
        trigger_source: str = "BUTTON",
        max_retries: int = 3,
        retry_delay_sec: int = 10,
        cycle_timeout_sec: float = 90.0,
    ) -> bool:
        if not self.busy_lock.acquire(blocking=False):
            print(
                f"[{datetime.now():%Y-%m-%d %H:%M:%S}] [{self.name}] "
                f"Ignored {trigger_source}: sampler is already busy.",
                flush=True,
            )
            return False

        try:
            with self.lock:
                if self.state["uncollected_bottles"] >= self.total_bottles:
                    self.state["has_error"] = True
                    self._save_state(self.state)
                    self._refresh_led()
                    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    log_error(
                        ts,
                        self.name,
                        "RackFull",
                        f"All {self.total_bottles} bottles contain uncollected samples. "
                        "Swap empty bottles and hold button for 3 seconds to reset.",
                    )
                    return False

                target_bottle = int(self.state["current_bottle"])
                aliquot_num = int(self.state["aliquots_in_current_bottle"]) + 1
                current_vol = int(self.state["current_volume_ml"])

            print(
                f"[{datetime.now():%Y-%m-%d %H:%M:%S}] [{self.name}] "
                f"Triggered via {trigger_source} -> Bottle #{target_bottle} "
                f"(collection {aliquot_num}/{self.aliquots_per_bottle}, "
                f"{self.sample_volume_ml} mL) via {self.ip}:{self.port}...",
                flush=True,
            )

            with TcpSerialBridge(
                host=self.ip, port=self.port, timeout=cycle_timeout_sec
            ) as conn:
                if not wake_isco_sampler(conn, self.name):
                    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    msg = f"Failed to wake {self.name} at {self.ip}:{self.port}"
                    self._set_error_state(ts, "NoWake", msg)
                    self._log_sample_csv(
                        {
                            "station_id": STATION_ID,
                            "sampler_id": self.id,
                            "sampler_name": self.name,
                            "timestamp": datetime.now().isoformat(timespec="seconds"),
                            "trigger_source": trigger_source,
                            "bottle_num": target_bottle,
                            "aliquot_num_in_bottle": aliquot_num,
                            "aliquots_per_bottle": self.aliquots_per_bottle,
                            "bottle_volume_after_ml": current_vol,
                            "requested_volume_ml": self.sample_volume_ml,
                            "actual_volume_ml": 0,
                            "uncollected_bottles": self.state["uncollected_bottles"],
                            "attempt": 0,
                            "success": False,
                            "sor_code": "NO_WAKE",
                            "sor_description": msg,
                            "isco_id": "",
                            "isco_time": "",
                            "raw_response": "",
                        }
                    )
                    return False

                status_resp, _ = send_isco_command(conn, "STS,2")
                print(
                    f"[{datetime.now():%Y-%m-%d %H:%M:%S}] [{self.name}] "
                    f"Sampler status: STS={status_resp.get('STS', 'UNKNOWN')}",
                    flush=True,
                )

                for attempt in range(1, max_retries + 1):
                    cmd = f"BTL,{target_bottle},SVO,{self.sample_volume_ml}"
                    attempt_ts = datetime.now().isoformat(timespec="seconds")
                    print(
                        f"[{datetime.now():%Y-%m-%d %H:%M:%S}] [{self.name}] "
                        f"Attempt {attempt}/{max_retries}: Sending {cmd}",
                        flush=True,
                    )

                    try:
                        resp, raw_resp = send_isco_command(conn, cmd)
                    except TimeoutError as err:
                        print(
                            f"[{datetime.now():%Y-%m-%d %H:%M:%S}] [{self.name}] "
                            f"Timeout on attempt {attempt}: {err}",
                            flush=True,
                        )
                        self._log_sample_csv(
                            {
                                "station_id": STATION_ID,
                                "sampler_id": self.id,
                                "sampler_name": self.name,
                                "timestamp": attempt_ts,
                                "trigger_source": trigger_source,
                                "bottle_num": target_bottle,
                                "aliquot_num_in_bottle": aliquot_num,
                                "aliquots_per_bottle": self.aliquots_per_bottle,
                                "bottle_volume_after_ml": current_vol,
                                "requested_volume_ml": self.sample_volume_ml,
                                "actual_volume_ml": 0,
                                "uncollected_bottles": self.state[
                                    "uncollected_bottles"
                                ],
                                "attempt": attempt,
                                "success": False,
                                "sor_code": "TIMEOUT",
                                "sor_description": str(err),
                                "isco_id": status_resp.get("ID", ""),
                                "isco_time": "",
                                "raw_response": "",
                            }
                        )
                        if attempt < max_retries:
                            time.sleep(retry_delay_sec)
                        continue

                    sor_raw = resp.get("SOR")
                    sor_code = sor_raw if isinstance(sor_raw, int) else -1
                    description, is_recoverable = SOR_CODES.get(
                        sor_code, (f"Unknown SOR code ({sor_code})", False)
                    )
                    is_success = sor_code == 0
                    actual_vol = resp.get(
                        "SVO", self.sample_volume_ml if is_success else 0
                    )

                    with self.lock:
                        if is_success:
                            self.state["has_error"] = False
                            new_vol = current_vol + actual_vol
                            new_aliquots = aliquot_num

                            if new_aliquots == 1:
                                self.state["uncollected_bottles"] += 1

                            bottle_done = (
                                new_aliquots >= self.aliquots_per_bottle
                                or new_vol >= self.bottle_capacity_ml
                            )

                            if bottle_done:
                                next_bottle = (target_bottle % self.total_bottles) + 1
                                self.state["current_bottle"] = next_bottle
                                self.state["aliquots_in_current_bottle"] = 0
                                self.state["current_volume_ml"] = 0
                            else:
                                self.state["aliquots_in_current_bottle"] = new_aliquots
                                self.state["current_volume_ml"] = new_vol

                            uncollected_now = self.state["uncollected_bottles"]
                            self._save_state(self.state)
                            self._refresh_led()
                        else:
                            new_vol = current_vol
                            uncollected_now = self.state["uncollected_bottles"]

                    self._log_sample_csv(
                        {
                            "station_id": STATION_ID,
                            "sampler_id": self.id,
                            "sampler_name": self.name,
                            "timestamp": attempt_ts,
                            "trigger_source": trigger_source,
                            "bottle_num": resp.get("BTL", target_bottle),
                            "aliquot_num_in_bottle": aliquot_num,
                            "aliquots_per_bottle": self.aliquots_per_bottle,
                            "bottle_volume_after_ml": new_vol,
                            "requested_volume_ml": self.sample_volume_ml,
                            "actual_volume_ml": actual_vol,
                            "uncollected_bottles": uncollected_now,
                            "attempt": attempt,
                            "success": is_success,
                            "sor_code": sor_code,
                            "sor_description": description,
                            "isco_id": resp.get("ID", ""),
                            "isco_time": resp.get("TI", ""),
                            "raw_response": raw_resp,
                        }
                    )

                    if is_success:
                        print(
                            f"[{datetime.now():%Y-%m-%d %H:%M:%S}] [{self.name}] "
                            f"SUCCESS: {actual_vol} mL -> Bottle #{target_bottle} "
                            f"({aliquot_num}/{self.aliquots_per_bottle}, {new_vol} mL). "
                            f"Next target: Bottle #{self.state['current_bottle']} | "
                            f"Uncollected bottles: {uncollected_now}/{self.total_bottles}",
                            flush=True,
                        )
                        return True

                    print(
                        f"[{datetime.now():%Y-%m-%d %H:%M:%S}] [{self.name}] "
                        f"Sample failed (SOR={sor_code}: {description})",
                        flush=True,
                    )
                    if not is_recoverable:
                        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                        self._set_error_state(
                            ts,
                            f"SOR_{sor_code}",
                            f"Non-recoverable fault: {description}",
                        )
                        return False

                    if attempt < max_retries:
                        time.sleep(retry_delay_sec)

                ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                self._set_error_state(
                    ts,
                    "MaxRetriesExceeded",
                    f"All {max_retries} sample attempts failed on Bottle #{target_bottle}",
                )
                return False

        except OSError as err:
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            msg = f"Network error connecting to {self.ip}:{self.port}: {err}"
            self._set_error_state(ts, "NetworkError", msg)
            return False

        except (KeyError, TypeError, ValueError, IndexError) as err:
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            self._set_error_state(ts, type(err).__name__, str(err))
            return False

        finally:
            self.busy_lock.release()

    def cleanup(self) -> None:
        if self.indicator:
            self.indicator.cleanup()


def poll_all_autosampler_statuses(
    samplers: list[AutosamplerController], timestamp: str
) -> tuple[list[Any], str]:
    """
    Poll STS,1,CS,581\r across all configured autosamplers in parallel.
    Returns (flat_9_value_list, console_summary_str).
    """
    results: dict[str, tuple[int | None, int | None, str | None]] = {}

    def _worker(sampler: AutosamplerController):
        results[sampler.id] = sampler.poll_status(timestamp)

    threads = [
        threading.Thread(target=_worker, args=(s,), daemon=True) for s in samplers
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    flat_values: list[Any] = []
    summary_parts: list[str] = []
    for s in samplers:
        sts_code, btl_num, raw_sts = results.get(s.id, (None, None, None))
        flat_values.extend([sts_code, btl_num, raw_sts])
        if sts_code is not None:
            summary_parts.append(f"{s.id}=STS:{sts_code}(Btl#{btl_num})")
        else:
            summary_parts.append(f"{s.id}=ERR")

    return flat_values, ", ".join(summary_parts)


if __name__ == "__main__":
    # Standalone CLI test: run `python3 autosamplers.py` to test STS,1 polling on all 3 samplers
    now_str = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"Testing STS,1 status poll on all 3 autosamplers at {now_str}...")
    test_samplers = [
        AutosamplerController(cfg, bind_gpio=False) for cfg in AUTOSAMPLER_CONFIGS
    ]
    vals, summary = poll_all_autosampler_statuses(test_samplers, now_str)
    print("Summary:", summary)
    print("Values:", vals)
