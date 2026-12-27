# Wiring Reference:
# YSI EXO2 (with EXO DCP Signal Output Adapter 2.0 / SDI-12 Module):
#   Blue wire (SDI-12 Data)        -- SDI-12 Data -> LiuDr S
#   Red wire (12V Power)           -- 12V Power   -> 14.3V external supply +
#   Black wire (Ground)            -- Ground      -> Shared ground (-)
#
# Campbell Scientific CS451 Pressure Transducer (Configured for Feet):
#   White wire (SDI-12 Data)       -- SDI-12 Data -> LiuDr S
#   Red wire (12V Power)           -- 12V Power   -> 14.3V external supply +
#   Black+Blue+Yellow+Clear (Gnd)  -- Ground      -> Shared ground (-)

import csv
import errno
import fcntl
import glob
import math
import os
import re
import socket
import struct
import time
from bisect import bisect_right

import serial
import serial.tools.list_ports
from config import (
    BAUD_RATE,
    BUBBLER_LEVEL_REG_ADDR,
    BUBBLER_MODBUS_HOST,
    BUBBLER_MODBUS_PORT,
    BUBBLER_MODBUS_TIMEOUT,
    BUBBLER_MODBUS_UNIT_ID,
    BUBBLER_SDI12_ADDR,
    BUBBLER_SDI12_FALLBACK,
    BUBBLER_SDI12_PORT,
    BUBBLER_WORD_SWAP,
    CS451_ADDRESS,
    DESIGN_FLOW_CFS,
    EXO2_ADDRESS,
    HACH_MODBUS_HOST,
    HACH_MODBUS_PORT,
    HACH_MODBUS_TIMEOUT,
    HACH_NITRATAX_REG_ADDR,
    HACH_NITRATAX_UNIT_ID,
    HACH_SOLITAX_REG_ADDR,
    HACH_SOLITAX_SS_REG_ADDR,
    HACH_SOLITAX_UNIT_ID,
    HACH_WORD_SWAP,
    LIUDR_MODE,
    LIUDR_SERIAL_NUMBER,
    LIUDR_UART_PORT,
    MAX_ALIQUOT_ML,
    MIN_ALIQUOT_ML,
    MIN_STAGE_FT,
    STATION_ID,
    TIMEOUT,
)

USBDEVFS_RESET = 21780

# Common SDI-12 error/sentinel values to filter out
_SENTINEL_VALUES = {-9999.0, -999.0, 9999.0, 99999.0}


def _is_valid_sensor_value(val: float, low: float, high: float) -> bool:
    """Return True if val is finite, not a known sentinel, and within [low, high]."""
    if not math.isfinite(val):
        return False
    if val in _SENTINEL_VALUES:
        return False
    return low <= val <= high


def reset_usb_serial_device(port_path: str) -> bool:
    try:
        real_tty = os.path.basename(os.path.realpath(port_path))
        sys_usb_path = os.path.realpath(f"/sys/class/tty/{real_tty}/device/../..")
        busnum_file = os.path.join(sys_usb_path, "busnum")
        devnum_file = os.path.join(sys_usb_path, "devnum")
        if not (os.path.exists(busnum_file) and os.path.exists(devnum_file)):
            return False
        with open(busnum_file) as f:
            busnum = int(f.read().strip())
        with open(devnum_file) as f:
            devnum = int(f.read().strip())
        usb_dev_node = f"/dev/bus/usb/{busnum:03d}/{devnum:03d}"
        with open(usb_dev_node, "wb") as usb_fd:
            fcntl.ioctl(usb_fd, USBDEVFS_RESET, 0)
        return True
    except OSError:
        return False


def find_liudr_usb_port(serial_number: str | None = LIUDR_SERIAL_NUMBER) -> str | None:
    if serial_number:
        by_id_matches = glob.glob(f"/dev/serial/by-id/*{serial_number}*")
        if by_id_matches:
            return by_id_matches[0]
    ftdi_ports = [p for p in serial.tools.list_ports.comports() if p.vid == 0x0403]
    if serial_number:
        for port in ftdi_ports:
            if port.serial_number == serial_number:
                return port.device
        return None
    return ftdi_ports[0].device if ftdi_ports else None


def find_liudr_uart_port(uart_port: str = LIUDR_UART_PORT) -> str | None:
    if uart_port and os.path.exists(uart_port):
        return uart_port
    for candidate in ("/dev/serial0", "/dev/ttyAMA0", "/dev/ttyS0"):
        if os.path.exists(candidate):
            return candidate
    return None


def resolve_liudr_adapter() -> tuple[str | None, str]:
    """
    Resolve the active serial port and adapter kind based on LIUDR_MODE:
      - 'usb'  : FTDI USB adapter only (requires ~2.5s settle after DTR open)
      - 'uart' : Hardware/TTL UART miniUART module only (requires ~0.2s settle)
      - 'auto' : Try USB FTDI adapter first; fall back to UART device if no USB adapter is found
    """
    mode = LIUDR_MODE if LIUDR_MODE in ("usb", "uart", "auto") else "auto"
    if mode in ("usb", "auto"):
        usb_port = find_liudr_usb_port(LIUDR_SERIAL_NUMBER or None)
        if usb_port:
            return usb_port, "usb"
        if mode == "usb":
            return None, "usb"
    if mode in ("uart", "auto"):
        uart_port = find_liudr_uart_port(LIUDR_UART_PORT)
        if uart_port:
            return uart_port, "uart"
    return None, mode


def send_sdi12_command(ser: serial.Serial, command: str) -> str:
    ser.reset_input_buffer()
    ser.write(command.encode("ascii"))
    return ser.readline().decode("ascii", errors="ignore").strip()


def parse_sdi12_values(response: str, expected_address: str) -> list[float]:
    if not response.startswith(expected_address):
        return []
    payload = response[len(expected_address) :]
    return [float(x) for x in re.findall(r"[+-](?:\d+\.?\d*|\.\d+)", payload)]


def trigger_sdi12_measurement(
    ser: serial.Serial, address: str, cmd: str = "M!", default_wait: int = 2
) -> int | None:
    send_sdi12_command(ser, f"{address}!")
    time.sleep(0.3)
    full_cmd = f"{address}{cmd}"
    resp = send_sdi12_command(ser, full_cmd)
    if not resp.startswith(address):
        time.sleep(0.5)
        send_sdi12_command(ser, f"{address}!")
        time.sleep(0.3)
        resp = send_sdi12_command(ser, full_cmd)
    if not resp.startswith(address):
        return None
    wait_seconds = (
        int(resp[1:4]) if len(resp) >= 4 and resp[1:4].isdigit() else default_wait
    )
    expected_count = int(resp[4:]) if len(resp) >= 5 and resp[4:].isdigit() else 0
    time.sleep(wait_seconds + 0.5)
    return expected_count


def read_exo2(
    ser: serial.Serial, address: str = EXO2_ADDRESS
) -> tuple[list[float] | None, str | None]:
    expected = trigger_sdi12_measurement(ser, address, cmd="M!", default_wait=2)
    if expected is None:
        expected = trigger_sdi12_measurement(ser, address, cmd="C!", default_wait=2)
    if expected is None:
        return None, f"No response to {address}M! or {address}C! measurement command"
    target_count = expected if expected > 0 else 7
    values: list[float] = []
    last_raw = ""
    for d_idx in range(10):
        if len(values) >= target_count:
            break
        chunk: list[float] = []
        for _ in range(3):
            last_raw = send_sdi12_command(ser, f"{address}D{d_idx}!")
            chunk = parse_sdi12_values(last_raw, address)
            if chunk:
                break
            time.sleep(0.4)
        if not chunk:
            break
        values.extend(chunk)
    if len(values) < 7:
        return (
            None,
            f"Incomplete EXO2 payload ({len(values)}/7 values); last response: {last_raw!r}",
        )

    # Sentinel & physical sanity filter (Temp, SpCond, pH, ODO, Turb, fDOM, Batt)
    bounds = [
        (-10.0, 60.0),  # Temp C
        (0.0, 200000.0),  # SpCond uS/cm
        (0.0, 14.0),  # pH
        (-2.0, 50.0),  # ODO mg/L
        (-10.0, 50000.0),  # Turbidity FNU
        (-10.0, 10000.0),  # fDOM QSU
        (0.0, 30.0),  # Battery V
    ]
    cleaned: list[float] = []
    bad_fields: list[str] = []
    for idx, (val, (lo, hi)) in enumerate(zip(values[:7], bounds)):
        if _is_valid_sensor_value(val, lo, hi):
            cleaned.append(val)
        else:
            bad_fields.append(f"idx{idx}={val}")
            cleaned.append(float("nan"))
    if bad_fields:
        return (
            [None if math.isnan(v) else v for v in cleaned],  # type: ignore[misc]
            f"EXO2 sentinel/out-of-range filtered: {', '.join(bad_fields)}",
        )
    return cleaned, None


def read_cs451(
    ser: serial.Serial, address: str = CS451_ADDRESS
) -> tuple[list[float] | None, str | None]:
    expected = trigger_sdi12_measurement(ser, address, cmd="M!", default_wait=2)
    if expected is None:
        return None, f"No response to {address}M! measurement command"
    target_count = expected if expected > 0 else 2
    values: list[float] = []
    last_raw = ""
    for d_idx in range(3):
        if len(values) >= target_count:
            break
        chunk: list[float] = []
        for _ in range(3):
            last_raw = send_sdi12_command(ser, f"{address}D{d_idx}!")
            chunk = parse_sdi12_values(last_raw, address)
            if chunk:
                break
            time.sleep(0.3)
        if not chunk:
            break
        values.extend(chunk)
    if len(values) < 2:
        return (
            None,
            f"Incomplete CS451 payload ({len(values)}/2 values); last response: {last_raw!r}",
        )

    level_ft, water_temp_c = values[0], values[1]
    if not _is_valid_sensor_value(level_ft, -5.0, 100.0):
        return None, f"Invalid CS451 level sentinel/out-of-range: {level_ft}"
    if not _is_valid_sensor_value(water_temp_c, -10.0, 60.0):
        return None, f"Invalid CS451 water temp sentinel/out-of-range: {water_temp_c}"
    return [level_ft, water_temp_c], None


def poll_sdi12_sensors(timestamp: str, include_exo2: bool = False) -> dict:
    port, adapter_kind = resolve_liudr_adapter()
    if not port:
        return {
            "adapter_found": False,
            "port": None,
            "adapter_kind": adapter_kind,
            "cs451_vals": None,
            "cs451_err": None,
            "exo2_vals": None,
            "exo2_err": None,
        }

    cs451_vals = None
    cs451_err = None
    exo2_vals = None
    exo2_err = None

    for attempt in range(2):
        try:
            with serial.Serial(port, BAUD_RATE, timeout=TIMEOUT) as ser:
                time.sleep(2.5 if adapter_kind == "usb" else 0.2)
                ser.reset_input_buffer()
                cs451_vals, cs451_err = read_cs451(ser, CS451_ADDRESS)
                if include_exo2:
                    time.sleep(0.2)
                    exo2_vals, exo2_err = read_exo2(ser, EXO2_ADDRESS)
            break
        except (serial.SerialException, OSError) as ser_err:
            err_msg = str(ser_err)
            is_eio = (
                getattr(ser_err, "errno", None) == errno.EIO
                or "[Errno 5]" in err_msg
                or "Input/output error" in err_msg
            )
            if attempt == 0 and is_eio and adapter_kind == "usb":
                print(
                    f"[{timestamp}] [{STATION_ID}] Errno 5 on {port}; resetting USB device...",
                    flush=True,
                )
                reset_usb_serial_device(port)
                time.sleep(2.5)
                port, adapter_kind = resolve_liudr_adapter()
                if not port:
                    raise
            else:
                raise

    return {
        "adapter_found": True,
        "port": port,
        "adapter_kind": adapter_kind,
        "cs451_vals": cs451_vals,
        "cs451_err": cs451_err,
        "exo2_vals": exo2_vals,
        "exo2_err": exo2_err,
    }


# --- Modbus TCP Clients (YSI Amazon Bubbler & Hach SC4500) ---
class ModbusTcpClient:
    def __init__(
        self, host: str, port: int = 502, unit_id: int = 1, timeout: float = 5.0
    ):
        self.host = host
        self.port = port
        self.unit_id = unit_id
        self.timeout = timeout
        self._tx_id = 0

    def _recv_exact(self, sock: socket.socket, n_bytes: int) -> bytes:
        buf = bytearray()
        while len(buf) < n_bytes:
            chunk = sock.recv(n_bytes - len(buf))
            if not chunk:
                raise ConnectionError(
                    f"Modbus TCP peer {self.host}:{self.port} closed connection"
                )
            buf.extend(chunk)
        return bytes(buf)

    def read_holding_registers(
        self, start_addr: int, count: int, unit_id: int | None = None
    ) -> list[int]:
        uid = self.unit_id if unit_id is None else unit_id
        self._tx_id = (self._tx_id + 1) & 0xFFFF
        request = struct.pack(
            ">HHHBBHH", self._tx_id, 0, 6, uid, 0x03, start_addr, count
        )
        with socket.create_connection(
            (self.host, self.port), timeout=self.timeout
        ) as sock:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.settimeout(self.timeout)
            sock.sendall(request)
            mbap = self._recv_exact(sock, 7)
            rx_tx_id, proto_id, pdu_len, _ = struct.unpack(">HHHB", mbap)
            if rx_tx_id != self._tx_id or proto_id != 0:
                raise RuntimeError(
                    f"Invalid Modbus TCP header (tx={rx_tx_id}, proto={proto_id})"
                )
            pdu = self._recv_exact(sock, pdu_len - 1)
            func_code = pdu[0]
            if func_code & 0x80:
                exc_code = pdu[1] if len(pdu) > 1 else -1
                raise RuntimeError(
                    f"Modbus exception from {self.host} (Unit {uid}): FC=0x{func_code:02X}, Code={exc_code}"
                )
            byte_count = pdu[1]
            expected_bytes = count * 2
            if byte_count != expected_bytes or len(pdu) < 2 + expected_bytes:
                raise RuntimeError(f"Unexpected Modbus byte count {byte_count}")
            return list(struct.unpack(f">{count}H", pdu[2 : 2 + expected_bytes]))

    def read_float32(
        self, start_addr: int, unit_id: int | None = None, word_swap: bool = False
    ) -> float:
        hi_word, lo_word = self.read_holding_registers(start_addr, 2, unit_id=unit_id)
        raw_bytes = (
            struct.pack(">HH", lo_word, hi_word)
            if word_swap
            else struct.pack(">HH", hi_word, lo_word)
        )
        return struct.unpack(">f", raw_bytes)[0]


def read_bubbler_sdi12_stage(port: str, addr: str = "0") -> float:
    with serial.Serial(
        port, baudrate=1200, bytesize=7, parity="E", stopbits=1, timeout=2.0
    ) as ser:
        ser.reset_input_buffer()
        ser.write(f"{addr}M!\r\n".encode("ascii"))
        ser.flush()
        ack = ser.readline().decode("ascii", errors="replace").strip()
        match = re.match(rf"^{re.escape(addr)}(\d{{3}})(\d+)", ack)
        if not match:
            raise RuntimeError(f"Unexpected SDI-12 M! response: '{ack}'")
        wait_sec = int(match.group(1))
        if wait_sec > 0:
            time.sleep(wait_sec + 0.2)
        ser.reset_input_buffer()
        ser.write(f"{addr}D0!\r\n".encode("ascii"))
        ser.flush()
        data_resp = ser.readline().decode("ascii", errors="replace").strip()
        values = re.findall(r"[+-]\d*\.?\d+", data_resp[len(addr) :])
        if not values:
            raise RuntimeError(f"No numeric stage in D0! response: '{data_resp}'")
        return float(values[0])


def read_amazon_bubbler_stage(modbus_client: ModbusTcpClient) -> tuple[float, str]:
    try:
        stage_ft = modbus_client.read_float32(
            BUBBLER_LEVEL_REG_ADDR, word_swap=BUBBLER_WORD_SWAP
        )
        if not _is_valid_sensor_value(stage_ft, -5.0, 100.0):
            raise ValueError(f"Out-of-range Modbus float32 stage value: {stage_ft}")
        return stage_ft, f"MODBUS_TCP({BUBBLER_MODBUS_HOST}:{BUBBLER_MODBUS_PORT})"
    except Exception:
        if not BUBBLER_SDI12_FALLBACK:
            raise
        stage_ft = read_bubbler_sdi12_stage(BUBBLER_SDI12_PORT, BUBBLER_SDI12_ADDR)
        return stage_ft, f"SDI12_USB({os.path.basename(BUBBLER_SDI12_PORT)})"


def read_hach_sc4500_sensors(hach_client: ModbusTcpClient) -> dict:
    readings = {
        "nitratax_val": None,
        "solitax_val": None,
        "solitax_ss_val": None,
        "hach_status": "OK",
    }
    errors = []

    try:
        no3_val = hach_client.read_float32(
            HACH_NITRATAX_REG_ADDR,
            unit_id=HACH_NITRATAX_UNIT_ID,
            word_swap=HACH_WORD_SWAP,
        )
        if _is_valid_sensor_value(no3_val, -10.0, 10000.0):
            readings["nitratax_val"] = round(no3_val, 4)
        else:
            errors.append(f"Nitratax_out_of_range({no3_val})")
    except Exception as e:
        errors.append(f"Nitratax_err({e})")

    try:
        turb_val = hach_client.read_float32(
            HACH_SOLITAX_REG_ADDR,
            unit_id=HACH_SOLITAX_UNIT_ID,
            word_swap=HACH_WORD_SWAP,
        )
        if _is_valid_sensor_value(turb_val, -10.0, 50000.0):
            readings["solitax_val"] = round(turb_val, 4)
        else:
            errors.append(f"Solitax_out_of_range({turb_val})")
        try:
            ss_val = hach_client.read_float32(
                HACH_SOLITAX_SS_REG_ADDR,
                unit_id=HACH_SOLITAX_UNIT_ID,
                word_swap=HACH_WORD_SWAP,
            )
            if _is_valid_sensor_value(ss_val, -10.0, 100000.0):
                readings["solitax_ss_val"] = round(ss_val, 4)
        except Exception:
            pass
    except Exception as e:
        errors.append(f"Solitax_err({e})")

    if errors:
        readings["hach_status"] = "; ".join(errors)
    return readings


def load_rating_table(csv_path: str) -> tuple[list[float], list[float]]:
    stages, flows = [], []
    with open(csv_path, mode="r", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            stages.append(float(row["Stage_ft"]))
            flows.append(float(row["Discharge_cfs"]))
    return stages, flows


def interpolate_discharge(
    stage_ft: float, stages: list[float], flows: list[float]
) -> float:
    if not stages or stage_ft < MIN_STAGE_FT or stage_ft <= stages[0]:
        return 0.0
    if len(stages) < 2 or stage_ft >= stages[-1]:
        if len(stages) < 2:
            return flows[-1]
        slope = (flows[-1] - flows[-2]) / (stages[-1] - stages[-2])
        return flows[-1] + slope * (stage_ft - stages[-1])
    idx = bisect_right(stages, stage_ft) - 1
    s0, s1 = stages[idx], stages[idx + 1]
    q0, q1 = flows[idx], flows[idx + 1]
    return q0 + (stage_ft - s0) * (q1 - q0) / (s1 - s0)


def compute_flow_weighted_aliquot_ml(mean_flow_cfs: float) -> int:
    raw_ml = (mean_flow_cfs / DESIGN_FLOW_CFS) * MAX_ALIQUOT_ML
    return int(round(max(MIN_ALIQUOT_ML, min(MAX_ALIQUOT_ML, raw_ml))))


def make_bubbler_client() -> ModbusTcpClient:
    return ModbusTcpClient(
        host=BUBBLER_MODBUS_HOST,
        port=BUBBLER_MODBUS_PORT,
        unit_id=BUBBLER_MODBUS_UNIT_ID,
        timeout=BUBBLER_MODBUS_TIMEOUT,
    )


def make_hach_client() -> ModbusTcpClient:
    return ModbusTcpClient(
        host=HACH_MODBUS_HOST,
        port=HACH_MODBUS_PORT,
        unit_id=HACH_NITRATAX_UNIT_ID,
        timeout=HACH_MODBUS_TIMEOUT,
    )


if __name__ == "__main__":
    now_str = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"Testing SDI-12 sensors at {now_str}...")
    print("Result:", poll_sdi12_sensors(now_str, include_exo2=True))
