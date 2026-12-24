# Load Scheduler

[![hacs](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://github.com/hacs/integration)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

A Home Assistant custom integration that schedules flexible electrical loads —
water heater, dishwasher, EV charger, floor heating — into the **cheapest** (and
**greenest**) times, using a day-ahead price forecast and, optionally, a
sell-price + solar-production forecast.

It replaces the usual pile of template sensors, `calendar`-bus automations and
ad-hoc solar-divert automations with **one configurable integration**: a hub
that holds the shared price/solar sources, and one entry per load that you set
up through a guided wizard.

> **Status: beta.** Install as a HACS custom repository (below) — not yet in the
> HACS default store. Backed by an extensive test suite.

## Integration icon

Home Assistant 2026.3+ uses the icon bundled in
`custom_components/load_scheduler/brand/`; no upstream brands submission is
needed for the local icon. The integration's existing minimum Home Assistant
version is unchanged. Earlier supported versions can run the integration
without this artwork. Legacy HACS catalog displays may use different artwork.

The current artwork master is `brands/icon-master.png`. The older
`brands/icon.svg`, `brands/icon.png` and `brands/icon@2x.png` are legacy assets.
See [release notes](CHANGELOG.md).

## Why

15-minute spot pricing makes "run this when it's cheap" surprisingly fiddly:
overnight windows cross midnight, some loads can pause/resume while others need
one contiguous block, and solar changes the calculus entirely (sometimes it's
better to heat at night and *sell* the daytime sun). Doing that in YAML/Jinja is
fragile and untestable. This integration moves the logic into tested Python and
exposes simple knobs.

## Features

- **Two scheduling modes**
  - *Non-sequential* — the N cheapest slots, scattered then merged (e.g. a water
    heater / thermal store that can pause and resume freely).
  - *Sequential* — one or more **contiguous** blocks of a fixed length, with
    support for **multiple non-colliding runs per day** (e.g. a washing machine
    twice) and a minimum separation between them.
- **Runtime *or* energy targets** — schedule by minutes of run time, or by kWh
  to deliver at the load's power draw (EV charging). **Dynamic remaining** shrinks
  the remaining target by how much the load already ran today — measured
  automatically from the feedback element since local midnight (no extra sensor;
  if the feedback sensor is unavailable at refresh time it falls back to the
  controlled entity so a dead sensor doesn't zero the measurement), or from an
  explicit "delivered today" sensor if you prefer. So a load that
  already ran enough — e.g. on solar, or via a manual/comfort run — is scheduled
  for less or skipped.
- **Informational mode** — compute and display the cheapest time without
  actuating anything (e.g. a non-connected dishwasher you start by hand). When
  the cycle no longer fits before the deadline, it shows the next window.
- **Steady plans** — the current plan stays unless another one saves about two
  cents, so start times don't jump between nearly equal options. Emergency heat,
  deadlines and price limits always come first.
- **Solar arbitration** — value each slot at its *effective cost*: the buy price
  when importing, or the foregone **sell** price when running on predicted solar
  excess; allocate predicted excess across competing loads by priority; and
  divert live surplus in real time.
- **Minimum-service guarantee** — a per-load floor (minimum daily delivery / max
  time without running) that overrides the price cap so a load never starves
  (the tank never runs cold; a wet-room floor still dries out).
- **Multi-day horizon & forecast deferral** — give a load an N-hour horizon
  instead of a daily window and it can defer an expensive day to a cheaper next
  day once tomorrow's real prices are known. Beyond that real horizon, an
  optional **predictor price-forecast sensor** (e.g. a wind + temperature +
  solar estimate of the day after tomorrow) lets it bet that the *following*
  24 h will be cheaper — applied with a confidence margin so it only defers when
  the forecast clearly wins, and always bounded by the minimum-service floor.
- **Absolute price cap/floor**, **min-run / min-off** dwell, **manual boost**
  (a toggle — press again to cancel), and a **temporary disable** switch.
- **Keep-on buy-price threshold** — optionally keep an enabled load on whenever
  the current buy price is at or below a per-load €/kWh threshold, regardless of
  its schedule, window, or target. The thermostat remains in charge; above the
  threshold or when the current price is unavailable, normal scheduling applies.
  Manual overrides are respected.
- **Coexist (top-up) mode** — a load can run *alongside* your existing control:
  the scheduler only ever switches it **on** (cheap hours / solar / safety floor)
  and only switches **off** runs it started itself, never an external one. It
  observes and credits manual/automation runs as delivered. Lets you add
  cheap/green energy on top of (e.g.) floor-heating comfort automations without
  the two fighting. The `running` sensor reflects the real switch state.
- **Restart-safe** — the plan and actuation state survive Home Assistant
  restarts; on boot the integration reconciles each load to the state it *should*
  be in (so a load whose run ended during downtime is correctly switched off).
- **DST-correct** for 23h/25h days.
- **Predictor-friendly** — the target is a writable `number` entity, so an
  external model can push a predicted value; per-run events and the optional
  "delivered today" sensor give it signals to learn from.
- **Bundled dashboard cards** show the plan, the decision behind the relay
  request, its expiry when known, and any command awaiting confirmation.
  The [compact card](docs/card.md) shows full-width names, a price and
  source breakdown per run, and an expandable activity log. It flags brief
  relay stops and separates heating, powered idle and missing readings.
- **Backs up with Home Assistant** — all config + state lives in the config
  entry and `.storage/`.

## Installation

### HACS (custom repository)

1. HACS → ⋮ → *Custom repositories* → add `https://github.com/machadolucas/ha-load-scheduler`, category **Integration**.
2. Install **Load Scheduler**, then restart Home Assistant.
3. *Settings → Devices & Services → Add Integration → Load Scheduler.*

### Manual

Copy `custom_components/load_scheduler` into your Home Assistant
`config/custom_components/` directory and restart.

## Configuration

1. **Add the hub** and select your **buy-price forecast** sensor (optionally a
   sell-price and a solar-production forecast).
2. **Add a load** (from the integration's page) and follow the wizard: mode,
   target, search window/deadline, optional actuation target, solar options,
   minimum-service, failsafe, and optional keep-on buy-price threshold.

Each load exposes a `binary_sensor` (running), a merged `schedule` sensor (next
start + the upcoming periods), a `number` (target), an `enabled` switch and a
`boost` button; the hub exposes one shared `calendar`.

## Scheduled boost

Tap **Boost** for immediate power. Tap the **clock** beside it to preview and
schedule a one-off addition to a flexible load. Pick extra minutes or a linked
tank's desired charge at a deadline. See [the controls](docs/card.md#scheduled-boost)
for details. The normal target stays unchanged.

An automation can preview an extra hour in the next 12 hours:

```yaml
action: load_scheduler.schedule_boost
target:
  entity_id: sensor.heater_schedule
data:
  minutes: 60
  within_hours: 12
  preview: true
response_variable: estimate
```

Omit `preview` to schedule. Substitute `charge_pct: 90` for `minutes` to use
the stored-heat model. Supply exactly one goal. Choose `within_hours` (default
24) or `deadline` (ISO timestamp with offset) up to 72 hours ahead. A repeated
minutes request adds to the active goal at its original deadline. Use
`replace: true` to change the deadline or goal type. The price cap applies
unless you set `override_cap: true` for this request. The actions
`load_scheduler.adjust_scheduled_boost` (signed `minutes`) and
`load_scheduler.cancel_scheduled_boost` leave the immediate boost intact.
Responses contain `scheduled_boost` keyed by load subentry ID. Each value
matches the schedule sensor's attribute, or is null after cancellation.

## Scheduling and troubleshooting

- Enter a runtime target in minutes or an energy target in kWh. For example,
  15 kWh at 10 kW takes 90 minutes. Reconfiguring a load displays its current
  target, including changes made through its number entity. Existing stored
  minutes keep their meaning on upgrade.
- Sequential scheduling fits as many requested cycles as possible while
  respecting separation and the daily minimum, then minimizes cost.
  **Allow sequential starts within a price slot** is off by default. Enable it
  to also consider cycles ending on a tariff or window boundary.
- Each relay can have one controlling load across all hubs. Informational
  loads can share it. Stop a running load and wait for confirmation before
  reassigning or removing it. Home Assistant Repairs flags existing conflicts
  and removals where the previous relay could not be confirmed off.
- The diagnostic card reports how today's runtime was measured. A provisional
  estimate can include relay time while feedback was missing. The hub's
  optional decision history keeps up to 20 changes per load in memory
  until reload or restart. Download integration diagnostics to see them.
- A repair notice tells you when a tank forecast can't be used, and why. The load
  then follows its fallback target per day.

## Planned

- HACS default-store submission (brands entry + screenshots).

See [`CLAUDE.md`](CLAUDE.md) and [`docs/`](docs/) for architecture and design
notes.

## Development

Pure rationale and solar parsing tests import the real source through an
isolated test namespace, leaving the integration initializer to the HA suite.
Configuration-model tests live in `tests/ha/` because their constants import
HA’s `Platform` enum. All are included in the complete suite.

The `uv.lock` environment is for development and tests only: Python 3.14.10 and
Home Assistant 2026.12.3, selected by an explicit uv override because the test
plugin (pytest-homeassistant-custom-component 0.13.375) pins an older release.
The oldest supported release is in `hacs.json`, and CI tests it too. Root conftest
loads Home Assistant and the plugin only when both are installed; otherwise pure
tests remain runnable with pytest alone. The compatibility shim for the plugin's
removed logger helper raises if called.

```bash
uv sync --locked
uv run pytest            # run the test suite
uv run ruff check . && uv run ruff format --check . && uv run mypy
tools/test_core.sh 2026.11.0   # any other release, or "latest"
```

The scheduling engine ([`engine.py`](custom_components/load_scheduler/engine.py))
has **no Home Assistant dependency** and is tested in isolation.

## License

MIT © Lucas Machado


## Per-load switching cost

In **Settings → Devices & services → Load Scheduler**, reconfigure each
scattered load and set **Switching cost per start** in euros. Enter 0 to
disable grouping. Blank defaults to zero for ordinary loads and €0.05 for
stored heat planning. A positive load power and no minimum on/off times
are required. The setting accepts increments of €0.001.

For example, at €0.05 an extra start needs to save more than five cents
for the same scheduled runtime. The planner values electricity at the
effective price including solar. The preference is excluded from reported
energy cost. The daily minimum, price cap, temperature protection, manual
overrides and solar diversion still apply. The actual relay may switch
more often than the scheduled periods suggest.

## Stored heat planning (optional)

In **Settings → Devices & services → Load Scheduler**, reconfigure the load.
Select the tank charge sensor from Load Need Predictor v0.17.0 or a compatible
provider, then enable **Use stored energy to plan heating**. Use a scattered
load with a relay and positive kW draw, without coexistence, start/deadline
limits or minimum on/off times. Previous trial links stay disabled until
explicitly enabled. The old comparison and its recorder attributes are retired.

| Setting | Default | Effect |
|---|---|---|
| Emergency | 20% | Start at or below this estimate even without tariffs |
| Comfort | 30% | Strongly penalize projected deficits |
| Preferred full charge | 100% | Allow cheap preheating up to this level |
| Tank energy steps per quarter-hour | 8 | Distinguish nearby charge levels while comparing plans. Range 2–16, previously 2 |
| Calibration | 7 days | Plan for a thermostat trip by this age of the last real anchor |
| Horizon | 72 h | Use the available forecast up to this limit |
| Planning cost per extra run | €0.05 | Discourage switching for small savings |
| Predictor shower settings | 2 × 90 L at 40°C, 35% left | Set the preferred reserve in the predictor's load form |

The percentage and bar on the tile show estimated charge now. **Next**
shows the next planned start and **Until** shows a current run's end.
**Today** is measured runtime since local midnight. The preferred target
covers expected shower use plus the desired remainder.
**Why?** shows one plan, forecast quality, estimated charge, buy prices and
heating periods. The buffer is a preference. Expensive hours can temporarily
leave less than the desired number of showers. Charge estimates cannot
guarantee water temperature. The tank thermostat may stop drawing early.

Routine updates let the relay finish a selected quarter. When a tank above
its preferred reserve has room for less than 15 minutes of rated heat, the
planner can move remaining minimum service to later priced slots before
midnight. This avoids repeated starts against an idle thermostat. Actual
feedback still determines how many minutes have been delivered.

The planner uses the current tank balance and expected losses. It counts
delivered minutes against the daily minimum only. The runtime target remains
available for fallback. Emergency, comfort, calibration and minimum service
can override the price cap. Normal manual holds, boosts and relay protections
still apply. If the tank data are stale, missing, mismatched or the household
is away without a known return, ordinary scheduling resumes. With no prices,
the existing outage failsafe applies and emergency recovery can start now.

### Adjust forecast confidence

Open **Settings → Devices & services → Load Scheduler → Reconfigure** on
the hub. These settings apply across loads. Change **Tank · energy steps
per quarter-hour** on the individual load. A higher precision takes more
CPU and leaves switching intervals unchanged.

* **Forecast risk weight** is optional. At 50%, a forecast of 9 c/kWh
  with an upper estimate (P90) of 13 c/kWh costs 11 c/kWh in the planner.
  **Forecast confidence margin** caps the premium. Clear the weight for a
  fixed margin. Missing or invalid P10/P90 values use the fixed margin.
  Stale feeds are excluded. Published prices are untouched.
* **Solar forecast for tomorrow** and **Measured solar production today**
  take daily energy sensors in Wh or kWh for the same array. The latter must
  reset daily. The scheduler compares the latest afternoon or evening
  forecast for each completed day with that day's output. It scales forecast
  power by the ratio of totals, capped at 100%, before subtracting household
  consumption. Live export control stays independent.
* **Solar comparison period** defaults to five completed local days.
  Set 2–14 days to trade faster response for smoother estimates. The fit
  refreshes at setup and 03:30 local time. At least two matched days and
  0.5 kWh of forecast energy are needed. Otherwise the forecast passes
  through unchanged. Clear either sensor to disable learning.
  Download hub diagnostics and inspect `planning` for the applied factor,
  matched totals and range of price premiums.

The version 2 `reserve_forecast` attribute includes offset-aware `generated_at`,
`target_entity`, `capacity_kwh`, `charge_pct`, `floor_pct`, `showers`, `shower_kwh`,
`anchor_age_hours`, `quality` (normal or degraded), `away`, nullable `occupied_at`
and a `losses` series of cumulative kWh by offset-aware timestamps starting
at zero. Snapshots expire after five minutes. The target number reports
`reserve_mode: unified` when the planner owns recovery.
