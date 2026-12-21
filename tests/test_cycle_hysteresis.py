"""Public, generic tests for configuration-level cycle hysteresis."""
from datetime import timedelta
from statistics import median
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.components.climate import HVACMode
from homeassistant.const import UnitOfTemperature
from homeassistant.core import State
from homeassistant.util import dt as dt_util

from custom_components.thermostat_contact_sensors.const import (
    CONF_HEATING_OVERSHOOT, CONF_HEATING_OVERSHOOT_MAX, CONF_OVERSHOOT_OUTDOOR_ENTITY,
    CONF_PREDICTIVE_WEATHER_ENTITY, CONF_SATIATION_AGGREGATION,
    CONF_AREA_PLUME_SENSORS, CONF_TEMPERATURE_SENSORS,
)
from custom_components.thermostat_contact_sensors.coordinator import ThermostatContactSensorsCoordinator
from custom_components.thermostat_contact_sensors.coordinator import VentOnlyRoomTemperatureState
from custom_components.thermostat_contact_sensors.occupancy import AreaOccupancyState
from custom_components.thermostat_contact_sensors.sensor import RoomTemperatureSensor
from custom_components.thermostat_contact_sensors.vent_control import VentController
from custom_components.thermostat_contact_sensors.thermostat_control import (
    CycleLatch, SatiationReason, ThermostatAction, ThermostatController, ThermostatState,
    aggregate_room_temperature, compute_cool_turn_off_threshold, compute_effective_overshoot,
    compute_heat_turn_off_threshold, default_outdoor_anchors, is_room_satiated_for_heat,
    is_room_satiated_for_heat_cool, resolve_room_overshoot,
)


def setup_controller(hass, *, mode=HVACMode.HEAT, overshoot=2.0, targets=(70.0, 75.0), **kwargs):
    hass.states.async_set("climate.test_thermostat", mode, {
        "temperature": targets[0] if mode == HVACMode.HEAT else targets[1],
        "target_temp_low": targets[0], "target_temp_high": targets[1],
        "hvac_action": "idle",
    })
    tracker = MagicMock()
    global_thermostat = SimpleNamespace(effective_target_temp_low=targets[0], effective_target_temp_high=targets[1])
    return ThermostatController(hass, "climate.test_thermostat", tracker,
        global_thermostat_getter=lambda: global_thermostat,
        heating_overshoot=overshoot, cooling_overshoot=overshoot, **kwargs)


def evaluate(controller, hass, now, temps, *, mode=HVACMode.HEAT, **kwargs):
    areas = []
    sensors = {}
    for area_id, temp in temps.items():
        areas.append(AreaOccupancyState(area_id, area_id.replace("_", " ").title(), is_active=True))
        sensors[area_id] = [f"sensor.{area_id}_temp"]
        hass.states.async_set(sensors[area_id][0], str(temp))
    return controller.evaluate_thermostat_action(areas, sensors, now=now, hvac_action=kwargs.pop("hvac_action", "idle"),
                                                  respect_user_off=False, **kwargs)


def test_aggregation_and_clamps():
    readings = {"sensor.room_temp": 68.0, "sensor.room_aux": 74.0}
    assert aggregate_room_temperature({}, HVACMode.HEAT) == (None, None)
    assert aggregate_room_temperature(readings, HVACMode.HEAT) == ("sensor.room_aux", 74.0)
    assert aggregate_room_temperature(readings, HVACMode.COOL) == ("sensor.room_temp", 68.0)
    assert aggregate_room_temperature(readings, None) == ("sensor.room_temp", 71.0)
    assert aggregate_room_temperature(readings, HVACMode.HEAT, "average") == ("sensor.room_temp", 71.0)
    assert is_room_satiated_for_heat(readings, 72, 0.5)[0]
    assert not is_room_satiated_for_heat(readings, 72, 0.5, "average")[0]
    assert is_room_satiated_for_heat_cool(readings, 68, 70, 0.5)[0]
    assert not is_room_satiated_for_heat_cool(readings, 68, 70, 0.5, "average")[0]
    assert compute_heat_turn_off_threshold(70, 5, 70, 0.5) is None
    assert compute_heat_turn_off_threshold(70, 5, 69.5, 0.5) is None
    assert compute_cool_turn_off_threshold(75, 5, 75, 0.5) is None
    assert compute_cool_turn_off_threshold(75, 5, 75.5, 0.5) is None
    assert resolve_room_overshoot(HVACMode.HEAT, "office", 3, {"office": (1, None)}) == 1
    assert resolve_room_overshoot(HVACMode.COOL, "office", 3, {"office": (1, None)}) == 3
    assert resolve_room_overshoot(HVACMode.HEAT, "office", 3, {"office": (0, None)}) == 0


@pytest.mark.parametrize(("mode", "mild", "extreme", "outside", "expected"), [
    (HVACMode.HEAT, 50, 20, 35, 2), (HVACMode.COOL, 75, 95, 85, 2),
    (HVACMode.HEAT, 50, 20, -10, 3), (HVACMode.COOL, 75, 95, 110, 3),
])
def test_outdoor_scaling(mode, mild, extreme, outside, expected):
    assert compute_effective_overshoot(mode, base=1, max_overshoot=3, mild_anchor=mild,
                                       extreme_anchor=extreme, outdoor_temp=outside) == (expected, "outdoor_scaled")
    assert compute_effective_overshoot(mode, base=0, max_overshoot=0, mild_anchor=mild,
                                       extreme_anchor=extreme, outdoor_temp=outside) == (0, "disabled")
    assert compute_effective_overshoot(mode, base=1, max_overshoot=3, mild_anchor=mild,
                                       extreme_anchor=extreme, outdoor_temp=None) == (1, "outdoor_unavailable")
    assert compute_effective_overshoot(mode, base=1, max_overshoot=3, mild_anchor=mild,
                                       extreme_anchor=mild, outdoor_temp=outside) == (1, "static")
    assert default_outdoor_anchors(UnitOfTemperature.CELSIUS) == (10, -7, 24, 35)


def test_cycle_trace_and_side_effect_free(hass):
    controller = setup_controller(hass)
    now = dt_util.utcnow()
    state = evaluate(controller, hass, now, {"living_room": 68})
    assert state.proposed_cycle_action == "start"
    assert controller.active_cycle_mode is None
    controller.get_summary([], {})
    assert controller.active_cycle_mode is None
    controller.commit_hysteresis_state(state, now)
    assert controller.active_cycle_mode == HVACMode.HEAT
    state = evaluate(controller, hass, now + timedelta(minutes=2), {"living_room": 70})
    assert state.room_states["living_room"].cycle_latched
    assert state.room_states["living_room"].satiation_reason == SatiationReason.LATCHED_UNTIL_TURN_OFF
    assert state.room_states["living_room"].turn_off_temperature == 72
    state = evaluate(controller, hass, now + timedelta(minutes=3), {"living_room": 72})
    assert state.room_states["living_room"].is_satiated
    assert state.recommended_action == ThermostatAction.TURN_OFF
    hass.states.async_set("climate.test_thermostat", "off", {"target_temp_low": 70, "target_temp_high": 75})
    state = evaluate(controller, hass, now + timedelta(minutes=4), {"living_room": 70})
    controller.commit_hysteresis_state(state, now)
    assert controller.active_cycle_mode is None
    assert state.recommended_action == ThermostatAction.NONE
    state = evaluate(controller, hass, now + timedelta(minutes=5), {"living_room": 69})
    assert state.recommended_action == ThermostatAction.TURN_ON


def test_cooling_latch_and_caps(hass):
    controller = setup_controller(hass, mode=HVACMode.COOL, overshoot=3,
        area_overshoot_caps={"bedroom": (None, 0.0)})
    now = dt_util.utcnow()
    state = evaluate(controller, hass, now, {"living_room": 77, "bedroom": 76})
    controller.commit_hysteresis_state(state, now)
    state = evaluate(controller, hass, now + timedelta(minutes=1), {"living_room": 74, "bedroom": 75})
    assert state.room_states["living_room"].cycle_latched
    assert state.room_states["living_room"].turn_off_temperature == 72
    assert not state.room_states["bedroom"].cycle_latched
    assert state.room_states["bedroom"].is_satiated


def test_stall_and_max_duration_suppress(hass):
    controller = setup_controller(hass)
    now = dt_util.utcnow()
    controller._cycle = CycleLatch(HVACMode.HEAT, now - timedelta(minutes=16), 2, "static")
    state = evaluate(controller, hass, now, {"living_room": 68}, hvac_action="idle")
    assert state.proposed_cycle_clear_reason == "stall"
    assert state.proposed_cycle_suppressed_mode == HVACMode.HEAT
    controller.commit_hysteresis_state(state, now)
    state = evaluate(controller, hass, now, {"living_room": 68}, hvac_action="heating")
    assert state.proposed_cycle_action == "keep"
    assert controller.active_cycle_mode is None
    controller._cycle = CycleLatch(HVACMode.HEAT, now - timedelta(minutes=181), 2, "static")
    state = evaluate(controller, hass, now, {"living_room": 68}, hvac_action="heating")
    assert state.proposed_cycle_clear_reason == "max_duration"
    controller._cycle = CycleLatch(HVACMode.HEAT, now - timedelta(minutes=16), 2, "static")
    state = evaluate(controller, hass, now, {"living_room": 68}, hvac_action="preheating")
    assert state.proposed_last_active_action_at == now


def test_virtual_setpoint_and_predictive_exclusion(hass):
    controller = setup_controller(hass, mode=HVACMode.OFF, overshoot=1.2, targets=(20, 25),
                                  temperature_unit=UnitOfTemperature.CELSIUS)
    now = dt_util.utcnow()
    state = evaluate(controller, hass, now, {"living_room": 18})
    assert state.proposed_turn_on_cycle is not None
    assert controller._get_temperature_service_data(HVACMode.HEAT, state)["temperature"] == 21.5
    state.predictive_target_applied = True
    assert controller._get_temperature_service_data(HVACMode.HEAT, state)["temperature"] == 22.5
    state.target_source = "physical"
    state.predictive_target_applied = False
    assert controller._get_temperature_service_data(HVACMode.HEAT, state)["temperature"] == 22.5


def test_predictive_only_does_not_start_and_heat_load_is_excluded(hass):
    controller = setup_controller(hass, mode=HVACMode.OFF)
    now = dt_util.utcnow()
    state = evaluate(controller, hass, now, {"living_room": 72}, predictive_hvac_mode=HVACMode.HEAT,
                     predictive_target_temperature=71)
    assert state.recommended_action == ThermostatAction.TURN_ON
    assert state.proposed_turn_on_cycle is None
    assert state.predictive_target_applied
    controller = setup_controller(hass)
    state = evaluate(controller, hass, now, {"office": 68, "living_room": 68},
                     heat_load_area_ids={"office"})
    controller.commit_hysteresis_state(state, now)
    state = evaluate(controller, hass, now + timedelta(minutes=1), {"office": 70, "living_room": 70},
                     heat_load_area_ids={"office"})
    assert not state.room_states["office"].cycle_latched
    assert state.room_states["living_room"].cycle_latched


def test_outdoor_unit_and_fallback(hass):
    coordinator = ThermostatContactSensorsCoordinator(hass, "entry", [], "climate.test_thermostat", {
        CONF_OVERSHOOT_OUTDOOR_ENTITY: "sensor.outdoor", CONF_PREDICTIVE_WEATHER_ENTITY: "weather.test",
    })
    hass.states.async_set("sensor.outdoor", "20", {"unit_of_measurement": UnitOfTemperature.CELSIUS})
    assert coordinator.get_outdoor_temperature(UnitOfTemperature.FAHRENHEIT) == (68, "sensor.outdoor")
    hass.states.async_set("sensor.outdoor", "nan", {"unit_of_measurement": UnitOfTemperature.CELSIUS})
    assert coordinator.get_outdoor_temperature(UnitOfTemperature.FAHRENHEIT) == (None, "sensor.outdoor")
    coordinator.update_options({CONF_PREDICTIVE_WEATHER_ENTITY: "weather.test"})
    hass.states.async_set("weather.test", "sunny", {"temperature": 68, "temperature_unit": UnitOfTemperature.FAHRENHEIT})
    assert coordinator.get_outdoor_temperature(UnitOfTemperature.CELSIUS) == (20, "weather.test")
    hass.states.async_set("weather.test", "sunny", {"temperature": 20, "temperature_unit": "invalid"})
    assert coordinator.get_outdoor_temperature(UnitOfTemperature.FAHRENHEIT) == (20, "weather.test")


async def test_turn_on_commit_and_persistence(hass):
    controller = setup_controller(hass, mode=HVACMode.OFF)
    controller._store = MagicMock()
    controller._store.async_load = AsyncMock(return_value=None)
    controller._store.async_save = AsyncMock()
    controller._store.async_delay_save = MagicMock()
    now = dt_util.utcnow()
    state = evaluate(controller, hass, now, {"living_room": 68})
    controller.commit_hysteresis_state(state, now)
    assert controller.active_cycle_mode is None
    failing_service = AsyncMock(side_effect=RuntimeError("climate service failed"))
    hass.services.async_register("climate", "set_hvac_mode", failing_service)
    hass.services.async_register("climate", "set_temperature", AsyncMock())
    with pytest.raises(RuntimeError, match="climate service failed"):
        await controller.async_execute_action(state)
    assert controller.active_cycle_mode is None
    hass.services.async_register("climate", "set_hvac_mode", AsyncMock())
    assert await controller.async_execute_action(state)
    assert controller.active_cycle_mode == HVACMode.HEAT
    controller._critical_latch = {"bedroom": "heat"}
    await controller.async_shutdown()
    payload = controller._store.async_save.call_args.args[0]
    assert payload["cycle_latch"]["mode"] == "heat"
    assert payload["critical_latch"] == {"bedroom": "heat"}
    controller._cycle = None
    controller._critical_latch = {}
    controller._store.async_load = AsyncMock(return_value=payload)
    await controller.async_setup()
    assert controller.active_cycle_mode == HVACMode.HEAT
    assert controller.get_latched_critical_mode("bedroom") == "heat"
    payload["saved_at"] = (now - timedelta(minutes=31)).isoformat()
    controller._cycle = None
    controller._critical_latch = {}
    await controller.async_setup()
    assert controller.active_cycle_mode is None
    assert controller.get_latched_critical_mode("bedroom") is None


def test_average_aggregation_opposite_mode_sensor_safety(hass):
    controller = setup_controller(
        hass,
        mode=HVACMode.HEAT,
        overshoot=4.0,
        satiation_aggregation="average",
        min_cycle_on_minutes=0,
    )
    now = dt_util.utcnow()
    controller._cycle = CycleLatch(HVACMode.HEAT, now, 4.0, "static")
    hass.states.async_set("sensor.room_a", "68")
    hass.states.async_set("sensor.room_b", "80")
    area = AreaOccupancyState("living_room", "Living Room", is_active=True)
    state = controller.evaluate_thermostat_action(
        [area],
        {"living_room": ["sensor.room_a", "sensor.room_b"]},
        now=now,
        hvac_action="heating",
    )
    assert state.room_states["living_room"].cycle_latched is False
    assert state.room_states["living_room"].is_satiated is True
    assert state.recommended_action == ThermostatAction.TURN_OFF


def test_eco_away_targets_preserves_legacy_physical_target(hass):
    controller = setup_controller(hass, mode=HVACMode.HEAT, overshoot=0.0, min_cycle_on_minutes=0)
    now = dt_util.utcnow()
    hass.states.async_set("sensor.living_room", "62")
    area = AreaOccupancyState("living_room", "Living Room", is_active=True)
    state = controller.evaluate_thermostat_action(
        [area],
        {"living_room": ["sensor.living_room"]},
        now=now,
        eco_away_targets=(65.0, 80.0),
    )
    assert state.target_temperature == 70.0
    assert state.recommended_action == ThermostatAction.NONE


def test_eco_away_targets_diagnostics_unit_matches_evaluation(hass):
    controller = setup_controller(
        hass,
        mode=HVACMode.HEAT,
        overshoot=1.5,
        heating_overshoot_max=3.0,
        min_cycle_on_minutes=0,
    )
    now = dt_util.utcnow()
    hass.states.async_set("sensor.living_room", "20")
    area = AreaOccupancyState("living_room", "Living Room", is_active=True)
    state = controller.evaluate_thermostat_action(
        [area],
        {"living_room": ["sensor.living_room"]},
        now=now,
        eco_away_targets=(18.0, 26.0),
        outdoor_temperature=5.0,
        outdoor_temperature_entity="sensor.outdoor",
    )
    controller.commit_hysteresis_state(state, now=now)
    diag = controller.get_hysteresis_diagnostics()
    assert state.effective_heating_overshoot < 3.0
    assert diag["effective_heating_overshoot"] == state.effective_heating_overshoot
    assert diag["effective_cooling_overshoot"] == state.effective_cooling_overshoot


def test_synthetic_quantized_soak(hass):
    def run(overshoot):
        controller = setup_controller(hass, overshoot=overshoot, min_cycle_on_minutes=0, min_cycle_off_minutes=2)
        now = dt_util.utcnow()
        gaps = []
        off_at = None
        on = True
        temp = 68.0
        for minute in range(480):
            if on:
                temp += 0.2
            else:
                temp -= 0.2
            temp = round(temp, 1)
            hass.states.async_set("climate.test_thermostat", "heat" if on else "off",
                                  {"temperature": 70, "target_temp_low": 70, "target_temp_high": 75})
            state = evaluate(controller, hass, now + timedelta(minutes=minute), {"living_room": temp})
            controller.commit_hysteresis_state(state, now + timedelta(minutes=minute))
            if on and state.recommended_action == ThermostatAction.TURN_OFF:
                controller._cycle = None
                controller.record_thermostat_off(now + timedelta(minutes=minute))
                off_at = minute
                on = False
            elif not on and state.recommended_action == ThermostatAction.TURN_ON:
                if off_at is not None:
                    gaps.append(minute - off_at)
                controller._cycle = state.proposed_turn_on_cycle
                controller.record_thermostat_on(now + timedelta(minutes=minute))
                on = True
        return gaps
    legacy = run(0)
    hysteresis = run(2)
    assert median(hysteresis) >= median(legacy) * 2
    assert all(gap > 2 for gap in hysteresis)


def test_event_active_transition_and_plume_average(hass):
    coordinator = ThermostatContactSensorsCoordinator(hass, "entry", [], "climate.test_thermostat", {
        CONF_SATIATION_AGGREGATION: "average",
    }, {"living_room": {
        CONF_TEMPERATURE_SENSORS: ["sensor.room_temp", "sensor.room_aux"],
        CONF_AREA_PLUME_SENSORS: ["sensor.room_aux"],
    }})
    now = dt_util.utcnow()
    coordinator.thermostat_controller._cycle = CycleLatch(HVACMode.HEAT, now, 2, "static")
    old = State("climate.test_thermostat", "heat", {"hvac_action": "defrosting"})
    new = State("climate.test_thermostat", "heat", {"hvac_action": "idle"})
    coordinator._async_thermostat_state_changed(SimpleNamespace(data={"old_state": old, "new_state": new}))
    assert coordinator.thermostat_controller._cycle.last_active_action_at is not None
    hass.states.async_set("climate.test_thermostat", "heat", {"hvac_action": "heating"})
    assert coordinator.get_area_temp_sensors()["living_room"] == ["sensor.room_temp"]
    hass.states.async_set("sensor.room_temp", "68")
    hass.states.async_set("sensor.room_aux", "74")
    sensor = RoomTemperatureSensor(coordinator, MagicMock(), "living_room")
    sensor.hass = hass
    assert sensor._compute_overall_temperature({"sensor.room_temp": 68, "sensor.room_aux": 74}) == (71, "sensor.room_temp")
    assert sensor._get_live_sensor_readings() == {"sensor.room_temp": 68.0, "sensor.room_aux": 74.0}


def test_single_setpoint_thermostat_reaches_full_overshoot_heat_and_cool(hass):
    now = dt_util.utcnow()
    area = AreaOccupancyState("living_room", "Living Room", is_active=True)

    # Single-setpoint HEAT (no target_temp_low/high)
    hass.states.async_set("climate.test_thermostat", "heat", {"temperature": 70.0})
    heat_ctrl = ThermostatController(
        hass, "climate.test_thermostat", MagicMock(), min_cycle_on_minutes=0, heating_overshoot=2.0
    )
    heat_ctrl._cycle = CycleLatch(HVACMode.HEAT, now, 2.0, "static")
    hass.states.async_set("sensor.living_room", "71.5")
    heat_mid = heat_ctrl.evaluate_thermostat_action(
        [area], {"living_room": ["sensor.living_room"]}, now=now, hvac_action="heating"
    )
    assert heat_mid.room_states["living_room"].cycle_latched is True
    assert heat_mid.room_states["living_room"].is_satiated is False
    assert heat_mid.recommended_action == ThermostatAction.NONE

    hass.states.async_set("sensor.living_room", "72.0")
    heat_done = heat_ctrl.evaluate_thermostat_action(
        [area], {"living_room": ["sensor.living_room"]}, now=now, hvac_action="heating"
    )
    assert heat_done.room_states["living_room"].is_satiated is True
    assert heat_done.recommended_action == ThermostatAction.TURN_OFF

    # Single-setpoint COOL (no target_temp_low/high)
    hass.states.async_set("climate.test_thermostat", "cool", {"temperature": 75.0})
    cool_ctrl = ThermostatController(
        hass, "climate.test_thermostat", MagicMock(), min_cycle_on_minutes=0, cooling_overshoot=2.0
    )
    cool_ctrl._cycle = CycleLatch(HVACMode.COOL, now, 2.0, "static")
    hass.states.async_set("sensor.living_room", "73.5")
    cool_mid = cool_ctrl.evaluate_thermostat_action(
        [area], {"living_room": ["sensor.living_room"]}, now=now, hvac_action="cooling"
    )
    assert cool_mid.room_states["living_room"].cycle_latched is True
    assert cool_mid.room_states["living_room"].is_satiated is False
    assert cool_mid.recommended_action == ThermostatAction.NONE

    hass.states.async_set("sensor.living_room", "73.0")
    cool_done = cool_ctrl.evaluate_thermostat_action(
        [area], {"living_room": ["sensor.living_room"]}, now=now, hvac_action="cooling"
    )
    assert cool_done.room_states["living_room"].is_satiated is True
    assert cool_done.recommended_action == ThermostatAction.TURN_OFF


def test_vent_only_no_target_fallback_aggregation_modes(hass):
    hass.states.async_set("climate.test_thermostat", "off", {})
    hass.states.async_set("sensor.room_a", "68")
    hass.states.async_set("sensor.room_b", "74")
    areas = {"living_room": {CONF_TEMPERATURE_SENSORS: ["sensor.room_a", "sensor.room_b"]}}

    avg_coord = ThermostatContactSensorsCoordinator(
        hass, "entry", [], "climate.test_thermostat", {CONF_SATIATION_AGGREGATION: "average"}, areas
    )
    avg_states = avg_coord._build_vent_only_room_temp_states()
    assert avg_states["living_room"].determining_temperature == 71.0

    ext_coord = ThermostatContactSensorsCoordinator(
        hass, "entry", [], "climate.test_thermostat", {CONF_SATIATION_AGGREGATION: "extremum"}, areas
    )
    ext_states = ext_coord._build_vent_only_room_temp_states()
    assert ext_states["living_room"].determining_temperature == 68.0


def test_vent_latched_priority_and_floor_reason(hass):
    controller = VentController(hass, min_vents_open=0, max_closed_vents=10, vent_open_delay_seconds=0)
    hass.states.async_set("cover.room_vent", "closed")
    hass.states.async_set("cover.other_vent", "closed")
    area = AreaOccupancyState("living_room", "Living Room", is_active=True)
    other = AreaOccupancyState("bedroom", "Bedroom", is_active=True)
    room = VentOnlyRoomTemperatureState(
        {"sensor.room_temp": 71}, 71, "sensor.room_temp", False, False,
        target_temperature=70, target_temp_low=70, target_temp_high=75,
        turn_off_temperature=72, satiation_reason=SatiationReason.LATCHED_UNTIL_TURN_OFF,
    )
    capped = VentOnlyRoomTemperatureState(
        {"sensor.other_temp": 71}, 71, "sensor.other_temp", True, False,
        target_temperature=70, target_temp_low=70, target_temp_high=75,
    )
    state = controller.evaluate_all_vents({"living_room": ["cover.room_vent"], "bedroom": ["cover.other_vent"]},
        [area, other], [area, other], {"living_room": room, "bedroom": capped}, hvac_mode=HVACMode.HEAT,
        target_temp_low=70, target_temp_high=75)
    assert state.area_states["living_room"].open_reason == "Active unsatiated (latched until 72.0°)"
    assert state.area_states["living_room"].turn_off_temperature == 72
    priority = controller.calculate_minimum_vents_priority(state.area_states, HVACMode.HEAT,
        {"living_room": room, "bedroom": capped}, 70, 75)
    assert next(score for area_id, _, _, score in priority if area_id == "living_room") > 0
    assert state.area_states["bedroom"].should_open is False
