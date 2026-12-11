import csv
import os
import re
import time
from datetime import datetime

import serial
import serial.tools.list_ports

BAUD_RATE = 9600
TIMEOUT = 2
SENSOR_ADDRESS = "1"  # Confirmed from your output
INTERVAL_SECONDS = 300  # 5 minutes
CSV_FILE = "testing_scripts/log_files/cs655_soil_log.csv"


def find_liudr_adapter():
    """Automatically locate the LiuDr adapter (FTDI VID 0x0403)."""
    ports = serial.tools.list_ports.comports()
    for port in ports:
        if port.vid == 0x0403:
            return port.device
    return "/dev/ttyUSB0"


def send_sdi12_command(ser, command):
    """Send an SDI-12 command and read the <CR><LF> terminated response."""
    ser.reset_input_buffer()
    ser.write(command.encode("ascii"))
    return ser.readline().decode("ascii", errors="ignore").strip()


def init_csv(filepath):
    """Create the CSV file with headers if it does not already exist."""
    if not os.path.exists(filepath):
        with open(filepath, mode="w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["Timestamp", "VWC_m3_m3", "EC_dS_m", "Temp_C"])


def take_reading(ser):
    """Trigger a measurement on the CS655 and return parsed floats."""
    meas_resp = send_sdi12_command(ser, f"{SENSOR_ADDRESS}M!")
    wait_seconds = int(meas_resp[1:4]) if len(meas_resp) >= 5 else 2

    time.sleep(wait_seconds + 0.5)

    data_resp = send_sdi12_command(ser, f"{SENSOR_ADDRESS}D0!")
    if not data_resp.startswith(SENSOR_ADDRESS):
        return None

    payload = data_resp[1:]
    values = [float(x) for x in re.findall(r"[+-](?:\d+\.?\d*|\.\d+)", payload)]
    return values if len(values) >= 3 else None


def main():
    port = find_liudr_adapter()
    init_csv(CSV_FILE)
    print(f"Logging CS655 (Address {SENSOR_ADDRESS}) on {port} to {CSV_FILE}")
    print("Press Ctrl+C to stop.\n")

    try:
        with serial.Serial(port, BAUD_RATE, timeout=TIMEOUT) as ser:
            time.sleep(2.0)  # Wait for adapter initialization

            while True:
                loop_start = time.monotonic()
                timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

                values = take_reading(ser)
                if values:
                    vwc, ec, temp = values[0], values[1], values[2]
                    with open(CSV_FILE, mode="a", newline="") as f:
                        csv.writer(f).writerow([timestamp, vwc, ec, temp])

                    print(
                        f"[{timestamp}] VWC: {vwc:.4f} m³/m³ | "
                        f"EC: {ec:.4f} dS/m | Temp: {temp:.2f} °C"
                    )
                else:
                    print(f"[{timestamp}] Warning: Failed to read valid data.")

                # Sleep for the remainder of the 5-minute interval
                elapsed = time.monotonic() - loop_start
                sleep_time = max(0, INTERVAL_SECONDS - elapsed)
                time.sleep(sleep_time)

    except KeyboardInterrupt:
        print("\nLogging stopped by user.")
    except serial.SerialException as e:
        print(f"\nSerial error: {e}")


if __name__ == "__main__":
    main()
