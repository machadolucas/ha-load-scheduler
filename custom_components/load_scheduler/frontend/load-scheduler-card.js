/*
 * Load Scheduler cards — two dependency-free Lovelace cards in one bundle.
 *
 * 1. `custom:load-scheduler-card` — a responsive grid of load "tiles": each tile
 *    shows a status dot (with on/idle/off label), the load name, and either its
 *    target + time-run-today and an on/off button (actionable loads) or just the
 *    next run + countdown (informational loads, e.g. a dishwasher). Tapping a
 *    tile opens one shared full-width schedule panel below the grid. Any
 *    non-scheduler entity (a plain switch/light/input_boolean) gets a basic tile
 *    instead — name, on/off dot + toggle, and how long it's been on — so this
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
  const secs = (new Date(iso) - new Date()) / 1000;
  if (secs < 60) return "now";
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

  html(entity, a, configured, effective) {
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
      content = button("start", pending ? "Starting…" : `${BOLT_SVG}Boost`, "Start boost", this.offline || pending, configured || "") +
        `<div class="boost-caption">${fmtDuration(effective)}</div>`;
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

const CARD_CSS = `
  .title { font-weight: 600; font-size: 0.92em; padding: 0 2px 7px; }
  .hint { color: var(--secondary-text-color); padding: 4px 2px; font-size: 0.82em; }
  /* No outer padding (the container is transparent); align-items: stretch so all
     tiles in a row share the row's height and look uniform. */
  .grid { display: grid; gap: 8px; padding: 0; align-items: stretch;
          grid-template-columns: repeat(auto-fill, minmax(138px, 1fr)); }
  /* Each tile is a real <ha-card>, so it inherits the active theme's card
     background / border / radius / backdrop-filter. We add only the click
     affordance, inner padding, and a primary border when hovered/selected. */
  .tile { cursor: pointer; }
  .tile:hover { --ha-card-border-color: var(--primary-color); }
  .tile.selected { --ha-card-border-color: var(--primary-color);
          box-shadow: 0 0 0 1px var(--primary-color); }
  .tile.missing { color: var(--error-color); cursor: default; }
  .tile .ti { padding: 5px 9px 7px; }
  .tile.missing .ti { font-size: 0.78em; }
  /* Status row: name (+ toggle). */
  .tile .top { display: flex; align-items: center; gap: 8px; }
  .tile .name { flex: 1 1 auto; min-width: 0; font-weight: 600; font-size: 0.9em;
          white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  /* Round, finger-sized on/off button (touch target ~36px). The button doubles
     as the status indicator: its fill is the status colour (heating/idle/on),
     transparent when off — so there's no separate dot. */
  .toggle { flex: 0 0 auto; cursor: pointer; user-select: none; width: 36px; height: 36px;
          border-radius: 50%; display: inline-flex; align-items: center; justify-content: center;
          border: 1.5px solid var(--divider-color, rgba(127,127,127,0.5));
          background: transparent; color: var(--secondary-text-color);
          transition: background 0.15s, border-color 0.15s, transform 0.1s; }
  .toggle svg { width: 18px; height: 18px; }
  .toggle.heating { background: #ff9800; border-color: #ff9800; color: #fff;
          animation: ls-glow 1.5s ease-in-out infinite; }
  .toggle.idle { background: #ffe082; border-color: #ffe082; color: #333; }
  .toggle.on { background: var(--success-color, #4caf50);
          border-color: var(--success-color, #4caf50); color: #fff; }
  .toggle:not(.unknown):hover { border-color: var(--primary-color); }
  .toggle:not(.unknown):active { transform: scale(0.92); }
  .toggle.unknown { cursor: default; border-style: dashed; }
  .tile .line { display: flex; justify-content: space-between; gap: 8px; font-size: 0.76em;
          line-height: 1.32; min-width: 0; }
  .tile .line .lk { color: var(--secondary-text-color); }
  .tile .line .lv { font-variant-numeric: tabular-nums; white-space: nowrap; min-width: 0; }
  .tile .line .lv.wrap { white-space: normal; overflow-wrap: anywhere; text-align: right; }
  .tile .muted { color: var(--secondary-text-color); }
  /* Optional tank-charge bar, sits between the name/toggle row and the body.
     Thin (~5px) and rounded; the fill's colour is set inline via --tank-color
     (JS computes a red→green gradient, saturated when near-empty). The fill's
     leading edge fades out over ~12px because the charge is only an estimate. */
  .tank { display: flex; align-items: center; gap: 6px; margin: 4px 0 2px; min-width: 0; }
  .tank .bar { position: relative; flex: 1 1 auto; min-width: 0; height: 5px; border-radius: 2.5px;
          background: color-mix(in srgb, var(--secondary-text-color) 18%, transparent);
          overflow: hidden; }
  .tank .fill { position: relative; height: 100%; border-radius: 2.5px;
          background: linear-gradient(90deg, var(--tank-color) calc(100% - 12px), transparent 100%); }
  /* Discreet slow shimmer while the tank is actively charging. */
  .tank .fill.charging::after { content: ""; position: absolute; inset: 0;
          background: repeating-linear-gradient(90deg, transparent 0, transparent 12px,
            rgba(255,255,255,0.12) 12px, rgba(255,255,255,0.12) 24px);
          background-size: 24px 100%; animation: ls-tank-shimmer 3s linear infinite; }
  .tank .pct { flex: 0 0 auto; font-size: 0.68em; font-variant-numeric: tabular-nums;
          color: var(--secondary-text-color); }
  @keyframes ls-tank-shimmer {
    0% { background-position: 0 0; }
    100% { background-position: 24px 0; }
  }
  @media (prefers-reduced-motion: reduce) {
    .tank .fill.charging::after { animation: none; }
  }
  /* The expanded schedule is its own <ha-card> too. */
  .detail { display: block; margin: 8px 0 0; font-variant-numeric: tabular-nums; }
  .detail .detail-body { padding: 6px 10px; }
  .detail-head { display: flex; align-items: center; justify-content: space-between; gap: 8px;
          margin-bottom: 3px; }
  .detail-name { font-weight: 600; font-size: 0.85em; cursor: pointer; }
  .detail-name:hover { text-decoration: underline; }
  .detail .close { cursor: pointer; color: var(--secondary-text-color); padding: 2px 6px;
          font-size: 1em; user-select: none; }
  .detail .prow { font-size: 0.78em; line-height: 1.5; }
  .detail .prow.tot { color: var(--secondary-text-color); margin-top: 3px; }
  .detail .prow.muted { color: var(--secondary-text-color); }
  /* Wrap according to card width: dashboard columns can be much narrower than
     the viewport. The boost controls keep their touch targets when wrapped. */
  .detail-cols { display: flex; flex-wrap: wrap; align-items: flex-start; gap: 4px 10px; }
  /* The floor stops the schedule rows being squeezed into two lines each; once
     the control no longer fits beside them it wraps to its own row instead. */
  .detail-main { flex: 1 1 55%; min-width: min(100%, 210px); }
  .detail-side { flex: 0 0 auto; margin-left: auto; display: flex; flex-direction: column;
          align-items: flex-start; gap: 2px; max-width: 100%; }
  /* 24h activity timeline (history-graph style), colours matching the statuses. */
  .tlwrap { margin-top: 7px; position: relative; }
  .tl { display: flex; height: 14px; border-radius: 7px; overflow: hidden;
          background: var(--divider-color, rgba(127,127,127,0.25)); cursor: pointer; }
  .tl .seg { display: block; min-width: 0; }
  .tltip { position: absolute; bottom: 22px; transform: translateX(-50%);
          background: var(--secondary-background-color, #333);
          color: var(--primary-text-color); border-radius: 6px; padding: 3px 8px;
          font-size: 0.72em; line-height: 1.35; white-space: nowrap; pointer-events: none;
          border: 1px solid var(--divider-color, rgba(127,127,127,0.4));
          box-shadow: 0 2px 8px rgba(0,0,0,0.3); z-index: 3; }
  .tltip[hidden] { display: none; }
  .tltip .tipst { display: block; font-weight: 600; text-transform: capitalize; }
  .tltip .tipdot { display: inline-block; width: 8px; height: 8px; border-radius: 50%;
          margin-right: 5px; vertical-align: middle; background: var(--disabled-text-color); }
  .tltip .tipdot.heating { background: #ff9800; }
  .tltip .tipdot.idle { background: #ffe082; }
  .tltip .tipdot.on { background: var(--success-color, #4caf50); }
  .tl .seg.heating { background: #ff9800; }
  .tl .seg.idle { background: #ffe082; }
  .tl .seg.on { background: var(--success-color, #4caf50); }
  .tl .seg.off { background: transparent; }
  .tl .seg.unknown { background: repeating-linear-gradient(135deg, transparent 0 3px,
          var(--disabled-text-color, #888) 3px 4px); }
  .tlcap { display: flex; justify-content: space-between; font-size: 0.66em;
          color: var(--secondary-text-color); margin-top: 2px; }
  .tlload { font-size: 0.78em; color: var(--secondary-text-color); margin-top: 7px; }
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
    this._timer = null; // auto-collapse handle for the detail panel
  }

  set hass(hass) {
    this._hass = hass;
    boostControls(this).update(hass);
    this._render();
  }

  connectedCallback() {
    if (this._hass) boostControls(this).update(this._hass);
    this._render();
  }

  disconnectedCallback() {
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

  // A plain switch/light/input_boolean tile: name, on/off dot + toggle, and how
  // long it's been on. Used for any entity that isn't a scheduler schedule sensor
  // so this card can replace a regular entities/glance card too.
  _basicTile(item, st) {
    const entityId = item.entity;
    const a = st.attributes || {};
    const name = item.name || a.friendly_name || entityId;
    const state = st.state;
    const isOn = state === "on";
    const toggleable = isOn || state === "off";
    const selected = this._selected === entityId;
    let toggle = "";
    if (toggleable) {
      toggle =
        `<span class="toggle ${isOn ? "on" : "off"}" data-action="toggle" ` +
        `data-entity="${esc(entityId)}" data-on="${isOn}" role="button" ` +
        `title="${isOn ? "on" : "off"} · tap to turn ${isOn ? "off" : "on"}" ` +
        `aria-label="${isOn ? "Turn off" : "Turn on"}">${POWER_SVG}</span>`;
    }
    let body = "";
    if (isOn && st.last_changed) {
      const mins = (Date.now() - new Date(st.last_changed)) / 60000;
      body = `<div class="line"><span class="lk">On for</span><span class="lv">${fmtDuration(
        mins,
      )}</span></div>`;
    } else if (!toggleable) {
      // Not an on/off entity (e.g. unavailable, or a plain sensor): show state.
      body = `<div class="line"><span class="lv muted">${esc(state)}</span></div>`;
    }
    return `<ha-card class="tile basic${
      selected ? " selected" : ""
    }" data-tile="${esc(entityId)}"><div class="ti">
      <div class="top">
        <span class="name">${esc(name)}</span>
        ${toggle}
      </div>
      ${body}
    </div></ha-card>`;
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
    if (!isFinite(num)) return "";
    const pct = Math.max(0, Math.min(100, num));
    // Continuous red→green hue; saturation high (≈90%) near empty, muted
    // (≈35%) toward full, so a full tank reads quiet and a near-empty one alarms.
    const hue = pct * 1.2;
    const sat = 90 - pct * 0.55;
    const color = `hsl(${hue.toFixed(0)}, ${sat.toFixed(0)}%, 48%)`;
    const ta = ts.attributes || {};
    const charging = a.heating === true;
    let tip = "Estimated tank charge";
    if (typeof ta.showers_left === "number" && isFinite(ta.showers_left)) {
      tip += ` · ~${Math.round(ta.showers_left)} showers left`;
    }
    if (ta.calibrated === false) tip += " (calibrating…)";
    return `<div class="tank" data-action="more-info" data-entity="${esc(
      item.tank_charge,
    )}" title="${esc(tip)}">
      <div class="bar"><div class="fill${charging ? " charging" : ""}" style="width:${pct.toFixed(
        0,
      )}%; --tank-color:${color}"></div></div>
      <span class="pct">${Math.round(pct)}%</span>
    </div>`;
  }

  _tile(item) {
    const entityId = item.entity;
    const st = this._hass.states[entityId];
    if (!st)
      return `<ha-card class="tile missing"><div class="ti">${esc(
        item.name || entityId,
      )} (unavailable)</div></ha-card>`;
    const a = st.attributes || {};
    // Anything that isn't one of our schedule sensors → a basic switch tile.
    if (!(Array.isArray(a.periods) && a.config && a.config.mode)) {
      return this._basicTile(item, st);
    }
    const c = a.config || {};
    const name = item.name || (a.friendly_name || entityId).replace(/\s*schedule$/i, "");
    const controlled = c.controlled_entity;
    const informational = c.mode === "informational" || !controlled;
    const dc = dotClass(a);
    const selected = this._selected === entityId;

    let toggle = "";
    if (!informational && (dc === "unknown" || dc === null)) {
      toggle = `<span class="toggle unknown" role="img" aria-label="${DOT_LABEL.unknown}"
        title="${DOT_LABEL.unknown}">${POWER_SVG}</span>`;
    } else if (!informational) {
      const on = observedRelay(a) === "on";
      toggle =
        `<span class="toggle ${dc}" data-action="toggle" ` +
        `data-entity="${esc(controlled)}" data-on="${on}" role="button" ` +
        `title="${DOT_LABEL[dc]} · tap to turn ${on ? "off" : "on"}" ` +
        `aria-label="${on ? "Turn off" : "Turn on"}">${POWER_SVG}</span>`;
    }

    let body;
    if (informational) {
      body =
        st.state && st.state !== "unknown" && st.state !== "unavailable"
          ? `<div class="line"><span class="lk">Next</span><span class="lv wrap">${fmtClock(
              st.state,
            )} · ${fmtRelative(st.state)}</span></div>`
          : `<div class="line"><span class="lv wrap muted">no run scheduled</span></div>`;
    } else {
      body =
        `<div class="line"><span class="lk">Target</span><span class="lv">${this._targetText(
          entityId,
          a,
        )}</span></div>` +
        `<div class="line"><span class="lk">Today</span><span class="lv">${a.delivery_source === "unavailable"
          ? "—" : fmtDuration(a.delivered_minutes || 0)}</span></div>`;
      const summary = [decisionLabel(a), dc === "unknown" ? "Relay unknown" : ""].filter(Boolean).join(" · ");
      if (summary) body += `<div class="line"><span class="lv wrap muted">${esc(summary)}</span></div>`;
    }

    return `<ha-card class="tile${
      selected ? " selected" : ""
    }" data-tile="${esc(entityId)}"><div class="ti">
      <div class="top">
        <span class="name">${esc(name)}</span>
        ${toggle}
      </div>
      ${this._tankBar(item, a)}
      ${body}
    </div></ha-card>`;
  }

  // The single shared detail panel rendered below the grid for the selected tile:
  // the upcoming schedule (scheduler loads) plus a 24h activity timeline.
  _detail() {
    if (!this._selected) return "";
    const st = this._hass.states[this._selected];
    if (!st) return "";
    const a = st.attributes || {};
    const c = a.config || {};
    const item = this._entities().find((e) => e.entity === this._selected);
    const name =
      (item && item.name) || (a.friendly_name || this._selected).replace(/\s*schedule$/i, "");
    const isScheduler = Array.isArray(a.periods) && a.config && a.config.mode;
    // Clicking the title opens the controlled switch's more-info (or the
    // schedule sensor itself for informational loads with nothing to control).
    const moreEntity = c.controlled_entity || this._selected;
    let main = "";
    if (isScheduler) {
      const sym = currencySymbol(this._hass);
      const ps = a.periods || [];
      main += ps.length
        ? ps
            .map((p) => {
              const mins = (new Date(p.end) - new Date(p.start)) / 60000;
              return `<div class="prow">${fmtClock(p.start)} → ${fmtClock(p.end)} · ${fmtDuration(
                mins,
              )}</div>`;
            })
            .join("")
        : `<div class="prow muted">No runs scheduled.</div>`;
      const tot = [];
      if (a.scheduled_minutes) tot.push(`${fmtDuration(a.scheduled_minutes)} total`);
      if (a.est_cost) tot.push(`est ${sym}${a.est_cost.toFixed(2)}`);
      if (tot.length) main += `<div class="prow tot">${tot.join(" · ")}</div>`;
      const facts = decisionFacts(a);
      if (facts) {
        main = `<div class="prow"><strong>${esc(decisionLabel(a))}</strong> · ${esc(facts)}</div>${main}`;
      }
    }
    // Keep boost controls beside the schedule where there is room, otherwise
    // let them wrap intact below it.
    const side = this._boostHtml(item, a);
    const cols = side
      ? `<div class="detail-cols"><div class="detail-main">${main}</div>${side}</div>`
      : main;
    return `<ha-card class="detail"><div class="detail-body">
      <div class="detail-head">
        <span class="detail-name" data-action="more-info" data-entity="${esc(moreEntity)}">${esc(
          name,
        )} — ${
          isScheduler ? "schedule" : "activity"
        }</span>
        <span class="close" data-close="1">✕</span>
      </div>${cols}${this._timelineHtml()}</div></ha-card>`;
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
    if (!ctl.boost) return ""; // informational load: nothing to boost
    const { configured, effective } = this._boostMinutes(item, a);
    return `<div class="detail-side">${boostControls(this).html(this._selected, a, configured, effective)}</div>`;
  }

  _historyHours() {
    const h = Number(this._config.history_hours);
    return h > 0 ? Math.min(h, 168) : 24;
  }

  // The on/off (and, for a heater, heating/idle) timeline bar for the selection.
  _timelineHtml() {
    const hours = this._historyHours();
    const span = fmtDuration(hours * 60);
    const h = this._historyData;
    if (h && h.id === this._selected && h.none) return ""; // nothing to chart
    if (!h || h.id !== this._selected) {
      return `<div class="tlload">Loading last ${span} of activity…</div>`;
    }
    if (h.error) return `<div class="tlload">Activity history unavailable.</div>`;
    if (!h.segments || !h.segments.length) {
      return `<div class="tlload">No activity in the last ${span}.</div>`;
    }
    const segs = h.segments
      .map((s) => {
        const dur = Math.max(0, s.end - s.start);
        const range = `${fmtClock(new Date(s.start).toISOString())} – ${fmtClock(
          new Date(s.end).toISOString(),
        )}`;
        return `<span class="seg ${s.status}" style="flex:${dur}" data-status="${s.status}" data-range="${esc(
          range,
        )}"></span>`;
      })
      .join("");
    // The tooltip is positioned/filled on hover or tap (see _showTip).
    return `<div class="tlwrap"><div class="tl">${segs}</div>
      <div class="tltip" hidden></div>
      <div class="tlcap"><span>${span} ago</span><span>now</span></div></div>`;
  }

  // Which real entities back the timeline, and how to read their status.
  _historyEntities(selectedId) {
    const st = this._hass.states[selectedId];
    if (!st) return null;
    const a = st.attributes || {};
    const c = a.config || {};
    if (Array.isArray(a.periods) && c.mode) {
      if (!c.controlled_entity) return null; // informational: nothing to chart
      const fbSt = c.feedback_entity && this._hass.states[c.feedback_entity];
      return {
        controlled: c.controlled_entity,
        feedback: c.feedback_entity || null,
        idleW: Number(c.feedback_idle_w) || 0,
        // History is fetched with no_attributes, so the unit comes from the
        // live state; a sensor's unit doesn't change within the window.
        feedbackUnit:
          fbSt && fbSt.attributes ? fbSt.attributes.unit_of_measurement : undefined,
        mode: "scheduler",
      };
    }
    return { controlled: selectedId, feedback: null, idleW: 0, mode: "basic" };
  }

  async _loadHistory(selectedId) {
    const info = this._historyEntities(selectedId);
    if (!info) {
      this._historyData = { id: selectedId, none: true };
      return;
    }
    const hours = this._historyHours();
    const end = new Date();
    const start = new Date(end.getTime() - hours * 3600000);
    const ids = info.feedback ? [info.controlled, info.feedback] : [info.controlled];
    let data;
    try {
      const res = await this._hass.callWS({
        type: "history/history_during_period",
        start_time: start.toISOString(),
        end_time: end.toISOString(),
        entity_ids: ids,
        minimal_response: true,
        no_attributes: true,
        significant_changes_only: true,
      });
      if (this._selected !== selectedId) return; // selection changed mid-fetch
      const ctrl = this._normSeries(res[info.controlled]);
      const fb = info.feedback ? this._normSeries(res[info.feedback]) : null;
      data = {
        id: selectedId,
        segments: this._buildSegments(start.getTime(), end.getTime(), ctrl, fb, info),
      };
    } catch (err) {
      data = { id: selectedId, error: true };
    }
    if (this._selected !== selectedId) return;
    this._historyData = data;
    this._sig = null; // force a one-off rebuild to show the timeline
    this._render();
  }

  // Compressed history rows → time-ordered [{t(ms), state}].
  _normSeries(arr) {
    if (!Array.isArray(arr)) return [];
    const out = [];
    for (const e of arr) {
      const state = e.s != null ? e.s : e.state;
      if (state == null) continue;
      let t;
      if (e.lc != null) t = e.lc * 1000;
      else if (e.lu != null) t = e.lu * 1000;
      else if (e.last_changed) t = Date.parse(e.last_changed);
      else if (e.last_updated) t = Date.parse(e.last_updated);
      else continue;
      out.push({ t, state });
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
    // Value in force at t (the last sample with e.t <= t; null before the
    // first). The boundaries are visited in ascending order, so each series
    // keeps a cursor that only moves forward — O(n) overall instead of a
    // rescan per boundary (a power sensor logs 10-20k points a day).
    const stepper = (series) => {
      let i = 0;
      let v = null;
      return (t) => {
        while (i < series.length && series[i].t <= t) v = series[i++].state;
        return v;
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
        const p = parseFloat(v);
        if (Number.isFinite(p)) {
          status = powerToWatts(p, info.feedbackUnit) >= info.idleW ? "heating" : "idle";
        } else if (v === "on" || v === "heating") status = "heating";
        else if (v === "off") status = "idle";
      }
      const last = segs[segs.length - 1];
      if (last && last.status === status) last.end = t1;
      else segs.push({ start: t0, end: t1, status });
    }
    return segs;
  }

  // (Re)start the auto-collapse countdown. Also called from the panel's own
  // controls, so interacting with one doesn't leave the user a second away
  // from the panel vanishing under them.
  _armCollapse() {
    if (this._timer) clearTimeout(this._timer);
    this._timer = setTimeout(() => {
      const root = this.getRootNode?.();
      const active = root?.activeElement || document.activeElement;
      if (this._boostUI?.busy || (this.contains?.(active) && active?.closest?.("[data-boost-entity]"))) {
        this._armCollapse();
        return;
      }
      this._selected = null;
      this._timer = null;
      this._render();
    }, 60000);
  }

  // Only (re)arm the auto-collapse timer when the selection actually changes —
  // `_render` runs on every (frequent) hass update and must not reset it.
  _select(id) {
    this._selected = id;
    this._historyData = null; // show "loading" until the fetch returns
    this._tipPinned = false;
    if (this._timer) {
      clearTimeout(this._timer);
      this._timer = null;
    }
    if (id) {
      this._loadHistory(id); // async; re-renders the timeline when ready
      this._armCollapse();
    }
    this._render();
  }

  _onClick(e) {
    // Tap on a timeline segment → pin its tooltip (touch-friendly). Tap anywhere
    // else first dismisses a pinned tooltip.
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
    if (action) {
      e.stopPropagation(); // never open the detail panel from a control
      const entity = action.dataset.entity;
      if (action.dataset.action === "more-info") {
        if (entity) {
          this.dispatchEvent(
            new CustomEvent("hass-more-info", {
              detail: { entityId: entity },
              bubbles: true,
              composed: true,
            }),
          );
        }
        return;
      }
      if (boostControls(this).handle(action)) return;
      const on = action.dataset.on === "true";
      if (this._hass && entity) {
        this._hass.callService("homeassistant", on ? "turn_off" : "turn_on", {
          entity_id: entity,
        });
      }
      return;
    }
    if (e.target.closest("[data-close]")) {
      this._select(null);
      return;
    }
    const tile = e.target.closest("[data-tile]");
    if (tile && tile.dataset.tile) {
      const id = tile.dataset.tile;
      this._select(this._selected === id ? null : id);
    }
  }

  // Fill + position the activity-timeline tooltip over a segment. ``clientX``
  // follows the cursor on hover; null centres it on the segment (tap).
  _showTip(seg, clientX) {
    if (!this._root) return;
    const wrap = this._root.querySelector(".tlwrap");
    const tip = wrap && wrap.querySelector(".tltip");
    if (!tip) return;
    const status = seg.dataset.status;
    // dataset hands back the *decoded* attribute, so it is raw text again here.
    tip.innerHTML =
      `<span class="tipst"><span class="tipdot ${esc(status)}"></span>${esc(status)}</span>` +
      `${esc(seg.dataset.range)}`;
    const wr = wrap.getBoundingClientRect();
    const sr = seg.getBoundingClientRect();
    const x = (clientX != null ? clientX : sr.left + sr.width / 2) - wr.left;
    tip.hidden = false;
    const half = tip.offsetWidth / 2;
    tip.style.left = `${Math.max(half + 2, Math.min(x, wr.width - half - 2))}px`;
  }

  _hideTip() {
    const tip = this._root && this._root.querySelector(".tltip");
    if (tip) tip.hidden = true;
  }

  _onPointerMove(e) {
    if (e.pointerType === "touch") return; // touch uses tap-to-pin
    const tip = this._root && this._root.querySelector(".tltip");
    if (!tip) return;
    const seg = e.target.closest && e.target.closest(".seg");
    if (seg) this._showTip(seg, e.clientX);
    else if (!this._tipPinned) tip.hidden = true;
  }

  // A compact string of everything the output depends on. HA fires `set hass`
  // on every unrelated state change; rebuilding innerHTML each time destroys the
  // DOM mid-hover/click (flicker + missed clicks). We rebuild only when this
  // changes — plus a 1-minute bucket so relative times still tick.
  _signature() {
    const parts = [this._configJson, this._selected || "", Math.floor(Date.now() / 60000), this._boostUI?.revision];
    for (const it of this._entities()) {
      const st = this._hass.states[it.entity];
      if (!st) {
        parts.push(`${it.entity}:missing`);
        continue;
      }
      const a = st.attributes || {};
      const c = a.config || {};
      const periods = a.periods || [];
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
          a.running,
          a.friendly_name,
          a.target_minutes,
          a.delivered_minutes,
          a.scheduled_minutes,
          a.est_cost,
          a.boost_until,
          c.controlled_entity,
          c.mode,
          periods.map((p) => `${p.start}-${p.end}`).join(","),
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
      this.appendChild(this._root);
      this._root.addEventListener("click", (e) => this._onClick(e));
      this._root.addEventListener("pointermove", (e) => this._onPointerMove(e));
      this._root.addEventListener("pointerleave", () => {
        if (!this._tipPinned) this._hideTip();
      });
      for (const event of ["focusin", "focusout"]) {
        this._root.addEventListener(event, e => {
          if (e.target.closest?.("[data-boost-entity]")) this._armCollapse();
        });
      }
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
    renderWithBoostFocus(this._root, `<style>${CARD_CSS}${BOOST_CSS}</style>${title}${grid}${this._detail()}`);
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
    ["Target", fmtDuration(a.target_minutes)],
    ["Done today", a.delivery_source === "unavailable" ? "—" : fmtDuration(a.delivered_minutes)],
    ["Measurement", delivery && (a.delivery_provisional ? `${delivery} · provisional` : delivery)],
    ["Remaining", fmtDuration(a.remaining_minutes)],
  ];
  if (c.min_service_minutes) {
    pairs.push([
      "Min-service",
      `${fmtDuration(c.min_service_minutes)} (${fmtDuration(a.min_service_remaining)} left)`,
    ]);
  }
  if (c.cap != null) pairs.push(["Price cap", `${sym}${esc(c.cap)}/kWh`]);
  if (c.keep_on_price != null) pairs.push(["Keep on at buy price", `≤ ${sym}${esc(c.keep_on_price)}/kWh`]);
  pairs.push(["Scheduled", fmtDuration(a.scheduled_minutes)]);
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
      const mins = (new Date(p.end) - new Date(p.start)) / 60000;
      const cost = p.avg_cost ? ` · ${sym}${p.avg_cost.toFixed(3)}/kWh` : "";
      return `<div>${fmtClock(p.start)} → ${fmtClock(p.end)} · ${fmtDuration(mins)} ${
        SOURCE_ICON[p.source] || ""
      }${cost}</div>`;
    })
    .join("");
  const tot = [];
  if (a.scheduled_minutes) tot.push(`${fmtDuration(a.scheduled_minutes)} total`);
  if (a.est_cost) tot.push(`est ${sym}${a.est_cost.toFixed(2)}`);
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
    const done = fmtDuration(a.delivered_minutes || 0);
    return c.min_service_minutes
      ? `Done for today — its daily minimum is already covered (${done} run).`
      : `Done for today — the target is already met (${done} run).`;
  }
  if (r.skip_reason === "no_slots_in_window") {
    return "Nothing scheduled: no price slots fall inside this load's time window yet.";
  }
  if (r.skip_reason === "all_above_cap") {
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

  const target = a.target_minutes || 0;
  const done = a.delivered_minutes || 0;
  if (target > 0) {
    let s = `Needs ${fmtDuration(target)} today`;
    if (done > 0) {
      s += `; ${fmtDuration(done)} already ran, so ${fmtDuration(a.remaining_minutes || 0)} left`;
    }
    parts.push(s + ".");
  } else if (c.min_service_minutes) {
    parts.push(`The plan includes its ${fmtDuration(c.min_service_minutes)} daily minimum.`);
  }

  let s =
    c.mode === "sequential"
      ? `Booked the cheapest continuous ${fmtDuration(mins)}`
      : `Booked the cheapest ${fmtDuration(mins)}`;
  if (r.cap != null) s += ` at or below your ${sym}${esc(r.cap)}/kWh cap`;
  if (r.cheapest_cost != null) s += ` (cheapest ${priceText(sym, r.cheapest_cost)})`;
  if (a.est_cost) s += ` — about ${sym}${a.est_cost.toFixed(2)}`;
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
    this._render();
  }

  connectedCallback() {
    if (this._hass) boostControls(this).update(this._hass);
    this._render();
  }

  disconnectedCallback() { this._boostUI?.disconnect(); }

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
      hass.config && hass.config.currency,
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
    let html = "";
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
    renderWithBoostFocus(this._card, `<style>${DIAG_CSS}${BOOST_CSS}</style>${title}${body}`);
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
