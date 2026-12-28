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
  /** Case-insensitive substring on the record description before slicing. */
  match_description?: string | null;
  start?: number;
}

export interface Page {
  next_cursor?: string;
  total?: number;
}

export interface SourceProvenance {
  source_urls: string[];
  /** When the publisher was read. A cache hit or a failed attempt never moves it. */
  fetched_at: string;
  upstream_status: number;
  license?: string;
  attribution?: string;
  cache_hit: boolean;
  parser_version: string;
  /** Set when a file that was read earlier and held in memory helped to answer. */
  oldest_read_at?: string;
  /**
   * Reads that failed. Above 0, missing rows are unknown and not absent. The same call can bring
   * them later, unless retry_helps is false.
   */
  failed_reads?: number;
  /**
   * False when the same call cannot bring the missing part. It needs a setting, a key that the
   * publisher accepts, a network that lets the host through or another call. The note says which.
   */
  retry_helps?: boolean;
  /** Settings whose key or token a publisher refused. Check them before you ask again. */
  check_settings?: string[];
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
  unsearched?: number;
  limitations?: string;
  /** Fields that the source gave and that the shortened records leave out. */
  not_shown?: { names: string[]; more?: number; read: string };
  excluded: number;
  /** A linked lookup failed even though the source returned some evidence. */
  incomplete?: boolean;
  scope?: "recent_submissions";
  records: SourceRecord[];
  next_call?: RecordCall;
}

/** The evidence-bearing part shared by question reports and workflow reports. */
export interface CitedTable<S extends ReportStatus = ReportStatus> {
  status: S;
  guidance: string;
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

export interface Report extends CitedTable {
  question: string;
  /** The normalized request, reused by `refresh`. */
  recipe: AskRequest;
}

/* ------------------------------------------------------------------ */
/* Named workflows: POST /v1/workflows/run and friends                  */
/* ------------------------------------------------------------------ */

export type WorkflowId =
  | "company"
  | "market"
  | "hiring"
  | "spending"
  | "financials"
  | "paper"
  | "licenses"
  | "monitor"
  | "growth-signals"
  | "counterparty-risk"
  | "property-risk"
  | "erate"
  | "prospect";

/** Workflows never answer `clarify` or `unsupported`: their inputs are validated first. */
export type WorkflowStatus = "preview" | "empty" | "complete" | "partial" | "failed";

export type HiringProvider = "greenhouse" | "lever" | "ashby" | "workable";

export type FinancialSource = "sec" | "edgar-snapshot";

export type FinancialTaxonomy = "us-gaap" | "ifrs-full" | "dei" | "srt";

export type LicenseSite =
  | "austin"
  | "calgary"
  | "chicago"
  | "colorado"
  | "delaware"
  | "los-angeles"
  | "new-york"
  | "seattle"
  | "washington";

/** Registry identity or a filing source and issuer CIK. */
export type CompanyInputs =
  | { lei: string; legal_name?: never; jurisdiction?: never; source?: never; cik?: never }
  | { legal_name: string; jurisdiction?: string; lei?: never; source?: never; cik?: never }
  | { cik: string; source: FinancialInputs["source"]; lei?: never; jurisdiction?: never; legal_name?: never };

export interface MarketInputs {
  /** French NAF activity code, for example `56.10A`. */
  activity: string;
  /** INSEE department, for example `75` or `2A`. */
  department: string;
  page?: number;
}

export interface HiringInputs {
  provider: HiringProvider;
  board: string;
  title?: string;
  /** Free-text role context used to rank postings. Absent means no hint. */
  description?: string | null;
}

/** A contract keyword, a recipient name, or both, within an inclusive date window. */
export type SpendingInputs = (
  | { keyword: string; recipient?: string }
  | { recipient: string; keyword?: string }
) & {
  /** `YYYY-MM-DD`. */
  start_date: string;
  /** `YYYY-MM-DD`, not before `start_date`. */
  end_date: string;
  page?: number;
};

export interface FinancialInputs {
  source: FinancialSource;
  cik: string;
  /** Server default `us-gaap`. */
  taxonomy?: FinancialTaxonomy;
  concept: string;
  unit: string;
  form: string;
}

export interface PaperInputs {
  /** A DOI or doi.org link. The server canonicalizes it. */
  doi: string;
}

export interface LicenseInputs {
  site: LicenseSite;
  query: string;
  industry?: string;
  offset?: number;
}

export interface MonitorInputs {
  calls: [RecordCall, ...RecordCall[]];
}

export interface GrowthSignalsInputs {
  /** License category code, for example `AIRREF`. Server default `AIRREF`. */
  license_type?: string;
  /** Organization or person name, 2..60 characters. */
  name: string;
}

export interface CounterpartyRiskInputs {
  /** US DOT number of the motor carrier, 1..8 digits. */
  carrier_usdot: string;
  /** Carrier name, 2..200 characters. */
  name: string;
}

export interface PropertyRiskInputs {
  latitude: number;
  longitude: number;
  /** Assessment year. Server default 2025, 1950..2026. */
  year?: number;
  state: string;
  /** Event filter, 2..80 characters. */
  event_type?: string;
}

export type ProspectMode = "company" | "market" | "new_licenses" | "moves";

export interface ProspectInputs {
  /** A business name, a category, or a substring of a license description. */
  query: string;
  /** A US city with state, or a postal code. */
  location: string;
  /** Server default `company`. */
  mode?: ProspectMode;
  /** One-based license event page. Directory lookups only accept 1. */
  page?: number;
  /** A company anchor. Only permitted when `mode` is `company`; `null` means absent. */
  website?: string | null;
  /** A company anchor. Only permitted when `mode` is `company`; `null` means absent. */
  phone?: string | null;
  /** `YYYY-MM-DD`. Both bounds, only for `new_licenses` and `moves`, which also require `location` `Chicago, IL`. */
  start_date?: string | null;
  /** `YYYY-MM-DD`, not before `start_date` and before `9999-12-31`. */
  end_date?: string | null;
}

export interface ErateInputs {
  /** Two uppercase letters, for example `TX`. */
  state: string;
  funding_year: number;
  /** `YYYY-MM-DD`. */
  start_date: string;
  /** `YYYY-MM-DD`. */
  end_date: string;
  /** Result page. Server default 1. */
  page?: number;
}

interface WorkflowOptions {
  /** Records per starting source, 1..20. Server default 5. */
  limit?: number;
  /** Validate and plan offline: no sources, no rows. */
  preview?: boolean;
  /** Bypass cache reads and writes. */
  fresh?: boolean;
  /** A prior snapshot of the same workflow, inputs and limit. The response then includes `changes`. */
  previous?: Snapshot;
}

export interface CompanyWorkflow extends WorkflowOptions {
  workflow: "company";
  inputs: CompanyInputs;
}

export interface MarketWorkflow extends WorkflowOptions {
  workflow: "market";
  inputs: MarketInputs;
}

export interface HiringWorkflow extends WorkflowOptions {
  workflow: "hiring";
  inputs: HiringInputs;
}

export interface SpendingWorkflow extends WorkflowOptions {
  workflow: "spending";
  inputs: SpendingInputs;
}

export interface FinancialsWorkflow extends WorkflowOptions {
  workflow: "financials";
  inputs: FinancialInputs;
}

export interface PaperWorkflow extends WorkflowOptions {
  workflow: "paper";
  inputs: PaperInputs;
}

export interface LicensesWorkflow extends WorkflowOptions {
  workflow: "licenses";
  inputs: LicenseInputs;
}

export interface MonitorWorkflow extends WorkflowOptions {
  workflow: "monitor";
  inputs: MonitorInputs;
}

export interface GrowthSignalsWorkflow extends WorkflowOptions {
  workflow: "growth-signals";
  inputs: GrowthSignalsInputs;
}

export interface CounterpartyRiskWorkflow extends WorkflowOptions {
  workflow: "counterparty-risk";
  inputs: CounterpartyRiskInputs;
}

export interface PropertyRiskWorkflow extends WorkflowOptions {
  workflow: "property-risk";
  inputs: PropertyRiskInputs;
}

export interface ErateWorkflow extends WorkflowOptions {
  workflow: "erate";
  inputs: ErateInputs;
}

export interface ProspectWorkflow extends WorkflowOptions {
  workflow: "prospect";
  inputs: ProspectInputs;
}

/** A named recipe and its inputs, discriminated by `workflow`. */
export type WorkflowRequest =
  | CompanyWorkflow
  | MarketWorkflow
  | HiringWorkflow
  | SpendingWorkflow
  | FinancialsWorkflow
  | PaperWorkflow
  | LicensesWorkflow
  | MonitorWorkflow
  | GrowthSignalsWorkflow
  | CounterpartyRiskWorkflow
  | PropertyRiskWorkflow
  | ErateWorkflow
  | ProspectWorkflow;

export interface WorkflowInfo {
  id: WorkflowId;
  title: string;
  scope: string;
  limitations: string[];
  /** JSON Schema for `inputs`. */
  input_schema: { [key: string]: JsonValue };
  /** A valid request for this workflow; `example.workflow` equals `id`. */
  example: WorkflowRequest;
}

interface WorkflowTable<S extends WorkflowStatus> extends Omit<CitedTable<S>, "calls" | "sources" | "rows"> {
  /** The normalized request, reused by `refreshWorkflow`. */
  recipe: WorkflowRequest;
  /** Conditional follow-up reads the recipe may perform, in plain words. */
  conditional: string[];
}

/** A valid preview has typed starting calls and neither sources nor rows. */
export interface WorkflowPreview extends WorkflowTable<"preview"> {
  calls: [RecordCall, ...RecordCall[]];
  sources: [];
  rows: [];
}

/** A run that read sources but produced no rows, or could not read them. */
export interface WorkflowNoRows extends WorkflowTable<"empty" | "failed"> {
  calls: RecordCall[];
  sources: SourceResult[];
  rows: [];
}

/** A run with at least one cited row. */
export interface WorkflowRows extends WorkflowTable<"complete" | "partial"> {
  calls: RecordCall[];
  sources: SourceResult[];
  rows: [Row, ...Row[]];
}

export type WorkflowReport = WorkflowPreview | WorkflowNoRows | WorkflowRows;
