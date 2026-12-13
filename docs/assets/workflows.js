"use strict";

// Builds a request for a named workflow from its published input schema.
// Reads two same-origin files and makes no other request: assets/workflows.json
// (an array of WorkflowInfo) and the optional assets/workflow-results.json.

const HTTP_URL = "http://127.0.0.1:8000/v1/workflows/run";
const REFRESH = "pergamon workflow --refresh saved.json";
const ID = /^[a-z][a-z0-9-]*$/;
const MAX_SAVED_ROWS = 8;

const byId = (id) => document.getElementById(id);
const dom = {
  state: byId("state"), failed: byId("failed"), failedText: byId("failed-text"),
  playground: byId("playground"), picker: byId("picker"), panel: byId("panel"),
  title: byId("wf-title"), scope: byId("wf-scope"), limitsBox: byId("wf-limits-box"),
  limits: byId("wf-limits"), fields: byId("wf-fields"), form: byId("wf-form"),
  limit: byId("wf-limit"), limitError: byId("wf-limit-error"), fresh: byId("wf-fresh"),
  sample: byId("sample"), note: byId("sample-note"), problems: byId("problems"),
  problemList: byId("problem-list"), copy: byId("wf-copy"), copyStatus: byId("copy-status"),
  modes: byId("modes"), savedBadge: byId("saved-badge"), savedEdited: byId("saved-edited"),
  savedEmpty: byId("saved-empty"), savedRows: byId("saved-rows"), savedMore: byId("saved-more"),
  savedSourcesBox: byId("saved-sources-box"), savedSourcesTitle: byId("saved-sources-title"),
  savedSources: byId("saved-sources"),
};

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value === false || value == null) continue;
    if (key === "text") node.textContent = value;
    else node.setAttribute(key, value === true ? "" : value);
  }
  node.append(...children);
  return node;
}

/* ---------- schema reading ---------- */

function resolve(schema, defs) {
  let current = schema || {};
  let nullable = false;
  for (let depth = 0; depth < 6; depth += 1) {
    if (current.$ref) {
      current = defs[String(current.$ref).split("/").pop()] || {};
      continue;
    }
    const options = current.anyOf || current.oneOf;
    if (options) {
      const rest = options.filter((option) => option.type !== "null");
      nullable = nullable || rest.length < options.length;
      const {anyOf, oneOf, ...outer} = current;
      current = {...outer, ...(rest[0] || {})};
      continue;
    }
    break;
  }
  return {schema: current, nullable};
}

function fieldSpecs(info) {
  const root = info.input_schema || {};
  const defs = root.$defs || {};
  const required = new Set(root.required || []);
  return Object.entries(root.properties || {}).map(([key, raw]) => {
    const {schema} = resolve(raw, defs);
    let kind = "json";
    if (Array.isArray(schema.enum)) kind = "select";
    else if (schema.type === "boolean") kind = "checkbox";
    else if (schema.type === "integer" || schema.type === "number") kind = "number";
    else if (schema.type === "string") kind = schema.format === "date" ? "date" : "text";
    return {
      key, kind, schema, defs,
      required: required.has(key),
      label: ({lei: "LEI", cik: "CIK", doi: "DOI"})[key] || key.charAt(0).toUpperCase() + key.slice(1).replaceAll("_", " "),
      hint: schema.description || raw.description || "",
    };
  });
}

/* ---------- values and validation ---------- */

// Drop null placeholders a server adds for unset optional fields. Provider options are
// opaque and may carry a deliberate null, so leave them alone.
function strip(value, key) {
  if (Array.isArray(value)) return value.map((item) => strip(item, key));
  if (value && typeof value === "object" && key !== "options") {
    return Object.fromEntries(Object.entries(value)
      .filter(([, item]) => item !== null)
      .map(([name, item]) => [name, strip(item, name)]));
  }
  return value;
}

function initialText(spec, value) {
  if (spec.kind === "checkbox") return value === true;
  if (value === null || value === undefined) return "";
  if (spec.kind === "json") return JSON.stringify(strip(value, spec.key), null, 2);
  return String(value);
}

const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);

function length(text) {
  return [...text].length;
}

function pattern(source) {
  for (const flags of ["u", ""]) {
    try { return new RegExp(source, flags); } catch { /* try the next flavour */ }
  }
  return null;
}

// Read one field. Returns {error}, {omit} or {value}.
function readField(spec, raw) {
  const {schema} = spec;
  if (spec.kind === "checkbox") return raw === true || spec.required ? {value: raw === true} : {omit: true};
  const text = typeof raw === "string" ? raw.trim() : "";
  if (!text) return spec.required ? {error: "Required."} : {omit: true};
  let value = text;
  if (spec.kind === "number") {
    value = Number(text);
    if (!Number.isFinite(value)) return {error: "Enter a number."};
    if (schema.type === "integer" && !Number.isInteger(value)) return {error: "Enter a whole number."};
    const low = schema.minimum, high = schema.maximum;
    if ((low !== undefined && value < low) || (high !== undefined && value > high)) {
      return {error: low !== undefined && high !== undefined
        ? `Use a number from ${low} to ${high}.`
        : low !== undefined ? `Use ${low} or more.` : `Use ${high} or less.`};
    }
  } else if (spec.kind === "select") {
    if (!schema.enum.includes(text)) return {error: "Choose one of the listed values."};
  } else if (spec.kind === "json") {
    try { value = JSON.parse(text); } catch { return {error: "This is not valid JSON yet."}; }
    const isList = schema.type === "array";
    if (isList ? !Array.isArray(value) : (!value || typeof value !== "object" || Array.isArray(value))) {
      return {error: isList ? "Enter a JSON list." : "Enter a JSON object."};
    }
    if (isList) {
      if (schema.minItems !== undefined && value.length < schema.minItems) return {error: `Add at least ${schema.minItems}.`};
      if (schema.maxItems !== undefined && value.length > schema.maxItems) return {error: `Keep it to ${schema.maxItems} or fewer.`};
      const item = resolve(schema.items, spec.defs).schema;
      for (const [index, entry] of value.entries()) {
        const missing = (item.required || []).filter((name) => !entry || entry[name] === undefined);
        if (!entry || typeof entry !== "object" || missing.length) {
          return {error: `Item ${index + 1} needs ${(item.required || []).join(" and ")}.`};
        }
      }
    }
  } else {
    if (schema.minLength !== undefined && length(text) < schema.minLength) return {error: `Use at least ${schema.minLength} characters.`};
    if (schema.maxLength !== undefined && length(text) > schema.maxLength) return {error: `Use ${schema.maxLength} characters or fewer.`};
    if (spec.kind === "date" && !/^\d{4}-\d{2}-\d{2}$/.test(text)) return {error: "Use the form YYYY-MM-DD."};
    const rule = schema.pattern && pattern(schema.pattern);
    if (rule && !rule.test(text)) return {error: spec.hint ? `Check the format. ${spec.hint}.` : "Check the format."};
  }
  if (!spec.required && schema.default !== undefined && same(schema.default, value)) return {omit: true};
  return {value};
}

// Rules that span several fields. The gateway enforces them too, so these only save a trip.
const RULES = {
  company: (inputs) => {
    const {lei, legal_name: name, jurisdiction, cik, source} = inputs;
    if (cik || source) {
      return cik && source && !lei && !name && !jurisdiction ? []
        : ["Use a CIK and filing source together, without a name or LEI."];
    }
    return (Boolean(lei) === Boolean(name) || (lei && jurisdiction))
      ? ["Use an LEI alone, or a legal name with an optional jurisdiction."] : [];
  },
  spending: (inputs) => {
    const found = [];
    if (!inputs.keyword && !inputs.recipient) found.push("Give a contract keyword or a recipient name.");
    if (inputs.start_date && inputs.end_date && inputs.start_date > inputs.end_date) {
      found.push("The start date must not follow the end date.");
    }
    return found;
  },
};

function evaluate(view) {
  const errors = {};
  const inputs = {};
  for (const spec of view.specs) {
    const read = readField(spec, view.values[spec.key]);
    if (read.error) errors[spec.key] = read.error;
    else if (!read.omit) inputs[spec.key] = read.value;
  }
  const count = Number(view.limit);
  let limitError = "";
  if (!view.limit.trim() || !Number.isInteger(count) || count < 1 || count > 20) {
    limitError = "Use a whole number from 1 to 20.";
  }
  const rules = Object.keys(errors).length ? [] : (RULES[view.info.id]?.(inputs) || []);
  return {inputs, errors, limitError, rules, count,
    ok: !Object.keys(errors).length && !limitError && !rules.length};
}

/* ---------- request formats ---------- */

const quote = (text) => "'" + text.replaceAll("'", "'\\''") + "'";

function requestFor(view, result) {
  const run = view.mode === "run";
  return {
    workflow: view.info.id,
    inputs: result.inputs,
    limit: result.count,
    preview: !run,
    fresh: run && view.fresh,
  };
}

const FORMATS = {
  cli: {
    note: "Run this in a terminal where Pergamon is installed.",
    text: (request) => {
      const parts = ["pergamon workflow", request.workflow, "--inputs", quote(JSON.stringify(request.inputs)),
        "--limit", String(request.limit)];
      if (request.preview) parts.push("--preview");
      if (request.fresh) parts.push("--fresh");
      return parts.join(" ");
    },
  },
  http: {
    note: `Start the local server with pergamon serve, then send a POST to ${HTTP_URL}.`,
    text: (request) => [
      `curl -sS ${HTTP_URL} \\`,
      "  -H 'content-type: application/json' \\",
      `  -d ${quote(JSON.stringify(request))}`,
    ].join("\n"),
  },
  mcp: {
    note: "Pass these as the arguments of the research tool on a connected Pergamon MCP server.",
    text: (request) => JSON.stringify({
      topic: "workflow", query: request.workflow, inputs: request.inputs,
      limit: request.limit, preview: request.preview, fresh: request.fresh,
    }, null, 2),
  },
};

/* ---------- saved example output ---------- */

let savedRequest = null;
function loadSaved() {
  if (!savedRequest) {
    savedRequest = fetch("assets/workflow-results.json").then((response) => {
      if (response.status === 404) return null;
      if (!response.ok) throw new Error("HTTP " + response.status);
      return response.json();
    }).catch((error) => {
      savedRequest = null;
      throw error;
    });
  }
  return savedRequest;
}

const SAVED_STATUS = {
  complete: "The saved run found records for every source.",
  partial: "The saved run returned some records. At least one source did not answer.",
  empty: "The saved run found no matching records.",
  failed: "The saved run failed. No records were returned.",
  preview: "This was a preview, so it fetched nothing.",
};

function safeUrl(text) {
  try {
    const url = new URL(String(text));
    return url.protocol === "https:" ? url : null;
  } catch {
    return null;
  }
}

function shown(value) {
  if (typeof value === "string") return value;
  if (value === null || value === undefined) return "–";
  return JSON.stringify(value);
}

function sourceName(source) {
  const call = source && source.call;
  return call && call.provider ? `${call.provider} · ${call.capability || "lookup"}` : "Source";
}

function sourceDate(source) {
  const at = source?.provenance?.fetched_at;
  return typeof at === "string" ? at.slice(0, 10) : "";
}

function renderRow(row, sources) {
  const list = el("dl");
  for (const [name, fact] of Object.entries(row.fields || {})) {
    const source = sources[fact?.source];
    const urls = source?.provenance?.source_urls || [];
    const link = urls.length === 1 ? safeUrl(urls[0]) : null;
    const cite = el("dd", {class: "wf-cite"});
    if (link) cite.append(el("a", {href: link.href, rel: "noopener noreferrer", text: `${sourceName(source)} · ${link.hostname} ↗`}));
    else cite.append(sourceName(source));
    if (fact?.record_id || fact?.path) {
      cite.append(el("small", {text: [fact.record_id, fact.path].filter(Boolean).join(" · ")}));
    }
    list.append(el("dt", {text: name.replaceAll("_", " ")}), el("dd", {class: "wf-value", text: shown(fact?.value)}), cite);
  }
  return el("li", {}, list);
}

function renderSaved(view, saved) {
  const {savedBadge, savedEmpty, savedRows, savedMore, savedSourcesBox} = dom;
  savedRows.replaceChildren();
  savedMore.hidden = savedBadge.hidden = savedSourcesBox.hidden = savedEmpty.hidden = true;
  if (saved === undefined) {
    savedEmpty.textContent = "Loading the saved example…";
    savedEmpty.hidden = false;
    return;
  }
  if (saved instanceof Error) {
    savedEmpty.textContent = "The saved examples could not be loaded. The request above still works.";
    savedEmpty.hidden = false;
    return;
  }
  const entry = saved && saved[view.info.id];
  if (!entry || typeof entry !== "object") {
    savedEmpty.textContent = "No saved output has been published for this workflow yet. Run the command above to see a result.";
    savedEmpty.hidden = false;
    return;
  }
  if (typeof entry.status !== "string" || !Array.isArray(entry.rows)) {
    savedEmpty.textContent = "The saved example for this workflow is not in a form this page can read.";
    savedEmpty.hidden = false;
    return;
  }
  const sources = Array.isArray(entry.sources) ? entry.sources : [];
  const date = sources.map(sourceDate).find(Boolean);
  savedBadge.textContent = `Saved example${date ? ", recorded " + date : ""}. This is not a live result. Status: ${entry.status}.`;
  savedBadge.hidden = false;
  if (!entry.rows.length) {
    savedEmpty.textContent = SAVED_STATUS[entry.status] || "The saved run returned no rows.";
    savedEmpty.hidden = false;
  }
  for (const row of entry.rows.slice(0, MAX_SAVED_ROWS)) savedRows.append(renderRow(row, sources));
  if (entry.rows.length > MAX_SAVED_ROWS) {
    savedMore.textContent = `Showing ${MAX_SAVED_ROWS} of ${entry.rows.length} saved rows.`;
    savedMore.hidden = false;
  }
  if (sources.length) {
    dom.savedSourcesTitle.textContent = `Sources used (${sources.length})`;
    dom.savedSources.replaceChildren(...sources.map((source) => {
      const item = el("li", {text: sourceName(source) + (sourceDate(source) ? ` · ${sourceDate(source)}` : "")});
      const urls = source?.provenance?.source_urls || [];
      for (const [index, url] of urls.entries()) {
        const link = safeUrl(url);
        if (!link) continue;
        const label = link.hostname + (urls.length > 1 ? " [" + (index + 1) + "]" : "");
        item.append(" · ", el("a", {href: link.href, rel: "noopener noreferrer", text: label + " ↗"}));
      }
      return item;
    }));
    savedSourcesBox.hidden = false;
  }
}

/* ---------- page state ---------- */

let workflows = [];
const views = new Map();
let current = null;
let format = "cli";
let savedValue; // undefined while loading, null when absent, an Error on failure

function makeView(info) {
  const specs = fieldSpecs(info);
  const example = info.example || {};
  const values = {};
  for (const spec of specs) values[spec.key] = initialText(spec, (example.inputs || {})[spec.key]);
  const view = {
    info, specs, values, touched: new Set(),
    limit: String(example.limit ?? 5), mode: "preview", fresh: false,
  };
  view.original = {limit: view.limit, inputs: evaluate(view).inputs};
  return view;
}

function control(spec, view) {
  const id = "in-" + spec.key;
  let input;
  if (spec.kind === "select") {
    input = el("select", {id});
    if (!spec.required) input.append(el("option", {value: "", text: "Not set"}));
    for (const option of spec.schema.enum) input.append(el("option", {value: option, text: String(option)}));
  } else if (spec.kind === "json") {
    input = el("textarea", {id, rows: 9, spellcheck: "false", autocapitalize: "off", class: "wf-json"});
  } else if (spec.kind === "checkbox") {
    input = el("input", {id, type: "checkbox"});
  } else {
    input = el("input", {id, type: spec.kind === "number" ? "number" : spec.kind === "date" ? "date" : "text",
      inputmode: spec.kind === "number" ? "numeric" : false, autocapitalize: "off", spellcheck: "false",
      min: spec.schema.minimum, max: spec.schema.maximum, step: spec.schema.type === "integer" ? "1" : false});
  }
  if (spec.kind === "checkbox") input.checked = view.values[spec.key];
  else input.value = view.values[spec.key];
  input.dataset.key = spec.key;
  return input;
}

function renderFields(view) {
  const nodes = view.specs.map((spec) => {
    const input = control(spec, view);
    const hint = el("p", {id: `hint-${spec.key}`, class: "wf-hint"});
    const example = view.info.example?.inputs?.[spec.key];
    const parts = [spec.hint];
    if (spec.kind === "text" && typeof example === "string") parts.push(`For example ${example}`);
    hint.textContent = parts.filter(Boolean).join(" ");
    hint.hidden = !hint.textContent;
    const error = el("p", {id: `error-${spec.key}`, class: "wf-error", hidden: true});
    input.setAttribute("aria-describedby", `hint-${spec.key} error-${spec.key}`);
    const label = el("label", {for: input.id, text: spec.label + (spec.required ? "" : " (optional)")});
    const wide = spec.kind === "json" || (spec.schema.maxLength || 0) >= 100;
    return el("div", {class: wide ? "wf-field wide" : "wf-field"}, label, input, hint, error);
  });
  dom.fields.replaceChildren(...nodes);
}

function showErrors(view, result) {
  for (const spec of view.specs) {
    const message = result.errors[spec.key];
    const shownNow = Boolean(message) && view.touched.has(spec.key);
    const input = byId("in-" + spec.key);
    const error = byId("error-" + spec.key);
    error.textContent = shownNow ? message : "";
    error.hidden = !shownNow;
    input.toggleAttribute("aria-invalid", shownNow);
  }
  const limitShown = Boolean(result.limitError) && view.touched.has("limit");
  dom.limitError.textContent = limitShown ? result.limitError : "";
  dom.limitError.hidden = !limitShown;
  dom.limit.toggleAttribute("aria-invalid", limitShown);
}

function refresh() {
  const view = current;
  const result = evaluate(view);
  showErrors(view, result);
  const messages = [
    ...view.specs.filter((spec) => result.errors[spec.key]).map((spec) => `${spec.label}: ${result.errors[spec.key]}`),
    ...(result.limitError ? [`Records per starting source: ${result.limitError}`] : []),
    ...result.rules,
  ];
  dom.problems.hidden = result.ok;
  dom.problemList.replaceChildren(...messages.map((text) => el("li", {text})));
  dom.copy.disabled = !result.ok;
  dom.copy.textContent = "Copy";
  dom.copyStatus.textContent = "";
  dom.sample.textContent = result.ok ? FORMATS[format].text(requestFor(view, result)) : "";
  dom.sample.hidden = !result.ok;
  dom.note.textContent = FORMATS[format].note +
    (view.mode === "preview" ? " This is a preview, so no source is contacted." : "");
  dom.fresh.disabled = view.mode === "preview";
  const edited = !same(result.inputs, view.original.inputs) || String(result.count) !== view.original.limit
    || !result.ok;
  dom.savedEdited.hidden = !(edited && savedValue && !(savedValue instanceof Error) && savedValue[view.info.id]);
}

function select(id) {
  const info = workflows.find((item) => item.id === id) || workflows[0];
  if (!views.has(info.id)) views.set(info.id, makeView(info));
  current = views.get(info.id);
  byId("workflow-select").value = info.id;
  for (const link of dom.picker.querySelectorAll("a")) {
    if (link.dataset.id === info.id) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  dom.title.textContent = info.title;
  dom.scope.textContent = info.scope;
  dom.limits.replaceChildren(...(info.limitations || []).map((text) => el("li", {text})));
  dom.limitsBox.hidden = !(info.limitations || []).length;
  renderFields(current);
  dom.limit.value = current.limit;
  dom.fresh.checked = current.fresh;
  for (const radio of dom.form.elements.mode) radio.checked = radio.value === current.mode;
  renderSaved(current, savedValue);
  refresh();
  return info.id;
}

function fromHash() {
  let wanted = "";
  try { wanted = decodeURIComponent(location.hash.slice(1)); } catch { /* malformed link: use the first workflow */ }
  return workflows.some((item) => item.id === wanted) ? wanted : workflows[0].id;
}

function reset() {
  views.delete(current.info.id);
  select(current.info.id);
}

/* ---------- events ---------- */

dom.fields.addEventListener("input", (event) => {
  const input = event.target;
  const key = input.dataset.key;
  if (!key) return;
  current.values[key] = input.type === "checkbox" ? input.checked : input.value;
  current.touched.add(key);
  refresh();
});
dom.fields.addEventListener("focusout", (event) => {
  const key = event.target.dataset?.key;
  if (key && !current.touched.has(key)) {
    current.touched.add(key);
    refresh();
  }
});
dom.limit.addEventListener("input", () => {
  current.limit = dom.limit.value;
  current.touched.add("limit");
  refresh();
});
dom.fresh.addEventListener("change", () => {
  current.fresh = dom.fresh.checked;
  refresh();
});
dom.form.addEventListener("change", (event) => {
  if (event.target.name === "mode") {
    current.mode = event.target.value;
    refresh();
  }
});
dom.form.addEventListener("submit", (event) => event.preventDefault());
byId("wf-reset").addEventListener("click", reset);
byId("saved-reset").addEventListener("click", reset);
dom.modes.addEventListener("click", (event) => {
  const button = event.target.closest("button[data-mode]");
  if (!button) return;
  format = button.dataset.mode;
  for (const other of dom.modes.children) other.setAttribute("aria-pressed", String(other === button));
  refresh();
});
byId("workflow-select").addEventListener("change", (event) => {
  location.hash = event.target.value;
});
dom.picker.addEventListener("click", (event) => {
  if (event.target.closest("a")) setTimeout(() => dom.title.focus({preventScroll: true}), 0);
});
window.addEventListener("hashchange", () => {
  if (workflows.length) select(fromHash());
});

for (const button of document.querySelectorAll("[data-copy]")) {
  const caption = button.textContent;
  button.addEventListener("click", async () => {
    const block = byId(button.dataset.copy);
    try {
      await navigator.clipboard.writeText(block.textContent);
      button.textContent = "Copied";
      dom.copyStatus.textContent = "Copied to the clipboard.";
    } catch {
      const range = document.createRange();
      range.selectNodeContents(block);
      getSelection().removeAllRanges();
      getSelection().addRange(range);
      button.textContent = "Selected · copy manually";
      dom.copyStatus.textContent = "Your browser blocked copying. The text is selected, so press copy yourself.";
    }
    setTimeout(() => { button.textContent = caption; }, 2400);
  });
}

/* ---------- start ---------- */

function problem(message) {
  dom.state.hidden = true;
  dom.playground.hidden = true;
  dom.failedText.textContent = message;
  dom.failed.hidden = false;
}

function usable(list) {
  return Array.isArray(list) && list.length > 0 && list.every((item) => item && ID.test(String(item.id)) &&
    typeof item.title === "string" && item.input_schema && typeof item.input_schema === "object");
}

async function start() {
  dom.failed.hidden = true;
  dom.state.hidden = false;
  dom.state.textContent = "Loading workflows…";
  let list;
  try {
    const response = await fetch("assets/workflows.json");
    if (!response.ok) throw new Error("HTTP " + response.status);
    list = await response.json();
  } catch {
    problem("The workflow list could not be loaded. Check your connection and try again, or read the list as JSON at assets/workflows.json.");
    return;
  }
  if (!usable(list)) {
    problem("The workflow list is in a form this page cannot read, so no request can be built. Read it as JSON at assets/workflows.json.");
    return;
  }
  workflows = list;
  byId("workflow-select").replaceChildren(...workflows.map((info) =>
    el("option", {value:info.id, text:info.title})));
  dom.picker.replaceChildren(...workflows.map((info) => el("li", {},
    el("a", {href: "#" + info.id, "data-id": info.id}, el("b", {text: info.title}),
      el("span", {text: info.scope})))));
  dom.state.hidden = true;
  dom.playground.hidden = false;
  select(fromHash());
  loadSaved().then((value) => { savedValue = value; }, (error) => { savedValue = error; })
    .then(() => renderSaved(current, savedValue))
    .then(refresh);
}

byId("retry").addEventListener("click", start);
start();
