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
