"""Config-flow tests: hub setup + adding a load subentry."""

from __future__ import annotations

from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.load_scheduler.const import DOMAIN, SUBENTRY_TYPE_LOAD


async def test_hub_flow_creates_entry(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"name": "Hub", "buy_price_entity": "sensor.prices"},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["buy_price_entity"] == "sensor.prices"


async def test_hub_flow_aborts_on_duplicate(hass: HomeAssistant) -> None:
    MockConfigEntry(
        domain=DOMAIN,
        data={"buy_price_entity": "sensor.prices"},
        unique_id="sensor.prices",
    ).add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"name": "Hub", "buy_price_entity": "sensor.prices"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_add_load_subentry(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"name": "Hub", "buy_price_entity": "sensor.prices"},
        unique_id="sensor.prices",
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_TYPE_LOAD), context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM

    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {
            "name": "Heater",
            "mode": "non_sequential",
            "target_minutes": 30,
            "runs_per_day": 1,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Heater"
    assert result["data"]["mode"] == "non_sequential"


async def test_switch_cost_is_a_separate_setting_on_each_scattered_load(hass):
    entry = MockConfigEntry(
        domain=DOMAIN, data={"name": "Hub", "buy_price_entity": "sensor.prices"}
    )
    entry.add_to_hass(hass)
    for name, cost in (("Zone A", 0.003), ("Zone B", 0.05), ("Zone C", 0)):
        result = await hass.config_entries.subentries.async_init(
            (entry.entry_id, SUBENTRY_TYPE_LOAD), context={"source": SOURCE_USER}
        )
        data = {
            "name": name,
            "mode": "non_sequential",
            "target_minutes": 120,
            "min_service_minutes": 60,
            "temp_min": 18,
            "split_cost": cost,
        }
        if cost:
            invalid = await hass.config_entries.subentries.async_configure(result["flow_id"], data)
            assert invalid["errors"]["split_cost"] == "invalid_split_cost"
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"], {**data, "draw_kw": 0.5}
        )
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert result["data"]["split_cost"] == cost
        assert result["data"]["min_service_minutes"] == 60
        assert result["data"]["temp_min"] == 18
    assert sorted(s.data["split_cost"] for s in entry.subentries.values()) == [0, 0.003, 0.05]
