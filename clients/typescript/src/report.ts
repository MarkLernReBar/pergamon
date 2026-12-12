import { PergamonResponseError } from "./errors.js";
import {
  boolAt,
  boolOrDefault,
  intAt,
  jsonValueAt,
  listAt,
  literalAt,
  mapAt,
  maybeAt,
  objectAt,
  stringAt,
} from "./parse.js";
import type {
  AskRequest,
  Changes,
  Confidence,
  Coverage,
  ErrorDetail,
  ExecuteRequest,
  Fact,
  IdentityLink,
  IdentityStatus,
  Investigation,
  Page,
  SourceRecord,
  RecordCall,
  Report,
  ReportStatus,
  Row,
  Snapshot,
  SourceProvenance,
  SourceResult,
  SourceStatus,
} from "./types.js";

const REPORT_STATUSES: readonly ReportStatus[] = [
  "complete",
  "partial",
  "failed",
  "empty",
  "clarify",
  "unsupported",
  "preview",
];

const CONFIDENCES: readonly Confidence[] = ["direct", "corroborated", "candidate"];

const IDENTITY_STATUSES: readonly IdentityStatus[] = ["match", "unresolved", "different"];

const SOURCE_STATUSES: readonly SourceStatus[] = ["ready", "ok", "empty", "error"];

const SOURCE_SCOPES: readonly ("recent_submissions")[] = ["recent_submissions"];

export function isReportStatus(value: unknown): value is ReportStatus {
  return REPORT_STATUSES.some((candidate) => candidate === value);
}

export function parseReportStatus(value: unknown, path = "report.status"): ReportStatus {
  return literalAt(value, path, REPORT_STATUSES);
}

export function parseSnapshot(value: unknown, path = "snapshot"): Snapshot {
  const source = objectAt(value, path);
  const queryHash = stringAt(source["query_hash"], `${path}.query_hash`);
  if (!/^[a-f0-9]{64}$/.test(queryHash)) {
    throw new PergamonResponseError(
      `Invalid response at ${path}.query_hash: expected a 64-character lowercase hex digest`,
    );
  }
  return {
    query_hash: queryHash,
    entries: mapAt(source["entries"], `${path}.entries`, (item, itemPath) => {
      const digest = stringAt(item, itemPath);
      if (!/^[a-f0-9]{64}$/.test(digest)) {
        throw new PergamonResponseError(
          `Invalid response at ${itemPath}: expected a 64-character lowercase hex digest`,
        );
      }
      return digest;
    }),
    exhaustive: boolAt(source["exhaustive"], `${path}.exhaustive`),
  };
}

function parseAskRequest(value: unknown, path: string): AskRequest {
  const source = objectAt(value, path);
  const request: AskRequest = {
    question: stringAt(source["question"], `${path}.question`, { min: 1, max: 300 }),
    max_calls: intAt(source["max_calls"], `${path}.max_calls`, { min: 1, max: 60 }),
    preview: boolOrDefault(source["preview"], `${path}.preview`, false),
    fresh: boolOrDefault(source["fresh"], `${path}.fresh`, false),
  };
  const limit = maybeAt(source["limit"], `${path}.limit`, (item, itemPath) =>
    intAt(item, itemPath, { min: 1, max: 200 }),
  );
  if (limit !== undefined) {
    request.limit = limit;
  }
  const previous = maybeAt(source["previous"], `${path}.previous`, parseSnapshot);
  if (previous !== undefined) {
    request.previous = previous;
  }
  return request;
}

function parseExecuteRequest(value: unknown, path: string): ExecuteRequest {
  const source = objectAt(value, path);
  const call: ExecuteRequest = {
    provider: stringAt(source["provider"], `${path}.provider`, { min: 1 }),
    capability: stringAt(source["capability"], `${path}.capability`, { min: 1 }),
    options: mapAt(source["options"] ?? {}, `${path}.options`, jsonValueAt),
  };
  const ttl = maybeAt(source["cache_ttl_seconds"], `${path}.cache_ttl_seconds`, (item, itemPath) =>
    intAt(item, itemPath, { min: 0, max: 604_800 }),
  );
  if (ttl !== undefined) {
    call.cache_ttl_seconds = ttl;
  }
  return call;
}

function parseRecordCall(value: unknown, path: string): RecordCall {
  const call: RecordCall = parseExecuteRequest(value, path);
  const source = objectAt(value, path);
  const doi = maybeAt(source["require_doi"], `${path}.require_doi`, (item, itemPath) =>
    stringAt(item, itemPath, { min: 1, max: 300 }),
  );
  if (doi !== undefined) {
    call.require_doi = doi;
  }
  const title = maybeAt(source["match_title"], `${path}.match_title`, (item, itemPath) =>
    stringAt(item, itemPath, { min: 1, max: 300 }),
  );
  if (title !== undefined) {
    call.match_title = title;
  }
  const start = maybeAt(source["start"], `${path}.start`, (item, itemPath) =>
    intAt(item, itemPath, { min: 0 }),
  );
  if (start !== undefined) {
    call.start = start;
  }
  return call;
}

function parseFact(value: unknown, path: string): Fact {
  const source = objectAt(value, path);
  return {
    value: jsonValueAt(source["value"], `${path}.value`),
    source: intAt(source["source"], `${path}.source`, { min: 0 }),
    record_id: stringAt(source["record_id"], `${path}.record_id`, { min: 1 }),
    path: stringAt(source["path"], `${path}.path`, { min: 1 }),
    confidence: literalAt(source["confidence"], `${path}.confidence`, CONFIDENCES),
  };
}

function parseIdentityLink(value: unknown, path: string): IdentityLink {
  const source = objectAt(value, path);
  const fields = listAt(source["fields"], `${path}.fields`, (item, itemPath) =>
    stringAt(item, itemPath, { min: 1 }),
  );
  if (fields.length < 2) {
    throw new PergamonResponseError(
      `Invalid response at ${path}.fields: an identity decision needs at least two cited fields`,
    );
  }
  return {
    status: literalAt(source["status"], `${path}.status`, IDENTITY_STATUSES),
    reason: stringAt(source["reason"], `${path}.reason`, { min: 1 }),
    fields,
  };
}

function parseRow(value: unknown, path: string): Row {
  const source = objectAt(value, path);
  const fields = mapAt(source["fields"], `${path}.fields`, parseFact);
  if (Object.keys(fields).length === 0) {
    throw new PergamonResponseError(`Invalid response at ${path}.fields: expected at least one fact`);
  }
  return {
    key: stringAt(source["key"], `${path}.key`, { min: 1, max: 1000 }),
    fields,
    gaps: mapAt(source["gaps"] ?? {}, `${path}.gaps`, (item, itemPath) =>
      stringAt(item, itemPath, { min: 1 }),
    ),
    conflicts: mapAt(source["conflicts"] ?? {}, `${path}.conflicts`, (item, itemPath) =>
      listAt(item, itemPath, parseFact),
    ),
    links: mapAt(source["links"] ?? {}, `${path}.links`, parseIdentityLink),
  };
}

function parseChanges(value: unknown, path: string): Changes {
  const source = objectAt(value, path);
  const keys = (name: string): string[] =>
    listAt(source[name], `${path}.${name}`, (item, itemPath) => stringAt(item, itemPath));
  return {
    added: keys("added"),
    changed: keys("changed"),
    removed: keys("removed"),
    unobserved: keys("unobserved"),
    unchanged: intAt(source["unchanged"], `${path}.unchanged`, { min: 0 }),
  };
}

function parseInvestigation(value: unknown, path: string): Investigation {
  const source = objectAt(value, path);
  return {
    universe: stringAt(source["universe"], `${path}.universe`, { min: 1 }),
    considered: intAt(source["considered"], `${path}.considered`, { min: 0 }),
    checked: intAt(source["checked"], `${path}.checked`, { min: 0 }),
    verified: intAt(source["verified"], `${path}.verified`, { min: 0 }),
  };
}

function parseCoverage(value: unknown, path: string): Coverage {
  const source = objectAt(value, path);
  const coverage: Coverage = {
    scope: stringAt(source["scope"], `${path}.scope`, { min: 1 }),
    exhaustive: boolOrDefault(source["exhaustive"], `${path}.exhaustive`, false),
    limitations: listAt(source["limitations"] ?? [], `${path}.limitations`, (item, itemPath) =>
      stringAt(item, itemPath),
    ),
    investigations: mapAt(
      source["investigations"] ?? {},
      `${path}.investigations`,
      parseInvestigation,
    ),
  };
  const total = maybeAt(source["total"], `${path}.total`, (item, itemPath) =>
    intAt(item, itemPath, { min: 0 }),
  );
  if (total !== undefined) {
    coverage.total = total;
  }
  return coverage;
}

function parseErrorDetail(value: unknown, path: string): ErrorDetail {
  const source = objectAt(value, path);
  const detail: ErrorDetail = {
    code: stringAt(source["code"], `${path}.code`, { min: 1 }),
    message: stringAt(source["message"], `${path}.message`, { min: 1 }),
    retryable: boolOrDefault(source["retryable"], `${path}.retryable`, false),
  };
  const upstreamStatus = maybeAt(
    source["upstream_status"],
    `${path}.upstream_status`,
    (item, itemPath) => intAt(item, itemPath, { min: 100, max: 599 }),
  );
  if (upstreamStatus !== undefined) {
    detail.upstream_status = upstreamStatus;
  }
  const details = maybeAt(source["details"], `${path}.details`, jsonValueAt);
  if (details !== undefined) {
    detail.details = details;
  }
  const retryAfter = maybeAt(
    source["retry_after_seconds"],
    `${path}.retry_after_seconds`,
    (item, itemPath) => intAt(item, itemPath, { min: 0 }),
  );
  if (retryAfter !== undefined) {
    detail.retry_after_seconds = retryAfter;
  }
  return detail;
}

function parsePage(value: unknown, path: string): Page {
  const source = objectAt(value, path);
  const page: Page = {};
  const cursor = maybeAt(source["next_cursor"], `${path}.next_cursor`, (item, itemPath) =>
    stringAt(item, itemPath),
  );
  if (cursor !== undefined) {
    page.next_cursor = cursor;
  }
  const total = maybeAt(source["total"], `${path}.total`, (item, itemPath) =>
    intAt(item, itemPath, { min: 0 }),
  );
  if (total !== undefined) {
    page.total = total;
  }
  return page;
}

function parseProvenance(value: unknown, path: string): SourceProvenance {
  const source = objectAt(value, path);
  const provenance: SourceProvenance = {
    source_urls: listAt(source["source_urls"], `${path}.source_urls`, (item, itemPath) =>
      stringAt(item, itemPath, { min: 1 }),
    ),
    fetched_at: stringAt(source["fetched_at"], `${path}.fetched_at`, { min: 1 }),
    upstream_status: intAt(source["upstream_status"], `${path}.upstream_status`, {
      min: 100,
      max: 599,
    }),
    cache_hit: boolOrDefault(source["cache_hit"], `${path}.cache_hit`, false),
    parser_version: stringAt(
      source["parser_version"] ?? "1",
      `${path}.parser_version`,
      { min: 1 },
    ),
  };
  const license = maybeAt(source["license"], `${path}.license`, (item, itemPath) =>
    stringAt(item, itemPath),
  );
  if (license !== undefined) {
    provenance.license = license;
  }
  const attribution = maybeAt(source["attribution"], `${path}.attribution`, (item, itemPath) =>
    stringAt(item, itemPath),
  );
  if (attribution !== undefined) {
    provenance.attribution = attribution;
  }
  return provenance;
}

function parseRecord(value: unknown, path: string): SourceRecord {
  const source = objectAt(value, path);
  const record: SourceRecord = {
    id: stringAt(source["id"], `${path}.id`, { min: 1 }),
    kind: stringAt(source["kind"], `${path}.kind`, { min: 1 }),
    title: stringAt(source["title"], `${path}.title`),
    identifiers: mapAt(source["identifiers"] ?? {}, `${path}.identifiers`, (item, itemPath) =>
      stringAt(item, itemPath),
    ),
    facts: mapAt(source["facts"] ?? {}, `${path}.facts`, jsonValueAt),
    shortened: listAt(source["shortened"] ?? [], `${path}.shortened`, (item, itemPath) =>
      stringAt(item, itemPath),
    ),
    related: listAt(source["related"] ?? [], `${path}.related`, parseExecuteRequest),
  };
  const url = maybeAt(source["url"], `${path}.url`, (item, itemPath) =>
    stringAt(item, itemPath, { min: 1 }),
  );
  if (url !== undefined) {
    record.url = url;
  }
  const detail = maybeAt(source["detail"], `${path}.detail`, parseExecuteRequest);
  if (detail !== undefined) {
    record.detail = detail;
  }
  return record;
}

function parseSourceResult(value: unknown, path: string): SourceResult {
  const source = objectAt(value, path);
  const result: SourceResult = {
    call: parseRecordCall(source["call"], `${path}.call`),
    status: literalAt(source["status"], `${path}.status`, SOURCE_STATUSES),
    excluded: intAt(source["excluded"] ?? 0, `${path}.excluded`, { min: 0 }),
    records: listAt(source["records"] ?? [], `${path}.records`, parseRecord),
  };
  const error = maybeAt(source["error"], `${path}.error`, parseErrorDetail);
  if (error !== undefined) {
    result.error = error;
  }
  const provenance = maybeAt(source["provenance"], `${path}.provenance`, parseProvenance);
  if (provenance !== undefined) {
    result.provenance = provenance;
  }
  const elapsed = maybeAt(source["elapsed_ms"], `${path}.elapsed_ms`, (item, itemPath) =>
    intAt(item, itemPath, { min: 0 }),
  );
  if (elapsed !== undefined) {
    result.elapsed_ms = elapsed;
  }
  const page = maybeAt(source["page"], `${path}.page`, parsePage);
  if (page !== undefined) {
    result.page = page;
  }
  const pageRecords = maybeAt(source["page_records"], `${path}.page_records`, (item, itemPath) =>
    intAt(item, itemPath, { min: 0 }),
  );
  if (pageRecords !== undefined) {
    result.page_records = pageRecords;
  }
  const matched = maybeAt(source["matched_records"], `${path}.matched_records`, (item, itemPath) =>
    intAt(item, itemPath, { min: 0 }),
  );
  if (matched !== undefined) {
    result.matched_records = matched;
  }
  const limitations = maybeAt(source["limitations"], `${path}.limitations`, (item, itemPath) =>
    stringAt(item, itemPath),
  );
  if (limitations !== undefined) {
    result.limitations = limitations;
  }
  if (source["scope"] !== undefined && source["scope"] !== null) {
    result.scope = literalAt(source["scope"], `${path}.scope`, SOURCE_SCOPES);
  }
  const nextCall = maybeAt(source["next_call"], `${path}.next_call`, parseRecordCall);
  if (nextCall !== undefined) {
    result.next_call = nextCall;
  }
  return result;
}

function verifyCitations(rows: readonly Row[], path: string, sourceCount: number): void {
  rows.forEach((row, index) => {
    const cells: Fact[] = [...Object.values(row.fields)];
    for (const conflict of Object.values(row.conflicts)) {
      cells.push(...conflict);
    }
    for (const cell of cells) {
      if (cell.source >= sourceCount) {
        throw new PergamonResponseError(
          `Invalid response at ${path}[${index}]: citation source index ${cell.source} is outside report.sources (${sourceCount})`,
        );
      }
    }
  });
}

/** Validate a wire report, including the citation indexes the public types promise. */
export function parseReport(value: unknown, path = "report"): Report {
  const source = objectAt(value, path);
  const status = parseReportStatus(source["status"], `${path}.status`);
  const sources = listAt(source["sources"], `${path}.sources`, parseSourceResult);
  const rows = listAt(source["rows"] ?? [], `${path}.rows`, parseRow);
  verifyCitations(rows, `${path}.rows`, sources.length);
  const hasRows = status === "complete" || status === "partial";
  if (hasRows && rows.length === 0) {
    throw new PergamonResponseError(
      `Invalid response at ${path}: a ${status} report must include at least one row`,
    );
  }
  if (!hasRows && rows.length > 0) {
    throw new PergamonResponseError(
      `Invalid response at ${path}: a ${status} report cannot include result rows`,
    );
  }
  if (
    (status === "preview" || status === "clarify" || status === "unsupported") &&
    sources.length > 0
  ) {
    throw new PergamonResponseError(
      `Invalid response at ${path}: a ${status} report cannot contain live sources`,
    );
  }
  const report: Report = {
    status,
    question: stringAt(source["question"], `${path}.question`, { min: 1 }),
    guidance: stringAt(source["guidance"], `${path}.guidance`),
    recipe: parseAskRequest(source["recipe"], `${path}.recipe`),
    calls: listAt(source["calls"] ?? [], `${path}.calls`, parseRecordCall),
    alternatives: listAt(source["alternatives"] ?? [], `${path}.alternatives`, parseRecordCall),
    sources,
    rows,
    coverage: parseCoverage(source["coverage"], `${path}.coverage`),
  };
  const snapshot = maybeAt(source["snapshot"], `${path}.snapshot`, parseSnapshot);
  if (snapshot !== undefined) {
    report.snapshot = snapshot;
  }
  const changes = maybeAt(source["changes"], `${path}.changes`, parseChanges);
  if (changes !== undefined) {
    report.changes = changes;
  }
  return report;
}
