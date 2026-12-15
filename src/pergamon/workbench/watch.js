"use strict";

(() => {
  /* --------------------------------------------------------------------- *
   * Constants
   * --------------------------------------------------------------------- */

  const STORE_KEY = "pergamon.watch.saved.v1";
  const STORE_VERSION = 1;
  const REQUEST_TIMEOUT_MS = 130_000;
  const HIRING_PROVIDERS = Object.freeze(["greenhouse", "lever", "ashby", "workable"]);
  const BOARD_PATTERN = /^[A-Za-z0-9_-]+$/;
  const LEI_PATTERN = /^[A-Za-z0-9]{20}$/;
  const NAME_MAX = 300;

  const STATUS_META = Object.freeze({
    complete: { label: "Complete", tone: "ok" },
    partial: { label: "Partial", tone: "warn" },
    failed: { label: "Failed", tone: "danger" },
    empty: { label: "No records", tone: "neutral" },
    preview: { label: "Preview only", tone: "info" },
  });

  const FIELD_LABELS = Object.freeze({
    legal_name: "Legal name",
    lei: "LEI",
    jurisdiction: "Jurisdiction",
    kind: "Kind",
    status: "Status",
    title: "Title",
    name: "Name",
    url: "URL",
    posted_at: "Posted",
    location: "Location",
    description_match: "Description match",
    recipient_name: "Recipient",
    amount: "Award amount",
    start_date: "Award start",
    end_date: "Award end",
    awarding_agency: "Awarding agency",
    naics: "NAICS",
    source_urls: "Source URLs",
  });

  const FACT_PRIORITY = Object.freeze([
    "legal_name",
    "lei",
    "jurisdiction",
    "kind",
    "status",
    "description_match",
    "title",
    "posted_at",
    "location",
    "recipient_name",
    "amount",
    "awarding_agency",
    "start_date",
  ]);

  const STARTER_CSV = [
    "company,provider,board,lei",
    "Stripe,greenhouse,stripe,",
    "Ford Foundation,,,",
    "GitHub,,,6354003LMZZAKOPXLX69",
    "Docplanner,ashby,docplanner,",
    "",
  ].join("\n");

  /* --------------------------------------------------------------------- *
   * State and element references
   * --------------------------------------------------------------------- */

  const state = {
    rows: [],
    reviewed: false,
    reviewedText: null,
    busy: false,
    stop: false,
    fromSaved: null,
    abort: null,
    announceTimer: 0,
    toastTimer: 0,
  };

  const refs = {};

  function bindRefs() {
    for (const id of [
      "watch-form", "paste", "paste-count", "paste-error", "choose-file", "csv-file",
      "load-starter", "download-starter", "clear-input", "watch-options",
      "description-filter", "description-error", "check-spending", "spending-dates",
      "spending-start", "spending-end", "spending-error", "review-button", "run-button",
      "refresh-button", "stop-button", "form-status", "request-error", "request-error-title",
      "request-error-message", "request-error-meta", "request-error-details",
      "request-error-json", "plan-panel", "plan-title", "plan-summary", "plan-warnings",
      "plan-body", "results-panel", "results-title", "results-summary", "result-actions",
      "result-message", "row-cards", "watch-limit", "watch-limit-error",
      "watch-open", "watch-count", "watch-dialog",
      "watch-close", "watch-message", "watch-list", "watch-empty", "watch-storage",
      "app-status", "toast",
    ]) {
      refs[id] = document.getElementById(id);
    }
  }

  /* --------------------------------------------------------------------- *
   * Small DOM and value helpers (mirrors workbench.js conventions)
   * --------------------------------------------------------------------- */

  function make(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }

  function append(parent, ...children) {
    for (const child of children) {
      if (child !== null && child !== undefined) parent.append(child);
    }
    return parent;
  }

  function clear(node) {
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function hasOwn(object, key) {
    return Object.prototype.hasOwnProperty.call(object, key);
  }

  function isPlainObject(value) {
    return typeof value === "object" && value !== null && !Array.isArray(value);
  }

  function plural(count, one, many) {
    return count === 1 ? one : many;
  }

  function humanizeKey(key) {
    return String(key)
      .replace(/[_-]+/g, " ")
      .replace(/\b\w/g, (c) => c.toUpperCase());
  }

  function fieldLabel(key) {
    return hasOwn(FIELD_LABELS, key) ? FIELD_LABELS[key] : humanizeKey(key);
  }

  function truncate(text, limit) {
    const value = String(text ?? "");
    return value.length <= limit ? value : `${value.slice(0, limit - 1)}…`;
  }

  function announce(message) {
    window.clearTimeout(state.announceTimer);
    refs["app-status"].textContent = "";
    state.announceTimer = window.setTimeout(() => {
      refs["app-status"].textContent = message;
    }, 30);
  }

  function showToast(message) {
    window.clearTimeout(state.toastTimer);
    refs["toast"].textContent = message;
    refs["toast"].hidden = false;
    state.toastTimer = window.setTimeout(() => {
      refs["toast"].hidden = true;
      refs["toast"].textContent = "";
    }, 5200);
  }

  function setFormStatus(message, tone = "info") {
    const text = message || "";
    refs["form-status"].textContent = text;
    refs["form-status"].className = `form-status${text ? ` tone-${tone}` : ""}`;
  }

  function scrollIntoView(element, block = "start") {
    if (!element) return;
    element.scrollIntoView({ behavior: "smooth", block });
  }

  function downloadBlob(blob, filename) {
    const url = URL.createObjectURL(blob);
    const anchor = make("a");
    anchor.href = url;
    anchor.download = filename;
    anchor.rel = "noopener";
    document.body.append(anchor);
    anchor.click();
    anchor.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 1200);
  }

  function errorDetail(message, options = {}) {
    return {
      message,
      code: options.code || "",
      status: options.status || 0,
      retryable: Boolean(options.retryable),
      details: options.details === undefined ? null : options.details,
    };
  }

  function errorText(error) {
    const message = error?.message || "The request could not be completed.";
    const meta = [];
    if (error?.code) meta.push(`code ${error.code}`);
    if (error?.status) meta.push(`HTTP ${error.status}`);
    if (error?.retryable) meta.push("retryable");
    return meta.length ? `${message} (${meta.join(", ")})` : message;
  }

  function responseFailure(response, payload) {
    const envelope =
      isPlainObject(payload) && isPlainObject(payload.error) ? payload.error : null;
    if (envelope) {
      return errorDetail(
        typeof envelope.message === "string" && envelope.message
          ? envelope.message
          : `The server returned HTTP ${response.status}.`,
        {
          code: typeof envelope.code === "string" ? envelope.code : "",
          status: response.status,
          retryable: envelope.retryable === true,
          details: envelope.details,
        },
      );
    }
    if (response.status === 404 || response.status === 405) {
      return errorDetail(
        "Named workflows are not enabled on this server. Start it with `pergamon serve`, then reload this page.",
        { code: "workflows_unavailable", status: response.status },
      );
    }
    return errorDetail(
      `The server returned HTTP ${response.status} without an error message.`,
      { code: "http_error", status: response.status },
    );
  }

  async function postJson(path, payload, signal) {
    const controller = new AbortController();
    const timer = window.setTimeout(() => controller.abort(), REQUEST_TIMEOUT_MS);
    if (signal) {
      signal.addEventListener("abort", () => controller.abort(), { once: true });
    }
    let response;
    try {
      response = await fetch(path, {
        method: "POST",
        headers: {
          Accept: "application/json",
          "Content-Type": "application/json",
        },
        body: JSON.stringify(payload),
        cache: "no-store",
        credentials: "same-origin",
        signal: controller.signal,
      });
    } catch (error) {
      if (error && error.name === "AbortError") {
        if (state.stop) {
          throw errorDetail("Stopped before this call finished.", { code: "stopped" });
        }
        throw errorDetail(
          `The page stopped waiting after ${REQUEST_TIMEOUT_MS / 1000} seconds. Try again or lower the list size.`,
          { code: "timeout" },
        );
      }
      throw errorDetail(
        "Cannot reach the Pergamon server. Check that it is running, then try again.",
        { code: "network" },
      );
    } finally {
      window.clearTimeout(timer);
    }

    let text = "";
    let data = null;
    try {
      text = await response.text();
    } catch {
      throw errorDetail("The server response could not be read.", {
        code: "unreadable_response",
        status: response.status,
      });
    }
    if (text) {
      try {
        data = JSON.parse(text);
      } catch {
        data = null;
      }
    }
    if (!response.ok) throw responseFailure(response, data);
    if (!isWorkflowReport(data)) {
      throw errorDetail("The server response did not match the workflow report format.", {
        code: "invalid_report",
        status: response.status,
      });
    }
    return data;
  }

  /* --------------------------------------------------------------------- *
   * Report shape checks
   * --------------------------------------------------------------------- */

  function isWorkflowReport(value) {
    if (!isPlainObject(value)) return false;
    if (typeof value.status !== "string" || typeof value.guidance !== "string") return false;
    if (!hasOwn(STATUS_META, value.status)) return false;
    if (!Array.isArray(value.rows) || !Array.isArray(value.sources)) return false;
    if (!isPlainObject(value.coverage) || !isPlainObject(value.recipe)) return false;
    return true;
  }

  function isSnapshot(value) {
    return (
      isPlainObject(value) &&
      typeof value.query_hash === "string" &&
      isPlainObject(value.entries) &&
      typeof value.exhaustive === "boolean"
    );
  }

  function isFact(value) {
    return (
      isPlainObject(value) &&
      hasOwn(value, "value") &&
      Number.isInteger(value.source) &&
      typeof value.record_id === "string" &&
      typeof value.path === "string"
    );
  }

  function reportRows(report) {
    return Array.isArray(report?.rows) ? report.rows.filter(isPlainObject) : [];
  }

  function factValue(row, key) {
    const fact = isPlainObject(row?.fields) ? row.fields[key] : null;
    if (!isFact(fact)) return null;
    return { fact, value: fact.value };
  }

  function sourceUrls(report, fact) {
    const source = Array.isArray(report?.sources) ? report.sources[fact.source] : null;
    const urls = isPlainObject(source?.provenance) ? source.provenance.source_urls : null;
    return Array.isArray(urls) ? urls.filter((u) => typeof u === "string" && u) : [];
  }

  function safeHref(raw) {
    if (typeof raw !== "string") return null;
    try {
      const url = new URL(raw);
      if (url.protocol !== "https:" && url.protocol !== "http:") return null;
      return url.href;
    } catch {
      return null;
    }
  }

  function safeLink(raw, label) {
    const href = safeHref(raw);
    if (!href) return null;
    const link = make("a", null, label || raw);
    link.href = href;
    link.rel = "noopener noreferrer nofollow";
    link.target = "_blank";
    return link;
  }

  function statusBadge(status) {
    const meta = STATUS_META[status] || { label: humanizeKey(status || "unknown"), tone: "neutral" };
    const badge = make("span", `status tone-${meta.tone}`);
    const dot = make("span", "status-dot");
    dot.setAttribute("aria-hidden", "true");
    append(badge, dot, document.createTextNode(meta.label));
    return badge;
  }

  function confidenceBadge(value) {
    const labels = { direct: "Direct", corroborated: "Corroborated", candidate: "Candidate" };
    const label = labels[value] || humanizeKey(value || "unknown");
    const badge = make("span", `confidence ${labels[value] ? value : ""}`.trim(), label);
    return badge;
  }

  function formatTimestamp(value) {
    if (typeof value !== "string") return "";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return "";
    return date.toLocaleString(undefined, {
      year: "numeric", month: "short", day: "numeric",
      hour: "2-digit", minute: "2-digit",
    });
  }

  /* --------------------------------------------------------------------- *
   * CSV reading and row validation
   * --------------------------------------------------------------------- */

  function parseCsv(text) {
    const rows = [];
    let row = [];
    let field = "";
    let quoted = false;
    for (let index = 0; index < text.length; index += 1) {
      const char = text[index];
      if (quoted) {
        if (char === '"') {
          if (text[index + 1] === '"') {
            field += '"';
            index += 1;
          } else {
            quoted = false;
          }
        } else {
          field += char;
        }
      } else if (char === '"') {
        quoted = true;
      } else if (char === ",") {
        row.push(field);
        field = "";
      } else if (char === "\n" || char === "\r") {
        if (char === "\r" && text[index + 1] === "\n") index += 1;
        row.push(field);
        field = "";
        rows.push(row);
        row = [];
      } else {
        field += char;
      }
    }
    if (quoted) return null;
    row.push(field);
    rows.push(row);
    return rows.filter((cells) => cells.length > 1 || cells[0].trim() !== "");
  }

  function parseWatchlist(text) {
    const warnings = [];
    const table = parseCsv(text.replace(/^\uFEFF/, ""));
    if (!table) return { rows: [], warnings: [], fatal: "A quoted field is missing its closing quote." };
    if (!table.length) {
      return { rows: [], warnings: ["The list is empty."], header: null };
    }
    const header = table[0].map((cell) => cell.trim().toLowerCase());
    if (header.some((name, i) => name && header.indexOf(name) !== i)) {
      return {rows: [], warnings: [], fatal: "Each column needs a unique name."};
    }
    if (!header.includes("company")) {
      return {
        rows: [],
        warnings: [],
        header,
        fatal: 'The first row must be a header containing a "company" column.',
      };
    }
    const known = new Set(["company", "provider", "board", "lei"]);
    const ignored = header.filter((name) => name && !known.has(name));
    if (ignored.length) {
      warnings.push(`Ignored column${plural(ignored.length, "", "s")}: ${ignored.join(", ")}.`);
    }
    const column = (name) => header.indexOf(name);
    const atCompany = column("company");
    const atProvider = column("provider");
    const atBoard = column("board");
    const atLei = column("lei");

    const rows = [];
    for (let index = 1; index < table.length; index += 1) {
      const cells = table[index];
      const raw = {
        company: atCompany >= 0 ? (cells[atCompany] ?? "").trim() : "",
        provider: atProvider >= 0 ? (cells[atProvider] ?? "").trim().toLowerCase() : "",
        board: atBoard >= 0 ? (cells[atBoard] ?? "").trim() : "",
        lei: atLei >= 0 ? (cells[atLei] ?? "").trim().toUpperCase() : "",
      };
      const errors = [];
      if (!raw.company && !raw.lei) {
        errors.push("A company name or an LEI is required.");
      }
      if (raw.lei && !LEI_PATTERN.test(raw.lei)) {
        errors.push("The LEI must be exactly 20 letters or digits.");
      }
      if (raw.company && raw.company.length > NAME_MAX) {
        errors.push(`The company name is longer than ${NAME_MAX} characters.`);
      }
      if (raw.provider || raw.board) {
        if (!raw.provider || !raw.board) {
          errors.push("A hiring check needs both a provider and a board.");
        } else if (!HIRING_PROVIDERS.includes(raw.provider)) {
          errors.push(`Unknown hiring provider "${raw.provider}". Known: ${HIRING_PROVIDERS.join(", ")}.`);
        } else if (!BOARD_PATTERN.test(raw.board) || raw.board.length > 120) {
          errors.push("The board identifier may only contain letters, digits, _ and -.");
        }
      }
      if (cells.length > header.length) {
        errors.push("More values than header columns; check for an unquoted comma.");
      }
      rows.push({ line: index + 1, ...raw, errors, calls: [] });

    }
    return { rows, warnings, header };
  }

  function rowHasHiring(row) {
    return Boolean(row.provider && row.board);
  }

  function plannedCalls(row) {
    const calls = [];
    if (row.lei) calls.push({ kind: "company", label: "Company record by LEI" });
    else if (row.company) calls.push({ kind: "company", label: "Company candidates by legal name" });
    if (rowHasHiring(row)) calls.push({ kind: "hiring", label: `Hiring board ${row.provider}/${row.board}` });
    if (spendingEnabled() && row.company) calls.push({ kind: "spending", label: "Federal contract awards by recipient name" });
    return calls;
  }

  function spendingEnabled() {
    return refs["check-spending"].checked;
  }

  function spendingWindow() {
    const start = refs["spending-start"].value;
    const end = refs["spending-end"].value;
    return { start, end };
  }

  function validateOptions() {
    let problem = "";
    const description = refs["description-filter"].value.trim();
    const limitValue = Number(refs["watch-limit"].value);
    if (!Number.isInteger(limitValue) || limitValue < 1 || limitValue > 20) {
      problem = "Records per call must be a whole number from 1 to 20.";
    }
    if (spendingEnabled()) {
      const { start, end } = spendingWindow();
      if (!start || !end) {
        problem = "An award window start and end date are required to check federal awards.";
      } else if (start > end) {
        problem = "The award window start must not follow its end.";
      }
    }
    for (const id of ["description-error", "spending-error", "watch-limit-error"]) {
      refs[id].hidden = true;
      refs[id].textContent = "";
    }
    if (problem) {
      refs["watch-options"].open = true;
      const target = problem.startsWith("Records") ? "watch-limit-error" : "spending-error";
      refs[target].textContent = problem;
      refs[target].hidden = false;
    }
    return { description, problem };
  }

  /* --------------------------------------------------------------------- *
   * Review rendering
   * --------------------------------------------------------------------- */

  function rowTone(row) {
    if (row.errors.length) return "error";
    if (!plannedCalls(row).length) return "idle";
    return "ready";
  }

  function renderReview() {
    const text = refs["paste"].value;
    const parsed = parseWatchlist(text);
    refs["results-panel"].hidden = true;
    state.rows = parsed.rows;
    state.reviewedText = text;
    state.reviewed = false;
    refs["run-button"].disabled = true;
    refs["refresh-button"].disabled = true;

    const counts = {
      ready: 0, error: 0, idle: 0,
    };
    for (const row of parsed.rows) counts[rowTone(row)] += 1;
    refs["paste-count"].textContent = `${parsed.rows.length} ${plural(parsed.rows.length, "row", "rows")}`;

    refs["plan-panel"].hidden = parsed.rows.length === 0 && !parsed.fatal && parsed.warnings.length === 0;
    clear(refs["plan-body"]);
    clear(refs["plan-warnings"]);

    if (parsed.fatal) {
      refs["paste-error"].textContent = parsed.fatal;
      refs["paste-error"].hidden = false;
      refs["plan-summary"].textContent = "Nothing can be planned until the header is fixed.";
      refs["plan-panel"].hidden = false;
      return;
    }
    refs["paste-error"].hidden = true;

    if (parsed.warnings.length) {
      refs["plan-warnings"].hidden = false;
      for (const warning of parsed.warnings) {
        append(refs["plan-warnings"], make("li", null, warning));
      }
    } else {
      refs["plan-warnings"].hidden = true;
    }

    const options = validateOptions();
    if (options.problem) {
      refs["plan-summary"].textContent = "Fix the shared option error, then review again.";
      refs["plan-panel"].hidden = false;
      return;
    }

    for (const row of parsed.rows) {
      const tone = rowTone(row);
      const tr = make("tr", tone === "error" ? "is-error" : "");
      append(tr, make("td", null, String(row.line)));
      append(tr, make("td", "watch-cell-name", row.company || "—"));

      const identity = make("td", "watch-cell-mono");
      if (row.lei) identity.textContent = `GLEIF · LEI ${row.lei}`;
      else if (row.company) identity.textContent = 'GLEIF · name candidates';
      else identity.textContent = "—";
      append(tr, identity);

      const hiring = make("td", "watch-cell-mono");
      hiring.textContent = rowHasHiring(row)
        ? `Hiring · ${row.provider}/${row.board}`
        : "—";
      append(tr, hiring);

      const awards = make("td");
      awards.textContent = spendingEnabled() && row.company ? "USAspending · recipient name" : "—";
      append(tr, awards);

      const cell = make("td");
      if (tone === "error") {
        append(cell, statusBadge("failed"));
        append(cell, make("div", "call-error", row.errors.join(" ")));
      } else if (tone === "idle") {
        append(cell, make("span", "watch-empty-note", "Nothing to call"));
      } else {
        append(cell, make("span", null, "Ready"));
      }
      append(tr, cell);
      append(refs["plan-body"], tr);
    }

    const planned = counts.ready;
    const filterNote = options.description
      ? ` Hiring calls include the description filter “${truncate(options.description, 60)}”.`
      : "";
    refs["plan-summary"].textContent =
      `${planned} ${plural(planned, "row has", "rows have")} planned calls, ` +
      `${counts.error} ${plural(counts.error, "row needs", "rows need")} fixing.${filterNote} ` +
      "Rows with errors stay on the list. Only ready rows will run.";
    refs["plan-panel"].hidden = parsed.rows.length === 0;
    if (planned > 0) {
      state.reviewed = true;
      refs["run-button"].disabled = state.busy;
      setFormStatus(
        "Review ready. No publisher was contacted. Choose Run watchlist to read the public sources.",
        "info",
      );
      announce("Review ready offline. Run watchlist contacts publishers.");
    } else if (parsed.rows.length) {
      setFormStatus(counts.error ? "Fix the listed rows, then review again." : "", counts.error ? "error" : "info");
    }
  }

  /* --------------------------------------------------------------------- *
   * Run engine
   * --------------------------------------------------------------------- */

  function callLimit() {
    const value = Number(refs["watch-limit"].value);
    if (!Number.isInteger(value) || value < 1) return 1;
    return Math.min(value, 20);
  }

  function callPayload(kind, row, options, previous) {
    const base = { workflow: kind, limit: callLimit() };
    if (previous) {
      // A refresh re-validates the original recipe and compares against the snapshot.
      base.previous = previous;
      base.fresh = true;
    }
    if (kind === "company") {
      base.inputs = row.lei ? { lei: row.lei } : { legal_name: row.company };
    } else if (kind === "hiring") {
      base.inputs = { provider: row.provider, board: row.board };
      if (options.description) base.inputs.description = options.description;
    } else if (kind === "spending") {
      const { start, end } = spendingWindow();
      base.inputs = { recipient: row.company, start_date: start, end_date: end };
    }
    return base;
  }

  async function runRow(row, options, refresh) {
    const plan = plannedCalls(row);
    row.calls = [];
    for (const planned of plan) {
      if (state.stop) {
        row.calls.push({
          kind: planned.kind, label: planned.label, skipped: true,
          error: errorDetail("Stopped before this call.", { code: "stopped" }),
        });
        continue;
      }
      const previous = refresh ? row.lastSnapshots?.[planned.kind] ?? null : null;
      try {
        const report = await postJson(
          "/v1/workflows/run",
          callPayload(planned.kind, row, options, previous),
          state.abort.signal,
        );
        const snapshot = isSnapshot(report.snapshot) ? report.snapshot : null;
        row.calls.push({ kind: planned.kind, label: planned.label, report, snapshot });
        if (snapshot && !["failed", "preview"].includes(report.status)) {
          row.lastSnapshots = row.lastSnapshots || {};
          row.lastSnapshots[planned.kind] = snapshot;
        }
      } catch (error) {
        row.calls.push({
          kind: planned.kind, label: planned.label, error,
          snapshot: refresh ? row.lastSnapshots?.[planned.kind] ?? null : null,
        });
      }
    }
  }

  async function runWatchlist(refresh) {
    if (state.busy || !state.reviewed || state.reviewedText !== refs["paste"].value) return;
    const options = validateOptions();
    if (options.problem) return;
    const runnable = state.rows.filter((row) => rowTone(row) === "ready");
    if (!runnable.length) {
      setFormStatus("No valid rows to run. Fix the listed rows, then review again.", "error");
      return;
    }
    state.busy = true;
    state.stop = false;
    state.abort = new AbortController();
    refs["review-button"].disabled = true;
    refs["run-button"].disabled = true;
    refs["refresh-button"].disabled = true;
    refs["stop-button"].hidden = false;
    setInputsBusy(true);
    setFormStatus(
      refresh
        ? "Refreshing each row and comparing with its previous snapshot…"
        : "Reading public sources, one row at a time…",
      "info",
    );
    announce(refresh ? "Refreshing the watchlist against previous snapshots." : "Reading public sources for the watchlist.");

    for (const row of state.rows) {
      if (rowTone(row) !== "ready") continue;
      await runRow(row, options, refresh);
      renderResults();
    }

    state.busy = false;
    state.abort = null;
    refs["review-button"].disabled = false;
    refs["stop-button"].hidden = true;
    setInputsBusy(false);
    updateRefreshButton();
    refs["run-button"].disabled = false;

    const ran = state.rows.filter((row) => row.calls.some((call) => call.report || call.error));
    const failed = ran.filter((row) =>
      row.calls.some((call) => (call.error && call.error.code !== "stopped") || call.report?.status === "failed"),
    );
    const stopped = state.stop;
    setFormStatus(
      `${ran.length} of ${runnable.length} ${plural(runnable.length, "row", "rows")} ran` +
      `${failed.length ? `, ${failed.length} with a failure to review` : ""}` +
      `${stopped ? "; the rest were stopped and keep their inputs" : ""}.` +
      (refresh ? " Compare each row's changes below." : ""),
      failed.length ? "warn" : "ok",
    );
    announce(
      `Watchlist ${refresh ? "refresh" : "run"} finished. ${ran.length} rows, ${failed.length} failures.`,
    );
    renderResults();
    scrollIntoView(refs["results-panel"]);
  }

  function invalidateReview() {
    if (state.busy) return;
    state.reviewed = false;
    refs["run-button"].disabled = true;
    refs["refresh-button"].disabled = true;
    refs["plan-panel"].hidden = refs["results-panel"].hidden = true;
    setFormStatus("Review the edited inputs before running again.", "info");
  }

  function setInputsBusy(busy) {
    refs["watch-open"].disabled = busy;
    refs["paste"].disabled = busy;
    refs["description-filter"].disabled = busy;
    refs["check-spending"].disabled = busy;
    refs["spending-start"].disabled = busy;
    refs["spending-end"].disabled = busy;
    refs["watch-limit"].disabled = busy;
    refs["load-starter"].disabled = busy;
    refs["choose-file"].disabled = busy;
    refs["clear-input"].disabled = busy;
    refs["watch-form"].setAttribute("aria-busy", busy ? "true" : "false");
  }

  function stopRun() {
    if (!state.busy) return;
    state.stop = true;
    state.abort?.abort();
    setFormStatus("Stopping after the current call…", "info");
  }

  /* --------------------------------------------------------------------- *
   * Result rendering
   * --------------------------------------------------------------------- */

  function rowStatus(row) {
    if (row.errors.length) return "error";
    if (!row.calls.length) return "pending";
    if (row.calls.some((call) => call.skipped)) return "stopped";
    if (row.calls.some((call) => call.error)) return "failed";
    const statuses = row.calls.map((call) => call.report.status);
    if (statuses.includes("failed")) return "failed";
    if (statuses.includes("partial")) return "partial";
    if (statuses.every((status) => status === "empty")) return "empty";
    return "complete";
  }

  const ROW_STATUS_LABEL = Object.freeze({
    error: "Input error", pending: "Not run", stopped: "Stopped",
    failed: "Failed", partial: "Partial", empty: "No records", complete: "Complete",
  });

  function renderResults() {
    clear(refs["row-cards"]);
    const rows = state.rows;
    if (!rows.length) {
      refs["results-panel"].hidden = true;
      return;
    }
    const counts = {};
    for (const row of rows) {
      const status = rowStatus(row);
      counts[status] = (counts[status] || 0) + 1;
    }
    const summary = Object.entries(counts)
      .map(([status, count]) => `${count} ${ROW_STATUS_LABEL[status] || status}`)
      .join(" · ");
    refs["results-summary"].textContent = `${rows.length} ${plural(rows.length, "row", "rows")} · ${summary}`;
    refs["results-panel"].hidden = false;

    rows.forEach(renderRowCard);
    buildActions();
  }

  function renderRowCard(row) {
    const status = rowStatus(row);
    const card = make("article", `row-card${status === "error" || status === "failed" ? " is-error" : ""}`);

    const head = make("div", "row-card-head");
    append(head, make("span", "row-card-index", `#${row.line}`));
    append(head, make("h3", "row-card-name", row.company || "(no name)"));
    const badge = make("span", `status tone-${status === "failed" || status === "error" ? "danger" : status === "complete" ? "ok" : status === "partial" ? "warn" : "neutral"}`);
    const dot = make("span", "status-dot");
    dot.setAttribute("aria-hidden", "true");
    append(badge, dot, document.createTextNode(ROW_STATUS_LABEL[status] || status));
    append(head, badge);
    const inputLine = [
      row.lei ? `LEI ${row.lei}` : null,
      rowHasHiring(row) ? `${row.provider}/${row.board}` : null,
      spendingEnabled() && row.company ? "Federal awards" : null,
    ].filter(Boolean).join(" · ");
    append(head, make("span", "row-card-input", inputLine || "Identity only"));
    append(card, head);

    if (row.errors.length) {
      append(card, make("p", "row-card-error", row.errors.join(" ")));
      append(card, make("p", "watch-empty-note", "Correct the values in the list and review again."));
      append(refs["row-cards"], card);
      return;
    }

    if (!row.calls.length) {
      append(card, make("p", "watch-empty-note", "Not run yet."));
      append(refs["row-cards"], card);
      return;
    }

    for (const call of row.calls) renderCall(card, call);

    append(refs["row-cards"], card);
  }

  function renderCall(card, call) {
    const block = make("div", "call-block");
    const head = make("div", "call-head");
    append(head, make("span", "call-kind", call.kind === "company" ? "Identity" : call.kind === "hiring" ? "Hiring" : "Federal awards"));
    if (call.skipped) {
      append(head, make("span", "call-note", "Stopped before this call. Its input is preserved."));
      append(block, head);
      append(card, block);
      return;
    }
    if (call.error) {
      append(head, statusBadge("failed"));
      append(block, head);
      append(block, make("p", "call-error", errorText(call.error)));
      if (isPlainObject(call.error.details)) {
        const details = make("details", "alert-details");
        append(details, make("summary", null, "Technical details"));
        const pre = make("pre", null, JSON.stringify(call.error.details, null, 2));
        details.append(pre);
        append(block, details);
      }
      append(card, block);
      return;
    }

    const report = call.report;
    append(head, statusBadge(report.status));
    append(block, head);

    if (report.changes && report.status !== "failed") {
      append(block, changesLine(report.changes));
    }
    const rows = reportRows(report);
    if (!rows.length) {
      append(block, make("p", "call-note", report.guidance || "No records were returned."));
      appendEvidence(block, call);
      append(card, block);
      return;
    }

    if (call.kind === "hiring") {
      append(block, jobList(report, rows));
    } else if (call.kind === "spending") {
      append(block, awardList(report, rows));
    } else {
      append(block, identityList(report, rows));
    }
    appendEvidence(block, call);
    append(card, block);
  }

  function changesLine(changes) {
    const line = make("p", "changes-line");
    const parts = [];
    const counts = {
      added: Array.isArray(changes.added) ? changes.added.length : 0,
      changed: Array.isArray(changes.changed) ? changes.changed.length : 0,
      removed: Array.isArray(changes.removed) ? changes.removed.length : 0,
      unobserved: Array.isArray(changes.unobserved) ? changes.unobserved.length : 0,
    };
    if (counts.added) parts.push(`<span class="count-added">+${counts.added} added</span>`);
    if (counts.changed) parts.push(`<span class="count-changed">~${counts.changed} changed</span>`);
    if (counts.removed) parts.push(`<span class="count-removed">−${counts.removed} removed</span>`);
    if (counts.unobserved) {
      parts.push(`<span class="count-unobserved">${counts.unobserved} not observed (bounded window, not confirmed removed)</span>`);
    }
    line.innerHTML = parts.length ? `Compared with the previous snapshot: ${parts.join(", ")}.` :
      "Compared with the previous snapshot: no changes.";
    return line;
  }

  function factLine(report, row, key, highlight = false) {
    const found = factValue(row, key);
    if (!found) return null;
    const line = make("div", "fact-line");
    append(line, make("span", "fact-key", fieldLabel(key)));
    const value = make("span", `fact-value${highlight ? " is-match" : ""}`);
    const text = typeof found.value === "string" || typeof found.value === "number"
      ? String(found.value)
      : JSON.stringify(found.value);
    if (key === "url") {
      const link = safeLink(text, truncate(text, 90));
      value.append(link || document.createTextNode(text));
    } else {
      value.textContent = truncate(text, 220);
    }
    append(line, value);
    append(line, confidenceBadge(found.fact.confidence));
    const urls = sourceUrls(report, found.fact);
    if (urls.length) {
      const link = safeLink(urls[0], "publisher");
      if (link) append(line, link);
    }
    return line;
  }

  function identityList(report, rows) {
    const wrap = make("div", "call-facts");
    const first = rows[0];
    let shown = 0;
    for (const key of FACT_PRIORITY) {
      const line = factLine(report, first, key, key === "description_match");
      if (line) {
        append(wrap, line);
        shown += 1;
      }
      if (shown >= 6) break;
    }
    if (!shown) append(wrap, make("p", "call-note", "A candidate record was returned. Open the evidence to review it."));
    if (report.recipe.inputs.legal_name) {
      append(wrap, make("p", "call-more", `Name search returned ${rows.length} ${plural(rows.length, "candidate", "candidates")}. Confirm the entity using its LEI.`));
    } else {
      for (const row of rows.slice(1)) {
        const parent = factValue(row, "parent.title")?.value;
        if (parent) append(wrap, make("p", "call-more", `${factValue(row, "role")?.value || "Reported"} parent · ${parent}`));
      }
    }
    return wrap;
  }

  function jobList(report, rows) {
    const wrap = make("div");
    const list = make("ul", "call-jobs");
    const shown = rows.slice(0, 4);
    for (const row of shown) {
      const item = make("li");
      const title = factValue(row, "title")?.value;
      append(item, make("strong", null, truncate(String(title ?? "Untitled role"), 120)));
      const posted = factValue(row, "posted_at")?.value;
      if (posted) append(item, make("span", "call-note", `posted ${String(posted).slice(0, 10)}`));
      const match = factValue(row, "description_match");
      if (match) {
        const badge = make("span", "fact-value is-match", `Description match: ${String(match.value)}`);
        badge.title = "The shared description filter matched this posting.";
        append(item, badge);
      }
      const url = factValue(row, "url")?.value;
      const link = safeLink(String(url ?? ""), "posting");
      if (link) append(item, link);
      append(list, item);
    }
    append(wrap, list);
    if (rows.length > shown.length) {
      append(wrap, make("p", "call-more", `${rows.length - shown.length} more listing${plural(rows.length - shown.length, "", "s")} in the evidence below.`));
    }
    return wrap;
  }

  function awardList(report, rows) {
    const wrap = make("div");
    const list = make("ul", "call-jobs");
    for (const row of rows.slice(0, 3)) {
      const item = make("li");
      const title = factValue(row, "title")?.value ?? factValue(row, "recipient_name")?.value;
      append(item, make("strong", null, truncate(String(title ?? "Award"), 120)));
      const amount = factValue(row, "amount")?.value;
      if (amount !== null && amount !== undefined) {
        append(item, make("span", null, String(amount) + " " + (factValue(row, "currency")?.value || "")));
      }
      const agency = factValue(row, "awarding_agency")?.value;
      if (agency) append(item, make("span", "call-note", truncate(String(agency), 60)));
      append(list, item);
    }
    append(wrap, list);
    append(wrap, make("p", "call-more", "Confirm the recipient identifier before attributing this award."));
    return wrap;
  }

  function appendEvidence(block, call) {
    const report = call.report;
    const rows = reportRows(report);
    const details = make("details", "evidence-card");
    const summary = make("summary", "evidence-button");
    const parts = [`Evidence and sources`];
    if (rows.length) parts.push(`${rows.length} ${plural(rows.length, "record", "records")}`);
    parts.push(`${report.sources.length} ${plural(report.sources.length, "source call", "source calls")}`);
    append(summary, make("span", "evidence-counts", parts.join(" · ")));
    details.append(summary);

    const body = make("div", "report-body");
    const guidance = make("p", "call-note", report.guidance);
    body.append(guidance);

    const limitations = Array.isArray(report.coverage?.limitations) ? report.coverage.limitations : [];
    if (limitations.length) {
      const list = make("ul", "warning-list");
      for (const limitation of limitations) list.append(make("li", null, String(limitation)));
      body.append(list);
    }

    if (rows.length) {
      const scroll = make("div", "table-scroll");
      const table = make("table", "watch-table");
      const thead = make("thead");
      const headRow = make("tr");
      for (const label of ["Record", "Field", "Value", "Confidence", "Publisher"]) {
        const th = make("th", null, label);
        th.scope = "col";
        append(headRow, th);
      }
      append(thead, headRow);
      const tbody = make("tbody");
      for (const row of rows) {
        const keys = Object.keys(row.fields || {});
        for (const key of keys) {
          const found = factValue(row, key);
          if (!found) continue;
          const tr = make("tr");
          append(tr, make("td", null, truncate(row.key, 46)));
          append(tr, make("td", null, fieldLabel(key)));
          const valueCell = make("td", "watch-cell-mono");
          const text = typeof found.value === "string" || typeof found.value === "number"
            ? String(found.value)
            : JSON.stringify(found.value);
          if (key === "url") {
            const link = safeLink(text, truncate(text, 80));
            if (link) valueCell.append(link);
            else valueCell.textContent = truncate(text, 120);
          } else {
            valueCell.textContent = text;
          }
          append(tr, valueCell);
          const confidenceCell = make("td");
          append(confidenceCell, confidenceBadge(found.fact.confidence));
          append(tr, confidenceCell);
          const urls = sourceUrls(report, found.fact);
          const publisherCell = make("td");
          const link = urls.length ? safeLink(urls[0], "source") : null;
          if (link) publisherCell.append(link);
          else publisherCell.textContent = "—";
          append(tr, publisherCell);
          append(tbody, tr);
        }
      }
      append(table, thead, tbody);
      append(scroll, table);
      body.append(scroll);
    } else if (report.sources.length) {
      const list = make("ul", "call-jobs");
      report.sources.forEach((source) => {
        const call = isPlainObject(source?.call) ? source.call : {};
        const item = make("li");
        append(item, make("span", null, `${call.provider || "unknown"} / ${call.capability || "unknown call"}`));
        append(item, make("span", "call-note", source.status === "error"
          ? `failed: ${truncate(String(source.error?.message || "unknown error"), 140)}`
          : source.status));
        append(list, item);
      });
      body.append(list);
    }

    if (isSnapshot(report.snapshot)) {
      body.append(make("p", "call-note", "A snapshot is stored locally with this result so a later refresh can compare changes."));
    }
    details.append(body);
    append(block, details);
  }

  /* --------------------------------------------------------------------- *
   * Result actions: CSV export and save
   * --------------------------------------------------------------------- */

  function safeCell(value) {
    let text = String(value ?? "");
    text = text.replace(/[\r\n]+/g, " ").replace(/[\u0000-\u001f]/g, "");
    if (/^[=+\-@\t]/.test(text)) text = `'${text}`;
    if (/[",]/.test(text)) text = `"${text.replace(/"/g, '""')}"`;
    return text;
  }

  function buildReportCsv() {
    const header = [
      "row", "company", "lei", "provider", "board",
      "check", "status", "record", "title", "parent", "recipient", "amount", "agency",
      "description_match", "record_url", "error", "evidence_urls", "changes",
    ];
    const lines = [header.join(",")];
    for (const row of state.rows) {
      const base = [row.line, row.company, row.lei, row.provider, row.board];
      for (const call of row.calls.length ? row.calls : [{kind: "none"}]) {
        const report = call.report;
        const rows = reportRows(report);
        const status = call.skipped ? "stopped" : call.error ? "failed" : report?.status || rowStatus(row);
        const reason = call.error ? errorText(call.error) : row.errors.join(" ") ||
          (report?.status === "failed" ? report.guidance : "");
        for (const record of rows.length ? rows : [null]) {
          const urls = new Set();
          for (const fact of Object.values(record?.fields || {})) {
            if (isFact(fact)) for (const url of sourceUrls(report, fact)) urls.add(url);
          }
          const values = ["title", "parent.title", "recipient_name", "amount", "awarding_agency",
            "description_match", "url"].map(key => factValue(record, key)?.value);
          lines.push([...base, call.kind, status, record?.key, ...values, reason,
            [...urls].join(" | "), report?.changes && JSON.stringify(report.changes)].map(safeCell).join(","));
        }
      }
    }
    return lines.join("\r\n") + "\r\n";
  }

  function buildActions() {
    clear(refs["result-actions"]);
    const exportButton = make("button", "button secondary", "Download report CSV");
    exportButton.type = "button";
    exportButton.addEventListener("click", () => {
      const blob = new Blob([buildReportCsv()], { type: "text/csv;charset=utf-8" });
      downloadBlob(blob, "pergamon-watch.csv");
      announce("The report CSV was written by this page from the results in view.");
    });
    const saveButton = make("button", "button secondary", "Save watchlist");
    saveButton.type = "button";
    saveButton.addEventListener("click", () => saveCurrent());
    saveButton.disabled = exportButton.disabled = state.busy;
    append(refs["result-actions"], exportButton, saveButton);
  }

  /* --------------------------------------------------------------------- *
   * Local library (save / reopen)
   * --------------------------------------------------------------------- */

  function libraryRead() {
    let raw;
    try {
      raw = window.localStorage.getItem(STORE_KEY);
    } catch {
      return { entries: [], writable: false, problem: "This browser blocks local storage. Saving is unavailable here." };
    }
    if (raw === null) return { entries: [], writable: true, problem: "" };
    let data;
    try {
      data = JSON.parse(raw);
    } catch {
      return { entries: [], writable: false, problem: "The saved library could not be read. Saving is disabled to avoid losing data." };
    }
    if (!Array.isArray(data)) {
      return { entries: [], writable: false, problem: "The saved library has an unexpected format. Saving is disabled." };
    }
    const entries = data.filter((item) => isPlainObject(item) && item.version === STORE_VERSION);
    return { entries, writable: true, problem: "" };
  }

  function libraryWrite(entries) {
    try {
      window.localStorage.setItem(STORE_KEY, JSON.stringify(entries));
      return { ok: true };
    } catch (error) {
      const quota = error && (error.name === "QuotaExceededError" || error.code === 22);
      return {
        ok: false,
        message: quota
          ? "The browser's local storage is full. Delete a saved watchlist, then try again."
          : "The saved watchlist could not be written in this browser.",
      };
    }
  }

  function serializableRows() {
    return state.rows.map((row) => ({
      line: row.line,
      company: row.company,
      provider: row.provider,
      board: row.board,
      lei: row.lei,
      errors: row.errors,
      lastSnapshots: row.lastSnapshots || null,
      calls: row.calls.map((call) => ({
        kind: call.kind,
        label: call.label,
        skipped: Boolean(call.skipped),
        error: call.error ? { message: call.error.message, code: call.error.code, status: call.error.status } : null,
        report: call.report || null,
        snapshot: call.snapshot || null,
      })),
    }));
  }

  function saveCurrent() {
    if (!state.rows.length) {
      showToast("Nothing to save yet. Paste a list first.");
      return;
    }
    const entry = {
      version: STORE_VERSION,
      id: `watch-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`,
      savedAt: new Date().toISOString(),
      label: `${state.rows.length} ${plural(state.rows.length, "row", "rows")} · ${new Date().toLocaleDateString()}`,
      options: {
        description: refs["description-filter"].value.trim(),
        limit: callLimit(),
        checkSpending: spendingEnabled(),
        spendingStart: refs["spending-start"].value,
        spendingEnd: refs["spending-end"].value,
      },
      rows: serializableRows(),
    };
    const library = libraryRead();
    if (!library.writable) {
      showToast(library.problem);
      return;
    }
    const entries = [entry, ...library.entries];
    const written = libraryWrite(entries);
    if (!written.ok) {
      showToast(written.message);
      return;
    }
    renderLibraryCount();
    showToast("Watchlist saved in this browser, including snapshots for later comparison.");
    announce("Watchlist saved locally.");
  }

  function restoreEntry(entry) {
    const rows = (Array.isArray(entry.rows) ? entry.rows : []).filter(isPlainObject).map((row) => ({
      line: Number.isInteger(row.line) ? row.line : 0,
      company: typeof row.company === "string" ? row.company : "",
      provider: typeof row.provider === "string" ? row.provider : "",
      board: typeof row.board === "string" ? row.board : "",
      lei: typeof row.lei === "string" ? row.lei : "",
      errors: Array.isArray(row.errors) ? row.errors.map(String) : [],
      lastSnapshots: isPlainObject(row.lastSnapshots) ? row.lastSnapshots : null,
      calls: Array.isArray(row.calls) ? row.calls.filter(isPlainObject) : [],
    }));
    state.rows = rows;
    state.fromSaved = entry;
    const options = isPlainObject(entry.options) ? entry.options : {};
    refs["description-filter"].value = typeof options.description === "string" ? options.description : "";
    refs["check-spending"].checked = options.checkSpending === true;
    refs["spending-start"].value = typeof options.spendingStart === "string" ? options.spendingStart : "";
    refs["spending-end"].value = typeof options.spendingEnd === "string" ? options.spendingEnd : "";
    refs["watch-limit"].value = options.limit ?? 5;
    refs["spending-dates"].hidden = !spendingEnabled();
    refs["plan-panel"].hidden = true;
    state.reviewedText = refs["paste"].value = toCsvText(rows);
    refs["paste-count"].textContent = `${rows.length} ${plural(rows.length, "row", "rows")}`;
    state.reviewed = rows.some((row) => rowTone(row) === "ready");
    refs["run-button"].disabled = !state.reviewed || state.busy;
    updateRefreshButton();
    renderResults();
    setFormStatus(
      "Opened from this browser's local library. No publisher was contacted. Refresh & compare reruns the saved calls against their snapshots.",
      "info",
    );
    announce("Saved watchlist opened offline.");
  }

  function toCsvText(rows) {
    const lines = ["company,provider,board,lei"];
    for (const row of rows) {
      lines.push([row.company, row.provider, row.board, row.lei].map(safeCell).join(","));
    }
    return lines.join("\n");
  }

  function renderLibraryCount() {
    const library = libraryRead();
    refs["watch-count"].textContent = String(library.entries.length);
    if (library.problem) {
      refs["watch-storage"].textContent = library.problem;
      refs["watch-storage"].hidden = false;
    } else {
      refs["watch-storage"].hidden = true;
    }
    return library;
  }

  function renderLibrary() {
    const library = renderLibraryCount();
    clear(refs["watch-list"]);
    refs["watch-empty"].hidden = library.entries.length > 0;
    for (const entry of library.entries) {
      const item = make("li", "saved-item");
      const open = make("button", "button tertiary", "Open");
      open.type = "button";
      open.addEventListener("click", () => {
        restoreEntry(entry);
        refs["watch-dialog"].close();
        scrollIntoView(refs["results-panel"]);
      });
      const remove = make("button", "button tertiary", "Delete");
      remove.type = "button";
      remove.addEventListener("click", () => {
        const rest = library.entries.filter((candidate) => candidate.id !== entry.id);
        const written = libraryWrite(rest);
        if (written.ok) renderLibrary();
        else showToast(written.message);
      });
      const label = make("div");
      append(label, make("strong", "saved-question", entry.label || "Watchlist"));
      const meta = make("div", "saved-meta");
      meta.textContent = `Saved ${formatTimestamp(entry.savedAt)}`;
      append(label, meta);
      const actions = make("div", "saved-actions");
      append(actions, open, remove);
      append(item, label, actions);
      append(refs["watch-list"], item);
    }
  }

  function updateRefreshButton() {
    const hasSnapshots = state.rows.some((row) =>
      Object.keys(row.lastSnapshots || {}).length > 0 ||
      row.calls.some((call) => isSnapshot(call.snapshot)),
    );
    refs["refresh-button"].disabled = !hasSnapshots || state.busy;
  }

  /* --------------------------------------------------------------------- *
   * Wiring
   * --------------------------------------------------------------------- */

  function setDefaultSpendingWindow() {
    const end = new Date();
    const start = new Date(end);
    start.setFullYear(start.getFullYear() - 2);
    const iso = (date) => date.toISOString().slice(0, 10);
    refs["spending-end"].value = iso(end);
    refs["spending-start"].value = iso(start);
  }

  function wire() {
    refs["watch-form"].addEventListener("submit", event => event.preventDefault());
    let parseTimer = 0;
    refs["paste"].addEventListener("input", () => {
      invalidateReview();
      window.clearTimeout(parseTimer);
      parseTimer = window.setTimeout(() => {
        const text = refs["paste"].value;
        const parsed = parseWatchlist(text);
        refs["paste-count"].textContent = `${parsed.rows.length} ${plural(parsed.rows.length, "row", "rows")}`;
        if (parsed.fatal) {
          refs["paste-error"].textContent = parsed.fatal;
          refs["paste-error"].hidden = false;
        } else {
          refs["paste-error"].hidden = true;
        }
        // Editing the list invalidates the review; typing the same text again does not.
        if (text !== state.reviewedText) {
          state.reviewed = false;
          refs["run-button"].disabled = true;
          refs["refresh-button"].disabled = true;
        }
      }, 220);
    });

    refs["choose-file"].addEventListener("click", () => refs["csv-file"].click());
    refs["csv-file"].addEventListener("change", () => {
      const file = refs["csv-file"].files?.[0];
      if (!file) return;
      const reader = new FileReader();
      reader.onload = () => {
        refs["paste"].value = String(reader.result || "");
        renderReview();
      };
      reader.onerror = () => setFormStatus("Could not open that CSV. Paste the rows instead.", "error");
      reader.readAsText(file);
      refs["csv-file"].value = "";
    });

    refs["load-starter"].addEventListener("click", () => {
      refs["paste"].value = STARTER_CSV;
      renderReview();
    });

    refs["download-starter"].addEventListener("click", (event) => {
      event.preventDefault();
      const blob = new Blob([STARTER_CSV], { type: "text/csv;charset=utf-8" });
      downloadBlob(blob, "pergamon-watch-starter.csv");
      if (state.starterUrl) URL.revokeObjectURL(state.starterUrl);
    });

    refs["clear-input"].addEventListener("click", () => {
      refs["paste"].value = "";
      state.rows = [];
      state.reviewed = false;
      refs["run-button"].disabled = true;
      refs["refresh-button"].disabled = true;
      refs["paste-count"].textContent = "0 rows";
      refs["plan-panel"].hidden = true;
      refs["results-panel"].hidden = true;
      refs["paste"].focus();
    });

    refs["check-spending"].addEventListener("change", () => {
      refs["spending-dates"].hidden = !spendingEnabled();
      invalidateReview();
    });
    for (const id of ["description-filter", "spending-start", "spending-end", "watch-limit"]) {
      refs[id].addEventListener("input", invalidateReview);
    }

    refs["review-button"].addEventListener("click", () => {
      clearRequestError();
      renderReview();
      if (!refs["plan-panel"].hidden) scrollIntoView(refs["plan-panel"], "nearest");
    });

    refs["run-button"].addEventListener("click", () => void runWatchlist(false));
    refs["refresh-button"].addEventListener("click", () => void runWatchlist(true));
    refs["stop-button"].addEventListener("click", stopRun);

    refs["watch-open"].addEventListener("click", () => {
      renderLibrary();
      refs["watch-dialog"].showModal();
    });
    refs["watch-close"].addEventListener("click", () => refs["watch-dialog"].close());
    refs["watch-dialog"].addEventListener("click", (event) => {
      if (event.target === refs["watch-dialog"]) refs["watch-dialog"].close();
    });
  }

  function clearRequestError() {
    refs["request-error"].hidden = true;
    refs["request-error-title"].textContent = "";
    refs["request-error-message"].textContent = "";
    refs["request-error-meta"].hidden = true;
    refs["request-error-details"].hidden = true;
    refs["request-error-json"].textContent = "";
  }

  function init() {
    bindRefs();
    setDefaultSpendingWindow();
    wire();
    renderLibraryCount();
    announce("Company watchlist ready. Paste a CSV, review the targets offline, then run.");
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init, { once: true });
  } else {
    init();
  }
})();
