"use strict";

const byId = (id) => document.getElementById(id);
const query = byId("query");
const category = byId("category");
const keyless = byId("keyless");
const mobile = byId("mobile");
const operations = byId("operations");
const list = byId("list");
const modes = byId("modes");
const params = new URLSearchParams(location.search);
let mode = ["CLI", "MCP", "HTTP"].includes(params.get("format")) ? params.get("format") : "CLI";
let providers, source, operation;

// Only the selected public operation goes into a shareable URL, never the search text.
function saveSelection() {
  const url = new URL(location.href);
  url.search = new URLSearchParams({ provider: source.id, operation: operation.id, format: mode });
  url.hash = "sources";
  history.replaceState(null, "", url);
}

function shellQuote(value) {
  return "'" + JSON.stringify(value).replaceAll("'", "'\\''") + "'";
}

function showRequest() {
  const call = { provider: source.id, capability: operation.id, options: operation.example };
  const body = { calls: [call] };
  const sample = byId("sample");
  const hint = byId("hint");
  if (mode === "CLI") {
    sample.textContent = "uv run --frozen pergamon records " + shellQuote(call);
    hint.textContent = "Run in the checkout with uv. Append --preview to validate locally.";
  } else if (mode === "MCP") {
    sample.textContent = JSON.stringify(body, null, 2);
    hint.textContent = "Pass these arguments to read_records on the Pergamon MCP server.";
  } else {
    sample.textContent =
      "curl -sS http://127.0.0.1:8000/v1/records \\\n  -H 'Content-Type: application/json' \\\n  -d " +
      shellQuote(body);
    hint.textContent = "Start the local server with uv run --frozen pergamon serve.";
  }
  for (const button of modes.children) {
    button.setAttribute("aria-pressed", String(button.textContent === mode));
  }
  document.querySelector('[data-copy="sample"]').textContent = "Copy";
}

function selectOperation(id) {
  operation = source.operations.find((op) => op.id === id) || source.operations[0];
  operations.value = operation.id;
  byId("summary").textContent = operation.summary;
  const fields = byId("fields");
  fields.replaceChildren();
  for (const kind of ["required", "optional"]) {
    if (operation[kind].length === 0) continue;
    const name = document.createElement("dt");
    name.textContent = kind === "required" ? "Required" : "Optional";
    const value = document.createElement("dd");
    value.textContent = operation[kind].join(", ");
    fields.append(name, value);
  }
  showRequest();
}

function selectProvider(provider, operationId) {
  source = provider;
  mobile.value = source.id;
  for (const button of list.children) {
    button.setAttribute("aria-pressed", String(button.value === source.id));
  }
  byId("provider").textContent = source.name;
  byId("website").href = source.website;
  byId("access").textContent =
    source.category + " · " + (source.setting ? "Set " + source.setting : "No API key required");
  byId("terms").textContent =
    (source.license || "Check the provider’s terms.") +
    (source.credit ? " · Credit " + source.credit : "");
  document.querySelector("#detail details").open = false;
  operations.replaceChildren(...source.operations.map((op) => new Option(op.id, op.id)));
  selectOperation(operationId);
}

function filter(initial = false) {
  const words = query.value.toLowerCase().trim().split(/\s+/);
  const matches = new Map();
  for (const item of providers) {
    if (category.value && item.category !== category.value) continue;
    if (keyless.checked && item.setting) continue;
    const match = item.operations.find((op) => {
      const text = [
        item.id,
        item.name,
        item.category,
        op.id,
        op.summary,
        ...op.required,
        ...op.optional,
      ]
        .join(" ")
        .toLowerCase();
      return words.every((word) => text.includes(word));
    });
    if (match) matches.set(item, match.id);
  }
  const visible = [...matches.keys()];
  const count = visible.length;
  const total = visible.reduce((sum, item) => sum + item.operations.length, 0);
  byId("tally").textContent =
    count +
    (count === 1 ? " provider" : " providers") +
    " · " +
    total +
    (total === 1 ? " operation" : " operations");
  byId("empty").hidden = count !== 0;
  byId("results").hidden = count === 0;
  list.replaceChildren();
  mobile.replaceChildren();
  if (!count) return;
  for (const item of visible) {
    const button = document.createElement("button");
    button.type = "button";
    button.value = item.id;
    button.append(item.name);
    const size = document.createElement("small");
    size.textContent = item.operations.length;
    button.append(size);
    button.addEventListener("click", () => {
      selectProvider(item, matches.get(item));
      saveSelection();
    });
    list.append(button);
    const option = new Option(item.name, item.id);
    option.dataset.operation = matches.get(item);
    mobile.add(option);
  }
  const preferred = initial ? params.get("provider") || "crossref" : source?.id;
  const selected = visible.find((item) => item.id === preferred) || visible[0];
  const op = initial ? params.get("operation") || "works.get" : matches.get(selected);
  selectProvider(selected, op);
  list.scrollTop = Math.max(
    0,
    list.querySelector('[aria-pressed="true"]').offsetTop - list.offsetTop,
  );
  if (!initial) saveSelection();
}

function reset() {
  query.value = "";
  category.value = "";
  keyless.checked = false;
  filter();
  query.focus();
}

for (const button of document.querySelectorAll("[data-copy]")) {
  button.addEventListener("click", async () => {
    const block = byId(button.dataset.copy);
    try {
      await navigator.clipboard.writeText(block.textContent);
      button.textContent = "Copied";
    } catch {
      const range = document.createRange();
      range.selectNodeContents(block);
      getSelection().removeAllRanges();
      getSelection().addRange(range);
      button.textContent = "Selected · copy manually";
    }
    setTimeout(() => {
      button.textContent = "Copy";
    }, 2400);
  });
}

async function load() {
  const response = await fetch("assets/providers.json");
  if (!response.ok) throw new Error("Source index unavailable");
  providers = await response.json();
  for (const name of [...new Set(providers.map((item) => item.category))].sort()) {
    category.add(new Option(name, name));
  }
  byId("explorer").hidden = false;
  filter(true);
  byId("fallback").hidden = true;
  // The initial fragment scroll can happen before the directory expands above it.
  if (location.hash === "#start") byId("start").scrollIntoView();
  query.addEventListener("input", () => filter());
  category.addEventListener("change", () => filter());
  keyless.addEventListener("change", () => filter());
  mobile.addEventListener("change", () => {
    const item = providers.find((provider) => provider.id === mobile.value);
    selectProvider(item, mobile.selectedOptions[0].dataset.operation);
    saveSelection();
  });
  operations.addEventListener("change", () => {
    selectOperation(operations.value);
    saveSelection();
  });
  for (const button of modes.children) {
    button.addEventListener("click", () => {
      mode = button.textContent;
      showRequest();
      saveSelection();
    });
  }
  byId("reset").addEventListener("click", reset);
}

load().catch((error) => {
  byId("explorer").hidden = true;
  byId("fallback").hidden = false;
  byId("tally").textContent = "Source index could not load.";
  console.error(error);
});
