# Dashboard cards

Load Scheduler bundles two Lovelace cards (in one JS file): a compact
**upcoming-runs** card and a **diagnostic** card. The integration registers them
as a frontend resource automatically on setup (no manual resource entry needed),
so after a restart you can add either from the card picker. Both are configurable
from the dashboard UI (a visual editor) as well as YAML, and both auto-discover
the integration's `…_schedule` sensors when you omit `entities`.

## Compact card (`custom:load-scheduler-card`)

Each tile gives the load name the full width. **Target** and **Today**
sit side by side, with a separate power button. A tank sensor adds its
percentage beside the name and a thin gauge at the bottom. Informational
loads show the next suggested start and a countdown. A plain switch shows
its time on while running.

The button reflects the observed relay and feedback. Orange means heating,
pale yellow means powered but idle, green means on without a heating reading,
and an unfilled circle means off. A dashed circle marks an unknown relay and
cannot be switched. Routine idle text stays in the details. Overrides, active
runs, pending commands and relay problems stay visible on the tile.

Tap the tile to open its shared detail panel. Tap the title for Home Assistant's
more-info dialog, or the percentage or gauge for the tank sensor.

- **Why?** reveals the requested and observed relay states, what the planner
  decided, the published buy price and the modeled effective price after
  solar allocation. It also shows any optional price cap, daily minimum still
  needed and temperature protection. An active protection rule or relay
  mismatch remains visible with this section closed.
- **Planned runs** labels an active start **Now** and separates scheduled
  time into **Today**, **Tomorrow** and **Later**. Each day starts at
  midnight in Home Assistant's time zone. A run crossing midnight appears
  once, with its minutes divided between the days. Tap it for its grid, solar or mixed
  source, average effective price and estimated cost at the configured draw.
  An unknown rate or draw leaves the corresponding estimate unavailable.
  A genuine zero or negative price is shown as such.
- **!** beside the target means there is too little time left before
  midnight even with continuous heating. The detail panel shows the
  shortfall, prioritizing the daily minimum. Mixed measurements give an
  estimate. Missing or stale runtime suppresses the warning. Cheaper
  bookings tomorrow alone never trigger it. For a daily runtime goal,
  set the load's deadline to **00:00**. With no deadline the default
  window rolls forward 24 hours, while the daily count resets at midnight.
- **Last 24h** summarizes recorder activity. Open the log for timestamps
  down to seconds. A marker flags an observed relay-off interval of at most
  60 seconds between two powered intervals. Thermostat cycling and missing
  history do not count as relay stops. The log cannot detect a transition
  that Home Assistant did not record.
- **Boost** includes the duration on the button. The panel stays open while
  inspecting an explanation, a period or history, and while adjusting a boost.
  Once finished, the normal 60-second collapse timer resumes.

### Boost controls

- **Boost** runs the load for the duration shown on the button, overriding
  the price plan and the enable switch.
- While running, the card shows **⚡ Boosting · 2h15 left**, **Boost ends at
  19:45**, and three touch-sized buttons: **−1h**, **+1h**, and **Stop boost**.
  Each adjustment moves the existing end time by exactly one hour; it does not
  restart the boost or change its configured starting duration. Quick repeated
  taps preview the result immediately and are applied in order.
- **−1h** is disabled during the final hour. **+1h** is disabled if a full
  extra hour would exceed 24 hours remaining. Disabled controls explain why.
- **Stop boost** cancels the override and explicitly stops the run, using the
  same ownership safeguards and backoff as the load's own Boost button. It
  discards queued adjustments; an adjustment already being applied finishes
  before the stop. A stale Stop click can never start a new boost.

The card shows **Updating…** while applying changes and an inline error if a
request fails. Unsent adjustments are discarded on failure or disconnection;
uncertain changes are never retried automatically. The end time is for the
boost override: ordinary scheduling or a safety rule can still require the
load after that time.

The duration comes from `boost_minutes` — per entity, falling back to the
card-wide value, falling back to what the integration itself would pick (the
load's target runtime, or 60 minutes when that is zero). Loads with nothing to
control (informational) get no boost button.

If an entity sets `tank_charge` (below), a thin progress bar appears at the
bottom of the tile:

- continuous red→green fill — saturated red when low, muted green when full;
- a soft, faded leading edge, since the value is an estimate rather than a
  measurement;
- a subtle shimmer while the load's schedule sensor reports `heating: true`;
- the integer percentage, printed beside the load name.

Clicking the bar opens the **`tank_charge`** sensor's more-info dialog (not the
tile's own). The tooltip shows estimated showers left, plus a calibrating note
when the sensor reports `calibrated: false`.

### Scheduled boost

Open a load and tap the clock beside **Boost**. Select **Extra runtime**
(15 minutes to 24 hours in quarter-hour increments) or **Tank charge** when
a linked tank forecast is available. Choose the end of the next run, 12 or
24 hours from now, or a date and time in Home Assistant's time zone.
**Preview** shows the extra intervals, estimated change in cost over the
plan, projected charge when available and any shortfall. **Schedule boost**
confirms the request. An active clock also appears on the collapsed tile.

The dialog lets you add time, adjust by 15 minutes, replace a goal or
cancel it. The clock applies to controlled non-sequential loads without
minimum run or off times. A disabled load pauses its request while the
deadline keeps running. The last result stays available until replaced or
cleared. Planned periods containing additional time carry a plus mark.

## Usage

Add a Manual card (or the card picker → "Load Scheduler Card"):

```yaml
type: custom:load-scheduler-card
title: Loads          # optional
boost_minutes: 60     # optional, default duration of the card's boost pill
history_hours: 24     # optional, span of the activity timeline (default 24, max 168)
entities:
  - entity: sensor.water_heater_schedule
    name: Water heater              # optional, overrides the friendly name
    tank_charge: sensor.lvv_water_heater_tank_charge   # optional
    boost_minutes: 90               # optional, overrides the card-wide value
  - sensor.dishwasher_schedule
```

`entities` are the per-load **`…_schedule`** sensors (one per load device),
either as plain entity IDs or as objects with `entity` (required), `name`
(optional display override), `tank_charge` (optional) and `boost_minutes`
(optional). `tank_charge`
points at an external 0–100 percentage sensor — e.g.
`sensor.lvv_water_heater_tank_charge` from the load-need-predictor
integration — and enables the tank-charge progress bar described above. Omit
`entities` and the card shows every Load Scheduler load it can find (without
a tank-charge bar, since auto-discovery has no way to know which percentage
sensor belongs to which load).

`history_hours` sets how far back the detail panel's activity timeline looks —
24 hours by default, clamped to 168 (a week).

## Diagnostic card (`custom:load-scheduler-diagnostic-card`)

A denser, always-expanded panel per load that explains **why** a schedule looks
the way it does — useful for tuning a load or debugging. Each panel shows:

- **Targets** — the run-time math: target → done today → remaining → the
  min-service floor (cap-exempt) → the price cap → what got scheduled. This is
  the dynamic-remaining calculation made visible (a load that already ran enough
  today shows a smaller remaining/scheduled time).
- **Configuration** — the load's *type* and rules: mode (cheapest / block /
  info), priority, whether it takes solar (and whether it competed for it this
  tick), the search window or multi-day horizon, runs/day, draw, top-up, the
  low-temp safety floor, and the wired entities (controlled / feedback / temp /
  delivered).
- **Schedule** — each upcoming period with its clock times, duration, source
  (☀ / ⚡), and per-period €/kWh, plus the total and a rough run cost.
- **Controls** (optional) — **Boost** (run now for `boost_minutes`, or the
  load's target runtime when unset), the same active **−1h / +1h / Stop boost**
  controls as the compact card, **Enable/disable**, and a **target** stepper.

```yaml
type: custom:load-scheduler-diagnostic-card
title: Loads — diagnostics   # optional
entities:                    # optional (auto-discovered if omitted)
  - entity: sensor.water_heater_schedule
    name: Water heater       # optional display override
  - sensor.dishwasher_schedule
compact: false               # collapse to tap-to-expand rows
show_rationale: true         # the plain-English paragraph
show_targets: true           # each section can be toggled off
show_config: true
show_costs: true
show_controls: true
boost_minutes: 60            # optional; blank = the load's target runtime
```

The currency symbol follows your Home Assistant configuration. Costs are derived
from the per-period effective price; the run-cost estimate needs the load's
**draw (kW)** to be set.

## UI configuration

**Every** option above is settable from the visual editor — you never need the
YAML tab. Add a card from the picker (or click **Edit** on one) and you get a
form for the card-wide options — laid out in a grid so it stays a couple of rows
rather than one tall column — then one card per entity: reorder with the arrows,
remove with ✕, add with the picker at the bottom, and set that entity's display
name (plus, on the compact card, its tank-charge sensor and boost duration). YAML still works exactly as above, and an entity with no per-entity
overrides stays a plain entity ID when the editor writes the config back.

Everything the editor renders goes through Home Assistant's `ha-form`
selectors. That is deliberate: a bare `<ha-textfield>` is only defined if
something else on the page happened to load its chunk, and an undefined custom
element renders as an invisible zero-size box — which is how these fields used
to disappear from the editor (fixed in 0.16.0).

## Sizing

In a **Sections** dashboard both cards are resizable: they declare grid options
(`getGridOptions`) so you can drag them narrower than the full section width and
the height auto-fits. The compact card goes down to a quarter; the denser
diagnostic card stops at half a section so its key/value columns stay readable.
The compact card adapts to the dashboard column width. Long names and
units can wrap, and expanding a load keeps the panel below the whole grid.

## Run history

The activity log uses Home Assistant Recorder history for the controlled
entity and its optional power or binary feedback. An unknown relay state
stays unknown. Missing feedback on a powered relay counts as relay-on time
without an inference about heating. The rolling history window can differ
from **Today**, which starts at local midnight and may use a delivery sensor.

For automations and custom templates, the schedule sensor now exposes
`current_buy_price` for all loads and `current_effective_price` after
higher-priority solar reservations. These rates are in currency units per
kWh. Each period includes `source`, `avg_cost` and `est_cost`. Treat a null
value as missing. A nonempty plan with any unpriced period has a null
aggregate `est_cost`. The time-based estimate assumes the configured draw
throughout each period, even when a thermostat might switch the element off.

The sensor's state is the start of the run in progress, or of the next one. While
a run is in progress its first entry in `periods` keeps the real start, and
`est_cost` is what the rest of it will cost. Counters such as
`delivered_minutes` are updated every five minutes. `rationale.window_start` is
null while the window is open, `rationale.window_end` when it is a horizon that
moves with the clock.

## Notes

- Automations can use `load_scheduler.adjust_boost` with a signed `minutes`
  value to adjust an existing active boost, or `load_scheduler.cancel_boost`
  to stop it explicitly. Both accept the same load targets as
  `load_scheduler.boost`. Adjustment requires positive remaining time and
  additions cannot exceed 24 hours remaining; canceling an inactive boost is
  a no-op. Their optional response has `boost_until` end times keyed by load
  subentry ID and a UTC `updated_at` timestamp. Existing boost defaults and
  card configuration are unchanged.

- Both cards are plain JavaScript (no build step) bundled in one file, served
  from the integration at `/load_scheduler/load-scheduler-card.js`.
- The integration registers that file in the **Lovelace resource registry** (the
  same mechanism HACS uses), with a `?v=<content-hash>` cache-buster so an updated
  card is picked up automatically. The registry is fetched by the frontend at
  runtime, so the card survives a stale cached app shell (a CDN edge or the
  service worker serving old index HTML) — the case where `add_extra_js_url`
  would silently drop the card and you'd see "Custom element doesn't exist". You
  can see the entry under **Settings → Dashboards → Resources**.
- If you run Lovelace in **YAML resource mode** (the registry can't be edited
  programmatically), the integration falls back to injecting the script directly;
  add the URL as a `module` resource manually if needed.
