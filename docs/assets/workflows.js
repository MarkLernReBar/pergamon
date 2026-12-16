"use strict";

// Builds a request for a named workflow from its published input schema.
// Reads three same-origin files and makes no other request: assets/workflows.json
// (an array of WorkflowInfo), the optional assets/workflow-results.json and the optional
// assets/recipes.json (reviewed recipes, each checked by the same reader as an opened file).

const HTTP_URL = "http://127.0.0.1:8000/v1/workflows/run";
const REFRESH = "pergamon workflow --refresh saved.json";
const ID = /^[a-z][a-z0-9-]*$/;
const MAX_SAVED_ROWS = 8;
const DEFAULT_LIMIT = 5;

/**
 * The file a recipe is saved as: the WorkflowRequest fields that describe what to look up.
 * Run mode, fresh, previous and results are never part of it.
 * @typedef {{workflow: string, inputs: Record<string, unknown>, limit?: number}} Recipe
 */
const RECIPE_KEYS = ["workflow", "inputs", "limit"];

/**
 * One reviewed recipe in assets/recipes.json. `recipe` is exactly the file a person could save.
 * @typedef {{id: string, title: string, summary: string, recipe: Recipe}} ReviewedRecipe
 */
const RECIPE_HASH = "recipe/";

const byId = (id) => document.getElementById(id);
const dom = {
  state: byId("state"), failed: byId("failed"), failedText: byId("failed-text"),
  playground: byId("playground"), picker: byId("picker"), panel: byId("panel"),
  title: byId("wf-title"), scope: byId("wf-scope"), limitsBox: byId("wf-limits-box"),
  limits: byId("wf-limits"), fields: byId("wf-fields"), form: byId("wf-form"),
  limit: byId("wf-limit"), limitError: byId("wf-limit-error"), fresh: byId("wf-fresh"),
  sample: byId("sample"), note: byId("sample-note"), problems: byId("problems"),
  problemList: byId("problem-list"), copy: byId("wf-copy"), copyStatus: byId("copy-status"),
  agentCopy: byId("agent-copy"), agentBrief: byId("agent-brief"),
  modes: byId("modes"), savedBadge: byId("saved-badge"), savedEdited: byId("saved-edited"),
  savedEmpty: byId("saved-empty"), savedRows: byId("saved-rows"), savedMore: byId("saved-more"),
  savedSourcesBox: byId("saved-sources-box"), savedSourcesTitle: byId("saved-sources-title"),
  savedSources: byId("saved-sources"),
  dropUnknown: byId("drop-unknown"), recipeSave: byId("recipe-save"), recipeFile: byId("recipe-file"),
  recipeNote: byId("recipe-note"), recipeError: byId("recipe-error"), recipeStatus: byId("recipe-status"),
  recipeCopy: byId("recipe-copy"), recipeCmd: byId("recipe-cmd"),
  gallery: byId("recipes"), galleryNotice: byId("recipes-notice"), galleryList: byId("recipe-list"),
  banner: byId("recipe-banner"), bannerWorkflow: byId("rb-workflow"), bannerSummary: byId("rb-summary"),
  bannerEdited: byId("rb-edited"), bannerBack: byId("rb-back"), reset: byId("wf-reset"),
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
  erate: (inputs) => {
    const found = [];
    if (inputs.end_date === "9999-12-31") found.push("Choose an earlier end date.");
    if (inputs.start_date && inputs.end_date && inputs.start_date > inputs.end_date) {
      found.push("The start date must not follow the end date.");
    }
    return found;
  },
  // The prospect modes decide which optional inputs mean anything: anchors belong to the
  // company mode, and the license-event modes need an ordered window inside Chicago.
  prospect: (inputs) => {
    const found = [];
    const mode = inputs.mode || "company";
    const events = mode === "new_licenses" || mode === "moves";
    if (mode !== "company" && (inputs.website || inputs.phone)) {
      found.push("A website or phone anchor applies only to the company mode.");
    }
    if (!events) {
      if (inputs.page > 1) found.push("Only license events have numbered pages.");
      if (inputs.start_date || inputs.end_date) {
        found.push("Start and end dates apply only to the new_licenses and moves modes.");
      }
      return found;
    }
    if (!inputs.start_date || !inputs.end_date) {
      found.push("Set both a start and an end date for this mode.");
      return found;
    }
    if (inputs.start_date > inputs.end_date) found.push("The start date must not follow the end date.");
    if (inputs.end_date === "9999-12-31") found.push("Choose an earlier end date.");
    if (String(inputs.location).toLowerCase() !== "chicago, il") {
      found.push("License events for this mode are recorded for Chicago, IL. Set the location to Chicago, IL.");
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
  // Inputs opened from a file that this workflow does not take. They are kept, not dropped, and
  // they block the request until the person removes them.
  const unknown = Object.entries(view.extra).map(([name, value]) => {
    const text = shown(value);
    return `Unknown input "${name}" (${text.length > 60 ? text.slice(0, 60) + "…" : text}). ${view.info.title} does not take it.`;
  });
  return {inputs, errors, limitError, rules, unknown, count,
    ok: !Object.keys(errors).length && !limitError && !rules.length && !unknown.length};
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

/* ---------- agent handoff ---------- */

// A plain-language brief an agent can act on: the inputs as edited right now, the workflow's
// scope, and the exact MCP arguments the page already builds. It never carries the saved example
// output, which answers the published example rather than these inputs.
function agentBriefText(view, result) {
  const mode = view.mode === "preview"
    ? "This is a preview: it checks the inputs and lists the calls it would make. It contacts nothing."
    : "This is a run: it fetches records from the public sources and returns a cited table.";
  return [
    "Please run this Pergamon lookup for me.",
    "",
    `Workflow: ${view.recipe ? view.recipe.title : view.info.title} (${view.info.id})`,
    `What it covers: ${view.info.scope}`,
    "",
    "Inputs to use:",
    ...Object.entries(result.inputs).map(([key, value]) => `- ${key}: ${shown(value)}`),
    `Records per starting source: ${result.count}`,
    mode,
    "",
    "Pass these exact arguments to the research tool on a connected Pergamon MCP server:",
    "",
    FORMATS.mcp.text(requestFor(view, result)),
  ].join("\n");
}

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
  partial: "Review the gaps and links before drawing conclusions.",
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
  for (const [name, gap] of Object.entries(row.gaps || {})) {
    list.append(el("dt", {text: name.replaceAll("_", " ")}), el("dd", {text: gap}));
  }
  for (const [name, link] of Object.entries(row.links || {})) {
    list.append(el("dt", {text: name + " · " + link.status}), el("dd", {text: link.reason}));
  }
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
  byId("jump-saved").hidden = true;
  savedRows.replaceChildren();
  savedMore.hidden = savedBadge.hidden = savedSourcesBox.hidden = savedEmpty.hidden = true;
  if (view.recipe) {
    // The saved example answers the workflow's own example inputs, not this recipe's.
    savedEmpty.textContent = "This recipe has no saved output. The saved example for the generic workflow answers different inputs, so it is not shown here.";
    savedEmpty.hidden = false;
    return;
  }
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
  byId("jump-saved").hidden = !entry.rows.length;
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

/* ---------- saving and opening a recipe ---------- */

const recipeName = (view) => `pergamon-${view.recipe ? view.recipe.id : view.info.id}.json`;
const isObject = (value) => Boolean(value) && typeof value === "object" && !Array.isArray(value);

/** @returns {string} the text of the file to save */
function recipeText(view, result) {
  /** @type {Recipe} */
  const recipe = {workflow: view.info.id, inputs: result.inputs, limit: result.count};
  return JSON.stringify(recipe, null, 2) + "\n";
}

// Turn one value from a file into the text the form holds. A value of the wrong kind is refused
// rather than converted, because the form cannot show it truthfully.
function fieldText(spec, value) {
  const wrong = (kind) => ({error: `${spec.label} must be ${kind}.`});
  if (spec.kind === "json") return {text: JSON.stringify(value, null, 2)};
  if (spec.kind === "checkbox") return typeof value === "boolean" ? {text: value} : wrong("true or false");
  if (spec.kind === "number") return typeof value === "number" ? {text: String(value)} : wrong("a number");
  if (typeof value !== "string") return wrong("text");
  if (spec.kind === "select" && !spec.schema.enum.includes(value)) return wrong("one of the listed values");
  if (spec.kind === "date") {
    const probe = el("input", {type: "date"});
    probe.value = value;
    if (probe.value !== value) return wrong("a real date as YYYY-MM-DD");
  }
  return {text: value};
}

function readRecipe(text) {
  let data;
  try { data = JSON.parse(text); } catch { return {error: "This file is not valid JSON."}; }
  if (!isObject(data)) return {error: "A recipe is a JSON object with workflow, inputs and limit."};
  const stray = Object.keys(data).filter((key) => !RECIPE_KEYS.includes(key));
  if (stray.length) {
    return {error: `This file holds more than a recipe: ${stray.join(", ")}. A recipe has only workflow, inputs and limit.`};
  }
  const info = workflows.find((item) => item.id === data.workflow);
  if (!info) return {error: `This page does not know the workflow ${JSON.stringify(data.workflow) ?? "(none)"}.`};
  if (!isObject(data.inputs)) return {error: "The recipe needs an inputs object."};
  if (data.limit !== undefined && typeof data.limit !== "number") return {error: "The limit must be a number."};
  const specs = fieldSpecs(info);
  const values = {};
  for (const spec of specs) {
    const present = Object.hasOwn(data.inputs, spec.key);
    if (!present) { values[spec.key] = initialText(spec, undefined); continue; }
    const read = fieldText(spec, data.inputs[spec.key]);
    if (read.error) return {error: read.error};
    values[spec.key] = read.text;
  }
  const known = new Set(specs.map((spec) => spec.key));
  return {
    info, values,
    limit: data.limit === undefined ? String(DEFAULT_LIMIT) : String(data.limit),
    defaulted: data.limit === undefined,
    extra: Object.fromEntries(Object.entries(data.inputs).filter(([name]) => !known.has(name))),
  };
}

function saveRecipe() {
  const result = evaluate(current);
  if (!result.ok) return;
  const name = recipeName(current);
  const url = URL.createObjectURL(new Blob([recipeText(current, result)], {type: "application/json"}));
  const link = el("a", {href: url, download: name});
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
  dom.recipeError.hidden = true;
  dom.recipeStatus.textContent = `Saved ${name} to your downloads. Nothing was uploaded.`;
}

async function openRecipe(file) {
  dom.recipeStatus.textContent = "";
  dom.recipeError.hidden = true;
  const fail = (message) => {
    dom.recipeError.textContent = `${file.name} was not opened. ${message} The form is unchanged.`;
    dom.recipeError.hidden = false;
  };
  let text;
  try { text = await file.text(); } catch { fail("The file could not be read."); return; }
  const read = readRecipe(text);
  if (read.error) { fail(read.error); return; }
  const view = makeView(read.info);
  Object.assign(view, {values: read.values, limit: read.limit, extra: read.extra,
    touched: new Set([...Object.keys(read.values), "limit"])});
  views.set(read.info.id, view);
  select(read.info.id);
  if (location.hash.slice(1) !== read.info.id) location.hash = read.info.id;
  const ok = evaluate(view).ok;
  dom.recipeStatus.textContent = `Opened ${file.name} in preview mode. Nothing has run.` +
    (read.defaulted ? ` It set no limit, so the default of ${DEFAULT_LIMIT} applies.` : "") +
    (ok ? "" : " Some values need attention before it can be saved.");
}

/* ---------- page state ---------- */

let workflows = [];
const views = new Map();
let current = null;
let format = "cli";
let savedValue; // undefined while loading, null when absent, an Error on failure
/** @type {undefined | {error: string} | {entries: {item: ReviewedRecipe, read: object}[], skipped: {id: string, reason: string}[]}} */
let recipes; // undefined while loading
let routeProblem = "";
const recipeViews = new Map();

function makeView(info) {
  const specs = fieldSpecs(info);
  const example = info.example || {};
  const values = {};
  for (const spec of specs) values[spec.key] = initialText(spec, (example.inputs || {})[spec.key]);
  const view = {
    info, specs, values, touched: new Set(),
    limit: String(example.limit ?? DEFAULT_LIMIT), mode: "preview", fresh: false, extra: {},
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
    const sample = view.info.example?.inputs?.[spec.key];
    input = el("input", {id, type: spec.kind, autocapitalize: "off", spellcheck: "false",
      min: spec.schema.minimum, max: spec.schema.maximum,
      placeholder: (typeof sample === "string" || typeof sample === "number") ? String(sample) : undefined});
    if (spec.kind === "number") {
      const integer = spec.schema.type === "integer";
      input.inputMode = integer ? "numeric" : "decimal";
      input.step = integer ? "1" : "any";
    }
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
    const head = spec.hint && !/[.!?:…]$/.test(spec.hint.trimEnd()) ? spec.hint.trimEnd() + "." : spec.hint;
    const parts = [head];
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
    ...result.unknown,
  ];
  dom.problems.hidden = result.ok;
  dom.dropUnknown.hidden = !result.unknown.length;
  dom.problemList.replaceChildren(...messages.map((text) => el("li", {text})));
  dom.copy.disabled = !result.ok;
  dom.copy.textContent = "Copy";
  dom.copyStatus.textContent = "";
  dom.sample.textContent = result.ok ? FORMATS[format].text(requestFor(view, result)) : "";
  dom.sample.hidden = !result.ok;
  dom.agentBrief.textContent = result.ok ? agentBriefText(view, result) : "";
  dom.agentCopy.hidden = !result.ok;
  dom.note.textContent = FORMATS[format].note +
    (view.mode === "preview" ? " This is a preview, so no source is contacted." : "");
  dom.fresh.disabled = view.mode === "preview";
  dom.recipeSave.disabled = dom.recipeCopy.disabled = !result.ok;
  dom.recipeCopy.textContent = "Copy";
  dom.recipeCmd.textContent = result.ok ? `pergamon workflow --recipe ${recipeName(view)} --preview` : "";
  dom.recipeCmd.hidden = !result.ok;
  dom.recipeNote.textContent = result.ok
    ? `Saves as ${recipeName(view)}. The command below previews it in a terminal where Pergamon is installed.`
    : "Fix the inputs listed above to save this recipe.";
  const edited = !same(result.inputs, view.original.inputs) || String(result.count) !== view.original.limit
    || !result.ok;
  dom.savedEdited.hidden = !(edited && !view.recipe && savedValue && !(savedValue instanceof Error) && savedValue[view.info.id]);
  dom.bannerEdited.hidden = !(view.recipe && edited);
  if (view.recipe) byId("rb-mode").textContent = view.mode === "preview"
    ? "Preview mode. No publisher will be contacted."
    : "Run mode. Running this request on your gateway will contact publishers.";
}

function mark(links, id) {
  for (const link of links) {
    if (id !== null && link.dataset.id === id) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
}

function show(view) {
  const info = view.info;
  current = view;
  byId("workflow-select").value = info.id;
  mark(dom.picker.querySelectorAll("a"), view.recipe ? null : info.id);
  mark(dom.galleryList.querySelectorAll("a"), view.recipe ? view.recipe.id : null);
  dom.banner.hidden = !view.recipe;
  dom.reset.textContent = view.recipe ? "Reset to this recipe" : "Reset to the example";
  if (view.recipe) {
    dom.bannerWorkflow.textContent = info.title;
    dom.bannerSummary.textContent = view.recipe.summary;
    dom.bannerBack.setAttribute("href", "#" + info.id);
  }
  dom.title.textContent = view.recipe ? view.recipe.title : info.title;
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

function select(id) {
  const info = workflows.find((item) => item.id === id) || workflows[0];
  if (!views.has(info.id)) views.set(info.id, makeView(info));
  return show(views.get(info.id));
}

/* ---------- reviewed recipes ---------- */

// A reviewed recipe is read by the same reader as a file a person opens. It is listed only if it
// also builds a valid request, so nothing in the gallery opens already broken.
function readReviewed(list) {
  const entries = [];
  const skipped = [];
  const seen = new Set();
  for (const [index, item] of list.entries()) {
    const id = isObject(item) && typeof item.id === "string" ? item.id : `entry ${index + 1}`;
    const reason = (() => {
      if (!isObject(item) || !ID.test(String(item.id))) return "It has no usable id.";
      if (seen.has(item.id)) return "Another recipe already uses this id.";
      if (typeof item.title !== "string" || !item.title.trim()) return "It has no title.";
      if (typeof item.summary !== "string") return "It has no summary.";
      if (!isObject(item.recipe)) return "It has no recipe object.";
      const read = readRecipe(JSON.stringify(item.recipe));
      if (read.error) return read.error;
      const result = evaluate(viewFromRead(read, item));
      const first = [...Object.values(result.errors), result.limitError, ...result.rules, ...result.unknown].find(Boolean);
      if (first) return first;
      entries.push({item, read});
      return "";
    })();
    if (reason) skipped.push({id, reason});
    else seen.add(item.id);
  }
  return {entries, skipped};
}

function viewFromRead(read, item) {
  const view = makeView(read.info);
  Object.assign(view, {values: {...read.values}, limit: read.limit, extra: {...read.extra},
    recipe: {id: item.id, title: item.title, summary: item.summary}});
  view.original = {limit: view.limit, inputs: evaluate(view).inputs};
  return view;
}

async function loadRecipes() {
  try {
    const response = await fetch("assets/recipes.json");
    if (!response.ok) throw new Error("HTTP " + response.status);
    const list = await response.json();
    if (!Array.isArray(list)) throw new Error("it is not a list of recipes");
    recipes = readReviewed(list);
  } catch (error) {
    recipes = {error: error instanceof SyntaxError ? "it is not valid JSON" : error.message};
  }
  dom.galleryList.replaceChildren(...(recipes.entries || []).map(({item}) => el("li", {},
    el("a", {href: "#" + RECIPE_HASH + item.id, "data-id": item.id}, el("b", {text: item.title}),
      el("span", {text: item.summary})))));
}

function renderGallery() {
  const parts = [routeProblem];
  if (recipes && recipes.error) {
    parts.push(`The reviewed recipes could not be loaded (${recipes.error}). The workflow editor below still works.`);
  } else if (recipes && recipes.skipped.length) {
    parts.push(`${recipes.skipped.length} reviewed recipe${recipes.skipped.length === 1 ? " was" : "s were"} not shown. ` +
      recipes.skipped.map((entry) => `${entry.id}: ${entry.reason}`).join(" "));
  }
  dom.galleryNotice.textContent = parts.filter(Boolean).join(" ");
  dom.galleryNotice.hidden = !dom.galleryNotice.textContent;
  dom.gallery.hidden = !recipes || (dom.galleryNotice.hidden && !dom.galleryList.children.length);
}

const hashText = () => {
  try { return decodeURIComponent(location.hash.slice(1)); } catch { return ""; } // malformed link: first workflow
};
const wantsRecipe = () => hashText().startsWith(RECIPE_HASH);

function route() {
  const text = hashText();
  routeProblem = "";
  if (!text.startsWith(RECIPE_HASH)) {
    select(workflows.some((item) => item.id === text) ? text : workflows[0].id);
    renderGallery();
    return;
  }
  if (!recipes) return; // loadRecipes routes again once the file has been read
  const slug = text.slice(RECIPE_HASH.length);
  const found = recipes.entries && recipes.entries.find((entry) => entry.item.id === slug);
  if (found) {
    if (!recipeViews.has(slug)) recipeViews.set(slug, viewFromRead(found.read, found.item));
    show(recipeViews.get(slug));
  } else {
    const skipped = recipes.skipped && recipes.skipped.find((entry) => entry.id === slug);
    routeProblem = recipes.error ? `The recipe “${slug}” was not opened because the reviewed recipes could not be loaded.`
      : skipped ? `The recipe “${slug}” was not opened. ${skipped.reason}`
        : `There is no reviewed recipe called “${slug}”.`;
    routeProblem += " Showing the generic editor instead.";
    select(workflows[0].id);
  }
  renderGallery();
}

function reset() {
  if (current.recipe) {
    recipeViews.delete(current.recipe.id);
    route();
    return;
  }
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
dom.dropUnknown.addEventListener("click", () => {
  current.extra = {};
  refresh();
});
dom.recipeSave.addEventListener("click", saveRecipe);
dom.recipeFile.addEventListener("change", async () => {
  const file = dom.recipeFile.files[0];
  if (!file) return;
  await openRecipe(file);
  dom.recipeFile.value = "";
});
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
byId("jump-editor").addEventListener("click", () => {
  const picker = byId("workflow-select");
  const choice = picker.getClientRects().length ? picker : dom.picker.querySelector("a");
  choice.focus({preventScroll: true});
  dom.playground.scrollIntoView();
});
function focusRecipe() {
  dom.title.focus({preventScroll: true});
  dom.panel.scrollIntoView();
}
dom.galleryList.addEventListener("click", (event) => {
  // Selecting the current recipe again does not fire hashchange.
  if (current?.recipe && event.target.closest("a")?.dataset.id === current.recipe.id &&
      !event.ctrlKey && !event.metaKey && !event.shiftKey) {
    focusRecipe();
  }
});
window.addEventListener("hashchange", () => {
  if (!workflows.length) return;
  route();
  if (current?.recipe) focusRecipe();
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
      if (block.hidden) block.hidden = false;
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
  const loading = loadRecipes();
  if (wantsRecipe()) await loading; // a direct recipe link opens its recipe, not the generic editor first
  dom.state.hidden = true;
  dom.playground.hidden = false;
  byId("jump-editor").hidden = false;
  route();
  if (current.recipe) dom.panel.scrollIntoView();
  loading.then(() => {
    if (wantsRecipe() && !current.recipe) route();
    else renderGallery();
    if (hashText() === current.info.id) dom.playground.scrollIntoView();
  });
  loadSaved().then((value) => { savedValue = value; }, (error) => { savedValue = error; })
    .then(() => renderSaved(current, savedValue))
    .then(refresh);
}

// Keep the workflow or recipe in the URL while moving within its editor.
for (const link of document.querySelectorAll("[data-jump]")) {
  link.addEventListener("click", () => {
    const target = byId(link.dataset.jump);
    target.focus({ preventScroll: true });
    target.scrollIntoView();
  });
}
byId("retry").addEventListener("click", start);
start();
