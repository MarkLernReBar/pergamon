"use strict";

(() => {
  const QUESTION_MAX = 300;
  const REQUEST_TIMEOUT_MS = 130_000;
  const STORE_KEY = "pergamon.ask.saved.v1";
  const STORE_VERSION = 1;
  const MAX_SAVED = 12;
  const MAX_ENTRY_CHARS = 1_000_000;
  const MAX_LIBRARY_CHARS = 2_000_000;
  const MAX_ROWS = 1_000;
  const MAX_SOURCES = 200;
  const MAX_VALUE_CHARS = 12_000;

  const EXAMPLES = Object.freeze({
    chicago:
      "Find active commercial HVAC contractors in Chicago, identify the legal operators, " +
      "determine which have received government contracts, check which are hiring, " +
      "and deliver a deduplicated dataset with supporting evidence.",
    nonprofit: "Which nonprofit owns EIN 13-1684331?",
    stripe: "https://boards.greenhouse.io/stripe",
    doi: "Find the paper with DOI 10.1038/nature12373.",
  });

  const STATUS_META = Object.freeze({
    complete: { label: "Complete", tone: "ok" },
    partial: { label: "Partial evidence", tone: "warn" },
    failed: { label: "Failed", tone: "danger" },
    empty: { label: "No records", tone: "neutral" },
    clarify: { label: "More detail needed", tone: "neutral" },
    unsupported: { label: "Unsupported", tone: "neutral" },
    preview: { label: "Preview only", tone: "info" },
  });

  const SOURCE_STATUS_META = Object.freeze({
    ready: { label: "Planned", tone: "info" },
    ok: { label: "Read", tone: "ok" },
    empty: { label: "No records", tone: "neutral" },
    error: { label: "Failed", tone: "danger" },
  });

  const CONFIDENCE_LABELS = Object.freeze({
    direct: "Direct",
    corroborated: "Corroborated",
    candidate: "Candidate",
  });

  const LINK_STATUS = Object.freeze({
    match: { label: "Match", className: "corroborated" },
    unresolved: { label: "Unresolved", className: "candidate" },
    different: { label: "Different", className: "different" },
  });

  const FIELD_LABELS = Object.freeze({
    government_contract: "Contract ID",
    hiring: "Listed role",
    id: "ID",
    key: "Key",
    title: "Title",
    name: "Name",
    url: "URL",
    kind: "Kind",
    ein: "EIN",
    doi: "DOI",
    pmid: "PMID",
    pmcid: "PMCID",
    lei: "LEI",
    cik: "CIK",
    ror: "ROR",
    nct: "NCT",
    isbn: "ISBN",
    issn: "ISSN",
    naics: "NAICS",
    sic: "SIC",
    dba: "DBA",
    legal_name: "Legal name",
    doing_business_as_name: "Doing business as",
    organization_name: "Organization name",
    company_name: "Company name",
    license_description: "License description",
    business_activity: "Business activity",
    license_status: "License status",
    license_number: "License number",
    license_id: "License ID",
    account_number: "Account number",
    license_start_date: "License start date",
    expiration_date: "Expiration date",
    posted_at: "Posted",
    publication_date: "Publication date",
    updated_at: "Updated",
    source_urls: "Source URLs",
  });

  const TITLE_FIELDS = [
    "title",
    "name",
    "legal_name",
    "doing_business_as_name",
    "dba",
    "company_name",
    "organization_name",
    "operator",
    "employer",
    "subject",
  ];

  const FIELD_PRIORITY = [
    "status",
    "license_status",
    "kind",
    "license_description",
    "business_activity",
    "doing_business_as_name",
    "dba",
    "operator",
    "company_name",
    "organization_name",
    "address",
    "city",
    "state",
    "zip_code",
    "country",
    "jurisdiction",
    "license_number",
    "license_id",
    "account_number",
    "ein",
    "doi",
    "pmid",
    "lei",
    "cik",
    "date",
    "license_start_date",
    "expiration_date",
    "publication_date",
    "posted_at",
    "updated_at",
    "role",
    "department",
    "location",
    "salary",
    "employment_type",
  ];

  const BLOCKED_SUMMARY_FIELDS = new Set([
    "identifiers",
    "url",
    "website",
    "source_urls",
    "homepage",
    "key",
    "id",
  ]);

  const state = {
    current: null,
    currentSource: null,
    savedAt: null,
    currentSaved: false,
    savedId: null,
    comparison: null,
    baselineReport: null,
    refreshFailure: null,
    busy: false,
    exporting: false,
    toastTimer: 0,
    announceTimer: 0,
  };

  const refs = {};
  const hasOwn = (object, key) => Object.prototype.hasOwnProperty.call(object, key);
  const reducedMotionQuery =
    typeof window.matchMedia === "function"
      ? window.matchMedia("(prefers-reduced-motion: reduce)")
      : null;
  let reducedMotion = reducedMotionQuery ? reducedMotionQuery.matches : false;

  const dateTimeFormat = new Intl.DateTimeFormat(undefined, {
    dateStyle: "medium",
    timeStyle: "long",
  });
  const savedDateFormat = new Intl.DateTimeFormat(undefined, {
    dateStyle: "medium",
    timeStyle: "medium",
  });

  if (reducedMotionQuery && typeof reducedMotionQuery.addEventListener === "function") {
    reducedMotionQuery.addEventListener("change", (event) => {
      reducedMotion = event.matches;
    });
  }

  /* ----------------------------------------------------------------------- *
   * Small helpers
   * ----------------------------------------------------------------------- */

  function make(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function append(parent, ...children) {
    for (const child of children) {
      if (child === null || child === undefined || child === false) continue;
      parent.append(child);
    }
    return parent;
  }

  function clear(node) {
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function isPlainObject(value) {
    return Object.prototype.toString.call(value) === "[object Object]";
  }

  function isArrayOfPrimitives(value) {
    return (
      Array.isArray(value) &&
      value.every(
        (item) =>
          item === null ||
          typeof item === "string" ||
          typeof item === "number" ||
          typeof item === "boolean",
      )
    );
  }

  function plural(count, one, many) {
    return count === 1 ? one : many;
  }

  function truncate(text, limit) {
    const value = String(text);
    if (value.length <= limit) return value;
    return value.slice(0, Math.max(0, limit - 1)).trimEnd() + "…";
  }

  function compactValue(value, limit = 130) {
    if (value === null) return "null";
    if (value === undefined) return "Not provided";
    if (typeof value === "string") return truncate(value.replace(/\s+/g, " ").trim(), limit);
    if (typeof value === "number" || typeof value === "boolean") return String(value);
    if (isArrayOfPrimitives(value)) {
      return truncate(
        value.map((item) => (item === null ? "null" : String(item))).join(", "),
        limit,
      );
    }
    if (typeof value === "object") {
      try {
        return truncate(JSON.stringify(value), limit);
      } catch {
        return "Value could not be displayed";
      }
    }
    return truncate(String(value), limit);
  }

  function humanizeKey(key) {
    const raw = String(key || "").replace(/^facts\./, "");
    if (FIELD_LABELS[raw]) return FIELD_LABELS[raw];
    const part = raw.split(".").pop() || raw;
    if (FIELD_LABELS[part]) return FIELD_LABELS[part];
    return part
      .split(/[_\-\s]+/)
      .filter(Boolean)
      .map((word) => word.charAt(0).toUpperCase() + word.slice(1))
      .join(" ");
  }

  function formatTimestamp(value) {
    if (typeof value !== "string" || !value) return null;
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return null;
    return date;
  }

  function timestampNode(value) {
    const date = formatTimestamp(value);
    if (!date) {
      return make("span", null, typeof value === "string" && value ? value : "Not reported");
    }
    const wrapper = make("span", "timestamp");
    const node = make("time", null, dateTimeFormat.format(date));
    node.dateTime = value;
    node.title = value;
    wrapper.append(node, make("span", "timestamp-exact", value));
    return wrapper;
  }

  function savedDateText(value) {
    const date = formatTimestamp(value);
    return date ? savedDateFormat.format(date) : "Not recorded";
  }

  function safeHref(value) {
    if (typeof value !== "string") return null;
    const raw = value.trim();
    if (!raw) return null;
    let url;
    try {
      url = new URL(raw);
    } catch {
      return null;
    }
    if (url.protocol !== "https:") return null;
    if (url.username || url.password) return null;
    if (url.port && url.port !== "443") return null;
    const host = url.hostname.replace(/\.$/, "").toLowerCase();
    if (!host || host.startsWith("[") || host.includes(":") || !host.includes(".")) return null;
    if (
      host === "localhost" ||
      [".localhost", ".local", ".internal", ".lan", ".home", ".test", ".invalid", ".example"].some(
        (suffix) => host.endsWith(suffix),
      )
    ) {
      return null;
    }
    const ip = host.match(/^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/);
    if (ip) {
      const first = Number(ip[1]);
      const second = Number(ip[2]);
      if (
        first === 0 ||
        first === 10 ||
        first === 127 ||
        (first === 169 && second === 254) ||
        (first === 172 && second >= 16 && second <= 31) ||
        (first === 192 && second === 168) ||
        (first === 100 && second >= 64 && second <= 127) ||
        (first === 198 && (second === 18 || second === 19))
      ) {
        return null;
      }
    }
    return url.href;
  }

  function safeLink(raw) {
    const href = safeHref(raw);
    if (!href) return null;
    const link = make("a", null, String(raw).trim());
    link.href = href;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    link.referrerPolicy = "no-referrer";
    return link;
  }

  function appendSourceUrls(container, urls, emptyText) {
    const values = Array.isArray(urls)
      ? urls.filter((item) => typeof item === "string" && item.trim())
      : [];
    if (!values.length) {
      container.append(make("p", "source-note", emptyText || "No publisher URL was returned."));
      return;
    }
    const list = make("ul", "source-urls");
    let unsafe = false;
    for (const raw of values) {
      const item = make("li");
      const link = safeLink(raw);
      if (link) {
        item.append(link);
      } else {
        unsafe = true;
        const text = make("span", "not-linked", raw.trim());
        text.title = "Only public HTTPS links are opened.";
        item.append(text);
      }
      list.append(item);
    }
    container.append(list);
    if (unsafe) {
      container.append(
        make(
          "p",
          "source-note",
          "Addresses that are not accepted as public HTTPS links are shown as text and are not opened.",
        ),
      );
    }
  }

  function statusBadge(status) {
    const meta = STATUS_META[status] || {
      label: humanizeKey(status || "unknown"),
      tone: "neutral",
    };
    const badge = make("span", `status tone-${meta.tone}`);
    badge.title = `Server status: ${typeof status === "string" ? status : "unknown"}`;
    const dot = make("span", "status-dot");
    dot.setAttribute("aria-hidden", "true");
    append(badge, dot, document.createTextNode(meta.label));
    return badge;
  }

  function sourceStatusBadge(status) {
    const meta = SOURCE_STATUS_META[status] || {
      label: humanizeKey(status || "unknown"),
      tone: "neutral",
    };
    const badge = make("span", `mini-status tone-${meta.tone}`);
    badge.title = `Source status: ${typeof status === "string" ? status : "unknown"}`;
    const dot = make("span", "status-dot");
    dot.setAttribute("aria-hidden", "true");
    append(badge, dot, document.createTextNode(meta.label));
    return badge;
  }

  function confidenceBadge(value) {
    const label = CONFIDENCE_LABELS[value] || (value ? humanizeKey(value) : "Not reported");
    const known = hasOwn(CONFIDENCE_LABELS, value) ? value : "";
    const badge = make("span", `confidence ${known}`.trim(), label);
    badge.title = `Confidence reported by the server: ${typeof value === "string" ? value : "not reported"}`;
    return badge;
  }

  function linkStatusBadge(status) {
    const meta = LINK_STATUS[status] || {
      label: humanizeKey(status || "unknown"),
      className: "",
    };
    const badge = make("span", `confidence ${meta.className}`.trim(), meta.label);
    badge.title = `Identity status: ${typeof status === "string" ? status : "unknown"}`;
    return badge;
  }

  function announce(message) {
    window.clearTimeout(state.announceTimer);
    refs.appStatus.textContent = "";
    state.announceTimer = window.setTimeout(() => {
      refs.appStatus.textContent = message;
    }, 30);
  }

  function showToast(message) {
    window.clearTimeout(state.toastTimer);
    refs.toast.textContent = message;
    refs.toast.hidden = false;
    state.toastTimer = window.setTimeout(() => {
      refs.toast.hidden = true;
      refs.toast.textContent = "";
    }, 5200);
  }

  function scrollIntoView(element, block = "start") {
    if (!element) return;
    element.scrollIntoView({
      behavior: reducedMotion ? "auto" : "smooth",
      block,
    });
  }

  function focusQuestion() {
    if (state.current) {
      refs.question.value = state.current.question;
      refs.limit.value = state.current.recipe.limit ?? "";
      refs.maxCalls.value = state.current.recipe.max_calls ?? 20;
      updateQuestionCount();
      clearFieldError("question");
    }
    scrollIntoView(refs.askForm, "center");
    refs.question.focus({ preventScroll: true });
  }

  function focusResult() {
    scrollIntoView(refs.resultPanel, "start");
    refs.resultTitle.focus({ preventScroll: true });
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

  function jsonText(value, limit = MAX_VALUE_CHARS) {
    try {
      const text = JSON.stringify(value, null, 2);
      if (typeof text !== "string") return { text: String(value), truncated: false };
      if (text.length <= limit) return { text, truncated: false };
      return {
        text: text.slice(0, limit).trimEnd(),
        truncated: true,
      };
    } catch {
      return { text: "Value could not be displayed", truncated: false };
    }
  }

  /* ----------------------------------------------------------------------- *
   * Report shape and facts
   * ----------------------------------------------------------------------- */

  function sameValue(a, b) {
    if (a === b) return true;
    if (Array.isArray(a)) {
      return Array.isArray(b) && a.length === b.length && a.every((v, i) => sameValue(v, b[i]));
    }
    if (!isPlainObject(a) || !isPlainObject(b)) return false;
    return Object.keys(a).length === Object.keys(b).length &&
      Object.keys(a).every((k) => hasOwn(b, k) && sameValue(a[k], b[k]));
  }

  function cited(sources, fact) {
    if (!asFact(fact) || fact.value == null || !hasOwn(CONFIDENCE_LABELS, fact.confidence)) return false;
    const source = sources[fact.source];
    const p = source?.provenance;
    if (source?.status !== "ok" || !Array.isArray(p?.source_urls) || !p.source_urls.length ||
        !(p.upstream_status >= 200 && p.upstream_status < 300) || !formatTimestamp(p.fetched_at) ||
        !Array.isArray(source.records)) return false;
    const records = source.records.filter((r) => r?.id === fact.record_id);
    const path = fact.path;
    return records.length > 0 && records.every((record) => {
      if (["id", "kind", "title", "url", "identifiers"].includes(path)) {
        return hasOwn(record, path) && sameValue(record[path], fact.value);
      }
      const dot = path.indexOf(".");
      const group = path.slice(0, dot);
      const field = path.slice(dot + 1);
      return dot > 0 && field !== "" && ["facts", "identifiers"].includes(group) &&
        isPlainObject(record[group]) && hasOwn(record[group], field) &&
        sameValue(record[group][field], fact.value);
    });
  }

  function verifiedRow(row, sources) {
    if (typeof row.key !== "string" || !row.key || !isPlainObject(row.fields) ||
        !Object.keys(row.fields).length || !isPlainObject(row.conflicts) ||
        !isPlainObject(row.links) || !isPlainObject(row.gaps)) return false;
    if (!Object.values(row.fields).every((cell) => cited(sources, cell))) return false;
    if (!Object.values(row.conflicts).every((group) =>
      Array.isArray(group) && group.every((cell) => cited(sources, cell)))) return false;
    return Object.values(row.links).every((link) => {
      if (!hasOwn(LINK_STATUS, link?.status) || !Array.isArray(link.fields) ||
          !link.fields.every((key) => typeof key === "string" && hasOwn(row.fields, key))) return false;
      const distinct = link.fields.map((key) => {
        const fact = row.fields[key];
        return JSON.stringify([fact.source, fact.record_id]);
      });
      return new Set(distinct).size > 1;
    });
  }

  function isReport(value) {
    if (!isPlainObject(value)) return false;
    if (typeof value.status !== "string") return false;
    if (typeof value.question !== "string" || typeof value.guidance !== "string") return false;
    if (!Array.isArray(value.rows) || value.rows.length > MAX_ROWS) return false;
    if (!value.rows.every(isPlainObject)) return false;
    if (!Array.isArray(value.sources) || value.sources.length > MAX_SOURCES) return false;
    if (!value.sources.every(isPlainObject)) return false;
    if (!isPlainObject(value.coverage)) return false;
    const allowed = value.coverage.possible_providers;
    if (allowed != null && (
      !Array.isArray(allowed) ||
      !allowed.every((name) => typeof name === "string" && /^[a-z0-9][a-z0-9-]{0,119}$/.test(name)) ||
      value.sources.some((s) => !allowed.includes(s.call?.provider))
    )) return false;
    if (!isPlainObject(value.recipe) || value.recipe.question !== value.question) return false;
    if (!hasOwn(STATUS_META, value.status) || !value.question.trim()) return false;
    if (["complete", "partial"].includes(value.status) !== (value.rows.length > 0)) return false;
    if (["preview", "unsupported", "clarify"].includes(value.status) && value.sources.length) return false;
    if (new Set(value.rows.map((r) => r.key)).size !== value.rows.length) return false;
    if (!value.rows.every((row) => verifiedRow(row, value.sources))) return false;
    if (value.calls !== undefined && (!Array.isArray(value.calls) || value.calls.length > MAX_SOURCES)) {
      return false;
    }
    if (
      value.alternatives !== undefined &&
      (!Array.isArray(value.alternatives) || value.alternatives.length > MAX_SOURCES)
    ) {
      return false;
    }
    return true;
  }

  function reportRows(report) {
    return Array.isArray(report?.rows) ? report.rows.filter(isPlainObject) : [];
  }

  function reportSources(report) {
    return Array.isArray(report?.sources) ? report.sources.filter(isPlainObject) : [];
  }

  function isSnapshot(value) {
    return (
      isPlainObject(value) &&
      typeof value.query_hash === "string" &&
      isPlainObject(value.entries) &&
      typeof value.exhaustive === "boolean"
    );
  }

  function reportSnapshot(report) {
    return isSnapshot(report?.snapshot) ? report.snapshot : null;
  }

  function asFact(value) {
    if (!isPlainObject(value) || !hasOwn(value, "value")) return null;
    if (!Number.isInteger(value.source) || value.source < 0) return null;
    if (typeof value.record_id !== "string" || typeof value.path !== "string") return null;
    return value;
  }

  function rowKey(row, index) {
    if (typeof row?.key === "string" && row.key) return row.key;
    const id = asFact(row?.fields?.id);
    if (id && typeof id.value === "string" && id.value) return id.value;
    return `Row ${index + 1}`;
  }

  function titleKeyFor(row) {
    if (!isPlainObject(row?.fields)) return null;
    for (const key of TITLE_FIELDS) {
      const fact = asFact(row.fields[key]);
      if (!fact) continue;
      if (typeof fact.value === "string" && fact.value.trim()) return key;
      if (typeof fact.value === "number") return key;
    }
    return null;
  }

  function commonTitleKey(rows) {
    const counts = new Map();
    for (const row of rows) {
      const key = titleKeyFor(row);
      if (key) counts.set(key, (counts.get(key) || 0) + 1);
    }
    let best = null;
    let bestCount = 0;
    for (const [key, count] of counts) {
      if (count > bestCount) {
        best = key;
        bestCount = count;
      }
    }
    return bestCount >= Math.max(1, Math.ceil(rows.length * 0.5)) ? best : null;
  }

  function rowTitle(row, index = 0) {
    const key = titleKeyFor(row);
    if (key) {
      const fact = asFact(row.fields[key]);
      return compactValue(fact.value, 180);
    }
    return rowKey(row, index);
  }

  function hasCandidate(row) {
    if (!isPlainObject(row?.fields)) return false;
    return Object.values(row.fields).some(
      (fact) => isPlainObject(fact) && fact.confidence === "candidate",
    );
  }

  function rowKeyNode(key, limit = 100) {
    const text = String(key);
    const code = make("code", "row-key", truncate(text, limit));
    code.title = text;
    return code;
  }

  function sourceForFact(report, fact) {
    if (!fact || !Number.isInteger(fact.source)) return null;
    const sources = Array.isArray(report?.sources) ? report.sources : [];
    const source = sources[fact.source];
    return isPlainObject(source) ? source : null;
  }

  function isUrlField(key) {
    const value = String(key || "").toLowerCase();
    return value === "url" || value === "website" || value.endsWith("_url");
  }

  function valueBlock(value, allowLink) {
    if (value === null) return make("span", null, "null");
    if (value === undefined) return make("span", null, "Not provided");
    if (typeof value === "string") {
      if (allowLink) {
        const link = safeLink(value);
        if (link) return link;
      }
      if (value.includes("\n")) return make("pre", null, value);
      return make("span", null, value);
    }
    if (typeof value === "number" || typeof value === "boolean") {
      return make("span", null, String(value));
    }
    if (isArrayOfPrimitives(value)) {
      return make(
        "span",
        null,
        value.map((item) => (item === null ? "null" : String(item))).join(", "),
      );
    }
    if (typeof value === "object") {
      const serialized = jsonText(value);
      const wrapper = make("div");
      wrapper.append(make("pre", null, serialized.text));
      if (serialized.truncated) {
        wrapper.append(
          make(
            "p",
            "source-note",
            "This value is shortened in the page. Export the report JSON for the full value.",
          ),
        );
      }
      return wrapper;
    }
    return make("span", null, String(value));
  }

  function sourceReference(report, fact) {
    const wrapper = make("div", "field-source");
    const source = sourceForFact(report, fact);
    if (!source) {
      wrapper.append(make("span", null, "The cited source is not present in this report."));
      return wrapper;
    }
    const call = isPlainObject(source.call) ? source.call : {};
    const provider = typeof call.provider === "string" ? call.provider : "Unknown provider";
    const capability = typeof call.capability === "string" ? call.capability : "unknown call";
    const line = make("div");
    append(
      line,
      make("strong", null, `Source ${fact.source + 1}`),
      document.createTextNode(` · ${provider} / ${capability} · record `),
      make("code", null, fact.record_id),
      document.createTextNode(" · path "),
      make("code", null, fact.path),
    );
    wrapper.append(line);

    if (isPlainObject(source.provenance)) {
      const provenance = source.provenance;
      const timeLine = make("div");
      append(timeLine, document.createTextNode("Retrieved "), timestampNode(provenance.fetched_at));
      if (Number.isInteger(provenance.upstream_status)) {
        timeLine.append(document.createTextNode(` · upstream HTTP ${provenance.upstream_status}`));
      }
      if (provenance.cache_hit === true) {
        timeLine.append(document.createTextNode(" · served from cache"));
      }
      wrapper.append(timeLine);
      appendSourceUrls(
        wrapper,
        provenance.source_urls,
        "No publisher URL was returned for this source.",
      );
    } else {
      wrapper.append(make("div", null, "No retrieval details were returned for this source."));
    }
    if (source.status === "error") {
      wrapper.append(make("p", "source-note", "The cited source reported an error."));
    }
    return wrapper;
  }

  /* ----------------------------------------------------------------------- *
   * Form validation and request handling
   * ----------------------------------------------------------------------- */

  function setFieldError(name, message) {
    const field = refs[name];
    const box = refs[`${name}Error`];
    if (field) field.setAttribute("aria-invalid", "true");
    if (box) {
      box.textContent = message;
      box.hidden = false;
    }
  }

  function clearFieldError(name) {
    const field = refs[name];
    const box = refs[`${name}Error`];
    if (field) field.removeAttribute("aria-invalid");
    if (box) {
      box.textContent = "";
      box.hidden = true;
    }
  }

  function clearFieldErrors() {
    clearFieldError("question");
    clearFieldError("limit");
    clearFieldError("maxCalls");
  }

  function updateQuestionCount() {
    const count = Array.from(refs.question.value).length;
    refs.questionCount.textContent = `${count} / ${QUESTION_MAX}`;
    refs.questionCount.classList.toggle("over", count > QUESTION_MAX);
  }

  function validateForm() {
    clearFieldErrors();
    const question = refs.question.value.trim();
    const questionLength = Array.from(question).length;
    let firstInvalid = null;

    if (!question) {
      setFieldError("question", "Enter a public question before running.");
      firstInvalid = refs.question;
    } else if (questionLength > QUESTION_MAX) {
      setFieldError("question", `Keep the question to ${QUESTION_MAX} characters or fewer.`);
      firstInvalid = refs.question;
    }

    const limitRaw = refs.limit.value.trim();
    let limit = null;
    let optionsInvalid = false;
    if (limitRaw) {
      if (!/^\d+$/.test(limitRaw) || Number(limitRaw) < 1 || Number(limitRaw) > 200) {
        setFieldError("limit", "Use a whole number from 1 to 200, or leave this blank.");
        firstInvalid = firstInvalid || refs.limit;
        optionsInvalid = true;
      } else {
        limit = Number(limitRaw);
      }
    }

    const maxRaw = refs.maxCalls.value.trim();
    let maxCalls = 20;
    if (maxRaw) {
      if (!/^\d+$/.test(maxRaw) || Number(maxRaw) < 1 || Number(maxRaw) > 60) {
        setFieldError("maxCalls", "Use a whole number from 1 to 60.");
        firstInvalid = firstInvalid || refs.maxCalls;
        optionsInvalid = true;
      } else {
        maxCalls = Number(maxRaw);
      }
    }

    if (optionsInvalid && refs.searchOptions) {
      refs.searchOptions.open = true;
    }

    if (firstInvalid) {
      scrollIntoView(firstInvalid, "center");
      firstInvalid.focus({ preventScroll: true });
      return null;
    }
    return { question, limit, maxCalls };
  }

  function submitForm(preview) {
    if (state.busy) return;
    updateQuestionCount();
    clearRequestError();
    const values = validateForm();
    if (!values) return;
    const payload = { question: values.question, max_calls: values.maxCalls };
    if (values.limit !== null) payload.limit = values.limit;
    if (preview) payload.preview = true;
    void performAsk(payload, preview ? "preview" : "run");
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
        "Question research is not enabled on this server. Start it with `pergamon serve --ask`, then reload this page.",
        { code: "ask_unavailable", status: response.status },
      );
    }
    return errorDetail(
      `The server returned HTTP ${response.status} without an error message.`,
      { code: "http_error", status: response.status },
    );
  }

  async function postJson(path, payload) {
    const controller = new AbortController();
    const timer = window.setTimeout(() => controller.abort(), REQUEST_TIMEOUT_MS);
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
        throw errorDetail(
          `The page stopped waiting after ${REQUEST_TIMEOUT_MS / 1000} seconds. The server may still be reading sources. Try a preview or a more specific question.`,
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
    if (data === null) {
      throw errorDetail("The server returned no JSON report.", {
        code: "invalid_response",
        status: response.status,
      });
    }
    return data;
  }

  async function performAsk(payload, mode) {
    if (state.busy) return;
    state.busy = true;
    const baseline = mode === "refresh" ? state.current : null;
    const hadResult = Boolean(state.current);
    if (state.refreshFailure) {
      state.refreshFailure = null;
      const previousFailure = document.getElementById("refresh-failure-panel");
      if (previousFailure) previousFailure.remove();
    }
    clearRequestError();
    setResultMessage("");
    refs.formStatus.textContent = "";
    if (!hadResult) {
      announce(
        mode === "preview"
          ? "Planning the source calls. No publisher will be contacted."
          : "Reading public records. This may take a moment.",
      );
      showLoading(payload.question, mode);
    } else {
      setResultMessage(
        mode === "refresh"
          ? "Refreshing the same request and comparing it with the previous snapshot…"
          : mode === "preview"
            ? "Planning the calls without contacting publishers…"
            : "Reading public sources for this investigation…",
        "info",
      );
    }
    setBusy(true, mode);

    try {
      const report = await postJson("/v1/ask", payload);
      if (!isReport(report)) {
        throw errorDetail(
          "The server response did not match the Pergamon report format.",
          { code: "invalid_report" },
        );
      }
      if (mode === "refresh" && baseline && !reportSnapshot(report)) {
        state.busy = false;
        state.refreshFailure = report;
        refs.loadingPanel.hidden = true;
        document.body.classList.remove("is-loading");
        refs.formStatus.textContent = "";
        setBusy(false);
        renderReport(baseline);
        announce("The refresh failed. The previous result remains on the page.");
        focusResult();
        return;
      }
      state.refreshFailure = null;
      state.current = report;
      state.currentSource = "live";
      state.savedAt = null;
      state.currentSaved = false;
      state.savedId = null;
      state.comparison = null;
      state.baselineReport = baseline;
      state.busy = false;
      refs.loadingPanel.hidden = true;
      document.body.classList.remove("is-loading");
      refs.formStatus.textContent = "";
      setBusy(false);
      renderReport(report);

      const rows = reportRows(report).length;
      if (mode === "preview" && report.status === "preview") {
        const calls = Array.isArray(report.calls) ? report.calls.length : 0;
        announce(
          `Preview ready. ${calls} starting ${plural(calls, "call", "calls")}. No publisher was contacted.`,
        );
      } else if (mode === "refresh") {
        const changes = normalizedChanges(report.changes);
        if (changes) {
          announce(
            `Refresh complete. ${changes.added.length} added, ${changes.changed.length} changed, ${changes.removed.length} removed.`,
          );
        } else {
          setResultMessage(
            "The refresh completed, but the server returned no change summary for this comparison.",
            "error",
          );
          announce("Refresh complete, but no change summary was returned.");
        }
      } else {
        announce(
          `${STATUS_META[report.status].label}. ${rows} ${plural(rows, "row", "rows")} returned.`,
        );
      }
      focusResult();
    } catch (error) {
      state.busy = false;
      refs.loadingPanel.hidden = true;
      document.body.classList.remove("is-loading");
      refs.formStatus.textContent = "";
      setBusy(false);
      if (state.current) {
        buildActions(state.current);
        setActionsBusy(false);
        setResultMessage(errorText(error), "error");
        scrollIntoView(refs.resultPanel, "start");
      } else {
        showRequestError(error, mode);
      }
    }
  }

  function showLoading(question, mode) {
    refs.loadingTitle.textContent =
      mode === "preview" ? "Planning the sources" : "Reading public records";
    refs.loadingQuestion.textContent = question || "";
    refs.loadingText.textContent =
      mode === "preview"
        ? "Planning only. No publisher will be contacted."
        : "Sources are read live. Some public services can take a moment to answer.";
    refs.loadingPanel.hidden = false;
    refs.resultPanel.hidden = true;
    document.body.classList.remove("view-result");
    document.body.classList.add("is-loading");
    scrollIntoView(refs.loadingPanel, "start");
  }

  function setBusy(busy, mode = "") {
    refs.askForm.setAttribute("aria-busy", busy ? "true" : "false");
    refs.resultPanel.setAttribute("aria-busy", busy ? "true" : "false");
    refs.question.disabled = busy;
    refs.limit.disabled = busy;
    refs.maxCalls.disabled = busy;
    refs.runButton.disabled = busy;
    refs.previewButton.disabled = busy;
    refs.runButton.classList.toggle("is-busy", busy && (mode === "run" || mode === "retry"));
    refs.previewButton.classList.toggle("is-busy", busy && mode === "preview");
    refs.savedOpen.disabled = busy;
    for (const example of document.querySelectorAll("[data-example]")) {
      example.disabled = busy;
    }
    setActionsBusy(busy);
  }

  function setActionsBusy(busy) {
    for (const button of refs.resultActions.querySelectorAll("button")) {
      button.disabled = busy || button.dataset.permanentDisabled === "true";
    }
  }

  function setResultMessage(message, tone = "info") {
    const text = message || "";
    if (!text) {
      refs.resultMessage.hidden = true;
      refs.resultMessage.textContent = "";
      refs.resultMessage.className = "result-message";
      return;
    }
    refs.resultMessage.textContent = text;
    refs.resultMessage.className = `result-message tone-${tone}`;
    refs.resultMessage.hidden = false;
  }

  function clearRequestError() {
    refs.requestError.hidden = true;
    refs.requestErrorTitle.textContent = "";
    refs.requestErrorMessage.textContent = "";
    refs.requestErrorMeta.textContent = "";
    refs.requestErrorMeta.hidden = true;
    refs.requestErrorDetails.hidden = true;
    refs.requestErrorJson.textContent = "";
  }

  function requestTitle(mode) {
    if (mode === "preview") return "Could not preview the question";
    if (mode === "refresh") return "Could not refresh the investigation";
    if (mode === "retry") return "Could not retry the request";
    return "Could not run the question";
  }

  function showRequestError(error, mode) {
    refs.requestErrorTitle.textContent = requestTitle(mode);
    refs.requestErrorMessage.textContent = error?.message || "The request could not be completed.";
    const meta = [];
    if (error?.code) meta.push(`Code: ${error.code}`);
    if (error?.status) meta.push(`HTTP ${error.status}`);
    if (error?.retryable) meta.push("The server marks this as retryable.");
    refs.requestErrorMeta.textContent = meta.join(" · ");
    refs.requestErrorMeta.hidden = meta.length === 0;
    if (error?.details !== null && error?.details !== undefined) {
      const serialized = jsonText(error.details);
      refs.requestErrorJson.textContent = serialized.text;
      refs.requestErrorDetails.hidden = false;
    } else {
      refs.requestErrorDetails.hidden = true;
      refs.requestErrorJson.textContent = "";
    }
    refs.requestError.hidden = false;
    scrollIntoView(refs.requestError, "center");
  }

  function refreshCurrent() {
    const report = state.current;
    const snapshot = reportSnapshot(report);
    if (!report || !snapshot || !isPlainObject(report.recipe)) {
      setResultMessage(
        "This report has no saved comparison baseline, so it cannot be refreshed against itself.",
        "error",
      );
      return;
    }
    const recipe = report.recipe;
    const question =
      typeof recipe.question === "string" && recipe.question.trim()
        ? recipe.question
        : report.question;
    const payload = {
      question,
      previous: snapshot,
      fresh: true,
    };
    if (Number.isInteger(recipe.max_calls)) payload.max_calls = recipe.max_calls;
    if (Number.isInteger(recipe.limit)) payload.limit = recipe.limit;
    void performAsk(payload, "refresh");
  }

  function runRecipe(recipe, mode = "run") {
    const report = state.current;
    const source = isPlainObject(recipe) ? recipe : {};
    const question =
      typeof source.question === "string" && source.question.trim()
        ? source.question
        : report?.question;
    if (typeof question !== "string" || !question.trim()) {
      setResultMessage("This report has no request recipe to run.", "error");
      return;
    }
    const payload = { question };
    if (Number.isInteger(source.max_calls)) payload.max_calls = source.max_calls;
    if (Number.isInteger(source.limit)) payload.limit = source.limit;
    void performAsk(payload, mode);
  }

  /* ----------------------------------------------------------------------- *
   * Report rendering
   * ----------------------------------------------------------------------- */

  function renderReport(report) {
    if (!isReport(report)) {
      setResultMessage("The report could not be displayed because its shape is invalid.", "error");
      return;
    }
    const rows = reportRows(report);
    const sources = reportSources(report);
    const saved = ["saved", "file"].includes(state.currentSource);

    clear(refs.resultMeta);
    clear(refs.resultActions);
    clear(refs.reportBody);
    setResultMessage("");
    clearRequestError();

    refs.resultPanel.hidden = false;
    refs.loadingPanel.hidden = true;
    document.body.classList.remove("is-loading");
    document.body.classList.add("view-result");
    refs.resultKicker.textContent = saved ? "Saved investigation" : "Investigation";
    refs.resultTitle.classList.toggle("long-question", report.question.length > 100);
    refs.resultTitle.textContent =
      typeof report.question === "string" && report.question.trim()
        ? report.question
        : "Investigation";

    refs.resultMeta.append(statusBadge(report.status));
    refs.resultMeta.append(
      make(
        "span",
        "meta-item",
        `${rows.length} ${plural(rows.length, "row", "rows")}`,
      ),
    );
    buildActions(report);

    const fragment = document.createDocumentFragment();
    if (saved) fragment.append(savedBanner());
    if (report.status === "preview") fragment.append(previewNotice(report));

    if (rows.length === 1) {
      const row = rows[0];
      const title = titleKeyFor(row);
      const fact = title && asFact(row.fields[title]);
      if (fact) {
        const answer = make("div", "answer-lead");
        const source = sources[fact.source];
        append(answer, make("h2", null, rowTitle(row, 0)), confidenceBadge(fact.confidence),
          make("span", null, source.call.provider + " · " + savedDateText(source.provenance.fetched_at)));
        fragment.append(answer);
      }
    }
    if (report.status !== "complete" && report.guidance.trim()) {
      fragment.append(make("p", "guidance", report.guidance.trim()));
    }

    if (state.refreshFailure) {
      const failurePanel = renderRefreshFailure(state.refreshFailure);
      if (failurePanel) fragment.append(failurePanel);
    }

    if (sources.length || rows.length) fragment.append(renderCoverage(report, rows, sources));

    const changes = normalizedChanges(report.changes);
    if (changes) {
      fragment.append(
        renderChangesPanel(changes, {
          kind: "server",
          before: state.baselineReport,
          after: report,
        }),
      );
    }
    if (state.comparison) {
      const comparisonPanel = renderComparisonPanel(state.comparison, report);
      if (comparisonPanel) fragment.append(comparisonPanel);
    }

    if (rows.length) {
      renderResults(fragment, report, rows);
    } else if (report.status !== "preview") {
      const empty = renderEmptyState(report, sources);
      if (empty) fragment.append(empty);
    }

    if (sources.length) fragment.append(renderSources(report, sources));

    const plan = renderPlan(report);
    if (plan) fragment.append(plan);

    refs.reportBody.append(fragment);
    setBusy(false);
  }

  function savedBanner() {
    const banner = make("div", "saved-banner");
    if (state.currentSource === "file") {
      append(banner, make("strong", null, "Opened from a file"), make("span", null,
        "Citations match the records in this file. Refresh to check the publishers again."));
      return banner;
    }
    const savedAt = savedDateText(state.savedAt);
    append(
      banner,
      make("strong", null, "Saved investigation"),
      make(
        "span",
        null,
        `Reopened from this browser${state.savedAt ? ` · saved ${savedAt}` : ""}. No sources were contacted to open it.`,
      ),
    );
    return banner;
  }

  function previewNotice(report) {
    const banner = make("div", "saved-banner");
    const providers = report.coverage.possible_providers;
    append(
      banner,
      make("strong", null, "Preview only."),
      make(
        "span",
        null,
        providers?.length
          ? `No publisher was contacted. A live run may use ${providers.join(", ")}, including follow-ups and fallbacks. The starting calls are listed below.`
          : "No publisher was contacted. The starting calls are listed below. A live run may contact additional sources.",
      ),
    );
    return banner;
  }

  function buildActions(report) {
    clear(refs.resultActions);
    const status = report.status;
    const rows = reportRows(report);

    if (status === "preview") {
      refs.resultActions.append(
        actionButton("Run live investigation", "primary", () => runRecipe(report.recipe, "run"), {
          title: "Run the previewed request and read live public records.",
        }),
      );
    } else if (status === "failed") {
      refs.resultActions.append(
        actionButton("Try again", "primary", () => runRecipe(report.recipe, "retry"), {
          title: "Run the same request again.",
        }),
      );
    } else if (status === "clarify" || status === "unsupported") {
      refs.resultActions.append(
        actionButton("Edit question", "primary", focusQuestion, {
          title: "Move to the question form below.",
        }),
      );
    } else if (reportSnapshot(report)) {
      refs.resultActions.append(
        actionButton("Refresh & compare", "primary", refreshCurrent, {
          title:
            "Run the same request again and compare the rows with this report's saved snapshot.",
        }),
      );
    } else {
      refs.resultActions.append(
        actionButton("Run again", "primary", () => runRecipe(report.recipe, "run"), {
          title: "Run the same request again.",
        }),
      );
    }

    if (reportSnapshot(report)) {
      const save = actionButton(
        state.currentSaved ? "Saved" : "Save investigation",
        "tertiary",
        () => void saveCurrent(),
        {
          title: state.currentSaved
            ? "This investigation is already saved in this browser."
            : "Save this report in this browser's local storage.",
        },
      );
      if (state.currentSaved) {
        save.disabled = true;
        save.dataset.permanentDisabled = "true";
      }
      refs.resultActions.append(save);
    }

    refs.resultActions.append(
      actionButton("Export JSON", "tertiary", exportJson, {
        title: "Download the report shown here as a JSON file.",
      }),
    );

    if (rows.length) {
      refs.resultActions.append(
        actionButton("Export CSV", "tertiary", () => void exportCsv(), {
          title: "Ask the server to render the report shown here as a CSV file.",
        }),
      );
    }

    if (status !== "clarify" && status !== "unsupported") {
      refs.resultActions.append(
        actionButton("Edit question", "tertiary", focusQuestion, {
          title: "Move to the question form below.",
        }),
      );
    }
  }

  function actionButton(label, variant, handler, options = {}) {
    const button = make("button", `button ${variant}`, label);
    button.type = "button";
    if (options.title) button.title = options.title;
    button.addEventListener("click", () => {
      if (button.disabled) return;
      handler();
    });
    return button;
  }

  function renderRefreshFailure(report) {
    if (!isReport(report)) return null;
    const panel = make("section", "changes-panel refresh-failure");
    panel.id = "refresh-failure-panel";
    panel.setAttribute("aria-labelledby", "refresh-failure-title");
    const title = make("h2", null, "The latest refresh failed");
    title.id = "refresh-failure-title";
    panel.append(title);
    panel.append(
      make(
        "p",
        "change-note",
        "The previous result and citations remain on the page. The refresh did not produce a new snapshot.",
      ),
    );
    if (typeof report.guidance === "string" && report.guidance.trim()) {
      panel.append(make("p", "change-note", report.guidance.trim()));
    }
    const failures = reportSources(report).filter(
      (source) => isPlainObject(source.error) && source.status === "error",
    );
    if (failures.length) {
      const list = make("ul", "refresh-failure-list");
      for (const source of failures) {
        const call = isPlainObject(source.call) ? source.call : {};
        const provider = typeof call.provider === "string" ? call.provider : "Source";
        const capability = typeof call.capability === "string" ? call.capability : "";
        const error = source.error;
        const item = make("li");
        append(
          item,
          make("strong", null, `${provider}${capability ? ` / ${capability}` : ""}`),
          document.createTextNode(
            ` · ${typeof error.code === "string" ? error.code : "error"} · ${typeof error.message === "string" ? error.message : "The source failed."}${error.retryable === true ? " · retryable" : ""}${Number.isInteger(error.upstream_status) ? ` · upstream HTTP ${error.upstream_status}` : ""}${Number.isInteger(error.retry_after_seconds) ? ` · retry after ${error.retry_after_seconds} seconds` : ""}`,
          ),
        );
        list.append(item);
      }
      panel.append(list);
    } else {
      panel.append(make("p", "change-note", "The server returned no source error details."));
    }
    return panel;
  }

  function appendFigure(parent, label, value, textValue = false) {
    const figure = make("div", "figure");
    append(
      figure,
      make("span", "figure-label", label),
      make("span", `figure-value${textValue ? " text" : ""}`, value),
    );
    parent.append(figure);
  }

  function renderCoverage(report, rows, sources) {
    const coverage = isPlainObject(report.coverage) ? report.coverage : {};
    const total = Number.isInteger(coverage.total) && coverage.total >= 0 ? coverage.total : null;
    const exhaustive = coverage.exhaustive === true;
    const status = report.status;
    const runStatus = !["preview", "clarify", "unsupported"].includes(status);
    const failures = sources.filter((source) => source.status === "error").length;

    const panel = make("section", "coverage-panel");
    panel.setAttribute("aria-label", "Coverage and limits");
    if (!runStatus) return panel;
    if (rows.length > 1 || total !== null) {
      const figures = make("div", "coverage-figures");
      appendFigure(figures, "Returned", String(rows.length));
      appendFigure(figures, total === null ? "Source calls" : "Total in scope",
        String(total ?? sources.length));
      appendFigure(figures, "Record coverage", exhaustive ? "Full scope" : "Bounded", true);
      panel.append(figures);
    }
    if (typeof coverage.scope === "string" && coverage.scope.trim()) {
      panel.append(make("p", "scope-line", coverage.scope));
    }
    if (total !== null && rows.length < total) {
      panel.append(make("p", "coverage-summary", `Showing ${rows.length} of ${total} records in this window.`));
    }

    if (failures) {
      panel.append(
        make(
          "p",
          "scope-line failure-note",
          `${failures} of ${sources.length} source ${plural(sources.length, "call", "calls")} failed. The errors are listed under Sources.`,
        ),
      );
    }

    const limitations = Array.isArray(coverage.limitations)
      ? coverage.limitations.filter((item) => typeof item === "string" && item.trim())
      : [];
    if (limitations.length) {
      const block = make("details", "limitations");
      block.open = limitations.length <= 3;
      const list = make("ul");
      for (const limitation of limitations) list.append(make("li", null, limitation));
      append(block, make("summary", null, `Limits of this search (${limitations.length})`), list);
      panel.append(block);
    }

    if (isPlainObject(coverage.investigations) && Object.keys(coverage.investigations).length) {
      const block = make("div", "investigations");
      block.append(make("h3", null, "Evidence by research step"));
      block.append(make("p", "scope-line", "These counts apply only to the returned records. Unconfirmed results remain unknown."));
      const list = make("div", "investigation-list");
      for (const [name, value] of Object.entries(coverage.investigations)) {
        if (!isPlainObject(value)) continue;
        const row = make("div", "investigation");
        append(
          row,
          make(
            "span",
            "investigation-label",
            typeof value.universe === "string" && value.universe.trim()
              ? value.universe
              : humanizeKey(name),
          ),
          make(
            "span",
            "investigation-counts",
            `${formatCount(value.considered)} considered · ${formatCount(value.checked)} checked · ${formatCount(value.verified)} verified`,
          ),
        );
        list.append(row);
      }
      if (list.childNodes.length) {
        block.append(list);
        panel.append(block);
      }
    }

    return panel;
  }

  function formatCount(value) {
    return Number.isInteger(value) && value >= 0 ? String(value) : "not reported";
  }

  function normalizedChanges(value) {
    if (!isPlainObject(value)) return null;
    const arrays = ["added", "changed", "removed", "unobserved"];
    if (!arrays.every((key) => Array.isArray(value[key]) && value[key].every((item) => typeof item === "string"))) {
      return null;
    }
    return {
      added: value.added,
      changed: value.changed,
      removed: value.removed,
      unobserved: value.unobserved,
      unchanged: Number.isInteger(value.unchanged) && value.unchanged >= 0 ? value.unchanged : 0,
    };
  }

  function compareSnapshots(before, after) {
    if (before.query_hash !== after.query_hash) {
      throw new Error("Snapshots answer different questions or request limits.");
    }
    const oldEntries = isPlainObject(before.entries) ? before.entries : {};
    const newEntries = isPlainObject(after.entries) ? after.entries : {};
    const oldKeys = Object.keys(oldEntries);
    const newKeys = Object.keys(newEntries);
    const added = newKeys.filter((key) => !hasOwn(oldEntries, key));
    const missing = oldKeys.filter((key) => !hasOwn(newEntries, key));
    const shared = newKeys.filter((key) => hasOwn(oldEntries, key));
    const changed = shared.filter((key) => oldEntries[key] !== newEntries[key]);
    const exhaustive = after.exhaustive === true;
    return {
      added: added.sort(),
      changed: changed.sort(),
      removed: exhaustive ? missing.sort() : [],
      unobserved: exhaustive ? [] : missing.sort(),
      unchanged: shared.length - changed.length,
    };
  }

  function snapshotsEqual(left, right) {
    if (!isSnapshot(left) || !isSnapshot(right)) return false;
    return (
      left.query_hash === right.query_hash &&
      left.exhaustive === right.exhaustive &&
      stableStringify(left.entries) === stableStringify(right.entries)
    );
  }

  function stableStringify(value) {
    try {
      if (value === undefined) return "undefined";
      if (value === null || typeof value !== "object") return JSON.stringify(value);
      if (Array.isArray(value)) {
        return `[${value.map((item) => stableStringify(item)).join(",")}]`;
      }
      return `{${Object.keys(value)
        .sort()
        .map((key) => `${JSON.stringify(key)}:${stableStringify(value[key])}`)
        .join(",")}}`;
    } catch {
      return String(value);
    }
  }

  function rowDifferenceLabels(beforeRow, afterRow) {
    if (!isPlainObject(beforeRow) || !isPlainObject(afterRow)) return [];
    const beforeFields = isPlainObject(beforeRow.fields) ? beforeRow.fields : {};
    const afterFields = isPlainObject(afterRow.fields) ? afterRow.fields : {};
    const keys = new Set([...Object.keys(beforeFields), ...Object.keys(afterFields)]);
    const labels = [];
    for (const key of keys) {
      if (stableStringify(beforeFields[key]) !== stableStringify(afterFields[key])) {
        labels.push(humanizeKey(key));
      }
    }
    for (const [key, label] of [
      ["gaps", "Gaps"],
      ["conflicts", "Conflicts"],
      ["links", "Identity decisions"],
    ]) {
      if (stableStringify(beforeRow[key] || {}) !== stableStringify(afterRow[key] || {})) {
        labels.push(label);
      }
    }
    return labels;
  }

  function changedFieldLabels(beforeReport, afterReport, keys) {
    const labels = new Map();
    if (!isReport(beforeReport) || !isReport(afterReport)) return labels;
    const beforeRows = new Map();
    const afterRows = new Map();
    reportRows(beforeReport).forEach((row, index) => beforeRows.set(rowKey(row, index), row));
    reportRows(afterReport).forEach((row, index) => afterRows.set(rowKey(row, index), row));
    for (const key of keys) {
      const beforeRow = beforeRows.get(key);
      const afterRow = afterRows.get(key);
      if (!beforeRow || !afterRow) continue;
      const differences = rowDifferenceLabels(beforeRow, afterRow);
      if (differences.length) labels.set(key, differences);
    }
    return labels;
  }

  function rowLabelsFor(...reports) {
    const labels = new Map();
    for (const report of reports) {
      if (!isReport(report)) continue;
      reportRows(report).forEach((row, index) => {
        const key = rowKey(row, index);
        if (!labels.has(key)) labels.set(key, rowTitle(row, index));
      });
    }
    return labels;
  }

  function changeSummary(changes) {
    const chips = make("div", "change-counts");
    for (const [label, value] of [
      ["Added", changes.added.length],
      ["Changed", changes.changed.length],
      ["Removed", changes.removed.length],
      ["Unobserved", changes.unobserved.length],
      ["Unchanged", changes.unchanged],
    ]) {
      const chip = make("span", "change-count");
      append(chip, make("strong", null, String(value)), document.createTextNode(label));
      chips.append(chip);
    }
    return chips;
  }

  function renderKeyList(keys, labels, differences) {
    const sorted = keys.slice().sort((a, b) => a.localeCompare(b));
    const first = make("ul", "change-key-list");
    const rest = make("ul", "change-key-list");
    sorted.forEach((key, index) => {
      const item = make("li");
      const label = labels.get(key);
      if (label && label !== key) {
        item.append(document.createTextNode(label));
        item.append(rowKeyNode(key, 80));
      } else {
        item.append(rowKeyNode(key, 120));
      }
      const fields = differences.get(key);
      if (fields && fields.length) {
        item.append(
          make(
            "span",
            "change-field-note",
            `Changed ${fields.slice(0, 5).join(", ")}${fields.length > 5 ? ` and ${fields.length - 5} more` : ""}`,
          ),
        );
      }
      (index < 10 ? first : rest).append(item);
    });
    if (!rest.childNodes.length) return first;
    const fragment = document.createDocumentFragment();
    fragment.append(first);
    const more = make("details", "change-more");
    more.append(
      make("summary", null, `Show the remaining ${rest.childNodes.length} ${plural(rest.childNodes.length, "row", "rows")}`),
      rest,
    );
    fragment.append(more);
    return fragment;
  }

  function addChangeGroup(parent, title, keys, labels, differences, note) {
    if (!keys.length) return;
    const group = make("details", "change-group");
    group.append(make("summary", null, `${title} · ${keys.length}`));
    group.append(renderKeyList(keys, labels, differences));
    if (note) group.append(make("p", "change-note", note));
    parent.append(group);
  }

  function renderChangesPanel(changes, options) {
    const panel = make("section", "changes-panel");
    const isComparison = options.kind === "comparison";
    if (isComparison) panel.id = "comparison-panel";
    panel.setAttribute("aria-labelledby", isComparison ? "comparison-title" : "changes-title");

    const head = make("div", "changes-head");
    const heading = make(
      "h2",
      null,
      isComparison ? "Compared with a saved investigation" : "Changes since the previous run",
    );
    heading.id = isComparison ? "comparison-title" : "changes-title";
    heading.tabIndex = -1;
    append(
      head,
      heading,
      make(
        "p",
        null,
        isComparison
          ? options.savedAt
            ? `Saved ${savedDateText(options.savedAt)}`
            : "Saved earlier in this browser"
          : "Reported by the server for this refresh",
      ),
    );
    panel.append(head);
    panel.append(changeSummary(changes));
    if (isComparison) {
      panel.append(
        make(
          "p",
          "change-note",
          "The saved report is the baseline. Added rows appear on this page; removed rows appear only in the saved report. Unobserved means a saved row was outside this page's bounded window.",
        ),
      );
    }

    const labels = rowLabelsFor(options.after, options.before);
    const differences = changedFieldLabels(options.before, options.after, changes.changed);
    const lists = make("div", "change-lists");
    addChangeGroup(lists, "Added", changes.added, labels, differences);
    addChangeGroup(lists, "Changed", changes.changed, labels, differences);
    const afterName = isComparison ? "The report on this page" : "The newer result";
    addChangeGroup(
      lists,
      "Removed",
      changes.removed,
      labels,
      differences,
      `${afterName} was exhaustive, so these rows are treated as removed.`,
    );
    addChangeGroup(
      lists,
      "Unobserved",
      changes.unobserved,
      labels,
      differences,
      `${afterName} was bounded, so missing rows may be outside the window. They are not treated as removed.`,
    );
    if (changes.added.length || changes.changed.length || changes.removed.length || changes.unobserved.length) {
      panel.append(lists);
    } else {
      panel.append(
        make(
          "p",
          "change-note",
          changes.unchanged
            ? `No record differences were found. ${changes.unchanged} ${plural(changes.unchanged, "row is", "rows are")} unchanged.`
            : "No record differences were found.",
        ),
      );
    }

    if (isComparison) {
      const clearButton = actionButton(
        "Clear comparison",
        "tertiary comparison-clear",
        () => {
          state.comparison = null;
          panel.remove();
          announce("Comparison cleared.");
        },
        { title: "Remove this saved comparison from the page." },
      );
      panel.append(clearButton);
    }
    return panel;
  }

  function renderComparisonPanel(comparison, currentReport) {
    if (!isPlainObject(comparison) || !isReport(comparison.report)) return null;
    if (!reportSnapshot(comparison.report) || !reportSnapshot(currentReport)) return null;
    try {
      const changes = compareSnapshots(comparison.report.snapshot, currentReport.snapshot);
      return renderChangesPanel(changes, {
        kind: "comparison",
        savedAt: comparison.savedAt,
        before: comparison.report,
        after: currentReport,
      });
    } catch (error) {
      const panel = make("section", "changes-panel");
      panel.id = "comparison-panel";
      panel.append(make("h2", null, "Comparison unavailable"));
      panel.append(
        make(
          "p",
          "change-note",
          error instanceof Error ? error.message : "The reports are not directly comparable.",
        ),
      );
      return panel;
    }
  }

  function summaryField(key, fact) {
    if (!fact) return false;
    if (BLOCKED_SUMMARY_FIELDS.has(key)) return false;
    if (fact.value === null || fact.value === undefined) return false;
    if (typeof fact.value === "string") {
      return fact.value.trim().length > 0 && !fact.value.includes("\n") && fact.value.length <= 150;
    }
    if (typeof fact.value === "number" || typeof fact.value === "boolean") return true;
    if (isArrayOfPrimitives(fact.value)) {
      return compactValue(fact.value).length <= 150;
    }
    return false;
  }

  function chooseColumns(rows, tracked) {
    const counts = new Map();
    for (const row of rows) {
      if (!isPlainObject(row.fields)) continue;
      for (const [key, value] of Object.entries(row.fields)) {
        const fact = asFact(value);
        if (!fact || !summaryField(key, fact)) continue;
        counts.set(key, (counts.get(key) || 0) + 1);
      }
    }
    const excluded = commonTitleKey(rows);
    const threshold = Math.max(1, Math.ceil(rows.length * 0.4));
    const rank = (key) => (FIELD_PRIORITY.includes(key) ? FIELD_PRIORITY.indexOf(key) : 10_000);
    const candidates = [...counts.entries()]
      .filter(
        ([key, count]) =>
          count >= threshold && key !== excluded && key !== "id" && key !== "key",
      )
      .sort(([keyA, countA], [keyB, countB]) => {
        const rankA = rank(keyA);
        const rankB = rank(keyB);
        if (rankA !== rankB) return rankA - rankB;
        if (countA !== countB) return countB - countA;
        return keyA.localeCompare(keyB);
      })
      .map(([key]) => key);

    const chosen = [...new Set([...tracked, ...candidates])].slice(0, 4);
    if (chosen.length < 3) {
      const lowerThreshold = Math.max(1, Math.ceil(rows.length * 0.2));
      for (const [key, count] of [...counts.entries()].sort((a, b) => b[1] - a[1])) {
        if (chosen.length >= 3) break;
        if (
          count >= lowerThreshold &&
          !chosen.includes(key) &&
          key !== excluded &&
          key !== "id" &&
          key !== "key"
        ) {
          chosen.push(key);
        }
      }
    }
    return chosen.slice(0, 4);
  }

  function renderResults(fragment, report, rows) {
    const section = make("section", "report-section");
    const head = make("div", "section-heading");
    append(
      head,
      make("h2", null, "Results"),
      make(
        "p",
        null,
        "Open evidence for field citations, gaps, conflicting values and identity checks.",
      ),
    );
    section.append(head);

    const tracked = Object.keys(report.coverage.investigations || {}).filter((field) =>
      rows.some((row) => hasOwn(row.fields, field) || hasOwn(row.gaps, field)));
    const columns = chooseColumns(rows, tracked);
    const scroll = make("div", "table-scroll");
    scroll.tabIndex = 0;
    scroll.setAttribute("role", "region");
    scroll.setAttribute("aria-label", "Results table");
    const table = make("table", "results-table");
    table.append(make("caption", "sr-only", "Reported records and their cited evidence."));

    const thead = make("thead");
    const headRow = make("tr");
    headRow.append(make("th", null, "Record"));
    columns.forEach((key, index) => {
      const cell = make("th", index >= 2 ? "optional-col" : "", humanizeKey(key));
      cell.scope = "col";
      headRow.append(cell);
    });
    const evidenceHead = make("th", null, "Evidence");
    evidenceHead.scope = "col";
    headRow.append(evidenceHead);
    thead.append(headRow);
    table.append(thead);

    const tbody = make("tbody");
    const cards = make("div", "evidence-list");
    const buttonMap = new Map();

    rows.forEach((row, index) => {
      const key = rowKey(row, index);
      const evidenceId = `row-evidence-${index}`;
      const tr = make("tr");
      const recordCell = make("th");
      recordCell.scope = "row";
      recordCell.append(make("span", "row-title", rowTitle(row, index)));
      if (rowTitle(row, index) !== key) recordCell.append(rowKeyNode(key));
      if (hasCandidate(row)) {
        const candidate = make("span", "candidate-chip", "Candidate evidence");
        candidate.title = "At least one field is marked as a candidate by the server.";
        recordCell.append(candidate);
      }
      tr.append(recordCell);

      columns.forEach((column, columnIndex) => {
        const fact = asFact(isPlainObject(row.fields) ? row.fields[column] : null);
        const cell = make("td", `cell-value${columnIndex >= 2 ? " optional-col" : ""}`);
        cell.dataset.label = humanizeKey(column);
        if (!fact) {
          cell.textContent = tracked.includes(column) ? "Unknown" : "—";
          cell.classList.add("missing");
        } else {
          cell.textContent = compactValue(fact.value);
          if (typeof fact.value === "number" || /^\d[\d-]*$/.test(String(fact.value))) {
            cell.classList.add("numeric-value");
          }
        }
        tr.append(cell);
      });

      const evidenceCell = make("td", "evidence-cell");
      const evidenceButton = actionButton("Open evidence", "evidence-button", () =>
        openEvidence(evidenceId, evidenceButton),
      );
      evidenceButton.setAttribute("aria-controls", evidenceId);
      evidenceButton.setAttribute("aria-expanded", "false");
      const counts = [];
      const gapCount = isPlainObject(row.gaps) ? Object.keys(row.gaps).length : 0;
      const conflictCount = isPlainObject(row.conflicts) ? Object.keys(row.conflicts).length : 0;
      const linkCount = isPlainObject(row.links) ? Object.keys(row.links).length : 0;
      if (gapCount) counts.push(`${gapCount} ${plural(gapCount, "gap", "gaps")}`);
      if (conflictCount) counts.push(`${conflictCount} ${plural(conflictCount, "conflict", "conflicts")}`);
      if (linkCount) counts.push(`${linkCount} ${plural(linkCount, "identity", "identities")}`);
      if (counts.length) evidenceButton.append(make("span", "evidence-counts", counts.join(" · ")));
      evidenceButton.setAttribute(
        "aria-label",
        `Open evidence for ${rowTitle(row, index)}${counts.length ? `, ${counts.join(", ")}` : ""}`,
      );
      evidenceCell.append(evidenceButton);
      tr.append(evidenceCell);
      tbody.append(tr);
      buttonMap.set(evidenceId, evidenceButton);

      const card = make("details", "evidence-card");
      card.id = evidenceId;
      const summary = make("summary");
      append(
        summary,
        make("span", "evidence-summary-title", rowTitle(row, index)),
        make(
          "span",
          "evidence-summary-meta",
          `${fieldCount(row)} fields · ${gapCount} ${plural(gapCount, "gap", "gaps")} · ${conflictCount} ${plural(conflictCount, "conflict", "conflicts")} · ${linkCount} ${plural(linkCount, "identity", "identities")}`,
        ),
      );
      card.append(summary);
      const body = make("div", "evidence-body");
      card.append(body);
      card.addEventListener("toggle", () => {
        const button = buttonMap.get(evidenceId);
        if (button) button.setAttribute("aria-expanded", String(card.open));
        if (card.open) ensureEvidenceBody(card, report, row);
      });
      cards.append(card);
    });

    table.append(tbody);
    scroll.append(table);
    const evidenceHeading = make("div", "evidence-heading");
    append(
      evidenceHeading,
      make("h3", null, "Evidence by record"),
      make(
        "p",
        null,
        "Open a record for every reported field, gap, conflict and identity decision.",
      ),
    );
    if (rows.length > 1) {
      const tools = make("div", "table-tools");
      const search = make("input", "row-search");
      search.type = "search";
      search.placeholder = "Search these records";
      search.setAttribute("aria-label", search.placeholder);
      const count = make("p", "row-count");
      count.setAttribute("role", "status");
      const text = rows.map((row) => [row.key, ...Object.values(row.fields).map((f) =>
        JSON.stringify(f.value))].join(" ").toLowerCase());
      const tabs = new Map();
      let selected = "";
      function update() {
        const query = search.value.trim().toLowerCase();
        let shown = 0;
        rows.forEach((row, i) => {
          const found = text[i].includes(query) &&
            (!selected || row.links[selected]?.status === "match");
          tbody.children[i].hidden = cards.children[i].hidden = !found;
          if (found) shown++;
        });
        tabs.forEach((tab, key) => tab.setAttribute("aria-pressed", String(key === selected)));
        count.textContent = shown + " of " + rows.length + " shown · Exports include all rows";
        scroll.hidden = evidenceHeading.hidden = !shown;
      }
      if (tracked.length) {
        for (const key of ["", ...tracked]) {
          const n = rows.filter((r) => r.links[key]?.status === "match").length;
          const label = key ? (key === "government_contract" ? "Contract evidence" :
            key === "hiring" ? "Hiring evidence" : humanizeKey(key)) + " · " + n : "All records";
          const tab = actionButton(label, "tertiary", () => { selected = key; update(); });
          tabs.set(key, tab);
          tools.append(tab);
        }
      }
      search.addEventListener("input", update);
      append(tools, search, count);
      section.append(tools);
      update();
    }
    section.append(scroll, evidenceHeading, cards);
    fragment.append(section);

    function openEvidence(id, button) {
      const card = document.getElementById(id);
      const row = rows[indexFromId(id)];
      if (!card || !row) return;
      card.open = true;
      ensureEvidenceBody(card, report, row);
      button.setAttribute("aria-expanded", "true");
      scrollIntoView(card, "start");
      const summary = card.querySelector("summary");
      if (summary) summary.focus({ preventScroll: true });
    }

    function indexFromId(id) {
      const match = /^row-evidence-(\d+)$/.exec(id);
      return match ? Number(match[1]) : 0;
    }
  }

  function fieldCount(row) {
    return isPlainObject(row.fields) ? Object.keys(row.fields).length : 0;
  }

  function ensureEvidenceBody(card, report, row) {
    const body = card.querySelector(".evidence-body");
    if (!body || body.dataset.rendered === "true") return;
    body.dataset.rendered = "true";
    renderEvidenceBody(body, report, row);
  }

  function renderEvidenceBody(container, report, row) {
    if (!isPlainObject(row.fields) || !Object.keys(row.fields).length) {
      container.append(make("p", "source-note", "No fields were returned for this row."));
    } else {
      const block = make("section", "evidence-block");
      block.append(make("h3", null, "Every reported field"));
      const list = make("dl", "field-list");
      for (const [key, value] of Object.entries(row.fields)) {
        const fact = asFact(value);
        const item = make("div", "field-item");
        const head = make("div", "field-item-head");
        const term = make("dt", "field-label", humanizeKey(key));
        term.append(make("code", "field-key", key));
        if (fact) term.append(confidenceBadge(fact.confidence));
        head.append(term);
        item.append(head);
        const description = make("dd");
        if (!fact) {
          description.append(
            make("div", "field-value", "This field could not be read from the report."),
          );
        } else {
          const fieldValue = make("div", "field-value");
          fieldValue.append(valueBlock(fact.value, isUrlField(key)));
          description.append(fieldValue, sourceReference(report, fact));
        }
        item.append(description);
        list.append(item);
      }
      block.append(list);
      container.append(block);
    }

    const gaps = isPlainObject(row.gaps) ? Object.entries(row.gaps) : [];
    if (gaps.length) {
      const block = make("section", "evidence-block");
      block.append(make("h3", null, "Gaps"));
      const list = make("div", "gap-list");
      for (const [key, reason] of gaps) {
        const item = make("div", "gap-item");
        append(
          item,
          make("span", "gap-label", humanizeKey(key)),
          make("span", "gap-reason", typeof reason === "string" ? reason : compactValue(reason)),
        );
        list.append(item);
      }
      block.append(list);
      container.append(block);
    }

    const conflicts = isPlainObject(row.conflicts) ? Object.entries(row.conflicts) : [];
    const conflictEntries = conflicts.filter(([, variants]) => Array.isArray(variants) && variants.length);
    if (conflictEntries.length) {
      const block = make("section", "evidence-block");
      block.append(make("h3", null, "Conflicts"));
      const list = make("div", "conflict-list");
      for (const [key, variants] of conflictEntries) {
        const group = make("div", "conflict-group");
        group.append(make("h4", null, humanizeKey(key)));
        const variantList = make("div", "variant-list");
        for (const value of variants) {
          const fact = asFact(value);
          const variant = make("div", "variant");
          if (!fact) {
            variant.append(make("div", "variant-value", "This conflicting value could not be read."));
          } else {
            variant.append(make("div", "variant-value", compactValue(fact.value, 300)));
            const source = make("div", "variant-source");
            append(
              source,
              confidenceBadge(fact.confidence),
              document.createTextNode(
                ` · ${providerLabel(report, fact)} · record ${fact.record_id} · ${fact.path}`,
              ),
            );
            variant.append(source);
            variant.append(sourceReference(report, fact));
          }
          variantList.append(variant);
        }
        group.append(variantList);
        list.append(group);
      }
      block.append(list);
      container.append(block);
    }

    const links = isPlainObject(row.links) ? Object.entries(row.links) : [];
    if (links.length) {
      const block = make("section", "evidence-block");
      block.append(make("h3", null, "Identity decisions"));
      const list = make("div", "identity-list");
      for (const [name, link] of links) {
        if (!isPlainObject(link)) continue;
        const item = make("div", "identity");
        const head = make("div", "identity-head");
        append(
          head,
          make("strong", null, "Identity decision"),
          make("code", "field-key", String(name)),
          linkStatusBadge(link.status),
        );
        item.append(head);
        if (typeof link.reason === "string" && link.reason.trim()) {
          item.append(make("p", "identity-reason", link.reason));
        }
        const fields = Array.isArray(link.fields) ? link.fields : [];
        if (fields.length) {
          const fieldList = make("ul", "identity-fields");
          for (const fieldKey of fields) {
            const fact = asFact(isPlainObject(row.fields) ? row.fields[fieldKey] : null);
            const fieldItem = make("li");
            if (fact) {
              append(
                fieldItem,
                make("strong", null, `${humanizeKey(fieldKey)}: `),
                document.createTextNode(compactValue(fact.value, 180)),
                document.createTextNode(` — ${providerLabel(report, fact)} · record ${fact.record_id} `),
                confidenceBadge(fact.confidence),
              );
              fieldItem.append(sourceReference(report, fact));
            } else {
              append(
                fieldItem,
                make("strong", null, `${humanizeKey(fieldKey)}: `),
                document.createTextNode("not present in this row"),
              );
            }
            fieldList.append(fieldItem);
          }
          item.append(fieldList);
        }
        list.append(item);
      }
      block.append(list);
      container.append(block);
    }

    const keyLine = make("p", "row-key-line");
    append(keyLine, document.createTextNode("Row key "), make("code", null, rowKey(row, 0)));
    container.append(keyLine);
  }

  function providerLabel(report, fact) {
    const source = sourceForFact(report, fact);
    if (!source || !isPlainObject(source.call)) return "Unknown source";
    const provider = typeof source.call.provider === "string" ? source.call.provider : "Unknown provider";
    const capability =
      typeof source.call.capability === "string" ? source.call.capability : "unknown call";
    return `${provider} / ${capability}`;
  }

  function renderEmptyState(report, sources) {
    const panel = make("section", "report-section empty-state");
    let title = "No rows returned";
    let text = "The report contains no result rows.";
    if (report.status === "empty") {
      title = "No matching rows";
      text = sources.length
        ? "The source calls below record what each returned. Use the coverage notes above to judge the scope."
        : "The report returned no rows.";
    } else if (report.status === "failed") {
      title = "No usable evidence";
      text = sources.length
        ? "The source calls below record the failure. Retry the request or adjust the question."
        : "The report returned no usable evidence and no source calls.";
    }
    append(panel, make("h2", null, title), make("p", null, text));
    return panel;
  }

  function renderSources(report, sources) {
    const section = make("section", "report-section");
    const failures = sources.filter((source) => source.status === "error").length;
    const head = make("div", "section-heading");
    append(
      head,
      make("h2", null, "Sources"),
      make(
        "p",
        null,
        `${sources.length} ${plural(sources.length, "call", "calls")}${failures ? `, ${failures} failed. Failed calls are opened below` : ""}. Each source keeps its publisher addresses and retrieval time.`,
      ),
    );
    section.append(head);

    const list = make("div", "source-list");
    sources.forEach((source, index) => {
      const card = make("details", "source-card");
      if (source.status === "error") card.open = true;
      const call = isPlainObject(source.call) ? source.call : {};
      const provider = typeof call.provider === "string" ? call.provider : "Unknown provider";
      const capability = typeof call.capability === "string" ? call.capability : "unknown call";
      const records = Array.isArray(source.records) ? source.records.length : 0;
      const summary = make("summary");
      const name = make("span", "source-name", `${index + 1}. ${provider} `);
      name.append(make("code", null, capability));
      append(
        summary,
        name,
        sourceStatusBadge(source.status),
        make(
          "span",
          "source-summary-meta",
          `${records} ${plural(records, "record", "records")}${Number.isInteger(source.elapsed_ms) ? ` · ${source.elapsed_ms} ms` : ""}`,
        ),
      );
      card.append(summary);

      const body = make("div", "source-body");
      if (isPlainObject(source.error)) {
        const error = source.error;
        const box = make("div", "error-box");
        append(
          box,
          make("p", "error-title", typeof error.code === "string" ? error.code : "Source error"),
          make(
            "p",
            "error-message",
            typeof error.message === "string" ? error.message : "The source call failed.",
          ),
        );
        const meta = [];
        if (error.retryable === true) meta.push("retryable");
        if (Number.isInteger(error.upstream_status)) meta.push(`upstream HTTP ${error.upstream_status}`);
        if (Number.isInteger(error.retry_after_seconds)) {
          meta.push(`retry after ${error.retry_after_seconds} seconds`);
        }
        if (meta.length) box.append(make("p", "error-message", meta.join(" · ")));
        if (error.details !== null && error.details !== undefined) {
          const serialized = jsonText(error.details);
          const details = make("details", "alert-details");
          details.append(make("summary", null, "Error details"), make("pre", null, serialized.text));
          box.append(details);
        }
        body.append(box);
      }

      const provenance = isPlainObject(source.provenance) ? source.provenance : null;
      const metaGrid = make("div", "source-meta");
      const upstreamStatus =
        provenance && Number.isInteger(provenance.upstream_status)
          ? provenance.upstream_status
          : isPlainObject(source.error) && Number.isInteger(source.error.upstream_status)
            ? source.error.upstream_status
            : null;
      sourceMeta(
        metaGrid,
        "Upstream status",
        upstreamStatus === null ? "Not reported" : `HTTP ${upstreamStatus}`,
      );
      const retrieved = make("div", "source-meta-item");
      retrieved.append(make("span", "source-meta-label", "Retrieved"));
      const retrievedValue = make("span", "source-meta-value");
      retrievedValue.append(
        provenance ? timestampNode(provenance.fetched_at) : document.createTextNode("Not reported"),
      );
      retrieved.append(retrievedValue);
      metaGrid.append(retrieved);
      if (provenance && provenance.cache_hit === true) {
        sourceMeta(metaGrid, "Cache", "Served from cache");
      }
      if (Number.isInteger(source.page_records)) {
        sourceMeta(metaGrid, "Page records", String(source.page_records));
      }
      if (Number.isInteger(source.matched_records)) {
        sourceMeta(metaGrid, "Matched records", String(source.matched_records));
      }
      if (Number.isInteger(source.excluded) && source.excluded > 0) {
        sourceMeta(metaGrid, "Excluded", String(source.excluded));
      }
      if (source.scope === "recent_submissions") {
        sourceMeta(metaGrid, "Scope", "Recent submissions");
      }
      if (provenance && typeof provenance.license === "string" && provenance.license) {
        sourceMeta(metaGrid, "License", provenance.license);
      }
      if (provenance && typeof provenance.attribution === "string" && provenance.attribution) {
        sourceMeta(metaGrid, "Attribution", provenance.attribution);
      }
      body.append(metaGrid);

      if (source.status === "ready") {
        body.append(make("p", "source-note", "The call was planned but not read."));
      } else if (source.status === "empty") {
        body.append(make("p", "source-note", "The call returned no records."));
      }
      if (typeof source.limitations === "string" && source.limitations) {
        body.append(make("p", "source-note", source.limitations));
      }

      const urlsBlock = make("div", "call-options");
      urlsBlock.append(make("h4", null, "Publisher URLs"));
      appendSourceUrls(
        urlsBlock,
        provenance ? provenance.source_urls : null,
        provenance
          ? "No publisher URL was returned for this source."
          : "No retrieval details were returned for this source.",
      );
      body.append(urlsBlock);

      const callDetails = make("details", "call-options-details");
      callDetails.append(make("summary", null, "Call and options"));
      callDetails.append(make("pre", "source-json", jsonText(source.call).text));
      body.append(callDetails);

      if (source.page && isPlainObject(source.page)) {
        if (Number.isInteger(source.page.total)) {
          body.append(make("p", "source-note", `The provider reported a page total of ${source.page.total}.`));
        }
        if (typeof source.page.next_cursor === "string" && source.page.next_cursor) {
          body.append(
            make(
              "p",
              "source-note",
              "The provider returned a next-page cursor. This workspace does not follow it automatically.",
            ),
          );
        }
      }
      if (isPlainObject(source.next_call)) {
        body.append(
          make(
            "p",
            "source-note",
            "A next call is available. This workspace does not follow it automatically.",
          ),
        );
      }

      card.append(body);
      list.append(card);
    });
    section.append(list);
    return section;
  }

  function sourceMeta(parent, label, value) {
    const item = make("div", "source-meta-item");
    append(
      item,
      make("span", "source-meta-label", label),
      make("span", "source-meta-value", value),
    );
    parent.append(item);
  }

  function renderPlan(report) {
    const calls = Array.isArray(report.calls) ? report.calls.filter(isPlainObject) : [];
    const alternatives = Array.isArray(report.alternatives)
      ? report.alternatives.filter(isPlainObject)
      : [];
    if (!calls.length && !alternatives.length) return null;

    const details = make("details", "plan-panel");
    if (report.status === "preview") details.open = true;
    const summary = make("summary");
    append(
      summary,
      make("span", "plan-title", "Request plan"),
      make(
        "span",
        "plan-meta",
        `${calls.length} ${plural(calls.length, "call", "calls")}${alternatives.length ? ` · ${alternatives.length} ${plural(alternatives.length, "fallback", "fallbacks")}` : ""}`,
      ),
    );
    details.append(summary);

    const body = make("div", "plan-body");
    body.append(
      make(
        "p",
        "plan-intro",
        "These are the calls the server planned, with options exactly as supplied. Planned calls are not evidence until a source returns records and a field cites that record.",
      ),
    );

    const recipe = isPlainObject(report.recipe) ? report.recipe : {};
    const settings = [];
    if (Number.isInteger(recipe.max_calls)) settings.push(`up to ${recipe.max_calls} source calls`);
    if (Number.isInteger(recipe.limit)) {
      settings.push(`${recipe.limit} ${plural(recipe.limit, "row", "rows")} requested per window`);
    } else {
      settings.push("automatic row limit");
    }
    if (settings.length) body.append(make("p", "plan-intro", `Request settings: ${settings.join(" · ")}.`));

    const list = make("div", "call-list");
    calls.forEach((call, index) => list.append(renderCall(call, index)));
    body.append(list);

    if (alternatives.length) {
      const alt = make("div", "alternatives");
      alt.append(make("h3", null, "Fallback calls"));
      alt.append(
        make(
          "p",
          null,
          "The server may use these if the primary calls return no usable records.",
        ),
      );
      const altList = make("div", "call-list");
      alternatives.forEach((call, index) => altList.append(renderCall(call, index)));
      alt.append(altList);
      body.append(alt);
    }
    details.append(body);
    return details;
  }

  function renderCall(call, index) {
    const card = make("article", "call-card");
    const head = make("div", "call-head");
    append(
      head,
      make("span", "call-index", `Call ${index + 1}`),
      make("span", "call-name", typeof call.provider === "string" ? call.provider : "Unknown provider"),
      make(
        "span",
        "call-capability",
        typeof call.capability === "string" ? call.capability : "unknown call",
      ),
    );
    card.append(head);

    const options = isPlainObject(call.options) ? Object.entries(call.options) : [];
    const extras = [];
    if (typeof call.match_title === "string" && call.match_title) extras.push(["Title filter", call.match_title]);
    if (typeof call.require_doi === "string" && call.require_doi) extras.push(["Required DOI", call.require_doi]);
    if (Number.isInteger(call.start) && call.start > 0) extras.push(["Start index", call.start]);
    if (Number.isInteger(call.cache_ttl_seconds)) extras.push(["Cache TTL", call.cache_ttl_seconds]);

    if (!options.length && !extras.length) {
      card.append(make("p", "plan-intro", "No options."));
      return card;
    }

    const grid = make("dl", "call-option-grid");
    for (const [key, value] of [...options, ...extras]) {
      grid.append(make("dt", null, humanizeKey(key)));
      const dd = make("dd");
      if (typeof value === "string" && value.length <= 140 && !value.includes("\n")) {
        dd.textContent = value;
      } else if (
        value === null ||
        typeof value === "number" ||
        typeof value === "boolean" ||
        isArrayOfPrimitives(value)
      ) {
        dd.textContent = compactValue(value, 300);
      } else {
        dd.append(make("pre", null, jsonText(value).text));
      }
      grid.append(dd);
    }
    card.append(grid);
    return card;
  }

  /* ----------------------------------------------------------------------- *
   * Local library
   * ----------------------------------------------------------------------- */

  function libraryRead() {
    let raw;
    try {
      raw = window.localStorage.getItem(STORE_KEY);
    } catch {
      return {
        entries: [],
        writable: false,
        problem:
          "This browser blocks local storage. Saving is unavailable here; export JSON instead.",
      };
    }
    if (raw === null) return { entries: [], writable: true, problem: "" };

    let data;
    try {
      data = JSON.parse(raw);
    } catch {
      return {
        entries: [],
        writable: false,
        problem:
          "The saved library could not be read. Saving and deleting are disabled to avoid losing data.",
      };
    }
    if (!Array.isArray(data)) {
      return {
        entries: [],
        writable: false,
        problem:
          "The saved library has an unexpected format. Saving and deleting are disabled to avoid losing data.",
      };
    }
    const entries = [];
    let invalid = 0;
    for (const item of data) {
      if (validSavedEntry(item)) {
        entries.push(item);
      } else {
        invalid += 1;
      }
    }
    return {
      entries,
      writable: invalid === 0,
      problem: invalid
        ? `${invalid} saved ${plural(invalid, "entry", "entries")} could not be read. Saving and deleting are disabled to avoid losing the readable entries.`
        : "",
    };
  }

  function validSavedEntry(value) {
    if (!isPlainObject(value)) return false;
    if (value.version !== STORE_VERSION) return false;
    if (typeof value.id !== "string" || !value.id) return false;
    if (typeof value.savedAt !== "string" || !formatTimestamp(value.savedAt)) return false;
    return isReport(value.report);
  }

  function entrySize(entry) {
    try {
      return JSON.stringify(entry).length;
    } catch {
      return Infinity;
    }
  }

  function libraryWrite(entries) {
    try {
      window.localStorage.setItem(STORE_KEY, JSON.stringify(entries));
      return { ok: true };
    } catch (error) {
      const quota =
        error &&
        (error.name === "QuotaExceededError" ||
          error.name === "NS_ERROR_DOM_QUOTA_REACHED" ||
          error.code === 22);
      return {
        ok: false,
        message: quota
          ? "The browser's local storage is full. Delete a saved investigation, then try again."
          : "The saved library could not be written in this browser.",
      };
    }
  }

  function createId() {
    if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
      return crypto.randomUUID();
    }
    return `${Date.now()}-${Math.random().toString(16).slice(2)}`;
  }

  function updateSavedCount() {
    const library = libraryRead();
    const count = library.entries.length;
    refs.savedCount.textContent = String(count);
    refs.savedOpen.setAttribute(
      "aria-label",
      `Open saved investigations (${count} saved)`,
    );
  }

  function saveCurrent() {
    if (!state.current) return;
    if (state.currentSaved) {
      showToast("This investigation is already saved in this browser.");
      return;
    }
    const library = libraryRead();
    if (!library.writable) {
      setResultMessage(library.problem || "Saving is unavailable in this browser.", "error");
      return;
    }
    if (library.entries.length >= MAX_SAVED) {
      setResultMessage(
        `The local library holds ${MAX_SAVED} investigations. Delete one before saving another.`,
        "error",
      );
      return;
    }
    const entry = {
      version: STORE_VERSION,
      id: createId(),
      savedAt: new Date().toISOString(),
      report: state.current,
    };
    const size = entrySize(entry);
    if (!Number.isFinite(size) || size > MAX_ENTRY_CHARS) {
      setResultMessage(
        "This report is too large to save in the browser. Export the JSON instead.",
        "error",
      );
      return;
    }
    const used = library.entries.reduce((total, item) => total + entrySize(item), 0);
    if (used + size > MAX_LIBRARY_CHARS) {
      setResultMessage(
        "The local library is near its storage limit. Delete a saved investigation before saving another.",
        "error",
      );
      return;
    }
    const result = libraryWrite([entry, ...library.entries]);
    if (!result.ok) {
      setResultMessage(result.message, "error");
      return;
    }
    state.currentSaved = true;
    state.savedId = entry.id;
    updateSavedCount();
    const savedButton = [...refs.resultActions.querySelectorAll("button")].find(
      (button) => button.textContent === "Save investigation",
    );
    if (savedButton) {
      savedButton.textContent = "Saved";
      savedButton.title = "This investigation is already saved in this browser.";
      savedButton.setAttribute("aria-disabled", "true");
    } else {
      buildActions(state.current);
      setActionsBusy(false);
    }
    setResultMessage("");
    showToast("Investigation saved in this browser.");
    if (refs.savedDialog.open) renderSavedList();
  }

  function openSavedDialog() {
    if (state.busy) return;
    setSavedMessage("");
    renderSavedList();
    document.body.classList.add("dialog-open");
    if (typeof refs.savedDialog.showModal === "function") {
      if (!refs.savedDialog.open) refs.savedDialog.showModal();
    } else {
      refs.savedDialog.setAttribute("open", "");
    }
  }

  function closeSavedDialog() {
    document.body.classList.remove("dialog-open");
    if (typeof refs.savedDialog.close === "function") {
      refs.savedDialog.close();
    } else {
      refs.savedDialog.removeAttribute("open");
      refs.savedOpen.focus();
    }
  }

  function setSavedMessage(message, tone = "info") {
    if (!message) {
      refs.savedMessage.hidden = true;
      refs.savedMessage.textContent = "";
      refs.savedMessage.className = "dialog-message";
      return;
    }
    refs.savedMessage.textContent = message;
    refs.savedMessage.className = `dialog-message tone-${tone}`;
    refs.savedMessage.hidden = false;
  }

  function renderSavedList() {
    const library = libraryRead();
    updateSavedCount();
    clear(refs.savedList);
    refs.savedStorage.hidden = !library.problem;
    refs.savedStorage.textContent = library.problem || "";
    refs.savedStorage.className = `storage-note${library.problem ? " warning" : ""}`;

    const entries = library.entries
      .slice()
      .sort((a, b) => new Date(b.savedAt).getTime() - new Date(a.savedAt).getTime());
    refs.savedEmpty.hidden = entries.length !== 0 || Boolean(library.problem);

    for (const entry of entries) {
      const report = entry.report;
      const rows = reportRows(report);
      const item = make("li", "saved-item");
      const info = make("div");
      info.append(make("h3", "saved-question", report.question || "Investigation"));
      const meta = make("p", "saved-meta");
      const status = STATUS_META[report.status] || {
        label: humanizeKey(report.status || "unknown"),
        tone: "neutral",
      };
      append(
        meta,
        statusBadge(report.status),
        document.createTextNode(
          ` · ${rows.length} ${plural(rows.length, "row", "rows")} · Saved ${savedDateText(entry.savedAt)}`,
        ),
      );
      info.append(meta);
      item.append(info);

      const actions = make("div", "saved-actions");
      const isOpen = state.currentSaved && state.savedId === entry.id;
      const open = actionButton(isOpen ? "Viewing" : "Open", "tertiary", () => openSaved(entry));
      if (isOpen) {
        open.disabled = true;
        open.dataset.permanentDisabled = "true";
      }
      actions.append(open);

      const compare = actionButton("Compare", "tertiary", () => compareSaved(entry), {
        title: state.current
          ? "Compare this saved result with the investigation currently on the page."
          : "Open or run an investigation first.",
      });
      if (!state.current || (state.currentSaved && state.savedId === entry.id)) {
        compare.disabled = true;
      }
      actions.append(compare);

      const remove = actionButton(
        "Delete",
        "tertiary danger",
        () => deleteSaved(entry),
        { title: "Delete this saved investigation from this browser." },
      );
      if (!library.writable) {
        remove.disabled = true;
        remove.dataset.permanentDisabled = "true";
      }
      actions.append(remove);
      item.append(actions);
      refs.savedList.append(item);
    }
  }

  function confirmReplace() {
    if (!state.current || state.currentSaved) return true;
    return window.confirm(
      "Replace the current unsaved result with this saved investigation? The current result is not saved.",
    );
  }

  async function importFile(file) {
    if (!file) return;
    let report;
    try {
      report = JSON.parse(await file.text());
      if (!isReport(report)) throw new Error("Invalid report");
    } catch {
      setSavedMessage("This file is not a Pergamon report with consistent citations. Choose an original JSON export.", "error");
      return;
    }
    if (!refs.savedDialog.open || state.busy || !confirmReplace()) return;
    openReport({ report, id: null, savedAt: null }, "file");
  }

  function openSaved(entry) {
    if (!validSavedEntry(entry)) {
      setSavedMessage("This saved investigation could not be read safely.", "error");
      return;
    }
    if (!confirmReplace()) return;
    openReport(entry, "saved");
  }

  function openReport(entry, source) {
    state.current = entry.report;
    state.currentSource = source;
    state.savedAt = entry.savedAt;
    state.currentSaved = source === "saved";
    state.savedId = entry.id;
    state.comparison = null;
    state.baselineReport = null;
    state.refreshFailure = null;
    closeSavedDialog();
    renderReport(entry.report);
    announce("Saved investigation opened. No sources were contacted.");
    window.requestAnimationFrame(focusResult);
  }

  function compareSaved(entry) {
    if (!state.current) {
      setSavedMessage("Open or run an investigation first, then compare.", "error");
      return;
    }
    if (state.currentSaved && state.savedId === entry.id) {
      setSavedMessage("This is the investigation already on the page.", "error");
      return;
    }
    const currentSnapshot = reportSnapshot(state.current);
    const savedSnapshot = reportSnapshot(entry.report);
    if (!currentSnapshot) {
      setSavedMessage(
        "The investigation on the page has no saved snapshot, so it cannot be compared.",
        "error",
      );
      return;
    }
    if (!savedSnapshot) {
      setSavedMessage(
        "That saved investigation has no snapshot, so it cannot be compared.",
        "error",
      );
      return;
    }
    if (currentSnapshot.query_hash !== savedSnapshot.query_hash) {
      setSavedMessage(
        "These results used different questions or request limits, so they are not directly comparable.",
        "error",
      );
      return;
    }
    const baselineSnapshot = state.baselineReport
      ? reportSnapshot(state.baselineReport)
      : null;
    if (
      normalizedChanges(state.current.changes) &&
      baselineSnapshot &&
      snapshotsEqual(baselineSnapshot, savedSnapshot)
    ) {
      setSavedMessage(
        "The changes panel on this page already compares the refresh with that saved result. Choose a different saved investigation to compare.",
        "info",
      );
      return;
    }
    let changes;
    try {
      changes = compareSnapshots(savedSnapshot, currentSnapshot);
    } catch (error) {
      setSavedMessage(
        error instanceof Error
          ? error.message
          : "These results are not directly comparable.",
        "error",
      );
      return;
    }
    state.comparison = {
      report: entry.report,
      savedAt: entry.savedAt,
      entryId: entry.id,
      changes,
    };
    closeSavedDialog();
    renderReport(state.current);
    window.requestAnimationFrame(() => {
      const panel = document.getElementById("comparison-panel");
      if (panel) {
        scrollIntoView(panel, "start");
        const heading = panel.querySelector("h2");
        if (heading) {
          heading.tabIndex = -1;
          heading.focus({ preventScroll: true });
        }
      }
    });
    announce("Comparison ready.");
  }

  function deleteSaved(entry) {
    const library = libraryRead();
    if (!library.writable) {
      setSavedMessage(library.problem || "Deleting is unavailable in this browser.", "error");
      return;
    }
    if (!window.confirm("Delete this saved investigation from this browser?")) return;
    const remaining = library.entries.filter((item) => item.id !== entry.id);
    const result = libraryWrite(remaining);
    if (!result.ok) {
      setSavedMessage(result.message, "error");
      return;
    }
    if (state.savedId === entry.id) {
      state.currentSaved = false;
      state.savedId = null;
      if (state.current) {
        state.currentSource = "live";
        state.savedAt = null;
        renderReport(state.current);
        setResultMessage("Removed from the local library. The report is still open on this page.", "info");
      }
    }
    if (state.comparison && state.comparison.entryId === entry.id) {
      state.comparison = null;
      const comparison = document.getElementById("comparison-panel");
      if (comparison) comparison.remove();
    }
    updateSavedCount();
    renderSavedList();
    setSavedMessage("Investigation deleted from this browser.", "success");
    showToast("Saved investigation deleted.");
  }

  /* ----------------------------------------------------------------------- *
   * Exports
   * ----------------------------------------------------------------------- */

  function exportJson() {
    if (!state.current) return;
    try {
      const blob = new Blob([JSON.stringify(state.current, null, 2)], {
        type: "application/json",
      });
      downloadBlob(blob, "pergamon-investigation.json");
      showToast("Report JSON downloaded.");
    } catch {
      setResultMessage("The report could not be exported as JSON.", "error");
    }
  }

  async function exportCsv() {
    if (!state.current) return;
    if (state.exporting) {
      showToast("A CSV export is already in progress.");
      return;
    }
    const report = state.current;
    state.exporting = true;
    setResultMessage("");
    setActionsBusy(true);
    const csvButton = [...refs.resultActions.querySelectorAll("button")].find(
      (button) => button.textContent === "Export CSV",
    );
    if (csvButton) {
      csvButton.classList.add("is-busy");
      csvButton.textContent = "Exporting…";
    }

    const controller = new AbortController();
    const timer = window.setTimeout(() => controller.abort(), REQUEST_TIMEOUT_MS);
    try {
      let response;
      try {
        response = await fetch("/v1/ask/export", {
          method: "POST",
          headers: {
            Accept: "text/csv",
            "Content-Type": "application/json",
          },
          body: JSON.stringify(report),
          cache: "no-store",
          credentials: "same-origin",
          signal: controller.signal,
        });
      } catch (error) {
        if (error && error.name === "AbortError") throw error;
        throw errorDetail("Cannot reach the Pergamon server to export the CSV.", {
          code: "network",
        });
      }
      const contentType = (response.headers.get("content-type") || "").toLowerCase();
      if (!response.ok || !contentType.includes("text/csv")) {
        let payload = null;
        const text = await response.text();
        if (text) {
          try {
            payload = JSON.parse(text);
          } catch {
            payload = null;
          }
        }
        if (response.status === 404 || response.status === 405) {
          throw errorDetail("The CSV export endpoint is not available on this server. Export JSON instead.", {
            code: "csv_export_unavailable",
            status: response.status,
          });
        }
        if (!response.ok) throw responseFailure(response, payload);
        const message =
          isPlainObject(payload) && isPlainObject(payload.error) && typeof payload.error.message === "string"
            ? payload.error.message
            : isReport(payload)
              ? "The server returned a report instead of a CSV file. Export JSON for the full report, or refresh a result with rows."
              : isPlainObject(payload) && typeof payload.guidance === "string" && payload.guidance
                ? payload.guidance
                : `The export endpoint returned HTTP ${response.status} without a CSV file.`;
        throw errorDetail(message, { code: "csv_export_failed", status: response.status });
      }
      const blob = await response.blob();
      if (blob.size === 0) {
        throw errorDetail("The export endpoint returned an empty CSV file.", {
          code: "csv_export_empty",
        });
      }
      downloadBlob(blob, "pergamon-investigation.csv");
      showToast("Report CSV downloaded.");
    } catch (error) {
      const message =
        error && error.name === "AbortError"
          ? `The CSV export timed out after ${REQUEST_TIMEOUT_MS / 1000} seconds.`
          : errorText(error);
      if (state.current === report) {
        setResultMessage(`CSV export failed. ${message}`, "error");
      } else {
        showToast(`CSV export failed. ${message}`);
      }
    } finally {
      window.clearTimeout(timer);
      state.exporting = false;
      if (state.current === report) {
        setActionsBusy(false);
        if (csvButton) {
          csvButton.classList.remove("is-busy");
          csvButton.textContent = "Export CSV";
        }
      }
    }
  }

  /* ----------------------------------------------------------------------- *
   * Init
   * ----------------------------------------------------------------------- */

  function init() {
    const brandMark = document.querySelector(".brand img");
    if (brandMark) {
      const hideBrokenMark = () => {
        if (!brandMark.naturalWidth) brandMark.hidden = true;
      };
      brandMark.addEventListener("error", hideBrokenMark, { once: true });
      if (brandMark.complete) hideBrokenMark();
    }

    refs.savedOpen = document.getElementById("saved-open");
    refs.savedCount = document.getElementById("saved-count");
    refs.resultPanel = document.getElementById("result-panel");
    refs.resultKicker = document.getElementById("result-kicker");
    refs.resultTitle = document.getElementById("result-title");
    refs.resultMeta = document.getElementById("result-meta");
    refs.resultActions = document.getElementById("result-actions");
    refs.resultMessage = document.getElementById("result-message");
    refs.reportBody = document.getElementById("report-body");
    refs.loadingPanel = document.getElementById("loading-panel");
    refs.loadingTitle = document.getElementById("loading-title");
    refs.loadingQuestion = document.getElementById("loading-question");
    refs.loadingText = document.getElementById("loading-text");
    refs.askSection = document.getElementById("ask-section");
    refs.askForm = document.getElementById("ask-form");
    refs.question = document.getElementById("question");
    refs.questionCount = document.getElementById("question-count");
    refs.questionError = document.getElementById("question-error");
    refs.limit = document.getElementById("limit");
    refs.limitError = document.getElementById("limit-error");
    refs.maxCalls = document.getElementById("max-calls");
    refs.maxCallsError = document.getElementById("max-calls-error");
    refs.searchOptions = document.getElementById("search-options");
    refs.runButton = document.getElementById("run-button");
    refs.previewButton = document.getElementById("preview-button");
    refs.formStatus = document.getElementById("form-status");
    refs.requestError = document.getElementById("request-error");
    refs.requestErrorTitle = document.getElementById("request-error-title");
    refs.requestErrorMessage = document.getElementById("request-error-message");
    refs.requestErrorMeta = document.getElementById("request-error-meta");
    refs.requestErrorDetails = document.getElementById("request-error-details");
    refs.requestErrorJson = document.getElementById("request-error-json");
    refs.savedDialog = document.getElementById("saved-dialog");
    refs.savedClose = document.getElementById("saved-close");
    refs.savedList = document.getElementById("saved-list");
    refs.savedEmpty = document.getElementById("saved-empty");
    refs.savedMessage = document.getElementById("saved-message");
    refs.savedStorage = document.getElementById("saved-storage");
    refs.appStatus = document.getElementById("app-status");
    refs.toast = document.getElementById("toast");

    if (!refs.askForm || !refs.question || !refs.savedDialog) return;

    refs.askForm.addEventListener("submit", (event) => {
      event.preventDefault();
      submitForm(false);
    });
    refs.previewButton.addEventListener("click", () => submitForm(true));
    refs.question.addEventListener("input", () => {
      updateQuestionCount();
      clearFieldError("question");
      refs.formStatus.textContent = "";
    });
    refs.limit.addEventListener("input", () => clearFieldError("limit"));
    refs.maxCalls.addEventListener("input", () => clearFieldError("maxCalls"));
    updateQuestionCount();

    for (const example of document.querySelectorAll("[data-example]")) {
      example.addEventListener("click", () => {
        const question = EXAMPLES[example.dataset.example];
        if (!question) return;
        refs.question.value = question;
        updateQuestionCount();
        clearFieldError("question");
        clearRequestError();
        refs.maxCalls.value = example.dataset.example === "chicago" ? "60" : "20";
        refs.limit.value = "";
        refs.formStatus.textContent = "Example added. Preview or run with up to " + refs.maxCalls.value + " source calls.";
        scrollIntoView(refs.askForm, "center");
        refs.question.focus({ preventScroll: true });
      });
    }

    const filePicker = document.getElementById("open-file");
    document.getElementById("import").addEventListener("click", () => filePicker.click());
    filePicker.addEventListener("change", () => {
      void importFile(filePicker.files[0]);
      filePicker.value = "";
    });
    refs.savedOpen.addEventListener("click", openSavedDialog);
    refs.savedClose.addEventListener("click", closeSavedDialog);
    refs.savedDialog.addEventListener("click", (event) => {
      if (event.target === refs.savedDialog) closeSavedDialog();
    });
    refs.savedDialog.addEventListener("close", () => {
      document.body.classList.remove("dialog-open");
    });

    updateSavedCount();
  }

  init();
})();
