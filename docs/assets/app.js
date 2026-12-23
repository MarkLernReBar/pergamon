"use strict";

const byId = (id) => document.getElementById(id);
const query = byId("query");
const category = byId("category");
const topicNote = byId("topic-note");
const keyless = byId("keyless");
const mobile = byId("mobile");
const operations = byId("operations");
const list = byId("list");
const modes = byId("modes");
let mode = "CLI";
let providers, source, operation;
const alternatives = new Map();
let selectedAlternative;
let categoryMeta = new Map();
let categoryRows = [];

// Each featured answer has its own publisher records and the matching workflow.
const specimens = byId("specimens");
for (const button of specimens.children) {
  button.addEventListener("click", () => {
    if (button.getAttribute("aria-pressed") === "true") return;
    byId("answer").classList.add("changed");
    for (const choice of specimens.children) {
      const selected = choice === button;
      choice.setAttribute("aria-pressed", String(selected));
      byId(choice.value + "-answer").hidden = !selected;
      byId(choice.value + "-proof").hidden = !selected;
    }
    byId("show-proof").textContent = button.dataset.label;
    byId("example-flow").hash = byId("proof-flow").hash = button.value;
  });
}
specimens.hidden = false;
byId("show-proof").addEventListener("click", () => byId("proof").showModal());
const menu = byId("menu");
const navigation = byId("navigation");
function showMenu(open) {
  menu.setAttribute("aria-expanded", String(open));
  navigation.classList.toggle("open", open);
}
menu.addEventListener("click", () => showMenu(menu.getAttribute("aria-expanded") !== "true"));
document.addEventListener("click", (event) => {
  if (!menu.contains(event.target)) showMenu(false);
});
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && navigation.classList.contains("open")) {
    showMenu(false);
    menu.focus();
  }
});
menu.closest("nav").addEventListener("focusout", (event) => {
  if (!event.currentTarget.contains(event.relatedTarget)) showMenu(false);
});

function matchedRoute() {
  const route = alternatives.get(selectedAlternative);
  return route?.provider === source.id && route.capability === operation.id ? route : null;
}

// Only the selected public operation goes into a shareable URL, never the search text.
function saveSelection() {
  const url = new URL(location.href);
  url.search = new URLSearchParams({ provider: source.id, operation: operation.id, format: mode });
  if (matchedRoute()) url.searchParams.set("alternative", selectedAlternative);
  if (activeTask) url.searchParams.set("task", activeTask.id);
  url.hash = "sources";
  history.replaceState(null, "", url);
}

function shellQuote(value) {
  return "'" + JSON.stringify(value).replaceAll("'", "'\\''") + "'";
}

function formatRequest(call, format = mode) {
  const body = { calls: [call] };
  if (format === "CLI") {
    return {
      text: "uv run --frozen pergamon records " + shellQuote(call),
      hint: "Run in the checkout with uv. Append --preview to validate locally.",
    };
  }
  if (format === "MCP") {
    return {
      text: JSON.stringify(body, null, 2),
      hint: "Pass these arguments to read_records on the Pergamon MCP server.",
    };
  }
  return {
    text:
      "curl -sS http://127.0.0.1:8000/v1/records \\\n  -H 'Content-Type: application/json' \\\n  -d " +
      shellQuote(body),
    hint: "Start the local server with uv run --frozen pergamon serve.",
  };
}

function selectedCall() {
  return { provider: source.id, capability: operation.id, options: matchedRoute()?.example || operation.example };
}

function showRequest() {
  const request = formatRequest(selectedCall());
  byId("request-setup").dataset.connect = mode;
  byId("request-setup").textContent = "Set up " + mode;
  byId("sample").textContent = request.text;
  byId("hint").textContent = request.hint;
  for (const button of modes.children) {
    button.setAttribute("aria-pressed", String(button.textContent === mode));
  }
  document.querySelector('[data-copy="sample"]').textContent = "Copy";
}

function fillFields(target, op, showNone) {
  target.replaceChildren();
  for (const kind of ["required", "optional"]) {
    if (op[kind].length === 0 && !(showNone && kind === "required")) continue;
    const name = document.createElement("dt");
    name.textContent = kind === "required" ? "Required" : "Optional";
    const value = document.createElement("dd");
    value.textContent = op[kind].join(", ") || "None";
    target.append(name, value);
  }
}

// The newest published check for one operation. Absent means nobody has published one.
const checkLabels = {
  passed: "Sample retrieved",
  failed: "Latest check failed",
  blocked: "Check blocked · setup needed",
};
const checkKinds = { publisher: "Publisher API", snapshot: "Independent snapshot", local: "Local check" };
const localReport = /^(?![./])(?:[\w.-]+\/)*[\w.-]+\.jsonl?$/;

function showCheck(id, op) {
  const target = byId(id);
  const check = op.check;
  target.replaceChildren();
  target.dataset.status = check ? check.status : "none";
  if (!check) {
    target.append("No published check");
    return;
  }
  const valid =
    checkLabels[check.status] &&
    checkKinds[check.kind] &&
    /^\d{4}-\d{2}-\d{2}$/.test(check.checked_on) &&
    localReport.test(check.report) &&
    !check.report.includes("..");
  if (!valid) {
    target.dataset.status = "none";
    target.append("Check record unreadable");
    return;
  }
  const strong = document.createElement("strong");
  strong.textContent = checkLabels[check.status];
  const when = document.createElement("time");
  when.dateTime = check.checked_on;
  when.textContent = check.checked_on;
  const report = document.createElement("a");
  report.href = check.report;
  report.textContent = "Report";
  const method = document.createElement("a");
  method.href = docs + "operation-checks.md";
  method.rel = "noreferrer";
  method.textContent = "Method ↗";
  target.append(strong, " · " + checkKinds[check.kind] + " · ", when, " · ", report, " · ", method);
  if (check.status === "passed") target.append(" · One sample cannot establish accuracy or uptime.");
}

function selectOperation(id) {
  operation = source.operations.find((op) => op.id === id) || source.operations[0];
  operations.value = operation.id;
  const route = matchedRoute();
  byId("summary").textContent = route ? route.value + " " + route.missing : operation.summary;
  showCheck("check", operation);
  fillFields(byId("fields"), operation);
  showRequest();
}

function selectProvider(provider, operationId) {
  source = provider;
  mobile.value = source.id;
  const previous = list.querySelector('[aria-pressed="true"]');
  if (previous) {
    previous.tabIndex = -1;
    previous.setAttribute("aria-pressed", "false");
  }
  const current = list.children[mobile.selectedIndex];
  current.tabIndex = 0;
  current.setAttribute("aria-pressed", "true");
  byId("provider").textContent = source.name;
  byId("website").href = source.website;
  byId("access").textContent =
    source.category + " · " + (source.setting ? "Set " + source.setting : "No API key required");
  byId("terms").textContent =
    (source.license || "Check the provider’s terms.") +
    (source.credit ? " · Credit " + source.credit : "");
  const meta = categoryMeta.get(source.category);
  byId("category-guide").hidden = !meta;
  byId("category-guide").open = false;
  byId("category-note").textContent = meta ? meta.description + " " + meta.example_question : "";
  byId("source-terms").open = false;
  operations.replaceChildren(...source.operations.map((op) => new Option(op.id, op.id)));
  selectOperation(operationId);
}

// Index the directory once. Keep short identifiers whole, as in task search.
const operationTerms = new Map();
const providerNames = new Map();
function indexOperations() {
  for (const item of providers) {
    const name = [item.id, item.name, shortNames[item.id]].join(" ");
    providerNames.set(item, tokens(name));
    for (const op of item.operations) {
      const subject = [op.id, op.summary, ...op.required].join(" ");
      const filters = op.optional.join(" ");
      operationTerms.set(op, {
        subject: tokens(subject),
        filters: tokens(filters),
        directory: tokens([name, item.category, subject, filters].join(" ").replaceAll("-", " ")),
      });
    }
  }
}

function filter(initial) {
  const text = query.value.trim().toLowerCase();
  const publisherHit = publisherMatch(text);
  const words = publisherHit ? [] : tokens(text.replaceAll("-", " "));
  const matches = new Map();
  for (const item of activeTask?.sources || providers) {
    if (category.value && item.category !== category.value) continue;
    if (keyless.checked && item.setting) continue;
    if (publisherHit && !publisherHit.sources.includes(item)) continue;
    const accepts = (op) => words.every((word) => contains(operationTerms.get(op).directory, word));
    const match = item.operations.find(accepts);
    if (!match) continue;
    const keep = !initial && item === source && accepts(operation);
    const primary = !text && item === activeTask?.sources[0] && activeTask.operation;
    matches.set(item, keep ? operation.id : primary || match.id);
  }
  const visible = [...matches.keys()];
  const exact = (item) => item.id === text || item.name.toLowerCase() === text ||
    shortNames[item.id]?.toLowerCase() === text;
  const named = text && visible.find(exact);
  if (named) visible.sort((a, b) => Number(b === named) - Number(a === named));
  const count = visible.length;
  const total = visible.reduce((sum, item) => sum + item.operations.length, 0);
  byId("tally").textContent =
    count.toLocaleString("en-US") +
    (count === 1 ? " provider" : " providers") +
    " · " +
    total.toLocaleString("en-US") +
    (total === 1 ? " operation" : " operations");
  byId("empty").hidden = count !== 0;
  byId("results").hidden = count === 0;
  const buttons = document.createDocumentFragment();
  const options = document.createDocumentFragment();
  for (const item of visible) {
    const button = document.createElement("button");
    button.type = "button";
    button.value = item.id;
    button.tabIndex = -1;
    button.append(item.name);
    button.setAttribute("aria-pressed", "false");
    const size = document.createElement("small");
    size.textContent = item.operations.length;
    button.append(size);
    buttons.append(button);
    const option = new Option(item.name, item.id);
    option.dataset.operation = matches.get(item);
    options.append(option);
  }
  list.replaceChildren(buttons);
  mobile.replaceChildren(options);
  if (!count) return;
  const preferred = initial
    ? initial.get("provider") || activeTask?.providers[0] || "crossref"
    : named?.id || source?.id;
  const selected = visible.find((item) => item.id === preferred) || visible[0];
  const op =
    initial?.get("operation") ||
    (initial && !activeTask && selected.id === "crossref" ? "works.get" : matches.get(selected));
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
  const caption = button.textContent;
  let resetCaption;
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
    clearTimeout(resetCaption);
    resetCaption = setTimeout(() => {
      button.textContent = caption;
    }, 2400);
  });
}

const github = "https://github.com/MarkLernReBar/pergamon";
const docs = github + "/blob/main/docs/";
const launch = ["--from", "git+" + github, "pergamon"];
const connection = {
  Claude: {
    command: "/plugin install pergamon --marketplace MarkLernReBar/pergamon",
    text: "Run this in Claude Code, then restart it. The plugin adds the server, 21 guides and a research agent. Try asking who got a new restaurant license in Chicago this month.",
    guide: "../plugins/pergamon/README.md",
  },
  Skills: {
    command: "npx skills add MarkLernReBar/pergamon",
    text: "Use Node.js to choose from 21 skills. Connect the MCP server or run the CLI for live data. Try asking your agent to verify a company’s legal name and registry ID.",
    guide: "skills.md",
  },
  MCP: {
    command: JSON.stringify(
      {
        mcpServers: { pergamon: { command: "uvx", args: [...launch, "mcp", "--compact", "--ask"] } },
      },
      null,
      2,
    ),
    text: "Add this read-only server to your MCP client. Use the ask tool to preview a question, then run it to get cited records. Omit --ask for the five core tools.",
    guide: "mcp.md",
  },
  CLI: {
    command: [
      "uvx",
      ...launch,
      'ask "Which charity holds EIN 13-1684331?"',
    ].join(" "),
    text: "Run this command in a terminal. Each value in the Ford Foundation record points to its source. Add --preview to inspect the plan first.",
    guide: "questions.md",
  },
  HTTP: {
    command: ["uvx", ...launch, "serve", "--ask"].join(" "),
    text: "Run this command in a terminal, then open http://127.0.0.1:8000/ask/ on the same computer. Pick the Chicago example or enter your own question. The API is at /docs.",
    guide: "questions.md",
  },
};

let setupForRequest = false;
function selectClient(client) {
  const entry = setupForRequest && client === "CLI" ? {
    command: [...checkout.slice(0, 2), formatRequest(selectedCall(), "CLI").text + " --preview"].join("\n"),
    text: "Run in a new directory to preview this request locally. Remove --preview to fetch records after checking the source requirements.",
    guide: "reference.md",
  } : connection[client];
  byId("setup").textContent = entry.command;
  byId("instructions").textContent = entry.text;
  byId("guide").href = docs + entry.guide;
  byId("guide").textContent = "Read the " + client + " guide";
  for (const option of byId("clients").children) {
    option.setAttribute("aria-pressed", String(option.textContent === client));
  }
  document.querySelector('[data-copy="setup"]').textContent = "Copy";
}

for (const button of document.querySelectorAll("[data-connect]")) {
  button.addEventListener("click", () => {
    setupForRequest = button.id === "request-setup";
    selectClient(button.dataset.connect || "MCP");
    byId("connect").showModal();
  });
}
for (const button of byId("clients").children) {
  button.addEventListener("click", () => selectClient(button.textContent));
}

// The first example stays readable without JavaScript and mirrors the README.
const checkout = byId("quick").textContent.trim().split("\n");
const examples = [
  {
    title: ["One paper.", "Two indexes."],
    story: byId("story").textContent,
    command: checkout[2],
    record: byId("record").textContent.trim(),
    url: byId("record").href,
    credit: byId("credit").textContent,
    evidence: "quickstart.json",
  },
  {
    title: ["One EIN.", "One foundation."],
    story:
      "Resolve an employer identification number to the registered nonprofit. Follow the link to its tax filings.",
    command: "uv run --frozen pergamon plan EIN:13-1684331 | uv run --frozen pergamon records -",
    record: "Ford Foundation",
    url: "https://projects.propublica.org/nonprofits/organizations/131684331",
    credit: "ProPublica Nonprofit Explorer · EIN 13-1684331",
    evidence: "expanded-workflows.json",
  },
  {
    title: ["From artist", "to artwork."],
    story:
      "Search the Art Institute of Chicago for Monet and follow the first match to the museum’s object record.",
    command:
      "uv run --frozen pergamon research art Monet --provider artic --limit 1 | uv run --frozen pergamon records - --follow detail",
    record: "Water Lilies",
    url: "https://www.artic.edu/artworks/16568",
    credit: "Claude Monet · Art Institute of Chicago",
    evidence: "expanded-workflows.json",
  },
];

const picks = document.querySelectorAll(".picks button");
picks.forEach((button, index) => {
  button.addEventListener("click", () => {
    const entry = examples[index];
    for (const option of picks) option.setAttribute("aria-pressed", String(option === button));
    byId("run").replaceChildren(entry.title[0], document.createElement("br"), entry.title[1]);
    byId("story").textContent = entry.story;
    byId("quick").textContent = [...checkout.slice(0, 2), entry.command].join("\n");
    byId("record").textContent = entry.record;
    byId("record").href = entry.url;
    byId("credit").textContent = entry.credit;
    byId("evidence").href = docs + entry.evidence;
    document.querySelector('[data-copy="quick"]').textContent = "Copy";
  });
});

const taskQuery = byId("find-task");
// Show a mix of tasks on the first page without changing search ranking.
const featured = ["account-research", "filings", "papers", "openings", "spending", "trials", "weather", "repos"];
const perPage = 8;
const moreTopics = byId("more-topics");

function expandTopics(open) {
  moreTopics.setAttribute("aria-expanded", String(open));
  moreTopics.textContent = open ? "Fewer categories" : "All categories";
}
moreTopics.addEventListener("click", () => expandTopics(moreTopics.getAttribute("aria-expanded") !== "true"));

let tasks = [];
let activeTask;
let page = 0;
let matchCount = 0;
let topic = "";

// Use common short names in the task list. The explorer shows full provider names.
const shortNames = {
  allbiz: "AllBiz",
  iapd: "SEC IAPD",
  gleif: "GLEIF",
  "fr-recherche-entreprises": "France",
  "brreg-enhetsregisteret": "Brønnøysund",
  "propublica-nonprofits": "ProPublica",
  ror: "ROR",
  "fdic-banks": "FDIC",
  "cfpb-complaints": "CFPB",
  "treasury-fiscaldata": "US Treasury",
  bls: "BLS",
  ted: "TED",
  "contracts-finder": "Contracts Finder",
  "worldbank-procurement": "World Bank",
  pubmed: "PubMed",
  arxiv: "arXiv",
  greenhouse: "Greenhouse",
  lever: "Lever",
  ashby: "Ashby",
  jobicy: "Jobicy",
  remoteok: "Remote OK",
  frankfurter: "Frankfurter",
  nws: "NWS",
  photon: "Photon",
  openmeteo: "Open-Meteo",
  opentopodata: "Open Topo Data",
  nps: "NPS",
  "noaa-coops": "NOAA",
  "usgs-water": "USGS",
  nagerdate: "Nager.Date",
  usgs: "USGS",
  artic: "Art Institute of Chicago",
  clevelandart: "Cleveland Museum of Art",
  nasaimages: "NASA",
  dictionaryapi: "Dictionary API",
  loc: "Library of Congress",
  npi: "NPI Registry",
  alphafold: "AlphaFold",
  openfda: "openFDA",
  arcgis: "ArcGIS",
  ckan: "CKAN",
  socrata: "Socrata",
  cisa: "CISA",
  firstepss: "FIRST",
  feeds: "RSS & Atom",
  wordpress: "WordPress",
  oai: "OAI-PMH",
  huggingface: "Hugging Face",
};

// Short identifiers like EIN and SEC must match a whole word, not "protein" or "seconds".
function tokens(text) {
  return text.toLowerCase().match(/[\p{L}\p{N}]+(?:-\p{L}[\p{L}\p{N}]*)*/gu) || [];
}

function contains(words, term) {
  return words.some((word) => term === word || (term.length > 3 && word.startsWith(term)));
}

function taskMatch(task, words) {
  if (task.id === "prefix" && words.includes("phone") && !words.some((word) =>
    ["prefix", "prefixes", "area", "cnac", "carrier", "canadian", "exchange"].includes(word)
  )) return;
  // A category names a family of tasks. Matching "contacts" against every
  // business registry would imply they all provide contact details.
  const categoryQuery = taskQuery.value.trim().toLowerCase() === task.category.toLowerCase() ||
    (words.length === 1 && words[0] === task.categoryWords[0]);
  const shared = categoryQuery ? task.withCategory : task.keywords;
  let first;
  for (const item of task.sources) {
    const names = providerNames.get(item);
    const remaining = words.filter((term) => !contains(shared, term) && !contains(names, term));
    const operations = item.operations.filter((op) => {
      if (!remaining.length) return true;
      const {subject, filters} = operationTerms.get(op);
      // Optional filters can narrow a topic, but a ZIP lookup alone isn't a home search.
      const relevant = remaining.length < words.length || remaining.some(term => contains(subject, term));
      return relevant && remaining.every(term => contains(subject, term) || contains(filters, term));
    });
    if (!operations.length) continue;
    const exact = operations.find((op) => op.required.some((key) => words.includes(key)));
    const preferred = item === task.sources[0] && operations.find((op) => op.id === task.operation);
    const hit = { task, item, op: (exact || preferred || operations[0]).id };
    if (
      exact ||
      words.includes(item.id) ||
      (words.length && words.every((term) => contains(names, term)))
    )
      return hit;
    if (!first) first = hit;
  }
  return first;
}

// Full questions often include names, dates and other values that belong in
// the eventual request. Keep literal directory matches first, then use the
// vocabulary of the tasks themselves when no entry contains every word.
const contextWords = new Set(`a about above after again all an and any are as at be been before between
  both by can could did do does during each for from give had has have how i if in is it its latest
  list look me most new now of on or over recent show since so than that the their them these
  this those to under until up was were what when where which who whose why will with within
  would you your check compare current currently data details discover explore find get information
  lookup name near number one open public read record records return search see tell trace using verify
  average based common date dates day days different first last main month months next official
  organization organizations published roughly time times today top total type types usa us week weeks
  year years yet state states country countries monthly item items location locations
  used including region regions review city municipal`.split(/\s+/));

function topicWords(text) {
  const words = text.toLowerCase().normalize("NFKD").replace(/\p{M}/gu, "")
    .replace(/\b(?:new york city|city of new york)\b/g, "nyc")
    .replace(/\b(?:on the air|television|the show|a show)\b/g, "tv")
    .replace(/\brecalled\b/g, "recall")
    .match(/\p{L}+/gu) || [];
  return new Set(words.filter((w) => w.length > 1 && !contextWords.has(w)).map((word) => {
    if (word.length > 4 && word.endsWith("ies")) return word.slice(0, -3) + "y";
    if (word.length > 4 && /(?:sses|shes|ches|xes|zes)$/.test(word)) return word.slice(0, -2);
    if (word.length > 2 && word.endsWith("s") && !/(?:ss|us|is|as|ios|gps|irs)$/.test(word)) {
      return word.slice(0, -1);
    }
    return word;
  }));
}

function indexTopics(groups) {
  const frequency = new Map();
  const entries = groups.map((task) => {
    const title = topicWords(task.title);
    const portal = task.id.startsWith("portals-");
    const subjects = topicWords(portal ? "dataset catalog" : task.subjects || task.title);
    for (const term of subjects) frequency.set(term, (frequency.get(term) || 0) + 1);
    const choices = task.sources.flatMap((item) => {
      const name = topicWords(item.name + " " + (shortNames[item.id] || ""));
      if (portal) {
        for (const term of ["portal", "dataset", "catalog", "service", "government"]) name.delete(term);
      }
      return item.operations.map((op) => ({
        item, op, name, required: topicWords(op.required.join(" ")),
        hasSearch: item.operations.some((other) =>
          other.id.split(".")[0] === op.id.split(".")[0] && /\.(?:search|by_\w+)$/.test(other.id)
        ),
        // Matching an input or operation name is stronger than a word in
        // the output description (e.g. searching by applicant vs reading one).
        keys: topicWords([op.id, ...op.required].join(" ")),
        words: new Set([...name, ...topicWords(op.summary)]),
      }));
    });
    return {task, title, subjects, choices, portal};
  });

  // Count each task once, so a country with many catalogs doesn't outweigh a
  // specialist subject. Rarer terms contribute more than general ones.
  const weight = (word) => Math.log1p(groups.length / (frequency.get(word) || 1));
  return (query) => {
    if (/^\s*(?:please\s+)?(?:write|translate|compose|rewrite|draft|draw|format|shorten|summarize)\b/i.test(query)) return [];
    const terms = Array.from(topicWords(query));
    if (!terms.length) return [];
    // In "papers about inflation", papers are the requested resource.
    const [opening, qualifier] = query.split(/\b(?:on|about|by|for|with|in)\b/i, 2);
    const focus = topicWords(qualifier ? opening : "");
    const score = (words) => terms.reduce((s, term) => s + (words.has(term) ? weight(term) : 0), 0);
    const catalogs = /\b(?:datasets?|portals?|catalogs?|open data|socrata|dataverse|ckan)\b/i.test(query);
    if (catalogs && !terms.includes("dataset")) terms.push("dataset");
    const ranked = [];
    for (const {task, title, subjects, choices, portal} of entries) {
      if (portal && !catalogs) continue;
      // A request for someone's phone or email alone gives no business context.
      if (task.id === "account-research" && !terms.some((word) =>
        ["business", "company", "firm", "directory", "account", "enrichment"].includes(word) ||
        choices.some(({name}) => name.has(word))
      )) continue;
      const subject = score(subjects);
      if (!subject) continue;
      const base = subject + score(title);
      const primary = terms.some((word) => focus.has(word) && title.has(word) && subjects.has(word));
      let best;
      for (const {item, op, name, required, hasSearch, keys, words} of choices) {
        if (portal && !score(name)) continue;
        if (item.id === "wa-bills" && !terms.some((w) => ["wa", "washington", "wsl"].includes(w))) continue;
        // Prefer a way to find the identifier over a detail read that already needs it.
        const preferred = item === task.sources[0] && op.id === task.operation;
        if (!preferred && hasSearch && op.required.length && /\.(?:get|detail)$/.test(op.id) && !score(required)) continue;
        const value = base + 2 * score(keys) + score(words);
        if (!best || value > best.score || (value === best.score && preferred)) {
          best = {task, item, op: op.id, summary: op.summary, score: value, primary};
        }
      }
      if (best) ranked.push(best);
    }
    ranked.sort((a, b) => Number(b.primary) - Number(a.primary) || b.score - a.score);
    const cutoff = Math.max(0, ...ranked.map((row) => row.score)) * 0.30;
    return ranked.filter((row) => row.primary || row.score >= cutoff);
  };
}

let relatedTasks;

function accessLabel(item) {
  if (!item.setting) return "No API key";
  if (item.setting === "PERGAMON_CONTACT_EMAIL") return "Contact email";
  if (item.setting === "PERGAMON_FILINGS_DIR") return "Local import";
  return item.setting.endsWith("_TOKEN") ? "Token required" : "API key required";
}

function taskCard({ task, item, op, summary }) {
  const card = document.createElement("a");
  card.className = "task";
  const url = new URL(location.href);
  url.search = new URLSearchParams({
    task: task.id,
    provider: item.id,
    operation: op,
    format: mode,
  });
  url.hash = "sources";
  card.href = url;
  const icon = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  icon.setAttribute("aria-hidden", "true");
  const symbol = document.createElementNS(icon.namespaceURI, "use");
  const categoryIcon =
    categoryMeta.get(task.category)?.icon || task.category.split(" ")[0].toLowerCase();
  symbol.setAttribute("href", "assets/symbols.svg#" + categoryIcon);
  icon.append(symbol);
  const title = document.createElement("strong");
  title.textContent = task.title;
  const sources = document.createElement("span");
  sources.textContent = shortNames[item.id] || item.name;
  if (task.sources.length > 1) {
    const more = document.createElement("small");
    more.textContent = "+" + (task.sources.length - 1);
    more.title = "Other providers for this task";
    sources.append(more);
  }
  const description = document.createElement("div");
  description.append(title);
  if (summary || taskQuery.value.trim()) {
    const detail = document.createElement("p");
    detail.className = "suggested-operation";
    detail.textContent = summary || item.operations.find((entry) => entry.id === op).summary;
    description.append(detail);
  }
  sources.className = "task-source";
  const access = document.createElement("span");
  access.className = "task-access";
  access.textContent = accessLabel(item);
  const arrow = document.createElementNS(icon.namespaceURI, "svg");
  arrow.setAttribute("class", "icon");
  arrow.setAttribute("aria-hidden", "true");
  const use = document.createElementNS(icon.namespaceURI, "use");
  use.setAttribute("href", "#forward");
  arrow.append(use);
  card.append(icon, description, sources, access, arrow);
  return card;
}

// A pasted publisher link only selects a registered host. Its path, query and text are never kept.
const hostText = /^(?:https?:\/\/)?((?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,})(?:[/?#]\S*)?$/i;
const withScheme = /^[a-z][a-z0-9+.-]*:\/\//i;
const hosts = new Map();
const publisher = { host: "", sources: [], source: null, operation: null };

function bareHost(host) {
  return host.toLowerCase().replace(/^www\./, "");
}

function indexHosts() {
  for (const item of providers) {
    for (const name of [new URL(item.website).hostname, ...(item.discovery_hosts || [])]) {
      const host = bareHost(name);
      const sources = hosts.get(host) || [];
      if (item.id === host.split(".")[0]) sources.unshift(item);
      else sources.push(item);
      hosts.set(host, sources);
    }
  }
}

// Returns null for ordinary task text. A link with a scheme that names no registered host is a miss.
function publisherMatch(text) {
  const value = text.trim();
  const found = value.match(hostText);
  const sources = found && hosts.get(bareHost(found[1]));
  if (sources) return { host: bareHost(found[1]), sources };
  return withScheme.test(value) ? { host: "", sources: [] } : null;
}

function publisherRequest() {
  const { source: item, operation: op } = publisher;
  const request = formatRequest({ provider: item.id, capability: op.id, options: op.example });
  byId("publisher-sample").textContent = request.text;
  byId("publisher-hint").textContent = request.hint;
  for (const button of byId("publisher-modes").children) {
    button.setAttribute("aria-pressed", String(button.textContent === mode));
  }
  document.querySelector('[data-copy="publisher-sample"]').textContent = "Copy";
  const url = new URL(location.href);
  url.search = new URLSearchParams({ provider: item.id, operation: op.id, format: mode });
  url.hash = "sources";
  byId("publisher-open").href = url;
}

function publisherOperation(id) {
  const { source: item } = publisher;
  publisher.operation = item.operations.find((op) => op.id === id) || item.operations[0];
  byId("publisher-ops").value = publisher.operation.id;
  byId("publisher-summary").textContent = publisher.operation.summary;
  showCheck("publisher-check", publisher.operation);
  fillFields(byId("publisher-fields"), publisher.operation, true);
  publisherRequest();
}

function publisherSource(item) {
  publisher.source = item;
  for (const button of byId("publisher-sources").children) {
    button.setAttribute("aria-pressed", String(button.value === item.id));
  }
  byId("publisher-name").textContent = item.name;
  byId("publisher-site").href = item.website;
  byId("publisher-access").textContent =
    item.category + " · " + (item.setting ? "Set " + item.setting : "No API key required");
  byId("publisher-terms").textContent =
    (item.license || "Check the provider’s terms.") + (item.credit ? " · Credit " + item.credit : "");
  byId("publisher-ops").replaceChildren(...item.operations.map((op) => new Option(op.id, op.id)));
  publisherOperation(item.operations[0].id);
}

function showPublisher(match) {
  const found = !!match?.sources.length;
  byId("publisher").hidden = !found;
  byId("topics").hidden = byId("cards").hidden = document.querySelector(".pager").hidden = !!match;
  document.querySelector(".topic-bar").hidden = !!match;
  byId("empty-advice").hidden = !!match;
  byId("reset-topic").hidden = true;
  byId("browse").textContent = match ? "Publisher lookup" : taskQuery.value.trim() ? "Matching tasks" : "Explore by task";
  byId("task-empty-title").textContent = match ? "No registered publisher" : "No tasks found";
  byId("task-empty-note").hidden = !match;
  if (!found) {
    publisher.host = "";
    return;
  }
  if (publisher.host === match.host) return;
  publisher.host = match.host;
  publisher.sources = match.sources;
  byId("publisher-note").textContent = match.sources.length > 1
    ? "Choose a source on " + match.host
    : "Matched " + match.host;
  const group = byId("publisher-sources");
  group.hidden = match.sources.length < 2;
  group.replaceChildren(
    ...match.sources.map((item) => {
      const button = document.createElement("button");
      button.type = "button";
      button.value = item.id;
      button.textContent = shortNames[item.id] || item.name;
      button.addEventListener("click", () => publisherSource(item));
      return button;
    }),
  );
  publisherSource(match.sources[0]);
}

const filler = new Set("a an the for and find get in on show me look up to is of".split(" "));

function renderTasks() {
  const example = window.fieldwork?.search(taskQuery.value, byId("tasks").hidden);
  const match = publisherMatch(taskQuery.value);
  showPublisher(match);
  const selectedMeta = topic ? categoryMeta.get(topic) : null;
  if (topicNote) {
    topicNote.hidden = !selectedMeta || !!match;
    topicNote.textContent = selectedMeta
      ? selectedMeta.description + " Example: " + selectedMeta.example_question
      : "";
  }
  byId("related-note").hidden = true;
  if (match) {
    byId("task-empty").hidden = !!match.sources.length;
    return;
  }
  const words = example ? [] : tokens(taskQuery.value.replace(/\bphone numbers?\b/gi, "phone"));
  if (example) byId("browse").textContent = "Explore other tasks";
  const terms = words.filter((word) => !filler.has(word));
  const queryTerms = terms.length ? terms : words;
  let matches = tasks.map((task) => taskMatch(task, queryTerms)).filter(Boolean);
  // A request for a bank should put a banking task ahead of World Bank procurement.
  const titleHits = ({ task }) =>
    queryTerms.filter((word) => contains(task.titleWords, word)).length;
  if (queryTerms.length) {
    matches.sort((a, b) => titleHits(b) - titleHits(a));
  } else if (!topic) {
    const order = ({task}) => {
      const rank = featured.indexOf(task.id);
      return rank < 0 ? featured.length : rank;
    };
    matches.sort((a, b) => order(a) - order(b));
  }
  if (!matches.length && queryTerms.length && !hostText.test(taskQuery.value.trim())) {
    relatedTasks ??= indexTopics(tasks);
    matches = relatedTasks(taskQuery.value);
  }
  // Different tasks can lead to the same operation. Keep the best match in each view.
  const views = new Map();
  for (const button of byId("topics").children) views.set(button.value, new Map());
  for (const hit of matches) {
    const key = queryTerms.length ? hit.item.id + ":" + hit.op : hit.task.id;
    for (const category of ["", hit.task.category]) {
      const view = views.get(category);
      if (!view.has(key)) view.set(key, hit);
    }
  }
  for (const button of byId("topics").children) {
    button.setAttribute("aria-pressed", String(button.value === topic));
    const count = views.get(button.value).size;
    button.querySelector("span").textContent = count;
    button.disabled = !count && button.value !== topic && button.value !== "";
  }
  byId("topics").classList.toggle("filtered", !!queryTerms.length);
  const filtered = [...views.get(topic).values()];
  matchCount = filtered.length;
  const outside = topic && !matchCount && matches.length;
  byId("reset-topic").hidden = !outside;
  byId("empty-advice").textContent = outside
    ? "This search has matches in other categories."
    : "Try a provider like PubMed or a topic like company filings.";
  const start = page * perPage;
  const row = filtered.slice(start, start + perPage);
  byId("related-note").hidden = !row[0]?.summary;
  byId("cards").replaceChildren(...row.map(taskCard));
  byId("task-empty").hidden = !!row.length;
  const range = filtered.length > perPage ? (start + 1) + "–" + (start + row.length) + " of " : "";
  byId("range").textContent = range + filtered.length + (filtered.length === 1 ? " task" : " tasks");
  byId("previous").disabled = page === 0;
  byId("next").disabled = start + perPage >= filtered.length;
  byId("previous").hidden = byId("next").hidden = filtered.length <= perPage;
}

function firstPage() {
  page = 0;
  renderTasks();
}

function mountTasks(groups) {
  const index = new Map(providers.map((item) => [item.id, item]));
  tasks = groups.map((group) => {
    const sources = group.providers.map((id) => index.get(id));
    const category = sources[0].category;
    const titleWords = tokens(group.title);
    const keywords = [...titleWords, ...tokens(group.terms || "")];
    const categoryWords = tokens(category);
    return { ...group, sources, category, titleWords, keywords, categoryWords,
      withCategory: [...keywords, ...categoryWords] };
  });
  const categories = [...new Set(tasks.map((task) => task.category))];
  const ordered = [
    ...categoryRows.map((row) => row.name).filter((name) => categories.includes(name)),
    ...categories.filter((name) => !categoryMeta.has(name)).sort(),
  ];
  const primary = ["Business & contacts", "Finance & markets", "Research & academia", "Government & law", "Jobs & careers"];
  const first = primary.filter((name) => ordered.includes(name));
  for (const name of ["", ...first, ...ordered.filter((name) => !first.includes(name))]) {
    const button = document.createElement("button");
    button.value = name;
    button.append(name || "All tasks", document.createElement("span"));
    const meta = categoryMeta.get(name);
    if (meta) button.title = meta.description;
    button.addEventListener("click", () => {
      topic = name;
      expandTopics(false);
      firstPage();
      byId("topics").scrollTop = 0;
      if (byId("browse").getBoundingClientRect().top < 0) byId("tasks").scrollIntoView();
    });
    byId("topics").append(button);
  }
  byId("publisher-ops").addEventListener("change", () => publisherOperation(byId("publisher-ops").value));
  function browseTasks() {
    if (byId("tasks").hidden) {
      history.pushState(null, "", location.pathname + "#tasks");
      setDirectory(false);
    }
  }
  taskQuery.addEventListener("input", () => {
    browseTasks();
    firstPage();
  });
  taskQuery.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.isComposing) {
      event.preventDefault();
      byId("task-search").requestSubmit();
    }
  });
  function showMatches() {
    browseTasks();
    expandTopics(false);
    byId("browse").focus({ preventScroll: true });
    byId("tasks").scrollIntoView();
  }
  byId("task-search").addEventListener("submit", (event) => {
    event.preventDefault();
    if (window.fieldwork?.openQuestion(taskQuery.value)) return;
    const cards = byId("cards");
    if (publisher.host && publisher.sources.length === 1) {
      byId("publisher-open").click();
    } else if (!cards.hidden && matchCount === 1 && taskQuery.value.trim() && byId("related-note").hidden) {
      cards.firstElementChild.click();
    } else {
      showMatches();
    }
  });
  for (const button of byId("suggestions").children) {
    button.addEventListener("click", () => {
      taskQuery.value = button.textContent;
      topic = "";
      firstPage();
      showMatches();
    });
  }
  byId("reset-topic").addEventListener("click", () => {
    topic = "";
    firstPage();
    showMatches();
  });
  byId("clear-task").addEventListener("click", () => {
    taskQuery.value = topic = "";
    firstPage();
    taskQuery.focus();
  });
  for (const [id, delta] of [
    ["previous", -1],
    ["next", 1],
  ]) {
    byId(id).addEventListener("click", () => {
      page += delta;
      renderTasks();
      byId("browse").focus({ preventScroll: true });
      if (byId("cards").getBoundingClientRect().top < 0) byId("tasks").scrollIntoView();
    });
  }
  firstPage();
  byId("tasks-fallback").hidden = true;
}

function setDirectory(showSources) {
  window.fieldwork?.search(taskQuery.value, showSources);
  byId("tasks").hidden = showSources;
  byId("sources").hidden = !showSources;
}

function readSelection() {
  setDirectory(location.hash === "#sources");
  const params = new URLSearchParams(location.search);
  selectedAlternative = params.get("alternative");
  byId("service").value = selectedAlternative || "";
  showComparison();
  mode = ["CLI", "MCP", "HTTP"].includes(params.get("format")) ? params.get("format") : "CLI";
  if (publisher.host) publisherRequest();
  activeTask = tasks.find((task) => task.id === params.get("task"));
  byId("heading").textContent = activeTask?.title || "Source explorer";
  byId("scope").hidden = !activeTask;
  category.hidden = !!activeTask;
  byId("explorer").classList.toggle("single", activeTask?.sources.length === 1);
  query.value = category.value = "";
  keyless.checked = false;
  filter(params);
}

function openSources(url) {
  history.pushState(null, "", url);
  readSelection();
  byId("heading").focus({ preventScroll: true });
  byId("sources").scrollIntoView();
}

function showComparison() {
  const select = byId("service");
  const route = alternatives.get(select.value);
  byId("comparison").hidden = !route;
  if (!route) return;
  const source = providers.find((p) => p.id === route.provider);
  const fit = route.fit === "partial" ? "Partial match" : "Related data";
  byId("match").textContent = source.name + " · " + fit;
  byId("use-case").textContent = route.value;
  byId("limits").textContent = route.missing;
  const url = new URL(location.href);
  url.search = new URLSearchParams({
    provider: route.provider, operation: route.capability, alternative: select.value, format: mode,
  });
  url.hash = "sources";
  byId("try-match").href = url;
}

async function loadAlternatives() {
  const response = await fetch("assets/alternatives.json");
  if (!response.ok) throw new Error("Alternatives unavailable");
  const rows = [];
  for (const route of await response.json()) {
    route.slugs.forEach((slug, i) => {
      alternatives.set(slug, route);
      rows.push(new Option(route.names[i], slug));
    });
  }
  const select = byId("service");
  select.append(...rows.sort((a, b) => a.text.localeCompare(b.text)));
  select.addEventListener("change", showComparison);
  byId("try-match").addEventListener("click", (event) => {
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    const url = new URL(event.currentTarget.href);
    url.searchParams.set("format", mode);
    openSources(url);
  });
  byId("alternatives").hidden = !providers;
}

async function loadStudy() {
  const response = await fetch("benchmarks/0.4/chicago-sample.json");
  if (!response.ok) throw new Error("Recorded example unavailable");
  const data = await response.json();
  const { reference, employers_checked: checked, federal_checked: federal, sources } = data;
  const date = (iso) => new Date(iso.slice(0, 10) + "T00:00:00Z").toLocaleDateString("en-GB", {
    day: "numeric", month: "short", year: "numeric", timeZone: "UTC",
  });
  const tag = (name, text) => {
    const element = document.createElement(name);
    element.textContent = text;
    return element;
  };
  const link = (label, url) => {
    const anchor = tag("a", label + " ↗");
    if (new URL(url).protocol !== "https:") throw new Error("Invalid evidence URL");
    anchor.href = url;
    anchor.rel = "noreferrer";
    return anchor;
  };
  const roleKeys = (fields) => Object.keys(fields).filter((key) => /^hiring(_[0-9]+)?$/.test(key));
  const evidence = (item) => {
    const fields = item.fields;
    const value = (key) => fields[key]?.value;
    const cite = sources[fields[item.kind].source];
    const source = cite.source_urls[0];
    const details = document.createElement("details");
    const summary = document.createElement("summary");
    const name = value("legal_name");
    summary.append(tag("strong", name));
    let line;
    if (item.kind === "hiring") {
      const roles = roleKeys(fields);
      line = roles.map(value).join(" · ");
    } else if (item.kind === "hiring_notice") {
      line = value("hiring_notice");
    } else {
      const authority = value("federal_awarding_agency") || "City of Chicago";
      const when = date(value("federal_award_start") || value("approval_date"));
      line = [authority, value("government_contract"), when].join(" · ");
    }
    summary.append(tag("span", line));
    const stamp = "Retrieved " + date(cite.fetched_at) + " · " + cite.attribution;
    const reason = item.match_basis.replace("; ", ". ").replace(/(^|\. )[a-z]/g, (ch) => ch.toUpperCase());
    const links = document.createElement("div");
    const license = sources[fields.license_id.source];
    links.append(link("License " + value("license_id"), license.source_urls[0]));
    links.append(link(value("government_contract") ? "Award" : "Employer", value("federal_award_url") || source));
    if (value("employer_office_url")) links.append(link("Office", value("employer_office_url")));
    details.append(summary, tag("p", reason), tag("small", stamp), links);
    return details;
  };
  byId("question").textContent = data.question;
  byId("case-total").textContent = reference.operators + " licensed operators";
  byId("as-of").textContent = date(sources[0].fetched_at);
  byId("case-scope").textContent = "Recorded run · Partial evidence. The sample covers city licenses "
    + "for commercial HVAC at Chicago addresses. It excludes locations outside the city.";
  const sections = [
    ["hiring", "Roles", reference.asserted.hiring + " employers listed roles without dates. " +
      (reference.operators - checked) + " employers were unchecked. A listing cannot confirm a hire."],
    ["government_contract", "Awards", "Checked City vendors for all " + reference.operators +
      " operators and federal awards for " + federal + ". Awards may be historical. " +
      reference.unresolved.government_contract + " remain unresolved."],
    ["hiring_notice", "Notice", "An undated employer statement. Accepting résumés for future positions does not establish an opening."],
  ];
  const signals = byId("signals");
  for (const [field, label, note] of sections) {
    const rows = data.examples.filter((item) => item.kind === field);
    const count = field === "hiring"
      ? rows.flatMap(({ fields }) => roleKeys(fields)).length
      : rows.length;
    const button = tag("button", label + " · " + count);
    button.type = "button";
    button.addEventListener("click", () => {
      for (const tab of signals.children) tab.setAttribute("aria-pressed", String(tab === button));
      byId("findings").replaceChildren(...rows.map(evidence));
      byId("uncertainty").textContent = note;
    });
    signals.append(button);
  }
  signals.firstElementChild.click();
  byId("case-panel").hidden = false;
  byId("case-fallback").hidden = true;
}

async function load() {
  byId("search-state").hidden = false;
  setDirectory(location.hash === "#sources");
  const [catalog, groups, categories] = await Promise.allSettled(
    ["providers", "tasks", "categories"].map(async (name) => {
      const response = await fetch("assets/" + name + ".json");
      if (!response.ok) throw new Error(name + " directory unavailable");
      return response.json();
    }),
  );
  if (catalog.status === "rejected") throw catalog.reason;
  providers = catalog.value;
  if (categories.status === "fulfilled") {
    categoryRows = categories.value;
    categoryMeta = new Map(categoryRows.map((row) => [row.name, row]));
  } else {
    console.error(categories.reason);
  }
  indexHosts();
  indexOperations();
  if (!categoryRows.length) {
    categoryRows = [...new Set(providers.map((item) => item.category))]
      .sort()
      .map((name) => ({ name, provider_count: 0, icon: name.split(" ")[0].toLowerCase() }));
  }
  for (const row of categoryRows) {
    const label = row.provider_count ? row.name + " (" + row.provider_count + ")" : row.name;
    category.add(new Option(label, row.name));
  }
  try {
    if (groups.status === "rejected") throw groups.reason;
    mountTasks(groups.value);
  } catch (error) {
    byId("search-state").textContent = "Task search unavailable. Browse providers below.";
    byId("tasks-fallback").prepend("Task list unavailable. ");
    console.error(error);
  }
  // An alternative link needs its own example inputs before the first render.
  if (new URLSearchParams(location.search).has("alternative")) await services;
  byId("explorer").hidden = false;
  if (alternatives.size) byId("alternatives").hidden = false;
  readSelection();
  byId("cards").addEventListener("click", (event) => {
    const card = event.target.closest("a");
    if (!card || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    const url = new URL(card.href);
    url.searchParams.set("format", mode);
    openSources(url);
  });
  for (const link of document.querySelectorAll("[data-all]")) {
    link.addEventListener("click", (event) => {
      if (link.href && (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey)) return;
      event.preventDefault();
      const params = new URLSearchParams({format: mode});
      if (link.closest("#scope") && source) {
        params.set("provider", source.id);
        params.set("operation", operation.id);
      }
      openSources("?" + params + "#sources");
    });
  }
  if (byId("tasks-fallback").hidden) {
    taskQuery.disabled = false;
    byId("task-search").querySelector("button").disabled = false;
    byId("search-state").hidden = true;
    byId("suggestions").hidden = false;
  }
  window.addEventListener("popstate", () => {
    if (location.hash === "#sources") readSelection();
    else setDirectory(false);
  });
  for (const back of document.querySelectorAll('a[href="#tasks"]')) {
    back.addEventListener("click", (event) => {
      if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      if (location.hash !== "#tasks") history.pushState(null, "", location.pathname + "#tasks");
      setDirectory(false);
      byId("browse").focus({ preventScroll: true });
      byId("tasks").scrollIntoView();
    });
  }
  byId("fallback").hidden = true;
  // Wait only for content above the requested anchor, never for unrelated
  // sections before enabling the directory.
  const fragment = location.hash;
  if (["#sources", "#start", "#tasks", "#alternatives", "#study", "#watchlist"].includes(fragment)) {
    const dependencies = [];
    if (["#alternatives", "#study", "#start"].includes(fragment)) dependencies.push(services);
    if (["#study", "#start"].includes(fragment)) dependencies.push(study);
    Promise.all(dependencies).then(() => {
      if (location.hash === fragment) byId(fragment.slice(1)).scrollIntoView();
    });
  }
  query.addEventListener("input", () => filter());
  category.addEventListener("change", () => filter());
  keyless.addEventListener("change", () => filter());
  function chooseProvider(id) {
    mobile.value = id;
    const item = providers.find((provider) => provider.id === id);
    selectProvider(item, mobile.selectedOptions[0].dataset.operation);
    saveSelection();
  }
  mobile.addEventListener("change", () => chooseProvider(mobile.value));
  list.addEventListener("click", (event) => {
    const button = event.target.closest("button");
    if (button) chooseProvider(button.value);
  });
  // Tab crosses the directory in one step. Arrow keys browse the current results.
  list.addEventListener("keydown", (event) => {
    if (event.altKey || event.ctrlKey || event.metaKey) return;
    const current = event.target;
    const next = {
      ArrowUp: current.previousElementSibling,
      ArrowDown: current.nextElementSibling,
      Home: list.firstElementChild,
      End: list.lastElementChild,
    }[event.key];
    if (!next || next === current) return;
    event.preventDefault();
    chooseProvider(next.value);
    next.focus();
  });
  operations.addEventListener("change", () => {
    selectOperation(operations.value);
    saveSelection();
  });
  for (const group of [modes, byId("publisher-modes")]) {
    for (const button of group.children) {
      button.addEventListener("click", () => {
        mode = button.textContent;
        showRequest();
        if (publisher.host) publisherRequest();
        // The publisher preview shares via its Open link. Keep discovery off the page URL.
        if (group === modes) saveSelection();
      });
    }
  }
  byId("publisher-open").addEventListener("click", (event) => {
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    openSources(new URL(event.currentTarget.href));
  });
  byId("reset").addEventListener("click", reset);
}

const services = loadAlternatives().catch((error) => {
  byId("alternatives").hidden = false;
  byId("service").disabled = true;
  byId("alternatives").prepend("Free alternative examples could not load. ");
  console.error(error);
});
const study = loadStudy().catch((error) => console.error(error));
load().catch((error) => {
  byId("sources").hidden = false;
  byId("explorer").hidden = true;
  byId("fallback").hidden = false;
  byId("search-state").textContent = "Search unavailable. See the directory link below.";
  byId("alternatives").hidden = true;
  byId("tally").textContent = "Source index could not load.";
  console.error(error);
});
