/*
 * Headless checks for the bundled Lovelace cards' UI editors.
 *
 * The card bundle is plain browser JS with no build step and no test runner, so
 * this stubs just enough DOM (document.createElement, customElements, a host
 * HTMLElement with event plumbing) to load the bundle and drive the editors the
 * way Home Assistant's card-editor dialog does: set hass, set the config, fire
 * `value-changed` off an <ha-form>, and feed every emitted `config-changed`
 * straight back in as the dialog's echo.
 *
 * What it guards is the class of bug that shipped in 0.15.0: an editor field
 * that renders as nothing (an undefined custom element is an inert zero-size
 * box), and the ha-form-specific hazards behind it — a stale `.data` reverting
 * the other fields on the next keystroke, and the echoed config rebuilding the
 * DOM under the cursor.
 *
 * Run directly (`node tests/frontend/card_editor_test.mjs`) or via pytest,
 * which wraps it in tests/test_frontend_card.py.
 */

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const BUNDLE = path.join(
  HERE,
  "..",
  "..",
  "custom_components",
  "load_scheduler",
  "frontend",
  "load-scheduler-card.js",
);

/* ---- minimal DOM ---- */

const registry = new Map();

class El {
  constructor(tag) {
    this.tagName = tag;
    this.children = [];
    this.style = { cssText: "" };
    this.dataset = {};
    this._listeners = {};
  }
  appendChild(child) {
    this.children.push(child);
    return child;
  }
  addEventListener(type, fn) {
    (this._listeners[type] = this._listeners[type] || []).push(fn);
  }
  removeEventListener() {}
  dispatchEvent(ev) {
    (this._listeners[ev.type] || []).forEach((fn) => fn(ev));
    return true;
  }
  setAttribute() {}
  getAttribute() {
    return null;
  }
  set innerHTML(v) {
    this._html = v;
    if (v === "") this.children = [];
  }
  get innerHTML() {
    return this._html || "";
  }
  // Test helpers.
  fire(type, detail) {
    this.dispatchEvent({ type, detail, stopPropagation() {} });
  }
  descendants() {
    return this.children.flatMap((c) => [c, ...(c.descendants ? c.descendants() : [])]);
  }
  forms() {
    return this.descendants().filter((e) => e.tagName === "ha-form");
  }
}

class HostElement extends El {
  constructor() {
    super("host");
  }
}

globalThis.HTMLElement = HostElement;
globalThis.document = { createElement: (tag) => new El(tag) };
globalThis.customElements = {
  // ha-form must look defined: the editors fall back to loadCardHelpers()
  // otherwise, which is browser-only.
  get: (name) => (name === "ha-form" ? function HaForm() {} : registry.get(name)),
  define: (name, cls) => registry.set(name, cls),
};
globalThis.window = { customCards: [] };
globalThis.CustomEvent = class CustomEventStub {
  constructor(type, init) {
    this.type = type;
    Object.assign(this, init);
  }
};

const { renderWithBoostFocus, ScheduledBoostControls } = new Function(
  fs.readFileSync(BUNDLE, "utf8") + "; return { renderWithBoostFocus, ScheduledBoostControls };",
)();

/* ---- fixtures ---- */

const scheduleState = (friendlyName) => ({
  state: "on",
  attributes: {
    friendly_name: friendlyName,
    periods: [],
    config: { mode: "cheapest" },
  },
});

const hass = {
  config: { currency: "EUR" },
  states: {
    "sensor.a_schedule": scheduleState("A Schedule"),
    "sensor.b_schedule": scheduleState("B Schedule"),
    "switch.plug": { state: "off", attributes: { friendly_name: "Plug" } },
  },
};

// Mount an editor the way the dialog does, echoing every emit back at it.
function mountEditor(tagName, config, h = hass) {
  const Cls = registry.get(tagName);
  const el = new Cls();
  if (el.connectedCallback) el.connectedCallback();
  const emitted = [];
  el.addEventListener("config-changed", (ev) => {
    emitted.push(ev.detail.config);
    el.setConfig(ev.detail.config);
  });
  el.hass = h;
  el.setConfig(config);
  return { el, emitted };
}

/* ---- checks ---- */

// Field names anywhere in a schema — the layout nests fields inside `grid`
// wrappers, so a check shouldn't care how they happen to be grouped today.
function fieldNames(schema) {
  return schema.flatMap((s) => (s.schema ? fieldNames(s.schema) : [s.name]));
}
const hasFields = (form, names) => {
  const present = fieldNames(form.schema);
  return names.every((n) => present.includes(n));
};

let failures = 0;
const check = (cond, msg) => {
  console.log(`${cond ? "  ok  " : "  FAIL"} ${msg}`);
  if (!cond) failures += 1;
};

console.log("compact card editor");
{
  const { el, emitted } = mountEditor("load-scheduler-card-editor", {
    type: "custom:load-scheduler-card",
    entities: [
      { entity: "sensor.a_schedule", name: "A", tank_charge: "sensor.tank" },
      "sensor.b_schedule",
      "switch.plug",
    ],
    grid_options: { columns: "full" },
  });
  const forms = el.forms();

  check(forms.length === 5, `renders 5 ha-forms (top + 3 rows + add), got ${forms.length}`);
  check(
    hasFields(forms[0], ["title", "history_hours", "boost_minutes"]),
    "top form exposes title, history_hours and boost_minutes",
  );
  check(
    hasFields(forms[1], ["name", "tank_charge", "boost_minutes"]),
    "each row exposes name, tank_charge and boost_minutes",
  );

  forms[0].fire("value-changed", { value: { ...forms[0].data, title: "Loads", history_hours: 48 } });
  check(emitted.at(-1).title === "Loads", "title is emitted");
  check(emitted.at(-1).history_hours === 48, "history_hours is emitted");
  check(emitted.at(-1).grid_options.columns === "full", "unrelated config keys are preserved");
  check(forms[0].data.title === "Loads", "the form's .data is kept in step with the emit");

  // The regression this guards: a stale .data would revert `title` here.
  forms[0].fire("value-changed", { value: { ...forms[0].data, boost_minutes: 90 } });
  check(
    emitted.at(-1).title === "Loads" && emitted.at(-1).boost_minutes === 90,
    "a second edit does not revert the first field",
  );

  forms[2].fire("value-changed", { value: { name: "Bee", boost_minutes: 30 } });
  const c = emitted.at(-1);
  check(
    c.entities[1].name === "Bee" && c.entities[1].boost_minutes === 30,
    "a bare-string row gains name + boost as an object",
  );
  check(c.entities[2] === "switch.plug", "an untouched row stays a bare entity id");
  check(c.entities[0].tank_charge === "sensor.tank", "an existing tank_charge is preserved");

  forms[2].fire("value-changed", { value: { name: undefined, boost_minutes: undefined } });
  check(
    emitted.at(-1).entities[1] === "sensor.b_schedule",
    "clearing every override collapses the row back to a bare entity id",
  );
}

console.log("diagnostic card editor");
{
  const { el, emitted } = mountEditor("load-scheduler-diagnostic-card-editor", {
    type: "custom:load-scheduler-diagnostic-card",
    compact: true,
    entities: ["sensor.a_schedule", "sensor.b_schedule"],
  });
  const forms = el.forms();

  check(forms.length === 4, `renders 4 ha-forms (top + 2 rows + add), got ${forms.length}`);
  check(
    !fieldNames(forms[0].schema).includes("entities"),
    "entities is off the top form (the rows replace it)",
  );
  check(
    hasFields(forms[0], ["title", "boost_minutes", "compact", "show_rationale", "show_costs"]),
    "top form still exposes every card-wide option after the regrouping",
  );
  check(
    forms[0].data.compact === true && forms[0].data.show_costs === true,
    "stored values win over the seeded show_* defaults",
  );

  forms[1].fire("value-changed", { value: { name: "Alpha" } });
  check(
    emitted.at(-1).entities[0].name === "Alpha" && emitted.at(-1).entities[1] === "sensor.b_schedule",
    "a per-entity name override is emitted in object form",
  );

  forms[0].fire("value-changed", { value: { ...forms[0].data, show_costs: false } });
  check(emitted.at(-1).show_costs === false, "a false toggle survives the config cleaner");
}

console.log("diagnostic card rendering");
{
  const Card = registry.get("load-scheduler-diagnostic-card");
  const card = new Card();
  card.setConfig({
    type: "custom:load-scheduler-diagnostic-card",
    entities: [{ entity: "sensor.a_schedule", name: "Alpha" }, "sensor.b_schedule"],
  });
  card.hass = hass;
  const html = card.children[0].innerHTML;
  check(html.includes("Alpha"), "the {entity, name} object form renders its name override");
  check(html.includes("B"), "a bare-string entry alongside it still renders");
}

console.log("markup escaping");
{
  const EVIL = `<img src=x onerror="alert(1)">`;
  const ESCAPED = "&lt;img src=x onerror=&quot;alert(1)&quot;&gt;";
  const evilHass = {
    config: { currency: "EUR" },
    states: {
      "sensor.evil_schedule": {
        state: "unknown",
        attributes: {
          friendly_name: EVIL,
          periods: [],
          status: `<script>s()</script>`,
          config: { mode: "non_sequential", controlled_entity: "switch.x", priority: `<i>p</i>` },
        },
      },
      "switch.evil": { state: `<script>s()</script>`, attributes: { friendly_name: EVIL } },
    },
  };
  const clean = (html) => !/<img|<script|<i>/.test(html);

  const Compact = registry.get("load-scheduler-card");
  const cc = new Compact();
  cc.setConfig({
    title: `"><script>t()</script>`,
    entities: ["sensor.evil_schedule", "switch.evil", { entity: "sensor.gone", name: EVIL }],
  });
  cc.hass = evilHass;
  const ch = cc.children[0].innerHTML;
  check(clean(ch), "compact card: no raw markup from names, states or the title");
  check(ch.includes(ESCAPED), "compact card: a malicious friendly_name renders as escaped text");
  check(ch.includes("&lt;script&gt;s()&lt;/script&gt;"), "compact card: a basic tile's raw state is escaped");

  const Diag = registry.get("load-scheduler-diagnostic-card");
  const dc = new Diag();
  dc.setConfig({
    title: `"><script>t()</script>`,
    entities: ["sensor.evil_schedule", { entity: "sensor.gone", name: EVIL }],
  });
  dc.hass = evilHass;
  dc._expanded.add("sensor.evil_schedule"); // show the Configuration section too
  dc._sig = null;
  dc._render();
  const dh = dc.children[0].innerHTML;
  check(clean(dh), "diagnostic card: no raw markup from names, status, config or the title");
  check(dh.includes(ESCAPED), "diagnostic card: a malicious friendly_name renders as escaped text");

  const { el } = mountEditor(
    "load-scheduler-card-editor",
    { entities: ["sensor.evil_schedule"] },
    evilHass,
  );
  const infos = el.descendants().map((d) => d.innerHTML).filter((h) => h.includes("evil_schedule"));
  check(
    infos.length > 0 && infos.every(clean) && infos.some((h) => h.includes(ESCAPED)),
    "editor: the row header escapes the entity's friendly_name",
  );
}

// A load device with its sibling controls, for the signature checks.
function deviceHass(target) {
  return {
    config: { currency: "EUR" },
    entities: {
      "sensor.a_schedule": {
        entity_id: "sensor.a_schedule",
        device_id: "d1",
        platform: "load_scheduler",
        translation_key: "schedule",
      },
      "switch.a_enabled": { entity_id: "switch.a_enabled", device_id: "d1" },
      "button.a_boost": { entity_id: "button.a_boost", device_id: "d1" },
      "number.a_target": { entity_id: "number.a_target", device_id: "d1" },
    },
    states: {
      "sensor.a_schedule": {
        state: "unknown",
        attributes: {
          friendly_name: "A Schedule",
          periods: [],
          target_minutes: 60,
          config: { mode: "non_sequential", controlled_entity: "switch.heater" },
        },
      },
      "number.a_target": { state: String(target), attributes: { unit_of_measurement: "min" } },
      "switch.a_enabled": { state: "on", attributes: {} },
      "button.a_boost": { state: "unknown", attributes: {} },
    },
  };
}
const withState = (h, id, st) => ({ ...h, states: { ...h.states, [id]: st } });

console.log("diagnostic card render gate");
{
  const Diag = registry.get("load-scheduler-diagnostic-card");
  const card = new Diag();
  card.setConfig({ entities: ["sensor.a_schedule"] }); // show_controls defaults on
  const h1 = deviceHass(60);
  card.hass = h1;
  const root = card.children[0];
  // Expand so the controls (and the target stepper) are in the output.
  card._expanded.add("sensor.a_schedule");
  card._render();
  check(root.innerHTML.includes("60min"), "the target stepper shows the number's value + unit");

  root.innerHTML = "SENTINEL";
  const h2 = withState(h1, "sensor.unrelated", { state: "1", attributes: {} });
  card.hass = h2;
  check(root.innerHTML === "SENTINEL", "an unrelated state change does not rebuild the card");

  const h3 = withState(h2, "number.a_target", {
    state: "90",
    attributes: { unit_of_measurement: "min" },
  });
  card.hass = h3;
  check(root.innerHTML.includes("90min"), "a target number change re-renders");

  root.innerHTML = "SENTINEL";
  const sched = h3.states["sensor.a_schedule"];
  card.hass = withState(h3, "sensor.a_schedule", {
    ...sched,
    attributes: { ...sched.attributes, friendly_name: "Renamed Schedule" },
  });
  check(root.innerHTML.includes("Renamed"), "a schedule sensor change re-renders");

  root.innerHTML = "SENTINEL";
  card._onClick({
    target: { closest: (sel) => (sel === ".row" ? { dataset: { entity: "sensor.a_schedule" } } : null) },
    stopPropagation() {},
  });
  check(root.innerHTML !== "SENTINEL", "toggling a panel's details re-renders");
}

console.log("compact card render gate");
{
  const Compact = registry.get("load-scheduler-card");
  const card = new Compact();
  card.setConfig({}); // auto-discovery
  const h1 = deviceHass(60);
  card.hass = h1;
  const root = card.children[0];
  check(root.innerHTML.includes('data-tile="sensor.a_schedule"'), "auto-discovery finds the schedule sensor");
  check(root.innerHTML.includes(">1h<"), "the tile shows the target from the sibling number");

  root.innerHTML = "SENTINEL";
  card.hass = withState(h1, "sensor.unrelated", { state: "1", attributes: {} });
  check(root.innerHTML === "SENTINEL", "an unrelated state change does not rebuild the tiles");

  card.hass = withState(h1, "number.a_target", {
    state: "90",
    attributes: { unit_of_measurement: "min" },
  });
  check(root.innerHTML.includes(">1h30<"), "a target number change shows immediately");
}

console.log("activity timeline");
{
  // The pre-cursor implementation: rescan each series from the start per
  // boundary. The cursor sweep must produce identical segments.
  function referenceSegments(start, end, ctrl, fb, info) {
    const times = new Set([start]);
    for (const e of ctrl) if (e.t > start && e.t < end) times.add(e.t);
    if (fb) for (const e of fb) if (e.t > start && e.t < end) times.add(e.t);
    const sorted = [...times].sort((a, b) => a - b);
    sorted.push(end);
    const valAt = (series, t) => {
      let v = null;
      for (const e of series) {
        if (e.t <= t) v = e.state;
        else break;
      }
      return v;
    };
    const segs = [];
    for (let i = 0; i < sorted.length - 1; i++) {
      const t0 = sorted[i];
      const t1 = sorted[i + 1];
      if (t1 <= t0) continue;
      const relay = valAt(ctrl, t0);
      let status = "unknown";
      if (relay === "off") {
        status = "off";
      } else if (relay === "on") {
        status = "on";
        if (info.mode === "scheduler" && fb) {
          const v = valAt(fb, t0);
          const p = parseFloat(v);
          if (Number.isFinite(p)) status = p >= info.idleW ? "heating" : "idle";
          else if (v === "on" || v === "heating") status = "heating";
          else if (v === "off") status = "idle";
        }
      }
      const last = segs[segs.length - 1];
      if (last && last.status === status) last.end = t1;
      else segs.push({ start: t0, end: t1, status });
    }
    return segs;
  }

  let seed = 12345;
  const rand = () => ((seed = (seed * 1103515245 + 12345) % 2147483648) / 2147483648);
  const pick = (xs) => xs[Math.floor(rand() * xs.length)];
  // Coarse timestamps so equal-time samples (and samples before start/at end)
  // occur; sorted the same way _normSeries does (stable).
  const series = (n, values) =>
    Array.from({ length: n }, () => ({ t: Math.floor(rand() * 40) * 25, state: pick(values) })).sort(
      (x, y) => x.t - y.t,
    );

  const Compact = registry.get("load-scheduler-card");
  const card = new Compact();
  let same = true;
  for (let trial = 0; trial < 200; trial++) {
    const ctrl = series(1 + Math.floor(rand() * 30), ["on", "off", "unavailable"]);
    const fb =
      trial % 3 === 0
        ? null
        : series(Math.floor(rand() * 60), ["0", "12", "49.9", "50", "1500", "unavailable", "unknown", "on", "off"]);
    const info = { idleW: 50, mode: trial % 5 === 0 ? "basic" : "scheduler" };
    const got = card._buildSegments(100, 900, ctrl, fb, info);
    const want = referenceSegments(100, 900, ctrl, fb, info);
    if (JSON.stringify(got) !== JSON.stringify(want)) {
      same = false;
      console.log("    mismatch", JSON.stringify({ ctrl, fb, info, got, want }));
      break;
    }
  }
  check(same, "the cursor sweep matches the rescanning reference on 200 random series");

  const ctrl = [{ t: 0, state: "on" }];
  const kw = [{ t: 0, state: "1.5" }];
  const statusFor = (unit) =>
    card._buildSegments(100, 200, ctrl, kw, { idleW: 50, mode: "scheduler", feedbackUnit: unit })[0]
      .status;
  check(statusFor("kW") === "heating", "a 1.5 kW feedback reading counts as heating");
  check(statusFor("W") === "idle", "a 1.5 W feedback reading is idle");
  check(statusFor(undefined) === "idle", "a unit-less feedback reading is taken as watts");
  const tiny = (unit) =>
    card._buildSegments(100, 200, ctrl, [{ t: 0, state: "0.2" }], {
      idleW: 50,
      mode: "scheduler",
      feedbackUnit: unit,
    })[0].status;
  check(
    tiny("mW") === "idle" && tiny("MW") === "heating",
    "mW and MW are not confused (case-sensitive units)",
  );

  const history = card._buildSegments(
    100, 400,
    [{ t: 200, state: "on" }, { t: 300, state: "off" }],
    [{ t: 100, state: "unavailable" }],
    { idleW: 50, mode: "scheduler" },
  );
  check(history.map((s) => s.status).join(",") === "unknown,on,off",
    "missing relay history is unknown and missing feedback only establishes that the relay was on");
}

console.log("diagnostic narration");
{
  const Diag = registry.get("load-scheduler-diagnostic-card");
  const card = new Diag();
  card.setConfig({ entities: ["sensor.m_schedule"] });
  card.hass = {
    config: { currency: "EUR" },
    states: {
      "sensor.m_schedule": {
        state: "unknown",
        attributes: {
          friendly_name: "M Schedule",
          periods: [],
          target_minutes: 60,
          remaining_minutes: 10,
          rationale: { skip_reason: "below_min_run" },
          config: { mode: "non_sequential", controlled_entity: "switch.m", min_run_minutes: 30 },
        },
      },
    },
  };
  const html = card.children[0].innerHTML;
  check(
    html.includes("shorter than this load's minimum run of 30m") && html.includes("only 10m"),
    "below_min_run is narrated in plain English",
  );
  check(!html.includes("Nothing scheduled right now."), "below_min_run doesn't fall through to the generic line");
}

{
  const Diag = registry.get("load-scheduler-diagnostic-card");
  const card = new Diag();
  card.setConfig({ entities: ["sensor.floor_schedule"] });
  const attrs = {
    periods: [], enabled: true, target_minutes: 0, current_buy_price: 0,
    rationale: { skip_reason: "already_satisfied" },
    config: { mode: "non_sequential", controlled_entity: "switch.floor", keep_on_price: 0 },
  };
  const render = (extra = {}) => {
    card.hass = { config: { currency: "EUR" }, states: {
      "sensor.floor_schedule": { state: "unknown", attributes: { ...attrs, ...extra } },
    } };
    return card.children[0].innerHTML;
  };
  check(render().includes("keeps the load powered regardless"), "zero buy price equals zero keep-on threshold");
  check(render().includes("manual overrides still take precedence"), "keep-on narration preserves manual control");
  check(!render({ current_buy_price: null }).includes("keeps the load powered regardless"), "missing buy price never claims keep-on");
  check(!render({ current_buy_price: 0.01 }).includes("keeps the load powered regardless"), "above threshold resumes normal rationale");
  check(!render({ enabled: false }).includes("keeps the load powered regardless"), "disabled load never claims keep-on");
}


console.log("scheduler decisions and relay state");
{
  const id = "sensor.a_schedule";
  const base = deviceHass(60);
  const boostUntil = new Date(Date.now() + 60 * 60000).toISOString();
  const attrs = {
    ...base.states[id].attributes,
    enabled: false,
    status: "disabled",
    running: true,
    rationale: { boost: true },
    boost_until: boostUntil,
    decision_rule: "boost",
    decision_until: boostUntil,
    requested_state: "on",
    observed_state: "unknown",
    pending_command: null,
    delivery_source: "mixed",
    delivery_provisional: true,
  };
  const makeHass = (extra) => withState(base, id, {
    state: "unknown", attributes: { ...attrs, ...extra },
  });

  const compact = new (registry.get("load-scheduler-card"))();
  compact.isConnected = false;
  compact.setConfig({ entities: [id] });
  compact._selected = id;
  compact._timelineHtml = () => "";
  compact.hass = makeHass();
  const compactHtml = () => compact.children[0].innerHTML;
  check(compactHtml().includes("Boost · Relay unknown") && compactHtml().includes("Requested on"),
    "the compact card shows the boost decision and unknown relay even with scheduling disabled");
  check(compactHtml().includes('class="toggle unknown"') && !compactHtml().includes('data-action="toggle"'),
    "the tile does not treat an unknown relay as a confirmed off state");

  compact.hass = makeHass({ observed_state: "on", heating: null, delivery_source: "unavailable" });
  check(compactHtml().includes('class="toggle on"') && !compactHtml().includes('class="toggle heating"'),
    "recovered on state updates the tile and absent power feedback does not claim heating");
  check(compactHtml().includes('<span class="lv">—</span>'), "unavailable delivered measurement is not displayed as zero");

  const diag = new (registry.get("load-scheduler-diagnostic-card"))();
  diag.isConnected = false;
  diag.setConfig({ entities: [id] });
  diag._expanded.add(id);
  diag.hass = makeHass();
  const diagHtml = () => diag.children[0].innerHTML;
  check(diagHtml().includes('class="when">Boost<') && diagHtml().includes('class="dot unknown"'),
    "diagnostics give the boost priority over disabled scheduling and show the unknown relay");
  check(diagHtml().includes("Requested on · Relay unknown · Until ") && !diagHtml().includes("Running now because"),
    "diagnostics distinguish the requested boost from the actual relay and show expiry");
  check(diagHtml().includes("Load feedback and relay history · provisional"),
    "diagnostics show the measurement source and provisional status");

  diag.hass = makeHass({ decision_rule: "stop", requested_state: "off", observed_state: "on",
    pending_command: "off", heating: true });
  check(diagHtml().includes("Stop requested") && diagHtml().includes("Requested off · Relay on · Off command pending")
    && diagHtml().includes('class="dot heating"'),
    "a pending OFF command keeps showing the relay on until the relay confirms");
  diag.hass = makeHass({ decision_rule: "temperature", observed_state: "on", heating: false });
  check(diagHtml().includes("Temperature protection") && diagHtml().includes('class="dot idle"'),
    "cold protection is the deciding rule even when the thermostat draws no power");
  diag.hass = makeHass({ decision_rule: "manual_hold", requested_state: null, observed_state: "off",
    current_buy_price: 0, enabled: true, config: { ...attrs.config, keep_on_price: 0 } });
  check(diagHtml().includes("Manual hold") && diagHtml().includes("No relay change requested · Relay off")
    && !diagHtml().includes("keep-on threshold"), "a cheap price cannot claim control during a manual hold");
  diag.hass = makeHass({ decision_rule: "keep_on_price", observed_state: "off", pending_command: "on",
    current_buy_price: 0, enabled: true, config: { ...attrs.config, keep_on_price: 0 } });
  check(diagHtml().includes("Low buy price") && diagHtml().includes("keep-on threshold")
    && diagHtml().includes("Requested on · Relay off · On command pending"),
    "a buy-price decision can be active while the relay still reports off");

  diag.hass = makeHass({ decision_rule: undefined, observed_state: undefined, active: true, heating: true,
    pending_command: undefined, delivery_source: undefined });
  check(diagHtml().includes('class="when">Boost<') && diagHtml().includes('class="dot heating"'),
    "an older schedule sensor remains usable with its boost timestamp and active flag");
}


console.log("adjustable boost controls");
const boostNow = Date.now();
const realNow = Date.now;
Date.now = () => boostNow;
const iso = ms => new Date(ms).toISOString();
const flush = () => new Promise(resolve => setImmediate(resolve));
function boostFixture(tag = "load-scheduler-card", minutes = 135) {
  const card = new (registry.get(tag))();
  card.isConnected = false; // no wall-clock timers in deterministic checks
  card.setConfig({ entities: ["sensor.a_schedule"] });
  const calls = [];
  let h = deviceHass(60);
  h = { ...h, connected: true, callWS: payload => new Promise((resolve, reject) => calls.push({payload, resolve, reject})) };
  const setState = (left, stamp = boostNow) => {
    const st = h.states["sensor.a_schedule"];
    h = withState(h, "sensor.a_schedule", {
      ...st, last_updated: iso(stamp), attributes: {
        ...st.attributes, boost_until: left === null ? null : iso(boostNow + left * 60000),
      },
    });
    card.hass = h;
  };
  setState(minutes);
  if (tag === "load-scheduler-card") card._selected = "sensor.a_schedule";
  else card._expanded.add("sensor.a_schedule");
  // Avoid history-network code; the timeline is unrelated to these controls.
  card._timelineHtml = () => "";
  card._sig = null;
  card._render();
  const ui = card._boostUI;
  const state = () => ui.state("sensor.a_schedule");
  const click = (kind, mins = "") => {
    const el = { dataset: { action: `boost-${kind}`, entity: "sensor.a_schedule", minutes: String(mins) } };
    if (tag === "load-scheduler-card") card._onClick({target: {closest: sel => sel === "[data-action]" ? el : null}, stopPropagation() {}});
    else card._handleAction(el);
  };
  const reply = (i, left, stamp = boostNow) => calls[i].resolve({response: {
    boost_until: {sid: left === null ? null : iso(boostNow + left * 60000)}, updated_at: iso(stamp),
  }});
  return {card, ui, calls, click, reply, state, setState, html: () => card.children[0].innerHTML};
}
const boostButton = (html, mins) => (html.match(/<button\b[^>]*>[\s\S]*?<\/button>/g) || [])
  .find(button => button.includes(`data-minutes="${mins}"`)) || "";
for (const tag of ["load-scheduler-card", "load-scheduler-diagnostic-card"]) {
  const f = boostFixture(tag);
  check(f.html().includes("Boosting · 2h15 left") && f.html().includes("Boost ends at"), `${tag}: active status and end time`);
  check(f.html().includes("Stop boost") && f.html().includes('data-action="boost-adjust"'), `${tag}: explicit native adjustment/stop buttons`);
  f.click("adjust", 60);
  f.click("adjust", 60);
  f.click("adjust", -60);
  check(f.calls.length === 1 && f.state().queue.length === 2, `${tag}: repeated taps queue behind one request`);
  check(f.html().includes("Boosting · 3h15 left") && f.html().includes("Updating…"), `${tag}: immediate accumulated preview`);
  check(f.calls[0].payload.service === "adjust_boost" && f.calls[0].payload.service_data.minutes === 60 &&
    f.calls[0].payload.return_response === true && f.calls[0].payload.target.entity_id === "sensor.a_schedule", `${tag}: relative service and schedule target`);
  f.reply(0, 195); await flush();
  check(f.calls.length === 2 && f.html().includes("3h15 left"), `${tag}: first response preserves queued preview`);
  f.reply(1, 255); await flush();
  check(f.calls.length === 3 && f.calls[2].payload.service_data.minutes === -60, `${tag}: every delta is applied in order`);
  f.reply(2, 195, boostNow + 1000); await flush();
  f.setState(255, boostNow + 500);
  check(f.html().includes("3h15 left"), `${tag}: delayed intermediate sensor event cannot replace final response`);
  f.setState(75, boostNow + 2000);
  check(f.html().includes("1h15 left"), `${tag}: newer changes from another dashboard reconcile`);
  f.setState(60, boostNow + 3000);
  check(boostButton(f.html(), -60).includes("disabled") && f.html().includes("One hour or less remains"), `${tag}: final-hour reduction disabled and described`);
  f.click("adjust", -60);
  check(f.calls.length === 3, `${tag}: stale reduction click guarded against current remaining time`);
  f.setState(1381, boostNow + 4000);
  check(boostButton(f.html(), 60).includes("disabled") && f.html().includes("at most 24 hours"), `${tag}: full-hour addition respects 24-hour maximum`);
  f.setState(1380, boostNow + 5000);
  check(!boostButton(f.html(), 60).includes("disabled"), `${tag}: exactly 23 hours permits one full hour`);
  f.setState(-1, boostNow + 6000);
  check(!f.html().includes('data-action="boost-adjust"') && f.html().includes('data-action="boost-start"'), `${tag}: expired boost shows only start`);
  f.click("start");
  check(f.calls[3].payload.service === "boost" && !("minutes" in f.calls[3].payload.service_data), `${tag}: unset default stays a backend decision`);
  f.calls[3].resolve({}); await flush();
  check(f.state().starting > 0, `${tag}: start stays pending until authoritative active state`);
  f.setState(60, boostNow + 7000);
  check(!f.state().starting && f.html().includes("Boosting"), `${tag}: start confirms from sensor`);
  f.card.disconnectedCallback();
}
{
  const f = boostFixture();
  f.click("adjust", 60); f.click("adjust", 60); f.click("stop");
  check(f.state().queue.length === 1 && f.state().queue[0].kind === "cancel", "Stop discards unsent deltas");
  f.reply(0, 195); await flush();
  check(f.calls.length === 2 && f.calls[1].payload.service === "cancel_boost", "Stop follows in-flight request through idempotent service");
  f.reply(1, null); await flush();
  check(!f.ui.busy && !f.html().includes('data-action="boost-adjust"'), "Stop returns to inactive controls");
  f.card.disconnectedCallback();
}
{
  const f = boostFixture();
  f.click("adjust", 60); f.click("adjust", 60);
  f.calls[0].reject(new Error("Request failed <script>")); await flush();
  check(f.calls.length === 1 && !f.state().queue.length && !f.ui.busy, "Failure discards pending deltas without retry");
  check(f.html().includes("Could not update boost") && f.html().includes("&lt;script&gt;") && f.html().includes("2h15 left"), "Failure reconciles source state and escapes inline error");
  f.card.disconnectedCallback();
}
{
  const f = boostFixture();
  f.click("adjust", 60); f.click("adjust", 60); f.click("stop");
  f.calls[0].reject(new Error("Adjustment rejected")); await flush();
  check(f.calls.length === 2 && f.calls[1].payload.service === "cancel_boost", "An explicitly requested Stop still executes after adjustment failure");
  f.reply(1, null); await flush();
  f.card.disconnectedCallback();
}
{
  const f = boostFixture();
  f.click("adjust", 60); f.click("adjust", 60);
  f.card.disconnectedCallback();
  f.reply(0, 195); await flush();
  check(f.calls.length === 1 && !f.ui.busy && f.html().includes("Card disconnected"), "Disconnect cancels unsent work and ignores late replies");
  check(f.ui.timer === null, "Disconnect removes local countdown timer");
}
Date.now = realNow;

console.log("boost focus preservation");
{
  const entity = "sensor.a_schedule";
  let focused;
  const plus = { dataset: { boostAction: "adjust", entity, minutes: "60" }, disabled: false,
    focus() { focused = "plus"; } };
  const group = { dataset: { boostEntity: entity }, focus() { focused = "group"; } };
  const root = {
    getRootNode: () => ({activeElement: document.activeElement}),
    contains: () => true,
    querySelectorAll: selector => selector === "[data-boost-action]" ? [plus] : [group],
  };
  document.activeElement = plus;
  renderWithBoostFocus(root, "new output");
  check(focused === "plus", "same logical button retains focus across rendering");
  plus.disabled = true;
  renderWithBoostFocus(root, "new output");
  check(focused === "group", "disabled button moves focus to neutral group, never another action");
  document.activeElement = group;
  plus.disabled = false;
  renderWithBoostFocus(root, "new output");
  check(focused === "group", "neutral group keeps focus across later state updates");
  delete document.activeElement;
}


console.log("activity history details");
{
  const card = new (registry.get("load-scheduler-card"))();
  const id = "sensor.a_schedule";
  const relay = "switch.heater";
  const feedback = "sensor.power";
  const start = Date.UTC(2026, 11, 14, 14);
  const oldNow = Date.now;
  Date.now = () => start + 3600000;
  try {
    card.setConfig({ history_hours: 1 });
    card._selected = id;
    card._render = () => {};
    const historyRows = points => points.map(([second, s]) => ({ lu: (start / 1000) + second, s }));
    const response = {
      [relay]: historyRows([
        [60, "on"], [120, "off"], [124, "on"], [140, "unavailable"], [144, "on"],
        [200, "off"], [260, "on"], [265, "off"], [326, "on"], [400, "off"],
      ]),
      [feedback]: historyRows([[0, "0.01"], [70, "0.1"], [146, "unavailable"], [330, "off"]]),
    };
    let query;
    card._hass = {
      locale: { language: "en-GB", time_format: "24" },
      config: { time_zone: "UTC" },
      states: {
        [id]: { attributes: { periods: [], config: {
          mode: "non_sequential", controlled_entity: relay, feedback_entity: feedback, feedback_idle_w: 50,
        } } },
        [feedback]: { state: "0.1", attributes: { unit_of_measurement: "kW" } },
      },
      callWS: async (message) => { query = message; return response; },
    };
    await card._loadHistory(id);
    const history = card._historyData;
    const collapsed = card._timelineHtml();
    check(query.include_start_time_state && query.entity_ids.join(",") === `${relay},${feedback}`,
      "history requests the recorded window baseline and both state sources");
    check(history.totals.unknown === 64000 && history.totals.heating === 68000,
      "before the first relay sample and while unavailable stays unknown, and kW feedback counts correctly");
    check(history.totals.idle > 0 && history.totals.on > 0 && history.totals.off > 0,
      "idle, on without feedback, and confirmed off have separate totals");
    check(history.interruptions.size === 2 && Array.from(history.interruptions).map(i =>
      (history.segments[i].end - history.segments[i].start) / 1000,
    ).join(",") === "4,60", "only confirmed off spells up to one minute between powered periods count as brief stops");
    check((collapsed.match(/class="seg stop-marker"/g) || []).length === 2 && collapsed.includes("2 brief relay stops"),
      "short stops add visible markers without replacing the proportional rail");
    check(collapsed.includes('aria-expanded="false"') && !collapsed.includes('class="history-log"'),
      "interval log starts collapsed");
    card._historyOpen = true;
    const expanded = card._timelineHtml();
    check(expanded.includes('aria-expanded="true"') && expanded.includes("Brief relay stop · 4s") &&
      expanded.includes("Unknown · 4s") && expanded.includes(":04") && expanded.includes("Relay off · 1m 1s"),
      "expanded history shows exact ranges, unknown intervals and the actual off durations");

    card._hass.callWS = async () => ({});
    await card._loadHistory(id);
    check(card._historyData.noRecords && card._historyData.totals.off === 0 &&
      card._timelineHtml().includes("No relay history recorded."), "an empty recorder result never invents an off interval");
    card._hass.callWS = async () => { throw new Error("offline"); };
    await card._loadHistory(id);
    check(card._timelineHtml().includes("Activity history unavailable."), "history errors replace stale activity");
  } finally {
    Date.now = oldNow;
  }
}
{
  const card = new (registry.get("load-scheduler-card"))();
  const a = "switch.one";
  const b = "switch.two";
  card.setConfig({});
  card._render = () => {};
  const pending = [];
  card._hass = {
    states: { [a]: { state: "on" }, [b]: { state: "off" } },
    callWS: () => new Promise(resolve => pending.push(resolve)),
  };
  card._selected = a;
  const earlyA = card._loadHistory(a);
  card._selected = b;
  const earlyB = card._loadHistory(b);
  card._selected = a;
  const latestA = card._loadHistory(a);
  pending[0]({ [a]: [{ lu: 1, s: "on" }] });
  await earlyA;
  check(!card._historyData, "the first request cannot win after A–B–A reselection");
  pending[2]({ [a]: [{ lu: 1, s: "off" }] });
  await latestA;
  pending[1]({ [b]: [{ lu: 1, s: "on" }] });
  await earlyB;
  check(card._historyData.id === a && card._historyData.totals.off > 0 && !card._historyData.totals.on,
    "only the latest request for the current load publishes activity");
}

console.log("compact schedule layout and interaction");
{
  const card = new (registry.get("load-scheduler-card"))();
  const id = "sensor.a_schedule";
  const tank = "sensor.tank";
  const h = deviceHass(90);
  const oldNow = Date.now;
  const oldTimeout = globalThis.setTimeout;
  Date.now = () => Date.UTC(2026, 3, 5, 12);
  const period = {
    start:"2026-04-05T22:00:00Z", end:"2026-04-06T00:00:00Z",
    source:"mixed", avg_cost:0, est_cost:0,
  };
  const common = {
    ...h.states[id].attributes, decision_rule:"idle", observed_state:"off", requested_state:"off",
    delivered_minutes:5, remaining_minutes:85, min_service_remaining:25, current_buy_price:0.31,
    current_effective_price:0.24, solar_enabled:true, periods:[period], est_cost:0, scheduled_minutes:120,
    config:{...h.states[id].attributes.config, cap:0.22, draw_kw:2, min_service_minutes:30},
  };
  h.locale = { language:"en-GB", time_zone:"server", time_format:"24" };
  h.config = { currency:"EUR", time_zone:"UTC" };
  h.states[tank] = {state:"61.6",attributes:{}};
  card.isConnected = false;
  card.setConfig({entities:[{entity:id,name:"Long & <safe> name",tank_charge:tank,boost_minutes:135}]});
  const apply = attrs => { card.hass = withState(h,id,{state:period.start, attributes:{...common,...attrs}}); };
  const action = (action,extra={}) => card._onClick({
    target:{closest:sel => sel==="[data-action]" ? {dataset:{action,entity:id,...extra}} : null},
    stopPropagation(){},
  });
  const html = () => card._root.innerHTML.split("</style>").pop();
  card._loadHistory = () => {};
  card._timelineHtml = () => "";
  try {
    apply({});
    check(html().includes("Long &amp; &lt;safe&gt; name") && html().includes("62%") &&
      html().includes("Target") && html().includes("Today") && !html().includes("Idle"),
      "tile retains full escaped name, tank and both metrics, hides normal idle");
    action("select");
    check(html().includes("Boost 2h15") && html().includes("Relay off · Next in 10h") &&
      !html().includes("Requested off"), "summary combines boost and duration, with ordinary relay facts folded");
    check(html().includes("22:00") && html().includes("00:00") && html().includes('class="end-day">Mon</span>') &&
      html().includes("Est. €0.00"), "cross-midnight end day follows HA time, with a genuine zero total");
    action("why");
    check(html().includes("Requested off") && html().includes("31 c/kWh") && html().includes("24 c/kWh") &&
      html().includes("22 c/kWh") && html().includes("Above cap now") && html().includes("25m left"),
      "Why separates current buy, solar-adjusted effective price, cap and remaining minimum");
    const reserve = {
      mode:"unified", status:"shortfall", charge_pct:61.5, ready_pct:80, floor_pct:35,
      comfort_pct:30, emergency_pct:20, showers:2, after_showers_pct:20, projected_low_pct:45,
      next_deadline:"2026-04-05T19:00:00Z", reason:"recovery", calibration_due:"2026-04-06T16:30:00Z",
      split_cost:0.05, shower_use_pct:45, anchor_age_hours:36, quality:"degraded", shortfall_minutes:25,
      explanation:"Tank needs <more> heat & time.",
      projection:[
        {at:"2026-04-05T12:00:00Z", charge_pct:61.5, buy:-0.02, heating:false},
        {at:period.start, charge_pct:45, buy:0, heating:true},
        {at:period.end, charge_pct:95, buy:null, heating:false},
        {at:"2026-04-06T06:00:00Z", charge_pct:90, buy:0.42, heating:false},
        {at:"2026-04-08T12:00:00Z", charge_pct:57, buy:null, heating:false},
      ],
    };
    action("why");
    apply({reserve});
    check(!html().includes("Hot water reserve"), "reserve uses no space when Why is closed");
    check(html().includes(">Next</span>") && html().includes(">22:00</span>") &&
      html().includes(">62%</span>") && !html().includes(">80%</span>") && !html().includes(">Reserve</span>"),
      "tile shows the actual charge and next start instead of two percentages");
    apply({reserve,periods:[{...period,start:"2026-04-05T11:00:00Z"}]});
    check(html().includes(">Until</span>") && html().includes(">00:00</span>"), "active tank run shows its planned end");
    apply({reserve,periods:[]});
    check(html().includes(">Next</span>") && html().includes(">—</span>"), "tank with no planned run leaves the next time empty");
    apply({reserve});
    action("why");
    check(html().includes("Mandatory deadline Sun 19:00 · Tank recovery") &&
      html().includes("Planned runs") && html().includes("22:00") && !html().includes("Shadow mode"),
      "the single schedule retains its actual planned run and displays the reserve deadline");
    check(html().includes("Charge now 61.5% · Preferred target 80%") &&
      html().includes("Allowance for 2 showers · 45% of the tank, with 35% left afterward") &&
      html().includes("After 2 showers now, 20% left · below 35% floor") &&
      html().includes("Projected low before heating 45%") &&
      html().includes("Comfort 30% · Emergency 20%") &&
      html().includes("Calibration due Mon 16:30") &&
      html().includes("Planning cost per extra run €0.05") &&
      html().includes("Projected hot water shortfall · 25m of heating missing") &&
      html().includes("Reduced confidence in tank estimate · Last tank calibration 36h ago"),
      "reserve explains required charge, thresholds, projected low, calibration and shortfall");
    check(html().includes("Tank needs &lt;more&gt; heat &amp; time.") &&
      html().includes("Reconfigure the load") && html().includes("Reconfigure the tank predictor"),
      "the card escapes the planner explanation and identifies where to change each setting");
    check(html().includes("72h tank outlook") && html().includes('class="heat" d="M45.89 2 H54.67') &&
      html().includes('class="price" vector-effect="non-scaling-stroke" d="M2.00 100.00 H45.89 V98.86 H54.67  M81.00') &&
      html().includes("Buy price -2 c/kWh to 42 c/kWh · partial forecast") &&
      html().includes('aria-label="Projected charge 45% to 95% from Sun 12:00 to Wed 12:00'),
      "forecast aligns heating and price with the charge timeline, preserves negative and zero prices and leaves a gap for missing prices");
    h.config = { ...h.config, time_zone:"Asia/Tokyo" };
    apply({reserve});
    check(html().includes("Sun 21:00") && html().includes("Wed 21:00"),
      "chart times use the Home Assistant server time zone when preferred");
    h.config = { ...h.config, time_zone:"UTC" };
    apply({reserve:{...reserve, status:"critical", shortfall_minutes:0,
      after_showers_pct:35, reason:"calibration",
      projection:[{at:period.start,charge_pct:33},{at:period.end,charge_pct:null}]}});
    check(html().includes("Critical tank reserve") && html().includes("Mandatory deadline Sun 19:00 · Tank calibration") &&
      html().includes("35% left · meets 35% floor") && html().includes('class="charge-point"') &&
      html().includes("Buy price unavailable") && !html().includes('class="price" vector-effect'),
      "a reserve-only update preserves an isolated charge reading and leaves missing prices empty");
    apply({reserve:{mode:"unified", status:"unavailable", charge_pct:null, next_deadline:"invalid",
      projection:[{at:"invalid",charge_pct:0,buy:0}]}});
    check(html().includes("Reserve forecast unavailable") && html().includes("Charge projection unavailable") &&
      !html().includes("Charge now 0%") && !html().includes("Mandatory deadline"),
      "missing or malformed telemetry never yields a date or zero charge");
    apply({});
    check(!html().includes("Hot water reserve"), "older schedule sensors omit the reserve section");
    action("select");
    apply({reserve});
    check(!html().includes("Hot water reserve"), "the closed tile adds no reserve content");
    action("select");
    action("why");

    const diag = new (registry.get("load-scheduler-diagnostic-card"))();
    diag.isConnected = false;
    diag.setConfig({entities:[id], compact:true});
    const diagHass = withState(h,id,{state:period.start, attributes:{...common,reserve}});
    diag.hass = diagHass;
    check(!diag.children[0].innerHTML.includes("Hot water reserve"),
      "compact diagnostic rows reserve no space until expanded");
    diag._expanded.add(id);
    diag.hass = diagHass;
    check(diag.children[0].innerHTML.includes("Hot water reserve") &&
      diag.children[0].innerHTML.includes("72h tank outlook"),
      "diagnostic details show the same reserve facts and chart");

    const daily = {today_minutes:60,tomorrow_minutes:45,later_minutes:15,target_shortfall:0,minimum_shortfall:0};
    apply({daily_progress:daily});
    check(html().includes("Today 1h · Tomorrow 45m · Later 15m · 2h total") &&
      !html().includes("out of reach"), "deferred minutes alone do not imply an unreachable goal");
    apply({delivery_provisional:true,daily_progress:{...daily,target_shortfall:36}});
    check(html().includes("Target out of reach today · at least 36m short (estimated)") &&
      html().includes('role="img" aria-label="Target out of reach'), "estimate visible in details and accessible on tile");
    apply({daily_progress:{...daily,target_shortfall:36,minimum_shortfall:6}});
    check(html().includes("Daily minimum out of reach today"), "the daily minimum takes warning precedence");
    apply({delivery_source:"unavailable",daily_progress:{...daily,target_shortfall:36}});
    check(!html().includes("out of reach"), "no delivery means no claim about reachability");
    apply({periods:[{...period,start:"2026-04-05T11:55:00Z"}]});
    check(html().includes(">Now</span>") && !html().includes("11:55"), "ongoing plan uses Now for its moving start");
    apply({});
    const key = Date.parse(period.start)+"/"+Date.parse(period.end);
    action("period",{period:key});
    check(html().includes("Grid + solar") && html().includes("Average 0 c/kWh · Est. €0.00"),
      "period disclosure shows energy source and free price");
    apply({periods:[{...period,source:"grid",avg_cost:-0.02,est_cost:-0.08}]});
    check(html().includes("Average -2 c/kWh · Est. €-0.08"), "new prices refresh an open period with unchanged times");
    apply({periods:[{...period,avg_cost:null,est_cost:null}],est_cost:null});
    check(html().includes("Average unavailable · Cost unavailable") && !html().includes("€0.00"),
      "no fabricated prices for unknown costs");
    action("why");
    apply({decision_rule:"temperature",requested_state:"on",pending_command:"on"});
    check(html().includes("Temperature protection") && html().includes("Requested on · Relay off · On command pending"),
      "pending temperature protection is visible even with Why collapsed");
    apply({decision_rule:"temperature",requested_state:"on",observed_state:"on",heating:false});
    action("why");
    check(html().includes("Powered, idle") && html().includes("takes priority over the price plan"),
      "thermostat idle and a temperature override can coexist");
    apply({periods:[]});
    check(!card._periodOpen, "a removed plan cannot keep a stale disclosure open");
    action("select");
    check(!card._whyOpen && !card._selected, "closing resets detail state");
    apply({config:{mode:"informational"}});
    action("select");
    check(html().includes("Suggested runs") && !html().includes("boost-control") && !html().includes('data-action="toggle"'),
      "advisory loads have no power or boost action, even with a sibling button");

    let expire;
    globalThis.setTimeout = (fn, delay) => { if (delay === 60000) expire = fn; };
    card.isConnected = true;
    card._root.getRootNode = () => ({activeElement:null});
    for (const [kind, extra] of [["why",{}],["period",{period:key}],["history",{}]]) {
      action(kind,extra);
      expire();
      check(card._selected === id, kind+" inspection pauses auto-collapse");
      action(kind,extra);
    }
    expire();
    check(card._selected === null, "collapse resumes once all disclosures close");
  } finally {
    globalThis.setTimeout = oldTimeout;
    Date.now = oldNow;
    card.disconnectedCallback();
  }
}

/* ---- scheduled boost ---- */
{
  const oldNow = Date.now;
  Date.now = () => Date.parse("2026-03-28T15:00:00Z");
  try {
    const id = "sensor.a_schedule";
    const deadline = "2026-03-29T12:00:00Z";
    const estimate = { status:"partial", deadline, minutes:45, planned_minutes:30,
      remaining_minutes:45, shortfall_minutes:15, baseline_pct:60, projected_pct:82, extra_cost:0.25 };
    const calls = [];
    const a = { config:{ mode:"non_sequential", controlled_entity:"switch.a", cap:0.15 },
      scheduled_boost_supported:true, scheduled_charge_supported:true, scheduled_boost:null, observed_state:"off",
      periods:[{ start:"2026-03-29T11:00:00Z", end:deadline, scheduled_boost_minutes:15 }] };
    const card = new (registry.get("load-scheduler-card"))();
    card.setConfig({ entities:[{ entity:id, boost_minutes:41 }] });
    const h = {
      config:{ time_zone:"Europe/Helsinki", currency:"EUR" }, locale:{ language:"en-GB" },
      states:{ [id]:{ attributes:a, state:deadline } },
      callWS:async call => {
        calls.push(call);
        const request = call.service === "cancel_scheduled_boost" ? null : estimate;
        return { response:{ scheduled_boost:{ subentry_abc:request } } };
      },
    };
    card._hass = h;
    card._selected = id;
    check(card._detail().includes('data-action="scheduled-boost"') && card._detail().includes("Scheduled boost adds 15m"),
      "supported loads expose the clock beside boost and identify extra planned minutes");
    check(!card._tile({ entity:id }).includes('data-action="scheduled-boost"'), "idle collapsed tiles retain their original title row");
    check(card._tile({ entity:id }).includes('data-action="toggle"'), "the existing relay control remains in the tile");
    const ui = new ScheduledBoostControls(card);
    Object.assign(ui, { entity:id, mode:"new", effective:45, dialog:{ querySelector() { return null; } } });
    ui.resetForm();
    ui.render();
    check(ui.dialog.innerHTML.includes('value="45"') && ui.dialog.innerHTML.includes('aria-pressed="true"'),
      "custom rounded tile default is visible in the scheduled dialog");
    await ui.handle("preview");
    check(calls.length === 1 && calls[0].service === "schedule_boost" && calls[0].return_response === true &&
      calls[0].target.entity_id === id && calls[0].service_data.minutes === 45 && calls[0].service_data.deadline === deadline &&
      calls[0].service_data.preview === true, "preview uses the next run end, the same WS targeting and no mutation");
    check(ui.dialog.innerHTML.includes("€0.25") && ui.dialog.innerHTML.includes("60% baseline → 82%") &&
      ui.dialog.innerHTML.includes("15m short"), "preview compares predicted charge and exposes extra cost and shortfall");
    await ui.handle("confirm");
    check(calls[1].service_data.preview === undefined && calls[1].service_data.deadline === calls[0].service_data.deadline &&
      ui.mode === "manage", "confirmation uses the exact preview deadline and reports the active request");
    await ui.handle("add");
    check(ui.dialog.innerHTML.includes("Same deadline") && !ui.dialog.innerHTML.includes("Tank charge</button>"),
      "adding runtime keeps the active request deadline and type");
    await ui.handle("preview");
    check(calls[2].service_data.deadline === deadline && calls[2].service_data.replace === false, "adding previews a merge");
    await ui.handle("manage");
    await ui.handle("adjust", "-15");
    check(calls[3].service === "adjust_scheduled_boost" && calls[3].service_data.minutes === -15, "adjust reduces runtime by one quarter hour");
    await ui.handle("replace");
    await ui.handle("kind", "charge_pct");
    await ui.handle("deadline", "custom");
    ui.input({ name:"deadline", value:"2026-03-29T03:30" });
    await ui.handle("preview");
    check(calls.length === 4 && ui.dialog.innerHTML.includes("exists in the Home Assistant time zone"),
      "the HA spring DST gap is rejected before contacting the service");
    ui.input({ name:"deadline", value:"2026-03-29T04:30" });
    await ui.handle("preview");
    check(calls[4].service_data.charge_pct === 90 && calls[4].service_data.minutes === undefined &&
      calls[4].service_data.deadline === "2026-03-29T01:30:00.000Z" && calls[4].service_data.replace === true,
      "custom charge deadline uses the server timezone through DST and previews a replacement");
    await ui.handle("manage");
    await ui.handle("cancel-confirm");
    check(calls.length === 5 && ui.dialog.innerHTML.includes("Cancel this scheduled boost?"), "cancellation requires a deliberate confirmation");
    await ui.handle("cancel");
    check(calls[5].service === "cancel_scheduled_boost" && ui.dialog.innerHTML.includes("No scheduled boost"),
      "a null service response confirms cancellation");
    a.scheduled_boost = estimate;
    const tile = card._tile({ entity:id });
    check(tile.includes("active tiny") && !tile.includes("15m short"), "active tile uses an in-row clock without adding progress rows");
    a.scheduled_boost_supported = false;
    check(!card._detail().includes('data-action="scheduled-boost"') && !card._tile({ entity:id }).includes("active tiny"),
      "older or unsupported schedule sensors expose no scheduled boost control");
    a.scheduled_boost_supported = true;
    a.config = { mode:"informational" };
    check(!card._detail().includes('data-action="scheduled-boost"'), "advisory loads never expose scheduled boost controls");
  } finally {
    Date.now = oldNow;
  }
}

console.log("a run in progress");
{
  // The sensor keeps the real start of a run, so the card works out what is left.
  const card = new (registry.get("load-scheduler-card"))();
  const id = "sensor.a_schedule";
  const h = deviceHass(90);
  const oldNow = Date.now;
  Date.now = () => Date.UTC(2026, 3, 5, 12);
  h.locale = { language:"en-GB", time_zone:"server", time_format:"24" };
  h.config = { currency:"EUR", time_zone:"UTC" };
  card.isConnected = false;
  card.setConfig({entities:[{entity:id,name:"Load"}]});
  card._loadHistory = () => {};
  card._timelineHtml = () => "";
  const base = h.states[id].attributes;
  const run = { start:"2026-04-05T11:00:00Z", end:"2026-04-05T14:00:00Z", source:"grid", avg_cost:0.1, est_cost:0.4 };
  const apply = attrs => { card.hass = withState(h,id,{state:run.start, attributes:{
    ...base, decision_rule:"schedule", observed_state:"on", requested_state:"on", delivered_minutes:60,
    remaining_minutes:120, periods:[run], est_cost:0.4, scheduled_minutes:120, ...attrs}}); };
  const action = (name,extra={}) => card._onClick({
    target:{closest:sel => sel==="[data-action]" ? {dataset:{action:name,entity:id,...extra}} : null},
    stopPropagation(){},
  });
  const html = () => card._root.innerHTML.split("</style>").pop();
  try {
    apply({});
    action("select");
    check(html().includes("Now") && html().includes('class="duration">2h</span>') && html().includes("2h total") &&
      !html().includes(">3h<"), "shows the two hours that are left, not the three of the whole run");
    const key = `${Date.parse(run.start)}/${Date.parse(run.end)}`;
    action("period", {period:key});
    check(html().includes("Est. €0.40"), "opens the details of the run");
    Date.now = () => Date.UTC(2026, 3, 5, 12, 5);
    apply({scheduled_minutes:115, est_cost:0.38, periods:[{...run, est_cost:0.38}]});
    check(html().includes("Est. €0.38") && html().includes('class="duration">1h55</span>'),
      "the details stay open through a replan");
    apply({config:{...base.config, mode:"informational", controlled_entity:null}});
    check(html().includes('class="duration">3h</span>'), "a suggestion shows the length of the whole cycle");
    apply({periods:[], decision_rule:"idle", requested_state:"off", observed_state:"off", target_minutes:180,
      remaining_minutes:3, rationale:{skip_reason:"already_satisfied"}});
    check(html().includes("Target met"), "a leftover of a few minutes counts as met");
  } finally {
    Date.now = oldNow;
  }
}

console.log(failures ? `\n${failures} failure(s)` : "\nall checks passed");
process.exit(failures ? 1 : 0);
