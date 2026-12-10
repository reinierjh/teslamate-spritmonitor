(() => {
  "use strict";

  const state = {
    token: "",
    proxyManagedAuth: false,
    uiConfigResolved: false,
    preview: null,
    reconciliation: null,
    reconciliationLoading: false,
    tyres: [],
    trailerDays: [],
    selectedCandidate: null,
    writing: false,
  };

  const el = (id) => document.getElementById(id);
  const appMessage = el("app-message");
  const tokenInput = el("api-token");
  const confirmDialog = el("confirm-dialog");
  const confirmCheck = el("dialog-confirm-check");
  const dialogSubmit = el("dialog-submit");

  const tireNames = {
    summertires: "Summer tyres",
    wintertires: "Winter tyres",
    allyeartires: "All-season tyres",
  };

  const reasonTranslations = [
    ["missing or invalid charge ID, date, odometer, or charge_energy_used", "The session ID, date, odometer reading or TeslaMate energy used is missing or invalid."],
    ["charge has not completed", "This charging session has not finished yet."],
    ["Latest existing entry is a boundary: same-date/same-odometer charges require manual review and are never auto-written.", "The latest Spritmonitor entry is a boundary. Sessions on the same date or with the same odometer reading need manual review."],
    ["an existing Spritmonitor record has an unknown id, date, or odometer", "An existing Spritmonitor entry has no recognisable ID, date or odometer reading. Writing stays blocked until the history is checked."],
    ["existing Spritmonitor odometer history is inconsistent with dates", "The odometer readings in Spritmonitor do not follow the dates in order. Check the history before continuing."],
    ["same odometer spans multiple dates; date/tire/trailer attribution is uncertain", "The same odometer reading appears on multiple dates. Review the sessions to avoid counting the same distance twice or assigning the wrong date, tyre type or trailer status."],
    ["no tire type configured for this effective date", "No tyre type is set for this date."],
    ["trailer use is not explicitly confirmed for every day since the previous Spritmonitor entry", "Trailer days have not been confirmed for the full period since the previous Spritmonitor entry."],
    ["existing latest-entry boundary is uncertain", "The boundary at the latest Spritmonitor entry is unclear."],
    ["charge is not strictly after the latest Spritmonitor record", "This session is not clearly later than the latest Spritmonitor entry."],
    ["no previous odometer exists to calculate trip distance", "There is no earlier odometer reading to calculate the distance travelled."],
    ["trip distance is not positive", "The calculated distance is zero or less."],
    ["possible duplicate matches an existing entry; existing records are never modified", "This session may match an existing entry. Existing entries are never changed."],
    ["another TeslaMate group on this date may duplicate a Spritmonitor entry", "Another TeslaMate group exists for this date and may create a duplicate Spritmonitor entry."],
    ["same-odometer group changed after a write attempt; new group contents remain visible for manual review", "This charging group changed after a previous write attempt. Review the updated details manually; the group will not be sent again."],
  ];

  function costReasonTranslation(reason) {
    const text = String(reason || "");
    const concernsCosts = /(?:costs?|prices?|currency|currencies|amount)/i.test(text);
    const concernsUncertainty = /(?:unknown|incomplete|missing|invalid|omitted|unclear|uncertain|unverified|not verified|not provided|not available|must be complete|requires? complete)/i.test(text);
    if (concernsCosts && concernsUncertainty) {
      return "The full charging cost or currency is unknown or incomplete. Writing stays blocked until the total is clear.";
    }
    return "";
  }

  function setAppMessage(message, kind = "info") {
    appMessage.textContent = message;
    appMessage.dataset.kind = kind;
    appMessage.hidden = !message;
  }

  function translatedReason(reason) {
    const text = String(reason || "");
    const costTranslation = costReasonTranslation(text);
    if (costTranslation) return costTranslation;
    const found = reasonTranslations.find(([source]) => text.includes(source));
    if (found) return found[1];
    if (/same[- ]odometer(?: reading)?/i.test(text) && /multiple|more than one|duplicate|double count/i.test(text)) {
      return "Multiple sessions share the same odometer reading. Review them to avoid counting the same distance twice.";
    }
    const journal = text.match(/write previously attempted; journal status is ([\w-]+)/i);
    if (journal) return `A write was already attempted (status: ${journal[1]}). This entry will not be sent again.`;
    return text || "This session needs review.";
  }

  function currentLocale() {
    return document.documentElement?.dataset.locale || document.documentElement?.lang || "en-GB";
  }

  function dateLabel(value) {
    if (!value) return "—";
    const match = String(value).match(/^(\d{4})-(\d{2})-(\d{2})/);
    if (!match) return String(value);
    const parsed = new Date(`${match[1]}-${match[2]}-${match[3]}T12:00:00`);
    return Number.isNaN(parsed.getTime())
      ? String(value)
      : new Intl.DateTimeFormat(currentLocale(), { day: "numeric", month: "long", year: "numeric" }).format(parsed);
  }

  function isValidDate(value) {
    const match = String(value || "").match(/^(\d{4})-(\d{2})-(\d{2})$/);
    if (!match) return false;
    const parsed = new Date(`${match[1]}-${match[2]}-${match[3]}T12:00:00Z`);
    return !Number.isNaN(parsed.getTime())
      && parsed.getUTCFullYear() === Number(match[1])
      && parsed.getUTCMonth() + 1 === Number(match[2])
      && parsed.getUTCDate() === Number(match[3]);
  }

  function numberLabel(value, maximumFractionDigits = 0) {
    if (value === null || value === undefined || value === "" || !Number.isFinite(Number(value))) return "—";
    return new Intl.NumberFormat(currentLocale(), { maximumFractionDigits }).format(Number(value));
  }

  function element(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }

  function showError(container, message) {
    container.replaceChildren(element("p", "setting-error", message));
  }

  function humanApiError(error, operation) {
    const text = String(error?.message || "");
    const costTranslation = costReasonTranslation(text);
    if (costTranslation) return costTranslation;
    if (text.includes("HTTP 401")) return "Your token was not accepted. Check it and try again.";
    if (text.includes("HTTP 403")) return "Writing is disabled by the server. Check that you have permission to make changes.";
    if (text.includes("HTTP 409")) return "The confirmed details are out of date or can no longer be written. Refresh the preview and check the latest details before trying again.";
    return `${operation} failed. ${text || "Check your connection and try again."}`;
  }

  async function request(path, options = {}) {
    const method = (options.method || "GET").toUpperCase();
    const headers = new Headers(options.headers || {});
    if (options.body !== undefined) headers.set("Content-Type", "application/json");
    if (method !== "GET" && !state.uiConfigResolved) {
      throw new Error("Access settings are still being checked. Try again in a moment.");
    }
    if (state.proxyManagedAuth) {
      headers.delete("X-Sync-API-Token");
    } else if (method !== "GET") {
      if (!state.token) throw new Error("Enter your API token first.");
      headers.set("X-Sync-API-Token", state.token);
    }

    const response = await fetch(path, { ...options, method, headers, cache: "no-store" });
    let payload = null;
      try { payload = await response.json(); } catch { /* Empty or non-JSON response. */ }
    if (!response.ok) {
      const detail = typeof payload?.detail === "string" ? payload.detail : "";
      throw new Error(`HTTP ${response.status}${detail ? ` — ${detail}` : ""}`);
    }
    return payload;
  }

  function updateTokenUi() {
    const ready = Boolean(state.token);
    const status = el("token-status");
    const managed = state.proxyManagedAuth;
    el("token-entry").hidden = managed;
    el("access-copy").textContent = managed
      ? "Your authenticated proxy manages access. You do not need a separate API token."
      : "Enter your API token only when saving settings or writing an entry. It stays in this tab and is never stored.";
    status.textContent = ready ? "Token stays in this tab only" : "No token entered";
    status.parentElement.dataset.ready = String(ready);
    el("token-note").dataset.ready = String(ready);
    updateWriteGates();
  }

  function updateWriteGates() {
    const authReady = state.uiConfigResolved && (state.proxyManagedAuth || Boolean(state.token));
    document.querySelectorAll(".candidate-write").forEach((button) => {
      const checkbox = button.closest(".candidate-actions")?.querySelector(".candidate-confirm input");
      button.disabled = !authReady || !checkbox?.checked;
      const note = button.closest(".candidate-card")?.querySelector(".write-gate-note");
      if (note) {
        note.textContent = !state.uiConfigResolved
          ? "Checking access settings…"
          : !authReady
            ? "Enter your token to continue."
          : checkbox?.checked
            ? ""
            : "Tick the box after checking the details.";
        note.hidden = Boolean(authReady && checkbox?.checked);
      }
    });
    document.querySelectorAll(".setting-form button[type='submit']").forEach((button) => {
      button.disabled = !authReady || button.form?.dataset.busy === "true";
    });
    dialogSubmit.disabled = !confirmCheck.checked || !authReady || state.writing;
  }

  async function loadUiConfig() {
    try {
      const config = await request("/api/v1/ui-config");
      state.proxyManagedAuth = config?.proxy_managed_auth === true;
    } catch {
      // Unknown configuration keeps the existing API-token flow enabled.
      state.proxyManagedAuth = false;
    }
    state.uiConfigResolved = true;
    if (state.proxyManagedAuth) {
      state.token = "";
      tokenInput.value = "";
    }
    updateTokenUi();
  }

  function renderAlerts(payload) {
    const target = el("preview-alerts");
    target.replaceChildren();
    const warnings = Array.isArray(payload?.warnings) ? payload.warnings : [];
    warnings.forEach((warning) => {
      let text = String(warning);
      if (text.includes("price/currency are omitted")) {
        text = "Costs and currency are not available from this source, so they will not be included.";
      } else if (costReasonTranslation(text)) {
        text = costReasonTranslation(text);
      } else if (text.includes("unknown id, date, or odometer")) {
        text = "An existing Spritmonitor entry has no recognisable ID, date or odometer reading. Writing stays blocked until the history is checked.";
      } else if (text.includes("odometers do not increase with entry dates")) {
        text = "The odometer readings in Spritmonitor do not follow the dates in order. Writing stays blocked until the history is checked.";
      }
      target.append(element("div", "notice", text));
    });

    if (payload?.boundary?.reason) {
      const message = translatedReason(payload.boundary.reason);
      target.append(element("div", "notice", message));
    }
  }

  function renderSummary(items) {
    const counts = {
      eligible: items.filter((item) => item.status === "eligible_for_explicit_write").length,
      review: items.filter((item) => item.status === "review_required").length,
      blocked: items.filter((item) => item.status === "blocked").length,
    };
    const target = el("summary");
    target.replaceChildren();
    [
      ["eligible", counts.eligible, "Ready to review"],
      ["review", counts.review, "Needs review"],
      ["blocked", counts.blocked, "Unavailable"],
    ].forEach(([kind, count, label]) => {
      const item = element("div", `summary-item summary-item--${kind}`);
      item.append(element("span", "summary-item__num", String(count)));
      item.append(element("span", "summary-item__label", label));
      target.append(item);
    });
    target.hidden = false;
  }

  function appendMetric(target, label, value, className = "") {
    const metric = element("div", `metric${className ? ` ${className}` : ""}`);
    metric.append(element("dt", "", label), element("dd", "", value));
    target.append(metric);
  }

  function priceAmount(candidate) {
    return typeof candidate?.price === "number" && Number.isFinite(candidate.price)
      ? candidate.price
      : null;
  }

  function localizeExactPrice(value) {
    const match = String(value).trim().match(/^([+-]?)(\d+)(?:\.(\d+))?$/);
    if (!match) return "";
    const [, sign, integer, fraction = ""] = match;
    const groupedInteger = new Intl.NumberFormat(currentLocale(), { maximumFractionDigits: 0 }).format(BigInt(integer));
    const decimalSeparator = new Intl.NumberFormat(currentLocale()).formatToParts(1.1).find((part) => part.type === "decimal")?.value || ".";
    return `${sign}${groupedInteger}${fraction ? `${decimalSeparator}${fraction}` : ""}`;
  }

  function priceText(candidate) {
    if (typeof candidate?.price_exact === "string" && candidate.price_exact.trim()) {
      const exact = localizeExactPrice(candidate.price_exact);
      if (exact) return exact;
    }
    const amount = priceAmount(candidate);
    return amount === null
      ? ""
      : new Intl.NumberFormat(currentLocale(), { minimumFractionDigits: 2, maximumFractionDigits: 2 }).format(amount);
  }

  function priceCurrency(candidate) {
    return typeof candidate?.price_currency === "string" ? candidate.price_currency.trim() : "";
  }

  function currencyCode(candidate) {
    const currency = priceCurrency(candidate).toUpperCase();
    return /^[A-Z]{3}$/.test(currency) ? currency : "";
  }

  function formatPrice(candidate) {
    const amount = priceText(candidate);
    if (!amount) return "No total available";
    const currency = priceCurrency(candidate);
    if (candidate?.price_currency_verified === true && currencyCode(candidate)) {
      return `${amount} ${currencyCode(candidate)}`;
    }
    if (currency) return `${amount} · ${currency} (unverified)`;
    return `${amount} · currency unknown`;
  }

  function costNote(candidate, fallback) {
    const note = typeof candidate?.cost_note === "string" ? candidate.cost_note.trim() : "";
    return note ? translatedReason(note) : fallback;
  }

  function costPresentation(candidate) {
    const amount = priceText(candidate);
    const currency = currencyCode(candidate);
    const verifiedCurrency = candidate?.price_currency_verified === true && Boolean(currency);
    if (candidate?.cost_status === "ambiguous_zero") {
      return {
        kind: "ambiguous",
        label: "Zero or unknown",
        value: "Not a confirmed total",
        note: "A reported zero may mean no cost or an unknown cost. Treat it as unknown: it is not reliable and cannot be confirmed as €0.",
      };
    }
    if (candidate?.cost_status === "valid" && amount && verifiedCurrency) {
      return {
        kind: "total",
        label: "Total charging cost",
        value: formatPrice(candidate),
        note: "",
      };
    }

    if (candidate?.cost_status === "missing") {
      return {
        kind: "missing",
        label: "Costs missing",
        value: "No total available",
        note: costNote(candidate, "The amount or currency is not available."),
      };
    }

    if (candidate?.cost_status === "invalid") {
      return {
        kind: "invalid",
        label: "Invalid cost data",
        value: amount ? formatPrice(candidate) : "No total available",
        note: costNote(candidate, "The reported cost data is not valid, so it cannot be treated as a total."),
      };
    }

    if (candidate?.cost_status === "valid" && !verifiedCurrency && amount) {
      return {
        kind: "incomplete",
        label: "Currency not verified",
        value: formatPrice(candidate),
        note: costNote(candidate, "The currency has not been verified, so this is not a reliable total."),
      };
    }

    return {
      kind: "incomplete",
      label: amount ? "Known amount · not a total" : "Incomplete costs",
      value: amount ? formatPrice(candidate) : "No total available",
      note: costNote(candidate, amount
        ? "Cost details are incomplete; this amount is not a total."
        : "Cost details are incomplete, so no total is available."),
    };
  }

  function hasCompleteCost(candidate) {
    return candidate?.cost_status === "valid"
      && candidate?.cost_status !== "ambiguous_zero"
      && Boolean(priceText(candidate))
      && candidate?.price_currency_verified === true
      && Boolean(currencyCode(candidate));
  }

  function hasEnergyValue(candidate) {
    const quantity = candidate?.quantity_kwh;
    return quantity !== null
      && quantity !== undefined
      && quantity !== ""
      && Number.isFinite(Number(quantity));
  }

  function renderCost(candidate) {
    const cost = costPresentation(candidate);
    const panel = element("div", `candidate-cost candidate-cost--${cost.kind}`);
    panel.append(element("span", "candidate-cost__label", cost.label));
    panel.append(element("strong", "candidate-cost__value", cost.value));
    if (cost.note) panel.append(element("p", "candidate-cost__note", cost.note));
    return panel;
  }

  function renderTrailerPeriod(candidate) {
    const period = candidate.trailer_period;
    if (!period || typeof period !== "object") return null;

    const endDate = period.end_inclusive || candidate.date;
    const knownPeriod = isValidDate(period.start_exclusive)
      && isValidDate(endDate)
      && period.start_exclusive < endDate;
    const hasTrailerDay = knownPeriod && period.trailer === true;
    const status = !knownPeriod ? "Unknown" : hasTrailerDay ? "Yes" : "No";
    const kind = !knownPeriod ? "unknown" : hasTrailerDay ? "yes" : "no";
    const panel = element("div", `trailer-period trailer-period--${kind}`);
    const top = element("div", "trailer-period__top");
    top.append(element("span", "trailer-period__label", "Trailer use in this period"));
    top.append(element("strong", "trailer-period__status", status));
    panel.append(top);

    const description = !knownPeriod
      ? "There is no valid earlier Spritmonitor entry to define this period."
      : hasTrailerDay
        ? "At least one trailer day was recorded in this period."
        : "No trailer days were recorded; unlisted days count as No.";
    panel.append(element("p", "trailer-period__copy", description));

    if (knownPeriod) {
      panel.append(element("p", "trailer-period__range", `Period: after ${dateLabel(period.start_exclusive)} through ${dateLabel(endDate)}.`));
    }
    const link = element("a", "trailer-period__link", "Manage trailer days ↗");
    link.href = "#trailer-title";
    panel.append(link);
    return panel;
  }

  function renderGroupGrowth(candidate) {
    const growth = candidate.group_growth;
    if (!growth?.changed_since_write_attempt) return null;
    const details = [];
    const added = Array.isArray(growth.new_charge_ids) ? growth.new_charge_ids.length : 0;
    const removed = Array.isArray(growth.removed_charge_ids) ? growth.removed_charge_ids.length : 0;
    if (added) details.push(`${numberLabel(added)} new ${added === 1 ? "session" : "sessions"}`);
    if (removed) details.push(`${numberLabel(removed)} removed ${removed === 1 ? "session" : "sessions"}`);
    if (growth.quantity_delta_kwh !== null && growth.quantity_delta_kwh !== undefined) {
      const delta = Number(growth.quantity_delta_kwh);
      if (Number.isFinite(delta) && delta !== 0) details.push(`${delta > 0 ? "+" : ""}${numberLabel(delta, 3)} kWh difference`);
    }
    return element("div", "candidate-growth", `Since the previous write attempt${details.length ? `: ${details.join(" · ")}` : ", the session group has changed"}. Review these details manually; writing again is not safe.`);
  }

  function renderCandidate(candidate) {
    const statusEligible = candidate.status === "eligible_for_explicit_write";
    const costReady = hasCompleteCost(candidate);
    const ambiguousZero = candidate.cost_status === "ambiguous_zero";
    const energyReady = hasEnergyValue(candidate);
    const eligible = statusEligible && costReady && energyReady;
    const costBlocked = statusEligible && !costReady;
    const energyBlocked = statusEligible && costReady && !energyReady;
    const blocked = candidate.status === "blocked" || costBlocked || energyBlocked;
    const kind = eligible ? "eligible" : blocked ? "blocked" : "review";
    const card = element("article", `candidate-card candidate-card--${kind}`);
    const body = element("div", "candidate-card__body");
    const head = element("div", "candidate-head");
    const heading = element("div", "");
    heading.append(element("h3", "candidate-date", dateLabel(candidate.date)));
    const ids = Array.isArray(candidate.charge_ids) ? candidate.charge_ids : [];
    if (ids.length) {
      const shownIds = ids.slice(0, 3).join(", ");
      const suffix = ids.length > 3 ? ` + ${ids.length - 3}` : "";
      heading.append(element("p", "candidate-session", `${numberLabel(ids.length)} ${ids.length === 1 ? "session" : "sessions"} · ID ${shownIds}${suffix}`));
    }
    const badgeLabel = ambiguousZero ? "Zero or unknown" : costBlocked ? "Costs unclear" : energyBlocked ? "Energy unavailable" : eligible ? "Ready to confirm" : blocked ? "Cannot be processed" : "Needs review";
    const badge = element("span", `candidate-badge candidate-badge--${kind}`, badgeLabel);
    head.append(heading, badge);
    body.append(head);

    const metrics = element("dl", "candidate-metrics");
    const attributes = Array.isArray(candidate.attributes) && candidate.attributes.length
      ? candidate.attributes.map((attribute) => attribute === "trailer" ? "Trailer" : (tireNames[attribute] || attribute)).join(" · ")
      : "—";
    appendMetric(metrics, "Odometer", candidate.odometer_km === undefined ? "—" : `${numberLabel(candidate.odometer_km)} km`);
    appendMetric(metrics, "Distance", candidate.trip_km === null || candidate.trip_km === undefined ? "—" : `${numberLabel(candidate.trip_km, 1)} km`);
    appendMetric(metrics, "Energy used (est.)", hasEnergyValue(candidate) ? `${numberLabel(candidate.quantity_kwh, 3)} kWh` : "—");
    appendMetric(metrics, "Details", attributes, "metric--attributes");
    body.append(metrics);
    body.append(renderCost(candidate));

    if (candidate.status === "review_required") {
      body.append(element(
        "p",
        "candidate-distance-note",
        "This distance is provisional and calculated from the latest Spritmonitor session. After an earlier entry is written, the distance is recalculated when you refresh the preview.",
      ));
    }

    const trailerPeriod = renderTrailerPeriod(candidate);
    if (trailerPeriod) body.append(trailerPeriod);
    const groupGrowth = renderGroupGrowth(candidate);
    if (groupGrowth) body.append(groupGrowth);

    const reasons = Array.isArray(candidate.reasons) ? candidate.reasons.slice() : [];
    if (candidate.reason) reasons.unshift(candidate.reason);
    if (reasons.length) {
      const list = element("ul", "candidate-reasons");
      reasons.forEach((reason) => list.append(element("li", "", translatedReason(reason))));
      body.append(list);
    }

    if (eligible && candidate.candidate_id) {
      const actions = element("div", "candidate-actions");
      const label = element("label", "candidate-confirm");
      const checkbox = document.createElement("input");
      checkbox.type = "checkbox";
      checkbox.addEventListener("change", updateWriteGates);
      label.append(checkbox, element("span", "", "I have reviewed these details."));
      const writeButton = element("button", "button button--write candidate-write", "Confirm entry");
      writeButton.type = "button";
      writeButton.dataset.candidateId = candidate.candidate_id;
      writeButton.disabled = true;
      writeButton.append(element("span", "", "↗"));
      writeButton.addEventListener("click", () => openConfirmation(candidate));
      actions.append(label, writeButton);
      body.append(actions);
      const note = element("p", "write-gate-note", "Enter your token to continue.");
      body.append(note);
    } else if (costBlocked) {
      body.append(element("p", "candidate-cost-block-note", ambiguousZero
        ? "This may be a free charge or an unknown cost; it cannot be confirmed as €0."
        : "Writing is disabled until the full amount and a verified currency are available."));
    } else if (energyBlocked) {
      body.append(element("p", "candidate-cost-block-note", "Writing is disabled because TeslaMate energy is unavailable for this incomplete session group."));
    } else if (candidate.write_status?.status) {
      body.append(element("p", "candidate-session", `Write attempt: ${candidate.write_status.status}.`));
    }

    card.append(body);
    return card;
  }

  function renderPreview(payload) {
    state.preview = payload;
    const items = Array.isArray(payload?.items) ? payload.items : [];
    const ordered = items.slice().sort((a, b) => {
      const rank = (item) => item.status === "eligible_for_explicit_write" ? 0 : item.status === "review_required" ? 1 : 2;
      return rank(a) - rank(b);
    });
    renderAlerts(payload);
    renderSummary(items);
    const list = el("candidate-list");
    list.replaceChildren();
    if (!ordered.length) {
      const empty = element("div", "empty-state");
      empty.append(element("span", "empty-state__mark", "✓"));
      empty.append(element("strong", "", "No new sessions found"));
      empty.append(element("span", "", "There are no entries to review right now."));
      list.append(empty);
    } else {
      ordered.forEach((candidate) => list.append(renderCandidate(candidate)));
    }
    el("preview-status").textContent = `Updated at ${new Intl.DateTimeFormat(currentLocale(), { hour: "2-digit", minute: "2-digit" }).format(new Date())}`;
    updateWriteGates();
  }

  function comparisonValue(value) {
    if (value === null || value === undefined || value === "") return "Not provided";
    if (Array.isArray(value)) return value.length ? value.map(comparisonValue).join(", ") : "None";
    if (typeof value === "object") {
      try {
        return JSON.stringify(value);
      } catch {
        return "Not available";
      }
    }
    return String(value);
  }

  function appendComparisonFields(target, fields) {
    const list = element("dl", "reconciliation-fields");
    fields.forEach(([label, value]) => {
      const row = element("div", "reconciliation-field");
      row.append(element("dt", "", label), element("dd", "", comparisonValue(value)));
      list.append(row);
    });
    target.append(list);
  }

  function reconciliationStatus(status) {
    const statuses = {
      matched: { label: "Possible match", kind: "possible" },
      ambiguous: { label: "Uncertain match", kind: "uncertain" },
      unmatched: { label: "No possible match identified", kind: "unmatched" },
    };
    return statuses[status] || { label: "Status unclear", kind: "uncertain" };
  }

  function renderReconciliationItem(item, index) {
    const record = item?.spritmonitor && typeof item.spritmonitor === "object" ? item.spritmonitor : {};
    const teslamate = item?.teslamate && typeof item.teslamate === "object" ? item.teslamate : null;
    const status = reconciliationStatus(item?.status);
    const card = element("article", `reconciliation-record reconciliation-record--${status.kind}`);
    const heading = element("div", "reconciliation-record__heading");
    const title = element("div", "");
    title.append(
      element("p", "reconciliation-record__index", `EXISTING RECORD · ${numberLabel(index + 1)}`),
      element("h3", "", `Spritmonitor · ${comparisonValue(record.date)}`),
    );
    heading.append(title, element("span", `reconciliation-badge reconciliation-badge--${status.kind}`, status.label));
    card.append(heading);

    const sources = element("div", "reconciliation-sources");
    const existing = element("section", "reconciliation-source");
    existing.append(element("h4", "", "Spritmonitor record"));
    appendComparisonFields(existing, [
      ["ID", record.id],
      ["Date", record.date],
      ["Odometer", record.odometer],
      ["Quantity", record.quantity],
      ["Cost", record.cost],
      ["Currency ID", record.currencyid],
      ["Attributes", record.attributes],
    ]);
    sources.append(existing);

    const comparison = element("section", "reconciliation-source");
    comparison.append(element("h4", "", "TeslaMate comparison"));
    if (!teslamate) {
      comparison.append(element("p", "reconciliation-no-source", "No TeslaMate record is linked in this response."));
    } else {
      appendComparisonFields(comparison, [
        ["Date", teslamate.date],
        ["Odometer", teslamate.odometer_km === null || teslamate.odometer_km === undefined ? teslamate.odometer_km : `${comparisonValue(teslamate.odometer_km)} km`],
        ["Energy", teslamate.quantity_kwh === null || teslamate.quantity_kwh === undefined ? teslamate.quantity_kwh : `${comparisonValue(teslamate.quantity_kwh)} kWh`],
        ["Price", teslamate.price],
        ["Price currency", teslamate.price_currency],
        ["Charge IDs", teslamate.charge_ids],
      ]);
    }
    sources.append(comparison);
    card.append(sources);

    const differences = Array.isArray(item?.differences) ? item.differences : [];
    const differencesSection = element("section", "reconciliation-differences");
    differencesSection.append(element("h4", "", "Differences returned"));
    if (!differences.length) {
      differencesSection.append(element("p", "reconciliation-no-source", "No differences were returned for this item."));
    } else {
      const list = element("ul", "reconciliation-difference-list");
      differences.forEach((difference) => {
        const row = element("li", "reconciliation-difference");
        row.append(element("strong", "", comparisonValue(difference?.field)));
        const values = element("div", "reconciliation-difference__values");
        values.append(
          element("span", "", `Spritmonitor: ${comparisonValue(difference?.existing)}`),
          element("span", "", `TeslaMate: ${comparisonValue(difference?.source)}`),
        );
        row.append(values, element("p", "", comparisonValue(difference?.interpretation)));
        list.append(row);
      });
      differencesSection.append(list);
    }
    card.append(differencesSection);

    const reasons = Array.isArray(item?.reasons) ? item.reasons.filter((reason) => typeof reason === "string" && reason.trim()) : [];
    if (reasons.length) {
      const reasonSection = element("section", "reconciliation-reasons");
      reasonSection.append(element("h4", "", "Reasons returned"));
      const list = element("ul", "");
      reasons.forEach((reason) => list.append(element("li", "", reason)));
      reasonSection.append(list);
      card.append(reasonSection);
    }
    return card;
  }

  function renderReconciliation(payload) {
    const content = el("reconciliation-content");
    const items = payload.items;
    content.replaceChildren();
    (Array.isArray(payload.warnings) ? payload.warnings : [])
      .filter((warning) => typeof warning === "string" && warning.trim())
      .forEach((warning) => content.append(element("div", "notice", warning)));

    if (!items.length) {
      const empty = element("div", "empty-state reconciliation-empty");
      empty.append(element("span", "empty-state__mark", "↔"));
      empty.append(element("strong", "", "No records returned"));
      empty.append(element("span", "", "The comparison response did not include any Spritmonitor records."));
      content.append(empty);
    } else {
      const list = element("div", "reconciliation-list");
      items.forEach((item, index) => list.append(renderReconciliationItem(item, index)));
      content.append(list);
    }
    content.setAttribute("aria-busy", "false");
    el("reconciliation-status").textContent = `Updated at ${new Intl.DateTimeFormat(currentLocale(), { hour: "2-digit", minute: "2-digit" }).format(new Date())} · ${numberLabel(items.length)} ${items.length === 1 ? "record" : "records"} returned`;
  }

  async function loadReconciliation() {
    if (state.reconciliationLoading) return;
    state.reconciliationLoading = true;
    const button = el("refresh-reconciliation");
    const content = el("reconciliation-content");
    const status = el("reconciliation-status");
    button.disabled = true;
    button.classList.add("is-loading");
    content.setAttribute("aria-busy", "true");
    status.textContent = state.reconciliation ? "Refreshing comparison…" : "Loading comparison…";
    if (!state.reconciliation) {
      content.replaceChildren(element("div", "loading-state", "Loading existing records…"));
      const loading = content.firstElementChild;
      loading.prepend(element("span", "spinner"));
      loading.firstElementChild.setAttribute("aria-hidden", "true");
    }

    try {
      const payload = await request("/api/v1/reconciliation");
      if (!Array.isArray(payload?.items)) throw new Error("The server returned an invalid comparison response.");
      state.reconciliation = payload;
      renderReconciliation(payload);
    } catch {
      content.setAttribute("aria-busy", "false");
      if (state.reconciliation) {
        renderReconciliation(state.reconciliation);
        status.textContent = "Refresh failed · showing the last successful comparison";
        content.prepend(element("div", "notice notice--error", "Could not refresh the comparison. Check your connection and try again."));
      } else {
        status.textContent = "Could not load comparison";
        content.replaceChildren(element("div", "notice notice--error", "Could not load the comparison. Check your connection and try again."));
      }
    } finally {
      state.reconciliationLoading = false;
      button.disabled = false;
      button.classList.remove("is-loading");
    }
  }

  async function loadPreview({ showLoading = false } = {}) {
    const status = el("preview-status");
    const list = el("candidate-list");
    if (showLoading) {
      status.textContent = "Loading preview…";
      el("refresh-preview").classList.add("is-loading");
      el("refresh-preview").disabled = true;
    }
    try {
      const payload = await request("/api/v1/preview");
      renderPreview(payload);
    } catch (error) {
      status.textContent = "Could not load preview";
      list.replaceChildren();
      const warning = element("div", "notice notice--error", humanApiError(error, "Loading the preview"));
      list.append(warning);
      if (showLoading) setAppMessage(humanApiError(error, "Loading the preview"), "error");
    } finally {
      el("refresh-preview").classList.remove("is-loading");
      el("refresh-preview").disabled = false;
    }
  }

  async function loadTyres() {
    const history = el("tyre-history");
    try {
      const payload = await request("/api/v1/tyres");
      state.tyres = Array.isArray(payload?.items) ? payload.items : [];
      history.replaceChildren();
      el("tyre-count").textContent = String(state.tyres.length).padStart(2, "0");
      if (!state.tyres.length) {
        history.append(element("p", "list-placeholder", "No tyre types set yet."));
      } else {
        state.tyres.forEach((row) => {
          const item = element("div", "history-row");
          item.append(element("time", "", dateLabel(row.effective_date)));
          item.append(element("span", "", tireNames[row.tire_type] || "Unknown tyre type"));
          history.append(item);
        });
      }
    } catch (error) {
      el("tyre-count").textContent = "!";
      showError(history, humanApiError(error, "Loading tyre types"));
    }
  }

  async function loadTrailerDays() {
    const list = el("trailer-days");
    try {
      const payload = await request("/api/v1/trailer-days");
      state.trailerDays = Array.isArray(payload?.items)
        ? payload.items
            // Historical false records are redundant: an unlisted date now means no trailer.
            .filter((item) => item && typeof item.date === "string" && item.trailer === true)
            .map((item) => ({ date: item.date, trailer: true }))
        : [];
      list.replaceChildren();
      el("trailer-count").textContent = String(state.trailerDays.length).padStart(2, "0");
      if (!state.trailerDays.length) {
        list.append(element("p", "list-placeholder", "No trailer days added yet. Unlisted days count as No."));
      } else {
        state.trailerDays.forEach((day) => {
          const row = element("div", "trailer-row");
          row.append(element("time", "", dateLabel(day.date)));
          row.append(element("span", "trailer-day-status trailer-day-status--yes", "Trailer used"));
          const remove = element("button", "remove-day", "Remove");
          remove.type = "button";
          remove.setAttribute("aria-label", `Remove trailer day ${dateLabel(day.date)}; it will count as No`);
          remove.title = "Removing this day means it counts as No";
          remove.addEventListener("click", () => removeTrailerDay(day.date));
          row.append(remove);
          list.append(row);
        });
      }
    } catch (error) {
      el("trailer-count").textContent = "!";
      showError(list, humanApiError(error, "Loading trailer days"));
    }
  }

  async function refreshAfterSetting(message) {
    setAppMessage(message, "success");
    await Promise.all([loadPreview(), loadTyres(), loadTrailerDays()]);
  }

  function setFormBusy(form, busy) {
    form.dataset.busy = String(busy);
    const button = form.querySelector("button[type='submit']");
    if (button) button.disabled = busy || !state.uiConfigResolved || !(state.proxyManagedAuth || state.token);
  }

  async function saveTyre(event) {
    event.preventDefault();
    const form = event.currentTarget;
    const data = new FormData(form);
    const effectiveDate = data.get("effective_date");
    const tireType = data.get("tire_type");
    setFormBusy(form, true);
    try {
      await request("/api/v1/tyres", {
        method: "PUT",
        body: JSON.stringify({ effective_date: effectiveDate, tire_type: tireType }),
      });
      form.reset();
      await refreshAfterSetting(`${tireNames[tireType] || "Tyre type"} saved from ${dateLabel(effectiveDate)}.`);
    } catch (error) {
      setAppMessage(humanApiError(error, "Saving tyre type"), "error");
    } finally {
      setFormBusy(form, false);
    }
  }

  async function saveTrailerDay(event) {
    event.preventDefault();
    const form = event.currentTarget;
    const data = new FormData(form);
    const day = data.get("date");
    setFormBusy(form, true);
    try {
      await request("/api/v1/trailer-days", {
        method: "PUT",
        body: JSON.stringify({ date: day, trailer: true }),
      });
      form.reset();
      await refreshAfterSetting(`Trailer day ${dateLabel(day)} added.`);
    } catch (error) {
      setAppMessage(humanApiError(error, "Saving trailer day"), "error");
    } finally {
      setFormBusy(form, false);
    }
  }

  async function removeTrailerDay(day) {
    if (!window.confirm(`Remove trailer day ${dateLabel(day)}? It will then count as No.`)) return;
    try {
      await request(`/api/v1/trailer-days/${encodeURIComponent(day)}`, { method: "DELETE" });
      await refreshAfterSetting(`Trailer day ${dateLabel(day)} removed. It now counts as No.`);
    } catch (error) {
      setAppMessage(humanApiError(error, "Removing trailer day"), "error");
    }
  }

  function openConfirmation(candidate) {
    if (!state.uiConfigResolved) {
      setAppMessage("Access settings are still being checked. Try again in a moment.", "info");
      return;
    }
    if (!state.proxyManagedAuth && !state.token) {
      setAppMessage("Enter your API token first. It is never stored.", "error");
      tokenInput.focus();
      return;
    }
    if (!hasCompleteCost(candidate)) {
      setAppMessage("Writing is blocked because the full amount and verified currency are not available.", "error");
      return;
    }
    if (!hasEnergyValue(candidate)) {
      setAppMessage("Writing is blocked because TeslaMate energy is unavailable for this incomplete session group.", "error");
      return;
    }
    state.selectedCandidate = candidate;
    confirmCheck.checked = false;
    const summary = el("dialog-summary");
    summary.replaceChildren();
    const fields = [
      ["Date", dateLabel(candidate.date)],
      ["Odometer", `${numberLabel(candidate.odometer_km)} km`],
      ["Distance", candidate.trip_km === null || candidate.trip_km === undefined ? "—" : `${numberLabel(candidate.trip_km, 1)} km`],
      ["Energy used (est.)", hasEnergyValue(candidate) ? `${numberLabel(candidate.quantity_kwh, 3)} kWh` : "—"],
      ["Total charging cost", costPresentation(candidate).value],
    ];
    fields.forEach(([label, value]) => {
      const item = element("div", "dialog-summary-item");
      item.append(element("span", "", label), element("strong", "", value));
      summary.append(item);
    });
    updateWriteGates();
    confirmDialog.showModal();
    confirmCheck.focus();
  }

  async function writeCandidate(event) {
    event.preventDefault();
    const candidate = state.selectedCandidate;
    if (!candidate || !state.uiConfigResolved || (!state.proxyManagedAuth && !state.token) || !hasCompleteCost(candidate) || !hasEnergyValue(candidate) || !confirmCheck.checked || state.writing) return;
    state.writing = true;
    dialogSubmit.replaceChildren(document.createTextNode("Writing…"));
    updateWriteGates();
    try {
      const result = await request("/api/v1/write", {
        method: "POST",
        body: JSON.stringify({ candidate_id: candidate.candidate_id, fingerprint: candidate.write_fingerprint, confirm: true }),
      });
      confirmDialog.close();
      const succeeded = result?.status === "succeeded";
      setAppMessage(
        succeeded
          ? "The session was added to Spritmonitor. The preview is being refreshed."
          : "The write request was sent. Check its status before making further changes.",
        succeeded ? "success" : "info",
      );
      await loadPreview();
    } catch (error) {
      confirmDialog.close();
      setAppMessage(`${humanApiError(error, "Writing to Spritmonitor")} Do not write this entry again; check Spritmonitor and refresh the preview first.`, "error");
      await loadPreview();
    } finally {
      state.writing = false;
      state.selectedCandidate = null;
      dialogSubmit.replaceChildren(document.createTextNode("Confirm and write "));
      dialogSubmit.append(element("span", "", "↗"));
      confirmCheck.checked = false;
      updateWriteGates();
    }
  }

  tokenInput.addEventListener("input", () => {
    state.token = tokenInput.value;
    updateTokenUi();
  });

  el("toggle-token").addEventListener("click", (event) => {
    const button = event.currentTarget;
    const visible = tokenInput.type === "password";
    tokenInput.type = visible ? "text" : "password";
    button.textContent = visible ? "Hide" : "Show";
    button.setAttribute("aria-label", visible ? "Hide token" : "Show token");
    button.setAttribute("aria-pressed", String(visible));
  });

  el("refresh-preview").addEventListener("click", () => loadPreview({ showLoading: true }));
  el("refresh-reconciliation").addEventListener("click", loadReconciliation);
  el("tyres-form").addEventListener("submit", saveTyre);
  el("trailer-form").addEventListener("submit", saveTrailerDay);
  el("confirm-form").addEventListener("submit", writeCandidate);
  confirmCheck.addEventListener("change", updateWriteGates);
  el("dialog-close").addEventListener("click", () => confirmDialog.close());
  el("dialog-cancel").addEventListener("click", () => confirmDialog.close());
  confirmDialog.addEventListener("close", () => {
    if (!state.writing) state.selectedCandidate = null;
  });

  // The API token exists only in this page's memory; clear it when leaving the document.
  window.addEventListener("pagehide", () => {
    state.token = "";
    tokenInput.value = "";
  });

  updateTokenUi();
  Promise.all([loadUiConfig(), loadPreview(), loadReconciliation(), loadTyres(), loadTrailerDays()]);
})();
