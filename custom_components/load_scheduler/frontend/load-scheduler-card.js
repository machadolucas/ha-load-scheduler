/*
 * Load Scheduler cards — two dependency-free Lovelace cards in one bundle.
 *
 * 1. `custom:load-scheduler-card` — a responsive grid of load "tiles": each tile
 *    shows a full-width name and either its
 *    target + time-run-today and an on/off button (actionable loads) or just the
 *    next run + countdown (informational loads, e.g. a dishwasher). Tapping a
 *    tile opens one shared full-width schedule panel below the grid. Any
 *    non-scheduler entity (a plain switch/light/input_boolean) gets a basic tile
 *    instead — name, status toggle, and how long it's been on — so this
 *    card can replace a regular entities/glance card too.
 *
 * 2. `custom:load-scheduler-diagnostic-card` — a denser, always-expanded panel
 *    per load showing the *rationale*: the targets math (target → done today →
 *    remaining → min-service floor → cap), the load's configuration/type, the
 *    planned periods with per-period cost, and (optionally) inline controls
 *    (boost / enable / target). A `compact` toggle collapses it to summary rows.
 *
 * Both cards are configurable from the dashboard UI (a card editor) as well as
 * YAML, and both auto-discover the integration's `…_schedule` sensors when
 * `entities` is omitted.
 *
 * Status colours distinguish confirmed heating, idle, on, off, and unknown.
 */

const SOURCE_ICON = { solar: "☀", grid: "⚡", mixed: "☀⚡" };
const DOT_LABEL = { heating: "Heating", idle: "Powered, idle", on: "On", off: "Off", unknown: "Relay state unknown" };
const DECISION_LABEL = {
  informational: "Informational",
  relay_conflict: "Relay conflict",
  stop: "Stop requested",
  manual_hold: "Manual hold",
  temperature: "Temperature protection",
  keep_on_price: "Low buy price",
  awaiting_prices: "Waiting for prices",
  no_plan: "No usable plan",
  boost: "Boost",
  schedule: "Scheduled run",
  failsafe: "Failsafe run",
  divert: "Solar diversion",
  disabled: "Scheduling disabled",
  idle: "Idle",
  external: "External run",
  refreshing: "Refreshing schedule",
};
const DELIVERY_LABEL = {
  feedback: "Load feedback",
  relay: "Relay history",
  mixed: "Load feedback and relay history",
  sensor: "Delivery sensor",
  last_known: "Last known reading",
  none: "No measurement configured",
  unavailable: "Source unavailable",
};
// Inline power glyph for the round on/off toggle (no icon-font dependency).
// Mirrors engine.TAIL_DEADBAND_MINUTES: no quarter is ever bought for less.
const TAIL_DEADBAND_MIN = 5;

const POWER_SVG =
  '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" ' +
  'stroke-linecap="round" aria-hidden="true"><path d="M12 3.5v8"/>' +
  '<path d="M7 6.6a7 7 0 1 0 10 0"/></svg>';
// Inline bolt glyph for the boost pill (same no-icon-font reasoning).
const BOLT_SVG =
  '<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">' +
  '<path d="M13 2 4.5 13.2H11l-1 8.8 8.5-11.2H12z"/></svg>';
const MODE_LABEL = {
  non_sequential: "cheapest",
  sequential: "block",
  informational: "info",
};
const CURRENCY_SYMBOL = {
  EUR: "€", USD: "$", GBP: "£", JPY: "¥", AUD: "$", CAD: "$",
  SEK: "kr", NOK: "kr", DKK: "kr", CHF: "Fr", PLN: "zł",
};

function fmtDuration(minutes) {
  const m = Math.round(minutes || 0);
  if (m < 60) return `${m}m`;
  const h = Math.floor(m / 60);
  const rem = m % 60;
  return rem ? `${h}h${String(rem).padStart(2, "0")}` : `${h}h`;
}

function fmtRelative(iso) {
  if (!iso) return "idle";
  const secs = (new Date(iso) - Date.now()) / 1000;
  if (secs <= 0) return "now";
  if (secs < 60) return "in under a minute";
  // Round once at the display granularity, then split — rounding the
  // remainder separately can produce "19h60" or "2d24h".
  const mins = Math.round(secs / 60);
  if (mins < 60) return `in ${mins}m`;
  if (secs < 86400) {
    const h = Math.floor(mins / 60);
    const m = mins % 60;
    return m ? `in ${h}h${String(m).padStart(2, "0")}` : `in ${h}h`;
  }
  const hours = Math.round(secs / 3600);
  const d = Math.floor(hours / 24);
  const h = hours % 24;
  return h ? `in ${d}d${h}h` : `in ${d}d`;
}

function fmtClock(iso) {
  if (!iso) return "—";
  // Nearest minute, not truncated: an end at 23:29:50 is "23:30", not "23:29".
  const d = new Date(Math.round(new Date(iso).getTime() / 60000) * 60000);
  const time = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  const sameDay = d.toDateString() === new Date().toDateString();
  return sameDay ? time : `${d.toLocaleDateString([], { weekday: "short" })} ${time}`;
}

function observedRelay(a) {
  if (a.observed_state !== undefined) {
    const state = a.observed_state;
    return state === null || state === "on" || state === "off" ? state : "unknown";
  }
  // Old schedule sensors only had the active flag.
  if (!a.config?.controlled_entity) return null;
  if (a.active === true) return "on";
  return a.active === false ? "off" : "unknown";
}

function dotClass(a) {
  const relay = observedRelay(a);
  if (relay !== "on") return relay;
  if (a.heating === true) return "heating";
  return a.heating === false ? "idle" : "on";
}

function statusDot(a) {
  const dc = dotClass(a);
  if (!dc) return "";
  const label = DOT_LABEL[dc];
  return `<span class="dot ${dc}" role="img" aria-label="${label}" title="${label}"></span>`;
}

function decisionLabel(a) {
  return Object.hasOwn(DECISION_LABEL, a.decision_rule) ? DECISION_LABEL[a.decision_rule] : "";
}

function decisionFacts(a) {
  if (!decisionLabel(a)) return "";
  const relay = observedRelay(a);
  const requested = a.requested_state;
  const command = a.pending_command;
  const facts = [];
  if (requested === "on" || requested === "off") facts.push(`Requested ${requested}`);
  else if (relay !== null) facts.push("No relay change requested");
  if (relay !== null) facts.push(`Relay ${relay}`);
  if (command === "on" || command === "off") facts.push(`${command === "on" ? "On" : "Off"} command pending`);
  if (Number.isFinite(Date.parse(a.decision_until))) facts.push(`Until ${fmtClock(a.decision_until)}`);
  return facts.join(" · ");
}

// Only ever used inside HTML templates, so an unknown currency code (config
// text) is escaped here once rather than at every one of its call sites.
function currencySymbol(hass) {
  const c = hass && hass.config && hass.config.currency;
  return CURRENCY_SYMBOL[c] || (c ? `${esc(c)} ` : "");
}

// Every string that comes from hass or the card config (names, states, entity
// ids, titles) goes through this before it lands in an innerHTML template — a
// friendly_name is user-editable text, not markup. Covers both text and
// quoted-attribute positions. Numbers we format ourselves don't need it.
const HTML_ESCAPES = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
function esc(v) {
  return String(v == null ? "" : v).replace(/[&<>"']/g, (ch) => HTML_ESCAPES[ch]);
}

// Mirror of the backend's `units.power_to_watts`: `feedback_idle_w` is in watts
// but plenty of power sensors report kW, and 1.5 (kW) read as watts is "idle".
// Case matters (mW vs MW); a missing or unknown unit is taken as watts.
const POWER_FACTORS = { mW: 1e-3, W: 1, kW: 1e3, MW: 1e6, GW: 1e9 };
function powerToWatts(value, unit) {
  if (unit == null) return value;
  const f = POWER_FACTORS[String(unit).trim()];
  return value * (f === undefined ? 1 : f);
}

// `hass.entities` (the entity registry) is replaced only when the registry
// changes, whereas `set hass` fires on every state change — so anything derived
// purely from it is cached against the object itself.
const _registryIndex = new WeakMap();
function registryIndex(entities) {
  let idx = _registryIndex.get(entities);
  if (idx) return idx;
  // keyed: schedule sensors confirmed by translation_key. unkeyed: our sensors
  // without one (older HA), which still need the per-call state check below.
  const keyed = [];
  const unkeyed = [];
  // device_id → sibling controls. One pass, last-wins, like the old per-call scan.
  const controls = new Map();
  for (const id of Object.keys(entities)) {
    const e = entities[id];
    if (!e) continue;
    if (e.platform === "load_scheduler" && id.startsWith("sensor.")) {
      if (e.translation_key) {
        if (e.translation_key === "schedule") keyed.push(id);
      } else unkeyed.push(id);
    }
    if (e.device_id && e.entity_id) {
      let out = controls.get(e.device_id);
      if (!out) controls.set(e.device_id, (out = { enabled: null, boost: null, target: null }));
      const dom = e.entity_id.split(".")[0];
      if (dom === "switch") out.enabled = e.entity_id;
      else if (dom === "button") out.boost = e.entity_id;
      else if (dom === "number") out.target = e.entity_id;
    }
  }
  idx = { keyed, unkeyed, controls };
  _registryIndex.set(entities, idx);
  return idx;
}

// All the integration's per-load `…_schedule` sensors, for the optional default
// when `entities` is omitted (and for the editor's stub config).
function discoverScheduleEntities(hass) {
  if (!hass || !hass.entities) return [];
  const { keyed, unkeyed } = registryIndex(hass.entities);
  const found = unkeyed.filter((id) => {
    const st = hass.states && hass.states[id];
    return !!(st && st.attributes && Array.isArray(st.attributes.periods));
  });
  return keyed.concat(found).sort();
}

// The sibling control entities (switch/button/number) of a load, found via the
// shared device of its schedule sensor. One of each per load device.
function loadControls(hass, scheduleEntityId) {
  const reg = hass && hass.entities && hass.entities[scheduleEntityId];
  const deviceId = reg && reg.device_id;
  const found = deviceId && registryIndex(hass.entities).controls.get(deviceId);
  // A copy, so a caller can't corrupt the shared cache.
  return found ? { ...found } : { enabled: null, boost: null, target: null };
}

// Both cards use the same controls and queue. Only signed deltas cross the
// wire: calculating a replacement duration in the browser loses concurrent
// changes from another dashboard (and time spent waiting for a refresh).
let boostUiId = 0;
class BoostControls {
  constructor(host) {
    this.host = host;
    this.states = new Map();
    this.visible = new Set();
    this.revision = 0;
    this.id = `ls-boost-${++boostUiId}`;
    this.epoch = 0;
    this.offline = false;
    this.onDisconnect = () => this.abort("Connection lost. Check the boost before trying again.");
    this.onReady = () => { this.offline = false; this.changed(); };
  }

  state(entity) {
    if (!this.states.has(entity)) {
      const st = this.host._hass?.states[entity];
      this.states.set(entity, {
        until: this.sourceUntil(st), sensor: st, floor: 0,
        queue: [], flight: null, starting: 0, error: "",
      });
    }
    return this.states.get(entity);
  }

  sourceUntil(st) {
    const until = Date.parse(st?.attributes?.boost_until);
    return Number.isFinite(until) ? until : 0;
  }

  update(hass) {
    const connection = hass?.connection;
    if (connection !== this.connection) {
      this.unlisten();
      this.connection = connection;
      connection?.addEventListener?.("disconnected", this.onDisconnect);
      connection?.addEventListener?.("ready", this.onReady);
    }
    const offline = hass?.connected === false || connection?.connected === false;
    if (offline && !this.offline) this.abort("Connection lost. Check the boost before trying again.");
    this.offline = offline;
    for (const [entity, s] of this.states) {
      const st = hass?.states[entity];
      const until = this.sourceUntil(st);
      // A response can arrive before HA passes its state event into this card.
      // Server timestamps keep old intermediate events from undoing a preview.
      if (!s.flight && !s.queue.length &&
          (!s.floor || Date.parse(st?.last_updated) >= s.floor || until === s.until)) {
        if (s.until !== until) this.revision++;
        s.until = until;
        s.floor = 0;
      }
      if (s.starting && until > Date.now()) {
        s.starting = 0;
        s.until = until;
        this.announce("Boost started.");
        this.revision++;
      }
      s.sensor = st;
    }
  }

  unlisten() {
    this.connection?.removeEventListener?.("disconnected", this.onDisconnect);
    this.connection?.removeEventListener?.("ready", this.onReady);
  }

  disconnect() {
    this.abort("Card disconnected. Check the boost before trying again.");
    this.unlisten();
    this.connection = null;
    clearTimeout(this.timer);
    this.timer = null;
  }

  abort(message) {
    this.epoch++;
    for (const [entity, s] of this.states) {
      if (s.flight || s.queue.length || s.starting) {
        s.error = message;
        this.announce(message, true);
      }
      s.queue = [];
      s.flight = null;
      s.starting = 0;
      s.floor = 0;
      s.until = this.sourceUntil(this.host._hass?.states[entity]);
    }
    this.offline = true;
    this.changed();
  }

  get busy() {
    return [...this.states.values()].some(s => s.flight || s.queue.length || s.starting);
  }

  projected(s) {
    return s.until + [s.flight, ...s.queue].reduce(
      (sum, op) => sum + (op?.kind === "adjust" ? op.minutes * 60000 : 0), 0,
    );
  }

  changed() {
    this.revision++;
    this.host._render();
  }

  announce(text, error = false) {
    const region = error ? this.alertRegion : this.liveRegion;
    if (region) region.textContent = text;
  }

  beginRender() { this.visible.clear(); }

  afterRender() {
    // These regions live outside the rebuilt markup so screen readers observe
    // text changes reliably; the countdown itself is deliberately not live.
    if (!this.liveRegion) {
      for (const [key, role] of [["liveRegion", "status"], ["alertRegion", "alert"]]) {
        const el = document.createElement("div");
        el.setAttribute("role", role);
        el.setAttribute("aria-atomic", "true");
        el.style.cssText = "position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%);";
        this.host.appendChild(el);
        this[key] = el;
      }
    }
    clearTimeout(this.timer);
    this.timer = null;
    let delay = Infinity;
    for (const entity of this.visible) {
      const s = this.state(entity);
      const left = this.projected(s) - Date.now();
      if (s.starting) delay = Math.min(delay, 1000);
      if (left > 0) delay = Math.min(delay, (left % 60000 || 60000) + 20);
    }
    if (delay < Infinity && this.host.isConnected !== false) {
      this.timer = setTimeout(() => {
        for (const s of this.states.values()) {
          if (s.starting && Date.now() >= s.starting) {
            s.starting = 0;
            s.error = "Boost status has not updated. Check the load before trying again.";
            this.announce(s.error, true);
          }
        }
        this.changed();
      }, delay);
      this.timer.unref?.();
    }
  }

  html(entity, a, configured, effective, inline = false) {
    this.visible.add(entity);
    const s = this.state(entity);
    const until = this.projected(s);
    const left = Math.max(0, (until - Date.now()) / 60000);
    const stopping = s.flight?.kind === "cancel" || s.queue.some(op => op.kind === "cancel");
    const pending = !!(s.flight || s.queue.length || s.starting);
    const name = (a.friendly_name || entity).replace(/\s*schedule$/i, "");
    const id = `${this.id}-${entity.replace(/[^a-z0-9_-]/gi, "-")}`;
    const button = (action, label, description, disabled, minutes = "", reason = "") =>
      `<span title="${esc(reason || description)}"><button type="button" class="boost-button${action === "stop" ? " boost-stop" : ""}"
        data-action="boost-${action}" data-boost-action="${action}" data-entity="${esc(entity)}"
        data-minutes="${minutes}" aria-label="${esc(`${description} for ${name}`)}"
        ${reason ? `aria-describedby="${id}-${action}-${minutes}"` : ""} ${disabled ? "disabled" : ""}>${label}</button>
        ${reason ? `<span class="boost-sr" id="${id}-${action}-${minutes}">${esc(reason)}</span>` : ""}</span>`;
    let content;
    if (left > 0) {
      const blocked = this.offline || stopping;
      const minusReason = left <= 60 ? "One hour or less remains. Use Stop boost to end early." : "";
      const plusReason = left + 60 > 1440 ? "A boost can have at most 24 hours remaining." : "";
      content = `<div class="boost-status">${BOLT_SVG}Boosting · ${fmtDuration(Math.ceil(left))} left</div>
        <div class="boost-caption">Boost ends at ${fmtClock(until)}</div>
        <div class="boost-actions">
          ${button("adjust", "−1h", "Reduce boost by 1 hour", blocked || !!minusReason, -60, minusReason)}
          ${button("adjust", "+1h", "Add 1 hour to boost", blocked || !!plusReason, 60, plusReason)}
          ${button("stop", stopping ? "Stopping…" : "Stop boost", "Stop boost", blocked)}
        </div>`;
    } else {
      const duration = fmtDuration(effective);
      const label = inline ? `${BOLT_SVG}Boost ${duration}` : `${BOLT_SVG}Boost`;
      content = button("start", pending ? "Starting…" : label, `Start boost for ${duration}`, this.offline || pending, configured || "") +
        (inline ? "" : `<div class="boost-caption">${duration}</div>`);
    }
    return `<div class="boost-control${left > 0 ? " boost-running" : ""}" data-boost-entity="${esc(entity)}"
      role="group" aria-label="${esc(`Boost controls for ${name}`)}" tabindex="-1">
      ${content}${pending ? `<div class="boost-caption boost-progress">${stopping ? "Stopping boost…" : "Updating…"}</div>` : ""}
      ${s.error ? `<div class="boost-error">${esc(s.error)}</div>` : ""}</div>`;
  }

  handle(el) {
    if (!el.dataset.action?.startsWith("boost-")) return false;
    const entity = el.dataset.entity;
    if (el.disabled || !entity || this.offline) return true;
    const s = this.state(entity);
    const kind = { "boost-start": "start", "boost-adjust": "adjust", "boost-stop": "cancel" }[el.dataset.action];
    if (!kind) return true;
    const stopping = s.flight?.kind === "cancel" || s.queue.some(op => op.kind === "cancel");
    if (stopping) return true;
    const minutes = Number(el.dataset.minutes);
    const left = (this.projected(s) - Date.now()) / 60000;
    if (kind === "adjust" && (s.starting || ![-60, 60].includes(minutes) || left <= 0 ||
        (minutes < 0 && left <= 60) || (minutes > 0 && left + 60 > 1440))) return true;
    if (kind === "start" && (s.flight || s.starting || left > 0)) return true;
    if (kind === "cancel") s.queue = [];
    s.error = "";
    this.announce("", true);
    s.queue.push({ kind, minutes });
    this.host._armCollapse?.();
    this.pump(entity, s);
    this.changed();
    return true;
  }

  async pump(entity, s) {
    if (s.flight || !s.queue.length) return;
    const op = s.queue.shift();
    const epoch = this.epoch;
    s.flight = op;
    try {
      const data = {};
      if (op.kind === "adjust" || (op.kind === "start" && op.minutes > 0)) data.minutes = op.minutes;
      const result = await this.host._hass.callWS({
        type: "call_service", domain: "load_scheduler",
        service: { start: "boost", adjust: "adjust_boost", cancel: "cancel_boost" }[op.kind],
        target: { entity_id: entity }, service_data: data, return_response: op.kind !== "start",
      });
      if (epoch !== this.epoch) return;
      if (op.kind === "start") {
        s.until = this.sourceUntil(this.host._hass.states[entity]);
        if (s.until <= Date.now()) s.starting = Date.now() + 10000;
        else this.announce("Boost started.");
      } else {
        const values = Object.values(result?.response?.boost_until || {});
        if (values.length !== 1) throw new Error("Boost status could not be confirmed.");
        const until = values[0] === null ? 0 : Date.parse(values[0]);
        if (!Number.isFinite(until)) throw new Error("Boost status could not be confirmed.");
        s.until = until;
        s.floor = Date.parse(result.response.updated_at) || 0;
      }
      s.error = "";
      s.flight = null;
      if (!s.queue.length && op.kind !== "start") {
        const left = Math.max(0, Math.ceil((s.until - Date.now()) / 60000));
        this.announce(left ? `Boost updated. ${fmtDuration(left)} left. Boost ends at ${fmtClock(s.until)}.` : "Boost stopped.");
      }
    } catch (err) {
      if (epoch !== this.epoch) return;
      // An explicit Stop is still safe after a failed adjustment. It is a new
      // user request, not a retry of the uncertain signed change.
      s.queue = s.queue.filter(next => next.kind === "cancel");
      s.flight = null;
      s.starting = 0;
      s.floor = 0;
      s.until = this.sourceUntil(this.host._hass.states[entity]);
      s.error = `Could not update boost. ${err?.message || "Check its status before trying again."}`;
      this.announce(s.error, true);
    }
    if (epoch !== this.epoch) return;
    this.host._armCollapse?.();
    this.changed();
    this.pump(entity, s);
  }
}

function boostControls(host) {
  return host._boostUI || (host._boostUI = new BoostControls(host));
}

// Rendering replaces innerHTML, so restore the same logical boost button.
// If it disappeared or became disabled, focus the group rather than another
// action: a second Space must never undo a reduction or restart a stopped load.
function renderWithBoostFocus(root, html) {
  const active = root.getRootNode?.().activeElement || document.activeElement;
  const focus = root.contains?.(active) && active?.dataset ?
    active.dataset.boostAction ? { ...active.dataset } :
    active.dataset.boostEntity ? { entity: active.dataset.boostEntity } : null : null;
  root.innerHTML = html;
  if (!focus) return;
  const buttons = [...root.querySelectorAll("[data-boost-action]")].filter(el => el.dataset.entity === focus.entity && !el.disabled);
  const next = buttons.find(el => el.dataset.boostAction === focus.boostAction && el.dataset.minutes === focus.minutes) ||
    [...root.querySelectorAll("[data-boost-entity]")].find(el => el.dataset.boostEntity === focus.entity);
  next?.focus({ preventScroll: true });
}

const BOOST_CSS = `
  .boost-control { display: flex; flex-direction: column; align-items: flex-start; gap: 4px;
    max-width: 100%; font-variant-numeric: tabular-nums; }
  .boost-status { display: flex; align-items: center; gap: 5px; font-size: 0.84em; font-weight: 600; }
  .boost-control svg { width: 16px; height: 16px; flex: 0 0 auto; }
  .boost-status svg { color: var(--warning-color, #ff9800); }
  .boost-caption { color: var(--secondary-text-color); font-size: 0.74em; }
  .boost-actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 4px; }
  .boost-button { display: inline-flex; align-items: center; justify-content: center; gap: 5px;
    font: inherit; font-size: 0.82em; font-weight: 500; min-height: 44px; min-width: 44px;
    box-sizing: border-box; padding: 8px 12px; border-radius: 12px; cursor: pointer;
    border: 1px solid var(--divider-color, #888); color: var(--primary-text-color);
    background: var(--card-background-color); white-space: nowrap; }
  .boost-button:hover:not(:disabled) { background: var(--secondary-background-color); border-color: var(--primary-color); }
  .boost-button:focus-visible { outline: 2px solid var(--primary-color); outline-offset: 2px; }
  .boost-control:focus-visible { outline: 2px solid var(--primary-color); outline-offset: 3px; border-radius: 4px; }
  .boost-button:disabled { cursor: default; color: var(--disabled-text-color, #888); opacity: 0.6; }
  .boost-stop { color: var(--secondary-text-color); }
  .boost-error { color: var(--error-color, #db4437); font-size: 0.76em; max-width: 28em; overflow-wrap: anywhere; }
  .boost-sr { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); }
`;

function define(name, cls) {
  if (!customElements.get(name)) customElements.define(name, cls);
}

function registerCard(card) {
  window.customCards = window.customCards || [];
  if (!window.customCards.some((c) => c.type === card.type)) {
    window.customCards.push(card);
  }
}

/* ------------------------------------------------------------------ *
 * Card 1: the compact "next run" card
 * ------------------------------------------------------------------ */

const HISTORY_CSS = `
  .history-block { border-top: 1px solid var(--divider-color, #8884); margin-top: 6px; padding-top: 6px; }
  .history-toggle { display: flex; width: 100%; gap: 5px 8px; align-items: baseline; justify-content: space-between;
          min-height: 23px; padding: 2px 0; border: 0; border-radius: 6px; background: transparent; color: var(--primary-text-color);
          font: inherit; font-size: 1em; text-align: left; cursor: pointer; }
  .history-toggle > span:first-child { white-space: nowrap; font-weight: 600; }
  .history-toggle:hover { color: var(--primary-color); }
  .history-toggle:focus-visible { outline: 2px solid var(--primary-color); outline-offset: 3px; }
  .history-summary { text-align: right; line-height: 1.35; }
  .history-summary svg { width: 14px; height: 14px; vertical-align: middle; fill: none; stroke: currentColor;
          stroke-width: 1.5; stroke-linecap: round; stroke-linejoin: round; }
  .history-toggle[aria-expanded=true] svg { transform: rotate(180deg); }
  .history-dot, .tipdot { display: inline-block; width: 8px; height: 8px; border-radius: 50%; margin-right: 5px;
          vertical-align: middle; background: var(--disabled-text-color, #888); }
  .tlwrap { position: relative; margin-top: 4px; }
  .tl { display: flex; position: relative; height: 10px; border-radius: 5px; overflow: hidden;
          background: var(--divider-color, #8884); }
  .tl .seg { display: block; min-width: 0; cursor: pointer; }
  .history-dot.heating, .tipdot.heating, .tl .seg.heating { background: #ff9800; }
  .history-dot.idle, .tipdot.idle, .tl .seg.idle { background: #ffe082; }
  .history-dot.on, .tipdot.on, .tl .seg.on { background: var(--success-color, #4caf50); }
  .tipdot.unknown, .tl .seg.unknown { background: repeating-linear-gradient(135deg, transparent 0 3px,
          var(--disabled-text-color, #888) 3px 4px); }
  /* A marker identifies a real brief stop without changing the proportional rail. */
  .tl .stop-marker { position: absolute; inset-block: 0; width: 12px; transform: translateX(-50%); }
  .tl .stop-marker::after { content: ""; position: absolute; inset-block: 0; left: 5px; width: 2px;
          background: var(--primary-text-color); box-shadow: 0 0 0 1px var(--card-background-color, white); }
  .tlcap { display: grid; grid-template-columns: 12.5% 25% 25% 25% 12.5%; text-align: center;
          font-size: max(11px,.9em); color: var(--secondary-text-color); margin-top: 3px; }
  .tlcap span:first-child { text-align: left; white-space: nowrap; }
  .tlcap span:last-child { text-align: right; }
  .tltip { position: absolute; z-index: 3; bottom: calc(100% + 4px); transform: translateX(-50%);
          box-sizing: border-box; max-width: 100%; width: max-content; pointer-events: none;
          background: var(--card-background-color, #333); color: var(--primary-text-color);
          border: 1px solid var(--divider-color, #8886); border-radius: 6px; padding: 3px 8px;
          font-size: max(11px,.94em); line-height: 1.35; box-shadow: 0 2px 8px #0004; }
  .tltip[hidden] { display: none; }
  .tltip .tipst { display: block; font-weight: 600; }
  .tlload { font-size: 1em; color: var(--secondary-text-color); }
  .history-log { list-style: none; padding: 0; margin: 6px 0 0; max-height: 16em; overflow-y: auto;
          border-top: 1px solid var(--divider-color, #8884); font-size: 1em; }
  .history-event { display: flex; flex-wrap: wrap; justify-content: space-between; gap: 2px 8px; padding: 4px 0; }
  .history-event span:last-child { color: var(--secondary-text-color); }
  .history-stop, .history-stop span:last-child { color: var(--warning-color, #e88513); }
`;

// Respect the HA profile on phones/tablets whose OS clock or timezone differs.
// A long history can contain many transitions. Reuse its formatters.
const clockFormats = new Map();
function cardFormat(hass, date, style) {
  const local = hass?.locale || {};
  const timeZone = local.time_zone === "server" ? hass?.config?.time_zone : undefined;
  const language = local.language || hass?.language;
  const key = [style, language, local.time_format, timeZone].join("|");
  let fmt = clockFormats.get(key);
  if (!fmt) {
    const hourCycle = { "24": "h23", "am_pm": "h12", "12": "h12" }[local.time_format];
    const options = style === "day" ? { weekday:"short" } :
      style === "date" ? { year:"numeric", month:"numeric", day:"numeric" } :
      { hour:"2-digit", minute:"2-digit", second:style === "seconds" ? "2-digit" : undefined, hourCycle };
    try {
      fmt = new Intl.DateTimeFormat(local.time_format === "system" ? undefined : language, { ...options, timeZone });
    } catch {
      fmt = new Intl.DateTimeFormat(undefined, options);
    }
    clockFormats.set(key, fmt);
  }
  return fmt.format(date);
}

function cardClock(hass, date, seconds = false) {
  return cardFormat(hass, date, seconds ? "seconds" : "clock");
}

function loadRate(sym, value) {
  if (!Number.isFinite(value)) return "unavailable";
  return sym === "€" ? `${Number((100 * value).toFixed(3))} c/kWh` : priceText(sym, value);
}

function relayWarning(a) {
  const relay = observedRelay(a);
  const mismatch = ["on","off"].includes(a.requested_state) && a.requested_state !== relay;
  return relay === "unknown" || mismatch || !!a.pending_command || a.decision_rule === "relay_conflict";
}

// The server splits runs at home-local midnight, even for viewers abroad.
// Only elapsed time can make the daily goal impossible. A cheaper plan
// tomorrow is still free to move back into today on the next refresh.
function dayWarning(a) {
  const d = a.daily_progress;
  if (!d || a.config?.mode === "informational" || !a.config?.controlled_entity ||
      a.enabled === false || ["unavailable", "last_known", "none"].includes(a.delivery_source)) return "";
  const minimum = d.minimum_shortfall >= 0.5;
  if (!minimum && a.reserve?.projection?.length) return "";
  const missing = minimum ? d.minimum_shortfall : d.target_shortfall;
  if (!Number.isFinite(missing) || missing < 0.5) return "";
  const goal = minimum ? "Daily minimum" : "Target";
  const estimate = a.delivery_provisional ? " (estimated)" : "";
  return `${goal} out of reach today · at least ${fmtDuration(missing)} short${estimate}`;
}

function dayTotals(a) {
  const d = a.daily_progress;
  if (!d || ![d.today_minutes, d.tomorrow_minutes, d.later_minutes].every(Number.isFinite)) return [];
  const parts = [`Today ${fmtDuration(d.today_minutes)}`];
  if (d.tomorrow_minutes >= 0.5) parts.push(`Tomorrow ${fmtDuration(d.tomorrow_minutes)}`);
  if (d.later_minutes >= 0.5) parts.push(`Later ${fmtDuration(d.later_minutes)}`);
  return parts;
}

function tileStatus(a) {
  const relay = observedRelay(a);
  const rule = a.decision_rule;
  const label = rule === "idle" || rule === "informational" ? "" : decisionLabel(a);
  const warn = relayWarning(a);
  const issue = relay === "unknown" ? "Relay unknown" : a.pending_command ? "Command pending" :
    warn && rule !== "relay_conflict" ? "Relay mismatch" : "";
  const boostLeft = (Date.parse(a.boost_until) - Date.now()) / 60000;
  const countdown = rule === "boost" && boostLeft > 0 && !warn ? `${fmtDuration(Math.ceil(boostLeft))} left` : "";
  const summary = [label, issue, countdown].filter(Boolean).join(" · ");
  return summary ? `<div class="flag${warn ? " warning" : ""}">${esc(summary)}</div>` : "";
}

function priceReason(a, sym) {
  const c = a.config || {};
  const lines = [];
  if (Number.isFinite(a.current_buy_price) || Number.isFinite(c.cap) || Number.isFinite(c.keep_on_price)) {
    const same = Number.isFinite(a.current_buy_price) && a.current_buy_price === a.current_effective_price;
    const rates = [`${same ? "Buy and effective now" : "Buy now"} ${loadRate(sym, a.current_buy_price)}`];
    if (a.solar_enabled && (!Number.isFinite(a.current_effective_price) || a.current_effective_price !== a.current_buy_price)) {
      rates.push(`Effective now ${loadRate(sym, a.current_effective_price)}`);
    }
    if (Number.isFinite(c.cap)) {
      rates.push(`Optional cap ${loadRate(sym, c.cap)}`);
      const over = Number.isFinite(a.current_effective_price) && a.current_effective_price > c.cap + 1e-6;
      if (over) rates.push("Above cap now");
    }
    if (Number.isFinite(c.keep_on_price)) rates.push(`Keep on at ≤ ${loadRate(sym, c.keep_on_price)}`);
    lines.push(rates.join(" · "));
  }
  if (c.min_service_minutes > 0) {
    const remaining = Number.isFinite(a.min_service_remaining) ? `${fmtDuration(a.min_service_remaining)} left` : "progress unknown";
    lines.push(`Daily minimum ${fmtDuration(c.min_service_minutes)} · ${remaining}.` +
      (Number.isFinite(c.cap) ? " The minimum can run above the cap." : ""));
  }
  if (a.decision_rule === "temperature") {
    lines.push("Temperature protection is active and takes priority over the price plan.");
  } else if (c.temp_entity && Number.isFinite(c.temp_min)) {
    lines.push(`Temperature protection can request heat below ${c.temp_min}°.`);
  }
  if (a.delivery_provisional || a.delivery_source === "unavailable") {
    lines.push(a.delivery_source === "unavailable" ? "Today's runtime is unavailable." : "Today's runtime is provisional.");
  }
  return lines.map(line => `<div>${line}</div>`).join("");
}

const RESERVE_STATUS = {
  shortfall: "Projected hot water shortfall",
  critical: "Critical tank reserve",
  unavailable: "Reserve forecast unavailable",
  away: "Reserve paused in away mode",
  disabled: "Reserve planning disabled",
  unsupported: "Reserve planning unavailable for this load",
};
const RESERVE_REASON = {
  recovery: "Tank recovery",
  calibration: "Tank calibration",
  reserve: "Shower reserve",
  economy: "Lower-cost heating",
};
const RESERVE_CSS = `
  .reserve { margin-top:6px; border-top:1px solid var(--divider-color,#8884);
    padding-top:6px; color:var(--secondary-text-color); line-height:1.45; }
  .reserve .reserve-title { color:var(--primary-text-color); font-weight:600; }
  .reserve .reserve-warning { color:var(--warning-color,#ec9400); font-weight:600; }
  .reserve-chart { margin:8px 0; max-width:32rem; font-size:max(11px,.92em);
    --reserve-charge:var(--primary-color,#1579a9);
    --reserve-price:var(--secondary-text-color,#626b70);
    --reserve-heat:var(--warning-color,#e88513); }
  .reserve-chart figcaption { color:var(--primary-text-color); font-weight:500; margin-bottom:3px; }
  .reserve-chart svg { display:block; width:100%; height:104px; }
  .reserve-chart .guides { fill:none; stroke:var(--divider-color,#8884); stroke-width:1; }
  .reserve-chart .charge, .reserve-chart .price, .reserve-chart .floor {
    fill:none; stroke-linecap:round; stroke-linejoin:round; }
  .reserve-chart .charge { stroke:var(--reserve-charge); stroke-width:2.4; }
  .reserve-chart .charge-point { fill:var(--reserve-charge); }
  .reserve-chart .price { stroke:var(--reserve-price); stroke-width:1.5; }
  .reserve-chart .floor { stroke:var(--reserve-charge); stroke-dasharray:3 4; opacity:.65; }
  .reserve-chart .heat { fill:var(--reserve-heat); opacity:.24; }
  .reserve-times { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:4px;
    font-variant-numeric:tabular-nums; line-height:1.25; }
  .reserve-times span:nth-child(2) { text-align:center; }
  .reserve-times span:last-child { text-align:right; }
  .reserve-key { display:flex; flex-wrap:wrap; gap:0 10px; margin-top:4px; }
  .reserve-key > span { display:inline-flex; align-items:baseline; gap:4px; }
  .reserve-key .charge, .reserve-key .price, .reserve-key .heat, .reserve-key .floor { color:var(--secondary-text-color); }
  .reserve-key .charge::before, .reserve-key .price::before, .reserve-key .heat::before, .reserve-key .floor::before {
    content:""; width:9px; border-top:2px solid var(--reserve-charge); align-self:center; }
  .reserve-key .price::before { border-color:var(--reserve-price); }
  .reserve-key .heat::before { border-color:var(--reserve-heat); }
  .reserve-key .floor::before { border-top-style:dashed; }
  .reserve-settings { margin-top:6px; }
`;

function reserveDateTime(hass, time) {
  return `${cardFormat(hass, time, "day")} ${cardClock(hass, time)}`;
}

function reservePercent(value) {
  return Number.isFinite(value) ? `${Math.round(value * 10) / 10}%` : "";
}

function reserveProjectionHtml(hass, projection, floor) {
  if (!Array.isArray(projection)) return "";
  const byTime = new Map();
  for (const point of projection) {
    const time = Date.parse(point?.at);
    if (Number.isFinite(time)) byTime.set(time, point);
  }
  const times = [...byTime.keys()].sort((a, b) => a - b);
  const first = times[0], last = times.at(-1);
  const horizon = last - first;
  if (!(horizon > 0)) return "<div>Charge projection unavailable</div>";
  const points = times.map(time => byTime.get(time));
  const charges = points.map(p => p.charge_pct).filter(Number.isFinite);
  const prices = points.slice(0, -1).map(p => p.buy).filter(Number.isFinite);
  if (!charges.length && !prices.length) return "<div>Charge and buy price projections unavailable</div>";
  const lowPrice = prices.length ? Math.min(...prices) : 0;
  const highPrice = prices.length ? Math.max(...prices) : 0;
  const x = time => (2 + 316 * (time - first) / horizon).toFixed(2);
  const chargeY = pct => (65 - 63 * Math.min(100, Math.max(0, pct)) / 100).toFixed(2);
  const priceY = price => (highPrice === lowPrice ? 85 : 100 - 25 * (price - lowPrice) / (highPrice - lowPrice)).toFixed(2);
  const chargePath = points.map((point, i) => {
    if (!Number.isFinite(point.charge_pct)) return "";
    const y = chargeY(point.charge_pct);
    const command = Number.isFinite(points[i - 1]?.charge_pct) ? "L" : "M";
    return `${command}${x(times[i])} ${y}`;
  }).join(" ");
  const isolatedCharges = points.map((point, i) => Number.isFinite(point.charge_pct) &&
    !Number.isFinite(points[i - 1]?.charge_pct) && !Number.isFinite(points[i + 1]?.charge_pct)
    ? `<circle class="charge-point" cx="${x(times[i])}" cy="${chargeY(point.charge_pct)}" r="2"/>` : "").join("");
  const pricePath = points.slice(0, -1).map((point, i) => {
    if (!Number.isFinite(point.buy)) return "";
    const y = priceY(point.buy);
    const start = x(times[i]), end = x(times[i + 1]);
    return Number.isFinite(points[i - 1]?.buy) ? `V${y} H${end}` : `M${start} ${y} H${end}`;
  }).join(" ");
  const heating = points.slice(0, -1).map((point, i) => point.heating === true
    ? `M${x(times[i])} 2 H${x(times[i + 1])} V65 H${x(times[i])} Z` : "").join("").trim();
  const floorY = charges.length && Number.isFinite(floor) ? chargeY(floor) : "";
  const labels = [first, first + horizon / 2, last].map(time => reserveDateTime(hass, time));
  const sym = currencySymbol(hass);
  const priceRange = !prices.length ? "Buy price unavailable" : lowPrice === highPrice
    ? `Buy price ${loadRate(sym, lowPrice)}`
    : `Buy price ${loadRate(sym, lowPrice)} to ${loadRate(sym, highPrice)}`;
  const chargeSummary = charges.length
    ? `Projected charge ${reservePercent(Math.min(...charges))} to ${reservePercent(Math.max(...charges))}`
    : "Charge projection unavailable";
  const priceGaps = prices.length && prices.length < points.length - 1 ? " · partial forecast" : "";
  const label = `${chargeSummary} from ${labels[0]} to ${labels[2]}. ${priceRange}${priceGaps}`;
  const heading = `${Number((horizon / 3600000).toFixed(1))}h tank outlook`;
  return `<figure class="reserve-chart"><figcaption>${heading}</figcaption>
    <svg viewBox="0 0 320 104" preserveAspectRatio="none" role="img" aria-label="${esc(label)}">
      <path class="guides" vector-effect="non-scaling-stroke" d="M2 2H318 M2 65H318 M2 72H318 M2 102H318 M160 2V102"/>
      ${heating ? `<path class="heat" d="${heating}"/>` : ""}
      ${floorY ? `<path class="floor" vector-effect="non-scaling-stroke" d="M2 ${floorY}H318"/>` : ""}
      ${chargePath.trim() ? `<path class="charge" vector-effect="non-scaling-stroke" d="${chargePath.trim()}"/>` : ""}
      ${isolatedCharges}
      ${pricePath.trim() ? `<path class="price" vector-effect="non-scaling-stroke" d="${pricePath.trim()}"/>` : ""}
    </svg>
    <div class="reserve-times">${labels.map(label => `<span>${esc(label)}</span>`).join("")}</div>
    <div class="reserve-key">
      <span class="${charges.length ? "charge" : ""}">${charges.length ? "Tank charge (0–100%)" : chargeSummary}</span>
      <span class="${prices.length ? "price" : ""}">${priceRange}${priceGaps}</span>
      ${heating ? '<span class="heat">Planned heating</span>' : ""}
      ${floorY ? `<span class="floor">${reservePercent(floor)} after-shower floor</span>` : ""}
    </div>
  </figure>`;
}

function reserveHtml(hass, r) {
  if (!r || typeof r !== "object" || Array.isArray(r)) return "";
  const lines = [];
  if (Object.hasOwn(RESERVE_STATUS, r.status)) {
    const warning = ["shortfall", "critical", "unavailable"].includes(r.status);
    const missing = r.shortfall_minutes;
    const shortfall = Number.isFinite(missing) && missing > 0 ? ` · ${fmtDuration(Math.ceil(missing))} of heating missing` : "";
    lines.push(`<div${warning ? ' class="reserve-warning"' : ""}>${RESERVE_STATUS[r.status]}${shortfall}</div>`);
  }

  const charge = reservePercent(r.charge_pct);
  const ready = reservePercent(r.ready_pct);
  const floor = reservePercent(r.floor_pct);
  if (charge || ready) {
    const parts = [charge && `Charge now ${charge}`, ready && `Preferred target ${ready}`].filter(Boolean);
    lines.push(`<div>${parts.join(" · ")}</div>`);
  } else if (["ok", "shortfall", "critical"].includes(r.status)) {
    lines.push("<div>Tank charge and required charge unavailable</div>");
  }
  const after = reservePercent(r.after_showers_pct);
  if (after) {
    const showers = Number.isInteger(r.showers) && r.showers >= 0
      ? `${r.showers} shower${r.showers === 1 ? "" : "s"}` : "showers";
    const use = reservePercent(r.shower_use_pct);
    if (use && floor) {
      lines.push(`<div>Allowance for ${showers} · ${use} of the tank, with ${floor} left afterward</div>`);
    }
    const comparison = floor && (r.after_showers_pct < r.floor_pct ? ` · below ${floor} floor` : ` · meets ${floor} floor`);
    lines.push(`<div>After ${showers} now, ${after} left${comparison}</div>`);
  } else if (floor) {
    lines.push(`<div>After-shower floor ${floor}</div>`);
  }
  const low = reservePercent(r.projected_low_pct);
  if (low) lines.push(`<div>Projected low before heating ${low}</div>`);
  const comfort = reservePercent(r.comfort_pct);
  const emergency = reservePercent(r.emergency_pct);
  if (comfort || emergency) {
    const limits = [comfort && `Comfort ${comfort}`, emergency && `Emergency ${emergency}`].filter(Boolean);
    lines.push(`<div>${limits.join(" · ")}</div>`);
  }

  const deadline = Date.parse(r.next_deadline);
  if (Number.isFinite(deadline)) {
    const reason = Object.hasOwn(RESERVE_REASON, r.reason) ? ` · ${RESERVE_REASON[r.reason]}` : "";
    lines.push(`<div>${r.reason === "economy" ? "Planned by" : "Mandatory deadline"} ${esc(reserveDateTime(hass, deadline))}${reason}</div>`);
  }
  const due = Date.parse(r.calibration_due);
  if (Number.isFinite(due)) lines.push(`<div>Calibration due ${esc(reserveDateTime(hass, due))}</div>`);
  const age = Number.isFinite(r.anchor_age_hours) && r.anchor_age_hours >= 0
    ? `Last tank calibration ${fmtDuration(r.anchor_age_hours * 60)} ago` : "";
  if (r.quality === "degraded") {
    lines.push(`<div class="reserve-warning">Reduced confidence in tank estimate${age ? ` · ${age}` : " · calibration age unavailable"}</div>`);
  } else if (age) {
    lines.push(`<div>${age}</div>`);
  }
  if (Number.isFinite(r.split_cost)) lines.push(`<div>Planning cost per extra run €${r.split_cost.toFixed(Number.isInteger(r.split_cost * 100) ? 2 : 3)}</div>`);
  if (typeof r.explanation === "string" && r.explanation.trim()) lines.push(`<div>${esc(r.explanation)}</div>`);
  const chart = reserveProjectionHtml(hass, r.projection, r.floor_pct);
  const settings = r.mode === "unified" && !["disabled", "unsupported"].includes(r.status)
    ? '<div class="reserve-settings">Reconfigure the load to set urgency, comfort and full-charge levels, maximum days between calibrations, the forecast horizon and splitting. Reconfigure the tank predictor to set the reserve shower count, litres per shower and after-shower goal.</div>' : "";
  return `<section class="reserve"><strong class="reserve-title">Hot water reserve</strong>
    ${lines.join("") || "<div>Reserve details unavailable</div>"}${chart}${settings}</section>`;
}

// A requested state is never evidence of a relay response or of heating.
function currentSummary(a, upcoming, advisory) {
  const next = upcoming.find(p => Date.parse(p.start) > Date.now());
  const current = upcoming.find(p => Date.parse(p.start) <= Date.now());
  if (advisory) return current ? "Suggested window now" :
    next ? `Suggested start ${fmtRelative(next.start)}` : "Advisory only";
  const label = decisionLabel(a);
  if (relayWarning(a)) {
    return `<span class="warning">${esc([label, decisionFacts(a)].filter(Boolean).join(" · ") || "Relay unknown")}</span>`;
  }
  const state = { heating:"Heating", idle:"Powered, idle", on:"Relay on", off:"Relay off" }[dotClass(a)] || "Relay unknown";
  let detail = label;
  if (!label || a.decision_rule === "idle") {
    detail = next ? `Next ${fmtRelative(next.start)}` :
      a.rationale?.skip_reason === "all_above_cap" && a.rationale.cap != null && !a.rationale.cap_qualifying_count ? "Above price cap" :
      !a.reserve?.projection?.length && a.rationale?.skip_reason === "already_satisfied" && a.target_minutes > 0 &&
      a.delivery_source !== "unavailable" && a.remaining_minutes < TAIL_DEADBAND_MIN ?
        (a.delivery_provisional ? "Target met (provisional)" : "Target met") : "";
  }
  return esc([state, detail].filter(Boolean).join(" · "));
}

// What is left of a period. The sensor keeps the real start of a run in progress.
// A suggestion is not a run: it always means the whole cycle.
function minutesLeft(p, advisory = false) {
  const start = Date.parse(p.start);
  return (Date.parse(p.end) - (advisory ? start : Math.max(start, Date.now()))) / 60000;
}

function periodDetails(p, cfg, sym) {
  const minutes = minutesLeft(p);
  // Older sensors supply only the average. Never overwrite an explicit null.
  const cost = p.est_cost === undefined && cfg.draw_kw > 0 && Number.isFinite(p.avg_cost)
    ? cfg.draw_kw * minutes / 60 * p.avg_cost : p.est_cost;
  const sources = { grid:"Grid", solar:"Solar", mixed:"Grid + solar" };
  const source = Object.hasOwn(sources, p.source) ? sources[p.source] : null;
  const estimate = Number.isFinite(cost) ? `Est. ${sym}${cost.toFixed(2)}` : "Cost unavailable";
  return `<div class="breakdown"><strong>${esc(source || "Source unknown")}</strong> · Average ${loadRate(sym, p.avg_cost)} · ${estimate}</div>`;
}

const SCHEDULE_CLOCK = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><circle cx="12" cy="12" r="8.5"/><path d="M12 7.5v5l3 2"/></svg>';
const SCHEDULE_LABEL = {
  scheduled:"Scheduled", paused:"Paused", waiting:"Waiting for a plan", partial:"Partially planned",
  complete:"Complete", expired:"Expired",
};

function scheduledActive(request) {
  return request && !["complete", "expired"].includes(request.status) && Date.parse(request.deadline) > Date.now();
}

// A datetime-local field has no offset. Resolve the wall time against HA's zone,
// including both offsets around a DST change, and reject skipped clock times.
function scheduledDeadline(value, zone) {
  const wall = Date.parse(`${value}:00Z`);
  if (!Number.isFinite(wall)) return null;
  const fmt = new Intl.DateTimeFormat("en-CA", {
    timeZone:zone, year:"numeric", month:"2-digit", day:"2-digit",
    hour:"2-digit", minute:"2-digit", hourCycle:"h23",
  });
  const wallAt = stamp => {
    const p = Object.fromEntries(fmt.formatToParts(stamp).map(({ type, value }) => [type, value]));
    return Date.parse(`${p.year}-${p.month}-${p.day}T${p.hour}:${p.minute}:00Z`);
  };
  const candidates = [-86400000, 0, 86400000].map(delta => {
    const probe = wall + delta;
    return wall - (wallAt(probe) - probe);
  }).filter(stamp => wallAt(stamp) === wall && stamp > Date.now());
  return candidates.length ? new Date(Math.min(...candidates)).toISOString() : null;
}

function scheduledDateText(hass, value) {
  const stamp = Date.parse(value);
  if (!Number.isFinite(stamp)) return "";
  return new Intl.DateTimeFormat(hass?.locale?.language || hass?.language, {
    timeZone:hass?.config?.time_zone, weekday:"short", month:"short", day:"numeric",
    hour:"numeric", minute:"2-digit", timeZoneName:"short",
  }).format(stamp);
}

function scheduledSummary(hass, request) {
  const { status, planned_minutes, shortfall_minutes, remaining_minutes, baseline_pct, projected_pct, extra_cost } = request;
  const facts = [];
  if (Number.isFinite(planned_minutes)) facts.push(`${fmtDuration(planned_minutes)} extra planned`);
  if (Number.isFinite(remaining_minutes)) facts.push(`${fmtDuration(remaining_minutes)} remaining`);
  const estimate = Number.isFinite(extra_cost) ? `${currencySymbol(hass)}${extra_cost.toFixed(2)}` : "unavailable";
  const charge = [baseline_pct, projected_pct].some(Number.isFinite)
    ? `<div>Tank by deadline · ${reservePercent(baseline_pct) || "—"} baseline → ${reservePercent(projected_pct) || "—"} with boost</div>` : "";
  const windows = (request.periods || []).map(p => {
    const start = scheduledDateText(hass, p.start);
    const duration = fmtDuration((Date.parse(p.end) - Date.parse(p.start)) / 60000);
    return `<div>${esc(start)} · +${esc(duration)}</div>`;
  }).join("");
  const short = shortfall_minutes > 0 ? `<div class="ls-schedule-short">${fmtDuration(shortfall_minutes)} short by the deadline</div>` : "";
  return `<div><strong>${esc(SCHEDULE_LABEL[status] || "Scheduled boost")}</strong> · ${esc(scheduledDateText(hass, request.deadline))}</div>
    ${facts.length ? `<div>${facts.join(" · ")}</div>` : ""}
    ${["complete","expired"].includes(status) ? "" : `<div>Estimated additional cost ${esc(estimate)}</div>`}${charge}${short}${windows}`;
}

function scheduledButton(entity, a, tiny = false) {
  if (!a.scheduled_boost_supported || a.config?.mode === "informational" || !a.config?.controlled_entity) return "";
  const active = scheduledActive(a.scheduled_boost);
  if (tiny && !active) return "";
  const label = active ? `Scheduled boost · ${SCHEDULE_LABEL[a.scheduled_boost.status] || "Active"}` : "Schedule a boost";
  return `<button type="button" class="ls-schedule-clock${active ? " active" : ""}${tiny ? " tiny" : ""}"
    data-action="scheduled-boost" data-entity="${esc(entity)}" title="${esc(label)}"
    aria-label="${esc(label)}" aria-haspopup="dialog">${SCHEDULE_CLOCK}</button>`;
}

const SCHEDULE_CSS = `
  .ls-schedule-clock { position:relative; display:inline-grid; place-items:center; box-sizing:border-box;
    width:32px; height:32px; flex:none; border:1px solid var(--divider-color,#8886); border-radius:50%;
    color:var(--secondary-text-color); background:transparent; padding:0; cursor:pointer; }
  .ls-schedule-clock:hover, .ls-schedule-clock.active { color:var(--primary-color); border-color:currentColor; }
  .ls-schedule-clock.active::after { content:""; position:absolute; width:6px; height:6px;
    border-radius:50%; background:currentColor; right:1px; top:1px; }
  .ls-schedule-clock svg { display:block; width:19px; height:19px; }
  .ls-schedule-clock.tiny { width:17px; height:17px; border:0; align-self:center; }
  .ls-schedule-clock.tiny svg { width:16px; height:16px; }
  .ls-schedule-clock.tiny::after { width:4px; height:4px; right:0; top:0; }
  .top:has(.ls-schedule-clock.tiny) .open { overflow:hidden; white-space:nowrap; text-overflow:ellipsis; }
  .ls-schedule-actions { display:flex; gap:5px; align-items:center; }
  .run.scheduled-extra .duration { color:var(--primary-color); font-weight:600; }
  .run.scheduled-extra .duration::after { content:"+ ›"; }
  .run.scheduled-extra[aria-expanded=true] .duration::after { content:"+ ⌄"; }
  .ls-schedule-dialog { box-sizing:border-box; width:min(440px,calc(100% - 32px)); max-height:calc(100% - 32px);
    padding:20px; border:1px solid var(--divider-color,#8885); border-radius:18px;
    background:var(--card-background-color,#fff); color:var(--primary-text-color,#202124);
    font:inherit; line-height:1.45; box-shadow:0 12px 40px #0005; }
  .ls-schedule-dialog::backdrop { background:#0008; }
  .ls-schedule-dialog header { display:flex; justify-content:space-between; align-items:center; gap:12px; }
  .ls-schedule-dialog h2 { font-size:1.25em; margin:0; }
  .ls-schedule-dialog .ls-schedule-name { color:var(--secondary-text-color); margin:0 0 12px; }
  .ls-schedule-dialog .ls-schedule-body { display:grid; gap:12px; }
  .ls-schedule-dialog .ls-schedule-row { display:flex; flex-wrap:wrap; gap:6px; }
  .ls-schedule-dialog fieldset { display:grid; gap:5px; border:0; margin:0; padding:0; min-width:0; }
  .ls-schedule-dialog legend { padding:0; margin-bottom:5px; font-weight:600; }
  .ls-schedule-dialog button, .ls-schedule-dialog input:not([type=checkbox]) { box-sizing:border-box;
    min-height:36px; border:1px solid var(--divider-color,#8886); border-radius:8px; padding:5px 10px;
    font:inherit; color:inherit; background:var(--card-background-color,#fff); }
  .ls-schedule-dialog button { cursor:pointer; text-align:center; }
  .ls-schedule-dialog button[aria-pressed=true] { border-color:var(--primary-color); color:var(--primary-color); }
  .ls-schedule-dialog .ls-schedule-primary { background:var(--primary-color,#147aa9); color:var(--text-primary-color,#fff); border-color:transparent; }
  .ls-schedule-dialog button:disabled { opacity:.55; cursor:default; }
  .ls-schedule-dialog .ls-schedule-summary { border-radius:9px; padding:9px 11px;
    background:color-mix(in srgb,var(--primary-text-color,#222) 6%,transparent); }
  .ls-schedule-dialog .ls-schedule-short, .ls-schedule-dialog .ls-schedule-error { color:var(--error-color,#b3261e); }
  .ls-schedule-dialog footer { display:flex; flex-wrap:wrap; justify-content:flex-end; gap:6px; }
`;

class ScheduledBoostControls {
  constructor(host) {
    this.host = host;
  }

  get hass() { return this.host._hass; }
  get attributes() { return this.hass.states[this.entity]?.attributes || {}; }
  get active() { return scheduledActive(this.request); }

  open(entity, effective, container) {
    if (this.dialog?.open) return;
    this.entity = entity;
    const a = this.attributes;
    if (!a.scheduled_boost_supported) return;
    this.request = a.scheduled_boost;
    this.source = JSON.stringify(this.request);
    this.effective = Math.max(15, Math.min(1440, Math.round(effective / 15) * 15));
    this.mode = this.request ? "manage" : "new";
    this.resetForm();
    const dialog = this.dialog = document.createElement("dialog");
    dialog.className = "ls-schedule-dialog";
    dialog.setAttribute("aria-label", "Scheduled boost");
    dialog.addEventListener("close", () => {
      if (this.dialog !== dialog) return;
      this.disconnect();
      const selector = '[data-action="scheduled-boost"]';
      const buttons = [...container.querySelectorAll(selector)].filter(button => button.dataset.entity === entity);
      (buttons.find(button => !button.classList.contains("tiny")) || buttons[0])?.focus({ preventScroll:true });
    });
    dialog.addEventListener("cancel", event => { if (this.busy) event.preventDefault(); });
    dialog.addEventListener("click", event => {
      const button = event.target.closest("[data-schedule]");
      if (button && !button.disabled) this.handle(button.dataset.schedule, button.dataset.value);
    });
    dialog.addEventListener("input", event => this.input(event.target));
    container.appendChild(dialog);
    this.render();
    dialog.showModal();
  }

  disconnect() {
    this.dialog?.remove();
    this.dialog = null;
    this.busy = false;
  }

  update() {
    if (!this.dialog) return;
    const a = this.attributes;
    const source = JSON.stringify(a.scheduled_boost);
    if (this.source === source) return;
    this.source = source;
    this.request = a.scheduled_boost;
    if (this.mode === "manage" && !this.busy) this.render();
  }

  resetForm() {
    const now = Date.now();
    this.nextEnd = this.attributes.periods?.find(p => Date.parse(p.end) > now && Date.parse(p.start) < Date.parse(p.end))?.end;
    this.kind = "minutes";
    this.amount = this.effective;
    this.amountOption = [30, 60, 120].includes(this.amount) ? String(this.amount) : "custom";
    this.deadlineOption = Date.parse(this.nextEnd) - now <= 72 * 3600000 ? "next" : "24";
    this.customDeadline = "";
    this.override = false;
    this.preview = null;
    this.pendingData = null;
    this.error = "";
  }

  input(target) {
    if (target.name === "amount") this.amount = target.valueAsNumber;
    else if (target.name === "deadline") this.customDeadline = target.value;
    else if (target.name === "override") this.override = target.checked;
  }

  data() {
    const amount = this.amount;
    if (!Number.isFinite(amount) || (this.kind === "minutes" ? amount < 15 || amount > 1440 || amount % 15 : amount <= 0 || amount > 100)) {
      throw new Error(this.kind === "minutes" ? "Enter 15 to 1440 minutes in 15-minute steps." : "Enter a charge above 0% and up to 100%.");
    }
    let deadline;
    if (this.mode === "add") deadline = this.request?.deadline;
    else if (this.deadlineOption === "next") deadline = this.nextEnd;
    else if (this.deadlineOption === "custom") deadline = scheduledDeadline(this.customDeadline, this.hass.config?.time_zone);
    else deadline = new Date(Date.now() + Number(this.deadlineOption) * 3600000).toISOString();
    const lead = Date.parse(deadline) - Date.now();
    if (!(lead > 0)) throw new Error("Choose a future deadline that exists in the Home Assistant time zone.");
    if (lead > 72 * 3600000) throw new Error("Choose a deadline within 72 hours.");
    return { [this.kind]:amount, deadline, replace:this.mode === "replace", override_cap:this.override };
  }

  async handle(action, value) {
    if (!this.dialog || this.busy) return;
    this.error = "";
    if (action === "close") { this.dialog.close(); return; }
    if (["add", "replace", "new"].includes(action)) {
      this.mode = action;
      this.resetForm();
      if (action === "add") this.override = this.request?.override_cap === true;
    } else if (action === "edit") {
      this.preview = this.pendingData = null;
    } else if (action === "manage") {
      this.mode = "manage";
      this.preview = this.pendingData = null;
    } else if (action === "kind") {
      this.kind = value;
      this.amountOption = value === "minutes" ? ([30, 60, 120].includes(this.effective) ? String(this.effective) : "custom") : "90";
      this.amount = value === "minutes" ? this.effective : 90;
    } else if (action === "amount") {
      this.amountOption = value;
      if (value !== "custom") this.amount = Number(value);
    } else if (action === "deadline") {
      this.deadlineOption = value;
    } else if (action === "cancel-confirm") {
      this.mode = "cancel";
    } else {
      await this.submit(action, value);
    }
    if (this.dialog) this.render(action, value);
  }

  async submit(action, value) {
    const dialog = this.dialog;
    const operation = { preview:"schedule_boost", confirm:"schedule_boost", adjust:"adjust_scheduled_boost", cancel:"cancel_scheduled_boost" }[action];
    if (!operation) return;
    try {
      let data = {};
      if (action === "preview") {
        this.pendingData = this.data();
        data = { ...this.pendingData, preview:true };
      } else if (action === "confirm") {
        if (!this.preview || !this.pendingData) return;
        data = this.pendingData;
      } else if (action === "adjust") data = { minutes:Number(value) };
      this.busy = true;
      this.render();
      const result = await this.hass.callWS({
        type:"call_service", domain:"load_scheduler", service:operation,
        target:{ entity_id:this.entity }, service_data:data, return_response:true,
      });
      if (this.dialog !== dialog) return;
      const responses = Object.values(result?.response?.scheduled_boost || {});
      const response = responses[0];
      if (responses.length !== 1 || (action === "preview" && !response)) {
        throw new Error("Scheduled boost status could not be confirmed.");
      }
      if (action === "preview") this.preview = response;
      else {
        this.request = response;
        this.mode = "manage";
        this.preview = this.pendingData = null;
      }
    } catch (error) {
      if (this.dialog === dialog) this.error = error?.message || "Could not update scheduled boost.";
    } finally {
      if (this.dialog === dialog) this.busy = false;
    }
  }

  button(action, label, { value = "", selected, primary, disabled } = {}) {
    return `<button type="button" data-schedule="${action}" data-value="${esc(value)}"
      ${selected === undefined ? "" : `aria-pressed="${selected}"`} ${primary ? 'class="ls-schedule-primary"' : ""}
      ${this.busy || disabled ? "disabled" : ""}>${esc(label)}</button>`;
  }

  form() {
    const b = (...args) => this.button(...args);
    const row = children => `<div class="ls-schedule-row">${children}</div>`;
    const group = (name, children) => `<fieldset${this.busy ? " disabled" : ""}><legend>${name}</legend>${children}</fieldset>`;
    const option = (action, value, label, selected, disabled) => b(action, label, { value, selected:value === selected, disabled });
    const charge = this.kind === "charge_pct";
    const add = this.mode === "add";
    const kinds = this.attributes.scheduled_charge_supported && !add ? group("Boost type", row(
      option("kind", "minutes", "Extra runtime", this.kind) + option("kind", "charge_pct", "Tank charge", this.kind)
    )) : "";
    const amounts = (charge ? ["90", "100"] : ["30", "60", "120"]).map(v => option(
      "amount", v, charge ? `${v}%` : `+${v}m`, this.amountOption
    )).join("") + option("amount", "custom", "Custom", this.amountOption);
    const number = this.amountOption === "custom" ? `<input type="number" name="amount"
      aria-label="${charge ? "Tank charge percent" : "Extra runtime in minutes"}" min="${charge ? 1 : 15}"
      max="${charge ? 100 : 1440}" step="${charge ? "any" : 15}" value="${Number.isFinite(this.amount) ? this.amount : ""}">` : "";
    const amount = group(charge ? "Charge by deadline" : "Extra runtime", row(amounts) + number);
    const deadline = add ? `<div>Same deadline · ${esc(scheduledDateText(this.hass, this.request?.deadline))}</div>` : group("Deadline", row(
      option("deadline", "next", "Next run end", this.deadlineOption, !(Date.parse(this.nextEnd) - Date.now() <= 72 * 3600000)) +
      option("deadline", "12", "In 12h", this.deadlineOption) + option("deadline", "24", "In 24h", this.deadlineOption) +
      option("deadline", "custom", "Custom", this.deadlineOption)
    ) + (this.deadlineOption === "custom" ? `<label>Home Assistant time (${esc(this.hass.config?.time_zone || "local")})
      <input type="datetime-local" name="deadline" value="${esc(this.customDeadline)}"></label>` : ""));
    const cap = Number.isFinite(this.attributes.config?.cap) && !add ? `<label><input type="checkbox" name="override" ${this.override ? "checked" : ""}
      ${this.busy ? "disabled" : ""}> Allow runs above the price cap</label>` : "";
    return `${kinds}${amount}${deadline}${cap}<footer>${this.active ? b("manage", "Back") : ""}${b("preview", "Preview", { primary:true })}</footer>`;
  }

  render(action, value) {
    const dialog = this.dialog;
    const b = (...args) => this.button(...args);
    let body;
    if (this.mode === "cancel") {
      body = `<div>Cancel this scheduled boost?</div><footer>${b("manage", "Back")}${b("cancel", "Cancel boost", { primary:true })}</footer>`;
    } else if (this.mode === "manage") {
      const summary = this.request ? scheduledSummary(this.hass, this.request) : "No scheduled boost.";
      const goal = this.request?.minutes != null ? `+${fmtDuration(this.request.minutes)} requested` :
        Number.isFinite(this.request?.charge_pct) ? `${reservePercent(this.request.charge_pct)} requested` : "";
      const activeMinutes = this.active && this.request.minutes != null;
      body = `<div class="ls-schedule-summary">${goal ? `<div>${goal}</div>` : ""}${summary}</div>
        <div class="ls-schedule-row">${activeMinutes ? b("adjust", "−15m", { value:-15, disabled:this.request.minutes <= 15 }) +
          b("adjust", "+15m", { value:15, disabled:this.request.minutes >= 1440 }) : ""}
        ${activeMinutes ? b("add", "Add runtime") : ""}
        ${this.active ? b("replace", "Replace") + b("cancel-confirm", "Cancel boost") : b("new", "Schedule a boost", { primary:true })}</div>`;
    } else if (this.preview) {
      const label = { add:"Add runtime", replace:"Replace boost" }[this.mode] || "Schedule boost";
      body = `<div class="ls-schedule-summary">${scheduledSummary(this.hass, this.preview)}</div>
        <footer>${b("edit", "Edit")}${b("confirm", label, { primary:true })}</footer>`;
    } else {
      body = this.form();
    }
    const focused = dialog.querySelector(":focus");
    const focusAction = action || focused?.dataset?.schedule;
    const focusValue = value ?? focused?.dataset?.value;
    const name = this.host._entities().find(item => item.entity === this.entity)?.name ||
      (this.attributes.friendly_name || this.entity).replace(/\s*schedule$/i, "");
    dialog.innerHTML = `<header><h2>Scheduled boost</h2>${b("close", "Close")}</header>
      <p class="ls-schedule-name">${esc(name)}</p><div class="ls-schedule-body">${body}
      ${this.busy ? '<div role="status">Updating…</div>' : ""}
      ${this.error ? `<div class="ls-schedule-error" role="alert">${esc(this.error)}</div>` : ""}</div>`;
    if (!dialog.open || this.busy) return;
    const buttons = [...dialog.querySelectorAll("button:enabled")];
    const same = buttons.find(button => button.dataset.schedule === focusAction && button.dataset.value === focusValue);
    const custom = value === "custom" && ["amount", "deadline"].includes(action) ? dialog.querySelector(`[name="${action}"]`) : null;
    (custom || same || buttons.find(button => button.classList.contains("ls-schedule-primary")) || buttons[0])?.focus();
  }
}

const CARD_CSS = `
  .title { font-weight: 600; font-size: 0.92em; padding: 0 2px 7px; }
  .hint { color: var(--secondary-text-color); padding: 4px 2px; font-size: 0.82em; }
  :host { display:block; }
  .grid { display:grid; gap:8px; grid-template-columns:repeat(auto-fill, minmax(min(100%, 138px), 1fr)); }
  .tile, .detail { position:relative; min-width:0; container-type:inline-size; font-variant-numeric:tabular-nums; }
  .tile:not(.missing):hover, .tile.selected { --ha-card-border-color:var(--primary-color); }
  .tile.selected { box-shadow:0 0 0 1px var(--primary-color); }
  .tile.missing { color:var(--error-color); padding:8px; font-size:.85em; overflow-wrap:anywhere; }
  button { font:inherit; appearance:none; padding:0; margin:0; background:none; color:inherit;
    border:0; text-align:inherit; cursor:pointer; touch-action:manipulation; }
  button:focus-visible { outline:2px solid var(--primary-color); outline-offset:1px; }
  .ti { display:grid; grid-template-columns:minmax(0,1fr) 39px; gap:1px 6px; align-items:center;
    padding:5px 9px 8px; min-height:57px; align-content:start; }
  .top { grid-column:1/-1; display:flex; align-items:baseline; gap:3px; min-width:0; }
  .open { flex:1; min-width:0; line-height:17px; font-weight:600; font-size:max(13px,.9em);
    overflow-wrap:anywhere; }
  /* A single native button covers the tile. Power and tank are independent
     siblings above that hit area, never nested inside another control. */
  .open::after { content:""; position:absolute; inset:0; border-radius:var(--ha-card-border-radius,12px); }
  .open:focus-visible { outline-offset:0; }
  .values { display:flex; align-items:flex-start; flex-wrap:wrap; gap:2px 6px; min-width:0; }
  .metric { flex:1 0 auto; display:grid; gap:1px; max-width:100%; overflow-wrap:anywhere; }
  .lk, .pct, .flag, .muted { font-size:max(11px,.76em); line-height:1.28; color:var(--secondary-text-color); }
  .lv { font-weight:500; line-height:1.3; font-size:max(12px,.9em); }
  .next { grid-column:1/-1; display:flex; justify-content:space-between; gap:4px; padding-top:3px; }
  .when { text-align:right; display:grid; overflow-wrap:anywhere; }
  .next .lv { font-size:max(12px,.82em); }
  .flag { grid-column:1/-1; color:var(--primary-color); overflow-wrap:anywhere; }
  .warning { color:var(--warning-color,#ec9400); font-weight:600; }
  .toggle { position:relative; grid-column:2; grid-row:2; display:grid; place-items:center;
    justify-self:center; width:39px; height:39px; box-sizing:border-box; border-radius:50%;
    border:1.5px solid var(--divider-color,rgba(127,127,127,.45)); color:var(--secondary-text-color);
    transition:background .15s, border-color .15s; }
  .toggle::before { content:""; position:absolute; inset:-4px; border-radius:50%; }
  .toggle svg { width:18px; height:18px; }
  .toggle.heating { background:#ff9800; border-color:#ff9800; color:white; animation:ls-glow 1.5s ease-in-out infinite; }
  .toggle.idle { background:#ffe082; border-color:#ffe082; color:#333; }
  .toggle.on { background:var(--success-color,#4caf50); border-color:var(--success-color,#4caf50); color:white; }
  .toggle:enabled:hover { border-color:var(--primary-color); }
  .toggle.unknown { cursor:default; border-style:dashed; }
  .tank .pct { display:block; }
  .tank .bar { position:absolute; left:14px; right:14px; bottom:3px; height:3px;
    background:color-mix(in srgb,var(--secondary-text-color) 18%,transparent);
    border-radius:3px; overflow:hidden; }
  .tank .fill { position:relative; height:100%; border-radius:inherit;
    background:linear-gradient(90deg,var(--tank-color) calc(100% - 12px),transparent); }
  @container (max-width:155px) {
    .ti { padding-inline:6px; }
    .values { gap:2px 4px; }
    .lv { font-size:12px; }
    .open { font-size:13px; }
  }
  @container (max-width:141px) {
    .open { font-size:12px; letter-spacing:-.08px; }
  }
  @container (max-width:133px) {
    .ti { grid-template-columns:minmax(0,1fr) 39px; }
    .values { display:grid; }
    .metric { display:flex; flex-wrap:wrap; justify-content:space-between; }
  }
  .tank { z-index:1; }
  .tank:focus-visible .bar { outline:2px solid var(--primary-color); }

  /* Discreet slow shimmer while the tank is actively charging. */
  .tank .fill.charging::after { content: ""; position: absolute; inset: 0;
          background: repeating-linear-gradient(90deg, transparent 0, transparent 12px,
            rgba(255,255,255,0.12) 12px, rgba(255,255,255,0.12) 24px);
          background-size: 24px 100%; animation: ls-tank-shimmer 3s linear infinite; }
  @keyframes ls-tank-shimmer {
    0% { background-position: 0 0; }
    100% { background-position: 24px 0; }
  }
  @media (prefers-reduced-motion: reduce) {
    .tank .fill.charging::after { animation: none; }
  }
  .detail { display:block; margin-top:8px; }
  .detail-body { padding:7px 13px; font-size:max(12px,.86em); }
  .detail-head { display:grid; grid-template-columns:minmax(0,1fr) auto 44px;
    column-gap:6px; align-items:center; margin-right:-9px; }
  .detail-name { display:flex; align-items:center; gap:6px; font-size:1.2em; font-weight:600;
    line-height:1.3; min-height:24px; overflow-wrap:anywhere; }
  .info { color:var(--secondary-text-color); font-size:.95em; }
  .detail-name:hover, .inspect:hover { color:var(--primary-color); }
  .close { display:grid; place-items:center; height:44px; width:44px; font-size:21px; color:var(--secondary-text-color); }
  .state { display:flex; align-items:center; flex-wrap:wrap; gap:0 6px; color:var(--secondary-text-color); line-height:1.4; }
  .inspect { color:var(--primary-color); font-weight:500; min-height:24px; }
  .inspect::after { content:""; display:inline-block; width:6px; height:6px; border:solid currentColor;
    border-width:0 1.5px 1.5px 0; transform:translateY(-2px) rotate(45deg); margin-left:6px; }
  .inspect[aria-expanded=true]::after { transform:translateY(1px) rotate(225deg); }
  .detail .boost-button, .detail .boost-status { font-size:1.06em; }
  .detail .boost-caption, .detail .boost-error { font-size:1em; }
  .detail-side { min-width:0; }
  .detail-side:has(.boost-running, .boost-error) { grid-row:2; grid-column:1/-1; margin:4px 9px 5px 0; }
  .detail-side .boost-running { display:grid; grid-template-columns:minmax(0,1fr) auto; gap:0 6px; align-items:center; }
  .detail-side .boost-actions { grid-column:2; grid-row:1 / 3; margin-top:0; gap:5px; }
  .detail-side .boost-progress, .detail-side .boost-error { grid-column:1/-1; }
  .detail-side:has(.boost-running, .boost-error) + .close, .identity + .close { grid-column:3; grid-row:1; }
  .reason, .breakdown { border-radius:8px; background:color-mix(in srgb,var(--primary-text-color) 5%,transparent);
    padding:7px 9px; line-height:1.45; color:var(--secondary-text-color); overflow-wrap:anywhere; }
  .reason { margin:5px 0 7px; }
  .reason strong, .breakdown strong { color:var(--primary-text-color); font-weight:500; }
  .reason div + div { margin-top:3px; }
  .shortfall { margin-top:5px; font-size:max(12px,.85em); line-height:1.35; }
  .plan { border-top:1px solid var(--divider-color,#8884); margin-top:6px; padding-top:6px; }
  .plan-head { display:flex; justify-content:space-between; align-items:baseline; flex-wrap:wrap;
    gap:0 6px; line-height:1.5; margin-bottom:3px; }
  .total, .empty, .end-day, .run .day, .run .duration, .arrow { color:var(--secondary-text-color); }
  .run { display:grid; grid-template-columns:3em 6.3em 2em minmax(0,1fr) auto auto;
    align-items:center; padding:2px 5px; width:calc(100% + 10px); margin:1px -5px; box-sizing:border-box;
    border-radius:7px; min-height:24px; line-height:1.4; }
  .run .duration { min-width:3em; text-align:right; }
  .run .tag { font-weight:500; font-size:max(11px,.92em); margin-right:6px; }
  .run.nearest, .run:hover, .run[aria-expanded=true] { background:color-mix(in srgb,var(--primary-color) 13%,transparent); }
  .nearest .day, .nearest .tag { color:var(--primary-color); font-weight:500; }
  .run .duration::after { content:"›"; padding-left:6px; display:inline-block; }
  .run[aria-expanded=true] .duration::after { content:"⌄"; }
  @container (max-width:400px) {
    .detail-body { padding-inline:10px; }
    .detail-head { column-gap:3px; }
    .detail-name { font-size:1.1em; }
    .detail .boost-button { padding-inline:9px; font-size:1em; }
    .detail-side .boost-running { display:flex; gap:4px; }
    .run { grid-template-columns:2.6em 5.7em 1.5em minmax(0,1fr) auto auto; }
    .run .tag { margin-right:2px; }
  }
  @container (max-width:350px) {
    .identity { display:contents; }
    .state { grid-row:2; grid-column:1/-1; }
    .detail-side:has(.boost-running, .boost-error) { grid-row:3; }
    .detail-name { grid-column:1/3; }
    .detail-head:has(.boost-control:not(.boost-running)) .detail-name { grid-column:1; }
    .run { grid-template-columns:2.6em 5.5em 1.2em minmax(0,1fr) auto; }
    .run .tag { display:none; }
  }
  @container (max-width:260px) {
    .detail-head { display:flex; flex-wrap:wrap; }
    .identity { display:block; width:calc(100% - 50px); }
    .close { order:1; }
    .detail-side { order:2; flex-basis:100%; }
    .run { display:flex; flex-wrap:wrap; gap:0 6px; }
  }
  @media (pointer:coarse) {
    .detail-name, .inspect, .run, .history-toggle { min-height:34px; }
  }
  @media (prefers-reduced-motion:reduce) { .toggle.heating { animation:none; } }

  @keyframes ls-glow {
    0%, 100% { box-shadow: 0 0 0 0 rgba(255,152,0,0.5); }
    50% { box-shadow: 0 0 8px 3px rgba(255,152,0,0.6); }
  }
`;

class LoadSchedulerCard extends HTMLElement {
  // `entities` is optional now (auto-discovered when omitted) so the UI editor
  // can start from an empty config without throwing.
  setConfig(config) {
    this._config = config || {};
    // Stringified once here, not on every `set hass` in _signature.
    this._configJson = JSON.stringify(this._config);
    this._sig = null;
    this._selected = null; // entity id whose schedule the shared panel shows
    this._resetDetails();
  }

  set hass(hass) {
    this._hass = hass;
    boostControls(this).update(hass);
    this._scheduledUI?.update();
    if (this._selected && this._historySource && this.isConnected) {
      const key = this._historyKey(this._historyEntities(this._selected), this._historyHours());
      if (key !== this._historySource) this._loadHistory(this._selected);
    }
    this._render();
  }

  connectedCallback() {
    if (this._hass) boostControls(this).update(this._hass);
    if (this._selected) {
      this._loadHistory(this._selected);
      this._armCollapse();
    }
    this._render();
  }

  disconnectedCallback() {
    this._historyRequest = null;
    this._scheduledUI?.disconnect();
    this._boostUI?.disconnect();
    if (this._timer) {
      clearTimeout(this._timer);
      this._timer = null;
    }
  }

  // Normalised, ordered list of {entity, name?}. Accepts both the bare-string
  // and the {entity, name} object form in config; order is the render order.
  _entities() {
    const list = Array.isArray(this._config.entities) ? this._config.entities : null;
    const raw = list && list.length ? list : discoverScheduleEntities(this._hass);
    return raw
      .map((e) => (typeof e === "string" ? { entity: e } : e))
      .filter((e) => e && e.entity);
  }

  getCardSize() {
    return 2 + Math.ceil((this._entities().length || 1) / 2);
  }

  // Sections (grid) view: resizable; tiles want a little width to read well.
  getGridOptions() {
    return { columns: 12, min_columns: 4, rows: "auto" };
  }

  static getConfigElement() {
    return document.createElement("load-scheduler-card-editor");
  }

  static getStubConfig(hass) {
    return { entities: discoverScheduleEntities(hass) };
  }

  // The displayed target — read the sibling `number` so it honours the load's
  // configured unit (minutes shown as a duration, kWh shown as kWh).
  _targetText(entityId, a) {
    const ctl = loadControls(this._hass, entityId);
    if (ctl.target) {
      const ts = this._hass.states[ctl.target];
      if (ts && ts.state != null && ts.state !== "unknown" && ts.state !== "unavailable") {
        const unit = ts.attributes.unit_of_measurement || "";
        const num = parseFloat(ts.state);
        if (unit === "min" || unit === "minutes") return num > 0 ? fmtDuration(num) : "—";
        return esc(`${ts.state}${unit ? " " + unit : ""}`);
      }
    }
    const t = a.target_minutes || 0;
    return t > 0 ? fmtDuration(t) : "—";
  }

  // Optional thin charge bar for an external tank sensor (0–100 %). Renders
  // nothing (zero height) unless `item.tank_charge` names an entity that exists
  // with a finite numeric state. `a` is the schedule sensor's attributes — its
  // `heating` flag drives the charging shimmer.
  _tankBar(item, a) {
    if (!item.tank_charge) return "";
    const ts = this._hass.states[item.tank_charge];
    if (!ts) return "";
    const num = Number(ts.state);
    if (ts.state == null || !String(ts.state).trim() || !Number.isFinite(num)) return "";
    const pct = Math.max(0, Math.min(100, num));
    // Continuous red→green hue; saturation high (≈90%) near empty, muted
    // (≈35%) toward full, so a full tank reads quiet and a near-empty one alarms.
    const hue = pct * 1.2;
    const sat = 90 - pct * 0.55;
    const color = `hsl(${hue.toFixed(0)}, ${sat.toFixed(0)}%, 48%)`;
    const ta = ts.attributes || {};
    const charging = a.heating === true;
    let tip = `Estimated tank charge now · ${Math.round(pct)}%`;
    if (typeof ta.showers_left === "number" && isFinite(ta.showers_left)) {
      tip += ` · ~${Math.round(ta.showers_left)} showers left`;
    }
    if (ta.calibrated === false) tip += " (calibrating…)";
    return `<button type="button" class="tank" data-action="more-info" data-entity="${esc(
      item.tank_charge,
    )}" title="${esc(tip)}" aria-label="${esc(tip)}">
      <div class="bar"><div class="fill${charging ? " charging" : ""}" style="width:${pct.toFixed(
        0,
      )}%; --tank-color:${color}"></div></div>
      <span class="pct">${Math.round(pct)}%</span>
    </button>`;
  }

  _power(entity, status) {
    if (!status || status === "unknown") {
      return `<button type="button" class="toggle unknown" disabled title="${DOT_LABEL.unknown}"
        aria-label="${DOT_LABEL.unknown}">${POWER_SVG}</button>`;
    }
    const on = status !== "off";
    const action = on ? "Turn off" : "Turn on";
    return `<button type="button" class="toggle ${status}" data-action="toggle"
      data-entity="${esc(entity)}" data-on="${on}" aria-pressed="${on}"
      title="${DOT_LABEL[status]} · ${action}" aria-label="${action} ${esc(entity)}">${POWER_SVG}</button>`;
  }

  _tile(item) {
    const id = item.entity;
    const st = this._hass.states[id];
    if (!st) return `<ha-card class="tile missing">${esc(item.name || id)} (unavailable)</ha-card>`;
    const a = st.attributes || {};
    const c = a.config || {};
    const scheduled = Array.isArray(a.periods) && c.mode;
    const name = item.name || (scheduled ? (a.friendly_name || id).replace(/\s*schedule$/i, "") : a.friendly_name || id);
    const metric = (label, value) => `<div class="metric"><span class="lk">${label}</span><span class="lv">${value}</span></div>`;
    const selected = this._selected === id;
    let toggle = "", body = "", flag = "";
    if (!scheduled) {
      if (st.state === "on" || st.state === "off") {
        toggle = this._power(id, st.state);
        if (st.state === "on" && Number.isFinite(Date.parse(st.last_changed))) {
          body = metric("On for", fmtDuration(Math.max(0, Date.now() - Date.parse(st.last_changed)) / 60000));
        }
      } else {
        body = `<span class="muted">${esc(st.state)}</span>`;
      }
    } else if (c.mode === "informational" || !c.controlled_entity) {
      const t = Date.parse(st.state);
      const when = Number.isFinite(t) ? `${cardFormat(this._hass, t, "day")} ${cardClock(this._hass, t)}` : "";
      body = when ? `<span class="lk">Next</span><span class="when"><span class="lv">${esc(when)}</span>
        <span class="muted">${esc(fmtRelative(st.state))}</span></span>` : `<span class="muted">No run scheduled</span>`;
    } else {
      toggle = this._power(c.controlled_entity, dotClass(a));
      const today = a.delivery_source === "unavailable" || !Number.isFinite(a.delivered_minutes)
        ? "—" : fmtDuration(a.delivered_minutes);
      const warning = dayWarning(a);
      const mark = warning ? `<span class="warning" role="img" aria-label="${esc(warning)}" title="${esc(warning)}"> !</span>` : "";
      let goal;
      if (a.reserve?.projection?.length) {
        const now = Date.now();
        const run = a.periods.find(p => Date.parse(p.end) > now);
        const running = run && Date.parse(run.start) <= now;
        const time = run && Date.parse(running ? run.end : run.start);
        const clock = Number.isFinite(time) ? esc(cardClock(this._hass, time)) : "—";
        goal = metric(running ? "Until" : "Next", clock + mark);
      } else {
        goal = metric("Target", this._targetText(id, a) + mark);
      }
      body = goal + metric("Today", today);
      flag = tileStatus(a);
    }
    return `<ha-card class="tile${scheduled ? "" : " basic"}${selected ? " selected" : ""}" data-tile="${esc(id)}">
      <div class="ti">
        <div class="top">
          <button type="button" class="open" data-action="select" data-entity="${esc(id)}"
            aria-expanded="${selected}" title="${esc(name)}">${esc(name)}</button>
          ${this._tankBar(item, a)}${scheduledButton(id, a, true)}
        </div>
        <div class="${toggle ? "values" : "next"}">${body}</div>
        ${toggle}${flag}
      </div>
    </ha-card>`;
  }

  _plan(a, periods, sym, advisory) {
    const now = Date.now();
    const rows = periods.map((p, index) => {
      const start = Date.parse(p.start), end = Date.parse(p.end);
      const differentDay = cardFormat(this._hass, start, "date") !== cardFormat(this._hass, end, "date");
      const rollover = differentDay ? ` <span class="end-day">${cardFormat(this._hass, end, "day")}</span>` : "";
      const key = `${start}/${end}`;
      const expanded = key === this._periodOpen;
      const extra = !advisory && p.scheduled_boost_minutes > 0;
      const marker = extra ? `Scheduled boost adds ${fmtDuration(p.scheduled_boost_minutes)}` : "";
      const tag = index === 0 && start > now ? "Next" : "";
      return `<button type="button" class="run${tag ? " nearest" : ""}${extra ? " scheduled-extra" : ""}" data-action="period"
        data-period="${key}" aria-expanded="${expanded}">
        <span class="day">${cardFormat(this._hass, start, "day")}</span>
        <span>${start <= now ? "Now" : cardClock(this._hass, start)}</span><span class="arrow">→</span>
        <span>${cardClock(this._hass, end)}${rollover}</span><span class="tag">${tag}</span>
        <span class="duration"${extra ? ` title="${marker}"` : ""}>${fmtDuration(minutesLeft(p, advisory))}${extra ? `<span class="boost-sr"> · ${marker}</span>` : ""}</span>
      </button>${expanded ? periodDetails(p, a.config, sym) : ""}`;
    }).join("");
    const totals = [];
    if (periods.length) {
      // If the card outlives a plan refresh, never include elapsed rows in the displayed total.
      const all = periods.length === a.periods.length;
      const minutes = periods.reduce((n,p) => n + minutesLeft(p, advisory), 0);
      const days = all ? dayTotals(a) : [];
      totals.push(...days);
      if (days.length !== 1) totals.push(`${fmtDuration(minutes)} total`);
      const cost = all ? a.est_cost : periods.every(p => Number.isFinite(p.est_cost))
        ? periods.reduce((n,p) => n + p.est_cost, 0) : null;
      if (Number.isFinite(cost)) totals.push(`Est. ${sym}${cost.toFixed(2)}`);
    }
    const warning = dayWarning(a);
    return `<div class="plan"><div class="plan-head"><strong>${advisory ? "Suggested runs" : "Planned runs"}</strong>
      <span class="total">${totals.join(" · ")}</span></div>
      ${warning ? `<div class="shortfall warning">${esc(warning)}</div>` : ""}
      ${rows || '<div class="empty">No runs scheduled.</div>'}</div>`;
  }

  _detail() {
    if (!this._selected) return "";
    const st = this._hass.states[this._selected];
    if (!st) return "";
    const a = st.attributes || {};
    const c = a.config || {};
    const item = this._entities().find(e => e.entity === this._selected);
    const name = item?.name || (a.friendly_name || this._selected).replace(/\s*schedule$/i, "");
    const scheduled = Array.isArray(a.periods) && c.mode;
    const advisory = c.mode === "informational" || !c.controlled_entity;
    const sym = currencySymbol(this._hass);
    let status = esc(st.state), reason = "", plan = "", boost = "";
    if (scheduled) {
      const periods = a.periods.filter(p => Date.parse(p.start) < Date.parse(p.end) && Date.parse(p.end) > Date.now());
      status = currentSummary(a, periods, advisory) +
        `<button type="button" class="inspect" data-action="why" aria-expanded="${!!this._whyOpen}">Why?</button>`;
      if (this._whyOpen) {
        const facts = [decisionLabel(a), decisionFacts(a)].filter(Boolean).join(" · ");
        const decision = facts && !relayWarning(a) ? `<div><strong>${esc(facts)}</strong></div>` : "";
        reason = `<div class="reason">${decision}<div>${rationaleText(a, sym)}</div>${priceReason(a, sym)}${reserveHtml(this._hass, a.reserve)}</div>`;
      }
      plan = this._plan(a, periods, sym, advisory);
      if (!advisory) boost = this._boostHtml(item, a);
    }
    return `<ha-card class="detail"><div class="detail-body">
      <div class="detail-head">
        <div class="identity">
          <button type="button" class="detail-name" data-action="more-info" data-entity="${esc(c.controlled_entity || this._selected)}">
            ${esc(name)}<span class="info" aria-hidden="true">ⓘ</span>
          </button>
          <div class="state">${status}</div>
        </div>
        ${boost}
        <button type="button" class="close" data-action="close" aria-label="Close details">×</button>
      </div>${reason}${plan}${this._timelineHtml()}</div></ha-card>`;
  }

  // How long a boost from this card should run: the per-entity override, else
  // the card-wide default, else what the integration itself would pick (the
  // load's target runtime, or DEFAULT_BOOST_MINUTES when that is zero). The
  // last case is left unset in the service call so the backend keeps deciding;
  // `effective` exists only so the caption can show a concrete number.
  _boostMinutes(item, a) {
    const pick = (v) => {
      const n = parseFloat(v);
      return n > 0 ? n : null;
    };
    const configured = pick(item && item.boost_minutes) || pick(this._config.boost_minutes);
    const target = parseFloat(a.target_minutes);
    return { configured, effective: configured || (target > 0 ? target : 60) };
  }

  // The same boost group is used by the diagnostic card.
  _boostHtml(item, a) {
    const ctl = loadControls(this._hass, this._selected);
    const clock = scheduledButton(this._selected, a);
    if (!ctl.boost && !clock) return "";
    const { configured, effective } = this._boostMinutes(item, a);
    const boost = ctl.boost ? boostControls(this).html(this._selected, a, configured, effective, true) : "";
    return `<div class="detail-side${clock ? " ls-schedule-actions" : ""}">${boost}${clock}</div>`;
  }

  _historyHours() {
    const h = Number(this._config.history_hours);
    return h > 0 ? Math.min(h, 168) : 24;
  }

  _historyDuration(ms, exact = false) {
    const seconds = Math.floor(ms / 1000);
    if (seconds < 1) return "<1s";
    if (seconds < 60) return `${seconds}s`;
    const minutes = fmtDuration(Math.floor(seconds / 60));
    return exact && seconds % 60 ? `${minutes} ${seconds % 60}s` : minutes;
  }

  _historyRange(start, end) {
    const first = new Date(start);
    const last = new Date(end);
    const firstDay = cardFormat(this._hass, first, "date");
    const lastDay = cardFormat(this._hass, last, "date");
    return `${firstDay} ${cardClock(this._hass, first, true)} – ${firstDay === lastDay ? "" : `${lastDay} `}${cardClock(this._hass, last, true)}`;
  }

  _historyLabel(status, mode) {
    return {
      heating: "Heating",
      idle: "Powered idle",
      on: mode === "basic" ? "On" : "Relay on",
      off: mode === "basic" ? "Off" : "Relay off",
      unknown: "Unknown",
    }[status];
  }

  _historySummary(segments) {
    const totals = { heating: 0, idle: 0, on: 0, off: 0, unknown: 0 };
    const interruptions = new Set();
    const powered = (s) => s && (s.status === "heating" || s.status === "idle" || s.status === "on");
    for (const [i, segment] of segments.entries()) {
      const ms = segment.end - segment.start;
      totals[segment.status] += ms;
      const before = segments[i - 1];
      const after = segments[i + 1];
      if (segment.status === "off" && ms <= 60000 && powered(before) && powered(after) &&
          before.end === segment.start && segment.end === after.start) {
        interruptions.add(i);
      }
    }
    return { totals, interruptions };
  }

  _historyTrack(history) {
    const { segments, interruptions, mode, start, end } = history;
    const markers = [];
    const spans = segments.map((segment, i) => {
      const { start: from, end: to, status } = segment;
      const label = interruptions.has(i) ? "Brief relay stop" : this._historyLabel(status, mode);
      const duration = to - from;
      const details = `data-status="${status}" data-label="${esc(label)}" data-start="${from}" data-end="${to}"`;
      if (interruptions.has(i)) {
        const position = ((from - start) + duration / 2) / (end - start) * 100;
        markers.push(`<span class="seg stop-marker" style="left:${position}%" ${details}></span>`);
      }
      return `<span class="seg ${status}" style="flex:${duration}" ${details}></span>`;
    });
    return `<div class="tl">${spans.join("")}${markers.join("")}</div>`;
  }

  _historyLog(history) {
    return `<ul class="history-log" aria-label="Activity intervals">${history.segments.map((segment, i) => {
      const interrupted = history.interruptions.has(i);
      const label = interrupted ? "Brief relay stop" : this._historyLabel(segment.status, history.mode);
      return `<li class="history-event${interrupted ? " history-stop" : ""}">
        <span>${esc(this._historyRange(segment.start, segment.end))}</span>
        <span>${esc(label)} · ${esc(this._historyDuration(segment.end - segment.start, true))}</span>
      </li>`;
    }).join("")}</ul>`;
  }

  _timelineHtml() {
    const selected = this._selected;
    const info = this._historyEntities(selected);
    if (!info) return "";
    const hours = this._historyHours();
    const span = fmtDuration(hours * 60);
    const history = this._historyData;
    if (!history || history.id !== selected || history.key !== this._historyKey(info, hours)) {
      return `<div class="history-block tlload">Loading last ${span} of activity…</div>`;
    }
    if (history.error) return `<div class="history-block tlload">Activity history unavailable.</div>`;

    const { totals, interruptions, mode } = history;
    const summary = Object.entries(totals)
      .filter(([status, duration]) => duration > 0 && (status !== "off" || duration === history.end - history.start))
      .map(([status, duration]) => `${this._historyDuration(duration)} ${this._historyLabel(status, mode).toLowerCase()}`);
    const count = interruptions.size;
    if (count) summary.push(`${count} brief relay stop${count === 1 ? "" : "s"}`);
    const dot = totals.heating ? "heating" : totals.idle ? "idle" : totals.on ? "on" : "";
    const ticks = [`${span} ago`, ...[0.75, 0.5, 0.25].map((x) => fmtDuration(hours * 60 * x)), "Now"];
    const activity = summary.join(" · ");
    const track = history.track ??= this._historyTrack(history);
    const log = this._historyOpen ? (history.log ??= this._historyLog(history)) : "";
    return `<div class="history-block">
      <button type="button" class="history-toggle" data-action="history" aria-expanded="${!!this._historyOpen}"
        aria-label="Activity log for the last ${span} · ${esc(activity)}">
        <span>Last ${span}</span>
        <span class="history-summary">${dot ? `<span class="history-dot ${dot}"></span>` : ""}${esc(activity)}
          <svg viewBox="0 0 16 16" aria-hidden="true"><path d="m4 6 4 4 4-4"/></svg></span>
      </button>
      <div class="tlwrap">${track}<div class="tltip" hidden></div></div>
      <div class="tlcap" aria-hidden="true">${ticks.map((tick) => `<span>${tick}</span>`).join("")}</div>
      ${history.noRecords ? `<div class="tlload">No relay history recorded.</div>` : ""}
      ${log}
    </div>`;
  }

  // Informational loads have no relay activity of their own.
  _historyEntities(selectedId) {
    const st = this._hass?.states?.[selectedId];
    if (!st) return null;
    const a = st.attributes || {};
    const c = a.config || {};
    if (Array.isArray(a.periods) && c.mode) {
      if (c.mode === "informational" || !c.controlled_entity) return null;
      const fbSt = c.feedback_entity && this._hass.states[c.feedback_entity];
      return {
        controlled: c.controlled_entity,
        feedback: c.feedback_entity || null,
        idleW: Number(c.feedback_idle_w) || 0,
        feedbackUnit: fbSt?.attributes?.unit_of_measurement,
        mode: "scheduler",
      };
    }
    return { controlled: selectedId, feedback: null, idleW: 0, mode: "basic" };
  }

  _historyKey(info, hours) {
    return JSON.stringify([info, hours, this._hass?.locale, this._hass?.language, this._hass?.config?.time_zone]);
  }

  async _loadHistory(selectedId) {
    const info = this._historyEntities(selectedId);
    const request = {};
    this._historyRequest = request;
    const hours = this._historyHours();
    const key = this._historyKey(info, hours);
    this._historySource = key;
    if (!info) return;
    const end = Date.now();
    const start = end - hours * 3600000;
    const isCurrent = () => this._historyRequest === request && this._selected === selectedId &&
      key === this._historyKey(this._historyEntities(selectedId), this._historyHours());
    const ids = info.feedback && info.feedback !== info.controlled
      ? [info.controlled, info.feedback] : [info.controlled];
    let data;
    try {
      const res = await this._hass.callWS({
        type: "history/history_during_period",
        start_time: new Date(start).toISOString(),
        end_time: new Date(end).toISOString(),
        entity_ids: ids,
        include_start_time_state: true,
        minimal_response: true,
        no_attributes: true,
        significant_changes_only: true,
      });
      if (!isCurrent()) return;
      if (!res || typeof res !== "object" || Array.isArray(res)) throw new Error("Invalid history");
      const ctrl = this._normSeries(res[info.controlled]);
      const fb = info.feedback ? this._normSeries(res[info.feedback]) : null;
      const segments = this._buildSegments(start, end, ctrl, fb, info);
      data = {
        id: selectedId, key, start, end, mode: info.mode, segments,
        noRecords: !ctrl.some((row) => row.t < end),
        ...this._historySummary(segments),
      };
    } catch (err) {
      data = { id: selectedId, key, error: true };
    }
    if (!isCurrent()) return;
    this._historyData = data;
    this._tipPinned = false;
    this._sig = null;
    this._render();
  }

  // Compressed history rows → time-ordered [{t(ms), state}].
  _normSeries(arr) {
    if (!Array.isArray(arr)) return [];
    const out = [];
    for (const e of arr) {
      const state = e?.s ?? e?.state;
      if (typeof state !== "string") continue;
      const t = e.lc != null ? e.lc * 1000 : e.lu != null ? e.lu * 1000 :
        Date.parse(e.last_changed || e.last_updated);
      if (Number.isFinite(t)) out.push({ t, state });
    }
    out.sort((x, y) => x.t - y.t);
    return out;
  }

  // Merge relay and feedback history. The relay can be on without enough
  // evidence to tell if the load was heating or idle.
  _buildSegments(start, end, ctrl, fb, info) {
    const times = new Set([start]);
    for (const e of ctrl) if (e.t > start && e.t < end) times.add(e.t);
    if (fb) for (const e of fb) if (e.t > start && e.t < end) times.add(e.t);
    const sorted = [...times].sort((a, b) => a - b);
    sorted.push(end);
    // Each cursor advances only once through its samples. No state before
    // the first sample is known unless Recorder returned a window baseline.
    const stepper = (series) => {
      let i = 0;
      let value = null;
      return (t) => {
        while (i < series.length && series[i].t <= t) value = series[i++].state;
        return value;
      };
    };
    const ctrlAt = stepper(ctrl);
    const fbAt = fb ? stepper(fb) : null;
    const segs = [];
    for (let i = 0; i < sorted.length - 1; i++) {
      const t0 = sorted[i];
      const t1 = sorted[i + 1];
      if (t1 <= t0) continue;
      const relay = ctrlAt(t0);
      let status = relay === "on" || relay === "off" ? relay : "unknown";
      if (relay === "on" && info.mode === "scheduler" && fbAt) {
        const v = fbAt(t0);
        const p = typeof v === "string" && v.trim() ? Number(v) : NaN;
        if (Number.isFinite(p)) {
          status = powerToWatts(p, info.feedbackUnit) >= info.idleW ? "heating" : "idle";
        } else if (v === "on" || v === "heating") status = "heating";
        else if (v === "off" || v === "idle") status = "idle";
      }
      const last = segs[segs.length - 1];
      if (last && last.status === status) last.end = t1;
      else segs.push({ start: t0, end: t1, status });
    }
    return segs;
  }

  _resetDetails() {
    clearTimeout(this._timer);
    this._timer = null;
    this._whyOpen = false;
    this._historyOpen = false;
    this._periodOpen = null;
    this._tipPinned = false;
    this._historyRequest = null;
    this._historySource = null;
    this._historyData = null;
  }

  _armCollapse() {
    clearTimeout(this._timer);
    this._timer = null;
    if (!this._selected || this.isConnected === false) return;
    this._timer = setTimeout(() => {
      const active = this._root.getRootNode().activeElement;
      const inspecting = this._whyOpen || this._periodOpen || this._historyOpen || this._tipPinned;
      if (inspecting || this._scheduledUI?.dialog?.open || this._boostUI?.busy || active?.closest?.("[data-boost-entity]") ||
          (active?.closest?.(".detail") && active.matches(":focus-visible"))) {
        // A paused panel can stay open across tariff boundaries. Refresh only
        // the selected history while visible, never on every hass state event.
        if (this._historyOpen && !document.hidden) this._loadHistory(this._selected);
        this._armCollapse();
        return;
      }
      this._select(null);
    }, 60000);
  }

  _select(id) {
    this._resetDetails();
    this._selected = id;
    if (id) {
      this._loadHistory(id);
      this._armCollapse();
    }
    this._render();
  }

  _onClick(e) {
    if (this._selected) this._armCollapse();
    const seg = e.target.closest(".seg");
    if (seg) {
      this._tipPinned = true;
      this._showTip(seg, null);
      return;
    }
    if (this._tipPinned) {
      this._tipPinned = false;
      this._hideTip();
    }
    const action = e.target.closest("[data-action]");
    if (!action) return;
    e.stopPropagation();
    const { entity, period } = action.dataset;
    switch (action.dataset.action) {
      case "select":
        this._select(this._selected === entity ? null : entity);
        return;
      case "close": {
        const previous = this._selected;
        this._select(null);
        const tile = [...this._root.querySelectorAll(".open")].find(el => el.dataset.entity === previous);
        tile?.focus({ preventScroll:true });
        return;
      }
      case "more-info":
        if (entity) this.dispatchEvent(new CustomEvent("hass-more-info", {
          detail:{ entityId:entity }, bubbles:true, composed:true,
        }));
        return;
      case "toggle":
        if (this._hass && entity && !action.disabled) {
          this._hass.callService("homeassistant", action.dataset.on === "true" ? "turn_off" : "turn_on", { entity_id:entity });
        }
        return;
      case "scheduled-boost": {
        const item = this._entities().find(item => item.entity === entity);
        const a = this._hass.states[entity]?.attributes || {};
        const { effective } = this._boostMinutes(item, a);
        (this._scheduledUI ||= new ScheduledBoostControls(this)).open(entity, effective, this._root.parentNode);
        return;
      }
      case "why":
        this._whyOpen = !this._whyOpen;
        break;
      case "history":
        this._historyOpen = !this._historyOpen;
        break;
      case "period":
        this._periodOpen = this._periodOpen === period ? null : period;
        break;
      default:
        boostControls(this).handle(action);
        return;
    }
    this._render();
  }

  _showTip(seg, clientX) {
    if (!this._root) return;
    const wrap = this._root.querySelector(".tlwrap");
    const tip = wrap && wrap.querySelector(".tltip");
    if (!tip) return;
    const { status, label, start, end } = seg.dataset;
    const duration = this._historyDuration(Number(end) - Number(start), true);
    const range = this._historyRange(Number(start), Number(end));
    tip.innerHTML =
      `<span class="tipst"><span class="tipdot ${esc(status)}"></span>${esc(label)} · ${esc(duration)}</span>` +
      esc(range);
    const wr = wrap.getBoundingClientRect();
    const sr = seg.getBoundingClientRect();
    const x = (clientX != null ? clientX : sr.left + sr.width / 2) - wr.left;
    tip.hidden = false;
    const half = tip.offsetWidth / 2;
    tip.style.left = `${Math.max(half, Math.min(x, wr.width - half))}px`;
  }

  _hideTip() {
    const tip = this._root && this._root.querySelector(".tltip");
    if (tip) tip.hidden = true;
  }

  _onPointerMove(e) {
    if (e.pointerType === "touch") return; // tap-to-pin
    const seg = e.target.closest?.(".seg");
    if (seg) this._showTip(seg, e.clientX);
    else if (!this._tipPinned) this._hideTip();
  }

  // A compact string of everything the output depends on. HA fires `set hass`
  // on every unrelated state change; rebuilding innerHTML each time destroys the
  // DOM mid-hover/click (flicker + missed clicks). We rebuild only when this
  // changes — plus a 1-minute bucket so relative times still tick.
  _signature() {
    const parts = [this._configJson, this._selected || "", Math.floor(Date.now() / 60000), this._boostUI?.revision];
    const selected = this._hass.states[this._selected];
    parts.push(this._whyOpen, this._historyOpen, this._periodOpen, this._hass.config?.currency,
      this._hass.locale?.time_format, this._hass.locale?.time_zone, this._hass.locale?.language,
      this._hass.config?.time_zone, selected?.last_updated);
    for (const it of this._entities()) {
      const st = this._hass.states[it.entity];
      if (!st) {
        parts.push(`${it.entity}:missing`);
        continue;
      }
      const a = st.attributes || {};
      const c = a.config || {};
      const periods = Array.isArray(a.periods) ? a.periods : [];
      parts.push(
        [
          it.entity,
          it.name || "",
          st.state,
          a.active,
          a.heating,
          a.decision_rule,
          a.decision_until,
          a.requested_state,
          a.observed_state,
          a.pending_command,
          a.delivery_source,
          a.delivery_provisional,
          a.remaining_minutes,
          JSON.stringify(a.daily_progress),
          a.min_service_remaining,
          a.current_buy_price,
          a.current_effective_price,
          a.enabled, a.status, a.solar_enabled,
          it.entity === this._selected ? JSON.stringify([a.rationale, c, this._whyOpen ? a.reserve : null]) : "",
          !!a.reserve?.projection?.length, a.running,
          a.friendly_name,
          a.target_minutes,
          a.delivered_minutes,
          a.scheduled_minutes,
          a.est_cost,
          a.boost_until, a.scheduled_boost_supported, JSON.stringify(a.scheduled_boost),
          c.controlled_entity,
          c.mode,
          periods.map((p) => `${p.start}-${p.end}-${p.avg_cost}-${p.est_cost}-${p.source}-${p.scheduled_boost_minutes}`).join(","),
        ].join("|"),
      );
      // The tile's target reads the sibling `number` (value + unit) and the
      // boost pill needs the device's button: both live outside the sensor.
      const ctl = loadControls(this._hass, it.entity);
      const ts = ctl.target && this._hass.states[ctl.target];
      parts.push(
        [
          ctl.boost || "",
          ctl.target || "",
          ts ? ts.state : "",
          ts && ts.attributes ? ts.attributes.unit_of_measurement : "",
        ].join("|"),
      );
      if (it.tank_charge) {
        const ts = this._hass.states[it.tank_charge];
        if (ts) {
          const ta = ts.attributes || {};
          parts.push(
            `tank:${Math.round(Number(ts.state))}|${ta.calibrated}|${Math.round(
              Number(ta.showers_left),
            )}`,
          );
        } else {
          parts.push("tank:missing");
        }
      }
    }
    return parts.join("§");
  }

  _render() {
    if (!this._hass || !this._config) return;
    if (!this._root) {
      // No outer ha-card: a plain, transparent container, so each tile is its
      // own themed <ha-card> with no surrounding border.
      this._root = document.createElement("div");
      // Scope the card’s layout rules away from other Lovelace elements.
      (this.shadowRoot || this.attachShadow?.({ mode:"open" }) || this).appendChild(this._root);
      this._root.addEventListener("click", (e) => this._onClick(e));
      this._root.addEventListener("pointermove", (e) => this._onPointerMove(e));
      this._root.addEventListener("pointerleave", () => {
        if (!this._tipPinned) this._hideTip();
      });
      for (const event of ["focusin", "focusout"]) {
        this._root.addEventListener(event, e => {
          if (e.target.closest?.(".detail") && !this._restoringFocus) this._armCollapse();
        });
      }
    }
    if (this._periodOpen) {
      const ps = this._hass.states[this._selected]?.attributes?.periods || [];
      if (!ps.some(p => Date.parse(p.end) > Date.now() &&
        `${Date.parse(p.start)}/${Date.parse(p.end)}` === this._periodOpen)) this._periodOpen = null;
    }
    const sig = this._signature();
    if (sig === this._sig) return; // nothing the card shows has changed
    this._sig = sig;
    boostControls(this).beginRender();
    const title = this._config.title
      ? `<div class="title">${esc(this._config.title)}</div>`
      : "";
    const entities = this._entities();
    const grid = entities.length
      ? `<div class="grid">${entities.map((e) => this._tile(e)).join("")}</div>`
      : `<div class="hint">No Load Scheduler schedule sensors found — pick them in the card editor.</div>`;
    // Keep keyboard focus on the same disclosure through HA state updates.
    // The shared boost helper has stricter focus rules for destructive actions.
    const active = this._root.getRootNode?.().activeElement;
    const focus = active?.dataset?.action && !active.dataset.boostAction ? active.dataset : null;
    const offset = this._historyOpen ? this._root.querySelector?.(".history-log")?.scrollTop : 0;
    this._restoringFocus = true;
    try {
      renderWithBoostFocus(this._root, `<style>${CARD_CSS}${BOOST_CSS}${HISTORY_CSS}${RESERVE_CSS}${SCHEDULE_CSS}</style>${title}${grid}${this._detail()}`);
      if (offset) {
        const log = this._root.querySelector(".history-log");
        if (log) log.scrollTop = offset;
      }
      if (focus) {
        const match = [...this._root.querySelectorAll("[data-action]")].find(el =>
          el.dataset.action === focus.action && el.dataset.entity === focus.entity && el.dataset.period === focus.period);
        match?.focus({ preventScroll:true });
      }
    } finally {
      this._restoringFocus = false;
    }
    boostControls(this).afterRender();
  }
}

/* ------------------------------------------------------------------ *
 * Card 2: the diagnostic card (rationale + optional controls)
 * ------------------------------------------------------------------ */

function whenText(st, a) {
  const label = decisionLabel(a);
  if (label && a.decision_rule !== "idle" && a.decision_rule !== "informational") return label;
  if (!label) {
    if (Date.parse(a.boost_until) > Date.now()) return "Boost";
    if (a.status && a.status !== "ok" && a.status !== "disabled") return a.status;
    if (a.enabled === false) return "disabled";
    if (a.running) return "now";
  }
  if (Number.isFinite(Date.parse(st.state))) return fmtRelative(st.state);
  return label || "idle";
}

function kvGrid(pairs) {
  const cells = pairs
    .filter(([, v]) => v !== null && v !== undefined && v !== "")
    .map(([k, v]) => `<span class="k">${k}</span><span class="v">${v}</span>`)
    .join("");
  return `<div class="kv">${cells}</div>`;
}

function fmtConfigWindow(c) {
  if (c.horizon_hours) return `next ${c.horizon_hours}h`;
  const e = c.earliest ? c.earliest.slice(0, 5) : null;
  const d = c.deadline ? c.deadline.slice(0, 5) : null;
  if (e || d) return `${e || "—"}–${d || "—"}`;
  return "anytime";
}

function targetsHtml(a, sym) {
  const c = a.config || {};
  const delivery = Object.hasOwn(DELIVERY_LABEL, a.delivery_source) ? DELIVERY_LABEL[a.delivery_source] : null;
  const pairs = [
    [a.reserve?.projection?.length ? "Fallback target" : "Target", fmtDuration(a.target_minutes)],
    ["Done today", a.delivery_source === "unavailable" ? "—" : fmtDuration(a.delivered_minutes)],
    ["Measurement", delivery && (a.delivery_provisional ? `${delivery} · provisional` : delivery)],
    ...(a.reserve?.projection?.length ? [] : [["Remaining", fmtDuration(a.remaining_minutes)]]),
  ];
  if (c.min_service_minutes) {
    pairs.push([
      "Min-service",
      `${fmtDuration(c.min_service_minutes)} (${fmtDuration(a.min_service_remaining)} left)`,
    ]);
  }
  if (c.split_cost > 0 && !a.reserve?.projection?.length) pairs.push(["Switching cost", `€${esc(c.split_cost)} per start (planning only)`]);
  if (c.cap != null) pairs.push(["Price cap", `${sym}${esc(c.cap)}/kWh`]);
  if (c.keep_on_price != null) pairs.push(["Keep on at buy price", `≤ ${sym}${esc(c.keep_on_price)}/kWh`]);
  const days = dayTotals(a);
  pairs.push(["Scheduled", days.length ? days.join(" · ") : fmtDuration(a.scheduled_minutes)]);
  const warning = dayWarning(a);
  if (warning) pairs.push(["By midnight", warning]);
  return kvGrid(pairs);
}

function configHtml(a) {
  const c = a.config || {};
  const solar = c.allow_solar ? (a.solar_enabled ? "yes · active" : "yes") : "no";
  // kvGrid drops null/undefined, so only escape values that are present.
  const e = (v) => (v == null ? v : esc(v));
  const pairs = [
    ["Mode", e(MODE_LABEL[c.mode] || c.mode)],
    ["Priority", e(c.priority)],
    ["Solar", solar],
    ["Window", esc(fmtConfigWindow(c))],
    ["Runs/day", e(c.runs_per_day)],
  ];
  if (c.draw_kw) pairs.push(["Draw", `${esc(c.draw_kw)} kW`]);
  if (c.coexist) pairs.push(["Top-up", "Leaves externally started runs on"]);
  if (c.temp_entity) pairs.push(["Temp floor", `≥ ${esc(c.temp_min)}°`]);
  const wires = [
    c.controlled_entity && `controls ${esc(c.controlled_entity)}`,
    c.feedback_entity && `feedback ${esc(c.feedback_entity)}`,
    c.temp_entity && `temp ${esc(c.temp_entity)}`,
    c.delivered_entity && `delivered ${esc(c.delivered_entity)}`,
  ].filter(Boolean);
  const wiring = wires.length ? `<div class="wiring">${wires.join(" · ")}</div>` : "";
  return kvGrid(pairs) + wiring;
}

function periodsHtml(a, sym) {
  const ps = a.periods || [];
  if (!ps.length) return `<div class="periods"><span class="k">No runs scheduled</span></div>`;
  const rows = ps
    .map((p) => {
      const mins = minutesLeft(p, a.config?.mode === "informational");
      const cost = Number.isFinite(p.avg_cost) ? ` · ${sym}${p.avg_cost.toFixed(3)}/kWh` : "";
      return `<div>${fmtClock(p.start)} → ${fmtClock(p.end)} · ${fmtDuration(mins)} ${
        SOURCE_ICON[p.source] || ""
      }${cost}${p.scheduled_boost_minutes > 0 ? ` · +${fmtDuration(p.scheduled_boost_minutes)} scheduled boost` : ""}</div>`;
    })
    .join("");
  const tot = [];
  if (a.scheduled_minutes) tot.push(`${fmtDuration(a.scheduled_minutes)} total`);
  if (Number.isFinite(a.est_cost) && ps.length) tot.push(`est ${sym}${a.est_cost.toFixed(2)}`);
  const totLine = tot.length ? `<div class="tot">${tot.join(" · ")}</div>` : "";
  return `<div class="periods">${rows}${totLine}</div>`;
}

/* ---- Natural-language rationale --------------------------------------------- *
 * Turn the coordinator's structured `rationale` attribute (+ the targets/config
 * attrs) into a plain-English explanation of what the load is doing and why.
 * The facts come from the backend (rationale.py); the wording lives here.       */

function priceText(sym, v) {
  return `${sym}${Number(v).toFixed(3)}/kWh`;
}

function rationaleText(a, sym) {
  const r = a.rationale;
  const c = a.config || {};
  if (a.decision_rule === "keep_on_price" && c.keep_on_price != null && a.current_buy_price != null) {
    return `The buy price (${priceText(sym, a.current_buy_price)}) is at or below your keep-on threshold (${priceText(sym, c.keep_on_price)}).`;
  }
  if (!decisionLabel(a) && a.enabled && c.mode !== "informational" && c.controlled_entity &&
      c.keep_on_price != null && a.current_buy_price != null &&
      a.current_buy_price <= c.keep_on_price) {
    return `The current buy price (${priceText(sym, a.current_buy_price)}) is at or below your keep-on threshold (${priceText(sym, c.keep_on_price)}). This keeps the load powered regardless of its schedule or daily target; manual overrides still take precedence. Its own thermostat can remain idle.`;
  }
  if (!r) return "No scheduling rationale available yet.";

  if (r.boost && a.boost_until) {
    return `The plan includes a boost until ${fmtClock(a.boost_until)}.`;
  }
  if (r.skip_reason === "disabled") {
    return "Scheduling is turned off for this load (its enable switch is off).";
  }
  if (a.reserve?.projection?.length) {
    return "Heating follows the tank forecast. The runtime target is a fallback.";
  }
  if (r.skip_reason === "no_price_data") {
    return (a.periods || []).length
      ? "The plan uses the fixed failsafe time while prices are unavailable."
      : "Waiting for a price forecast — none is available right now, so nothing is scheduled.";
  }
  if (r.skip_reason) return skipSentence(r, a, c, sym);
  return scheduledSentence(r, a, c, sym);
}

function skipSentence(r, a, c, sym) {
  if (r.skip_reason === "already_satisfied") {
    const noTarget = (a.target_minutes || 0) <= 0 && !c.min_service_minutes;
    if (noTarget) {
      const triggers = [];
      if (c.allow_solar) triggers.push("solar surplus");
      if (c.temp_entity) triggers.push(`the room dropping below ${esc(c.temp_min)}°`);
      if (c.keep_on_price != null) triggers.push(`a buy price at or below ${priceText(sym, c.keep_on_price)}`);
      const t = triggers.length ? triggers.join(" or ") : "a manual boost";
      return `No daily target — it can run on ${t}. No target-based run is scheduled.`;
    }
    if (a.delivery_source === "unavailable") return "The plan has no remaining runtime. Today's measured runtime is unavailable.";
    const done = fmtDuration(a.delivered_minutes || 0);
    if (a.target_minutes > 0) return `The daily target is covered (${done} run).`;
    return `The daily minimum is covered (${done} run).`;
  }
  if (r.skip_reason === "no_slots_in_window") {
    return "Nothing scheduled: no price slots fall inside this load's time window yet.";
  }
  if (r.skip_reason === "all_above_cap") {
    if (r.cap == null || r.cap_qualifying_count > 0) {
      return "No period fits all the scheduling constraints in the current window.";
    }
    const cap = r.cap != null ? `${sym}${esc(r.cap)}/kWh` : "your";
    const cheapest =
      r.cheapest_cost != null ? ` (cheapest is ${priceText(sym, r.cheapest_cost)})` : "";
    return `Nothing scheduled: every slot in the window is above your ${cap} price cap${cheapest}. It will wait for cheaper prices.`;
  }
  if (r.skip_reason === "no_contiguous_block") {
    return "Nothing scheduled: no cheap-enough continuous block long enough fits in the window.";
  }
  if (r.skip_reason === "below_min_run") {
    // Not a price problem: what's left today is shorter than one legal run, and
    // the engine won't start a run it would have to cut short.
    const left =
      (a.remaining_minutes || 0) > 0 ? `only ${fmtDuration(a.remaining_minutes)}` : "very little";
    const minRun =
      c.min_run_minutes > 0 ? `minimum run of ${fmtDuration(c.min_run_minutes)}` : "minimum run";
    return `Nothing more scheduled today: ${left} of the target is left, which is shorter than this load's ${minRun}, so it won't start a run that short.`;
  }
  return "Nothing scheduled right now.";
}

function scheduledSentence(r, a, c, sym) {
  const informational = c.mode === "informational" || !c.controlled_entity;
  const mins = r.scheduled_minutes || 0;
  const parts = [];

  if (informational) {
    const first = (a.periods || [])[0];
    let s = `Cheapest ${fmtDuration(mins)} block starts ${first ? fmtClock(first.start) : "—"}`;
    if (first) {
      const rel = fmtRelative(first.start);
      if (rel && rel !== "idle") s += ` (${rel})`;
    }
    parts.push(s + ".", "Display only — it isn't switched automatically.");
    return parts.join(" ");
  }

  const target = (a.target_minutes || 0) * (c.mode === "sequential" ? c.runs_per_day || 1 : 1);
  const done = a.delivered_minutes || 0;
  if (target > 0) {
    let s = `Runtime target ${fmtDuration(target)}`;
    if (done > 0 && a.delivery_source !== "unavailable") {
      s += `. Already ran ${fmtDuration(done)}, with ${fmtDuration(a.remaining_minutes || 0)} left`;
    }
    parts.push(s + ".");
  } else if (c.min_service_minutes) {
    parts.push(`Daily minimum ${fmtDuration(c.min_service_minutes)}.`);
  }

  let s =
    c.mode === "sequential"
      ? `Booked the cheapest continuous ${fmtDuration(mins)}`
      : c.split_cost > 0
        ? `Planned ${fmtDuration(mins)} with a €${esc(c.split_cost)} preference per start`
        : `Booked the cheapest ${fmtDuration(mins)}`;
  if (r.cap != null && !c.min_service_minutes) s += ` at or below your ${sym}${esc(r.cap)}/kWh cap`;
  if (!c.split_cost && r.cheapest_cost != null) s += ` (cheapest ${priceText(sym, r.cheapest_cost)})`;
  if (Number.isFinite(a.est_cost)) s += ` — about ${sym}${a.est_cost.toFixed(2)}`;
  parts.push(s + ".");

  if (r.solar_enabled) {
    if (r.solar_minutes > 0) {
      parts.push(`Solar surplus covers ${fmtDuration(r.solar_minutes)} of it.`);
    } else if (r.solar_excess_kwh > 0.05) {
      parts.push("Some solar surplus is forecast, but cheaper grid slots won out.");
    } else {
      parts.push("No solar surplus is forecast in this window.");
    }
  }

  return parts.join(" ");
}

const DIAG_CSS = `
  .title { font-weight: 600; font-size: 0.92em; padding: 8px 10px 1px; }
  .hint { color: var(--secondary-text-color); padding: 8px 10px; font-size: 0.82em; }
  .panel { padding: 6px 10px; border-top: 1px solid var(--divider-color, rgba(127,127,127,0.2)); }
  .panel.first { border-top: none; }
  .panel.missing { color: var(--error-color); font-size: 0.82em; }
  .head { display: flex; flex-wrap: nowrap; align-items: center; gap: 7px; }
  .head .name { flex: 1 1 auto; min-width: 0; font-weight: 600; font-size: 0.92em;
         white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .head .when { color: var(--secondary-text-color); white-space: nowrap; font-size: 0.8em; }
  .badge-mode { font-size: 0.6em; text-transform: uppercase; letter-spacing: 0.04em;
         padding: 1px 6px; border-radius: 8px; background: var(--secondary-background-color);
         color: var(--secondary-text-color); white-space: nowrap; flex: 0 0 auto; }
  .dot { width: 11px; height: 11px; border-radius: 50%;
         background: var(--disabled-text-color); flex: 0 0 auto; }
  .dot.heating { background: #ff9800; }
  .dot.idle { background: #ffe082; }
  .dot.on { background: var(--success-color, #4caf50); }
  .dot.unknown { background: transparent; border: 1px dashed var(--secondary-text-color); box-sizing: border-box; }
  .current { font-size: 0.78em; line-height: 1.45; color: var(--secondary-text-color); margin-top: 3px; }
  .sec { margin-top: 6px; }
  .sec .lbl { font-size: 0.6em; text-transform: uppercase; letter-spacing: 0.05em;
         color: var(--secondary-text-color); margin-bottom: 2px; }
  .kv { display: grid; grid-template-columns: auto 1fr; gap: 0 10px;
         font-size: 0.8em; line-height: 1.4; }
  .kv .k { color: var(--secondary-text-color); white-space: nowrap; }
  .kv .v { font-variant-numeric: tabular-nums; }
  .wiring { font-size: 0.72em; color: var(--secondary-text-color); margin-top: 3px;
         word-break: break-all; }
  .periods { font-size: 0.78em; line-height: 1.45; font-variant-numeric: tabular-nums; }
  .periods .tot { color: var(--secondary-text-color); margin-top: 2px; }
  .periods .k { color: var(--secondary-text-color); }
  .controls { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; align-items: center; }
  .controls .boost-running { flex-basis: 100%; }
  .btn { cursor: pointer; border: 1px solid var(--divider-color, rgba(127,127,127,0.4));
         background: var(--card-background-color); color: var(--primary-text-color);
         border-radius: 14px; padding: 4px 12px; font-size: 0.8em; user-select: none;
         white-space: nowrap; }
  .btn:hover { background: var(--secondary-background-color); }
  .btn.on { background: var(--primary-color); color: var(--text-primary-color, #fff);
         border-color: var(--primary-color); }
  .btn.active { background: #ff9800; border-color: #ff9800; color: #fff; }
  .stepper { display: inline-flex; align-items: center; gap: 4px;
         border: 1px solid var(--divider-color, rgba(127,127,127,0.4)); border-radius: 14px;
         padding: 1px 4px; }
  .stepper .sbtn { cursor: pointer; width: 22px; text-align: center; user-select: none;
         font-weight: 600; font-size: 1.05em; }
  .stepper .sval { font-variant-numeric: tabular-nums; min-width: 4em; text-align: center;
         font-size: 0.8em; }
  .row { display: flex; flex-wrap: nowrap; align-items: center; gap: 7px;
         cursor: pointer; font-size: 0.9em; line-height: 1.3; }
  .row .name { flex: 1 1 auto; min-width: 0; font-weight: 500;
         white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .row .when { color: var(--secondary-text-color); white-space: nowrap; font-size: 0.88em; }
  .row .chev { color: var(--secondary-text-color); width: 0.8em; transition: transform 0.15s; }
  .row.expanded .chev { transform: rotate(90deg); }
  .rationale { font-size: 0.86em; line-height: 1.45; margin: 5px 0 2px; }
  .details-toggle { margin-top: 7px; color: var(--secondary-text-color);
         font-size: 0.64em; text-transform: uppercase; letter-spacing: 0.05em; }
  .details-toggle .lbl { flex: 1 1 auto; }
  .cbody { margin-top: 4px; }
`;

class LoadSchedulerDiagnosticCard extends HTMLElement {
  setConfig(config) {
    this._config = config || {};
    this._configJson = JSON.stringify(this._config);
    this._expanded = new Set();
    this._sig = null;
    this._render();
  }

  set hass(hass) {
    this._hass = hass;
    boostControls(this).update(hass);
    this._scheduledUI?.update();
    this._render();
  }

  connectedCallback() {
    if (this._hass) boostControls(this).update(this._hass);
    this._render();
  }

  disconnectedCallback() {
    this._scheduledUI?.disconnect();
    this._boostUI?.disconnect();
  }

  // Everything the rendered output depends on, as a flat list compared
  // element-wise. HA calls `set hass` on *every* state change in the instance
  // and rebuilding innerHTML each time flickers and eats clicks, so we rebuild
  // only when one of these moves. HA replaces a state object when that entity
  // changes and keeps the old reference otherwise, so references are compared
  // directly. The minute bucket keeps relative times ("in 12m") ticking.
  _signature() {
    const hass = this._hass;
    const parts = [
      this._configJson,
      [...this._expanded].sort().join("|"),
      Math.floor(Date.now() / 60000),
      this._boostUI?.revision,
      hass.config?.currency, hass.config?.time_zone,
      hass.locale?.time_format, hass.locale?.time_zone, hass.locale?.language,
    ];
    for (const it of this._entities()) {
      parts.push(it.entity, it.name, hass.states[it.entity]);
      // Sibling controls: which exist (registry membership) and their states
      // (the target stepper shows the number's value + unit).
      const ctl = loadControls(hass, it.entity);
      for (const id of [ctl.enabled, ctl.boost, ctl.target]) {
        parts.push(id, id ? hass.states[id] : null);
      }
    }
    return parts;
  }

  _opt(key, dflt) {
    const v = this._config[key];
    return v === undefined ? dflt : v;
  }

  // Normalised, ordered list of {entity, name?} — same contract as the compact
  // card, so a config written for one card opens in the other.
  _entities() {
    const list = Array.isArray(this._config.entities) ? this._config.entities : null;
    const raw = list && list.length ? list : discoverScheduleEntities(this._hass);
    return raw
      .map((e) => (typeof e === "string" ? { entity: e } : e))
      .filter((e) => e && e.entity);
  }

  getCardSize() {
    return 1 + this._entities().length * (this._opt("compact", false) ? 1 : 3);
  }

  // Denser than the compact card → don't let it shrink below half a section.
  getGridOptions() {
    return { columns: 12, min_columns: 6, rows: "auto" };
  }

  static getConfigElement() {
    return document.createElement("load-scheduler-diagnostic-card-editor");
  }

  static getStubConfig(hass) {
    return { entities: discoverScheduleEntities(hass) };
  }

  _sections(entityId, a, sym) {
    let html = reserveHtml(this._hass, a.reserve);
    if (this._opt("show_targets", true)) {
      html += `<div class="sec"><div class="lbl">Targets</div>${targetsHtml(a, sym)}</div>`;
    }
    if (this._opt("show_config", true)) {
      html += `<div class="sec"><div class="lbl">Configuration</div>${configHtml(a)}</div>`;
    }
    if (this._opt("show_costs", true)) {
      html += `<div class="sec"><div class="lbl">Schedule</div>${periodsHtml(a, sym)}</div>`;
    }
    if (this._opt("show_controls", true)) {
      html += this._controlsHtml(entityId, a);
    }
    return html;
  }

  _controlsHtml(entityId, a) {
    const ctl = loadControls(this._hass, entityId);
    const parts = [];
    if (ctl.boost) {
      const mins = parseFloat(this._opt("boost_minutes", 0));
      parts.push(boostControls(this).html(entityId, a, mins > 0 ? mins : null, mins > 0 ? mins : a.target_minutes > 0 ? a.target_minutes : 60));
    }
    const clock = scheduledButton(entityId, a);
    if (clock) parts.push(clock);
    if (ctl.enabled) {
      const on = a.enabled !== false;
      parts.push(
        `<span class="btn${on ? " on" : ""}" data-action="enable" data-entity="${esc(
          ctl.enabled,
        )}" data-on="${on}">${
          on ? "Enabled" : "Disabled"
        }</span>`,
      );
    }
    if (ctl.target) {
      const st = this._hass.states[ctl.target];
      const unit = st && st.attributes.unit_of_measurement ? st.attributes.unit_of_measurement : "";
      const val = st ? esc(`${st.state}${unit}`) : "—";
      const target = esc(ctl.target);
      parts.push(
        `<span class="stepper">` +
          `<span class="sbtn" data-action="target" data-entity="${target}" data-delta="-1">−</span>` +
          `<span class="sval">${val}</span>` +
          `<span class="sbtn" data-action="target" data-entity="${target}" data-delta="1">+</span>` +
          `</span>`,
      );
    }
    return parts.length ? `<div class="controls">${parts.join("")}</div>` : "";
  }

  _panel(item, sym, first) {
    const entityId = item.entity;
    const st = this._hass.states[entityId];
    if (!st) {
      const label = item.name || entityId;
      return `<div class="panel missing${first ? " first" : ""}">${esc(label)} (unavailable)</div>`;
    }
    const a = st.attributes || {};
    const c = a.config || {};
    const name = esc(item.name || (a.friendly_name || entityId).replace(/\s*schedule$/i, ""));
    const mode = esc(MODE_LABEL[c.mode] || c.mode || "");
    const when = esc(whenText(st, a)); // may carry a raw status string from hass
    const eid = esc(entityId);
    const compact = this._opt("compact", false);
    const expanded = this._expanded.has(entityId);
    const facts = decisionFacts(a);
    const current = facts ? `<div class="current">${esc(facts)}</div>` : "";
    const narrative = this._opt("show_rationale", true)
      ? `<div class="rationale">${rationaleText(a, sym)}</div>`
      : "";

    if (compact) {
      // One tappable row; expanding reveals the narrative + structured detail.
      const body = expanded
        ? `<div class="cbody">${current}${narrative}${this._sections(entityId, a, sym)}</div>`
        : "";
      return `<div class="panel${first ? " first" : ""}">
        <div class="row${expanded ? " expanded" : ""}" data-entity="${eid}">
          ${statusDot(a)}
          <span class="name">${name}</span>
          <span class="badge-mode">${mode}</span>
          <span class="when">${when}</span>
          <span class="chev">›</span>
        </div>${body}</div>`;
    }

    // Narrative leads; the structured sections sit behind a "Details" toggle.
    const head = `<div class="head">
        ${statusDot(a)}
        <span class="name">${name}</span>
        <span class="badge-mode">${mode}</span>
        <span class="when">${when}</span>
      </div>`;
    const toggle = `<div class="row details-toggle${expanded ? " expanded" : ""}" data-entity="${eid}">
        <span class="lbl">Details</span><span class="chev">›</span>
      </div>`;
    const details = expanded ? this._sections(entityId, a, sym) : "";
    return `<div class="panel${first ? " first" : ""}">${head}${current}${narrative}${toggle}${details}</div>`;
  }

  _handleAction(el) {
    const action = el.dataset.action;
    const entity = el.dataset.entity;
    if (!this._hass || !entity) return;
    if (boostControls(this).handle(el)) return;
    if (action === "scheduled-boost") {
      const a = this._hass.states[entity]?.attributes || {};
      const mins = parseFloat(this._opt("boost_minutes", 0));
      const effective = mins > 0 ? mins : a.target_minutes > 0 ? a.target_minutes : 60;
      (this._scheduledUI ||= new ScheduledBoostControls(this)).open(entity, effective, this);
      return;
    }
    if (action === "enable") {
      const turnOn = el.dataset.on !== "true";
      this._hass.callService("switch", turnOn ? "turn_on" : "turn_off", { entity_id: entity });
    } else if (action === "target") {
      const st = this._hass.states[entity];
      if (!st) return;
      const cur = parseFloat(st.state) || 0;
      const step = parseFloat(st.attributes.step) || 1;
      const delta = parseFloat(el.dataset.delta) || 0;
      const min = st.attributes.min != null ? parseFloat(st.attributes.min) : -Infinity;
      const max = st.attributes.max != null ? parseFloat(st.attributes.max) : Infinity;
      let next = cur + delta * step;
      next = Math.min(max, Math.max(min, next));
      // Round to the step's precision to avoid float dust (e.g. 0.5 steps).
      const decimals = (String(step).split(".")[1] || "").length;
      next = Number(next.toFixed(decimals));
      this._hass.callService("number", "set_value", { entity_id: entity, value: next });
    }
  }

  _onClick(e) {
    const act = e.target.closest("[data-action]");
    if (act) {
      e.stopPropagation();
      this._handleAction(act);
      return;
    }
    const row = e.target.closest(".row");
    if (row && row.dataset.entity) {
      const id = row.dataset.entity;
      this._expanded.has(id) ? this._expanded.delete(id) : this._expanded.add(id);
      this._render();
    }
  }

  _render() {
    if (!this._hass || !this._config) return;
    if (!this._card) {
      this._card = document.createElement("ha-card");
      this.appendChild(this._card);
      this._card.addEventListener("click", (e) => this._onClick(e));
    }
    const sig = this._signature();
    const prev = this._sig;
    if (prev && prev.length === sig.length && prev.every((v, i) => v === sig[i])) return;
    this._sig = sig;
    boostControls(this).beginRender();
    const sym = currencySymbol(this._hass);
    const entities = this._entities();
    const title = this._config.title
      ? `<div class="title">${esc(this._config.title)}</div>`
      : "";
    const body = entities.length
      ? entities.map((e, i) => this._panel(e, sym, i === 0)).join("")
      : `<div class="hint">No Load Scheduler schedule sensors found — pick them in the card editor.</div>`;
    renderWithBoostFocus(this._card, `<style>${DIAG_CSS}${BOOST_CSS}${RESERVE_CSS}${SCHEDULE_CSS}</style>${title}${body}`);
    boostControls(this).afterRender();
  }
}

/* ------------------------------------------------------------------ *
 * UI editors (everything goes through HA's <ha-form>)
 * ------------------------------------------------------------------ */

// Every field below is an <ha-form> selector, never a bare <ha-textfield>: that
// element is only defined if something else on the page happened to load its
// chunk, and an *undefined* custom element renders as an inert zero-size box —
// which is how the title / hours / boost / name fields silently disappeared from
// this editor while the <ha-entity-picker> next to them rendered fine. <ha-form>
// is pulled in by the card-editor dialog itself, so it is always there.

// Wrapping a whole schema in one grid is also the compact-layout trick: <ha-form>
// puts 24px between *top-level* rows, while a grid's own gap is 8px — so a
// single grid both aligns the fields and closes the dead space between them.
const BOOST_SELECTOR = {
  number: { min: 5, max: 1440, step: 5, mode: "box", unit_of_measurement: "min" },
};

const COMPACT_SCHEMA = [
  {
    name: "",
    type: "grid",
    column_min_width: "220px",
    schema: [
      { name: "title", selector: { text: {} } },
      {
        name: "history_hours",
        selector: { number: { min: 1, max: 168, step: 1, mode: "box", unit_of_measurement: "h" } },
      },
      { name: "boost_minutes", selector: BOOST_SELECTOR },
    ],
  },
];

// `name: ""` makes <ha-form> splice the grid's value straight into the row
// object, so the grid is pure layout and a row stays flat {name, tank_charge,
// boost_minutes} — exactly what the entities list serialises.
const COMPACT_ROW_SCHEMA = [
  {
    name: "",
    type: "grid",
    column_min_width: "200px",
    schema: [
      { name: "name", selector: { text: {} } },
      { name: "tank_charge", selector: { entity: { filter: { domain: "sensor" } } } },
      { name: "boost_minutes", selector: BOOST_SELECTOR },
    ],
  },
];

const DIAG_ROW_SCHEMA = [{ name: "name", selector: { text: {} } }];

// The compact card also tiles plain switches/lights, so its picker stays
// unfiltered; the diagnostic card needs our rationale attributes, so it filters.
const ANY_ENTITY_SELECTOR = { entity: {} };
const SCHEDULE_ENTITY_SELECTOR = {
  entity: { filter: { integration: "load_scheduler", domain: "sensor" } },
};

// Belt and braces for the failure above: if <ha-form> somehow still isn't
// defined when an editor mounts, touching a built-in card's editor loads the
// chunk that defines it. Memoised and fully guarded — on failure we render anyway.
let _editorElementsLoaded = null;
function ensureEditorElements() {
  if (customElements.get("ha-form")) return Promise.resolve();
  if (!_editorElementsLoaded) {
    _editorElementsLoaded = (async () => {
      const helpers = await window.loadCardHelpers();
      const card = await helpers.createCardElement({ type: "entities", entities: [] });
      const cls = card && card.constructor;
      if (cls && cls.getConfigElement) await cls.getConfigElement();
    })().catch(() => {});
  }
  return _editorElementsLoaded;
}

// Shared editor: a top-level <ha-form> plus (optionally) an ordered list of
// entity rows, each its own small <ha-form>. Subclasses only supply schemas.
class LoadSchedulerCardEditorBase extends HTMLElement {
  setConfig(config) {
    this._config = config || {};
    const json = JSON.stringify(this._config);
    // The dialog echoes every config we emit back at us, and ha-form's text and
    // number selectors fire on *every keystroke* — so an echo can arrive a
    // keystroke stale. Matching only the last emit would miss it and rebuild the
    // DOM under the cursor, hence a short ring of what we sent.
    if (this._sent && this._sent.indexOf(json) !== -1) return;
    if (!this._built) {
      if (this._hass) this._build();
      return;
    }
    // A genuinely external edit (the YAML tab). Rebuild — but never mid-word.
    if (this._focusWithin) {
      this._pendingRebuild = true;
      return;
    }
    this._build();
  }

  connectedCallback() {
    if (this._focusBound) return;
    this._focusBound = true;
    // focusin/focusout compose out of ha-form's shadow roots, so the host can
    // tell whether a rebuild would steal the caret.
    this.addEventListener("focusin", () => {
      this._focusWithin = true;
    });
    this.addEventListener("focusout", () => {
      this._focusWithin = false;
      if (this._pendingRebuild) {
        this._pendingRebuild = false;
        this._build();
      }
    });
  }

  set hass(hass) {
    this._hass = hass;
    // Only .hass here — .data is owned by _emit, which keeps it in step with
    // what was typed.
    (this._forms || []).forEach((f) => (f.hass = hass));
    if (!this._built && this._config) this._build();
  }

  /* ---- subclass hooks ---- */
  _schema() {
    return [];
  }
  _labels() {
    return {};
  }
  // Helper text under the card-wide fields only: there they sit in one even row,
  // whereas under the entity rows they just repeat the header above them.
  _helpers() {
    return {};
  }
  _rowSchema() {
    return null; // null → this card has no per-entity list
  }
  _rowLabels() {
    return {};
  }
  _rowKeys() {
    return [];
  }
  _addSelector() {
    return ANY_ENTITY_SELECTOR;
  }
  _hint() {
    return "";
  }

  /* ---- shared implementation ---- */

  _makeForm(schema, data, onChange, computeLabel, computeHelper) {
    const form = document.createElement("ha-form");
    form.hass = this._hass;
    form.schema = schema;
    form.data = data;
    if (computeLabel) form.computeLabel = computeLabel;
    if (computeHelper) form.computeHelper = computeHelper;
    form.addEventListener("value-changed", (ev) => {
      ev.stopPropagation();
      onChange(ev.detail.value, form);
    });
    (this._forms = this._forms || []).push(form);
    return form;
  }

  // ha-form hands back `undefined` for a cleared field; keep those (and the
  // empty strings) out of the saved config so an untouched card stays a minimal
  // YAML block. `false` and `0` are real values and must survive.
  _clean(obj) {
    const out = {};
    Object.keys(obj).forEach((k) => {
      const v = obj[k];
      if (v === undefined || v === null || v === "") return;
      out[k] = v;
    });
    return out;
  }

  // Working list of {entity, ...rowKeys}; from config, else the auto-discovered
  // set so the user can reorder/rename the defaults straight away.
  _syncWorking() {
    const list = Array.isArray(this._config.entities) ? this._config.entities : null;
    const raw = list && list.length ? list : discoverScheduleEntities(this._hass);
    const keys = this._rowKeys();
    this._working = raw
      .map((e) => (typeof e === "string" ? { entity: e } : e))
      .filter((e) => e && e.entity)
      .map((e) => {
        const item = { entity: e.entity };
        keys.forEach((k) => {
          if (e[k] !== undefined) item[k] = e[k];
        });
        return item;
      });
  }

  _serialiseEntities() {
    return (this._working || []).map((e) => {
      // An entry with no extras collapses back to a bare entity id, so a
      // hand-written YAML list survives a trip through the editor unchanged.
      const obj = { entity: e.entity };
      this._rowKeys().forEach((k) => {
        const v = e[k];
        if (typeof v === "number") {
          if (v > 0) obj[k] = v;
        } else if (v != null && String(v).trim()) {
          obj[k] = String(v).trim();
        }
      });
      return Object.keys(obj).length === 1 ? e.entity : obj;
    });
  }

  // The row data a row form displays: only the row keys, never `entity`.
  _rowData(item) {
    const data = {};
    this._rowKeys().forEach((k) => {
      if (item[k] !== undefined) data[k] = item[k];
    });
    return data;
  }

  _emit(patch) {
    const next = this._clean({ ...this._config, ...(patch || {}) });
    if (this._rowSchema()) {
      const entities = this._serialiseEntities();
      if (entities.length) next.entities = entities;
      else delete next.entities;
    }
    this._config = next;
    // Keep the top form's .data in step: <ha-form> is a controlled component, so
    // a stale .data would revert the *other* fields on the next keystroke.
    // Re-assigning the value a field already shows doesn't move its caret.
    if (this._topForm) this._topForm.data = next;
    this._sent = (this._sent || []).concat(JSON.stringify(next)).slice(-16);
    this.dispatchEvent(
      new CustomEvent("config-changed", {
        detail: { config: next },
        bubbles: true,
        composed: true,
      }),
    );
  }

  _move(i, delta) {
    const j = i + delta;
    if (j < 0 || j >= this._working.length) return;
    const [item] = this._working.splice(i, 1);
    this._working.splice(j, 0, item);
    this._emit();
    this._build();
  }

  _miniButton(glyph, title, disabled, onClick) {
    const b = document.createElement("button");
    b.textContent = glyph;
    b.title = title;
    b.setAttribute("aria-label", title);
    b.disabled = !!disabled;
    b.style.cssText =
      "flex:0 0 auto;width:28px;height:28px;line-height:1;border:none;border-radius:6px;" +
      "background:var(--secondary-background-color);color:var(--primary-text-color);" +
      `cursor:${disabled ? "default" : "pointer"};opacity:${disabled ? 0.4 : 1};`;
    b.addEventListener("click", onClick);
    return b;
  }

  _rowEl(item, i) {
    const st = this._hass.states[item.entity];
    const friendly = (st && st.attributes && st.attributes.friendly_name) || item.entity;

    const box = document.createElement("div");
    box.style.cssText =
      "border:1px solid var(--divider-color);border-radius:10px;padding:8px 12px 12px;" +
      "display:flex;flex-direction:column;gap:2px;";

    // Name/id first, buttons trailing: that keeps the header text flush-left
    // with the fields below it rather than indented past the arrows.
    const head = document.createElement("div");
    head.style.cssText = "display:flex;align-items:center;gap:4px;";
    const info = document.createElement("div");
    info.style.cssText = "flex:1 1 auto;min-width:0;overflow:hidden;";
    info.innerHTML =
      `<div style="font-size:0.9em;font-weight:500;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${esc(friendly)}</div>` +
      `<div style="font-size:0.72em;color:var(--secondary-text-color);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${esc(item.entity)}</div>`;
    head.appendChild(info);
    head.appendChild(this._miniButton("↑", "Move up", i === 0, () => this._move(i, -1)));
    head.appendChild(
      this._miniButton("↓", "Move down", i === this._working.length - 1, () => this._move(i, 1)),
    );
    head.appendChild(
      this._miniButton("✕", "Remove", false, () => {
        this._working.splice(i, 1);
        this._emit();
        this._build();
      }),
    );
    box.appendChild(head);

    box.appendChild(
      this._makeForm(
        this._rowSchema(),
        this._rowData(item),
        (v, form) => {
          // Mutate the working row and re-hand it to the form; never rebuild the
          // DOM here — that is what would drop the caret mid-word.
          Object.assign(this._working[i], v);
          this._emit();
          form.data = this._rowData(this._working[i]);
        },
        (s) => this._rowLabels()[s.name] || s.name,
      ),
    );
    return box;
  }

  _build() {
    if (!this._hass || !this._config) return;
    if (!customElements.get("ha-form") && !this._elementsTried) {
      // The editor chunk hasn't loaded yet; build again once it has (one retry,
      // so a failure degrades to rendering whatever is available).
      this._elementsTried = true;
      ensureEditorElements().then(() => this._build());
      return;
    }
    this._syncWorking();
    this.innerHTML = "";
    this._forms = [];
    this._built = true;

    const wrap = document.createElement("div");
    wrap.style.cssText = "display:flex;flex-direction:column;gap:8px;padding:4px 0;";

    const schema = this._schema();
    if (schema.length) {
      this._topForm = this._makeForm(
        schema,
        this._config,
        (v) => this._emit(v),
        (s) => this._labels()[s.name] || s.name,
        (s) => this._helpers()[s.name] || "",
      );
      wrap.appendChild(this._topForm);
    }

    if (this._rowSchema()) {
      const hint = document.createElement("div");
      hint.textContent = this._hint();
      hint.style.cssText =
        "font-size:0.82em;line-height:1.35;color:var(--secondary-text-color);margin-top:4px;";
      wrap.appendChild(hint);

      this._working.forEach((item, i) => wrap.appendChild(this._rowEl(item, i)));

      wrap.appendChild(
        this._makeForm(
          [{ name: "entity", selector: this._addSelector() }],
          {},
          (v) => {
            const id = v && v.entity;
            if (!id) return;
            this._working.push({ entity: id });
            this._emit();
            this._build(); // structural change — nothing is focused mid-gesture
          },
          () => "Add entity",
        ),
      );
    }

    this.appendChild(wrap);
  }
}

class LoadSchedulerCardEditor extends LoadSchedulerCardEditorBase {
  _schema() {
    return COMPACT_SCHEMA;
  }
  _labels() {
    return { title: "Title", history_hours: "Timeline hours", boost_minutes: "Default boost" };
  }
  _helpers() {
    return {
      title: "optional, shown above the tiles",
      history_hours: "activity timeline span (default 24)",
      boost_minutes: "blank = the load's target runtime",
    };
  }
  _rowSchema() {
    return COMPACT_ROW_SCHEMA;
  }
  _rowLabels() {
    return { name: "Name", tank_charge: "Tank charge sensor", boost_minutes: "Boost" };
  }
  _rowKeys() {
    return ["name", "tank_charge", "boost_minutes"];
  }
  _hint() {
    // One line of guidance beats a helper under every field: those repeated the
    // header immediately above them and left each row with a ragged edge.
    return (
      "Entities — reorder with the arrows. Name, tank-charge sensor and boost " +
      "are all optional, and fall back to the entity's own name and the default " +
      "boost above."
    );
  }
}

class LoadSchedulerDiagnosticCardEditor extends LoadSchedulerCardEditorBase {
  // Seed the display toggles to their defaults so the form mirrors what the
  // card actually shows (the card defaults every show_* to on, compact to off).
  setConfig(config) {
    super.setConfig({
      compact: false,
      show_rationale: true,
      show_targets: true,
      show_config: true,
      show_costs: true,
      show_controls: true,
      ...config,
    });
  }

  _schema() {
    // Two grids: the card-wide pair, then the six section toggles as a block —
    // stacked one-per-row they made the form several screens tall.
    return [
      {
        name: "",
        type: "grid",
        column_min_width: "220px",
        schema: [
          { name: "title", selector: { text: {} } },
          { name: "boost_minutes", selector: BOOST_SELECTOR },
        ],
      },
      {
        name: "",
        type: "grid",
        column_min_width: "210px",
        schema: [
          { name: "compact", selector: { boolean: {} } },
          { name: "show_rationale", selector: { boolean: {} } },
          { name: "show_targets", selector: { boolean: {} } },
          { name: "show_config", selector: { boolean: {} } },
          { name: "show_costs", selector: { boolean: {} } },
          { name: "show_controls", selector: { boolean: {} } },
        ],
      },
    ];
  }

  _labels() {
    return {
      title: "Title",
      compact: "Compact rows",
      show_rationale: "Rationale",
      show_targets: "Targets math",
      show_config: "Configuration",
      show_costs: "Schedule & cost",
      show_controls: "Controls",
      boost_minutes: "Default boost",
    };
  }

  _helpers() {
    return {
      title: "optional, shown above the panels",
      boost_minutes: "blank = the load's target runtime",
    };
  }

  _rowSchema() {
    return DIAG_ROW_SCHEMA;
  }
  _rowLabels() {
    return { name: "Name" };
  }
  _rowKeys() {
    return ["name"];
  }
  _addSelector() {
    return SCHEDULE_ENTITY_SELECTOR;
  }
  _hint() {
    return "Loads — reorder with the arrows; a blank name uses the entity's own.";
  }
}

define("load-scheduler-card", LoadSchedulerCard);
define("load-scheduler-diagnostic-card", LoadSchedulerDiagnosticCard);
define("load-scheduler-card-editor", LoadSchedulerCardEditor);
define("load-scheduler-diagnostic-card-editor", LoadSchedulerDiagnosticCardEditor);

registerCard({
  type: "load-scheduler-card",
  name: "Load Scheduler Card",
  description: "Compact upcoming-runs view for Load Scheduler loads.",
});
registerCard({
  type: "load-scheduler-diagnostic-card",
  name: "Load Scheduler Diagnostic Card",
  description: "Per-load schedule rationale: targets, config, costs and controls.",
});
