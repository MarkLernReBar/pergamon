// Run in a fresh browser profile on a local "pergamon serve --ask" instance.
// This function can be passed to page.evaluate(). It makes real public-data requests.
export async function exerciseWorkbench() {
  const results = [];
  const el = (selector) => document.querySelector(selector);
  function check(condition, message) {
    if (!condition) throw new Error(message);
    results.push(message);
  }
  async function until(test) {
    const end = performance.now() + 50000;
    while (!test()) {
      if (performance.now() > end) throw new Error("Timed out. " + document.body.innerText.slice(0, 400));
      await new Promise((resolve) => setTimeout(resolve, 60));
    }
  }
  const action = (name) => {
    const button = Array.from(document.querySelectorAll("#result-actions button"))
      .find((node) => node.textContent.trim() === name);
    if (!button || button.disabled) throw new Error("Missing action " + name);
    button.click();
  };
  const status = (text) => !el("#result-panel").hidden && el("#result-meta").textContent.includes(text);
  const calls = () => performance.getEntriesByType("resource")
    .filter((r) => new URL(r.name).pathname.startsWith("/v1/")).length;
  await document.fonts.ready;
  check(document.documentElement.scrollWidth <= innerWidth, "Question fits the viewport");
  el("#run-button").click();
  check(!el("#question-error").hidden, "Empty input stays local");
  el("#question").value = "What is the current temperature in US ZIP code 02139?";
  el("#question").dispatchEvent(new Event("input", { bubbles: true }));
  el("#preview-button").click();
  await until(() => status("Preview only"));
  check(["photon", "openmeteo", "zippopotam"].every((id) =>
    el("#report-body .saved-banner").textContent.includes(id)), "Preview includes conditional providers");
  el('[data-example="nonprofit"]').click();
  el("#preview-button").click();
  await until(() => status("Preview only") && el("#report-body").innerText.includes("131684331"));
  check(el("#report-body").innerText.includes("131684331") &&
    !el(".evidence-card"), "Preview extracts the EIN without a result");
  action("Run live investigation");
  await until(() => status("Complete"));
  check(el(".answer-lead").textContent.includes("Ford Foundation"), "Legal entity in first view");
  el(".evidence-button").click();
  const detail = el(".evidence-card[open]");
  check(detail.innerText.includes("propublica-nonprofits:131684331") &&
    [...detail.querySelectorAll("a")].some((node) => new URL(node.href).hostname === "projects.propublica.org"),
    "Open evidence shows the correct publisher and record");
  check(el(".table-scroll").scrollWidth <= el(".table-scroll").clientWidth &&
    document.documentElement.scrollWidth <= innerWidth, "Record and evidence fit the viewport");

  // Read the bytes from the exact download links before the app revokes their blob URLs.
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
    files[link.download.split(".").pop()] = blobs.get(link.href).text();
  }
  document.addEventListener("click", capture, true);
  const before = calls();
  try {
    action("Export JSON");
    action("Export CSV");
    await until(() => files.json && files.csv);
  } finally {
    document.removeEventListener("click", capture, true);
    URL.createObjectURL = createURL;
  }
  const json = await files.json;
  const csv = await files.csv;
  const report = JSON.parse(json);
  check(calls() === before + 1 && csv.includes("field_sources") &&
    csv.includes("Ford Foundation") && csv.includes(report.rows[0].key) &&
    csv.includes("131684331.json"), "CSV and JSON carry the same cited identity");
  const savedBefore = Number(el("#saved-count").textContent);
  action("Save investigation");
  await until(() => Number(el("#saved-count").textContent) === savedBefore + 1);
  const local = calls();
  el("#saved-open").click();
  const choose = (contents) => {
    const transfer = new DataTransfer();
    transfer.items.add(new File([contents], "report.json", {type: "application/json"}));
    el("#open-file").files = transfer.files;
    el("#open-file").dispatchEvent(new Event("change"));
  };
  report.rows[0].fields.title.value = "A different organization";
  choose(JSON.stringify(report));
  await until(() => !el("#saved-message").hidden);
  check(el("#saved-message").textContent.includes("citations") && status("Complete"),
    "An altered export cannot replace the result");
  choose(json);
  await until(() => el(".saved-banner")?.textContent.includes("Opened from a file"));
  check(calls() === local && el(".answer-lead").textContent.includes("Ford Foundation"),
    "Reopening the original file reads no publishers");
  action("Refresh & compare");
  await until(() => el(".changes-panel"));
  check(/1\s*unchanged|unchanged\s*1/i.test(el(".changes-panel").innerText),
    "Real refresh retains the same record");
  return results;
}
