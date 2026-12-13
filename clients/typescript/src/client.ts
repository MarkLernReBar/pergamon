import {
  PergamonAbortError,
  PergamonCsvError,
  PergamonHttpError,
  PergamonInputError,
  PergamonNetworkError,
  PergamonResponseError,
  PergamonTimeoutError,
  PergamonWorkflowCsvError,
} from "./errors.js";
import { isJsonValue, isRecord, parseJsonText, tryParseJson } from "./parse.js";
import { isReportStatus, parseReport, parseSnapshot } from "./report.js";
import type {
  AskRequest,
  Changes,
  JsonValue,
  Report,
  ReportStatus,
  Snapshot,
  WorkflowInfo,
  WorkflowReport,
  WorkflowRequest,
} from "./types.js";
import { parseWorkflowInfos, parseWorkflowReport, parseWorkflowRequest } from "./workflows.js";

export interface ClientOptions {
  /** Base URL of the server, for example `http://127.0.0.1:8000`. */
  baseUrl?: string;
  /** Client-side deadline for one request, including body read. Default 120000. */
  timeoutMs?: number;
  /** Injectable fetch for tests or non-standard runtimes. Defaults to globalThis.fetch. */
  fetch?: typeof globalThis.fetch;
}

export interface AskOptions {
  /** Rows per window, 1..200. Server default is 10 for lookups, 200 for cohorts. */
  limit?: number;
  /** Logical source-call budget, 1..60. Default 20. */
  max_calls?: number;
  /** Bypass cache reads and writes. */
  fresh?: boolean;
  /** A prior snapshot. The response then includes `changes`. */
  previous?: Snapshot;
  /** Aborts the request and rejects with the signal's reason. */
  signal?: AbortSignal;
}

export interface RefreshOptions {
  signal?: AbortSignal;
}

interface Exchange {
  response: Response;
  text: string;
  contentType: string;
}

const DEFAULT_BASE_URL = "http://127.0.0.1:8000";
const DEFAULT_TIMEOUT_MS = 120_000;
const JSON_TYPE = "application/json";
const CSV_TYPE = "text/csv";

function mediaType(header: string | null): string {
  if (header === null) {
    return "";
  }
  const [type] = header.split(";");
  return (type ?? "").trim().toLowerCase();
}

function callerReason(signal: AbortSignal): unknown {
  const reason: unknown = signal.reason;
  return reason ?? new PergamonAbortError();
}

function summarizeBody(text: string): string {
  const collapsed = text.replace(/\s+/g, " ").trim();
  return collapsed.length > 300 ? `${collapsed.slice(0, 300)}...` : collapsed;
}

function firstValidationError(details: JsonValue | undefined): string | undefined {
  if (!isRecord(details)) {
    return undefined;
  }
  const errors = details["errors"];
  if (!Array.isArray(errors) || errors.length === 0) {
    return undefined;
  }
  const [first] = errors;
  if (!isRecord(first) || typeof first["message"] !== "string") {
    return undefined;
  }
  return first["message"].slice(0, 200);
}

/**
 * Client for Pergamon's question workflows and named workflows.
 *
 * The question methods (`ask`, `preview`, `refresh`, `csv`, `exportCsv`) need a
 * server started with `pergamon serve --ask` (or `enable_ask=True`). The named
 * workflow methods (`listWorkflows`, `runWorkflow`, `refreshWorkflow`,
 * `workflowCsv`) use `/v1/workflows*`, which the default gateway serves with
 * ask disabled.
 */
export class PergamonClient {
  readonly baseUrl: string;
  private readonly timeoutMs: number;
  private readonly fetchImpl: typeof globalThis.fetch;

  constructor(options: ClientOptions = {}) {
    const baseUrl = options.baseUrl ?? DEFAULT_BASE_URL;
    let parsed: URL;
    try {
      parsed = new URL(baseUrl);
    } catch {
      throw new PergamonInputError(`baseUrl is not a valid URL: ${baseUrl}`);
    }
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
      throw new PergamonInputError("baseUrl must use http or https");
    }
    this.baseUrl = baseUrl.replace(/\/+$/, "");

    const timeoutMs = options.timeoutMs ?? DEFAULT_TIMEOUT_MS;
    if (!Number.isFinite(timeoutMs) || timeoutMs <= 0) {
      throw new PergamonInputError("timeoutMs must be a positive number");
    }
    this.timeoutMs = timeoutMs;

    const fetchImpl = options.fetch ?? globalThis.fetch;
    if (typeof fetchImpl !== "function") {
      throw new PergamonInputError(
        "No fetch implementation is available. Pass `fetch` or run Node 18+ / a modern browser.",
      );
    }
    this.fetchImpl = fetchImpl;
  }

  /**
   * Answer a public question with cited rows.
   *
   * A `previous` snapshot makes the server compare the new window with the old
   * one; the returned report then carries `changes`.
   */
  async ask(question: string, options: AskOptions = {}): Promise<Report> {
    const request = this.buildRequest(question, options, false);
    return this.askReport(request, options.signal);
  }

  /** Plan the intended calls offline. The report has status `preview` and no sources. */
  async preview(question: string, options: AskOptions = {}): Promise<Report> {
    const request = this.buildRequest(question, options, true);
    return this.askReport(request, options.signal);
  }

  /**
   * Re-run the question behind a prior report against a fresh fetch and compare
   * rows. Throws {@link PergamonInputError} when the report has no snapshot.
   */
  async refresh(report: Report, options: RefreshOptions = {}): Promise<Report> {
    if (!isRecord(report)) {
      throw new PergamonInputError("refresh requires a Report returned by this client");
    }
    const snapshot = report.snapshot;
    if (snapshot === undefined) {
      throw new PergamonInputError("Refresh needs a prior result with a snapshot");
    }
    const recipe = report.recipe;
    if (!isRecord(recipe) || typeof recipe["question"] !== "string") {
      throw new PergamonInputError("refresh requires a Report with a usable recipe");
    }
    const request = this.buildRequest(
      recipe.question,
      {
        limit: recipe.limit,
        max_calls: recipe.max_calls,
        previous: snapshot,
        fresh: true,
        signal: options.signal,
      },
      false,
    );
    return this.askReport(request, options.signal);
  }

  /**
   * Export a cited CSV. Rejects with {@link PergamonCsvError} when the server
   * answers with a JSON report instead (every report without rows does this).
   */
  async csv(question: string, options: AskOptions = {}): Promise<string> {
    const request = this.buildRequest(question, options, false);
    const result = await this.exchange("/v1/ask.csv", request, options.signal, `${CSV_TYPE}, ${JSON_TYPE}`);
    if (!this.isSuccess(result.response)) {
      throw this.httpError(result.response, result.text);
    }
    if (result.contentType === CSV_TYPE) {
      return result.text;
    }
    if (result.contentType === JSON_TYPE) {
      const parsed = tryParseJson(result.text);
      let status: ReportStatus | null = null;
      let report: Report | undefined;
      if (isRecord(parsed) && isReportStatus(parsed["status"])) {
        status = parsed["status"];
        try {
          report = parseReport(parsed, "report");
        } catch {
          report = undefined;
        }
      }
      throw new PergamonCsvError(status, report);
    }
    throw new PergamonResponseError(
      `Expected ${CSV_TYPE} from /v1/ask.csv but received ${result.contentType || "no content type"}`,
    );
  }

  /**
   * Export the evidence captured in a report this client already read.
   *
   * The report is validated with {@link parseReport} and posted as-is to
   * `/v1/ask/export`, which re-renders exactly those saved rows without
   * contacting a publisher. Use {@link ask} or {@link refresh} for new evidence.
   *
   * A report without rows cannot be exported and rejects with
   * {@link PergamonCsvError}, which carries that report and its status.
   */
  async exportCsv(report: Report, options: RefreshOptions = {}): Promise<string> {
    const saved = this.savedReport(report);
    const result = await this.exchange("/v1/ask/export", saved, options.signal, CSV_TYPE);
    if (!this.isSuccess(result.response)) {
      const error = this.httpError(result.response, result.text);
      if (!saved.rows.length && error.status === 422 && error.code === "invalid_options") {
        throw new PergamonCsvError(saved.status, saved);
      }
      throw error;
    }
    if (result.contentType !== CSV_TYPE) {
      throw new PergamonResponseError(
        `Expected ${CSV_TYPE} from /v1/ask/export but received ${result.contentType || "no content type"}`,
      );
    }
    if (result.text.trim().length === 0) {
      throw new PergamonResponseError(
        "Expected a cited table from /v1/ask/export but the body was empty",
      );
    }
    return result.text;
  }

  /** The recipes this server can run, each with its input schema and a valid example. */
  async listWorkflows(options: RefreshOptions = {}): Promise<WorkflowInfo[]> {
    const result = await this.exchange("/v1/workflows", undefined, options.signal, JSON_TYPE);
    this.expectJson(result, "/v1/workflows");
    return parseWorkflowInfos(parseJsonText(result.text, "workflows"), "workflows");
  }

  /**
   * Run a named workflow, or plan it offline with `preview: true`.
   *
   * The request is validated locally against the published inputs, so a
   * malformed one rejects with {@link PergamonInputError} before any request.
   * A `previous` snapshot makes the report carry `changes`.
   */
  async runWorkflow(request: WorkflowRequest, options: RefreshOptions = {}): Promise<WorkflowReport> {
    const checked = this.workflowRequest(request);
    const result = await this.exchange("/v1/workflows/run", checked, options.signal, JSON_TYPE);
    this.expectJson(result, "/v1/workflows/run");
    const report = parseWorkflowReport(parseJsonText(result.text, "report"), "report");
    if (report.recipe.workflow !== checked.workflow) {
      throw new PergamonResponseError(
        `Requested the ${checked.workflow} workflow but the report is for ${report.recipe.workflow}`,
      );
    }
    if ((checked.preview === true) !== (report.status === "preview")) {
      throw new PergamonResponseError(
        `A ${checked.preview === true ? "preview" : "run"} request returned a ${report.status} report`,
      );
    }
    return report;
  }

  /**
   * Re-run the workflow behind a prior report against a fresh fetch and compare
   * rows. Throws {@link PergamonInputError} unless the report is a `complete`,
   * `partial` or `empty` result with a snapshot.
   */
  async refreshWorkflow(report: WorkflowReport, options: RefreshOptions = {}): Promise<WorkflowReport> {
    const saved = this.savedWorkflowReport(report, "refreshWorkflow");
    const { snapshot } = saved;
    if (
      snapshot === undefined ||
      (saved.status !== "complete" && saved.status !== "partial" && saved.status !== "empty")
    ) {
      throw new PergamonInputError("Refresh needs a prior result with a snapshot");
    }
    return this.runWorkflow(
      { ...saved.recipe, previous: snapshot, preview: false, fresh: true },
      options,
    );
  }

  /**
   * Export the evidence in a saved workflow report as a cited CSV. The report is
   * validated and posted to `/v1/workflows/export`, which renders exactly those
   * rows without contacting a publisher.
   *
   * A report without rows rejects with {@link PergamonWorkflowCsvError}.
   */
  async workflowCsv(report: WorkflowReport, options: RefreshOptions = {}): Promise<string> {
    const saved = this.savedWorkflowReport(report, "workflowCsv");
    const result = await this.exchange("/v1/workflows/export", saved, options.signal, CSV_TYPE);
    if (!this.isSuccess(result.response)) {
      const error = this.httpError(result.response, result.text);
      if (!saved.rows.length && error.status === 422 && error.code === "invalid_options") {
        throw new PergamonWorkflowCsvError(saved);
      }
      throw error;
    }
    if (result.contentType !== CSV_TYPE) {
      throw new PergamonResponseError(
        `Expected ${CSV_TYPE} from /v1/workflows/export but received ${result.contentType || "no content type"}`,
      );
    }
    if (result.text.trim().length === 0) {
      throw new PergamonResponseError(
        "Expected a cited table from /v1/workflows/export but the body was empty",
      );
    }
    return result.text;
  }

  /** The row changes recorded on a refreshed report, or null when there are none. */
  changes(report: Report): Changes | null {
    return report.changes ?? null;
  }

  /**
   * Re-validate a report before replaying it, so a locally altered value is
   * refused instead of being exported as if it had been read from a source.
   */
  private savedReport(report: Report): Report {
    try {
      return parseReport(report, "report");
    } catch (error) {
      if (error instanceof PergamonResponseError) {
        throw new PergamonInputError(
          `exportCsv requires a report read by this client: ${error.message}`,
        );
      }
      throw error;
    }
  }

  private workflowRequest(request: WorkflowRequest): WorkflowRequest {
    try {
      return parseWorkflowRequest(request, "request");
    } catch (error) {
      if (error instanceof PergamonResponseError) {
        throw new PergamonInputError(error.message);
      }
      throw error;
    }
  }

  private savedWorkflowReport(report: WorkflowReport, method: string): WorkflowReport {
    try {
      return parseWorkflowReport(report, "report");
    } catch (error) {
      if (error instanceof PergamonResponseError) {
        throw new PergamonInputError(`${method} requires a report read by this client: ${error.message}`);
      }
      throw error;
    }
  }

  private expectJson(result: Exchange, path: string): void {
    if (!this.isSuccess(result.response)) {
      throw this.httpError(result.response, result.text);
    }
    if (result.contentType !== JSON_TYPE) {
      throw new PergamonResponseError(
        `Expected ${JSON_TYPE} from ${path} but received ${result.contentType || "no content type"}`,
      );
    }
  }

  private buildRequest(
    question: string,
    options: AskOptions,
    preview: boolean,
  ): AskRequest {
    if (typeof question !== "string") {
      throw new PergamonInputError("question must be a string");
    }
    const text = question.trim();
    if (text.length === 0) {
      throw new PergamonInputError("question must not be empty");
    }
    if (text.length > 300) {
      throw new PergamonInputError("question must be at most 300 characters");
    }
    if (
      options.limit !== undefined &&
      (!Number.isInteger(options.limit) || options.limit < 1 || options.limit > 200)
    ) {
      throw new PergamonInputError("limit must be an integer from 1 to 200");
    }
    if (
      options.max_calls !== undefined &&
      (!Number.isInteger(options.max_calls) ||
        options.max_calls < 1 ||
        options.max_calls > 60)
    ) {
      throw new PergamonInputError("max_calls must be an integer from 1 to 60");
    }
    const request: AskRequest = {
      question: text,
      max_calls: options.max_calls ?? 20,
      preview,
      fresh: options.fresh ?? false,
    };
    if (options.limit !== undefined) {
      request.limit = options.limit;
    }
    if (options.previous !== undefined) {
      try {
        request.previous = parseSnapshot(options.previous, "previous snapshot");
      } catch (error) {
        if (error instanceof PergamonResponseError) {
          throw new PergamonInputError(error.message);
        }
        throw error;
      }
    }
    return request;
  }

  private async askReport(
    request: AskRequest,
    signal: AbortSignal | undefined,
  ): Promise<Report> {
    const result = await this.exchange("/v1/ask", request, signal, JSON_TYPE);
    if (!this.isSuccess(result.response)) {
      throw this.httpError(result.response, result.text);
    }
    if (result.contentType !== JSON_TYPE) {
      throw new PergamonResponseError(
        `Expected ${JSON_TYPE} from /v1/ask but received ${result.contentType || "no content type"}`,
      );
    }
    return parseReport(parseJsonText(result.text, "report"), "report");
  }

  private isSuccess(response: Response): boolean {
    return response.status >= 200 && response.status < 300;
  }

  private async exchange(
    path: string,
    body: AskRequest | Report | WorkflowRequest | WorkflowReport | undefined,
    signal: AbortSignal | undefined,
    accept: string,
  ): Promise<Exchange> {
    const controller = new AbortController();
    let timedOut = false;
    const timer: ReturnType<typeof setTimeout> = setTimeout(() => {
      timedOut = true;
      controller.abort();
    }, this.timeoutMs);
    const forwardAbort = (): void => {
      controller.abort();
    };
    if (signal !== undefined) {
      if (signal.aborted) {
        clearTimeout(timer);
        throw callerReason(signal);
      }
      signal.addEventListener("abort", forwardAbort, { once: true });
    }
    try {
      const response = await this.fetchImpl(`${this.baseUrl}${path}`, {
        method: body === undefined ? "GET" : "POST",
        headers: body === undefined ? { accept } : { "content-type": JSON_TYPE, accept },
        ...(body === undefined ? {} : { body: JSON.stringify(body) }),
        signal: controller.signal,
      });
      const text = await response.text();
      return { response, text, contentType: mediaType(response.headers.get("content-type")) };
    } catch (error) {
      if (signal !== undefined && signal.aborted) {
        throw callerReason(signal);
      }
      if (timedOut) {
        throw new PergamonTimeoutError(this.timeoutMs);
      }
      throw new PergamonNetworkError(
        `Request to ${path} failed before a complete response was received`,
        error,
      );
    } finally {
      clearTimeout(timer);
      if (signal !== undefined) {
        signal.removeEventListener("abort", forwardAbort);
      }
    }
  }

  private httpError(response: Response, text: string): PergamonHttpError {
    const headerRequestId = response.headers.get("x-request-id");
    const parsed = tryParseJson(text);
    let code: string | undefined;
    let message: string | undefined;
    let retryable: boolean | undefined;
    let retryAfterSeconds: number | undefined;
    let upstreamStatus: number | undefined;
    let details: JsonValue | undefined;
    let requestId = headerRequestId ?? undefined;

    if (isRecord(parsed)) {
      const bodyRequestId = parsed["request_id"];
      if (typeof bodyRequestId === "string") {
        requestId = bodyRequestId;
      }
      const error = parsed["error"];
      if (isRecord(error)) {
        if (typeof error["code"] === "string") {
          code = error["code"];
        }
        if (typeof error["message"] === "string") {
          message = error["message"];
        }
        if (typeof error["retryable"] === "boolean") {
          retryable = error["retryable"];
        }
        if (typeof error["retry_after_seconds"] === "number") {
          retryAfterSeconds = error["retry_after_seconds"];
        }
        if (typeof error["upstream_status"] === "number") {
          upstreamStatus = error["upstream_status"];
        }
        if (isJsonValue(error["details"])) {
          details = error["details"];
        }
      }
    }

    const summary = message ?? (summarizeBody(text) || response.statusText);
    const qualification = firstValidationError(details);
    const described = qualification === undefined ? summary : `${summary}: ${qualification}`;
    const prefix = code === undefined ? "HTTP" : `HTTP ${code}`;
    return new PergamonHttpError(
      `Pergamon request failed with ${prefix} ${response.status}: ${described}`,
      {
        status: response.status,
        code,
        requestId,
        retryable,
        retryAfterSeconds,
        upstreamStatus,
        details,
      },
    );
  }
}
