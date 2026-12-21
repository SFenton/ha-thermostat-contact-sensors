"""Climate platform for Thermostat Contact Sensors integration.

This module provides virtual thermostats for each configured area.
These virtual thermostats are always in heat_cool mode, allowing users
to set both heating and cooling target temperatures for each area.
"""
from __future__ import annotations

import logging
from collections import Counter
from dataclasses import dataclass
from typing import Any, Self

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_TEMPERATURE,
    CONF_NAME,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import ExtraStoredData, RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    CONF_AREA_ENABLED,
    CONF_TEMPERATURE_SENSORS,
    DOMAIN,
)
from .coordinator import ThermostatContactSensorsCoordinator
from .thermostat_control import get_temperature_from_state

_LOGGER = logging.getLogger(__name__)

# Default temperature values in Fahrenheit
DEFAULT_MIN_TEMP = 45.0  # Minimum setpoint temperature (°F)
DEFAULT_MAX_TEMP = 95.0  # Maximum setpoint temperature (°F)
DEFAULT_TARGET_TEMP_LOW = 71.0  # Default heating target (°F)
DEFAULT_TARGET_TEMP_HIGH = 78.0  # Default cooling target (°F)
DEFAULT_TEMP_STEP = 0.5  # Temperature step increment


@dataclass
class VirtualThermostatExtraStoredData(ExtraStoredData):
    """Extra stored data for virtual thermostat."""

    target_temp_low: float
    target_temp_high: float

    def as_dict(self) -> dict[str, Any]:
        """Return a dict representation of the extra data."""
        return {
            "target_temp_low": self.target_temp_low,
            "target_temp_high": self.target_temp_high,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self | None:
        """Initialize extra data from a dict."""
        if data is None:
            return None
        try:
            return cls(
                target_temp_low=float(data["target_temp_low"]),
                target_temp_high=float(data["target_temp_high"]),
            )
        except (KeyError, ValueError, TypeError):
            return None


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up climate entities for each area."""
    coordinator: ThermostatContactSensorsCoordinator = entry.runtime_data

    entities: list[ClimateEntity] = []

    # Create a virtual thermostat for each enabled area
    for area_id, area_config in coordinator.areas_config.items():
        if area_config.get(CONF_AREA_ENABLED, True):
            entities.append(
                AreaVirtualThermostat(coordinator, entry, area_id)
            )

    # Create the global virtual thermostat
    entities.append(GlobalVirtualThermostat(coordinator, entry))

    # Create the eco away virtual thermostat
    entities.append(EcoAwayVirtualThermostat(coordinator, entry))

    async_add_entities(entities)


class AreaVirtualThermostat(CoordinatorEntity, RestoreEntity, ClimateEntity):
    """Virtual thermostat for an area.
    
    This climate entity is always in heat_cool mode, allowing users to set
    both heating and cooling target temperatures. These targets are used
    by the integration to control the physical thermostat based on area
    occupancy and temperature readings.
    """

    _attr_has_entity_name = True
    _attr_hvac_mode = HVACMode.HEAT_COOL
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE_RANGE
    )
    _attr_temperature_unit = UnitOfTemperature.FAHRENHEIT
    _attr_target_temperature_step = DEFAULT_TEMP_STEP
    _attr_min_temp = DEFAULT_MIN_TEMP
    _attr_max_temp = DEFAULT_MAX_TEMP

    def __init__(
        self,
        coordinator: ThermostatContactSensorsCoordinator,
        entry: ConfigEntry,
        area_id: str,
    ) -> None:
        """Initialize the virtual thermostat."""
        super().__init__(coordinator)
        self._attr_hvac_modes = [HVACMode.HEAT_COOL]
        self._entry = entry
        self._area_id = area_id

        # Get area name from config
        area_config = coordinator.areas_config.get(area_id, {})
        self._area_name = area_config.get("name", area_id.replace("_", " ").title())

        self._attr_unique_id = f"{entry.entry_id}_{area_id}_thermostat"
        self._attr_name = f"{self._area_name} Virtual Thermostat"

        # Initialize target temperatures with defaults
        self._target_temp_low: float = DEFAULT_TARGET_TEMP_LOW
        self._target_temp_high: float = DEFAULT_TARGET_TEMP_HIGH

    async def async_added_to_hass(self) -> None:
        """Restore state when added to hass."""
        await super().async_added_to_hass()

        restored = False

        # Try to restore from extra stored data first (more reliable)
        if (
            (extra_data := await self.async_get_last_extra_data()) is not None
            and (stored := VirtualThermostatExtraStoredData.from_dict(extra_data.as_dict())) is not None
        ):
            self._target_temp_low = stored.target_temp_low
            self._target_temp_high = stored.target_temp_high
            restored = True
            _LOGGER.info(
                "Restored virtual thermostat %s from extra data: heat=%s, cool=%s",
                self.entity_id, self._target_temp_low, self._target_temp_high
            )

        # Fall back to restoring from state attributes
        if not restored and (last_state := await self.async_get_last_state()) is not None:
            _LOGGER.debug(
                "Restoring state for %s: %s", self.entity_id, last_state.state
            )

            # Restore target temperatures from attributes
            if last_state.attributes:
                if (low := last_state.attributes.get("target_temp_low")) is not None:
                    try:
                        self._target_temp_low = float(low)
                        restored = True
                        _LOGGER.debug(
                            "Restored target_temp_low for %s: %s",
                            self.entity_id, self._target_temp_low
                        )
                    except (ValueError, TypeError):
                        pass

                if (high := last_state.attributes.get("target_temp_high")) is not None:
                    try:
                        self._target_temp_high = float(high)
                        restored = True
                        _LOGGER.debug(
                            "Restored target_temp_high for %s: %s",
                            self.entity_id, self._target_temp_high
                        )
                    except (ValueError, TypeError):
                        pass

            if restored:
                _LOGGER.info(
                    "Restored virtual thermostat %s from state: heat=%s, cool=%s",
                    self.entity_id, self._target_temp_low, self._target_temp_high
                )

        # Register this thermostat with the coordinator
        self._register_with_coordinator()

    @property
    def extra_restore_state_data(self) -> VirtualThermostatExtraStoredData:
        """Return extra state data to be stored for restore on restart."""
        return VirtualThermostatExtraStoredData(
            target_temp_low=self._target_temp_low,
            target_temp_high=self._target_temp_high,
        )

    def _register_with_coordinator(self) -> None:
        """Register this virtual thermostat with the coordinator."""
        coordinator: ThermostatContactSensorsCoordinator = self.coordinator
        if not hasattr(coordinator, "area_thermostats"):
            coordinator.area_thermostats = {}
        coordinator.area_thermostats[self._area_id] = self

    @property
    def device_info(self):
        """Return device info."""
        return {
            "identifiers": {(DOMAIN, self._entry.entry_id)},
            "name": self._entry.data.get(CONF_NAME, "Thermostat Contact Sensors"),
            "manufacturer": "Custom Integration",
            "model": "Thermostat Contact Sensors",
        }

    @property
    def hvac_mode(self) -> HVACMode:
        """Return current HVAC mode - always heat_cool."""
        return HVACMode.HEAT_COOL

    @property
    def hvac_action(self) -> HVACAction:
        """Return current HVAC action based on physical thermostat and room satiation.
        
        Returns heating/cooling if:
        1. The physical thermostat is actively heating/cooling
        2. This room is not satiated (still needs conditioning)
        
        Otherwise returns idle.
        """
        coordinator: ThermostatContactSensorsCoordinator = self.coordinator
        
        # Get the physical thermostat's hvac_action
        physical_action = coordinator.get_physical_thermostat_hvac_action()
        
        if physical_action in (HVACAction.HEATING, HVACAction.COOLING):
            # Check if this room is satiated
            thermostat_state = coordinator.last_thermostat_state
            if thermostat_state:
                room_state = thermostat_state.room_states.get(self._area_id)
                if room_state and not room_state.is_satiated:
                    # Room needs conditioning and thermostat is active
                    return physical_action
        
        return HVACAction.IDLE

    @property
    def target_temperature_low(self) -> float:
        """Return the low target temperature (heating target).
        
        This returns the base/home value - what the user will feel when home.
        For the actual control target (with away adjustment), use effective_target_temp_low.
        """
        return self._target_temp_low

    @property
    def target_temperature_high(self) -> float:
        """Return the high target temperature (cooling target).
        
        This returns the base/home value - what the user will feel when home.
        For the actual control target (with away adjustment), use effective_target_temp_high.
        """
        return self._target_temp_high

    @property
    def effective_target_temp_low(self) -> float:
        """Return the effective heating target with away adjustment applied."""
        coordinator: ThermostatContactSensorsCoordinator = self.coordinator
        if coordinator.is_away and coordinator.away_mode_configured:
            return self._target_temp_low + coordinator.away_heat_temp_diff
        return self._target_temp_low

    @property
    def effective_target_temp_high(self) -> float:
        """Return the effective cooling target with away adjustment applied."""
        coordinator: ThermostatContactSensorsCoordinator = self.coordinator
        if coordinator.is_away and coordinator.away_mode_configured:
            return self._target_temp_high + coordinator.away_cool_temp_diff
        return self._target_temp_high

    @property
    def current_temperature(self) -> float | None:
        """Return the current temperature from area sensors."""
        coordinator: ThermostatContactSensorsCoordinator = self.coordinator

        # Get temperature state for this area from last thermostat evaluation
        thermostat_state = coordinator.last_thermostat_state
        room_state = None
        if thermostat_state is not None:
            room_state = thermostat_state.room_states.get(self._area_id)

        # Return the determining temperature if available
        if room_state is not None and room_state.determining_temperature is not None:
            return round(room_state.determining_temperature, 1)

        # If no determining temp, try to get average of all readings
        if room_state is not None and room_state.sensor_readings:
            readings = list(room_state.sensor_readings.values())
            return round(sum(readings) / len(readings), 1)

        # Rooms filtered out of the current control decision still have live
        # temperature sensors and should not report an empty climate temperature.
        area_config = coordinator.areas_config.get(self._area_id, {})
        live_readings: list[float] = []
        for sensor_id in area_config.get(CONF_TEMPERATURE_SENSORS, []):
            temp = get_temperature_from_state(
                self.hass.states.get(sensor_id), coordinator.temperature_unit
            )
            if temp is not None:
                live_readings.append(temp)

        if live_readings:
            return round(sum(live_readings) / len(live_readings), 1)

        return None

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Set HVAC mode - only heat_cool is supported."""
        if hvac_mode != HVACMode.HEAT_COOL:
            _LOGGER.warning(
                "Virtual thermostat %s only supports heat_cool mode, ignoring %s",
                self.entity_id, hvac_mode
            )
            return
        # No action needed, already in heat_cool mode
        self.async_write_ha_state()

    async def async_set_temperature(
        self, _from_global: bool = False, **kwargs: Any
    ) -> None:
        """Set new target temperatures.
        
        The values set here are the base/home temperatures - what the user will
        feel when home. Away mode adjustments are applied internally for control.
        
        Args:
            _from_global: If True, skip notifying global thermostat (to prevent loops)
            **kwargs: Standard Home Assistant climate arguments
        """
        low = kwargs.get("target_temp_low")
        high = kwargs.get("target_temp_high")
        coordinator: ThermostatContactSensorsCoordinator = self.coordinator

        if low is not None:
            self._target_temp_low = float(low)
            _LOGGER.debug(
                "Set heating target for %s to %s", self._area_id, self._target_temp_low
            )

        if high is not None:
            self._target_temp_high = float(high)
            _LOGGER.debug(
                "Set cooling target for %s to %s", self._area_id, self._target_temp_high
            )

        # Validate that low <= high
        if self._target_temp_low > self._target_temp_high:
            _LOGGER.warning(
                "Heating target (%s) is higher than cooling target (%s) for %s, swapping",
                self._target_temp_low, self._target_temp_high, self._area_id
            )
            self._target_temp_low, self._target_temp_high = (
                self._target_temp_high, self._target_temp_low
            )

        self.async_write_ha_state()

        # Notify global thermostat to recalculate (unless this came from global)
        if not _from_global:
            if hasattr(coordinator, "global_thermostat") and coordinator.global_thermostat:
                coordinator.global_thermostat.async_recalculate_from_areas()
            await coordinator.async_update_thermostat_and_vents()

        _LOGGER.info(
            "Virtual thermostat %s targets updated: heat=%s, cool=%s",
            self._area_id, self._target_temp_low, self._target_temp_high
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return extra state attributes."""
        coordinator: ThermostatContactSensorsCoordinator = self.coordinator

        # Get area occupancy state
        area_state = coordinator.occupancy_tracker.areas.get(self._area_id)

        attrs = {
            "area_id": self._area_id,
            "area_name": self._area_name,
        }
        state = coordinator.last_thermostat_state
        room = state.room_states.get(self._area_id) if state else None
        attrs.update({
            "cycle_latched": room.cycle_latched if room else False,
            "turn_off_temperature": room.turn_off_temperature if room else None,
            "critical_hold": room.critical_hold if room else False,
        })

        if area_state:
            attrs["is_occupied"] = area_state.is_occupied
            attrs["is_active"] = area_state.is_active

        # Get temperature sensors for this area
        area_config = coordinator.areas_config.get(self._area_id, {})
        temp_sensors = area_config.get(CONF_TEMPERATURE_SENSORS, [])
        attrs["temperature_sensors"] = temp_sensors

        # Away mode attributes
        if coordinator.away_mode_configured:
            attrs["away_mode_active"] = coordinator.is_away
            if coordinator.is_away:
                # Show what we're actually targeting right now
                attrs["effective_heat_target"] = self.effective_target_temp_low
                attrs["effective_cool_target"] = self.effective_target_temp_high
                attrs["away_heat_adjustment"] = coordinator.away_heat_temp_diff
                attrs["away_cool_adjustment"] = coordinator.away_cool_temp_diff

        return attrs


@dataclass
class GlobalThermostatExtraStoredData(ExtraStoredData):
    """Extra stored data for global thermostat."""

    target_temp_low: float
    target_temp_high: float
    hvac_mode: str

    def as_dict(self) -> dict[str, Any]:
        """Return a dict representation of the extra data."""
        return {
            "target_temp_low": self.target_temp_low,
            "target_temp_high": self.target_temp_high,
            "hvac_mode": self.hvac_mode,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self | None:
        """Initialize extra data from a dict."""
        if data is None:
            return None
        try:
            return cls(
                target_temp_low=float(data["target_temp_low"]),
                target_temp_high=float(data["target_temp_high"]),
                hvac_mode=str(data.get("hvac_mode", HVACMode.OFF)),
            )
        except (KeyError, ValueError, TypeError):
            return None


class GlobalVirtualThermostat(CoordinatorEntity, RestoreEntity, ClimateEntity):
    """Global virtual thermostat that aggregates all area thermostats.
    
    This climate entity provides a master control over all area thermostats:
    - Heating target = MAX of all area heating targets
    - Cooling target = MIN of all area cooling targets
    
    Supports HEAT, COOL, and OFF modes (no HEAT_COOL).
    
    When the user adjusts this thermostat:
    - Raising heat: All areas with lower heat targets are raised to match
    - Lowering cool: All areas with higher cool targets are lowered to match
    """

    _attr_has_entity_name = True
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE_RANGE
    )
    _attr_temperature_unit = UnitOfTemperature.FAHRENHEIT
    _attr_target_temperature_step = DEFAULT_TEMP_STEP
    _attr_min_temp = DEFAULT_MIN_TEMP
    _attr_max_temp = DEFAULT_MAX_TEMP

    def __init__(
        self,
        coordinator: ThermostatContactSensorsCoordinator,
        entry: ConfigEntry,
    ) -> None:
        """Initialize the global virtual thermostat."""
        super().__init__(coordinator)
        self._attr_hvac_modes = [HVACMode.OFF, HVACMode.HEAT, HVACMode.COOL]
        self._entry = entry

        self._attr_unique_id = f"{entry.entry_id}_global_thermostat"
        self._attr_name = "Global Virtual Thermostat"

        # Initialize HVAC mode and target temperatures with defaults
        self._hvac_mode: HVACMode = HVACMode.OFF
        self._target_temp_low: float = DEFAULT_TARGET_TEMP_LOW
        self._target_temp_high: float = DEFAULT_TARGET_TEMP_HIGH

    async def async_added_to_hass(self) -> None:
        """Restore state and register with coordinator."""
        await super().async_added_to_hass()

        restored = False

        # Try to restore from extra stored data first
        if (
            (extra_data := await self.async_get_last_extra_data()) is not None
            and (stored := GlobalThermostatExtraStoredData.from_dict(extra_data.as_dict())) is not None
        ):
            self._target_temp_low = stored.target_temp_low
            self._target_temp_high = stored.target_temp_high
            self._hvac_mode = HVACMode(stored.hvac_mode)
            restored = True
            _LOGGER.info(
                "Restored global thermostat from extra data: mode=%s, heat=%s, cool=%s",
                self._hvac_mode, self._target_temp_low, self._target_temp_high
            )

        # Fall back to restoring from state attributes
        if not restored and (last_state := await self.async_get_last_state()) is not None:
            # Restore hvac_mode from state
            if last_state.state in [HVACMode.OFF, HVACMode.HEAT, HVACMode.COOL]:
                self._hvac_mode = HVACMode(last_state.state)
                restored = True
            if last_state.attributes:
                if (low := last_state.attributes.get("target_temp_low")) is not None:
                    try:
                        self._target_temp_low = float(low)
                        restored = True
                    except (ValueError, TypeError):
                        pass
                if (high := last_state.attributes.get("target_temp_high")) is not None:
                    try:
                        self._target_temp_high = float(high)
                        restored = True
                    except (ValueError, TypeError):
                        pass
            if restored:
                _LOGGER.info(
                    "Restored global thermostat from state: mode=%s, heat=%s, cool=%s",
                    self._hvac_mode, self._target_temp_low, self._target_temp_high
                )

        # Register this thermostat with the coordinator
        self._register_with_coordinator()

        # Recalculate from area thermostats after a brief delay
        # (to ensure all area thermostats are registered first)
        self.hass.async_create_task(self._async_initial_recalculate())

    async def _async_initial_recalculate(self) -> None:
        """Recalculate after initial setup."""
        # Wait for area thermostats to be registered
        await self.hass.async_block_till_done()
        self.async_recalculate_from_areas()

    def _register_with_coordinator(self) -> None:
        """Register this global thermostat with the coordinator."""
        coordinator: ThermostatContactSensorsCoordinator = self.coordinator
        coordinator.global_thermostat = self

    @property
    def extra_restore_state_data(self) -> GlobalThermostatExtraStoredData:
        """Return extra state data to be stored for restore on restart."""
        return GlobalThermostatExtraStoredData(
            target_temp_low=self._target_temp_low,
            target_temp_high=self._target_temp_high,
            hvac_mode=self._hvac_mode,
        )

    @property
    def device_info(self):
        """Return device info."""
        return {
            "identifiers": {(DOMAIN, self._entry.entry_id)},
            "name": self._entry.data.get(CONF_NAME, "Thermostat Contact Sensors"),
            "manufacturer": "Custom Integration",
            "model": "Thermostat Contact Sensors",
        }

    @property
    def hvac_mode(self) -> HVACMode:
        """Return current HVAC mode."""
        return self._hvac_mode

    @property
    def hvac_action(self) -> HVACAction:
        """Return current HVAC action based on physical thermostat.
        
        Returns the physical thermostat's hvac_action if any room needs conditioning,
        otherwise returns idle.
        """
        coordinator: ThermostatContactSensorsCoordinator = self.coordinator
        
        # Get the physical thermostat's hvac_action
        physical_action = coordinator.get_physical_thermostat_hvac_action()
        
        # Check if any area thermostat is actively conditioning
        if (
            physical_action in (HVACAction.HEATING, HVACAction.COOLING)
            and hasattr(coordinator, "area_thermostats")
        ):
            for area_thermostat in coordinator.area_thermostats.values():
                if area_thermostat.hvac_action == physical_action:
                    return physical_action
        
        return HVACAction.IDLE

    @property
    def target_temperature(self) -> float | None:
        """Return the target temperature for HEAT or COOL mode.
        
        This returns the base/home value - what the user will feel when home.
        """
        if self._hvac_mode == HVACMode.HEAT:
            return self.target_temperature_low
        elif self._hvac_mode == HVACMode.COOL:
            return self.target_temperature_high
        return None

    @property
    def target_temperature_low(self) -> float:
        """Return the low target temperature (heating target).
        
        This returns the base/home value - what the user will feel when home.
        For the actual control target (with away adjustment), use effective_target_temp_low.
        """
        return self._target_temp_low

    @property
    def target_temperature_high(self) -> float:
        """Return the high target temperature (cooling target).
        
        This returns the base/home value - what the user will feel when home.
        For the actual control target (with away adjustment), use effective_target_temp_high.
        """
        return self._target_temp_high

    @property
    def effective_target_temp_low(self) -> float:
        """Return the effective heating target with away adjustment applied."""
        coordinator: ThermostatContactSensorsCoordinator = self.coordinator
        if coordinator.is_away and coordinator.away_mode_configured:
            return self._target_temp_low + coordinator.away_heat_temp_diff
        return self._target_temp_low

    @property
    def effective_target_temp_high(self) -> float:
        """Return the effective cooling target with away adjustment applied."""
        coordinator: ThermostatContactSensorsCoordinator = self.coordinator
        if coordinator.is_away and coordinator.away_mode_configured:
            return self._target_temp_high + coordinator.away_cool_temp_diff
        return self._target_temp_high

    @property
    def current_temperature(self) -> float | None:
        """Return the current temperature - average across all areas."""
        coordinator: ThermostatContactSensorsCoordinator = self.coordinator

        if not hasattr(coordinator, "area_thermostats"):
            return None

        temps = []
        for area_thermostat in coordinator.area_thermostats.values():
            temp = area_thermostat.current_temperature
            if temp is not None:
                temps.append(temp)

        if temps:
            return round(sum(temps) / len(temps), 1)
        return None

    @callback
    def async_recalculate_from_areas(self) -> None:
        """Recalculate global baseline from area thermostats using strict majority.

        Adopts a target value only when strictly more than half of all areas share
        that exact value. This lets whole-home fan-out updates (setting all rooms)
        sync the global baseline cleanly while keeping individual per-room overrides
        isolated from the house baseline.
        """
        coordinator: ThermostatContactSensorsCoordinator = self.coordinator

        if not hasattr(coordinator, "area_thermostats") or not coordinator.area_thermostats:
            return

        area_thermostats = list(coordinator.area_thermostats.values())
        total_areas = len(area_thermostats)
        heat_counts = Counter(
            round(float(t.target_temperature_low), 1) for t in area_thermostats
        )
        cool_counts = Counter(
            round(float(t.target_temperature_high), 1) for t in area_thermostats
        )

        new_heat = self._target_temp_low
        if heat_counts:
            top_heat, top_heat_count = heat_counts.most_common(1)[0]
            if top_heat_count * 2 > total_areas:
                new_heat = top_heat

        new_cool = self._target_temp_high
        if cool_counts:
            top_cool, top_cool_count = cool_counts.most_common(1)[0]
            if top_cool_count * 2 > total_areas:
                new_cool = top_cool

        if new_heat <= new_cool:
            if new_heat != self._target_temp_low:
                self._target_temp_low = new_heat
                _LOGGER.debug("Global heat target updated to %s", self._target_temp_low)
            if new_cool != self._target_temp_high:
                self._target_temp_high = new_cool
                _LOGGER.debug("Global cool target updated to %s", self._target_temp_high)

        self.async_write_ha_state()

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Set HVAC mode - supports OFF, HEAT, COOL."""
        if hvac_mode not in [HVACMode.OFF, HVACMode.HEAT, HVACMode.COOL]:
            _LOGGER.warning(
                "Global thermostat only supports OFF, HEAT, COOL modes, ignoring %s",
                hvac_mode
            )
            return
        self._hvac_mode = hvac_mode
        _LOGGER.info("Global thermostat mode set to %s", hvac_mode)
        self.async_write_ha_state()
        coordinator: ThermostatContactSensorsCoordinator = self.coordinator
        await coordinator.async_update_thermostat_and_vents()

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set new global target temperatures and propagate to all area thermostats.

        Propagates requested heating and/or cooling bounds bidirectionally to every
        area thermostat so global dials can both raise and lower targets across the
        whole home.
        """
        raw_low = kwargs.get("target_temp_low")
        raw_high = kwargs.get("target_temp_high")

        new_low = float(raw_low) if raw_low is not None else None
        new_high = float(raw_high) if raw_high is not None else None

        coordinator: ThermostatContactSensorsCoordinator = self.coordinator

        if new_low is not None:
            self._target_temp_low = new_low
        if new_high is not None:
            self._target_temp_high = new_high

        # Validate that low <= high
        if self._target_temp_low > self._target_temp_high:
            _LOGGER.warning(
                "Global heating target (%s) is higher than cooling target (%s), swapping",
                self._target_temp_low, self._target_temp_high
            )
            self._target_temp_low, self._target_temp_high = (
                self._target_temp_high, self._target_temp_low
            )
            if new_low is not None and new_high is not None:
                new_low, new_high = self._target_temp_low, self._target_temp_high

        if hasattr(coordinator, "area_thermostats"):
            for area_id, area_thermostat in coordinator.area_thermostats.items():
                area_low = (
                    new_low
                    if new_low is not None
                    else area_thermostat.target_temperature_low
                )
                area_high = (
                    new_high
                    if new_high is not None
                    else area_thermostat.target_temperature_high
                )
                if area_low > area_high:
                    if new_low is not None and new_high is None:
                        area_high = area_low
                    elif new_high is not None and new_low is None:
                        area_low = area_high
                    else:
                        area_low, area_high = area_high, area_low

                if (
                    area_low != area_thermostat.target_temperature_low
                    or area_high != area_thermostat.target_temperature_high
                ):
                    _LOGGER.debug(
                        "Updating %s targets from global: heat=%s, cool=%s",
                        area_id,
                        area_low,
                        area_high,
                    )
                    # Use _from_global=True to prevent infinite loop
                    await area_thermostat.async_set_temperature(
                        _from_global=True,
                        target_temp_low=area_low,
                        target_temp_high=area_high,
                    )

        self.async_write_ha_state()

        _LOGGER.info(
            "Global thermostat targets updated: heat=%s, cool=%s",
            self._target_temp_low, self._target_temp_high
        )
        if coordinator.predictive_comfort_enabled:
            await coordinator.async_evaluate_predictive_comfort()
        await coordinator.async_update_thermostat_and_vents()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return extra state attributes."""
        coordinator: ThermostatContactSensorsCoordinator = self.coordinator

        attrs = {
            "monitored_areas": [],
            "area_count": 0,
        }

        if hasattr(coordinator, "area_thermostats"):
            attrs["monitored_areas"] = list(coordinator.area_thermostats.keys())
            attrs["area_count"] = len(coordinator.area_thermostats)

            # Show individual area targets (base/home values)
            area_targets = {}
            overridden_areas = {}
            for area_id, area_thermostat in coordinator.area_thermostats.items():
                heat = area_thermostat.target_temperature_low
                cool = area_thermostat.target_temperature_high
                area_targets[area_id] = {
                    "heat": heat,
                    "cool": cool,
                }
                if (
                    round(float(heat), 1) != round(float(self._target_temp_low), 1)
                    or round(float(cool), 1) != round(float(self._target_temp_high), 1)
                ):
                    overridden_areas[area_id] = {
                        "heat": heat,
                        "cool": cool,
                    }
            attrs["area_targets"] = area_targets
            attrs["overridden_areas"] = overridden_areas

        # Away mode attributes
        if coordinator.away_mode_configured:
            attrs["away_mode_active"] = coordinator.is_away
            if coordinator.is_away:
                # Show what we're actually targeting right now
                attrs["effective_heat_target"] = self.effective_target_temp_low
                attrs["effective_cool_target"] = self.effective_target_temp_high
                attrs["away_heat_adjustment"] = coordinator.away_heat_temp_diff
                attrs["away_cool_adjustment"] = coordinator.away_cool_temp_diff
                attrs["presence_entity"] = coordinator.away_presence_entity

        return attrs


@dataclass
class EcoAwayThermostatExtraStoredData(ExtraStoredData):
    """Extra stored data for eco away virtual thermostat."""

    target_temp_low: float
    target_temp_high: float

    def as_dict(self) -> dict[str, Any]:
        """Return a dict representation of the extra data."""
        return {
            "target_temp_low": self.target_temp_low,
            "target_temp_high": self.target_temp_high,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self | None:
        """Initialize extra data from a dict."""
        if data is None:
            return None
        try:
            return cls(
                target_temp_low=float(data["target_temp_low"]),
                target_temp_high=float(data["target_temp_high"]),
            )
        except (KeyError, ValueError, TypeError):
            return None


# Default eco away targets - more conservative than normal
DEFAULT_ECO_AWAY_TEMP_LOW = 62.0  # Lower heating target when eco away
DEFAULT_ECO_AWAY_TEMP_HIGH = 85.0  # Higher cooling target when eco away


class EcoAwayVirtualThermostat(CoordinatorEntity, RestoreEntity, ClimateEntity):
    """Virtual thermostat for eco away mode.
    
    This climate entity is used when eco mode is active AND the user is away
    AND the eco_away_behavior is set to "use_eco_away_targets".
    
    It allows the user to set more conservative/energy-saving targets that
    will be used instead of the regular area targets when away in eco mode.
    """

    _attr_has_entity_name = True
    _attr_hvac_mode = HVACMode.HEAT_COOL
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE_RANGE
    )
    _attr_temperature_unit = UnitOfTemperature.FAHRENHEIT
    _attr_target_temperature_step = DEFAULT_TEMP_STEP
    _attr_min_temp = DEFAULT_MIN_TEMP
    _attr_max_temp = DEFAULT_MAX_TEMP
    _attr_icon = "mdi:leaf-circle-outline"

    def __init__(
        self,
        coordinator: ThermostatContactSensorsCoordinator,
        entry: ConfigEntry,
    ) -> None:
        """Initialize the eco away virtual thermostat."""
        super().__init__(coordinator)
        self._attr_hvac_modes = [HVACMode.HEAT_COOL]
        self._entry = entry

        self._attr_unique_id = f"{entry.entry_id}_eco_away_thermostat"
        self._attr_name = "Eco Away Virtual Thermostat"

        # Initialize with default eco away targets
        self._target_temp_low: float = DEFAULT_ECO_AWAY_TEMP_LOW
        self._target_temp_high: float = DEFAULT_ECO_AWAY_TEMP_HIGH

    async def async_added_to_hass(self) -> None:
        """Restore state when added to hass."""
        await super().async_added_to_hass()

        restored = False

        # Try to restore from extra stored data first
        if (
            (extra_data := await self.async_get_last_extra_data()) is not None
            and (stored := EcoAwayThermostatExtraStoredData.from_dict(extra_data.as_dict())) is not None
        ):
            self._target_temp_low = stored.target_temp_low
            self._target_temp_high = stored.target_temp_high
            restored = True
            _LOGGER.info(
                "Restored eco away thermostat from extra data: heat=%s, cool=%s",
                self._target_temp_low, self._target_temp_high
            )

        # Fall back to restoring from state attributes
        if not restored and (last_state := await self.async_get_last_state()) is not None:
            if last_state.attributes:
                if (low := last_state.attributes.get("target_temp_low")) is not None:
                    try:
                        self._target_temp_low = float(low)
                        restored = True
                    except (ValueError, TypeError):
                        pass
                if (high := last_state.attributes.get("target_temp_high")) is not None:
                    try:
                        self._target_temp_high = float(high)
                        restored = True
                    except (ValueError, TypeError):
                        pass
            if restored:
                _LOGGER.info(
                    "Restored eco away thermostat from state: heat=%s, cool=%s",
                    self._target_temp_low, self._target_temp_high
                )

        # Register this thermostat with the coordinator
        self._register_with_coordinator()

    def _register_with_coordinator(self) -> None:
        """Register this eco away thermostat with the coordinator."""
        coordinator: ThermostatContactSensorsCoordinator = self.coordinator
        coordinator.eco_away_thermostat = self

    @property
    def extra_restore_state_data(self) -> EcoAwayThermostatExtraStoredData:
        """Return extra state data to be stored for restore on restart."""
        return EcoAwayThermostatExtraStoredData(
            target_temp_low=self._target_temp_low,
            target_temp_high=self._target_temp_high,
        )

    @property
    def device_info(self):
        """Return device info."""
        return {
            "identifiers": {(DOMAIN, self._entry.entry_id)},
            "name": self._entry.data.get(CONF_NAME, "Thermostat Contact Sensors"),
            "manufacturer": "Custom Integration",
            "model": "Thermostat Contact Sensors",
        }

    @property
    def target_temperature_low(self) -> float:
        """Return the low target temperature (heating target)."""
        return self._target_temp_low

    @property
    def target_temperature_high(self) -> float:
        """Return the high target temperature (cooling target)."""
        return self._target_temp_high

    @property
    def effective_target_temp_low(self) -> float:
        """Return the effective heating target with away adjustment applied.
        
        Eco away thermostat also respects the away adjustment buffers.
        """
        coordinator: ThermostatContactSensorsCoordinator = self.coordinator
        if coordinator.is_away and coordinator.away_mode_configured:
            return self._target_temp_low + coordinator.away_heat_temp_diff
        return self._target_temp_low

    @property
    def effective_target_temp_high(self) -> float:
        """Return the effective cooling target with away adjustment applied.
        
        Eco away thermostat also respects the away adjustment buffers.
        """
        coordinator: ThermostatContactSensorsCoordinator = self.coordinator
        if coordinator.is_away and coordinator.away_mode_configured:
            return self._target_temp_high + coordinator.away_cool_temp_diff
        return self._target_temp_high

    @property
    def current_temperature(self) -> float | None:
        """Return the current temperature - average across all areas."""
        coordinator: ThermostatContactSensorsCoordinator = self.coordinator

        if not hasattr(coordinator, "area_thermostats"):
            return None

        temps = []
        for area_thermostat in coordinator.area_thermostats.values():
            temp = area_thermostat.current_temperature
            if temp is not None:
                temps.append(temp)

        if temps:
            return round(sum(temps) / len(temps), 1)
        return None

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set new target temperature(s)."""
        if ATTR_TEMPERATURE in kwargs:
            # Single temperature mode - treat as both heating and cooling target
            temp = float(kwargs[ATTR_TEMPERATURE])
            self._target_temp_low = temp
            self._target_temp_high = temp
        else:
            # Range mode
            if "target_temp_low" in kwargs:
                self._target_temp_low = float(kwargs["target_temp_low"])
            if "target_temp_high" in kwargs:
                self._target_temp_high = float(kwargs["target_temp_high"])

        # Validate that low <= high
        if self._target_temp_low > self._target_temp_high:
            _LOGGER.warning(
                "Eco away heating target (%s) is higher than cooling target (%s), swapping",
                self._target_temp_low, self._target_temp_high
            )
            self._target_temp_low, self._target_temp_high = (
                self._target_temp_high, self._target_temp_low
            )

        _LOGGER.info(
            "Eco away thermostat targets updated: heat=%s, cool=%s",
            self._target_temp_low, self._target_temp_high
        )

        self.async_write_ha_state()

        # Trigger a thermostat update if eco away mode is active
        coordinator: ThermostatContactSensorsCoordinator = self.coordinator
        if (
            coordinator.eco_mode
            and coordinator.is_away
            and coordinator.eco_away_behavior == "use_eco_away_targets"
        ):
            await coordinator.async_update_thermostat_and_vents()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return extra state attributes."""
        coordinator: ThermostatContactSensorsCoordinator = self.coordinator

        is_active = (
            coordinator.eco_mode
            and coordinator.is_away
            and coordinator.eco_away_behavior == "use_eco_away_targets"
        )

        attrs = {
            "is_currently_active": is_active,
            "eco_mode": coordinator.eco_mode,
            "is_away": coordinator.is_away,
            "eco_away_behavior": coordinator.eco_away_behavior,
            "description": (
                "Used when eco mode is active AND everyone is away AND "
                "'Use Eco Away Targets' behavior is selected. "
                "Set conservative targets here for maximum energy savings while away."
            ),
        }

        if coordinator.away_mode_configured:
            attrs["effective_heat_target"] = self.effective_target_temp_low
            attrs["effective_cool_target"] = self.effective_target_temp_high

        return attrs
