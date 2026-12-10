(() => {
  "use strict";

  const state = {
    token: "",
    preview: null,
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
    summertires: "Zomerbanden",
    wintertires: "Winterbanden",
    allyeartires: "All-seasonbanden",
  };

  const reasonTranslations = [
    ["missing or invalid charge ID, date, odometer, or charge_energy_added", "Het sessie-ID, de datum, kilometerstand of geladen energie ontbreekt of is ongeldig."],
    ["charge has not completed", "Deze laadsessie is nog niet afgerond."],
    ["Latest existing entry is a boundary: same-date/same-odometer charges require manual review and are never auto-written.", "De meest recente Spritmonitor-registratie vormt een grens. Dezelfde datum of kilometerstand vraagt om handmatige controle."],
    ["an existing Spritmonitor record has an unknown id, date, or odometer", "Een bestaande Spritmonitor-registratie mist een herkenbaar ID, een datum of kilometerstand. Schrijven blijft geblokkeerd tot de historie is gecontroleerd."],
    ["existing Spritmonitor odometer history is inconsistent with dates", "De kilometerstanden in Spritmonitor lopen niet logisch op met de datums. Controleer de historie voordat je verdergaat."],
    ["same odometer spans multiple dates; date/tire/trailer attribution is uncertain", "Dezelfde kilometerstand komt op meerdere dagen voor. De juiste datum, banden en aanhanger zijn daardoor onzeker."],
    ["no tire type configured for this effective date", "Voor deze datum is geen bandtype ingesteld."],
    ["trailer use is not explicitly confirmed for every day since the previous Spritmonitor entry", "Aanhangergebruik is nog niet met Ja of Nee bevestigd voor iedere dag sinds de vorige Spritmonitor-registratie."],
    ["existing latest-entry boundary is uncertain", "De grens met de meest recente Spritmonitor-registratie is onzeker."],
    ["charge is not strictly after the latest Spritmonitor record", "Deze laadbeurt valt niet aantoonbaar na de meest recente Spritmonitor-registratie."],
    ["no previous odometer exists to calculate trip distance", "Er is geen eerdere kilometerstand om de gereden afstand te berekenen."],
    ["trip distance is not positive", "De berekende afstand is nul of negatief."],
    ["possible duplicate matches an existing entry; existing records are never modified", "Deze laadbeurt kan overeenkomen met een bestaande registratie. Bestaande registraties worden nooit aangepast."],
    ["another TeslaMate group on this date may duplicate a Spritmonitor entry", "Er is nog een TeslaMate-groep op dezelfde dag. Dit kan een dubbele registratie opleveren."],
    ["same-odometer group changed after a write attempt; new group contents remain visible for manual review", "Deze laadgroep is veranderd sinds een eerdere schrijfpoging. Controleer de gewijzigde gegevens handmatig; de groep wordt niet opnieuw verstuurd."],
  ];

  function setAppMessage(message, kind = "info") {
    appMessage.textContent = message;
    appMessage.dataset.kind = kind;
    appMessage.hidden = !message;
  }

  function translatedReason(reason) {
    const text = String(reason || "");
    const found = reasonTranslations.find(([source]) => text.includes(source));
    if (found) return found[1];
    const journal = text.match(/write previously attempted; journal status is ([\w-]+)/i);
    if (journal) return `Er is al een schrijfpoging gedaan (status: ${journal[1]}). Deze kandidaat wordt niet opnieuw verstuurd.`;
    return text || "Deze laadbeurt vraagt om controle.";
  }

  function dateLabel(value) {
    if (!value) return "—";
    const match = String(value).match(/^(\d{4})-(\d{2})-(\d{2})/);
    if (!match) return String(value);
    const parsed = new Date(`${match[1]}-${match[2]}-${match[3]}T12:00:00`);
    return Number.isNaN(parsed.getTime())
      ? String(value)
      : new Intl.DateTimeFormat("nl-NL", { day: "numeric", month: "long", year: "numeric" }).format(parsed);
  }

  function numberLabel(value, maximumFractionDigits = 0) {
    if (value === null || value === undefined || value === "" || !Number.isFinite(Number(value))) return "—";
    return new Intl.NumberFormat("nl-NL", { maximumFractionDigits }).format(Number(value));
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
    if (text.includes("HTTP 401")) return "Je token is niet geaccepteerd. Controleer het token en probeer opnieuw.";
    if (text.includes("HTTP 403")) return "Wijzigen staat op de server uit. Controleer of SYNC_API_TOKEN is ingesteld.";
    if (text.includes("HTTP 409")) return "De bevestigde gegevens zijn verouderd of niet meer schrijfbaar. Vernieuw de preview en controleer de actuele gegevens voordat je opnieuw bevestigt.";
    return `${operation} is niet gelukt. ${text || "Controleer de verbinding en probeer opnieuw."}`;
  }

  async function request(path, options = {}) {
    const method = (options.method || "GET").toUpperCase();
    const headers = new Headers(options.headers || {});
    if (options.body !== undefined) headers.set("Content-Type", "application/json");
    if (method !== "GET") {
      if (!state.token) throw new Error("Vul eerst je lokale API-token in.");
      headers.set("Authorization", `Bearer ${state.token}`);
    }

    const response = await fetch(path, { ...options, method, headers, cache: "no-store" });
    let payload = null;
    try { payload = await response.json(); } catch { /* lege of niet-JSON respons */ }
    if (!response.ok) {
      const detail = typeof payload?.detail === "string" ? payload.detail : "";
      throw new Error(`HTTP ${response.status}${detail ? ` — ${detail}` : ""}`);
    }
    return payload;
  }

  function updateTokenUi() {
    const ready = Boolean(state.token);
    const status = el("token-status");
    status.textContent = ready ? "Token staat alleen in dit tabblad" : "Token niet ingevuld";
    status.parentElement.dataset.ready = String(ready);
    el("token-note").dataset.ready = String(ready);
    updateWriteGates();
  }

  function updateWriteGates() {
    document.querySelectorAll(".candidate-write").forEach((button) => {
      const checkbox = button.closest(".candidate-actions")?.querySelector(".candidate-confirm input");
      button.disabled = !state.token || !checkbox?.checked;
      const note = button.closest(".candidate-card")?.querySelector(".write-gate-note");
      if (note) {
        note.textContent = !state.token
          ? "Vul je token in om door te gaan."
          : checkbox?.checked
            ? ""
            : "Vink aan nadat je de gegevens hebt gecontroleerd.";
        note.hidden = Boolean(state.token && checkbox?.checked);
      }
    });
    document.querySelectorAll(".setting-form button[type='submit']").forEach((button) => {
      button.disabled = !state.token || button.form?.dataset.busy === "true";
    });
    dialogSubmit.disabled = !confirmCheck.checked || !state.token || state.writing;
  }

  function renderAlerts(payload) {
    const target = el("preview-alerts");
    target.replaceChildren();
    const warnings = Array.isArray(payload?.warnings) ? payload.warnings : [];
    warnings.forEach((warning) => {
      let text = String(warning);
      if (text.includes("price/currency are omitted")) {
        text = "Kosten en valuta ontbreken in deze koppeling, dus worden niet overgenomen.";
      } else if (text.includes("unknown id, date, or odometer")) {
        text = "Een bestaande Spritmonitor-registratie mist een herkenbaar ID, een datum of kilometerstand. Alle schrijfacties blijven geblokkeerd tot de historie is gecontroleerd.";
      } else if (text.includes("odometers do not increase with entry dates")) {
        text = "De kilometerstanden in Spritmonitor lopen niet logisch op met de datums. Alle schrijfacties blijven geblokkeerd tot de historie is gecontroleerd.";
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
      ["eligible", counts.eligible, "Klaar voor controle"],
      ["review", counts.review, "Handmatige controle"],
      ["blocked", counts.blocked, "Niet beschikbaar"],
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

  function renderTrailerPeriod(candidate) {
    const period = candidate.trailer_period;
    if (!period || typeof period !== "object") return null;

    const known = period.confirmed === true && typeof period.trailer === "boolean";
    const status = !known ? "Onbekend" : period.trailer ? "Ja" : "Nee";
    const kind = !known ? "unknown" : period.trailer ? "yes" : "no";
    const panel = element("div", `trailer-period trailer-period--${kind}`);
    const top = element("div", "trailer-period__top");
    top.append(element("span", "trailer-period__label", "Aanhanger in dit traject"));
    top.append(element("strong", "trailer-period__status", status));
    panel.append(top);

    let description;
    if (known && period.trailer) {
      description = "Voor minstens één dag in deze periode is Ja bevestigd.";
    } else if (known) {
      description = "Voor iedere dag in deze periode is Nee bevestigd.";
    } else if (!period.start_exclusive) {
      description = "Onbekend: er is geen eerdere Spritmonitor-registratie om deze periode vanaf af te bakenen.";
    } else {
      description = "Onbekend: bevestig voor iedere dag in deze periode Ja of Nee.";
    }
    panel.append(element("p", "trailer-period__copy", description));

    if (period.start_exclusive) {
      panel.append(element("p", "trailer-period__range", `Periode: na ${dateLabel(period.start_exclusive)} t/m ${dateLabel(period.end_inclusive || candidate.date)}.`));
    }
    const missing = Array.isArray(period.missing_days) ? period.missing_days : [];
    if (missing.length) {
      const examples = missing.slice(0, 3).map((day) => dateLabel(day)).join(", ");
      const remainder = missing.length > 3 ? ` en ${missing.length - 3} andere` : "";
      const count = missing.length === 1 ? "Nog 1 onbekende dag" : `Nog ${missing.length} onbekende dagen`;
      panel.append(element("p", "trailer-period__missing", `${count}: ${examples}${remainder}.`));
    }
    const link = element("a", "trailer-period__link", "Dagstatus beheren ↗");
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
    if (added) details.push(`${added} nieuwe ${added === 1 ? "laadsessie" : "laadsessies"}`);
    if (removed) details.push(`${removed} verdwenen ${removed === 1 ? "laadsessie" : "laadsessies"}`);
    if (growth.quantity_delta_kwh !== null && growth.quantity_delta_kwh !== undefined) {
      const delta = Number(growth.quantity_delta_kwh);
      if (Number.isFinite(delta) && delta !== 0) details.push(`${delta > 0 ? "+" : ""}${numberLabel(delta, 3)} kWh verschil`);
    }
    return element("div", "candidate-growth", `Sinds de eerdere schrijfpoging${details.length ? `: ${details.join(" · ")}` : " zijn de sessies gewijzigd"}. Controleer dit handmatig; opnieuw schrijven is niet veilig.`);
  }

  function renderCandidate(candidate) {
    const eligible = candidate.status === "eligible_for_explicit_write";
    const blocked = candidate.status === "blocked";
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
      heading.append(element("p", "candidate-session", `${ids.length} ${ids.length === 1 ? "laadsessie" : "laadsessies"} · ID ${shownIds}${suffix}`));
    }
    const badgeLabel = eligible ? "Klaar voor bevestiging" : blocked ? "Kan niet worden verwerkt" : "Controle nodig";
    const badge = element("span", `candidate-badge candidate-badge--${kind}`, badgeLabel);
    head.append(heading, badge);
    body.append(head);

    const metrics = element("dl", "candidate-metrics");
    const attributes = Array.isArray(candidate.attributes) && candidate.attributes.length
      ? candidate.attributes.map((attribute) => attribute === "trailer" ? "Aanhanger" : (tireNames[attribute] || attribute)).join(" · ")
      : "—";
    appendMetric(metrics, "Kilometerstand", candidate.odometer_km === undefined ? "—" : `${numberLabel(candidate.odometer_km)} km`);
    appendMetric(metrics, "Afstand", candidate.trip_km === null || candidate.trip_km === undefined ? "—" : `${numberLabel(candidate.trip_km, 1)} km`);
    appendMetric(metrics, "Geladen", candidate.quantity_kwh === undefined ? "—" : `${numberLabel(candidate.quantity_kwh, 3)} kWh`);
    appendMetric(metrics, "Kenmerken", attributes, "metric--attributes");
    body.append(metrics);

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
      label.append(checkbox, element("span", "", "Ik heb deze gegevens gecontroleerd."));
      const writeButton = element("button", "button button--write candidate-write", "Kandidaat bevestigen");
      writeButton.type = "button";
      writeButton.dataset.candidateId = candidate.candidate_id;
      writeButton.disabled = true;
      writeButton.append(element("span", "", "↗"));
      writeButton.addEventListener("click", () => openConfirmation(candidate));
      actions.append(label, writeButton);
      body.append(actions);
      const note = element("p", "write-gate-note", "Vul je token in om door te gaan.");
      body.append(note);
    } else if (candidate.write_status?.status) {
      body.append(element("p", "candidate-session", `Schrijfpoging: ${candidate.write_status.status}.`));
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
      empty.append(element("strong", "", "Geen nieuwe laadbeurten gevonden"));
      empty.append(element("span", "", "Er zijn op dit moment geen kandidaten om te beoordelen."));
      list.append(empty);
    } else {
      ordered.forEach((candidate) => list.append(renderCandidate(candidate)));
    }
    el("preview-status").textContent = `Bijgewerkt om ${new Intl.DateTimeFormat("nl-NL", { hour: "2-digit", minute: "2-digit" }).format(new Date())}`;
    updateWriteGates();
  }

  async function loadPreview({ showLoading = false } = {}) {
    const status = el("preview-status");
    const list = el("candidate-list");
    if (showLoading) {
      status.textContent = "Preview ophalen…";
      el("refresh-preview").classList.add("is-loading");
      el("refresh-preview").disabled = true;
    }
    try {
      const payload = await request("/api/v1/preview");
      renderPreview(payload);
    } catch (error) {
      status.textContent = "Preview kon niet worden geladen";
      list.replaceChildren();
      const warning = element("div", "notice notice--error", humanApiError(error, "De preview ophalen"));
      list.append(warning);
      if (showLoading) setAppMessage(humanApiError(error, "De preview ophalen"), "error");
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
        history.append(element("p", "list-placeholder", "Nog geen bandtype ingesteld."));
      } else {
        state.tyres.forEach((row) => {
          const item = element("div", "history-row");
          item.append(element("time", "", dateLabel(row.effective_date)));
          item.append(element("span", "", tireNames[row.tire_type] || "Onbekend bandtype"));
          history.append(item);
        });
      }
    } catch (error) {
      el("tyre-count").textContent = "!";
      showError(history, humanApiError(error, "Bandtypes ophalen"));
    }
  }

  async function loadTrailerDays() {
    const list = el("trailer-days");
    try {
      const payload = await request("/api/v1/trailer-days");
      state.trailerDays = Array.isArray(payload?.items)
        ? payload.items
            .filter((item) => item && typeof item.date === "string")
            .map((item) => ({ date: item.date, trailer: item.trailer === true ? true : item.trailer === false ? false : null }))
        : [];
      list.replaceChildren();
      el("trailer-count").textContent = String(state.trailerDays.length).padStart(2, "0");
      if (!state.trailerDays.length) {
        list.append(element("p", "list-placeholder", "Nog geen dagen bevestigd. Niet-geregistreerde datums zijn onbekend."));
      } else {
        state.trailerDays.forEach((day) => {
          const row = element("div", "trailer-row");
          row.append(element("time", "", dateLabel(day.date)));
          const status = day.trailer === true ? "Ja · aanhanger" : day.trailer === false ? "Nee · geen aanhanger" : "Onbekend";
          const statusKind = day.trailer === true ? "yes" : day.trailer === false ? "no" : "unknown";
          row.append(element("span", `trailer-day-status trailer-day-status--${statusKind}`, status));
          const remove = element("button", "remove-day", "Wissen");
          remove.type = "button";
          remove.setAttribute("aria-label", `Status voor ${dateLabel(day.date)} wissen; daarna is deze onbekend`);
          remove.title = "Wissen maakt de status onbekend";
          remove.addEventListener("click", () => removeTrailerDay(day.date));
          row.append(remove);
          list.append(row);
        });
      }
    } catch (error) {
      el("trailer-count").textContent = "!";
      showError(list, humanApiError(error, "Aanhangerstatussen ophalen"));
    }
  }

  async function refreshAfterSetting(message) {
    setAppMessage(message, "success");
    await Promise.all([loadPreview(), loadTyres(), loadTrailerDays()]);
  }

  function setFormBusy(form, busy) {
    form.dataset.busy = String(busy);
    const button = form.querySelector("button[type='submit']");
    if (button) button.disabled = busy || !state.token;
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
      await refreshAfterSetting(`${tireNames[tireType] || "Bandtype"} opgeslagen vanaf ${dateLabel(effectiveDate)}.`);
    } catch (error) {
      setAppMessage(humanApiError(error, "Bandtype opslaan"), "error");
    } finally {
      setFormBusy(form, false);
    }
  }

  async function saveTrailerDay(event) {
    event.preventDefault();
    const form = event.currentTarget;
    const data = new FormData(form);
    const day = data.get("date");
    const trailerChoice = data.get("trailer");
    if (trailerChoice !== "true" && trailerChoice !== "false") {
      setAppMessage("Kies expliciet Ja of Nee voor deze dag.", "error");
      el("trailer-choice").focus();
      return;
    }
    const trailer = trailerChoice === "true";
    setFormBusy(form, true);
    try {
      await request("/api/v1/trailer-days", {
        method: "PUT",
        body: JSON.stringify({ date: day, trailer }),
      });
      form.reset();
      await refreshAfterSetting(`Aanhangerstatus voor ${dateLabel(day)} bevestigd als ${trailer ? "Ja" : "Nee"}.`);
    } catch (error) {
      setAppMessage(humanApiError(error, "Aanhangerstatus opslaan"), "error");
    } finally {
      setFormBusy(form, false);
    }
  }

  async function removeTrailerDay(day) {
    if (!window.confirm(`De bevestigde status voor ${dateLabel(day)} wissen? Daarna is het gebruik van een aanhanger op die dag Onbekend.`)) return;
    try {
      await request(`/api/v1/trailer-days/${encodeURIComponent(day)}`, { method: "DELETE" });
      await refreshAfterSetting(`Status voor ${dateLabel(day)} gewist. Aanhangergebruik is nu Onbekend.`);
    } catch (error) {
      setAppMessage(humanApiError(error, "Aanhanger-dag verwijderen"), "error");
    }
  }

  function openConfirmation(candidate) {
    if (!state.token) {
      setAppMessage("Vul eerst je lokale API-token in. Het token wordt niet bewaard.", "error");
      tokenInput.focus();
      return;
    }
    state.selectedCandidate = candidate;
    confirmCheck.checked = false;
    const summary = el("dialog-summary");
    summary.replaceChildren();
    const fields = [
      ["Datum", dateLabel(candidate.date)],
      ["Kilometerstand", `${numberLabel(candidate.odometer_km)} km`],
      ["Afstand", candidate.trip_km === null || candidate.trip_km === undefined ? "—" : `${numberLabel(candidate.trip_km, 1)} km`],
      ["Geladen", `${numberLabel(candidate.quantity_kwh, 3)} kWh`],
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
    if (!candidate || !state.token || !confirmCheck.checked || state.writing) return;
    state.writing = true;
    dialogSubmit.replaceChildren(document.createTextNode("Bezig met schrijven…"));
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
          ? "De laadbeurt is aan Spritmonitor toegevoegd. De preview wordt bijgewerkt."
          : "De schrijfopdracht is verzonden. Controleer de status voordat je verdere wijzigingen doet.",
        succeeded ? "success" : "info",
      );
      await loadPreview();
    } catch (error) {
      confirmDialog.close();
      setAppMessage(`${humanApiError(error, "Schrijven naar Spritmonitor")} Schrijf deze kandidaat niet opnieuw; controleer eerst Spritmonitor en vernieuw de preview.`, "error");
      await loadPreview();
    } finally {
      state.writing = false;
      state.selectedCandidate = null;
      dialogSubmit.replaceChildren(document.createTextNode("Bevestig en schrijf "));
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
    button.textContent = visible ? "Verberg" : "Toon";
    button.setAttribute("aria-label", visible ? "Token verbergen" : "Token zichtbaar maken");
    button.setAttribute("aria-pressed", String(visible));
  });

  el("refresh-preview").addEventListener("click", () => loadPreview({ showLoading: true }));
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
  Promise.all([loadPreview(), loadTyres(), loadTrailerDays()]);
})();
