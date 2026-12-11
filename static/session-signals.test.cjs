const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

class FakeElement {
  constructor(tagName = "div", ownerDocument = null) {
    this.tagName = tagName.toUpperCase();
    this.ownerDocument = ownerDocument;
    this.children = [];
    this.parentElement = null;
    this.attributes = {};
    this.dataset = {};
    this.listeners = new Map();
    this.className = "";
    this.classList = {
      add: (...names) => this.setClasses([...this.classes(), ...names]),
      remove: (...names) => this.setClasses(this.classes().filter((name) => !names.includes(name))),
      contains: (name) => this.classes().includes(name),
    };
    this.hidden = false;
    this.disabled = false;
    this.checked = false;
    this.value = "";
    this.type = "";
    this.open = false;
  }

  classes() { return this.className.split(/\s+/).filter(Boolean); }
  setClasses(names) { this.className = [...new Set(names)].join(" "); }
  setAttribute(name, value) {
    this.attributes[name] = String(value);
    if (name === "id") this.id = String(value);
  }
  getAttribute(name) { return this.attributes[name] ?? null; }
  append(...nodes) {
    nodes.forEach((node) => {
      if (typeof node === "string") node = this.ownerDocument.createTextNode(node);
      if (!node) return;
      node.parentElement = this;
      this.children.push(node);
    });
  }
  prepend(...nodes) {
    nodes.reverse().forEach((node) => {
      node.parentElement = this;
      this.children.unshift(node);
    });
  }
  replaceChildren(...nodes) {
    this.children.forEach((child) => { child.parentElement = null; });
    this.children = [];
    this.append(...nodes);
  }
  get firstElementChild() { return this.children.find((child) => child.tagName !== "#TEXT") || null; }
  get textContent() {
    return this.tagName === "#TEXT" ? this.data : this.children.map((child) => child.textContent).join("");
  }
  set textContent(value) {
    this.replaceChildren();
    if (value !== "") this.append(this.ownerDocument.createTextNode(String(value)));
  }
  addEventListener(type, listener) {
    const listeners = this.listeners.get(type) || [];
    listeners.push(listener);
    this.listeners.set(type, listeners);
  }
  dispatchEvent(event) {
    event.currentTarget ||= this;
    (this.listeners.get(event.type) || []).forEach((listener) => listener(event));
    return true;
  }
  click() {
    if (!this.disabled) this.dispatchEvent({ type: "click", currentTarget: this });
  }
  focus() {}
  showModal() { this.open = true; }
  close() {
    this.open = false;
    this.dispatchEvent({ type: "close", currentTarget: this });
  }
  closest(selector) {
    for (let node = this; node; node = node.parentElement) {
      if (matchesSimple(node, selector)) return node;
    }
    return null;
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
  querySelectorAll(selector) {
    const tokens = selector.trim().split(/\s+/);
    const results = [];
    const visit = (node) => {
      node.children.forEach((child) => {
        if (matchesSelector(child, tokens)) results.push(child);
        visit(child);
      });
    };
    visit(this);
    return results;
  }
}

function matchesSimple(node, selector) {
  if (selector === "*") return true;
  if (selector.startsWith(".")) return node.classes().includes(selector.slice(1));
  const attribute = selector.match(/^([\w-]+)\[([\w-]+)=['"]([^'"]+)['"]\]$/);
  if (attribute) return node.tagName === attribute[1].toUpperCase() && node[attribute[2]] === attribute[3];
  if (selector.startsWith("#")) return node.id === selector.slice(1);
  return node.tagName === selector.toUpperCase();
}

function matchesSelector(node, tokens) {
  if (!matchesSimple(node, tokens.at(-1))) return false;
  let parent = node.parentElement;
  for (let index = tokens.length - 2; index >= 0; index -= 1) {
    while (parent && !matchesSimple(parent, tokens[index])) parent = parent.parentElement;
    if (!parent) return false;
    parent = parent.parentElement;
  }
  return true;
}

class FakeDocument {
  constructor(ids) {
    this.documentElement = new FakeElement("html", this);
    this.documentElement.dataset.locale = "en-GB";
    this.body = new FakeElement("body", this);
    this.documentElement.append(this.body);
    ids.forEach((id) => {
      const tag = id === "confirm-dialog" ? "dialog" : id.endsWith("-form") ? "form" : "div";
      const node = new FakeElement(tag, this);
      node.id = id;
      this.body.append(node);
    });
    this.configureInitialElements();
  }
  configureInitialElements() {
    const byId = (id) => this.getElementById(id);
    byId("token-entry").append(byId("api-token"));
    byId("token-note").append(byId("token-status"));
    byId("confirm-form").append(byId("dialog-title"), byId("dialog-summary"));
    const copy = new FakeElement("p", this);
    copy.className = "dialog-copy";
    byId("confirm-form").append(copy);
    const check = new FakeElement("label", this);
    check.className = "dialog-check";
    check.append(byId("dialog-confirm-check"), new FakeElement("span", this));
    byId("confirm-form").append(check, byId("dialog-submit"), byId("dialog-edit"), byId("dialog-close"), byId("dialog-cancel"));
    ["tyres-form", "trailer-form"].forEach((id) => {
      const form = byId(id);
      form.className = "setting-form";
      const button = new FakeElement("button", this);
      button.type = "submit";
      button.form = form;
      form.append(button);
    });
  }
  createElement(tagName) { return new FakeElement(tagName, this); }
  createTextNode(data) {
    const node = new FakeElement("#text", this);
    node.data = String(data);
    return node;
  }
  getElementById(id) {
    return this.body.querySelectorAll("*").find((node) => node.id === id) || null;
  }
  querySelector(selector) { return this.documentElement.querySelector(selector); }
  querySelectorAll(selector) { return this.documentElement.querySelectorAll(selector); }
}

function candidate(id, signals, manual = false) {
  return {
    candidate_id: id,
    write_fingerprint: `fingerprint-${id}`,
    date: "2026-12-10",
    status: manual ? "review_required" : "eligible_for_explicit_write",
    manual_review_eligible: manual,
    charge_ids: [id],
    odometer_km: 12345,
    trip_km: 18.5,
    quantity_kwh: 9.25,
    cost_status: "valid",
    price: 4.5,
    price_currency: "EUR",
    price_currency_verified: true,
    charge_type: "ac",
    write_defaults: { attributes: [], streets: "city" },
    attributes: [],
    sessions: manual ? [{ start_date: "2026-12-10", end_date: "2026-12-10", charge_energy_used: 9.25 }] : undefined,
    ...signals,
  };
}

function loadMockedApp(items, { proxyManagedAuth = true, sensitiveGetsRequireToken = false } = {}) {
  const source = fs.readFileSync(path.join(__dirname, "app.js"), "utf8");
  const ids = [...new Set([...source.matchAll(/el\("([^"]+)"\)/g)].map((match) => match[1]))];
  const document = new FakeDocument(ids);
  const requests = [];
  const responses = {
    "/api/v1/ui-config": { proxy_managed_auth: proxyManagedAuth },
    "/api/v1/preview": { items },
    "/api/v1/reconciliation": { items: [], warnings: [] },
    "/api/v1/tyres": { items: [] },
    "/api/v1/trailer-days": { items: [] },
    "/api/v1/write": { status: "succeeded" },
  };
  const context = {
    document,
    window: { addEventListener() {}, confirm: () => true },
    Headers,
    Intl,
    Date,
    Number,
    String,
    BigInt,
    JSON,
    Object,
    Array,
    RegExp,
    Promise,
    fetch: async (url, options = {}) => {
      const headers = new Headers(options.headers || {});
      requests.push({
        url,
        method: options.method || "GET",
        body: options.body,
        headers: Object.fromEntries(headers.entries()),
      });
      assert.equal(Object.hasOwn(responses, url), true, `unexpected API request: ${url}`);
      const sensitiveGet = ["/api/v1/preview", "/api/v1/reconciliation", "/api/v1/tyres", "/api/v1/trailer-days"]
        .includes(url);
      if (sensitiveGet && sensitiveGetsRequireToken && !headers.has("X-Sync-API-Token")) {
        return { ok: false, status: 401, json: async () => ({ detail: "Admin token required." }) };
      }
      return { ok: true, status: 200, json: async () => responses[url] };
    },
  };
  vm.runInNewContext(source, context, { filename: "app.js" });
  return {
    document,
    requests,
    setPreviewItems(nextItems) { responses["/api/v1/preview"] = { items: nextItems }; },
  };
}

function tick() { return new Promise((resolve) => setImmediate(resolve)); }

test("candidate and both confirmation flows show null as unknown and preserve numeric zero", async () => {
  const regular = candidate("regular-null", { end_percent: null, charging_duration_min: null });
  const manual = candidate("manual-zero", {
    end_percent: 0,
    charging_duration_min: 0,
    measurement_source: "vehicle",
    proposed_note: "TeslaMate · automatic preview note",
    manual_note: "TeslaMate · manually reviewed note",
    location: "Vehicle east lot",
    location_reason: "Matched a TeslaMate geofence.",
    position: "52.123,-1.234",
    position_context: "Vehicle east lot, TeslaMate address fallback",
    position_reason: "Explicit GPS configuration is active.",
  }, true);
  const { document, requests } = loadMockedApp([regular, manual]);
  await tick();
  await tick();

  const cards = document.querySelectorAll(".candidate-card");
  assert.equal(cards.length, 2);
  const regularCard = cards.find((card) => card.querySelector(".candidate-date")?.textContent === "10 December 2026");
  const cardSignals = cards.map((card) => card.querySelector(".session-signals")?.textContent || "").join(" ");
  assert.match(cardSignals, /Not sent/);
  assert.match(cardSignals, /0%/);
  assert.match(cardSignals, /0 min/);
  assert.match(cardSignals, /elapsed sampling time/);
  assert.match(cardSignals, /Gaps between grouped sessions are excluded/);
  assert.ok(regularCard);

  const regularWrite = document.querySelectorAll(".candidate-write").find((button) => button.dataset.candidateId === "regular-null");
  regularWrite.closest(".candidate-actions").querySelector(".candidate-confirm input").checked = true;
  regularWrite.closest(".candidate-actions").querySelector(".candidate-confirm input").dispatchEvent({ type: "change" });
  regularWrite.click();
  let confirmation = document.getElementById("dialog-summary");
  let signalItems = confirmation.querySelectorAll(".session-signal-summary-item");
  assert.equal(signalItems.length, 3);
  const sentFieldLabels = confirmation.querySelectorAll(".dialog-summary-item")
    .map((item) => item.firstElementChild?.textContent);
  ["Date", "Odometer", "Distance", "Energy used", "Total price", "Entry type", "Driving style", "Road types", "Tyres / trailer", "Charge type", "Measurement", "End charge", "Session duration", "Average power"]
    .forEach((label) => assert.ok(sentFieldLabels.includes(label), `final review should name the sent field: ${label}`));
  assert.equal(confirmation.querySelector(".confirmation-methodology")?.open, false, "methodology starts collapsed");
  assert.match(confirmation.querySelector(".proposed-note__text")?.textContent || "", /Not available · not sent/);
  assert.match(signalItems[0].textContent, /End charge.*Not sent/);
  assert.match(signalItems[1].textContent, /Session duration.*Not sent/);
  assert.match(confirmation.textContent, /The server sends available previewed values/);
  assert.match(confirmation.textContent, /active charge time/);
  document.getElementById("confirm-dialog").close();

  const manualWrite = document.querySelectorAll(".candidate-write").find((button) => button.dataset.candidateId === "manual-zero");
  const manualCheck = manualWrite.closest(".candidate-actions").querySelector(".candidate-confirm input");
  manualCheck.checked = true;
  manualCheck.dispatchEvent({ type: "change" });
  manualWrite.click();
  assert.match(document.getElementById("dialog-summary").textContent, /0%/);
  assert.match(document.getElementById("dialog-summary").textContent, /0 min/);

  document.getElementById("manual-quantity").value = "9.25";
  document.getElementById("manual-price").value = "4.5";
  document.getElementById("manual-quantity").dispatchEvent({ type: "input" });
  document.getElementById("manual-price").dispatchEvent({ type: "input" });
  document.getElementById("confirm-form").dispatchEvent({ type: "submit", preventDefault() {} });
  confirmation = document.getElementById("dialog-summary");
  signalItems = confirmation.querySelectorAll(".session-signal-summary-item");
  assert.equal(signalItems.length, 3);
  const manualFieldLabels = confirmation.querySelectorAll(".dialog-summary-item")
    .map((item) => item.firstElementChild?.textContent);
  ["Date", "Odometer", "Distance", "Energy to send", "Total price (EUR)", "Entry type", "Driving style", "Road types", "Tyres / trailer", "Charge type", "Measurement", "End charge", "Session duration", "Average power"]
    .forEach((label) => assert.ok(manualFieldLabels.includes(label), `manual final review should name the sent field: ${label}`));
  assert.ok(confirmation.querySelector(".manual-confirmation-note"));
  assert.match(signalItems[0].textContent, /End charge.*0%/);
  assert.match(signalItems[1].textContent, /Session duration.*0 min/);
  assert.match(confirmation.textContent, /elapsed sampling time/);

  const finalCheck = document.getElementById("dialog-confirm-check");
  finalCheck.checked = true;
  finalCheck.dispatchEvent({ type: "change" });
  document.getElementById("confirm-form").dispatchEvent({ type: "submit", preventDefault() {} });
  await tick();
  const write = requests.find((request) => request.method === "POST");
  assert.ok(write, "the mocked confirmation should reach the mocked write endpoint");
  const writeBody = JSON.parse(write.body);
  assert.equal(Object.hasOwn(writeBody, "end_percent"), false);
  assert.equal(Object.hasOwn(writeBody, "charging_duration_min"), false);
  assert.equal(Object.hasOwn(writeBody, "charging_power_kw"), false);
  assert.equal(Object.hasOwn(writeBody, "charging_power_reason"), false);
  assert.equal(Object.hasOwn(writeBody, "source_vehicle"), false);
  assert.equal(Object.hasOwn(writeBody, "proposed_note"), false);
  assert.equal(Object.hasOwn(writeBody, "manual_note"), false);
  assert.equal(Object.hasOwn(writeBody, "note"), false);
  assert.equal(Object.hasOwn(writeBody, "location"), false);
  assert.equal(Object.hasOwn(writeBody, "location_reason"), false);
  assert.equal(Object.hasOwn(writeBody, "position"), false);
  assert.equal(Object.hasOwn(writeBody, "position_reason"), false);
  assert.equal(Object.hasOwn(writeBody, "position_context"), false);
  assert.equal(Object.hasOwn(writeBody, "include_position"), false, "unchecked GPS consent must not add a position opt-in");
  assert.ok(requests.every(({ url }) => url.startsWith("/api/v1/")), "every request must stay inside the API mock");
});

test("entry type uses only the backend proposal in cards and both confirmation flows", async () => {
  const cases = [
    { id: "full", fueling_type: "full", end_percent: 100, expected: "Full" },
    { id: "partial", fueling_type: "notfull", end_percent: 82, expected: "Partial" },
    // Even SOC100 must not be used to guess an entry type if the proposal is missing.
    { id: "missing", end_percent: 100, expected: "Unknown · not sent" },
  ];
  const items = cases.flatMap(({ id, ...fields }) => [
    candidate(`regular-${id}`, fields),
    candidate(`manual-${id}`, fields, true),
  ]);
  const { document, requests } = loadMockedApp(items);
  await tick();
  await tick();

  const cards = document.querySelectorAll(".candidate-card");
  assert.equal(cards.length, 6);
  cases.forEach(({ id, expected }) => {
    for (const prefix of ["regular", "manual"]) {
      const card = cards.find((item) => item.querySelector(".candidate-write")?.dataset.candidateId === `${prefix}-${id}`);
      assert.ok(card, `card for ${prefix}-${id} should be rendered`);
      assert.ok(card.querySelector(".entry-type")?.textContent.includes(expected), `card should show ${expected}`);
      assert.match(card.querySelector(".entry-type")?.textContent || "", /SOC100/);
    }
  });

  const entryTypeRow = (summary) => summary.querySelectorAll(".dialog-summary-item")
    .find((item) => item.firstElementChild?.textContent === "Entry type");
  for (const { id, expected } of cases) {
    const button = cards.find((item) => item.querySelector(".candidate-write")?.dataset.candidateId === `regular-${id}`)
      .querySelector(".candidate-write");
    const check = button.closest(".candidate-actions").querySelector(".candidate-confirm input");
    check.checked = true;
    check.dispatchEvent({ type: "change" });
    button.click();
    const summary = document.getElementById("dialog-summary");
    assert.ok(entryTypeRow(summary), `confirmation summary should include entry type: ${summary.textContent}`);
    assert.equal(entryTypeRow(summary)?.querySelector("strong")?.textContent, expected);
    assert.match(summary.querySelector(".entry-type__dialog-note")?.textContent || "", /SOC100/);
    document.getElementById("confirm-dialog").close();
  }

  for (const { id, expected } of cases) {
    const button = cards.find((item) => item.querySelector(".candidate-write")?.dataset.candidateId === `manual-${id}`)
      .querySelector(".candidate-write");
    const check = button.closest(".candidate-actions").querySelector(".candidate-confirm input");
    check.checked = true;
    check.dispatchEvent({ type: "change" });
    button.click();
    let summary = document.getElementById("dialog-summary");
    assert.equal(entryTypeRow(summary)?.querySelector("strong")?.textContent, expected);

    document.getElementById("manual-quantity").value = "9.25";
    document.getElementById("manual-price").value = "4.5";
    document.getElementById("manual-quantity").dispatchEvent({ type: "input" });
    document.getElementById("manual-price").dispatchEvent({ type: "input" });
    document.getElementById("confirm-form").dispatchEvent({ type: "submit", preventDefault() {} });
    summary = document.getElementById("dialog-summary");
    assert.equal(entryTypeRow(summary)?.querySelector("strong")?.textContent, expected);
    assert.match(summary.querySelector(".entry-type__dialog-note")?.textContent || "", /SOC100/);
    document.getElementById("confirm-dialog").close();
  }

  assert.ok(requests.every(({ url }) => url.startsWith("/api/v1/")), "all traffic must stay within the API mock; no live network is used");
  assert.ok(requests.every(({ method }) => method === "GET"), "confirmation previews must not write to an endpoint");
});

test("estimated average charging power shows exact numeric values and reasons without adding write fields", async () => {
  const cases = [
    { id: "valid", charging_power_kw: 7.123456789, charging_power_reason: "Estimated from the available session data.", expected: "7.123456789 kW" },
    { id: "zero", charging_power_kw: 0, charging_power_reason: "A valid zero was returned.", expected: "Not sent" },
    { id: "missing", charging_power_kw: null, charging_power_reason: "Average power is unavailable.", expected: "Not sent" },
  ];
  const items = cases.flatMap(({ id, ...fields }) => [
    candidate(`power-regular-${id}`, fields),
    candidate(`power-manual-${id}`, fields, true),
  ]);
  const { document, requests } = loadMockedApp(items);
  await tick();
  await tick();

  const cards = document.querySelectorAll(".candidate-card");
  const powerValue = (container) => container.querySelectorAll(".session-signal")
    .find((item) => item.querySelector("dt")?.textContent === "Average power")
    ?.querySelector("dd")?.textContent;
  const confirmationPowerValue = (container) => container.querySelectorAll(".session-signal-summary-item")
    .find((item) => item.firstElementChild?.textContent === "Average power")
    ?.querySelector("strong")?.textContent;

  for (const { id, expected, charging_power_reason: reason } of cases) {
    for (const prefix of ["regular", "manual"]) {
      const card = cards.find((item) => item.querySelector(".candidate-write")?.dataset.candidateId === `power-${prefix}-${id}`);
      assert.ok(card, `card for ${prefix}-${id} should be rendered`);
      const panel = card.querySelector(".session-signals");
      assert.equal(powerValue(panel), expected);
      assert.match(panel.textContent, /not necessarily a Grafana measurement/);
      assert.ok(panel.querySelector(".session-signal-reason")?.textContent.includes(reason));
    }
  }

  for (const { id, expected, charging_power_reason: reason } of cases) {
    const button = cards.find((item) => item.querySelector(".candidate-write")?.dataset.candidateId === `power-regular-${id}`)
      .querySelector(".candidate-write");
    const check = button.closest(".candidate-actions").querySelector(".candidate-confirm input");
    check.checked = true;
    check.dispatchEvent({ type: "change" });
    button.click();
    let summary = document.getElementById("dialog-summary");
    assert.equal(confirmationPowerValue(summary), expected);
    assert.ok(summary.querySelector(".session-signal-reason")?.textContent.includes(reason));
    assert.match(summary.querySelector(".session-signals__confirmation-note")?.textContent || "", /not necessarily a Grafana measurement/);
    document.getElementById("confirm-dialog").close();
  }

  for (const { id, expected, charging_power_reason: reason } of cases) {
    const button = cards.find((item) => item.querySelector(".candidate-write")?.dataset.candidateId === `power-manual-${id}`)
      .querySelector(".candidate-write");
    const check = button.closest(".candidate-actions").querySelector(".candidate-confirm input");
    check.checked = true;
    check.dispatchEvent({ type: "change" });
    button.click();
    let summary = document.getElementById("dialog-summary");
    assert.equal(confirmationPowerValue(summary), expected);
    assert.ok(summary.querySelector(".session-signal-reason")?.textContent.includes(reason));

    document.getElementById("manual-quantity").value = "9.25";
    document.getElementById("manual-price").value = "4.5";
    document.getElementById("manual-quantity").dispatchEvent({ type: "input" });
    document.getElementById("manual-price").dispatchEvent({ type: "input" });
    document.getElementById("confirm-form").dispatchEvent({ type: "submit", preventDefault() {} });
    summary = document.getElementById("dialog-summary");
    assert.equal(confirmationPowerValue(summary), expected);
    assert.ok(summary.querySelector(".session-signal-reason")?.textContent.includes(reason));
    assert.match(summary.querySelector(".session-signals__confirmation-note")?.textContent || "", /not necessarily a Grafana measurement/);
    document.getElementById("confirm-dialog").close();
  }

  assert.ok(requests.every(({ url }) => url.startsWith("/api/v1/")), "all traffic must stay inside the API mock; no live network is used");
  assert.ok(requests.every(({ method }) => method === "GET"), "this mock test should not send any write request");
});

test("measurement source respects manual totals and uses the TeslaMate warning only for normal entries", async () => {
  const cases = [
    { id: "configured", measurement_source: "vehicle", manual_measurement_source: null, expected: "Vehicle (configured)" },
    { id: "unset", measurement_source: null, manual_measurement_source: null, expected: "Not set · not sent" },
  ];
  const items = cases.flatMap(({ id, ...fields }) => [
    candidate(`measurement-regular-${id}`, fields),
    candidate(`measurement-manual-${id}`, fields, true),
  ]);
  const { document, requests } = loadMockedApp(items);
  await tick();
  await tick();

  const cards = document.querySelectorAll(".candidate-card");
  const measurementRow = (summary) => summary.querySelectorAll(".dialog-summary-item")
    .find((item) => item.firstElementChild?.textContent === "Measurement");
  const assertWarning = (container, manualReview = false) => {
    const warning = container.querySelector(".measurement-source__warning")
      || container.querySelector(".measurement-source__dialog-warning");
    assert.ok(warning);
    if (manualReview) {
      assert.match(warning.textContent, /Manual energy and price are entered by you/);
      assert.match(warning.textContent, /No measurement source is set or sent/);
      assert.doesNotMatch(warning.textContent, /TeslaMate's energy used/);
    } else {
      assert.match(warning.textContent, /TeslaMate's energy used is a vehicle-derived estimate/);
      assert.match(warning.textContent, /may include charging losses/);
      assert.match(warning.textContent, /Vehicle measurement source as excluding charging losses/);
    }
  };

  for (const { id, expected } of cases) {
    for (const prefix of ["regular", "manual"]) {
      const card = cards.find((item) => item.querySelector(".candidate-write")?.dataset.candidateId === `measurement-${prefix}-${id}`);
      assert.ok(card, `card for ${prefix}-${id} should be rendered`);
      const manualReview = prefix === "manual";
      assert.equal(card.querySelector(".measurement-source__value")?.textContent, manualReview ? "Not set · not sent" : expected);
      assertWarning(card.querySelector(".measurement-source"), manualReview);
    }
  }

  for (const { id, expected } of cases) {
    const button = cards.find((item) => item.querySelector(".candidate-write")?.dataset.candidateId === `measurement-regular-${id}`)
      .querySelector(".candidate-write");
    const check = button.closest(".candidate-actions").querySelector(".candidate-confirm input");
    check.checked = true;
    check.dispatchEvent({ type: "change" });
    button.click();
    const summary = document.getElementById("dialog-summary");
    assert.equal(measurementRow(summary)?.querySelector("strong")?.textContent, expected);
    assertWarning(summary);
    document.getElementById("confirm-dialog").close();
  }

  for (const { id, expected } of cases) {
    const button = cards.find((item) => item.querySelector(".candidate-write")?.dataset.candidateId === `measurement-manual-${id}`)
      .querySelector(".candidate-write");
    const check = button.closest(".candidate-actions").querySelector(".candidate-confirm input");
    check.checked = true;
    check.dispatchEvent({ type: "change" });
    button.click();
    let summary = document.getElementById("dialog-summary");
    assert.equal(measurementRow(summary)?.querySelector("strong")?.textContent, "Not set · not sent");
    assertWarning(summary, true);

    document.getElementById("manual-quantity").value = "9.25";
    document.getElementById("manual-price").value = "4.5";
    document.getElementById("manual-quantity").dispatchEvent({ type: "input" });
    document.getElementById("manual-price").dispatchEvent({ type: "input" });
    document.getElementById("confirm-form").dispatchEvent({ type: "submit", preventDefault() {} });
    summary = document.getElementById("dialog-summary");
    assert.equal(measurementRow(summary)?.querySelector("strong")?.textContent, "Not set · not sent");
    assertWarning(summary, true);
    document.getElementById("confirm-dialog").close();
  }

  assert.ok(requests.every(({ url }) => url.startsWith("/api/v1/")), "all traffic must stay inside the API mock; no live network is used");
  assert.ok(requests.every(({ method }) => method === "GET"), "measurement preview confirmations must not include a browser write");
});

test("automatic and manual notes are shown exactly as plain text in preview and confirmations", async () => {
  const cases = [
    {
      id: "provided",
      proposed_note: "TeslaMate · SoC 32% → 79%",
      manual_note: "TeslaMate · SoC 32% → 79% · manually reviewed",
    },
    {
      id: "markup",
      proposed_note: "TeslaMate · SoC 31% → 77% <img src=x onerror=alert(1)>",
      manual_note: "TeslaMate · SoC 31% → 77% <script>alert(1)</script>",
    },
    { id: "missing", proposed_note: null, manual_note: null },
  ];
  const items = cases.flatMap(({ id, ...notes }) => [
    candidate(`note-regular-${id}`, notes),
    candidate(`note-manual-${id}`, notes, true),
  ]);
  const { document, requests } = loadMockedApp(items);
  await tick();
  await tick();

  const cards = document.querySelectorAll(".candidate-card");
  const expectedNote = (id, manual) => {
    const item = cases.find((entry) => entry.id === id);
    const value = manual ? item.manual_note : item.proposed_note;
    return typeof value === "string" && value.trim() ? value : "Not available · not sent";
  };
  const assertPlainNote = (container, expected) => {
    const value = container.querySelector(".proposed-note__text");
    assert.ok(value, "the proposed note value should be present");
    assert.equal(value.textContent, expected);
    assert.equal(value.querySelector("img"), null);
    assert.equal(value.querySelector("script"), null);
  };

  for (const { id } of cases) {
    for (const manual of [false, true]) {
      const prefix = manual ? "manual" : "regular";
      const card = cards.find((item) => item.querySelector(".candidate-write")?.dataset.candidateId === `note-${prefix}-${id}`);
      assert.ok(card, `preview card for ${prefix}-${id} should be rendered`);
      assertPlainNote(card, expectedNote(id, manual));
      assert.match(card.querySelector(".proposed-note__copy")?.textContent || "", /server adds this exact text to the entry/i);
    }
  }

  for (const { id } of cases) {
    const button = cards.find((item) => item.querySelector(".candidate-write")?.dataset.candidateId === `note-regular-${id}`)
      .querySelector(".candidate-write");
    const check = button.closest(".candidate-actions").querySelector(".candidate-confirm input");
    check.checked = true;
    check.dispatchEvent({ type: "change" });
    button.click();
    const summary = document.getElementById("dialog-summary");
    assertPlainNote(summary, expectedNote(id, false));
    assert.match(summary.querySelector(".proposed-note__copy")?.textContent || "", /server adds this exact text to the entry/i);
    document.getElementById("confirm-dialog").close();
  }

  for (const { id } of cases) {
    const button = cards.find((item) => item.querySelector(".candidate-write")?.dataset.candidateId === `note-manual-${id}`)
      .querySelector(".candidate-write");
    const check = button.closest(".candidate-actions").querySelector(".candidate-confirm input");
    check.checked = true;
    check.dispatchEvent({ type: "change" });
    button.click();
    let summary = document.getElementById("dialog-summary");
    assertPlainNote(summary, expectedNote(id, true));

    document.getElementById("manual-quantity").value = "9.25";
    document.getElementById("manual-price").value = "4.5";
    document.getElementById("manual-quantity").dispatchEvent({ type: "input" });
    document.getElementById("manual-price").dispatchEvent({ type: "input" });
    document.getElementById("confirm-form").dispatchEvent({ type: "submit", preventDefault() {} });
    summary = document.getElementById("dialog-summary");
    assertPlainNote(summary, expectedNote(id, true));
    assert.match(summary.querySelector(".proposed-note__copy")?.textContent || "", /server adds this exact text to the entry/i);
    document.getElementById("confirm-dialog").close();
  }

  assert.ok(requests.every(({ url }) => url.startsWith("/api/v1/")), "all requests must use the API mock; no live network is used");
  assert.ok(requests.every(({ method }) => method === "GET"), "note display tests must not send note or write fields");
});

test("a stale manual-note preview cannot open a write confirmation or send a write", async () => {
  const stale = candidate("stale-manual-note", { manual_note: "TeslaMate · SoC 40% → 80%", position: "52.1, -1.2" }, true);
  const { document, requests, setPreviewItems } = loadMockedApp([stale]);
  await tick();
  await tick();

  const staleButton = document.querySelectorAll(".candidate-write")
    .find((button) => button.dataset.candidateId === "stale-manual-note");
  const check = staleButton.closest(".candidate-actions").querySelector(".candidate-confirm input");
  check.checked = true;
  check.dispatchEvent({ type: "change" });

  setPreviewItems([]);
  document.getElementById("refresh-preview").click();
  await tick();
  await tick();
  assert.equal(document.querySelectorAll(".candidate-card").length, 0);

  staleButton.click();
  assert.equal(document.getElementById("confirm-dialog").open, false);
  assert.match(document.getElementById("app-message").textContent, /out of date/i);
  assert.ok(requests.every(({ url }) => url.startsWith("/api/v1/")), "all requests must use the API mock; no live network is used");
  assert.ok(requests.every(({ method }) => method === "GET"), "stale preview must not send a write request");
});

test("location is shown as exact plain text or not sent in cards and both confirmations", async () => {
  const cases = [
    {
      id: "set",
      location: "TeslaMate geofence <img src=x onerror=alert(1)>",
      location_reason: "Matched a TeslaMate geofence.",
      expected: "TeslaMate geofence <img src=x onerror=alert(1)>",
    },
    {
      id: "unset",
      location: null,
      location_reason: "No location was configured.",
      expected: "Not set · not sent",
    },
  ];
  const items = cases.flatMap(({ id, ...fields }) => [
    candidate(`location-regular-${id}`, fields),
    candidate(`location-manual-${id}`, fields, true),
  ]);
  const { document, requests } = loadMockedApp(items);
  await tick();
  await tick();

  const cards = document.querySelectorAll(".candidate-card");
  const assertLocation = (container, expected, reason) => {
    const location = container.querySelector(".location-preview");
    assert.ok(location, "location preview should be present");
    assert.equal(location.querySelector(".location-preview__value")?.textContent, expected);
    assert.equal(location.querySelector("img"), null, "location markup must remain plain text");
    assert.ok(location.querySelector(".location-preview__reason")?.textContent.includes(reason));
    if (expected === "Not set · not sent") {
      assert.match(location.querySelector(".location-preview__warning")?.textContent || "", /No location value will be sent/);
    } else {
      assert.match(location.querySelector(".location-preview__warning")?.textContent || "", /visible publicly if server location sharing is enabled/i);
    }
    assert.match(location.querySelector(".location-preview__warning-detail")?.textContent || "", /Visibility in Spritmonitor may change/);
    assert.match(location.querySelector(".location-preview__warning-detail")?.textContent || "", /geofence name/);
    assert.match(location.querySelector(".location-preview__copy")?.textContent || "", /location is sent only when location sharing is enabled/i);
  };

  for (const { id, expected, location_reason: reason } of cases) {
    for (const prefix of ["regular", "manual"]) {
      const card = cards.find((item) => item.querySelector(".candidate-write")?.dataset.candidateId === `location-${prefix}-${id}`);
      assert.ok(card, `card for ${prefix}-${id} should be rendered`);
      assertLocation(card, expected, reason);
    }
  }

  for (const { id, expected, location_reason: reason } of cases) {
    const button = cards.find((item) => item.querySelector(".candidate-write")?.dataset.candidateId === `location-regular-${id}`)
      .querySelector(".candidate-write");
    const check = button.closest(".candidate-actions").querySelector(".candidate-confirm input");
    check.checked = true;
    check.dispatchEvent({ type: "change" });
    button.click();
    assertLocation(document.getElementById("dialog-summary"), expected, reason);
    document.getElementById("confirm-dialog").close();
  }

  for (const { id, expected, location_reason: reason } of cases) {
    const button = cards.find((item) => item.querySelector(".candidate-write")?.dataset.candidateId === `location-manual-${id}`)
      .querySelector(".candidate-write");
    const check = button.closest(".candidate-actions").querySelector(".candidate-confirm input");
    check.checked = true;
    check.dispatchEvent({ type: "change" });
    button.click();
    assertLocation(document.getElementById("dialog-summary"), expected, reason);

    document.getElementById("manual-quantity").value = "9.25";
    document.getElementById("manual-price").value = "4.5";
    document.getElementById("manual-quantity").dispatchEvent({ type: "input" });
    document.getElementById("manual-price").dispatchEvent({ type: "input" });
    document.getElementById("confirm-form").dispatchEvent({ type: "submit", preventDefault() {} });
    assertLocation(document.getElementById("dialog-summary"), expected, reason);
    document.getElementById("confirm-dialog").close();
  }

  assert.ok(requests.every(({ url }) => url.startsWith("/api/v1/")), "all requests must use the API mock; no live network is used");
  assert.ok(requests.every(({ method }) => method === "GET"), "location preview checks must not send any live write");
});

test("GPS position is shown exactly as plain text or not sent in both confirmation flows", async () => {
  const cases = [
    {
      id: "coordinates",
      position: "52.123456, -1.234567",
      position_context: "Configured TeslaMate geofence address",
      position_reason: "Server opt-in is configured.",
      expected: "52.123456, -1.234567",
    },
    {
      id: "markup",
      position: "52.123, -1.234 <img src=x onerror=alert(1)>",
      position_context: "Sensitive home address <img src=x onerror=alert(1)>",
      position_reason: "Returned as plain text.",
      expected: "52.123, -1.234 <img src=x onerror=alert(1)>",
    },
    {
      id: "missing",
      position: null,
      position_reason: "The location name was empty or mixed.",
      expected: "Not set · not sent",
    },
    {
      id: "missing-context",
      position: "50.0, -1.0",
      position_reason: "Coordinates exist but their context is unavailable.",
      expected: "50.0, -1.0",
    },
    {
      id: "empty-context",
      position: "50.1, -1.1",
      position_context: "   ",
      position_reason: "The location context is empty.",
      expected: "50.1, -1.1",
    },
  ];
  const items = cases.flatMap(({ id, ...fields }) => [
    candidate(`gps-regular-${id}`, fields),
    candidate(`gps-manual-${id}`, fields, true),
  ]);
  const { document, requests } = loadMockedApp(items);
  await tick();
  await tick();

  const cards = document.querySelectorAll(".candidate-card");
  const assertPosition = (container, expected, reason, context = "") => {
    const gps = container.querySelector(".gps-position");
    assert.ok(gps, "GPS preview should be present");
    assert.equal(gps.querySelector(".gps-position__value")?.textContent, expected);
    assert.equal(gps.querySelector("img"), null, "position markup must remain plain text");
    assert.ok(gps.querySelector(".gps-position__reason")?.textContent.includes(reason));
    const hasContext = typeof context === "string" && Boolean(context.trim());
    if (hasContext) {
      assert.equal(gps.querySelector(".gps-position__context span")?.textContent, context);
      assert.equal(gps.querySelector(".gps-position__context img"), null, "context markup must remain plain text");
      assert.match(gps.querySelector(".gps-position__context-disclosure")?.textContent || "", /GPS is sent only with your consent/);
    } else {
      assert.equal(gps.querySelector(".gps-position__context"), null);
    }
    assert.match(gps.querySelector(".gps-position__warning")?.textContent || "", /can expose a home or other private place/i);
    const privacyCopy = [
      gps.querySelector(".gps-position__warning")?.textContent || "",
      container.querySelector(".location-preview__warning")?.textContent || "",
    ].join(" ");
    assert.match(privacyCopy, /visibility may be public or change|visible publicly/i);
    assert.match(gps.querySelector(".gps-position__warning-detail")?.textContent || "", /exact configured location-name exclusion does not match/i);
    assert.match(gps.querySelector(".gps-position__warning-detail")?.textContent || "", /unknown or changed names can expose sensitive coordinates/i);
    assert.match(gps.querySelector(".gps-position__warning-detail")?.textContent || "", /Spritmonitor visibility may be public or change/);
    if (!hasContext && expected !== "Not set · not sent") {
      assert.match(gps.querySelector(".gps-position__copy")?.textContent || "", /GPS sharing cannot be requested here without a location context/i);
    } else {
      assert.match(gps.querySelector(".gps-position__copy")?.textContent || "", /server may include GPS only when explicitly configured/i);
      assert.match(gps.querySelector(".gps-position__copy")?.textContent || "", /omits empty, unknown or mixed location names/i);
    }
    assert.match(gps.querySelector(".gps-position__copy")?.textContent || "", /page does not send coordinates/i);
  };

  for (const { id, expected, position_reason: reason, position_context: context } of cases) {
    for (const prefix of ["regular", "manual"]) {
      const card = cards.find((item) => item.querySelector(".candidate-write")?.dataset.candidateId === `gps-${prefix}-${id}`);
      assert.ok(card, `card for ${prefix}-${id} should be rendered`);
      if (expected === "Not set · not sent") {
        assert.equal(card.querySelector(".gps-position"), null, "empty GPS values stay out of the compact card");
      } else {
        assertPosition(card, expected, reason, context);
      }
    }
  }

  for (const { id, expected, position_reason: reason, position_context: context } of cases) {
    const button = cards.find((item) => item.querySelector(".candidate-write")?.dataset.candidateId === `gps-regular-${id}`)
      .querySelector(".candidate-write");
    const check = button.closest(".candidate-actions").querySelector(".candidate-confirm input");
    check.checked = true;
    check.dispatchEvent({ type: "change" });
    button.click();
    const summary = document.getElementById("dialog-summary");
    if (expected === "Not set · not sent") {
      assert.equal(summary.querySelector(".gps-position"), null, "empty GPS values stay out of the confirmation");
    } else {
      assertPosition(summary, expected, reason, context);
    }
    const consent = summary.querySelector(".gps-position__consent input");
    if (expected === "Not set · not sent" || !context?.trim()) assert.equal(consent, null);
    else assert.equal(consent?.checked, false, "GPS consent starts unchecked");
    document.getElementById("confirm-dialog").close();
  }

  for (const { id, expected, position_reason: reason, position_context: context } of cases) {
    const button = cards.find((item) => item.querySelector(".candidate-write")?.dataset.candidateId === `gps-manual-${id}`)
      .querySelector(".candidate-write");
    const check = button.closest(".candidate-actions").querySelector(".candidate-confirm input");
    check.checked = true;
    check.dispatchEvent({ type: "change" });
    button.click();
    let summary = document.getElementById("dialog-summary");
    if (expected === "Not set · not sent") {
      assert.equal(summary.querySelector(".gps-position"), null, "empty GPS values stay out of the manual input stage");
    } else {
      assertPosition(summary, expected, reason, context);
    }
    assert.equal(summary.querySelector(".gps-position__consent input"), null, "the manual input stage must not collect GPS consent yet");

    document.getElementById("manual-quantity").value = "9.25";
    document.getElementById("manual-price").value = "4.5";
    document.getElementById("manual-quantity").dispatchEvent({ type: "input" });
    document.getElementById("manual-price").dispatchEvent({ type: "input" });
    document.getElementById("confirm-form").dispatchEvent({ type: "submit", preventDefault() {} });
    summary = document.getElementById("dialog-summary");
    if (expected === "Not set · not sent") {
      assert.equal(summary.querySelector(".gps-position"), null, "empty GPS values stay out of manual final review");
    } else {
      assertPosition(summary, expected, reason, context);
    }
    const consent = summary.querySelector(".gps-position__consent input");
    if (expected === "Not set · not sent" || !context?.trim()) assert.equal(consent, null);
    else assert.equal(consent?.checked, false, "manual GPS consent starts unchecked on the final review");
    document.getElementById("confirm-dialog").close();
  }

  assert.ok(requests.every(({ url }) => url.startsWith("/api/v1/")), "all requests must use the API mock; no live network is used");
  assert.ok(requests.every(({ method }) => method === "GET"), "GPS preview confirmations must not send a live write");
});

test("GPS consent shows the exact address context even when the text location is unset", async () => {
  const context = "12 Private Lane, TeslaMate address fallback";
  const items = [
    candidate("context-regular", { location: null, position: "51.501, -0.141", position_context: context }),
    candidate("context-manual", { location: null, position: "51.501, -0.141", position_context: context }, true),
  ];
  const { document, requests } = loadMockedApp(items);
  await tick();
  await tick();
  const cards = document.querySelectorAll(".candidate-card");
  const assertContext = (container, consentExpected) => {
    assert.equal(container.querySelector(".location-preview__value")?.textContent, "Not set · not sent");
    const gps = container.querySelector(".gps-position");
    assert.equal(gps.querySelector(".gps-position__context span")?.textContent, context);
    assert.equal(gps.querySelector(".gps-position__context span")?.querySelector("address"), null);
    assert.match(gps.querySelector(".gps-position__context-disclosure")?.textContent || "", /GPS is sent only with your consent/);
    const checkbox = gps.querySelector(".gps-position__consent input");
    if (consentExpected) assert.equal(checkbox?.checked, false);
    else assert.equal(checkbox, null);
  };

  const regularButton = cards.find((card) => card.querySelector(".candidate-write")?.dataset.candidateId === "context-regular")
    .querySelector(".candidate-write");
  let check = regularButton.closest(".candidate-actions").querySelector(".candidate-confirm input");
  check.checked = true;
  check.dispatchEvent({ type: "change" });
  regularButton.click();
  assertContext(document.getElementById("dialog-summary"), true);
  document.getElementById("confirm-dialog").close();

  const manualButton = cards.find((card) => card.querySelector(".candidate-write")?.dataset.candidateId === "context-manual")
    .querySelector(".candidate-write");
  check = manualButton.closest(".candidate-actions").querySelector(".candidate-confirm input");
  check.checked = true;
  check.dispatchEvent({ type: "change" });
  manualButton.click();
  assertContext(document.getElementById("dialog-summary"), false);
  document.getElementById("manual-quantity").value = "9.25";
  document.getElementById("manual-price").value = "4.5";
  document.getElementById("manual-quantity").dispatchEvent({ type: "input" });
  document.getElementById("manual-price").dispatchEvent({ type: "input" });
  document.getElementById("confirm-form").dispatchEvent({ type: "submit", preventDefault() {} });
  assertContext(document.getElementById("dialog-summary"), true);

  assert.ok(requests.every(({ url, method }) => url.startsWith("/api/v1/") && method === "GET"), "context reviews make no live writes");
});

test("direct sensitive GETs retry with token while proxy mode never sends a browser token", async () => {
  const item = candidate("preview-auth", { position: "52.1, -1.2" });
  const protectedPaths = ["/api/v1/preview", "/api/v1/reconciliation", "/api/v1/tyres", "/api/v1/trailer-days"];
  const direct = loadMockedApp([item], { proxyManagedAuth: false, sensitiveGetsRequireToken: true });
  await tick();
  await tick();

  protectedPaths.forEach((path) => {
    const initial = direct.requests.find((request) => request.url === path);
    assert.ok(initial, `direct mode should try ${path}`);
    assert.equal(initial.headers["x-sync-api-token"], undefined, `${path} sends no token when none has been entered`);
  });
  assert.match(direct.document.getElementById("access-copy").textContent, /enter your API token to load private data and confirm changes/i);
  assert.match(direct.document.getElementById("candidate-list").textContent, /Enter your API token, then refresh the preview/i);
  assert.match(direct.document.getElementById("reconciliation-content").textContent, /Enter your API token, then refresh the comparison/i);
  assert.match(direct.document.getElementById("tyre-history").textContent, /Enter your API token, then finish entering it to refresh vehicle settings/i);
  assert.match(direct.document.getElementById("trailer-days").textContent, /Enter your API token, then finish entering it to refresh trailer settings/i);

  const tokenInput = direct.document.getElementById("api-token");
  tokenInput.value = "direct-mode-secret";
  tokenInput.dispatchEvent({ type: "input" });
  tokenInput.dispatchEvent({ type: "change" });
  tokenInput.dispatchEvent({ type: "change" });
  assert.equal(direct.requests.filter((request) => request.url === "/api/v1/tyres" && request.headers["x-sync-api-token"] === "direct-mode-secret").length, 1, "settings refresh once per completed token change");
  assert.equal(direct.requests.filter((request) => request.url === "/api/v1/trailer-days" && request.headers["x-sync-api-token"] === "direct-mode-secret").length, 1, "trailer settings do not flood retries");
  direct.document.getElementById("refresh-preview").click();
  direct.document.getElementById("refresh-reconciliation").click();
  await tick();
  await tick();

  protectedPaths.forEach((path) => {
    const successful = direct.requests.filter((request) => request.url === path && request.headers["x-sync-api-token"] === "direct-mode-secret");
    assert.ok(successful.length, `after authentication, ${path} should receive the token header`);
  });
  assert.equal(direct.document.querySelectorAll(".candidate-card").length, 1, "the authenticated refresh should load the preview");
  assert.ok(direct.requests.every(({ url, method }) => url.startsWith("/api/v1/") && method === "GET"), "all calls are mocked GETs");

  const proxy = loadMockedApp([item], { proxyManagedAuth: true });
  await tick();
  await tick();
  const proxyTokenInput = proxy.document.getElementById("api-token");
  proxyTokenInput.value = "must-not-leak-through-browser";
  proxyTokenInput.dispatchEvent({ type: "input" });
  proxy.document.getElementById("refresh-preview").click();
  proxy.document.getElementById("refresh-reconciliation").click();
  await tick();
  await tick();
  assert.ok(proxy.requests.every((request) => request.headers["x-sync-api-token"] === undefined), "proxy-managed mode must keep the browser token header empty");
  protectedPaths.forEach((path) => assert.ok(proxy.requests.some((request) => request.url === path), `proxy mode should request ${path}`));
  assert.ok(proxy.requests.every(({ url, method }) => url.startsWith("/api/v1/") && method === "GET"), "proxy-mode calls remain mocked GETs");
});

test("GPS inclusion requires fresh explicit consent in normal and manual writes", async () => {
  const openCandidate = (document, id) => {
    const button = document.querySelectorAll(".candidate-write")
      .find((item) => item.dataset.candidateId === id);
    const review = button.closest(".candidate-actions").querySelector(".candidate-confirm input");
    review.checked = true;
    review.dispatchEvent({ type: "change" });
    button.click();
    return button;
  };
  const submitEntry = (document) => {
    const confirm = document.getElementById("dialog-confirm-check");
    confirm.checked = true;
    confirm.dispatchEvent({ type: "change" });
    document.getElementById("confirm-form").dispatchEvent({ type: "submit", preventDefault() {} });
  };
  const tickTwice = async () => { await tick(); await tick(); };

  const normal = loadMockedApp([candidate("normal-consent", { position: "51.5, -0.1", position_context: "Configured location context" })]);
  await tickTwice();
  openCandidate(normal.document, "normal-consent");
  let consent = normal.document.querySelector(".gps-position__consent input");
  assert.ok(consent, "normal final review should offer GPS consent when coordinates exist");
  assert.equal(consent.checked, false, "GPS consent defaults to unchecked");
  assert.match(normal.document.querySelector(".gps-position__warning")?.textContent || "", /can expose a home/i);
  assert.match(normal.document.querySelector(".gps-position__consent")?.textContent || "", /not from my home or another private place/);

  consent.checked = true;
  normal.document.getElementById("dialog-cancel").click();
  assert.equal(consent.checked, false, "closing the dialog clears GPS consent");
  assert.ok(normal.requests.every(({ method }) => method === "GET"), "cancel must not write");

  openCandidate(normal.document, "normal-consent");
  consent = normal.document.querySelector(".gps-position__consent input");
  assert.equal(consent.checked, false, "a fresh normal confirmation starts unchecked");
  submitEntry(normal.document);
  await tickTwice();
  const normalBody = JSON.parse(normal.requests.find(({ method }) => method === "POST").body);
  assert.equal(Object.hasOwn(normalBody, "include_position"), false, "unchecked consent omits include_position");
  assert.equal(Object.hasOwn(normalBody, "position"), false, "coordinates never enter the browser write body");

  const optedIn = loadMockedApp([candidate("normal-consent-yes", { position: "51.5, -0.1", position_context: "Configured location context" })]);
  await tickTwice();
  openCandidate(optedIn.document, "normal-consent-yes");
  consent = optedIn.document.querySelector(".gps-position__consent input");
  consent.checked = true;
  submitEntry(optedIn.document);
  await tickTwice();
  const optedInBody = JSON.parse(optedIn.requests.find(({ method }) => method === "POST").body);
  assert.equal(optedInBody.include_position, true, "checked consent opts in with a strict boolean");
  assert.equal(Object.hasOwn(optedInBody, "position"), false);
  assert.equal(consent.checked, false, "successful close clears the old checkbox state");

  const manual = loadMockedApp([candidate("manual-consent", { position: "51.5, -0.1", position_context: "Configured location context" }, true)]);
  await tickTwice();
  openCandidate(manual.document, "manual-consent");
  assert.equal(manual.document.querySelector(".gps-position__consent input"), null, "manual totals are collected before GPS consent");
  manual.document.getElementById("manual-quantity").value = "9.25";
  manual.document.getElementById("manual-price").value = "4.5";
  manual.document.getElementById("manual-quantity").dispatchEvent({ type: "input" });
  manual.document.getElementById("manual-price").dispatchEvent({ type: "input" });
  manual.document.getElementById("confirm-form").dispatchEvent({ type: "submit", preventDefault() {} });
  consent = manual.document.querySelector(".gps-position__consent input");
  assert.ok(consent, "manual final review should offer GPS consent");
  assert.equal(consent.checked, false, "manual final review starts unchecked");

  consent.checked = true;
  manual.document.getElementById("dialog-edit").click();
  assert.equal(manual.document.querySelector(".gps-position__consent input"), null, "editing removes the old consent control");
  manual.document.getElementById("confirm-form").dispatchEvent({ type: "submit", preventDefault() {} });
  consent = manual.document.querySelector(".gps-position__consent input");
  assert.ok(consent);
  assert.equal(consent.checked, false, "reviewing edited values requires fresh GPS consent");
  consent.checked = true;
  submitEntry(manual.document);
  await tickTwice();
  const manualBody = JSON.parse(manual.requests.find(({ method }) => method === "POST").body);
  assert.equal(manualBody.include_position, true);
  assert.equal(Object.hasOwn(manualBody, "position"), false);
  assert.deepEqual(manualBody.manual_values, { quantity_kwh: 9.25, price: 4.5, confirmed: true });
  assert.equal(consent.checked, false, "closing the manual dialog clears GPS consent");

  for (const mock of [normal, optedIn, manual]) {
    assert.ok(mock.requests.every(({ url }) => url.startsWith("/api/v1/")), "all write endpoints are mocked; no live network is used");
  }
});

test("compact review details keep every confirmation action reachable on short screens", () => {
  const html = fs.readFileSync(path.join(__dirname, "index.html"), "utf8");
  const css = fs.readFileSync(path.join(__dirname, "styles.css"), "utf8");
  const app = fs.readFileSync(path.join(__dirname, "app.js"), "utf8");
  const dialog = html.match(/<dialog id="confirm-dialog"[\s\S]*?<\/dialog>/)?.[0];
  assert.ok(dialog, "native modal is present");
  const scrollRegion = dialog.match(/<div class="dialog-scroll">([\s\S]*?)<\/div>\s*<div class="dialog-actions">/);
  assert.ok(scrollRegion, "review content scrolls separately from the action row");
  assert.match(scrollRegion[1], /id="dialog-summary"/);
  assert.match(scrollRegion[1], /id="dialog-confirm-check"/);
  assert.match(dialog, /id="dialog-close"[\s\S]*id="dialog-cancel"[\s\S]*id="dialog-submit"/);
  assert.match(dialog, /id="dialog-title" tabindex="-1"/);
  assert.match(css, /\.confirm-dialog\s*\{[^}]*max-height:\s*calc\(100vh/);
  assert.match(css, /@supports\s*\(height:\s*100dvh\)[\s\S]*max-height:\s*calc\(100dvh/);
  assert.match(css, /\.dialog-scroll\s*\{[^}]*overflow-y:\s*auto/);
  assert.match(css, /\.dialog-actions\s*\{[^}]*flex:\s*0 0 auto/);
  assert.match(css, /\.dialog-scroll :focus-visible\s*\{[^}]*scroll-margin-block/);
  assert.match(css, /\.confirm-dialog\s*\{[^}]*overflow-x:\s*hidden/);
  assert.match(css, /width:\s*min\(478px,\s*calc\(100% - 32px/);
  assert.match(app, /function disclosure\(title, className = "compact-details"\)/);
  assert.match(app, /confirmation-methodology/);
  assert.match(app, /candidate-details/);
});
