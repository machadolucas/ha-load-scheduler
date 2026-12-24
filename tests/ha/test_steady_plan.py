"""What the outside sees while the hub replans every few minutes."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
from hub import Hub, set_prices, set_up
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.load_scheduler import reserve
from custom_components.load_scheduler.const import DOMAIN, ISSUE_RESERVE_UNUSABLE

NOW = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
HOUR = timedelta(hours=1)


@pytest.fixture(autouse=True)
def clock(freezer):
    freezer.move_to(NOW)
    return freezer


async def _replans(hub: Hub, clock, minutes: int, *, step: float = 5) -> None:
    """Let time pass with a replan every ``step`` minutes; the relay does as it is told."""
    for _ in range(round(minutes / step)):
        clock.tick(timedelta(minutes=step))
        async_fire_time_changed(hub.hass)
        await hub.hass.async_block_till_done()
        await hub.replan()
        _obey(hub)
        await hub.hass.async_block_till_done()


def _obey(hub: Hub) -> None:
    while hub.on or hub.off:
        for calls, state in ((hub.on, "on"), (hub.off, "off")):
            if calls:
                calls.clear()
                hub.hass.states.async_set("switch.heater", state)
    if hub.hass.states.get("sensor.power"):
        _sample_power(hub)


def _sample_power(hub: Hub) -> None:
    """A real power sensor never reads the same twice while the element draws."""
    watts = 0.0
    if hub.hass.states.get("switch.heater").state == "on":
        watts = 3000 + dt_util.utcnow().minute / 10
    hub.hass.states.async_set("sensor.power", str(watts), {"unit_of_measurement": "W"})


# ── the start of a run ───────────────────────────────────────────────────────


async def test_the_next_run_keeps_its_start_while_it_runs(hass: HomeAssistant, clock) -> None:
    """The state was stamped with the current time at every replan."""
    set_prices(hass, NOW, [0.2, 0.1, 0.1, 0.2] + [0.3] * 16 + [0.1] + [0.3] * 3)
    hub = await set_up(hass, {"target_minutes": 90})
    start = NOW + HOUR
    assert hub.next_start == start
    running = hub.entity("binary_sensor", "running")
    calendar = er.async_get(hass).async_get_entity_id(
        "calendar", DOMAIN, f"{hub.entry.entry_id}_calendar"
    )

    await _replans(hub, clock, 65)
    for _ in range(12):
        await _replans(hub, clock, 5)
        assert hub.next_start == start
        first = hub.schedule.attributes["periods"][0]
        assert datetime.fromisoformat(first["start"]) == start
        assert hub.schedule.attributes["running"] is True
        assert hass.states.get(running).attributes["next_start"] is None
        shown = hass.states.get(calendar).attributes["start_time"]
        local = dt_util.parse_datetime(shown).replace(tzinfo=dt_util.get_default_time_zone())
        assert local == start
        assert hub.coordinator.data[hub.sid].periods[0].start >= start  # the plan itself is cut

    # The cost stays what the rest of the run will cost, not the whole run.
    left = hub.coordinator.data[hub.sid].periods[0]
    assert left.minutes < 60
    assert hub.schedule.attributes["periods"][0]["est_cost"] == left.estimated_cost(3.0)


async def test_after_the_run_the_state_is_the_following_one(hass: HomeAssistant, clock) -> None:
    set_prices(hass, NOW, [0.1, 0.3, 0.3, 0.3] + [0.1] + [0.3] * 19)
    hass.states.async_set("sensor.done", "0", {"unit_of_measurement": "min"})
    hub = await set_up(hass, {"target_minutes": 120, "delivered_entity": "sensor.done"})
    _obey(hub)
    await _replans(hub, clock, 30)
    assert hub.next_start == NOW

    hass.states.async_set("sensor.done", "60", {"unit_of_measurement": "min"})
    await _replans(hub, clock, 35)

    assert hub.next_start == NOW + 4 * HOUR


# ── a measurement that stands still ──────────────────────────────────────────


async def _on_minutes(hub: Hub, clock, minutes: int) -> float:
    """How long the relay is on while ``minutes`` pass."""
    on = 0.0
    for _ in range(minutes // 5):
        on += 5 * (hub.hass.states.get("switch.heater").state == "on")
        await _replans(hub, clock, 5)
    return on


@pytest.mark.parametrize("feedback", [None, "sensor.power"])
async def test_a_silent_database_does_not_keep_the_load_running(
    hass: HomeAssistant, clock, feedback
) -> None:
    """Half of the hour is measured, then nothing: every replan owed 30 more minutes."""
    set_prices(hass, NOW, [0.1] * 24)
    hass.states.async_set("sensor.power", "0", {"unit_of_measurement": "W"})
    load = {"feedback_entity": feedback, "feedback_idle_w": 50} if feedback else {}
    hub = await set_up(hass, load)
    _obey(hub)
    answers = [({hub.sid: (30.0, "relay", False)}, {})]

    async def read(name, _read, use):
        if name != "delivery" or not answers:
            raise TimeoutError
        use(answers.pop())

    with patch.object(hub.coordinator, "_async_read_recorder", read):
        clock.tick(timedelta(minutes=30))
        await hub.replan()
        assert hub.schedule.attributes["remaining_minutes"] == 30.0
        assert 30 <= await _on_minutes(hub, clock, 240) <= 45
        assert hub.schedule.attributes["delivery_source"] == "last_known"

        # A new day starts from zero, and counts on in the same way.
        clock.move_to(datetime(2026, 1, 16, 8, 5, tzinfo=UTC))  # midnight in the test's zone
        set_prices(hass, clock.time_to_freeze.replace(minute=0, tzinfo=UTC), [0.1] * 24)
        await hub.replan()
        assert hub.schedule.attributes["delivered_minutes"] == 0.0
        _obey(hub)
        assert 60 <= await _on_minutes(hub, clock, 240) <= 75


async def test_a_late_answer_does_not_forget_the_run_since(hass: HomeAssistant, clock) -> None:
    """Asked before the run and answered after it: the answer doesn't know of the run."""
    set_prices(hass, NOW, [0.1] * 24)
    hub = await set_up(hass)
    questions = []

    async def read(_name, _read, use):
        questions.append(use)
        raise TimeoutError

    with patch.object(hub.coordinator, "_async_read_recorder", read):
        clock.tick(timedelta(minutes=5))
        hub.on.clear()  # the relay hasn't followed yet
        await hub.replan()
        _obey(hub)
        await _replans(hub, clock, 30)
        assert hub.schedule.attributes["delivered_minutes"] == 30.0

        questions[0](({hub.sid: (7.0, "relay", False)}, {}))
        await hub.replan()
        assert hub.schedule.attributes["delivered_minutes"] == 37.0

        clock.move_to(datetime(2026, 1, 16, 8, 5, tzinfo=UTC))  # midnight in the test's zone
        await hub.replan()
        questions[-2](({hub.sid: (50.0, "relay", False)}, {}))  # about yesterday
        await hub.replan()
        assert hub.schedule.attributes["delivered_minutes"] < 50.0


async def test_a_lost_delivered_sensor_does_not_keep_the_load_running(
    hass: HomeAssistant, clock
) -> None:
    set_prices(hass, NOW, [0.1] * 24)
    hass.states.async_set("sensor.done", "30", {"unit_of_measurement": "min"})
    hub = await set_up(hass, {"delivered_entity": "sensor.done"})
    _obey(hub)
    await hub.replan()
    assert hub.schedule.attributes["remaining_minutes"] == 30.0

    hass.states.async_set("sensor.done", "unavailable")
    assert 30 <= await _on_minutes(hub, clock, 240) <= 45

    # Still lost on the next day, which starts from zero.
    clock.move_to(datetime(2026, 1, 16, 8, 5, tzinfo=UTC))
    set_prices(hass, clock.time_to_freeze.replace(minute=0, tzinfo=UTC), [0.1] * 24)
    await hub.replan()
    assert hub.schedule.attributes["delivered_minutes"] == 0.0

    hass.states.async_set("sensor.done", "59", {"unit_of_measurement": "min"})
    await hub.replan()
    assert hub.schedule.attributes["delivered_minutes"] == 59.0


# ── near-equal plans ─────────────────────────────────────────────────────────


async def test_the_start_stays_while_two_options_are_nearly_equal(
    hass: HomeAssistant, clock
) -> None:
    hub_prices = [0.3] * 4 + [0.100] + [0.3] * 3 + [0.101] + [0.3] * 15
    set_prices(hass, NOW, hub_prices)
    hub = await set_up(hass)
    assert hub.next_start == NOW + 4 * HOUR

    hub_prices[4], hub_prices[8] = 0.102, 0.100  # 0.6 cents for the hour
    set_prices(hass, NOW, hub_prices)
    await hub.replan()
    assert hub.next_start == NOW + 4 * HOUR

    hub_prices[8] = 0.090  # 3.6 cents
    set_prices(hass, NOW, hub_prices)
    await hub.replan()
    assert hub.next_start == NOW + 8 * HOUR


TANK = {"reserve_entity": "sensor.tank", "reserve_active": True, "horizon_hours": 24}


def _tank(hub: Hub, clock, charge: float = 80.0, **changes) -> None:
    now = clock.time_to_freeze.replace(tzinfo=UTC)
    data = {
        "version": 2,
        "generated_at": now.isoformat(),
        "target_entity": hub.entity("number", "target"),
        "capacity_kwh": 22,
        "floor_pct": 20,
        "charge_pct": charge,
        "quality": "normal",
        "showers": 1,
        "shower_kwh": 2.9,
        "anchor_age_hours": 20,
        "away": False,
        "occupied_at": None,
        "losses": [
            {"by": now.isoformat(), "kwh": 0},
            {"by": (now + 72 * HOUR).isoformat(), "kwh": 21.0},
        ],
        **changes,
    }
    hub.hass.states.async_set("sensor.tank", str(charge), {"reserve_forecast": data})


async def test_cancelling_a_boost_does_not_leave_the_tank_heating(
    hass: HomeAssistant, clock
) -> None:
    """The tank's plan includes a boost. Keeping that plan would carry on with it."""
    set_prices(hass, NOW, [0.101] * 6 + [0.100] * 18)
    hub = await set_up(hass, TANK)
    _tank(hub, clock)
    await hub.replan()
    assert hub.next_start != NOW

    await hub.coordinator.async_boost(hub.sid, 120)
    await hass.async_block_till_done()
    _obey(hub)
    await hass.async_block_till_done()
    assert hass.states.get("switch.heater").state == "on"
    clock.tick(timedelta(minutes=20))
    _tank(hub, clock, 84.0)

    await hub.coordinator.async_cancel_boost(hub.sid)
    await hass.async_block_till_done()
    clock.tick(timedelta(minutes=15))
    _tank(hub, clock, 84.0)
    await hub.replan()

    assert hub.schedule.attributes["running"] is False
    assert hub.off or hass.states.get("switch.heater").state == "off"


async def test_a_boost_cancelled_while_it_is_being_planned_is_not_kept(
    hass: HomeAssistant, clock
) -> None:
    """The pass that planned the boost ends after the cancel, and knew nothing of it."""
    set_prices(hass, NOW, [0.101] * 6 + [0.100] * 18)
    hub = await set_up(hass, TANK)
    _tank(hub, clock, 40.0)
    await hub.replan()
    assert hub.next_start == NOW + 6 * HOUR
    evaluate = reserve.evaluate

    def cancelled_meanwhile(*args, **kwargs):
        result = evaluate(*args, **kwargs)
        hub.coordinator.runtime[hub.sid].boost_until = None
        return result

    with patch.object(reserve, "evaluate", cancelled_meanwhile):
        await hub.coordinator.async_boost(hub.sid, 120)
        await hass.async_block_till_done()
    assert hub.next_start == NOW
    await hub.replan()

    assert hub.next_start == NOW + 6 * HOUR


# ── a tank forecast that can't be used ───────────────────────────────────────


def _issue(hass: HomeAssistant, hub: Hub) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(DOMAIN, f"{ISSUE_RESERVE_UNUSABLE}_{hub.sid}")


@pytest.mark.parametrize(
    ("break_it", "reason"),
    [
        (lambda hub, clock: hub.hass.states.async_set("sensor.tank", "unavailable"), "unavailable"),
        (lambda hub, clock: hub.hass.states.async_set("sensor.tank", "80"), "no tank forecast"),
        (lambda hub, clock: _tank(hub, clock, version=3), "version 3"),
        (lambda hub, clock: _tank(hub, clock, target_entity="number.x"), "made for number.x"),
        (lambda hub, clock: _tank(hub, clock, quality="lost"), "not reliable (lost)"),
        (lambda hub, clock: _tank(hub, clock, capacity_kwh=0), "invalid values"),
        (lambda hub, clock: None, "minutes old"),
    ],
)
async def test_an_unusable_tank_forecast_raises_a_repair_with_the_reason(
    hass: HomeAssistant, clock, break_it, reason
) -> None:
    set_prices(hass, NOW, [0.1] * 24)
    hub = await set_up(hass, TANK)
    _tank(hub, clock)
    await hub.replan()
    assert _issue(hass, hub) is None
    assert "problem" not in hub.schedule.attributes["reserve"]

    clock.tick(timedelta(minutes=6))
    break_it(hub, clock)
    await hub.replan()
    assert reason in hub.schedule.attributes["reserve"]["problem"]
    assert _issue(hass, hub) is None  # it may just be restarting

    if reason != "minutes old":
        clock.tick(timedelta(minutes=16))
        if reason not in ("unavailable", "no tank forecast"):
            break_it(hub, clock)
    else:
        clock.tick(timedelta(minutes=16))
    await hub.replan()
    issue = _issue(hass, hub)
    assert issue is not None
    assert reason in issue.translation_placeholders["problem"]

    _tank(hub, clock)
    await hub.replan()
    assert _issue(hass, hub) is None


@pytest.mark.parametrize("remove_hub", [False, True])
async def test_the_repair_goes_with_its_load(hass: HomeAssistant, clock, remove_hub) -> None:
    set_prices(hass, NOW, [0.1] * 24)
    hub = await set_up(hass, TANK)
    for _ in range(2):
        clock.tick(timedelta(minutes=16))
        await hub.replan()
    assert _issue(hass, hub) is not None

    if remove_hub:
        assert await hass.config_entries.async_remove(hub.entry.entry_id)
    else:
        assert hass.config_entries.async_remove_subentry(hub.entry, hub.sid)
    await hass.async_block_till_done()

    assert _issue(hass, hub) is None


@pytest.mark.parametrize("away", [False, True])
async def test_a_switched_off_or_empty_house_is_no_problem(
    hass: HomeAssistant, clock, away
) -> None:
    set_prices(hass, NOW, [0.1] * 24)
    hub = await set_up(hass, {**TANK, "reserve_active": away})
    for _ in range(4):
        _tank(hub, clock, away=away)
        await hub.replan()
        clock.tick(timedelta(minutes=10))
    assert _issue(hass, hub) is None


# ── rows in the database ─────────────────────────────────────────────────────


async def test_replans_without_news_write_nothing(hass: HomeAssistant, clock) -> None:
    """2,000 rows a day and load, almost all of them for a moved "now"."""
    set_prices(hass, NOW, [0.3] * 12 + [0.1] + [0.3] * 11)
    hub = await set_up(hass, {"horizon_hours": 24})
    writes = []
    async_track_state_change_event(hass, [hub.schedule.entity_id], writes.append)

    await _replans(hub, clock, 120, step=1)

    assert len(writes) <= 2 * 4  # one for the price of every quarter


async def test_a_run_reports_its_progress_every_five_minutes(hass: HomeAssistant, clock) -> None:
    set_prices(hass, NOW, [0.1] * 2 + [0.3] * 22)
    hub = await set_up(hass, {"target_minutes": 120})
    _obey(hub)
    await hass.async_block_till_done()
    writes = []
    async_track_state_change_event(hass, [hub.schedule.entity_id], writes.append)

    await _replans(hub, clock, 60, step=1)

    assert 8 <= len(writes) <= 18  # was 64
    age = dt_util.utcnow() - hub.schedule.last_updated
    assert age <= timedelta(minutes=5)


async def test_a_scheduled_boost_counts_down_without_a_row_each_time(
    hass: HomeAssistant, clock
) -> None:
    set_prices(hass, NOW, [0.1] * 3 + [0.3] * 21)
    hub = await set_up(hass, {"target_minutes": 0})
    await hass.services.async_call(
        DOMAIN,
        "schedule_boost",
        {"entity_id": hub.schedule.entity_id, "minutes": 120, "within_hours": 12},
        blocking=True,
    )
    _obey(hub)
    await hass.async_block_till_done()
    assert hub.schedule.attributes["scheduled_boost"]["status"] == "scheduled"
    writes = []
    async_track_state_change_event(hass, [hub.schedule.entity_id], writes.append)

    await _replans(hub, clock, 60, step=1)

    assert len(writes) <= 18
    assert hub.schedule.attributes["scheduled_boost"]["status"] == "scheduled"


async def test_real_news_is_written_at_once(hass: HomeAssistant, clock) -> None:
    set_prices(hass, NOW, [0.3] * 12 + [0.1] + [0.3] * 11)
    hub = await set_up(hass)
    await _replans(hub, clock, 2, step=1)

    await hub.coordinator.async_set_target(hub.sid, 120)
    await hass.async_block_till_done()
    assert hub.schedule.attributes["target_minutes"] == 120
    clock.tick(timedelta(seconds=20))
    set_prices(hass, NOW, [0.3] * 6 + [0.05] * 2 + [0.3] * 16)
    await hub.replan()
    assert hub.next_start == NOW + 6 * HOUR


async def test_a_failed_replan_does_not_leave_the_sensor_unavailable(
    hass: HomeAssistant, clock
) -> None:
    set_prices(hass, NOW, [0.3] * 12 + [0.1] + [0.3] * 11)
    hub = await set_up(hass)
    plan = hub.coordinator._async_update_data
    with patch.object(hub.coordinator, "_async_update_data", side_effect=UpdateFailed("no")):
        await hub.replan()
    assert hub.schedule.state == "unavailable"

    clock.tick(timedelta(seconds=30))
    assert hub.coordinator._async_update_data == plan
    await hub.replan()
    assert hub.next_start == NOW + 12 * HOUR


async def test_the_sensor_comes_back_after_a_cancelled_replan(hass: HomeAssistant, clock) -> None:
    """Core then calls the entities unavailable without telling them."""
    set_prices(hass, NOW, [0.3] * 12 + [0.1] + [0.3] * 11)
    hub = await set_up(hass)
    hub.coordinator.last_update_success = False
    hass.states.async_set("switch.heater", "unavailable")
    await hass.async_block_till_done()
    assert hub.schedule.state == "unavailable"
    hass.states.async_set("switch.heater", "off")
    await hass.async_block_till_done()

    clock.tick(timedelta(seconds=30))
    await hub.replan()

    assert hub.next_start == NOW + 12 * HOUR


async def test_the_window_shows_only_fixed_times(hass: HomeAssistant, clock) -> None:
    set_prices(hass, NOW, [0.1] * 24)
    hub = await set_up(hass, {"horizon_hours": 24})
    rationale = hub.schedule.attributes["rationale"]
    assert (rationale["window_start"], rationale["window_end"]) == (None, None)

    hass.config_entries.async_update_subentry(
        hub.entry,
        hub.entry.subentries[hub.sid],
        data={**hub.entry.subentries[hub.sid].data, "horizon_hours": 0, "deadline": "20:00:00"},
    )
    await hass.async_block_till_done()
    rationale = hub.schedule.attributes["rationale"]
    assert rationale["window_start"] is None
    assert "T20:00:00" in rationale["window_end"]


# ── renaming ─────────────────────────────────────────────────────────────────


async def test_every_entity_is_renamed_in_place(hass: HomeAssistant, clock) -> None:
    """Core stops removing and re-adding renamed entities in 2027.11."""
    set_prices(hass, NOW, [0.3] * 2 + [0.1] + [0.3] * 21)
    hub = await set_up(hass)
    registry = er.async_get(hass)
    with patch.object(
        Entity, "_async_readd_on_entity_id_change", AsyncMock(), create=True
    ) as added_again:
        for known in er.async_entries_for_config_entry(registry, hub.entry.entry_id):
            registry.async_update_entity(
                known.entity_id, new_entity_id=f"{known.entity_id}_renamed"
            )
        await hass.async_block_till_done()
    assert not added_again.called

    # The timers and listeners go on under the new name.
    await _replans(hub, clock, 125)
    assert hub.schedule.entity_id.endswith("_renamed")
    assert hub.schedule.attributes["running"] is True
    assert hass.states.get(hub.entity("binary_sensor", "running")).state == "on"
