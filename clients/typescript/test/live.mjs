/**
 * Live proof against a real Pergamon server and real public sources.
 *
 *   node test/live.mjs
 *
 * Starts a transient `pergamon serve --ask` on loopback from this checkout
 * (override the interpreter with PERGAMON_PYTHON, or point at an already
 * running server with PERGAMON_URL). Nothing is written to disk.
 */

import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { createServer } from "node:net";
import { fileURLToPath } from "node:url";
import path from "node:path";

import { PergamonClient, PergamonCsvError } from "../dist/index.js";

const QUESTION = "Which organization has EIN 13-1684331?";
const UNSUPPORTED = "What did I have for breakfast on 3 March 1999?";
const repoRoot = fileURLToPath(new URL("../../..", import.meta.url));

function freePort() {
  return new Promise((resolve, reject) => {
    const server = createServer();
    server.on("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const address = server.address();
      server.close(() => resolve(address.port));
    });
  });
}

async function waitForServer(url, child, log) {
  for (let attempt = 0; attempt < 200; attempt += 1) {
    if (child.exitCode !== null) {
      throw new Error(`server exited with code ${child.exitCode}\n${log()}`);
    }
    try {
      const response = await fetch(`${url}/openapi.json`);
      await response.body?.cancel();
      if (response.ok) {
        return;
      }
    } catch {
      // Not listening yet.
    }
    await new Promise((done) => setTimeout(done, 250));
  }
  throw new Error(`server did not become ready at ${url}\n${log()}`);
}

async function startServer() {
  if (process.env.PERGAMON_URL) {
    return { url: process.env.PERGAMON_URL.replace(/\/+$/, ""), stop: async () => {} };
  }
  const python = process.env.PERGAMON_PYTHON ?? "python3";
  const srcRoot = process.env.PERGAMON_SRC ?? path.join(repoRoot, "src");
  const port = await freePort();
  const url = `http://127.0.0.1:${port}`;
  let log = "";
  const child = spawn(
    python,
    ["-m", "pergamon", "serve", "--host", "127.0.0.1", "--port", String(port), "--ask"],
    {
      cwd: repoRoot,
      env: { ...process.env, PYTHONPATH: srcRoot },
      stdio: ["ignore", "pipe", "pipe"],
    },
  );
  const collect = (chunk) => {
    log += String(chunk);
    if (log.length > 8_000) {
      log = log.slice(-8_000);
    }
  };
  child.stdout.setEncoding("utf8");
  child.stderr.setEncoding("utf8");
  child.stdout.on("data", collect);
  child.stderr.on("data", collect);
  await waitForServer(url, child, () => log);
  return {
    url,
    stop: async () => {
      if (child.exitCode !== null) {
        return;
      }
      child.kill("SIGTERM");
      await new Promise((done) => {
        const timer = setTimeout(() => {
          child.kill("SIGKILL");
          done();
        }, 5_000);
        child.once("exit", () => {
          clearTimeout(timer);
          done();
        });
      });
    },
  };
}

function pass(label, detail) {
  console.log(`PASS ${label}${detail === undefined ? "" : `: ${detail}`}`);
}

function rowTitle(row) {
  for (const name of ["title", "facts.name", "facts.legal_name"]) {
    const fact = row.fields[name];
    if (fact !== undefined && typeof fact.value === "string") {
      return fact.value;
    }
  }
  return row.key;
}

async function main() {
  const server = await startServer();
  const client = new PergamonClient({ baseUrl: server.url, timeoutMs: 180_000 });
  try {
    const preview = await client.preview(QUESTION, { limit: 1, max_calls: 2 });
    assert.equal(preview.status, "preview");
    assert.equal(preview.sources.length, 0);
    assert.ok(preview.calls.length > 0);
    pass("preview", `${preview.calls.length} call(s), ${JSON.stringify(preview.calls[0].options)}`);

    const report = await client.ask(QUESTION, { limit: 1, max_calls: 2 });
    assert.equal(report.status, "complete", `unexpected status ${report.status}: ${report.guidance}`);
    assert.ok(report.rows.length >= 1);
    assert.equal(report.recipe.max_calls, 2);
    assert.equal(report.recipe.limit, 1);
    assert.ok(report.snapshot);
    const titles = report.rows.map(rowTitle);
    assert.ok(
      titles.some((title) => title.toLowerCase().includes("ford foundation")),
      `expected Ford Foundation, got ${JSON.stringify(titles)}`,
    );
    pass("ask", `${report.status}, row(s) ${JSON.stringify(titles)}`);

    const urls = report.sources.flatMap((source) => source.provenance?.source_urls ?? []);
    assert.ok(urls.length > 0, "report carried no source URLs");
    const fetched = await fetch(urls[0]);
    await fetched.body?.cancel();
    assert.ok(fetched.ok, `source URL returned ${fetched.status}`);
    const sourceUrl = new URL(urls[0]);
    pass("evidence URL", `${fetched.status} ${sourceUrl.host}${sourceUrl.pathname}`);

    const coverage = report.coverage;
    assert.ok(coverage.scope.length > 0);
    assert.equal(typeof coverage.exhaustive, "boolean");
    const investigations = Object.entries(coverage.investigations).map(
      ([name, value]) =>
        `${name}: checked ${value.checked}/${value.considered}, verified ${value.verified}`,
    );
    pass(
      "coverage",
      `${coverage.scope}; exhaustive ${coverage.exhaustive}; ${coverage.total ?? "?"} total; ${
        investigations.length === 0 ? "no investigation counts" : investigations.join("; ")
      }`,
    );

    const refreshed = await client.refresh(report);
    assert.equal(refreshed.status, "complete");
    const changes = client.changes(refreshed);
    assert.ok(changes !== null, "refresh returned no changes");
    const captured = await client.exportCsv(report);
    const stamp = report.sources[0].provenance.fetched_at;
    assert.ok(captured.includes(stamp.replace(/Z$/, "+00:00")));
    assert.ok(captured.includes(report.rows[0].key));
    assert.ok(captured.includes(urls[0]));
    assert.notEqual(stamp, refreshed.sources[0].provenance.fetched_at);
    assert.ok(!captured.includes(refreshed.sources[0].provenance.fetched_at.replace(/Z$/, "+00:00")));
    await assert.rejects(() => client.exportCsv(preview), PergamonCsvError);
    pass("exportCsv", "saved time and URL retained after refresh, empty preview refused");
    pass(
      "refresh",
      `added ${changes.added.length}, changed ${changes.changed.length}, removed ${changes.removed.length}, unobserved ${changes.unobserved.length}, unchanged ${changes.unchanged}`,
    );

    const csv = await client.csv(QUESTION, { limit: 1, max_calls: 2 });
    const lines = csv.trimEnd().split("\n");
    assert.ok(lines[0].includes("row_key"));
    assert.ok(lines[0].includes("field_sources"));
    assert.ok(lines.length >= 2);
    assert.ok(csv.includes(report.rows[0].key));
    pass("csv", `${lines.length - 1} row(s), ${lines[0].slice(0, 80)}`);

    const offline = await client.ask(UNSUPPORTED, { max_calls: 2 });
    assert.equal(offline.rows.length, 0);
    assert.equal(offline.sources.length, 0);
    assert.ok(
      offline.status === "unsupported" || offline.status === "clarify",
      `expected an honest offline status, got ${offline.status}`,
    );
    pass("unsupported", `${offline.status}: ${offline.guidance}`);

    let csvError = null;
    try {
      await client.csv(UNSUPPORTED);
    } catch (error) {
      csvError = error;
    }
    assert.ok(csvError instanceof PergamonCsvError, "csv did not raise PergamonCsvError");
    assert.equal(csvError.report?.rows.length, 0);
    pass("csv non-data", `PergamonCsvError for status ${csvError.status}`);
  } finally {
    await server.stop();
  }
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
