"""One hub with one load, for tests that watch it over time."""

from __future__ import annotations

from datetime import datetime, timedelta

from homeassistant.config_entries import ConfigSubentryData
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_mock_service

from custom_components.load_scheduler.const import DOMAIN, SUBENTRY_TYPE_LOAD

HEATER = {
    "name": "Heater",
    "mode": "non_sequential",
    "target_minutes": 60,
    "controlled_entity": "switch.heater",
    "draw_kw": 3.0,
}


def set_prices(hass: HomeAssistant, start: datetime, prices: list[float]) -> None:
    """Hourly buy prices from ``start``."""
    hour = timedelta(hours=1)
    slots = [
        {"start": (start + i * hour).isoformat(), "end": (start + (i + 1) * hour).isoformat()}
        for i in range(len(prices))
    ]
    rows = [{**slot, "buy": price} for slot, price in zip(slots, prices, strict=True)]
    hass.states.async_set("sensor.prices", "ok", {"data_today": rows, "data_tomorrow": []})


class Hub:
    """The hub under test, its load's entities and the relay commands it sent."""

    def __init__(self, hass: HomeAssistant, entry: MockConfigEntry, on: list, off: list) -> None:
        self.hass = hass
        self.entry = entry
        self.coordinator = entry.runtime_data
        self.sid = next(iter(entry.subentries))
        self.on, self.off = on, off

    def entity(self, platform: str, key: str) -> str:
        entity_id = er.async_get(self.hass).async_get_entity_id(
            platform, DOMAIN, f"{self.sid}_{key}"
        )
        assert entity_id is not None
        return entity_id

    @property
    def schedule(self):
        state = self.hass.states.get(self.entity("sensor", "schedule"))
        assert state is not None
        return state

    @property
    def next_start(self) -> datetime | None:
        return dt_util.parse_datetime(self.schedule.state)

    async def replan(self) -> None:
        await self.coordinator.async_refresh()
        await self.hass.async_block_till_done()


async def set_up(
    hass: HomeAssistant, load: dict | None = None, hub: dict | None = None, *, relay: str = "off"
) -> Hub:
    on = async_mock_service(hass, "homeassistant", "turn_on")
    off = async_mock_service(hass, "homeassistant", "turn_off")
    hass.states.async_set("switch.heater", relay)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"name": "Hub", "buy_price_entity": "sensor.prices", **(hub or {})},
        unique_id="sensor.prices",
        subentries_data=[
            ConfigSubentryData(
                subentry_type=SUBENTRY_TYPE_LOAD,
                title="Heater",
                unique_id=None,
                data={**HEATER, **(load or {})},
            )
        ],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return Hub(hass, entry, on, off)
