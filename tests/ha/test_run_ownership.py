"""Ownership of a run: it must survive a reload and a slow relay.

The integration only switches a **coexist** load off if it was the one that
switched it on. That ownership used to live in the actuator's memory only, so it
evaporated on every restart and on any confirmation slower than a few seconds —
and a load nobody owns is a load nobody ever turns off (the author's floor
heating ran for three days). These tests pin both holes shut, without letting
the coexist promise itself regress.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from homeassistant.config_entries import ConfigSubentryData
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    async_mock_service,
)

from custom_components.load_scheduler.const import (
    DOMAIN,
    ISSUE_UNOWNED_RUN,
    SAVE_DELAY,
    SUBENTRY_TYPE_LOAD,
    UNOWNED_RUN_HOURS,
)

ENTITY = "input_boolean.floor"


def _price_attributes(cheap: tuple[int, ...], n: int = 24) -> dict:
    base = dt_util.now().replace(second=0, microsecond=0)
    return {
        "data_today": [
            {
                "start": (base + timedelta(minutes=15 * i)).isoformat(),
                "end": (base + timedelta(minutes=15 * (i + 1))).isoformat(),
                "buy": 0.01 if i in cheap else 0.20,
                "sell": 0.005,
            }
            for i in range(n)
        ],
        "data_tomorrow": [],
    }


async def _setup(
    hass: HomeAssistant,
    cheap: tuple[int, ...],
    controlled_state: str,
    *,
    coexist: bool = True,
) -> MockConfigEntry:
    hass.states.async_set("sensor.prices", "ok", _price_attributes(cheap))
    hass.states.async_set(ENTITY, controlled_state)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"name": "Hub", "buy_price_entity": "sensor.prices"},
        unique_id="sensor.prices",
        subentries_data=[
            ConfigSubentryData(
                subentry_type=SUBENTRY_TYPE_LOAD,
                title="Floor",
                unique_id=None,
                data={
                    "name": "Floor",
                    "mode": "non_sequential",
                    "target_minutes": 30,
                    "controlled_entity": ENTITY,
                    "coexist": coexist,
                },
            )
        ],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _called_for(calls, entity_id: str = ENTITY) -> bool:
    return any(c.data.get("entity_id") == entity_id for c in calls)


async def _flush_store(hass: HomeAssistant, freezer) -> None:
    """Let the debounced Store write fire, so a restart sees the saved runtime.

    The clock has to really move: a Store asked to save more than once defers
    its pending write to the latest deadline, which firing a mocked time change
    alone never reaches.
    """
    freezer.tick(timedelta(seconds=SAVE_DELAY + 1))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()


async def _flush_and_reload(hass: HomeAssistant, entry: MockConfigEntry, freezer) -> None:
    """Flush the debounced Store write, then reload the hub (a restart, in effect)."""
    await _flush_store(hass, freezer)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.parametrize("coexist", [False, True])
@pytest.mark.parametrize("scenario", ["late", "reconnect", "reload", "user"])
async def test_cancel_before_on_ack(hass, freezer, coexist, scenario):
    on = async_mock_service(hass, "homeassistant", "turn_on")
    off = async_mock_service(hass, "homeassistant", "turn_off")
    entry = await _setup(hass, cheap=(10, 11), controlled_state="off", coexist=coexist)
    sid = next(iter(entry.subentries))
    await entry.runtime_data.async_boost(sid, 15)
    await hass.async_block_till_done()
    assert len(on) == 1
    await entry.runtime_data.async_stop_boost(sid)
    await hass.async_block_till_done()
    if scenario == "reconnect":
        hass.states.async_set(ENTITY, "unavailable")
    if scenario == "reload":
        await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    freezer.tick(timedelta(seconds=1))
    context = Context(user_id="user") if scenario == "user" else None
    hass.states.async_set(ENTITY, "on", context=context)
    await hass.async_block_till_done()
    if scenario == "user":
        assert not off and not entry.runtime_data.runtime[sid].driven
        return
    assert len(off) == 1
    hass.states.async_set(ENTITY, "off")
    await hass.async_block_till_done()
    assert not entry.runtime_data.runtime[sid].driven
    assert entry.runtime_data.actuator.diagnostics(sid)["stop_requested"] is None


async def test_reload_before_debounced_save_keeps_latest_runtime(hass, freezer):
    async_mock_service(hass, "homeassistant", "turn_on")
    async_mock_service(hass, "homeassistant", "turn_off")
    entry = await _setup(hass, cheap=(10, 11), controlled_state="off")
    sid = next(iter(entry.subentries))
    await entry.runtime_data.async_set_target(sid, 90)
    await entry.runtime_data.async_set_enabled(sid, False)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    rt = entry.runtime_data.runtime[sid]
    assert (rt.target_minutes, rt.enabled) == (90, False)
    await entry.runtime_data.async_set_target(sid, 120)
    await _flush_and_reload(hass, entry, freezer)
    assert entry.runtime_data.runtime[sid].target_minutes == 120


@pytest.mark.parametrize("owned", [True, False])
@pytest.mark.parametrize("remove_hub", [True, False])
async def test_removal_only_stops_owned_relay(hass, owned, remove_hub):
    async_mock_service(hass, "homeassistant", "turn_on")
    off = async_mock_service(hass, "homeassistant", "turn_off")
    entry = await _setup(hass, cheap=(0, 1), controlled_state="off" if owned else "on")
    hass.states.async_set(ENTITY, "on")
    await hass.async_block_till_done()
    if remove_hub:
        await hass.config_entries.async_remove(entry.entry_id)
    else:
        hass.config_entries.async_remove_subentry(entry, next(iter(entry.subentries)))
    await hass.async_block_till_done()
    assert [c.data["entity_id"] for c in off] == ([ENTITY] if owned else [])


async def test_owned_boost_survives_immediate_reload_and_old_save_deadline(hass, freezer):
    async_mock_service(hass, "homeassistant", "turn_on")
    off = async_mock_service(hass, "homeassistant", "turn_off")
    entry = await _setup(hass, cheap=(10, 11), controlled_state="off")
    sid = next(iter(entry.subentries))
    await entry.runtime_data.async_boost(sid, 30)
    await hass.async_block_till_done()
    hass.states.async_set(ENTITY, "on")
    await hass.async_block_till_done()
    end = entry.runtime_data.runtime[sid].boost_until
    for _ in range(2):
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        rt = entry.runtime_data.runtime[sid]
        assert rt.boost_until == end and rt.driven and not off
        await _flush_store(hass, freezer)


async def test_manually_stopped_period_survives_reload(hass, freezer):
    on = async_mock_service(hass, "homeassistant", "turn_on")
    entry = await _setup(hass, cheap=(0, 1), controlled_state="off", coexist=False)
    sid = next(iter(entry.subentries))
    for value in ("on", "off"):
        hass.states.async_set(ENTITY, value)
        await hass.async_block_till_done()
    until = entry.runtime_data.actuator._override_until[sid]
    on.clear()
    await _flush_and_reload(hass, entry, freezer)
    assert entry.runtime_data.actuator._override_until[sid] == until
    assert not on


@pytest.mark.parametrize("observer_first", [False, True])
async def test_only_actuating_load_observes_manual_off(hass, observer_first):
    async_mock_service(hass, "homeassistant", "turn_on")
    hass.states.async_set("sensor.prices", "ok", _price_attributes((0, 1)))
    hass.states.async_set(ENTITY, "off")
    modes = ["non_sequential", "informational"]
    if observer_first:
        modes.reverse()
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"name": "Hub", "buy_price_entity": "sensor.prices"},
        unique_id="sensor.prices",
        subentries_data=[
            ConfigSubentryData(
                subentry_type=SUBENTRY_TYPE_LOAD,
                title=mode,
                unique_id=None,
                data={
                    "name": mode,
                    "mode": mode,
                    "target_minutes": 30,
                    "controlled_entity": ENTITY,
                },
            )
            for mode in modes
        ],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    for value in ("on", "off"):
        hass.states.async_set(ENTITY, value)
        await hass.async_block_till_done()
    for sid, sub in entry.subentries.items():
        assert entry.runtime_data.actuator._override_active(sid) == (sub.title == "non_sequential")


async def test_our_coexist_run_is_still_ours_after_a_reload(hass: HomeAssistant, freezer) -> None:
    # The live bug: a coexist load the integration switched on, restarted
    # mid-run. Without persisted ownership it refuses to switch the load off at
    # the end of the period — forever.
    async_mock_service(hass, "homeassistant", "turn_on")
    off = async_mock_service(hass, "homeassistant", "turn_off")
    entry = await _setup(hass, cheap=(0, 1), controlled_state="off")
    subentry_id = next(iter(entry.subentries))
    assert entry.runtime_data.runtime[subentry_id].driven is True
    hass.states.async_set(ENTITY, "on")  # the relay confirms our command
    await hass.async_block_till_done()
    await _flush_store(hass, freezer)

    # Down, and back up with the run's period over (the cheap window has moved
    # on) — the shape of the deploy restart that broke the live instance.
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    off.clear()
    hass.states.async_set("sensor.prices", "ok", _price_attributes(cheap=(20, 21)))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert _called_for(off)
    # Ownership is held until the off is observed (a lost turn_off must still
    # be retried), then released.
    assert entry.runtime_data.runtime[subentry_id].driven is True
    hass.states.async_set(ENTITY, "off")
    await hass.async_block_till_done()
    assert entry.runtime_data.runtime[subentry_id].driven is False
    assert entry.runtime_data.foreign_log.get(subentry_id, []) == []


async def test_external_coexist_run_survives_a_reload_unowned(hass: HomeAssistant, freezer) -> None:
    # The other half of the promise: a run somebody else started is never cut
    # short, and a reload must not hand its ownership to the integration.
    async_mock_service(hass, "homeassistant", "turn_on")
    off = async_mock_service(hass, "homeassistant", "turn_off")
    entry = await _setup(hass, cheap=(20, 21), controlled_state="on")
    subentry_id = next(iter(entry.subentries))
    assert entry.runtime_data.runtime[subentry_id].driven is False

    await _flush_and_reload(hass, entry, freezer)

    assert entry.runtime_data.runtime[subentry_id].driven is False
    assert not _called_for(off)


async def test_late_confirmation_is_not_a_manual_override(hass: HomeAssistant, freezer) -> None:
    # A cloud/Zigbee relay confirming long after any fixed command window: still
    # our own command, so no override and no loss of ownership.
    async_mock_service(hass, "homeassistant", "turn_on")
    async_mock_service(hass, "homeassistant", "turn_off")
    entry = await _setup(hass, cheap=(0, 1), controlled_state="off")
    subentry_id = next(iter(entry.subentries))
    coordinator = entry.runtime_data
    assert coordinator.runtime[subentry_id].driven is True

    freezer.tick(timedelta(seconds=90))
    hass.states.async_set(ENTITY, "on")
    await hass.async_block_till_done()

    assert coordinator.runtime[subentry_id].driven is True
    assert coordinator.actuator._override_active(subentry_id) is False
    assert coordinator.foreign_log.get(subentry_id, []) == []


async def test_manual_on_after_our_command_landed_is_an_override(hass: HomeAssistant) -> None:
    # Once our command has been observed it is no longer pending, so a later
    # flip back to the same state is a person, not our echo.
    async_mock_service(hass, "homeassistant", "turn_on")
    async_mock_service(hass, "homeassistant", "turn_off")
    entry = await _setup(hass, cheap=(0, 1), controlled_state="off")
    subentry_id = next(iter(entry.subentries))
    coordinator = entry.runtime_data

    hass.states.async_set(ENTITY, "on")  # our own command confirming
    await hass.async_block_till_done()
    assert coordinator.foreign_log.get(subentry_id, []) == []

    hass.states.async_set(ENTITY, "off", context=Context(user_id="u1"))
    await hass.async_block_till_done()
    hass.states.async_set(ENTITY, "on", context=Context(user_id="u1"))
    await hass.async_block_till_done()

    assert [ev.turned_on for ev in coordinator.foreign_log[subentry_id]] == [False, True]
    assert coordinator.runtime[subentry_id].driven is False
    assert coordinator.actuator._override_active(subentry_id) is True


async def test_attribute_only_change_is_not_a_manual_off(hass: HomeAssistant) -> None:
    # A state_changed event that doesn't move the switch (attributes only) must
    # not read as a manual off: that would disown the run and suppress the period.
    async_mock_service(hass, "homeassistant", "turn_on")
    async_mock_service(hass, "homeassistant", "turn_off")
    entry = await _setup(hass, cheap=(0, 1), controlled_state="off")
    subentry_id = next(iter(entry.subentries))
    coordinator = entry.runtime_data
    hass.states.async_set(ENTITY, "on")
    await hass.async_block_till_done()

    hass.states.async_set(ENTITY, "on", {"friendly_name": "Floor"})
    await hass.async_block_till_done()

    assert coordinator.runtime[subentry_id].driven is True
    assert coordinator.actuator._override_active(subentry_id) is False


def _issue(hass: HomeAssistant, subentry_id: str):
    return ir.async_get(hass).async_get_issue(DOMAIN, f"{ISSUE_UNOWNED_RUN}_{subentry_id}")


async def test_unowned_run_issue_raised_and_cleared(hass: HomeAssistant, freezer) -> None:
    # A coexist load on for longer than the threshold, outside every period,
    # with nobody owning it: nothing will ever switch it off, so say so.
    async_mock_service(hass, "homeassistant", "turn_on")
    async_mock_service(hass, "homeassistant", "turn_off")
    started = dt_util.utcnow()
    freezer.move_to(started - timedelta(hours=UNOWNED_RUN_HOURS + 1))
    hass.states.async_set(ENTITY, "on")  # somebody else started it, long ago
    freezer.move_to(started)

    entry = await _setup(hass, cheap=(20, 21), controlled_state="on")
    subentry_id = next(iter(entry.subentries))
    coordinator = entry.runtime_data
    # The first refresh runs before the actuator exists; the periodic tick is
    # what evaluates the issue.
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    issue = _issue(hass, subentry_id)
    assert issue is not None
    assert issue.translation_placeholders["entity"] == ENTITY

    hass.states.async_set(ENTITY, "off")
    await hass.async_block_till_done()
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert _issue(hass, subentry_id) is None


# ── unavailable / unknown is not a state (Z2M/MQTT restore after a restart) ──


async def test_unavailable_at_setup_then_off_runs_plan_without_override(
    hass: HomeAssistant,
) -> None:
    # A Z2M switch restores as "unavailable", then reports "off". That is not a
    # manual off: no override, no cancelled boost — the plan just runs.
    on = async_mock_service(hass, "homeassistant", "turn_on")
    async_mock_service(hass, "homeassistant", "turn_off")
    entry = await _setup(hass, cheap=(20, 21), controlled_state="unavailable", coexist=False)
    subentry_id = next(iter(entry.subentries))
    coordinator = entry.runtime_data
    await coordinator.async_boost(subentry_id, 30)
    await hass.async_block_till_done()
    assert not _called_for(on)  # nothing is sent to a relay that can't hear it

    hass.states.async_set(ENTITY, "off")
    await hass.async_block_till_done()

    assert _called_for(on)
    assert coordinator.actuator._override_active(subentry_id) is False
    assert coordinator.runtime[subentry_id].boost_until is not None
    assert coordinator.foreign_log.get(subentry_id, []) == []


async def test_unavailable_then_on_keeps_our_ownership(hass: HomeAssistant) -> None:
    async_mock_service(hass, "homeassistant", "turn_on")
    async_mock_service(hass, "homeassistant", "turn_off")
    entry = await _setup(hass, cheap=(0, 1), controlled_state="off")
    subentry_id = next(iter(entry.subentries))
    coordinator = entry.runtime_data
    hass.states.async_set(ENTITY, "on")  # our command confirms
    await hass.async_block_till_done()
    assert coordinator.runtime[subentry_id].driven is True

    hass.states.async_set(ENTITY, "unavailable")
    await hass.async_block_till_done()
    assert coordinator.runtime[subentry_id].driven is True
    hass.states.async_set(ENTITY, "on")
    await hass.async_block_till_done()

    assert coordinator.runtime[subentry_id].driven is True
    assert coordinator.actuator._override_active(subentry_id) is False
    assert coordinator.foreign_log.get(subentry_id, []) == []


async def test_unavailable_then_off_ends_our_run_without_override(hass: HomeAssistant) -> None:
    async_mock_service(hass, "homeassistant", "turn_on")
    async_mock_service(hass, "homeassistant", "turn_off")
    entry = await _setup(hass, cheap=(0, 1), controlled_state="off")
    subentry_id = next(iter(entry.subentries))
    coordinator = entry.runtime_data
    hass.states.async_set(ENTITY, "on")
    await hass.async_block_till_done()

    hass.states.async_set(ENTITY, "unavailable")
    await hass.async_block_till_done()
    hass.states.async_set(ENTITY, "off")
    await hass.async_block_till_done()

    # The run is over (it came back off), but nobody switched it off by hand.
    assert coordinator.actuator._override_active(subentry_id) is False
    assert coordinator.foreign_log.get(subentry_id, []) == []
    # Nor is it an observed stop: it may have been off for hours, so it must not
    # start a min_off / separation guard that holds the next run back.
    assert subentry_id not in coordinator.actuator._off_since


async def test_coexist_run_stays_owned_across_restart_with_unavailable_relay(
    hass: HomeAssistant, freezer
) -> None:
    async_mock_service(hass, "homeassistant", "turn_on")
    off = async_mock_service(hass, "homeassistant", "turn_off")
    entry = await _setup(hass, cheap=(0, 1), controlled_state="off")
    subentry_id = next(iter(entry.subentries))
    hass.states.async_set(ENTITY, "on")
    await hass.async_block_till_done()
    await _flush_store(hass, freezer)

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    hass.states.async_set(ENTITY, "unavailable")  # the relay is still restoring
    hass.states.async_set("sensor.prices", "ok", _price_attributes(cheap=(20, 21)))
    off.clear()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.runtime[subentry_id].driven is True  # not voided
    assert not _called_for(off)

    hass.states.async_set(ENTITY, "on")  # it reports: still our run
    await hass.async_block_till_done()
    assert _called_for(off)  # ...so it's switched off at the end of its period


async def test_same_command_is_not_resent_while_in_flight(hass: HomeAssistant, freezer) -> None:
    on = async_mock_service(hass, "homeassistant", "turn_on")
    async_mock_service(hass, "homeassistant", "turn_off")
    started: list = []
    hass.bus.async_listen("load_scheduler_run_started", started.append)
    entry = await _setup(hass, cheap=(0, 1), controlled_state="unavailable", coexist=False)
    coordinator = entry.runtime_data
    assert on == []  # unavailable: nothing sent

    hass.states.async_set(ENTITY, "off")
    await hass.async_block_till_done()
    assert len(on) == 1
    # The relay doesn't follow; every refresh reconciles again.
    for _ in range(3):
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    assert len(on) == 1
    assert len(started) == 1

    freezer.tick(timedelta(seconds=61))  # past the resend interval: retry
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert len(on) == 2
    assert len(started) == 2


async def test_failed_off_keeps_ownership_and_is_retried(hass: HomeAssistant, freezer) -> None:
    # B2: a turn_off that never lands must not disown a coexist run — else the
    # coexist guard stops every retry and the load stays on forever.
    async_mock_service(hass, "homeassistant", "turn_on")
    off = async_mock_service(hass, "homeassistant", "turn_off")
    entry = await _setup(hass, cheap=(0, 1), controlled_state="off")
    subentry_id = next(iter(entry.subentries))
    coordinator = entry.runtime_data
    hass.states.async_set(ENTITY, "on")
    await hass.async_block_till_done()

    hass.states.async_set("sensor.prices", "ok", _price_attributes(cheap=(20, 21)))
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert len([c for c in off if c.data.get("entity_id") == ENTITY]) == 1
    assert coordinator.runtime[subentry_id].driven is True  # held until observed

    freezer.tick(timedelta(seconds=61))
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert len([c for c in off if c.data.get("entity_id") == ENTITY]) == 2  # retried

    hass.states.async_set(ENTITY, "off")  # finally lands: our echo
    await hass.async_block_till_done()
    assert coordinator.runtime[subentry_id].driven is False
    assert coordinator.actuator._override_active(subentry_id) is False
    assert coordinator.foreign_log.get(subentry_id, []) == []


async def test_manual_off_of_our_run_still_disowns(hass: HomeAssistant) -> None:
    async_mock_service(hass, "homeassistant", "turn_on")
    async_mock_service(hass, "homeassistant", "turn_off")
    entry = await _setup(hass, cheap=(0, 1), controlled_state="off")
    subentry_id = next(iter(entry.subentries))
    coordinator = entry.runtime_data
    hass.states.async_set(ENTITY, "on")
    await hass.async_block_till_done()

    hass.states.async_set(ENTITY, "off", context=Context(user_id="u1"))
    await hass.async_block_till_done()

    assert coordinator.runtime[subentry_id].driven is False
    assert coordinator.actuator._override_active(subentry_id) is True


async def test_override_expiry_is_a_scheduled_wake_up(hass: HomeAssistant, freezer) -> None:
    # After a manual on of a normal load, the back-off's end is itself a
    # boundary: precedence is re-evaluated then (and the load switched off).
    async_mock_service(hass, "homeassistant", "turn_on")
    off = async_mock_service(hass, "homeassistant", "turn_off")
    entry = await _setup(hass, cheap=(20, 21), controlled_state="off", coexist=False)
    subentry_id = next(iter(entry.subentries))
    actuator = entry.runtime_data.actuator
    hass.states.async_set(ENTITY, "on", context=Context(user_id="u1"))
    await hass.async_block_till_done()
    until = actuator._override_until[subentry_id]
    assert min(actuator._boundaries_after(dt_util.utcnow())) == until
    assert not _called_for(off)

    freezer.move_to(until + timedelta(seconds=1))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert _called_for(off)
