"""Constants for the Thermostat Contact Sensors integration."""

DOMAIN = "thermostat_contact_sensors"

# Configuration keys
CONF_CONTACT_SENSORS = "contact_sensors"
CONF_THERMOSTAT = "thermostat"
CONF_OPEN_TIMEOUT = "open_timeout"
CONF_CLOSE_TIMEOUT = "close_timeout"
CONF_NOTIFY_SERVICE = "notify_service"
CONF_NOTIFY_TITLE_PAUSED = "notify_title_paused"
CONF_NOTIFY_MESSAGE_PAUSED = "notify_message_paused"
CONF_NOTIFY_TITLE_RESUMED = "notify_title_resumed"
CONF_NOTIFY_MESSAGE_RESUMED = "notify_message_resumed"
CONF_NOTIFICATION_TAG = "notification_tag"
CONF_PREDICTIVE_COMFORT_ENABLED = "predictive_comfort_enabled"
CONF_PREDICTIVE_AUTO_ADJUST = "predictive_auto_adjust"
CONF_PREDICTIVE_ALLOW_HVAC_MODE_CHANGE = "predictive_allow_hvac_mode_change"
CONF_PREDICTIVE_ALLOW_AWAY = "predictive_allow_away"
CONF_PREDICTIVE_WEATHER_ENTITY = "predictive_weather_entity"
CONF_PREDICTIVE_TEMPERATURE_SENSORS = "predictive_temperature_sensors"
CONF_PREDICTIVE_HUMIDITY_SENSORS = "predictive_humidity_sensors"
CONF_PREDICTIVE_ACTIVITY_ENTITIES = "predictive_activity_entities"
CONF_PREDICTIVE_COMFORT_LOW = "predictive_comfort_low"
CONF_PREDICTIVE_COMFORT_HIGH = "predictive_comfort_high"
CONF_PREDICTIVE_LOOKAHEAD_HOURS = "predictive_lookahead_hours"
CONF_PREDICTIVE_TRIGGER_MARGIN = "predictive_trigger_margin"
CONF_PREDICTIVE_PRECOOL_OFFSET = "predictive_precool_offset"
CONF_PREDICTIVE_PREHEAT_OFFSET = "predictive_preheat_offset"
CONF_PREDICTIVE_OUTDOOR_INFLUENCE = "predictive_outdoor_influence"
CONF_PREDICTIVE_TREND_WEIGHT = "predictive_trend_weight"
CONF_PREDICTIVE_HUMIDITY_SENSITIVITY = "predictive_humidity_sensitivity"
CONF_PREDICTIVE_ACTIVITY_HEAT_GAIN = "predictive_activity_heat_gain"
CONF_PREDICTIVE_RAIN_COOLING = "predictive_rain_cooling"
CONF_PREDICTIVE_EVALUATION_INTERVAL = "predictive_evaluation_interval"
CONF_PREDICTIVE_MIN_ADJUSTMENT_INTERVAL = "predictive_min_adjustment_interval"
CONF_PREDICTIVE_HISTORY_LEARNING_ENABLED = "predictive_history_learning_enabled"
CONF_PREDICTIVE_HISTORY_LOOKBACK_DAYS = "predictive_history_lookback_days"
CONF_PREDICTIVE_LEARNING_WINDOW_MINUTES = "predictive_learning_window_minutes"
CONF_PREDICTIVE_LEARNING_REFRESH_INTERVAL = "predictive_learning_refresh_interval"
CONF_PREDICTIVE_MIN_LEARNING_SAMPLES = "predictive_min_learning_samples"
CONF_PREDICTIVE_MEANINGFUL_TEMP_DELTA = "predictive_meaningful_temp_delta"
CONF_PREDICTIVE_MAX_LEARNED_HEAT_GAIN = "predictive_max_learned_heat_gain"

# Area configuration keys
CONF_AREAS = "areas"
CONF_AREA_ID = "area_id"
CONF_AREA_ENABLED = "enabled"
CONF_BINARY_SENSORS = "binary_sensors"
CONF_TEMPERATURE_SENSORS = "temperature_sensors"
CONF_SENSORS = "sensors"
CONF_VENTS = "vents"

# Occupancy configuration keys
CONF_MIN_OCCUPANCY_MINUTES = "min_occupancy_minutes"
CONF_GRACE_PERIOD_MINUTES = "grace_period_minutes"

# Thermostat control configuration keys
CONF_TEMPERATURE_DEADBAND = "temperature_deadband"
CONF_MIN_CYCLE_ON_MINUTES = "min_cycle_on_minutes"
CONF_MIN_CYCLE_OFF_MINUTES = "min_cycle_off_minutes"
CONF_UNOCCUPIED_HEATING_THRESHOLD = "unoccupied_heating_threshold"
CONF_UNOCCUPIED_COOLING_THRESHOLD = "unoccupied_cooling_threshold"
CONF_HEATING_BOOST_OFFSET = "heating_boost_offset"
CONF_COOLING_BOOST_OFFSET = "cooling_boost_offset"
CONF_SATIATION_AGGREGATION = "satiation_aggregation"
CONF_HEATING_OVERSHOOT = "heating_overshoot"
CONF_HEATING_OVERSHOOT_MAX = "heating_overshoot_max"
CONF_COOLING_OVERSHOOT = "cooling_overshoot"
CONF_COOLING_OVERSHOOT_MAX = "cooling_overshoot_max"
CONF_OVERSHOOT_OUTDOOR_ENTITY = "overshoot_outdoor_entity"
CONF_HEATING_OVERSHOOT_OUTDOOR_MILD = "heating_overshoot_outdoor_mild"
CONF_HEATING_OVERSHOOT_OUTDOOR_COLD = "heating_overshoot_outdoor_cold"
CONF_COOLING_OVERSHOOT_OUTDOOR_MILD = "cooling_overshoot_outdoor_mild"
CONF_COOLING_OVERSHOOT_OUTDOOR_HOT = "cooling_overshoot_outdoor_hot"
CONF_CRITICAL_RECOVERY_HYSTERESIS = "critical_recovery_hysteresis"
CONF_PREDICTIVE_LATCH_HYSTERESIS = "predictive_latch_hysteresis"
CONF_AREA_MAX_HEATING_OVERSHOOT = "area_max_heating_overshoot"
CONF_AREA_MAX_COOLING_OVERSHOOT = "area_max_cooling_overshoot"
SATIATION_AGGREGATION_EXTREMUM = "extremum"
SATIATION_AGGREGATION_AVERAGE = "average"
SATIATION_AGGREGATION_OPTIONS = [
    SATIATION_AGGREGATION_EXTREMUM, SATIATION_AGGREGATION_AVERAGE,
]
MAX_OVERSHOOT = 5.0
DEFAULT_HEATING_OVERSHOOT_OUTDOOR_MILD_F = 50.0
DEFAULT_HEATING_OVERSHOOT_OUTDOOR_MILD_C = 10.0
DEFAULT_HEATING_OVERSHOOT_OUTDOOR_COLD_F = 20.0
DEFAULT_HEATING_OVERSHOOT_OUTDOOR_COLD_C = -7.0
DEFAULT_COOLING_OVERSHOOT_OUTDOOR_MILD_F = 75.0
DEFAULT_COOLING_OVERSHOOT_OUTDOOR_MILD_C = 24.0
DEFAULT_COOLING_OVERSHOOT_OUTDOOR_HOT_F = 95.0
DEFAULT_COOLING_OVERSHOOT_OUTDOOR_HOT_C = 35.0
HEAT_LOAD_PREHEAT_VETO_MARGIN_F = 0.5
HEAT_LOAD_PREHEAT_VETO_MARGIN_C = 0.3
CYCLE_LATCH_RESTORE_MAX_AGE_MINUTES = 30
CYCLE_LATCH_MAX_DURATION_MINUTES = 180
CYCLE_LATCH_STALL_MINUTES = 15

# Vent control configuration keys (global)
CONF_MIN_VENTS_OPEN = "min_vents_open"
CONF_MAX_CLOSED_VENTS = "max_closed_vents"
CONF_VENT_OPEN_DELAY_SECONDS = "vent_open_delay_seconds"
CONF_VENT_DEBOUNCE_SECONDS = "vent_debounce_seconds"
CONF_SPLIT_VENT_GROUPS = "split_vent_groups"
CONF_COUNT_UNAVAILABLE_VENTS_AS_CLOSED = "count_unavailable_vents_as_closed"
CONF_VENT_MIN_DWELL_SECONDS = "vent_min_dwell_seconds"
CONF_VENT_STICKY_MARGIN = "vent_sticky_margin"
CONF_VENT_MAX_TRANSITIONS_PER_HOUR = "vent_max_transitions_per_hour"
CONF_VENT_MAX_TRANSITIONS_PER_DAY = "vent_max_transitions_per_day"

# Vent control configuration keys (per-area overrides)
CONF_AREA_MIN_VENTS_OPEN = "area_min_vents_open"
CONF_AREA_VENT_OPEN_DELAY_SECONDS = "area_vent_open_delay_seconds"
CONF_AREA_PLUME_SENSORS = "plume_temperature_sensors"

# Per-area critical temperature override
CONF_AREA_FORCE_TRACK_WHEN_CRITICAL = "force_track_when_critical"
CONF_AREA_TRACK_ONLY_WHEN_OCCUPIED = "track_only_when_occupied"

# Eco Mode critical temperature tracking options
CONF_ECO_MODE_CRITICAL_TRACKING = "eco_mode_critical_tracking"
ECO_CRITICAL_NONE = "do_not_track_critical"
ECO_CRITICAL_SELECT = "track_select_critical"
ECO_CRITICAL_ALL = "track_all_critical"
# Default should preserve legacy behavior (Eco Mode switch default OFF):
# track critical temperatures even when rooms are inactive.
DEFAULT_ECO_MODE_CRITICAL_TRACKING = ECO_CRITICAL_SELECT

# User override behavior
CONF_RESPECT_USER_OFF = "respect_user_off"

# Tracked rooms configuration keys
CONF_ONLY_TRACK_SELECTED_ROOMS = "only_track_selected_rooms"
CONF_TRACKED_ROOMS = "tracked_rooms"  # Set of area_ids that are being tracked

# Away mode configuration keys
CONF_AWAY_PRESENCE_ENTITY = "away_presence_entity"
CONF_AWAY_HEAT_TEMP_DIFF = "away_heat_temp_diff"
CONF_AWAY_COOL_TEMP_DIFF = "away_cool_temp_diff"
CONF_VACATION_MODE_ENTITY = "vacation_mode_entity"

# Defaults
DEFAULT_OPEN_TIMEOUT = 5  # minutes
DEFAULT_CLOSE_TIMEOUT = 5  # minutes
DEFAULT_MIN_OCCUPANCY_MINUTES = 5  # minutes
DEFAULT_GRACE_PERIOD_MINUTES = 5  # minutes (minimum 2)
DEFAULT_TEMPERATURE_DEADBAND = 0.5  # degrees (precision: 0.1)
DEFAULT_MIN_CYCLE_ON_MINUTES = 5  # minutes
DEFAULT_MIN_CYCLE_OFF_MINUTES = 5  # minutes
DEFAULT_UNOCCUPIED_HEATING_THRESHOLD = 3.0  # degrees below heat target
DEFAULT_UNOCCUPIED_COOLING_THRESHOLD = 3.0  # degrees above cool target
DEFAULT_HEATING_BOOST_OFFSET = 0.0  # degrees to boost heat setpoint
DEFAULT_COOLING_BOOST_OFFSET = 0.0  # degrees to boost cool setpoint
DEFAULT_MIN_VENTS_OPEN = 5  # minimum number of vents that must remain open
DEFAULT_MAX_CLOSED_VENTS = 3  # maximum number of physical vents allowed closed
DEFAULT_VENT_OPEN_DELAY_SECONDS = 30  # seconds after occupancy before vents open
DEFAULT_VENT_DEBOUNCE_SECONDS = 30  # seconds between vent state changes
DEFAULT_SPLIT_VENT_GROUPS = True  # split cover groups into individual physical vents
DEFAULT_COUNT_UNAVAILABLE_VENTS_AS_CLOSED = True  # unavailable vents consume closed budget
DEFAULT_VENT_MIN_DWELL_SECONDS = 600  # 10 min dwell for discretionary vent swaps
DEFAULT_VENT_STICKY_MARGIN = 1.0  # degrees margin to displace a closed vent
DEFAULT_VENT_MAX_TRANSITIONS_PER_HOUR = 10  # per-vent hourly wear cap
DEFAULT_VENT_MAX_TRANSITIONS_PER_DAY = 40  # per-vent daily wear cap
DEFAULT_AWAY_HEAT_TEMP_DIFF = -3.0  # degrees to lower heat target when away
DEFAULT_AWAY_COOL_TEMP_DIFF = 3.0  # degrees to raise cool target when away
DEFAULT_VACATION_MODE_ENTITY = "input_boolean.vacation_mode"
DEFAULT_NOTIFY_TITLE_PAUSED = "Thermostat · Paused"
DEFAULT_NOTIFY_MESSAGE_PAUSED = (
    "{{ trigger_sensor_name }} has been open for {{ open_timeout }} minutes. "
    "The thermostat is paused. Close every door and window to restore normal operation."
)
DEFAULT_NOTIFY_TITLE_RESUMED = "Thermostat · Resumed"
DEFAULT_NOTIFY_MESSAGE_RESUMED = (
    "Every door and window has remained closed for {{ close_timeout }} minutes. "
    "The thermostat has resumed normal operation."
)
DEFAULT_NOTIFICATION_TAG = "thermostat_contact_sensors_notification"
DEFAULT_RESPECT_USER_OFF = False  # Default: integration will always resume thermostat
DEFAULT_PREDICTIVE_COMFORT_ENABLED = False
DEFAULT_PREDICTIVE_AUTO_ADJUST = False
DEFAULT_PREDICTIVE_ALLOW_HVAC_MODE_CHANGE = False
DEFAULT_PREDICTIVE_ALLOW_AWAY = False
DEFAULT_PREDICTIVE_COMFORT_LOW = 71.0
DEFAULT_PREDICTIVE_COMFORT_HIGH = 74.0
DEFAULT_PREDICTIVE_LOOKAHEAD_HOURS = 6
DEFAULT_PREDICTIVE_TRIGGER_MARGIN = 0.5
DEFAULT_PREDICTIVE_PRECOOL_OFFSET = 2.0
DEFAULT_PREDICTIVE_PREHEAT_OFFSET = 1.0
DEFAULT_PREDICTIVE_OUTDOOR_INFLUENCE = 0.10
DEFAULT_PREDICTIVE_TREND_WEIGHT = 0.75
DEFAULT_PREDICTIVE_HUMIDITY_SENSITIVITY = 0.05
DEFAULT_PREDICTIVE_ACTIVITY_HEAT_GAIN = 1.0
DEFAULT_PREDICTIVE_RAIN_COOLING = 2.0
DEFAULT_PREDICTIVE_EVALUATION_INTERVAL = 15

# Heat-load cooldown: after a room's heat load turns off, the room keeps being
# treated as heat-loaded until it is back within this margin of the rest of the
# house, or until the maximum hold elapses.
HEAT_LOAD_COOLDOWN_MAX_MINUTES = 90
HEAT_LOAD_COOLDOWN_MARGIN_F = 1.0
HEAT_LOAD_COOLDOWN_MARGIN_C = 0.6
HEAT_LOAD_STORAGE_VERSION = 1
HEAT_LOAD_SAVE_INTERVAL_SECONDS = 300
DEFAULT_PREDICTIVE_MIN_ADJUSTMENT_INTERVAL = 45
DEFAULT_PREDICTIVE_HISTORY_LEARNING_ENABLED = True
DEFAULT_PREDICTIVE_HISTORY_LOOKBACK_DAYS = 7
DEFAULT_PREDICTIVE_LEARNING_WINDOW_MINUTES = 90
DEFAULT_PREDICTIVE_LEARNING_REFRESH_INTERVAL = 360
DEFAULT_PREDICTIVE_MIN_LEARNING_SAMPLES = 3
DEFAULT_PREDICTIVE_MEANINGFUL_TEMP_DELTA = 0.5
DEFAULT_PREDICTIVE_MAX_LEARNED_HEAT_GAIN = 5.0
PREDICTIVE_MODE_DISABLED = "disabled"
PREDICTIVE_MODE_IDLE = "idle"
PREDICTIVE_MODE_PRE_COOL = "pre_cool"
PREDICTIVE_MODE_PRE_HEAT = "pre_heat"
PREDICTIVE_MODE_INSUFFICIENT_DATA = "insufficient_data"

# Platforms
PLATFORMS = ["binary_sensor", "climate", "select", "sensor", "switch"]
