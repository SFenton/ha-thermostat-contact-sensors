"""Thermostat control logic for Thermostat Contact Sensors integration.

This module provides intelligent thermostat control based on room occupancy
and temperature readings. It manages when to turn the thermostat on/off based on:
- Active rooms (rooms occupied long enough to be considered for climate control)
- Temperature readings from sensors in those active rooms
- The thermostat's current HVAC mode and target temperature
- Cycle protection to prevent rapid on/off switching

Key concepts:
- "Satiated": A room is satiated when at least one temperature sensor in the room
  has reached the target temperature (considering the deadband)
- For HEAT mode: satiated when any sensor >= target - deadband
- For COOL mode: satiated when any sensor <= target + deadband
- For HEAT_COOL mode: both conditions must be met

The thermostat should be ON when any active room is not satiated.
The thermostat should be OFF when all active rooms are satiated.
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from typing import Any

from homeassistant.components.climate import ClimateEntityFeature, HVACMode
from homeassistant.const import (
    ATTR_SUPPORTED_FEATURES,
    ATTR_TEMPERATURE,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

from .const import (
    CYCLE_LATCH_MAX_DURATION_MINUTES,
    CYCLE_LATCH_RESTORE_MAX_AGE_MINUTES,
    CYCLE_LATCH_STALL_MINUTES,
    DEFAULT_COOLING_BOOST_OFFSET,
    DEFAULT_COOLING_OVERSHOOT_OUTDOOR_HOT_C,
    DEFAULT_COOLING_OVERSHOOT_OUTDOOR_HOT_F,
    DEFAULT_COOLING_OVERSHOOT_OUTDOOR_MILD_C,
    DEFAULT_COOLING_OVERSHOOT_OUTDOOR_MILD_F,
    DEFAULT_HEATING_BOOST_OFFSET,
    DEFAULT_HEATING_OVERSHOOT_OUTDOOR_COLD_C,
    DEFAULT_HEATING_OVERSHOOT_OUTDOOR_COLD_F,
    DEFAULT_HEATING_OVERSHOOT_OUTDOOR_MILD_C,
    DEFAULT_HEATING_OVERSHOOT_OUTDOOR_MILD_F,
    DEFAULT_MIN_CYCLE_OFF_MINUTES,
    DEFAULT_MIN_CYCLE_ON_MINUTES,
    DEFAULT_TEMPERATURE_DEADBAND,
    DEFAULT_UNOCCUPIED_COOLING_THRESHOLD,
    DEFAULT_UNOCCUPIED_HEATING_THRESHOLD,
    MAX_OVERSHOOT,
    SATIATION_AGGREGATION_AVERAGE,
    SATIATION_AGGREGATION_EXTREMUM,
)
from .occupancy import AreaOccupancyState, RoomOccupancyTracker

_LOGGER = logging.getLogger(__name__)

# Storage version for thermostat controller state persistence
THERMOSTAT_STORAGE_VERSION = 1
THERMOSTAT_STORAGE_KEY = "thermostat_contact_sensors.thermostat_controller"

# Climate entity attributes
ATTR_TARGET_TEMP_HIGH = "target_temp_high"
ATTR_TARGET_TEMP_LOW = "target_temp_low"
ATTR_HVAC_MODE = "hvac_mode"
ATTR_CURRENT_TEMPERATURE = "current_temperature"
ATTR_FAN_MODE = "fan_mode"
ATTR_FAN_MODES = "fan_modes"

# Common fan mode values
FAN_MODE_ON = "on"
FAN_MODE_AUTO = "auto"
FAN_MODE_OFF = "off"


class ThermostatAction(Enum):
    """Actions the thermostat controller can take."""

    NONE = "none"  # No action needed
    TURN_ON = "turn_on"  # Thermostat should be turned on
    TURN_OFF = "turn_off"  # Thermostat should be turned off
    UPDATE_SETPOINT = "update_setpoint"  # Thermostat target should be corrected
    WAIT_CYCLE_ON = "wait_cycle_on"  # Want to turn off but waiting for min on time
    WAIT_CYCLE_OFF = "wait_cycle_off"  # Want to turn on but waiting for min off time


class SatiationReason(Enum):
    """Reasons why a room is or isn't satiated."""

    SATIATED = "satiated"  # Room has reached target temperature
    NOT_SATIATED = "not_satiated"  # Room hasn't reached target
    NO_TEMP_SENSORS = "no_temp_sensors"  # Room has no temperature sensors
    ALL_SENSORS_UNAVAILABLE = "all_sensors_unavailable"  # All sensors unavailable
    NO_TARGET_TEMP = "no_target_temp"  # Thermostat has no target temperature set
    LATCHED_UNTIL_TURN_OFF = "latched_until_turn_off"


@dataclass
class RoomTemperatureState:
    """Temperature state for a single room/area."""

    area_id: str
    area_name: str
    temperature_sensors: list[str] = field(default_factory=list)

    # Current readings (entity_id -> temperature)
    sensor_readings: dict[str, float] = field(default_factory=dict)

    # Satiation state (for active rooms)
    is_satiated: bool = False
    satiation_reason: SatiationReason = SatiationReason.NO_TEMP_SENSORS

    # Critical state (for unoccupied rooms that are too cold/hot)
    is_critical: bool = False
    critical_reason: str | None = None

    # Whether this room is active (occupied long enough)
    is_active: bool = False

    # Whether a configured heat load (PC, TV, appliance) is warming this room
    heat_load_active: bool = False

    # The sensor that determined satiation (closest to target)
    determining_sensor: str | None = None
    determining_temperature: float | None = None

    # Target temperature for distance calculations
    target_temperature: float | None = None
    target_temp_low: float | None = None
    target_temp_high: float | None = None
    effective_overshoot: float = 0.0
    turn_on_temperature: float | None = None
    turn_off_temperature: float | None = None
    cycle_latched: bool = False
    cycle_latched_mode: HVACMode | None = None
    critical_hold: bool = False
    critical_hold_mode: HVACMode | None = None
    critical_release_temperature: float | None = None

    @property
    def has_valid_readings(self) -> bool:
        """Return True if at least one sensor has a valid reading."""
        return len(self.sensor_readings) > 0

    @property
    def available_sensor_count(self) -> int:
        """Return the number of sensors with valid readings."""
        return len(self.sensor_readings)

    def get_closest_to_target(
        self, target: float, mode: HVACMode
    ) -> tuple[str | None, float | None]:
        """Get the sensor closest to the target temperature.

        For HEAT mode: returns the warmest sensor (closest to/above target)
        For COOL mode: returns the coolest sensor (closest to/below target)

        Returns:
            Tuple of (entity_id, temperature) or (None, None) if no readings.
        """
        if not self.sensor_readings:
            return None, None

        if mode == HVACMode.HEAT:
            # For heating, we want the warmest sensor
            return max(self.sensor_readings.items(), key=lambda x: x[1])
        elif mode == HVACMode.COOL:
            # For cooling, we want the coolest sensor
            return min(self.sensor_readings.items(), key=lambda x: x[1])
        else:
            # For heat_cool or other modes, return the one closest to target
            closest = min(
                self.sensor_readings.items(), key=lambda x: abs(x[1] - target)
            )
            return closest


@dataclass
class CycleLatch:
    """An overshoot frozen for one physical HVAC cycle."""

    mode: HVACMode
    started_at: datetime
    overshoot: float
    overshoot_source: str
    outdoor_temperature: float | None = None
    last_active_action_at: datetime | None = None


@dataclass
class ThermostatState:
    """Current state of the thermostat and control decisions."""

    # Thermostat entity info
    thermostat_entity_id: str
    hvac_mode: HVACMode | None = None
    is_on: bool = False
    thermostat_available: bool = True

    # Target temperatures
    target_temperature: float | None = None
    target_temp_high: float | None = None  # For heat_cool mode (cooling target)
    target_temp_low: float | None = None  # For heat_cool mode (heating target)

    # Inferred HVAC mode (when thermostat is off, based on global temp trend)
    inferred_hvac_mode: HVACMode | None = None

    # What unsatiated/critical rooms need (for consensus logic)
    rooms_need_heat: bool = False
    rooms_need_cool: bool = False

    # Predictive Comfort demand, when enabled for control rather than recommendation only.
    predictive_hvac_mode: HVACMode | None = None
    predictive_target_temperature: float | None = None
    predictive_reason: str | None = None

    # Rooms warmed by an active heat load, and the subset whose cooling demand
    # was ignored because the rest of the house is trending toward HEAT.
    heat_load_area_ids: list[str] = field(default_factory=list)
    heat_load_cooling_ignored_area_ids: list[str] = field(default_factory=list)

    # Room states (includes both active and critical rooms)
    room_states: dict[str, RoomTemperatureState] = field(default_factory=dict)

    # Overall state
    all_active_rooms_satiated: bool = False
    active_room_count: int = 0
    satiated_room_count: int = 0

    # Critical rooms (unoccupied but need conditioning)
    critical_room_count: int = 0

    # Cycle protection
    last_on_time: datetime | None = None
    last_off_time: datetime | None = None

    # Recommended action
    recommended_action: ThermostatAction = ThermostatAction.NONE
    action_reason: str = ""
    proposed_cycle_action: str = "keep"
    proposed_cycle_clear_reason: str | None = None
    proposed_cycle: CycleLatch | None = None
    proposed_last_active_action_at: datetime | None = None
    proposed_cycle_suppressed_mode: HVACMode | None = None
    proposed_turn_on_cycle: CycleLatch | None = None
    predictive_target_applied: bool = False
    proposed_critical_latch: dict[str, str] = field(default_factory=dict)
    satiation_aggregation: str = SATIATION_AGGREGATION_EXTREMUM
    effective_heating_overshoot: float = 0.0
    effective_cooling_overshoot: float = 0.0
    heating_overshoot_source: str = "disabled"
    cooling_overshoot_source: str = "disabled"
    outdoor_temperature: float | None = None
    outdoor_temperature_entity: str | None = None
    target_source: str = "none"
    diagnostic_unit: UnitOfTemperature | None = None


def get_temperature_from_state(
    state: State | None,
    target_unit: UnitOfTemperature | str | None = None,
) -> float | None:
    """Extract temperature value from a sensor state.

    Args:
        state: The state object for the temperature sensor.

    Returns:
        The temperature as a float, or None if unavailable/invalid.
    """
    if state is None:
        return None

    if state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
        return None

    try:
        temperature = float(state.state)
    except (ValueError, TypeError):
        return None

    source_unit = state.attributes.get("unit_of_measurement")
    if (
        target_unit is not None
        and source_unit in (UnitOfTemperature.CELSIUS, UnitOfTemperature.FAHRENHEIT)
        and source_unit != target_unit
    ):
        try:
            return TemperatureConverter.convert(temperature, source_unit, target_unit)
        except (ValueError, TypeError):
            return temperature

    return temperature


def infer_temperature_unit_from_targets(
    *targets: float | None,
    fallback: UnitOfTemperature | str = UnitOfTemperature.FAHRENHEIT,
) -> UnitOfTemperature | str:
    """Infer Fahrenheit/Celsius from configured target values."""
    usable_targets = [target for target in targets if target is not None]
    if not usable_targets:
        return fallback

    if any(target > 45 for target in usable_targets):
        return UnitOfTemperature.FAHRENHEIT
    return UnitOfTemperature.CELSIUS


def aggregate_room_temperature(
    readings: dict[str, float], mode: HVACMode | None,
    aggregation: str = SATIATION_AGGREGATION_EXTREMUM,
) -> tuple[str | None, float | None]:
    """Aggregate room readings, choosing a representative sensor."""
    if not readings:
        return None, None
    if aggregation == SATIATION_AGGREGATION_AVERAGE or mode not in (HVACMode.HEAT, HVACMode.COOL):
        avg = sum(readings.values()) / len(readings)
        return min(readings, key=lambda sensor: abs(readings[sensor] - avg)), avg
    if mode == HVACMode.HEAT:
        return max(readings.items(), key=lambda item: item[1])
    return min(readings.items(), key=lambda item: item[1])


def default_outdoor_anchors(effective_unit: str) -> tuple[float, float, float, float]:
    """Return the heating and cooling outdoor anchors for the control unit."""
    if effective_unit == UnitOfTemperature.CELSIUS:
        return (DEFAULT_HEATING_OVERSHOOT_OUTDOOR_MILD_C, DEFAULT_HEATING_OVERSHOOT_OUTDOOR_COLD_C,
                DEFAULT_COOLING_OVERSHOOT_OUTDOOR_MILD_C, DEFAULT_COOLING_OVERSHOOT_OUTDOOR_HOT_C)
    return (DEFAULT_HEATING_OVERSHOOT_OUTDOOR_MILD_F, DEFAULT_HEATING_OVERSHOOT_OUTDOOR_COLD_F,
            DEFAULT_COOLING_OVERSHOOT_OUTDOOR_MILD_F, DEFAULT_COOLING_OVERSHOOT_OUTDOOR_HOT_F)


def compute_effective_overshoot(
    mode: HVACMode, *, base: float, max_overshoot: float, mild_anchor: float,
    extreme_anchor: float, outdoor_temp: float | None,
) -> tuple[float, str]:
    """Compute house overshoot from outdoor conditions."""
    base = max(0.0, min(base, MAX_OVERSHOOT))
    max_overshoot = max(0.0, min(max_overshoot, MAX_OVERSHOOT))
    if mode not in (HVACMode.HEAT, HVACMode.COOL) or (base == 0.0 and max_overshoot == 0.0):
        return 0.0, "disabled"
    if max_overshoot <= base:
        return base, "static"
    if outdoor_temp is None:
        return base, "outdoor_unavailable"
    if mode == HVACMode.HEAT and extreme_anchor < mild_anchor:
        fraction = (mild_anchor - outdoor_temp) / (mild_anchor - extreme_anchor)
    elif mode == HVACMode.COOL and extreme_anchor > mild_anchor:
        fraction = (outdoor_temp - mild_anchor) / (extreme_anchor - mild_anchor)
    else:
        return base, "static"
    fraction = max(0.0, min(1.0, fraction))
    return round(min(base + fraction * (max_overshoot - base), MAX_OVERSHOOT), 3), "outdoor_scaled"


def resolve_room_overshoot(
    mode: HVACMode, area_id: str, house_overshoot: float,
    area_overshoot_caps: dict[str, tuple[float | None, float | None]] | None,
) -> float:
    """Tighten house overshoot for an individual area."""
    if house_overshoot <= 0.0:
        return 0.0
    heat_cap, cool_cap = (area_overshoot_caps or {}).get(area_id, (None, None))
    cap = heat_cap if mode == HVACMode.HEAT else cool_cap if mode == HVACMode.COOL else None
    return house_overshoot if cap is None else max(0.0, min(house_overshoot, cap))


def compute_heat_turn_off_threshold(
    target_low: float, overshoot: float, target_high: float | None, deadband: float,
) -> float | None:
    """Return a heating turn-off threshold safely below the cooling target."""
    raw = target_low + overshoot
    if target_high is not None:
        upper = target_high - max(deadband, 0.1)
        if upper <= target_low - deadband:
            return None
        return min(raw, upper)
    return raw


def compute_cool_turn_off_threshold(
    target_high: float, overshoot: float, target_low: float | None, deadband: float,
) -> float | None:
    """Return a cooling turn-off threshold safely above the heating target."""
    raw = target_high - overshoot
    if target_low is not None:
        lower = target_low + max(deadband, 0.1)
        if lower >= target_high + deadband:
            return None
        return max(raw, lower)
    return raw


def is_room_satiated_for_heat(
    readings: dict[str, float], target: float, deadband: float,
    aggregation: str = SATIATION_AGGREGATION_EXTREMUM,
) -> tuple[bool, str | None, float | None]:
    """Check if a room is satiated for heating mode.

    A room is satiated for heating when ANY sensor reads at or above
    (target - deadband).

    Args:
        readings: Dict of sensor_id -> temperature.
        target: Target temperature.
        deadband: Temperature deadband/hysteresis.

    Returns:
        Tuple of (is_satiated, determining_sensor, determining_temp).
    """
    if not readings:
        return False, None, None

    threshold = target - deadband

    # Find the warmest sensor (most likely to be satiated)
    warmest_sensor, warmest_temp = aggregate_room_temperature(readings, HVACMode.HEAT, aggregation)

    if warmest_temp >= threshold:
        return True, warmest_sensor, warmest_temp

    return False, warmest_sensor, warmest_temp


def is_room_satiated_for_cool(
    readings: dict[str, float], target: float, deadband: float,
    aggregation: str = SATIATION_AGGREGATION_EXTREMUM,
) -> tuple[bool, str | None, float | None]:
    """Check if a room is satiated for cooling mode.

    A room is satiated for cooling when ANY sensor reads at or below
    (target + deadband).

    Args:
        readings: Dict of sensor_id -> temperature.
        target: Target temperature.
        deadband: Temperature deadband/hysteresis.

    Returns:
        Tuple of (is_satiated, determining_sensor, determining_temp).
    """
    if not readings:
        return False, None, None

    threshold = target + deadband

    # Find the coolest sensor (most likely to be satiated)
    coolest_sensor, coolest_temp = aggregate_room_temperature(readings, HVACMode.COOL, aggregation)

    if coolest_temp <= threshold:
        return True, coolest_sensor, coolest_temp

    return False, coolest_sensor, coolest_temp


def is_room_satiated_for_heat_cool(
    readings: dict[str, float],
    target_low: float,
    target_high: float,
    deadband: float,
    aggregation: str = SATIATION_AGGREGATION_EXTREMUM,
) -> tuple[bool, str | None, float | None]:
    """Check if a room is satiated for heat_cool (auto) mode.

    A room is satiated when:
    - Any sensor is at or above (target_low - deadband) for heating, AND
    - Any sensor is at or below (target_high + deadband) for cooling

    In practice, if any sensor is within the comfortable range, we're satiated.

    Args:
        readings: Dict of sensor_id -> temperature.
        target_low: Lower target (heating setpoint).
        target_high: Upper target (cooling setpoint).
        deadband: Temperature deadband/hysteresis.

    Returns:
        Tuple of (is_satiated, determining_sensor, determining_temp).
    """
    if not readings:
        return False, None, None

    heat_threshold = target_low - deadband
    cool_threshold = target_high + deadband
    if aggregation == SATIATION_AGGREGATION_AVERAGE:
        sensor, temp = aggregate_room_temperature(readings, HVACMode.HEAT_COOL, aggregation)
        return heat_threshold <= temp <= cool_threshold, sensor, temp

    # Find the sensor closest to the comfortable range
    # A room is satiated if any sensor is in the comfortable zone
    for sensor_id, temp in readings.items():
        if heat_threshold <= temp <= cool_threshold:
            return True, sensor_id, temp

    # Not satiated - return the sensor closest to the range
    def distance_to_range(temp: float) -> float:
        if temp < heat_threshold:
            return heat_threshold - temp
        elif temp > cool_threshold:
            return temp - cool_threshold
        return 0

    closest = min(readings.items(), key=lambda x: distance_to_range(x[1]))
    return False, closest[0], closest[1]


def infer_effective_hvac_mode(
    all_sensor_readings: dict[str, float],
    target_temp_low: float | None,
    target_temp_high: float | None,
) -> HVACMode | None:
    """Infer whether we're closer to needing heat or cooling.

    When HVAC is off (idle), we look at all temperature sensors and determine
    whether on average we're closer to needing heating or cooling. This is used
    for intelligent satiation evaluation and mode selection during shoulder
    seasons (spring/fall) when HVAC may bounce between modes.

    Args:
        all_sensor_readings: Dict of sensor_id -> temperature for ALL sensors.
        target_temp_low: The heating target temperature.
        target_temp_high: The cooling target temperature.

    Returns:
        HVACMode.HEAT if we're closer to needing heat,
        HVACMode.COOL if we're closer to needing cooling,
        None if we can't determine (no readings or no targets).
    """
    if target_temp_low is None or target_temp_high is None:
        return None

    if not all_sensor_readings:
        return None

    # Calculate average temperature across all sensors
    all_temps = list(all_sensor_readings.values())
    avg_temp = sum(all_temps) / len(all_temps)

    # Calculate distance to each target
    # Positive distance_to_heat means we're below heating target (need heat)
    # Positive distance_to_cool means we're above cooling target (need cool)
    distance_to_heat = target_temp_low - avg_temp  # Positive if cold
    distance_to_cool = avg_temp - target_temp_high  # Positive if hot

    _LOGGER.debug(
        "Infer HVAC mode: avg_temp=%.2f, target_low=%.2f, target_high=%.2f, "
        "distance_to_heat=%.2f, distance_to_cool=%.2f",
        avg_temp,
        target_temp_low,
        target_temp_high,
        distance_to_heat,
        distance_to_cool,
    )

    # If we're in the comfort zone (between targets), use whichever
    # boundary we're closer to
    if distance_to_heat <= 0 and distance_to_cool <= 0:
        # We're within the comfort band - compare absolute distances to boundaries
        if abs(distance_to_heat) < abs(distance_to_cool):
            # Closer to heating threshold
            return HVACMode.HEAT
        else:
            # Closer to cooling threshold
            return HVACMode.COOL
    elif distance_to_heat > 0:
        # We're below heating target - need heat
        return HVACMode.HEAT
    else:
        # We're above cooling target - need cool
        return HVACMode.COOL


def determine_rooms_need_mode(
    room_states: dict[str, RoomTemperatureState],
    target_temp_low: float,
    target_temp_high: float,
    deadband: float,
    heating_critical_offset: float = 3.0,
    cooling_critical_offset: float = 3.0,
) -> tuple[bool, bool]:
    """Determine what conditioning mode rooms need based on absolute temperature.

    This function checks rooms to determine what mode they need based on 
    absolute temperature vs thresholds. This is used for consensus logic to 
    detect anomalies like "house is warm but the active room is cold".

    The key insight is that satiation status is mode-dependent (a cold room is
    "satiated" in COOL mode), but for consensus we need mode-independent
    analysis of what rooms truly need.

    Considers:
    - Active rooms: Check if they need conditioning (temp vs comfort thresholds)
    - Inactive rooms: Check if they're in critical temp range (extreme temps)

    The is_critical flag on room_state is mode-dependent (set during room 
    evaluation for a specific mode), so we re-evaluate critical thresholds
    here in a mode-independent way.

    Args:
        room_states: Dict of area_id -> RoomTemperatureState.
        target_temp_low: Heating target temperature.
        target_temp_high: Cooling target temperature.
        deadband: Temperature deadband.
        heating_critical_offset: Degrees below target for critical heating.
        cooling_critical_offset: Degrees above target for critical cooling.

    Returns:
        Tuple of (any_need_heat, any_need_cool).
    """
    need_heat = False
    need_cool = False

    for room_state in room_states.values():
        if room_state.cycle_latched:
            if room_state.cycle_latched_mode == HVACMode.HEAT:
                need_heat = True
            elif room_state.cycle_latched_mode == HVACMode.COOL:
                need_cool = True
        if room_state.is_critical and room_state.critical_hold_mode is not None:
            if room_state.critical_hold_mode == HVACMode.HEAT:
                need_heat = True
            elif room_state.critical_hold_mode == HVACMode.COOL:
                need_cool = True
        if room_state.determining_temperature is None:
            continue

        temp = room_state.determining_temperature
        room_low = (
            room_state.target_temp_low
            if room_state.target_temp_low is not None
            else target_temp_low
        )
        room_high = (
            room_state.target_temp_high
            if room_state.target_temp_high is not None
            else target_temp_high
        )

        # Comfort thresholds for active rooms
        heat_threshold = room_low - deadband
        cool_threshold = room_high + deadband

        # Critical thresholds for inactive rooms (mode-independent)
        heat_critical_threshold = room_low - heating_critical_offset
        cool_critical_threshold = room_high + cooling_critical_offset

        # For active rooms, check against comfort thresholds
        if room_state.is_active:
            if temp < heat_threshold:
                need_heat = True
            elif temp > cool_threshold:
                need_cool = True
        # For inactive rooms, check against CRITICAL thresholds (mode-independent)
        # This catches rooms like a cold basement even when we inferred COOL mode
        else:
            if temp < heat_critical_threshold:
                need_heat = True
            elif temp > cool_critical_threshold:
                need_cool = True

    return need_heat, need_cool


class ThermostatController:
    """Controller for thermostat based on room occupancy and temperatures.

    This class coordinates between:
    - Room occupancy tracking (which rooms are active)
    - Temperature sensor readings
    - Thermostat state and target temperatures
    - Cycle protection timers

    It determines when the thermostat should be on or off based on whether
    all active rooms have reached their target temperature.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        thermostat_entity_id: str,
        occupancy_tracker: RoomOccupancyTracker,
        entry_id: str | None = None,
        temperature_deadband: float = DEFAULT_TEMPERATURE_DEADBAND,
        min_cycle_on_minutes: int = DEFAULT_MIN_CYCLE_ON_MINUTES,
        min_cycle_off_minutes: int = DEFAULT_MIN_CYCLE_OFF_MINUTES,
        unoccupied_heating_threshold: float = DEFAULT_UNOCCUPIED_HEATING_THRESHOLD,
        unoccupied_cooling_threshold: float = DEFAULT_UNOCCUPIED_COOLING_THRESHOLD,
        heating_boost_offset: float = DEFAULT_HEATING_BOOST_OFFSET,
        cooling_boost_offset: float = DEFAULT_COOLING_BOOST_OFFSET,
        area_thermostats_getter: callable | None = None,
        global_thermostat_getter: callable | None = None,
        temperature_unit: str = UnitOfTemperature.FAHRENHEIT,
        satiation_aggregation: str = SATIATION_AGGREGATION_EXTREMUM,
        heating_overshoot: float = 0.0,
        heating_overshoot_max: float = 0.0,
        cooling_overshoot: float = 0.0,
        cooling_overshoot_max: float = 0.0,
        heating_overshoot_outdoor_mild: float | None = None,
        heating_overshoot_outdoor_cold: float | None = None,
        cooling_overshoot_outdoor_mild: float | None = None,
        cooling_overshoot_outdoor_hot: float | None = None,
        critical_recovery_hysteresis: float = 0.0,
        area_overshoot_caps: dict[str, tuple[float | None, float | None]] | None = None,
    ) -> None:
        """Initialize the thermostat controller.

        Args:
            hass: The Home Assistant instance.
            thermostat_entity_id: Entity ID of the thermostat to control.
            occupancy_tracker: RoomOccupancyTracker instance for occupancy data.
            entry_id: Config entry ID for storage key uniqueness.
            temperature_deadband: Temperature buffer to prevent cycling.
            min_cycle_on_minutes: Minimum time thermostat must stay on.
            min_cycle_off_minutes: Minimum time thermostat must stay off.
            unoccupied_heating_threshold: Degrees below heat target that triggers
                heating in unoccupied rooms.
            unoccupied_cooling_threshold: Degrees above cool target that triggers
                cooling in unoccupied rooms.
            heating_boost_offset: Degrees to add to the heat setpoint when turning on.
                This ensures the physical thermostat calls for heat.
            cooling_boost_offset: Degrees to subtract from cool setpoint when turning on.
                This ensures the physical thermostat calls for cooling.
            area_thermostats_getter: Callback to get dict of area_id -> AreaVirtualThermostat.
            global_thermostat_getter: Callback to get the GlobalVirtualThermostat.
        """
        self.hass = hass
        self.thermostat_entity_id = thermostat_entity_id
        self.occupancy_tracker = occupancy_tracker
        self._entry_id = entry_id
        self._area_thermostats_getter = area_thermostats_getter
        self._global_thermostat_getter = global_thermostat_getter

        self._temperature_deadband = temperature_deadband
        self._temperature_unit = temperature_unit
        self.satiation_aggregation = satiation_aggregation
        self.heating_overshoot = heating_overshoot
        self.heating_overshoot_max = heating_overshoot_max
        self.cooling_overshoot = cooling_overshoot
        self.cooling_overshoot_max = cooling_overshoot_max
        self.heating_overshoot_outdoor_mild = heating_overshoot_outdoor_mild
        self.heating_overshoot_outdoor_cold = heating_overshoot_outdoor_cold
        self.cooling_overshoot_outdoor_mild = cooling_overshoot_outdoor_mild
        self.cooling_overshoot_outdoor_hot = cooling_overshoot_outdoor_hot
        self.critical_recovery_hysteresis = critical_recovery_hysteresis
        self._area_overshoot_caps = area_overshoot_caps or {}
        self._cycle: CycleLatch | None = None
        self._cycle_suppressed_mode: HVACMode | None = None
        self._critical_latch: dict[str, str] = {}
        self._critical_hold_areas: list[str] = []
        self._state_dirty = False
        self._target_source = "none"
        self._outdoor_temperature_entity: str | None = None
        self._outdoor_temperature: float | None = None
        self._diagnostic_unit = temperature_unit
        self._min_cycle_on_minutes = min_cycle_on_minutes
        self._min_cycle_off_minutes = min_cycle_off_minutes
        self._unoccupied_heating_threshold = unoccupied_heating_threshold
        self._unoccupied_cooling_threshold = unoccupied_cooling_threshold
        self._heating_boost_offset = heating_boost_offset
        self._cooling_boost_offset = cooling_boost_offset

        # State tracking
        self._is_paused_by_contact_sensors = False
        self._last_on_time: datetime | None = None
        self._last_off_time: datetime | None = None
        self._current_thermostat_on: bool = False
        self._we_turned_off: bool = False  # Track if integration turned off thermostat
        self._previous_hvac_mode: str | None = None  # Track mode before we turned off

        # Fan mode tracking
        self._previous_fan_mode: str | None = None  # Track fan mode before we changed it
        self._we_changed_fan_mode: bool = False  # Track if we changed fan mode

        # Stored target temperatures (captured when thermostat is ON)
        self._stored_target_temp: float | None = None
        self._stored_target_temp_low: float | None = None
        self._stored_target_temp_high: float | None = None

        # Storage for persisting state across restarts
        if entry_id:
            self._store: Store | None = Store(
                hass,
                THERMOSTAT_STORAGE_VERSION,
                f"{THERMOSTAT_STORAGE_KEY}.{entry_id}",
            )
        else:
            self._store = None

        # Listeners
        self._unsub_thermostat_state_change: callable | None = None
        self._unsub_temp_sensor_state_change: callable | None = None
        self._update_callbacks: list[callable] = []

    @property
    def active_cycle_mode(self) -> HVACMode | None:
        """Return the mode of an active overshoot cycle."""
        return self._cycle.mode if self._cycle else None

    def get_latched_critical_mode(self, area_id: str) -> str | None:
        """Read a committed critical latch without changing state."""
        return self._critical_latch.get(area_id)

    def note_active_hvac_action(self, now: datetime) -> None:
        """Record physical activity without dirtying persistence on every tick."""
        if self._cycle is not None:
            self._cycle.last_active_action_at = now

    def _schedule_hysteresis_save(self) -> None:
        if self._store is not None:
            self._store.async_delay_save(self._build_state_payload, 10)

    def commit_hysteresis_state(self, state: ThermostatState, now: datetime | None = None) -> None:
        """Commit an evaluation's proposed hysteresis state."""
        dirty = False
        self._outdoor_temperature_entity = state.outdoor_temperature_entity
        self._outdoor_temperature = state.outdoor_temperature
        self._diagnostic_unit = (
            state.diagnostic_unit
            if state.diagnostic_unit is not None
            else infer_temperature_unit_from_targets(
                state.target_temperature, state.target_temp_low, state.target_temp_high, fallback=self._temperature_unit
            )
        )
        if state.proposed_cycle_action == "clear":
            if self._cycle is not None:
                self._cycle = None
                dirty = True
        elif state.proposed_cycle_action == "start" and state.proposed_cycle is not None:
            if self._cycle != state.proposed_cycle:
                self._cycle = state.proposed_cycle
                dirty = True
        elif (
            state.proposed_cycle is not None
            and self._cycle is not None
            and state.proposed_last_active_action_at is not None
        ):
            self._cycle.last_active_action_at = state.proposed_last_active_action_at
        self._cycle_suppressed_mode = state.proposed_cycle_suppressed_mode
        self._critical_hold_areas = [
            area_id for area_id, room in state.room_states.items() if room.critical_hold
        ]
        if self._critical_latch != state.proposed_critical_latch:
            self._critical_latch = dict(state.proposed_critical_latch)
            dirty = True
        if dirty:
            self._state_dirty = True
            self._schedule_hysteresis_save()

    def get_hysteresis_diagnostics(self) -> dict[str, Any]:
        """Return committed hysteresis diagnostics."""
        cycle = self._cycle
        heat_mild, heat_cold, cool_mild, cool_hot = default_outdoor_anchors(self._diagnostic_unit)
        heat_os, heat_source = compute_effective_overshoot(
            HVACMode.HEAT, base=self.heating_overshoot, max_overshoot=self.heating_overshoot_max,
            mild_anchor=self.heating_overshoot_outdoor_mild if self.heating_overshoot_outdoor_mild is not None else heat_mild,
            extreme_anchor=self.heating_overshoot_outdoor_cold if self.heating_overshoot_outdoor_cold is not None else heat_cold,
            outdoor_temp=self._outdoor_temperature,
        )
        cool_os, cool_source = compute_effective_overshoot(
            HVACMode.COOL, base=self.cooling_overshoot, max_overshoot=self.cooling_overshoot_max,
            mild_anchor=self.cooling_overshoot_outdoor_mild if self.cooling_overshoot_outdoor_mild is not None else cool_mild,
            extreme_anchor=self.cooling_overshoot_outdoor_hot if self.cooling_overshoot_outdoor_hot is not None else cool_hot,
            outdoor_temp=self._outdoor_temperature,
        )
        return {
            "satiation_aggregation": self.satiation_aggregation,
            "cycle_mode": cycle.mode.value if cycle else None,
            "cycle_started_at": cycle.started_at.isoformat() if cycle else None,
            "cycle_overshoot": cycle.overshoot if cycle else None,
            "overshoot_source": cycle.overshoot_source if cycle else None,
            "outdoor_temperature": self._outdoor_temperature if self._outdoor_temperature is not None else (cycle.outdoor_temperature if cycle else None),
            "outdoor_temperature_entity": self._outdoor_temperature_entity,
            "critical_hold_areas": list(self._critical_hold_areas),
            "effective_heating_overshoot": heat_os,
            "effective_cooling_overshoot": cool_os,
            "heating_overshoot_source": heat_source,
            "cooling_overshoot_source": cool_source,
        }

    def _apply_critical_hysteresis(
        self, room: RoomTemperatureState, hvac_mode: HVACMode,
        target: float | None, low: float | None, high: float | None,
        previous: str | None = None,
    ) -> str | None:
        """Evaluate critical protection and return the proposed latch direction."""
        if not room.sensor_readings or self.critical_recovery_hysteresis <= 0:
            return None
        h = self.critical_recovery_hysteresis
        if hvac_mode == HVACMode.HEAT and target is None:
            target = low
        if hvac_mode == HVACMode.COOL and target is None:
            target = high
        if hvac_mode == HVACMode.HEAT and target is not None:
            directions = [(HVACMode.HEAT, target, max(room.sensor_readings.items(), key=lambda x: x[1]))]
        elif hvac_mode == HVACMode.COOL and target is not None:
            directions = [(HVACMode.COOL, target, min(room.sensor_readings.items(), key=lambda x: x[1]))]
        elif hvac_mode == HVACMode.HEAT_COOL and low is not None and high is not None:
            directions = [
                (HVACMode.HEAT, low, min(room.sensor_readings.items(), key=lambda x: x[1])),
                (HVACMode.COOL, high, max(room.sensor_readings.items(), key=lambda x: x[1])),
            ]
        else:
            return None
        evaluated: list[tuple[HVACMode, float, str, float, float, float, float, str, float]] = []
        for direction, goal, (sensor, temp) in directions:
            if direction == HVACMode.HEAT:
                threshold = self._unoccupied_heating_threshold
                trigger = goal - threshold
                release = min(trigger + h, goal - self._temperature_deadband)
                label = "below heat target"
                delta = goal - temp
            else:
                threshold = self._unoccupied_cooling_threshold
                trigger = goal + threshold
                release = max(trigger - h, goal + self._temperature_deadband)
                label = "above cool target"
                delta = temp - goal
            evaluated.append((direction, goal, sensor, temp, threshold, trigger, release, label, delta))

        # Pass 1: Active critical trips always take precedence over opposite-direction recovery holds,
        # and an ongoing trip is never marked as a recovery hold.
        for direction, goal, sensor, temp, threshold, trigger, _release, label, delta in evaluated:
            tripped = temp < trigger if direction == HVACMode.HEAT else temp > trigger
            if tripped:
                room.is_critical = True
                room.critical_hold = False
                room.critical_hold_mode = direction
                room.critical_release_temperature = None
                room.critical_reason = (
                    f"Temperature {temp:.1f}° is {delta:.1f}° {label} {goal:.1f}° "
                    f"(threshold: {threshold:.1f}°)"
                )
                if hvac_mode == HVACMode.HEAT_COOL:
                    room.determining_sensor = sensor
                    room.determining_temperature = temp
                return direction.value if h > 0 else None

        # Pass 2: Recovery holds apply only when no direction is actively tripped.
        for direction, goal, sensor, temp, threshold, _trigger, release, label, delta in evaluated:
            held = (
                h > 0 and previous == "heat" and temp < release
                if direction == HVACMode.HEAT
                else h > 0 and previous == "cool" and temp > release
            )
            if held:
                room.is_critical = True
                room.critical_hold = True
                room.critical_hold_mode = direction
                room.critical_release_temperature = release
                room.critical_reason = (
                    f"Temperature {temp:.1f}° is {delta:.1f}° {label} {goal:.1f}° "
                    f"(threshold: {threshold:.1f}°) (recovering until {release:.1f}°)"
                )
                if hvac_mode == HVACMode.HEAT_COOL:
                    room.determining_sensor = sensor
                    room.determining_temperature = temp
                return direction.value
        return None

    @property
    def temperature_deadband(self) -> float:
        """Return the temperature deadband."""
        return self._temperature_deadband

    @temperature_deadband.setter
    def temperature_deadband(self, value: float) -> None:
        """Set the temperature deadband."""
        self._temperature_deadband = value

    @property
    def min_cycle_on_minutes(self) -> int:
        """Return minimum on-cycle time in minutes."""
        return self._min_cycle_on_minutes

    @min_cycle_on_minutes.setter
    def min_cycle_on_minutes(self, value: int) -> None:
        """Set minimum on-cycle time in minutes."""
        self._min_cycle_on_minutes = value

    @property
    def min_cycle_off_minutes(self) -> int:
        """Return minimum off-cycle time in minutes."""
        return self._min_cycle_off_minutes

    @min_cycle_off_minutes.setter
    def min_cycle_off_minutes(self, value: int) -> None:
        """Set minimum off-cycle time in minutes."""
        self._min_cycle_off_minutes = value

    @property
    def unoccupied_heating_threshold(self) -> float:
        """Return the unoccupied heating threshold."""
        return self._unoccupied_heating_threshold

    @unoccupied_heating_threshold.setter
    def unoccupied_heating_threshold(self, value: float) -> None:
        """Set the unoccupied heating threshold."""
        self._unoccupied_heating_threshold = value

    @property
    def unoccupied_cooling_threshold(self) -> float:
        """Return the unoccupied cooling threshold."""
        return self._unoccupied_cooling_threshold

    @unoccupied_cooling_threshold.setter
    def unoccupied_cooling_threshold(self, value: float) -> None:
        """Set the unoccupied cooling threshold."""
        self._unoccupied_cooling_threshold = value

    @property
    def heating_boost_offset(self) -> float:
        """Return the heating boost offset."""
        return self._heating_boost_offset

    @heating_boost_offset.setter
    def heating_boost_offset(self, value: float) -> None:
        """Set the heating boost offset."""
        self._heating_boost_offset = value

    @property
    def cooling_boost_offset(self) -> float:
        """Return the cooling boost offset."""
        return self._cooling_boost_offset

    @cooling_boost_offset.setter
    def cooling_boost_offset(self, value: float) -> None:
        """Set the cooling boost offset."""
        self._cooling_boost_offset = value

    @property
    def is_paused_by_contact_sensors(self) -> bool:
        """Return whether thermostat is paused due to open contact sensors."""
        return self._is_paused_by_contact_sensors

    def set_paused_by_contact_sensors(self, paused: bool) -> None:
        """Set whether thermostat is paused due to open contact sensors.

        When paused by contact sensors, the thermostat controller will not
        take any actions - contact sensor pause takes priority.

        Args:
            paused: True if contact sensors have paused the thermostat.
        """
        self._is_paused_by_contact_sensors = paused
        _LOGGER.debug("Contact sensor pause state: %s", paused)

    def get_thermostat_state(self) -> tuple[HVACMode | None, bool]:
        """Get the current thermostat HVAC mode and on/off state.

        Returns:
            Tuple of (hvac_mode, is_on).
        """
        state = self.hass.states.get(self.thermostat_entity_id)
        if state is None:
            return None, False

        try:
            hvac_mode = HVACMode(state.state)
            is_on = hvac_mode != HVACMode.OFF
            return hvac_mode, is_on
        except ValueError:
            return None, False

    def supports_fan_mode(self) -> bool:
        """Check if the thermostat supports fan mode control.

        Returns:
            True if the thermostat supports fan mode.
        """
        state = self.hass.states.get(self.thermostat_entity_id)
        if state is None:
            return False

        supported_features = state.attributes.get(ATTR_SUPPORTED_FEATURES, 0)
        return bool(supported_features & ClimateEntityFeature.FAN_MODE)

    def get_fan_mode(self) -> str | None:
        """Get the current fan mode.

        Returns:
            The current fan mode string, or None if unavailable.
        """
        state = self.hass.states.get(self.thermostat_entity_id)
        if state is None:
            return None

        return state.attributes.get(ATTR_FAN_MODE)

    def get_available_fan_modes(self) -> list[str]:
        """Get the list of available fan modes.

        Returns:
            List of available fan mode strings.
        """
        state = self.hass.states.get(self.thermostat_entity_id)
        if state is None:
            return []

        return state.attributes.get(ATTR_FAN_MODES, [])

    def _get_best_fan_on_mode(self) -> str | None:
        """Get the best fan mode to use when turning fan on.

        Prefers 'on' but falls back to other high-airflow modes.

        Returns:
            The fan mode to use, or None if no suitable mode found.
        """
        available = self.get_available_fan_modes()
        if not available:
            return None

        # Preference order for "fan on" modes
        preferred = [FAN_MODE_ON, "high", "medium", "low"]
        for mode in preferred:
            if mode in available:
                return mode

        # Return first available if none of the preferred modes exist
        return available[0] if available else None

    def _get_best_fan_off_mode(self) -> str | None:
        """Get the best fan mode to use when turning fan off/auto.

        Prefers 'auto' but falls back to 'off'.

        Returns:
            The fan mode to use, or None if no suitable mode found.
        """
        available = self.get_available_fan_modes()
        if not available:
            return None

        # Preference order for "fan off/auto" modes
        preferred = [FAN_MODE_AUTO, FAN_MODE_OFF]
        for mode in preferred:
            if mode in available:
                return mode

        return None

    def get_target_temperatures(
        self,
        hvac_mode_override: HVACMode | None = None,
    ) -> tuple[float | None, float | None, float | None]:
        """Get target temperatures from the global virtual thermostat.

        The global virtual thermostat aggregates targets from all area thermostats:
        - Heating target = MAX of all area heating targets
        - Cooling target = MIN of all area cooling targets

        When away mode is active, returns the effective (adjusted) temperatures.

        Falls back to physical thermostat if global virtual thermostat is not available.

        Args:
            hvac_mode_override: If provided, use this HVAC mode instead of the
                current thermostat mode for computing target_temp. This is used
                when the thermostat is OFF but we want to evaluate satiation
                based on the previous/intended mode.

        Returns:
            Tuple of (target_temperature, target_temp_low, target_temp_high).
            - target_temperature: Used for HEAT or COOL mode
            - target_temp_low: Heating setpoint for HEAT_COOL mode
            - target_temp_high: Cooling setpoint for HEAT_COOL mode
        """
        # First, try to get targets from the global virtual thermostat
        if self._global_thermostat_getter:
            global_thermostat = self._global_thermostat_getter()
            if global_thermostat is not None:
                self._target_source = "virtual"
                # Use effective temps which include away mode adjustment
                target_temp_low = global_thermostat.effective_target_temp_low
                target_temp_high = global_thermostat.effective_target_temp_high

                # For HEAT/COOL modes, use low/high respectively
                # Use override if provided, otherwise check current HVAC mode
                if hvac_mode_override is not None:
                    hvac_mode = hvac_mode_override
                else:
                    hvac_mode, _ = self.get_thermostat_state()
                
                if hvac_mode == HVACMode.HEAT:
                    target_temp = target_temp_low
                elif hvac_mode == HVACMode.COOL:
                    target_temp = target_temp_high
                else:
                    # For HEAT_COOL or other modes, use midpoint
                    target_temp = (target_temp_low + target_temp_high) / 2 if target_temp_low and target_temp_high else None

                _LOGGER.debug(
                    "Using global virtual thermostat targets: temp=%s, low=%s, high=%s (mode=%s)",
                    target_temp,
                    target_temp_low,
                    target_temp_high,
                    hvac_mode,
                )
                return target_temp, target_temp_low, target_temp_high

        # Fall back to physical thermostat
        state = self.hass.states.get(self.thermostat_entity_id)
        if state is None:
            self._target_source = "none"
            return None, None, None

        attrs = state.attributes

        target_temp = attrs.get(ATTR_TEMPERATURE)
        target_temp_low = attrs.get(ATTR_TARGET_TEMP_LOW)
        target_temp_high = attrs.get(ATTR_TARGET_TEMP_HIGH)

        # Convert to float if present
        if target_temp is not None:
            try:
                target_temp = float(target_temp)
            except (ValueError, TypeError):
                target_temp = None

        if target_temp_low is not None:
            try:
                target_temp_low = float(target_temp_low)
            except (ValueError, TypeError):
                target_temp_low = None

        if target_temp_high is not None:
            try:
                target_temp_high = float(target_temp_high)
            except (ValueError, TypeError):
                target_temp_high = None

        # If we have valid values, store them for when thermostat is OFF
        # Also persist to storage whenever values change
        values_changed = False
        if target_temp is not None:
            if self._stored_target_temp != target_temp:
                values_changed = True
            self._stored_target_temp = target_temp
        if target_temp_low is not None:
            if self._stored_target_temp_low != target_temp_low:
                values_changed = True
            self._stored_target_temp_low = target_temp_low
        if target_temp_high is not None:
            if self._stored_target_temp_high != target_temp_high:
                values_changed = True
            self._stored_target_temp_high = target_temp_high

        # Persist to storage if values changed
        if values_changed and self._store:
            self.hass.async_create_task(self._async_save_state())

        # Always use stored values as fallback when thermostat values are unavailable
        # This handles: thermostat OFF, reboot when OFF, or mode without certain targets
        final_target_temp = target_temp if target_temp is not None else self._stored_target_temp
        final_target_temp_low = target_temp_low if target_temp_low is not None else self._stored_target_temp_low
        final_target_temp_high = target_temp_high if target_temp_high is not None else self._stored_target_temp_high
        self._target_source = (
            "physical" if any(value is not None for value in (
                final_target_temp, final_target_temp_low, final_target_temp_high
            )) else "none"
        )

        # When hvac_mode_override is provided, use it to select the correct target_temp
        # This is critical when thermostat is OFF but we've inferred HEAT or COOL mode
        if hvac_mode_override is not None:
            if hvac_mode_override == HVACMode.HEAT and final_target_temp_low is not None:
                final_target_temp = final_target_temp_low
            elif hvac_mode_override == HVACMode.COOL and final_target_temp_high is not None:
                final_target_temp = final_target_temp_high
            elif hvac_mode_override == HVACMode.HEAT_COOL and final_target_temp_low and final_target_temp_high:
                final_target_temp = (final_target_temp_low + final_target_temp_high) / 2

        hvac_mode, _ = self.get_thermostat_state()
        if hvac_mode == HVACMode.OFF or target_temp is None or target_temp_low is None or target_temp_high is None:
            _LOGGER.debug(
                "Using stored/merged target temps: temp=%s, low=%s, high=%s (override=%s)",
                final_target_temp,
                final_target_temp_low,
                final_target_temp_high,
                hvac_mode_override,
            )

        return final_target_temp, final_target_temp_low, final_target_temp_high

    def get_area_target_temperatures(
        self,
        area_id: str,
        hvac_mode_override: HVACMode | None = None,
    ) -> tuple[float | None, float | None, float | None]:
        """Get target temperatures for a specific area.

        This gets the targets from the area's virtual thermostat if available,
        falling back to the physical thermostat's targets if not.

        Each room uses its own virtual thermostat's heat/cool targets for
        satiation and critical temperature evaluation.

        Args:
            area_id: The area to get targets for.
            hvac_mode_override: If provided, use this HVAC mode instead of the
                current thermostat mode for computing target_temp. This is used
                when the thermostat is OFF but we want to evaluate satiation
                based on the previous/intended mode.

        Returns:
            Tuple of (target_temperature, target_temp_low, target_temp_high).
            - target_temperature: Used for HEAT or COOL mode (uses low for heat, high for cool)
            - target_temp_low: Heating setpoint for HEAT_COOL mode
            - target_temp_high: Cooling setpoint for HEAT_COOL mode
        """
        # Try to get targets from the area's virtual thermostat
        if self._area_thermostats_getter:
            area_thermostats = self._area_thermostats_getter()
            if area_thermostats and area_id in area_thermostats:
                area_thermostat = area_thermostats[area_id]
                # Use effective temps which include away mode adjustment
                target_temp_low = area_thermostat.effective_target_temp_low
                target_temp_high = area_thermostat.effective_target_temp_high
                
                # For HEAT mode, target_temp should be target_temp_low
                # For COOL mode, target_temp should be target_temp_high
                # Use override if provided, otherwise check current HVAC mode
                if hvac_mode_override is not None:
                    hvac_mode = hvac_mode_override
                else:
                    hvac_mode, _ = self.get_thermostat_state()
                
                if hvac_mode == HVACMode.HEAT:
                    target_temp = target_temp_low
                elif hvac_mode == HVACMode.COOL:
                    target_temp = target_temp_high
                else:
                    # For HEAT_COOL or other modes, use average (though low/high will be used directly)
                    target_temp = (target_temp_low + target_temp_high) / 2 if target_temp_low and target_temp_high else None
                
                _LOGGER.debug(
                    "Using area %s virtual thermostat targets: low=%s, high=%s, temp=%s (mode=%s)",
                    area_id,
                    target_temp_low,
                    target_temp_high,
                    target_temp,
                    hvac_mode,
                )
                return target_temp, target_temp_low, target_temp_high

        # Fallback: Try to get targets from the entity state (in case registration hasn't completed)
        entry_id = getattr(self, "_entry_id", None)
        if entry_id:
            vtherm_entity_id = f"climate.thermostat_contact_sensors_{area_id}_virtual_thermostat"
            state = self.hass.states.get(vtherm_entity_id)
            if state and state.attributes:
                target_temp_low = state.attributes.get("effective_heat_target")
                target_temp_high = state.attributes.get("effective_cool_target")
                
                if target_temp_low is not None and target_temp_high is not None:
                    # Determine which target to use
                    if hvac_mode_override is not None:
                        hvac_mode = hvac_mode_override
                    else:
                        hvac_mode, _ = self.get_thermostat_state()
                    
                    if hvac_mode == HVACMode.HEAT:
                        target_temp = target_temp_low
                    elif hvac_mode == HVACMode.COOL:
                        target_temp = target_temp_high
                    else:
                        target_temp = (target_temp_low + target_temp_high) / 2
                    
                    _LOGGER.debug(
                        "Using area %s virtual thermostat targets from state: low=%s, high=%s, temp=%s (mode=%s)",
                        area_id,
                        target_temp_low,
                        target_temp_high,
                        target_temp,
                        hvac_mode,
                    )
                    return target_temp, target_temp_low, target_temp_high

        # Fall back to physical thermostat targets
        _LOGGER.debug(
            "No virtual thermostat for area %s, using physical thermostat targets",
            area_id,
        )
        source = self._target_source
        targets = self.get_target_temperatures(hvac_mode_override=hvac_mode_override)
        self._target_source = source
        return targets

    def get_temperature_sensors_for_area(self, area_id: str) -> list[str]:
        """Get list of temperature sensor entity IDs for an area.

        This reads from the occupancy tracker's area configuration.

        Args:
            area_id: The area ID to look up.

        Returns:
            List of temperature sensor entity IDs.
        """
        # The temperature sensors are stored in the area config
        # We need to access them from the coordinator or config
        # For now, we'll return an empty list - this will be connected
        # when integrating with the main coordinator
        return []

    def evaluate_room_satiation(
        self,
        area: AreaOccupancyState,
        temperature_sensors: list[str],
        hvac_mode: HVACMode,
        target_temp: float | None,
        target_temp_low: float | None,
        target_temp_high: float | None,
        previous_critical: str | None = None,
    ) -> RoomTemperatureState:
        """Evaluate whether a room is satiated based on temperature readings.

        Args:
            area: The area occupancy state.
            temperature_sensors: List of temperature sensor entity IDs for this area.
            hvac_mode: Current HVAC mode.
            target_temp: Target temperature (for heat/cool modes).
            target_temp_low: Low target (for heat_cool mode).
            target_temp_high: High target (for heat_cool mode).

        Returns:
            RoomTemperatureState with satiation evaluation.
        """
        room_state = RoomTemperatureState(
            area_id=area.area_id,
            area_name=area.area_name,
            temperature_sensors=temperature_sensors,
            target_temp_low=target_temp_low,
            target_temp_high=target_temp_high,
        )
        if hvac_mode == HVACMode.HEAT and target_temp is not None:
            room_state.turn_on_temperature = target_temp - self._temperature_deadband
        elif hvac_mode == HVACMode.COOL and target_temp is not None:
            room_state.turn_on_temperature = target_temp + self._temperature_deadband
        if hvac_mode == HVACMode.HEAT and target_temp_low is not None:
            room_state.turn_on_temperature = target_temp_low - self._temperature_deadband
        elif hvac_mode == HVACMode.COOL and target_temp_high is not None:
            room_state.turn_on_temperature = target_temp_high + self._temperature_deadband
        if previous_critical is None:
            previous_critical = self.get_latched_critical_mode(area.area_id)
        temperature_unit = infer_temperature_unit_from_targets(
            target_temp,
            target_temp_low,
            target_temp_high,
            fallback=self._temperature_unit,
        )

        # Collect temperature readings from all sensors
        for sensor_id in temperature_sensors:
            state = self.hass.states.get(sensor_id)
            temp = get_temperature_from_state(state, temperature_unit)
            if temp is not None:
                room_state.sensor_readings[sensor_id] = temp

        # Handle no valid readings
        if not room_state.sensor_readings:
            if temperature_sensors:
                room_state.satiation_reason = SatiationReason.ALL_SENSORS_UNAVAILABLE
            else:
                room_state.satiation_reason = SatiationReason.NO_TEMP_SENSORS
            return room_state

        # Helper: compute average temperature when we can't determine satiation
        def set_average_temperature() -> None:
            """Set determining temperature to average of all readings when no target."""
            closest_sensor, avg_temp = aggregate_room_temperature(
                room_state.sensor_readings, None, self.satiation_aggregation
            )
            room_state.determining_sensor = closest_sensor
            room_state.determining_temperature = avg_temp

        # Evaluate satiation based on HVAC mode
        if hvac_mode == HVACMode.HEAT:
            if target_temp is None:
                room_state.satiation_reason = SatiationReason.NO_TARGET_TEMP
                set_average_temperature()
                self._apply_critical_hysteresis(
                    room_state, hvac_mode, target_temp, target_temp_low, target_temp_high, previous_critical
                )
                return room_state

            is_sat, sensor, temp = is_room_satiated_for_heat(
                room_state.sensor_readings, target_temp, self._temperature_deadband,
                self.satiation_aggregation,
            )
            room_state.is_satiated = is_sat
            room_state.determining_sensor = sensor
            room_state.determining_temperature = temp
            room_state.target_temperature = target_temp
            room_state.satiation_reason = (
                SatiationReason.SATIATED if is_sat else SatiationReason.NOT_SATIATED
            )

        elif hvac_mode == HVACMode.COOL:
            if target_temp is None:
                room_state.satiation_reason = SatiationReason.NO_TARGET_TEMP
                set_average_temperature()
                self._apply_critical_hysteresis(
                    room_state, hvac_mode, target_temp, target_temp_low, target_temp_high, previous_critical
                )
                return room_state

            is_sat, sensor, temp = is_room_satiated_for_cool(
                room_state.sensor_readings, target_temp, self._temperature_deadband,
                self.satiation_aggregation,
            )
            room_state.is_satiated = is_sat
            room_state.determining_sensor = sensor
            room_state.determining_temperature = temp
            room_state.target_temperature = target_temp
            room_state.satiation_reason = (
                SatiationReason.SATIATED if is_sat else SatiationReason.NOT_SATIATED
            )

        elif hvac_mode == HVACMode.HEAT_COOL:
            if target_temp_low is None or target_temp_high is None:
                room_state.satiation_reason = SatiationReason.NO_TARGET_TEMP
                set_average_temperature()
                return room_state

            is_sat, sensor, temp = is_room_satiated_for_heat_cool(
                room_state.sensor_readings,
                target_temp_low,
                target_temp_high,
                self._temperature_deadband,
                self.satiation_aggregation,
            )
            room_state.is_satiated = is_sat
            room_state.determining_sensor = sensor
            room_state.determining_temperature = temp
            # For heat_cool, use the midpoint as target for distance calculations
            room_state.target_temperature = (target_temp_low + target_temp_high) / 2
            room_state.satiation_reason = (
                SatiationReason.SATIATED if is_sat else SatiationReason.NOT_SATIATED
            )

        else:
            # For other modes (OFF, FAN_ONLY, etc.), use average temp and consider satiated
            set_average_temperature()
            room_state.is_satiated = True
            room_state.satiation_reason = SatiationReason.SATIATED

        # Evaluate critical status for active rooms as well.
        # Active rooms can be both active and critical (e.g., occupied but too cold/hot).
        # Sensor choice follows the current evaluation trend:
        # - When trending HEAT: use the hottest sensor
        # - When trending COOL: use the coldest sensor
        if hvac_mode == HVACMode.HEAT and target_temp is not None:
            _hottest_sensor, hottest_temp = max(
                room_state.sensor_readings.items(), key=lambda x: x[1]
            )
            critical_threshold = target_temp - self._unoccupied_heating_threshold
            if hottest_temp < critical_threshold:
                room_state.is_critical = True
                room_state.critical_reason = (
                    f"Temperature {hottest_temp:.1f}° is {target_temp - hottest_temp:.1f}° "
                    f"below heat target {target_temp:.1f}° (threshold: {self._unoccupied_heating_threshold:.1f}°)"
                )
        elif hvac_mode == HVACMode.COOL and target_temp is not None:
            _coldest_sensor, coldest_temp = min(
                room_state.sensor_readings.items(), key=lambda x: x[1]
            )
            critical_threshold = target_temp + self._unoccupied_cooling_threshold
            if coldest_temp > critical_threshold:
                room_state.is_critical = True
                room_state.critical_reason = (
                    f"Temperature {coldest_temp:.1f}° is {coldest_temp - target_temp:.1f}° "
                    f"above cool target {target_temp:.1f}° (threshold: {self._unoccupied_cooling_threshold:.1f}°)"
                )
        elif hvac_mode == HVACMode.HEAT_COOL and target_temp_low is not None and target_temp_high is not None:
            _coldest_sensor, coldest_temp = min(
                room_state.sensor_readings.items(), key=lambda x: x[1]
            )
            _warmest_sensor, warmest_temp = max(
                room_state.sensor_readings.items(), key=lambda x: x[1]
            )
            heat_critical_threshold = target_temp_low - self._unoccupied_heating_threshold
            cool_critical_threshold = target_temp_high + self._unoccupied_cooling_threshold
            
            if coldest_temp < heat_critical_threshold:
                room_state.is_critical = True
                room_state.critical_reason = (
                    f"Temperature {coldest_temp:.1f}° is {target_temp_low - coldest_temp:.1f}° "
                    f"below heat target {target_temp_low:.1f}° (threshold: {self._unoccupied_heating_threshold:.1f}°)"
                )
            elif warmest_temp > cool_critical_threshold:
                room_state.is_critical = True
                room_state.critical_reason = (
                    f"Temperature {warmest_temp:.1f}° is {warmest_temp - target_temp_high:.1f}° "
                    f"above cool target {target_temp_high:.1f}° (threshold: {self._unoccupied_cooling_threshold:.1f}°)"
                )

        self._apply_critical_hysteresis(
            room_state, hvac_mode, target_temp, target_temp_low, target_temp_high, previous_critical
        )
        return room_state

    def evaluate_room_critical(
        self,
        area: AreaOccupancyState,
        temperature_sensors: list[str],
        hvac_mode: HVACMode,
        target_temp: float | None,
        target_temp_low: float | None,
        target_temp_high: float | None,
        previous_critical: str | None = None,
    ) -> RoomTemperatureState:
        """Evaluate whether an unoccupied room is in a critical temperature state.

        A room is critical when its temperature drops too far below the heating
        target or rises too far above the cooling target, even though the room
        is not actively occupied.

        Args:
            area: The area occupancy state.
            temperature_sensors: List of temperature sensor entity IDs for this area.
            hvac_mode: Current HVAC mode.
            target_temp: Target temperature (for heat/cool modes).
            target_temp_low: Low target (for heat_cool mode).
            target_temp_high: High target (for heat_cool mode).

        Returns:
            RoomTemperatureState with critical evaluation.
        """
        room_state = RoomTemperatureState(
            area_id=area.area_id,
            area_name=area.area_name,
            temperature_sensors=temperature_sensors,
            is_active=False,  # This method is for inactive rooms
            target_temp_low=target_temp_low,
            target_temp_high=target_temp_high,
        )
        if previous_critical is None:
            previous_critical = self.get_latched_critical_mode(area.area_id)
        temperature_unit = infer_temperature_unit_from_targets(
            target_temp,
            target_temp_low,
            target_temp_high,
            fallback=self._temperature_unit,
        )

        # Collect temperature readings from all sensors
        for sensor_id in temperature_sensors:
            state = self.hass.states.get(sensor_id)
            temp = get_temperature_from_state(state, temperature_unit)
            if temp is not None:
                room_state.sensor_readings[sensor_id] = temp

        # Handle no valid readings
        if not room_state.sensor_readings:
            if temperature_sensors:
                room_state.satiation_reason = SatiationReason.ALL_SENSORS_UNAVAILABLE
            else:
                room_state.satiation_reason = SatiationReason.NO_TEMP_SENSORS
            return room_state

        # For inactive rooms, we don't evaluate satiation (they're not participating
        # in the "is the room comfortable" decision), but we still need to set a
        # meaningful satiation_reason to indicate we have valid sensor data
        room_state.satiation_reason = SatiationReason.NOT_SATIATED

        # Helper: compute average temperature when we can't determine critical state
        def set_average_temperature() -> None:
            """Set determining temperature to average of all readings when no target."""
            closest_sensor, avg_temp = aggregate_room_temperature(
                room_state.sensor_readings, None, self.satiation_aggregation
            )
            room_state.determining_sensor = closest_sensor
            room_state.determining_temperature = avg_temp

        # For critical evaluation we use the extreme in the direction of the
        # inferred/trending mode:
        # - HEAT: hottest sensor
        # - COOL: coldest sensor
        if hvac_mode == HVACMode.HEAT:
            if target_temp is None:
                set_average_temperature()
                self._apply_critical_hysteresis(
                    room_state, hvac_mode, target_temp, target_temp_low, target_temp_high, previous_critical
                )
                return room_state

            hottest_sensor, hottest_temp = max(
                room_state.sensor_readings.items(), key=lambda x: x[1]
            )
            critical_threshold = target_temp - self._unoccupied_heating_threshold

            room_state.determining_sensor = hottest_sensor
            room_state.determining_temperature = hottest_temp

            _LOGGER.debug(
                "Evaluating critical for %s in HEAT mode: hottest_temp=%.2f, critical_threshold=%.2f (target=%.2f - threshold=%.2f)",
                area.area_id,
                hottest_temp,
                critical_threshold,
                target_temp,
                self._unoccupied_heating_threshold,
            )

            if hottest_temp < critical_threshold:
                room_state.is_critical = True
                room_state.critical_reason = (
                    f"Temperature {hottest_temp:.1f}° is {target_temp - hottest_temp:.1f}° "
                    f"below heat target {target_temp:.1f}° (threshold: {self._unoccupied_heating_threshold:.1f}°)"
                )
                _LOGGER.info(
                    "Room %s is CRITICAL: %s",
                    area.area_id,
                    room_state.critical_reason,
                )

        elif hvac_mode == HVACMode.COOL:
            if target_temp is None:
                set_average_temperature()
                self._apply_critical_hysteresis(
                    room_state, hvac_mode, target_temp, target_temp_low, target_temp_high, previous_critical
                )
                return room_state

            coldest_sensor, coldest_temp = min(
                room_state.sensor_readings.items(), key=lambda x: x[1]
            )
            critical_threshold = target_temp + self._unoccupied_cooling_threshold

            room_state.determining_sensor = coldest_sensor
            room_state.determining_temperature = coldest_temp

            if coldest_temp > critical_threshold:
                room_state.is_critical = True
                room_state.critical_reason = (
                    f"Temperature {coldest_temp:.1f}° is {coldest_temp - target_temp:.1f}° "
                    f"above cool target {target_temp:.1f}° (threshold: {self._unoccupied_cooling_threshold:.1f}°)"
                )

        elif hvac_mode == HVACMode.HEAT_COOL:
            if target_temp_low is None or target_temp_high is None:
                set_average_temperature()
                return room_state

            # Use worst-case sensors for critical protection
            coldest_sensor, coldest_temp = min(
                room_state.sensor_readings.items(), key=lambda x: x[1]
            )
            warmest_sensor, warmest_temp = max(
                room_state.sensor_readings.items(), key=lambda x: x[1]
            )

            heat_critical_threshold = target_temp_low - self._unoccupied_heating_threshold
            cool_critical_threshold = target_temp_high + self._unoccupied_cooling_threshold

            # For heating critical: any spot is too cold (use coldest)
            if coldest_temp < heat_critical_threshold:
                room_state.is_critical = True
                room_state.determining_sensor = coldest_sensor
                room_state.determining_temperature = coldest_temp
                room_state.critical_reason = (
                    f"Temperature {coldest_temp:.1f}° is {target_temp_low - coldest_temp:.1f}° "
                    f"below heat target {target_temp_low:.1f}° (threshold: {self._unoccupied_heating_threshold:.1f}°)"
                )
            # For cooling critical: any spot is too hot (use warmest)
            elif warmest_temp > cool_critical_threshold:
                room_state.is_critical = True
                room_state.determining_sensor = warmest_sensor
                room_state.determining_temperature = warmest_temp
                room_state.critical_reason = (
                    f"Temperature {warmest_temp:.1f}° is {warmest_temp - target_temp_high:.1f}° "
                    f"above cool target {target_temp_high:.1f}° (threshold: {self._unoccupied_cooling_threshold:.1f}°)"
                )

        self._apply_critical_hysteresis(
            room_state, hvac_mode, target_temp, target_temp_low, target_temp_high, previous_critical
        )
        return room_state

    def can_turn_on(self, now: datetime | None = None) -> tuple[bool, str]:
        """Check if the thermostat can be turned on (cycle protection).

        Args:
            now: Current time (defaults to utcnow).

        Returns:
            Tuple of (can_turn_on, reason).
        """
        if now is None:
            now = dt_util.utcnow()

        if self._last_off_time is None:
            return True, "No previous off time recorded"

        elapsed = now - self._last_off_time
        required = timedelta(minutes=self._min_cycle_off_minutes)

        if elapsed >= required:
            return True, f"Off for {elapsed.total_seconds() / 60:.1f} minutes"

        remaining = required - elapsed
        return False, f"Must wait {remaining.total_seconds() / 60:.1f} more minutes"

    def can_turn_off(self, now: datetime | None = None) -> tuple[bool, str]:
        """Check if the thermostat can be turned off (cycle protection).

        Args:
            now: Current time (defaults to utcnow).

        Returns:
            Tuple of (can_turn_off, reason).
        """
        if now is None:
            now = dt_util.utcnow()

        if self._last_on_time is None:
            return True, "No previous on time recorded"

        elapsed = now - self._last_on_time
        required = timedelta(minutes=self._min_cycle_on_minutes)

        if elapsed >= required:
            return True, f"On for {elapsed.total_seconds() / 60:.1f} minutes"

        remaining = required - elapsed
        return False, f"Must wait {remaining.total_seconds() / 60:.1f} more minutes"

    def record_thermostat_on(self, now: datetime | None = None) -> None:
        """Record that the thermostat was turned on.

        Args:
            now: Current time (defaults to utcnow).
        """
        if now is None:
            now = dt_util.utcnow()
        self._last_on_time = now
        self._current_thermostat_on = True

    def record_thermostat_off(self, now: datetime | None = None) -> None:
        """Record that the thermostat was turned off.

        Args:
            now: Current time (defaults to utcnow).
        """
        if now is None:
            now = dt_util.utcnow()
        self._last_off_time = now
        self._current_thermostat_on = False

    def evaluate_thermostat_action(
        self,
        active_areas: list[AreaOccupancyState],
        area_temp_sensors: dict[str, list[str]],
        inactive_areas: list[AreaOccupancyState] | None = None,
        now: datetime | None = None,
        respect_user_off: bool = True,
        eco_mode: bool = False,
        eco_away_targets: tuple[float, float] | None = None,
        all_areas_for_trend: list[AreaOccupancyState] | None = None,
        tracked_area_ids: set[str] | None = None,
        force_critical_area_ids: set[str] | None = None,
        predictive_hvac_mode: HVACMode | None = None,
        predictive_target_temperature: float | None = None,
        predictive_reason: str | None = None,
        heat_load_area_ids: set[str] | None = None,
        hvac_action: str | None = None,
        outdoor_temperature: float | None = None,
        outdoor_temperature_entity: str | None = None,
        area_overshoot_caps: dict[str, tuple[float | None, float | None]] | None = None,
    ) -> ThermostatState:
        """Evaluate what action should be taken with the thermostat.

        This is the main decision-making method that considers:
        - Whether we're paused by contact sensors
        - Current thermostat state and mode
        - Active room temperature satiation
        - Inactive rooms with critical temperature levels (critical protection)
        - Cycle protection timers
        - Whether to respect user's choice to turn thermostat off

        Args:
            active_areas: List of currently active areas from occupancy tracker.
            area_temp_sensors: Dict of area_id -> list of temperature sensor IDs.
            inactive_areas: List of inactive areas to check for critical temps.
            now: Current time (defaults to utcnow).
            respect_user_off: If True (default), when the user turns off the
                thermostat, the integration won't turn it back on. If False,
                the integration will turn it on when rooms need conditioning.
            eco_mode: If True, only consider active (occupied) rooms for *normal*
                thermostat control decisions. Critical temperature protection can
                still trigger HVAC operation.
            eco_away_targets: Optional tuple of (heat_target, cool_target) to use
                when eco mode is active and the user is away with "use_eco_away_targets"
                behavior. If provided, these targets will be used instead of area targets.
            all_areas_for_trend: Optional list of ALL areas (regardless of tracking filter)
                to use for global temperature trend calculation (anomaly detection).
                If not provided, uses active_areas + inactive_areas.
            tracked_area_ids: Optional set of area IDs that are being tracked for
                heating/cooling decisions. If provided, only these areas will count
                toward satiation/critical room decisions. All areas are still evaluated
                for temperature display. If None, all areas are considered tracked.
            force_critical_area_ids: Optional set of area IDs that should be considered
                for CRITICAL temperature protection even when they are not tracked.
                This is intended to be used with the tracked rooms feature.
            predictive_hvac_mode: Optional heat/cool demand from Predictive Comfort.
                When provided, it participates in the same on/off decision as room
                demand instead of directly changing the thermostat.
            predictive_target_temperature: Optional physical thermostat target to use
                when acting on Predictive Comfort demand.
            predictive_reason: Optional diagnostic reason from Predictive Comfort.
            heat_load_area_ids: Optional set of areas currently warmed by an active
                heat load (for example a running PC). These rooms are left out of
                the house temperature trend, and while the rest of the house trends
                toward HEAT their self-generated cooling demand is ignored so a
                warm office cannot cool, or block heating for, the whole house.

        Returns:
            ThermostatState with the recommended action.
        """
        if now is None:
            now = dt_util.utcnow()

        if inactive_areas is None:
            inactive_areas = []

        # Get current thermostat state
        hvac_mode, is_on = self.get_thermostat_state()
        thermostat_available = hvac_mode is not None
        target_temp, target_temp_low, target_temp_high = self.get_target_temperatures()
        target_source = self._target_source
        unit_targets = (
            eco_away_targets
            if eco_away_targets is not None
            else (target_temp, target_temp_low, target_temp_high)
        )
        effective_unit = infer_temperature_unit_from_targets(
            *unit_targets, fallback=self._temperature_unit
        )
        heat_mild, heat_cold, cool_mild, cool_hot = default_outdoor_anchors(effective_unit)
        heat_os, heat_source = compute_effective_overshoot(
            HVACMode.HEAT, base=self.heating_overshoot, max_overshoot=self.heating_overshoot_max,
            mild_anchor=self.heating_overshoot_outdoor_mild if self.heating_overshoot_outdoor_mild is not None else heat_mild,
            extreme_anchor=self.heating_overshoot_outdoor_cold if self.heating_overshoot_outdoor_cold is not None else heat_cold,
            outdoor_temp=outdoor_temperature,
        )
        cool_os, cool_source = compute_effective_overshoot(
            HVACMode.COOL, base=self.cooling_overshoot, max_overshoot=self.cooling_overshoot_max,
            mild_anchor=self.cooling_overshoot_outdoor_mild if self.cooling_overshoot_outdoor_mild is not None else cool_mild,
            extreme_anchor=self.cooling_overshoot_outdoor_hot if self.cooling_overshoot_outdoor_hot is not None else cool_hot,
            outdoor_temp=outdoor_temperature,
        )
        caps = self._area_overshoot_caps if area_overshoot_caps is None else area_overshoot_caps

        thermostat_state = ThermostatState(
            thermostat_entity_id=self.thermostat_entity_id,
            hvac_mode=hvac_mode,
            is_on=is_on,
            thermostat_available=thermostat_available,
            target_temperature=target_temp,
            target_temp_low=target_temp_low,
            target_temp_high=target_temp_high,
            last_on_time=self._last_on_time,
            last_off_time=self._last_off_time,
            predictive_hvac_mode=predictive_hvac_mode,
            predictive_target_temperature=predictive_target_temperature,
            predictive_reason=predictive_reason,
            proposed_critical_latch=dict(self._critical_latch),
            proposed_cycle_suppressed_mode=self._cycle_suppressed_mode,
            satiation_aggregation=self.satiation_aggregation,
            effective_heating_overshoot=heat_os,
            effective_cooling_overshoot=cool_os,
            heating_overshoot_source=heat_source,
            cooling_overshoot_source=cool_source,
            outdoor_temperature=outdoor_temperature,
            outdoor_temperature_entity=outdoor_temperature_entity,
            target_source=target_source,
            diagnostic_unit=effective_unit,
        )
        if self._cycle is not None:
            thermostat_state.proposed_cycle = self._cycle

        # Track if paused - we still evaluate rooms for display, but won't take actions
        is_paused = self._is_paused_by_contact_sensors

        # Helper to check if an area is tracked for decision-making
        def is_area_tracked(area_id: str) -> bool:
            if tracked_area_ids is None:
                return True  # All areas tracked when not specified
            return area_id in tracked_area_ids

        # Helper: should this area be considered for CRITICAL protection decisions?
        def is_area_critical_eligible(area_id: str) -> bool:
            if is_area_tracked(area_id):
                return True
            if force_critical_area_ids is None:
                return False
            return area_id in force_critical_area_ids

        # Collect ALL sensor readings first to calculate global temperature trend
        # This is used to infer whether we're closer to needing heat or cooling
        # Use all_areas_for_trend if provided (for tracked rooms feature to still detect anomalies)
        # Otherwise, fall back to active + inactive areas
        all_sensor_readings: dict[str, float] = {}
        trend_temperature_unit = infer_temperature_unit_from_targets(
            target_temp,
            target_temp_low,
            target_temp_high,
            fallback=self._temperature_unit,
        )
        areas_for_trend = all_areas_for_trend if all_areas_for_trend is not None else list(active_areas) + list(inactive_areas)
        heat_load_area_ids = set(heat_load_area_ids or ())
        thermostat_state.heat_load_area_ids = sorted(heat_load_area_ids)
        heat_loaded_sensor_readings: dict[str, float] = {}
        for area in areas_for_trend:
            temp_sensors = area_temp_sensors.get(area.area_id, [])
            for sensor_id in temp_sensors:
                state = self.hass.states.get(sensor_id)
                temp = get_temperature_from_state(state, trend_temperature_unit)
                if temp is not None:
                    if area.area_id in heat_load_area_ids:
                        heat_loaded_sensor_readings[sensor_id] = temp
                    else:
                        all_sensor_readings[sensor_id] = temp

        # Rooms warmed by their own heat load do not represent the house trend.
        # Fall back to them only when no other room has a usable reading.
        if not all_sensor_readings:
            all_sensor_readings = heat_loaded_sensor_readings

        # Always calculate the inferred mode (temperature trend) regardless of thermostat state
        # This provides visibility into whether the house is trending cold or hot
        inferred_mode = infer_effective_hvac_mode(
            all_sensor_readings, target_temp_low, target_temp_high
        )
        thermostat_state.inferred_hvac_mode = inferred_mode

        # While the rest of the house trends toward HEAT, heat-loaded rooms are
        # self-heating: their cooling demand must not cool or block the house.
        self_heated_area_ids = (
            heat_load_area_ids if inferred_mode == HVACMode.HEAT or (
                self._cycle is not None and self._cycle.mode == HVACMode.HEAT
                and is_on and hvac_mode == HVACMode.HEAT
            ) else set()
        )
        cooling_ignored_area_ids: set[str] = set()

        def ignores_cooling_demand(area_id: str, room_state: RoomTemperatureState) -> bool:
            """Return whether a room's non-heat demand comes only from its heat load."""
            if area_id not in self_heated_area_ids or not room_state.sensor_readings:
                return False
            room_heat_threshold = (
                (
                    room_state.target_temp_low
                    if room_state.target_temp_low is not None
                    else (target_temp_low or target_temp or 70.0)
                )
                - self._temperature_deadband
            )
            return min(room_state.sensor_readings.values()) >= room_heat_threshold

        # Determine evaluation HVAC mode
        # If thermostat is off or unavailable, use the inferred mode for evaluation.
        evaluation_hvac_mode = hvac_mode

        if hvac_mode is None or hvac_mode == HVACMode.OFF:
            if inferred_mode:
                evaluation_hvac_mode = inferred_mode
                _LOGGER.debug(
                    "Thermostat is off/unavailable - inferred mode %s from %d sensors (avg: %.2f°F)",
                    inferred_mode.value,
                    len(all_sensor_readings),
                    sum(all_sensor_readings.values()) / len(all_sensor_readings) if all_sensor_readings else 0,
                )
            else:
                # Fallback to HEAT if we can't infer (no sensors or no targets)
                evaluation_hvac_mode = HVACMode.HEAT
                _LOGGER.debug("Could not infer HVAC mode, defaulting to HEAT for satiation evaluation")

            if hvac_mode is None:
                _LOGGER.warning(
                    "Thermostat entity %s is unavailable; evaluating room demand but skipping control actions",
                    self.thermostat_entity_id,
                )
            elif self._we_turned_off:
                _LOGGER.debug("Thermostat is off (we turned it off) - continuing evaluation")
            elif respect_user_off:
                _LOGGER.debug("Thermostat is off (user choice) - evaluating temps but taking no action")
            else:
                _LOGGER.debug(
                    "Thermostat is off (user turned it off) but respect_user_off is False - "
                    "will evaluate and potentially turn on if rooms need conditioning"
                )

        # Flag if user turned thermostat off AND we should respect that choice
        # When respect_user_off is False, we treat user's off as if we turned it off
        user_turned_off = hvac_mode == HVACMode.OFF and not self._we_turned_off and respect_user_off

        # Helper to get target temperatures, optionally using eco_away_targets
        def get_targets_for_area(area_id: str) -> tuple[float | None, float | None, float | None]:
            if eco_away_targets is not None:
                # Use eco away targets for all areas
                eco_target_low, eco_target_high = eco_away_targets
                if evaluation_hvac_mode == HVACMode.HEAT:
                    eco_target_temp = eco_target_low
                elif evaluation_hvac_mode == HVACMode.COOL:
                    eco_target_temp = eco_target_high
                else:
                    eco_target_temp = (eco_target_low + eco_target_high) / 2
                return eco_target_temp, eco_target_low, eco_target_high
            else:
                # Use normal area targets
                return self.get_area_target_temperatures(area_id, hvac_mode_override=evaluation_hvac_mode)

        # Evaluate each active room for satiation (always, even when OFF for display)
        # Count only tracked rooms for decision-making, but evaluate ALL for display
        tracked_active_count = 0
        satiated_count = 0

        for area in active_areas:
            temp_sensors = area_temp_sensors.get(area.area_id, [])
            # Get area-specific target temperatures from virtual thermostat
            # Pass evaluation_hvac_mode so we get the correct target even when thermostat is OFF
            area_target_temp, area_target_temp_low, area_target_temp_high = (
                get_targets_for_area(area.area_id)
            )
            room_state = self.evaluate_room_satiation(
                area,
                temp_sensors,
                evaluation_hvac_mode,
                area_target_temp,
                area_target_temp_low,
                area_target_temp_high,
            )
            room_state.is_active = True
            room_state.heat_load_active = area.area_id in heat_load_area_ids
            thermostat_state.room_states[area.area_id] = room_state
            if room_state.critical_hold_mode is not None and self.critical_recovery_hysteresis > 0:
                if is_area_tracked(area.area_id):
                    thermostat_state.proposed_critical_latch[area.area_id] = room_state.critical_hold_mode.value
                else:
                    thermostat_state.proposed_critical_latch.pop(area.area_id, None)
            else:
                thermostat_state.proposed_critical_latch.pop(area.area_id, None)

            # Only count tracked rooms for decisions
            if is_area_tracked(area.area_id):
                tracked_active_count += 1
                if room_state.is_satiated:
                    satiated_count += 1
                elif evaluation_hvac_mode != HVACMode.HEAT and ignores_cooling_demand(
                    area.area_id, room_state
                ):
                    satiated_count += 1
                    cooling_ignored_area_ids.add(area.area_id)

        thermostat_state.active_room_count = tracked_active_count
        thermostat_state.satiated_room_count = satiated_count
        thermostat_state.all_active_rooms_satiated = (
            tracked_active_count > 0 and satiated_count == tracked_active_count
        )

        # Evaluate inactive rooms for critical temperatures
        # We always evaluate for display. For decisions, only count rooms that are
        # either tracked OR force-critical eligible.
        critical_count = 0
        _LOGGER.debug(
            "Evaluating %d inactive areas for critical temperatures: %s",
            len(inactive_areas),
            [a.area_id for a in inactive_areas],
        )
        for area in inactive_areas:
            # Skip if this area was already evaluated as active
            if area.area_id in thermostat_state.room_states:
                continue

            temp_sensors = area_temp_sensors.get(area.area_id, [])
            if not temp_sensors:
                continue  # No sensors, can't evaluate

            # Get area-specific target temperatures from virtual thermostat
            # Pass evaluation_hvac_mode so we get the correct target even when thermostat is OFF
            area_target_temp, area_target_temp_low, area_target_temp_high = (
                get_targets_for_area(area.area_id)
            )
            room_state = self.evaluate_room_critical(
                area,
                temp_sensors,
                evaluation_hvac_mode,
                area_target_temp,
                area_target_temp_low,
                area_target_temp_high,
            )
            room_state.heat_load_active = area.area_id in heat_load_area_ids
            thermostat_state.room_states[area.area_id] = room_state
            if room_state.critical_hold_mode is not None and self.critical_recovery_hysteresis > 0:
                if is_area_critical_eligible(area.area_id):
                    thermostat_state.proposed_critical_latch[area.area_id] = room_state.critical_hold_mode.value
                else:
                    thermostat_state.proposed_critical_latch.pop(area.area_id, None)
            else:
                thermostat_state.proposed_critical_latch.pop(area.area_id, None)

            if (
                room_state.is_critical
                and evaluation_hvac_mode != HVACMode.HEAT
                and ignores_cooling_demand(area.area_id, room_state)
            ):
                cooling_ignored_area_ids.add(area.area_id)
                _LOGGER.debug(
                    "Inactive room %s is warm from its own heat load while the house trends HEAT; ignoring",
                    area.area_id,
                )
                continue

            # Only count as critical for thermostat control if the room is eligible
            # (tracked or force-critical). Critical protection overrides eco mode.
            if room_state.is_critical and is_area_critical_eligible(area.area_id):
                critical_count += 1
                _LOGGER.debug(
                    "Inactive room %s is critical: %s",
                    area.area_id,
                    room_state.critical_reason,
                )
            elif room_state.is_critical and not is_area_critical_eligible(area.area_id):
                _LOGGER.debug(
                    "Inactive room %s is critical but not tracked (ignoring for decisions): %s",
                    area.area_id,
                    room_state.critical_reason,
                )

        thermostat_state.critical_room_count = critical_count

        # Determine what the rooms that need conditioning actually need (heat or cool)
        # This uses absolute temperature thresholds, not mode-specific satiation
        # Use target_temp as fallback for low/high if not available (ensures same units)
        effective_target_low = target_temp_low or target_temp or 70.0
        effective_target_high = target_temp_high or target_temp or 78.0
        
        # For mode determination, only consider:
        # 1. Tracked active rooms (normal eco-mode behavior)
        # 2. Any CRITICAL-eligible room that is currently critical
        rooms_for_mode_check = {
            area_id: room_state
            for area_id, room_state in thermostat_state.room_states.items()
            if (
                (is_area_tracked(area_id) and (room_state.is_active or not eco_mode))
                or (room_state.is_critical and is_area_critical_eligible(area_id))
            )
        }
        def rooms_need(room_states: dict[str, RoomTemperatureState]) -> tuple[bool, bool]:
            return determine_rooms_need_mode(
                room_states,
                effective_target_low,
                effective_target_high,
                self._temperature_deadband,
                self._unoccupied_heating_threshold,
                self._unoccupied_cooling_threshold,
            )

        rooms_need_heat, rooms_need_cool = rooms_need(rooms_for_mode_check)
        self_heated_mode_rooms = {
            area_id
            for area_id, room_state in rooms_for_mode_check.items()
            if ignores_cooling_demand(area_id, room_state)
        }
        if self_heated_mode_rooms:
            _, rooms_need_cool = rooms_need(
                {
                    area_id: room_state
                    for area_id, room_state in rooms_for_mode_check.items()
                    if area_id not in self_heated_mode_rooms
                }
            )
            cooling_ignored_area_ids.update(
                area_id
                for area_id in self_heated_mode_rooms
                if rooms_need({area_id: rooms_for_mode_check[area_id]})[1]
            )
        thermostat_state.heat_load_cooling_ignored_area_ids = sorted(
            cooling_ignored_area_ids
        )
        main_rooms_need_heat = rooms_need_heat
        main_rooms_need_cool = rooms_need_cool
        baseline_needs_heat, baseline_needs_cool = main_rooms_need_heat, main_rooms_need_cool
        active_cycle = self._cycle
        if hvac_mode is None:
            pass
        elif not is_on or hvac_mode not in (HVACMode.HEAT, HVACMode.COOL):
            thermostat_state.proposed_cycle_suppressed_mode = None
            if self._cycle is not None:
                thermostat_state.proposed_cycle_action = "clear"
                thermostat_state.proposed_cycle_clear_reason = "off" if not is_on else "mode_change"
                thermostat_state.proposed_cycle = None
                active_cycle = None
        else:
            if (thermostat_state.proposed_cycle_suppressed_mode is not None
                    and thermostat_state.proposed_cycle_suppressed_mode != hvac_mode):
                thermostat_state.proposed_cycle_suppressed_mode = None
            if self._cycle is not None and self._cycle.mode != hvac_mode:
                thermostat_state.proposed_cycle_action = "clear"
                thermostat_state.proposed_cycle_clear_reason = "mode_change"
                thermostat_state.proposed_cycle = None
                active_cycle = None
            elif self._cycle is not None:
                active_actions = {"heating", "preheating", "defrosting"} if hvac_mode == HVACMode.HEAT else {"cooling", "drying"}
                active_match = hvac_action in active_actions
                reason = None
                if is_paused:
                    reason = "paused"
                elif user_turned_off:
                    reason = "user_off"
                elif now - self._cycle.started_at >= timedelta(minutes=CYCLE_LATCH_MAX_DURATION_MINUTES):
                    reason = "max_duration"
                elif hvac_action is not None and not active_match and now - (
                    self._cycle.last_active_action_at or self._cycle.started_at
                ) >= timedelta(minutes=CYCLE_LATCH_STALL_MINUTES):
                    reason = "stall"
                if reason:
                    thermostat_state.proposed_cycle_action = "clear"
                    thermostat_state.proposed_cycle_clear_reason = reason
                    thermostat_state.proposed_cycle = None
                    active_cycle = None
                    if reason in ("max_duration", "stall"):
                        thermostat_state.proposed_cycle_suppressed_mode = hvac_mode
                elif active_match:
                    thermostat_state.proposed_last_active_action_at = now
            if (active_cycle is None and thermostat_state.proposed_cycle_suppressed_mode != hvac_mode
                    and not is_paused and not user_turned_off):
                has_main = (hvac_mode == HVACMode.HEAT and baseline_needs_heat) or (
                    hvac_mode == HVACMode.COOL and baseline_needs_cool
                )
                house_os, source = (heat_os, heat_source) if hvac_mode == HVACMode.HEAT else (cool_os, cool_source)
                if has_main and house_os > 0:
                    active_actions = {"heating", "preheating", "defrosting"} if hvac_mode == HVACMode.HEAT else {"cooling", "drying"}
                    active_cycle = CycleLatch(hvac_mode, now, house_os, source, outdoor_temperature,
                                              now if hvac_action in active_actions else None)
                    thermostat_state.proposed_cycle_action = "start"
                    thermostat_state.proposed_cycle_clear_reason = None
                    thermostat_state.proposed_cycle = active_cycle
        if active_cycle is not None and active_cycle.mode == evaluation_hvac_mode:
            for area_id, room in thermostat_state.room_states.items():
                if not room.is_active or area_id in heat_load_area_ids or room.determining_temperature is None:
                    continue
                room_os = resolve_room_overshoot(active_cycle.mode, area_id, active_cycle.overshoot, caps)
                if room_os <= 0:
                    continue
                if active_cycle.mode == HVACMode.HEAT and room.target_temp_low is not None:
                    turn_off = compute_heat_turn_off_threshold(room.target_temp_low, room_os, room.target_temp_high, self._temperature_deadband)
                elif active_cycle.mode == HVACMode.HEAT and room.target_temperature is not None:
                    turn_off = compute_heat_turn_off_threshold(room.target_temperature, room_os, room.target_temp_high, self._temperature_deadband)
                elif active_cycle.mode == HVACMode.COOL and room.target_temp_high is not None:
                    turn_off = compute_cool_turn_off_threshold(room.target_temp_high, room_os, room.target_temp_low, self._temperature_deadband)
                elif active_cycle.mode == HVACMode.COOL and room.target_temperature is not None:
                    turn_off = compute_cool_turn_off_threshold(room.target_temperature, room_os, room.target_temp_low, self._temperature_deadband)
                else:
                    continue
                if turn_off is None:
                    continue
                room.effective_overshoot = room_os
                room.turn_off_temperature = turn_off
                temp = room.determining_temperature
                opp_low = room.target_temp_low if room.target_temp_low is not None else target_temp_low
                opp_high = room.target_temp_high if room.target_temp_high is not None else target_temp_high
                if active_cycle.mode == HVACMode.HEAT:
                    heat_sensor_overheated = bool(
                        opp_high is not None
                        and room.sensor_readings
                        and max(room.sensor_readings.values()) > opp_high + self._temperature_deadband
                    )
                    if temp < turn_off and not heat_sensor_overheated:
                        room.is_satiated = False
                        if temp >= room.turn_on_temperature:
                            room.satiation_reason = SatiationReason.LATCHED_UNTIL_TURN_OFF
                            room.cycle_latched = True
                            room.cycle_latched_mode = HVACMode.HEAT
                    else:
                        room.is_satiated = True
                        room.satiation_reason = SatiationReason.SATIATED
                        room.cycle_latched = False
                        room.cycle_latched_mode = None
                else:
                    cool_sensor_overcooled = bool(
                        opp_low is not None
                        and room.sensor_readings
                        and min(room.sensor_readings.values()) < opp_low - self._temperature_deadband
                    )
                    if temp > turn_off and not cool_sensor_overcooled:
                        room.is_satiated = False
                        if temp <= room.turn_on_temperature:
                            room.satiation_reason = SatiationReason.LATCHED_UNTIL_TURN_OFF
                            room.cycle_latched = True
                            room.cycle_latched_mode = HVACMode.COOL
                    else:
                        room.is_satiated = True
                        room.satiation_reason = SatiationReason.SATIATED
                        room.cycle_latched = False
                        room.cycle_latched_mode = None
            tracked_active_count = 0
            satiated_count = 0
            for area_id, room in thermostat_state.room_states.items():
                if not room.is_active or not is_area_tracked(area_id):
                    continue
                tracked_active_count += 1
                if room.is_satiated:
                    satiated_count += 1
                elif evaluation_hvac_mode != HVACMode.HEAT and ignores_cooling_demand(area_id, room):
                    satiated_count += 1
                    cooling_ignored_area_ids.add(area_id)
            thermostat_state.active_room_count = tracked_active_count
            thermostat_state.satiated_room_count = satiated_count
            thermostat_state.all_active_rooms_satiated = tracked_active_count > 0 and satiated_count == tracked_active_count
        for area_id in set(thermostat_state.proposed_critical_latch) - set(thermostat_state.room_states):
            thermostat_state.proposed_critical_latch.pop(area_id)
        for area_id, room in thermostat_state.room_states.items():
            if not room.sensor_readings or not (
                is_area_tracked(area_id) if room.is_active else is_area_critical_eligible(area_id)
            ):
                thermostat_state.proposed_critical_latch.pop(area_id, None)
        rooms_need_heat, rooms_need_cool = rooms_need(rooms_for_mode_check)
        if self_heated_mode_rooms:
            _, rooms_need_cool = rooms_need({
                area_id: room for area_id, room in rooms_for_mode_check.items()
                if area_id not in self_heated_mode_rooms
            })
        main_rooms_need_heat, main_rooms_need_cool = rooms_need_heat, rooms_need_cool
        # Pre-heat is speculative, so an occupied room already past the cool target
        # vetoes it whatever mode the thermostat is in. Satiation and the
        # determining sensor follow the current mode (the coldest sensor in HEAT),
        # so this reads every sensor. Heat-loaded rooms do not veto: their warmth
        # is their own (see ignores_cooling_demand). Pre-cool is unaffected.
        active_room_above_cool_target = any(
            room_state.is_active
            and room_state.sensor_readings
            and max(room_state.sensor_readings.values())
            > (
                room_state.target_temp_high
                if room_state.target_temp_high is not None
                else effective_target_high
            )
            for area_id, room_state in rooms_for_mode_check.items()
            if area_id not in heat_load_area_ids
        )
        predictive_conflicts_with_main_demand = (
            (
                predictive_hvac_mode == HVACMode.HEAT
                and (main_rooms_need_cool or active_room_above_cool_target)
            )
            or (predictive_hvac_mode == HVACMode.COOL and main_rooms_need_heat)
        )
        if predictive_conflicts_with_main_demand:
            _LOGGER.debug(
                "Ignoring Predictive Comfort %s demand because main room demand needs the opposite mode",
                predictive_hvac_mode.value if predictive_hvac_mode else None,
            )

        predictive_needs_heat = (
            predictive_hvac_mode == HVACMode.HEAT
            and not predictive_conflicts_with_main_demand
        )
        predictive_needs_cool = (
            predictive_hvac_mode == HVACMode.COOL
            and not predictive_conflicts_with_main_demand
        )
        predictive_needs_conditioning = predictive_needs_heat or predictive_needs_cool

        if predictive_needs_heat:
            rooms_need_heat = True
        elif predictive_needs_cool:
            rooms_need_cool = True

        if predictive_needs_conditioning and predictive_target_temperature is not None:
            thermostat_state.target_temperature = predictive_target_temperature
            thermostat_state.predictive_target_applied = True

        thermostat_state.rooms_need_heat = rooms_need_heat
        thermostat_state.rooms_need_cool = rooms_need_cool

        # Determine if we need conditioning
        # When HVAC is OFF and we've inferred a mode, use absolute temperature needs
        # (not mode-specific satiation which can be misleading)
        # In eco mode, only consider active rooms (critical_count will be 0)
        # Use tracked_active_count (only tracked rooms) for decision making
        unsatiated_active = tracked_active_count - satiated_count
        active_critical = self.critical_recovery_hysteresis > 0 and any(
            room.is_active
            and room.is_critical
            and is_area_tracked(area_id)
            and not (
                room.critical_hold_mode == HVACMode.COOL
                and ignores_cooling_demand(area_id, room)
            )
            and (
                hvac_mode in (None, HVACMode.OFF, HVACMode.HEAT_COOL)
                or room.critical_hold_mode == hvac_mode
            )
            for area_id, room in thermostat_state.room_states.items()
        )
        if hvac_mode is None or hvac_mode == HVACMode.OFF:
            # Use absolute temperature needs for consensus logic
            needs_conditioning = (
                rooms_need_heat
                or rooms_need_cool
                or critical_count > 0
                or active_critical
                or predictive_needs_conditioning
            )
        else:
            # HVAC is on - use normal satiation logic
            needs_conditioning = (
                unsatiated_active > 0
                or critical_count > 0
                or active_critical
                or predictive_needs_conditioning
            )

        _LOGGER.debug(
            "Rooms need conditioning: heat=%s, cool=%s, inferred_mode=%s",
            rooms_need_heat,
            rooms_need_cool,
            inferred_mode.value if inferred_mode else "N/A",
        )
        # Check if any rooms are configured at all
        # (if no active AND no inactive areas, no rooms are configured)
        rooms_configured = len(active_areas) > 0 or len(inactive_areas) > 0

        # If user turned thermostat off, don't recommend any action
        # (but we've still evaluated room temps above for display purposes)
        if user_turned_off:
            thermostat_state.recommended_action = ThermostatAction.NONE
            thermostat_state.action_reason = "Thermostat is off (user choice)"
            return thermostat_state

        if not thermostat_available:
            thermostat_state.recommended_action = ThermostatAction.NONE
            thermostat_state.action_reason = "Thermostat entity unavailable; skipping control"
            return thermostat_state

        # If paused by contact sensors, don't recommend any action
        # (but we've still evaluated room temps above for display purposes)
        if is_paused:
            thermostat_state.recommended_action = ThermostatAction.NONE
            thermostat_state.action_reason = "Paused by open contact sensors"
            return thermostat_state

        # Determine recommended action
        # Note: critical_count is mode-dependent (based on inferred mode evaluation)
        # but rooms_need_heat/rooms_need_cool are mode-independent
        # A room can need heat even if critical_count=0 (e.g., cold basement when trend=COOL)
        has_mode_independent_critical = main_rooms_need_heat or main_rooms_need_cool
        
        # No active rooms and no critical rooms (either mode-dependent or mode-independent)
        if (
            len(active_areas) == 0
            and critical_count == 0
            and not has_mode_independent_critical
            and not rooms_configured
            and not predictive_needs_conditioning
        ):
            # No rooms configured at all - don't control thermostat
            thermostat_state.recommended_action = ThermostatAction.NONE
            thermostat_state.action_reason = "No rooms configured"
            return thermostat_state

        # Rooms configured but none currently active/critical are treated the same
        # as "all rooms satiated": recommend turning the thermostat off (subject to
        # min-cycle timers) so it doesn't keep running on its own schedule/setpoint.
        if not needs_conditioning:
            # All active rooms satiated and no critical rooms - should turn off
            if is_on:
                can_off, reason = self.can_turn_off(now)
                if can_off:
                    thermostat_state.recommended_action = ThermostatAction.TURN_OFF
                    thermostat_state.action_reason = (
                        f"All {satiated_count} active rooms satiated, no critical rooms"
                    )
                else:
                    thermostat_state.recommended_action = ThermostatAction.WAIT_CYCLE_ON
                    thermostat_state.action_reason = f"Want to turn off but {reason}"
            else:
                thermostat_state.recommended_action = ThermostatAction.NONE
                thermostat_state.action_reason = "Already off, all rooms satiated"
        else:
            # Some rooms need conditioning (active unsatiated or critical)
            reason_parts = []
            if unsatiated_active > 0:
                reason_parts.append(f"{unsatiated_active} active rooms need conditioning")
            if critical_count > 0:
                reason_parts.append(f"{critical_count} critical rooms")
            # Add mode-independent critical needs (e.g., cold basement when trend=COOL)
            if main_rooms_need_heat and critical_count == 0 and unsatiated_active == 0:
                reason_parts.append("inactive room(s) in critical heat range")
            if main_rooms_need_cool and critical_count == 0 and unsatiated_active == 0:
                reason_parts.append("inactive room(s) in critical cool range")
            if predictive_needs_conditioning:
                predictive_label = (
                    "pre-heating" if predictive_hvac_mode == HVACMode.HEAT else "pre-cooling"
                )
                reason_parts.append(
                    f"Predictive Comfort recommends {predictive_label}"
                )

            if not is_on:
                # Apply consensus logic: only turn on if the inferred mode aligns
                # with what the rooms need
                mode_to_engage: HVACMode | None = None
                consensus_reason: str | None = None

                if inferred_mode == HVACMode.HEAT and main_rooms_need_heat:
                    mode_to_engage = HVACMode.HEAT
                    consensus_reason = "Trend=HEAT, rooms need heat"
                elif inferred_mode == HVACMode.COOL and main_rooms_need_cool:
                    mode_to_engage = HVACMode.COOL
                    consensus_reason = "Trend=COOL, rooms need cool"
                elif inferred_mode is None:
                    # Can't infer mode (no sensors/targets) - fall back to what rooms need
                    if main_rooms_need_heat:
                        mode_to_engage = HVACMode.HEAT
                        consensus_reason = "No trend data, rooms need heat"
                    elif main_rooms_need_cool:
                        mode_to_engage = HVACMode.COOL
                        consensus_reason = "No trend data, rooms need cool"

                if mode_to_engage is None:
                    if (
                        predictive_needs_conditioning
                        and predictive_hvac_mode in (HVACMode.HEAT, HVACMode.COOL)
                    ):
                        mode_to_engage = predictive_hvac_mode
                        consensus_reason = (
                            predictive_reason
                            or f"Predictive Comfort recommends {predictive_hvac_mode.value}"
                        )
                    else:
                        # Mismatch: trend doesn't align with what rooms need.
                        _LOGGER.debug(
                            "Consensus mismatch: inferred_mode=%s, rooms_need_heat=%s, rooms_need_cool=%s - not turning on",
                            inferred_mode.value if inferred_mode else None,
                            rooms_need_heat,
                            rooms_need_cool,
                        )

                if mode_to_engage:
                    can_on, cycle_reason = self.can_turn_on(now)
                    if can_on:
                        thermostat_state.recommended_action = ThermostatAction.TURN_ON
                        thermostat_state.action_reason = f"{' and '.join(reason_parts)} ({consensus_reason})"
                        # Store the mode to engage so execute_action knows which mode to use
                        thermostat_state.inferred_hvac_mode = mode_to_engage
                        if mode_to_engage in (HVACMode.HEAT, HVACMode.COOL):
                            main_demand = (mode_to_engage == HVACMode.HEAT and main_rooms_need_heat) or (
                                mode_to_engage == HVACMode.COOL and main_rooms_need_cool
                            )
                            house_os, source = (heat_os, heat_source) if mode_to_engage == HVACMode.HEAT else (cool_os, cool_source)
                            if main_demand and house_os > 0:
                                thermostat_state.proposed_turn_on_cycle = CycleLatch(
                                    mode_to_engage, now, house_os, source, outdoor_temperature
                                )
                    else:
                        thermostat_state.recommended_action = ThermostatAction.WAIT_CYCLE_OFF
                        thermostat_state.action_reason = f"Want to turn on but {cycle_reason}"
                else:
                    # No consensus - don't turn on
                    thermostat_state.recommended_action = ThermostatAction.NONE
                    if inferred_mode == HVACMode.HEAT and rooms_need_cool:
                        thermostat_state.action_reason = (
                            f"Anomaly: house trend is HEAT but rooms need COOL "
                            f"({' and '.join(reason_parts)})"
                        )
                    elif inferred_mode == HVACMode.COOL and rooms_need_heat:
                        thermostat_state.action_reason = (
                            f"Anomaly: house trend is COOL but rooms need HEAT "
                            f"({' and '.join(reason_parts)})"
                        )
                    else:
                        thermostat_state.action_reason = f"No clear mode consensus ({' and '.join(reason_parts)})"
            else:
                current_mode_has_main_demand = (
                    (hvac_mode == HVACMode.HEAT and main_rooms_need_heat)
                    or (hvac_mode == HVACMode.COOL and main_rooms_need_cool)
                )
                predictive_requests_mode_change = (
                    predictive_needs_conditioning
                    and predictive_hvac_mode in (HVACMode.HEAT, HVACMode.COOL)
                    and hvac_mode in (HVACMode.HEAT, HVACMode.COOL, HVACMode.HEAT_COOL)
                    and hvac_mode != predictive_hvac_mode
                    and not current_mode_has_main_demand
                )
                current_mode_has_demand = (
                    (hvac_mode == HVACMode.HEAT and rooms_need_heat)
                    or (hvac_mode == HVACMode.COOL and rooms_need_cool)
                )
                # When Predictive Comfort is what keeps the current mode running,
                # turning off for a trend mismatch would only let the off path
                # re-engage the same predictive mode after the cycle timer.
                predictive_holds_current_mode = (
                    predictive_needs_conditioning
                    and predictive_hvac_mode == hvac_mode
                )
                opposite_cool_sensor_exceeded = any(
                    room.is_active
                    and room.sensor_readings
                    and max(room.sensor_readings.values())
                    > (
                        room.target_temp_high
                        if room.target_temp_high is not None
                        else effective_target_high
                    )
                    + self._temperature_deadband
                    for area_id, room in rooms_for_mode_check.items()
                    if area_id not in heat_load_area_ids
                )
                opposite_heat_sensor_exceeded = any(
                    room.is_active
                    and room.sensor_readings
                    and min(room.sensor_readings.values())
                    < (
                        room.target_temp_low
                        if room.target_temp_low is not None
                        else effective_target_low
                    )
                    - self._temperature_deadband
                    for room in rooms_for_mode_check.values()
                )
                opposite_mode_override = (
                    (hvac_mode == HVACMode.HEAT and (main_rooms_need_cool or opposite_cool_sensor_exceeded))
                    or (hvac_mode == HVACMode.COOL and (main_rooms_need_heat or opposite_heat_sensor_exceeded))
                )
                current_mode_mismatches_trend = (
                    hvac_mode in (HVACMode.HEAT, HVACMode.COOL)
                    and inferred_mode in (HVACMode.HEAT, HVACMode.COOL)
                    and hvac_mode != inferred_mode
                    and current_mode_has_demand
                    and not predictive_holds_current_mode
                    and not (
                        (active_cycle is not None and active_cycle.mode == hvac_mode
                         and not opposite_mode_override)
                        or (any(room.critical_hold and room.critical_hold_mode == hvac_mode
                                for room in thermostat_state.room_states.values())
                            and not opposite_mode_override)
                    )
                )
                if predictive_requests_mode_change:
                    thermostat_state.recommended_action = ThermostatAction.TURN_ON
                    thermostat_state.inferred_hvac_mode = predictive_hvac_mode
                    thermostat_state.action_reason = (
                        f"Predictive Comfort recommends {predictive_hvac_mode.value}; "
                        f"switching from {hvac_mode.value}"
                    )
                elif current_mode_mismatches_trend:
                    trend_mode = inferred_mode.value.upper()
                    current_mode = hvac_mode.value.upper()
                    mismatch_reason = (
                        f"Anomaly: house trend is {trend_mode} but rooms need {current_mode} "
                        f"({' and '.join(reason_parts)})"
                    )
                    can_off, cycle_reason = self.can_turn_off(now)
                    if can_off:
                        thermostat_state.recommended_action = ThermostatAction.TURN_OFF
                        thermostat_state.action_reason = f"{mismatch_reason}; turning off"
                    else:
                        thermostat_state.recommended_action = ThermostatAction.WAIT_CYCLE_ON
                        thermostat_state.action_reason = (
                            f"Want to turn off because {mismatch_reason} but {cycle_reason}"
                        )
                elif self._temperature_setpoint_needs_update(hvac_mode, thermostat_state):
                    thermostat_state.recommended_action = ThermostatAction.UPDATE_SETPOINT
                    thermostat_state.action_reason = (
                        f"Already on, {' and '.join(reason_parts)}, updating thermostat setpoint"
                    )
                else:
                    thermostat_state.recommended_action = ThermostatAction.NONE
                    thermostat_state.action_reason = f"Already on, {' and '.join(reason_parts)}"

        return thermostat_state

    def get_summary(
        self,
        active_areas: list[AreaOccupancyState],
        area_temp_sensors: dict[str, list[str]],
        inactive_areas: list[AreaOccupancyState] | None = None,
        respect_user_off: bool = True,
        eco_mode: bool = False,
    ) -> dict[str, Any]:
        """Get a summary of the current thermostat control state.

        Args:
            active_areas: List of active areas.
            area_temp_sensors: Dict of area_id -> temperature sensor list.
            inactive_areas: List of inactive areas to check for critical temps.
            respect_user_off: Whether to respect user's choice to turn thermostat off.
            eco_mode: Whether eco mode is enabled (only consider active rooms).

        Returns:
            Dict with summary information.
        """
        state = self.evaluate_thermostat_action(
            active_areas, area_temp_sensors, inactive_areas,
            respect_user_off=respect_user_off,
            eco_mode=eco_mode,
        )

        return {
            "thermostat_entity_id": state.thermostat_entity_id,
            "hvac_mode": state.hvac_mode.value if state.hvac_mode else None,
            "is_on": state.is_on,
            "thermostat_available": state.thermostat_available,
            "target_temperature": state.target_temperature,
            "target_temp_low": state.target_temp_low,
            "target_temp_high": state.target_temp_high,
            "temperature_deadband": self._temperature_deadband,
            "is_paused_by_contact_sensors": self._is_paused_by_contact_sensors,
            "we_turned_off": self._we_turned_off,
            "eco_mode": eco_mode,
            "active_room_count": state.active_room_count,
            "satiated_room_count": state.satiated_room_count,
            "critical_room_count": state.critical_room_count,
            "all_active_rooms_satiated": state.all_active_rooms_satiated,
            "inferred_hvac_mode": state.inferred_hvac_mode.value if state.inferred_hvac_mode else None,
            "rooms_need_heat": state.rooms_need_heat,
            "rooms_need_cool": state.rooms_need_cool,
            "recommended_action": state.recommended_action.value,
            "action_reason": state.action_reason,
            "min_cycle_on_minutes": self._min_cycle_on_minutes,
            "min_cycle_off_minutes": self._min_cycle_off_minutes,
            "unoccupied_heating_threshold": self._unoccupied_heating_threshold,
            "unoccupied_cooling_threshold": self._unoccupied_cooling_threshold,
            "hysteresis": self.get_hysteresis_diagnostics(),
            "rooms": {
                area_id: {
                    "area_name": room.area_name,
                    "is_active": room.is_active,
                    "is_satiated": room.is_satiated,
                    "is_critical": room.is_critical,
                    "satiation_reason": room.satiation_reason.value,
                    "critical_reason": room.critical_reason,
                    "determining_sensor": room.determining_sensor,
                    "determining_temperature": room.determining_temperature,
                    "sensor_readings": room.sensor_readings,
                    "cycle_latched": room.cycle_latched,
                    "turn_on_temperature": room.turn_on_temperature,
                    "turn_off_temperature": room.turn_off_temperature,
                    "effective_overshoot": room.effective_overshoot,
                    "critical_hold": room.critical_hold,
                    "critical_release_temperature": room.critical_release_temperature,
                }
                for area_id, room in state.room_states.items()
            },
        }

    @staticmethod
    def _temperature_matches(
        current_temperature: Any,
        desired_temperature: float,
    ) -> bool:
        """Return whether two temperature values are effectively equal."""
        try:
            current_float = float(current_temperature)
        except (TypeError, ValueError):
            return False

        return abs(current_float - desired_temperature) < 0.1

    def _get_temperature_service_data(
        self,
        target_mode: HVACMode | str | None,
        thermostat_state: ThermostatState,
    ) -> dict[str, Any] | None:
        """Build climate.set_temperature data for the target HVAC mode."""
        if isinstance(target_mode, str):
            try:
                target_mode = HVACMode(target_mode)
            except ValueError:
                return None

        if target_mode is None:
            return None

        if target_mode == HVACMode.HEAT:
            if thermostat_state.target_temperature is None and thermostat_state.target_temp_low is None:
                return None
            if thermostat_state.target_source == "virtual" and not thermostat_state.predictive_target_applied:
                cycle = thermostat_state.proposed_turn_on_cycle
                if cycle is None or cycle.mode != target_mode:
                    cycle = thermostat_state.proposed_cycle if thermostat_state.proposed_cycle_action != "clear" else None
                if cycle is not None and cycle.mode == target_mode and cycle.overshoot > 0:
                    unit = infer_temperature_unit_from_targets(thermostat_state.target_temperature,
                        thermostat_state.target_temp_low, thermostat_state.target_temp_high, fallback=self._temperature_unit)
                    step = 0.5 if unit == UnitOfTemperature.CELSIUS else 1.0
                    overshoot = math.ceil(cycle.overshoot / step) * step
                    base = thermostat_state.target_temp_low if thermostat_state.target_temp_low is not None else thermostat_state.target_temperature
                    if thermostat_state.target_temp_high is not None and thermostat_state.target_temp_high > base:
                        overshoot = min(overshoot, max(0.0, thermostat_state.target_temp_high - max(self._temperature_deadband, 0.1) - base))
                    return {"entity_id": self.thermostat_entity_id,
                            "temperature": base + self._heating_boost_offset + overshoot}
            if thermostat_state.target_temperature is None:
                return None
            return {
                "entity_id": self.thermostat_entity_id,
                "temperature": thermostat_state.target_temperature + self._heating_boost_offset,
            }

        if target_mode == HVACMode.COOL:
            if thermostat_state.target_temperature is None and thermostat_state.target_temp_high is None:
                return None
            if thermostat_state.target_source == "virtual" and not thermostat_state.predictive_target_applied:
                cycle = thermostat_state.proposed_turn_on_cycle
                if cycle is None or cycle.mode != target_mode:
                    cycle = thermostat_state.proposed_cycle if thermostat_state.proposed_cycle_action != "clear" else None
                if cycle is not None and cycle.mode == target_mode and cycle.overshoot > 0:
                    unit = infer_temperature_unit_from_targets(thermostat_state.target_temperature,
                        thermostat_state.target_temp_low, thermostat_state.target_temp_high, fallback=self._temperature_unit)
                    step = 0.5 if unit == UnitOfTemperature.CELSIUS else 1.0
                    overshoot = math.ceil(cycle.overshoot / step) * step
                    base = thermostat_state.target_temp_high if thermostat_state.target_temp_high is not None else thermostat_state.target_temperature
                    if thermostat_state.target_temp_low is not None and thermostat_state.target_temp_low < base:
                        overshoot = min(overshoot, max(0.0, base - (thermostat_state.target_temp_low + max(self._temperature_deadband, 0.1))))
                    return {"entity_id": self.thermostat_entity_id,
                            "temperature": base - self._cooling_boost_offset - overshoot}
            if thermostat_state.target_temperature is None:
                return None
            return {
                "entity_id": self.thermostat_entity_id,
                "temperature": thermostat_state.target_temperature - self._cooling_boost_offset,
            }

        if target_mode == HVACMode.HEAT_COOL:
            service_data: dict[str, Any] = {"entity_id": self.thermostat_entity_id}
            if thermostat_state.target_temp_low is not None:
                service_data["target_temp_low"] = (
                    thermostat_state.target_temp_low + self._heating_boost_offset
                )
            if thermostat_state.target_temp_high is not None:
                service_data["target_temp_high"] = (
                    thermostat_state.target_temp_high - self._cooling_boost_offset
                )
            if len(service_data) == 1:
                return None
            return service_data

        return None

    def _temperature_setpoint_needs_update(
        self,
        target_mode: HVACMode | str | None,
        thermostat_state: ThermostatState,
    ) -> bool:
        """Return whether the physical thermostat target differs from desired targets."""
        service_data = self._get_temperature_service_data(target_mode, thermostat_state)
        if service_data is None:
            return False

        state = self.hass.states.get(self.thermostat_entity_id)
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return False

        for attribute_name in (ATTR_TEMPERATURE, ATTR_TARGET_TEMP_LOW, ATTR_TARGET_TEMP_HIGH):
            if attribute_name not in service_data:
                continue
            if not self._temperature_matches(
                state.attributes.get(attribute_name),
                service_data[attribute_name],
            ):
                return True

        return False

    async def _apply_boost_temperature(
        self,
        target_mode: HVACMode | str | None,
        thermostat_state: ThermostatState,
    ) -> bool:
        """Apply the target temperature (with optional boost offset) to the physical thermostat.

        This ensures the physical thermostat has the correct target temperature set,
        including any away mode adjustments. The optional boost offset raises the heat
        setpoint (or lowers the cool setpoint) to overcome the thermostat's internal
        deadband and ensure it actually calls for heating/cooling.

        Args:
            target_mode: The HVAC mode being set (heat, cool, heat_cool).
            thermostat_state: The current thermostat state with target temperatures.
        """
        service_data = self._get_temperature_service_data(target_mode, thermostat_state)
        if service_data is None:
            _LOGGER.debug("No target temperature available for mode %s", target_mode)
            return False

        _LOGGER.info(
            "Setting %s thermostat target: %s",
            self.thermostat_entity_id,
            {key: value for key, value in service_data.items() if key != "entity_id"},
        )
        await self.hass.services.async_call(
            "climate",
            "set_temperature",
            service_data,
            blocking=True,
        )
        return True

    async def async_execute_action(
        self,
        thermostat_state: ThermostatState,
    ) -> bool:
        """Execute the recommended thermostat action.

        Args:
            thermostat_state: The evaluated thermostat state with recommended_action.

        Returns:
            True if an action was executed, False otherwise.
        """
        if thermostat_state.recommended_action == ThermostatAction.NONE:
            return False

        if thermostat_state.recommended_action in (
            ThermostatAction.WAIT_CYCLE_ON,
            ThermostatAction.WAIT_CYCLE_OFF,
        ):
            _LOGGER.debug(
                "Thermostat action %s - waiting for cycle protection: %s",
                thermostat_state.recommended_action.value,
                thermostat_state.action_reason,
            )
            return False

        if thermostat_state.recommended_action == ThermostatAction.UPDATE_SETPOINT:
            target_mode = thermostat_state.hvac_mode
            if target_mode is None or target_mode == HVACMode.OFF:
                target_mode = thermostat_state.inferred_hvac_mode

            _LOGGER.info(
                "Executing thermostat UPDATE_SETPOINT action for %s. Reason: %s",
                self.thermostat_entity_id,
                thermostat_state.action_reason,
            )
            return await self._apply_boost_temperature(target_mode, thermostat_state)

        if thermostat_state.recommended_action == ThermostatAction.TURN_ON:
            # Use the inferred HVAC mode from consensus logic
            # This is set during evaluate_thermostat_action based on global trend
            if (
                thermostat_state.inferred_hvac_mode
                and thermostat_state.inferred_hvac_mode != HVACMode.OFF
            ):
                target_mode = thermostat_state.inferred_hvac_mode
            elif self._previous_hvac_mode and self._previous_hvac_mode != HVACMode.OFF:
                # Fall back to previous mode if no inferred mode
                try:
                    target_mode = HVACMode(self._previous_hvac_mode)
                except ValueError:
                    target_mode = HVACMode.HEAT
            else:
                # Default to heat if nothing else available
                target_mode = HVACMode.HEAT

            _LOGGER.info(
                "Executing thermostat TURN_ON action: setting %s to %s. Reason: %s",
                self.thermostat_entity_id,
                target_mode.value if hasattr(target_mode, 'value') else target_mode,
                thermostat_state.action_reason,
            )

            await self.hass.services.async_call(
                "climate",
                "set_hvac_mode",
                {
                    "entity_id": self.thermostat_entity_id,
                    "hvac_mode": target_mode.value if hasattr(target_mode, 'value') else target_mode,
                },
                blocking=True,
            )

            if thermostat_state.proposed_turn_on_cycle is not None:
                self._cycle = thermostat_state.proposed_turn_on_cycle
                self._cycle_suppressed_mode = None
                self._state_dirty = True
                self._schedule_hysteresis_save()
            elif (self._cycle is not None and self._cycle.mode != target_mode) or (
                thermostat_state.hvac_mode in (HVACMode.HEAT, HVACMode.COOL)
                and target_mode in (HVACMode.HEAT, HVACMode.COOL)
                and thermostat_state.hvac_mode != target_mode
            ):
                self._cycle = None
                self._cycle_suppressed_mode = None
                self._state_dirty = True
                self._schedule_hysteresis_save()

            # Apply boost offset to temperature setpoint to ensure thermostat calls for heat/cool
            # This overcomes the physical thermostat's internal deadband
            await self._apply_boost_temperature(target_mode, thermostat_state)

            # Set fan to ON when heating/cooling to ensure airflow
            if self.supports_fan_mode():
                fan_on_mode = self._get_best_fan_on_mode()
                if fan_on_mode:
                    current_fan_mode = self.get_fan_mode()
                    # Store previous fan mode if we haven't already
                    if not self._we_changed_fan_mode and current_fan_mode:
                        self._previous_fan_mode = current_fan_mode

                    if current_fan_mode != fan_on_mode:
                        _LOGGER.info(
                            "Setting fan mode to '%s' for active conditioning (was '%s')",
                            fan_on_mode,
                            current_fan_mode,
                        )
                        await self.hass.services.async_call(
                            "climate",
                            "set_fan_mode",
                            {
                                "entity_id": self.thermostat_entity_id,
                                "fan_mode": fan_on_mode,
                            },
                            blocking=True,
                        )
                        self._we_changed_fan_mode = True

            # Update cycle tracking and clear our turn-off flag
            self.record_thermostat_on()
            self._we_turned_off = False
            return True

        if thermostat_state.recommended_action == ThermostatAction.TURN_OFF:
            _LOGGER.info(
                "Executing thermostat TURN_OFF action: setting %s to off. Reason: %s",
                self.thermostat_entity_id,
                thermostat_state.action_reason,
            )

            # Store current mode before turning off
            current_state = self.hass.states.get(self.thermostat_entity_id)
            if current_state and current_state.state not in (
                STATE_UNAVAILABLE,
                STATE_UNKNOWN,
                HVACMode.OFF.value,
                "off",
            ):
                self._previous_hvac_mode = current_state.state

            # Set fan to AUTO/OFF when not conditioning to save energy
            if self.supports_fan_mode():
                fan_off_mode = self._get_best_fan_off_mode()
                if fan_off_mode:
                    current_fan_mode = self.get_fan_mode()
                    # Store previous fan mode if we haven't already
                    if not self._we_changed_fan_mode and current_fan_mode:
                        self._previous_fan_mode = current_fan_mode

                    if current_fan_mode != fan_off_mode:
                        _LOGGER.info(
                            "Setting fan mode to '%s' when turning off (was '%s')",
                            fan_off_mode,
                            current_fan_mode,
                        )
                        await self.hass.services.async_call(
                            "climate",
                            "set_fan_mode",
                            {
                                "entity_id": self.thermostat_entity_id,
                                "fan_mode": fan_off_mode,
                            },
                            blocking=True,
                        )
                        self._we_changed_fan_mode = True

            await self.hass.services.async_call(
                "climate",
                "set_hvac_mode",
                {
                    "entity_id": self.thermostat_entity_id,
                    "hvac_mode": HVACMode.OFF.value,
                },
                blocking=True,
            )

            # Update cycle tracking and set our turn-off flag
            self.record_thermostat_off()
            self._we_turned_off = True
            self._cycle = None
            self._cycle_suppressed_mode = None
            self._state_dirty = True
            self._schedule_hysteresis_save()
            return True

        return False

    async def async_setup(self) -> None:
        """Set up the thermostat controller and restore state from storage."""
        await self._async_restore_state()

    async def async_shutdown(self) -> None:
        """Shut down the thermostat controller and save state."""
        await self._async_save_state()

    async def _async_save_state(self) -> None:
        """Save thermostat controller state to storage."""
        if self._store is None:
            return

        state_data = self._build_state_payload()
        self._state_dirty = False
        await self._store.async_save(state_data)
        _LOGGER.debug(
            "Saved thermostat controller state: we_turned_off=%s, previous_hvac_mode=%s, "
            "previous_fan_mode=%s, target_temps=(%s, %s, %s)",
            self._we_turned_off,
            self._previous_hvac_mode,
            self._previous_fan_mode,
            self._stored_target_temp,
            self._stored_target_temp_low,
            self._stored_target_temp_high,
        )

    def _build_state_payload(self) -> dict[str, Any]:
        """Build the complete state for immediate and deferred saves."""
        cycle = self._cycle
        return {
            "we_turned_off": self._we_turned_off,
            "previous_hvac_mode": self._previous_hvac_mode,
            "previous_fan_mode": self._previous_fan_mode,
            "we_changed_fan_mode": self._we_changed_fan_mode,
            "stored_target_temp": self._stored_target_temp,
            "stored_target_temp_low": self._stored_target_temp_low,
            "stored_target_temp_high": self._stored_target_temp_high,
            "last_on_time": self._last_on_time.isoformat() if self._last_on_time else None,
            "last_off_time": self._last_off_time.isoformat() if self._last_off_time else None,
            "saved_at": dt_util.utcnow().isoformat(),
            "cycle_latch": {
                "mode": cycle.mode.value, "started_at": cycle.started_at.isoformat(),
                "overshoot": cycle.overshoot, "overshoot_source": cycle.overshoot_source,
                "outdoor_temperature": cycle.outdoor_temperature,
                "last_active_action_at": cycle.last_active_action_at.isoformat() if cycle.last_active_action_at else None,
            } if cycle else None,
            "critical_latch": dict(self._critical_latch),
        }

    async def _async_restore_state(self) -> None:
        """Restore thermostat controller state from storage."""
        if self._store is None:
            return

        stored_data = await self._store.async_load()
        if stored_data is None:
            _LOGGER.debug("No stored thermostat controller state found")
            return

        if stored_data.get("we_turned_off"):
            self._we_turned_off = True

        if stored_data.get("previous_hvac_mode"):
            self._previous_hvac_mode = stored_data["previous_hvac_mode"]

        # Restore fan mode tracking
        if stored_data.get("previous_fan_mode"):
            self._previous_fan_mode = stored_data["previous_fan_mode"]
        if stored_data.get("we_changed_fan_mode"):
            self._we_changed_fan_mode = True

        # Restore stored target temperatures
        if stored_data.get("stored_target_temp") is not None:
            self._stored_target_temp = stored_data["stored_target_temp"]
        if stored_data.get("stored_target_temp_low") is not None:
            self._stored_target_temp_low = stored_data["stored_target_temp_low"]
        if stored_data.get("stored_target_temp_high") is not None:
            self._stored_target_temp_high = stored_data["stored_target_temp_high"]

        if stored_data.get("last_on_time"):
            try:
                self._last_on_time = datetime.fromisoformat(stored_data["last_on_time"])
            except (ValueError, TypeError):
                self._last_on_time = None
        if stored_data.get("last_off_time"):
            try:
                self._last_off_time = datetime.fromisoformat(stored_data["last_off_time"])
            except (ValueError, TypeError):
                self._last_off_time = None
        try:
            saved_at = datetime.fromisoformat(stored_data["saved_at"])
        except (KeyError, ValueError, TypeError):
            saved_at = None
        if saved_at is not None and dt_util.utcnow() - saved_at <= timedelta(minutes=CYCLE_LATCH_RESTORE_MAX_AGE_MINUTES):
            cycle = stored_data.get("cycle_latch")
            if isinstance(cycle, dict):
                try:
                    self._cycle = CycleLatch(
                        HVACMode(cycle["mode"]), datetime.fromisoformat(cycle["started_at"]),
                        cycle["overshoot"], cycle["overshoot_source"], cycle.get("outdoor_temperature"),
                        datetime.fromisoformat(cycle["last_active_action_at"]) if cycle.get("last_active_action_at") else None,
                    )
                except (KeyError, ValueError, TypeError):
                    self._cycle = None
            critical = stored_data.get("critical_latch")
            if isinstance(critical, dict):
                self._critical_latch = {key: value for key, value in critical.items() if value in ("heat", "cool")}

        _LOGGER.debug(
            "Restored thermostat controller state: we_turned_off=%s, previous_hvac_mode=%s, "
            "previous_fan_mode=%s, target_temps=(%s, %s, %s) (saved at %s)",
            self._we_turned_off,
            self._previous_hvac_mode,
            self._previous_fan_mode,
            self._stored_target_temp,
            self._stored_target_temp_low,
            self._stored_target_temp_high,
            stored_data.get("saved_at", "unknown"),
        )
