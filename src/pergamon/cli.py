from __future__ import annotations

import argparse
import asyncio
import csv
import io
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import get_args

import uvicorn
from pydantic import JsonValue, ValidationError

from pergamon import __version__
from pergamon.agent import AgentRequest, Part, run_agent, search_tasks
from pergamon.answer import ask
from pergamon.assessment import export_answers
from pergamon.brief import brief
from pergamon.cache import build_cache
from pergamon.config import Settings
from pergamon.contracts import ErrorDetail, ExecuteRequest
from pergamon.coverage import task_coverage
from pergamon.documents import DocumentRequest, read_document
from pergamon.errors import PergamonError
from pergamon.exports import (
    ExportError,
    ExportRejected,
    ExportStatus,
    export_changes,
    next_recipe,
    result_status,
)
from pergamon.gateway import Gateway
from pergamon.guides import get_skill, list_skills
from pergamon.http import HttpGateway
from pergamon.investigations import InvestigationRecipe, investigate
from pergamon.planning import PlanRequest, TaskPlan, build_plan
from pergamon.private_files import write_private
from pergamon.probe import (
    format_probe_markdown,
    format_probe_summary,
    plan_batch_csv,
    plan_probe,
    run_batch_probe,
    run_probe,
)
from pergamon.providers.drug_discounts import import_hrsa_340b
from pergamon.providers.factory import build_adapters
from pergamon.providers.lakehouse import (
    import_faa_aircraft,
    import_fmcsa_fleets,
    import_form5500,
    import_osha_ita,
    lakehouse_status,
    register_table,
)
from pergamon.questions import AskRequest, CitedTable, Report
from pergamon.registry import ProviderRegistry
from pergamon.research import (
    Evidence,
    RecordCall,
    RecordsRequest,
    Research,
    ResearchRequest,
    Topic,
)
from pergamon.sales_facts import fact_map, matching_facts, matching_gaps
from pergamon.sessions import SessionStore
from pergamon.tables import csv_lines, query_digest
from pergamon.taxonomy import category_summaries
from pergamon.watch import watch_once
from pergamon.workflow_models import (
    WorkflowReport,
    WorkflowRequest,
    parse_workflow_request,
)
from pergamon.workflows import list_workflows, run_workflow

_EXPORT_EXITS: dict[ExportStatus, int] = {"complete": 0, "partial": 3, "empty": 4}
_REJECT_EXITS: dict[str, int] = {"no_rows": 4}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pergamon",
        description=f"Pergamon {__version__} · Search public sources and follow evidence.",
        epilog="Start with agent 'TASK' to preview a cited table offline. "
        "Use ask 'Which charity holds EIN 13-1684331?' or research papers <DOI>. "
        "Use plan for tasks, IDs or URLs. Pass detail, next_call or related to records. "
        "Use call only for full upstream data.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--status",
        action="store_true",
        help="Show version, provider counts, DuckDB lakehouse, and .pergamon/ cache status",
    )
    subparsers = parser.add_subparsers(dest="command", required=False)

    status_cmd = subparsers.add_parser(
        "status",
        help="Show version, provider counts, DuckDB lakehouse, and .pergamon/ cache status",
    )
    status_cmd.add_argument("--json", action="store_true", help="Output status as JSON")

    agent = subparsers.add_parser(
        "agent", help="Collect answers, preview a task, or reopen a cited table",
        epilog="Runs live by default; pass --preview for an offline plan. For example, "
        "pergamon agent 'Which charity holds EIN 13-1684331?'. "
        "Use --session-dir DIR to save evidence. Reopen with --session ID --part show.",
    )
    target = agent.add_mutually_exclusive_group(required=True)
    target.add_argument("task", nargs="?", help="Question, identifier or workflow NAME")
    target.add_argument("--session", help="ID of a saved local session")
    agent.add_argument("--inputs", help="JSON task inputs or saved selectors. Use - for stdin.")
    agent.add_argument("--run", action="store_true", help="Execute publisher reads (default)")
    agent.add_argument(
        "--preview", action="store_true", help="Preview offline without publisher reads"
    )
    agent.add_argument("--limit", type=int,
                       help="Records per source, default 20. Prospect defaults to 3 sites.")
    agent.add_argument("--max-pages", type=int, default=1,
                       help="Maximum publisher windows this run, default 1")
    agent.add_argument("--session-dir", type=Path, help="Private directory for local evidence")
    agent.add_argument("--part", choices=get_args(Part), help="What to read from --session")
    agent.add_argument("--page", type=int, help="Local answer page for show")
    agent.add_argument("--key", help="Answer key for detail or evidence")
    agent.add_argument("--person-name", help="Exact full name for --part evidence")
    agent.add_argument("--record-id", help="Publisher record for --part evidence")
    agent.add_argument("--field", action="append", help="Field for --part evidence (repeatable)")
    agent.add_argument("--fresh", action="store_true", help="Bypass cached results")
    agent.add_argument("--csv", type=Path, help="Save the accumulated table to a new file")
    prospects = subparsers.add_parser(
        "prospects", help="Enrich a local CSV list of companies with directory evidence",
        description="Use a license export or name, location and optional id, website and phone. "
        "Pass --preview to check rows locally before contacting directories.",
    )
    prospects.add_argument("file", type=Path, help="CSV with one header row")
    prospects.add_argument("--run", action="store_true", help="Read public directories (default)")
    prospects.add_argument(
        "--preview", action="store_true", help="Preview locally without reading directories"
    )
    prospects.add_argument("--limit", type=int, default=3, help="Candidate sites per input")
    prospects.add_argument("--csv", type=Path, help="Write a new cited CSV with every input row")
    probe = subparsers.add_parser(
        "probe",
        help="Run zero-key account dossiers (1 or more domains, or --csv) with --format and -o",
        description="Queries public protocol and disclosure sources in parallel by default. "
        "Pass --preview for an offline plan. Supports multiple domains, --csv, "
        "--format summary|md|json, and -o/--output to save into .pergamon/.",
    )
    probe.add_argument(
        "domains", nargs="*", help="One or more bare domains (e.g. stripe.com linear.app)"
    )
    probe.add_argument(
        "--csv", dest="probe_csv", type=Path, help="CSV with domain/website column for batch mode"
    )
    probe.add_argument("--run", action="store_true", help="Execute live public probes (default)")
    probe.add_argument("--preview", action="store_true", help="Preview probe calls offline")
    probe.add_argument("--ats", help="Optional ATS board: provider:board (greenhouse|lever|ashby)")
    probe.add_argument("--company", help="Optional issuer name for SEC Form D funding search")
    probe.add_argument("--ip", help="Optional public IP address for IP-to-company attribution")
    probe.add_argument("--trust-url", help="Optional explicit HTTPS subprocessor/trust URL")
    probe.add_argument("--ct-limit", type=int, default=50, help="Max CT-log subdomains to return")
    probe.add_argument(
        "--format",
        dest="probe_format",
        choices=["json", "md", "summary"],
        default="json",
        help="Output format (summary for compact LLM context, md for Markdown dossier, json)",
    )
    probe.add_argument(
        "-o", "--output", "--out", dest="out", type=Path, help="Save output to file (creates dirs)"
    )
    probe.add_argument(
        "--concurrency", type=int, default=3, help="Max parallel accounts in multi-domain/CSV mode"
    )
    probe.add_argument("--fresh", action="store_true", help="Bypass cached results")

    ip_cmd = subparsers.add_parser(
        "ip",
        help="Attribute one or more public IP addresses to organizations (free WebSights)",
    )
    ip_cmd.add_argument("ips", nargs="+", help="One or more public IPv4/IPv6 addresses")
    ip_cmd.add_argument(
        "--format", dest="ip_format", choices=["summary", "json"], default="summary"
    )
    ip_cmd.add_argument("-o", "--output", dest="out", type=Path, help="Save output to file")

    sizing_cmd = subparsers.add_parser(
        "sizing",
        help="Extract vertical sizing metrics (hotel rooms, units, beds, trucks, seats, sq ft)",
        description="Pass --url to extract schema.org and page text sizing metrics, or --bbox "
        "min_lon,min_lat,max_lon,max_lat to query OpenStreetMap capacity tags directly.",
    )
    sizing_target = sizing_cmd.add_mutually_exclusive_group(required=True)
    sizing_target.add_argument("--url", help="Public HTTPS company or property URL")
    sizing_target.add_argument(
        "--bbox", help="Bounding box as min_lon,min_lat,max_lon,max_lat (max 1.0 deg span)"
    )
    sizing_cmd.add_argument(
        "--tag", default="tourism=hotel", help="OSM key=value tag (default: tourism=hotel)"
    )
    sizing_cmd.add_argument(
        "--require", dest="require_tag", help="Required OSM sizing tag (e.g. rooms, beds, seats)"
    )
    sizing_cmd.add_argument("--query", help="Optional name filter for OSM results")
    sizing_cmd.add_argument(
        "--metrics", help="Comma-separated metric types for --url (e.g. rooms,units,beds)"
    )
    sizing_cmd.add_argument("--limit", type=int, default=10, help="Max OSM places to return")
    sizing_cmd.add_argument(
        "--format", dest="sizing_format", choices=["summary", "json"], default="summary"
    )
    sizing_cmd.add_argument("-o", "--output", dest="out", type=Path, help="Save output to file")
    lh = subparsers.add_parser(
        "lakehouse",
        help="Inspect or import local Parquet lakehouse stores (Form 5500, OSHA, FMCSA, FAA, 340B)",
    )
    lh_sub = lh.add_subparsers(dest="lakehouse_action", required=True)
    lh_status = lh_sub.add_parser("status", help="Show DuckDB and local store status")
    lh_status.add_argument("--store", type=Path, help="Override PERGAMON_LAKEHOUSE_DIR")
    lh_imp = lh_sub.add_parser("import", help="Convert a public CSV/ZIP into local Parquet")
    lh_imp.add_argument(
        "dataset",
        choices=["form5500", "osha-ita", "fmcsa-fleets", "faa-aircraft", "hrsa-340b"],
    )
    lh_imp.add_argument("--file", required=True, type=Path, help="Downloaded public CSV or ZIP")
    lh_imp.add_argument("--store", type=Path, help="Target lakehouse directory")
    lh_reg = lh_sub.add_parser(
        "register",
        help="Register any public CSV, ZIP, or Parquet file as a queryable lakehouse table",
    )
    lh_reg.add_argument("name", help="Table name (lowercase letters, digits, - or _)")
    lh_reg.add_argument("--file", required=True, type=Path, help="Local CSV, ZIP, or Parquet file")
    lh_reg.add_argument("--store", type=Path, help="Target lakehouse directory")
    lh_reg.add_argument("--description", help="Optional human description of this dataset")
    subparsers.add_parser("doctor", help="Check the install and available sources offline")
    setup = subparsers.add_parser("setup", help="Preview the local MCP configuration")
    setup.add_argument("client", choices=["claude", "codex", "cursor"])
    setup.add_argument("--apply", action="store_true", help="Install the previewed entry")
    watch = subparsers.add_parser("watch", help="Compare a workflow against a private baseline")
    watch.add_argument("recipe", help="Workflow recipe file or - for stdin")
    watch.add_argument("--state", required=True, type=Path, help="One state file per recipe")
    watch.add_argument("--interval", type=int, help="Repeat every N seconds until stopped")
    watch.set_defaults(name=None, inputs=None, limit=None, preview=False, fresh=True)
    book = subparsers.add_parser("investigate", help="Run a portable investigation recipe")
    book.add_argument("file", help="JSON file or - for stdin")
    book.add_argument("--preview", action="store_true", help="Validate offline")
    book.add_argument("--fresh", action="store_true", help="Bypass cached responses")
    book.add_argument("--csv", metavar="STEP", help="Export one step with citations")

    doc = subparsers.add_parser("document", help="Read a USAC Form 470 attachment")
    doc.add_argument("url")
    doc.add_argument("--phrase")
    doc.add_argument("--limit", type=int, default=8)
    doc.add_argument("--preview", action="store_true")

    serve = subparsers.add_parser("serve", help="Run the HTTP API")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)

    coverage = subparsers.add_parser("coverage", help="Check which parts of a task are covered")
    coverage.add_argument("query", nargs="?", default="", help="Task, fit or provider keywords")
    facts = subparsers.add_parser(
        "facts", help="See which source holds a fact about a company, such as fleet size"
    )
    facts.add_argument("question", nargs="?", default="", help="Plain question. Omit to list all.")
    guides = subparsers.add_parser("skills", help="List offline skills or read one by name")
    guides.add_argument("name", nargs="?", help="Full skill name, e.g. pergamon-company")
    categories = subparsers.add_parser(
        "categories", help="List data categories and provider counts"
    )
    categories.add_argument(
        "query", nargs="?", default="", help="Filter by category name, description or keyword"
    )
    providers = subparsers.add_parser("providers", help="List registered providers")
    providers.add_argument("--count", action="store_true", help="Show exact totals only")
    providers.add_argument("--category", help="Only providers in this category")
    mcp = subparsers.add_parser("mcp", help="Run the MCP stdio server")
    mcp.add_argument("--compact", action="store_true", help="Expose only five core tools")
    search = subparsers.add_parser("search", help="Find tools by task with input schemas")
    search.add_argument("query")
    search.add_argument("--capabilities-only", action="store_true",
                        help="Return only individual provider operations")
    search.add_argument("--limit", type=int, default=3)
    planner = subparsers.add_parser(
        "plan",
        help="Prepare validated calls locally from a task, identifier or URL",
        epilog='Try pergamon plan "alternative to Apollo" or pipe a validated plan to records -',
    )
    planner.add_argument("task")
    planner.add_argument(
        "--recipe", action="store_true",
        help="Emit portable workflow JSON for workflow --recipe - (no publisher calls)",
    )
    planner.add_argument("--inputs", default="{}", help="JSON object of known capability options")
    planner.add_argument("--candidates", type=int, default=1, help="Text alternatives to inspect")
    planner.add_argument(
        "--ask", action="store_true", help="Get a local question_status without any source reads"
    )
    for interface in (serve, mcp):
        interface.add_argument("--ask", action="store_true", help="Enable question workflows")
    question = subparsers.add_parser(
        "ask",
        help="Research a public question with cited answers",
        description="Read status first. The answers are in rows[].fields. Each field points "
        "to a record in sources. Check coverage, gaps and conflicts before making a claim.",
        epilog="Try pergamon ask 'Which charity holds EIN 13-1684331?' --preview. "
        "Check coverage.possible_providers, then remove --preview to read records. "
        "Exit 3 retains partial rows, 4 means empty, 2 needs clarification or a different "
        "request, and 1 means the investigation failed.",
    )
    question.add_argument("question")
    question.add_argument("--limit", type=int, help="Rows per window (lookup 10, cohort 200)")
    question.add_argument("--max-calls", type=int, default=20, help="Logical source-call budget")
    question.add_argument("--fresh", action="store_true", help="Bypass result cache")
    refresh = subparsers.add_parser("refresh", help="Re-run a saved question and compare rows")
    refresh.add_argument("report", help="Prior JSON report file or - for stdin")
    for interface in (question, refresh):
        interface.add_argument("--preview", action="store_true", help="Plan offline")
        interface.add_argument("--format", choices=["json", "csv"], default="json")
    workflows = subparsers.add_parser("workflows", help="List workflow inputs and examples")
    workflows.add_argument("name", nargs="?", help="Show one workflow and its input schema")
    workflow = subparsers.add_parser(
        "workflow", help="Run a named research workflow or refresh saved evidence",
        epilog="""pergamon workflow company --inputs '{"lei":"6354003LMZZAKOPXLX69"}'""",
    )
    workflow.add_argument("name", nargs="?")
    workflow.add_argument("--inputs", help="Workflow inputs as a JSON object or - for stdin")
    workflow.add_argument("--limit", type=int, help="Records per starting source (1-20)")
    workflow.add_argument("--preview", action="store_true", help="Validate the plan offline")
    workflow.add_argument("--fresh", action="store_true", help="Bypass cached evidence")
    workflow.add_argument("--format", choices=["json", "csv"], default="json")
    saved = workflow.add_mutually_exclusive_group()
    saved.add_argument("--refresh", metavar="FILE", help="Repeat a workflow report or - for stdin")
    saved.add_argument("--export", metavar="FILE", help="Export saved rows as CSV offline")
    saved.add_argument(
        "--recipe", metavar="FILE",
        help="Run a portable request file with only workflow, inputs and limit, or - for stdin",
    )
    exporter = subparsers.add_parser(
        "export",
        help="Export saved rows, a brief, the next request or changes offline",
        description="Replay a question or workflow offline. Export CSV rows, a brief, "
        "the next request or the evidence changed by a saved refresh.",
        epilog="pergamon export report.json --format csv > rows.csv; "
        "pergamon export report.json --format recipe; "
        "pergamon export report.json --format changes. "
        "Exit 0 complete, 3 partial, 4 empty or no rows, 2 rejected input.",
    )
    exporter.add_argument("report", help="Saved JSON report file or - for stdin")
    exporter.add_argument(
        "--format",
        choices=["csv", "recipe", "changes", "brief"],
        default="csv",
        help="Use brief for five cited rows at a time or recipe to plan the next run.",
    )
    exporter.add_argument(
        "--page", type=int, help="One-based page of saved results for --format brief",
    )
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
        command.add_argument(
            "--first-available", action="store_true",
            help="Try alternatives in order until a source returns matching records",
        )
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
        if action == "detail" and not record.detail:
            hint = (
                "Use --follow related for the available related records."
                if record.related
                else "Inspect the current record and its source, or use call for the full response."
            )
            raise ValueError(f"{record.id} has no detail link. {hint}")
        links = (
            record.related if action == "related" else ([record.detail] if record.detail else [])
        )
        calls = [RecordCall.model_validate(link.model_dump()) for link in links]
    if not calls:
        raise ValueError(f"No {action} calls in the selected result")
    return calls


def _read_report(source: str) -> Report | WorkflowReport:
    """Load one saved report exactly as refresh would, and re-check its own snapshot."""
    try:
        raw = sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ExportRejected("missing_input", f"Cannot read saved report: {exc}") from exc
    try:
        document = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ExportRejected("invalid_json", f"Saved report is not JSON: {exc}") from exc
    try:
        if isinstance(document, dict) and isinstance(document.get("recipe"), dict):
            if "workflow" in document["recipe"]:
                return WorkflowReport.model_validate(document)
        report = Report.model_validate(document)
    except ValidationError as exc:
        detail = "; ".join(
            f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
            for error in exc.errors()[:3]
        )
        raise ExportRejected(
            "invalid_report", f"Saved report fails the report contract: {detail}"
        ) from exc
    if report.snapshot and report.snapshot.query_hash != query_digest(report.recipe):
        raise ExportRejected(
            "snapshot_mismatch",
            "The saved snapshot belongs to a different question or limits than the recipe.",
        )
    return report


def _export(args: argparse.Namespace) -> int:
    report = _read_report(args.report)
    if args.format == "brief":
        evidence = brief(report, 1 if args.page is None else args.page)
        print(evidence.model_dump_json(exclude_none=True))
        return _EXPORT_EXITS[evidence.status]
    if args.page is not None:
        raise ExportRejected("invalid_page", "Use --page with --format brief.")
    if args.format == "csv":
        status = result_status(report, "a CSV replay")
        if not report.rows:
            raise ExportRejected(
                "no_rows",
                "The saved report has no rows, so there is no table to export. "
                "Use --format recipe for the next run.",
            )
        sys.stdout.writelines(csv_lines(report))
        return _EXPORT_EXITS[status]
    if args.format == "recipe":
        if isinstance(report, WorkflowReport):
            recipe_status = 0 if report.status == "preview" else _EXPORT_EXITS[
                result_status(report, "a recipe")
            ]
            recipe_fields = report.recipe.model_dump_json(
                exclude={"preview", "fresh", "previous"}, exclude_none=True
            )
            print(recipe_fields)
            return recipe_status
        recipe = next_recipe(report)
        print(recipe.model_dump_json(indent=2, exclude_none=True))
        return _EXPORT_EXITS[result_status(report, "a next run")]
    if isinstance(report, WorkflowReport):
        if report.changes is None:
            raise ExportRejected("no_comparison", "First run workflow --refresh on this report.")
        status = result_status(report, "a comparison")
        print(report.changes.model_dump_json())
        return _EXPORT_EXITS[status]
    changes = export_changes(report)
    print(changes.model_dump_json(indent=2, exclude_none=True))
    return _EXPORT_EXITS[changes.status]


def _print_table(report: CitedTable, *, csv: bool) -> int:
    if csv and report.rows:
        sys.stdout.writelines(csv_lines(report))
    else:
        print(report.model_dump_json(indent=2, exclude_none=True),
              file=sys.stderr if csv else sys.stdout)
    return {
        "complete": 0, "preview": 0, "partial": 3, "failed": 1, "empty": 4,
        "clarify": 2, "unsupported": 2,
    }[report.status]


def _saved_workflow(args: argparse.Namespace) -> WorkflowReport:
    if args.name or args.inputs is not None or args.limit is not None or args.fresh:
        raise ValueError("A saved workflow supplies its own name, inputs and limit.")
    source = args.refresh or args.export
    try:
        raw = sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise ValueError(f"Cannot read workflow: {error}") from error
    return WorkflowReport.model_validate_json(raw)


_RECIPE_KEYS = frozenset({"workflow", "inputs", "limit"})


def _recipe_request(args: argparse.Namespace) -> WorkflowRequest:
    """Read a portable request file. It carries the recipe only, never per-run switches."""
    if args.name or args.inputs is not None or args.limit is not None:
        raise ValueError("A recipe file supplies its own workflow, inputs and limit.")
    source = args.recipe
    try:
        raw = sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise ValueError(f"Cannot read recipe: {error}") from error
    try:
        document = json.loads(raw)
    except json.JSONDecodeError as error:
        raise ValueError(f"Recipe is not JSON: {error}") from error
    if not isinstance(document, dict):
        raise ValueError("A recipe must be a JSON object with workflow, inputs and optional limit.")
    # A report serializes these two defaults even in a portable preview.
    if document.get("preview") is False and document.get("fresh") is False:
        del document["preview"], document["fresh"]
    extra = sorted(set(document) - _RECIPE_KEYS)
    if extra:
        raise ValueError(
            f"A recipe holds only workflow, inputs and limit, not {', '.join(extra)}. "
            "Pass --preview and --fresh on the command."
        )
    return parse_workflow_request({**document, "preview": args.preview, "fresh": args.fresh})


async def _workflow(args: argparse.Namespace, service: Research) -> int:
    if args.refresh is not None:
        saved = await asyncio.to_thread(_saved_workflow, args)
        request = saved.refresh().model_copy(update={"preview": args.preview})
    elif args.recipe is not None:
        request = await asyncio.to_thread(_recipe_request, args)
    else:
        if not args.name or not args.inputs:
            raise ValueError("Specify a workflow and --inputs. See pergamon workflows.")
        raw = sys.stdin.read() if args.inputs == "-" else args.inputs
        request = parse_workflow_request({
            "workflow": args.name, "inputs": json.loads(raw),
            "limit": 5 if args.limit is None else args.limit,
            "preview": args.preview, "fresh": args.fresh,
        })
    report = await run_workflow(service, request, "cli")
    return _print_table(report, csv=args.format == "csv")


async def _agent(args: argparse.Namespace, service: Research, settings: Settings) -> int:
    directory = args.session_dir or settings.session_dir
    store = SessionStore(directory)
    raw = sys.stdin.read() if args.inputs == "-" else args.inputs
    inputs = json.loads(raw if raw is not None else "{}")
    if not isinstance(inputs, dict):
        raise ValueError("--inputs must be a JSON object.")
    selectors = {
        "part": args.part, "page": args.page, "key": args.key, "person_name": args.person_name,
        "record_id": args.record_id, "fields": args.field,
    }
    for name, value in selectors.items():
        if value is None:
            continue
        if args.session is None:
            raise ValueError("Saved answer selectors require --session.")
        if name in inputs:
            raise ValueError(f"Specify {name} only once.")
        inputs[name] = value
    if args.session is not None and directory is None:
        raise ValueError("Reopen with --session-dir or PERGAMON_SESSION_DIR.")
    request = AgentRequest(
        topic="session" if args.session is not None else "agent",
        query=args.task if args.session is None else args.session, inputs=inputs,
        preview=bool(args.preview), fresh=args.fresh, limit=args.limit, max_pages=args.max_pages,
    )
    if args.csv:
        if args.session and inputs.get("part") not in (None, "show", "continue", "refresh"):
            raise ValueError("Use --csv with a task or a saved session's answers.")
        if args.csv.exists() or args.csv.is_symlink():
            raise ValueError("Choose a new CSV filename. The destination exists.")
    reply = await run_agent(service, store, request)
    code = {"complete": 0, "preview": 0, "partial": 3, "empty": 4}.get(reply.status, 1)
    if reply.csv is not None:
        sys.stdout.write(reply.csv)
        return code
    payload = reply.model_dump(mode="json", exclude_none=True)
    if reply.run and reply.preview and args.inputs != "-":
        payload["guidance"] = (
            "Offline preview. No publisher contacted or file written. "
            f"Check preview.calls. The publisher page budget is {args.max_pages}. "
            "Use --max-pages to change the budget, --csv FILE to export and "
            "--session-dir DIR to save evidence. Execute run_argv to run. "
            "Use the saved result's reopen_argv to inspect it offline."
        )
        run_argv = [arg for arg in args.agent_argv if arg != "--preview"]
        payload["run_argv"] = ["pergamon", "agent", *run_argv, "--run"]
    if reply.run and not reply.preview and args.inputs != "-":
        run_argv = [arg for arg in args.agent_argv if arg != "--preview"]
        payload["run_argv"] = ["pergamon", "agent", *run_argv, "--run"]
    if reply.session:
        if directory:
            payload["evidence_file"] = str(directory / f"{reply.session}.json")
            reopen = ["pergamon", "agent", "--session-dir", str(directory),
                      "--session", reply.session]
            payload["reopen_argv"] = reopen
            if reply.next_search:
                payload["continue_argv"] = [*reopen, "--part", "continue", "--run"]
                payload["guidance"] += " Use continue_argv to fetch the next publisher window."
        else:
            for name in ("session", "storage", "citation", "next_page", "next_search",
                         "refresh", "table", "export"):
                payload.pop(name, None)
            payload["storage"] = "unsaved"
            payload["guidance"] += " Use --session-dir on a run to retain citations and resume."
        if args.csv and reply.result and reply.result.total:
            merged = (await store.load(reply.session)).report()
            table = export_answers(merged, reply.assessment)
            write_private(args.csv, table, replace=False)
            payload["csv_file"] = str(args.csv)
            payload["csv_rows"] = sum(1 for _ in csv.DictReader(io.StringIO(table)))
    print(json.dumps(payload, ensure_ascii=False))
    return code


async def _call(args: argparse.Namespace) -> int:
    settings = Settings()
    http = HttpGateway(settings)
    cache = build_cache(settings)
    try:
        registry = ProviderRegistry(build_adapters(settings, http))
        gateway = Gateway(settings=settings, registry=registry, http=http, cache=cache)
        if args.command == "prospects":
            from pergamon.prospect_batch import batch

            if args.csv and (args.csv.exists() or args.csv.is_symlink()):
                raise ValueError("Choose a new CSV filename. The destination exists.")
            do_run = not args.preview
            result_list = await batch(
                Research(registry, gateway, settings.timeout_for), args.file,
                run=do_run, limit=args.limit,
            )
            receipt = result_list.model_dump(
                mode="json", exclude_none=True,
                exclude={"rows": {"__all__": {"candidates"}}} if args.csv else None,
            )
            if args.csv and do_run and result_list.rows:
                write_private(args.csv, result_list.csv(), replace=False)
                receipt["csv_file"] = str(args.csv)
            if args.preview:
                receipt["guidance"] = (
                    "No publisher contacted or file written. Check each input first. "
                    "Drop --preview to search AllBiz, BBB and Yellow Pages, and --csv FILE."
                )
            print(json.dumps(receipt, ensure_ascii=False))
            return {"complete": 0, "preview": 0, "partial": 3,
                    "empty": 4}.get(result_list.status, 1)
        if args.command == "ip":
            async def _lookup_ip(addr: str) -> dict[str, JsonValue]:
                res = await gateway.execute(
                    ExecuteRequest(
                        provider="ip-company", capability="ip.lookup", options={"ip": addr}
                    ),
                    request_id="cli-ip",
                )
                return res.data if isinstance(res.data, dict) else {"ip": addr}

            rows = list(await asyncio.gather(*(_lookup_ip(addr) for addr in args.ips)))
            if args.ip_format == "json":
                rendered = json.dumps(rows[0] if len(rows) == 1 else rows, indent=2) + "\n"
            else:
                rendered = (
                    "\n".join(
                        f"{row.get('ip')} -> {row.get('organization') or 'unattributed'} "
                        f"[{row.get('network_class')}] "
                        f"prefix={row.get('prefix') or 'none'} "
                        f"web={row.get('website') or 'none'}"
                        for row in rows
                    )
                    + "\n"
                )
            if args.out is not None:
                args.out.parent.mkdir(parents=True, exist_ok=True)
                args.out.write_text(rendered, encoding="utf-8")
                print(json.dumps({"saved": str(args.out), "count": len(rows)}))
            else:
                print(rendered, end="")
            return 0
        if args.command == "sizing":
            if args.url:
                metrics_list = (
                    [m.strip() for m in args.metrics.split(",") if m.strip()]
                    if args.metrics
                    else None
                )
                opts: dict[str, JsonValue] = {"url": args.url}
                if metrics_list:
                    opts["metrics"] = list(metrics_list)
                res = await gateway.execute(
                    ExecuteRequest(
                        provider="page-extract", capability="metrics.extract", options=opts
                    ),
                    request_id="cli-sizing",
                )
                sizing_data = res.data if isinstance(res.data, dict) else {}
                if args.sizing_format == "json":
                    rendered = json.dumps(sizing_data, indent=2) + "\n"
                else:
                    raw_metrics = sizing_data.get("metrics")
                    items = raw_metrics if isinstance(raw_metrics, list) else []
                    lines = [
                        f"# Sizing for {sizing_data.get('url') or args.url} ({len(items)} metrics)"
                    ]
                    for item in items:
                        if isinstance(item, dict):
                            lines.append(
                                f"- {item.get('metric')}={item.get('value')} {item.get('unit')} "
                                f"[{item.get('source')}] — \"{item.get('excerpt')}\""
                            )
                    rendered = "\n".join(lines) + "\n"
            else:
                parts = [p.strip() for p in args.bbox.split(",")]
                if len(parts) != 4:
                    raise ValueError("--bbox must be min_lon,min_lat,max_lon,max_lat")
                min_lon, min_lat, max_lon, max_lat = (float(p) for p in parts)
                if "=" not in args.tag:
                    raise ValueError("--tag must be key=value (for example, tourism=hotel)")
                tag_key, tag_value = args.tag.split("=", 1)
                opts = {
                    "min_lon": min_lon,
                    "max_lon": max_lon,
                    "min_lat": min_lat,
                    "max_lat": max_lat,
                    "tag_key": tag_key.strip(),
                    "tag_value": tag_value.strip(),
                    "limit": args.limit,
                }
                if args.require_tag:
                    opts["require_tag"] = args.require_tag
                if args.query:
                    opts["query"] = args.query
                res = await gateway.execute(
                    ExecuteRequest(
                        provider="osm-overpass", capability="places.sizing", options=opts
                    ),
                    request_id="cli-sizing",
                )
                sizing_data = res.data if isinstance(res.data, dict) else {}
                if args.sizing_format == "json":
                    rendered = json.dumps(sizing_data, indent=2) + "\n"
                else:
                    raw_places = sizing_data.get("places")
                    places = raw_places if isinstance(raw_places, list) else []
                    lines = [
                        f"# OSM {tag_key}={tag_value} ({len(places)} matches)"
                    ]
                    for pl in places:
                        if isinstance(pl, dict):
                            sz = pl.get("sizing")
                            sz_txt = (
                                ", ".join(f"{k}={v}" for k, v in sz.items())
                                if isinstance(sz, dict) and sz
                                else "no capacity tags"
                            )
                            lines.append(
                                f"- {pl.get('name')} | {sz_txt} | "
                                f"{pl.get('address') or 'no address'} | "
                                f"{pl.get('website') or pl.get('osm_url')}"
                            )
                    rendered = "\n".join(lines) + "\n"
            if args.out is not None:
                args.out.parent.mkdir(parents=True, exist_ok=True)
                args.out.write_text(rendered, encoding="utf-8")
                print(json.dumps({"saved": str(args.out)}))
            else:
                print(rendered, end="")
            return 0
        if args.command == "probe":
            if args.probe_csv is not None and args.domains:
                raise ValueError("Pass either domain arguments or --csv, not both.")
            if args.probe_csv is None and not args.domains:
                raise ValueError("Provide one or more domains or --csv FILE.")
            if args.probe_csv is not None or len(args.domains) > 1:
                if args.probe_csv is not None:
                    previews = plan_batch_csv(args.probe_csv, ct_limit=args.ct_limit)
                else:
                    previews = [
                        plan_probe(d, ct_limit=args.ct_limit) for d in args.domains
                    ]
                if args.preview:
                    rendered = (
                        json.dumps(
                            {
                                "mode": "preview",
                                "account_count": len(previews),
                                "accounts": [p.model_dump(mode="json") for p in previews],
                            },
                            indent=2,
                        )
                        + "\n"
                    )
                    if args.out is not None:
                        args.out.parent.mkdir(parents=True, exist_ok=True)
                        args.out.write_text(rendered, encoding="utf-8")
                        print(json.dumps({"saved": str(args.out), "account_count": len(previews)}))
                    else:
                        print(rendered, end="")
                    return 0
                reports = await run_batch_probe(
                    gateway, previews, concurrency=args.concurrency, fresh=args.fresh
                )
                if args.probe_format == "summary":
                    rendered = "\n".join(format_probe_summary(r) for r in reports)
                elif args.probe_format == "md":
                    rendered = "\n---\n\n".join(format_probe_markdown(r) for r in reports)
                else:
                    rendered = "".join(
                        r.model_dump_json(exclude_none=True) + "\n" for r in reports
                    )
                if args.out is not None:
                    args.out.parent.mkdir(parents=True, exist_ok=True)
                    args.out.write_text(rendered, encoding="utf-8")
                    print(
                        json.dumps(
                            {
                                "status": "complete"
                                if all(r.status == "complete" for r in reports)
                                else "partial",
                                "account_count": len(reports),
                                "saved": str(args.out),
                                "format": args.probe_format,
                            },
                            indent=2,
                        )
                    )
                else:
                    print(rendered, end="")
                return 0 if all(r.status == "complete" for r in reports) else 3
            ats_spec: tuple[str, str] | None = None
            if args.ats:
                if ":" not in args.ats:
                    raise ValueError(
                        "--ats must use provider:board (for example, greenhouse:stripe)."
                    )
                ats_provider, ats_board = args.ats.split(":", 1)
                if ats_provider not in ("greenhouse", "lever", "ashby") or not ats_board.strip():
                    raise ValueError("--ats provider must be greenhouse, lever, or ashby.")
                ats_spec = (ats_provider, ats_board.strip())
            preview = plan_probe(
                args.domains[0],
                ats=ats_spec,
                company=args.company,
                ip=args.ip,
                trust_url=args.trust_url,
                ct_limit=args.ct_limit,
            )
            if args.preview:
                rendered = preview.model_dump_json(indent=2) + "\n"
                if args.out is not None:
                    args.out.parent.mkdir(parents=True, exist_ok=True)
                    args.out.write_text(rendered, encoding="utf-8")
                    print(json.dumps({"saved": str(args.out), "mode": "preview"}))
                else:
                    print(rendered, end="")
                return 0
            probe_report = await run_probe(gateway, preview, fresh=args.fresh)
            if args.probe_format == "summary":
                rendered = format_probe_summary(probe_report)
            elif args.probe_format == "md":
                rendered = format_probe_markdown(probe_report)
            else:
                rendered = probe_report.model_dump_json(indent=2, exclude_none=True) + "\n"
            if args.out is not None:
                args.out.parent.mkdir(parents=True, exist_ok=True)
                args.out.write_text(rendered, encoding="utf-8")
                print(
                    json.dumps(
                        {
                            "status": probe_report.status,
                            "domain": probe_report.domain,
                            "technology_count": probe_report.technology_count,
                            "saved": str(args.out),
                            "format": args.probe_format,
                        },
                        indent=2,
                    )
                )
            else:
                print(rendered, end="")
            return 0 if probe_report.status == "complete" else 3
        if args.command == "agent":
            return await _agent(args, Research(registry, gateway, settings.timeout_for), settings)
        if args.command == "investigate":
            data = await asyncio.to_thread(
                sys.stdin.read if args.file == "-" else Path(args.file).read_bytes
            )
            book = InvestigationRecipe.model_validate_json(data)
            if args.csv and (args.preview or args.csv not in book.steps):
                raise ValueError("Choose a named starting step to export from a live run.")
            findings = await investigate(
                Research(registry, gateway, settings.timeout_for), http, book,
                preview=args.preview, fresh=args.fresh, request_id="cli",
            )
            if args.csv:
                for line in csv_lines(findings.reports[args.csv]):
                    print(line, end="")
                print(findings.model_dump_json(exclude_none=True), file=sys.stderr)
            else:
                print(findings.model_dump_json(indent=2, exclude_none=True))
            return {"complete": 0, "preview": 0, "partial": 3, "failed": 1, "empty": 4}[
                findings.status
            ]
        if args.command == "document":
            doc = DocumentRequest(url=args.url, phrase=args.phrase, max_matches=args.limit)
            if args.preview:
                print(json.dumps({"status": "preview", "request": doc.model_dump()}))
                return 0
            reading = await read_document(http, doc)
            print(reading.model_dump_json(indent=2, exclude_none=True))
            return {"matched": 0, "not_found": 4, "no_text": 3}[reading.status]
        if args.command == "watch":
            if args.interval is not None and args.interval < 1:
                raise ValueError("--interval must be a positive number of seconds.")
            recipe = await asyncio.to_thread(_recipe_request, args)
            watcher = Research(registry, gateway, settings.timeout_for)
            while True:
                observation = await watch_once(watcher, recipe, args.state)
                print(observation.model_dump_json(exclude_none=True), flush=True)
                if args.interval is None:
                    return {"complete": 0, "partial": 3, "failed": 1, "empty": 4}[
                        observation.status
                    ]
                await asyncio.sleep(args.interval)
        if args.command == "workflow":
            return await _workflow(args, Research(registry, gateway, settings.timeout_for))
        if args.command in ("ask", "refresh"):
            if args.command == "refresh":
                try:
                    prior = await asyncio.to_thread(_read_report, args.report)
                    if isinstance(prior, WorkflowReport):
                        raise ValueError("Use workflow --refresh for a saved workflow report.")
                    following = next_recipe(prior)
                except ExportRejected as exc:
                    raise ValueError(exc.message) from exc
                if following.operation != "refresh":
                    raise ValueError("Refresh needs a prior result with a snapshot")
                question = following.request.model_copy(update={"preview": args.preview})
            else:
                question = AskRequest(
                    question=args.question, limit=args.limit, max_calls=args.max_calls,
                    preview=args.preview, fresh=args.fresh,
                )
            report = await ask(Research(registry, gateway, settings.timeout_for), question, "cli")
            return _print_table(report, csv=args.format == "csv")
        if args.command == "plan":
            prepared = build_plan(
                registry,
                PlanRequest(
                    task=args.task, inputs=json.loads(args.inputs), candidates=args.candidates,
                    as_question=args.ask,
                ),
                enable_ask=settings.enable_ask,
            )
            action = prepared.workflow.research if prepared.workflow else None
            if args.recipe:
                if not action:
                    raise ValueError(
                        prepared.guidance if prepared.workflow else
                        "A recipe needs a workflow plan. Try plan 'workflow hiring' with --inputs."
                    )
                print(json.dumps({"workflow": action.query, "inputs": action.inputs}, indent=2))
                return 0
            print(prepared.model_dump_json(indent=2, exclude_none=True))
            return 0 if prepared.calls or action else 1
        if args.command == "search":
            hits = search_tasks(registry, args.query, args.limit,
                                capabilities_only=args.capabilities_only)
            print(json.dumps(hits, indent=2))
            return 0 if hits else 1
        if args.command in ("research", "records") or (args.command == "call" and args.compact):
            service = Research(registry, gateway, settings.timeout_for)
            if args.command == "call":
                call = RecordCall(
                    provider=args.provider,
                    capability=args.capability,
                    options=json.loads(args.options),
                    cache_ttl_seconds=args.cache_ttl,
                )
                result = await service.read(RecordsRequest(calls=[call], limit=args.limit), "cli")
            elif args.command == "research":
                result = await service.search(
                    ResearchRequest(
                        topic=args.topic,
                        query=args.query,
                        limit=args.limit,
                        providers=args.providers,
                        first_available=args.first_available,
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
                if args.follow:
                    raw = _follow(Evidence.model_validate(raw), args.follow, args.record)
                elif args.record:
                    raise ValueError("Use --record with --follow detail or related")
                elif isinstance(raw, dict) and "sources" in raw:
                    raise ValueError(
                        "For an evidence response, use --follow detail|related|next|retry"
                    )
                elif isinstance(raw, dict) and "route" in raw:
                    prepared = TaskPlan.model_validate(raw)
                    if prepared.workflow and prepared.workflow.research:
                        if args.first_available or args.match_title:
                            raise ValueError("A named workflow has its own filters.")
                        action = prepared.workflow.research
                        planned = parse_workflow_request({
                            "workflow": action.query, "inputs": action.inputs,
                            "preview": args.preview,
                            "limit": 5 if args.limit is None else args.limit,
                        })
                        return _print_table(await run_workflow(service, planned, "cli"), csv=False)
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
                if args.first_available:
                    payload["first_available"] = True
                request = RecordsRequest.model_validate(payload)
                if args.match_title:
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
    if args.status or args.command == "status":
        settings = Settings()
        http = HttpGateway(settings)
        try:
            registry = ProviderRegistry(build_adapters(settings, http))
            sources = registry.summaries()
            lh = lakehouse_status(settings.lakehouse_dir)
            cache_dir = Path(".pergamon")
            gitignore = Path(".gitignore")
            ignored = (
                ".pergamon" in gitignore.read_text(encoding="utf-8", errors="ignore")
                if gitignore.is_file()
                else False
            )
            payload: dict[str, JsonValue] = {
                "version": __version__,
                "auth": "zero-key (no API key or credits required)",
                "providers": len(sources),
                "capabilities": sum(len(s.capabilities) for s in sources),
                "max_concurrency_per_host": settings.max_concurrency_per_host,
                "duckdb_installed": lh["duckdb_installed"],
                "lakehouse_dir": lh["lakehouse_dir"],
                "local_cache_dir": str(cache_dir) if cache_dir.is_dir() else None,
                "gitignore_ignores_pergamon": ignored,
            }
            if getattr(args, "json", False):
                print(json.dumps(payload, indent=2))
            else:
                print(f"pergamon cli v{__version__}")
                print("  Auth: zero-key (unlimited public queries, no credits)")
                print(
                    f"  Registry: {payload['providers']} providers · "
                    f"{payload['capabilities']} capabilities"
                )
                print(
                    f"  Concurrency: {settings.max_concurrency_per_host}/host "
                    f"(DuckDB lakehouse: {'ready' if lh['duckdb_installed'] else 'not installed'})"
                )
                print(
                    f"  .pergamon: {'present' if cache_dir.is_dir() else 'not created yet'} "
                    f"(.gitignore ignored: {'yes' if ignored else 'no'})"
                )
            return 0
        finally:
            asyncio.run(http.close())
    if not args.command:
        _parser().print_help()
        return 2
    if args.command == "agent":
        args.agent_argv = list(sys.argv[2:] if argv is None else argv[1:])
    if args.command in ("doctor", "setup"):
        from pergamon.onboarding import doctor, setup

        try:
            check = doctor() if args.command == "doctor" else setup(args.client, apply=args.apply)
        except (ValueError, OSError) as exc:
            print(json.dumps({"code": "configuration_error", "message": str(exc)}), file=sys.stderr)
            return 1
        print(check.model_dump_json(indent=2, exclude_none=True))
        return 0 if check.ok else 1
    if args.command == "workflows":
        listing = list_workflows()
        if args.name:
            info = next((item for item in listing if item.id == args.name), None)
            if info is None:
                print("Unknown workflow. See pergamon workflows.", file=sys.stderr)
                return 2
            print(info.model_dump_json(indent=2, exclude_none=True))
        else:
            print(json.dumps([i.model_dump(mode="json", exclude_none=True) for i in listing],
                             indent=2))
        return 0
    if args.command == "categories":
        settings = Settings()
        http = HttpGateway(settings)
        try:
            registry = ProviderRegistry(build_adapters(settings, http))
            category_rows = category_summaries(registry.all())
            terms = args.query.casefold().split()
            if terms:
                category_rows = [
                    row
                    for row in category_rows
                    if all(
                        term
                        in " ".join(
                            [row.name, row.description, row.example_question, *row.keywords]
                        ).casefold()
                        for term in terms
                    )
                ]
            print(json.dumps([row.model_dump(mode="json") for row in category_rows], indent=2))
            return 0 if category_rows else 1
        finally:
            asyncio.run(http.close())
    if args.command == "coverage":
        rows = task_coverage(args.query)
        print(json.dumps([row.model_dump(mode="json") for row in rows], indent=2))
        return 0 if rows else 1
    if args.command == "facts":
        known = fact_map()
        matched = matching_facts(args.question) if args.question else list(known.facts)
        missing = matching_gaps(args.question) if args.question else []
        fact_listing = {
            # The part of the question that no source holds. It outweighs the facts below it.
            "not_covered_here": [gap.model_dump(mode="json") for gap in missing],
            "facts": [fact.model_dump(mode="json") for fact in matched],
            "not_covered": [gap.model_dump(mode="json") for gap in known.not_covered],
        }
        print(json.dumps(fact_listing, indent=2, ensure_ascii=False))
        return 0 if matched or missing else 1
    if args.command == "lakehouse":
        settings = Settings()
        store = args.store or settings.lakehouse_dir
        if args.lakehouse_action == "status":
            print(json.dumps(lakehouse_status(store), indent=2))
            return 0
        if store is None:
            print(
                json.dumps(
                    {
                        "code": "invalid_request",
                        "message": "Pass --store DIR or set PERGAMON_LAKEHOUSE_DIR.",
                    }
                ),
                file=sys.stderr,
            )
            return 2
        try:
            if args.lakehouse_action == "register":
                receipt = register_table(
                    args.name, args.file, store, description=args.description
                )
            else:
                importers = {
                    "form5500": import_form5500,
                    "osha-ita": import_osha_ita,
                    "fmcsa-fleets": import_fmcsa_fleets,
                    "faa-aircraft": import_faa_aircraft,
                    "hrsa-340b": import_hrsa_340b,
                }
                receipt = importers[args.dataset](args.file, store)
            print(json.dumps(receipt, indent=2))
            return 0
        except (PergamonError, ValueError, OSError) as exc:
            print(json.dumps({"code": "lakehouse_error", "message": str(exc)}), file=sys.stderr)
            return 1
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

        mcp_main(compact=args.compact, enable_ask=True if args.ask else None)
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
            summaries = registry.summaries()
            if args.category:
                wanted = args.category.casefold()
                summaries = [
                    summary
                    for summary in summaries
                    if summary.category and wanted in summary.category.casefold()
                ]
            for summary in summaries:
                print(
                    f"{summary.id}\t{summary.name}\t{summary.category or 'Uncategorized'}"
                    f"\t{', '.join(summary.capabilities)}"
                )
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
    if args.command == "export":
        try:
            return _export(args)
        except ExportRejected as exc:
            refusal = ExportError(code=exc.code, message=exc.message)
            print(refusal.model_dump_json(), file=sys.stderr)
            return _REJECT_EXITS.get(exc.code, 2)
        except PergamonError as exc:
            broken = ExportError(code="invalid_report", message=exc.message)
            print(broken.model_dump_json(), file=sys.stderr)
            return 2
    if args.command in (
        "call", "research", "search", "records", "plan", "ask", "refresh", "workflow",
        "watch", "document", "investigate", "agent", "prospects", "probe", "ip", "sizing",
    ):
        try:
            if args.command == "workflow" and args.export is not None:
                if args.preview:
                    raise ValueError("Use --preview with a run or refresh.")
                saved_report = _saved_workflow(args)
                if not saved_report.rows:
                    raise ValueError("This workflow has no rows to export.")
                return _print_table(saved_report, csv=True)
            return asyncio.run(_call(args))
        except KeyboardInterrupt:
            return 130
        except OSError as exc:
            print(json.dumps({"code": "local_io_error", "message": str(exc)}), file=sys.stderr)
            return 1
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
