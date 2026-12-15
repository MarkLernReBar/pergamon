// Run in a fresh browser profile on a local "pergamon serve --ask" instance.
// This function can be passed to page.evaluate(). It makes real public-data
// requests, but only after the offline review step, exactly as the page itself
// requires. With Playwright, for example:
//
//   uv run pergamon serve --ask --port 8737 &
//   node --input-type=module -e '
//     import { chromium } from "/Users/marklerner/.npm/_npx/9833c18b2d85bc59/node_modules/playwright/index.mjs";
//     import { exerciseWatchlist } from "./tests/workbench-watch.mjs";
//     const browser = await chromium.launch();
//     const page = await browser.newPage();
//     await page.goto("http://127.0.0.1:8737/ask/watch.html");
//     console.log(await page.evaluate(exerciseWatchlist));
//     await browser.close();
//   '
export async function exerciseWatchlist() {
  const results = [];
  const el = (selector) => document.querySelector(selector);
  const byId = (id) => document.getElementById(id);
  function check(condition, message) {
    if (!condition) throw new Error(message);
    results.push(message);
  }
  async function until(test) {
    const end = performance.now() + 120_000;
    while (!test()) {
      if (performance.now() > end) {
        throw new Error("Timed out. " + document.body.innerText.slice(0, 400));
      }
      await new Promise((resolve) => setTimeout(resolve, 80));
    }
  }
  const v1Calls = () => performance.getEntriesByType("resource")
    .filter((r) => new URL(r.name).pathname.startsWith("/v1/")).length;

  await document.fonts.ready;

  // The page must never contact the server on its own, not even on load.
  const start = v1Calls();
  check(start === 0, "Loading the watchlist contacts no publisher");

  // The research workspace links here prominently.
  const home = await fetch("/ask/").then((r) => r.text());
  check(home.includes('href="watch.html"'), "The research workspace links the watchlist");

  // Paste a starter list plus one deliberately broken row.
  byId("paste").value = [
    "company,provider,board,lei",
    "Stripe,greenhouse,stripe,",
    "Ford Foundation,,,",
    "Example LEI entity,,,6354003LMZZAKOPXLX69",
    "Broken Row,greenhouse,not a board!,",
    "",
  ].join("\n");
  byId("paste").dispatchEvent(new Event("input", { bubbles: true }));
  byId("watch-limit").value = "2";
  byId("review-button").click();
  await until(() => !el("#plan-panel").hidden && el("#plan-body").children.length === 4);
  check(v1Calls() === start, "Review plans the calls without contacting any publisher");
  const plan = el("#plan-body").innerText;
  check(plan.includes("Broken Row") && plan.includes("not a board!"),
    "A broken row stays listed with its reason instead of being dropped");
  check(el("#plan-summary").textContent.includes("3 rows have planned calls"),
    "The review counts valid rows");
  check(!byId("run-button").disabled, "Run unlocks only after the offline review");

  // Run: one row at a time, real publishers, every row reported.
  byId("run-button").click();
  await until(() =>
    !el("#results-panel").hidden && el("#row-cards").children.length === 4 &&
    !byId("run-button").disabled);
  const cards = [...el("#row-cards").children];
  check(cards.length === 4, "Every pasted row keeps its own card");
  const stripe = cards[0].innerText;
  check(/complete|partial/i.test(cards[0].innerText) && /hiring/i.test(cards[0].innerText),
    "The hiring row reports board evidence");
  check([...cards[0].querySelectorAll("a")].some((a) => a.hostname.includes("greenhouse")),
    "Job evidence links to the publisher posting");
  check(/input error/i.test(cards[3].innerText) && cards[3].innerText.includes("not a board!"),
    "The broken row keeps its input and its reason after the run");
  check(el("#results-summary").textContent.includes("4 rows"),
    "The summary accounts for all four rows, none dropped");

  // The report CSV is generated locally and is safe for spreadsheets.
  const files = {};
  const createURL = URL.createObjectURL;
  const blobs = new Map();
  URL.createObjectURL = (blob) => {
    const url = createURL.call(URL, blob);
    blobs.set(url, blob);
    return url;
  };
  function capture(event) {
    const link = event.target.closest("a[download]");
    if (!link || !link.href.startsWith("blob:")) return;
    event.preventDefault();
    files[link.download] = blobs.get(link.href).text();
  }
  document.addEventListener("click", capture, true);
  try {
    [...el("#result-actions").querySelectorAll("button")]
      .find((b) => b.textContent === "Download report CSV")?.click();
    await until(() => files["pergamon-watch.csv"]);
  } finally {
    document.removeEventListener("click", capture, true);
    URL.createObjectURL = createURL;
  }
  const csv = await files["pergamon-watch.csv"];
  check(csv.startsWith("row,company,lei,provider,board"), "The CSV header names every input column");
  check(csv.includes("Broken Row") && csv.includes("not a board!"),
    "The CSV keeps the broken row and its failure");
  check(csv.includes("https://"), "The CSV carries evidence URLs");

  // Save, then reopen: no publisher is contacted while reopening.
  const saved = v1Calls();
  [...el("#result-actions").querySelectorAll("button")]
    .find((b) => b.textContent === "Save watchlist").click();
  await until(() => byId("watch-count").textContent === "1");
  byId("watch-limit").value = "4";
  byId("watch-limit").dispatchEvent(new Event("input", {bubbles: true}));
  check(byId("refresh-button").disabled, "Editing the recipe requires a new review");
  byId("watch-open").click();
  byId("watch-list").querySelector("button").click();
  await until(() => !el("#results-panel").hidden && el("#row-cards").children.length === 4);
  check(byId("watch-limit").value === "2", "Reopening restores the original record limit");
  check(v1Calls() === saved, "Reopening a saved watchlist contacts no publisher");

  // Refresh compares the new run with the saved snapshots.
  byId("refresh-button").click();
  await until(() => el("#results-panel").innerText.includes("Compared with the previous snapshot") &&
    !byId("refresh-button").disabled);
  check(el("#results-summary").textContent.includes("4 rows"),
    "A refresh reports every row, including rows it could not observe");
  return results;
}
