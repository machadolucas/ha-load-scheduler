# Architecture

## Shape

- **Hub config entry** — the shared resources and coordination: price + solar
  sources, the `LoadSchedulerCoordinator`, the `LoadActuator`, the single shared
  `calendar`, persistence, repairs and the bundled card.
- **One config *subentry* per load** — its parameters and its own device +
  entities (`binary_sensor` running, merged `sensor` schedule, `number` target,
  `switch` enabled, `button` boost).

## Data flow

```
price entity ─┐
sell entity ──┤ price_source.normalize → UTC slots ─┐
solar entity ─┘ solar_source + baseline → excess ───┤
                                                     ▼
                              coordinator: per-load LoadParams
                                       │  (priority allocation of excess)
                                       ▼
                              engine.compute_plan (pure) → periods
                                       │
                  ┌────────────────────┼─────────────────────┐
                  ▼                    ▼                     ▼
            binary_sensor /       calendar (hub)        actuator
            schedule sensor                          (plan + live divert
                                                      + safety + override)
                                                            ▼
                                                     controlled entity
```

## Modules

| Module | Responsibility | HA? |
|---|---|---|
| `engine.py` | Pure scheduling: non-seq / seq(multi) / effective-cost / min-service / cap / min-run-off / merge | no |
| `price_source.py` | Normalize heterogeneous price entities → UTC slots (buy+sell) | no |
| `solar_source.py` | Parse PV forecasts (Solcast etc.) → per-slot energy | no |
| `windows.py` | DST-safe window + next-time resolution | no |
| `baseline.py` | Hour-of-day consumption profile from samples | no |
| `models.py` | Subentry config → `LoadConfig` → `LoadParams` | no |
| `rationale.py` | Pure decision facts (skip reason, cap-qualifying slots, solar coverage) for the diagnostic card's plain-English narration | no |
| `divert.py` | Pure real-time divert decision: predicted interval-close net, load-aware engage/shed, priority-preserving | no |
| `units.py` | Pure power-unit normalisation (`power_to_watts`) for feedback sensors vs the W idle threshold | no |
| `competing.py` | Pure competing-controller verdict: burst / same-local-time recurrence over a decaying 7-day log of foreign flips | no |
| `scheduled.py` | One-shot requests, runtime accounting, incremental quarter selection and previews | no |
| `boost.py` | Pure relative boost-end calculation and bounds | no |
| `coordinator.py` | Read sources, allocate solar by priority, run engine per load, repairs, statistics baseline | yes |
| `relay_binding.py` | Check ownership across hubs, follow renames and release removed loads | yes |
| `actuation.py` | Resolve desired state (override → safety → buy-price keep-on → plan → divert), drive controlled entities, restart catch-up | yes |
| `persistence.py` | `Store` for runtime (target/enabled/boost) | yes |
| `config_flow.py` | Hub flow + per-load subentry wizard (+ reconfigure) | yes |
| `binary_sensor/sensor/number/switch/button/calendar` | Entities | yes |
| `diagnostics.py`, `repairs.py`(strings) | Support | yes |
| `frontend/` | Two bundled Lovelace cards (compact + diagnostic) + `ha-form` editors | — |

## Key contracts

- **The engine runs in UTC** and never calls `now()`. `price_source` normalizes
  every slot to UTC so all engine arithmetic is DST-free; `windows` anchors to
  local wall-clock and the coordinator passes an explicit `now`.
- **Durations are minutes.** Scattered (non-sequential, no `min_run`/`min_off`)
  runs are bought in **whole quarter-hours** (`QUANTUM_MINUTES`; hourly slots
  are cut into quarters), rounded up, and a need under `TAIL_DEADBAND_MINUTES`
  (5) buys nothing. Nothing is trimmed to the minute any more: delivered-today
  is measured to the second, and exact-minute trimming left runs of seconds and
  sub-minute holes the relay clicked through (2026-11-17). The quarter in
  progress counts as a whole quarter; a stopped load starts in it only while
  ≥ 10 min of it remain. A running load reserves its previously selected
  quarter before the planner ranks the rest, including when demand drops
  below the dead-band. The coordinator records that end before merging
  boosts. A telemetry gap can retain a confirmed run up to that boundary.
  The actuator waits for the relay to report again. An off report requires
  a fresh plan before restarting from that reservation. Even a
  millisecond after that end, a relay reporting on cannot claim another
  quarter. Contiguous (sequential, `min_run`) runs keep exact minutes.
- **A brief price dropout is ridden out.** The coordinator keeps the last good
  slots for `PRICE_DROPOUT_GRACE_S` (15 min) while they still cover now, so a
  10-second unavailable price entity no longer flips loads to their failsafe.
  A freshly started hub (HA restart, reload) has no such cache, so until prices
  are first read — at most the same 15 min — plans carry the error
  `awaiting_price_data`. The actuator leaves loads untouched for that error
  (no failsafe start, no owned run cut), and the price repair waits too.
- **The current plan stays unless another one is clearly better**
  (`engine.keep_plan`, `KEEP_PLAN_EUR` = 2 cents, for a small load at most 5 % of
  its bill). Prices, tank level and needs move a little all the time, and nearly
  equal options then trade places: the water heater's next start used to move 31
  times a day. A plan is only kept while it does the same job under today's
  prices: as many minutes, as many of them before the floor's deadline, no more
  above the cap, every minute priced. What that gives up is bounded, because it is
  always measured against the best plan of the moment. Sequential cycles are kept
  while they lie ahead in full, or have just become due: the relay needs a moment to
  answer, and a new plan in that moment would switch it on and off again. Loads with
  `min_run`/`min_off` are planned afresh.
  Boosts and one-shot goals are never part of the plan that is kept
  (`LoadPlan.ordinary`), or cancelling one would leave the load running.
- **Recorder reads are bounded** (`_async_read_recorder`, `RECORDER_TIMEOUT_S` =
  10 s). Core sets no read timeout for MariaDB, so a stalled database used to hold
  up every replan and boost for as long as it lasted. An answer that comes later is
  used when it arrives, followed by a replan: a database that is only slow would
  otherwise never be heard. A read that hangs can't be stopped, so no second one of
  the same name starts until it returns. (A reload does start them again. They then
  wait in the recorder's own pool of four threads.)
- **While a measurement is missing, the states are counted instead**
  (`_count_live`, `delivery_source: last_known`): on-time that the relay and the
  power sensor show is added to the last reading. A reading that stands still would
  leave the same remainder with every replan, and at a flat price the load would
  never stop.
- **A cycle that no longer fits looks at the next window.** With a deadline at
  noon and a three-hour cycle, nothing can start after 9:00. The planner then
  searches the next daily window instead of reporting nothing until noon. The open
  window still comes first for a run in progress, and for a daily minimum that fits.
- **A period end replans before it acts.** The actuator checks for expired
  periods on every reconcile. Timer and sensor events share a single refresh
  and defer scheduled off commands for the affected loads. Manual stops and
  confirmed low-temperature protection remain immediate. On failure or a 30-second
  timeout the previous schedule expires normally. The 5-minute safety-net
  replan remains pinned to the clock (`:00:02`, `:05:02`, …).
- **Candidate slots are clipped to the window.** A slot straddling `now` or the
  deadline is admitted (so a run already under way stays eligible) but only its
  in-window part is budgeted and scheduled — otherwise the plan spends target
  minutes on runtime that has already elapsed, or runs past the deadline. Its
  `excess_kwh` is scaled by the same fraction, which leaves the solar blend in
  `effective_cost` unchanged.
- **Sequential cycles** are placed together using dynamic programming.
  The planner ranks same-day minimum service first, then total minimum
  service, completed cycles, delivered minutes and price. Prefix sums
  price contiguous spans in real minutes. A gap in coverage breaks a span.
  The optional `allow_mid_slot_start` adds candidates ending on boundaries.
  An already running cycle keeps its existing end and its remaining
  discretionary minutes still have to meet the cap. The coordinator sends
  multi-cycle plans to a worker to keep the HA event loop responsive.
- **Tariffs** must be finite and disjoint. The first row at a duplicate
  start takes precedence. Distinct overlapping intervals invalidate the
  feed. Missing ends use the dominant cadence, bounded by the next row.
  Explicit ends avoid ambiguity in sparse feeds. Sell intervals split buy
  intervals at their own boundaries. Unavailable and stale sensors cannot
  supply fresh prices. The keep-on rule only uses a live published slot.
- **Local times** resolve to the next real deadline across either fold.
  A skipped wall time advances to the first valid minute. A fixed failsafe
  runs once per local date at the first occurrence. A rolling day lasts
  24 elapsed hours.
- **`min_run_minutes` shapes selection, not clean-up.** With it set, a
  non-sequential load buys whole runs (`_plan_runs`) instead of scattered slots:
  one `min_run` at a time, the last absorbing the remainder so the target is
  still exact. Picking the cheapest slots and *then* deleting sub-`min_run`
  fragments threw those minutes away and left the load short. `min_off` shapes
  selection the same way (a load with only `min_off` goes through `_plan_runs`
  too); `enforce_min_run_off` is just a safety net that prices any bridged gap.
  Selection runs on a minute grid (`_Grid`) so a partially-used slot's remainder
  stays buyable. A run already in progress (`running_minutes`, from the actuator's
  on-since) is pinned at the window start until it has served `min_run`, and a
  tail shorter than `min_run` is legal when it extends an existing run — so a
  replan mid-run never cuts a compressor short, and dynamic remaining never
  strands the last few minutes.
- **The price `cap` applies to sequential loads too**; only the min-service floor
  is cap-exempt (a floor-length uncapped block when no capped block fits). In
  non-sequential planning only the floor's own minutes of a slot are exempt.
- **Multi-run sequential** (`runs_per_day > 1`) subtracts delivered from the
  day's total (runs × target) and re-splits the rest into whole runs.
- **Runtime state** includes the target in minutes, enable flag, boost,
  manual hold, pending stop and relay ownership. The outgoing coordinator
  saves its last snapshot before reload. A wizard target revision prevents
  older saved values from undoing an edit. The registry ID binds control to
  the original relay across renames. A delayed ON following a cancellation
  stays owned until stopped, explicitly overridden or timed out.
- **Boost adjustments** shift the current UTC end by a signed minute delta
  (`boost.py` validates the proposed end). The service checks every target
  against one timestamp before committing the group and refreshing each hub. The
  cards queue adjustments and use response timestamps to reject delayed state
  events. Explicit cancel is active-only and idempotent; the button entity
  retains its start/cancel toggle behavior.
- **Actuation precedence** (per tick): manual override → low-temp safety floor →
  optional buy-price keep-on (enabled loads, current buy ≤ threshold) → scheduled plan (incl. boost / min-service) → real-time divert → off. A manual
  **off** stops the current run (cancels any boost, suppresses the rest of the
  active period); a manual **on** is left alone and credited via the measured
  delivered sensor. Boost is a toggle (press again to cancel); cancelling sends
  the off through the normal command path, then backs off. Only a real on↔off
  flip counts as foreign: a relay coming back from `unavailable`/`unknown` (every
  restart for Z2M/MQTT) is a *recovery* — no override, no boost cancel, and
  ownership is kept unless it recovers to `off`. An unavailable entity is never
  commanded, an identical unconfirmed command is re-sent at most every
  `COMMAND_RESEND_S`, and the low-temp floor latches until `temp_min +
  TEMP_FLOOR_HYSTERESIS`. The floor is checked before a plan error, so a dead
  price feed doesn't disable it.
- **Startup temperatures.** An aggregate can briefly report the first
  available room as the whole house. During the first 120 seconds after
  setup, if a cold aggregate lists multiple `entity_id` members and any
  reading is missing, the actuator allows up to 10 seconds for confirmation.
  Loads using the same sensor share one deadline. No partial dip latches the
  override during this wait. Existing heat continues and normal schedules
  can still start. Individual sensors and complete cold averages act
  immediately. The boundary timer rechecks even with no sensor updates or
  prices, so a missing member cannot keep a cold load off indefinitely.
- **Coexist (top-up) loads** (`coexist`): the integration only ever switches the
  load *on*, and only switches *off* a run it started itself — it never turns off
  an externally-started run (a comfort automation, a manual flip). Lets it add
  cheap/green energy on top of existing control without fighting it. The
  `running` binary sensor reflects the **actual controlled-entity state**, not the
  plan, so an override shows the truth. Ownership of a run (`LoadRuntime.driven`)
  is **persisted**, so a restart mid-run doesn't disown it — an in-memory-only
  flag left such a load on forever. So does slow confirmation: a command counts
  as ours until the entity actually moves (`_claim_pending`), not for a few
  seconds. Ownership is released only once the off is *observed*, so a failed
  turn_off is retried rather than disowned. When a coexist load *is* left on unowned outside every period for
  `UNOWNED_RUN_HOURS`, the `unowned_run` repair says so, because nothing else
  will ever switch it off.
- **Solar excess** is forecast PV scaled by the optional ratio of measured
  to predicted daily energy, capped at one, then reduced by the baseline. A shared timeline starts
  at the current instant and splits at price, forecast and run boundaries.
  Higher-priority loads consume only the energy available during their runs.
  A brief surplus cannot pay for earlier grid minutes in the same quarter.
- **Real-time divert** (pure decision in `divert.py`). With a **predicted
  end-of-interval net** sensor configured (accumulated-so-far + live power
  extrapolated over the minutes left), it drives both engage and shed off that
  projection so it acts *before* an import happens — the right signal for 15-min
  net metering. Engagement is **load-aware**: candidates are tried in descending
  priority and the first whose own projected draw for the rest of the interval
  still leaves the interval closing in export (by `net_export_threshold`) is
  added, so it never turns on a load too big for the remaining surplus, and a
  big high-priority load that doesn't fit falls through to a smaller
  lower-priority one that does. Loads whose controlled entity is already on (by
  plan, safety floor or a coexist run) aren't candidates — their draw is already
  in the net; shed drops the
  lowest-priority load once the interval is projected to import. Dwell is
  **asymmetric** — slow to engage (`DIVERT_ENGAGE_DWELL_S`), quick to shed
  (`DIVERT_SHED_DWELL_S`) — and the gap between the engage/shed thresholds is a
  hysteresis hold band; relay protection comes from that predictive accuracy, not
  a long dwell. Without a predicted sensor it falls back to a reactive deadband on
  the accumulated current-interval net (negative = export): add when exporting
  past the threshold and the live sell price is below its gate, shed when
  importing. Ineligible (disabled / overridden) loads are pruned first, and if
  the governing sensor (predicted, else live net) goes unavailable the diverted
  set is released to the plan. Divert respects each load's `min_run` (no shed
  before it) and `min_off` (no engage too soon after an off). An explicit stop
  (manual off / boost cancel) backs off so divert can't immediately re-grab the
  load. A diverted load
  that is on but idle (element satisfied, e.g. a full tank) is **left powered**,
  not switched off: it draws nothing, so the live export still flows to the other
  loads, and it resumes drawing on its own thermostat (shed last, as the highest
  priority). Cycling it off/on would only flicker the relay for no gain.
- **Delivered today** (dynamic remaining) — subtracted from the target and the
  min-service floor. With no `delivered_entity` the coordinator measures it from
  the recorder: the feedback element's (or controlled entity's) on-time since
  local midnight (`async_refresh_delivered`, throttled ~2 min). It counts heating
  regardless of who started it and resets daily, so no external sensor is needed.
  The measurement merges feedback and relay histories in time order. Power
  below the idle threshold counts as zero. Only gaps use relay state, and
  the result is marked provisional. Feedback availability changes trigger a
  batched remeasurement. Ordinary power samples leave the cache intact.
  Because that reset is the accounting boundary, `LoadParams.min_service_by`
  (the next local midnight) holds the **min-service floor** to the day it
  protects: guaranteed minutes prefer slots finishing before it, falling back to
  the rest of the window only rather than going unmet.
- **Actuator status** publishes `decision_rule`, `decision_until`,
  `requested_state`, `observed_state` and `pending_command` directly from
  reconciliation, including state changes between plans. The optional
  `decision_history` is bounded to 20 rule changes per load in diagnostics.
- **Schedule rationale** — the per-load `LoadPlan` also captures the planning
  math the coordinator would otherwise discard (`delivered_minutes`,
  `remaining_minutes`, `min_service_remaining`, `boost_until`, `solar_enabled`,
  `scheduled_minutes`, `est_cost`); `sensor.<load>_schedule` surfaces these plus a
  flat static `config` summary for the diagnostic card. Bulky attributes such as `periods`, `config` and `rationale` are excluded from
  the recorder (`_unrecorded_attributes`).
- **The schedule sensor writes news at once and progress every five minutes.**
  Every write is a recorder row, even if only unrecorded attributes changed. So
  nothing in it may repeat the current time: a run in progress keeps its real
  start (`LoadPlan.shown_periods`; `periods` itself begins at "now" with every
  replan), an open window has no `window_start` and a rolling one no
  `window_end`. Numbers that only count (delivered, remaining, costs, tank
  projection) wait for `PROGRESS_EVERY` unless something in `_headline` changed.
  Before that, eight loads wrote 16,000 rows a day.
- **Daily progress** — `daily_progress` splits merged periods at the next
  two local midnights. Subtracting timestamps in UTC accounts for short and
  long days. The target and minimum shortfalls are lower bounds based on
  continuous operation since the last measurement. An unknown bound is
  null. A deadline of `00:00` restricts the price plan to the current day.
- **Multi-day horizon** — a load with `horizon_hours` searches `now → now+N h`,
  **intersected** with its `earliest`/`deadline` window when either is set, so the
  engine can defer an expensive day to a cheaper next one without escaping the
  daily window the wizard collected. The coordinator's `_price_slots` appends an optional
  predictor **forecast entity**'s slots for times *beyond* the real day-ahead
  horizon (clipped at the end of published prices). With a configured risk
  weight and a valid P10 < buy < P90 band, the margin is the smaller of the
  fixed premium and the weighted P90 upside. Otherwise it stays fixed. Minimum-service still bounds how long a load may be deferred.

See [scheduling-algorithms](../custom_components/load_scheduler/engine.py) (the
engine docstrings) and the per-module docstrings for details.

## Stored energy

A validated v2 tank forecast replaces the remaining runtime input for that
load. The coordinator runs one search in the executor. `reserve.py` evaluates
successive quarters using effective prices after higher priority solar claims.
Paths retain exact kWh, daily minutes owed, last relay state, calibration and
a selection bitmask. Grouping by a configurable fraction of a quarter bounds the search.
Each transition subtracts predicted losses and caps charge at tank capacity.
Scheduled time already delivered is reflected in the tank reading.

The objective combines energy cost, a configured cost per start and the time
spent below comfort (€1 per missing kWh-hour) or the preferred shower buffer
(€0.009 per missing kWh-hour). These weights affect selection only. The
reported cost uses actual tariffs. Daily minimum and calibration deficits carry
much larger penalties. Emergency recovery, manual boosts and completion of
a running quarter are forced. Calibration includes a two-minute allowance for
thermostat confirmation and only a real observation resets anchor age.
The next run of the previous plan is followed again first. If the whole plan,
including the penalties above, is then at most 2 cents worse than the free
search, it stays. Emergency heat, a full tank and the price limit still apply
while following, and everything after that run is chosen freely, because days
further ahead are guesswork.

A forecast that can't be used (`reserve.problem` says why) leaves the load on its
daily fallback target. That looks like a normal plan, so after
`RESERVE_GRACE_S` the `reserve_unusable` repair says so.

The coordinator derives local and UTC times from one clock read. Otherwise
a just-selected period can start microseconds after the instant used to
identify its quarter. For a timer start, recover the active quarter from
the previous stored-heat plan. Only an observed run can continue it.

While service remains due, defer an unforced interval if the tank has
less than a quarter of headroom at rated power, projected charge after
losses covers the preferred reserve and enough eligible priced minutes
remain before the daily deadline. Preserve a required calibration. This
prevents an idle thermostat and unchanged delivery counter from repeatedly
attracting starts. Replanning always uses actual delivered time.

At the horizon, remaining useful heat is valued at the lower quartile of
forecast prices, discounted by 25% above the buffer. This avoids treating
future heat as worthless when the forecast ends.

## Grouping scattered quarters

For loads with a positive switching cost and known draw, the ordinary
minimum and discretionary passes determine a feasible quarter budget.
The search prefers whole quarters over a clipped tail in the same tariff
category. A dynamic program in the executor then minimizes energy cost
plus start penalties for that budget. At each step the state is the
selected count and whether the previous quarter ran. Gaps break runs.
The first quarter has its usual whole credit and a selected running
quarter stays pinned. Remaining partial slots keep their allocation.
At midnight the search checks how much service the first pass protected.
If the price cap needed an exception on either side, the search preserves
the count on each side and the affordable slots in the exception group.
This permits trading expensive quarters without extending the exemption.
The resulting periods carry only effective electricity prices. Real-time
temperature, boost, solar diversion and manual ownership rules are unchanged.

## One-shot service

The coordinator takes a snapshot of ordinary periods, optional immediate
boost, allocated solar, prices and tank inputs for each load. A preview uses
only those inputs. Committed requests live in the per-load Store and follow
the same relay identity checks as immediate boosts. The sensor and calendar
describe the union of runs. The actuator receives one plan.

A runtime request fixes a total through its deadline equal to the original
plan inside that window plus the requested minutes. Heating since acceptance
counts once, including manual and immediate operation. Recorder measurement
spans midnight and uses the ordinary feedback/relay fallback. Explicit daily
counters accumulate observed deltas. During history outages, live readings
can only confirm the observed part of a run. Replanning subtracts both
delivered minutes and remaining ordinary coverage. An incremental search
minimizes effective energy cost plus starts around fixed runs.

With a tank forecast the same balance solver evaluates the ordinary trajectory
and a deadline checkpoint. A runtime request raises projected stored energy
by the remaining extra heat, bounded by capacity. A percentage request sets
an absolute goal. Only energy up to the checkpoint counts, even when the
purchased quarter finishes later. Duration and charge are estimates, subject
to hot-water use, thermostat limits and available prices. An uncovered tank
deadline waits for forecast coverage. The usual minimum service, emergency
and calibration rules remain in the model.
