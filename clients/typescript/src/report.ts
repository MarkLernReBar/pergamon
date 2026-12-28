import { PergamonResponseError } from "./errors.js";
import {
  boolAt,
  boolOrDefault,
  intAt,
  isRecord,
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
  CitedTable,
  Confidence,
  Coverage,
  ErrorDetail,
  ExecuteRequest,
  Fact,
  IdentityLink,
  IdentityStatus,
  Investigation,
  JsonValue,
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

/** Record fields a fact may cite by name. Anything else needs `facts.*` / `identifiers.*`. */
const ADDRESSABLE_FIELDS = new Set(["id", "kind", "title", "url", "identifiers"]);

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
  const entries = mapAt(source["entries"], `${path}.entries`, (item, itemPath) => {
    const digest = stringAt(item, itemPath);
    if (!/^[a-f0-9]{64}$/.test(digest)) {
      throw new PergamonResponseError(
        `Invalid response at ${itemPath}: expected a 64-character lowercase hex digest`,
      );
    }
    return digest;
  });
  const keys = Object.keys(entries);
  for (const key of keys) {
    if (key.length < 1 || key.length > 1000) {
      throw new PergamonResponseError(
        `Invalid response at ${path}.entries: row key ${JSON.stringify(key.slice(0, 40))} must be 1..1000 characters`,
      );
    }
  }
  if (keys.length > 1000) {
    throw new PergamonResponseError(
      `Invalid response at ${path}.entries: expected at most 1000 rows, found ${keys.length}`,
    );
  }
  return {
    query_hash: queryHash,
    entries,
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

export function parseRecordCall(value: unknown, path: string): RecordCall {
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
  const description = maybeAt(source["match_description"], `${path}.match_description`, (item, itemPath) =>
    stringAt(item, itemPath, { min: 1, max: 300 }),
  );
  if (description !== undefined) {
    call.match_description = description;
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
  const links = mapAt(source["links"] ?? {}, `${path}.links`, parseIdentityLink);
  for (const [name, link] of Object.entries(links)) {
    const cited = link.fields.map((field) => ({ field, cell: fields[field] }));
    const absent = cited.find((entry) => entry.cell === undefined);
    if (absent !== undefined) {
      throw new PergamonResponseError(
        `Invalid response at ${path}.links.${name}: identity decision cites ${absent.field}, which this row does not carry`,
      );
    }
    const records = new Set(cited.map((entry) => `${entry.cell?.source}:${entry.cell?.record_id}`));
    if (records.size < 2) {
      throw new PergamonResponseError(
        `Invalid response at ${path}.links.${name}: an identity decision needs fields from two records`,
      );
    }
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
    links,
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
  const investigation: Investigation = {
    universe: stringAt(source["universe"], `${path}.universe`, { min: 1 }),
    considered: intAt(source["considered"], `${path}.considered`, { min: 0 }),
    checked: intAt(source["checked"], `${path}.checked`, { min: 0 }),
    verified: intAt(source["verified"], `${path}.verified`, { min: 0 }),
  };
  if (!(investigation.verified <= investigation.checked && investigation.checked <= investigation.considered)) {
    throw new PergamonResponseError(
      `Invalid response at ${path}: verified (${investigation.verified}) must not exceed checked (${investigation.checked}) or considered (${investigation.considered})`,
    );
  }
  if (source["unchecked_keys"] != null) {
    const keys = listAt(source["unchecked_keys"], `${path}.unchecked_keys`, (item, itemPath) =>
      stringAt(item, itemPath, { min: 1 }),
    );
    if (keys.length !== investigation.considered - investigation.checked || new Set(keys).size !== keys.length) {
      throw new PergamonResponseError(`Invalid response at ${path}: inconsistent unchecked keys`);
    }
    investigation.unchecked_keys = keys;
  }
  return investigation;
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
  if (source["possible_providers"] != null) {
    coverage.possible_providers = listAt(
      source["possible_providers"], `${path}.possible_providers`, (item, itemPath) => {
        const id = stringAt(item, itemPath, { min: 1 });
        if (!/^[a-z0-9][a-z0-9-]{0,119}$/.test(id)) {
          throw new PergamonResponseError(`Invalid provider at ${itemPath}`);
        }
        return id;
      },
    );
  }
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
  const oldest = maybeAt(source["oldest_read_at"], `${path}.oldest_read_at`, (item, itemPath) =>
    stringAt(item, itemPath, { min: 1 }),
  );
  if (oldest !== undefined) {
    provenance.oldest_read_at = oldest;
  }
  const failed = maybeAt(source["failed_reads"], `${path}.failed_reads`, (item, itemPath) =>
    intAt(item, itemPath, { min: 0 }),
  );
  if (failed !== undefined) {
    provenance.failed_reads = failed;
  }
  const helps = maybeAt(source["retry_helps"], `${path}.retry_helps`, boolAt);
  if (helps !== undefined) {
    provenance.retry_helps = helps;
  }
  const wrong = maybeAt(source["check_settings"], `${path}.check_settings`, (item, itemPath) =>
    listAt(item, itemPath, (name, namePath) => stringAt(name, namePath, { min: 1 })),
  );
  if (wrong !== undefined) {
    provenance.check_settings = wrong;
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
  if (source["incomplete"] !== undefined) {
    result.incomplete = boolAt(source["incomplete"], `${path}.incomplete`);
  }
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
  if (source["unsearched"] !== undefined) {
    result.unsearched = intAt(source["unsearched"], `${path}.unsearched`, { min: 0 });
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
  const notShown = maybeAt(source["not_shown"], `${path}.not_shown`, (item, itemPath) => {
    const left = objectAt(item, itemPath);
    const more = maybeAt(left["more"], `${itemPath}.more`, (count, countPath) =>
      intAt(count, countPath, { min: 0 }),
    );
    return {
      names: listAt(left["names"], `${itemPath}.names`, (name, namePath) =>
        stringAt(name, namePath),
      ),
      read: stringAt(left["read"], `${itemPath}.read`),
      ...(more === undefined ? {} : { more }),
    };
  });
  if (notShown !== undefined) {
    result.not_shown = notShown;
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

type CitedRecord = Record<string, JsonValue>;

function describe(value: JsonValue | undefined, limit = 80): string {
  const text = JSON.stringify(value) ?? String(value);
  return text.length > limit ? `${text.slice(0, limit - 1)}…` : text;
}

/** Compare JSON values, keeping arrays, objects, booleans and strings apart. */
function sameJsonValue(left: JsonValue | undefined, right: JsonValue | undefined): boolean {
  if (Array.isArray(left) || Array.isArray(right)) {
    if (!Array.isArray(left) || !Array.isArray(right) || left.length !== right.length) {
      return false;
    }
    return left.every((item, index) => sameJsonValue(item, right[index]));
  }
  if (isRecord(left) || isRecord(right)) {
    if (!isRecord(left) || !isRecord(right)) {
      return false;
    }
    const keys = Object.keys(left);
    if (keys.length !== Object.keys(right).length) {
      return false;
    }
    return keys.every(
      (key) => Object.hasOwn(right, key) && sameJsonValue(left[key], right[key]),
    );
  }
  if (typeof left !== typeof right) {
    return false;
  }
  return left === right;
}

/**
 * Resolve a cited path inside a compact record.
 *
 * The server's rule is one level below a group, so `facts.name` is a key of
 * `facts` while `facts.name.parts` is the literal key `name.parts` and usually
 * does not exist. Named fields such as `title` are addressable as-is.
 */
function citedValue(record: CitedRecord, path: string): { found: boolean; value?: JsonValue } {
  const addressable = path.startsWith("facts.") || path.startsWith("identifiers.");
  if (!addressable && !ADDRESSABLE_FIELDS.has(path)) {
    return { found: false };
  }
  const group = path.includes(".") ? path.slice(0, path.indexOf(".")) : path;
  const rest = path.includes(".") ? path.slice(path.indexOf(".") + 1) : "";
  if (addressable && !rest) return { found: false };
  const container = record[group];
  const value = rest === "" ? container : isRecord(container) ? container[rest] : undefined;
  if (value === undefined || value === null) {
    return { found: false };
  }
  return { found: true, value };
}

/**
 * Check every cited cell against the record it names.
 *
 * Evidence counts only from a source that answered 2xx with a URL and is
 * marked `ok`, so a row cannot be backed by a failed or empty lookup. The
 * cited value must equal the record's own value; otherwise the report is
 * rejected instead of showing a fact its source does not contain.
 */
function verifyCitations(rows: readonly Row[], path: string, sources: readonly SourceResult[]): void {
  const records = new Map<string, CitedRecord[]>();
  for (const [index, sourceResult] of sources.entries()) {
    const verified =
      sourceResult.status === "ok" &&
      sourceResult.provenance !== undefined &&
      sourceResult.provenance.source_urls.length > 0 &&
      sourceResult.provenance.upstream_status >= 200 &&
      sourceResult.provenance.upstream_status < 300;
    if (!verified) {
      continue;
    }
    for (const record of sourceResult.records) {
      const compact: CitedRecord = { id: record.id, kind: record.kind, title: record.title };
      if (record.url !== undefined) {
        compact["url"] = record.url;
      }
      compact["identifiers"] = { ...record.identifiers };
      compact["facts"] = { ...record.facts };
      const key = `${index}:${record.id}`;
      const matches = records.get(key) ?? [];
      matches.push(compact);
      records.set(key, matches);
    }
  }
  rows.forEach((row, index) => {
    const cells: Array<[string, Fact]> = Object.entries(row.fields).map(([field, cell]) => [
      `fields.${field}`,
      cell,
    ]);
    for (const [field, conflict] of Object.entries(row.conflicts)) {
      conflict.forEach((cell, position) => {
        cells.push([`conflicts.${field}[${position}]`, cell]);
      });
    }
    for (const [label, cell] of cells) {
      const cellPath = `${path}[${index}].${label}`;
      if (cell.source >= sources.length) {
        throw new PergamonResponseError(
          `Invalid response at ${cellPath}: citation source index ${cell.source} is outside report.sources (${sources.length})`,
        );
      }
      const matches = records.get(`${cell.source}:${cell.record_id}`);
      if (matches === undefined) {
        throw new PergamonResponseError(
          `Invalid response at ${cellPath}: record ${describe(cell.record_id)} of source ${cell.source} is not a record from a verified source`,
        );
      }
      for (const record of matches) {
        const cited = citedValue(record, cell.path);
        if (!cited.found) {
          throw new PergamonResponseError(
            `Invalid response at ${cellPath}: path ${describe(cell.path)} is not addressable in the cited record`,
          );
        }
        if (!sameJsonValue(cell.value, cited.value)) {
          throw new PergamonResponseError(
            `Invalid response at ${cellPath}: cited value ${describe(cell.value)} disagrees with ${describe(cited.value)} in the cited record`,
          );
        }
      }
    }
  });
}

/**
 * Validate the evidence shared by every cited table: statuses, sources, rows,
 * citation indexes and values, offline emptiness and the provider list.
 * `statuses` is the set this contract may return.
 */
export function parseCitedTable<S extends ReportStatus>(
  source: Record<string, unknown>,
  path: string,
  statuses: readonly S[],
): CitedTable<S> {
  const status = literalAt(source["status"], `${path}.status`, statuses);
  const sources = listAt(source["sources"], `${path}.sources`, parseSourceResult);
  const rows = listAt(source["rows"] ?? [], `${path}.rows`, parseRow);
  verifyCitations(rows, `${path}.rows`, sources);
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
  const table: CitedTable<S> = {
    status,
    guidance: stringAt(source["guidance"], `${path}.guidance`),
    calls: listAt(source["calls"] ?? [], `${path}.calls`, parseRecordCall),
    alternatives: listAt(source["alternatives"] ?? [], `${path}.alternatives`, parseRecordCall),
    sources,
    rows,
    coverage: parseCoverage(source["coverage"], `${path}.coverage`),
  };
  if (new Set(rows.map((row) => row.key)).size !== rows.length) {
    throw new PergamonResponseError(`Invalid response at ${path}: duplicate row identity`);
  }
  const allowed = table.coverage.possible_providers;
  if (allowed && sources.some((s) => !allowed.includes(s.call.provider))) {
    throw new PergamonResponseError(`Invalid response at ${path}: source outside the declared provider list`);
  }
  const snapshot = maybeAt(source["snapshot"], `${path}.snapshot`, parseSnapshot);
  if (snapshot !== undefined) {
    table.snapshot = snapshot;
  }
  const changes = maybeAt(source["changes"], `${path}.changes`, parseChanges);
  if (changes !== undefined) {
    table.changes = changes;
  }
  return table;
}

/** Validate a wire report, including the citation indexes the public types promise. */
export function parseReport(value: unknown, path = "report"): Report {
  const source = objectAt(value, path);
  const table = parseCitedTable(source, path, REPORT_STATUSES);
  const report: Report = {
    ...table,
    question: stringAt(source["question"], `${path}.question`, { min: 1 }),
    recipe: parseAskRequest(source["recipe"], `${path}.recipe`),
  };
  if (report.question !== report.recipe.question) {
    throw new PergamonResponseError(`Invalid response at ${path}: inconsistent recipe`);
  }
  return report;
}
