"""Read-only Python client for the opt-in HTTP question workflows.

The server exposes question research only when it is started with ``--ask``
(``Settings(enable_ask=True)``). This module talks to ``/v1/ask`` with the
shared :class:`pergamon.questions.AskRequest` and :class:`pergamon.questions.Report`
contracts, so a client sees exactly what ``pergamon ask`` sees: rows with cited
fields, a coverage block, and the server's status. Nothing here calls a provider
directly, caches reports, or rewrites a status.

Preview and refresh are the same request with different flags, mirroring the
CLI. CSV export is rendered from the report you already hold, through
:func:`pergamon.tables.csv_lines`, so it never re-reads the question.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import TracebackType
from typing import Self, cast

import httpx
from pydantic import JsonValue, ValidationError

from pergamon import __version__
from pergamon.contracts import ErrorResponse
from pergamon.errors import InvalidOptions, PergamonError
from pergamon.questions import AskRequest, Report
from pergamon.tables import csv_lines

__all__ = [
    "DEFAULT_BASE_URL",
    "AskUnavailable",
    "AsyncClient",
    "Client",
    "ClientError",
    "QuestionRejected",
]

DEFAULT_BASE_URL = "http://127.0.0.1:8000"
ASK_PATH = "/v1/ask"

ASK_GUIDANCE = (
    "This server does not expose question workflows (HTTP 404). "
    "Start it with `pergamon serve --ask` or set PERGAMON_ENABLE_ASK=true, "
    "then pass that address as base_url. `pergamon ask` runs the same lookup locally."
)
NETWORK_GUIDANCE = (
    "Cannot reach a Pergamon server. Start one with `pergamon serve --ask`, "
    "or point base_url at the server that runs with question workflows enabled."
)


class ClientError(PergamonError):
    """A server response the client cannot use. Carries the server's error code."""

    status_code = 502
    code = "client_error"


class AskUnavailable(ClientError):
    """The server exists but was started without ``--ask``."""

    status_code = 404
    code = "ask_unavailable"


class QuestionRejected(ClientError, InvalidOptions):
    """The server refused the question or its limits. The question was not researched."""

    status_code = 422
    code = "invalid_options"


def _payload(request: AskRequest) -> dict[str, JsonValue]:
    return cast(dict[str, JsonValue], request.model_dump(mode="json", exclude_none=True))


def _json(response: httpx.Response) -> JsonValue | None:
    try:
        return cast(JsonValue, response.json())
    except ValueError:
        return None


def _first_problem(error: ValidationError) -> str:
    problem = error.errors()[0]
    where = ".".join(str(part) for part in problem["loc"]) or "question"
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


def _failure(response: httpx.Response) -> ClientError:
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
            return QuestionRejected(
                message + " Check the question, limit (1-200) and max_calls (1-60).",
                details=detail.details,
                upstream_status=detail.upstream_status,
            )
        return ClientError(
            message,
            details=detail.details,
            upstream_status=detail.upstream_status,
        )
    if response.status_code in (404, 405):
        return AskUnavailable(ASK_GUIDANCE, upstream_status=response.status_code)
    return ClientError(
        f"Server returned HTTP {response.status_code} without a Pergamon error envelope. "
        f"Check that {ASK_PATH} is the question endpoint of this server.",
        upstream_status=response.status_code,
    )


def _report(response: httpx.Response) -> Report:
    if not response.is_success:
        raise _failure(response)
    payload = _json(response)
    if payload is None:
        raise ClientError(
            "Server returned a body that is not JSON. Check that base_url points at Pergamon "
            f"and that {ASK_PATH} answers question requests."
        )
    try:
        return Report.model_validate(payload)
    except ValidationError as error:
        raise ClientError(
            "Server returned a report that does not match the public contract. "
            f"First problem: {_first_problem(error)}",
            details=cast(JsonValue, error.errors(include_url=False)),
        ) from error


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

    async def _send(self, request: AskRequest) -> httpx.Response:
        try:
            return await self._http.post(ASK_PATH, json=_payload(request))
        except httpx.RequestError as error:
            raise ClientError(
                f"{NETWORK_GUIDANCE} Last error: {type(error).__name__}: {error}"
            ) from error
