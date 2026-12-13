"use strict";

const query = document.getElementById("filter");
const fit = document.getElementById("scope");
const count = document.getElementById("count");
const results = document.getElementById("results");

function display(task) {
  const article = document.createElement("article");
  const label = document.createElement("div");
  const title = document.createElement("h2");
  title.textContent = task.task;
  const status = document.createElement("small");
  status.className = task.fit;
  status.textContent = task.fit;
  label.append(title, status);
  const content = document.createElement("div");
  const note = document.createElement("p");
  note.textContent = task.verify;
  content.append(note);
  for (const key of task.operations) {
    const [provider, operation] = key.split(":");
    const link = document.createElement("a");
    link.href = "./?" + new URLSearchParams({provider, operation}) + "#sources";
    link.textContent = key;
    content.append(link);
  }
  article.append(label, content);
  return article;
}

async function start() {
  const response = await fetch("assets/coverage.json");
  if (!response.ok) throw new Error("Directory HTTP " + response.status);
  const tasks = await response.json();
  function render() {
    const words = query.value.toLowerCase().trim().split(/\s+/);
    const selected = tasks.filter((row) => {
      const text = [row.task, row.fit, ...row.operations, row.verify].join(" ").toLowerCase();
      return (!fit.value || row.fit === fit.value) && words.every((word) => text.includes(word));
    });
    results.replaceChildren(...selected.map(display));
    count.textContent = selected.length ? selected.length + " of " + tasks.length + " tasks"
      : "No matches. Clear the filters or search for a provider.";
  }
  render();
  query.addEventListener("input", render);
  fit.addEventListener("change", render);
}

start().catch((error) => {
  count.textContent = "Could not load the directory. Open the JSON below or use the CLI.";
  console.error(error);
});

function operationCell(row, {provider,capability}) {
  const link = document.createElement("a");
  link.href = "./?" + new URLSearchParams({provider, operation:capability}) + "#sources";
  link.textContent = provider + ":" + capability;
  row.insertCell().append(link);
}

async function showChecks() {
  const response = await fetch("assets/checks.json");
  if (!response.ok) throw new Error("Sample HTTP " + response.status);
  const {checked_at, checks} = await response.json();
  const rows = document.getElementById("checks");
  for (const check of checks) {
    const row = rows.insertRow();
    operationCell(row, check);
    row.insertCell().textContent = check.passed ? check.records : "Failed";
    for (const ms of [check.elapsed_ms, check.cached_ms]) {
      row.insertCell().textContent = ms == null ? "—" : ms + " ms";
    }
  }
  const passed = checks.filter(row => row.passed).length;
  document.getElementById("check-date").textContent =
    passed + " of " + checks.length + " passed · " + checked_at.slice(0, 10) + " UTC";
}

showChecks().catch(error => {
  document.getElementById("check-date").textContent = "Sample unavailable";
  console.error(error);
});

async function showHistory() {
  const response = await fetch("assets/check-history.json");
  if (!response.ok) throw new Error("Comparison HTTP " + response.status);
  const data = await response.json();
  const rows = document.getElementById("history");
  const order = document.getElementById("order");
  const since = data.first_checked_at.slice(0, 10);
  const to = data.last_checked_at.slice(0, 10);
  document.getElementById("history-date").textContent =
    data.reports.length + " samples · " + (since === to ? to : since + " to " + to) + " UTC";
  function render() {
    rows.replaceChildren();
    const key = order.value;
    const value = (op) => (key === "rank" ? op.rank : op[key].median_ms) ?? Infinity;
    const items = [...data.operations].sort((a, b) => value(a) - value(b));
    for (const item of items) {
      const row = rows.insertRow();
      operationCell(row, item);
      const score = row.insertCell();
      score.textContent = item.valid + " / " + item.samples;
      if (item.rank === null) {
        const note = document.createElement("small");
        note.textContent = "Unranked · " + item.unranked_reason;
        score.append(document.createElement("br"), note);
      }
      for (const time of [item.fresh, item.cached]) {
        row.insertCell().textContent = time.median_ms == null ? "—" : time.median_ms + " ms";
      }
    }
  }
  order.addEventListener("change", render);
  render();
}

showHistory().catch(error => {
  document.getElementById("history-date").textContent = "Comparison unavailable";
  document.getElementById("order").disabled = true;
  console.error(error);
});
