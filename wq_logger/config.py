import os

# --- Station & Timing Configuration ---
STATION_ID = os.getenv("WQ_STATION_ID", "WQ_L01")

BAUD_RATE = 9600
TIMEOUT = 2
POLL_INTERVAL_SECONDS = 60    # 1 minute: live CS451 console readout
LOG_INTERVAL_SECONDS = 300    # 5 minutes: full EXO2 + CS451 + ISCO STS,1 log

# --- LiuDr SDI-12 Interface Configuration ---
LIUDR_MODE = os.getenv("WQ_LIUDR_MODE", "auto").strip().lower()  # "auto" | "usb" | "uart"
LIUDR_SERIAL_NUMBER = os.getenv("WQ_LIUDR_SERIAL", "D30GQN1R").strip()
LIUDR_UART_PORT = os.getenv("WQ_LIUDR_UART_PORT", "/dev/serial0").strip()

# --- Sensor SDI-12 Addresses ---
EXO2_ADDRESS = os.getenv("WQ_EXO2_ADDR", "0")
CS451_ADDRESS = os.getenv("WQ_CS451_ADDR", "1")

# --- Storage Paths (1 TB External Drive Primary + microSD Fallback) ---
PRIMARY_MOUNT_POINT = "/mnt/ssd01"
PRIMARY_LOG_DIR = "/mnt/ssd01/wq_system/log_files"
FALLBACK_LOG_DIR = "/home/f2f/wq_logger/wq_system/wq_logger/log_files"

# --- Autosampler Configurations (Manual Button Trigger Only + 5-Min STS,1 Poll) ---
TOTAL_BOTTLES = 24
BOTTLE_CAPACITY_ML = 1000
HOLD_RESET_SECONDS = 3.0

AUTOSAMPLER_CONFIGS = [
    {
        "id": "AS1",
        "name": "AS1_Blue_Base_Discrete",
        "color": "Blue",
        "mode": "base_discrete",
        "ip": "192.168.4.24",
        "port": 40020,
        "button_gpio": 17,          # Physical Pin 11 -> GND
        "led_gpio": 27,             # Physical Pin 13 -> 330Ω -> LED -> GND
        "sample_volume_ml": 800,
        "aliquots_per_bottle": 1,   # 1 x 800 mL = 800 mL per bottle
    },
    {
        "id": "AS2",
        "name": "AS2_Orange_Event_Discrete",
        "color": "Orange",
        "mode": "event_discrete",
        "ip": "192.168.4.25",
        "port": 40020,
        "button_gpio": 22,          # Physical Pin 15 -> GND
        "led_gpio": 23,             # Physical Pin 16 -> 330Ω -> LED -> GND
        "sample_volume_ml": 800,
        "aliquots_per_bottle": 1,   # 1 x 800 mL = 800 mL per bottle
    },
    {
        "id": "AS3",
        "name": "AS3_Green_Event_Composite",
        "color": "Green",
        "mode": "event_composite",
        "ip": "192.168.4.26",
        "port": 40020,
        "button_gpio": 5,           # Physical Pin 29 -> GND
        "led_gpio": 6,              # Physical Pin 31 -> 330Ω -> LED -> GND
        "sample_volume_ml": 125,
        "aliquots_per_bottle": 6,   # 6 x 125 mL = 750 mL per composite bottle
    },
]

# --- Unified Data CSV Headers (18 Sensor + Autosampler Status Parameters) ---
HEADERS = [
    "Station_ID",
    "Timestamp",
    # YSI EXO2 (7 parameters)
    "EXO_Temp_C",
    "EXO_SpCond_uS_cm",
    "EXO_pH",
    "EXO_ODO_mg_L",
    "EXO_Turbidity_FNU",
    "EXO_fDOM_QSU",
    "EXO_Battery_V",
    # Campbell Scientific CS451 (2 parameters)
    "CS451_Level_ft",
    "CS451_Water_Temp_C",
    # ISCO 6712 Autosamplers 5-Minute STS,1 Status (9 parameters)
    "AS1_Status",
    "AS1_Bottle",
    "AS1_Raw_STS",
    "AS2_Status",
    "AS2_Bottle",
    "AS2_Raw_STS",
    "AS3_Status",
    "AS3_Bottle",
    "AS3_Raw_STS",
]

# --- SQLite Columns & Types (Used for Schema Creation & Auto-Migration) ---
SQLITE_SENSOR_COLUMNS = [
    ("exo_temp_c", "REAL"),
    ("exo_spcond_us_cm", "REAL"),
    ("exo_ph", "REAL"),
    ("exo_odo_mg_l", "REAL"),
    ("exo_turbidity_fnu", "REAL"),
    ("exo_fdom_qsu", "REAL"),
    ("exo_battery_v", "REAL"),
    ("cs451_level_ft", "REAL"),
    ("cs451_water_temp_c", "REAL"),
    ("as1_status", "INTEGER"),
    ("as1_bottle", "INTEGER"),
    ("as1_raw_sts", "TEXT"),
    ("as2_status", "INTEGER"),
    ("as2_bottle", "INTEGER"),
    ("as2_raw_sts", "TEXT"),
    ("as3_status", "INTEGER"),
    ("as3_bottle", "INTEGER"),
    ("as3_raw_sts", "TEXT"),
]

DATA_COLUMNS = (
    ["station_id", "timestamp"]
    + [col_name for col_name, _ in SQLITE_SENSOR_COLUMNS]
    + ["synced"]
)

ERROR_HEADERS = [
    "Station_ID",
    "Logged_At",
    "Scheduled_Timestamp",
    "Component",
    "Error_Type",
    "Details",
]

ISCO_CSV_HEADERS = [
    "station_id",
    "sampler_id",
    "sampler_name",
    "timestamp",
    "trigger_source",
    "bottle_num",
    "aliquot_num_in_bottle",
    "aliquots_per_bottle",
    "bottle_volume_after_ml",
    "requested_volume_ml",
    "actual_volume_ml",
    "uncollected_bottles",
    "attempt",
    "success",
    "sor_code",
    "sor_description",
    "isco_id",
    "isco_time",
    "raw_response",
]
