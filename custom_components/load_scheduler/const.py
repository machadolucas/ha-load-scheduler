"""Constants for the Load Scheduler integration."""

from __future__ import annotations

from homeassistant.const import Platform

DOMAIN = "load_scheduler"

# Entity platforms forwarded by the hub config entry.
PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.SENSOR,
    Platform.NUMBER,
    Platform.SWITCH,
    Platform.BUTTON,
    Platform.CALENDAR,
]

# ── Hub config-entry keys ────────────────────────────────────────────────────
CONF_NAME = "name"
CONF_BUY_PRICE_ENTITY = "buy_price_entity"
CONF_SELL_PRICE_ENTITY = "sell_price_entity"
CONF_SOLAR_FORECAST_ENTITY = "solar_forecast_entity"
# Optional predictor-supplied price forecast for slots BEYOND the real horizon
# (e.g. a wind/temperature/solar-based estimate of day-after-tomorrow prices).
CONF_RESERVE_ENTITY = "reserve_entity"
CONF_RESERVE_ACTIVE = "reserve_active"
CONF_FORECAST_PRICE_ENTITY = "forecast_price_entity"
CONF_FORECAST_PRICE_MARGIN = "forecast_price_margin"  # €/kWh added to forecast buy
DEFAULT_FORECAST_PRICE_MARGIN = 0.0
CONF_FORECAST_RISK_PCT = "forecast_risk_pct"
CONF_SOLAR_PRODUCTION = "solar_production_entity"
CONF_SOLAR_REFERENCE = "solar_reference_entity"
CONF_SOLAR_HISTORY_DAYS = "solar_history_days"
DEFAULT_SOLAR_HISTORY_DAYS = 5

DEFAULT_NAME = "Load Scheduler"

# ── Subentry (per-load) ──────────────────────────────────────────────────────
SUBENTRY_TYPE_LOAD = "load"

CONF_MODE = "mode"
CONF_TARGET_TYPE = "target_type"
CONF_TARGET_MINUTES = "target_minutes"
CONF_TARGET_REVISION = "target_revision"
CONF_DECISION_HISTORY = "decision_history"
CONF_DELIVERED_ENTITY = "delivered_entity"

# Target types.
TARGET_TYPE_RUNTIME = "runtime"  # the target is a run time (minutes)
TARGET_TYPE_KWH = "kwh"  # the target is energy to deliver (kWh) at draw_kw
DEFAULT_TARGET_TYPE = TARGET_TYPE_RUNTIME
CONF_EARLIEST = "earliest"
CONF_DEADLINE = "deadline"
CONF_HORIZON_HOURS = "horizon_hours"  # multi-day: search the next N hours instead
CONF_RUNS_PER_DAY = "runs_per_day"
CONF_MIN_SEPARATION = "min_separation_minutes"
CONF_MIN_RUN = "min_run_minutes"
CONF_MIN_OFF = "min_off_minutes"
CONF_PRICE_CAP = "price_cap"
CONF_KEEP_ON_PRICE = "keep_on_price"
CONF_MIN_SERVICE = "min_service_minutes"
CONF_CONTROLLED_ENTITY = "controlled_entity"
CONF_FAILSAFE_START = "failsafe_start"
CONF_ALLOW_SOLAR = "allow_solar"
CONF_ALLOW_MID_SLOT_START = "allow_mid_slot_start"
# Coexist (top-up) mode: the scheduler only ever switches the load ON (cheap
# hours / solar / safety floor / min-service) and only switches OFF runs it
# started itself — it never turns off a run an external control (a comfort
# automation, or a manual flip) started, and credits that external on-time as
# delivered. Lets the scheduler add cheap/green energy on top of existing
# control without fighting it.
CONF_COEXIST = "coexist"
DEFAULT_COEXIST = False
CONF_DRAW_KW = "draw_kw"
CONF_PRIORITY = "priority"
DEFAULT_PRIORITY = 0

# Per-load safety / feedback.
CONF_TEMP_ENTITY = "temp_entity"  # inside-temperature sensor for the safety floor
CONF_TEMP_MIN = "temp_min"  # force heat below this (°C)
CONF_FEEDBACK_ENTITY = "feedback_entity"  # actual-heating power/led signal
CONF_FEEDBACK_IDLE_W = "feedback_idle_w"  # below this W the element is idle/satisfied
DEFAULT_TEMP_MIN = 18.0
DEFAULT_FEEDBACK_IDLE_W = 50.0

# Hub solar settings.
CONF_CONSUMPTION_BASELINE_W = "consumption_baseline_w"
DEFAULT_BASELINE_W = 400  # flat fallback baseline (W)
CONF_BASELINE_ENTITY = "baseline_entity"  # consumption sensor → hour-of-day profile

# Hub real-time divert settings.
CONF_NET_ENERGY_ENTITY = "net_energy_entity"  # live net energy; negative = export
# Optional predicted end-of-interval net energy (e.g. extrapolated over the
# current 15-min metering interval). When set, divert drives BOTH its engage and
# shed decisions off this projection (load-aware, see divert.decide_divert): a
# load is only engaged if its own projected draw still leaves the interval
# closing in export. Without it, divert falls back to the reactive
# accumulated-net deadband.
CONF_PREDICTED_NET_ENERGY_ENTITY = "predicted_net_energy_entity"
CONF_NET_EXPORT_THRESHOLD = "net_export_threshold"  # export beyond this triggers divert
CONF_LIVE_SELL_ENTITY = "live_sell_entity"  # live sell price (optional gate)
CONF_SELL_THRESHOLD = "sell_threshold"  # only divert when live sell is below this
DEFAULT_NET_EXPORT_THRESHOLD = 0.1
DEFAULT_SELL_THRESHOLD = 0.05

# Real-time control timing.
MANUAL_OVERRIDE_GRACE_S = 600  # back off this long after a foreign (manual) change
# How long a command we issued may stay unconfirmed before we stop expecting its
# echo. Attribution is *not* done by this window (the first controlled-entity
# change matching the commanded state is our echo, however late it lands — see
# `actuation._claim_pending`); this only bounds the damage of a command that is
# never confirmed at all, e.g. an offline relay. Generous on purpose: no relay
# confirms 15 minutes later, but plenty confirm later than a few seconds.
COMMAND_PENDING_S = 900
# Minimum spacing between two *identical* commands to the same load while the
# first is still unconfirmed. Every watched state change reconciles, so without
# it a relay that is slow (or silently failing) to follow a command gets the same
# turn_on re-sent — and a run-started event re-fired — on every price/net/temp
# sample. Short enough that a command lost in transit is retried promptly; an
# *opposite* command is never held back by it.
COMMAND_RESEND_S = 60
# Low-temp safety floor hysteresis (°C): engage below `temp_min`, release only
# once the room is back to `temp_min + this`. Without it a sensor hovering at the
# threshold flips the relay on every sample.
TEMP_FLOOR_HYSTERESIS = 0.5
# Aggregate room sensors can report just their first member as HA starts.
# Bound confirmation even if a member never reports or prices stay offline.
TEMP_STARTUP_WINDOW_S = 120
TEMP_STARTUP_CONFIRM_S = 10
# Asymmetric anti-thrash dwell: slow to engage (protects relays), quick to shed
# (so a mispredicted import doesn't linger). Relay protection comes from the
# predictive accuracy + hysteresis, not from a long dwell — a shorter dwell would
# only mean *more* flips. The accumulated-net fallback path uses the engage dwell.
DIVERT_ENGAGE_DWELL_S = 120
DIVERT_SHED_DWELL_S = 30
# kWh of projected interval-close net import tolerated before shedding. 0 = shed
# as soon as the interval is projected to import; raise to trade a little import
# for fewer shed events.
DIVERT_SHED_MARGIN = 0.0

# Schedule modes (string values match engine.ScheduleMode).
MODE_NON_SEQUENTIAL = "non_sequential"
MODE_SEQUENTIAL = "sequential"
MODE_INFORMATIONAL = "informational"

# Defaults for the per-load wizard.
DEFAULT_TARGET_MINUTES = 180  # 3 h
DEFAULT_RUNS_PER_DAY = 1
DEFAULT_MIN_SEPARATION = 0
DEFAULT_MIN_SERVICE = 0
DEFAULT_BOOST_MINUTES = 60  # used by the boost button when target is 0

# Bounds for the target `number` entity (minutes).
TARGET_MIN = 0
TARGET_MAX = 1440  # 24 h
TARGET_STEP = 15
# Bounds when the target is shown in kWh (EV charging etc.).
TARGET_MAX_KWH = 100
TARGET_STEP_KWH = 0.5

# How often the coordinator recomputes as a safety net (event-driven otherwise).
UPDATE_INTERVAL_MINUTES = 5
# The safety-net tick runs this many seconds past each 5-minute mark, so a
# replan lands just after every quarter-hour price boundary instead of at a
# drift set by when Home Assistant started.
UPDATE_TICK_SECOND = 2
# How long the last good price slots stand in for a price entity that has gone
# unavailable (a template reload, a restart of the price integration) before
# loads fall back to their failsafe start. Without it a 10-second dropout at
# 00:08 switched the water heater on through its 00:00 failsafe for 8 seconds.
PRICE_DROPOUT_GRACE_S = 15 * 60
# How long a planning pass waits for one read from the recorder. Core sets no read
# timeout for MariaDB, so a stalled database held up every replan and every boost.
RECORDER_TIMEOUT_S = 10
# How long a tank forecast may be unusable before the repair: the integration that
# makes it can start later than this one, or reload.
RESERVE_GRACE_S = 15 * 60
# Plan error while a freshly started hub has never read prices (HA restart,
# integration reload): nothing to plan on and no cache yet. For up to
# PRICE_DROPOUT_GRACE_S the loads are left as they are instead of going to the
# failsafe, whose window may be open: the prices usually load seconds later, and
# the failsafe in between switched a load on (or a run off) for those seconds.
ERROR_AWAITING_PRICES = "awaiting_price_data"

# Persistence: a Store under .storage/ (included in Home Assistant backups).
STORAGE_VERSION = 1
SAVE_DELAY = 10  # seconds — debounce runtime writes

# Events fired when a load's controlled entity is switched on/off.
EVENT_RUN_STARTED = "load_scheduler_run_started"
EVENT_RUN_ENDED = "load_scheduler_run_ended"

# Repair issues.
ISSUE_PRICE_UNAVAILABLE = "price_unavailable"
ISSUE_PRICE_GAP = "price_gap"
# Raised per load (suffixed with the subentry id): something other than the
# scheduler keeps driving the controlled entity. See `competing.py`.
ISSUE_COMPETING_CONTROLLER = "competing_controller"
# Raised per load (suffixed with the subentry id): a coexist load has been on,
# outside every scheduled period and with the integration not owning the run,
# for longer than the threshold below — so *nothing* will ever switch it off.
ISSUE_UNOWNED_RUN = "unowned_run"
# Raised per load (suffixed with the subentry id): its tank forecast can't be used,
# so it is planned by its fallback target.
ISSUE_RESERVE_UNUSABLE = "reserve_unusable"
# Every repair that belongs to one load, to be removed with it.
LOAD_ISSUES = (ISSUE_COMPETING_CONTROLLER, ISSUE_UNOWNED_RUN, ISSUE_RESERVE_UNUSABLE)
# Long enough that a real comfort/manual run (a floor-heating evening, a long
# tank reheat) never trips it, short enough to be noticed the same day. The
# failure it exists to break was silent for three days.
UNOWNED_RUN_HOURS = 6

# ── Services ─────────────────────────────────────────────────────────────────
SERVICE_BOOST = "boost"
SERVICE_ADJUST_BOOST = "adjust_boost"
SERVICE_CANCEL_BOOST = "cancel_boost"
ATTR_MINUTES = "minutes"
# Bounds for the service's optional duration (the button has no such knob).
BOOST_MIN_MINUTES = 5
BOOST_MAX_MINUTES = 1440
