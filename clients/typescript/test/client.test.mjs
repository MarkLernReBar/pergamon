import assert from "node:assert/strict";
import { createServer } from "node:http";
import { test } from "node:test";

import {
  PergamonClient,
  PergamonCsvError,
  PergamonHttpError,
  PergamonInputError,
  PergamonNetworkError,
  PergamonResponseError,
  PergamonTimeoutError,
  parseReport,
} from "../dist/index.js";

const QUESTION = "Which organization has EIN 13-1684331?";
const DIGEST = "a".repeat(64);
const FINGERPRINT = "b".repeat(64);

function snapshot() {
  return { query_hash: DIGEST, entries: { "131684331": FINGERPRINT }, exhaustive: true };
}

function call() {
  return {
    provider: "propublica-nonprofits",
    capability: "organizations.search",
    options: { ein: "131684331" },
  };
}

function completeReport() {
  return {
    status: "complete",
    question: QUESTION,
    guidance: "Answered with cited public records.",
    recipe: {
      question: QUESTION,
      limit: 1,
      max_calls: 2,
      preview: false,
      fresh: false,
    },
    calls: [call()],
    alternatives: [],
    sources: [
      {
        call: call(),
        status: "ok",
        provenance: {
          source_urls: [
            "https://projects.propublica.org/nonprofits/api/v2/organizations/131684331.json",
          ],
          fetched_at: "2026-01-02T03:04:05Z",
          upstream_status: 200,
          cache_hit: false,
          parser_version: "1",
        },
        elapsed_ms: 42,
        page: { total: 1 },
        page_records: 1,
        matched_records: 1,
        excluded: 0,
        records: [
          {
            id: "131684331",
            kind: "organization",
            title: "Ford Foundation",
            url: "https://projects.propublica.org/nonprofits/organizations/131684331",
            identifiers: { ein: "131684331" },
            facts: { name: "Ford Foundation", city: "New York" },
            shortened: [],
            related: [],
          },
        ],
      },
      {
        call: {
          provider: "ror",
          capability: "organizations.search",
          options: { query: "Ford Foundation" },
        },
        status: "ok",
        provenance: {
          source_urls: ["https://api.ror.org/organizations?query=Ford%20Foundation"],
          fetched_at: "2026-01-02T03:04:06Z",
          upstream_status: 200,
          cache_hit: false,
          parser_version: "1",
        },
        excluded: 0,
        records: [
          {
            id: "org-9",
            kind: "organization",
            title: "Ford Foundation",
            identifiers: { ror: "org-9" },
            facts: { ein: "13-1684331", city: "New York, NY" },
            shortened: [],
            related: [],
          },
        ],
      },
    ],
    rows: [
      {
        key: "131684331",
        fields: {
          title: {
            value: "Ford Foundation",
            source: 0,
            record_id: "131684331",
            path: "title",
            confidence: "direct",
          },
          "facts.ein": {
            value: "13-1684331",
            source: 1,
            record_id: "org-9",
            path: "facts.ein",
            confidence: "corroborated",
          },
        },
        gaps: { website: "Not published by these sources." },
        conflicts: {
          "facts.city": [
            {
              value: "New York",
              source: 0,
              record_id: "131684331",
              path: "facts.city",
              confidence: "direct",
            },
            {
              value: "New York, NY",
              source: 1,
              record_id: "org-9",
              path: "facts.city",
              confidence: "direct",
            },
          ],
        },
        links: {
          identity: {
            status: "match",
            reason: "Both records publish the same EIN.",
            fields: ["title", "facts.ein"],
          },
        },
      },
    ],
    coverage: {
      scope: "Lookup for EIN 13-1684331",
      exhaustive: true,
      total: 1,
      limitations: [],
      investigations: {
        organizations: {
          universe: "Public nonprofit registries",
          considered: 2,
          checked: 2,
          verified: 1,
        },
      },
    },
    snapshot: snapshot(),
  };
}

function previewReport() {
  return {
    status: "preview",
    question: QUESTION,
    guidance: "Preview only; no source was contacted.",
    recipe: {
      question: QUESTION,
      max_calls: 20,
      preview: false,
      fresh: false,
    },
    calls: [call()],
    alternatives: [],
    sources: [],
    rows: [],
    coverage: { scope: "Lookup", exhaustive: false, limitations: [], investigations: {} },
  };
}

function unsupportedReport() {
  return {
    status: "unsupported",
    question: "What did I eat for breakfast?",
    guidance: "This server has no source for that question.",
    recipe: {
      question: "What did I eat for breakfast?",
      max_calls: 20,
      preview: false,
      fresh: false,
    },
    calls: [],
    alternatives: [],
    sources: [],
    rows: [],
    coverage: { scope: "No automatic research", exhaustive: false, limitations: [], investigations: {} },
  };
}

function refreshedReport() {
  return {
    ...completeReport(),
    changes: {
      added: [],
      changed: [],
      removed: [],
      unobserved: [],
      unchanged: 1,
    },
  };
}

function json(report, status = 200) {
  return { status, contentType: "application/json; charset=utf-8", body: JSON.stringify(report) };
}

function startServer() {
  return new Promise((resolve) => {
    const state = {
      count: 0,
      lastPath: null,
      lastBody: null,
      handler: null,
      sockets: new Set(),
    };
    const server = createServer((request, response) => {
      let raw = "";
      request.setEncoding("utf8");
      request.on("data", (chunk) => {
        raw += chunk;
      });
      request.on("end", () => {
        state.count += 1;
        state.lastPath = request.url;
        state.lastBody = raw === "" ? null : JSON.parse(raw);
        const reply = state.handler({ method: request.method, path: request.url });
        if (reply === undefined) {
          return;
        }
        reply.then((result) => {
          if (result === undefined) {
            return;
          }
          response.writeHead(result.status ?? 200, {
            "content-type": result.contentType ?? "application/json",
            ...(result.headers ?? {}),
          });
          response.end(result.body ?? "");
        });
      });
    });
    server.on("connection", (socket) => {
      state.sockets.add(socket);
      socket.on("close", () => state.sockets.delete(socket));
    });
    server.listen(0, "127.0.0.1", () => {
      const address = server.address();
      resolve({
        url: `http://127.0.0.1:${address.port}`,
        state,
        close: () =>
          new Promise((done) => {
            for (const socket of state.sockets) {
              socket.destroy();
            }
            server.close(done);
          }),
      });
    });
  });
}

async function withServer(handler, run) {
  const server = await startServer();
  server.state.handler = handler;
  try {
    return await run(server);
  } finally {
    await server.close();
  }
}

test("ask sends the question, window and budget and retains citations", async () => {
  await withServer(
    () => Promise.resolve(json(completeReport())),
    async (server) => {
      const client = new PergamonClient({ baseUrl: server.url });
      const report = await client.ask(QUESTION, { limit: 1, max_calls: 2 });

      assert.equal(server.state.lastPath, "/v1/ask");
      assert.deepEqual(server.state.lastBody, {
        question: QUESTION,
        limit: 1,
        max_calls: 2,
        preview: false,
        fresh: false,
      });
      assert.equal(report.status, "complete");
      const [row] = report.rows;
      assert.equal(row.fields.title.value, "Ford Foundation");
      assert.equal(row.fields["facts.ein"].confidence, "corroborated");
      assert.deepEqual(row.gaps, { website: "Not published by these sources." });
      assert.equal(row.links.identity.status, "match");
      assert.deepEqual(row.conflicts["facts.city"].map((fact) => fact.value), [
        "New York",
        "New York, NY",
      ]);
      assert.equal(report.coverage.investigations.organizations.checked, 2);
      assert.equal(report.coverage.investigations.organizations.verified, 1);
      assert.deepEqual(
        report.sources[0].provenance.source_urls,
        ["https://projects.propublica.org/nonprofits/api/v2/organizations/131684331.json"],
      );
      assert.deepEqual(report.snapshot, snapshot());
    },
  );
});

test("preview requests no live sources and keeps the intended calls", async () => {
  await withServer(
    () => Promise.resolve(json(previewReport())),
    async (server) => {
      const client = new PergamonClient({ baseUrl: server.url });
      const report = await client.preview(QUESTION, { max_calls: 3 });

      assert.deepEqual(server.state.lastBody, {
        question: QUESTION,
        max_calls: 3,
        preview: true,
        fresh: false,
      });
      assert.equal(report.status, "preview");
      assert.deepEqual(report.sources, []);
      assert.deepEqual(report.calls[0].options, { ein: "131684331" });
    },
  );
});

test("refresh reuses the recipe and previous snapshot", async () => {
  await withServer(
    () => Promise.resolve(json(refreshedReport())),
    async (server) => {
      const client = new PergamonClient({ baseUrl: server.url });
      const original = parseReport(completeReport());
      const refreshed = await client.refresh(original);

      assert.deepEqual(server.state.lastBody, {
        question: QUESTION,
        limit: 1,
        max_calls: 2,
        preview: false,
        fresh: true,
        previous: snapshot(),
      });
      assert.deepEqual(refreshed.changes, {
        added: [],
        changed: [],
        removed: [],
        unobserved: [],
        unchanged: 1,
      });
      assert.equal(client.changes(refreshed).unchanged, 1);
      assert.equal(client.changes(original), null);
    },
  );
});

test("refresh without a snapshot fails locally without a request", async () => {
  await withServer(
    () => Promise.resolve(json(completeReport())),
    async (server) => {
      const client = new PergamonClient({ baseUrl: server.url });
      await assert.rejects(() => client.refresh(parseReport(previewReport())), PergamonInputError);
      assert.equal(server.state.count, 0);
    },
  );
});

test("csv returns the cited export from the CSV endpoint", async () => {
  const body = "row_key,title,field_sources\n131684331,Ford Foundation,{}\n";
  await withServer(
    () => Promise.resolve({ status: 200, contentType: "text/csv; charset=utf-8", body }),
    async (server) => {
      const client = new PergamonClient({ baseUrl: server.url });
      const exported = await client.csv(QUESTION, { limit: 1, max_calls: 2 });
      assert.equal(server.state.lastPath, "/v1/ask.csv");
      assert.equal(server.state.lastBody.limit, 1);
      assert.equal(exported, body);
    },
  );
});

test("csv raises a typed error for a JSON non-data response", async () => {
  await withServer(
    () => Promise.resolve(json(unsupportedReport())),
    async (server) => {
      const client = new PergamonClient({ baseUrl: server.url });
      const error = await client.csv(QUESTION).then(
        () => assert.fail("expected a CSV error"),
        (caught) => caught,
      );
      assert.ok(error instanceof PergamonCsvError);
      assert.equal(error.status, "unsupported");
      assert.equal(error.report.status, "unsupported");
      assert.match(error.message, /CSV export is unavailable/);
    },
  );
});

test("a structured HTTP error keeps code, request id and retry data", async () => {
  await withServer(
    () =>
      Promise.resolve({
        status: 502,
        contentType: "application/json",
        headers: { "x-request-id": "req-header" },
        body: JSON.stringify({
          success: false,
          request_id: "req-body",
          error: {
            code: "upstream_error",
            message: "The upstream source failed",
            retryable: true,
            retry_after_seconds: 3,
            upstream_status: 503,
            details: { provider: "ror" },
          },
        }),
      }),
    async (server) => {
      const client = new PergamonClient({ baseUrl: server.url });
      const error = await client.ask(QUESTION).then(
        () => assert.fail("expected an HTTP error"),
        (caught) => caught,
      );
      assert.ok(error instanceof PergamonHttpError);
      assert.equal(error.status, 502);
      assert.equal(error.code, "upstream_error");
      assert.equal(error.requestId, "req-body");
      assert.equal(error.retryable, true);
      assert.equal(error.retryAfterSeconds, 3);
      assert.equal(error.upstreamStatus, 503);
      assert.deepEqual(error.details, { provider: "ror" });
    },
  );
});

test("an invalid request exposes the server validation detail", async () => {
  await withServer(
    () =>
      Promise.resolve({
        status: 422,
        contentType: "application/json",
        body: JSON.stringify({
          success: false,
          request_id: "req-2",
          error: {
            code: "invalid_request",
            message: "Request validation failed",
            details: {
              errors: [{ location: ["body", "limit"], message: "Input should be <= 200" }],
            },
          },
        }),
      }),
    async (server) => {
      const client = new PergamonClient({ baseUrl: server.url });
      const error = await client.ask(QUESTION).then(
        () => assert.fail("expected an HTTP error"),
        (caught) => caught,
      );
      assert.ok(error instanceof PergamonHttpError);
      assert.equal(error.code, "invalid_request");
      assert.match(error.message, /Input should be <= 200/);
    },
  );
});

test("a 2xx body that is not JSON or does not match the contract is rejected", async () => {
  await withServer(
    () => Promise.resolve({ status: 200, contentType: "text/html", body: "<html>oops</html>" }),
    async (server) => {
      const client = new PergamonClient({ baseUrl: server.url });
      await assert.rejects(() => client.ask(QUESTION), PergamonResponseError);
    },
  );

  await withServer(
    () => Promise.resolve({ status: 200, contentType: "application/json", body: "{" }),
    async (server) => {
      const client = new PergamonClient({ baseUrl: server.url });
      await assert.rejects(() => client.ask(QUESTION), /not valid JSON/);
    },
  );

  const broken = completeReport();
  delete broken.guidance;
  await withServer(
    () => Promise.resolve(json(broken)),
    async (server) => {
      const client = new PergamonClient({ baseUrl: server.url });
      await assert.rejects(() => client.ask(QUESTION), /report\.guidance/);
    },
  );
});

test("a citation outside the source list is rejected", async () => {
  const broken = completeReport();
  broken.rows[0].fields.title.source = 9;
  await withServer(
    () => Promise.resolve(json(broken)),
    async (server) => {
      const client = new PergamonClient({ baseUrl: server.url });
      await assert.rejects(() => client.ask(QUESTION), /outside report\.sources/);
    },
  );
});

async function assertRejectedReport(mutate, pattern) {
  const report = completeReport();
  mutate(report);
  await withServer(
    () => Promise.resolve(json(report)),
    async (server) => {
      const client = new PergamonClient({ baseUrl: server.url });
      await assert.rejects(() => client.ask(QUESTION), pattern);
    },
  );
}

test("a cited value that disagrees with its record is rejected", async () => {
  await assertRejectedReport(
    (report) => {
      report.rows[0].fields.title.value = "Ford Found.";
    },
    /cited value "Ford Found\." disagrees with "Ford Foundation"/,
  );
});

test("a fact cannot cite a path the record does not carry", async () => {
  await assertRejectedReport(
    (report) => {
      report.rows[0].fields.website = {
        value: "https://fordfoundation.org",
        source: 0,
        record_id: "131684331",
        path: "facts.website",
        confidence: "direct",
      };
    },
    /report\.rows\[0\]\.fields\.website: path "facts\.website" is not addressable/,
  );
});

test("a source that did not answer cannot back a citation", async () => {
  await assertRejectedReport(
    (report) => {
      report.sources[0].status = "empty";
    },
    /record "131684331" of source 0 is not a record from a verified source/,
  );

  await assertRejectedReport(
    (report) => {
      report.sources[1].provenance.upstream_status = 503;
    },
    /record "org-9" of source 1 is not a record from a verified source/,
  );
});

test("an identity decision needs two cited records and present fields", async () => {
  await assertRejectedReport(
    (report) => {
      report.rows[0].links.identity.fields = ["title", "title"];
    },
    /identity decision needs fields from two records/,
  );

  await assertRejectedReport(
    (report) => {
      report.rows[0].links.identity.fields = ["title", "facts.ein"];
      delete report.rows[0].fields["facts.ein"];
    },
    /cites facts\.ein, which this row does not carry/,
  );
});

test("impossible research counts are rejected", async () => {
  await assertRejectedReport(
    (report) => {
      report.coverage.investigations.organizations.verified = 3;
    },
    /verified \(3\) must not exceed checked \(2\)/,
  );
});

test("a report with rows but a non-data status is rejected", async () => {
  const broken = completeReport();
  broken.status = "empty";
  await withServer(
    () => Promise.resolve(json(broken)),
    async (server) => {
      const client = new PergamonClient({ baseUrl: server.url });
      await assert.rejects(() => client.ask(QUESTION), /cannot include result rows/);
    },
  );
});

test("the client timeout aborts a slow request", async () => {
  await withServer(
    () => new Promise(() => {}),
    async (server) => {
      const client = new PergamonClient({ baseUrl: server.url, timeoutMs: 100 });
      const started = Date.now();
      const error = await client.ask(QUESTION).then(
        () => assert.fail("expected a timeout"),
        (caught) => caught,
      );
      assert.ok(error instanceof PergamonTimeoutError);
      assert.equal(error.timeoutMs, 100);
      assert.ok(Date.now() - started < 5_000);
    },
  );
});

test("the caller's AbortSignal is propagated", async () => {
  await withServer(
    () => new Promise(() => {}),
    async (server) => {
      const client = new PergamonClient({ baseUrl: server.url });
      const controller = new AbortController();
      const pending = client.ask(QUESTION, { signal: controller.signal });
      setTimeout(() => controller.abort(), 50);
      const error = await pending.then(
        () => assert.fail("expected an abort"),
        (caught) => caught,
      );
      assert.equal(error.name, "AbortError");
    },
  );
});

test("an unreachable server raises a network error", async () => {
  const server = await startServer();
  const url = server.url;
  await server.close();
  const client = new PergamonClient({ baseUrl: url, timeoutMs: 2_000 });
  await assert.rejects(() => client.ask(QUESTION), PergamonNetworkError);
});

test("invalid local input fails before any request", async () => {
  await withServer(
    () => Promise.resolve(json(completeReport())),
    async (server) => {
      const client = new PergamonClient({ baseUrl: server.url });
      await assert.rejects(() => client.ask("   "), PergamonInputError);
      await assert.rejects(() => client.ask(QUESTION, { max_calls: 0 }), PergamonInputError);
      await assert.rejects(() => client.ask(QUESTION, { limit: 201 }), PergamonInputError);
      await assert.rejects(
        () => client.ask(QUESTION, { previous: { query_hash: "short", entries: {}, exhaustive: true } }),
        PergamonInputError,
      );
      assert.equal(server.state.count, 0);
    },
  );
});

test("ask forwards a previous snapshot and defaults the budget", async () => {
  await withServer(
    () => Promise.resolve(json(refreshedReport())),
    async (server) => {
      const client = new PergamonClient({ baseUrl: server.url });
      const report = await client.ask(QUESTION, { previous: snapshot() });
      assert.deepEqual(server.state.lastBody, {
        question: QUESTION,
        max_calls: 20,
        preview: false,
        fresh: false,
        previous: snapshot(),
      });
      assert.equal(client.changes(report).unchanged, 1);
    },
  );
});

test("an offline status cannot claim live sources", async () => {
  const broken = unsupportedReport();
  broken.sources = completeReport().sources;
  await withServer(
    () => Promise.resolve(json(broken)),
    async (server) => {
      const client = new PergamonClient({ baseUrl: server.url });
      await assert.rejects(() => client.ask(QUESTION), /cannot contain live sources/);
    },
  );
});

test("the recipe must agree and repeated record IDs cannot mask a conflicting citation", () => {
  const doc = completeReport();
  const records = doc.sources[0].records;
  records.unshift(structuredClone(records[0]));
  assert.doesNotThrow(() => parseReport(doc));
  records[0].title = "Another entity";
  assert.throws(() => parseReport(doc), /disagrees/);
  records.shift();
  doc.recipe.question = "Another question";
  assert.throws(() => parseReport(doc), /inconsistent recipe/);
});

// A saved report is replayed as-is: the guide's export step must not query
// anything, and must fail loudly rather than silently re-asking the question.
const ERROR_BODY = (code, message, details) =>
  JSON.stringify({
    success: false,
    request_id: "req-export",
    error: { code, message, ...(details === undefined ? {} : { details }) },
  });

function savedReport() {
  return parseReport(completeReport());
}

test("exportCsv posts the saved report and returns the cited CSV", async () => {
  const body = "row_key,title,research_status\n131684331,Ford Foundation,complete\n";
  const saved = savedReport();
  await withServer(
    () => Promise.resolve({ status: 200, contentType: "text/csv; charset=utf-8", body }),
    async (server) => {
      const client = new PergamonClient({ baseUrl: server.url });
      const exported = await client.exportCsv(saved);
      assert.equal(server.state.count, 1);
      assert.equal(server.state.lastPath, "/v1/ask/export");
      assert.deepEqual(server.state.lastBody, saved);
      assert.equal(exported, body);
    },
  );
});

test("exportCsv reports a saved report with no rows as a CSV error", async () => {
  const empty = parseReport(previewReport());
  await withServer(
    () =>
      Promise.resolve({
        status: 422,
        contentType: "application/json",
        body: ERROR_BODY("invalid_options", "No research rows to export."),
      }),
    async (server) => {
      const client = new PergamonClient({ baseUrl: server.url });
      const error = await client.exportCsv(empty).then(
        () => assert.fail("expected a CSV error"),
        (caught) => caught,
      );
      assert.ok(error instanceof PergamonCsvError);
      assert.equal(error.status, "preview");
      assert.equal(error.report.status, "preview");
      assert.match(error.message, /CSV export is unavailable/);
      assert.equal(server.state.lastPath, "/v1/ask/export");
      assert.equal(server.state.lastBody.status, "preview");
    },
  );
});

test("exportCsv refuses a locally tampered report without a request", async () => {
  const tampered = savedReport();
  tampered.rows[0].fields.title.value = "Ford Found.";
  await withServer(
    () => Promise.resolve({ status: 200, contentType: "text/csv", body: "row_key\n" }),
    async (server) => {
      const client = new PergamonClient({ baseUrl: server.url });
      await assert.rejects(
        () => client.exportCsv(tampered),
        (error) =>
          error instanceof PergamonInputError && /disagrees with "Ford Foundation"/.test(error.message),
      );
      assert.equal(server.state.count, 0);
    },
  );
});

test("exportCsv surfaces the server rejecting a report it cannot trust", async () => {
  await withServer(
    () =>
      Promise.resolve({
        status: 422,
        contentType: "application/json",
        body: ERROR_BODY("invalid_request", "Request validation failed", {
          errors: [{ location: ["body", "rows"], message: "Missing record or unsupported reference" }],
        }),
      }),
    async (server) => {
      const client = new PergamonClient({ baseUrl: server.url });
      const error = await client.exportCsv(savedReport()).then(
        () => assert.fail("expected an HTTP error"),
        (caught) => caught,
      );
      assert.ok(error instanceof PergamonHttpError);
      assert.equal(error.status, 422);
      assert.equal(error.code, "invalid_request");
      assert.match(error.message, /Missing record or unsupported reference/);
    },
  );
});

test("exportCsv rejects a 2xx answer that is not a cited table", async () => {
  await withServer(
    () => Promise.resolve(json(completeReport())),
    async (server) => {
      const client = new PergamonClient({ baseUrl: server.url });
      await assert.rejects(() => client.exportCsv(savedReport()), /Expected text\/csv from \/v1\/ask\/export/);
    },
  );

  await withServer(
    () => Promise.resolve({ status: 200, contentType: "text/csv", body: "  \n" }),
    async (server) => {
      const client = new PergamonClient({ baseUrl: server.url });
      await assert.rejects(() => client.exportCsv(savedReport()), /body was empty/);
    },
  );
});

test("exportCsv keeps the abort and timeout semantics of ask", async () => {
  await withServer(
    () => new Promise(() => {}),
    async (server) => {
      const client = new PergamonClient({ baseUrl: server.url, timeoutMs: 100 });
      const error = await client.exportCsv(savedReport()).then(
        () => assert.fail("expected a timeout"),
        (caught) => caught,
      );
      assert.ok(error instanceof PergamonTimeoutError);
      assert.equal(error.timeoutMs, 100);
    },
  );

  await withServer(
    () => new Promise(() => {}),
    async (server) => {
      const client = new PergamonClient({ baseUrl: server.url });
      const controller = new AbortController();
      controller.abort();
      const error = await client.exportCsv(savedReport(), { signal: controller.signal }).then(
        () => assert.fail("expected an abort"),
        (caught) => caught,
      );
      assert.equal(error.name, "AbortError");
      assert.equal(server.state.count, 0);
    },
  );
});

test("provider disclosure survives parsing and must cover every actual call", () => {
  const input = completeReport();
  assert.equal(parseReport(input).coverage.possible_providers, undefined);
  const ids = [...new Set(input.sources.map(s => s.call.provider)), "openmeteo"];
  input.coverage.possible_providers = ids;
  assert.deepEqual(parseReport(input).coverage.possible_providers, ids);
  input.coverage.possible_providers = [];
  assert.throws(() => parseReport(input), /outside the declared provider list/);
  input.coverage.possible_providers = ["bad name"];
  assert.throws(() => parseReport(input), /Invalid provider/);
});

test("partial coverage identifies unchecked keys without silently discarding or duplicating them", () => {
  const input = completeReport();
  const group = input.coverage.investigations.organizations;
  group.considered = 4;
  group.unchecked_keys = ["org-17", "org-18"];
  const saved = parseReport(input);
  assert.deepEqual(saved.coverage.investigations.organizations.unchecked_keys, group.unchecked_keys);
  for (const ids of [["org-17"], ["org-17", "org-17"]]) {
    group.unchecked_keys = ids;
    assert.throws(() => parseReport(input), /inconsistent unchecked keys/);
  }
});
