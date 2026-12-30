from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import JsonValue
from starlette.middleware.base import RequestResponseEndpoint

from pergamon import __version__
from pergamon.answer import ask
from pergamon.cache import CacheStore, build_cache
from pergamon.catalog import Catalog, CatalogResponse, CatalogStatus
from pergamon.config import Settings
from pergamon.contracts import (
    BatchExecuteRequest,
    BatchExecuteResponse,
    CapabilityListResponse,
    CapabilityMatch,
    DiscoveryResponse,
    ErrorDetail,
    ErrorResponse,
    ExecuteRequest,
    ExecuteResponse,
    NotCoveredMatch,
    ProviderDetail,
    ProviderExecuteRequest,
    ProviderListResponse,
    ProviderSummary,
)
from pergamon.coverage import TaskCoverage, task_coverage
from pergamon.documents import DocumentReport, DocumentRequest, read_document
from pergamon.errors import InvalidOptions, PergamonError
from pergamon.gateway import Gateway
from pergamon.guides import Skill, SkillSummary, get_skill, list_skills
from pergamon.http import HttpGateway
from pergamon.investigations import InvestigationRecipe, InvestigationReport, investigate
from pergamon.planning import PlanRequest, TaskPlan, build_plan
from pergamon.primitive_mappers import build_primitive_mappers
from pergamon.primitive_utils import PrimitiveMapperRegistry
from pergamon.primitives import primitive_catalog
from pergamon.probe import AccountProbeReport, ProbePreview, ProbeRequest, plan_probe, run_probe
from pergamon.providers.factory import build_adapters
from pergamon.questions import AskRequest, Report
from pergamon.registry import ProviderRegistry
from pergamon.research import Evidence, RecordsRequest, Research, ResearchRequest
from pergamon.tables import csv_lines
from pergamon.taxonomy import CategorySummary, category_summaries
from pergamon.workflow_models import WorkflowInfo, WorkflowReport, WorkflowRequest
from pergamon.workflows import list_workflows, run_workflow

logger = logging.getLogger("pergamon")


def create_app(
    settings: Settings | None = None,
    *,
    http_transport: httpx.AsyncBaseTransport | None = None,
    resolve_dns: bool = True,
    primitive_mappers: PrimitiveMapperRegistry | None = None,
    catalog: Catalog | None = None,
) -> FastAPI:
    settings = settings or Settings()
    http = HttpGateway(
        settings,
        transport=http_transport,
        resolve_dns=resolve_dns,
    )
    cache: CacheStore = build_cache(settings)
    registry = ProviderRegistry(build_adapters(settings, http))
    primitive_mappers = primitive_mappers or build_primitive_mappers()
    catalog = catalog or Catalog.load()
    gateway = Gateway(
        settings=settings,
        registry=registry,
        http=http,
        cache=cache,
        primitive_mappers=primitive_mappers,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        yield
        await http.close()
        await cache.close()

    app = FastAPI(
        title="Pergamon",
        version=__version__,
        description="The open-source data library you can run yourself.",
        lifespan=lifespan,
        docs_url="/docs" if settings.enable_docs else None,
        redoc_url=None,
        openapi_url="/openapi.json",
    )
    app.state.settings = settings
    app.state.http = http
    app.state.cache = cache
    app.state.registry = registry
    app.state.primitive_mappers = primitive_mappers
    app.state.catalog = catalog
    app.add_middleware(GZipMiddleware, minimum_size=1024)
    app.state.gateway = gateway

    @app.middleware("http")
    async def request_id_middleware(
        request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        request_id = request.headers.get("x-request-id", "")
        if not request_id or len(request_id) > 128:
            request_id = str(uuid.uuid4())
        request.state.request_id = request_id
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        return response

    @app.middleware("http")
    async def cache_headers_middleware(
        request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        response = await call_next(request)
        if request.method == "GET" and request.url.path.startswith(
            ("/v1/providers", "/v1/categories", "/v1/primitives", "/v1/catalog")
        ):
            response.headers["Cache-Control"] = "public, max-age=300"
        elif request.url.path.startswith(("/v1/ask", "/v1/workflows/")):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(PergamonError)
    async def pergamon_error_handler(request: Request, exc: PergamonError) -> JSONResponse:
        request_id = getattr(request.state, "request_id", str(uuid.uuid4()))
        body = ErrorResponse(
            error=ErrorDetail.from_exception(exc),
            request_id=request_id,
        )
        return JSONResponse(
            status_code=exc.status_code,
            content=body.model_dump(mode="json"),
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def request_validation_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        request_id = getattr(request.state, "request_id", str(uuid.uuid4()))
        body = ErrorResponse(
            error=ErrorDetail(
                code="invalid_request",
                message="Request validation failed",
                details={
                    "errors": [
                        {
                            "location": list(error["loc"]),
                            "message": error["msg"],
                            "type": error["type"],
                        }
                        for error in exc.errors()
                    ]
                },
            ),
            request_id=request_id,
        )
        return JSONResponse(status_code=422, content=body.model_dump(mode="json"))

    @app.exception_handler(Exception)
    async def unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
        request_id = getattr(request.state, "request_id", str(uuid.uuid4()))
        logger.exception("Unhandled request error", exc_info=exc)
        body = ErrorResponse(
            error=ErrorDetail(code="internal_error", message="Internal server error"),
            request_id=request_id,
        )
        return JSONResponse(status_code=500, content=body.model_dump(mode="json"))

    @app.get("/", include_in_schema=False)
    async def root() -> dict[str, str]:
        return {
            "name": "Pergamon",
            "version": __version__,
            "docs": "/docs",
            "providers": "/v1/providers",
        }

    @app.get("/healthz", tags=["system"])
    async def healthz() -> dict[str, object]:
        return {
            "status": "ok",
            "version": __version__,
            "providers": len(registry.all()),
        }

    @app.get("/v1/categories", tags=["providers"], response_model=list[CategorySummary])
    async def categories() -> list[CategorySummary]:
        """Browse the shared data-domain taxonomy with provider and operation counts."""
        return category_summaries(registry.all())

    @app.get("/v1/coverage", tags=["catalog"])
    async def coverage(q: str = "") -> list[TaskCoverage]:
        """Potential starting operations and evidence to verify. No publisher requests."""
        return task_coverage(q)

    @app.get("/v1/providers", response_model=ProviderListResponse, tags=["providers"])
    async def list_providers(category: str = "") -> ProviderListResponse:
        summaries = registry.summaries()
        if category:
            wanted = category.casefold()
            summaries = [
                summary
                for summary in summaries
                if summary.category and wanted in summary.category.casefold()
            ]
        return ProviderListResponse(providers=summaries)

    @app.get(
        "/v1/providers/search",
        response_model=list[ProviderSummary],
        tags=["providers"],
    )
    async def search_providers(q: str = "", limit: int = 20) -> list[ProviderSummary]:
        return registry.search(q, limit=max(1, min(limit, 100)))

    @app.get(
        "/v1/capabilities/search",
        response_model=list[NotCoveredMatch | CapabilityMatch],
        tags=["providers"],
    )
    async def search_capabilities(
        q: str = "", limit: int = 20
    ) -> list[NotCoveredMatch | CapabilityMatch]:
        """Tools for a plain question. A kind=not_covered row says that no source holds the fact."""
        return [
            *registry.not_covered(q),
            *registry.search_capabilities(q, limit=max(1, min(limit, 100))),
        ]

    @app.get("/v1/search", response_model=DiscoveryResponse, tags=["catalog"])
    async def discover(q: str = "", limit: int = 20) -> DiscoveryResponse:
        bounded = max(1, min(limit, 100))
        return DiscoveryResponse(
            providers=registry.search(q, limit=bounded),
            not_covered=registry.not_covered(q),
            capabilities=registry.search_capabilities(q, limit=bounded),
            catalog=catalog.search(query=q or None, limit=bounded).entries,
        )

    research = Research(registry, gateway, settings.timeout_for)

    @app.post("/v1/investigations/run", tags=["research"], response_model_exclude_none=True)
    async def investigation(
        request: InvestigationRecipe, http_request: Request,
        preview: bool = False, fresh: bool = False,
    ) -> InvestigationReport:
        """Preview or run a portable investigation with selected evidence follow-ups."""
        return await investigate(
            research, http, request, preview=preview, fresh=fresh,
            request_id=http_request.state.request_id,
        )

    @app.post("/v1/documents/read", tags=["research"], response_model_exclude_none=True)
    async def document(request: DocumentRequest) -> DocumentReport:
        """Find a phrase in a public USAC Form 470 attachment with precise citations."""
        return await read_document(http, request)

    @app.get("/v1/workflows", tags=["research"], response_model_exclude_none=True)
    async def workflows() -> list[WorkflowInfo]:
        """Browse named research workflows, input schemas and example requests."""
        return list_workflows()

    @app.post("/v1/workflows/run", tags=["research"], response_model_exclude_none=True)
    async def workflow(request: WorkflowRequest, http_request: Request) -> WorkflowReport:
        """Validate a plan locally or run it and obtain a reusable, cited table."""
        return await run_workflow(research, request, http_request.state.request_id)

    @app.post(
        "/v1/workflows/export", tags=["research"], response_class=StreamingResponse,
        responses={200: {"content": {"text/csv": {"schema": {"type": "string"}}}}},
    )
    def workflow_export(report: WorkflowReport) -> Response:
        """Check saved field references and export without another publisher call."""
        if not report.rows:
            raise InvalidOptions("No workflow rows to export. Inspect the report for details.")
        return StreamingResponse(
            csv_lines(report), media_type="text/csv",
            headers={
                "Content-Disposition": "attachment; filename=pergamon-workflow.csv",
                "X-Pergamon-Status": report.status,
            },
        )

    if settings.enable_ask:
        app.mount(
            "/ask",
            StaticFiles(directory=Path(__file__).with_name("workbench"), html=True),
            name="workbench",
        )

        @app.post("/v1/ask", tags=["research"], response_model_exclude_none=True)
        async def ask_question(request: AskRequest, http_request: Request) -> Report:
            """Answer a public question. Preview to inspect intended calls offline."""
            return await ask(research, request, http_request.state.request_id)

        @app.post(
            "/v1/ask.csv", tags=["research"], response_class=StreamingResponse,
            responses={
                200: {
                    "model": Report,
                    "description": "CSV when rows exist. Otherwise a JSON report with the status.",
                    "content": {"text/csv": {"schema": {"type": "string"}}},
                },
            },
        )
        async def ask_csv(request: AskRequest, http_request: Request) -> Response:
            """Return a cited CSV. Non-data responses retain their structured JSON status."""
            report = await ask(research, request, http_request.state.request_id)
            if not report.rows:
                return JSONResponse(report.model_dump(mode="json", exclude_none=True))
            return export_report(report)

        @app.post(
            "/v1/ask/export", tags=["research"], response_class=StreamingResponse,
            responses={200: {"content": {"text/csv": {"schema": {"type": "string"}}}}},
        )
        def export_report(report: Report) -> Response:
            """Export the supplied evidence exactly as captured, without querying publishers."""
            if not report.rows:
                raise InvalidOptions("No research rows to export. Inspect the report for details.")
            return StreamingResponse(
                csv_lines(report), media_type="text/csv",
                headers={
                    "Content-Disposition": "attachment; filename=pergamon.csv",
                    "X-Pergamon-Status": report.status,
                },
            )

    @app.post("/v1/plan", tags=["research"], response_model_exclude_none=True)
    async def plan_task(request: PlanRequest) -> TaskPlan:
        """Prepare validated record calls locally, without contacting any upstream."""
        return build_plan(registry, request, enable_ask=settings.enable_ask)

    @app.post("/v1/research", tags=["research"], response_model_exclude_none=True)
    async def search_sources(request: ResearchRequest, http_request: Request) -> Evidence:
        """Search a topic across public sources or preview the exact calls."""
        return await research.search(request, http_request.state.request_id)

    @app.post("/v1/records", tags=["research"], response_model_exclude_none=True)
    async def read_records(request: RecordsRequest, http_request: Request) -> Evidence:
        """Read compact records, including any detail or next_call returned by research."""
        return await research.read(request, http_request.state.request_id)

    @app.post("/v1/batch", response_model=BatchExecuteResponse, tags=["execute"])
    async def execute_batch(
        request: BatchExecuteRequest, http_request: Request
    ) -> BatchExecuteResponse:
        return await gateway.execute_batch(
            request,
            request_id=http_request.state.request_id,
        )

    @app.get(
        "/v1/providers/{provider_id}",
        response_model=ProviderDetail,
        tags=["providers"],
    )
    async def get_provider(provider_id: str) -> ProviderDetail:
        return registry.detail(provider_id)

    @app.get(
        "/v1/providers/{provider_id}/capabilities",
        response_model=CapabilityListResponse,
        tags=["providers"],
    )
    async def list_capabilities(provider_id: str) -> CapabilityListResponse:
        return CapabilityListResponse(
            provider=provider_id, capabilities=registry.detail(provider_id).capability_schemas
        )

    @app.get("/v1/catalog", response_model=CatalogResponse, tags=["catalog"])
    async def search_catalog(
        q: str | None = None,
        status: CatalogStatus | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> CatalogResponse:
        return catalog.search(
            query=q,
            status=status,
            limit=max(1, min(limit, 200)),
            offset=max(0, offset),
        )

    @app.get("/v1/catalog/status", tags=["catalog"])
    async def catalog_status() -> dict[str, JsonValue]:
        counts: dict[str, JsonValue] = dict(catalog.search(limit=1).status_counts)
        return {"status_counts": counts}

    @app.get("/v1/catalog/{slug}", tags=["catalog"])
    async def get_catalog_entry(slug: str) -> dict[str, JsonValue]:
        return catalog.get(slug).model_dump(mode="json")

    @app.get("/v1/skills", tags=["skills"])
    async def skills() -> list[SkillSummary]:
        """Find an offline research guide by its purpose."""
        return list_skills()

    @app.get("/v1/skills/{name}", tags=["skills"])
    async def skill(name: str) -> Skill:
        """Read one installed guide, including examples and interpretation rules."""
        return get_skill(name)

    @app.get("/v1/primitives", tags=["primitives"])
    async def primitive_schemas() -> dict[str, JsonValue]:
        return primitive_catalog()

    @app.get("/v1/primitives/coverage", tags=["primitives"])
    async def primitive_coverage() -> dict[str, JsonValue]:
        typed_raw = primitive_mappers.coverage()
        for adapter in registry.all():
            extra = adapter.primitive_capabilities()
            if extra:
                typed_raw.setdefault(adapter.provider_id, []).extend(sorted(extra))
        typed: dict[str, JsonValue] = {
            provider: list(dict.fromkeys(capabilities))
            for provider, capabilities in typed_raw.items()
        }
        generic: dict[str, JsonValue] = {}
        for adapter in registry.all():
            typed_capabilities = set(typed_raw.get(adapter.provider_id, []))
            generic[adapter.provider_id] = [
                capability.id
                for capability in adapter.descriptor.capabilities
                if capability.id not in typed_capabilities
            ]
        return {"typed": typed, "generic": generic}

    @app.post("/v1/scrape", response_model=ExecuteResponse, tags=["execute"])
    async def scrape(request: ExecuteRequest, http_request: Request) -> ExecuteResponse:
        return await gateway.execute_coalesced(
            request,
            request_id=http_request.state.request_id,
        )

    @app.post(
        "/v1/providers/{provider_id}/execute",
        response_model=ExecuteResponse,
        tags=["execute"],
    )
    async def execute_provider(
        provider_id: str,
        request: ProviderExecuteRequest,
        http_request: Request,
    ) -> ExecuteResponse:
        return await gateway.execute_provider(
            provider_id,
            request,
            request_id=http_request.state.request_id,
        )

    @app.post(
        "/v1/probe",
        response_model=ProbePreview | AccountProbeReport,
        tags=["research"],
    )
    async def probe_endpoint(
        request: ProbeRequest,
    ) -> ProbePreview | AccountProbeReport:
        """Preview or execute a multi-source zero-key account dossier probe."""
        ats = (
            (request.ats_provider, request.ats_board)
            if request.ats_provider and request.ats_board
            else None
        )
        preview = plan_probe(
            request.domain,
            ats=ats,
            company=request.company,
            ip=request.ip,
            trust_url=request.trust_url,
            ct_limit=request.ct_limit,
        )
        if request.preview:
            return preview
        return await run_probe(gateway, preview, fresh=request.fresh)

    return app
