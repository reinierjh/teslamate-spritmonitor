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

function loadMockedApp(items) {
  const source = fs.readFileSync(path.join(__dirname, "app.js"), "utf8");
  const ids = [...new Set([...source.matchAll(/el\("([^"]+)"\)/g)].map((match) => match[1]))];
  const document = new FakeDocument(ids);
  const requests = [];
  const responses = {
    "/api/v1/ui-config": { proxy_managed_auth: true },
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
      requests.push({ url, method: options.method || "GET", body: options.body });
      assert.equal(Object.hasOwn(responses, url), true, `unexpected API request: ${url}`);
      return { ok: true, status: 200, json: async () => responses[url] };
    },
  };
  vm.runInNewContext(source, context, { filename: "app.js" });
  return { document, requests };
}

function tick() { return new Promise((resolve) => setImmediate(resolve)); }

test("candidate and both confirmation flows show null as unknown and preserve numeric zero", async () => {
  const regular = candidate("regular-null", { end_percent: null, charging_duration_min: null });
  const manual = candidate("manual-zero", { end_percent: 0, charging_duration_min: 0 }, true);
  const { document, requests } = loadMockedApp([regular, manual]);
  await tick();
  await tick();

  const cards = document.querySelectorAll(".candidate-card");
  assert.equal(cards.length, 2);
  const regularCard = cards.find((card) => card.querySelector(".candidate-date")?.textContent === "10 December 2026");
  const cardSignals = cards.map((card) => card.querySelector(".session-signals")?.textContent || "").join(" ");
  assert.match(cardSignals, /Unknown · not sent/);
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
  assert.equal(signalItems.length, 2);
  assert.match(signalItems[0].textContent, /Final state of charge \(%\).*Unknown · not sent/);
  assert.match(signalItems[1].textContent, /Estimated session duration \(minutes\).*Unknown · not sent/);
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
  assert.equal(signalItems.length, 2);
  assert.match(signalItems[0].textContent, /Final state of charge \(%\).*0%/);
  assert.match(signalItems[1].textContent, /Estimated session duration \(minutes\).*0 min/);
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
  assert.ok(requests.every(({ url }) => url.startsWith("/api/v1/")), "every request must stay inside the API mock");
});
