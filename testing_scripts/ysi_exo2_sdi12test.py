import re
import time

import serial
import serial.tools.list_ports

#PORT = "/dev/ttyUSB0"
BAUD = 9600
SONDE_ADDR = "0"  # Match the SDI-12 address set in KOR software

def find_liudr_adapter():
    """Automatically locate the LiuDr adapter (FTDI VID 0x0403)."""
    ports = serial.tools.list_ports.comports()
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
    # First try the standard SDI-12 wildcard query '?.' (only works with 1 sensor on bus)
    resp = send_sdi12(ser, "?!", wait_sec=0.8)
    if resp and len(resp[0]) == 1:
        return resp[0]

    # Fallback: scan common addresses (0-9, A-Z, a-z) using Acknowledge Active 'a!'
    candidates = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
    for addr in candidates:
        resp = send_sdi12(ser, f"{addr}!", wait_sec=0.2)
        if resp and resp[0] == addr:
            return addr
    return None

PORT = find_liudr_adapter()
with serial.Serial(PORT, BAUD, timeout=1) as ser:
    time.sleep(2)  # Allow LiuDr adapter microcontroller to initialize on serial open

    sonde_addr = discover_address(ser)
    if not sonde_addr:
        raise RuntimeError(
            "No SDI-12 sensor found. Check wiring, 12V DCP power, and sonde discovery."
        )

    print(f"Discovered sonde at SDI-12 address: '{sonde_addr}'")

    # 1. Verify connection & get sonde info (e.g., 0I!)
    print("Info:", send_sdi12(ser, f"{SONDE_ADDR}I!"))

    # 2. Start measurement (e.g., 0M!) -> returns 'atttn' (ttt = seconds to wait, n = param count)
    resp = send_sdi12(ser, f"{SONDE_ADDR}C!")
    print("Measure response:", resp)

    if resp and len(resp[0]) >= 5:
        wait_time = int(resp[0][1:4])
        count_str = resp[0][4:]
        num_params = int(count_str) if count_str.isdigit() else 99  # Read until empty if '?'

        print(f"Waiting {wait_time}s for measurement ({count_str} parameters)...")
        time.sleep(wait_time + 2)

       

        # 3. Read data buffers (0D0!, 0D1!, etc. until all parameters are retrieved)
        values = []
        for d_cmd in range(10):
            if len(values) >= num_params:
                break
            data_resp = send_sdi12(ser, f"{sonde_addr}D{d_cmd}!", wait_sec=0.6)
            print(f"Raw D{d_cmd}!:", data_resp)

            # Stop if buffer has no numeric values (e.g., just '0\r\n')
            if not data_resp or len(data_resp[0]) <= 1:
                break

            for line in data_resp:
                payload = line[1:]
                parsed = re.findall(r"[+-]\d+(?:\.\d+)?", payload)
                values.extend([float(v) for v in parsed])

        print(f"Parsed {len(values)} values:", values)
