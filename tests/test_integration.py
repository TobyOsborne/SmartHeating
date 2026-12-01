"""Home Assistant side: setup, entities, dry run, going live, services."""

from __future__ import annotations

import pytest
from homeassistant.core import HomeAssistant
from datetime import timedelta

from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    async_mock_service,
)

from custom_components.smart_heating.const import DOMAIN
from custom_components.smart_heating.seed import seed_config


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield

ENTRY_DATA = {
    "boiler_switch": "switch.boiler",
    "flow_temperature_entity": "input_number.heating_flow_temperature",
    "notify_service": "notify.mobile_app_test",
}


def _world(hass: HomeAssistant, office: float = 17.0) -> None:
    cfg = seed_config()
    temps = {"Office": office, "Landing": 14.0, "Main Bedroom": 13.0, "Living Room": 14.0,
             "Kitchen": 13.0, "Bathroom": 13.0, "Guest Bedroom": 13.0}
    for zone in cfg.zones.values():
        hass.states.async_set(zone.thermometer, str(temps[zone.name]), {"unit_of_measurement": "°C"})
    for rad in cfg.radiators.values():
        hass.states.async_set(rad.trv, "heat", {"temperature": 5})
    hass.states.async_set("switch.boiler", "off")
    hass.states.async_set("input_number.heating_flow_temperature", "60")


async def _setup(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, data=ENTRY_DATA, unique_id=DOMAIN)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_setup_starts_in_dry_run_and_sends_nothing(hass: HomeAssistant) -> None:
    _world(hass)
    climate_calls = async_mock_service(hass, "climate", "set_temperature")
    await _setup(hass)
    # Mock after setup: loading our switch platform sets up HA's switch domain and its services
    switch_calls = async_mock_service(hass, "switch", "turn_on")

    assert hass.states.get("switch.smart_heating_dry_run").state == "on"
    assert hass.states.get("select.smart_heating_profile").state == "Office"
    assert hass.states.get("select.smart_heating_mode").state == "Auto"
    # The controller wants heat and the Office + Stairs radiators...
    assert hass.states.get("binary_sensor.smart_heating_boiler").state == "on"
    assert hass.states.get("binary_sensor.smart_heating_office_open").state == "on"
    assert hass.states.get("binary_sensor.smart_heating_living_room_stairs_open").state == "on"
    assert hass.states.get("binary_sensor.smart_heating_kitchen_open").state == "off"
    assert hass.states.get("sensor.smart_heating_reason").state.startswith("[dry run] Office 17.0°")
    assert hass.states.get("sensor.smart_heating_office").state == "heating"
    assert float(hass.states.get("sensor.smart_heating_open_capacity").state) > 1.0
    # ...but nothing was sent.
    assert climate_calls == [] and switch_calls == []


async def test_going_live_sends_boiler_and_trv_commands(hass: HomeAssistant, freezer) -> None:
    _world(hass)
    climate_calls = async_mock_service(hass, "climate", "set_temperature")
    await _setup(hass)
    # Mock after setup: loading our switch platform sets up HA's switch domain and its services
    switch_calls = async_mock_service(hass, "switch", "turn_on")

    await hass.services.async_call(DOMAIN, "recalculate", {}, blocking=True)
    assert climate_calls == [] and switch_calls == []
    coord = hass.config_entries.async_entries(DOMAIN)[0].runtime_data
    await coord.async_set_dry_run(False)
    await hass.async_block_till_done()

    # The boiler switch changed state moments ago, so its 10-minute minimum off time holds it;
    # until it runs, only the primary zone's radiator opens.
    sent = {c.data["entity_id"]: c.data["temperature"] for c in climate_calls}
    assert sent == {"climate.trv_office": 30.0}
    assert switch_calls == []
    # ...until that has passed.
    freezer.tick(timedelta(minutes=11))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert [c.data["entity_id"] for c in switch_calls] == ["switch.boiler"]
    sent = {c.data["entity_id"]: c.data["temperature"] for c in climate_calls}
    assert sent == {"climate.trv_office": 30.0, "climate.trv_living_room_stairs": 30.0}


async def test_services_change_profile_mode_and_boost(hass: HomeAssistant) -> None:
    _world(hass, office=19.0)
    await _setup(hass)

    await hass.services.async_call(DOMAIN, "set_profile", {"profile": "Kitchen"}, blocking=True)
    assert hass.states.get("select.smart_heating_profile").state == "Kitchen"
    assert hass.states.get("binary_sensor.smart_heating_boiler").state == "on"  # kitchen at 13°

    await hass.services.async_call(DOMAIN, "boost", {"zone": "Office", "target": 21, "position": 0,
                                                     "minutes": 20}, blocking=True)
    assert hass.states.get("sensor.smart_heating_office").state == "boost"
    assert hass.states.get("binary_sensor.smart_heating_office_open").state == "on"

    await hass.services.async_call(DOMAIN, "cancel_boost", {}, blocking=True)
    assert hass.states.get("sensor.smart_heating_office").state != "boost"

    await hass.services.async_call(DOMAIN, "set_mode", {"mode": "off"}, blocking=True)
    assert hass.states.get("select.smart_heating_mode").state == "Off"
    assert hass.states.get("binary_sensor.smart_heating_boiler").state == "off"


async def test_config_survives_reload(hass: HomeAssistant) -> None:
    _world(hass)
    entry = await _setup(hass)
    await hass.services.async_call(DOMAIN, "set_profile", {"profile": "Living Room"}, blocking=True)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("select.smart_heating_profile").state == "Living Room"
    assert hass.states.get("switch.smart_heating_dry_run").state == "on"


async def test_config_flow_creates_single_entry(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert result["type"] == "form"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], ENTRY_DATA)
    assert result["type"] == "create_entry"
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert result["type"] == "abort"


async def test_no_offline_alert_while_sensors_restore_after_restart(hass: HomeAssistant, freezer) -> None:
    _world(hass)
    cfg = seed_config()
    hass.states.async_set(cfg.zones["Office"].thermometer, "unavailable")
    entry = await _setup(hass)
    coord = entry.runtime_data
    assert hass.states.get("sensor.smart_heating_office").state == "offline"
    assert coord.recent_notifications == []  # restoring, not broken
    # Still missing well after start-up: now it alerts
    freezer.tick(timedelta(minutes=6))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert [n["kind"] for n in coord.recent_notifications] == ["sensor_offline"]


async def test_zero_glitch_does_not_trigger_frost_or_window(hass: HomeAssistant) -> None:
    _world(hass, office=19.0)  # Office profile satisfied: boiler off
    entry = await _setup(hass)
    bedroom = seed_config().zones["Main Bedroom"].thermometer
    hass.states.async_set(bedroom, "0", {"unit_of_measurement": "°C"})
    await hass.async_block_till_done()
    await entry.runtime_data.async_tick()
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.smart_heating_boiler").state == "off"
    zone = hass.states.get("sensor.smart_heating_main_bedroom")
    assert zone.state not in ("frost", "window")
    assert zone.attributes["temperature"] == 13.0
    assert zone.attributes["ignored_readings"] == 1


GLOW = "sensor.glow_smart_meter_84cca847cc94"


def _tariff(hass: HomeAssistant) -> None:
    hass.states.async_set(f"{GLOW}_smart_meter_gas_import_unit_rate", "0.077")
    hass.states.async_set(f"{GLOW}_smart_meter_gas_import_standing_charge", "0.1683")


async def test_energy_sensors_estimate_while_the_meter_is_unavailable(hass: HomeAssistant, freezer) -> None:
    _world(hass)
    _tariff(hass)
    hass.states.async_set("sensor.outdoor_temperature", "7")
    hass.states.async_set(f"{GLOW}_smart_meter_gas_import", "unavailable")
    hass.states.async_set(f"{GLOW}_smart_meter_gas_import_today", "unknown")
    entry = await _setup(hass)
    hass.states.async_set("switch.boiler", "on")
    for _ in range(30):
        freezer.tick(timedelta(minutes=1))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    hours = float(hass.states.get("sensor.smart_heating_boiler_hours_today").state)
    assert 0.45 < hours < 0.55
    cost_state = hass.states.get("sensor.smart_heating_heating_cost_today")
    assert cost_state.attributes["source"] == "estimate"  # unavailable is never read as 0 kWh
    assert abs(float(cost_state.state) - ((3 + 7 * hours) * 0.077 + 0.1683)) < 0.02
    assert hass.states.get("sensor.smart_heating_heating_cost_next_7_days").attributes["status"] == "learning"
    assert hass.states.get("sensor.smart_heating_suggested_flow_temperature").attributes["status"] == "learning"
    assert entry.runtime_data.energy.days[next(iter(entry.runtime_data.energy.days))].gas_kwh is None


async def test_gas_comes_from_meter_statistics_with_dcc_fallback(hass: HomeAssistant, freezer, monkeypatch) -> None:
    from homeassistant.util import dt as dt_util
    from custom_components.smart_heating.coordinator import SmartHeatingCoordinator

    await hass.config.async_set_time_zone("Europe/London")
    freezer.move_to("2026-11-30 12:10:00+00:00")

    def hours_of(day: str, n: int | None = None) -> list[float]:
        start = dt_util.start_of_local_day(dt_util.parse_datetime(f"{day}T12:00:00+00:00")).timestamp()
        return [start + i * 3600 for i in range(24 if n is None else n)]

    glow, reading = {}, 1000.0
    for h in hours_of("2026-11-28") + hours_of("2026-11-29") + hours_of("2026-11-30", 12):
        reading += 1.0
        glow[h] = (1.0, reading)
    midnight = reading - 12  # cumulative at the start of 30 Nov
    dcc = {h: (0.9, None) for h in hours_of("2026-11-27") + hours_of("2026-11-28")}
    dcc.update({h: (0.5, None) for h in hours_of("2026-11-29", 3)})  # DCC late: 29th incomplete

    async def fake(self, statistic_id, start, end):
        return {f"{GLOW}_smart_meter_gas_import": glow, "bright_meter:gas_consumption": dcc}.get(statistic_id, {})

    monkeypatch.setattr(SmartHeatingCoordinator, "_hourly_statistics", fake)
    _world(hass)
    _tariff(hass)
    hass.states.async_set(f"{GLOW}_smart_meter_gas_import", str(midnight + 5.5))
    entry = await _setup(hass)
    coord = entry.runtime_data
    days = coord.energy.days
    assert (days["2026-11-28"].gas_kwh, days["2026-11-28"].gas_source) == (24.0, "glow")  # Glow wins over DCC
    assert (days["2026-11-29"].gas_kwh, days["2026-11-29"].gas_source) == (24.0, "glow")
    assert days["2026-11-27"].gas_source == "dcc" and abs(days["2026-11-27"].gas_kwh - 21.6) < 1e-6
    assert (days["2026-11-30"].gas_kwh, days["2026-11-30"].gas_source) == (5.5, "live")

    cost = hass.states.get("sensor.smart_heating_heating_cost_today")
    assert cost.attributes["source"] == "meter" and cost.attributes["gas_kwh"] == 5.5
    assert float(cost.state) == round(5.5 * 0.077 + 0.1683, 2)
    recent = {d["date"]: d for d in cost.attributes["recent_days"]}
    assert recent["2026-11-28"]["cost"] == round(24 * 0.077, 2)

    # Meter drops out: today's figure stays at its last reading rather than falling to 0
    hass.states.async_set(f"{GLOW}_smart_meter_gas_import", "unavailable")
    freezer.tick(timedelta(minutes=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.smart_heating_heating_cost_today").attributes["gas_kwh"] == 5.5


async def test_days_without_real_gas_data_stay_null_until_it_arrives(hass: HomeAssistant, freezer, monkeypatch) -> None:
    from homeassistant.util import dt as dt_util
    from custom_components.smart_heating.coordinator import SmartHeatingCoordinator

    await hass.config.async_set_time_zone("Europe/London")
    freezer.move_to("2026-11-30 12:10:00+00:00")

    def hours_of(day: str) -> list[float]:
        start = dt_util.start_of_local_day(dt_util.parse_datetime(f"{day}T12:00:00+00:00")).timestamp()
        return [start + i * 3600 for i in range(24)]

    # DCC: 28th real; 29th padded with zero rows (not delivered yet); 27th no rows at all
    dcc = {h: (0.9, 0.9) for h in hours_of("2026-11-28")}
    dcc.update({h: (0.0, 0.0) for h in hours_of("2026-11-29")})
    stats = {"bright_meter:gas_consumption": dcc}

    async def fake(self, statistic_id, start, end):
        return stats.get(statistic_id, {})

    monkeypatch.setattr(SmartHeatingCoordinator, "_hourly_statistics", fake)
    _world(hass)
    _tariff(hass)
    entry = await _setup(hass)
    coord = entry.runtime_data
    days = coord.energy.days
    now = dt_util.utcnow().timestamp()
    assert abs(days["2026-11-28"].gas_kwh - 21.6) < 1e-6
    assert days.get("2026-11-29") is None or days["2026-11-29"].gas_kwh is None
    assert days.get("2026-11-27") is None or days["2026-11-27"].gas_kwh is None

    # A 0.0 stored by the old version, with the boiler known to have run, is cleared on refresh
    days["2026-11-29"] = type(days["2026-11-28"])(hours=1.5, tracked_s=86400)
    coord.energy.set_gas("2026-11-29", 0.0, "dcc")
    await coord._refresh_gas(now)
    assert days["2026-11-29"].gas_kwh is None and days["2026-11-29"].gas_source is None
    recent = {d["date"]: d for d in coord.energy_summary()["recent"]}
    assert recent["2026-11-29"]["gas_kwh"] is None and recent["2026-11-29"]["cost"] is None
    assert coord.energy_summary()["gas_model"]["days"] == 0  # 28th wasn't recorded by us; 29th is null

    # A recorder hiccup clears nothing
    stats_saved = dict(stats)
    stats.clear()
    monkeypatch.setattr(SmartHeatingCoordinator, "_hourly_statistics",
                        lambda self, *a: _none())
    await coord._refresh_gas(now)
    assert abs(days["2026-11-28"].gas_kwh - 21.6) < 1e-6
    stats.update(stats_saved)
    monkeypatch.setattr(SmartHeatingCoordinator, "_hourly_statistics", fake)

    # DCC delivers the 29th a day late: the next refresh fills it in
    dcc.update({h: (0.85, 0.85) for h in hours_of("2026-11-29")})
    await coord._refresh_gas(now)
    assert days["2026-11-29"].gas_source == "dcc" and abs(days["2026-11-29"].gas_kwh - 20.4) < 1e-6

    # Fallback data short of what the meter had already counted that day is rejected
    days["2026-11-29"].gas_source, days["2026-11-29"].gas_kwh = "live", 23.0
    await coord._refresh_gas(now)
    assert (days["2026-11-29"].gas_source, days["2026-11-29"].gas_kwh) == ("live", 23.0)


async def _none():
    return None


async def test_trv_changed_by_hand_is_put_back(hass: HomeAssistant, freezer) -> None:
    _world(hass, office=19.0)  # Office warm: boiler off, every valve should be closed (5°)
    climate_calls = async_mock_service(hass, "climate", "set_temperature")
    entry = await _setup(hass)
    coord = entry.runtime_data
    async_mock_service(hass, "switch", "turn_on")
    async_mock_service(hass, "switch", "turn_off")
    await coord.async_set_dry_run(False)
    freezer.tick(timedelta(minutes=5))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    climate_calls.clear()

    # Someone turns the Main Bedroom TRV up to 25°
    hass.states.async_set("climate.trv_bedroom", "heat", {"temperature": 25})
    freezer.tick(timedelta(minutes=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    bedroom = [c.data["temperature"] for c in climate_calls if c.data["entity_id"] == "climate.trv_bedroom"]
    assert bedroom == [5]
    assert [n["kind"] for n in coord.recent_notifications if n["kind"] == "trv_drift"] == ["trv_drift"]

    # Still wrong next minute: it's being verified, not spammed
    climate_calls.clear()
    freezer.tick(timedelta(minutes=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert [c for c in climate_calls if c.data["entity_id"] == "climate.trv_bedroom"] == []


async def test_trv_drift_correction_can_be_turned_off(hass: HomeAssistant, freezer) -> None:
    _world(hass, office=19.0)
    climate_calls = async_mock_service(hass, "climate", "set_temperature")
    entry = await _setup(hass)
    coord = entry.runtime_data
    async_mock_service(hass, "switch", "turn_on")
    async_mock_service(hass, "switch", "turn_off")
    coord.config.settings.correct_trv_drift = False
    await coord.async_set_dry_run(False)
    freezer.tick(timedelta(minutes=5))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    climate_calls.clear()
    hass.states.async_set("climate.trv_bedroom", "heat", {"temperature": 25})
    freezer.tick(timedelta(minutes=2))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert [c for c in climate_calls if c.data["entity_id"] == "climate.trv_bedroom"] == []


async def test_boost_in_manual_mode_switches_the_boiler(hass: HomeAssistant, freezer) -> None:
    _world(hass, office=17.0)
    await _setup(hass)
    coord = hass.config_entries.async_entries(DOMAIN)[0].runtime_data
    await hass.services.async_call(DOMAIN, "set_mode", {"mode": "manual"}, blocking=True)
    await coord.async_set_dry_run(False)
    freezer.tick(timedelta(minutes=11))  # past the boiler's minimum off time
    switch_on = async_mock_service(hass, "switch", "turn_on")
    climate_calls = async_mock_service(hass, "climate", "set_temperature")

    await hass.services.async_call(DOMAIN, "recalculate", {}, blocking=True)
    assert switch_on == [] and climate_calls == []  # Manual: nothing touched without a boost

    await hass.services.async_call(DOMAIN, "boost", {"zone": "Office", "target": 20, "minutes": 60},
                                   blocking=True)
    assert [c.data["entity_id"] for c in switch_on] == ["switch.boiler"]
    assert {c.data["entity_id"]: c.data["temperature"] for c in climate_calls} == {"climate.trv_office": 30.0}


async def test_auto_boost_opens_a_quiet_room_outside_the_profile(hass: HomeAssistant, freezer) -> None:
    """1 Dec: Living Room profile, Office boosted, its thermometer silent since 03:13 at 12.3°.
    The boost was stored but the Office radiator stayed shut."""
    _world(hass, office=12.3)
    hass.states.async_set("sensor.thermostat_living_room_temperature", "25.0")  # primary warm
    freezer.tick(timedelta(hours=7))  # no thermometer reports for 7 h
    await _setup(hass)
    coord = hass.config_entries.async_entries(DOMAIN)[0].runtime_data
    await hass.services.async_call(DOMAIN, "set_profile", {"profile": "Living Room"}, blocking=True)
    switch_on = async_mock_service(hass, "switch", "turn_on")
    climate_calls = async_mock_service(hass, "climate", "set_temperature")
    await coord.async_set_dry_run(False)
    freezer.tick(timedelta(minutes=11))
    await hass.services.async_call(DOMAIN, "recalculate", {}, blocking=True)
    assert switch_on == []  # nothing wanted yet
    climate_calls.clear()

    await hass.services.async_call(DOMAIN, "boost", {"zone": "Office", "target": 25, "minutes": 60},
                                   blocking=True)
    assert [c.data["entity_id"] for c in switch_on] == ["switch.boiler"]
    assert {c.data["entity_id"]: c.data["temperature"] for c in climate_calls}.get("climate.trv_office") == 30.0
    office = hass.states.get("sensor.smart_heating_office")
    assert office.state == "boost" and office.attributes["target"] == 25 and office.attributes["boost"]
    assert hass.states.get("binary_sensor.smart_heating_office_open").state == "on"


async def test_boiler_notifications_can_be_turned_on(hass: HomeAssistant, freezer) -> None:
    _world(hass, office=17.0)
    await _setup(hass)
    coord = hass.config_entries.async_entries(DOMAIN)[0].runtime_data
    notes = async_mock_service(hass, "notify", "mobile_app_test")
    async_mock_service(hass, "switch", "turn_on")
    async_mock_service(hass, "switch", "turn_off")
    async_mock_service(hass, "climate", "set_temperature")
    await coord.async_set_dry_run(False)
    freezer.tick(timedelta(minutes=11))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert not [n for n in notes if n.data["message"].startswith("Boiler")]  # off by default

    coord.config.settings.notify_boiler = True
    hass.states.async_set("sensor.thermostat_office_temperature", "19.0")  # boiler off
    freezer.tick(timedelta(minutes=11))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    hass.states.async_set("sensor.thermostat_office_temperature", "16.0")  # and on again
    freezer.tick(timedelta(minutes=11))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    msgs = [n.data["message"] for n in notes if n.data["message"].startswith("Boiler")]
    assert len(msgs) == 2, msgs
    assert msgs[0].startswith("Boiler off: Office 19.0° at 18° goal. Ran ") and msgs[0].endswith("today.")
    assert msgs[1].startswith("Boiler on: Office 16.0° below 18° goal.") and "so far today" in msgs[1]
    assert all(n.data["data"]["tag"] == "smart_heating_boiler" for n in notes if n.data["message"].startswith("Boiler"))


async def test_cooling_is_learned_with_primary_valves_open_once_boiler_has_rested(hass: HomeAssistant, freezer) -> None:
    _world(hass, office=19.0)
    hass.states.async_set("climate.trv_office", "heat", {"temperature": 30})  # primary valve open between runs
    hass.states.async_set("sensor.outdoor_temperature", "5")
    await _setup(hass)
    coord = hass.config_entries.async_entries(DOMAIN)[0].runtime_data
    office = coord.learning["Office"]
    assert all(not s.quiet for s in office.hours.values())  # boiler only just went off: not quiet yet
    freezer.tick(timedelta(minutes=16))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    hour = max(office.hours)
    office.hours[hour].quiet = True  # judge only the ticks from here on
    for _ in range(3):
        freezer.tick(timedelta(minutes=1))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    assert office.hours[max(office.hours)].quiet


async def test_daily_summary(hass: HomeAssistant, freezer) -> None:
    await hass.config.async_set_time_zone("Europe/London")
    freezer.move_to("2026-11-28 20:58:00+00:00")
    _world(hass, office=17.0)
    await _setup(hass)
    coord = hass.config_entries.async_entries(DOMAIN)[0].runtime_data
    notes = async_mock_service(hass, "notify", "mobile_app_test")
    for name in ("switch", "climate"):
        for svc in (("turn_on", "turn_off") if name == "switch" else ("set_temperature",)):
            async_mock_service(hass, name, svc)
    await coord.async_set_dry_run(False)
    coord.config.settings.daily_summary_time = "21:00"
    hass.states.async_set("switch.boiler", "on")  # a run starts
    await hass.async_block_till_done()
    freezer.tick(timedelta(minutes=3))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert not [n for n in notes if "today over" in n.data["message"]]  # off by default

    coord.config.settings.notify_daily_summary = True
    freezer.tick(timedelta(minutes=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    sums = [n for n in notes if n.data["data"]["tag"] == "smart_heating_summary"]
    assert len(sums) == 1, [n.data for n in notes]
    msg = sums[0].data["message"]
    assert msg.startswith("Boiler on ") and "today over 1 run" in msg, msg
    freezer.tick(timedelta(minutes=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert len([n for n in notes if n.data["data"]["tag"] == "smart_heating_summary"]) == 1  # once a day

