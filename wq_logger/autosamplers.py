import csv
import json
import os
import socket
import statistics
import threading
import time
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator, Optional, Union

import serial
from gpiozero import LED, Button

from config import (
    AS3_BOTTLE_USABLE_ML,
    AUTOSAMPLER_CONFIGS,
    BOTTLE_CAPACITY_ML,
    BOTTLE_WINDOW_MIN,
    FALLBACK_LOG_DIR,
    FLEET_SAMPLE_CSV,
    FLEET_STATE_FILE,
    HOLD_RESET_SECONDS,
    ISCO_CONNECT_TIMEOUT,
    ISCO_CSV_HEADERS,
    ISCO_RESPONSE_TIMEOUT,
    LOCAL_TZ,
    MIN_ALIQUOT_ML,
    STATION_ID,
    STORM_RECESSION_HOLD_SEC,
    STORM_START_STAGE_FT,
    STORM_STOP_STAGE_FT,
    TIME_INTERVAL_MIN,
    TOTAL_BOTTLES,
)
from storage import append_dict_csv, ensure_csv_with_header, get_active_log_dir, load_json_state, log_error, save_json_atomic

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


def get_utc_slot_keys(dt_utc: datetime) -> tuple[str, str, str, str]:
    mins_since_midnight = dt_utc.hour * 60 + dt_utc.minute
    win_start_min = (mins_since_midnight // BOTTLE_WINDOW_MIN) * BOTTLE_WINDOW_MIN
    win_end_min = win_start_min + BOTTLE_WINDOW_MIN
    slot_start_min = (mins_since_midnight // TIME_INTERVAL_MIN) * TIME_INTERVAL_MIN

    date_str = dt_utc.strftime("%Y-%m-%d")
    win_start_str = f"{win_start_min // 60:02d}:{win_start_min % 60:02d}"
    win_end_str = f"{(win_end_min // 60) % 24:02d}:{win_end_min % 60:02d}"
    slot_start_str = f"{slot_start_min // 60:02d}:{slot_start_min % 60:02d}"
    base_12h_key = f"{date_str}_{dt_utc.hour:02d}:00Z" if (dt_utc.hour in (0, 12) and dt_utc.minute == 0) else ""
    return (
        f"{date_str}_{win_start_str}Z",
        f"{date_str}_{slot_start_str}Z",
        base_12h_key,
        f"{win_start_str}-{win_end_str} UTC",
    )


def snap_to_15min_utc(dt_utc: datetime) -> datetime:
    floored_min = (dt_utc.minute // TIME_INTERVAL_MIN) * TIME_INTERVAL_MIN
    return dt_utc.replace(minute=floored_min, second=0, microsecond=0)


@dataclass
class StormEventController:
    max_bottles_per_event: int = 12
    dry_reset_hours: int = 48
    baseline_window_samples: int = 4
    storm_start_delta_fnu: float = 15.0
    phase1_duration_min: int = 90
    max_15min_bottles: int = 9
    tier1_delta_fnu: float = 50.0
    tier1_ratio: float = 3.0
    tier1_min_rate_15m: float = -5.0
    tier2_delta_fnu: float = 15.0
    tier2_ratio: float = 1.5

    dry_turbidity_history: deque = field(init=False)
    in_storm: bool = False
    t_base: float = 0.0
    bottles_used: int = 0
    current_interval_min: int = 15
    storm_start_time: Optional[datetime] = None
    next_sample_time: Optional[datetime] = None
    last_active_time: Optional[datetime] = None
    prev_turbidity: Optional[float] = None
    consecutive_elevated_count: int = 0

    def __post_init__(self):
        self.dry_turbidity_history = deque(maxlen=self.baseline_window_samples)

    def to_dict(self) -> dict:
        return {
            "dry_turbidity_history": list(self.dry_turbidity_history),
            "in_storm": self.in_storm,
            "t_base": self.t_base,
            "bottles_used": self.bottles_used,
            "current_interval_min": self.current_interval_min,
            "storm_start_time": self.storm_start_time.isoformat() if self.storm_start_time else None,
            "next_sample_time": self.next_sample_time.isoformat() if self.next_sample_time else None,
            "last_active_time": self.last_active_time.isoformat() if self.last_active_time else None,
            "prev_turbidity": self.prev_turbidity,
            "consecutive_elevated_count": self.consecutive_elevated_count,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "StormEventController":
        ctrl = cls()
        if not data:
            return ctrl
        for val in data.get("dry_turbidity_history", []):
            ctrl.dry_turbidity_history.append(float(val))
        ctrl.in_storm = bool(data.get("in_storm", False))
        ctrl.t_base = float(data.get("t_base", 0.0))
        ctrl.bottles_used = int(data.get("bottles_used", 0))
        ctrl.current_interval_min = int(data.get("current_interval_min", 15))
        if data.get("storm_start_time"):
            ctrl.storm_start_time = datetime.fromisoformat(data["storm_start_time"])
        if data.get("next_sample_time"):
            ctrl.next_sample_time = datetime.fromisoformat(data["next_sample_time"])
        if data.get("last_active_time"):
            ctrl.last_active_time = datetime.fromisoformat(data["last_active_time"])
        if data.get("prev_turbidity") is not None:
            ctrl.prev_turbidity = float(data["prev_turbidity"])
        ctrl.consecutive_elevated_count = int(data.get("consecutive_elevated_count", 0))
        return ctrl

    def update_dry_baseline(self, turbidity: float) -> None:
        if not self.in_storm:
            self.dry_turbidity_history.append(turbidity)

    def check_turbidity_trigger(self, turbidity: float) -> bool:
        if self.in_storm or not self.dry_turbidity_history:
            return False
        rolling_base = statistics.median(self.dry_turbidity_history)
        if (turbidity - rolling_base) >= self.storm_start_delta_fnu:
            self.consecutive_elevated_count += 1
        else:
            self.consecutive_elevated_count = 0
        return self.consecutive_elevated_count >= 2

    def start_storm(self, slot_utc: datetime, current_turbidity: float) -> bool:
        if self.in_storm:
            return False
        aligned_now = snap_to_15min_utc(slot_utc)
        self.in_storm = True
        self.t_base = statistics.median(self.dry_turbidity_history) if self.dry_turbidity_history else current_turbidity
        self.bottles_used = 0
        self.current_interval_min = 15
        self.storm_start_time = aligned_now
        self.next_sample_time = aligned_now
        self.last_active_time = aligned_now
        self.prev_turbidity = current_turbidity
        self.consecutive_elevated_count = 0
        return True

    def _select_post_90_interval(self, turbidity: float) -> int:
        delta_t = turbidity - self.t_base
        ratio = turbidity / max(self.t_base, 1.0)
        rate_15m = (turbidity - self.prev_turbidity) if self.prev_turbidity is not None else 0.0
        if (delta_t >= self.tier1_delta_fnu and ratio >= self.tier1_ratio) and rate_15m > self.tier1_min_rate_15m:
            return 15
        if (delta_t >= self.tier2_delta_fnu and ratio >= self.tier2_ratio) or delta_t >= self.tier1_delta_fnu:
            return 30
        return 90

    def evaluate_step(self, slot_utc: datetime, turbidity: Optional[float], stage_is_elevated: bool) -> dict:
        aligned_now = snap_to_15min_utc(slot_utc)
        if turbidity is None:
            if not self.in_storm and stage_is_elevated:
                self.start_storm(aligned_now, current_turbidity=0.0)
            if not self.in_storm:
                return {"take_sample": False, "interval_min": 0, "bottles_used": 0, "t_base": round(self.t_base, 2), "delta_t": None, "reason": "Baseflow (Solitax offline)"}
            if stage_is_elevated:
                self.last_active_time = aligned_now
            elif self.last_active_time and (aligned_now - self.last_active_time) >= timedelta(hours=self.dry_reset_hours):
                self.in_storm = False
                return {"take_sample": False, "interval_min": 0, "bottles_used": 0, "t_base": round(self.t_base, 2), "delta_t": None, "reason": f"Storm reset after {self.dry_reset_hours}h dry period"}
            if self.bottles_used >= self.max_bottles_per_event:
                return {"take_sample": False, "interval_min": self.current_interval_min, "bottles_used": self.bottles_used, "t_base": round(self.t_base, 2), "delta_t": None, "reason": f"Max {self.max_bottles_per_event} bottles reached"}
            elapsed_min = (aligned_now - self.storm_start_time).total_seconds() / 60.0 if self.storm_start_time else 0.0
            if elapsed_min >= self.phase1_duration_min:
                self.current_interval_min = 30
            should_sample = self.next_sample_time is not None and aligned_now >= self.next_sample_time
            if should_sample:
                self.bottles_used += 1
                self.next_sample_time = aligned_now + timedelta(minutes=self.current_interval_min)
            return {"take_sample": should_sample, "interval_min": self.current_interval_min, "bottles_used": self.bottles_used, "t_base": round(self.t_base, 2), "delta_t": None, "reason": f"Active storm fallback (t={int(elapsed_min)}m)"}

        if not self.in_storm:
            if stage_is_elevated or self.check_turbidity_trigger(turbidity):
                self.start_storm(aligned_now, current_turbidity=turbidity)
            else:
                self.update_dry_baseline(turbidity)
                rolling_base = statistics.median(self.dry_turbidity_history) if self.dry_turbidity_history else turbidity
                return {"take_sample": False, "interval_min": 0, "bottles_used": 0, "t_base": round(rolling_base, 2), "delta_t": round(turbidity - rolling_base, 2), "reason": "Baseflow monitoring"}

        delta_t = turbidity - self.t_base
        is_settled = (delta_t < self.tier2_delta_fnu) and not stage_is_elevated
        if not is_settled:
            self.last_active_time = aligned_now
        elif self.last_active_time and (aligned_now - self.last_active_time) >= timedelta(hours=self.dry_reset_hours):
            self.in_storm = False
            self.prev_turbidity = None
            self.dry_turbidity_history.clear()
            self.dry_turbidity_history.append(turbidity)
            return {"take_sample": False, "interval_min": 0, "bottles_used": 0, "t_base": round(turbidity, 2), "delta_t": 0.0, "reason": f"Storm reset after {self.dry_reset_hours}h dry period"}

        if self.bottles_used >= self.max_bottles_per_event:
            self.prev_turbidity = turbidity
            return {"take_sample": False, "interval_min": self.current_interval_min, "bottles_used": self.bottles_used, "t_base": round(self.t_base, 2), "delta_t": round(delta_t, 2), "reason": f"Max {self.max_bottles_per_event} bottles reached"}

        elapsed_min = (aligned_now - self.storm_start_time).total_seconds() / 60.0 if self.storm_start_time else 0.0
        if elapsed_min >= self.phase1_duration_min:
            if self.bottles_used >= self.max_15min_bottles and self.current_interval_min == 15:
                self.current_interval_min = 30
            else:
                self.current_interval_min = self._select_post_90_interval(turbidity)

        should_sample = self.next_sample_time is not None and aligned_now >= self.next_sample_time
        if should_sample:
            self.bottles_used += 1
            self.next_sample_time = aligned_now + timedelta(minutes=self.current_interval_min)

        self.prev_turbidity = turbidity
        return {
            "take_sample": should_sample,
            "interval_min": self.current_interval_min,
            "bottles_used": self.bottles_used,
            "t_base": round(self.t_base, 2),
            "delta_t": round(delta_t, 2),
            "reason": f"Active storm (t={int(elapsed_min)}m, dT={delta_t:.1f} FNU, T_base={self.t_base:.1f})",
        }


class TcpSerialBridge:
    def __init__(self, host: str, port: int, timeout: float = 90.0, connect_timeout: float = 5.0):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.connect_timeout = connect_timeout
        self.sock: Union[socket.socket, None] = None
        self._rx_buffer = bytearray()

    def __enter__(self) -> "TcpSerialBridge":
        self.open()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    def open(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        sock.settimeout(self.connect_timeout)
        sock.connect((self.host, self.port))
        sock.settimeout(self.timeout)
        self.sock = sock
        self._rx_buffer.clear()

    def close(self):
        if self.sock:
            try:
                self.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None

    @property
    def in_waiting(self) -> int:
        if self.sock is None:
            return len(self._rx_buffer)
        self.sock.setblocking(False)
        try:
            while True:
                chunk = self.sock.recv(1024)
                if not chunk:
                    break
                self._rx_buffer.extend(chunk)
        except (BlockingIOError, InterruptedError, OSError):
            pass
        finally:
            self.sock.settimeout(self.timeout)
        return len(self._rx_buffer)

    def read(self, size: int = 1) -> bytes:
        if len(self._rx_buffer) >= size:
            out = bytes(self._rx_buffer[:size])
            del self._rx_buffer[:size]
            return out
        if self.sock is not None:
            self.sock.settimeout(0.5)
            try:
                chunk = self.sock.recv(max(1024, size))
                if chunk:
                    self._rx_buffer.extend(chunk)
            except socket.timeout:
                pass
            finally:
                self.sock.settimeout(self.timeout)
        out = bytes(self._rx_buffer[:size])
        del self._rx_buffer[:size]
        return out

    def reset_input_buffer(self):
        self._rx_buffer.clear()
        if not self.sock:
            return
        self.sock.setblocking(False)
        try:
            while True:
                chunk = self.sock.recv(1024)
                if not chunk:
                    break
        except (BlockingIOError, InterruptedError, OSError):
            pass
        finally:
            self.sock.setblocking(True)
            self.sock.settimeout(self.timeout)

    def flush(self):
        pass

    def write(self, data: bytes):
        if not self.sock:
            raise OSError("TCP serial socket is not connected")
        self.sock.sendall(data)

    def read_until(self, terminator: bytes = b"\r") -> bytes:
        if not self.sock:
            raise OSError("TCP serial socket is not connected")
        deadline = time.monotonic() + self.timeout
        while True:
            idx = self._rx_buffer.find(terminator)
            if idx != -1:
                end = idx + len(terminator)
                out = bytes(self._rx_buffer[:end])
                del self._rx_buffer[:end]
                return out
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return b""
            self.sock.settimeout(remaining)
            try:
                chunk = self.sock.recv(1024)
            except socket.timeout:
                return b""
            if not chunk:
                return bytes(self._rx_buffer)
            self._rx_buffer.extend(chunk)

    def read_available(self, wait_sec: float = 0.5) -> bytes:
        if not self.sock:
            return b""
        time.sleep(wait_sec)
        self.in_waiting
        out = bytes(self._rx_buffer)
        self._rx_buffer.clear()
        return out


class SingleLedIndicator:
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


def send_isco_command(conn: Union[TcpSerialBridge, serial.Serial], cmd_body: str, use_checksum: bool = True) -> tuple[dict, str]:
    if use_checksum:
        prefix = f"{cmd_body},CS,"
        full_cmd = f"{prefix}{calc_isco_checksum(prefix)}\r"
    else:
        full_cmd = f"{cmd_body}\r"
    conn.reset_input_buffer()
    conn.write(full_cmd.encode("ascii"))
    conn.flush()
    raw_response = conn.read_until(b"\r").decode("ascii", errors="replace").strip()
    if not raw_response:
        raise TimeoutError(f"Timed out waiting for response to command: {cmd_body}")
    return parse_isco_response(raw_response), raw_response


def wake_isco_sampler(conn: Union[TcpSerialBridge, serial.Serial], sampler_name: str, max_attempts: int = 10, quiet: bool = False) -> bool:
    conn.reset_input_buffer()
    for attempt in range(1, max_attempts + 1):
        conn.write(b"?")
        conn.flush()
        if isinstance(conn, TcpSerialBridge):
            raw_banner = conn.read_available(wait_sec=0.5)
        else:
            time.sleep(0.5)
            raw_banner = conn.read(conn.in_waiting) if conn.in_waiting > 0 else b""
        if raw_banner:
            if not quiet:
                banner = raw_banner.decode("ascii", errors="replace").strip()
                print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] [{sampler_name}] Awake (attempt {attempt}): {banner}", flush=True)
            return True
    return False


@contextmanager
def open_sampler_transport(cfg: dict) -> Iterator[tuple[Union[TcpSerialBridge, serial.Serial], str]]:
    host, port = cfg["ip"], cfg["port"]
    usb_port = cfg.get("usb_fallback")
    bridge = TcpSerialBridge(host=host, port=port, timeout=ISCO_RESPONSE_TIMEOUT, connect_timeout=ISCO_CONNECT_TIMEOUT)
    try:
        bridge.open()
        if wake_isco_sampler(bridge, cfg["name"], max_attempts=8, quiet=True):
            yield bridge, f"TCP({host}:{port})"
            return
        bridge.close()
        if not usb_port:
            raise ConnectionError(f"{cfg['name']}: TCP connected ({host}:{port}) but silent")
    except (OSError, TimeoutError, ConnectionError) as err:
        bridge.close()
        if not usb_port:
            raise
        log_error(datetime.now().strftime("%Y-%m-%d %H:%M:%S"), cfg["name"], "TcpFallbackUsb", str(err))

    usb_ser = serial.Serial(usb_port, baudrate=cfg.get("usb_baud", 9600), timeout=ISCO_RESPONSE_TIMEOUT)
    try:
        if not wake_isco_sampler(usb_ser, cfg["name"], max_attempts=8, quiet=True):
            raise ConnectionError(f"{cfg['name']}: USB fallback {usb_port} silent")
        yield usb_ser, f"USB({os.path.basename(usb_port)})"
    finally:
        usb_ser.close()


class AutosamplerController:
    def __init__(self, cfg: dict, bind_gpio: bool = True):
        self.cfg = cfg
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
        self.state_file = os.path.join(FALLBACK_LOG_DIR, f"{STATION_ID}_{self.id}_bottle_state.json")
        self.lock = threading.Lock()
        self.busy_lock = threading.Lock()
        self.indicator: SingleLedIndicator | None = None
        self.button: Button | None = None
        self.state = self._load_state()

        if bind_gpio:
            self.indicator = SingleLedIndicator(cfg["led_gpio"])
            self._refresh_led()
            self.button = Button(cfg["button_gpio"], pull_up=True, bounce_time=0.15, hold_time=HOLD_RESET_SECONDS)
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
            except (json.JSONDecodeError, OSError):
                pass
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
        save_json_atomic(self.state_file, state_data)

    def _refresh_led(self) -> None:
        if not self.indicator:
            return
        is_full = self.state["uncollected_bottles"] >= self.total_bottles
        self.indicator.update(
            has_error=bool(self.state.get("has_error", False)) or is_full,
            uncollected_bottles=int(self.state.get("uncollected_bottles", 0)),
        )

    def reset_bottle_counter(self, reset_bottle_number: bool = False) -> None:
        with self.lock:
            if reset_bottle_number:
                self.state["current_bottle"] = 1
            self.state["aliquots_in_current_bottle"] = 0
            self.state["current_volume_ml"] = 0
            self.state["uncollected_bottles"] = 0
            self.state["has_error"] = False
            self.state["last_reset"] = datetime.now().isoformat(timespec="seconds")
            self._save_state(self.state)
            self._refresh_led()

    def _on_button_held(self) -> None:
        self._hold_triggered = True
        if self.busy_lock.locked():
            return
        self.reset_bottle_counter(reset_bottle_number=False)
        print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] [{self.name}] BOTTLE COUNT RESET (3s hold).", flush=True)

    def _on_button_released(self) -> None:
        if self._hold_triggered:
            self._hold_triggered = False
            return
        threading.Thread(target=self.trigger_sample, kwargs={"trigger_source": f"{self.color.upper()}_BUTTON"}, daemon=True).start()

    def _log_sample_csv(self, row: dict) -> None:
        active_dir = get_active_log_dir()
        month_tag = datetime.now().strftime("%Y-%m")
        csv_path = os.path.join(active_dir, f"{STATION_ID}_isco_samples_{month_tag}.csv")
        try:
            ensure_csv_with_header(csv_path, ISCO_CSV_HEADERS)
            with open(csv_path, mode="a", newline="", encoding="utf-8") as f:
                csv.DictWriter(f, fieldnames=ISCO_CSV_HEADERS).writerow(row)
        except OSError:
            fb_csv = os.path.join(FALLBACK_LOG_DIR, f"{STATION_ID}_isco_samples_{month_tag}.csv")
            ensure_csv_with_header(fb_csv, ISCO_CSV_HEADERS)
            with open(fb_csv, mode="a", newline="", encoding="utf-8") as f:
                csv.DictWriter(f, fieldnames=ISCO_CSV_HEADERS).writerow(row)

    def _set_error_state(self, ts: str, err_type: str, details: str) -> None:
        with self.lock:
            self.state["has_error"] = True
            self._save_state(self.state)
            self._refresh_led()
        log_error(ts, self.name, err_type, details)

    def poll_status(self, timestamp: str, timeout_sec: float = 8.0) -> tuple[int | None, int | None, str | None]:
        if not self.busy_lock.acquire(blocking=False):
            with self.lock:
                return 4, int(self.state["current_bottle"]), "BUSY_PUMPING"
        try:
            with TcpSerialBridge(host=self.ip, port=self.port, timeout=timeout_sec, connect_timeout=3.0) as conn:
                if not wake_isco_sampler(conn, self.name, max_attempts=5, quiet=True):
                    self._set_error_state(timestamp, "StatusPollNoWake", f"No wake from {self.name} ({self.ip}:{self.port})")
                    return None, None, None
                resp, raw_resp = send_isco_command(conn, "STS,1", use_checksum=True)
                sts_code = resp.get("STS") if isinstance(resp.get("STS"), int) else None
                with self.lock:
                    bottle_num = resp.get("BTL") if isinstance(resp.get("BTL"), int) else int(self.state["current_bottle"])
                    sor_raw = resp.get("SOR")
                    if sts_code is not None and (sor_raw is None or sor_raw == 0):
                        self.state["has_error"] = False
                    elif isinstance(sor_raw, int) and sor_raw > 0:
                        self.state["has_error"] = True
                    self._save_state(self.state)
                    self._refresh_led()
                return sts_code, bottle_num, raw_resp
        except (TimeoutError, OSError) as err:
            self._set_error_state(timestamp, "StatusPollFailed", f"STS,1 failed for {self.name}: {err}")
            return None, None, None
        finally:
            self.busy_lock.release()

    def trigger_sample(
        self,
        trigger_source: str = "BUTTON",
        volume_ml_override: int | None = None,
        composite_mode: bool = False,
        window_label: str = "",
        max_retries: int = 3,
        retry_delay_sec: int = 10,
        cycle_timeout_sec: float = 90.0,
    ) -> bool:
        if not self.busy_lock.acquire(blocking=False):
            return False
        try:
            with self.lock:
                if self.state["uncollected_bottles"] >= self.total_bottles:
                    self.state["has_error"] = True
                    self._save_state(self.state)
                    self._refresh_led()
                    log_error(datetime.now().strftime("%Y-%m-%d %H:%M:%S"), self.name, "RackFull", "Rack full")
                    return False
                target_bottle = int(self.state["current_bottle"])
                aliquot_num = int(self.state["aliquots_in_current_bottle"]) + 1
                current_vol = int(self.state["current_volume_ml"])
                req_vol = volume_ml_override if volume_ml_override is not None else self.sample_volume_ml
                if composite_mode:
                    rem = AS3_BOTTLE_USABLE_ML - current_vol
                    if rem < MIN_ALIQUOT_ML:
                        return False
                    req_vol = min(req_vol, rem)

            with open_sampler_transport(self.cfg) as (conn, transport_label):
                if isinstance(conn, TcpSerialBridge):
                    conn.timeout = cycle_timeout_sec
                for attempt in range(1, max_retries + 1):
                    attempt_ts = datetime.now().isoformat(timespec="seconds")
                    cmd = f"BTL,{target_bottle},SVO,{req_vol}"
                    try:
                        resp, raw_resp = send_isco_command(conn, cmd)
                    except TimeoutError:
                        if attempt < max_retries:
                            time.sleep(retry_delay_sec)
                        continue

                    sor_code = resp.get("SOR") if isinstance(resp.get("SOR"), int) else -1
                    desc, is_recoverable = SOR_CODES.get(sor_code, (f"Unknown SOR ({sor_code})", False))
                    is_success = sor_code == 0
                    actual_vol = resp.get("SVO", req_vol if is_success else 0)

                    with self.lock:
                        if is_success:
                            self.state["has_error"] = False
                            new_vol = current_vol + actual_vol
                            if composite_mode:
                                self.state["current_volume_ml"] = new_vol
                                if aliquot_num == 1:
                                    self.state["uncollected_bottles"] += 1
                            else:
                                if aliquot_num == 1:
                                    self.state["uncollected_bottles"] += 1
                                bottle_done = aliquot_num >= self.aliquots_per_bottle or new_vol >= self.bottle_capacity_ml
                                if bottle_done:
                                    self.state["current_bottle"] = (target_bottle % self.total_bottles) + 1
                                    self.state["aliquots_in_current_bottle"] = 0
                                    self.state["current_volume_ml"] = 0
                                else:
                                    self.state["aliquots_in_current_bottle"] = aliquot_num
                                    self.state["current_volume_ml"] = new_vol
                            uncollected_now = self.state["uncollected_bottles"]
                            self._save_state(self.state)
                            self._refresh_led()
                        else:
                            new_vol = current_vol
                            uncollected_now = self.state["uncollected_bottles"]

                    self._log_sample_csv({
                        "station_id": STATION_ID,
                        "sampler_id": self.id,
                        "sampler_name": self.name,
                        "timestamp": attempt_ts,
                        "trigger_source": trigger_source,
                        "bottle_num": resp.get("BTL", target_bottle),
                        "aliquot_num_in_bottle": aliquot_num,
                        "aliquots_per_bottle": self.aliquots_per_bottle,
                        "bottle_volume_after_ml": new_vol,
                        "requested_volume_ml": req_vol,
                        "actual_volume_ml": actual_vol,
                        "uncollected_bottles": uncollected_now,
                        "attempt": attempt,
                        "success": is_success,
                        "sor_code": sor_code,
                        "sor_description": desc,
                        "isco_id": resp.get("ID", ""),
                        "isco_time": resp.get("TI", ""),
                        "raw_response": raw_resp,
                    })

                    append_dict_csv(FLEET_SAMPLE_CSV, {
                        "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        "timestamp_local": datetime.now(LOCAL_TZ).isoformat(timespec="seconds"),
                        "sampler_id": self.id,
                        "color_code": self.color,
                        "bottle_window_utc": window_label,
                        "trigger_source": trigger_source,
                        "transport_used": transport_label,
                        "bottle_num": target_bottle,
                        "requested_ml": req_vol,
                        "actual_ml": actual_vol,
                        "sor_code": sor_code,
                        "sor_description": desc,
                        "raw_response": raw_resp,
                    })

                    if is_success:
                        return True
                    if not is_recoverable:
                        self._set_error_state(datetime.now().strftime("%Y-%m-%d %H:%M:%S"), f"SOR_{sor_code}", desc)
                        return False
                    if attempt < max_retries:
                        time.sleep(retry_delay_sec)

                self._set_error_state(datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "MaxRetriesExceeded", "All attempts failed")
                return False
        except Exception as err:
            self._set_error_state(datetime.now().strftime("%Y-%m-%d %H:%M:%S"), type(err).__name__, str(err))
            return False
        finally:
            self.busy_lock.release()

    def cleanup(self) -> None:
        if self.indicator:
            self.indicator.cleanup()


class FleetStateCoordinator:
    """Coordinates stage-rise hysteresis, AS#3 90-min UTC bottle windows, and AS#2 turbidity controller."""

    def __init__(self, samplers: dict[str, AutosamplerController], state_file: str = FLEET_STATE_FILE):
        self.samplers = samplers
        self.state_file = state_file
        self.fallback_state_file = os.path.join(FALLBACK_LOG_DIR, os.path.basename(state_file))
        self.lock = threading.RLock()

        # Reconcile primary vs. fallback state files by preferring whichever valid JSON is newer (mtime)
        primary_data = load_json_state(state_file)
        fallback_data = load_json_state(self.fallback_state_file)
        primary_valid = bool(primary_data and "AS3_fleet" in primary_data)
        fallback_valid = bool(fallback_data and "AS3_fleet" in fallback_data)

        loaded = None
        if primary_valid and fallback_valid:
            try:
                p_mtime = os.path.getmtime(state_file)
                f_mtime = os.path.getmtime(self.fallback_state_file)
                loaded = fallback_data if f_mtime > p_mtime else primary_data
            except OSError:
                loaded = primary_data
        elif primary_valid:
            loaded = primary_data
        elif fallback_valid:
            loaded = fallback_data

        if loaded:
            self.state = loaded
            self.as2_storm_ctrl = StormEventController.from_dict(self.state.get("AS2_turbidity_ctrl", {}))
            if fallback_valid and (not primary_valid or loaded is fallback_data):
                self.save()
        else:
            self.state = self._default_state()
            self.as2_storm_ctrl = StormEventController.from_dict(self.state.get("AS2_turbidity_ctrl", {}))
            self.save()

    def _default_state(self) -> dict:
        now_utc = datetime.now(timezone.utc)
        win_90_key, slot_15_key, _, _ = get_utc_slot_keys(now_utc)
        fresh = StormEventController()
        return {
            "in_storm": False,
            "storm_count": 0,
            "below_stop_since_epoch": None,
            "last_poll_epoch": None,
            "last_15m_eval_key": "",
            "last_base_12h_key": "",
            "last_event_15m_key": "",
            "AS2_turbidity_ctrl": fresh.to_dict(),
            "AS3_fleet": {
                "active_bottle_win_key": win_90_key,
                "active_time_slot_key": slot_15_key,
                "accumulated_cuft": 0.0,
                "interval_flow_samples": [],
                "advance_on_next_storm": False,
            },
        }

    def save(self) -> None:
        with self.lock:
            self.state["AS2_turbidity_ctrl"] = self.as2_storm_ctrl.to_dict()
            try:
                save_json_atomic(self.state_file, self.state)
            except OSError as err:
                print(
                    f"[STORAGE] WARNING: Could not save fleet state to {self.state_file} ({err}); "
                    f"falling back to {self.fallback_state_file}",
                    flush=True,
                )
                save_json_atomic(self.fallback_state_file, self.state)

    def reset_all(self) -> None:
        with self.lock:
            self.state = self._default_state()
            self.as2_storm_ctrl = StormEventController()
            for s in self.samplers.values():
                s.reset_bottle_counter(reset_bottle_number=True)
            self.save()

    def evaluate_stage_storm_state(self, stage_ft: float, now_epoch: float, dt_utc: datetime) -> bool:
        win_90_key, slot_15_key, _, _ = get_utc_slot_keys(dt_utc)
        with self.lock:
            as3_fleet = self.state["AS3_fleet"]
            as3_ctrl = self.samplers["AS3"]
            if not self.state.get("in_storm", False):
                if stage_ft >= STORM_START_STAGE_FT:
                    if as3_fleet.get("advance_on_next_storm") and as3_ctrl.state["current_volume_ml"] > 0:
                        with as3_ctrl.lock:
                            as3_ctrl.state["current_bottle"] = (as3_ctrl.state["current_bottle"] % TOTAL_BOTTLES) + 1
                            as3_ctrl.state["current_volume_ml"] = 0
                            as3_ctrl.state["aliquots_in_current_bottle"] = 0
                            as3_ctrl._save_state(as3_ctrl.state)
                        as3_fleet["advance_on_next_storm"] = False
                    self.state["in_storm"] = True
                    self.state["storm_count"] = self.state.get("storm_count", 0) + 1
                    self.state["below_stop_since_epoch"] = None
                    as3_fleet["active_bottle_win_key"] = win_90_key
                    as3_fleet["active_time_slot_key"] = slot_15_key
                    as3_fleet["accumulated_cuft"] = 0.0
                    as3_fleet["interval_flow_samples"] = []
                    self.save()
                return self.state["in_storm"]

            if stage_ft < STORM_STOP_STAGE_FT:
                below_since = self.state.get("below_stop_since_epoch")
                if below_since is None:
                    self.state["below_stop_since_epoch"] = now_epoch
                    self.save()
                elif (now_epoch - below_since) >= STORM_RECESSION_HOLD_SEC:
                    self.state["in_storm"] = False
                    self.state["below_stop_since_epoch"] = None
                    as3_fleet["accumulated_cuft"] = 0.0
                    as3_fleet["interval_flow_samples"] = []
                    if as3_ctrl.state["current_volume_ml"] > 0:
                        as3_fleet["advance_on_next_storm"] = True
                    self.save()
            elif self.state.get("below_stop_since_epoch") is not None:
                self.state["below_stop_since_epoch"] = None
                self.save()
            return self.state["in_storm"]

    def sync_as3_utc_bottle_window(self, dt_utc: datetime) -> None:
        win_90_key, _, _, _ = get_utc_slot_keys(dt_utc)
        with self.lock:
            as3_fleet = self.state["AS3_fleet"]
            as3_ctrl = self.samplers["AS3"]
            if not self.state.get("in_storm") or as3_ctrl.state["uncollected_bottles"] >= TOTAL_BOTTLES:
                return
            if win_90_key != as3_fleet.get("active_bottle_win_key"):
                as3_fleet["active_bottle_win_key"] = win_90_key
                with as3_ctrl.lock:
                    as3_ctrl.state["current_bottle"] = (as3_ctrl.state["current_bottle"] % TOTAL_BOTTLES) + 1
                    as3_ctrl.state["current_volume_ml"] = 0
                    as3_ctrl.state["aliquots_in_current_bottle"] = 0
                    as3_ctrl._save_state(as3_ctrl.state)
                self.save()


def poll_all_autosampler_statuses(samplers: list[AutosamplerController], timestamp: str) -> tuple[list[Any], str]:
    results: dict[str, tuple[int | None, int | None, str | None]] = {}

    def _worker(sampler: AutosamplerController):
        results[sampler.id] = sampler.poll_status(timestamp)

    threads = [threading.Thread(target=_worker, args=(s,), daemon=True) for s in samplers]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    flat_values: list[Any] = []
    summary_parts: list[str] = []
    for s in samplers:
        sts_code, btl_num, raw_sts = results.get(s.id, (None, None, None))
        flat_values.extend([sts_code, btl_num, raw_sts])
        summary_parts.append(f"{s.id}=STS:{sts_code}(Btl#{btl_num})" if sts_code is not None else f"{s.id}=ERR")
    return flat_values, ", ".join(summary_parts)


if __name__ == "__main__":
    now_str = time.strftime("%Y-%m-%d %H:%M:%S")
    test_samplers = [AutosamplerController(cfg, bind_gpio=False) for cfg in AUTOSAMPLER_CONFIGS]
    vals, summary = poll_all_autosampler_statuses(test_samplers, now_str)
    print("Summary:", summary, "\nValues:", vals)
