# Changelog

## 0.29.0 — 2026-12-24

- **Start times no longer jump between nearly equal plans.** The current plan
  stays unless another one saves about 2 cents (for a small load, 5 % of its
  bill). Emergency heat, the daily minimum, deadlines and price limits are never
  delayed by this.
- **A stalled database no longer blocks planning and boosts.** They wait 10 seconds
  for it at most. Until it answers, on-time shown by the relay and the power sensor
  is added to the last measurement.
- **A suggestion for the next window** when a cycle no longer fits before the
  deadline. A dishwasher with a deadline at noon used to have none all morning.
- **Next run** keeps its real start while the load runs. It used to be the current
  time, stamped anew with every replan.
- A leftover under 5 minutes counts as done instead of "No period fits all the
  scheduling constraints".
- New repair notice, with the reason, when a tank forecast can't be used and the
  load falls back to its daily target.
- About 90 % fewer database entries from the schedule sensors and the calendar.
  They write news at once and counters every five minutes.
  `rationale.window_start` and `window_end` are now empty when they would only
  repeat the current time.
- Renaming an entity no longer restarts it (required from Home Assistant 2027.11).
- Requires Home Assistant 2026.11.

## 0.28.0 — 2026-12-20

- Schedule extra runtime or a linked tank charge by a deadline. Preview
  the cost, extra periods, predicted charge and any shortfall.
- Adjust, replace or cancel from the clock beside Boost or through HA
  actions. Keep progress across midnight and restarts. Immediate boosts
  and daily targets remain independent.

## 0.27.1 — 2026-12-20

- Keep an active stored-heat quarter through routine forecast updates,
  including runs started by a timer and tanks with a zero fallback target.
- Defer remaining minimum service on a nearly full tank when later priced
  intervals can cover it. Preserve emergency heat, calibration, boosts
  and the last opportunity to deliver service.

## 0.27.0 — 2026-12-18

- Refine stored-energy planning to avoid unnecessary top-ups after a
  near-full overnight charge. Adjust precision on each tank load.
- Optionally weight the forecast price premium using per-slot uncertainty,
  bounded by the existing confidence margin.
- Learn a solar production adjustment from completed days of inverter and
  day-ahead forecast history. Inspect both adjustments in hub diagnostics.

## 0.26.0 — 2026-12-17

- Adjust switching cost independently for each scattered load. Plans can
  group nearby quarters while preserving daily service and cap exceptions.
  The switching preference is excluded from the estimated electricity bill.
- Show a tank's next scheduled start or current run end on the compact tile.
  Explain the shower allowance and desired remainder under Why.

## 0.25.0 — 2026-12-17

- Replace the shadow comparison with one opt-in stored heat plan. Requires
  Load Need Predictor v0.17.0 or a compatible version 2 forecast.
- Schedule partial refills across multiple price troughs, with adjustable
  emergency, comfort, full-charge, calibration and switching preferences.
- Show a projected tank and price chart with heating periods in Why and
  diagnostic details. Keep ordinary scheduling for unlinked loads and fallback.

## 0.24.0 — 2026-12-17

- Compare stored-energy deadlines against the price-only plan in shadow mode.
  Selecting a forecast leaves relay decisions unchanged until explicitly enabled.
- Active reserve scheduling protects cumulative heating deadlines across midnight,
  prioritizes urgent recovery and exposes missing service time and estimated cost.
- The load details show the estimated shower reserve and forecast quality.

## 0.23.0 — 2026-12-15

- Running loads finish the selected 15-minute interval when a routine
  recalculation finds cheaper slots. This includes loads with only a daily
  minimum. Manual stops and temperature protection retain priority.
- A brief relay outage preserves the current interval. Recovery with the
  relay off triggers a fresh plan before starting it again.
- The cards distinguish today's planned runtime from tomorrow's and later
  days. A warning shows when even continuous operation cannot reach the
  target or daily minimum before local midnight.

## 0.20.3 — 2026-12-14

- Prevented a brief heating pulse while a multi-sensor temperature average
  is still loading. During the first two minutes after setup, an incomplete
  cold average gets up to ten seconds to settle. Complete cold readings
  and individual sensors still trigger protection immediately. A timer
  rechecks persistent cold even if other sensors or prices never arrive.

## 0.20.2 — 2026-12-14

- Fixed a regression that could keep a scattered load running for hours
  after it met its target, even above its price cap. A slightly late timer
  can no longer turn a completed quarter into a new one.
- Live sensor updates and period timers now share the same end-of-run check.
  A run that continues across a price change no longer receives a premature
  off command while the new plan is being calculated.

## 0.20.1 — 2026-11-17

- After a Home Assistant restart (or an integration reload), a price entity that
  has not loaded yet no longer starts the failsafe. For up to 15 minutes, until
  prices are first read, the schedule shows `awaiting_price_data` and loads are
  left as they are: a stopped one isn't switched on, and a running one isn't cut.
  The price repair issue waits as well. Before this, a restart inside a failsafe
  window switched the load on for the seconds the prices took to load.

## 0.20.0 — 2026-11-17

- Scattered (non-sequential) loads now run in whole quarter-hours. Hourly price
  slots are cut into quarters, the need is rounded up, and a need under 5 minutes
  buys nothing. Nothing is trimmed to the second any more: a fractional
  min-service floor split one run into 23:15–23:29:50 and 23:30–00:00, a hole
  the relay clicked through. Runs no longer last seconds or a few minutes.
- A stopped load only starts in a quarter already under way while at least
  10 minutes of it remain. A running load with a runtime target finishes its
  quarter once the remaining need drops under 5 minutes.
- A price entity that is briefly unavailable no longer drops loads to their
  failsafe start. The last good prices are used for up to 15 minutes while they
  still cover now (an 8-second failsafe run at 00:08 was the trigger).
- At the end of a planned period the plan is refreshed before the load is
  switched off, and the 5-minute safety-net replan is pinned to the clock just
  after each 5-minute mark. Together these remove the ~40-second off/on clicks
  between back-to-back runs.
- The cards round period times to the nearest minute instead of truncating.

## 0.18.2 — 2026-11-11

- Declare optional HTTP, Lovelace and recorder dependencies used by the integration.
- Fix the Boost action target schema while keeping its integration entity filter.
- Enable GitHub Actions tests, lint and Home Assistant/HACS validation.
- Keep scheduling logic and existing configuration unchanged.

## 0.18.1 — 2026-11-11

- Add refreshed integration artwork as bundled 256 px and 512 px icons for
  Home Assistant 2026.3 and later.
- Keep the high-resolution artwork master in `brands/icon-master.png` and
  retain the previous SVG/PNG assets as legacy references.
- Correct the branding guidance: local icons do not require an upstream
  `home-assistant/brands` PR. HACS catalog artwork is a separate concern.
- Keep the existing Home Assistant minimum and runtime behavior unchanged.

For earlier releases, see the [GitHub release history](https://github.com/machadolucas/ha-load-scheduler/releases).
