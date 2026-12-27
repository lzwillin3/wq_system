"""
lora_link.py - Shared LoRa wireless UART transport for WS_L01 <-> WQ_L01.

Fixes included in v2:
  - Strict CRC32 verification (rejects frames missing or failing 'crc32').
  - Leading RF noise recovery via text.find('{').
  - Half-duplex thread-safety: background WS_REQ responder yields while
    send_reading() is actively waiting for a WS_ACK frame.
  - Centralized EXCLUDED_LORA_SERIALS support (imports from config.py if present).
"""

import glob
import json
import os
import threading
import time
import zlib
from typing import Any, Callable

import serial

try:
    from config import EXCLUDED_LORA_SERIALS as _CONFIG_EXCLUDED
except ImportError:
    _CONFIG_EXCLUDED = ("D30GQN1R", "BG04FVDI")

DEFAULT_LORA_BAUD = int(os.getenv("LORA_BAUD_RATE", "9600"))
DEFAULT_LORA_PORT = os.getenv("LORA_PORT", "").strip()
DEFAULT_LORA_TIMEOUT = float(os.getenv("LORA_TIMEOUT_SEC", "2.0"))
DEFAULT_LORA_RETRIES = int(os.getenv("LORA_MAX_RETRIES", "3"))
DEFAULT_ACK_TIMEOUT = float(os.getenv("LORA_ACK_TIMEOUT_SEC", "5.0"))


def find_lora_serial_port(explicit_port: str | None = None) -> str | None:
    """Resolve the LoRa UART/USB serial port, skipping known SDI-12/ISCO serial IDs."""
    candidate = (explicit_port if explicit_port is not None else DEFAULT_LORA_PORT).strip()
    if candidate and os.path.exists(candidate):
        return candidate

    by_id = sorted(glob.glob("/dev/serial/by-id/*"))
    for path in by_id:
        if any(excl in path for excl in _CONFIG_EXCLUDED):
            continue
        if any(tag in path.lower() for tag in ("lora", "cp210", "ch340", "ch341", "pl2303")):
            return path

    for fallback in ("/dev/ttyAMA1", "/dev/ttyAMA2", "/dev/ttyUSB0", "/dev/serial0"):
        if os.path.exists(fallback):
            return fallback

    return None


def compute_payload_crc32(payload: dict[str, Any]) -> str:
    """Compute a deterministic CRC32 hex digest for a dict excluding any existing 'crc32' key."""
    body = {k: v for k, v in payload.items() if k != "crc32"}
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return f"{zlib.crc32(canonical) & 0xFFFFFFFF:08X}"


def encode_frame(payload: dict[str, Any]) -> bytes:
    """Attach CRC32 and encode as a newline-terminated compact JSON frame."""
    frame = dict(payload)
    frame["crc32"] = compute_payload_crc32(frame)
    return (json.dumps(frame, separators=(",", ":")) + "\n").encode("utf-8")


def decode_frame(raw_line: bytes | str) -> dict[str, Any] | None:
    """Decode and strictly CRC32-verify a received LoRa JSON frame, tolerating leading RF noise."""
    try:
        text = (
            raw_line.decode("utf-8", errors="ignore").strip()
            if isinstance(raw_line, bytes)
            else raw_line.strip()
        )
        start_idx = text.find("{")
        if start_idx == -1:
            return None
        frame = json.loads(text[start_idx:])
        if not isinstance(frame, dict):
            return None
        received_crc = frame.get("crc32")
        if not received_crc or received_crc != compute_payload_crc32(frame):
            return None
        return frame
    except (json.JSONDecodeError, ValueError, TypeError):
        return None


class LoRaTransceiver:
    """Thread-safe transparent serial LoRa transceiver wrapper."""

    def __init__(
        self,
        port: str | None = None,
        baud_rate: int = DEFAULT_LORA_BAUD,
        timeout: float = DEFAULT_LORA_TIMEOUT,
    ):
        self.explicit_port = port
        self.baud_rate = baud_rate
        self.timeout = timeout
        self._lock = threading.Lock()
        self._ser: serial.Serial | None = None
        self.active_port: str | None = None

    def open(self) -> bool:
        with self._lock:
            if self._ser and self._ser.is_open:
                return True
            port = find_lora_serial_port(self.explicit_port)
            if not port:
                return False
            self._ser = serial.Serial(port, baudrate=self.baud_rate, timeout=self.timeout)
            self.active_port = port
            time.sleep(0.2)
            self._ser.reset_input_buffer()
            return True

    def close(self) -> None:
        with self._lock:
            if self._ser:
                try:
                    self._ser.close()
                except OSError:
                    pass
                self._ser = None
                self.active_port = None

    def send_frame(self, payload: dict[str, Any]) -> bool:
        if not self.open():
            return False
        raw = encode_frame(payload)
        with self._lock:
            if not self._ser:
                return False
            self._ser.write(raw)
            self._ser.flush()
            return True

    def read_frame(self, timeout_sec: float | None = None) -> dict[str, Any] | None:
        if not self.open():
            return None
        wait = self.timeout if timeout_sec is None else timeout_sec
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            with self._lock:
                if not self._ser:
                    return None
                prev_timeout = self._ser.timeout
                self._ser.timeout = max(0.1, min(0.5, deadline - time.monotonic()))
                try:
                    line = self._ser.readline()
                finally:
                    self._ser.timeout = prev_timeout
            if line:
                frame = decode_frame(line)
                if frame is not None:
                    return frame
        return None


class LoRaWeatherSender:
    """Runs on the WS_L01 Raspberry Pi to transmit readings to WQ_L01 over LoRa with ACK retries."""

    def __init__(
        self,
        station_id: str,
        port: str | None = None,
        baud_rate: int = DEFAULT_LORA_BAUD,
        max_retries: int = DEFAULT_LORA_RETRIES,
        ack_timeout_sec: float = DEFAULT_ACK_TIMEOUT,
    ):
        self.station_id = station_id
        self.max_retries = max_retries
        self.ack_timeout_sec = ack_timeout_sec
        self.radio = LoRaTransceiver(port=port, baud_rate=baud_rate)
        self._last_payload: dict[str, Any] | None = None
        self._tx_busy = threading.Event()
        self._stop_event = threading.Event()
        self._listener_thread: threading.Thread | None = None

    def send_reading(
        self,
        timestamp: str,
        cs655_vals: list[float] | None,
        climavue_vals: list[float] | None,
    ) -> bool:
        """Send one WS_L01 reading to WQ_L01 and wait for an ACK (pauses background responder)."""
        payload: dict[str, Any] = {
            "type": "WS_DATA",
            "station_id": self.station_id,
            "timestamp": timestamp,
            "cs655": cs655_vals,
            "climavue": climavue_vals,
        }
        self._last_payload = payload
        self._tx_busy.set()
        try:
            for attempt in range(1, self.max_retries + 1):
                if not self.radio.send_frame(payload):
                    time.sleep(1.0)
                    continue
                ack = self.radio.read_frame(timeout_sec=self.ack_timeout_sec)
                if (
                    ack
                    and ack.get("type") == "WS_ACK"
                    and ack.get("timestamp") == timestamp
                    and ack.get("status") == "OK"
                ):
                    print(
                        f"[{timestamp}] [{self.station_id}] LoRa TX OK -> WQ_L01 "
                        f"(port={self.radio.active_port}, attempt {attempt})",
                        flush=True,
                    )
                    return True
                print(
                    f"[{timestamp}] [{self.station_id}] LoRa ACK timeout "
                    f"(attempt {attempt}/{self.max_retries}); retrying...",
                    flush=True,
                )
                time.sleep(1.0)
            return False
        finally:
            self._tx_busy.clear()

    def start_request_responder(self) -> None:
        """Background thread: reply with latest cached reading on WS_REQ, yielding during TX."""
        if self._listener_thread and self._listener_thread.is_alive():
            return

        def _loop() -> None:
            while not self._stop_event.is_set():
                if self._tx_busy.is_set():
                    time.sleep(0.2)
                    continue
                frame = self.radio.read_frame(timeout_sec=0.5)
                if frame and frame.get("type") == "WS_REQ" and self._last_payload:
                    self.radio.send_frame(self._last_payload)

        self._listener_thread = threading.Thread(target=_loop, daemon=True)
        self._listener_thread.start()

    def close(self) -> None:
        self._stop_event.set()
        self.radio.close()


class LoRaWeatherReceiver:
    """Runs on the WQ_L01 Raspberry Pi to receive WS_L01 weather data every 5 minutes via LoRa."""

    def __init__(
        self,
        local_station_id: str,
        on_reading: Callable[[dict[str, Any]], None] | None = None,
        port: str | None = None,
        baud_rate: int = DEFAULT_LORA_BAUD,
    ):
        self.local_station_id = local_station_id
        self.on_reading = on_reading
        self.radio = LoRaTransceiver(port=port, baud_rate=baud_rate)
        self._lock = threading.Lock()
        self.latest_reading: dict[str, Any] | None = None
        self.last_rx_epoch: float | None = None

    def poll_for_reading(self, target_timestamp: str, timeout_sec: float = 45.0) -> dict[str, Any] | None:
        """
        Listen for an incoming WS_DATA packet from WS_L01 (and send WS_REQ if none arrives quickly).
        Sends WS_ACK on valid CRC32 receipt and invokes on_reading callback.
        """
        if not self.radio.open():
            return None

        deadline = time.monotonic() + timeout_sec
        sent_req = False

        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            frame = self.radio.read_frame(timeout_sec=min(remaining, 3.0))
            if frame and frame.get("type") == "WS_DATA":
                rx_ts = str(frame.get("timestamp", target_timestamp))
                self.radio.send_frame(
                    {
                        "type": "WS_ACK",
                        "station_id": frame.get("station_id", "WS_L01"),
                        "timestamp": rx_ts,
                        "status": "OK",
                    }
                )
                with self._lock:
                    self.latest_reading = frame
                    self.last_rx_epoch = time.time()
                if self.on_reading:
                    self.on_reading(frame)
                return frame

            if not sent_req and (deadline - time.monotonic()) < (timeout_sec * 0.6):
                self.radio.send_frame(
                    {
                        "type": "WS_REQ",
                        "requester": self.local_station_id,
                        "timestamp": target_timestamp,
                    }
                )
                sent_req = True

        return None

    def close(self) -> None:
        self.radio.close()
