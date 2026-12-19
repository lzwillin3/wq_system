import csv
import importlib
import os
import re
import time
from datetime import datetime

serial = importlib.import_module("serial")
list_ports = importlib.import_module("serial.tools.list_ports")

#PORT = "/dev/ttyUSB0"
BAUD = 9600
INTERVAL_SEC = 300  # 5 minutes
CSV_FILE = "testing_scripts/log_files/exo2_data.csv"

# Match these labels to the order of parameters configured on your EXO2.
# (Update to ["Temp_C", "SpCond_uScm", "Cond_uScm", "TDS_mgL", "Salinity_psu", "ODO_pct", "ODO_mgL", "Batt_V"]
# if you ran 'para 1 4 5 7 12 211 212 230')
PARAM_HEADERS = [
    "Temp_F",
    "Temp_C",
    "Cond_uScm",
    "Salinity_psu",
    "Sonde_Date",
    "Sonde_Time",
    "ODO_pct",
]

def find_liudr_adapter():
    """Automatically locate the LiuDr adapter (FTDI VID 0x0403)."""
    ports = list_ports.comports()
    for port in ports:
        if port.vid == 0x0403:
            return port.device
    return "/dev/ttyUSB0"

def send_sdi12(ser, cmd, wait_sec=0.6):
    ser.reset_input_buffer()
    ser.write(cmd.encode("ascii"))
    time.sleep(wait_sec)
    lines = []
    while ser.in_waiting:
        line = ser.readline().decode("ascii", errors="ignore").strip()
        if line:
            lines.append(line)
    return lines


def discover_address(ser):
    resp = send_sdi12(ser, "?!", wait_sec=0.8)
    if resp and len(resp[0]) == 1:
        return resp[0]
    for addr in "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz":
        resp = send_sdi12(ser, f"{addr}!", wait_sec=0.2)
        if resp and resp[0] == addr:
            return addr
    return None


def poll_exo2(ser, addr):
    # Wake sonde if asleep, then start concurrent measurement 'aC!'
    send_sdi12(ser, f"{addr}!", wait_sec=0.5)
    resp = send_sdi12(ser, f"{addr}C!", wait_sec=0.8)

    if not resp or len(resp[0]) < 5:
        raise RuntimeError(f"Unexpected C! response: {resp}")

    wait_time = int(resp[0][1:4])
    count_str = resp[0][4:]
    num_params = int(count_str) if count_str.isdigit() else 99

    time.sleep(wait_time + 2)

    values = []
    for d_cmd in range(10):
        if len(values) >= num_params:
            break
        data_resp = send_sdi12(ser, f"{addr}D{d_cmd}!", wait_sec=0.6)
        if not data_resp or len(data_resp[0]) <= 1:
            break
        for line in data_resp:
            parsed = re.findall(r"[+-]\d+(?:\.\d+)?", line[1:])
            values.extend([float(v) for v in parsed])

    if not values:
        raise RuntimeError("No values parsed from D0! buffers.")
    return values


def ensure_csv_header(filepath, num_cols):
    os.makedirs(os.path.dirname(filepath), exist_ok=True)
    if not os.path.exists(filepath) or os.path.getsize(filepath) == 0:
        headers = PARAM_HEADERS[:num_cols]
        if len(headers) < num_cols:
            headers += [f"Param_{i + 1}" for i in range(len(headers), num_cols)]
        with open(filepath, "w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["timestamp_local"] + headers)


def main():
    print(f"Starting EXO2 5-minute logger -> {CSV_FILE}")
    while True:
        cycle_start = time.monotonic()
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        PORT = find_liudr_adapter()
        try:
            with serial.Serial(PORT, BAUD, timeout=1) as ser:
                time.sleep(2)  # Allow LiuDr adapter to initialize
                addr = discover_address(ser)
                if not addr:
                    raise RuntimeError("No SDI-12 address discovered.")

                # Up to 2 attempts per 5-minute cycle in case of wake-up delay
                values = None
                for attempt in range(2):
                    try:
                        values = poll_exo2(ser, addr)
                        break
                    except (RuntimeError, ValueError, serial.SerialException):
                        if attempt == 0:
                            time.sleep(3)
                        else:
                            raise

                if values is None:
                    raise RuntimeError("No EXO2 values received after polling attempts.")

                ensure_csv_header(CSV_FILE, len(values))
                with open(CSV_FILE, "a", newline="") as f:
                    writer = csv.writer(f)
                    writer.writerow([timestamp] + values)
                    f.flush()

                print(f"[{timestamp}] Logged {len(values)} values: {values}")

        except (RuntimeError, ValueError, serial.SerialException, OSError, csv.Error) as exc:
            print(f"[{timestamp}] ERROR: {exc}")

        # Sleep until the next exact 5-minute mark
        elapsed = time.monotonic() - cycle_start
        sleep_time = max(1.0, INTERVAL_SEC - elapsed)
        time.sleep(sleep_time)


if __name__ == "__main__":
    main()
