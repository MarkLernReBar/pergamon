"use strict";

const byId = (id) => document.getElementById(id);
const search = byId("search");
const domain = byId("domain");
const outcome = byId("outcome");
const count = byId("total");
const earlier = location.hash.startsWith("#holdout-") ||
  (!location.hash.startsWith("#transfer-") && new URLSearchParams(location.search).get("release") === "0.6");
const panel = earlier ? "holdout" : "transfer";
const release = earlier ? "0.6" : "0.9";
const base = "benchmarks/" + release + "/";

function element(tag, value, kind) {
  const item = document.createElement(tag);
  if (value !== undefined) item.textContent = value;
  if (kind) item.className = kind;
  return item;
}

async function load(name) {
  const response = await fetch(base + name + ".json");
  if (!response.ok) throw new Error("Cannot load " + name);
  return response.json();
}

function score(label, measure, research, controls) {
  const section = element("section");
  const track = element("div", undefined, "track");
  track.setAttribute("aria-hidden", "true");
  const bar = element("span");
  bar.style.width = (100 * research.passed / research.total) + "%";
  track.append(bar);
  section.append(
    element("h2", label),
    element("strong", research.passed + " / " + research.total),
    element("p", measure),
    track,
    element("p", controls.passed + " of " + controls.total + " controls handled correctly")
  );
  return section;
}

function indicator(label, result) {
  const pass = !result.issues.length;
  return element("span", label + (pass ? " passed" : " missed"), "outcome " + (pass ? "direct" : "gap"));
}

function statusText(item) {
  if (item.domain === "control") {
    return "Question mode returned " + item.status + ".";
  }
  if (!item.issues.length) return "Question mode found the requested facts.";
  if (item.status === "complete") return "Question mode returned a record that failed the field checks.";
  if (item.status === "clarify") return "Question mode asked for clarification.";
  if (item.status === "partial") return "Question mode returned partial evidence.";
  if (item.status === "empty") return "Question mode found no matching records.";
  return "Question mode could not provide the requested evidence.";
}

function showEvidence(section, agent, item) {
  const control = item.domain === "control";
  section.append(element("p", statusText(item)));
  if (control) {
    const expected = item.issues.find((issue) => issue.startsWith("expected-"))?.slice(9) || item.status;
    section.append(
      element("p", "Expected decision — " + (expected === "clarify" ? "Ask for a missing detail." : "Explain the task is unsupported.")),
      element("p", "The agent chose " + agent.outcome + ". Agent reads attempted — " + agent.reads + "."),
      element("p", "Publisher attempts blocked — " + agent.publisher_attempts +
        " in the agent trial, " + item.hosts.length + " in question mode.", "receipt")
    );
    return;
  }
  if (!agent.selected) {
    section.append(element("p", "No record selected. The agent made " +
      agent.reads + (agent.reads === 1 ? " read." : " reads.")));
    return;
  }
  section.append(element("p", "Agent selection · " + agent.selected));
  const values = element("dl");
  for (const [path, value] of Object.entries(agent.fields)) {
    const excerpt = agent.excerpts?.includes(path);
    values.append(
      element("dt", path + (excerpt ? " (excerpt)" : "")),
      element("dd", typeof value === "string" ? value : JSON.stringify(value))
    );
  }
  section.append(values);
  const sources = element("div", undefined, "sources");
  for (const [i, source] of agent.source_urls.entries()) {
    const url = new URL(source);
    if (url.protocol !== "https:" || url.username || url.password) throw new Error("Invalid source");
    const link = element("a", (i + 1) + ". " + url.hostname + " ↗");
    link.href = url.href;
    link.rel = "noreferrer";
    sources.append(link);
  }
  const options = JSON.stringify(agent.call).replaceAll("'", "'\\''");
  section.append(
    sources,
    element("p", "Read " + agent.fetched_at.slice(0, 10) + " · " + agent.attribution + " · " + agent.license, "receipt"),
    element("p", "Repeat the selected call in an installed copy. The agent used " +
      agent.reads + (agent.reads === 1 ? " read." : " reads.") + " Publisher data can change."),
    element("pre", "pergamon records '" + options + "' --limit 20")
  );
}

function entry(agent, item, label) {
  const details = element("details");
  details.id = agent.id;
  const header = element("summary");
  const prompt = element("span", undefined, "prompt");
  prompt.append(element("small", label), document.createTextNode(agent.question));
  header.append(prompt, indicator("Agent", agent), indicator("Question mode", item));
  const evidence = element("div", undefined, "evidence");
  showEvidence(evidence, agent, item);
  const anchor = element("a", "Link to this question");
  anchor.href = "#" + agent.id;
  const permalink = element("p");
  permalink.append(anchor);
  evidence.append(permalink);
  details.append(header, evidence);
  return details;
}

async function start() {
  byId(panel).setAttribute("aria-current", "page");
  byId("method-link").href = "https://github.com/MarkLernReBar/pergamon/blob/main/docs/" + base + "README.md";
  byId("agent-link").href = base + "agent-records.json";
  byId("question-link").href = base + panel + "-first.json";
  const [assisted, first] = await Promise.all([load("agent-records"), load(panel + "-first")]);
  if (assisted.suite_sha256 !== first.suite_sha256 || !first.results.length ||
      assisted.results.length !== first.results.length) throw new Error("Different question sets");
  const domains = new Map();
  const cases = first.results.map((item, index) => {
    const agent = assisted.results[index];
    if (agent.id !== item.id || !agent.question) throw new Error("Different question order");
    const label = item.domain === "control" ? "Controls" :
      item.domain.charAt(0).toUpperCase() + item.domain.slice(1);
    domains.set(item.domain, label);
    const terms = [agent.question, agent.selected, agent.call?.provider, ...Object.values(agent.fields || {})];
    return {
      el: entry(agent, item, label),
      area: item.domain,
      agentMiss: agent.issues.length > 0,
      questionMiss: item.issues.length > 0,
      terms: terms.join(" ").toLowerCase()
    };
  });
  byId("scores").append(
    score("Agent with tools", "records matched", assisted.questions, assisted.controls),
    score("Question mode", "questions answered on the first run", first.first, first.controls)
  );
  byId("scores").hidden = false;
  for (const [value, label] of domains) domain.add(new Option(label, value));
  byId("cases").append(...cases.map((row) => row.el));
  function filter() {
    const term = search.value.toLowerCase().trim();
    let visible = 0;
    for (const row of cases) {
      const match = (!term || row.terms.includes(term)) && (!domain.value || domain.value === row.area) &&
        (!outcome.value || (outcome.value === "agent" && row.agentMiss) ||
          (outcome.value === "question" && row.questionMiss) ||
          (outcome.value === "both" && !row.questionMiss && !row.agentMiss));
      row.el.hidden = !match;
      if (match) visible++;
    }
    count.textContent = visible ? visible + " of " + cases.length + " cases" :
      "No matching cases. Try a shorter search or clear the filters.";
  }
  byId("choices").hidden = false;
  search.addEventListener("input", filter);
  domain.addEventListener("change", filter);
  outcome.addEventListener("change", filter);
  filter();
  function openLinkedCase() {
    if (location.hash.startsWith(earlier ? "#transfer-" : "#holdout-")) {
      location.reload();
      return;
    }
    const linked = cases.find((row) => "#" + row.el.id === location.hash);
    if (!linked) return;
    if (linked.el.hidden) {
      search.value = domain.value = outcome.value = "";
      filter();
    }
    linked.el.open = true;
    linked.el.scrollIntoView();
  }
  window.addEventListener("hashchange", openLinkedCase);
  openLinkedCase();
}

start().catch((error) => {
  console.error(error);
  count.textContent = "Results unavailable. Reload or use the downloadable records under the method.";
});
