import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createServer } from "node:http";
import { test } from "node:test";

import {
  PergamonClient,
  PergamonCsvError,
  PergamonHttpError,
  PergamonInputError,
  PergamonResponseError,
  PergamonWorkflowCsvError,
  parseWorkflowInfos,
  parseWorkflowReport,
  parseWorkflowRequest,
} from "../dist/index.js";

const DOI = "10.1038/nature12373";
const DIGEST = "c".repeat(64);
const FINGERPRINT = "d".repeat(64);
const CALL = {
  provider: "crossref",
  capability: "works.get",
  options: { doi: DOI },
  require_doi: DOI,
};

const REQUEST = { workflow: "paper", inputs: { doi: DOI }, limit: 5 };

function recipe(overrides = {}) {
  return { ...REQUEST, preview: false, fresh: false, ...overrides };
}

function coverage() {
  return { scope: "Papers matching one DOI", exhaustive: true, limitations: [], investigations: {} };
}

function source() {
  return {
    call: CALL,
    status: "ok",
    provenance: {
      source_urls: [`https://api.crossref.org/works/${DOI}`],
      fetched_at: "2026-01-02T03:04:05Z",
      upstream_status: 200,
      cache_hit: false,
      parser_version: "1",
    },
    excluded: 0,
    records: [
      {
        id: DOI,
        kind: "publication",
        title: "Nanometre-scale thermometry",
        identifiers: { doi: DOI },
        facts: { year: 2013 },
        shortened: [],
        related: [],
      },
    ],
  };
}

function completeReport() {
  return {
    status: "complete",
    guidance: "Answered with cited public records.",
    recipe: recipe(),
    conditional: ["Reads the open-access copy when Crossref lists one."],
    calls: [CALL],
    alternatives: [],
    sources: [source()],
    rows: [
      {
        key: DOI,
        fields: {
          title: {
            value: "Nanometre-scale thermometry",
            source: 0,
            record_id: DOI,
            path: "title",
            confidence: "direct",
          },
          year: { value: 2013, source: 0, record_id: DOI, path: "facts.year", confidence: "direct" },
        },
        gaps: {},
        conflicts: {},
        links: {},
      },
    ],
    coverage: coverage(),
    snapshot: { query_hash: DIGEST, entries: { [DOI]: FINGERPRINT }, exhaustive: true },
  };
}

function previewReport() {
  return {
    status: "preview",
    guidance: "Planned offline.",
    recipe: recipe({ preview: true }),
    conditional: [],
    calls: [CALL],
    alternatives: [],
    sources: [],
    rows: [],
    coverage: coverage(),
  };
}

function emptyReport() {
  return { ...previewReport(), status: "empty", recipe: recipe(), sources: [{ ...source(), status: "empty", records: [] }] };
}

function info() {
  return {
    id: "paper",
    title: "Paper by DOI",
    scope: "One publication",
    limitations: ["Citation counts differ by index."],
    input_schema: { type: "object", properties: { doi: { type: "string" } }, required: ["doi"] },
    example: { workflow: "paper", inputs: { doi: DOI }, limit: 5, preview: true, fresh: false },
  };
}

function json(body, status = 200) {
  return { status, contentType: "application/json; charset=utf-8", body: JSON.stringify(body) };
}

function problem(code, message, status = 422) {
  return json({ success: false, request_id: "req-wf", error: { code, message, retryable: false } }, status);
}

async function withServer(handler, run) {
  const state = { calls: [] };
  const server = createServer((request, response) => {
    let raw = "";
    request.setEncoding("utf8");
    request.on("data", (chunk) => (raw += chunk));
    request.on("end", () => {
      state.calls.push({
        method: request.method,
        path: request.url,
        accept: request.headers.accept,
        contentType: request.headers["content-type"],
        body: raw === "" ? null : JSON.parse(raw),
      });
      const result = handler(state.calls.at(-1));
      response.writeHead(result.status ?? 200, { "content-type": result.contentType ?? "application/json" });
      response.end(result.body ?? "");
    });
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  try {
    const client = new PergamonClient({ baseUrl: `http://127.0.0.1:${server.address().port}` });
    return await run(client, state);
  } finally {
    server.closeAllConnections();
    await new Promise((done) => server.close(done));
  }
}

test("listWorkflows issues a body-less GET and parses the recipe directory", async () => {
  await withServer(
    () => json([info()]),
    async (client, state) => {
      const workflows = await client.listWorkflows();
      assert.equal(workflows[0].id, "paper");
      assert.equal(workflows[0].example.workflow, "paper");
      assert.deepEqual(state.calls[0], {
        method: "GET",
        path: "/v1/workflows",
        accept: "application/json",
        contentType: undefined,
        body: null,
      });
    },
  );
});

test("listWorkflows rejects an unknown id, a mismatched example and duplicates", async () => {
  const cases = [
    [{ ...info(), id: "weather" }, /expected one of company/],
    [{ ...info(), id: "market" }, /expected a market request, found paper/],
    [{ ...info(), input_schema: [] }, /input_schema: expected an object/],
    [{ ...info(), example: { workflow: "paper", inputs: { doi: DOI }, extra: 1 } }, /unexpected field "extra"/],
  ];
  for (const [bad, pattern] of cases) {
    await withServer(
      () => json([bad]),
      async (client) => assert.rejects(() => client.listWorkflows(), (e) => e instanceof PergamonResponseError && pattern.test(e.message)),
    );
  }
  await withServer(
    () => json([info(), info()]),
    async (client) => assert.rejects(() => client.listWorkflows(), /duplicate workflow id/),
  );
  await withServer(
    () => json({ workflows: [] }),
    async (client) => assert.rejects(() => client.listWorkflows(), /expected an array/),
  );
});

test("runWorkflow posts the typed request and returns a cited report", async () => {
  await withServer(
    () => json(completeReport()),
    async (client, state) => {
      const report = await client.runWorkflow({ workflow: "paper", inputs: { doi: ` ${DOI} ` }, limit: 5 });
      assert.deepEqual(state.calls[0].body, { workflow: "paper", inputs: { doi: DOI }, limit: 5 });
      assert.equal(state.calls[0].path, "/v1/workflows/run");
      assert.equal(state.calls[0].method, "POST");
      assert.equal(report.status, "complete");
      assert.equal(report.recipe.workflow, "paper");
      assert.equal(report.rows[0].fields.year.value, 2013);
      assert.equal(report.conditional.length, 1);
    },
  );
});

test("a preview request returns typed starting calls with no sources or rows", async () => {
  await withServer(
    () => json(previewReport()),
    async (client, state) => {
      const report = await client.runWorkflow({ workflow: "paper", inputs: { doi: DOI }, preview: true });
      assert.equal(state.calls[0].body.preview, true);
      assert.equal(report.status, "preview");
      assert.deepEqual(report.sources, []);
      assert.deepEqual(report.rows, []);
      assert.equal(report.calls[0].provider, "crossref");
      assert.equal(report.calls[0].require_doi, DOI);
    },
  );
});

test("a preview that carries sources, rows or no starting calls is rejected", () => {
  const withSource = { ...previewReport(), sources: [source()] };
  assert.throws(() => parseWorkflowReport(withSource), /cannot contain live sources/);
  const withRows = { ...completeReport(), status: "preview", recipe: recipe({ preview: true }) };
  assert.throws(() => parseWorkflowReport(withRows), /cannot (include result rows|contain live sources)/);
  const noCalls = { ...previewReport(), calls: [] };
  assert.throws(() => parseWorkflowReport(noCalls), /must list its starting calls/);
  const untyped = { ...previewReport(), calls: [{ provider: "crossref" }] };
  assert.throws(() => parseWorkflowReport(untyped), /calls\[0\]\.capability/);
});

test("the report status is limited to preview, empty, complete, partial and failed", () => {
  for (const status of ["clarify", "unsupported", "ok"]) {
    assert.throws(() => parseWorkflowReport({ ...previewReport(), status }), /expected one of preview, empty, complete, partial, failed/);
  }
  for (const status of ["empty", "failed"]) {
    const parsed = parseWorkflowReport({ ...emptyReport(), status });
    assert.equal(parsed.status, status);
  }
  assert.throws(() => parseWorkflowReport({ ...completeReport(), status: "failed" }), /cannot include result rows/);
  assert.throws(() => parseWorkflowReport({ ...completeReport(), rows: [] }), /must include at least one row/);
});

// Case X5: a source that answered in part. Case X7: an answer from a file that was read earlier.
test("a report keeps the failed reads and the oldest read of a source", () => {
  const holed = completeReport();
  Object.assign(holed.sources[0].provenance, { failed_reads: 2, oldest_read_at: "2026-12-20T00:00:00Z" });
  const parsed = parseWorkflowReport(holed).sources[0].provenance;
  assert.equal(parsed.failed_reads, 2);
  assert.equal(parsed.oldest_read_at, "2026-12-20T00:00:00Z");

  const refused = { retry_helps: false, check_settings: ["PERGAMON_SOCRATA_APP_TOKEN"] };
  Object.assign(holed.sources[0].provenance, refused);
  const keyed = parseWorkflowReport(holed).sources[0].provenance;
  assert.equal(keyed.retry_helps, false);
  assert.deepEqual(keyed.check_settings, ["PERGAMON_SOCRATA_APP_TOKEN"]);

  Object.assign(holed.sources[0].provenance, { failed_reads: 0, oldest_read_at: null });
  const whole = parseWorkflowReport(holed).sources[0].provenance;
  assert.equal(whole.failed_reads, 0);
  assert.ok(!("oldest_read_at" in whole));
  // An older server sends neither, and that says nothing.
  const older = parseWorkflowReport(completeReport()).sources[0].provenance;
  assert.ok(!("failed_reads" in older) && !("oldest_read_at" in older));

  holed.sources[0].provenance.failed_reads = -1;
  assert.throws(() => parseWorkflowReport(holed), /provenance\.failed_reads/);
});

test("workflow reports reuse the evidence checks of question reports", () => {
  const disagree = completeReport();
  disagree.rows[0].fields.title.value = "Another title";
  assert.throws(() => parseWorkflowReport(disagree), /disagrees with/);

  const outside = completeReport();
  outside.rows[0].fields.title.source = 3;
  assert.throws(() => parseWorkflowReport(outside), /outside report\.sources/);

  const failedSource = completeReport();
  failedSource.sources[0].status = "error";
  assert.throws(() => parseWorkflowReport(failedSource), /not a record from a verified source/);

  const duplicate = completeReport();
  duplicate.rows.push(structuredClone(duplicate.rows[0]));
  assert.throws(() => parseWorkflowReport(duplicate), /duplicate row identity/);

  const undeclared = completeReport();
  undeclared.coverage.possible_providers = ["openalex"];
  assert.throws(() => parseWorkflowReport(undeclared), /outside the declared provider list/);
});

test("a report needs a valid typed recipe", () => {
  assert.throws(() => parseWorkflowReport({ ...completeReport(), recipe: undefined }), /recipe: expected an object/);
  assert.throws(
    () => parseWorkflowReport({ ...completeReport(), recipe: { workflow: "ask", inputs: {} } }),
    /recipe\.workflow: expected one of/,
  );
  assert.throws(
    () => parseWorkflowReport({ ...completeReport(), recipe: { workflow: "paper", inputs: { doi: "" } } }),
    /recipe\.inputs\.doi/,
  );
});

test("a run answered with another workflow or the wrong preview status is rejected", async () => {
  const other = {
    ...completeReport(),
    recipe: recipe({ workflow: "market", inputs: { activity: "56.10A", department: "75" } }),
  };
  await withServer(
    () => json(other),
    async (client) => assert.rejects(() => client.runWorkflow(REQUEST), /Requested the paper workflow but the report is for market/),
  );
  await withServer(
    () => json(completeReport()),
    async (client) =>
      assert.rejects(() => client.runWorkflow({ ...REQUEST, preview: true }), /preview request returned a complete report/),
  );
  await withServer(
    () => json(previewReport()),
    async (client) => assert.rejects(() => client.runWorkflow(REQUEST), /run request returned a preview report/),
  );
});

test("invalid requests fail locally with PergamonInputError and send nothing", async () => {
  const bad = [
    [{ workflow: "ask", inputs: {} }, /workflow: expected one of/],
    [{ workflow: "paper", inputs: { doi: DOI, extra: true } }, /unexpected field "extra"/],
    [{ workflow: "paper", inputs: { doi: "   " } }, /text of length 1\.\.300/],
    [{ workflow: "paper", inputs: { doi: DOI }, limit: 21 }, /limit: expected an integer in 1\.\.20/],
    [{ workflow: "paper", inputs: { doi: DOI }, limit: 1.5 }, /limit: expected an integer/],
    [{ workflow: "paper", inputs: { doi: DOI }, preview: "yes" }, /preview: expected a boolean/],
    [{ workflow: "paper", inputs: { doi: DOI }, previous: { query_hash: "x", entries: {}, exhaustive: true } }, /64-character/],
    [{ workflow: "paper", inputs: { doi: DOI }, answer: 1 }, /unexpected field "answer"/],
    [{ workflow: "company", inputs: {} }, /use an LEI alone/],
    [{ workflow: "company", inputs: { lei: "5493001KJTIIGC8Y1R12", legal_name: "Acme" } }, /use an LEI alone/],
    [{ workflow: "company", inputs: { lei: "5493001KJTIIGC8Y1R12", jurisdiction: "US" } }, /use an LEI alone/],
    [{ workflow: "company", inputs: { lei: "short" } }, /inputs\.lei/],
    [{ workflow: "company", inputs: { legal_name: "Acme", jurisdiction: "us" } }, /inputs\.jurisdiction/],
    [{ workflow: "market", inputs: { activity: "5610A", department: "75" } }, /inputs\.activity/],
    [{ workflow: "market", inputs: { activity: "56.10A", department: "99" } }, /inputs\.department/],
    [{ workflow: "market", inputs: { activity: "56.10A", department: "75", page: 0 } }, /inputs\.page/],
    [{ workflow: "hiring", inputs: { provider: "workday", board: "acme" } }, /inputs\.provider/],
    [{ workflow: "hiring", inputs: { provider: "lever", board: "a b" } }, /inputs\.board/],
    [{ workflow: "spending", inputs: { start_date: "2024-01-01", end_date: "2024-02-01" } }, /keyword or recipient/],
    [{ workflow: "spending", inputs: { keyword: "bridge", start_date: "2024-03-01", end_date: "2024-02-01" } }, /must not follow/],
    [{ workflow: "spending", inputs: { keyword: "bridge", start_date: "2024-02-30", end_date: "2024-03-01" } }, /not a calendar date/],
    [{ workflow: "financials", inputs: { source: "sec", cik: "123", concept: "Revenues", unit: "USD" } }, /inputs\.form/],
    [{ workflow: "financials", inputs: { source: "sec", cik: "123", concept: "Revenues", unit: "USD", form: "10-K", taxonomy: "gaap" } }, /inputs\.taxonomy/],
    [{ workflow: "licenses", inputs: { site: "mars", query: "plumber" } }, /inputs\.site/],
    [{ workflow: "licenses", inputs: { site: "austin", query: "plumber", offset: -1 } }, /inputs\.offset/],
    [{ workflow: "prospect", inputs: { query: "Coffee", location: "Chicago, IL", page: 2 } }, /inputs\.page/],
    [{ workflow: "prospect", inputs: { query: "A", location: "Chicago, IL" } }, /inputs\.query/],
    [{ workflow: "prospect", inputs: { query: "plumbers", location: "D" } }, /inputs\.location/],
    [{ workflow: "prospect", inputs: { query: "plumbers", location: "Chicago, IL", mode: "wholesale" } }, /inputs\.mode/],
    [{ workflow: "prospect", inputs: { query: "plumbers", location: "Chicago, IL", mode: "market", website: "https://acme.example" } }, /website and phone require the company mode/],
    [{ workflow: "prospect", inputs: { query: "plumbers", location: "Chicago, IL", mode: "new_licenses", phone: "+1 312 555 0100", start_date: "2026-01-01", end_date: "2026-03-31" } }, /website and phone require the company mode/],
    [{ workflow: "prospect", inputs: { query: "plumbers", location: "Chicago, IL", mode: "company", start_date: "2026-01-01", end_date: "2026-03-31" } }, /require the new_licenses or moves mode/],
    [{ workflow: "prospect", inputs: { query: "plumbers", location: "Austin, TX", mode: "market", start_date: "2026-01-01", end_date: "2026-03-31" } }, /require the new_licenses or moves mode/],
    [{ workflow: "prospect", inputs: { query: "plumbers", location: "Chicago, IL", mode: "moves" } }, /must both be present for moves/],
    [{ workflow: "prospect", inputs: { query: "plumbers", location: "Chicago, IL", mode: "new_licenses", start_date: "2026-01-01" } }, /must both be present for new_licenses/],
    [{ workflow: "prospect", inputs: { query: "plumbers", location: "Chicago, IL", mode: "new_licenses", start_date: "2026-03-01", end_date: "2026-02-01" } }, /invalid prospect date window/],
    [{ workflow: "prospect", inputs: { query: "plumbers", location: "Chicago, IL", mode: "new_licenses", start_date: "2026-01-01", end_date: "9999-12-31" } }, /invalid prospect date window/],
    [{ workflow: "prospect", inputs: { query: "plumbers", location: "Chicago, IL", mode: "new_licenses", start_date: "2026-02-30", end_date: "2026-03-01" } }, /not a calendar date/],
    [{ workflow: "prospect", inputs: { query: "plumbers", location: "Denver, CO", mode: "moves", start_date: "2026-01-01", end_date: "2026-03-31" } }, /requires the location Chicago, IL/],
    [{ workflow: "prospect", inputs: { query: "plumbers", location: "Chicago, IL", website: "   " } }, /inputs\.website/],
    [{ workflow: "prospect", inputs: { query: "plumbers", location: "Chicago, IL", extra: true } }, /unexpected field "extra"/],
    [{ workflow: "monitor", inputs: { calls: [] } }, /expected 1\.\.20 calls/],
    [{ workflow: "monitor", inputs: { calls: [{ provider: "crossref" }] } }, /calls\[0\]\.capability/],
    [null, /request: expected an object/],
  ];
  await withServer(
    () => json(completeReport()),
    async (client, state) => {
      for (const [request, pattern] of bad) {
        await assert.rejects(
          () => client.runWorkflow(request),
          (error) => error instanceof PergamonInputError && pattern.test(error.message),
          JSON.stringify(request),
        );
      }
      assert.equal(state.calls.length, 0);
    },
  );
});

test("every workflow accepts its documented inputs and normalizes surrounding whitespace", () => {
  const monitorCall = { provider: "crossref", capability: "works.get", options: {} };
  const valid = [
    { workflow: "company", inputs: { lei: "5493001KJTIIGC8Y1R12" } },
    { workflow: "company", inputs: { legal_name: " Acme Corp ", jurisdiction: "US-DE" } },
    { workflow: "company", inputs: { cik: "0000320193", source: "edgar-snapshot" } },
    { workflow: "market", inputs: { activity: "56.10A", department: "2A", page: 2 } },
    { workflow: "hiring", inputs: { provider: "greenhouse", board: "acme", title: "engineer" } },
    { workflow: "spending", inputs: { recipient: "Acme", start_date: "2024-01-01", end_date: "2024-12-31", page: 3 } },
    { workflow: "spending", inputs: { keyword: "bridge", recipient: "Acme", start_date: "2024-02-29", end_date: "2024-02-29" } },
    { workflow: "financials", inputs: { source: "edgar-snapshot", cik: "320193", taxonomy: "ifrs-full", concept: "Revenues", unit: "USD", form: "10-K" } },
    { workflow: "paper", inputs: { doi: `https://doi.org/${DOI}` }, limit: 20, preview: true, fresh: true },
    { workflow: "licenses", inputs: { site: "los-angeles", query: "plumber", industry: "trades", offset: 25 } },
    { workflow: "prospect", inputs: { query: " Acme Cafe ", location: " Chicago, IL ", website: "https://acme.example", phone: "+1 312 555 0100" } },
    { workflow: "prospect", inputs: { query: "electricians", location: "chicago, il", mode: "new_licenses", start_date: "2026-01-01", end_date: "2026-03-31" } },
    { workflow: "monitor", inputs: { calls: [monitorCall] } },
  ];
  for (const request of valid) {
    const parsed = parseWorkflowRequest(request);
    assert.equal(parsed.workflow, request.workflow);
  }
  assert.equal(parseWorkflowRequest(valid[1]).inputs.legal_name, "Acme Corp");
  const prospect = parseWorkflowRequest(valid[10]);
  assert.equal(prospect.inputs.query, "Acme Cafe");
  assert.equal(prospect.inputs.location, "Chicago, IL");
  assert.equal(prospect.inputs.mode, undefined);
});

test("a workflow snapshot must identify the rows returned in the report", () => {
  const changed = completeReport();
  changed.snapshot.entries = { unrelated: FINGERPRINT };
  assert.throws(() => parseWorkflowReport(changed), /snapshot.*returned rows/);
});

test("refreshWorkflow reuses the recipe, previous snapshot and a fresh fetch", async () => {
  const saved = parseWorkflowReport(completeReport());
  const refreshed = { ...completeReport(), changes: { added: [], changed: [], removed: [], unobserved: [], unchanged: 1 } };
  await withServer(
    () => json(refreshed),
    async (client, state) => {
      const report = await client.refreshWorkflow(saved);
      assert.equal(state.calls[0].path, "/v1/workflows/run");
      assert.deepEqual(state.calls[0].body, {
        workflow: "paper",
        inputs: { doi: DOI },
        limit: 5,
        preview: false,
        fresh: true,
        previous: saved.snapshot,
      });
      assert.equal(report.changes.unchanged, 1);
    },
  );
});

test("refreshWorkflow refuses a report without a snapshot or a refreshable status, locally", async () => {
  const noSnapshot = completeReport();
  delete noSnapshot.snapshot;
  const failed = { ...emptyReport(), status: "failed", snapshot: completeReport().snapshot };
  await withServer(
    () => json(completeReport()),
    async (client, state) => {
      for (const report of [parseWorkflowReport(noSnapshot), parseWorkflowReport(failed), parseWorkflowReport(previewReport())]) {
        await assert.rejects(
          () => client.refreshWorkflow(report),
          (error) => error instanceof PergamonInputError && /needs a prior result with a snapshot/.test(error.message),
        );
      }
      const tampered = parseWorkflowReport(completeReport());
      tampered.rows[0].fields.year.value = 1999;
      await assert.rejects(
        () => client.refreshWorkflow(tampered),
        (error) => error instanceof PergamonInputError && /refreshWorkflow requires a report read by this client/.test(error.message),
      );
      assert.equal(state.calls.length, 0);
    },
  );
});

test("a snapshot the server rejects for another recipe surfaces as an HTTP error", async () => {
  await withServer(
    () => problem("invalid_request", "A refresh requires the original workflow, inputs and limit."),
    async (client) => {
      const error = await client.refreshWorkflow(parseWorkflowReport(completeReport())).then(
        () => assert.fail("expected an HTTP error"),
        (caught) => caught,
      );
      assert.ok(error instanceof PergamonHttpError);
      assert.equal(error.status, 422);
      assert.equal(error.code, "invalid_request");
      assert.match(error.message, /original workflow, inputs and limit/);
    },
  );
});

test("workflowCsv posts the saved report and returns text/csv", async () => {
  const csv = "row_key,title\n10.1038/nature12373,Nanometre-scale thermometry\n";
  await withServer(
    () => ({ status: 200, contentType: "text/csv; charset=utf-8", body: csv }),
    async (client, state) => {
      const text = await client.workflowCsv(parseWorkflowReport(completeReport()));
      assert.equal(text, csv);
      assert.equal(state.calls[0].path, "/v1/workflows/export");
      assert.equal(state.calls[0].accept, "text/csv");
      assert.equal(state.calls[0].body.status, "complete");
      assert.equal(state.calls[0].body.recipe.workflow, "paper");
    },
  );
});

test("workflowCsv reports a saved report without rows as a workflow CSV error", async () => {
  await withServer(
    () => problem("invalid_options", "No research rows to export."),
    async (client, state) => {
      const error = await client.workflowCsv(parseWorkflowReport(emptyReport())).then(
        () => assert.fail("expected a CSV error"),
        (caught) => caught,
      );
      assert.ok(error instanceof PergamonWorkflowCsvError);
      assert.ok(!(error instanceof PergamonCsvError));
      assert.equal(error.status, "empty");
      assert.equal(error.report.recipe.workflow, "paper");
      assert.equal(state.calls[0].path, "/v1/workflows/export");
    },
  );
});

test("workflowCsv rejects tampering locally and a non-CSV or empty 2xx answer", async () => {
  const tampered = parseWorkflowReport(completeReport());
  tampered.rows[0].fields.title.value = "Edited";
  await withServer(
    () => ({ status: 200, contentType: "text/csv", body: "row_key\n" }),
    async (client, state) => {
      await assert.rejects(
        () => client.workflowCsv(tampered),
        (error) => error instanceof PergamonInputError && /workflowCsv requires a report read by this client/.test(error.message),
      );
      assert.equal(state.calls.length, 0);
    },
  );
  const saved = parseWorkflowReport(completeReport());
  await withServer(
    () => json(completeReport()),
    async (client) => assert.rejects(() => client.workflowCsv(saved), /Expected text\/csv from \/v1\/workflows\/export/),
  );
  await withServer(
    () => ({ status: 200, contentType: "text/csv", body: " \n" }),
    async (client) => assert.rejects(() => client.workflowCsv(saved), /body was empty/),
  );
});

test("workflow HTTP errors use the same structured error contract as ask", async () => {
  await withServer(
    () =>
      json(
        {
          success: false,
          request_id: "req-9",
          error: {
            code: "invalid_request",
            message: "Request validation failed",
            retryable: false,
            details: { errors: [{ location: ["body", "inputs", "doi"], message: "Supply a DOI or doi.org link." }] },
          },
        },
        422,
      ),
    async (client) => {
      const error = await client.runWorkflow({ workflow: "paper", inputs: { doi: "not-a-doi" } }).then(
        () => assert.fail("expected an HTTP error"),
        (caught) => caught,
      );
      assert.ok(error instanceof PergamonHttpError);
      assert.equal(error.requestId, "req-9");
      assert.match(error.message, /Supply a DOI or doi\.org link/);
    },
  );
  await withServer(
    () => ({ status: 404, contentType: "application/json", body: JSON.stringify({ detail: "Not Found" }) }),
    async (client) => assert.rejects(() => client.listWorkflows(), (e) => e instanceof PergamonHttpError && e.status === 404),
  );
});

test("non-JSON and malformed 2xx bodies are rejected as response errors", async () => {
  await withServer(
    () => ({ status: 200, contentType: "text/html", body: "<html></html>" }),
    async (client) => assert.rejects(() => client.runWorkflow(REQUEST), /Expected application\/json from \/v1\/workflows\/run/),
  );
  await withServer(
    () => ({ status: 200, contentType: "application/json", body: "not json" }),
    async (client) => assert.rejects(() => client.listWorkflows(), /not valid JSON/),
  );
  await withServer(
    () => json({ ...completeReport(), question: "stray" }),
    async (client) => assert.doesNotReject(() => client.runWorkflow(REQUEST)),
  );
});

test("the client parses the server's published workflow directory, examples included", () => {
  const directory = JSON.parse(readFileSync(new URL("../../../docs/assets/workflows.json", import.meta.url), "utf8"));
  const infos = parseWorkflowInfos(directory, "workflows");
  assert.deepEqual(
    infos.map((info) => info.id),
    [
      "company",
      "market",
      "hiring",
      "spending",
      "financials",
      "paper",
      "licenses",
      "growth-signals",
      "counterparty-risk",
      "property-risk",
      "monitor",
      "erate",
      "prospect",
    ],
  );
  for (const info of infos) {
    const example = parseWorkflowRequest(info.example, "example");
    assert.equal(example.workflow, info.id);
  }
  const risk = infos.find((info) => info.id === "property-risk");
  assert.equal(typeof risk.example.inputs.latitude, "number");
  assert.equal(typeof risk.example.inputs.state, "string");
  const growth = infos.find((info) => info.id === "growth-signals");
  assert.equal(typeof growth.example.inputs.name, "string");
  const counterparty = infos.find((info) => info.id === "counterparty-risk");
  assert.match(counterparty.example.inputs.carrier_usdot, /^\d{1,8}$/);
});

test("listWorkflows accepts a prospect entry and rejects a broken prospect example", async () => {
  const schema = {
    type: "object",
    properties: { query: { type: "string", minLength: 2 }, location: { type: "string", minLength: 2 } },
    required: ["query", "location"],
  };
  await withServer(
    () =>
      json([
        {
          id: "prospect",
          title: "Business prospects",
          scope: "Public directory prospects",
          limitations: ["A directory listing is not outreach permission."],
          input_schema: schema,
          example: { workflow: "prospect", inputs: { query: "Acme Cafe", location: "Chicago, IL" }, limit: 5, preview: true, fresh: false },
        },
      ]),
    async (client) => {
      const infos = await client.listWorkflows();
      assert.equal(infos[0].id, "prospect");
      assert.equal(infos[0].example.inputs.query, "Acme Cafe");
    },
  );
  await withServer(
    () =>
      json([
        {
          id: "prospect",
          title: "Business prospects",
          scope: "Public directory prospects",
          limitations: [],
          input_schema: schema,
          example: { workflow: "prospect", inputs: { query: "Acme Cafe", location: "Chicago, IL", mode: "market", website: "https://acme.example" } },
        },
      ]),
    async (client) => assert.rejects(() => client.listWorkflows(), (e) => e instanceof PergamonResponseError && /website and phone require the company mode/.test(e.message)),
  );
});

test("newer workflows accept their documented inputs and refuse broken ones", async () => {
  const growth = { workflow: "growth-signals", inputs: { name: " Spirit Aero ", license_type: "AIRREF" } };
  assert.equal(parseWorkflowRequest(growth).inputs.name, "Spirit Aero");
  assert.equal(parseWorkflowRequest({ workflow: "growth-signals", inputs: { name: "Acme" } }).inputs.license_type, undefined);
  assert.equal(
    parseWorkflowRequest({ workflow: "counterparty-risk", inputs: { carrier_usdot: "1234567", name: "Acme Freight" } }).inputs.name,
    "Acme Freight",
  );
  const property = parseWorkflowRequest({
    workflow: "property-risk",
    inputs: { latitude: 29.76, longitude: -95.37, state: "TX", event_type: "hurricane" },
  });
  assert.equal(property.inputs.year, undefined);
  assert.equal(
    parseWorkflowRequest({ workflow: "property-risk", inputs: { latitude: 29, longitude: -95, year: 2026, state: "tx" } }).inputs.year,
    2026,
  );
  const erate = parseWorkflowRequest({
    workflow: "erate",
    inputs: { state: " TX ", funding_year: 2026, start_date: "2026-01-01", end_date: "2026-12-31", page: 2 },
  });
  assert.equal(erate.inputs.state, "TX");
  assert.equal(erate.inputs.page, 2);
  assert.equal(
    parseWorkflowRequest({ workflow: "erate", inputs: { state: "TX", funding_year: 2026, start_date: "2026-01-01", end_date: "2026-12-31" } }).inputs.page,
    undefined,
  );
  const bad = [
    [{ workflow: "growth-signals", inputs: { name: "A" } }, /inputs\.name/],
    [{ workflow: "growth-signals", inputs: { name: "Acme", license_type: "air ref" } }, /inputs\.license_type/],
    [{ workflow: "counterparty-risk", inputs: { carrier_usdot: "12345678901", name: "Acme" } }, /inputs\.carrier_usdot/],
    [{ workflow: "counterparty-risk", inputs: { carrier_usdot: "123", name: "A" } }, /inputs\.name/],
    [{ workflow: "property-risk", inputs: { latitude: 91, longitude: 0, state: "TX" } }, /inputs\.latitude/],
    [{ workflow: "property-risk", inputs: { latitude: 0, longitude: -181, state: "TX" } }, /inputs\.longitude/],
    [{ workflow: "property-risk", inputs: { latitude: 0, longitude: 0, year: 1949, state: "TX" } }, /inputs\.year/],
    [{ workflow: "erate", inputs: { state: "tx", funding_year: 2026, start_date: "2026-01-01", end_date: "2026-12-31" } }, /inputs\.state/],
    [{ workflow: "erate", inputs: { state: "TEX", funding_year: 2026, start_date: "2026-01-01", end_date: "2026-12-31" } }, /inputs\.state/],
    [{ workflow: "erate", inputs: { state: "TX", funding_year: 2026.5, start_date: "2026-01-01", end_date: "2026-12-31" } }, /inputs\.funding_year/],
    [{ workflow: "erate", inputs: { state: "TX", funding_year: 2026, start_date: "2026-02-30", end_date: "2026-12-31" } }, /not a calendar date/],
    [{ workflow: "erate", inputs: { state: "TX", funding_year: 2026, start_date: "2026-01-01", end_date: "2026-12-31", page: 0 } }, /inputs\.page/],
    [{ workflow: "erate", inputs: { state: "TX", funding_year: 2026, start_date: "2026-01-01", end_date: "2026-12-31", extra: true } }, /unexpected field "extra"/],
  ];
  for (const [request, pattern] of bad) {
    assert.throws(() => parseWorkflowRequest(request), pattern, JSON.stringify(request));
  }
  await withServer(
    () =>
      json({
        ...completeReport(),
        recipe: {
          workflow: "erate",
          inputs: { state: "TX", funding_year: 2026, start_date: "2026-01-01", end_date: "2026-12-31" },
          limit: 5,
          preview: false,
          fresh: false,
        },
      }),
    async (client, state) => {
      const valid = {
        workflow: "erate",
        inputs: { state: "TX", funding_year: 2026, start_date: "2026-01-01", end_date: "2026-12-31" },
      };
      const report = await client.runWorkflow(valid);
      assert.deepEqual(state.calls[0].body.inputs, valid.inputs);
      assert.equal(report.recipe.workflow, "erate");
      await assert.rejects(
        () => client.runWorkflow({ ...valid, inputs: { ...valid.inputs, page: 0 } }),
        (error) => error instanceof PergamonInputError && /inputs\.page/.test(error.message),
      );
      assert.equal(state.calls.length, 1);
    },
  );
});

test("prospect anchors follow the mode, and the run and report paths accept the workflow", async () => {
  const anchored = parseWorkflowRequest({
    workflow: "prospect",
    inputs: { query: " Acme Cafe ", location: " Chicago, IL ", website: "https://acme.example", phone: "+1 312 555 0100" },
  });
  assert.equal(anchored.inputs.query, "Acme Cafe");
  assert.equal(anchored.inputs.location, "Chicago, IL");
  assert.equal(anchored.inputs.website, "https://acme.example");
  assert.equal(anchored.inputs.phone, "+1 312 555 0100");
  // An explicit null anchor or date bound means absence, like the hiring description.
  const cleared = parseWorkflowRequest({
    workflow: "prospect",
    inputs: { query: "Acme Cafe", location: "Chicago, IL", website: null, phone: null, start_date: null, end_date: null },
  });
  assert.equal("website" in cleared.inputs, false);
  assert.equal("start_date" in cleared.inputs, false);
  const events = parseWorkflowRequest({
    workflow: "prospect",
    inputs: { query: "electricians", location: "CHICAGO, IL", mode: "new_licenses", start_date: "2026-01-01", end_date: "2026-03-31" },
  });
  assert.equal(events.inputs.location, "CHICAGO, IL");
  assert.equal(events.inputs.start_date, "2026-01-01");
  assert.equal(events.inputs.end_date, "2026-03-31");

  const inputs = { query: "Acme Cafe", location: "Chicago, IL", website: "https://acme.example" };
  const recipe = { workflow: "prospect", inputs, limit: 5, preview: false, fresh: false };
  await withServer(
    () => json({ ...completeReport(), recipe }),
    async (client, state) => {
      const report = await client.runWorkflow({ workflow: "prospect", inputs, limit: 5 });
      assert.deepEqual(state.calls[0].body.inputs, inputs);
      assert.equal(report.recipe.workflow, "prospect");
      assert.equal(parseWorkflowReport({ ...completeReport(), recipe }).recipe.inputs.website, "https://acme.example");
    },
  );
  await withServer(
    () => json({ ...previewReport(), recipe: { ...recipe, preview: true } }),
    async (client, state) => {
      const report = await client.runWorkflow({ workflow: "prospect", inputs, preview: true });
      assert.equal(state.calls[0].body.preview, true);
      assert.equal(report.status, "preview");
      assert.deepEqual(report.sources, []);
      assert.deepEqual(report.rows, []);
      assert.ok(report.calls.length >= 1);
    },
  );
});

test("hiring descriptions and monitor match descriptions may be present, absent or null", async () => {
  const described = parseWorkflowRequest({
    workflow: "hiring",
    inputs: { provider: "lever", board: "acme", title: "engineer", description: " Satellite ground software " },
  });
  assert.equal(described.inputs.description, "Satellite ground software");
  const cleared = parseWorkflowRequest({
    workflow: "hiring",
    inputs: { provider: "lever", board: "acme", description: null },
  });
  assert.equal("description" in cleared.inputs, false);
  assert.equal(
    "match_description" in parseWorkflowRequest({
      workflow: "monitor",
      inputs: { calls: [{ provider: "crossref", capability: "works.get", options: {}, match_description: null }] },
    }).inputs.calls[0],
    false,
  );
  assert.equal(
    parseWorkflowRequest({
      workflow: "monitor",
      inputs: { calls: [{ provider: "crossref", capability: "works.get", options: {}, match_description: "survey" }] },
    }).inputs.calls[0].match_description,
    "survey",
  );
  assert.throws(
    () =>
      parseWorkflowRequest({
        workflow: "hiring",
        inputs: { provider: "lever", board: "acme", description: "   " },
      }),
    /inputs\.description/,
  );
  await withServer(
    () =>
      json({
        ...completeReport(),
        recipe: {
          workflow: "hiring",
          inputs: { provider: "lever", board: "acme", description: "satellite" },
          limit: 5,
          preview: false,
          fresh: false,
        },
      }),
    async (client, state) => {
      const report = await client.runWorkflow({
        workflow: "hiring",
        inputs: { provider: "lever", board: "acme", description: "satellite" },
      });
      assert.deepEqual(state.calls[0].body.inputs, { provider: "lever", board: "acme", description: "satellite" });
      assert.equal(report.recipe.workflow, "hiring");
    },
  );
});

test("a report whose recipe uses a newer workflow parses through the report path", () => {
  const report = { ...completeReport(), snapshot: undefined };
  delete report.snapshot;
  report.recipe = {
    workflow: "erate",
    inputs: { state: "TX", funding_year: 2026, start_date: "2026-01-01", end_date: "2026-12-31" },
    limit: 5,
    preview: false,
    fresh: false,
  };
  const parsed = parseWorkflowReport(report);
  assert.equal(parsed.recipe.workflow, "erate");
  assert.equal(parsed.recipe.inputs.state, "TX");
});
