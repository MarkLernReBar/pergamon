/**
 * Packaged consumption example: install the `npm pack` tarball in a scratch
 * directory, copy this file there, and run it against a running Pergamon
 * server. It exercises a real named workflow end to end and checks that the
 * client's local validation agrees with the server's actual schemas.
 *
 *   mkdir /tmp/pergamon-smoke && cd /tmp/pergamon-smoke
 *   npm init -y
 *   npm install /path/to/pergamon-client-0.2.0.tgz
 *   cp /path/to/pergamon/clients/typescript/example/pack-consumer.mjs .
 *   PERGAMON_URL=http://127.0.0.1:8000 node pack-consumer.mjs
 *
 * Exit status 0 means every check passed. The erate and prospect `preview`
 * runs plan the calls offline and contact no publisher; the parity probes
 * compare the client's local refusals with the server's 422 answers for the
 * same bodies. Prospect refusal messages are server-owned wording, so those
 * probes check the status and code rather than the exact message.
 */

import assert from "node:assert/strict";
import process from "node:process";

let pergamon;
try {
  pergamon = await import("pergamon-client");
} catch {
  console.error("Install the package first: npm install ./pergamon-client-0.2.0.tgz");
  process.exit(1);
}

const { PergamonClient, PergamonInputError } = pergamon;
const baseUrl = process.env.PERGAMON_URL ?? "http://127.0.0.1:8000";
const client = new PergamonClient({ baseUrl });
const inputs = { state: "TX", funding_year: 2027, start_date: "2026-12-08", end_date: "2026-12-14" };

/** The server's own verdict for a raw request body, without the client. */
async function serverVerdict(body) {
  const response = await fetch(`${baseUrl}/v1/workflows/run`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
  });
  const payload = await response.json();
  const first = payload?.error?.details?.errors?.[0]?.message;
  return { status: response.status, code: payload?.error?.code, message: first };
}

// 1. The server publishes the workflow directory and this client parses it.
// The directory grows as workflows land; the client must know every id in it.
const infos = await client.listWorkflows();
assert.ok(infos.length >= 13, `the directory lists at least 13 workflows (found ${infos.length})`);
const erate = infos.find((info) => info.id === "erate");
assert.ok(erate, "the directory includes erate");
assert.equal(erate.input_schema?.properties?.funding_year?.minimum, 2016);
assert.equal(erate.input_schema?.properties?.page?.minimum, 1);
// The server serializes its example through pydantic, so the defaulted
// `page: 1` is part of the published example the client must accept.
assert.deepEqual(erate.example.inputs, { ...inputs, page: 1 });
const prospect = infos.find((info) => info.id === "prospect");
assert.ok(prospect, "the directory includes prospect");
assert.equal(prospect.input_schema?.properties?.query?.minLength, 2);
assert.equal(prospect.input_schema?.properties?.location?.minLength, 2);
assert.deepEqual(prospect.input_schema?.properties?.mode?.enum, ["company", "market", "new_licenses", "moves"]);
// parseWorkflowInfos already validated prospect's example with this client's
// own parser, so the recipe constraints hold for the published example too.

// 2. A real workflow run in preview: planned, typed, no sources contacted.
const plan = await client.runWorkflow({ workflow: "erate", inputs, preview: true });
assert.equal(plan.status, "preview");
assert.ok(plan.calls.length >= 1, "a preview lists its starting calls");
assert.equal(plan.sources.length, 0);
assert.equal(plan.rows.length, 0);
console.log(`erate preview plans ${plan.calls.length} starting call(s) on ${baseUrl}`);

// 2b. A prospect preview: planned offline, no publishers contacted.
const prospectInputs = { query: "Neighborhood bakery", location: "Chicago, IL" };
const prospectPlan = await client.runWorkflow({ workflow: "prospect", inputs: prospectInputs, preview: true });
assert.equal(prospectPlan.status, "preview");
assert.ok(prospectPlan.calls.length >= 1, "a preview lists its starting calls");
assert.equal(prospectPlan.sources.length, 0);
assert.equal(prospectPlan.rows.length, 0);
console.log(`prospect preview plans ${prospectPlan.calls.length} starting call(s) on ${baseUrl}`);

// 3. Parity: whatever this client refuses locally, the server refuses with
//    422 invalid_request and the matching schema message — checked against
//    the running server itself.
const refusals = [
  ["reversed dates", { ...inputs, start_date: "2026-12-14", end_date: "2026-12-08" },
    "start_date must not follow end_date"],
  ["funding_year below 2016", { ...inputs, funding_year: 2015 },
    "greater than or equal to 2016"],
  ["page above 10000", { ...inputs, page: 10001 },
    "less than or equal to 10000"],
  ["end_date 9999-12-31", { ...inputs, end_date: "9999-12-31" },
    "less than 9999-12-31"],
];
for (const [label, broken, serverMessage] of refusals) {
  await assert.rejects(
    client.runWorkflow({ workflow: "erate", inputs: broken, preview: true }),
    (error) => error instanceof PergamonInputError,
    `the client must refuse ${label} locally`,
  );
  const verdict = await serverVerdict({ workflow: "erate", inputs: broken, preview: true });
  assert.equal(verdict.status, 422, `the server must also refuse ${label}`);
  assert.equal(verdict.code, "invalid_request");
  assert.match(verdict.message ?? "", new RegExp(serverMessage.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")));
  console.log(`parity ok: ${label} refused locally and by the server (422 invalid_request)`);
}

// 3b. Prospect parity: the mode-dependent bounds are refused locally and by
// the server. The server's message wording is its own, so only the status and
// code are checked here.
const prospectRefusals = [
  ["an anchor outside company mode", { ...prospectInputs, mode: "market", website: "https://acme.example" }],
  ["a date window in market mode", { query: "plumbers", location: "Austin, TX", mode: "market", start_date: "2026-12-08", end_date: "2026-12-14" }],
  ["a date window in company mode", { ...prospectInputs, start_date: "2026-12-08", end_date: "2026-12-14" }],
  ["new_licenses without both dates", { ...prospectInputs, mode: "new_licenses", start_date: "2026-12-08" }],
  ["moves outside Chicago", { query: "electricians", location: "Denver, CO", mode: "moves", start_date: "2026-12-08", end_date: "2026-12-14" }],
];
for (const [label, broken] of prospectRefusals) {
  await assert.rejects(
    client.runWorkflow({ workflow: "prospect", inputs: broken, preview: true }),
    (error) => error instanceof PergamonInputError,
    `the client must refuse ${label} locally`,
  );
  const verdict = await serverVerdict({ workflow: "prospect", inputs: broken, preview: true });
  assert.equal(verdict.status, 422, `the server must also refuse ${label}`);
  assert.equal(verdict.code, "invalid_request");
  console.log(`prospect parity ok: ${label} refused locally and by the server (422 invalid_request)`);
}

console.log(`PASS: pergamon-client@${process.env.npm_package_version ?? "0.2.0"} works from this install`);
