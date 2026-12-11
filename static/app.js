(() => {
  "use strict";

  const state = {
    token: "",
    proxyManagedAuth: false,
    uiConfigResolved: false,
    preview: null,
    reconciliation: null,
    reconciliationLoading: false,
    reconciliationVisibleCount: 0,
    reconciliationFilter: "possible",
    previewOrderedItems: [],
    previewVisibleCount: 0,
    reconciliationList: null,
    activeDashboardTab: "new",
    tyres: [],
    trailerDays: [],
    settingsTokenLoaded: "",
    selectedCandidate: null,
    manualReviewMode: false,
    manualValues: null,
    positionConsentInput: null,
    localWriteOutcomes: new Map(),
    writing: false,
    priceCorrectionOpen: false,
    priceCorrectionPlan: null,
    priceCorrectionPreviewing: false,
    priceCorrectionConfirming: false,
    priceCorrectionLocked: false,
    priceCorrectionComparisonReady: false,
    priceCorrectionRawReviewed: false,
  };
  const PAGE_SIZE = 25;

  const el = (id) => document.getElementById(id);
  const appMessage = el("app-message");
  const tokenInput = el("api-token");
  const confirmDialog = el("confirm-dialog");
  const confirmCheck = el("dialog-confirm-check");
  const dialogSubmit = el("dialog-submit");
  const dialogEdit = el("dialog-edit");
  const dialogCheckLabel = document.querySelector(".dialog-check");

  const tireNames = {
    summertires: "Summer tyres",
    wintertires: "Winter tyres",
    allyeartires: "All-season tyres",
  };

  const drivingStyleNames = {
    slow: "Moderate",
    normal: "Normal",
    fast: "Fast",
  };

  const streetNames = {
    autobahn: "Motorway",
    city: "City",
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

  function disclosure(title, className = "compact-details") {
    const details = element("details", className);
    const summary = element("summary", "compact-details__summary", title);
    const content = element("div", "compact-details__content");
    details.append(summary, content);
    return { details, content };
  }

  function appendSummaryValue(target, label, value, className = "") {
    const item = element("div", `dialog-summary-item${className ? ` ${className}` : ""}`);
    item.append(element("span", "", label), element("strong", "", value));
    target.append(item);
  }

  function candidateWriteKey(candidate) {
    return candidate?.candidate_id || "";
  }

  function isKnownWriteOutcome(status) {
    return ["succeeded", "saved_unverified_details", "saved_with_mismatched_details", "unknown", "rejected", "pending"]
      .includes(status);
  }

  function writeOutcomeMessage(status) {
    if (status === "succeeded") return "Earlier attempt reported success; check current state in Spritmonitor. The preview is being refreshed.";
    if (status === "saved_with_mismatched_details") {
      return "Entry found in Spritmonitor; some details differ or could not be verified. Check them before continuing. Do not submit again.";
    }
    if (status === "saved_unverified_details") {
      return "Entry found in Spritmonitor; some additional fields could not be verified. Check them before continuing. Do not submit again.";
    }
    if (status === "unknown") return "Write status is unknown. Check Spritmonitor's current state before trying again. Do not resubmit.";
    if (status === "rejected") return "The write was rejected. Check Spritmonitor's current state before trying again. Do not resubmit.";
    if (status === "pending") return "The write is pending. Check Spritmonitor's current state before trying again. Do not resubmit.";
    return "";
  }

  function writeOutcomeBadge(status) {
    if (status === "succeeded") return "Earlier attempt · success";
    if (status === "saved_unverified_details") return "Found earlier · unverified";
    if (status === "saved_with_mismatched_details") return "Found earlier · differs or unverified";
    if (status === "unknown") return "Write status unknown";
    if (status === "rejected") return "Write rejected";
    if (status === "pending") return "Write pending";
    return "";
  }

  function writeOutcomeCardNote(status) {
    if (status === "succeeded") return "Earlier attempt reported success. Check its current state in Spritmonitor. Do not resubmit.";
    if (status === "saved_unverified_details") return "Entry was found during the earlier attempt; some additional fields could not be verified. Check its current state in Spritmonitor. Do not resubmit.";
    if (status === "saved_with_mismatched_details") return "Entry was found during the earlier attempt; some details differed or could not be verified. Check its current state in Spritmonitor. Do not resubmit.";
    if (status === "unknown") return "Write status remains unknown. Check Spritmonitor's current state before trying again. Do not resubmit.";
    if (status === "rejected") return "The earlier write was rejected. Check Spritmonitor's current state before trying again. Do not resubmit.";
    if (status === "pending") return "The earlier write is pending. Check Spritmonitor's current state before trying again. Do not resubmit.";
    return "";
  }

  function writeOutcomeStatus(candidate) {
    const durableStatus = candidate?.write_status?.status;
    return isKnownWriteOutcome(durableStatus)
      ? durableStatus
      : state.localWriteOutcomes.get(candidateWriteKey(candidate)) || "";
  }

  function proposedNoteLabel(candidate) {
    return writeOutcomeStatus(candidate) ? "Current proposal, not stored entry" : "Note to Spritmonitor";
  }

  function proposedNoteCopy(candidate) {
    const status = writeOutcomeStatus(candidate);
    if (isSavedReadbackStatus(status)) return "Current proposal only. Check the current note in Spritmonitor.";
    if (status) return "This is preview text only. Check Spritmonitor before trying again.";
    return "The server adds this exact text to the entry.";
  }

  function isSavedReadbackStatus(status) {
    return ["saved_unverified_details", "saved_with_mismatched_details"].includes(status);
  }

  function showError(container, message) {
    container.replaceChildren(element("p", "setting-error", message));
  }

  function humanApiError(error, operation) {
    const text = String(error?.message || "");
    const costTranslation = costReasonTranslation(text);
    if (costTranslation) return costTranslation;
    if (text.includes("HTTP 401")) {
      if (state.uiConfigResolved && !state.proxyManagedAuth && !state.token) {
        const prompts = {
          "Loading the preview": "Enter your API token, then refresh the preview.",
          "Loading the comparison": "Enter your API token, then refresh the comparison.",
          "Loading tyre types": "Enter your API token, then finish entering it to refresh vehicle settings.",
          "Loading trailer days": "Enter your API token, then finish entering it to refresh trailer settings.",
        };
        if (prompts[operation]) return `Direct access requires an API token. ${prompts[operation]}`;
      }
      return "Your token was not accepted. Check it and try again.";
    }
    if (text.includes("HTTP 403")) return "Writing is disabled by the server. Check that you have permission to make changes.";
    if (text.includes("HTTP 409")) return "The confirmed details are out of date or can no longer be written. Refresh the preview and check the latest details before trying again.";
    return `${operation} failed. ${text || "Check your connection and try again."}`;
  }

  async function request(path, options = {}) {
    const method = (options.method || "GET").toUpperCase();
    const headers = new Headers(options.headers || {});
    const tokenProtectedGets = [
      "/api/v1/preview",
      "/api/v1/reconciliation",
      "/api/v1/tyres",
      "/api/v1/trailer-days",
    ];
    if (options.body !== undefined) headers.set("Content-Type", "application/json");
    if (method !== "GET" && !state.uiConfigResolved) {
      throw new Error("Access settings are still being checked. Try again in a moment.");
    }
    if (state.proxyManagedAuth) {
      headers.delete("X-Sync-API-Token");
    } else if (method !== "GET") {
      if (!state.token) throw new Error("Enter your API token first.");
      headers.set("X-Sync-API-Token", state.token);
    } else if (method === "GET" && tokenProtectedGets.includes(path)) {
      if (state.uiConfigResolved && state.token) {
        headers.set("X-Sync-API-Token", state.token);
      } else {
        headers.delete("X-Sync-API-Token");
      }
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
      ? "Authenticated proxy active. No separate API token is needed."
      : "Enter your API token to load private data and confirm changes. It stays in this tab only.";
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
            ? "Enter the token above to continue."
          : checkbox?.checked
            ? ""
            : button.dataset.manualReview === "true"
              ? "Review every source segment before entering totals."
              : "Review the values, then tick to continue.";
        note.hidden = Boolean(authReady && checkbox?.checked);
      }
    });
    document.querySelectorAll(".setting-form button[type='submit']").forEach((button) => {
      button.disabled = !authReady || button.form?.dataset.busy === "true";
    });
    const manualInputsReady = !state.manualReviewMode || state.manualValues !== null || Boolean(readManualValues());
    dialogSubmit.disabled = !authReady || state.writing || (state.manualReviewMode
      ? state.manualValues === null ? !manualInputsReady : !confirmCheck.checked
      : !confirmCheck.checked);
    dialogEdit.hidden = !state.manualReviewMode || state.manualValues === null || state.writing;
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

  function warningText(value) {
    return String(value);
  }

  function previewWarningAction(reason) {
    const text = warningText(reason);
    if (text.includes("price/currency are omitted")) {
      return "Costs and currency are unavailable from this source. Enter a verified total yourself; blank or zero is not confirmed as €0.";
    }
    if (costReasonTranslation(text)) {
      return "Writing is blocked until the full charging cost and currency are clear.";
    }
    if (text.includes("unknown id, date, or odometer")) {
      return "Writing is blocked until the Spritmonitor history is checked.";
    }
    if (text.includes("odometers do not increase with entry dates")) {
      return "Writing is blocked until the date and odometer order is checked.";
    }
    if (text.includes("Latest existing entry is a boundary")) {
      return "Review same-date or same-odometer sessions manually before writing.";
    }
    return "Review this note before writing.";
  }

  function renderWarningSummary(warnings, boundaryReason = null) {
    const entries = warnings.map((original) => ({ original: warningText(original) }));
    if (boundaryReason !== null && boundaryReason !== undefined && String(boundaryReason)) {
      entries.push({ original: warningText(boundaryReason) });
    }
    if (!entries.length) return null;

    const grouped = new Map();
    entries.forEach(({ original }) => grouped.set(original, (grouped.get(original) || 0) + 1));
    const actions = [...new Set(entries.map(({ original }) => previewWarningAction(original)))];
    const summary = element("section", "preview-warning-summary");
    summary.setAttribute("aria-label", "Preview warnings");

    const heading = element("div", "preview-warning-summary__heading");
    heading.append(
      element("span", "preview-warning-summary__mark", "!"),
      element("h3", "preview-warning-summary__title", `${numberLabel(entries.length)} ${entries.length === 1 ? "warning" : "warnings"}`),
    );
    summary.append(heading);

    const actionList = element("ul", "preview-warning-summary__actions");
    actions.forEach((action) => actionList.append(element("li", "", action)));
    summary.append(actionList);

    const details = element("details", "preview-warning-summary__details");
    details.append(element("summary", "", `Technical background · ${numberLabel(entries.length)} ${entries.length === 1 ? "message" : "messages"}`));
    const list = element("ul", "preview-warning-summary__sources");
    grouped.forEach((count, original) => {
      const item = element("li", "");
      item.append(element("span", "", original));
      if (count > 1) item.append(element("small", "", `Repeated ${numberLabel(count)} times`));
      list.append(item);
    });
    details.append(list);
    summary.append(details);
    return summary;
  }

  function renderAlerts(payload) {
    const target = el("preview-alerts");
    target.replaceChildren();
    const warnings = Array.isArray(payload?.warnings) ? payload.warnings : [];
    const summary = renderWarningSummary(warnings, payload?.boundary?.reason);
    target.hidden = !summary;
    if (summary) target.append(summary);
  }

  function renderSummary(items) {
    const counts = {
      eligible: items.filter((item) => item.manual_review_eligible !== true && item.status === "eligible_for_explicit_write").length,
      review: items.filter((item) => item.manual_review_eligible === true || item.status === "review_required").length,
      blocked: items.filter((item) => item.manual_review_eligible !== true && item.status === "blocked").length,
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

  function drivingStyleLabel(candidate) {
    const defaults = candidate?.write_defaults;
    if (!defaults || typeof defaults !== "object" || Array.isArray(defaults)
      || defaults.attributes === null || defaults.attributes === undefined) return "Not set";
    if (!Array.isArray(defaults.attributes)) return "Unavailable";
    const tokens = [...new Set(defaults.attributes
      .filter((value) => typeof value === "string" && value.trim())
      .map((value) => value.trim().toLowerCase()))];
    if (!tokens.length) return "Not set";
    const styles = tokens.filter((token) => Object.prototype.hasOwnProperty.call(drivingStyleNames, token));
    if (!styles.length) return `Unrecognised (${tokens.join(", ")})`;
    return styles.map((style) => drivingStyleNames[style]).join(" · ");
  }

  function otherAttributeLabel(candidate) {
    const attributes = Array.isArray(candidate?.attributes) ? candidate.attributes : [];
    const otherAttributes = attributes.filter((attribute) =>
      typeof attribute !== "string" || !Object.prototype.hasOwnProperty.call(drivingStyleNames, attribute.toLowerCase()),
    );
    return otherAttributes.length
      ? otherAttributes.map((attribute) => attribute === "trailer" ? "Trailer" : (tireNames[attribute] || attribute)).join(" · ")
      : "Not set";
  }

  function streetTypesLabel(candidate) {
    const value = candidate?.write_defaults?.streets;
    if (value === null || value === undefined || (typeof value === "string" && !value.trim())) return "Not set";
    if (typeof value !== "string") return "Unavailable";
    const streets = [...new Set(value.split(",").map((street) => street.trim()).filter(Boolean))];
    if (!streets.length) return "Not set";
    return streets.map((street) => {
      const key = street.toLowerCase();
      return Object.prototype.hasOwnProperty.call(streetNames, key) ? streetNames[key] : `Unrecognised (${street})`;
    }).join(" · ");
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

  function sessionSignalValue(value, unit) {
    const isPercent = unit === "%";
    const isValid = typeof value === "number" && Number.isFinite(value)
      && (isPercent ? Number.isInteger(value) && value >= 0 && value <= 100
        : Number.isInteger(value) && value >= 0);
    return isValid ? `${numberLabel(value, 2)}${isPercent ? "%" : ` ${unit}`}` : "Not sent";
  }

  function chargingPowerValue(candidate) {
    const value = candidate?.charging_power_kw;
    return typeof value === "number" && Number.isFinite(value) && value > 0
      ? `${String(value)} kW`
      : "Not sent";
  }

  function chargingPowerReason(candidate) {
    return typeof candidate?.charging_power_reason === "string"
      ? candidate.charging_power_reason.trim()
      : "";
  }

  function appendChargingPowerReason(target, candidate) {
    const reason = chargingPowerReason(candidate);
    if (reason) target.append(element("p", "session-signal-reason", `Observed peak power: ${reason}`));
  }

  function sessionSignalExplanation() {
    return "TeslaMate energy is an estimate. Observed peak charging power is the highest valid TeslaMate sample, not necessarily the charger's nominal output; peaks between samples may be missed. Duration is elapsed sampling time; gaps are excluded.";
  }

  function renderSessionSignals(candidate) {
    const panel = element("section", "session-signals");
    panel.setAttribute("aria-label", "Final state of charge, estimated session duration and observed peak charging power");
    const values = element("dl", "session-signals__grid");
    [
      ["End charge", sessionSignalValue(candidate?.end_percent, "%")],
      ["Session duration", sessionSignalValue(candidate?.charging_duration_min, "min")],
      ["Peak power (observed)", chargingPowerValue(candidate)],
    ].forEach(([label, value]) => {
      const item = element("div", "session-signal");
      item.append(element("dt", "", label), element("dd", "", value));
      values.append(item);
    });
    panel.append(values);
    return panel;
  }

  function chargeTypePresentation(candidate) {
    const type = candidate?.charge_type === "ac"
      ? "AC"
      : candidate?.charge_type === "dc"
        ? "DC"
        : null;
    const rawReason = typeof candidate?.charge_type_reason === "string"
      ? candidate.charge_type_reason.trim()
      : "";
    const reason = rawReason.length > 500 ? `${rawReason.slice(0, 500)}…` : rawReason;
    return { type, reason };
  }

  function chargeTypeSendValue(candidate) {
    const { type } = chargeTypePresentation(candidate);
    return type ? `${type} · will be sent` : "Unknown · not sent";
  }

  function entryTypePresentation(candidate) {
    const type = candidate?.fueling_type === "full"
      ? "Full"
      : candidate?.fueling_type === "notfull"
        ? "Partial"
        : null;
    return { type, value: type || "Unknown · not sent" };
  }

  function entryTypeExplanation() {
    return "Full is determined by state of charge reaching 100% (SOC100). Unknown entry types are not sent.";
  }

  function renderEntryType(candidate) {
    const { type, value } = entryTypePresentation(candidate);
    const panel = element("section", `entry-type entry-type--${type ? type.toLowerCase() : "unknown"}`);
    panel.setAttribute("aria-label", "Proposed entry type");
    const heading = element("div", "entry-type__heading");
    heading.append(element("span", "entry-type__label", "Entry type"));
    heading.append(element("strong", "entry-type__value", value));
    panel.append(heading, element("p", "entry-type__note", entryTypeExplanation()));
    return panel;
  }

  function measurementSourceValue(candidate, manualReview = false) {
    const source = manualReview ? candidate?.manual_measurement_source : candidate?.measurement_source;
    return source === "vehicle"
      ? "Vehicle (configured)"
      : "Not set · not sent";
  }

  function measurementSourceWarning(manualReview = false) {
    return manualReview
      ? "Manual totals are entered by you. No measurement source is sent."
      : "TeslaMate energy may include charging losses; Spritmonitor's Vehicle source excludes them.";
  }

  function renderMeasurementSource(candidate, manualReview = false) {
    const configured = measurementSourceValue(candidate, manualReview) === "Vehicle (configured)";
    const panel = element("section", `measurement-source measurement-source--${configured ? "configured" : "unset"}`);
    panel.setAttribute("aria-label", "Measurement source");
    const heading = element("div", "measurement-source__heading");
    heading.append(element("span", "measurement-source__label", "Measurement"));
    heading.append(element("strong", "measurement-source__value", measurementSourceValue(candidate, manualReview)));
    panel.append(heading, element("p", "measurement-source__warning", measurementSourceWarning(manualReview)));
    return panel;
  }

  function proposedNoteValue(candidate, manualReview) {
    const note = manualReview ? candidate?.manual_note : candidate?.proposed_note;
    return typeof note === "string" && note.trim() ? note : "Not available · not sent";
  }

  function renderProposedNote(candidate, manualReview) {
    const panel = element("section", "proposed-note");
    panel.setAttribute("aria-label", "Proposed Spritmonitor note");
    panel.append(
      element("span", "proposed-note__label", proposedNoteLabel(candidate)),
      element("p", "proposed-note__text", proposedNoteValue(candidate, manualReview)),
      element("p", "proposed-note__copy", proposedNoteCopy(candidate)),
    );
    return panel;
  }

  function appendCoreWriteFields(target, candidate, { manualReview = false, manualValues = null } = {}) {
    const fields = [
      ["Date", dateLabel(candidate.date)],
      ["Odometer", candidate.odometer_km === undefined ? "Not sent" : `${numberLabel(candidate.odometer_km)} km`],
      ["Distance", candidate.trip_km === null || candidate.trip_km === undefined ? "Not sent" : `${numberLabel(candidate.trip_km, 1)} km`],
    ];
    if (manualReview && !manualValues) return fields.forEach(([label, value]) => appendSummaryValue(target, label, value));
    const energy = manualValues
      ? `${exactManualNumber(manualValues.quantity_kwh)} kWh`
      : `${numberLabel(candidate.quantity_kwh, 3)} kWh`;
    const price = manualValues
      ? `${exactManualNumber(manualValues.price)}${currencyCode(candidate) ? ` ${currencyCode(candidate)}` : ""}`
      : costPresentation(candidate).value;
    fields.push(
      [manualValues ? "Energy used" : "Energy used (est.)", energy],
      ["Total cost", price],
    );
    fields.forEach(([label, value]) => appendSummaryValue(target, label, value));
  }

  function resetDialogReview() {
    el("dialog-core-fields").replaceChildren();
    el("dialog-details-content").replaceChildren();
    el("dialog-details").open = false;
    el("dialog-gps").replaceChildren();
    el("dialog-gps").hidden = true;
    el("dialog-inputs").replaceChildren();
    el("dialog-inputs").hidden = true;
    el("dialog-risk").textContent = "";
    el("dialog-risk").hidden = true;
    el("dialog-details-summary").textContent = "All other fields and notes";
    state.positionConsentInput = null;
  }

  function appendConfirmationMethodology(target, candidate, { manualReview = false, inputStage = false } = {}) {
    const notes = [
      sessionSignalExplanation(),
      measurementSourceWarning(manualReview),
      chargeTypeExplanation(candidate),
      entryTypeExplanation(),
    ];
    target.append(element("p", "write-details__method", notes.join(" ")));
    const reason = chargingPowerReason(candidate);
    if (reason) target.append(element("p", "session-signal-reason", `Observed peak power: ${reason}`));
    appendGpsMethodNotes(target, candidate);
    if (manualReview && inputStage) target.append(renderSplitSessions(candidate));
  }

  function appendDialogFieldDetails(target, candidate, { manualReview = false, inputStage = false } = {}) {
    const fields = element("div", "write-details__fields");
    [
      ["Entry type", entryTypePresentation(candidate).value],
      ["Driving style", drivingStyleLabel(candidate)],
      ["Road types", streetTypesLabel(candidate)],
      ["Tyres / trailer", otherAttributeLabel(candidate)],
      ["Charge type", chargeTypeSendValue(candidate)],
      ["Measurement", measurementSourceValue(candidate, manualReview)],
      ["End charge", sessionSignalValue(candidate?.end_percent, "%")],
      ["Session duration", sessionSignalValue(candidate?.charging_duration_min, "min")],
      ["Peak power (observed)", chargingPowerValue(candidate)],
      [proposedNoteLabel(candidate), proposedNoteValue(candidate, manualReview)],
      ["Charge location (if enabled)", locationValue(candidate)],
      ["Location context · review only", locationReason(candidate) || "Not provided"],
    ].forEach(([label, value]) => appendSummaryValue(
      fields,
      label,
      value,
      `write-detail-item${label === "Note to Spritmonitor" ? " write-detail-item--note" : ""}`,
    ));
    if (inputStage) {
      appendSummaryValue(
        fields,
        "Energy suggestion · preview only",
        hasEnergyValue(candidate) ? `${numberLabel(candidate.quantity_kwh, 3)} kWh` : "No suggestion",
        "write-detail-item",
      );
      appendSummaryValue(
        fields,
        "Price suggestion · preview only",
        priceText(candidate) ? formatPrice(candidate) : "No suggestion",
        "write-detail-item",
      );
    }
    target.append(fields);
    if (locationValue(candidate) !== "Not set · not sent") {
      target.append(element("p", "write-details__method", "Location text is sent only when server location sharing is enabled."));
    }
    appendConfirmationMethodology(target, candidate, { manualReview, inputStage });
  }

  function locationValue(candidate) {
    const location = candidate?.location;
    return typeof location === "string" && location.trim() ? location : "Not set · not sent";
  }

  function locationReason(candidate) {
    return typeof candidate?.location_reason === "string"
      ? candidate.location_reason.trim()
      : "";
  }

  function renderLocation(candidate) {
    const panel = element("section", "location-preview");
    panel.setAttribute("aria-label", "Proposed location");
    const heading = element("div", "location-preview__heading");
    heading.append(
      element("span", "location-preview__label", "Location"),
      element("strong", "location-preview__value", locationValue(candidate)),
    );
    panel.append(heading);
    const reason = locationReason(candidate);
    const hasLocation = locationValue(candidate) !== "Not set · not sent";
    panel.append(
      element("p", "location-preview__warning", hasLocation
        ? "Sent only when server location sharing is enabled."
        : "No location value will be sent."),
    );
    if (reason) panel.append(element("p", "location-preview__reason", `Reason: ${reason}`));
    panel.append(
      element("p", "location-preview__warning-detail", "A location may include a geofence name; unknown or mixed locations are omitted."),
      element("p", "location-preview__copy", "The server sends this only when location sharing is enabled."),
    );
    return panel;
  }

  function positionValue(candidate) {
    const position = candidate?.position;
    return typeof position === "string" && position.trim() ? position : "Not set · not sent";
  }

  function hasPosition(candidate) {
    return typeof candidate?.position === "string" && Boolean(candidate.position.trim());
  }

  function positionReason(candidate) {
    return typeof candidate?.position_reason === "string"
      ? candidate.position_reason.trim()
      : "";
  }

  function positionContext(candidate) {
    const context = candidate?.position_context;
    return typeof context === "string" && context.trim() ? context : "";
  }

  function renderGpsPosition(candidate, locationPresent = false) {
    const panel = element("section", "gps-position");
    panel.setAttribute("aria-label", "Proposed GPS coordinates");
    const heading = element("div", "gps-position__heading");
    heading.append(
      element("span", "gps-position__label", "GPS"),
      element("strong", "gps-position__value", positionValue(candidate)),
    );
    panel.append(heading);
    const context = positionContext(candidate);
    if (hasPosition(candidate) && context) {
      const contextLine = element("p", "gps-position__context");
      contextLine.append(element("strong", "", "Location context: "), element("span", "", context));
      panel.append(contextLine, element("p", "gps-position__context-disclosure", "Review only. GPS is sent only with your consent."));
    } else if (hasPosition(candidate)) {
      panel.append(element("p", "gps-position__context-missing", "Location context is unavailable; GPS sharing consent cannot be given."));
    }
    const warning = element("p", "gps-position__warning", locationPresent
      ? "Coordinates can identify a private place; GPS needs separate consent."
      : "Coordinates can identify a private place and may be public.");
    panel.append(warning);
    return panel;
  }

  function setDialogRisk(candidate, message = "", { manualReview = state.manualReviewMode } = {}) {
    const details = [];
    if (message) details.push(message);
    if (manualReview && !hasCompleteCost(candidate)) {
      details.push("Enter a verified total in the vehicle's Spritmonitor currency. A missing or unknown source cost is not €0.");
    } else if (candidate?.measurement_source === "vehicle") {
      details.push(measurementSourceWarning(false));
    }
    if (locationValue(candidate) !== "Not set · not sent") {
      details.push("Location may be public if server sharing is enabled.");
    }
    const risk = el("dialog-risk");
    risk.textContent = details.join(" ");
    risk.hidden = details.length === 0;
  }

  function appendGpsMethodNotes(target, candidate) {
    if (!hasPosition(candidate)) return;
    target.append(
      element("p", "gps-position__warning-detail", "GPS may expose a home when the exact location-name exclusion does not match. Unknown or changed names can expose sensitive coordinates."),
      element("p", "gps-position__copy", positionContext(candidate)
        ? "GPS is sent only when configured and explicitly confirmed."
        : "GPS sharing is unavailable without a location context."),
    );
    const reason = positionReason(candidate);
    if (reason) target.append(element("p", "gps-position__reason", `GPS: ${reason}`));
  }

  function appendGpsPositionConfirmation(target, candidate, allowPositionConsent = false) {
    state.positionConsentInput = null;
    target.replaceChildren();
    target.hidden = !hasPosition(candidate);
    if (!hasPosition(candidate)) return;
    const panel = renderGpsPosition(candidate, locationValue(candidate) !== "Not set · not sent");
    panel.classList.add("gps-position--dialog");
    if (allowPositionConsent && hasPosition(candidate) && positionContext(candidate)) {
      const warning = panel.querySelector(".gps-position__warning");
      warning.id = "gps-position-consent-warning";
      const checkbox = document.createElement("input");
      checkbox.id = "include-position";
      checkbox.type = "checkbox";
      checkbox.checked = false;
      checkbox.setAttribute("aria-describedby", warning.id);
      state.positionConsentInput = checkbox;
      const consent = element("label", "gps-position__consent");
      consent.append(
        checkbox,
        element("span", "", "I confirm these are not from my home or another private place, and consent to include them."),
      );
      panel.append(consent);
    }
    target.append(panel);
    target.hidden = false;
  }

  function chargeTypeExplanation(candidate) {
    const { type, reason } = chargeTypePresentation(candidate);
    const context = type
      ? "Inferred from the charging session details, not a physical measurement."
      : "No AC/DC type could be inferred, so no charge type will be sent.";
    return reason ? `${context} Reason: ${reason}` : context;
  }

  function renderChargeType(candidate) {
    const { type, reason } = chargeTypePresentation(candidate);
    const panel = element("section", `charge-type charge-type--${type ? type.toLowerCase() : "unknown"}`);
    panel.setAttribute("aria-label", "Inferred charge type");
    const heading = element("div", "charge-type__heading");
    heading.append(element("span", "charge-type__label", "Charge type (inferred)"));
    heading.append(element("strong", "charge-type__value", type || "Unknown · not sent"));
    panel.append(heading);
    panel.append(element("p", "charge-type__note", type
      ? "Inferred from the charging session details; this is not a physical measurement."
      : "No AC/DC type could be inferred, so no charge type will be sent."));
    if (reason) {
      const reasonLine = element("p", "charge-type__reason");
      reasonLine.append(element("strong", "", "Reason: "), element("span", "", reason));
      panel.append(reasonLine);
    }
    return panel;
  }

  function renderCost(candidate, manualReview = false) {
    const sourceCost = costPresentation(candidate);
    const cost = manualReview
        ? {
          kind: "incomplete",
          label: "Suggested price · check it",
          value: priceText(candidate) ? formatPrice(candidate) : "No proposed total",
          note: hasCompleteCost(candidate)
            ? "Suggestion only. Enter the total price yourself."
            : `${sourceCost.note} Enter a verified total yourself; blank or zero is not a confirmed €0.`,
        }
      : sourceCost;
    const panel = element("div", `candidate-cost candidate-cost--${cost.kind}`);
    panel.append(element("span", "candidate-cost__label", cost.label));
    panel.append(element("strong", "candidate-cost__value", cost.value));
    if (cost.note) panel.append(element("p", "candidate-cost__note", cost.note));
    return panel;
  }

  function manualReviewAvailable(candidate) {
    return candidate?.manual_review_eligible === true
      && typeof candidate.candidate_id === "string"
      && Boolean(candidate.candidate_id.trim())
      && typeof candidate.write_fingerprint === "string"
      && Boolean(candidate.write_fingerprint.trim())
      && Array.isArray(candidate.sessions)
      && candidate.sessions.length > 0;
  }

  function sourceValue(value) {
    if (value === null || value === undefined || value === "") return "Not provided";
    if (typeof value === "number") return Number.isFinite(value) ? numberLabel(value, 3) : "Not available";
    if (typeof value === "string") return value.trim() || "Not provided";
    if (typeof value === "boolean") return value ? "Yes" : "No";
    return "Not available";
  }

  function renderSplitSessions(candidate) {
    const section = element("section", "split-review");
    section.setAttribute("aria-label", "Split charging sessions from TeslaMate");
    const heading = element("div", "split-review__heading");
    heading.append(
      element("h4", "", "Source segments"),
      element("span", "split-review__origin", "TESLAMATE DETAILS"),
    );
    section.append(heading);

    const warning = element("p", "split-review__warning", "Suggested totals are uncertain. Review every segment and enter the final kWh and total price yourself. This is a manual review only — nothing is automatically corrected or written.");
    section.append(warning);

    const sessions = Array.isArray(candidate.sessions) ? candidate.sessions : [];
    if (!sessions.length) {
      section.append(element("p", "split-review__empty", "No source segments were included. Refresh the preview before continuing."));
      return section;
    }

    const list = element("ol", "split-session-list");
    sessions.forEach((session, index) => {
      const item = session && typeof session === "object" ? session : {};
      const card = element("li", "split-session");
      const top = element("div", "split-session__top");
      const dateRange = `${dateLabel(item.start_date)} – ${dateLabel(item.end_date)}`;
      top.append(element("strong", "split-session__dates", dateRange));
      top.append(element("span", "split-session__number", `TESLAMATE · SEGMENT ${numberLabel(index + 1)}`));
      card.append(top);

      const fields = element("dl", "split-session__fields");
      const energyUsed = sourceValue(item.charge_energy_used);
      const energyAdded = sourceValue(item.charge_energy_added);
      const cost = sourceValue(item.cost);
      [
        ["Address", sourceValue(item.address)],
        ["Energy used", energyUsed === "Not provided" || energyUsed === "Not available" ? energyUsed : `${energyUsed} kWh`],
        ["Energy added", energyAdded === "Not provided" || energyAdded === "Not available" ? energyAdded : `${energyAdded} kWh`],
        ["Reported cost", cost],
      ].forEach(([label, value]) => {
        const row = element("div", "split-session__field");
        row.append(element("dt", "", label), element("dd", "", value));
        fields.append(row);
      });
      card.append(fields);
      list.append(card);
    });
    section.append(list);
    return section;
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
    const manualCandidate = candidate.manual_review_eligible === true;
    const manualReady = manualReviewAvailable(candidate);
    const outcomeStatus = writeOutcomeStatus(candidate);
    const writeOutcomeLocked = Boolean(outcomeStatus);
    const statusEligible = candidate.status === "eligible_for_explicit_write";
    const costReady = hasCompleteCost(candidate);
    const ambiguousZero = candidate.cost_status === "ambiguous_zero";
    const energyReady = hasEnergyValue(candidate);
    const eligible = !manualCandidate && statusEligible && costReady && energyReady;
    const costBlocked = statusEligible && !costReady;
    const energyBlocked = statusEligible && costReady && !energyReady;
    const blocked = !manualCandidate && (candidate.status === "blocked" || costBlocked || energyBlocked);
    const kind = writeOutcomeLocked ? "review" : eligible ? "eligible" : blocked ? "blocked" : "review";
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
    const badgeLabel = writeOutcomeLocked ? writeOutcomeBadge(outcomeStatus) : manualCandidate ? "Manual review" : ambiguousZero ? "Zero or unknown" : costBlocked ? "Costs unclear" : energyBlocked ? "Energy unavailable" : eligible ? "Ready to confirm" : blocked ? "Cannot be processed" : "Needs review";
    const badge = element("span", `candidate-badge candidate-badge--${kind}`, badgeLabel);
    head.append(heading, badge);
    body.append(head);

    const metrics = element("dl", "candidate-metrics candidate-metrics--core");
    appendMetric(metrics, "Odometer", candidate.odometer_km === undefined ? "—" : `${numberLabel(candidate.odometer_km)} km`);
    appendMetric(metrics, "Distance", candidate.trip_km === null || candidate.trip_km === undefined ? "—" : `${numberLabel(candidate.trip_km, 1)} km`);
    appendMetric(metrics, manualCandidate ? "Suggested energy" : "Energy used", hasEnergyValue(candidate) ? `${numberLabel(candidate.quantity_kwh, 3)} kWh` : manualCandidate ? "No suggestion" : "—");
    body.append(metrics);
    if (!manualCandidate && candidate.measurement_source === "vehicle") {
      body.append(element("p", "candidate-source-note", measurementSourceWarning(false)));
    }
    body.append(renderCost(candidate, manualCandidate));

    if (locationValue(candidate) !== "Not set · not sent") {
      body.append(element("p", "candidate-privacy-note", hasPosition(candidate)
        ? "Location may be public; GPS needs separate consent."
        : "Location may be public if server sharing is enabled."));
    }
    if (hasPosition(candidate)) {
      const gps = renderGpsPosition(candidate, locationValue(candidate) !== "Not set · not sent");
      gps.classList.add("gps-position--card");
      body.append(gps);
    }

    if (candidate.status === "review_required") {
      body.append(element(
        "p",
        "candidate-distance-note",
        "Distance is provisional; it is recalculated after an earlier entry is written.",
      ));
    }

    const trailerPeriod = renderTrailerPeriod(candidate);
    const groupGrowth = renderGroupGrowth(candidate);

    const reasons = Array.isArray(candidate.reasons) ? candidate.reasons.slice() : [];
    if (candidate.reason) reasons.unshift(candidate.reason);

    const extraDetails = disclosure("More details", "candidate-details");
    extraDetails.content.append(
      renderSessionSignals(candidate),
      renderChargeType(candidate),
      renderEntryType(candidate),
      renderMeasurementSource(candidate, manualCandidate),
      renderProposedNote(candidate, manualCandidate),
      renderLocation(candidate),
      element("p", "session-signals__note", sessionSignalExplanation()),
    );
    appendChargingPowerReason(extraDetails.content, candidate);
    appendGpsMethodNotes(extraDetails.content, candidate);
    if (manualCandidate) extraDetails.content.append(renderSplitSessions(candidate));
    if (trailerPeriod) extraDetails.content.append(trailerPeriod);
    if (groupGrowth) extraDetails.content.append(groupGrowth);
    if (reasons.length) {
      const list = element("ul", "candidate-reasons");
      const visibleReason = blocked && !costBlocked ? translatedReason(reasons[0]) : "";
      [...new Set(reasons.map(translatedReason))]
        .filter((reason) => reason && reason !== visibleReason)
        .forEach((reason) => list.append(element("li", "", reason)));
      if (list.children.length) extraDetails.content.append(list);
    }
    body.append(extraDetails.details);

    if (writeOutcomeLocked) {
      body.append(element("p", "candidate-saved-note", writeOutcomeCardNote(outcomeStatus)));
    } else if (manualReady || (eligible && candidate.candidate_id)) {
      const actions = element("div", "candidate-actions");
      const label = element("label", "candidate-confirm");
      const checkbox = document.createElement("input");
      checkbox.type = "checkbox";
      checkbox.addEventListener("change", updateWriteGates);
      label.append(checkbox, element("span", "", manualCandidate
        ? "I checked the source segments and will enter the totals."
        : "I am ready to review this entry."));
      const writeButton = element("button", "button button--write candidate-write", manualCandidate ? "Enter totals" : "Confirm entry");
      writeButton.type = "button";
      writeButton.dataset.candidateId = candidate.candidate_id;
      writeButton.dataset.manualReview = String(manualCandidate);
      writeButton.disabled = true;
      writeButton.append(element("span", "", "↗"));
      writeButton.addEventListener("click", () => manualCandidate ? openManualReview(candidate) : openConfirmation(candidate));
      actions.append(label, writeButton);
      body.append(actions);
      const note = element("p", "write-gate-note", manualCandidate
        ? "Review the source segments before entering totals."
        : "Enter the token above to continue.");
      body.append(note);
    } else if (manualCandidate) {
      body.append(element("p", "candidate-cost-block-note", "Manual review is unavailable. Refresh the preview."));
    } else if (blocked && reasons.length && !costBlocked) {
      body.append(element("p", "candidate-cost-block-note", translatedReason(reasons[0])));
    } else if (energyBlocked) {
      body.append(element("p", "candidate-cost-block-note", "TeslaMate energy is missing for this incomplete session group."));
    } else if (candidate.write_status?.status) {
      body.append(element("p", "candidate-session", `Write attempt: ${candidate.write_status.status}.`));
    }

    card.append(body);
    return card;
  }

  function updatePreviewPagination() {
    const target = el("candidate-pagination");
    target.replaceChildren();
    const ordered = state.previewOrderedItems;
    const total = state.previewOrderedItems.length;
    const shown = state.previewVisibleCount;
    if (!total) return;

    target.append(element("span", "pagination-status", `Showing ${numberLabel(shown)} of ${numberLabel(total)} sessions`));
    if (shown < total) {
      const button = element("button", "button button--quiet pagination-button", `Show ${numberLabel(Math.min(PAGE_SIZE, total - shown))} more sessions`);
      button.type = "button";
      button.setAttribute("aria-controls", "candidate-list");
      button.addEventListener("click", () => {
        if (state.previewOrderedItems !== ordered) return;
        const nextCount = Math.min(state.previewVisibleCount + PAGE_SIZE, state.previewOrderedItems.length);
        state.previewOrderedItems.slice(state.previewVisibleCount, nextCount)
          .forEach((candidate) => el("candidate-list").append(renderCandidate(candidate)));
        state.previewVisibleCount = nextCount;
        updatePreviewPagination();
      });
      target.append(button);
    }
  }

  function renderPreview(payload) {
    state.preview = payload;
    const items = Array.isArray(payload?.items) ? payload.items : [];
    const ordered = items.slice().sort((a, b) => {
      const rank = (item) => item.manual_review_eligible === true || item.status === "review_required" ? 1 : item.status === "eligible_for_explicit_write" ? 0 : 2;
      return rank(a) - rank(b);
    });
    state.previewOrderedItems = ordered;
    state.previewVisibleCount = Math.min(PAGE_SIZE, ordered.length);
    el("new-session-count").textContent = numberLabel(items.length);
    renderAlerts(payload);
    renderSummary(items);
    const list = el("candidate-list");
    list.replaceChildren();
    el("candidate-pagination").replaceChildren();
    if (!ordered.length) {
      const empty = element("div", "empty-state");
      empty.append(element("span", "empty-state__mark", "✓"));
      empty.append(element("strong", "", "No new sessions found"));
      empty.append(element("span", "", "There are no entries to review right now."));
      list.append(empty);
    } else {
      ordered.slice(0, PAGE_SIZE).forEach((candidate) => list.append(renderCandidate(candidate)));
      updatePreviewPagination();
    }
    el("preview-status").textContent = `Updated at ${new Intl.DateTimeFormat(currentLocale(), { hour: "2-digit", minute: "2-digit" }).format(new Date())} · ${numberLabel(items.length)} ${items.length === 1 ? "session" : "sessions"}`;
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

  function isExplicitReconciliationDifference(item) {
    const differences = Array.isArray(item?.differences) ? item.differences : [];
    return differences.some((difference) => {
      const interpretation = typeof difference?.interpretation === "string"
        ? difference.interpretation.trim()
        : "";
      return /^(?:difference exceeds the explicit\b|date matches any exact session start\/end date\b|odometer identity uses nearest whole km\b)/i
        .test(interpretation);
    });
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

  function setReconciliationButton(label) {
    const button = el("refresh-reconciliation");
    const text = button.querySelector("span");
    if (text) text.textContent = label;
    else button.textContent = label;
    const action = label.replace(/ comparison(?:…)?$/i, "");
    button.setAttribute("aria-label", `${action} Spritmonitor comparison`);
  }

  function updateReconciliationPagination(list, items, shown, filter) {
    const total = items.length;
    const pagination = element("div", "list-pagination");
    pagination.setAttribute("role", "status");
    pagination.setAttribute("aria-live", "polite");
    let visibleCount = shown;
    const refresh = () => {
      pagination.replaceChildren(element("span", "pagination-status", filter === "possible"
        ? `Showing ${numberLabel(visibleCount)} of ${numberLabel(total)} entries with possible differences`
        : `Showing ${numberLabel(visibleCount)} of ${numberLabel(total)} entries`));
      if (visibleCount >= total) return;
      const button = element("button", "button button--quiet pagination-button", `Show ${numberLabel(Math.min(PAGE_SIZE, total - visibleCount))} more records`);
      button.type = "button";
      button.setAttribute("aria-controls", "reconciliation-content");
      button.addEventListener("click", () => {
        if (state.reconciliationList !== list) return;
        const start = visibleCount;
        visibleCount = Math.min(start + PAGE_SIZE, total);
        items.slice(start, visibleCount)
          .forEach((item, index) => list.append(renderReconciliationItem(item, start + index)));
        state.reconciliationVisibleCount = visibleCount;
        refresh();
      });
      pagination.append(button);
    };
    refresh();
    return pagination;
  }

  function renderReconciliation(payload) {
    const content = el("reconciliation-content");
    const items = Array.isArray(payload.items) ? payload.items : [];
    const possibleDifferences = items.filter(isExplicitReconciliationDifference);
    const visibleItems = state.reconciliationFilter === "possible" ? possibleDifferences : items;
    el("existing-entry-count").textContent = numberLabel(items.length);
    el("possible-difference-count").textContent = numberLabel(possibleDifferences.length);
    el("all-entry-count").textContent = numberLabel(items.length);
    el("reconciliation-filters").hidden = false;
    el("filter-possible-differences").setAttribute("aria-pressed", String(state.reconciliationFilter === "possible"));
    el("filter-all-entries").setAttribute("aria-pressed", String(state.reconciliationFilter === "all"));
    content.replaceChildren();
    const warningSummary = renderWarningSummary(Array.isArray(payload.warnings) ? payload.warnings : []);
    if (warningSummary) content.append(warningSummary);

    if (!items.length) {
      state.reconciliationList = null;
      const empty = element("div", "empty-state reconciliation-empty");
      empty.append(element("span", "empty-state__mark", "↔"));
      empty.append(element("strong", "", "No records returned"));
      empty.append(element("span", "", "The comparison response did not include any Spritmonitor records."));
      content.append(empty);
    } else if (!visibleItems.length) {
      state.reconciliationList = null;
      const empty = element("div", "empty-state reconciliation-empty");
      empty.append(element("span", "empty-state__mark", "↔"));
      empty.append(element("strong", "", "No possible differences identified"));
      empty.append(element("span", "", "No comparable differences were identified from the returned details. This does not confirm that records are identical. Choose All entries to review ambiguous, unmatched or unverified records."));
      content.append(empty);
    } else {
      const list = element("div", "reconciliation-list");
      state.reconciliationList = list;
      state.reconciliationVisibleCount = Math.min(PAGE_SIZE, visibleItems.length);
      visibleItems.slice(0, PAGE_SIZE).forEach((item, index) => list.append(renderReconciliationItem(item, index)));
      content.append(list);
      const pagination = updateReconciliationPagination(list, visibleItems, state.reconciliationVisibleCount, state.reconciliationFilter);
      content.append(pagination);
    }
    content.setAttribute("aria-busy", "false");
    el("reconciliation-status").textContent = `Updated at ${new Intl.DateTimeFormat(currentLocale(), { hour: "2-digit", minute: "2-digit" }).format(new Date())} · ${numberLabel(items.length)} ${items.length === 1 ? "record" : "records"} returned · ${numberLabel(possibleDifferences.length)} with possible differences`;
    setReconciliationButton("Refresh comparison");
    updatePriceCorrectionTargets(items);
  }

  function exactFuelingId(value) {
    if (typeof value === "number") return Number.isSafeInteger(value) && value > 0 ? value : null;
    if (typeof value !== "string" || !/^\d+$/.test(value.trim())) return null;
    const parsed = Number(value.trim());
    return Number.isSafeInteger(parsed) && parsed > 0 ? parsed : null;
  }

  function priceCorrectionRecords(items) {
    const seen = new Set();
    return items.flatMap((item) => {
      const record = item?.spritmonitor && typeof item.spritmonitor === "object" ? item.spritmonitor : null;
      const id = exactFuelingId(record?.id);
      if (id === null || seen.has(id)) return [];
      seen.add(id);
      return [{ id, record }];
    });
  }

  function clearPriceCorrectionReview() {
    state.priceCorrectionPlan = null;
    el("price-update-review").hidden = true;
    el("price-update-target-summary").replaceChildren();
    el("price-update-record-summary").replaceChildren();
    el("price-update-backup-summary").replaceChildren();
    el("price-update-before-after").replaceChildren();
    el("price-update-source-fields").replaceChildren();
    el("price-update-query-parameters").replaceChildren();
    el("price-update-payload-fields").replaceChildren();
    el("price-update-payload-section").hidden = true;
    el("price-update-risks").replaceChildren();
    el("price-update-backup-time").textContent = "";
    el("price-update-server-warning").textContent = "";
    el("price-update-raw-details").open = false;
    state.priceCorrectionRawReviewed = false;
    el("price-update-risk-ack").checked = false;
  }

  function priceCorrectionStatus(message, kind = "info") {
    const status = el("price-update-status");
    status.textContent = message;
    status.dataset.kind = kind;
  }

  function updatePriceCorrectionTargets(items) {
    const select = el("price-update-record");
    const previousValue = select.value;
    const records = priceCorrectionRecords(items);
    select.replaceChildren();
    select.append(element("option", "", records.length ? "Choose an exact record ID" : "No record with a valid ID is available"));
    select.firstElementChild.value = "";
    records.forEach(({ id, record }) => {
      const option = element("option", "", `ID ${id} · ${comparisonValue(record.date)} · odometer ${comparisonValue(record.odometer)} · current cost ${comparisonValue(record.cost)}`);
      option.value = String(id);
      select.append(option);
    });
    // A refreshed comparison is a new basis for any future update. Never keep a
    // target or preview selected across that boundary.
    select.value = "";
    if (previousValue && records.some(({ id }) => String(id) === previousValue)) {
      priceCorrectionStatus("Comparison refreshed. Select the exact record again and request a new preview.");
    }
    if (state.priceCorrectionPlan) clearPriceCorrectionReview();
    updatePriceCorrectionUi();
  }

  function updatePriceCorrectionUi() {
    const begin = el("begin-price-update");
    const workspace = el("price-update-workspace");
    const select = el("price-update-record");
    const price = el("price-update-price");
    const preview = el("price-update-preview");
    const busy = state.priceCorrectionPreviewing || state.priceCorrectionConfirming || state.reconciliationLoading;
    const records = priceCorrectionRecords(Array.isArray(state.reconciliation?.items) ? state.reconciliation.items : []);
    const hasSelectedRecord = exactFuelingId(select.value) !== null
      && records.some(({ id }) => String(id) === select.value);
    const validPrice = /^(?:0|[1-9]\d*)(?:\.\d+)?$/.test(price.value.trim());

    begin.setAttribute("aria-expanded", String(state.priceCorrectionOpen));
    begin.textContent = state.priceCorrectionOpen ? "Close price correction" : "Open price correction";
    begin.disabled = state.priceCorrectionPreviewing || state.priceCorrectionConfirming;
    workspace.hidden = !state.priceCorrectionOpen;
    const comparisonUnavailable = !state.priceCorrectionComparisonReady;
    select.disabled = state.priceCorrectionLocked || busy || comparisonUnavailable || records.length === 0;
    price.disabled = state.priceCorrectionLocked || busy || comparisonUnavailable || records.length === 0;
    preview.disabled = state.priceCorrectionLocked || busy || comparisonUnavailable || !hasSelectedRecord || !validPrice;
    el("price-update-risk-ack").disabled = !state.priceCorrectionPlan || !state.priceCorrectionRawReviewed
      || state.priceCorrectionLocked || busy;
    el("cancel-price-update").disabled = !state.priceCorrectionPlan || state.priceCorrectionConfirming;
    el("confirm-price-update").disabled = !state.priceCorrectionPlan
      || state.priceCorrectionLocked
      || busy
      || !state.priceCorrectionRawReviewed
      || !el("price-update-risk-ack").checked;
  }

  function cancelPriceCorrectionPreview() {
    if (!state.priceCorrectionPlan || state.priceCorrectionConfirming) return;
    clearPriceCorrectionReview();
    priceCorrectionStatus("Preview cancelled. No price change was sent.");
    updatePriceCorrectionUi();
  }

  function addPriceCorrectionField(target, label, value) {
    const row = element("div", "price-update__field");
    row.append(element("dt", "", label), element("dd", "", value));
    target.append(row);
  }

  function exactValueText(value) {
    if (value === undefined) return "omitted (key absent)";
    const serialized = JSON.stringify(value);
    return serialized === undefined ? String(value) : serialized;
  }

  function renderPriceUpdateTable(target, caption, headers, rows) {
    const table = element("table", "price-update__table");
    table.append(element("caption", "", caption));
    const head = element("thead", "");
    const headRow = element("tr", "");
    headers.forEach((label) => {
      const cell = element("th", "", label);
      cell.setAttribute("scope", "col");
      headRow.append(cell);
    });
    head.append(headRow);
    const body = element("tbody", "");
    rows.forEach((values) => {
      const row = element("tr", "price-update__source-row");
      values.forEach((value, index) => {
        if (index === 0) {
          const cell = element("th", "", value);
          cell.setAttribute("scope", "row");
          row.append(cell);
        } else {
          const cell = element("td", "");
          cell.append(element("code", "", value));
          row.append(cell);
        }
      });
      body.append(row);
    });
    table.append(head, body);
    target.replaceChildren(table);
  }

  function renderPriceCorrectionRisks(risks) {
    const target = el("price-update-risks");
    target.replaceChildren();
    risks.forEach((risk) => {
      const item = element("li", "price-update__risk");
      item.append(element("strong", "price-update__risk-code", risk.code));
      item.append(element("p", "price-update__risk-detail", risk.detail));
      if (Array.isArray(risk.fields)) {
        const fields = element("ul", "price-update__risk-fields");
        risk.fields.forEach((field) => fields.append(element("li", "", exactValueText(field))));
        item.append(fields);
      }
      const extra = Object.entries(risk).filter(([key]) => !["code", "detail", "fields"].includes(key));
      if (extra.length) {
        const details = element("dl", "price-update__risk-extra");
        extra.forEach(([key, value]) => details.append(
          element("dt", "", key),
          element("dd", "", exactValueText(value)),
        ));
        item.append(details);
      }
      target.append(item);
    });
  }

  function validUpdateTarget(target, fuelingId) {
    if (!target || typeof target !== "object" || Array.isArray(target)) return false;
    const positiveInteger = (value) => typeof value === "number" && Number.isSafeInteger(value) && value > 0;
    const origin = target.api_origin;
    const base = target.api_base_url;
    return positiveInteger(target.vehicle_id)
      && positiveInteger(target.tank_id)
      && target.fueling_id === fuelingId
      && typeof origin === "string"
      && /^https:\/\/[^/?#@\s]+$/i.test(origin)
      && typeof base === "string"
      && /^https:\/\/[^?#@\s]+$/i.test(base)
      && (base === origin || base.startsWith(`${origin}/`));
  }

  function queryParameterValue(value) {
    if (value === null) return "None";
    if (typeof value === "string") return value;
    if (typeof value === "boolean") return value ? "True" : "False";
    if (typeof value === "number" && Number.isFinite(value)) return String(value);
    return null;
  }

  function queryParametersMatchPayload(parameters, payload) {
    if (!payload || typeof payload !== "object" || Array.isArray(payload)) return false;
    const payloadEntries = Object.entries(payload);
    if (payloadEntries.length !== parameters.length) return false;
    const seen = new Set();
    return parameters.every(({ name, value }) => {
      if (seen.has(name) || !Object.prototype.hasOwnProperty.call(payload, name)) return false;
      seen.add(name);
      return queryParameterValue(payload[name]) === value;
    });
  }

  function validQueryParameters(parameters) {
    if (!Array.isArray(parameters) || !parameters.length) return false;
    const seen = new Set();
    return parameters.every((parameter) => {
      if (!parameter || typeof parameter !== "object" || Array.isArray(parameter)
        || typeof parameter.name !== "string" || !parameter.name.trim()
        || typeof parameter.value !== "string" || seen.has(parameter.name)) return false;
      seen.add(parameter.name);
      return true;
    });
  }

  function renderPriceCorrectionPlan(result, fuelingId) {
    const record = result.record;
    const target = el("price-update-target-summary");
    target.replaceChildren();
    [
      ["Vehicle ID", String(result.target.vehicle_id)],
      ["Tank ID", String(result.target.tank_id)],
      ["Fueling ID", String(result.target.fueling_id)],
      ["API origin", result.target.api_origin],
      ["API base URL", result.target.api_base_url],
    ].forEach(([label, value]) => addPriceCorrectionField(target, label, value));

    const summary = el("price-update-record-summary");
    summary.replaceChildren();
    [
      ["Selected record ID", String(fuelingId)],
      ["Date", comparisonValue(record.date)],
      ["Odometer", comparisonValue(record.odometer)],
      ["Stored price", comparisonValue(record.old_price)],
      ["Corrected price", comparisonValue(record.new_price)],
      ["Currency ID", comparisonValue(record.currencyid)],
    ].forEach(([label, value]) => addPriceCorrectionField(summary, label, value));

    const backupSummary = el("price-update-backup-summary");
    backupSummary.replaceChildren();
    [
      ["Backup bundle", result.backup.bundle],
      ["Manifest SHA-256", result.backup.manifest_sha256],
    ].forEach(([label, value]) => addPriceCorrectionField(backupSummary, label, value));

    const beforeAfter = el("price-update-before-after");
    beforeAfter.replaceChildren();
    [
      ["Date", comparisonValue(result.before_after.date)],
      ["Odometer", comparisonValue(result.before_after.odometer)],
      ["Stored price", comparisonValue(result.before_after.old_price)],
      ["Corrected price", comparisonValue(result.before_after.new_price)],
      ["Currency ID", comparisonValue(result.before_after.currencyid)],
    ].forEach(([label, value]) => addPriceCorrectionField(beforeAfter, label, value));

    const sourceFields = Object.entries(result.before_after.fields).map(([key, change]) => [
      key,
      exactValueText(change.before),
      change.representable === true
        ? exactValueText(change.after)
        : `Omitted from request (server after: ${exactValueText(change.after)})`,
      exactValueText(change.selected),
      exactValueText(change.representable),
    ]);
    renderPriceUpdateTable(
      el("price-update-source-fields"),
      "Complete source-field comparison returned by the server",
      ["Source field", "Before", "After / omitted", "Selected for change", "Representable"],
      sourceFields,
    );
    const queryRows = result.query_parameters.map(({ name, value }) => [
      name,
      value,
      value === "" ? "Empty string · explicitly sent" : "String value · sent",
    ]);
    renderPriceUpdateTable(
      el("price-update-query-parameters"),
      "Every exact query parameter returned by the server",
      ["Parameter name", "Exact encoded string", "Presence"],
      queryRows,
    );
    const payloadSection = el("price-update-payload-section");
    payloadSection.hidden = !Object.prototype.hasOwnProperty.call(result, "payload");
    if (!payloadSection.hidden) {
      const payloadRows = Object.entries(result.payload).map(([key, value]) => [key, exactValueText(value)]);
      renderPriceUpdateTable(
        el("price-update-payload-fields"),
        "Typed payload values (not the exact encoded query)",
        ["Payload key", "JSON value"],
        payloadRows,
      );
    }
    renderPriceCorrectionRisks(result.risks);
    el("price-update-backup-time").textContent = result.backup.created_at_utc;
    el("price-update-server-warning").textContent = result.warning;
    el("price-update-raw-details").open = false;
    state.priceCorrectionRawReviewed = false;
    el("price-update-review").hidden = false;
    state.priceCorrectionPlan = {
      plan_id: result.plan_id,
      fingerprint: result.fingerprint,
      fueling_id: fuelingId,
    };
    el("price-update-risk-ack").checked = false;
  }

  function priceCorrectionPreviewError(error) {
    const text = String(error?.message || "");
    if (text.includes("HTTP 403")) return "This action is limited to admins. No price change was confirmed.";
    if (text.includes("Enter your API token")) return "Enter your admin API token above to request a preview. No price change was confirmed.";
    if (text.includes("HTTP 401")) return "Admin authentication is required. Check your API token; no price change was confirmed.";
    if (/backup/i.test(text)) return "The server did not verify a backup. Do not confirm this change. Check backup status, then reload the comparison.";
    if (text.includes("HTTP 409")) return "This preview is out of date. Reload the comparison and request a new preview before continuing.";
    if (/incomplete update preview|selected record changed while the preview|target or exact query_parameters/i.test(text)) {
      if (/target or exact query_parameters/i.test(text)) {
        return "The preview is missing the destination or exact request values. No price change can be confirmed; reload the comparison and ask an admin to check the service response.";
      }
      return "The server preview was incomplete or no longer matches your selection. No update can be confirmed; refresh the comparison and try again.";
    }
    return "A safe preview could not be created. No price change was confirmed. Check the exact record and try again.";
  }

  function verifiedPriceBackup(backup) {
    return Boolean(backup && typeof backup === "object" && !Array.isArray(backup)
      && typeof backup.bundle === "string" && backup.bundle.trim()
      && typeof backup.created_at_utc === "string" && backup.created_at_utc.trim()
      && Number.isFinite(Date.parse(backup.created_at_utc))
      && typeof backup.manifest_sha256 === "string" && /^[0-9a-f]{64}$/i.test(backup.manifest_sha256)
      && Array.isArray(backup.backup_record_fields)
      && backup.backup_record_fields.every((field) => typeof field === "string")
      && Number.isSafeInteger(backup.backup_record_field_count)
      && backup.backup_record_field_count > 0
      && backup.backup_record_field_count === backup.backup_record_fields.length
      && typeof backup.privacy_filtering_detected === "boolean"
      && Array.isArray(backup.privacy_indicators)
      && backup.privacy_indicators.every((indicator) => typeof indicator === "string")
      && backup.hidden_fields_can_be_verified === false);
  }

  async function previewPriceCorrection(event) {
    event.preventDefault();
    if (state.priceCorrectionLocked || state.priceCorrectionPreviewing || state.priceCorrectionConfirming) return;
    const fuelingId = exactFuelingId(el("price-update-record").value);
    const records = priceCorrectionRecords(Array.isArray(state.reconciliation?.items) ? state.reconciliation.items : []);
    const selected = records.find(({ id }) => id === fuelingId);
    const price = el("price-update-price").value.trim();
    if (!state.priceCorrectionComparisonReady || !selected || !/^(?:0|[1-9]\d*)(?:\.\d+)?$/.test(price)) {
      priceCorrectionStatus("Choose an exact record ID and enter a total price using a full stop for decimals.", "error");
      return;
    }
    clearPriceCorrectionReview();
    state.priceCorrectionPreviewing = true;
    priceCorrectionStatus("Checking this exact record and creating a verified backup…");
    updatePriceCorrectionUi();
    try {
      const result = await request("/api/v1/updates/preview", {
        method: "POST",
        body: JSON.stringify({ fueling_id: fuelingId, price }),
      });
      const backup = result?.backup;
      const record = result?.record;
      const requiredRecordValues = ["date", "odometer", "old_price", "new_price", "currencyid"];
      const backupReady = verifiedPriceBackup(backup);
      const targetReady = validUpdateTarget(result?.target, fuelingId);
      const queryParametersReady = validQueryParameters(result?.query_parameters);
      const recordReady = record && typeof record === "object"
        && !Array.isArray(record)
        && exactFuelingId(record.fueling_id) === fuelingId
        && String(record.new_price) === price
        && requiredRecordValues.every((key) => record[key] !== null && record[key] !== undefined && record[key] !== "");
      if (!backupReady) throw new Error("The verified backup metadata is missing or incomplete in the preview response.");
      if (!targetReady || !queryParametersReady) {
        throw new Error("The server preview is missing a complete target or exact query_parameters.");
      }
      const sourceFieldChangesReady = result?.before_after?.fields
        && typeof result.before_after.fields === "object"
        && !Array.isArray(result.before_after.fields)
        && Object.entries(result.before_after.fields).every(([, change]) => change
          && typeof change === "object" && !Array.isArray(change)
          && Object.prototype.hasOwnProperty.call(change, "before")
          && Object.prototype.hasOwnProperty.call(change, "after")
          && typeof change.selected === "boolean"
          && typeof change.representable === "boolean");
      const beforeAfterReady = result?.before_after && typeof result.before_after === "object"
        && !Array.isArray(result.before_after)
        && ["date", "odometer", "old_price", "new_price", "currencyid", "fields"]
          .every((key) => Object.prototype.hasOwnProperty.call(result.before_after, key))
        && sourceFieldChangesReady
        && String(result.before_after.new_price) === price
        && record && String(record.date) === String(result.before_after.date)
        && String(record.odometer) === String(result.before_after.odometer)
        && String(record.old_price) === String(result.before_after.old_price)
        && String(record.currencyid) === String(result.before_after.currencyid);
      const payloadPresent = Object.prototype.hasOwnProperty.call(result, "payload");
      const payloadReady = !payloadPresent || (result.payload && typeof result.payload === "object"
        && !Array.isArray(result.payload)
        && result.payload.price === price
        && result.payload.pricetype === 0);
      const payloadMatchesQuery = !payloadPresent
        || (payloadReady && queryParametersMatchPayload(result.query_parameters, result.payload));
      const risksReady = Array.isArray(result?.risks) && result.risks.length > 0
        && result.risks.every((risk) => risk && typeof risk === "object" && !Array.isArray(risk)
          && typeof risk.code === "string" && Boolean(risk.code.trim())
          && typeof risk.detail === "string" && Boolean(risk.detail.trim())
          && (!Object.prototype.hasOwnProperty.call(risk, "fields")
            || (Array.isArray(risk.fields) && risk.fields.every((field) => typeof field === "string"))));
      const warningReady = typeof result?.warning === "string" && Boolean(result.warning.trim());
      if (typeof result?.plan_id !== "string" || !result.plan_id
        || typeof result?.fingerprint !== "string" || !result.fingerprint
        || !recordReady || !risksReady || !beforeAfterReady || !payloadReady || !payloadMatchesQuery || !warningReady) {
        throw new Error("The server returned an incomplete update preview.");
      }
      // Guard against a refresh or selection change while the request was in flight.
      if (exactFuelingId(el("price-update-record").value) !== fuelingId
        || el("price-update-price").value.trim() !== price
        || !priceCorrectionRecords(Array.isArray(state.reconciliation?.items) ? state.reconciliation.items : []).some(({ id }) => id === fuelingId)) {
        throw new Error("The selected record changed while the preview was being created.");
      }
      renderPriceCorrectionPlan(result, fuelingId);
      priceCorrectionStatus(`Preview ready for exact record ID ${fuelingId}. No change has been made.`);
    } catch (error) {
      clearPriceCorrectionReview();
      priceCorrectionStatus(priceCorrectionPreviewError(error), "error");
      if (String(error?.message || "").includes("HTTP 409")) {
        state.priceCorrectionComparisonReady = false;
      }
    } finally {
      state.priceCorrectionPreviewing = false;
      updatePriceCorrectionUi();
    }
  }

  async function confirmPriceCorrection() {
    const plan = state.priceCorrectionPlan;
    if (!plan || state.priceCorrectionLocked || state.priceCorrectionConfirming
      || !state.priceCorrectionRawReviewed
      || el("price-update-risk-ack").checked !== true) return;

    // Lock before the request: after any attempted confirmation, an unknown
    // outcome must never offer a retry from this page.
    state.priceCorrectionLocked = true;
    state.priceCorrectionConfirming = true;
    state.priceCorrectionPlan = null;
    priceCorrectionStatus("Sending this one-time confirmation… Keep this page open.");
    updatePriceCorrectionUi();
    let result = null;
    let failure = false;
    try {
      result = await request("/api/v1/updates/confirm", {
        method: "POST",
        body: JSON.stringify({ plan_id: plan.plan_id, fingerprint: plan.fingerprint, confirm: true, risk_ack: true }),
      });
    } catch {
      failure = true;
    }

    // Refresh the comparison after every confirmation attempt. Even a successful
    // HTTP response is not a substitute for checking the stored Spritmonitor row.
    const comparisonRefreshed = await loadReconciliation();
    state.priceCorrectionConfirming = false;
    const resultStatus = result?.status === undefined || result?.status === null
      ? ""
      : String(result.status).toLowerCase();
    const returnedUnknown = Boolean(resultStatus)
      && !["updated", "succeeded", "succeeded_unverified", "success", "confirmed", "ok"].includes(resultStatus);
    if (failure || returnedUnknown || (!comparisonRefreshed && resultStatus !== "succeeded_unverified")) {
      priceCorrectionStatus("We could not verify whether the price changed. Check the existing entry in Spritmonitor and do not retry this update.", "error");
    } else if (resultStatus === "succeeded_unverified") {
      const refreshNote = comparisonRefreshed ? "" : " The comparison could not be refreshed.";
      priceCorrectionStatus(`Visible fields matched after the update; hidden or unreturned fields could not be verified.${refreshNote} Check Spritmonitor directly and do not retry this consumed update plan.`, "info");
    } else {
      priceCorrectionStatus("Confirmation response received and comparison refreshed. Check the existing entry in Spritmonitor; do not submit this update again.", "success");
    }
    el("price-update-review").hidden = true;
    updatePriceCorrectionUi();
  }

  function togglePriceCorrection() {
    state.priceCorrectionOpen = !state.priceCorrectionOpen;
    if (!state.priceCorrectionOpen && state.priceCorrectionPlan) {
      cancelPriceCorrectionPreview();
      priceCorrectionStatus("Preview cancelled. No price change was sent.");
    }
    updatePriceCorrectionUi();
    if (state.priceCorrectionOpen && !state.reconciliation && !state.reconciliationLoading) loadReconciliation();
  }

  function priceCorrectionInputChanged() {
    if (state.priceCorrectionPlan && !state.priceCorrectionPreviewing && !state.priceCorrectionConfirming) {
      clearPriceCorrectionReview();
      priceCorrectionStatus("The selection changed. Request a new preview before confirming.");
    }
    updatePriceCorrectionUi();
  }

  function priceCorrectionRawDetailsToggled(event) {
    if (event.currentTarget.open && state.priceCorrectionPlan) {
      state.priceCorrectionRawReviewed = true;
    }
    updatePriceCorrectionUi();
  }

  function setReconciliationFilter(filter) {
    if (!state.reconciliation || !["possible", "all"].includes(filter)) return;
    state.reconciliationFilter = filter;
    renderReconciliation(state.reconciliation);
  }

  function activateDashboardTab(tabName, { focus = false } = {}) {
    const isNew = tabName === "new";
    const tab = el(isNew ? "new-sessions-tab" : "existing-entries-tab");
    const otherTab = el(isNew ? "existing-entries-tab" : "new-sessions-tab");
    const panel = el(isNew ? "preview" : "comparison");
    const otherPanel = el(isNew ? "comparison" : "preview");
    state.activeDashboardTab = tabName;
    tab.setAttribute("aria-selected", "true");
    tab.setAttribute("tabindex", "0");
    tab.classList.add("is-active");
    otherTab.setAttribute("aria-selected", "false");
    otherTab.setAttribute("tabindex", "-1");
    otherTab.classList.remove("is-active");
    panel.hidden = false;
    otherPanel.hidden = true;
    if (focus) tab.focus();
    if (!isNew && !state.reconciliation && !state.reconciliationLoading) loadReconciliation();
  }

  function handleDashboardTabKeydown(event) {
    const current = event.currentTarget.id === "new-sessions-tab" ? "new" : "existing";
    const next = current === "new" ? "existing" : "new";
    if (event.key === "ArrowRight") {
      event.preventDefault();
      activateDashboardTab(next, { focus: true });
    } else if (event.key === "ArrowLeft") {
      event.preventDefault();
      activateDashboardTab(next, { focus: true });
    } else if (event.key === "Home") {
      event.preventDefault();
      activateDashboardTab("new", { focus: true });
    } else if (event.key === "End") {
      event.preventDefault();
      activateDashboardTab("existing", { focus: true });
    }
  }

  async function loadReconciliation() {
    if (state.reconciliationLoading) return false;
    state.reconciliationLoading = true;
    state.priceCorrectionComparisonReady = false;
    if (state.priceCorrectionPlan) {
      clearPriceCorrectionReview();
      priceCorrectionStatus("Comparison refresh started. Request a fresh preview after it finishes.");
    }
    updatePriceCorrectionUi();
    const button = el("refresh-reconciliation");
    const content = el("reconciliation-content");
    const status = el("reconciliation-status");
    button.disabled = true;
    button.classList.add("is-loading");
    setReconciliationButton(state.reconciliation ? "Refreshing comparison…" : "Loading comparison…");
    content.setAttribute("aria-busy", "true");
    status.textContent = state.reconciliation ? "Refreshing comparison…" : "Loading comparison…";
    if (!state.reconciliation) {
      content.replaceChildren(element("div", "loading-state", "Loading existing records…"));
      const loading = content.firstElementChild;
      loading.prepend(element("span", "spinner"));
      loading.firstElementChild.setAttribute("aria-hidden", "true");
    }

    let loaded = false;
    try {
      const payload = await request("/api/v1/reconciliation");
      if (!Array.isArray(payload?.items)) throw new Error("The server returned an invalid comparison response.");
      state.reconciliation = payload;
      state.priceCorrectionComparisonReady = true;
      renderReconciliation(payload);
      loaded = true;
    } catch (error) {
      const message = humanApiError(error, "Loading the comparison");
      content.setAttribute("aria-busy", "false");
      if (state.reconciliation) {
        renderReconciliation(state.reconciliation);
        state.priceCorrectionComparisonReady = false;
        updatePriceCorrectionUi();
        status.textContent = "Refresh failed · showing the last successful comparison";
        content.prepend(element("div", "notice notice--error", `Could not refresh the comparison. ${message}`));
      } else {
        status.textContent = "Could not load comparison";
        content.replaceChildren(element("div", "notice notice--error", message));
        setReconciliationButton("Try again");
      }
    } finally {
      state.reconciliationLoading = false;
      updatePriceCorrectionUi();
      button.disabled = false;
      button.classList.remove("is-loading");
      if (state.reconciliation) setReconciliationButton("Refresh comparison");
    }
    return loaded;
  }

  async function loadPreview({ showLoading = false } = {}) {
    const status = el("preview-status");
    const list = el("candidate-list");
    const hasPreviousPreview = Boolean(state.preview);
    if (confirmDialog.open && !state.writing) {
      confirmDialog.close();
      setAppMessage("The preview is being refreshed. Check the latest details before continuing.", "info");
    }
    if (!state.uiConfigResolved) {
      status.textContent = "Checking access settings…";
      if (showLoading) setAppMessage("Access settings are still being checked. Try again in a moment.", "info");
      return;
    }
    state.preview = null;
    state.previewOrderedItems = [];
    state.previewVisibleCount = 0;
    el("candidate-pagination").replaceChildren();
    status.textContent = hasPreviousPreview ? "Refreshing preview…" : "Loading preview…";
    if (showLoading) {
      el("refresh-preview").classList.add("is-loading");
      el("refresh-preview").disabled = true;
    }
    try {
      const payload = await request("/api/v1/preview");
      renderPreview(payload);
    } catch (error) {
      status.textContent = "Could not load preview";
      list.replaceChildren();
      el("candidate-pagination").replaceChildren();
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

  function canWrite() {
    return state.uiConfigResolved && (state.proxyManagedAuth || Boolean(state.token));
  }

  function exactManualNumber(value) {
    return JSON.stringify(value);
  }

  function readManualValues() {
    const quantityInput = el("manual-quantity");
    const priceInput = el("manual-price");
    if (!quantityInput || !priceInput) return null;
    const quantityText = quantityInput.value.trim();
    const priceTextValue = priceInput.value.trim();
    const decimal = /^(?:\d+(?:\.\d+)?|\.\d+)$/;
    if (!decimal.test(quantityText) || !decimal.test(priceTextValue)) return null;
    const quantity = Number(quantityText);
    const price = Number(priceTextValue);
    if (!Number.isFinite(quantity) || quantity <= 0 || !Number.isFinite(price) || price < 0) return null;
    return { quantity_kwh: quantity, price };
  }

  function updateManualInputFeedback() {
    const quantityInput = el("manual-quantity");
    const priceInput = el("manual-price");
    const status = el("manual-entry-status");
    if (!quantityInput || !priceInput || !status) return;
    const quantity = quantityInput.value.trim();
    const price = priceInput.value.trim();
    const decimal = /^(?:\d+(?:\.\d+)?|\.\d+)$/;
    if (!quantity || !price) {
      status.textContent = "Enter both values. Enter 0 explicitly if the total price was zero.";
    } else if (!decimal.test(quantity) || !decimal.test(price)) {
      status.textContent = "Use digits and a decimal point only; do not leave either value blank.";
    } else if (!Number.isFinite(Number(quantity)) || Number(quantity) <= 0) {
      status.textContent = "Energy used must be a finite number greater than 0.";
    } else if (!Number.isFinite(Number(price)) || Number(price) < 0) {
      status.textContent = "Total price must be a finite number of 0 or more.";
    } else {
      status.textContent = "Check the exact values on the next screen before writing.";
    }
    updateWriteGates();
  }

  function manualPriceLabel(candidate) {
    const currency = candidate?.price_currency_verified === true ? currencyCode(candidate) : "";
    return currency ? `Total price (${currency})` : "Total price";
  }

  function renderManualInputStage(candidate, initialValues = null) {
    resetDialogReview();
    const summary = el("dialog-core-fields");
    appendCoreWriteFields(summary, candidate, { manualReview: true });

    const quantityLabel = element("label", "manual-field__label", "Energy used (kWh)");
    quantityLabel.htmlFor = "manual-quantity";
    const quantityInput = document.createElement("input");
    quantityInput.id = "manual-quantity";
    quantityInput.name = "manual-quantity";
    quantityInput.type = "text";
    quantityInput.inputMode = "decimal";
    quantityInput.autocomplete = "off";
    quantityInput.spellcheck = false;
    quantityInput.required = true;
    quantityInput.setAttribute("aria-describedby", "manual-entry-status");
    quantityInput.placeholder = "Enter kWh";
    quantityInput.addEventListener("input", updateManualInputFeedback);

    const priceLabel = element("label", "manual-field__label", manualPriceLabel(candidate));
    priceLabel.htmlFor = "manual-price";
    const priceInput = document.createElement("input");
    priceInput.id = "manual-price";
    priceInput.name = "manual-price";
    priceInput.type = "text";
    priceInput.inputMode = "decimal";
    priceInput.autocomplete = "off";
    priceInput.spellcheck = false;
    priceInput.required = true;
    priceInput.setAttribute("aria-describedby", "manual-entry-status");
    priceInput.placeholder = "Enter total price";
    priceInput.addEventListener("input", updateManualInputFeedback);

    if (initialValues) {
      quantityInput.value = exactManualNumber(initialValues.quantity_kwh);
      priceInput.value = exactManualNumber(initialValues.price);
    }

    const quantityField = element("div", "manual-field");
    quantityField.append(quantityLabel, quantityInput);
    const priceField = element("div", "manual-field");
    priceField.append(priceLabel, priceInput);
    const fields = element("div", "manual-fields");
    fields.append(quantityField, priceField);
    const inputs = el("dialog-inputs");
    inputs.hidden = false;
    inputs.append(fields);

    const note = element("p", "manual-currency-note", "Use the vehicle's Spritmonitor currency. Enter 0 explicitly if the total price was zero.");
    inputs.append(note);
    const entryStatus = element("p", "manual-entry-status", "Both values are required.");
    entryStatus.id = "manual-entry-status";
    entryStatus.setAttribute("role", "status");
    entryStatus.setAttribute("aria-live", "polite");
    inputs.append(entryStatus);
    el("dialog-details-summary").textContent = "Other fields, suggestions and source records";
    appendDialogFieldDetails(el("dialog-details-content"), candidate, { manualReview: true, inputStage: true });
    appendGpsPositionConfirmation(el("dialog-gps"), candidate);
    el("dialog-status").textContent = "Manual review · enter your totals";
    setDialogRisk(candidate, "Suggestions may be incomplete. Only the totals you enter will be sent.");

    confirmCheck.checked = false;
    dialogCheckLabel.hidden = true;
    dialogEdit.hidden = true;
    el("dialog-title").textContent = "Enter reviewed totals";
    el("confirm-form").querySelector(".dialog-copy").textContent = "Check the source records, then enter your totals.";
    dialogSubmit.replaceChildren(document.createTextNode("Review values"));
    dialogSubmit.append(element("span", "", "↗"));
    updateWriteGates();
    if (initialValues) updateManualInputFeedback();
    quantityInput.focus();
  }

  function renderManualConfirmation(values, candidate) {
    resetDialogReview();
    const summary = el("dialog-core-fields");
    appendCoreWriteFields(summary, candidate, { manualReview: true, manualValues: values });
    appendDialogFieldDetails(el("dialog-details-content"), candidate, { manualReview: true });
    appendGpsPositionConfirmation(el("dialog-gps"), candidate, true);
    el("dialog-status").textContent = "Manual totals · entered by you";
    setDialogRisk(candidate, "Manual energy and price are not independently verified.");
    el("dialog-title").textContent = "Confirm these totals?";
    el("confirm-form").querySelector(".dialog-copy").textContent = "Check the exact totals before confirming.";
    dialogCheckLabel.querySelector("span").textContent = "I confirm these exact values may be added to Spritmonitor.";
    dialogCheckLabel.hidden = false;
    dialogEdit.hidden = false;
    confirmCheck.checked = false;
    dialogSubmit.replaceChildren(document.createTextNode("Confirm and write "));
    dialogSubmit.append(element("span", "", "↗"));
    updateWriteGates();
    el("dialog-title").focus();
  }

  function openManualReview(candidate) {
    const outcomeStatus = writeOutcomeStatus(candidate);
    if (outcomeStatus) {
      setAppMessage(writeOutcomeCardNote(outcomeStatus), "info");
      return;
    }
    if (!state.uiConfigResolved) {
      setAppMessage("Access settings are still being checked. Try again in a moment.", "info");
      return;
    }
    if (!state.proxyManagedAuth && !state.token) {
      setAppMessage("Enter your API token first. It is never stored.", "error");
      tokenInput.focus();
      return;
    }
    const current = (Array.isArray(state.preview?.items) ? state.preview.items : []).find((item) =>
      item?.candidate_id === candidate.candidate_id && item?.write_fingerprint === candidate.write_fingerprint,
    );
    if (!current || !manualReviewAvailable(current)) {
      setAppMessage("This split review is out of date or missing source details. Refresh the preview and check it again.", "error");
      return;
    }
    state.selectedCandidate = current;
    state.manualReviewMode = true;
    state.manualValues = null;
    confirmDialog.showModal();
    renderManualInputStage(current);
  }

  function openConfirmation(candidate) {
    const outcomeStatus = writeOutcomeStatus(candidate);
    if (outcomeStatus) {
      setAppMessage(writeOutcomeCardNote(outcomeStatus), "info");
      return;
    }
    if (!state.uiConfigResolved) {
      setAppMessage("Access settings are still being checked. Try again in a moment.", "info");
      return;
    }
    if (!state.proxyManagedAuth && !state.token) {
      setAppMessage("Enter your API token first. It is never stored.", "error");
      tokenInput.focus();
      return;
    }
    const current = (Array.isArray(state.preview?.items) ? state.preview.items : []).find((item) =>
      item?.candidate_id === candidate.candidate_id && item?.write_fingerprint === candidate.write_fingerprint,
    );
    if (!current) {
      setAppMessage("This entry is out of date. Refresh the preview and review the current details before writing.", "error");
      return;
    }
    candidate = current;
    if (!hasCompleteCost(candidate)) {
      setAppMessage("Writing is blocked because the full amount and verified currency are not available.", "error");
      return;
    }
    if (!hasEnergyValue(candidate)) {
      setAppMessage("Writing is blocked because TeslaMate energy is unavailable for this incomplete session group.", "error");
      return;
    }
    state.selectedCandidate = candidate;
    state.manualReviewMode = false;
    state.manualValues = null;
    confirmCheck.checked = false;
    dialogCheckLabel.hidden = false;
    dialogEdit.hidden = true;
    el("dialog-title").textContent = "Add this session?";
    el("confirm-form").querySelector(".dialog-copy").textContent = "Check the key values. Open details to review every field.";
    dialogCheckLabel.querySelector("span").textContent = "I confirm that this entry may be added to Spritmonitor.";
    dialogSubmit.replaceChildren(document.createTextNode("Confirm and write "));
    dialogSubmit.append(element("span", "", "↗"));
    resetDialogReview();
    const summary = el("dialog-core-fields");
    appendCoreWriteFields(summary, candidate);
    appendDialogFieldDetails(el("dialog-details-content"), candidate);
    appendGpsPositionConfirmation(el("dialog-gps"), candidate, true);
    el("dialog-status").textContent = "Ready to send after confirmation";
    setDialogRisk(candidate);
    updateWriteGates();
    confirmDialog.showModal();
    el("dialog-title").focus();
  }

  async function writeCandidate(event) {
    event.preventDefault();
    const candidate = state.selectedCandidate;
    if (!candidate || writeOutcomeStatus(candidate) || !canWrite() || state.writing) return;

    if (state.manualReviewMode && state.manualValues === null) {
      if (!manualReviewAvailable(candidate)) {
        setAppMessage("This split review is missing its source details or write reference. Refresh the preview before continuing.", "error");
        return;
      }
      const enteredValues = readManualValues();
      if (!enteredValues) {
        updateManualInputFeedback();
        return;
      }
      state.manualValues = Object.freeze({
        quantity_kwh: enteredValues.quantity_kwh,
        price: enteredValues.price,
      });
      renderManualConfirmation(state.manualValues, candidate);
      return;
    }

    if (state.manualReviewMode) {
      if (!manualReviewAvailable(candidate) || !state.manualValues || !confirmCheck.checked) return;
    } else if (!hasCompleteCost(candidate) || !hasEnergyValue(candidate) || !confirmCheck.checked) {
      return;
    }

    const manualValues = state.manualReviewMode ? state.manualValues : null;
    const body = {
      candidate_id: candidate.candidate_id,
      fingerprint: candidate.write_fingerprint,
      confirm: true,
    };
    if (manualValues) {
      body.manual_values = {
        quantity_kwh: manualValues.quantity_kwh,
        price: manualValues.price,
        confirmed: true,
      };
    }
    if (hasPosition(candidate) && state.positionConsentInput?.checked === true) {
      body.include_position = true;
    }
    state.writing = true;
    dialogSubmit.replaceChildren(document.createTextNode("Writing…"));
    updateWriteGates();
    try {
      const result = await request("/api/v1/write", {
        method: "POST",
        body: JSON.stringify(body),
      });
      confirmDialog.close();
      const succeeded = result?.status === "succeeded";
      const writeOutcome = isKnownWriteOutcome(result?.status) ? result.status : "";
      if (writeOutcome) state.localWriteOutcomes.set(candidateWriteKey(candidate), writeOutcome);
      setAppMessage(
        writeOutcome
          ? writeOutcomeMessage(writeOutcome)
          : "The write request was sent. Check its status before making further changes.",
        succeeded ? "success" : writeOutcome === "rejected" ? "error" : "info",
      );
      await loadPreview();
    } catch (error) {
      confirmDialog.close();
      setAppMessage(`${humanApiError(error, "Writing to Spritmonitor")} Do not write this entry again; check Spritmonitor and refresh the preview first.`, "error");
      await loadPreview();
    } finally {
      state.writing = false;
      state.selectedCandidate = null;
      state.manualReviewMode = false;
      state.manualValues = null;
      dialogCheckLabel.hidden = false;
      dialogCheckLabel.querySelector("span").textContent = "I confirm that this entry may be added to Spritmonitor.";
      dialogEdit.hidden = true;
      el("dialog-title").textContent = "Add this session?";
      el("confirm-form").querySelector(".dialog-copy").textContent = "Review the details below. This entry is sent to Spritmonitor only after you confirm.";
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

  tokenInput.addEventListener("change", () => {
    if (!state.uiConfigResolved || state.proxyManagedAuth) return;
    if (!state.token) {
      state.settingsTokenLoaded = "";
      return;
    }
    if (state.settingsTokenLoaded === state.token) return;
    state.settingsTokenLoaded = state.token;
    Promise.all([loadTyres(), loadTrailerDays()]);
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
  el("new-sessions-tab").addEventListener("click", () => activateDashboardTab("new"));
  el("existing-entries-tab").addEventListener("click", () => activateDashboardTab("existing"));
  el("new-sessions-tab").addEventListener("keydown", handleDashboardTabKeydown);
  el("existing-entries-tab").addEventListener("keydown", handleDashboardTabKeydown);
  el("filter-possible-differences").addEventListener("click", () => setReconciliationFilter("possible"));
  el("filter-all-entries").addEventListener("click", () => setReconciliationFilter("all"));
  el("begin-price-update").addEventListener("click", togglePriceCorrection);
  el("price-update-form").addEventListener("submit", previewPriceCorrection);
  el("price-update-record").addEventListener("change", priceCorrectionInputChanged);
  el("price-update-price").addEventListener("input", priceCorrectionInputChanged);
  el("price-update-risk-ack").addEventListener("change", updatePriceCorrectionUi);
  el("price-update-raw-details").addEventListener("toggle", priceCorrectionRawDetailsToggled);
  el("cancel-price-update").addEventListener("click", cancelPriceCorrectionPreview);
  el("confirm-price-update").addEventListener("click", confirmPriceCorrection);
  el("tyres-form").addEventListener("submit", saveTyre);
  el("trailer-form").addEventListener("submit", saveTrailerDay);
  el("confirm-form").addEventListener("submit", writeCandidate);
  confirmCheck.addEventListener("change", updateWriteGates);
  dialogEdit.addEventListener("click", () => {
    if (!state.manualReviewMode || !state.manualValues || !state.selectedCandidate || state.writing) return;
    const values = state.manualValues;
    state.manualValues = null;
    renderManualInputStage(state.selectedCandidate, values);
  });
  el("dialog-close").addEventListener("click", () => confirmDialog.close());
  el("dialog-cancel").addEventListener("click", () => confirmDialog.close());
  confirmDialog.addEventListener("close", () => {
    if (state.positionConsentInput) state.positionConsentInput.checked = false;
    state.positionConsentInput = null;
    if (!state.writing) {
      state.selectedCandidate = null;
      state.manualReviewMode = false;
      state.manualValues = null;
      updateWriteGates();
    }
  });

  // The API token exists only in this page's memory; clear it when leaving the document.
  window.addEventListener("pagehide", () => {
    state.token = "";
    tokenInput.value = "";
  });

  setReconciliationButton("Load comparison");
  updatePriceCorrectionUi();
  updateTokenUi();
  const uiConfigReady = loadUiConfig();
  uiConfigReady.then(() => Promise.all([
    loadPreview(),
    loadTyres(),
    loadTrailerDays(),
  ]));
})();
