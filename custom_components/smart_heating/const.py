"""Constants for smart_heating."""

DOMAIN = "smart_heating"
STORAGE_KEY = "smart_heating"
STORAGE_VERSION = 1

CONF_BOILER = "boiler_switch"
CONF_FLOW_SOURCE = "flow_temperature_entity"
CONF_NOTIFY = "notify_service"

DEFAULT_BOILER = "switch.boiler"
DEFAULT_FLOW_SOURCE = "input_number.heating_flow_temperature"
DEFAULT_NOTIFY = "notify.mobile_app_honor_600"

# Gas meter (local Hildebrand Glow display by default; DCC statistics fill days it lacks)
CONF_GAS_METER = "gas_meter_entity"
CONF_GAS_TODAY = "gas_today_entity"
CONF_GAS_RATE = "gas_unit_rate_entity"
CONF_GAS_STANDING = "gas_standing_charge_entity"
CONF_GAS_POWER = "gas_power_entity"
CONF_GAS_FALLBACK = "gas_fallback_statistic"

_GLOW = "sensor.glow_smart_meter_84cca847cc94"
DEFAULT_GAS_METER = f"{_GLOW}_smart_meter_gas_import"
DEFAULT_GAS_TODAY = f"{_GLOW}_smart_meter_gas_import_today"
DEFAULT_GAS_RATE = f"{_GLOW}_smart_meter_gas_import_unit_rate"
DEFAULT_GAS_STANDING = f"{_GLOW}_smart_meter_gas_import_standing_charge"
DEFAULT_GAS_POWER = f"{_GLOW}_gas_power"
DEFAULT_GAS_FALLBACK = "bright_meter:gas_consumption"

TICK_SECONDS = 60
STARTUP_GRACE_SECONDS = 300  # no 'sensor offline' alerts this soon after a restart
VERIFY_AFTER_SECONDS = 120
MAX_ATTEMPTS = 3
QUIET_AFTER_SECONDS = 900  # boiler off this long: rooms count as cooling naturally, valves open or not

PLATFORMS = ["select", "switch", "sensor", "binary_sensor"]

SIGNAL_UPDATE = "smart_heating_update"

# Notification action ids (mobile_app_notification_action events)
ACTION_TURN_OFF = "SMART_HEATING_TURN_OFF"
ACTION_KEEP_GOING = "SMART_HEATING_KEEP_GOING"
ACTION_IGNORE_WINDOW = "SMART_HEATING_IGNORE_WINDOW_"  # + zone slug
