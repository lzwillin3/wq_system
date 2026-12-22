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

import errno
import fcntl
import glob
import os
import re
import time

import serial
import serial.tools.list_ports

from config import (
    BAUD_RATE,
    CS451_ADDRESS,
    EXO2_ADDRESS,
    LIUDR_MODE,
    LIUDR_SERIAL_NUMBER,
    LIUDR_UART_PORT,
    STATION_ID,
    TIMEOUT,
)

USBDEVFS_RESET = 21780  # _IO('U', 20)


def reset_usb_serial_device(port_path: str) -> bool:
    """Issue a kernel USBDEVFS_RESET to the parent USB device of a ttyUSB port."""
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
    """Locate a LiuDr USB-to-SDI-12 adapter by persistent FTDI serial ID or FTDI VID 0x0403."""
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

    if ftdi_ports:
        return ftdi_ports[0].device

    return None


def find_liudr_uart_port(uart_port: str = LIUDR_UART_PORT) -> str | None:
    """Verify and return the configured UART device path for a LiuDr miniUART SDI-12 adapter."""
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
    """Send an SDI-12 command and read the <CR><LF> terminated response."""
    ser.reset_input_buffer()
    ser.write(command.encode("ascii"))
    return ser.readline().decode("ascii", errors="ignore").strip()


def parse_sdi12_values(response: str, expected_address: str) -> list[float]:
    """Extract signed floats from an SDI-12 D0!..D9! response string."""
    if not response.startswith(expected_address):
        return []
    payload = response[len(expected_address) :]
    return [float(x) for x in re.findall(r"[+-](?:\d+\.?\d*|\.\d+)", payload)]


def trigger_sdi12_measurement(
    ser: serial.Serial, address: str, cmd: str = "M!", default_wait: int = 2
) -> int | None:
    """Wake target sensor with a!, send aM! or aC!, and return expected parameter count."""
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
    """
    Read all 7 configured YSI EXO2 parameters using aM! (or fallback aC!) across D0!..D9!.
    Order: Temp_C, SpCond_uS_cm, pH, ODO_mg_L, Turbidity_FNU, fDOM_QSU, Battery_V.
    """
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

    return values[:7], None


def read_cs451(
    ser: serial.Serial, address: str = CS451_ADDRESS
) -> tuple[list[float] | None, str | None]:
    """Read 2 CS451 parameters (Level in feet, Water Temp in °C) using aM! across D0!..D2!."""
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

    return values[:2], None


def poll_sdi12_sensors(
    timestamp: str, include_exo2: bool = False
) -> dict:
    """
    Open the LiuDr adapter (with automatic USB Errno 5 reset/retry), poll CS451,
    and optionally poll YSI EXO2.
    """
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
                    f"[{timestamp}] [{STATION_ID}] Errno 5 on {port}; resetting USB device and retrying...",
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


if __name__ == "__main__":
    # Standalone CLI test: run `python3 sdi12_sensors.py` to test both sensors directly
    now_str = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"Testing SDI-12 sensors at {now_str}...")
    res = poll_sdi12_sensors(now_str, include_exo2=True)
    print("Result:", res)
