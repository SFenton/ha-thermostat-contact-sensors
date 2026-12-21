"""Public tests for critical recovery and predictive latches."""
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock

from homeassistant.components.climate import HVACMode
from homeassistant.const import UnitOfTemperature
from homeassistant.util import dt as dt_util

from custom_components.thermostat_contact_sensors.const import *
from custom_components.thermostat_contact_sensors.coordinator import ThermostatContactSensorsCoordinator
from custom_components.thermostat_contact_sensors.diagnostics import async_get_config_entry_diagnostics
from custom_components.thermostat_contact_sensors.occupancy import AreaOccupancyState
from custom_components.thermostat_contact_sensors.sensor import ThermostatControlSensor
from custom_components.thermostat_contact_sensors.thermostat_control import (
    ThermostatController, determine_rooms_need_mode,
)


def controller(hass, hysteresis=2):
    hass.states.async_set("climate.test_thermostat", "heat", {
        "temperature": 70, "target_temp_low": 70, "target_temp_high": 75,
    })
    return ThermostatController(hass, "climate.test_thermostat", MagicMock(),
                                 critical_recovery_hysteresis=hysteresis)


def room(controller, hass, temp, mode=HVACMode.HEAT, active=False):
    hass.states.async_set("sensor.room_temp", str(temp))
    area = AreaOccupancyState("bedroom", "Bedroom")
    method = controller.evaluate_room_satiation if active else controller.evaluate_room_critical
    return method(area, ["sensor.room_temp"], mode, 70 if mode == HVACMode.HEAT else 75, 70, 75)


def test_critical_trip_hold_release_and_direction(hass):
    ctl = controller(hass)
    state = room(ctl, hass, 66)
    assert state.is_critical and not state.critical_hold
    ctl._critical_latch = {"bedroom": "heat"}
    # Still below critical trigger (67): ongoing trip, NOT recovering hold
    ongoing = room(ctl, hass, 66)
    assert ongoing.is_critical and not ongoing.critical_hold
    assert "recovering until" not in (ongoing.critical_reason or "")
    # Between trigger (67) and release (69): active recovery hold
    state = room(ctl, hass, 68)
    assert state.critical_hold and state.critical_release_temperature == 69
    assert "recovering until 69.0" in state.critical_reason
    state = room(ctl, hass, 69)
    assert not state.is_critical
    state = room(ctl, hass, 79, HVACMode.COOL)
    assert state.is_critical and not state.critical_hold
    ctl._critical_latch = {"bedroom": "cool"}
    assert not room(ctl, hass, 68).is_critical


def test_critical_opposite_trip_overrides_heat_hold_and_heat_cool_stays_on(hass):
    hass.states.async_set("climate.test_thermostat", "heat_cool", {
        "temperature": 72, "target_temp_low": 70, "target_temp_high": 75,
    })
    ctl = ThermostatController(
        hass, "climate.test_thermostat", MagicMock(),
        critical_recovery_hysteresis=2.0, min_cycle_on_minutes=0,
    )
    ctl._critical_latch = {"bedroom": "heat"}
    area = AreaOccupancyState("bedroom", "Bedroom", is_active=True)
    # Sensor A (68.5) would be in heat recovery hold, but Sensor B (82.0) is an active COOL trip
    hass.states.async_set("sensor.temp_a", "68.5")
    hass.states.async_set("sensor.temp_b", "82.0")
    room_state = ctl.evaluate_room_critical(area, ["sensor.temp_a", "sensor.temp_b"], HVACMode.HEAT_COOL, 72.5, 70, 75)
    assert room_state.is_critical and not room_state.critical_hold
    assert room_state.critical_hold_mode == HVACMode.COOL
    assert room_state.determining_temperature == 82.0
    # Active room in HEAT_COOL with sensor A actively tripped (66.0 < 67) and sensor B comfortable (71.0)
    # must NOT turn the thermostat OFF while tripped.
    hass.states.async_set("sensor.temp_a", "66.0")
    hass.states.async_set("sensor.temp_b", "71.0")
    trip_eval = ctl.evaluate_thermostat_action(
        [area], {"bedroom": ["sensor.temp_a", "sensor.temp_b"]}, now=dt_util.utcnow()
    )
    assert trip_eval.room_states["bedroom"].is_critical is True
    assert trip_eval.room_states["bedroom"].critical_hold is False
    assert trip_eval.recommended_action != "turn_off" and trip_eval.recommended_action.value != "turn_off"
    ctl.commit_hysteresis_state(trip_eval, dt_util.utcnow())
    assert ctl.get_hysteresis_diagnostics()["critical_hold_areas"] == []
    fake_coord = MagicMock(
        thermostat="climate.test_thermostat",
        is_paused=False,
        thermostat_controller=ctl,
        last_thermostat_state=trip_eval,
        min_cycle_on_minutes=0,
        min_cycle_off_minutes=0,
        occupancy_tracker=MagicMock(areas={}),
    )
    sensor = ThermostatControlSensor(fake_coord, MagicMock(entry_id="test_entry"))
    sensor.hass = hass
    assert sensor.extra_state_attributes["hysteresis"]["critical_hold_areas"] == []
    # Active room in HEAT_COOL with sensor A in heat critical recovery hold (68.0) and sensor B comfortable (71.0)
    # must NOT turn the thermostat OFF while recovering, and diagnostics + sensor must report it in critical_hold_areas.
    hass.states.async_set("sensor.temp_a", "68.0")
    hass.states.async_set("sensor.temp_b", "71.0")
    eval_state = ctl.evaluate_thermostat_action(
        [area], {"bedroom": ["sensor.temp_a", "sensor.temp_b"]}, now=dt_util.utcnow()
    )
    assert eval_state.room_states["bedroom"].critical_hold is True
    assert eval_state.recommended_action != "turn_off" and eval_state.recommended_action.value != "turn_off"
    ctl.commit_hysteresis_state(eval_state, dt_util.utcnow())
    assert ctl.get_hysteresis_diagnostics()["critical_hold_areas"] == ["bedroom"]
    fake_coord.last_thermostat_state = eval_state
    assert sensor.extra_state_attributes["hysteresis"]["critical_hold_areas"] == ["bedroom"]
    # With critical_recovery_hysteresis disabled (default 0.0), baseline HEAT_COOL satiation and
    # mode-demand behavior are preserved (no critical_hold_mode or determining_temperature overwrite)
    default_ctl = ThermostatController(
        hass, "climate.test_thermostat", MagicMock(),
        critical_recovery_hysteresis=0.0, min_cycle_on_minutes=0,
    )
    hass.states.async_set("sensor.temp_a", "66.0")
    hass.states.async_set("sensor.temp_b", "71.0")
    baseline_eval = default_ctl.evaluate_thermostat_action(
        [area], {"bedroom": ["sensor.temp_a", "sensor.temp_b"]}, now=dt_util.utcnow()
    )
    assert baseline_eval.room_states["bedroom"].critical_hold_mode is None
    assert baseline_eval.room_states["bedroom"].determining_temperature == 71.0
    assert baseline_eval.rooms_need_heat is False
    assert baseline_eval.recommended_action.value == "turn_off"


def test_active_and_heat_cool_hold_determining(hass):
    ctl = controller(hass)
    ctl._critical_latch = {"bedroom": "heat"}
    state = room(ctl, hass, 68, HVACMode.HEAT_COOL, active=True)
    assert state.critical_hold and state.determining_temperature == 68
    assert determine_rooms_need_mode({"bedroom": state}, 70, 75, 0.5) == (True, False)
    state = room(ctl, hass, 68, HVACMode.HEAT, active=True)
    assert state.critical_hold
    ctl._critical_latch = {"bedroom": "cool"}
    state = room(ctl, hass, 77, HVACMode.HEAT_COOL)
    assert state.critical_hold and state.determining_temperature == 77
    assert determine_rooms_need_mode({"bedroom": state}, 70, 75, 0.5) == (False, True)


async def predictive(hass, *, temperature=70, predicted=69, heat_load=False, hysteresis=1):
    coordinator = ThermostatContactSensorsCoordinator(hass, "entry", [], "climate.test_thermostat", {
        CONF_PREDICTIVE_COMFORT_ENABLED: True, CONF_PREDICTIVE_LATCH_HYSTERESIS: hysteresis,
        CONF_PREDICTIVE_COMFORT_LOW: 70, CONF_PREDICTIVE_COMFORT_HIGH: 75,
        CONF_PREDICTIVE_PREHEAT_OFFSET: 2, CONF_PREDICTIVE_PRECOOL_OFFSET: 2,
    })
    coordinator._temperature_unit = UnitOfTemperature.FAHRENHEIT
    coordinator._average_numeric_states = MagicMock(return_value=temperature)
    coordinator._thermostat_current_temperature = MagicMock(return_value=temperature)
    coordinator._async_get_weather_data = AsyncMock(return_value={
        "current_temperature": None, "forecast_high": None, "forecast_low": None, "rainy_forecast": False,
    })
    if heat_load:
        coordinator._heat_load_states = {"office": "active"}
        coordinator._refresh_heat_load_states = MagicMock(return_value={"office": "active"})
    coordinator._option_float = MagicMock(wraps=coordinator._option_float)
    coordinator._humidity_effect = MagicMock(return_value=predicted - temperature)
    return coordinator


async def test_predictive_preheat_hold_and_clear(hass):
    coordinator = await predictive(hass, temperature=70.5, predicted=69)
    result = await coordinator._async_build_predictive_result()
    assert result["mode"] == PREDICTIVE_MODE_PRE_HEAT
    coordinator._average_numeric_states.return_value = 71.5
    coordinator._thermostat_current_temperature.return_value = 71.5
    coordinator._humidity_effect.return_value = -1.5
    # Away mode with allow_away=True preserves predictive hysteresis hold
    coordinator._options[CONF_AWAY_PRESENCE_ENTITY] = "binary_sensor.home_presence"
    coordinator._options[CONF_PREDICTIVE_ALLOW_AWAY] = True
    coordinator._is_away = True
    assert coordinator.away_mode_configured and coordinator.is_away
    result = await coordinator._async_build_predictive_result()
    assert result["pre_heat_held"]
    # Away mode with allow_away=False clears latch and disables hysteresis
    coordinator._options[CONF_PREDICTIVE_ALLOW_AWAY] = False
    result = await coordinator._async_build_predictive_result()
    assert not result["pre_heat_held"]
    assert coordinator._predictive_latched_mode is None
    coordinator._is_away = False
    coordinator._average_numeric_states.return_value = 70.5
    coordinator._thermostat_current_temperature.return_value = 70.5
    coordinator._humidity_effect.return_value = -1.5
    result = await coordinator._async_build_predictive_result()
    assert result["mode"] == PREDICTIVE_MODE_PRE_HEAT
    coordinator._average_numeric_states.return_value = None
    coordinator._thermostat_current_temperature.return_value = None
    await coordinator._async_build_predictive_result()
    assert coordinator._predictive_latched_mode is None


async def test_predictive_precool_reentry_and_veto(hass):
    coordinator = await predictive(hass, temperature=76, predicted=76)
    result = await coordinator._async_build_predictive_result()
    assert result["mode"] == PREDICTIVE_MODE_PRE_COOL
    coordinator._average_numeric_states.return_value = 74
    coordinator._thermostat_current_temperature.return_value = 74
    coordinator._humidity_effect.return_value = 2
    result = await coordinator._async_build_predictive_result()
    assert result["pre_cool_held"]
    coordinator._predictive_latched_mode = None
    result = await coordinator._async_build_predictive_result()
    assert result["reason"] == "Pre-cool skipped: indoor temperature already at or below pre-cool re-entry threshold"
    coordinator = await predictive(hass, temperature=70.5, predicted=69, heat_load=True)
    result = await coordinator._async_build_predictive_result()
    assert result["heat_load_preheat_veto"] and not result["heat_load_preheat_veto_held"]
    coordinator._average_numeric_states.return_value = 70.2
    coordinator._thermostat_current_temperature.return_value = 70.2
    coordinator._humidity_effect.return_value = -1.2
    result = await coordinator._async_build_predictive_result()
    assert result["heat_load_preheat_veto_held"]
    # Target-inferred Celsius veto margin (0.3°C) even when coordinator default unit is Fahrenheit
    celsius_coord = ThermostatContactSensorsCoordinator(hass, "entry_c", [], "climate.test_thermostat", {
        CONF_PREDICTIVE_COMFORT_ENABLED: True, CONF_PREDICTIVE_LATCH_HYSTERESIS: 0.5,
        CONF_PREDICTIVE_COMFORT_LOW: 20.0, CONF_PREDICTIVE_COMFORT_HIGH: 24.0,
        CONF_PREDICTIVE_PREHEAT_OFFSET: 1.0, CONF_PREDICTIVE_PRECOOL_OFFSET: 1.0,
    })
    celsius_coord._temperature_unit = UnitOfTemperature.FAHRENHEIT
    celsius_coord._average_numeric_states = MagicMock(return_value=20.3)
    celsius_coord._thermostat_current_temperature = MagicMock(return_value=20.3)
    celsius_coord._async_get_weather_data = AsyncMock(return_value={
        "current_temperature": None, "forecast_high": None, "forecast_low": None, "rainy_forecast": False,
    })
    celsius_coord._heat_load_states = {"office": "active"}
    celsius_coord._refresh_heat_load_states = MagicMock(return_value={"office": "active"})
    celsius_coord._humidity_effect = MagicMock(return_value=-2.0)
    result = await celsius_coord._async_build_predictive_result()
    assert result["heat_load_preheat_veto"]


async def test_options_flow_and_area_caps(hass, mock_config_entry, setup_test_entities, setup_entity_registry, mock_climate_service):
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    result = await hass.config_entries.options.async_init(mock_config_entry.entry_id)
    assert "cycle_hysteresis" in result["menu_options"]
    result = await hass.config_entries.options.async_configure(result["flow_id"], user_input={"next_step_id": "cycle_hysteresis"})
    result = await hass.config_entries.options.async_configure(result["flow_id"], user_input={
        CONF_HEATING_OVERSHOOT: 2, CONF_HEATING_OVERSHOOT_MAX: 1,
    })
    assert result["errors"] == {"base": "overshoot_max_below_base"}
    result = await hass.config_entries.options.async_configure(result["flow_id"], user_input={
        CONF_HEATING_OVERSHOOT: 2, CONF_HEATING_OVERSHOOT_MAX: 3,
        CONF_HEATING_OVERSHOOT_OUTDOOR_MILD: 40, CONF_HEATING_OVERSHOOT_OUTDOOR_COLD: 50,
    })
    assert result["errors"] == {"base": "invalid_outdoor_anchors"}
    result = await hass.config_entries.options.async_configure(result["flow_id"], user_input={
        CONF_COOLING_OVERSHOOT: 2, CONF_COOLING_OVERSHOOT_MAX: 3,
        CONF_COOLING_OVERSHOOT_OUTDOOR_MILD: 90, CONF_COOLING_OVERSHOOT_OUTDOOR_HOT: 80,
    })
    assert result["errors"] == {"base": "invalid_outdoor_anchors"}
    result = await hass.config_entries.options.async_configure(result["flow_id"], user_input={
        CONF_HEATING_OVERSHOOT: 2, CONF_HEATING_OVERSHOOT_MAX: 3,
        CONF_HEATING_OVERSHOOT_OUTDOOR_COLD: -10,
        CONF_OVERSHOOT_OUTDOOR_ENTITY: "sensor.room_temp",
    })
    assert result["data"][CONF_HEATING_OVERSHOOT_OUTDOOR_COLD] == -10
    assert result["data"][CONF_OVERSHOOT_OUTDOOR_ENTITY] == "sensor.room_temp"
    result = await hass.config_entries.options.async_init(mock_config_entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], user_input={"next_step_id": "cycle_hysteresis"})
    result = await hass.config_entries.options.async_configure(result["flow_id"], user_input={
        CONF_HEATING_OVERSHOOT: 0, CONF_HEATING_OVERSHOOT_MAX: 0,
    })
    assert CONF_HEATING_OVERSHOOT_OUTDOOR_COLD not in result["data"]
    assert CONF_OVERSHOOT_OUTDOOR_ENTITY not in result["data"]
    diagnostics = await async_get_config_entry_diagnostics(hass, mock_config_entry)
    assert diagnostics["hysteresis"]["satiation_aggregation"] == "extremum"
    assert diagnostics["coordinator_state"]["predictive_latch"] == {"mode": None, "veto_latched": False}
    result = await hass.config_entries.options.async_init(mock_config_entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], user_input={"next_step_id": "configure_area_sensors"})
    result = await hass.config_entries.options.async_configure(result["flow_id"], user_input={"next_step_id": "area_living_room"})
    result = await hass.config_entries.options.async_configure(result["flow_id"], user_input={
        CONF_AREA_MAX_HEATING_OVERSHOOT: 0.0, CONF_AREA_MAX_COOLING_OVERSHOOT: 1.5,
    })
    assert mock_config_entry.data[CONF_AREAS]["living_room"][CONF_AREA_MAX_HEATING_OVERSHOOT] == 0.0
    result = await hass.config_entries.options.async_configure(result["flow_id"], user_input={"next_step_id": "area_living_room"})
    result = await hass.config_entries.options.async_configure(result["flow_id"], user_input={})
    assert CONF_AREA_MAX_HEATING_OVERSHOOT not in mock_config_entry.data[CONF_AREAS]["living_room"]
    assert CONF_AREA_MAX_COOLING_OVERSHOOT not in mock_config_entry.data[CONF_AREAS]["living_room"]
