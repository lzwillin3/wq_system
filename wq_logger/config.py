import os
from zoneinfo import ZoneInfo

# --- Station & Timing Configuration ---
STATION_ID = os.getenv("WQ_STATION_ID", "WQ_L01")
LOCAL_TZ = ZoneInfo("America/Chicago")

BAUD_RATE = 9600
TIMEOUT = 2
POLL_INTERVAL_SECONDS = 60    # 1 minute: live CS451 / Bubbler readout
LOG_INTERVAL_SECONDS = 300    # 5 minutes: full EXO2 + CS451 + ISCO STS,1 log

# --- LiuDr SDI-12 Interface Configuration ---
LIUDR_MODE = os.getenv("WQ_LIUDR_MODE", "auto").strip().lower()  # "auto" | "usb" | "uart"
LIUDR_SERIAL_NUMBER = os.getenv("WQ_LIUDR_SERIAL", "D30GQN1R").strip()
LIUDR_UART_PORT = os.getenv("WQ_LIUDR_UART_PORT", "/dev/serial0").strip()

# --- Sensor SDI-12 Addresses ---
EXO2_ADDRESS = os.getenv("WQ_EXO2_ADDR", "0")
CS451_ADDRESS = os.getenv("WQ_CS451_ADDR", "1")

# --- LoRa Serial Discovery Exclusions ---
EXCLUDED_LORA_SERIALS = tuple(
    s.strip()
    for s in os.getenv("LORA_EXCLUDED_SERIALS", f"{LIUDR_SERIAL_NUMBER},BG04FVDI").split(",")
    if s.strip()
)

# --- Storage Paths (1 TB External Drive Primary + microSD Fallback) ---
PRIMARY_MOUNT_POINT = "/mnt/ssd01"
PRIMARY_LOG_DIR = "/mnt/ssd01/wq_system/log_files"
FALLBACK_LOG_DIR = "/home/f2f/wq_logger/wq_system/wq_logger/log_files"
BASE_SYSTEM_DIR = "/mnt/ssd01/wq_system"
RATING_CSV = os.getenv("WQ_RATING_CSV", f"{BASE_SYSTEM_DIR}/config/stage_discharge_table.csv")
FLEET_STATE_FILE = os.getenv("WQ_FLEET_STATE_FILE", f"{PRIMARY_LOG_DIR}/isco_fleet_state.json")
FLEET_SAMPLE_CSV = os.getenv("WQ_FLEET_SAMPLE_CSV", f"{PRIMARY_LOG_DIR}/isco_fleet_samples.csv")
BUBBLER_HYDRO_CSV = os.getenv("WQ_BUBBLER_HYDRO_CSV", f"{PRIMARY_LOG_DIR}/bubbler_hydro_log.csv")
HACH_WQ_CSV = os.getenv("WQ_HACH_WQ_CSV", f"{PRIMARY_LOG_DIR}/hach_wq_15min_log.csv")
FLEET_LOG_FILE = os.getenv("WQ_FLEET_LOG_FILE", f"{PRIMARY_LOG_DIR}/isco_fleet_sampler.log")

# --- YSI Amazon Bubbler Connection Settings ---
BUBBLER_MODBUS_HOST = os.getenv("WQ_BUBBLER_HOST", "192.168.4.27")
BUBBLER_MODBUS_PORT = int(os.getenv("WQ_BUBBLER_PORT", "502"))
BUBBLER_MODBUS_UNIT_ID = int(os.getenv("WQ_BUBBLER_UNIT_ID", "1"))
BUBBLER_LEVEL_REG_ADDR = 17
BUBBLER_WORD_SWAP = False
BUBBLER_MODBUS_TIMEOUT = 5.0
BUBBLER_SDI12_FALLBACK = True
BUBBLER_SDI12_PORT = os.getenv(
    "WQ_BUBBLER_SDI12_PORT",
    "/dev/serial/by-id/usb-FTDI_FT232R_USB_UART_D30GQN1R-if00-port0",
)
BUBBLER_SDI12_ADDR = os.getenv("WQ_BUBBLER_SDI12_ADDR", "3")

# --- Hach SC4500 Controller (Modbus TCP Virtual Slaves) ---
HACH_MODBUS_HOST = os.getenv("WQ_HACH_HOST", "192.168.4.30")
HACH_MODBUS_PORT = int(os.getenv("WQ_HACH_PORT", "502"))
HACH_NITRATAX_UNIT_ID = 1
HACH_SOLITAX_UNIT_ID = 2
HACH_NITRATAX_REG_ADDR = 0
HACH_SOLITAX_REG_ADDR = 0
HACH_SOLITAX_SS_REG_ADDR = 2
HACH_WORD_SWAP = False
HACH_MODBUS_TIMEOUT = 5.0

# --- Storm Trigger, Rotation & Composite Constants ---
STORM_START_STAGE_FT = 2.0
STORM_STOP_STAGE_FT = 1.75
STORM_RECESSION_HOLD_SEC = 1800
MIN_STAGE_FT = 0.25
BOTTLE_WINDOW_MIN = 90
TIME_INTERVAL_MIN = 15
DISCRETE_ALIQUOT_ML = 800
AS3_BOTTLE_USABLE_ML = 900
DESIGN_STAGE_FT = 9.0
DESIGN_FLOW_CFS = 349.0
PULSE_VOLUME_CUFT = 210000.0
FLOW_PACED_ALIQUOT_ML = 100
MAX_ALIQUOT_ML = 150
MIN_ALIQUOT_ML = 20
ISCO_CONNECT_TIMEOUT = 5.0
ISCO_RESPONSE_TIMEOUT = 90.0

# --- Autosampler Configurations (Existing GPIO + Fleet TCP/USB Fallback) ---
TOTAL_BOTTLES = 24
BOTTLE_CAPACITY_ML = 1000
HOLD_RESET_SECONDS = 3.0

AUTOSAMPLER_CONFIGS = [
    {
        "id": "AS1",
        "name": "AS1_Blue_Base_Discrete",
        "color": "Blue",
        "mode": "base_discrete",
        "ip": os.getenv("WQ_AS1_IP", "192.168.4.24"),
        "port": int(os.getenv("WQ_AS1_PORT", "40020")),
        "fleet_tcp_port": int(os.getenv("WQ_AS1_FLEET_PORT", "4001")),
        "usb_fallback": os.getenv("WQ_AS1_USB_FALLBACK") or None,
        "usb_baud": 9600,
        "button_gpio": 17,
        "led_gpio": 27,
        "sample_volume_ml": 800,
        "aliquots_per_bottle": 1,
    },
    {
        "id": "AS2",
        "name": "AS2_Orange_Event_Discrete",
        "color": "Orange",
        "mode": "event_discrete",
        "ip": os.getenv("WQ_AS2_IP", "192.168.4.25"),
        "port": int(os.getenv("WQ_AS2_PORT", "40020")),
        "fleet_tcp_port": int(os.getenv("WQ_AS2_FLEET_PORT", "4001")),
        "usb_fallback": os.getenv("WQ_AS2_USB_FALLBACK") or None,
        "usb_baud": 9600,
        "button_gpio": 22,
        "led_gpio": 23,
        "sample_volume_ml": 800,
        "aliquots_per_bottle": 1,
    },
    {
        "id": "AS3",
        "name": "AS3_Green_Event_Composite",
        "color": "Green",
        "mode": "event_composite",
        "ip": os.getenv("WQ_AS3_IP", "192.168.4.26"),
        "port": int(os.getenv("WQ_AS3_PORT", "40020")),
        "fleet_tcp_port": int(os.getenv("WQ_AS3_FLEET_PORT", "4001")),
        "usb_fallback": os.getenv(
            "WQ_AS3_USB_FALLBACK",
            "/dev/serial/by-id/usb-FTDI_FT232R_USB_UART_BG04FVDI-if00-port0",
        ),
        "usb_baud": 9600,
        "button_gpio": 5,
        "led_gpio": 6,
        "sample_volume_ml": 125,
        "aliquots_per_bottle": 6,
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
