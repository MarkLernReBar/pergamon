"""Read-only Python client for the HTTP question and named-workflow routes.

The server exposes question research only when it is started with ``--ask``
(``Settings(enable_ask=True)``). This module talks to ``/v1/ask`` with the
shared :class:`pergamon.questions.AskRequest` and :class:`pergamon.questions.Report`
contracts, so a client sees exactly what ``pergamon ask`` sees: rows with cited
fields, a coverage block, and the server's status. Nothing here calls a provider
directly, caches reports, or rewrites a status.

Preview and refresh are the same request with different flags, mirroring the
CLI. CSV export is rendered from the report you already hold, through
:func:`pergamon.tables.csv_lines`, so it never re-reads the question.

Named workflows (``/v1/workflows``) use the same transport, error envelope and local
CSV rendering with the contracts in :mod:`pergamon.workflow_models`. They do not need
``--ask``: their errors never tell you to enable it. A request is validated locally
with ``parse_workflow_request`` before anything is sent, whether you pass a typed request
or a plain dict.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import TracebackType
from typing import Self, cast

import httpx
from pydantic import BaseModel, JsonValue, TypeAdapter, ValidationError

from pergamon import __version__
from pergamon.contracts import ErrorDetail, ErrorResponse
from pergamon.errors import InvalidOptions, PergamonError
from pergamon.questions import AskRequest, Report
from pergamon.tables import csv_lines
from pergamon.workflow_models import (
    WorkflowInfo,
    WorkflowReport,
    WorkflowRequest,
    parse_workflow_request,
)

__all__ = [
    "DEFAULT_BASE_URL",
    "AskUnavailable",
    "AsyncClient",
    "Client",
    "ClientError",
    "QuestionRejected",
    "WorkflowRejected",
    "WorkflowUnavailable",
]

DEFAULT_BASE_URL = "http://127.0.0.1:8000"
ASK_PATH = "/v1/ask"
WORKFLOWS_PATH = "/v1/workflows"
WORKFLOW_RUN_PATH = "/v1/workflows/run"

ASK_GUIDANCE = (
    "This server does not expose question workflows (HTTP 404). "
    "Start it with `pergamon serve --ask` or set PERGAMON_ENABLE_ASK=true, "
    "then pass that address as base_url. `pergamon ask` runs the same lookup locally."
)
NETWORK_GUIDANCE = (
    "Cannot reach a Pergamon server. Start one with `pergamon serve --ask`, "
    "or point base_url at the server that runs with question workflows enabled."
)
WORKFLOW_GUIDANCE = (
    "This server does not expose named workflows (HTTP 404 or 405 at /v1/workflows). "
    "Point base_url at a Pergamon server version that serves them."
)
WORKFLOW_NETWORK_GUIDANCE = (
    "Cannot reach a Pergamon server. Start one with `pergamon serve`, "
    "or point base_url at a running server."
)


class ClientError(PergamonError):
    """A server response the client cannot use.

    ``error`` holds what the server said, with its code, whether to try again and after how many
    seconds. It is None when the server sent no Pergamon error. ``code`` names this exception.
    """

    status_code = 502
    code = "client_error"
    error: ErrorDetail | None = None

    def _said(self, detail: ErrorDetail) -> Self:
        self.error = detail
        self.retryable = detail.retryable
        if detail.retry_after_seconds is not None:
            self.headers = {"Retry-After": str(detail.retry_after_seconds)}
        return self


class AskUnavailable(ClientError):
    """The server exists but was started without ``--ask``."""

    status_code = 404
    code = "ask_unavailable"


class QuestionRejected(ClientError, InvalidOptions):
    """The server refused the question or its limits. The question was not researched."""

    status_code = 422
    code = "invalid_options"


class WorkflowUnavailable(ClientError):
    """The server answered, but has no named-workflow routes."""

    status_code = 404
    code = "workflow_unavailable"


class WorkflowRejected(ClientError, InvalidOptions):
    """The server refused the workflow request. Nothing was researched."""

    status_code = 422
    code = "invalid_options"


def _payload(request: BaseModel) -> dict[str, JsonValue]:
    return cast(dict[str, JsonValue], request.model_dump(mode="json", exclude_none=True))


def _json(response: httpx.Response) -> JsonValue | None:
    try:
        return cast(JsonValue, response.json())
    except ValueError:
        return None


def _first_problem(error: ValidationError, default: str = "question") -> str:
    problem = error.errors()[0]
    where = ".".join(str(part) for part in problem["loc"]) or default
    return f"{where}: {problem['msg']}"


def _request(
    question: str,
    *,
    limit: int | None,
    max_calls: int,
    preview: bool,
    fresh: bool,
) -> AskRequest:
    """Validate locally with the shared contract so bad options never reach the network."""
    try:
        return AskRequest(
            question=question, limit=limit, max_calls=max_calls, preview=preview, fresh=fresh
        )
    except ValidationError as error:
        raise InvalidOptions(
            f"Invalid question request: {_first_problem(error)}. "
            "A question is 1-300 characters, limit is 1-200 and max_calls is 1-60."
        ) from error


def _refresh_request(report: Report) -> AskRequest:
    if report.snapshot is None:
        raise InvalidOptions(
            "Refresh needs a saved result with a snapshot. Keep a complete, partial or empty "
            "report; preview, clarify, unsupported and failed reports have no baseline."
        )
    recipe = report.recipe.model_copy(
        update={"previous": report.snapshot, "preview": False, "fresh": True}
    )
    return AskRequest.model_validate(recipe.model_dump())


def _failure(
    response: httpx.Response,
    *,
    path: str = ASK_PATH,
    workflow: bool = False,
) -> ClientError:
    """Translate the server's error envelope, keeping its code and request id."""
    body = _json(response)
    envelope: ErrorResponse | None = None
    if isinstance(body, dict):
        try:
            envelope = ErrorResponse.model_validate(body)
        except ValidationError:
            envelope = None
    if envelope is not None:
        detail = envelope.error
        retried = " Retry later." if detail.retryable else ""
        message = (
            f"{detail.code}: {detail.message} (HTTP {response.status_code}, "
            f"request {envelope.request_id}).{retried}"
        )
        if response.status_code == 422:
            if workflow:
                return WorkflowRejected(
                    message + " Check the workflow name, its inputs and limit (1-20).",
                    details=detail.details,
                    upstream_status=detail.upstream_status,
                )._said(detail)
            return QuestionRejected(
                message + " Check the question, limit (1-200) and max_calls (1-60).",
                details=detail.details,
                upstream_status=detail.upstream_status,
            )._said(detail)
        return ClientError(
            message,
            details=detail.details,
            upstream_status=detail.upstream_status,
        )._said(detail)
    if response.status_code in (404, 405):
        if workflow:
            return WorkflowUnavailable(WORKFLOW_GUIDANCE, upstream_status=response.status_code)
        return AskUnavailable(ASK_GUIDANCE, upstream_status=response.status_code)
    return ClientError(
        f"Server returned HTTP {response.status_code} without a Pergamon error envelope. "
        f"Check that {path} is the matching endpoint of this server.",
        upstream_status=response.status_code,
    )


def _body(response: httpx.Response, *, path: str, workflow: bool) -> JsonValue:
    if not response.is_success:
        raise _failure(response, path=path, workflow=workflow)
    payload = _json(response)
    if payload is None:
        raise ClientError(
            "Server returned a body that is not JSON. Check that base_url points at Pergamon "
            f"and that {path} answers this request."
        )
    return payload


def _report(response: httpx.Response) -> Report:
    payload = _body(response, path=ASK_PATH, workflow=False)
    try:
        return Report.model_validate(payload)
    except ValidationError as error:
        raise ClientError(
            "Server returned a report that does not match the public contract. "
            f"First problem: {_first_problem(error)}",
            details=cast(JsonValue, error.errors(include_url=False)),
        ) from error


_WORKFLOW_LIST = TypeAdapter(list[WorkflowInfo])


def _workflow_request(request: WorkflowRequest | Mapping[str, JsonValue]) -> WorkflowRequest:
    """Validate with the shared discriminated contract, so bad input never reaches the network."""
    if isinstance(request, BaseModel):
        # Re-validate: a model edited after construction skips the same-recipe check.
        candidate: object = request.model_dump(mode="json")
    elif isinstance(request, Mapping):
        candidate = dict(request)
    else:
        raise InvalidOptions(
            "A workflow request is a typed request such as pergamon.workflow_models.Paper "
            "or a dict with workflow, inputs and optional limit, preview, fresh and previous."
        )
    try:
        return parse_workflow_request(candidate)
    except ValidationError as error:
        raise InvalidOptions(
            f"Invalid workflow request: {_first_problem(error, 'workflow')}. "
            "Use list_workflows() for each workflow's input schema and example."
        ) from error


def _workflow_refresh(report: WorkflowReport) -> WorkflowRequest:
    return _workflow_request(report.refresh())


def _workflows(response: httpx.Response) -> list[WorkflowInfo]:
    payload = _body(response, path=WORKFLOWS_PATH, workflow=True)
    try:
        return _WORKFLOW_LIST.validate_python(payload)
    except ValidationError as error:
        raise ClientError(
            "Server returned a workflow list that does not match the public contract. "
            f"First problem: {_first_problem(error, 'workflows')}",
            details=cast(JsonValue, error.errors(include_url=False)),
        ) from error


def _workflow_report(response: httpx.Response) -> WorkflowReport:
    payload = _body(response, path=WORKFLOW_RUN_PATH, workflow=True)
    try:
        return WorkflowReport.model_validate(payload)
    except ValidationError as error:
        raise ClientError(
            "Server returned a workflow report that does not match the public contract. "
            f"First problem: {_first_problem(error, 'report')}",
            details=cast(JsonValue, error.errors(include_url=False)),
        ) from error


def _workflow_csv(report: WorkflowReport) -> str:
    """Render the held report. Raises InvalidOptions when there are no rows to export."""
    return "".join(csv_lines(report.revalidated()))


def _unreachable(error: httpx.RequestError) -> ClientError:
    return ClientError(f"{WORKFLOW_NETWORK_GUIDANCE} Last error: {type(error).__name__}: {error}")


def _csv(report: Report) -> str:
    """Render the held report. Raises InvalidOptions when there are no rows to export."""
    return "".join(csv_lines(report))


def _headers(headers: Mapping[str, str] | None) -> dict[str, str]:
    merged = {"User-Agent": f"pergamon-python/{__version__}"}
    merged.update(headers or {})
    return merged


class Client:
    """Synchronous client. Use as a context manager so the connection pool closes.

    >>> with Client("http://127.0.0.1:8000") as client:
    ...     report = client.ask("Which charity holds EIN 13-1684331?")
    ...     assert report.status == "complete"
    """

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        *,
        timeout: float = 120.0,
        transport: httpx.BaseTransport | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        self._http = httpx.Client(
            base_url=base_url,
            timeout=timeout,
            transport=transport,
            headers=_headers(headers),
        )

    @property
    def base_url(self) -> str:
        return str(self._http.base_url)

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    def ask(
        self,
        question: str,
        *,
        limit: int | None = None,
        max_calls: int = 20,
        fresh: bool = False,
    ) -> Report:
        """Research one public question. ``limit`` defaults to the server's route size."""
        request = _request(question, limit=limit, max_calls=max_calls, preview=False, fresh=fresh)
        return _report(self._send(request))

    def preview(
        self,
        question: str,
        *,
        limit: int | None = None,
        max_calls: int = 20,
    ) -> Report:
        """Plan the intended calls without contacting any publisher (status ``preview``)."""
        request = _request(question, limit=limit, max_calls=max_calls, preview=True, fresh=False)
        return _report(self._send(request))

    def refresh(self, report: Report) -> Report:
        """Re-read a saved question and compare it with the report's snapshot."""
        return _report(self._send(_refresh_request(report)))

    def csv(self, report: Report) -> str:
        """Export a report you already hold. No request is made."""
        return _csv(report)

    def list_workflows(self) -> list[WorkflowInfo]:
        """List the named workflows with their input schemas and runnable examples."""
        return _workflows(self._get(WORKFLOWS_PATH))

    def run_workflow(self, request: WorkflowRequest | Mapping[str, JsonValue]) -> WorkflowReport:
        """Run one named workflow. Pass a typed request or a dict; both are checked locally."""
        return _workflow_report(self._post_workflow(_workflow_request(request)))

    def refresh_workflow(self, report: WorkflowReport) -> WorkflowReport:
        """Re-read a saved workflow and compare it with the report's snapshot."""
        return _workflow_report(self._post_workflow(_workflow_refresh(report)))

    def workflow_csv(self, report: WorkflowReport) -> str:
        """Export a workflow report you already hold. No request is made."""
        return _workflow_csv(report)

    def _get(self, path: str) -> httpx.Response:
        try:
            return self._http.get(path)
        except httpx.RequestError as error:
            raise _unreachable(error) from error

    def _post_workflow(self, request: WorkflowRequest) -> httpx.Response:
        try:
            return self._http.post(WORKFLOW_RUN_PATH, json=_payload(request))
        except httpx.RequestError as error:
            raise _unreachable(error) from error

    def _send(self, request: AskRequest) -> httpx.Response:
        try:
            return self._http.post(ASK_PATH, json=_payload(request))
        except httpx.RequestError as error:
            raise ClientError(
                f"{NETWORK_GUIDANCE} Last error: {type(error).__name__}: {error}"
            ) from error


class AsyncClient:
    """Asynchronous client with the same methods as :class:`Client`.

    >>> async with AsyncClient("http://127.0.0.1:8000") as client:
    ...     report = await client.ask("Which charity holds EIN 13-1684331?")
    """

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        *,
        timeout: float = 120.0,
        transport: httpx.AsyncBaseTransport | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        self._http = httpx.AsyncClient(
            base_url=base_url,
            timeout=timeout,
            transport=transport,
            headers=_headers(headers),
        )

    @property
    def base_url(self) -> str:
        return str(self._http.base_url)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    async def ask(
        self,
        question: str,
        *,
        limit: int | None = None,
        max_calls: int = 20,
        fresh: bool = False,
    ) -> Report:
        request = _request(question, limit=limit, max_calls=max_calls, preview=False, fresh=fresh)
        return _report(await self._send(request))

    async def preview(
        self,
        question: str,
        *,
        limit: int | None = None,
        max_calls: int = 20,
    ) -> Report:
        request = _request(question, limit=limit, max_calls=max_calls, preview=True, fresh=False)
        return _report(await self._send(request))

    async def refresh(self, report: Report) -> Report:
        return _report(await self._send(_refresh_request(report)))

    def csv(self, report: Report) -> str:
        return _csv(report)

    async def list_workflows(self) -> list[WorkflowInfo]:
        return _workflows(await self._get(WORKFLOWS_PATH))

    async def run_workflow(
        self, request: WorkflowRequest | Mapping[str, JsonValue]
    ) -> WorkflowReport:
        return _workflow_report(await self._post_workflow(_workflow_request(request)))

    async def refresh_workflow(self, report: WorkflowReport) -> WorkflowReport:
        return _workflow_report(await self._post_workflow(_workflow_refresh(report)))

    def workflow_csv(self, report: WorkflowReport) -> str:
        return _workflow_csv(report)

    async def _get(self, path: str) -> httpx.Response:
        try:
            return await self._http.get(path)
        except httpx.RequestError as error:
            raise _unreachable(error) from error

    async def _post_workflow(self, request: WorkflowRequest) -> httpx.Response:
        try:
            return await self._http.post(WORKFLOW_RUN_PATH, json=_payload(request))
        except httpx.RequestError as error:
            raise _unreachable(error) from error

    async def _send(self, request: AskRequest) -> httpx.Response:
        try:
            return await self._http.post(ASK_PATH, json=_payload(request))
        except httpx.RequestError as error:
            raise ClientError(
                f"{NETWORK_GUIDANCE} Last error: {type(error).__name__}: {error}"
            ) from error
