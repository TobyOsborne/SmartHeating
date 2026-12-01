"""The real recorder statistics call (other tests stub it)."""

from __future__ import annotations

import time

from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.smart_heating.const import DOMAIN

from .test_integration import ENTRY_DATA, _world


async def test_reads_real_recorder_statistics(recorder_mock, enable_custom_integrations, hass: HomeAssistant,
                                              caplog) -> None:
    """With no statistics recorded yet, nothing comes back and nothing breaks."""
    _world(hass)
    entry = MockConfigEntry(domain=DOMAIN, data=ENTRY_DATA, unique_id=DOMAIN)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coord = entry.runtime_data
    out = await coord._hourly_statistics("sensor.glow_smart_meter_84cca847cc94_smart_meter_gas_import",
                                         time.time() - 86400, time.time())
    assert out == {}  # read fine, no rows yet (a failed read would be None)
    assert "Could not read statistics" not in caplog.text  # the call really ran, it didn't just fail quietly
    assert coord.energy_cache["today"]["source"] == "estimate"


async def test_boiler_time_survives_a_reload(recorder_mock, enable_custom_integrations, hass: HomeAssistant,
                                             freezer) -> None:
    """A reload mid-day must not reset today's boiler time: it is rebuilt from the switch's history."""
    from datetime import timedelta

    from homeassistant.util import dt as dt_util
    from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

    midnight = dt_util.start_of_local_day(dt_util.now())
    freezer.move_to(midnight + timedelta(hours=10))
    _world(hass)
    await async_wait_recording_done(hass)
    hass.states.async_set("switch.boiler", "on")  # 10:00
    await async_wait_recording_done(hass)
    freezer.move_to(midnight + timedelta(hours=10, minutes=26, seconds=47))
    hass.states.async_set("switch.boiler", "off")
    await async_wait_recording_done(hass)
    freezer.move_to(midnight + timedelta(hours=15, minutes=26))
    hass.states.async_set("switch.boiler", "on")  # still running at the reload
    await async_wait_recording_done(hass)
    freezer.move_to(midnight + timedelta(hours=15, minutes=36))

    entry = MockConfigEntry(domain=DOMAIN, data=ENTRY_DATA, unique_id=DOMAIN)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    expected = (26 * 60 + 47 + 10 * 60) / 3600
    today = entry.runtime_data.energy_cache["today"]
    assert abs(today["hours"] - expected) < 0.01 and today["runs"] == 2
    state = hass.states.get("sensor.smart_heating_boiler_hours_today")
    assert abs(float(state.state) - expected) < 0.01
    assert state.attributes["runs"] == 2 and abs(state.attributes["minutes"] - expected * 60) < 0.6

    # Reload: still the same, not 0
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert abs(entry.runtime_data.energy_cache["today"]["hours"] - expected) < 0.01
