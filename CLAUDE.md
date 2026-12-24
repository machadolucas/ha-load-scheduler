# Agent notes (CLAUDE.md = AGENTS.md) — Load Scheduler

Working notes for AI agents and future-me. Read this before changing code.

**Status (beta):** all features below are implemented and covered by tests (run
them — see Dev workflow). GitHub Actions runs lint, type checks and tests on
pushes and pull requests; hassfest and HACS validation also run daily. See
`docs/architecture.md` for the module map and data flow.

## What this is

A Home Assistant custom integration (`load_scheduler`) that schedules flexible
loads (water heater, dishwasher, EV, floor heating) into the cheapest/greenest
times from a price forecast. It replaces a pile of template-sensor +
calendar-bus + solar-divert automations on the author's home server (the
`macserver` repo). The design rationale (the *why*) lives in
`docs/architecture.md` — its "Key contracts" section — and in the commit/release
history; this file is the *how*. (The original approved plan,
`structured-beaming-pixel.md`, was a local planning file and is no longer kept.)

## Architecture

- **Hub config entry** — shared resources + coordination: price forecast (buy +
  optional sell), solar forecast(s) + consumption baseline, the coordinator
  (per-load planning + priority solar allocation), the actuator (incl. live
  divert), one shared `calendar`, persistence, diagnostics, repairs, and the
  bundled-card registration.
- **One config *subentry* per load** — its parameters + its own device and
  entities. The `ConfigSubentry` API is relatively new; the `homeassistant`
  floor in `hacs.json` tracks it.

### Modules (`custom_components/load_scheduler/`)

| File | Role | HA? |
|---|---|---|
| `engine.py` | **Pure** scheduling: modes, effective cost, min-service, cap, min-run/off, merge | no |
| `price_source.py` | Normalise price entities → UTC slots (buy + optional sell) | no |
| `solar_source.py` | Parse PV forecasts (Solcast etc.) → per-slot energy | no |
| `windows.py` | DST-safe window + next-time resolution | no |
| `baseline.py` | Hour-of-day consumption profile from samples | no |
| `models.py` | Subentry config → `LoadConfig` → `LoadParams` (target conversion, dynamic remaining) | no |
| `rationale.py` | **Pure** decision facts (skip reason, cap-qualifying slots, solar coverage) the diagnostic card narrates | no |
| `divert.py` | **Pure** real-time divert decision: predicted interval-net + load-aware engage/shed, priority-preserving | no |
| `units.py` | **Pure** `power_to_watts`: feedback sensors in kW/W vs the W `feedback_idle_w` threshold (sensor, coordinator, card) | no |
| `competing.py` | **Pure** competing-controller verdict: burst / same-local-time recurrence over a decaying 7-day log of foreign flips | no |
| `boost.py` | **Pure** relative boost-end calculation and bounds | no |
| `coordinator.py` | Read sources, allocate solar by priority, run engine per load, statistics baseline, repairs, failsafe | yes |
| `actuation.py` | Resolve desired state + drive controlled entities, real-time divert, restart catch-up | yes |
| `persistence.py` | `Store` for runtime (target / enabled / boost) | yes |
| `config_flow.py` | Hub flow + per-load subentry wizard; both reconfigurable | yes |
| `binary_sensor`/`sensor`/`number`/`switch`/`button`/`calendar` | Entities | yes |
| `diagnostics.py`, `repairs` (strings) | Support | yes |
| `frontend/load-scheduler-card.js` | Two bundled vanilla-JS Lovelace cards (compact + diagnostic) + their `ha-form` UI editors | — |

## The engine contract (read before touching `engine.py`)

- Everything is **timezone-aware**; the engine **never calls `now()`** — pass it.
  It operates in **UTC** (`price_source` normalises slots to UTC), so all
  arithmetic is DST-free; `windows` anchors to local wall-clock.
- Durations are **minutes** (floats). Scattered non-sequential runs are bought
  in whole quarter-hours, rounded up, with a need under 5 min dropped (see
  `docs/architecture.md`); contiguous runs keep exact minutes. kWh targets are
  converted to minutes at the `number` entity, so the engine never sees kWh.
- `effective_cost(slot)` = `buy` when importing, `sell` (foregone) on solar
  excess, blended when partial.
- `min_service_minutes` is a cap-exempt floor: `target = max(target,
  min_service)`, and the price `cap` only filters discretionary minutes above
  the floor. Dynamic remaining subtracts delivered-today from both. Because
  delivered-today resets at local midnight, `min_service_by` (that boundary)
  pulls the floor into the day it protects — preferring, never requiring.
- Candidate slots are **clipped to the window**, so a half-elapsed or
  past-the-deadline slot is only budgeted for its in-window minutes.
- Contiguous runs come from `_best_block`, which scans by **real minutes** and
  weights cost by minutes taken — the forecast mixes 15-min and hourly slots.
- `min_run_minutes` (and `min_off_minutes`) are enforced during selection
  (`_plan_runs` buys whole runs on a `_Grid`), not by deleting short fragments
  afterwards. A run in progress (`running_minutes`) is pinned until it has served
  `min_run`; a sub-`min_run` tail is legal only when it extends a run.
- The `cap` applies to sequential loads too; only min-service minutes are
  cap-exempt. `runs_per_day > 1` plans against the day's total (runs × target).

- **`keep_plan` decides whether a new plan replaces the current one.** Anything
  that must win over a steady start (a new constraint, an emergency) has to be part
  of what it compares, or be forced while the tank planner follows the old plan.
  Never feed it a plan that contains a boost.

## Control & safety model (do not regress)

There is no policy enum — load *types* are expressed through config:

- **Top-up** (LVV, EV): `target > 0`, `allow_solar`; an optional
  `feedback_entity` marks the load "satisfied" (running but element idle, e.g. a
  full tank) so it isn't given more solar. It may be numeric watts (a power
  sensor, `feedback_idle_w` threshold) or plain on/off (a binary_sensor); all
  three consumers — the card's timeline, `coordinator._delivered_minutes`, and
  the schedule sensor's live dot (`sensor.py:_actual_state`) — degrade
  gracefully when it's unavailable/unknown instead of reading "idle"/0: the
  card and dot fall back to the controlled switch's state, and delivered
  measurement falls back to the controlled entity for that refresh.
- **Comfort-shed / secondary heat** (floor heating; heat pumps are primary):
  `target = 0` + a `min_service` daily dry-out + a `temp_entity`/`temp_min`
  **low-temp safety floor** + `allow_solar`. It then only runs on solar divert,
  the dry-out minimum, or when the room is too cold — i.e. off when expensive.

Actuator precedence per tick (`actuation.py`): **manual override** (a
foreign-context change backs off for a grace period) → **low-temp safety floor**
→ **optional buy-price keep-on** (enabled loads, current buy ≤ threshold)
→ **scheduled plan** (cheap/solar/min-service/boost) → **real-time divert**
(`divert.py`: predicted interval-close net, sell-gated, priority-preserving,
load-aware engage so a load only starts if its own draw still leaves the interval
in export — the highest-priority load that *fits* wins, falling through past bigger
ones; already-on loads aren't candidates — asymmetric shed/engage dwell, plus each
load's own min_run/min_off; reactive accumulated-net deadband when no
predicted sensor) → **off**. Only a real on↔off flip is a manual change; recovery
from `unavailable`/`unknown` is not. Ownership (`driven`) is held until an off is
*observed* (a failed turn_off is retried, throttled by `COMMAND_RESEND_S`), and
the low-temp floor is checked before a plan error and latches with hysteresis. Floor-heating shed overlaps the existing
`price_hold_multi_level` system — don't let two controllers drive the same switch.

## Dev workflow

The `uv.lock` environment is for development and tests only: Python 3.14.10 and
Home Assistant 2026.12.3, selected by an explicit uv override because
pytest-homeassistant-custom-component 0.13.375 pins HA 2026.10.4. Core's own
SQLAlchemy goes with it, and habluetooth is held at Core's version because the
plugin doesn't pin it and 10.x breaks every test. Root conftest loads Home
Assistant and the plugin only when both are installed; otherwise pure tests
remain runnable with pytest alone. The compatibility shim for the plugin's
removed logger helper raises if called.

```bash
uv sync --locked
uv run pytest
uv run ruff check . && uv run ruff format --check . && uv run mypy
tools/test_core.sh 2026.11.0   # another release, or "latest"
```

CI also runs the tests on the oldest supported release (`hacs.json`) on every
push and on the newest one every Monday. A test fails when Core announces in the
log that something this integration uses will be removed (`no_deprecated_core_use`).

- **Anything that reads the recorder gets a test in `tests/ha/test_recorder.py`**,
  against a real database. A mocked recorder returns whatever the test expects.
  Read it only through `_async_read_recorder`: the caller waits 10 s at most, the
  answer is used whenever it comes (`tests/ha/test_stalled_recorder.py`; those tests
  can't use a frozen clock).
- **Every write of the schedule sensor is a database row.** A new attribute that
  counts or repeats the clock belongs in `sensor._PROGRESS`
  (`tests/ha/test_steady_plan.py` counts the writes).

- The pure tests (`test_engine`/`price_source`/`windows`/`baseline`) load their
  module via `importlib`, so they run with only `pytest`. **Keep those modules
  HA-free.** The `tests/ha/` tests use `pytest-homeassistant-custom-component`.
- The card bundle has no build step and no JS runner, so its editor checks are a
  Node script (`tests/frontend/card_editor_test.mjs`) driving a stub DOM;
  `tests/test_frontend_card.py` runs it under `pytest` and skips without Node.
  Add a check there for anything the *editor* must keep doing — the class of bug
  it exists for (an `<ha-textfield>` that renders as an invisible zero-size box)
  is invisible to the Python suite.
- Prefer `ha_reload`-friendly changes; after editing run the full suite.

## Releasing a version

A release is the **version bump + commit on `main` + push + a GitHub release** —
all four. HACS reads the version from `manifest.json` **and** picks up GitHub
releases, so both must move together.

1. Bump `"version"` in `custom_components/load_scheduler/manifest.json` (SemVer:
   **minor** for a feature — the 0.7.0/0.8.0/0.9.0 line — **patch** for a
   fix/tweak — 0.7.1–0.7.4 etc.).
2. Commit **directly to `main`** (every prior release is a direct main commit, not
   a PR/branch — don't branch for a release). Message convention:
   `Area: short description (vX.Y.Z)`, e.g. `Divert: …`, `Card: …`.
3. `git push origin main`.
4. `gh release create vX.Y.Z --title "vX.Y.Z — short human description" --notes "…"`
   The **GitHub release creates the tag** — there is no separate `git tag` step.

Gotcha: local `git tag` lags far behind (it showed `v0.6.2` while shipped was
`v0.9.2`) because release tags are created server-side by `gh release create` and
never fetched. **Use `gh release list` to see the real latest version, not
`git tag`.** Match the latest release's title style when writing the new one.

## Conventions

- Comment the *why*, not the *what*; match the density in `engine.py`.
- New scheduling behaviour goes in `engine.py` (or another pure module) as a
  tested pure function first, then gets wired into the coordinator.
- Capture real price/solar payloads as fixtures (`diagnostics.py` doubles as a
  fixture source).
- Don't commit secrets; config lives in the config entry and runtime state in
  `.storage/` (both in HA backups).
- The `sensor.<load>_schedule` carries the diagnostic card's rationale:
  `LoadPlan` captures the planning math (`delivered_minutes`, `remaining_minutes`,
  `min_service_remaining`, `boost_until`, `solar_enabled`, `scheduled_minutes`,
  `est_cost`) and the sensor adds a flat static `config` summary plus a
  `rationale` dict (from `rationale.py` — skip reason, cap-qualifying slots,
  solar coverage) that the diagnostic card turns into plain-English prose. Display
  `LoadPlan.shown_periods`; `periods` is for the actuator and starts at "now". The
  bulky `periods`/`config`/`rationale` attrs are kept out of the recorder
  (`_unrecorded_attributes`).
- The bundled card is registered in the Lovelace **resource registry** (like
  HACS, `__init__.py` `_async_register_resource`), not via `add_extra_js_url`: an
  injected `<script>` is dropped when a CDN/service-worker serves a stale app
  shell (card vanishes until hard refresh), whereas the registry is fetched at
  runtime. URL carries a `?v=<content-hash>` cache-buster; `add_extra_js_url` is
  the YAML-resource-mode fallback.

## Branding / icon

The current artwork master is `brands/icon-master.png`. Home Assistant 2026.3+
serves the bundled integration images from
`custom_components/load_scheduler/brand/icon.png` (256 × 256) and
`custom_components/load_scheduler/brand/icon@2x.png` (512 × 512). Resize those
files from the master when changing the artwork; do not regenerate them from
the legacy SVG.

`brands/icon.svg`, `brands/icon.png` and `brands/icon@2x.png` retain the legacy
artwork for reference. They are not the source of the current bundled images.

Local brand images need no manifest branding key or upstream brands PR. Keep
the existing Home Assistant minimum in `hacs.json`: earlier supported versions
can use the integration without the bundled icon. Legacy HACS catalog displays
may use different artwork; no upstream submission is required for local images
in Home Assistant 2026.3+.
