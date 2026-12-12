/**
 * Wire types for Pergamon's question workflows.
 *
 * Field names intentionally mirror the JSON API (`max_calls`, `query_hash`,
 * `record_id`, `source_urls`, ...) so a report can be stored, forwarded and
 * replayed without a translation layer.
 */

export type JsonValue =
  | null
  | boolean
  | number
  | string
  | JsonValue[]
  | { [key: string]: JsonValue };

export type ReportStatus =
  | "complete"
  | "partial"
  | "failed"
  | "empty"
  | "clarify"
  | "unsupported"
  | "preview";

export type Confidence = "direct" | "corroborated" | "candidate";

export type IdentityStatus = "match" | "unresolved" | "different";

export type SourceStatus = "ready" | "ok" | "empty" | "error";

export interface Snapshot {
  /** SHA-256 of the question, window size and call budget. */
  query_hash: string;
  /** Row key to row fingerprint, both opaque to callers. */
  entries: Record<string, string>;
  /** True only when the window covered the whole result set. */
  exhaustive: boolean;
}

export interface AskRequest {
  question: string;
  /** Rows per window. Absent means the server default (10 lookups, 200 cohorts). */
  limit?: number;
  max_calls: number;
  preview: boolean;
  fresh: boolean;
  previous?: Snapshot;
}

export interface Fact {
  value: JsonValue;
  /** Index into `Report.sources`, including failed sources. */
  source: number;
  record_id: string;
  /** Field name inside the cited compact record, e.g. `facts.name`. */
  path: string;
  confidence: Confidence;
}

export interface IdentityLink {
  status: IdentityStatus;
  reason: string;
  /** Two or more keys in `Row.fields` that produced this decision. */
  fields: string[];
}

export interface Row {
  key: string;
  fields: Record<string, Fact>;
  /** Field name to a human-readable reason the field is unknown. */
  gaps: Record<string, string>;
  conflicts: Record<string, Fact[]>;
  links: Record<string, IdentityLink>;
}

export interface Changes {
  added: string[];
  changed: string[];
  removed: string[];
  /** Rows missing from an incomplete or bounded refresh window. */
  unobserved: string[];
  unchanged: number;
}

export interface Investigation {
  universe: string;
  considered: number;
  checked: number;
  verified: number;
  /** Stable row keys missing a successful check, when published. */
  unchecked_keys?: string[];
}

export interface Coverage {
  scope: string;
  /** Includes conditional lookups and fallbacks. Absent from older saved reports. */
  possible_providers?: string[];
  exhaustive: boolean;
  total?: number;
  limitations: string[];
  /** Research steps, including how many candidates were actually checked. */
  investigations: Record<string, Investigation>;
}

export interface ExecuteRequest {
  provider: string;
  capability: string;
  options: Record<string, JsonValue>;
  cache_ttl_seconds?: number;
}

export interface RecordCall extends ExecuteRequest {
  require_doi?: string;
  match_title?: string;
  start?: number;
}

export interface Page {
  next_cursor?: string;
  total?: number;
}

export interface SourceProvenance {
  source_urls: string[];
  fetched_at: string;
  upstream_status: number;
  license?: string;
  attribution?: string;
  cache_hit: boolean;
  parser_version: string;
}

export interface ErrorDetail {
  code: string;
  message: string;
  retryable: boolean;
  upstream_status?: number;
  details?: JsonValue;
  retry_after_seconds?: number;
}

export interface SourceRecord {
  id: string;
  /** Primitive kind such as `organization` or `publication`. */
  kind: string;
  title: string;
  url?: string;
  identifiers: Record<string, string>;
  facts: Record<string, JsonValue>;
  shortened: string[];
  detail?: ExecuteRequest;
  related: ExecuteRequest[];
}

export interface SourceResult {
  call: RecordCall;
  status: SourceStatus;
  error?: ErrorDetail;
  provenance?: SourceProvenance;
  elapsed_ms?: number;
  page?: Page;
  page_records?: number;
  matched_records?: number;
  limitations?: string;
  excluded: number;
  scope?: "recent_submissions";
  records: SourceRecord[];
  next_call?: RecordCall;
}

export interface Report {
  status: ReportStatus;
  question: string;
  guidance: string;
  /** The normalized request, reused by `refresh`. */
  recipe: AskRequest;
  /** Initial plan. Count sources for the actual number of logical calls. */
  calls: RecordCall[];
  alternatives: RecordCall[];
  sources: SourceResult[];
  rows: Row[];
  coverage: Coverage;
  /** Present for every status except `preview`, `clarify`, `unsupported` and `failed`. */
  snapshot?: Snapshot;
  /** Present when the request carried `previous`. */
  changes?: Changes;
}
