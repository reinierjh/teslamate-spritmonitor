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
  focus() { if (this.ownerDocument) this.ownerDocument.activeElement = this; }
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
    ["price-update-workspace", "price-update-review"].forEach((id) => { byId(id).hidden = true; });
    byId("token-entry").append(byId("api-token"));
    byId("token-note").append(byId("token-status"));
    const copy = new FakeElement("p", this);
    copy.className = "dialog-copy";
    const detailsSummary = byId("dialog-details-summary");
    detailsSummary.className = "compact-details__summary";
    byId("dialog-details").append(detailsSummary, byId("dialog-details-content"));
    byId("dialog-summary").append(
      byId("dialog-core-fields"),
      byId("dialog-risk"),
      byId("dialog-gps"),
      byId("dialog-details"),
    );
    const check = new FakeElement("label", this);
    check.className = "dialog-check";
    check.append(byId("dialog-confirm-check"), new FakeElement("span", this));
    const actions = new FakeElement("div", this);
    actions.className = "dialog-actions";
    actions.append(byId("dialog-edit"), byId("dialog-cancel"), byId("dialog-submit"));
    byId("confirm-form").append(
      byId("dialog-close"),
      byId("dialog-title"),
      copy,
      byId("dialog-status"),
      byId("dialog-summary"),
      byId("dialog-inputs"),
      check,
      actions,
    );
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

function standardPricePreview(overrides = {}) {
  return {
    plan_id: "price-plan-1",
    fingerprint: "price-fingerprint-1",
    target: {
      vehicle_id: 88,
      tank_id: 7,
      fueling_id: 441,
      api_origin: "https://api.spritmonitor.example",
      api_base_url: "https://api.spritmonitor.example/v1",
    },
    record: { fueling_id: 441, date: "2026-11-03", odometer: 45001, old_price: "18.40", new_price: "19.95", currencyid: 1 },
    before_after: {
      date: "2026-11-03", odometer: 45001, old_price: "18.40", new_price: "19.95", currencyid: 1,
      fields: { cost: { before: "18.40", after: "19.95", selected: true, representable: true } },
    },
    payload: { price: "19.95", pricetype: 0 },
    query_parameters: [{ name: "price", value: "19.95" }, { name: "pricetype", value: "0" }],
    risks: [
      { code: "update_preservation_undocumented", detail: "Existing fields may not be preserved. <img src=x onerror=alert(1)>" },
      { code: "hidden_fields_not_reconstructible", detail: "Hidden fields are not covered by backup." },
    ],
    backup: {
      bundle: "spritmonitor-vehicle-88-20261211T103000Z-test",
      created_at_utc: "2026-12-11T10:30:00+00:00",
      manifest_sha256: "a".repeat(64),
      backup_record_fields: ["id", "cost"],
      backup_record_field_count: 2,
      privacy_filtering_detected: false,
      privacy_indicators: [],
      hidden_fields_can_be_verified: false,
    },
    warning: "Price only. Hidden fields may not be reconstructible; update preservation is not guaranteed. Pause external edits.",
    ...overrides,
  };
}

function loadMockedApp(items, {
  proxyManagedAuth = true,
  sensitiveGetsRequireToken = false,
  writeStatus = "succeeded",
  writeDiagnostic,
  writeErrors,
  previewWarnings = [],
  previewBoundary = null,
  reconciliationItems = [],
  reconciliationWarnings = [],
  // Mirrors UpdateService.preview, including its target, nested backup, and
  // string-encoded query_parameters rather than just the typed payload.
  pricePreviewPayload = standardPricePreview(),
  priceConfirmPayload = { status: "updated" },
  pricePreviewError = null,
  priceConfirmError = null,
} = {}) {
  const source = fs.readFileSync(path.join(__dirname, "app.js"), "utf8");
  const html = fs.readFileSync(path.join(__dirname, "index.html"), "utf8");
  const ids = [...new Set([
    ...[...source.matchAll(/el\("([^"]+)"\)/g)].map((match) => match[1]),
    ...[...html.matchAll(/\bid="([^"]+)"/g)].map((match) => match[1]),
  ])];
  const document = new FakeDocument(ids);
  const requests = [];
  const writeResult = { status: writeStatus };
  if (writeDiagnostic !== undefined) writeResult.diagnostic = writeDiagnostic;
  if (writeErrors !== undefined) writeResult.errors = writeErrors;
  const responses = {
    "/api/v1/ui-config": { proxy_managed_auth: proxyManagedAuth },
    "/api/v1/preview": { items, warnings: previewWarnings, boundary: previewBoundary },
    "/api/v1/reconciliation": { items: reconciliationItems, warnings: reconciliationWarnings },
    "/api/v1/tyres": { items: [] },
    "/api/v1/trailer-days": { items: [] },
    "/api/v1/write": writeResult,
    "/api/v1/updates/preview": pricePreviewPayload,
    "/api/v1/updates/confirm": priceConfirmPayload,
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
      if (url === "/api/v1/updates/preview" && pricePreviewError) {
        return { ok: false, status: pricePreviewError.status, json: async () => ({ detail: pricePreviewError.detail }) };
      }
      if (url === "/api/v1/updates/confirm" && priceConfirmError) {
        return { ok: false, status: priceConfirmError.status, json: async () => ({ detail: priceConfirmError.detail }) };
      }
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
    setPreviewPayload(payload) { responses["/api/v1/preview"] = payload; },
    setReconciliationPayload(payload) { responses["/api/v1/reconciliation"] = payload; },
    setPricePreviewPayload(payload) { responses["/api/v1/updates/preview"] = payload; },
  };
}

function tick() { return new Promise((resolve) => setImmediate(resolve)); }
function dialogDetails(document) { return document.getElementById("dialog-details-content"); }
function dialogFields(document) { return document.getElementById("dialog-summary").querySelectorAll(".dialog-summary-item"); }
function dialogField(document, label) {
  return dialogFields(document).find((item) => item.firstElementChild?.textContent === label);
}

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
  const { document, requests } = loadMockedApp([regular, manual], { writeStatus: "succeeded", writeErrors: 0 });
  await tick();
  await tick();

  const cards = document.querySelectorAll(".candidate-card");
  assert.equal(cards.length, 2);
  const regularCard = cards.find((card) => card.querySelector(".candidate-date")?.textContent === "10 December 2026");
  const cardSignals = cards.map((card) => card.querySelector(".candidate-details")?.textContent || "").join(" ");
  assert.match(cardSignals, /Not sent/);
  assert.match(cardSignals, /0%/);
  assert.match(cardSignals, /0 min/);
  assert.match(cardSignals, /elapsed sampling time/);
  assert.match(cardSignals, /gaps are excluded/i);
  assert.ok(regularCard);

  const regularWrite = document.querySelectorAll(".candidate-write").find((button) => button.dataset.candidateId === "regular-null");
  regularWrite.closest(".candidate-actions").querySelector(".candidate-confirm input").checked = true;
  regularWrite.closest(".candidate-actions").querySelector(".candidate-confirm input").dispatchEvent({ type: "change" });
  regularWrite.click();
  let confirmation = document.getElementById("dialog-summary");
  const sentFieldLabels = dialogFields(document)
    .map((item) => item.firstElementChild?.textContent);
  ["Date", "Odometer", "Distance", "Energy used (est.)", "Total cost", "Entry type", "Driving style", "Road types", "Tyres / trailer", "Charge type", "Measurement", "End charge", "Session duration", "Peak power (observed)"]
    .forEach((label) => assert.ok(sentFieldLabels.includes(label), `final review should name the sent field: ${label}`));
  assert.equal(document.getElementById("dialog-details").open, false, "all secondary fields start collapsed");
  assert.equal(dialogField(document, "Note to Spritmonitor")?.querySelector("strong")?.textContent, "Not available · not sent");
  assert.equal(dialogField(document, "End charge")?.querySelector("strong")?.textContent, "Not sent");
  assert.equal(dialogField(document, "Session duration")?.querySelector("strong")?.textContent, "Not sent");
  assert.match(dialogDetails(document).textContent, /highest valid TeslaMate sample/i);
  assert.match(dialogDetails(document).textContent, /elapsed sampling time/);
  document.getElementById("confirm-dialog").close();

  const manualWrite = document.querySelectorAll(".candidate-write").find((button) => button.dataset.candidateId === "manual-zero");
  const manualCheck = manualWrite.closest(".candidate-actions").querySelector(".candidate-confirm input");
  manualCheck.checked = true;
  manualCheck.dispatchEvent({ type: "change" });
  manualWrite.click();
  assert.match(dialogDetails(document).textContent, /0%/);
  assert.match(dialogDetails(document).textContent, /0 min/);

  document.getElementById("manual-quantity").value = "9.25";
  document.getElementById("manual-price").value = "4.5";
  document.getElementById("manual-quantity").dispatchEvent({ type: "input" });
  document.getElementById("manual-price").dispatchEvent({ type: "input" });
  document.getElementById("confirm-form").dispatchEvent({ type: "submit", preventDefault() {} });
  confirmation = document.getElementById("dialog-summary");
  const manualFieldLabels = dialogFields(document)
    .map((item) => item.firstElementChild?.textContent);
  ["Date", "Odometer", "Distance", "Energy used", "Total cost", "Entry type", "Driving style", "Road types", "Tyres / trailer", "Charge type", "Measurement", "End charge", "Session duration", "Peak power (observed)"]
    .forEach((label) => assert.ok(manualFieldLabels.includes(label), `manual final review should name the sent field: ${label}`));
  assert.match(document.getElementById("dialog-risk").textContent, /not independently verified/);
  assert.equal(dialogField(document, "Energy used")?.querySelector("strong")?.textContent, "9.25 kWh");
  assert.equal(dialogField(document, "Total cost")?.querySelector("strong")?.textContent, "4.5 EUR");
  assert.equal(dialogField(document, "End charge")?.querySelector("strong")?.textContent, "0%");
  assert.equal(dialogField(document, "Session duration")?.querySelector("strong")?.textContent, "0 min");
  assert.match(dialogDetails(document).textContent, /elapsed sampling time/);

  const finalCheck = document.getElementById("dialog-confirm-check");
  finalCheck.checked = true;
  finalCheck.dispatchEvent({ type: "change" });
  document.getElementById("confirm-form").dispatchEvent({ type: "submit", preventDefault() {} });
  await tick();
  assert.equal(document.getElementById("app-message").textContent, "Earlier attempt reported success; check current state in Spritmonitor. The preview is being refreshed.");
  const justWrittenCard = document.querySelectorAll(".candidate-card")
    .find((card) => card.querySelector(".candidate-saved-note")?.textContent.includes("Earlier attempt reported success"));
  assert.equal(justWrittenCard.querySelector(".candidate-badge")?.textContent, "Earlier attempt · success");
  assert.equal(justWrittenCard.querySelector(".candidate-saved-note")?.textContent, "Earlier attempt reported success. Check its current state in Spritmonitor. Do not resubmit.");
  assert.equal(justWrittenCard.querySelector(".proposed-note__label")?.textContent, "Current proposal, not stored entry");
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

test("saved_unverified_details reports an existing entry, refreshes, and suppresses resubmission", async () => {
  const mock = loadMockedApp(
    [candidate("saved-unverified", { proposed_note: "Private note must not appear in the result message." })],
    { writeStatus: "saved_unverified_details" },
  );
  await tick();
  await tick();

  const document = mock.document;
  const writeButton = document.querySelector(".candidate-write");
  const reviewCheck = writeButton.closest(".candidate-actions").querySelector(".candidate-confirm input");
  reviewCheck.checked = true;
  reviewCheck.dispatchEvent({ type: "change" });
  writeButton.click();

  const confirmCheck = document.getElementById("dialog-confirm-check");
  confirmCheck.checked = true;
  confirmCheck.dispatchEvent({ type: "change" });
  document.getElementById("confirm-form").dispatchEvent({ type: "submit", preventDefault() {} });
  await tick();
  await tick();

  const message = document.getElementById("app-message").textContent;
  assert.equal(message, "Entry found in Spritmonitor; some additional fields could not be verified. Check them before continuing. Do not submit again.");
  assert.doesNotMatch(message, /private note|unverified_fields|charging_power_kw/i);
  assert.equal(document.getElementById("app-message").dataset.kind, "info");
  assert.equal(mock.requests.filter(({ url, method }) => url === "/api/v1/write" && method === "POST").length, 1);
  assert.equal(mock.requests.filter(({ url, method }) => url === "/api/v1/preview" && method === "GET").length, 2, "refresh preview after the result");
  assert.equal(document.querySelector(".candidate-write"), null, "the refreshed saved candidate cannot be submitted again");

  document.getElementById("confirm-form").dispatchEvent({ type: "submit", preventDefault() {} });
  await tick();
  assert.equal(mock.requests.filter(({ url, method }) => url === "/api/v1/write" && method === "POST").length, 1, "no retry or second write is sent");
  assert.ok(mock.requests.every(({ url }) => url.startsWith("/api/v1/")), "all calls remain inside the API mock");
});

test("saved_with_mismatched_details uses the manual flow, ignores diagnostics, and never resends", async () => {
  const diagnostic = {
    mismatched_fields: ["note", "position", "<img src=x onerror=alert(1)>"],
    unverified_fields: ["charging_power"],
  };
  const mock = loadMockedApp(
    [candidate("mismatch-manual", {
      manual_note: "The manually reviewed note differs from the automatic proposal.",
      proposed_note: "Automatic proposal; not the manual note.",
    }, true)],
    { writeStatus: "saved_with_mismatched_details", writeDiagnostic: diagnostic },
  );
  await tick();
  await tick();

  const document = mock.document;
  const button = document.querySelector(".candidate-write");
  const reviewCheck = button.closest(".candidate-actions").querySelector(".candidate-confirm input");
  reviewCheck.checked = true;
  reviewCheck.dispatchEvent({ type: "change" });
  button.click();
  document.getElementById("manual-quantity").value = "9.25";
  document.getElementById("manual-price").value = "4.5";
  document.getElementById("manual-quantity").dispatchEvent({ type: "input" });
  document.getElementById("manual-price").dispatchEvent({ type: "input" });
  document.getElementById("confirm-form").dispatchEvent({ type: "submit", preventDefault() {} });
  assert.equal(dialogField(document, "Note to Spritmonitor")?.querySelector("strong")?.textContent, "The manually reviewed note differs from the automatic proposal.");
  const confirmCheck = document.getElementById("dialog-confirm-check");
  confirmCheck.checked = true;
  confirmCheck.dispatchEvent({ type: "change" });
  document.getElementById("confirm-form").dispatchEvent({ type: "submit", preventDefault() {} });
  await tick();
  await tick();

  const message = document.getElementById("app-message");
  assert.equal(message.textContent, "Entry found in Spritmonitor; some details differ or could not be verified. Check them before continuing. Do not submit again.");
  assert.equal(message.dataset.kind, "info", "a verified existing entry is not shown as a failure");
  assert.equal(message.querySelector("img"), null, "diagnostic content is not rendered as markup");
  assert.doesNotMatch(message.textContent, /note|position|mismatched_fields/i, "diagnostic field names are not exposed");
  assert.equal(mock.requests.filter(({ url, method }) => url === "/api/v1/write" && method === "POST").length, 1);
  assert.equal(mock.requests.filter(({ url, method }) => url === "/api/v1/preview" && method === "GET").length, 2, "the preview refreshes after the result");
  const savedCard = document.querySelector(".candidate-card");
  assert.equal(savedCard.querySelector(".candidate-write"), null);
  assert.match(savedCard.querySelector(".candidate-badge")?.textContent || "", /Found earlier · differs or unverified/);
  assert.equal(savedCard.querySelector(".candidate-saved-note")?.textContent, "Entry was found during the earlier attempt; some details differed or could not be verified. Check its current state in Spritmonitor. Do not resubmit.");
  assert.equal(savedCard.querySelector(".proposed-note__label")?.textContent, "Current proposal, not stored entry");
  assert.match(savedCard.querySelector(".proposed-note__copy")?.textContent || "", /Check the current note in Spritmonitor/);
  assert.equal(savedCard.querySelector(".proposed-note__text")?.textContent, "The manually reviewed note differs from the automatic proposal.");

  document.getElementById("confirm-form").dispatchEvent({ type: "submit", preventDefault() {} });
  await tick();
  assert.equal(mock.requests.filter(({ url, method }) => url === "/api/v1/write" && method === "POST").length, 1, "no retry or second manual write is sent");
  assert.ok(mock.requests.every(({ url }) => url.startsWith("/api/v1/")), "all calls remain mocked API calls");
});

test("a fresh preview with durable saved_unverified_details stays historical and write-locked", async () => {
  const saved = candidate("durable-saved-unverified", {
    proposed_note: "Sensitive note stays out of the status message.",
    write_status: { status: "saved_unverified_details" },
  });
  const mock = loadMockedApp([saved]);
  await tick();
  await tick();
  mock.document.getElementById("refresh-reconciliation").click();
  await tick();
  await tick();

  const card = mock.document.querySelector(".candidate-card");
  assert.match(card.querySelector(".candidate-badge")?.textContent || "", /Found earlier · unverified/);
  assert.equal(card.querySelector(".candidate-write"), null, "durable status disables the write action after reload");
  assert.equal(card.querySelector(".candidate-saved-note")?.textContent, "Entry was found during the earlier attempt; some additional fields could not be verified. Check its current state in Spritmonitor. Do not resubmit.");
  assert.equal(card.querySelector(".proposed-note__label")?.textContent, "Current proposal, not stored entry");
  assert.equal(card.querySelector(".proposed-note__copy")?.textContent, "Current proposal only. Check the current note in Spritmonitor.");
  assert.match(card.querySelector(".proposed-note__text")?.textContent || "", /Sensitive note stays out/);
  assert.ok(mock.requests.some(({ url, method }) => url === "/api/v1/reconciliation" && method === "GET"), "empty mocked readback does not override durable history");
  assert.ok(mock.requests.every(({ url, method }) => url.startsWith("/api/v1/") && method === "GET"), "a fresh preview must not submit another write");
  assert.doesNotMatch(card.querySelector(".candidate-saved-note")?.textContent || "", /exists now|Entry found in Spritmonitor/i);
});

test("a fresh preview with durable saved_with_mismatched_details stays historical and write-locked", async () => {
  const saved = candidate("durable-saved-mismatch", {
    write_status: { status: "saved_with_mismatched_details" },
  }, true);
  const mock = loadMockedApp([saved]);
  await tick();
  await tick();
  mock.document.getElementById("refresh-reconciliation").click();
  await tick();
  await tick();

  const card = mock.document.querySelector(".candidate-card");
  assert.match(card.querySelector(".candidate-badge")?.textContent || "", /Found earlier · differs or unverified/);
  assert.equal(card.querySelector(".candidate-write"), null, "durable mismatch status disables a manual write after reload");
  assert.equal(card.querySelector(".candidate-saved-note")?.textContent, "Entry was found during the earlier attempt; some details differed or could not be verified. Check its current state in Spritmonitor. Do not resubmit.");
  assert.equal(card.querySelector(".proposed-note__label")?.textContent, "Current proposal, not stored entry");
  assert.match(card.querySelector(".proposed-note__copy")?.textContent || "", /Check the current note in Spritmonitor/);
  assert.ok(mock.requests.some(({ url, method }) => url === "/api/v1/reconciliation" && method === "GET"), "empty mocked readback does not override durable history");
  assert.ok(mock.requests.every(({ url, method }) => url.startsWith("/api/v1/") && method === "GET"), "a fresh preview must not submit a write");
});

test("durable write outcomes stay distinct and never imply a current stored state", async () => {
  const outcomes = [
    {
      status: "succeeded",
      badge: "Earlier attempt · success",
      note: "Earlier attempt reported success. Check its current state in Spritmonitor. Do not resubmit.",
      found: false,
    },
    {
      status: "saved_unverified_details",
      badge: "Found earlier · unverified",
      note: "Entry was found during the earlier attempt; some additional fields could not be verified. Check its current state in Spritmonitor. Do not resubmit.",
      found: true,
    },
    {
      status: "saved_with_mismatched_details",
      badge: "Found earlier · differs or unverified",
      note: "Entry was found during the earlier attempt; some details differed or could not be verified. Check its current state in Spritmonitor. Do not resubmit.",
      found: true,
    },
    { status: "unknown", badge: "Write status unknown", note: "Write status remains unknown. Check Spritmonitor's current state before trying again. Do not resubmit.", found: false },
    { status: "rejected", badge: "Write rejected", note: "The earlier write was rejected. Check Spritmonitor's current state before trying again. Do not resubmit.", found: false },
    { status: "pending", badge: "Write pending", note: "The earlier write is pending. Check Spritmonitor's current state before trying again. Do not resubmit.", found: false },
  ];

  for (const outcome of outcomes) {
    const candidateId = `durable-${outcome.status}`;
    const mock = loadMockedApp([candidate(candidateId, {
      proposed_note: "Current TeslaMate preview note, not readback.",
      write_status: {
        status: outcome.status,
        ...(outcome.status === "saved_with_mismatched_details" ? {
          diagnostic: { mismatched_fields: ["<img src=x onerror=alert(1)>"], unverified_fields: ["charging_power"] },
        } : {}),
      },
    })]);
    await tick();
    await tick();
    mock.document.getElementById("refresh-reconciliation").click();
    await tick();
    await tick();

    const card = mock.document.querySelector(".candidate-card");
    assert.equal(card.querySelector(".candidate-badge")?.textContent, outcome.badge);
    assert.equal(card.querySelector(".candidate-saved-note")?.textContent, outcome.note);
    assert.equal(card.querySelector(".candidate-write"), null, `${outcome.status} must not offer another write`);
    assert.equal(card.querySelector(".proposed-note__label")?.textContent, "Current proposal, not stored entry");
    assert.equal(card.querySelector(".proposed-note__text")?.textContent, "Current TeslaMate preview note, not readback.");
    assert.equal(card.querySelector(".proposed-note__copy")?.textContent, outcome.found
      ? "Current proposal only. Check the current note in Spritmonitor."
      : "This is preview text only. Check Spritmonitor before trying again.");
    assert.ok(mock.requests.some(({ url, method }) => url === "/api/v1/reconciliation" && method === "GET"), "empty mocked readback does not override the write outcome");
    assert.equal(card.querySelector("img"), null, "durable diagnostics are not interpreted as markup");
    assert.doesNotMatch(card.querySelector(".candidate-saved-note")?.textContent || "", /charging_power|mismatched_fields/i);
    assert.ok(mock.requests.every(({ url, method }) => url.startsWith("/api/v1/") && method === "GET"), "historical statuses only load read endpoints");
  }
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
    assert.match(summary.querySelector(".write-details__method")?.textContent || "", /SOC100/);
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
    assert.match(summary.querySelector(".write-details__method")?.textContent || "", /SOC100/);
    document.getElementById("confirm-dialog").close();
  }

  assert.ok(requests.every(({ url }) => url.startsWith("/api/v1/")), "all traffic must stay within the API mock; no live network is used");
  assert.ok(requests.every(({ method }) => method === "GET"), "confirmation previews must not write to an endpoint");
});

test("observed peak power shows highest-sample values and reasons without adding write fields", async () => {
  const cases = [
    { id: "valid", charging_power_kw: 7.123456789, charging_power_reason: "Highest valid TeslaMate sample.", expected: "7.123456789 kW" },
    { id: "zero", charging_power_kw: 0, charging_power_reason: "No positive sample was available.", expected: "Not sent" },
    { id: "missing", charging_power_kw: null, charging_power_reason: "Observed peak is unavailable.", expected: "Not sent" },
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
    .find((item) => item.querySelector("dt")?.textContent === "Peak power (observed)")
    ?.querySelector("dd")?.textContent;
  const confirmationPowerValue = (container) => container.querySelectorAll(".dialog-summary-item")
    .find((item) => item.firstElementChild?.textContent === "Peak power (observed)")
    ?.querySelector("strong")?.textContent;

  for (const { id, expected, charging_power_reason: reason } of cases) {
    for (const prefix of ["regular", "manual"]) {
      const card = cards.find((item) => item.querySelector(".candidate-write")?.dataset.candidateId === `power-${prefix}-${id}`);
      assert.ok(card, `card for ${prefix}-${id} should be rendered`);
      const panel = card.querySelector(".session-signals");
      assert.equal(powerValue(panel), expected);
      assert.match(card.querySelector(".session-signals__note")?.textContent || "", /highest valid TeslaMate sample/i);
      assert.match(card.querySelector(".session-signals__note")?.textContent || "", /not necessarily the charger's nominal output/i);
      assert.ok(card.querySelector(".session-signal-reason")?.textContent.includes(reason));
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
    assert.ok(dialogDetails(document).querySelector(".session-signal-reason")?.textContent.includes(reason));
    assert.match(dialogDetails(document).querySelector(".write-details__method")?.textContent || "", /highest valid TeslaMate sample/i);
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
    assert.ok(dialogDetails(document).querySelector(".session-signal-reason")?.textContent.includes(reason));

    document.getElementById("manual-quantity").value = "9.25";
    document.getElementById("manual-price").value = "4.5";
    document.getElementById("manual-quantity").dispatchEvent({ type: "input" });
    document.getElementById("manual-price").dispatchEvent({ type: "input" });
    document.getElementById("confirm-form").dispatchEvent({ type: "submit", preventDefault() {} });
    summary = document.getElementById("dialog-summary");
    assert.equal(confirmationPowerValue(summary), expected);
    assert.ok(dialogDetails(document).querySelector(".session-signal-reason")?.textContent.includes(reason));
    assert.match(dialogDetails(document).querySelector(".write-details__method")?.textContent || "", /highest valid TeslaMate sample/i);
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
      || container.querySelector(".write-details__method");
    assert.ok(warning);
    if (manualReview) {
      assert.match(warning.textContent, /Manual totals are entered by you/);
      assert.match(warning.textContent, /No measurement source is sent/);
      assert.doesNotMatch(warning.textContent, /TeslaMate's energy used/);
    } else {
      assert.match(warning.textContent, /TeslaMate energy may include charging losses/);
      assert.match(warning.textContent, /Vehicle source excludes them/);
    }
  };

  for (const { id, expected } of cases) {
    for (const prefix of ["regular", "manual"]) {
      const card = cards.find((item) => item.querySelector(".candidate-write")?.dataset.candidateId === `measurement-${prefix}-${id}`);
      assert.ok(card, `card for ${prefix}-${id} should be rendered`);
      const manualReview = prefix === "manual";
      assert.equal(card.querySelector(".measurement-source__value")?.textContent, manualReview ? "Not set · not sent" : expected);
      assertWarning(card.querySelector(".measurement-source"), manualReview);
      if (!manualReview && id === "configured") {
        assert.match(card.querySelector(".candidate-source-note")?.textContent || "", /TeslaMate energy may include charging losses/i);
      } else {
        assert.equal(card.querySelector(".candidate-source-note"), null, "no visible source warning when no Vehicle source is sent");
      }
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
    if (id === "configured") {
      assert.match(document.getElementById("dialog-risk").textContent, /TeslaMate energy may include charging losses/i);
      assert.match(document.getElementById("dialog-risk").textContent, /Vehicle source excludes them/i);
    } else {
      assert.doesNotMatch(document.getElementById("dialog-risk").textContent, /Vehicle source excludes them/i);
    }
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
    const value = container.querySelector(".proposed-note__text")
      || container.querySelector(".write-detail-item--note strong");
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
    if (location) {
      assert.equal(location.querySelector(".location-preview__value")?.textContent, expected);
      assert.equal(location.querySelector("img"), null, "location markup must remain plain text");
      assert.ok(location.querySelector(".location-preview__reason")?.textContent.includes(reason));
      if (expected === "Not set · not sent") {
        assert.match(location.querySelector(".location-preview__warning")?.textContent || "", /No location value will be sent/);
      } else {
        assert.match(location.querySelector(".location-preview__warning")?.textContent || "", /Sent only when server location sharing is enabled/);
      }
      assert.match(location.querySelector(".location-preview__warning-detail")?.textContent || "", /geofence name/);
      assert.match(location.querySelector(".location-preview__copy")?.textContent || "", /location sharing is enabled/i);
    } else {
      assert.equal(dialogField(container.ownerDocument || document, "Charge location (if enabled)")?.querySelector("strong")?.textContent, expected);
      assert.equal(dialogField(container.ownerDocument || document, "Location context · review only")?.querySelector("strong")?.textContent, reason);
      if (expected !== "Not set · not sent") {
        assert.match(container.ownerDocument?.getElementById("dialog-risk")?.textContent || "", /Location may be public if server sharing is enabled/);
      }
    }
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
    assert.ok(container.querySelector(".gps-position__reason")?.textContent.includes(reason));
    const hasContext = typeof context === "string" && Boolean(context.trim());
    if (hasContext) {
      assert.equal(gps.querySelector(".gps-position__context span")?.textContent, context);
      assert.equal(gps.querySelector(".gps-position__context img"), null, "context markup must remain plain text");
      assert.match(gps.querySelector(".gps-position__context-disclosure")?.textContent || "", /GPS is sent only with your consent/);
    } else {
      assert.equal(gps.querySelector(".gps-position__context"), null);
    }
    assert.match(gps.querySelector(".gps-position__warning")?.textContent || "", /coordinates can identify a private place/i);
    assert.match(gps.querySelector(".gps-position__warning")?.textContent || "", /may be public/i);
    assert.match(container.querySelector(".gps-position__warning-detail")?.textContent || "", /exact location-name exclusion does not match/i);
    assert.match(container.querySelector(".gps-position__warning-detail")?.textContent || "", /unknown or changed names can expose sensitive coordinates/i);
    if (!hasContext && expected !== "Not set · not sent") {
      assert.match(container.querySelector(".gps-position__copy")?.textContent || "", /GPS sharing is unavailable without a location context/i);
    } else {
      assert.match(container.querySelector(".gps-position__copy")?.textContent || "", /GPS is sent only when configured and explicitly confirmed/i);
    }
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
    const locationValue = container.querySelector(".location-preview__value")
      || dialogField(container.ownerDocument || document, "Charge location (if enabled)")?.querySelector("strong");
    assert.equal(locationValue?.textContent, "Not set · not sent");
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
  assert.equal(direct.requests.some((request) => request.url === "/api/v1/reconciliation"), false, "comparison is not fetched until requested");
  direct.document.getElementById("refresh-reconciliation").click();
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
  assert.equal(proxy.requests.some((request) => request.url === "/api/v1/reconciliation"), false, "proxy mode also waits for an explicit comparison request");
  proxy.document.getElementById("refresh-reconciliation").click();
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
  assert.match(normal.document.querySelector(".gps-position__warning")?.textContent || "", /coordinates can identify a private place/i);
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
  assert.match(app, /appendDialogFieldDetails/);
  assert.match(app, /candidate-details/);
  assert.match(app, /Peak power \(observed\)/);
  assert.match(app, /Observed peak charging power/);
});

test("empty preview warnings leave no empty alert region", async () => {
  const mock = loadMockedApp([candidate("no-warnings")]);
  await tick();
  await tick();
  const alerts = mock.document.getElementById("preview-alerts");
  assert.equal(alerts.hidden, true);
  assert.equal(alerts.children.length, 0);
  assert.equal(alerts.querySelector(".preview-warning-summary"), null);
  assert.ok(mock.requests.every(({ method }) => method === "GET"), "empty warning rendering sends no writes");
});

test("mixed preview warnings use one concise summary and preserve original technical text", async () => {
  const costsUnavailable = "Some price/currency are omitted by this source.";
  const historyWarning = "An existing Spritmonitor record has an unknown id, date, or odometer.";
  const futureWarning = "Future check: <img src=x onerror=alert(1)>";
  const boundaryReason = "Latest existing entry is a boundary: same-date/same-odometer charges require manual review.";
  const mock = loadMockedApp([candidate("warning-mix")], {
    previewWarnings: [costsUnavailable, costsUnavailable, historyWarning, futureWarning, "Another future warning."],
    previewBoundary: { reason: boundaryReason },
  });
  await tick();
  await tick();

  const alerts = mock.document.getElementById("preview-alerts");
  const summary = alerts.querySelector(".preview-warning-summary");
  assert.ok(summary);
  assert.equal(alerts.querySelectorAll(".notice").length, 0, "warnings are no longer rendered as separate tall boxes");
  assert.equal(summary.querySelector(".preview-warning-summary__title")?.textContent, "6 warnings");
  assert.equal(summary.getAttribute("aria-label"), "Preview warnings");
  const actions = summary.querySelectorAll(".preview-warning-summary__actions li").map((item) => item.textContent);
  assert.ok(actions.some((action) => /Costs and currency are unavailable/.test(action)));
  assert.ok(actions.some((action) => /Writing is blocked until the Spritmonitor history is checked/.test(action)));
  assert.ok(actions.some((action) => /Review same-date or same-odometer/.test(action)));
  assert.equal(actions.filter((action) => /Review this note/.test(action)).length, 1, "unknown actions are combined without claiming they are safe");

  const details = summary.querySelector("details");
  assert.equal(details.open, false, "technical details start collapsed");
  assert.match(details.querySelector("summary")?.textContent || "", /Technical background · 6 messages/);
  const technicalText = details.textContent;
  [costsUnavailable, historyWarning, futureWarning, "Another future warning.", boundaryReason]
    .forEach((original) => assert.ok(technicalText.includes(original), `source wording remains available: ${original}`));
  assert.match(technicalText, /Repeated 2 times/);
  assert.equal(details.querySelector("img"), null, "dynamic warning text is inserted as text, not HTML");
  assert.ok(mock.requests.every(({ method }) => method === "GET"), "warning rendering sends no writes");
});

test("warning content updates dynamically and keeps disclosure keyboard-accessible", async () => {
  const mock = loadMockedApp([candidate("dynamic-warning")], {
    previewWarnings: ["Initial note."],
  });
  await tick();
  await tick();

  const replacement = "Server-provided note <script>alert('x')</script>";
  mock.setPreviewPayload({ items: [], warnings: [replacement], boundary: { reason: "Updated boundary <svg/onload=alert(1)>" } });
  mock.document.getElementById("refresh-preview").click();
  await tick();
  await tick();

  const summary = mock.document.querySelector(".preview-warning-summary");
  assert.equal(summary.querySelector(".preview-warning-summary__title")?.textContent, "2 warnings");
  const details = summary.querySelector("details");
  const disclosure = details.querySelector("summary");
  assert.equal(details.tagName, "DETAILS");
  assert.equal(disclosure.tagName, "SUMMARY");
  assert.match(details.textContent, /Server-provided note <script>alert\('x'\)<\/script>/);
  assert.match(details.textContent, /Updated boundary <svg\/onload=alert\(1\)>/);
  assert.equal(summary.querySelector("script"), null);
  assert.equal(summary.querySelector("svg"), null);
  const html = fs.readFileSync(path.join(__dirname, "index.html"), "utf8");
  assert.match(html, /id="preview-alerts"[^>]*aria-live="polite"/);
  assert.ok(mock.requests.every(({ url, method }) => url.startsWith("/api/v1/") && method === "GET"));
});

test("an unknown source cost stays explicit through manual review and the final confirmation", async () => {
  const unknown = candidate("manual-unknown-cost", {
    cost_status: "missing",
    price: null,
    price_exact: null,
    price_currency: null,
    price_currency_verified: false,
    cost_note: "The source did not provide a total or currency.",
  }, true);
  const mock = loadMockedApp([unknown]);
  await tick();
  await tick();

  const card = mock.document.querySelector(".candidate-card");
  assert.match(card.querySelector(".candidate-cost")?.textContent || "", /No proposed total/);
  assert.match(card.querySelector(".candidate-cost")?.textContent || "", /source did not provide/i);
  const button = card.querySelector(".candidate-write");
  const review = button.closest(".candidate-actions").querySelector(".candidate-confirm input");
  review.checked = true;
  review.dispatchEvent({ type: "change" });
  button.click();
  assert.match(mock.document.getElementById("dialog-risk").textContent, /unknown source cost is not €0/i);

  mock.document.getElementById("manual-quantity").value = "9.25";
  mock.document.getElementById("manual-price").value = "0";
  mock.document.getElementById("manual-quantity").dispatchEvent({ type: "input" });
  mock.document.getElementById("manual-price").dispatchEvent({ type: "input" });
  mock.document.getElementById("confirm-form").dispatchEvent({ type: "submit", preventDefault() {} });
  assert.equal(dialogField(mock.document, "Total cost")?.querySelector("strong")?.textContent, "0");
  assert.match(mock.document.getElementById("dialog-risk").textContent, /unknown source cost is not €0/i);
  assert.equal(mock.document.getElementById("dialog-confirm-check").checked, false);
  assert.ok(mock.requests.every(({ method }) => method === "GET"), "manual total review does not write until explicitly confirmed");
});

test("large previews and comparisons render in accessible batches without losing totals or ordering", async () => {
  const count = 500;
  const preview = Array.from({ length: count }, (_, index) => candidate(`batch-${String(index + 1).padStart(3, "0")}`));
  const comparison = Array.from({ length: count }, (_, index) => ({
    status: index === 0 ? "matched" : index < 3 ? "ambiguous" : "unmatched",
    spritmonitor: { id: index + 1, date: `2026-12-${String((index % 28) + 1).padStart(2, "0")}`, odometer: index, quantity: 10, cost: 5, currencyid: 1, attributes: [] },
    teslamate: index < 3 ? { date: "2026-12-01", odometer_km: 10, quantity_kwh: 9, price: 5, price_currency: "EUR", charge_ids: [index + 1] } : null,
    differences: index === 0
      ? [{ field: "quantity", existing: "10", source: "9", interpretation: "difference exceeds the explicit 0.05 kWh comparison tolerance; TeslaMate energy is an estimate" }]
      : index === 1
        ? [
          { field: "attributes", existing: [], source: null, interpretation: "not compared: tire/trailer attribution is not reliably known for this historical interval" },
          { field: "cost", existing: null, source: null, interpretation: "comparison status unknown" },
        ]
        : index === 2
          ? [{ field: "cost", existing: "5", source: "4", interpretation: "difference exceeds the explicit 0.01 currency-unit comparison tolerance" }]
          : [],
    reasons: [],
  }));
  const mock = loadMockedApp(preview, { reconciliationItems: comparison });
  await tick();
  await tick();

  const document = mock.document;
  assert.equal(document.querySelectorAll(".candidate-card").length, 25, "only the first page creates candidate cards");
  assert.equal(document.querySelector(".summary-item--eligible .summary-item__num")?.textContent, "500", "summary counts every candidate");
  assert.equal(document.getElementById("new-session-count").textContent, "500", "the New sessions tab keeps the full preview count");
  assert.match(document.getElementById("candidate-pagination").textContent, /Showing 25 of 500 sessions/);
  assert.equal(mock.requests.some(({ url }) => url === "/api/v1/reconciliation"), false, "comparison is not fetched on startup");
  const newTab = document.getElementById("new-sessions-tab");
  const existingTab = document.getElementById("existing-entries-tab");

  let more = document.querySelector("#candidate-pagination .pagination-button");
  assert.ok(more);
  more.click();
  assert.equal(document.querySelectorAll(".candidate-card").length, 50);
  while ((more = document.querySelector("#candidate-pagination .pagination-button"))) more.click();
  assert.equal(document.querySelectorAll(".candidate-card").length, 500);
  assert.match(document.getElementById("candidate-pagination").textContent, /Showing 500 of 500 sessions/);
  const candidateIds = document.querySelectorAll(".candidate-write").map((button) => button.dataset.candidateId);
  assert.deepEqual(candidateIds, preview.map((item) => item.candidate_id), "candidate ordering remains stable across batches");

  const loadComparison = document.getElementById("refresh-reconciliation");
  assert.match(loadComparison.getAttribute("aria-label"), /Load Spritmonitor comparison/);
  let prevented = false;
  newTab.dispatchEvent({ type: "keydown", key: "End", preventDefault() { prevented = true; } });
  assert.equal(prevented, true, "End moves keyboard focus to the last tab");
  assert.equal(document.activeElement, existingTab, "keyboard tab focus follows the roving tab stop");
  assert.equal(existingTab.getAttribute("aria-selected"), "true");
  assert.equal(existingTab.getAttribute("tabindex"), "0");
  assert.equal(document.getElementById("comparison").hidden, false);
  assert.equal(document.getElementById("preview").hidden, true);
  await tick();
  await tick();
  assert.equal(mock.requests.filter(({ url }) => url === "/api/v1/reconciliation").length, 1, "opening Existing entries loads the comparison once");
  assert.equal(document.getElementById("existing-entry-count").textContent, "500");
  assert.equal(document.getElementById("possible-difference-count").textContent, "2", "only explicit comparison differences are included");
  assert.equal(document.querySelectorAll(".reconciliation-record").length, 2, "the default filter shows possible differences only");
  assert.match(document.getElementById("reconciliation-status").textContent, /500 records returned · 2 with possible differences/);
  assert.match(document.getElementById("reconciliation-content").textContent, /difference exceeds the explicit 0\.05 kWh/);
  assert.equal(document.getElementById("reconciliation-content").querySelector(".reconciliation-record").querySelector(".candidate-write"), null, "existing records have no write action");
  assert.match(document.querySelector(".list-pagination").textContent, /Showing 2 of 2 entries with possible differences/);
  assert.equal(document.querySelector(".list-pagination .pagination-button"), null);

  const allEntries = document.getElementById("filter-all-entries");
  allEntries.click();
  assert.equal(allEntries.getAttribute("aria-pressed"), "true");
  assert.equal(document.getElementById("filter-possible-differences").getAttribute("aria-pressed"), "false");
  assert.equal(document.querySelectorAll(".reconciliation-record").length, 25, "All entries keeps ambiguous and unmatched records in the paginated list");
  assert.match(document.querySelector(".list-pagination").textContent, /Showing 25 of 500 entries/);
  assert.match(document.getElementById("reconciliation-content").textContent, /Uncertain match/);
  assert.match(document.getElementById("reconciliation-content").textContent, /No possible match identified/);
  assert.equal(mock.requests.filter(({ url }) => url === "/api/v1/reconciliation").length, 1, "filter changes are local and do not refetch");
  let comparisonMore = document.querySelector(".list-pagination .pagination-button");
  assert.ok(comparisonMore);
  comparisonMore.click();
  while ((comparisonMore = document.querySelector(".list-pagination .pagination-button"))) comparisonMore.click();
  assert.equal(document.querySelectorAll(".reconciliation-record").length, 500);
  assert.match(document.querySelector(".list-pagination").textContent, /Showing 500 of 500 entries/);
  assert.equal(document.querySelectorAll(".reconciliation-record__index")[0].textContent, "EXISTING RECORD · 1");
  assert.equal(document.querySelectorAll(".reconciliation-record__index").at(-1).textContent, "EXISTING RECORD · 500");
  let arrowPrevented = false;
  existingTab.dispatchEvent({ type: "keydown", key: "ArrowLeft", preventDefault() { arrowPrevented = true; } });
  assert.equal(arrowPrevented, true, "left arrow navigates the tab pattern");
  assert.equal(document.activeElement, newTab);
  assert.equal(newTab.getAttribute("aria-selected"), "true");
  assert.equal(document.getElementById("preview").hidden, false);
  assert.equal(document.getElementById("comparison").hidden, true);
  assert.equal(mock.requests.filter(({ url }) => url === "/api/v1/reconciliation").length, 1, "switching away and back does not auto-refresh existing results");

  loadComparison.click();
  await tick();
  await tick();
  assert.equal(mock.requests.filter(({ url }) => url === "/api/v1/reconciliation").length, 2, "the existing-entry refresh remains available");
  const html = fs.readFileSync(path.join(__dirname, "index.html"), "utf8");
  assert.match(html, /id="new-sessions-tab"[^>]*role="tab"[^>]*aria-selected="true"/);
  assert.match(html, /id="existing-entries-tab"[^>]*role="tab"[^>]*aria-selected="false"/);
  assert.match(html, /id="preview"[^>]*role="tabpanel"/);
  assert.match(html, /id="comparison"[^>]*role="tabpanel"[^>]*hidden/);
  assert.match(html, /Possible differences/);
  assert.match(html, /All entries/);
   assert.match(html, /Comparison is read-only by default/);
  assert.ok(mock.requests.every(({ url, method }) => url.startsWith("/api/v1/") && method === "GET"), "all preview and comparison calls are mocked reads; no write occurs");
});

test("refreshing a preview closes confirmation and an old candidate cannot reopen it", async () => {
  const mock = loadMockedApp([candidate("stale-normal")]);
  await tick();
  await tick();
  const oldButton = mock.document.querySelector(".candidate-write");
  const check = oldButton.closest(".candidate-actions").querySelector(".candidate-confirm input");
  check.checked = true;
  check.dispatchEvent({ type: "change" });
  oldButton.click();
  assert.equal(mock.document.getElementById("confirm-dialog").open, true);

  mock.setPreviewItems([]);
  mock.document.getElementById("refresh-preview").click();
  assert.equal(mock.document.getElementById("confirm-dialog").open, false, "refresh invalidates any selected write confirmation immediately");
  await tick();
  await tick();
  oldButton.click();
  assert.equal(mock.document.getElementById("confirm-dialog").open, false, "detached stale candidate cannot open a confirmation");
  assert.match(mock.document.getElementById("app-message").textContent, /out of date/i);
  assert.ok(mock.requests.every(({ url, method }) => url.startsWith("/api/v1/") && method === "GET"), "refresh and stale-card checks send no write");
});

function existingPriceRecord(id = 441, cost = "18.40") {
  return {
    status: "matched",
    spritmonitor: { id, date: "2026-11-03", odometer: 45001, quantity: 23.5, cost, currencyid: 1, attributes: [] },
    teslamate: { date: "2026-11-03", odometer_km: 45001, quantity_kwh: 23.1, price: 19.95, price_currency: "EUR", charge_ids: [7001] },
    differences: [{ field: "cost", existing: cost, source: "19.95", interpretation: "Possible difference; not an update recommendation." }],
    reasons: [],
  };
}

async function openPriceCorrection(mock) {
  const { document } = mock;
  assert.equal(document.getElementById("price-update-workspace").hidden, true, "the existing-entry tab starts read-only");
  assert.equal(document.getElementById("price-update-price").value, "", "no suggested amount is prefilled");
  document.getElementById("existing-entries-tab").click();
  await tick();
  await tick();
  assert.equal(mock.requests.filter(({ url }) => url === "/api/v1/reconciliation").length, 1);
  document.getElementById("begin-price-update").click();
  assert.equal(document.getElementById("price-update-workspace").hidden, false, "a user action opens the optional correction controls");
  const select = document.getElementById("price-update-record");
  assert.equal(select.disabled, false);
  assert.match(select.textContent, /ID 441/);
  assert.doesNotMatch(select.textContent, /45001 km/, "reconciliation odometer unit is not inferred");
  assert.equal(select.value, "", "the target is never inferred or selected automatically");
  select.value = "441";
  select.dispatchEvent({ type: "change" });
  document.getElementById("price-update-price").value = "19.95";
  document.getElementById("price-update-price").dispatchEvent({ type: "input" });
}

async function requestPricePreview(document) {
  document.getElementById("price-update-form").dispatchEvent({ type: "submit", preventDefault() {} });
  await tick();
  await tick();
}

test("existing price correction previews one exact ID, cancels safely, then requires explicit risk acknowledgement", async () => {
  const mock = loadMockedApp([], { reconciliationItems: [existingPriceRecord()] });
  const { document, requests } = mock;
  await openPriceCorrection(mock);

  await requestPricePreview(document);
  const previewRequests = requests.filter(({ url, method }) => url === "/api/v1/updates/preview" && method === "POST");
  assert.equal(previewRequests.length, 1);
  assert.deepEqual(JSON.parse(previewRequests[0].body), { fueling_id: 441, price: "19.95" });
  assert.equal(document.getElementById("price-update-review").hidden, false);
  assert.match(document.getElementById("price-update-record-summary").textContent, /441/);
  assert.match(document.getElementById("price-update-record-summary").textContent, /18\.40/);
  assert.match(document.getElementById("price-update-record-summary").textContent, /19\.95/);
  assert.match(document.getElementById("price-update-record-summary").textContent, /Currency ID/);
  assert.doesNotMatch(document.getElementById("price-update-record-summary").textContent, /45001 km/);
  assert.match(document.getElementById("price-update-target-summary").textContent, /Vehicle ID88/);
  assert.match(document.getElementById("price-update-target-summary").textContent, /Tank ID7/);
  assert.match(document.getElementById("price-update-target-summary").textContent, /Fueling ID441/);
  assert.match(document.getElementById("price-update-target-summary").textContent, /https:\/\/api\.spritmonitor\.example\/v1/);
  assert.doesNotMatch(document.getElementById("price-update-target-summary").textContent, /token/i);
  assert.match(document.getElementById("price-update-backup-summary").textContent, /spritmonitor-vehicle-88-20261211T103000Z-test/);
  assert.match(document.getElementById("price-update-backup-summary").textContent, /a{64}/);
  assert.match(document.getElementById("price-update-query-parameters").textContent, /price19\.95/);
  assert.match(document.getElementById("price-update-query-parameters").textContent, /pricetype0/);
  assert.match(document.getElementById("price-update-before-after").textContent, /Stored price.*18\.40.*Corrected price.*19\.95/);
  assert.match(document.getElementById("price-update-risks").textContent, /Existing fields may not be preserved/);
  assert.match(document.getElementById("price-update-risks").textContent, /<img src=x onerror=alert\(1\)>/);
  assert.equal(document.getElementById("price-update-risks").querySelector("img"), null, "server risks remain plain text");
  assert.equal(document.getElementById("price-update-backup-time").textContent, "2026-12-11T10:30:00+00:00");
  assert.match(document.getElementById("price-update-server-warning").textContent, /Pause external edits/);
  assert.match(document.getElementById("price-update-status").textContent, /No change has been made/);
  assert.equal(document.getElementById("confirm-price-update").disabled, true, "acknowledgement starts unchecked");
  assert.equal(document.getElementById("price-update-risk-ack").disabled, true, "the full field comparison must be opened before acknowledgement");

  document.getElementById("cancel-price-update").click();
  assert.equal(document.getElementById("price-update-review").hidden, true);
  assert.match(document.getElementById("price-update-status").textContent, /Preview cancelled/);
  assert.equal(requests.filter(({ url, method }) => url === "/api/v1/updates/confirm" && method === "POST").length, 0);

  await requestPricePreview(document);
  const confirmButton = document.getElementById("confirm-price-update");
  document.getElementById("price-update-raw-details").open = true;
  document.getElementById("price-update-raw-details").dispatchEvent({ type: "toggle" });
  assert.equal(document.getElementById("price-update-risk-ack").disabled, false);
  confirmButton.click();
  await tick();
  assert.equal(requests.filter(({ url, method }) => url === "/api/v1/updates/confirm" && method === "POST").length, 0, "confirm without risk acknowledgement sends nothing");
  assert.equal(confirmButton.disabled, true);

  const refreshed = existingPriceRecord(441, "19.95");
  mock.setReconciliationPayload({ items: [refreshed], warnings: [] });
  const acknowledgement = document.getElementById("price-update-risk-ack");
  acknowledgement.checked = true;
  acknowledgement.dispatchEvent({ type: "change" });
  assert.equal(confirmButton.disabled, false);
  confirmButton.click();
  await tick();
  await tick();

  const confirmRequests = requests.filter(({ url, method }) => url === "/api/v1/updates/confirm" && method === "POST");
  assert.equal(confirmRequests.length, 1);
  assert.deepEqual(JSON.parse(confirmRequests[0].body), {
    plan_id: "price-plan-1",
    fingerprint: "price-fingerprint-1",
    confirm: true,
    risk_ack: true,
  }, "confirm contains only the plan, fingerprint and explicit acknowledgements; never an amount");
  assert.equal(requests.filter(({ url }) => url === "/api/v1/reconciliation").length, 2, "the comparison refreshes after confirmation");
  assert.match(document.getElementById("price-update-record").textContent, /current cost 19\.95/);
  assert.match(document.getElementById("price-update-status").textContent, /comparison refreshed.*check the existing entry.*do not submit/i);
  assert.equal(confirmButton.disabled, true, "the current page is locked after a confirmation attempt");
  confirmButton.click();
  await tick();
  assert.equal(requests.filter(({ url, method }) => url === "/api/v1/updates/confirm" && method === "POST").length, 1, "no retry is possible after confirmation");
  assert.ok(requests.every(({ url }) => url.startsWith("/api/v1/")), "all calls are intercepted by the fake API");
});

test("stale and missing-backup previews are actionable but cannot be confirmed", async () => {
  const stale = loadMockedApp([], {
    reconciliationItems: [existingPriceRecord()],
    pricePreviewError: { status: 409, detail: "Update preview fingerprint is stale." },
  });
  await openPriceCorrection(stale);
  await requestPricePreview(stale.document);
  assert.match(stale.document.getElementById("price-update-status").textContent, /out of date.*reload the comparison/i);
  assert.equal(stale.document.getElementById("price-update-review").hidden, true);
  assert.equal(stale.requests.filter(({ url, method }) => url === "/api/v1/updates/confirm" && method === "POST").length, 0);

  const withoutBackup = loadMockedApp([], {
    reconciliationItems: [existingPriceRecord()],
    pricePreviewPayload: {
      plan_id: "plan-without-backup",
      fingerprint: "fingerprint-without-backup",
      record: { fueling_id: 441, date: "2026-11-03", odometer: 45001, old_price: "18.40", new_price: "19.95", currencyid: 1 },
      before_after: {
        date: "2026-11-03", odometer: 45001, old_price: "18.40", new_price: "19.95", currencyid: 1, fields: {},
      },
      payload: { price: "19.95", pricetype: 0 },
      risks: [{ code: "hidden_fields_not_reconstructible", detail: "Hidden fields may not be preserved." }],
      warning: "Preservation is not guaranteed.",
    },
  });
  await openPriceCorrection(withoutBackup);
  await requestPricePreview(withoutBackup.document);
  assert.match(withoutBackup.document.getElementById("price-update-status").textContent, /did not verify a backup.*do not confirm.*check backup status/i);
  assert.equal(withoutBackup.document.getElementById("price-update-review").hidden, true);
  assert.equal(withoutBackup.requests.filter(({ url, method }) => url === "/api/v1/updates/confirm" && method === "POST").length, 0);
  for (const mock of [stale, withoutBackup]) {
    assert.ok(mock.requests.every(({ url }) => url.startsWith("/api/v1/")), "tests use fake endpoints only");
  }
});

test("missing target or exact query parameters fail closed, while payload may be absent", async () => {
  for (const missingKey of ["target", "query_parameters"]) {
    const response = standardPricePreview();
    delete response[missingKey];
    const mock = loadMockedApp([], { reconciliationItems: [existingPriceRecord()] });
    mock.setPricePreviewPayload(response);
    await openPriceCorrection(mock);
    await requestPricePreview(mock.document);
    assert.equal(mock.document.getElementById("price-update-review").hidden, true, `${missingKey} must prevent preview display`);
    assert.match(mock.document.getElementById("price-update-status").textContent, /missing the destination or exact request values/i);
    mock.document.getElementById("price-update-risk-ack").checked = true;
    mock.document.getElementById("confirm-price-update").dispatchEvent({ type: "click" });
    assert.equal(mock.requests.filter(({ url, method }) => url === "/api/v1/updates/confirm" && method === "POST").length, 0);
    assert.ok(mock.requests.every(({ url }) => url.startsWith("/api/v1/")), "no live calls are made");
  }

  const payloadOptional = standardPricePreview();
  delete payloadOptional.payload;
  const optionalMock = loadMockedApp([], { reconciliationItems: [existingPriceRecord()] });
  optionalMock.setPricePreviewPayload(payloadOptional);
  await openPriceCorrection(optionalMock);
  await requestPricePreview(optionalMock.document);
  assert.equal(optionalMock.document.getElementById("price-update-review").hidden, false, "complete target/query data works without the optional typed payload");
  assert.equal(optionalMock.document.getElementById("price-update-payload-section").hidden, true);
  assert.match(optionalMock.document.getElementById("price-update-query-parameters").textContent, /price19\.95/);
  assert.ok(optionalMock.requests.every(({ url }) => url.startsWith("/api/v1/")), "optional-payload case uses only fake endpoints");
});

test("a stale confirmation locks the update and tells the user to check Spritmonitor without retrying", async () => {
  const mock = loadMockedApp([], {
    reconciliationItems: [existingPriceRecord()],
    priceConfirmError: { status: 409, detail: "The selected plan is stale." },
  });
  const { document, requests } = mock;
  await openPriceCorrection(mock);
  await requestPricePreview(document);
  document.getElementById("price-update-raw-details").open = true;
  document.getElementById("price-update-raw-details").dispatchEvent({ type: "toggle" });
  const acknowledgement = document.getElementById("price-update-risk-ack");
  acknowledgement.checked = true;
  acknowledgement.dispatchEvent({ type: "change" });
  document.getElementById("confirm-price-update").click();
  await tick();
  await tick();

  const status = document.getElementById("price-update-status").textContent;
  assert.match(status, /could not verify whether the price changed/i);
  assert.match(status, /check the existing entry in Spritmonitor/i);
  assert.match(status, /do not retry/i);
  assert.equal(requests.filter(({ url, method }) => url === "/api/v1/updates/confirm" && method === "POST").length, 1);
  assert.equal(requests.filter(({ url }) => url === "/api/v1/reconciliation").length, 2, "comparison refreshes even after a stale confirmation result");
  document.getElementById("confirm-price-update").click();
  await tick();
  assert.equal(requests.filter(({ url, method }) => url === "/api/v1/updates/confirm" && method === "POST").length, 1, "uncertain confirmation outcome is locked against retries");
  assert.ok(requests.every(({ url }) => url.startsWith("/api/v1/")), "no live requests are made");
});

test("succeeded_unverified reports visible-field readback truthfully and never retries the consumed plan", async () => {
  const mock = loadMockedApp([], {
    reconciliationItems: [existingPriceRecord()],
    priceConfirmPayload: { status: "succeeded_unverified", fueling_id: 441, price: "19.95" },
  });
  const { document, requests } = mock;
  await openPriceCorrection(mock);
  await requestPricePreview(document);
  document.getElementById("price-update-raw-details").open = true;
  document.getElementById("price-update-raw-details").dispatchEvent({ type: "toggle" });
  const acknowledgement = document.getElementById("price-update-risk-ack");
  acknowledgement.checked = true;
  acknowledgement.dispatchEvent({ type: "change" });
  mock.setReconciliationPayload({ items: [existingPriceRecord(441, "19.95")], warnings: [] });
  const confirm = document.getElementById("confirm-price-update");
  confirm.click();
  await tick();
  await tick();

  const status = document.getElementById("price-update-status").textContent;
  assert.match(status, /Visible fields matched after the update/i);
  assert.match(status, /hidden or unreturned fields could not be verified/i);
  assert.match(status, /Check Spritmonitor directly/i);
  assert.match(status, /do not retry this consumed update plan/i);
  assert.doesNotMatch(status, /could not verify whether the price changed/i, "this backend status is not presented as an unknown outcome");
  assert.equal(requests.filter(({ url, method }) => url === "/api/v1/updates/confirm" && method === "POST").length, 1);
  confirm.click();
  await tick();
  assert.equal(requests.filter(({ url, method }) => url === "/api/v1/updates/confirm" && method === "POST").length, 1, "the consumed plan cannot be retried");
  assert.ok(requests.every(({ url }) => url.startsWith("/api/v1/")), "test uses only fake API routes");
});

test("full raw review keeps every source field, exact payload value and risk field without truncation", async () => {
  const fields = {};
  const payload = { price: "19.95", pricetype: 0, null_query: null, empty_query: "" };
  const terminalValue = `END-OF-RESPONSE-${"z".repeat(300)}`;
  for (let index = 0; index < 48; index += 1) {
    const key = `source-field-${String(index).padStart(2, "0")}`;
    const value = index === 47 ? terminalValue : `query-value-${index}`;
    fields[key] = { before: `before-${index}`, after: value, selected: index === 0, representable: true };
    payload[key] = value;
  }
  fields.null_source = { before: "old-null", after: null, selected: false, representable: true };
  payload.null_source = null;
  fields.empty_source = { before: "old-empty", after: "", selected: false, representable: true };
  payload.empty_source = "";
  fields.omitted_source = { before: "visible-before", after: null, selected: false, representable: false };
  const queryParameters = Object.keys(payload).sort().map((name) => {
    const value = payload[name];
    const encoded = value === null ? "None" : typeof value === "boolean" ? (value ? "True" : "False") : String(value);
    return { name, value: encoded };
  });

  const largePreview = {
    plan_id: "full-plan",
    fingerprint: "full-fingerprint",
    target: standardPricePreview().target,
    record: { fueling_id: 441, date: "2026-11-03", odometer: 45001, old_price: "18.40", new_price: "19.95", currencyid: 1 },
    before_after: {
      date: "2026-11-03", odometer: 45001, old_price: "18.40", new_price: "19.95", currencyid: 1, fields,
    },
    payload,
    query_parameters: queryParameters,
    risks: [
      {
        code: "backup_omits_visible_fields",
        detail: "The backup omits some current source values.",
        fields: ["null_source", "empty_source", "omitted_source", "source-field-47"],
        extra_context: { note: "No risk metadata is dropped." },
      },
      { code: "pause_external_edits", detail: "Pause outside edits.", fields: ["selected_source"] },
    ],
    backup: {
      bundle: "spritmonitor-vehicle-88-large-fixture",
      created_at_utc: "2026-12-11T10:30:00+00:00",
      manifest_sha256: "b".repeat(64),
      backup_record_fields: ["id", "cost"],
      backup_record_field_count: 2,
      privacy_filtering_detected: false,
      privacy_indicators: [],
      hidden_fields_can_be_verified: false,
    },
    warning: "Price only. Hidden fields may not be reconstructible; pause external edits.",
  };
  const mock = loadMockedApp([], { reconciliationItems: [existingPriceRecord()] });
  mock.setPricePreviewPayload(largePreview);
  await openPriceCorrection(mock);
  await requestPricePreview(mock.document);

  const { document, requests } = mock;
  const sourceTable = document.getElementById("price-update-source-fields").querySelector("table");
  const payloadTable = document.getElementById("price-update-payload-fields").querySelector("table");
  const queryTable = document.getElementById("price-update-query-parameters").querySelector("table");
  assert.equal(sourceTable.querySelectorAll(".price-update__source-row").length, 51, "all 48 fields plus null, empty and omitted values render");
  assert.ok(sourceTable.textContent.includes("source-field-47"));
  assert.ok(sourceTable.textContent.includes(terminalValue), "long last field is not clipped or truncated in the DOM");
  assert.ok(payloadTable.textContent.includes(terminalValue));
  assert.equal(queryTable.querySelectorAll(".price-update__source-row").length, queryParameters.length);
  const findRow = (table, key) => table.querySelectorAll(".price-update__source-row")
    .find((row) => row.firstElementChild?.textContent === key);
  assert.equal(findRow(sourceTable, "null_source").children[2].textContent, "null");
  assert.equal(findRow(sourceTable, "empty_source").children[2].textContent, '""');
  assert.match(findRow(sourceTable, "omitted_source").children[2].textContent, /Omitted from request.*after: null/);
  assert.equal(findRow(payloadTable, "null_query").children[1].textContent, "null");
  assert.equal(findRow(payloadTable, "empty_query").children[1].textContent, '""');
  assert.equal(findRow(payloadTable, "omitted_source"), undefined, "a missing payload key stays distinguishable from null and empty values");
  assert.equal(findRow(queryTable, "null_query").children[1].textContent, "None", "the exact string encoding is shown without reformating");
  assert.equal(findRow(queryTable, "empty_query").children[1].textContent, "");
  assert.match(findRow(queryTable, "empty_query").children[2].textContent, /Empty string.*explicitly sent/);
  assert.equal(findRow(queryTable, "omitted_source"), undefined, "omitted values have no query parameter row");
  const risks = document.getElementById("price-update-risks");
  assert.equal(risks.querySelectorAll(".price-update__risk").length, 2);
  assert.match(risks.textContent, /null_source/);
  assert.match(risks.textContent, /empty_source/);
  assert.match(risks.textContent, /omitted_source/);
  assert.match(risks.textContent, /selected_source/);
  assert.match(risks.textContent, /No risk metadata is dropped/);
  assert.equal(document.getElementById("price-update-risk-ack").disabled, true);

  const details = document.getElementById("price-update-raw-details");
  assert.equal(details.open, false, "the full comparison is offered in a collapsible disclosure");
  details.open = true;
  details.dispatchEvent({ type: "toggle" });
  assert.equal(document.getElementById("price-update-risk-ack").disabled, false, "opening the full comparison enables its acknowledgement");
  assert.equal(requests.filter(({ url, method }) => url === "/api/v1/updates/confirm" && method === "POST").length, 0);
  assert.ok(requests.every(({ url }) => url.startsWith("/api/v1/")), "large response values use only the fake API");
});

test("an incomplete full-field contract never creates a confirmable plan or confirmation POST", async () => {
  const incomplete = {
    plan_id: "incomplete-plan",
    fingerprint: "incomplete-fingerprint",
    target: standardPricePreview().target,
    record: { fueling_id: 441, date: "2026-11-03", odometer: 45001, old_price: "18.40", new_price: "19.95", currencyid: 1 },
    before_after: {
      date: "2026-11-03", odometer: 45001, old_price: "18.40", new_price: "19.95", currencyid: 1,
      fields: { missing_metadata: { before: "before", after: "after", representable: true } },
    },
    payload: { price: "19.95", pricetype: 0 },
    query_parameters: standardPricePreview().query_parameters,
    risks: [{ code: "hidden_fields_not_reconstructible", detail: "Review hidden fields.", fields: ["missing_metadata"] }],
    backup: {
      bundle: "spritmonitor-vehicle-88-incomplete-fixture",
      created_at_utc: "2026-12-11T10:30:00+00:00",
      manifest_sha256: "c".repeat(64),
      backup_record_fields: ["id", "cost"],
      backup_record_field_count: 2,
      privacy_filtering_detected: false,
      privacy_indicators: [],
      hidden_fields_can_be_verified: false,
    },
    warning: "Price only. Hidden fields may not be reconstructible.",
  };
  const mock = loadMockedApp([], { reconciliationItems: [existingPriceRecord()] });
  mock.setPricePreviewPayload(incomplete);
  await openPriceCorrection(mock);
  await requestPricePreview(mock.document);
  const { document, requests } = mock;
  assert.equal(document.getElementById("price-update-review").hidden, true);
  assert.match(document.getElementById("price-update-status").textContent, /preview was incomplete/i);
  document.getElementById("price-update-risk-ack").checked = true;
  document.getElementById("price-update-risk-ack").dispatchEvent({ type: "change" });
  document.getElementById("confirm-price-update").dispatchEvent({ type: "click" });
  await tick();
  assert.equal(requests.filter(({ url, method }) => url === "/api/v1/updates/preview" && method === "POST").length, 1);
  assert.equal(requests.filter(({ url, method }) => url === "/api/v1/updates/confirm" && method === "POST").length, 0, "contract failure never produces a confirmation request");
  assert.ok(requests.every(({ url }) => url.startsWith("/api/v1/")), "no live network is used");
});

test("price correction fields are labelled, responsive, and gated behind an explicit admin action", () => {
  const html = fs.readFileSync(path.join(__dirname, "index.html"), "utf8");
  const css = fs.readFileSync(path.join(__dirname, "styles.css"), "utf8");
  assert.match(html, /id="price-update-workspace"[^>]*hidden/);
  assert.match(html, /id="begin-price-update"[^>]*aria-expanded="false"/);
  assert.match(html, /for="price-update-record"/);
  assert.match(html, /for="price-update-price"/);
  assert.match(html, /id="price-update-risk-ack"/);
  assert.match(html, /id="price-update-raw-details"[^>]*class="price-update__raw"/);
  assert.match(html, /role="region" aria-label="Full server field comparison and exact update request values" tabindex="0"/);
  assert.match(html, /I opened and reviewed the full comparison and risks/);
  assert.match(html, /Existing fields may not be preserved/);
  assert.match(html, /backup does not cover hidden fields/i);
  assert.match(html, /Suspend any other Spritmonitor edits/i);
  assert.match(css, /@media \(max-width: 560px\)[\s\S]*\.price-update__form/);
  assert.match(css, /\.price-update__raw-scroll\s*\{[^}]*overflow:\s*auto/);
  assert.match(css, /\.price-update__table code\s*\{[^}]*overflow-wrap:\s*anywhere/);
  assert.match(css, /\.price-update__actions\s*\{[^}]*flex-direction:\s*column-reverse/);
});
