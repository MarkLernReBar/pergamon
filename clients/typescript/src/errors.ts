import type { JsonValue, Report, ReportStatus, WorkflowReport, WorkflowStatus } from "./types.js";

/** Base class for every error this client raises. */
export class PergamonError extends Error {
  readonly code: string;

  constructor(message: string, code = "pergamon_error", options?: ErrorOptions) {
    super(message, options);
    this.name = "PergamonError";
    this.code = code;
  }
}

/** A local argument was rejected before any request was sent. */
export class PergamonInputError extends PergamonError {
  constructor(message: string) {
    super(message, "invalid_input");
    this.name = "PergamonInputError";
  }
}

/** The HTTP request never produced a response (connection, DNS, TLS, socket). */
export class PergamonNetworkError extends PergamonError {
  constructor(message: string, cause?: unknown) {
    super(message, "network_error", cause instanceof Error ? { cause } : undefined);
    this.name = "PergamonNetworkError";
  }
}

/** The client's own timeout elapsed while waiting for headers or body. */
export class PergamonTimeoutError extends PergamonError {
  readonly timeoutMs: number;

  constructor(timeoutMs: number) {
    super(`Pergamon request exceeded the client timeout of ${timeoutMs}ms`, "timeout");
    this.name = "PergamonTimeoutError";
    this.timeoutMs = timeoutMs;
  }
}

/** The caller's AbortSignal fired. */
export class PergamonAbortError extends PergamonError {
  constructor(message = "Pergamon request was aborted by the caller") {
    super(message, "aborted");
    this.name = "PergamonAbortError";
  }
}

export interface HttpErrorInit {
  status: number;
  code?: string;
  requestId?: string;
  retryable?: boolean;
  retryAfterSeconds?: number;
  upstreamStatus?: number;
  details?: JsonValue;
}

/** A non-2xx response, including the server's structured error when present. */
export class PergamonHttpError extends PergamonError {
  readonly status: number;
  readonly requestId: string | undefined;
  readonly retryable: boolean;
  readonly retryAfterSeconds: number | undefined;
  readonly upstreamStatus: number | undefined;
  readonly details: JsonValue | undefined;

  constructor(message: string, init: HttpErrorInit) {
    super(message, init.code ?? "http_error");
    this.name = "PergamonHttpError";
    this.status = init.status;
    this.requestId = init.requestId;
    this.retryable = init.retryable ?? false;
    this.retryAfterSeconds = init.retryAfterSeconds;
    this.upstreamStatus = init.upstreamStatus;
    this.details = init.details;
  }
}

/** A 2xx response whose body did not match the published JSON contract. */
export class PergamonResponseError extends PergamonError {
  constructor(message: string, cause?: unknown) {
    super(message, "invalid_response", cause instanceof Error ? { cause } : undefined);
    this.name = "PergamonResponseError";
  }
}

/**
 * `/v1/ask.csv` answered with JSON instead of CSV, which the server does for
 * every report that has no rows. The JSON report is retained when it parsed.
 */
export class PergamonCsvError extends PergamonError {
  readonly status: ReportStatus | null;
  readonly report: Report | undefined;

  constructor(status: ReportStatus | null, report: Report | undefined) {
    const reason =
      status === null
        ? "the server returned JSON instead of CSV"
        : `the server returned a JSON "${status}" report instead of CSV`;
    super(`CSV export is unavailable because ${reason}.`, "csv_unavailable");
    this.name = "PergamonCsvError";
    this.status = status;
    this.report = report;
  }
}

/**
 * `/v1/workflows/export` refused a saved workflow report because it has no
 * rows. The report and its status are retained.
 */
export class PergamonWorkflowCsvError extends PergamonError {
  readonly status: WorkflowStatus;
  readonly report: WorkflowReport;

  constructor(report: WorkflowReport) {
    super(
      `CSV export is unavailable because the workflow report has status "${report.status}" and no rows.`,
      "csv_unavailable",
    );
    this.name = "PergamonWorkflowCsvError";
    this.status = report.status;
    this.report = report;
  }
}
