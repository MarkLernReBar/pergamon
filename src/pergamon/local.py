"""Direct in-process access to Pergamon's research services.

:class:`Local` and :class:`AsyncLocal` run the same production services the HTTP
server and the CLI use — provider registry, gateway, cache and research — inside
the current process. No loopback server is started and nothing listens on a
port: methods call the same functions the ``/v1`` routes call, so a library user
sees exactly the reports, citations and errors the server produces, while a
shared provider stack is built once per session and closed on exit.

Use them as context managers so the stack closes cleanly:

>>> with Local() as local:
...     plan = local.plan("workflow hiring", inputs={"provider": "greenhouse", "board": "x"})
>>> async with AsyncLocal() as local:
...     report = await local.run_workflow(
...         {"workflow": "hiring", "inputs": {"provider": "greenhouse", "board": "x"}}
...     )

``plan``, ``list_workflows`` and the CSV exporters are offline: they validate and
render locally without touching the network. Live methods (``read_records``,
``run_workflow``, ``refresh_workflow``, ``ask``) contact publishers through the
configured transport; pass ``transport=`` to route them through, for example,
``httpx.MockTransport`` in tests. Question workflows (``ask``, ``preview``,
``refresh``) require ``Settings(enable_ask=True)``, like ``pergamon serve --ask``.

:class:`Local` delegates to an :class:`AsyncLocal` running on one dedicated
event-loop thread, because the shared HTTP stack binds to a single loop.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Coroutine, Mapping, Sequence
from pathlib import Path
from types import TracebackType
from typing import Self, TypeVar

import httpx
from pydantic import BaseModel, JsonValue, ValidationError

from pergamon.agent import AgentReply, AgentRequest, run_agent
from pergamon.answer import ask
from pergamon.answers import DirectoryPreview, RecordAction
from pergamon.cache import build_cache
from pergamon.client import AskUnavailable
from pergamon.config import Settings
from pergamon.documents import DocumentReport, DocumentRequest, read_document
from pergamon.errors import InvalidOptions
from pergamon.gateway import Gateway
from pergamon.http import HttpGateway
from pergamon.investigations import InvestigationRecipe, InvestigationReport, investigate
from pergamon.planning import PlanRequest, TaskPlan, build_plan
from pergamon.probe import AccountProbeReport, ProbePreview, plan_probe, run_probe
from pergamon.prospect_batch import BatchReport, batch
from pergamon.providers.factory import build_adapters
from pergamon.questions import AskRequest, Report
from pergamon.registry import ProviderRegistry
from pergamon.research import Evidence, RecordCall, RecordsRequest, Research
from pergamon.sessions import SessionStore
from pergamon.tables import csv_lines
from pergamon.workflow_models import (
    WorkflowInfo,
    WorkflowReport,
    WorkflowRequest,
    parse_workflow_request,
)
from pergamon.workflows import list_workflows as list_workflow_directory
from pergamon.workflows import run_workflow

__all__ = ["AsyncLocal", "AskUnavailable", "Local"]

_REQUEST_ID = "local"


def _first_problem(error: ValidationError, default: str) -> str:
    problem = error.errors()[0]
    where = ".".join(str(part) for part in problem["loc"]) or default
    return f"{where}: {problem['msg']}"


def _plan(
    registry: ProviderRegistry,
    settings: Settings,
    task: str,
    inputs: Mapping[str, JsonValue] | None,
    candidates: int,
    as_question: bool,
) -> TaskPlan:
    """Validate and plan locally. Never contacts a publisher."""
    try:
        request = PlanRequest(
            task=task,
            inputs=dict(inputs or {}),
            candidates=candidates,
            as_question=as_question,
        )
    except ValidationError as error:
        raise InvalidOptions(f"Invalid plan request: {_first_problem(error, 'task')}") from error
    return build_plan(registry, request, enable_ask=settings.enable_ask)


def _ask_request(
    question: str,
    *,
    limit: int | None,
    max_calls: int,
    preview: bool,
    fresh: bool,
) -> AskRequest:
    try:
        return AskRequest(
            question=question, limit=limit, max_calls=max_calls, preview=preview, fresh=fresh
        )
    except ValidationError as error:
        raise InvalidOptions(
            f"Invalid question request: {_first_problem(error, 'question')}. "
            "A question is 1-300 characters, limit is 1-200 and max_calls is 1-60."
        ) from error


def _question_refresh(report: Report) -> AskRequest:
    if report.snapshot is None:
        raise InvalidOptions(
            "Refresh needs a saved result with a snapshot. Keep a complete, partial or empty "
            "report; preview, clarify, unsupported and failed reports have no baseline."
        )
    recipe = report.recipe.model_copy(
        update={"previous": report.snapshot, "preview": False, "fresh": True}
    )
    return AskRequest.model_validate(recipe.model_dump())


def _workflow_request(request: WorkflowRequest | Mapping[str, JsonValue]) -> WorkflowRequest:
    """Validate the discriminated contract so bad input never reaches a publisher."""
    if isinstance(request, BaseModel):
        # Re-validate: a model edited after construction skips the same-recipe check.
        candidate: object = request.model_dump(mode="json")
    elif isinstance(request, Mapping):
        candidate = dict(request)
    else:
        raise InvalidOptions(
            "A workflow request is a typed request such as pergamon.workflow_models.Hiring "
            "or a dict with workflow, inputs and optional limit, preview, fresh and previous."
        )
    try:
        return parse_workflow_request(candidate)
    except ValidationError as error:
        raise InvalidOptions(
            f"Invalid workflow request: {_first_problem(error, 'workflow')}. "
            "Use list_workflows() for each workflow's input schema and example."
        ) from error


def _records_request(
    calls: RecordCall | Sequence[RecordCall],
    *,
    limit: int,
    preview: bool,
    first_available: bool,
) -> RecordsRequest:
    if isinstance(calls, RecordCall):
        items: list[RecordCall] = [calls]
    elif isinstance(calls, Sequence) and not isinstance(calls, (str, bytes)):
        items = list(calls)
    else:
        raise InvalidOptions("read_records takes a RecordCall or a sequence of RecordCall objects.")
    try:
        return RecordsRequest(
            calls=items, limit=limit, preview=preview, first_available=first_available
        )
    except ValidationError as error:
        raise InvalidOptions(f"Invalid record request: {_first_problem(error, 'calls')}") from error


def _report_csv(report: Report) -> str:
    """Render the held report. Raises InvalidOptions when there are no rows to export."""
    return "".join(csv_lines(report))


def _workflow_csv(report: WorkflowReport) -> str:
    """Render the held report. Raises InvalidOptions when there are no rows to export."""
    return "".join(csv_lines(report.revalidated()))


class AsyncLocal:
    """Asynchronous in-process session. Use as an async context manager so services close.

    >>> async with AsyncLocal() as local:
    ...     workflows = local.list_workflows()
    ...     report = await local.run_workflow(workflows[0].example)
    """

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        resolve_dns: bool = True,
    ) -> None:
        self._settings = settings or Settings()
        self._http = HttpGateway(self._settings, transport=transport, resolve_dns=resolve_dns)
        self._cache = build_cache(self._settings)
        registry = ProviderRegistry(build_adapters(self._settings, self._http))
        gateway = Gateway(
            settings=self._settings,
            registry=registry,
            http=self._http,
            cache=self._cache,
        )
        self._registry = registry
        self._gateway = gateway
        self._sessions = SessionStore(self._settings.session_dir)
        self._service = Research(registry, gateway, self._settings.timeout_for)
        self._closed = False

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
        if self._closed:
            return
        self._closed = True
        await self._http.close()
        await self._cache.close()

    def _require_open(self) -> None:
        if self._closed:
            raise RuntimeError("This session is closed. Create a new AsyncLocal for another.")

    def _require_ask_enabled(self) -> None:
        self._require_open()
        if not self._settings.enable_ask:
            raise AskUnavailable(
                "Question workflows are disabled in these settings. Construct Local or "
                "AsyncLocal with Settings(enable_ask=True), or run `pergamon serve --ask` "
                "for the HTTP route."
            )

    # Offline operations. These never touch the network and stay usable after aclose().

    def plan(
        self,
        task: str,
        *,
        inputs: Mapping[str, JsonValue] | None = None,
        candidates: int = 1,
        as_question: bool = False,
    ) -> TaskPlan:
        """Route a task, identifier or URL to calls or a workflow, entirely offline."""
        return _plan(
            self._registry,
            self._settings,
            task,
            inputs,
            candidates,
            as_question,
        )

    def list_workflows(self) -> list[WorkflowInfo]:
        """List the named workflows with their input schemas and runnable examples."""
        return list_workflow_directory()

    def csv(self, report: Report) -> str:
        """Export a question report you already hold. No request is made."""
        return _report_csv(report)

    def workflow_csv(self, report: WorkflowReport) -> str:
        """Export a workflow report you already hold. No request is made."""
        return _workflow_csv(report)

    # Live operations.

    async def read_records(
        self,
        calls: RecordCall | Sequence[RecordCall],
        *,
        limit: int = 3,
        preview: bool = False,
        first_available: bool = False,
    ) -> Evidence:
        """Read cited records for one or more validated calls."""
        self._require_open()
        request = _records_request(
            calls, limit=limit, preview=preview, first_available=first_available
        )
        return await self._service.read(request, _REQUEST_ID)

    async def ask(
        self,
        question: str,
        *,
        limit: int | None = None,
        max_calls: int = 20,
        fresh: bool = False,
    ) -> Report:
        """Research one public question. Requires ``Settings(enable_ask=True)``."""
        self._require_ask_enabled()
        request = _ask_request(
            question, limit=limit, max_calls=max_calls, preview=False, fresh=fresh
        )
        return await ask(self._service, request, _REQUEST_ID)

    async def preview(
        self,
        question: str,
        *,
        limit: int | None = None,
        max_calls: int = 20,
    ) -> Report:
        """Plan the intended calls without contacting any publisher (status ``preview``)."""
        self._require_ask_enabled()
        request = _ask_request(
            question, limit=limit, max_calls=max_calls, preview=True, fresh=False
        )
        return await ask(self._service, request, _REQUEST_ID)

    async def refresh(self, report: Report) -> Report:
        """Re-read a saved question and compare it with the report's snapshot."""
        self._require_ask_enabled()
        return await ask(self._service, _question_refresh(report), _REQUEST_ID)

    async def read_document(self, request: DocumentRequest) -> DocumentReport:
        self._require_open()
        return await read_document(self._http, request)

    async def investigate(
        self, recipe: InvestigationRecipe, *, preview: bool = False, fresh: bool = False
    ) -> InvestigationReport:
        self._require_open()
        return await investigate(self._service, self._http, recipe, preview=preview, fresh=fresh)

    async def prospects(self, path: Path, *, run: bool = False, limit: int = 3) -> BatchReport:
        """Preview or enrich a local CSV of business names and locations, retaining each row."""
        self._require_open()
        return await batch(self._service, path, run=run, limit=limit)

    async def agent(
        self, request: AgentRequest | RecordAction | DirectoryPreview | Mapping[str, JsonValue]
    ) -> AgentReply:
        """Preview a task, collect a bounded result, or reopen a session."""
        self._require_open()
        payload = (
            request.model_dump()
            if isinstance(request, (AgentRequest, RecordAction, DirectoryPreview)) else request
        )
        return await run_agent(self._service, self._sessions, AgentRequest.model_validate(payload))

    async def run_workflow(
        self, request: WorkflowRequest | Mapping[str, JsonValue]
    ) -> WorkflowReport:
        """Run one named workflow. Pass a typed request or a dict; both are checked locally."""
        self._require_open()
        return await run_workflow(self._service, _workflow_request(request), _REQUEST_ID)

    async def refresh_workflow(self, report: WorkflowReport) -> WorkflowReport:
        """Re-read a saved workflow and compare it with the report's snapshot."""
        self._require_open()
        return await run_workflow(self._service, _workflow_request(report.refresh()), _REQUEST_ID)

    async def probe(
        self,
        domain: str,
        *,
        run: bool = False,
        ats: tuple[str, str] | None = None,
        company: str | None = None,
        ip: str | None = None,
        trust_url: str | None = None,
        fresh: bool = False,
    ) -> ProbePreview | AccountProbeReport:
        """Preview or run a unified zero-key B2B account dossier probe."""
        self._require_open()
        preview = plan_probe(
            domain, ats=ats, company=company, ip=ip, trust_url=trust_url
        )
        if not run:
            return preview
        return await run_probe(self._gateway, preview, fresh=fresh)


_T = TypeVar("_T")


class Local:
    """Synchronous in-process session. Use as a context manager so services close.

    The shared provider stack runs on one dedicated event-loop thread, so every
    live call in the session shares one connection pool and cache.

    >>> with Local() as local:
    ...     inputs = {"provider": "ashby", "board": "docplanner"}
    ...     report = local.run_workflow({"workflow": "hiring", "inputs": inputs})
    """

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        resolve_dns: bool = True,
    ) -> None:
        self._core = AsyncLocal(settings=settings, transport=transport, resolve_dns=resolve_dns)
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._loop.run_forever, name="pergamon-local", daemon=True
        )
        self._thread.start()
        self._closed = False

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
        if self._closed:
            return
        self._closed = True
        try:
            asyncio.run_coroutine_threadsafe(self._core.aclose(), self._loop).result()
        finally:
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join()
            self._loop.close()

    def _call(self, awaitable: Coroutine[object, object, _T]) -> _T:
        if self._closed:
            awaitable.close()
            raise RuntimeError("This Local session is closed. Create a new Local for another.")
        return asyncio.run_coroutine_threadsafe(awaitable, self._loop).result()

    # Offline operations delegate directly; they never need the loop.

    def plan(
        self,
        task: str,
        *,
        inputs: Mapping[str, JsonValue] | None = None,
        candidates: int = 1,
        as_question: bool = False,
    ) -> TaskPlan:
        """Route a task, identifier or URL to calls or a workflow, entirely offline."""
        return self._core.plan(task, inputs=inputs, candidates=candidates, as_question=as_question)

    def list_workflows(self) -> list[WorkflowInfo]:
        """List the named workflows with their input schemas and runnable examples."""
        return self._core.list_workflows()

    def csv(self, report: Report) -> str:
        """Export a question report you already hold. No request is made."""
        return _report_csv(report)

    def workflow_csv(self, report: WorkflowReport) -> str:
        """Export a workflow report you already hold. No request is made."""
        return _workflow_csv(report)

    # Live operations run on the session's loop and re-raise real service errors.

    def read_records(
        self,
        calls: RecordCall | Sequence[RecordCall],
        *,
        limit: int = 3,
        preview: bool = False,
        first_available: bool = False,
    ) -> Evidence:
        """Read cited records for one or more validated calls."""
        return self._call(
            self._core.read_records(
                calls, limit=limit, preview=preview, first_available=first_available
            )
        )

    def ask(
        self,
        question: str,
        *,
        limit: int | None = None,
        max_calls: int = 20,
        fresh: bool = False,
    ) -> Report:
        """Research one public question. Requires ``Settings(enable_ask=True)``."""
        return self._call(self._core.ask(question, limit=limit, max_calls=max_calls, fresh=fresh))

    def preview(
        self,
        question: str,
        *,
        limit: int | None = None,
        max_calls: int = 20,
    ) -> Report:
        """Plan the intended calls without contacting any publisher (status ``preview``)."""
        return self._call(self._core.preview(question, limit=limit, max_calls=max_calls))

    def refresh(self, report: Report) -> Report:
        """Re-read a saved question and compare it with the report's snapshot."""
        return self._call(self._core.refresh(report))

    def read_document(self, request: DocumentRequest) -> DocumentReport:
        return self._call(self._core.read_document(request))

    def investigate(
        self, recipe: InvestigationRecipe, *, preview: bool = False, fresh: bool = False
    ) -> InvestigationReport:
        return self._call(self._core.investigate(recipe, preview=preview, fresh=fresh))

    def prospects(self, path: Path, *, run: bool = False, limit: int = 3) -> BatchReport:
        """Process a local business CSV through the same prospecting workflow."""
        return self._call(self._core.prospects(path, run=run, limit=limit))

    def agent(
        self, request: AgentRequest | RecordAction | DirectoryPreview | Mapping[str, JsonValue]
    ) -> AgentReply:
        """Pass an AgentRequest or the same arguments as the research tool."""
        return self._call(self._core.agent(request))

    def run_workflow(self, request: WorkflowRequest | Mapping[str, JsonValue]) -> WorkflowReport:
        """Run one named workflow. Pass a typed request or a dict; both are checked locally."""
        return self._call(self._core.run_workflow(request))

    def refresh_workflow(self, report: WorkflowReport) -> WorkflowReport:
        """Re-read a saved workflow and compare it with the report's snapshot."""
        return self._call(self._core.refresh_workflow(report))

    def probe(
        self,
        domain: str,
        *,
        run: bool = False,
        ats: tuple[str, str] | None = None,
        company: str | None = None,
        ip: str | None = None,
        trust_url: str | None = None,
        fresh: bool = False,
    ) -> ProbePreview | AccountProbeReport:
        """Preview or run a unified zero-key B2B account dossier probe."""
        return self._call(
            self._core.probe(
                domain,
                run=run,
                ats=ats,
                company=company,
                ip=ip,
                trust_url=trust_url,
                fresh=fresh,
            )
        )
