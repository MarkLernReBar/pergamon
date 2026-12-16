import { PergamonResponseError } from "./errors.js";
import {
  boolAt,
  floatAt,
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
import { parseCitedTable, parseRecordCall, parseSnapshot } from "./report.js";
import type {
  CompanyInputs,
  CounterpartyRiskInputs,
  ErateInputs,
  FinancialInputs,
  FinancialSource,
  FinancialTaxonomy,
  GrowthSignalsInputs,
  HiringInputs,
  HiringProvider,
  LicenseInputs,
  LicenseSite,
  MarketInputs,
  MonitorInputs,
  PaperInputs,
  ProspectInputs,
  ProspectMode,
  PropertyRiskInputs,
  Row,
  Snapshot,
  SpendingInputs,
  WorkflowId,
  WorkflowInfo,
  WorkflowReport,
  WorkflowRequest,
  WorkflowStatus,
} from "./types.js";

export const WORKFLOW_IDS: readonly WorkflowId[] = [
  "company",
  "market",
  "hiring",
  "spending",
  "financials",
  "paper",
  "licenses",
  "monitor",
  "growth-signals",
  "counterparty-risk",
  "property-risk",
  "erate",
  "prospect",
];

const WORKFLOW_STATUSES: readonly WorkflowStatus[] = [
  "preview",
  "empty",
  "complete",
  "partial",
  "failed",
];

const HIRING_PROVIDERS: readonly HiringProvider[] = ["greenhouse", "lever", "ashby", "workable"];
const FINANCIAL_SOURCES: readonly FinancialSource[] = ["sec", "edgar-snapshot"];
const FINANCIAL_TAXONOMIES: readonly FinancialTaxonomy[] = ["us-gaap", "ifrs-full", "dei", "srt"];
const LICENSE_SITES: readonly LicenseSite[] = [
  "austin",
  "calgary",
  "chicago",
  "colorado",
  "delaware",
  "los-angeles",
  "new-york",
  "seattle",
  "washington",
];
const PROSPECT_MODES: readonly ProspectMode[] = ["company", "market", "new_licenses", "moves"];

const LEI = /^[A-Za-z0-9]{20}$/;
const JURISDICTION = /^[A-Z]{2}(-[A-Z0-9]{1,3})?$/;
const ACTIVITY = /^[0-9]{2}\.[0-9]{2}[A-Z]$/;
const DEPARTMENT = /^(0[1-9]|1[0-9]|2[1-9]|[3-8][0-9]|9[0-5]|2[AB]|97[1-8]|98[46-9])$/;
const BOARD = /^[A-Za-z0-9_-]+$/;
const CIK = /^[0-9]{1,10}$/;
const CONCEPT = /^[A-Za-z][A-Za-z0-9_]{0,199}$/;
const UNIT = /^[A-Za-z0-9_./-]{1,40}$/;
const ISO_DATE = /^\d{4}-\d{2}-\d{2}$/;
const LICENSE_TYPE = /^[A-Z0-9_-]{1,40}$/;
const USDOT = /^\d{1,8}$/;
const STATE_CODE = /^[A-Z]{2}$/;

export function isWorkflowStatus(value: unknown): value is WorkflowStatus {
  return WORKFLOW_STATUSES.some((candidate) => candidate === value);
}

/** The server forbids unknown keys, so a request carrying one could never be accepted. */
function onlyKeys(source: Record<string, unknown>, path: string, allowed: readonly string[]): void {
  for (const key of Object.keys(source)) {
    if (!allowed.includes(key)) {
      throw new PergamonResponseError(`Invalid response at ${path}: unexpected field ${JSON.stringify(key)}`);
    }
  }
}

function optional<T>(
  value: unknown,
  path: string,
  parse: (item: unknown, path: string) => T,
): T | undefined {
  return value === undefined ? undefined : parse(value, path);
}

/** A whitespace-trimmed string within bounds, optionally matching a pattern. */
function textAt(
  value: unknown,
  path: string,
  bounds: { min: number; max: number },
  pattern?: RegExp,
): string {
  const text = stringAt(value, path).trim();
  if (text.length < bounds.min || text.length > bounds.max) {
    throw new PergamonResponseError(
      `Invalid response at ${path}: expected text of length ${bounds.min}..${bounds.max}`,
    );
  }
  if (pattern !== undefined && !pattern.test(text)) {
    throw new PergamonResponseError(`Invalid response at ${path}: does not match ${pattern.source}`);
  }
  return text;
}

const query = (value: unknown, path: string): string => textAt(value, path, { min: 1, max: 300 });

function dateAt(value: unknown, path: string): string {
  const text = textAt(value, path, { min: 10, max: 10 }, ISO_DATE);
  const parsed = new Date(`${text}T00:00:00Z`);
  if (Number.isNaN(parsed.getTime()) || parsed.toISOString().slice(0, 10) !== text) {
    throw new PergamonResponseError(`Invalid response at ${path}: not a calendar date`);
  }
  return text;
}

function parseCompany(value: unknown, path: string): CompanyInputs {
  const source = objectAt(value, path);
  if (source["cik"] != null || source["source"] != null) {
    onlyKeys(source, path, ["source", "cik"]);
    return {
      source: literalAt(source["source"], `${path}.source`, FINANCIAL_SOURCES),
      cik: textAt(source["cik"], `${path}.cik`, { min: 1, max: 10 }, CIK),
    };
  }
  onlyKeys(source, path, ["lei", "legal_name", "jurisdiction"]);
  const lei = optional(source["lei"], `${path}.lei`, (item, at) => textAt(item, at, { min: 20, max: 20 }, LEI));
  const legalName = optional(source["legal_name"], `${path}.legal_name`, query);
  const jurisdiction = optional(source["jurisdiction"], `${path}.jurisdiction`, (item, at) =>
    textAt(item, at, { min: 2, max: 6 }, JURISDICTION),
  );
  if (lei !== undefined && legalName === undefined && jurisdiction === undefined) {
    return { lei };
  }
  if (legalName !== undefined && lei === undefined) {
    return jurisdiction === undefined
      ? { legal_name: legalName }
      : { legal_name: legalName, jurisdiction };
  }
  throw new PergamonResponseError(
    `Invalid response at ${path}: use an LEI alone, or a legal name and optional jurisdiction`,
  );
}

function parseMarket(value: unknown, path: string): MarketInputs {
  const source = objectAt(value, path);
  onlyKeys(source, path, ["activity", "department", "page"]);
  const inputs: MarketInputs = {
    activity: textAt(source["activity"], `${path}.activity`, { min: 1, max: 20 }, ACTIVITY),
    department: textAt(source["department"], `${path}.department`, { min: 1, max: 3 }, DEPARTMENT),
  };
  const page = optional(source["page"], `${path}.page`, (item, at) => intAt(item, at, { min: 1, max: 10_000 }));
  if (page !== undefined) {
    inputs.page = page;
  }
  return inputs;
}

function parseHiring(value: unknown, path: string): HiringInputs {
  const source = objectAt(value, path);
  onlyKeys(source, path, ["provider", "board", "title", "description"]);
  const inputs: HiringInputs = {
    provider: literalAt(source["provider"], `${path}.provider`, HIRING_PROVIDERS),
    board: textAt(source["board"], `${path}.board`, { min: 1, max: 120 }, BOARD),
  };
  const title = optional(source["title"], `${path}.title`, query);
  if (title !== undefined) {
    inputs.title = title;
  }
  // A request may carry an explicit `null` description; the server treats it like absence.
  const description = maybeAt(source["description"], `${path}.description`, query);
  if (description !== undefined) {
    inputs.description = description;
  }
  return inputs;
}

function parseSpending(value: unknown, path: string): SpendingInputs {
  const source = objectAt(value, path);
  onlyKeys(source, path, ["keyword", "recipient", "start_date", "end_date", "page"]);
  const keyword = optional(source["keyword"], `${path}.keyword`, query);
  const recipient = optional(source["recipient"], `${path}.recipient`, (item, at) =>
    textAt(item, at, { min: 1, max: 100 }),
  );
  const start = dateAt(source["start_date"], `${path}.start_date`);
  const end = dateAt(source["end_date"], `${path}.end_date`);
  if (start > end) {
    throw new PergamonResponseError(`Invalid response at ${path}: start_date must not follow end_date`);
  }
  const page = optional(source["page"], `${path}.page`, (item, at) => intAt(item, at, { min: 1, max: 1_000 }));
  const window = page === undefined
    ? { start_date: start, end_date: end }
    : { start_date: start, end_date: end, page };
  if (keyword !== undefined) {
    return recipient === undefined ? { keyword, ...window } : { keyword, recipient, ...window };
  }
  if (recipient !== undefined) {
    return { recipient, ...window };
  }
  throw new PergamonResponseError(`Invalid response at ${path}: specify a contract keyword or recipient name`);
}

function parseFinancials(value: unknown, path: string): FinancialInputs {
  const source = objectAt(value, path);
  onlyKeys(source, path, ["source", "cik", "taxonomy", "concept", "unit", "form"]);
  const inputs: FinancialInputs = {
    source: literalAt(source["source"], `${path}.source`, FINANCIAL_SOURCES),
    cik: textAt(source["cik"], `${path}.cik`, { min: 1, max: 10 }, CIK),
    concept: textAt(source["concept"], `${path}.concept`, { min: 1, max: 200 }, CONCEPT),
    unit: textAt(source["unit"], `${path}.unit`, { min: 1, max: 40 }, UNIT),
    form: textAt(source["form"], `${path}.form`, { min: 1, max: 40 }),
  };
  const taxonomy = optional(source["taxonomy"], `${path}.taxonomy`, (item, at) =>
    literalAt(item, at, FINANCIAL_TAXONOMIES),
  );
  if (taxonomy !== undefined) {
    inputs.taxonomy = taxonomy;
  }
  return inputs;
}

function parsePaper(value: unknown, path: string): PaperInputs {
  const source = objectAt(value, path);
  onlyKeys(source, path, ["doi"]);
  return { doi: query(source["doi"], `${path}.doi`) };
}

function parseLicenses(value: unknown, path: string): LicenseInputs {
  const source = objectAt(value, path);
  onlyKeys(source, path, ["site", "query", "industry", "offset"]);
  const inputs: LicenseInputs = {
    site: literalAt(source["site"], `${path}.site`, LICENSE_SITES),
    query: textAt(source["query"], `${path}.query`, { min: 1, max: 120 }),
  };
  const industry = optional(source["industry"], `${path}.industry`, (item, at) =>
    textAt(item, at, { min: 1, max: 80 }),
  );
  if (industry !== undefined) {
    inputs.industry = industry;
  }
  const offset = optional(source["offset"], `${path}.offset`, (item, at) => intAt(item, at, { min: 0, max: 10_000 }));
  if (offset !== undefined) {
    inputs.offset = offset;
  }
  return inputs;
}

function parseMonitor(value: unknown, path: string): MonitorInputs {
  const source = objectAt(value, path);
  onlyKeys(source, path, ["calls"]);
  const calls = listAt(source["calls"], `${path}.calls`, parseRecordCall);
  const [first, ...rest] = calls;
  if (first === undefined || calls.length > 20) {
    throw new PergamonResponseError(`Invalid response at ${path}.calls: expected 1..20 calls`);
  }
  return { calls: [first, ...rest] };
}

function parseGrowthSignals(value: unknown, path: string): GrowthSignalsInputs {
  const source = objectAt(value, path);
  onlyKeys(source, path, ["license_type", "name"]);
  const inputs: GrowthSignalsInputs = {
    name: textAt(source["name"], `${path}.name`, { min: 2, max: 60 }),
  };
  const licenseType = optional(source["license_type"], `${path}.license_type`, (item, at) =>
    textAt(item, at, { min: 1, max: 40 }, LICENSE_TYPE),
  );
  if (licenseType !== undefined) {
    inputs.license_type = licenseType;
  }
  return inputs;
}

function parseCounterpartyRisk(value: unknown, path: string): CounterpartyRiskInputs {
  const source = objectAt(value, path);
  onlyKeys(source, path, ["carrier_usdot", "name"]);
  return {
    carrier_usdot: textAt(source["carrier_usdot"], `${path}.carrier_usdot`, { min: 1, max: 8 }, USDOT),
    name: textAt(source["name"], `${path}.name`, { min: 2, max: 200 }),
  };
}

function parsePropertyRisk(value: unknown, path: string): PropertyRiskInputs {
  const source = objectAt(value, path);
  onlyKeys(source, path, ["latitude", "longitude", "year", "state", "event_type"]);
  const inputs: PropertyRiskInputs = {
    latitude: floatAt(source["latitude"], `${path}.latitude`, { min: -90, max: 90 }),
    longitude: floatAt(source["longitude"], `${path}.longitude`, { min: -180, max: 180 }),
    state: textAt(source["state"], `${path}.state`, { min: 2, max: 50 }),
  };
  const year = optional(source["year"], `${path}.year`, (item, at) => intAt(item, at, { min: 1950, max: 2026 }));
  if (year !== undefined) {
    inputs.year = year;
  }
  const eventType = optional(source["event_type"], `${path}.event_type`, (item, at) =>
    textAt(item, at, { min: 2, max: 80 }),
  );
  if (eventType !== undefined) {
    inputs.event_type = eventType;
  }
  return inputs;
}

function parseErate(value: unknown, path: string): ErateInputs {
  const source = objectAt(value, path);
  onlyKeys(source, path, ["state", "funding_year", "start_date", "end_date", "page"]);
  const inputs: ErateInputs = {
    state: textAt(source["state"], `${path}.state`, { min: 2, max: 2 }, STATE_CODE),
    funding_year: intAt(source["funding_year"], `${path}.funding_year`, { min: 2016, max: 9999 }),
    start_date: dateAt(source["start_date"], `${path}.start_date`),
    end_date: dateAt(source["end_date"], `${path}.end_date`),
  };
  if (inputs.start_date > inputs.end_date || inputs.end_date === "9999-12-31") {
    throw new PergamonResponseError(`Invalid response at ${path}: invalid E-rate date window`);
  }
  const page = optional(source["page"], `${path}.page`, (item, at) => intAt(item, at, { min: 1, max: 10000 }));
  if (page !== undefined) {
    inputs.page = page;
  }
  return inputs;
}

function parseProspect(value: unknown, path: string): ProspectInputs {
  const source = objectAt(value, path);
  onlyKeys(source, path, ["query", "location", "mode", "website", "phone", "start_date", "end_date", "page"]);
  const inputs: ProspectInputs = {
    query: textAt(source["query"], `${path}.query`, { min: 2, max: 120 }),
    location: textAt(source["location"], `${path}.location`, { min: 2, max: 80 }),
  };
  const mode = optional(source["mode"], `${path}.mode`, (item, at) => literalAt(item, at, PROSPECT_MODES));
  if (mode !== undefined) {
    inputs.mode = mode;
  }
  const page = optional(source["page"], `${path}.page`, (item, at) => intAt(item, at, { min: 1, max: 10_000 }));
  if (page !== undefined) {
    if (page !== 1 && mode !== "new_licenses" && mode !== "moves") {
      throw new PergamonResponseError(`Invalid response at ${path}.page: only license events have numbered pages`);
    }
    inputs.page = page;
  }
  // An explicit null anchor or date bound means absence, like the hiring description.
  const website = maybeAt(source["website"], `${path}.website`, (item, at) => textAt(item, at, { min: 1, max: 500 }));
  const phone = maybeAt(source["phone"], `${path}.phone`, (item, at) => textAt(item, at, { min: 1, max: 60 }));
  const startDate = maybeAt(source["start_date"], `${path}.start_date`, dateAt);
  const endDate = maybeAt(source["end_date"], `${path}.end_date`, dateAt);
  if (mode === undefined || mode === "company") {
    if (startDate !== undefined || endDate !== undefined) {
      throw new PergamonResponseError(
        `Invalid response at ${path}: start_date and end_date require the new_licenses or moves mode`,
      );
    }
    if (website !== undefined) {
      inputs.website = website;
    }
    if (phone !== undefined) {
      inputs.phone = phone;
    }
    return inputs;
  }
  if (website !== undefined || phone !== undefined) {
    throw new PergamonResponseError(`Invalid response at ${path}: website and phone require the company mode`);
  }
  if (mode === "market") {
    if (startDate !== undefined || endDate !== undefined) {
      throw new PergamonResponseError(
        `Invalid response at ${path}: start_date and end_date require the new_licenses or moves mode`,
      );
    }
    return inputs;
  }
  if (startDate === undefined || endDate === undefined) {
    throw new PergamonResponseError(
      `Invalid response at ${path}: start_date and end_date must both be present for ${mode}`,
    );
  }
  if (startDate > endDate || endDate === "9999-12-31") {
    throw new PergamonResponseError(`Invalid response at ${path}: invalid prospect date window`);
  }
  if (inputs.location.toLowerCase() !== "chicago, il") {
    throw new PergamonResponseError(`Invalid response at ${path}: ${mode} requires the location Chicago, IL`);
  }
  return { ...inputs, start_date: startDate, end_date: endDate };
}

/**
 * Validate a workflow request or recipe. Unknown fields, unknown workflows and
 * inputs that break the published constraints are refused, so the same check
 * covers a request about to be sent and a recipe read from a saved report.
 */
export function parseWorkflowRequest(value: unknown, path = "request"): WorkflowRequest {
  const source = objectAt(value, path);
  onlyKeys(source, path, ["workflow", "inputs", "limit", "preview", "fresh", "previous"]);
  const workflow = literalAt(source["workflow"], `${path}.workflow`, WORKFLOW_IDS);
  const inputs = source["inputs"];
  const options: { limit?: number; preview?: boolean; fresh?: boolean; previous?: Snapshot } = {};
  const limit = optional(source["limit"], `${path}.limit`, (item, at) => intAt(item, at, { min: 1, max: 20 }));
  if (limit !== undefined) {
    options.limit = limit;
  }
  const preview = optional(source["preview"], `${path}.preview`, boolAt);
  if (preview !== undefined) {
    options.preview = preview;
  }
  const fresh = optional(source["fresh"], `${path}.fresh`, boolAt);
  if (fresh !== undefined) {
    options.fresh = fresh;
  }
  const previous = optional(source["previous"], `${path}.previous`, parseSnapshot);
  if (previous !== undefined) {
    options.previous = previous;
  }
  const at = `${path}.inputs`;
  switch (workflow) {
    case "company":
      return { workflow, inputs: parseCompany(inputs, at), ...options };
    case "market":
      return { workflow, inputs: parseMarket(inputs, at), ...options };
    case "hiring":
      return { workflow, inputs: parseHiring(inputs, at), ...options };
    case "spending":
      return { workflow, inputs: parseSpending(inputs, at), ...options };
    case "financials":
      return { workflow, inputs: parseFinancials(inputs, at), ...options };
    case "paper":
      return { workflow, inputs: parsePaper(inputs, at), ...options };
    case "licenses":
      return { workflow, inputs: parseLicenses(inputs, at), ...options };
    case "monitor":
      return { workflow, inputs: parseMonitor(inputs, at), ...options };
    case "growth-signals":
      return { workflow, inputs: parseGrowthSignals(inputs, at), ...options };
    case "counterparty-risk":
      return { workflow, inputs: parseCounterpartyRisk(inputs, at), ...options };
    case "property-risk":
      return { workflow, inputs: parsePropertyRisk(inputs, at), ...options };
    case "erate":
      return { workflow, inputs: parseErate(inputs, at), ...options };
    case "prospect":
      return { workflow, inputs: parseProspect(inputs, at), ...options };
  }
}

function nonEmpty<T>(items: readonly T[]): [T, ...T[]] | undefined {
  const [first, ...rest] = items;
  return first === undefined ? undefined : [first, ...rest];
}

/**
 * Validate a workflow report with the same evidence checks as a question
 * report: every cited value must equal the record it names, in a source that
 * answered. Workflows only return `preview`, `empty`, `complete`, `partial`
 * and `failed`, and a preview carries starting calls but no sources or rows.
 */
export function parseWorkflowReport(value: unknown, path = "report"): WorkflowReport {
  const source = objectAt(value, path);
  const table = parseCitedTable(source, path, WORKFLOW_STATUSES);
  const recipe = parseWorkflowRequest(source["recipe"], `${path}.recipe`);
  const conditional = listAt(source["conditional"] ?? [], `${path}.conditional`, (item, at) =>
    stringAt(item, at),
  );
  const { status, rows, calls, sources, ...shared } = table;
  if (table.snapshot !== undefined && status !== "failed" && status !== "preview") {
    const keys = new Set(Object.keys(table.snapshot.entries));
    if (keys.size !== rows.length || rows.some((row) => !keys.has(row.key))) {
      throw new PergamonResponseError(`Invalid response at ${path}.snapshot: entries must match the returned rows`);
    }
  }
  const base = { ...shared, recipe, conditional };
  if (status === "preview") {
    const starting = nonEmpty(calls);
    if (starting === undefined) {
      throw new PergamonResponseError(`Invalid response at ${path}.calls: a preview must list its starting calls`);
    }
    return { ...base, status, calls: starting, sources: [], rows: [] };
  }
  if (status === "complete" || status === "partial") {
    const cited: [Row, ...Row[]] | undefined = nonEmpty(rows);
    if (cited === undefined) {
      throw new PergamonResponseError(`Invalid response at ${path}: a ${status} report must include at least one row`);
    }
    return { ...base, status, calls, sources, rows: cited };
  }
  return { ...base, status, calls, sources, rows: [] };
}

/** Validate the directory of recipes returned by `GET /v1/workflows`. */
export function parseWorkflowInfos(value: unknown, path = "workflows"): WorkflowInfo[] {
  const infos = listAt(value, path, (item, at): WorkflowInfo => {
    const source = objectAt(item, at);
    const id = literalAt(source["id"], `${at}.id`, WORKFLOW_IDS);
    const schema = source["input_schema"];
    if (!isRecord(schema)) {
      throw new PergamonResponseError(`Invalid response at ${at}.input_schema: expected an object`);
    }
    const example = parseWorkflowRequest(source["example"], `${at}.example`);
    if (example.workflow !== id) {
      throw new PergamonResponseError(
        `Invalid response at ${at}.example: expected a ${id} request, found ${example.workflow}`,
      );
    }
    return {
      id,
      title: stringAt(source["title"], `${at}.title`, { min: 1 }),
      scope: stringAt(source["scope"], `${at}.scope`),
      limitations: listAt(source["limitations"], `${at}.limitations`, (limitation, position) =>
        stringAt(limitation, position),
      ),
      input_schema: mapAt(schema, `${at}.input_schema`, jsonValueAt),
      example,
    };
  });
  if (new Set(infos.map((info) => info.id)).size !== infos.length) {
    throw new PergamonResponseError(`Invalid response at ${path}: duplicate workflow id`);
  }
  return infos;
}
