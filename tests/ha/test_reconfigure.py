"""Hub + subentry reconfigure flows and price-source validation."""

from __future__ import annotations

import pytest
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState, ConfigSubentryData
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_mock_service

from custom_components.load_scheduler.const import DOMAIN, SUBENTRY_TYPE_LOAD
from custom_components.load_scheduler.relay_binding import ISSUE_RELAY_CONFLICT


def _valid_price() -> dict:
    return {
        "raw_today": [
            {
                "start": "2026-01-01T00:00:00+00:00",
                "end": "2026-01-01T01:00:00+00:00",
                "value": 0.1,
            }
        ]
    }


async def _hub(
    hass: HomeAssistant, *, price_entity: str = "sensor.prices", **subentries
) -> MockConfigEntry:
    hass.states.async_set(price_entity, "ok", _valid_price())
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"name": "Hub", "buy_price_entity": price_entity},
        unique_id=price_entity,
        **subentries,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_invalid_price_entity_rejected(hass: HomeAssistant) -> None:
    hass.states.async_set("sensor.bad", "1", {"foo": "bar"})
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"name": "Hub", "buy_price_entity": "sensor.bad"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"]["base"] == "invalid_price_entity"


async def test_unavailable_price_entity_is_allowed(hass: HomeAssistant) -> None:
    # No state for the entity yet => can't validate => allow (set up later).
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"name": "Hub", "buy_price_entity": "sensor.not_yet"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()


async def test_hub_reconfigure_updates_sources(hass: HomeAssistant) -> None:
    entry = await _hub(hass)
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            "name": "Hub",
            "buy_price_entity": "sensor.prices",
            "sell_price_entity": "sensor.sell",
        },
    )
    assert result["type"] is FlowResultType.ABORT
    await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert entry.data["sell_price_entity"] == "sensor.sell"


async def test_subentry_reconfigure_edits_load(hass: HomeAssistant) -> None:
    entry = await _hub(
        hass,
        subentries_data=[
            ConfigSubentryData(
                subentry_type=SUBENTRY_TYPE_LOAD,
                title="Heater",
                unique_id=None,
                data={
                    "name": "Heater",
                    "mode": "non_sequential",
                    "target_minutes": 30,
                    "runs_per_day": 1,
                },
            )
        ],
    )
    subentry_id = next(iter(entry.subentries))
    previous_coordinator = entry.runtime_data

    result = await entry.start_subentry_reconfigure_flow(hass, subentry_id)
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {
            "name": "Heater",
            "mode": "non_sequential",
            "target_minutes": 90,
            "runs_per_day": 1,
        },
    )
    assert result["type"] is FlowResultType.ABORT
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data is not previous_coordinator
    assert entry.subentries[subentry_id].data["target_minutes"] == 90
    assert entry.runtime_data.runtime[subentry_id].target_minutes == 90


async def test_load_flow_accepts_negative_keep_on_buy_price(hass: HomeAssistant) -> None:
    entry = await _hub(hass)
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_TYPE_LOAD), context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], _load("Heater", keep_on_price=-0.025)
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    # Creating a load triggers a hub reload. Teardown must not race the
    # replacement coordinator registering its periodic timer.
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    subentry_id = next(iter(entry.subentries))
    assert entry.subentries[subentry_id].data["keep_on_price"] == -0.025


async def test_load_flow_rejects_non_finite_keep_on_buy_price(hass: HomeAssistant) -> None:
    entry = await _hub(hass)
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_TYPE_LOAD), context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], _load("Heater", keep_on_price=float("nan"))
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"]["keep_on_price"] == "invalid_keep_on_price"


async def test_subentry_reconfigure_can_clear_keep_on_price(hass: HomeAssistant) -> None:
    entry = await _hub(
        hass,
        subentries_data=[
            ConfigSubentryData(
                subentry_type=SUBENTRY_TYPE_LOAD,
                title="Heater",
                unique_id=None,
                data=_load("Heater", keep_on_price=0.03),
            )
        ],
    )
    subentry_id = next(iter(entry.subentries))
    result = await entry.start_subentry_reconfigure_flow(hass, subentry_id)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], _load("Heater")
    )
    assert result["type"] is FlowResultType.ABORT
    await hass.async_block_till_done()
    assert "keep_on_price" not in entry.subentries[subentry_id].data


async def test_hub_reconfigure_clearing_an_optional_source_removes_it(
    hass: HomeAssistant,
) -> None:
    hass.states.async_set("sensor.prices", "ok", _valid_price())
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "name": "Hub",
            "buy_price_entity": "sensor.prices",
            "sell_price_entity": "sensor.sell",
        },
        unique_id="sensor.prices",
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"name": "Hub", "buy_price_entity": "sensor.prices"}
    )
    assert result["type"] is FlowResultType.ABORT
    await hass.async_block_till_done()
    assert "sell_price_entity" not in entry.data
    assert entry.data["name"] == "Hub"


async def test_hub_reconfigure_moves_the_unique_id_with_the_buy_sensor(
    hass: HomeAssistant,
) -> None:
    entry = await _hub(hass)
    hass.states.async_set("sensor.prices2", "ok", _valid_price())
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"name": "Hub", "buy_price_entity": "sensor.prices2"}
    )
    assert result["type"] is FlowResultType.ABORT
    await hass.async_block_till_done()
    assert entry.unique_id == "sensor.prices2"


async def test_hub_reconfigure_rejects_another_hubs_buy_sensor(hass: HomeAssistant) -> None:
    entry = await _hub(hass)
    MockConfigEntry(
        domain=DOMAIN,
        data={"name": "Other", "buy_price_entity": "sensor.other"},
        unique_id="sensor.other",
    ).add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"name": "Hub", "buy_price_entity": "sensor.other"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"]["base"] == "already_configured"
    assert entry.unique_id == "sensor.prices"


def _load(name: str, **extra) -> dict:
    return {
        "name": name,
        "mode": "non_sequential",
        "target_minutes": 30,
        "runs_per_day": 1,
        **extra,
    }


async def test_subentry_rejects_a_switch_another_load_controls(hass: HomeAssistant) -> None:
    entry = await _hub(
        hass,
        subentries_data=[
            ConfigSubentryData(
                subentry_type=SUBENTRY_TYPE_LOAD,
                title="Heater",
                unique_id=None,
                data=_load("Heater", controlled_entity="switch.shared"),
            )
        ],
    )
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_TYPE_LOAD), context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], _load("Floor", controlled_entity="switch.shared")
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"]["controlled_entity"] == "controlled_entity_in_use"

    # Reconfiguring the owner itself keeps its own switch.
    subentry_id = next(iter(entry.subentries))
    result = await entry.start_subentry_reconfigure_flow(hass, subentry_id)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], _load("Heater", controlled_entity="switch.shared", target_minutes=45)
    )
    assert result["type"] is FlowResultType.ABORT
    await hass.async_block_till_done()
    assert entry.subentries[subentry_id].data["target_minutes"] == 45


async def test_energy_flow_converts_only_at_wizard_boundary(hass):
    entry = await _hub(hass)
    form = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_TYPE_LOAD), context={"source": SOURCE_USER}
    )
    fields = _load(
        "EV",
        target_type="kwh",
        draw_kw=10,
        target_minutes=15,
        mode="sequential",
        allow_mid_slot_start=True,
    )
    created = await hass.config_entries.subentries.async_configure(form["flow_id"], fields)
    assert created["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    sid = next(iter(entry.subentries))
    assert entry.subentries[sid].data["target_minutes"] == 90
    assert entry.runtime_data.load_config(sid).allow_mid_slot_start
    assert entry.runtime_data.runtime[sid].target_minutes == 90
    number = er.async_get(hass).async_get_entity_id("number", DOMAIN, f"{sid}_target")
    assert float(hass.states.get(number).state) == 15
    await entry.runtime_data.async_set_target(sid, 120)
    for shown, requested, expected in [(20, 20, 120), (20, 15, 90), (15, 12.5, 75)]:
        form = await entry.start_subentry_reconfigure_flow(hass, sid)
        key = next(k for k in form["data_schema"].schema if str(k) == "target_minutes")
        assert key.default() == shown
        result = await hass.config_entries.subentries.async_configure(
            form["flow_id"], {**fields, "name": "Edited", "target_minutes": requested}
        )
        assert result["type"] is FlowResultType.ABORT
        await hass.async_block_till_done()
        assert entry.runtime_data.runtime[sid].target_minutes == expected
        assert float(hass.states.get(number).state) == requested


async def test_subentry_kwh_target_requires_a_draw(hass: HomeAssistant) -> None:
    entry = await _hub(hass)
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_TYPE_LOAD), context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], _load("EV", target_type="kwh")
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"]["draw_kw"] == "draw_required_for_kwh"

    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], _load("EV", target_type="kwh", draw_kw=11)
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED


def _load_subentry(name: str, **data) -> ConfigSubentryData:
    return ConfigSubentryData(
        subentry_type=SUBENTRY_TYPE_LOAD,
        title=name,
        unique_id=None,
        data=_load(name, **data),
    )


async def test_other_hub_can_observe_but_cannot_control_an_assigned_relay(
    hass: HomeAssistant,
) -> None:
    await _hub(hass, subentries_data=[_load_subentry("Heater", controlled_entity="switch.shared")])
    observer = await _hub(hass, price_entity="sensor.other_prices")
    result = await hass.config_entries.subentries.async_init(
        (observer.entry_id, SUBENTRY_TYPE_LOAD), context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], _load("Observer", controlled_entity="switch.shared")
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"]["controlled_entity"] == "controlled_entity_in_use"

    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        _load("Observer", controlled_entity="switch.shared", mode="informational"),
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_RELAY_CONFLICT) is None


async def test_existing_cross_hub_conflict_pauses_relay_and_clears_after_removal(
    hass: HomeAssistant,
) -> None:
    on = async_mock_service(hass, "homeassistant", "turn_on")
    hass.states.async_set("switch.shared", "off")
    first = await _hub(
        hass, subentries_data=[_load_subentry("Heater", controlled_entity="switch.shared")]
    )
    second = await _hub(
        hass,
        price_entity="sensor.other_prices",
        subentries_data=[_load_subentry("Dryer", controlled_entity="switch.shared")],
    )
    issues = ir.async_get(hass)
    issue = issues.async_get_issue(DOMAIN, ISSUE_RELAY_CONFLICT)
    assert issue is not None
    assert issue.translation_placeholders == {"entities": "switch.shared"}

    sid = next(iter(first.subentries))
    await first.runtime_data.async_boost(sid, 15)
    await hass.async_block_till_done()
    assert not on

    assert hass.config_entries.async_remove_subentry(second, next(iter(second.subentries)))
    await hass.async_block_till_done()
    assert issues.async_get_issue(DOMAIN, ISSUE_RELAY_CONFLICT) is None
    await first.runtime_data.async_boost(sid, 15)
    await hass.async_block_till_done()
    assert [call.data["entity_id"] for call in on] == ["switch.shared"]


async def test_relay_handover_waits_for_pending_start_and_confirmed_stop(
    hass: HomeAssistant,
) -> None:
    previous = "switch.previous"
    replacement = "switch.replacement"
    on = async_mock_service(hass, "homeassistant", "turn_on")
    off = async_mock_service(hass, "homeassistant", "turn_off")
    hass.states.async_set(previous, "off")
    hass.states.async_set(replacement, "on")
    entry = await _hub(
        hass,
        subentries_data=[_load_subentry("Heater", controlled_entity=previous, coexist=True)],
    )
    sid = next(iter(entry.subentries))
    await entry.runtime_data.async_boost(sid, 15)
    await hass.async_block_till_done()
    assert [call.data["entity_id"] for call in on] == [previous]

    flow = await entry.start_subentry_reconfigure_flow(hass, sid)
    flow_id = flow["flow_id"]
    move = _load("Heater", controlled_entity=replacement, coexist=True)
    result = await hass.config_entries.subentries.async_configure(flow_id, move)
    assert result["errors"]["base"] == "controlled_entity_active"
    assert hass.states.get(previous).state == "off"

    hass.states.async_set(previous, "on", context=on[0].context)
    await hass.async_block_till_done()
    for change in (
        _load("Heater", controlled_entity=previous, mode="informational"),
        _load("Heater"),
    ):
        result = await hass.config_entries.subentries.async_configure(flow_id, change)
        assert result["errors"]["base"] == "controlled_entity_active"
    assert entry.subentries[sid].data["controlled_entity"] == previous

    await entry.runtime_data.async_stop_boost(sid)
    await hass.async_block_till_done()
    assert [call.data["entity_id"] for call in off] == [previous]
    result = await hass.config_entries.subentries.async_configure(flow_id, move)
    assert result["errors"]["base"] == "controlled_entity_active"

    hass.states.async_set(previous, "off", context=off[0].context)
    await hass.async_block_till_done()
    result = await hass.config_entries.subentries.async_configure(flow_id, move)
    assert result["type"] is FlowResultType.ABORT
    await hass.async_block_till_done()
    assert entry.subentries[sid].data["controlled_entity"] == replacement
    assert hass.states.get(replacement).state == "on"
    assert [call.data["entity_id"] for call in off] == [previous]


@pytest.mark.parametrize("unloaded", [False, True])
async def test_registered_relay_rename_updates_the_load_config(
    hass: HomeAssistant, unloaded
) -> None:
    registry = er.async_get(hass)
    relay = registry.async_get_or_create("switch", "test", "relay", suggested_object_id="relay")
    entry = await _hub(
        hass, subentries_data=[_load_subentry("Heater", controlled_entity=relay.entity_id)]
    )
    sid = next(iter(entry.subentries))

    if unloaded:
        assert await hass.config_entries.async_unload(entry.entry_id)
    registry.async_update_entity(relay.entity_id, new_entity_id="switch.relay_renamed")
    if unloaded:
        assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.subentries[sid].data["controlled_entity"] == "switch.relay_renamed"
    assert entry.runtime_data.load_config(sid).controlled_entity == "switch.relay_renamed"
