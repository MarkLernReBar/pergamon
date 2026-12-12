from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import get_args

import uvicorn
from pydantic import JsonValue, ValidationError

from pergamon.answer import ask
from pergamon.cache import build_cache
from pergamon.config import Settings
from pergamon.contracts import ErrorDetail, ExecuteRequest
from pergamon.errors import PergamonError
from pergamon.gateway import Gateway
from pergamon.guides import get_skill, list_skills
from pergamon.http import HttpGateway
from pergamon.planning import PlanRequest, TaskPlan, prepare
from pergamon.providers.factory import build_adapters
from pergamon.questions import AskRequest, Report
from pergamon.registry import ProviderRegistry
from pergamon.research import Evidence, RecordCall, RecordsRequest, Research, ResearchRequest, Topic
from pergamon.tables import csv_lines


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pergamon",
        description="Search public sources and follow evidence.",
        epilog="Start with research company 'Microsoft Corporation' or research papers <DOI>. "
        "Use plan for tasks, IDs or URLs. Pass detail, next_call or related to records. "
        "Use call only for full upstream data.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    serve = subparsers.add_parser("serve", help="Run the HTTP API")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)

    guides = subparsers.add_parser("skills", help="List offline skills or read one by name")
    guides.add_argument("name", nargs="?", help="Full skill name, e.g. pergamon-company")
    providers = subparsers.add_parser("providers", help="List registered providers")
    providers.add_argument("--count", action="store_true", help="Show exact totals only")
    mcp = subparsers.add_parser("mcp", help="Run the MCP stdio server")
    mcp.add_argument("--compact", action="store_true", help="Expose only five core tools")
    search = subparsers.add_parser("search", help="Find tools by task with input schemas")
    search.add_argument("query")
    search.add_argument("--limit", type=int, default=3)
    planner = subparsers.add_parser(
        "plan",
        help="Prepare validated calls locally from a task, identifier or URL",
        epilog='Try pergamon plan "alternative to Apollo" or pipe a validated plan to records -',
    )
    planner.add_argument("task")
    planner.add_argument("--inputs", default="{}", help="JSON object of known capability options")
    planner.add_argument("--candidates", type=int, default=1, help="Text alternatives to inspect")
    for interface in (serve, planner, mcp):
        interface.add_argument("--ask", action="store_true", help="Enable question workflows")
    question = subparsers.add_parser("ask", help="Research a public question with cited answers")
    question.add_argument("question")
    question.add_argument("--limit", type=int, help="Rows per window (lookup 10, cohort 200)")
    question.add_argument("--max-calls", type=int, default=20, help="Logical source-call budget")
    question.add_argument("--fresh", action="store_true", help="Bypass result cache")
    refresh = subparsers.add_parser("refresh", help="Re-run a saved question and compare rows")
    refresh.add_argument("report", help="Prior JSON report file or - for stdin")
    for interface in (question, refresh):
        interface.add_argument("--preview", action="store_true", help="Plan offline")
        interface.add_argument("--format", choices=["json", "csv"], default="json")
    research = subparsers.add_parser("research", help="Search a subject across cited sources")
    research.add_argument("topic", choices=get_args(Topic))
    research.add_argument("query")
    research.add_argument("--provider", action="append", dest="providers")
    research.add_argument("--fresh", action="store_true")
    records = subparsers.add_parser(
        "records",
        help="Follow record links or run compact calls",
        description="Accepts detail, related, next_call or any provider/capability/options call.",
        epilog="Pipe one result with pergamon research art Monet --provider artic --limit 1 "
        "| pergamon records - --follow detail. Use --record ID for several matches.",
    )
    records.add_argument(
        "calls", help="JSON call, array, records request or plan, file path, or - for stdin"
    )
    records.add_argument(
        "--follow",
        choices=["detail", "related", "next", "retry"],
        help="Follow a prior evidence response, including from stdin",
    )
    records.add_argument("--record", help="Select one exact record ID for detail or related")
    records.add_argument("--match-title", help="Match a title substring on the current source page")
    for command in (research, records):
        command.add_argument("--limit", type=int, default=3, help="Records per source")
        command.add_argument("--preview", action="store_true", help="Validate without network")

    records.set_defaults(limit=None)

    capabilities = subparsers.add_parser("capabilities", help="List provider capabilities")
    capabilities.add_argument("provider")

    call = subparsers.add_parser("call", help="Call one provider capability")
    call.add_argument("provider")
    call.add_argument("capability")
    call.add_argument("--options", default="{}", help="JSON object of capability options")
    call.add_argument("--cache-ttl", type=int, default=None)
    call.add_argument(
        "--compact", action="store_true", help="Use the records response with evidence"
    )
    call.add_argument("--limit", type=int, default=3, help="Records to show in compact mode")
    return parser


def _follow(evidence: Evidence, action: str, record_id: str | None) -> list[RecordCall]:
    if action in ("next", "retry"):
        if record_id:
            raise ValueError("--record selects detail or related only")
        calls = evidence.next_calls if action == "next" else evidence.retry_calls
    else:
        matches = [
            r for s in evidence.sources for r in s.records if record_id is None or r.id == record_id
        ]
        if len(matches) != 1:
            raise ValueError("Select exactly one result with --record ID")
        record = matches[0]
        links = (
            record.related if action == "related" else ([record.detail] if record.detail else [])
        )
        calls = [RecordCall.model_validate(link.model_dump()) for link in links]
    if not calls:
        raise ValueError(f"No {action} calls in the selected result")
    return calls


async def _call(args: argparse.Namespace) -> int:
    settings = Settings()
    http = HttpGateway(settings)
    cache = build_cache(settings)
    try:
        registry = ProviderRegistry(build_adapters(settings, http))
        gateway = Gateway(settings=settings, registry=registry, http=http, cache=cache)
        if args.command in ("ask", "refresh"):
            if args.command == "refresh":
                try:
                    raw_report = (
                        sys.stdin.read() if args.report == "-" else
                        await asyncio.to_thread(Path(args.report).read_text, encoding="utf-8")
                    )
                except OSError as exc:
                    raise ValueError("Provide a saved JSON report or - for stdin") from exc
                prior = Report.model_validate_json(raw_report)
                if not prior.snapshot:
                    raise ValueError("Refresh needs a prior result with a snapshot")
                question = prior.recipe.model_copy(update={
                    "fresh": True, "previous": prior.snapshot, "preview": args.preview,
                })
            else:
                question = AskRequest(
                    question=args.question, limit=args.limit, max_calls=args.max_calls,
                    preview=args.preview, fresh=args.fresh,
                )
            report = await ask(Research(registry, gateway, settings.timeout_for), question, "cli")
            if args.format == "csv" and report.rows:
                sys.stdout.writelines(csv_lines(report))
            else:
                print(report.model_dump_json(indent=2, exclude_none=True),
                      file=sys.stderr if args.format == "csv" else sys.stdout)
            return {
                "complete":0,"preview":0,"partial":3,"failed":1,"empty":4,
                "clarify":2,"unsupported":2,
            }[report.status]
        if args.command == "plan":
            from pergamon.intent import plan_question
            planner = plan_question if args.ask or settings.enable_ask else prepare
            prepared = planner(
                registry,
                PlanRequest(
                    task=args.task, inputs=json.loads(args.inputs), candidates=args.candidates
                ),
            )
            print(prepared.model_dump_json(indent=2, exclude_none=True))
            return 0 if prepared.calls else 1
        if args.command == "search":
            hits = registry.search_capabilities(args.query, limit=max(1, min(100, args.limit)))
            print(json.dumps([hit.model_dump(mode="json") for hit in hits], indent=2))
            return 0 if hits else 1
        if args.command == "call" and args.compact:
            args.command = "records"
            args.preview = False
            args.calls = json.dumps(
                {
                    "provider": args.provider,
                    "capability": args.capability,
                    "options": json.loads(args.options),
                    "cache_ttl_seconds": args.cache_ttl,
                }
            )
        if args.command in ("research", "records"):
            service = Research(registry, gateway, settings.timeout_for)
            if args.command == "research":
                result = await service.search(
                    ResearchRequest(
                        topic=args.topic,
                        query=args.query,
                        limit=args.limit,
                        providers=args.providers,
                        preview=args.preview,
                        fresh=args.fresh,
                    ),
                    "cli",
                )
            else:
                if args.calls == "-":
                    raw = json.load(sys.stdin)
                elif args.calls.lstrip().startswith(("{", "[")):
                    raw = json.loads(args.calls)
                else:
                    try:
                        text = await asyncio.to_thread(Path(args.calls).read_text, encoding="utf-8")
                    except OSError as exc:
                        raise ValueError(
                            "Supply a call, array, readable JSON file or - for stdin"
                        ) from exc
                    raw = json.loads(text)
                if getattr(args, "follow", None):
                    raw = _follow(Evidence.model_validate(raw), args.follow, args.record)
                elif getattr(args, "record", None):
                    raise ValueError("Use --record with --follow detail or related")
                elif isinstance(raw, dict) and "sources" in raw:
                    raise ValueError(
                        "For an evidence response, use --follow detail|related|next|retry"
                    )
                elif isinstance(raw, dict) and "route" in raw:
                    prepared = TaskPlan.model_validate(raw)
                    if not prepared.calls:
                        raise ValueError(prepared.guidance)
                    raw = prepared.calls
                if isinstance(raw, dict) and "calls" in raw:
                    payload = raw
                else:
                    payload = {"calls": raw if isinstance(raw, list) else [raw]}
                if args.limit is not None:
                    payload["limit"] = args.limit
                if args.preview:
                    payload["preview"] = True
                request = RecordsRequest.model_validate(payload)
                if getattr(args, "match_title", None):
                    request.calls = [
                        RecordCall.model_validate(
                            {**c.model_dump(), "match_title": args.match_title, "start": 0}
                        )
                        for c in request.calls
                    ]
                result = await service.read(request, "cli")
            print(result.model_dump_json(indent=2, exclude_none=True))
            return {"partial": 3, "failed": 1, "empty": 4}.get(result.status, 0)
        raw_options: JsonValue = json.loads(args.options)
        if not isinstance(raw_options, dict):
            raise ValueError("--options must be a JSON object")
        options: dict[str, JsonValue] = raw_options
        response = await gateway.execute(
            ExecuteRequest(
                provider=args.provider,
                capability=args.capability,
                options=options,
                cache_ttl_seconds=args.cache_ttl,
            ),
            request_id="cli",
        )
        print(json.dumps(response.model_dump(mode="json"), indent=2))
        return 0
    finally:
        await http.close()
        await cache.close()


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "skills":
        if not args.name:
            for skill in list_skills():
                print(f"{skill.name}\t{skill.description}")
            return 0
        try:
            print(get_skill(args.name).instructions)
        except PergamonError as exc:
            print(exc.message, file=sys.stderr)
            return 1
        return 0
    if args.command == "serve":
        from pergamon.app import create_app

        uvicorn.run(
            create_app(Settings(enable_ask=True)) if args.ask else "pergamon.app:create_app",
            factory=not args.ask,
            host=args.host,
            port=args.port,
            log_level=Settings().log_level.lower(),
        )
        return 0
    if args.command == "mcp":
        from pergamon.mcp_server import main as mcp_main

        mcp_main(compact=args.compact, enable_ask=args.ask)
        return 0
    if args.command == "providers":
        settings = Settings()
        http = HttpGateway(settings)
        try:
            registry = ProviderRegistry(build_adapters(settings, http))
            if args.count:
                sources = registry.summaries()
                print(json.dumps({
                    "providers": len(sources),
                    "capabilities": sum(len(s.capabilities) for s in sources),
                    "publisher_catalogs": sum(s.id.startswith("portal-") for s in sources),
                }))
                return 0
            for summary in registry.summaries():
                print(f"{summary.id}\t{summary.name}\t{', '.join(summary.capabilities)}")
            return 0
        finally:
            asyncio.run(http.close())
    if args.command == "capabilities":
        settings = Settings()
        http = HttpGateway(settings)
        try:
            registry = ProviderRegistry(build_adapters(settings, http))
            detail = registry.detail(args.provider)
            print(json.dumps(detail.capability_schemas, indent=2))
            return 0
        finally:
            asyncio.run(http.close())
    if args.command in ("call", "research", "search", "records", "plan", "ask", "refresh"):
        try:
            return asyncio.run(_call(args))
        except PergamonError as exc:
            error = ErrorDetail.from_exception(exc)
            print(error.model_dump_json(exclude_none=True), file=sys.stderr)
            return 1
        except (ValidationError, ValueError) as exc:
            print(json.dumps({"code": "invalid_request", "message": str(exc)}), file=sys.stderr)
            return 2
    return 2


if __name__ == "__main__":
    sys.exit(main())
