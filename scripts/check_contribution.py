"""Check a proposed contribution offline against the parsers and conventions the project ships.

    uv run python scripts/check_contribution.py recipe pergamon-monitor.json
    uv run python scripts/check_contribution.py gallery my-entry.json
    uv run python scripts/check_contribution.py manifest src/pergamon/manifests/<id>.json
    uv run python scripts/check_contribution.py provider <id>
    uv run python scripts/check_contribution.py mapping <id>

``recipe`` checks the file the workflow editor saves (workflow, inputs and limit only) and
validates every provider call it names against the registry. ``gallery`` checks one proposed
entry or a whole replacement for docs/assets/recipes.json, including a license and attribution
for every provider it cites. ``manifest`` parses a provider manifest with the manifest loader
and applies the build's publication placement. The provider check runs the full
offline pass of scripts/check_source.py; ``mapping`` selects where each operation's entity
mapping comes from. Nothing is contacted and nothing is written. Exit status is 0 when every
check passes, 1 when a check fails, 2 when the target is not a registered provider.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Collection, Mapping
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, TypeAdapter, ValidationError

from pergamon.config import Settings
from pergamon.http import HttpGateway
from pergamon.investigations import InvestigationRecipe
from pergamon.manifest import ProviderManifest
from pergamon.providers.base import SourceAdapter
from pergamon.providers.factory import build_adapters
from pergamon.research import RecordCall
from pergamon.workflow_models import WorkflowRequest, parse_workflow_request
from pergamon.workflows import plan_workflow

# The scripts this checker reuses live beside it and in the acceptance suite.
_SCRIPTS = Path(__file__).resolve().parent
_ACCEPTANCE = _SCRIPTS / "acceptance"
for _path in (_SCRIPTS, _ACCEPTANCE):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import check_source  # noqa: E402
from check_source import (  # noqa: E402
    Conventions,
    Result,
    Status,
    _format_validation,
    _unknown_provider,
)
from export_explorer import categories as explorer_categories  # noqa: E402
from live_verify import AUTH_CASES, declared_cases  # noqa: E402
from manifest_publication import (  # noqa: E402
    PublicationError,
    load_task_source,
    publish,
    published_examples,
    reject_claimed,
)
from recipes import GalleryItem, gallery_items  # noqa: E402

ROOT = _SCRIPTS.parent
PUBLISHED_GALLERY = ROOT / "docs/assets/recipes.json"
_RECIPE_KEYS = frozenset({"workflow", "inputs", "limit"})
_GALLERY_SHAPE = TypeAdapter(list[GalleryItem])
Kind = Literal["recipe", "gallery", "manifest", "provider", "mapping"]
_STATUSES: tuple[Status, ...] = ("error", "warning", "unverified", "ok")


class Report(BaseModel):
    kind: Kind
    target: str
    summary: str
    results: list[Result]

    def count(self, status: Status) -> int:
        return sum(1 for result in self.results if result.status == status)

    def failed(self, *, strict: bool) -> bool:
        if self.count("error") or self.count("unverified"):
            return True
        return strict and bool(self.count("warning"))


def _entry(status: Status, check: str, message: str, operation: str | None = None) -> Result:
    return Result(status=status, check=check, message=message, operation=operation)


def _document(path: Path, results: list[Result]) -> object | None:
    """Read and parse one JSON contribution file, reporting file problems as failed checks."""
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        results.append(_entry("error", "file", f"Cannot read {path}: {error}"))
        return None
    try:
        document: object = json.loads(raw)
    except json.JSONDecodeError as error:
        results.append(_entry("error", "file", f"{path} is not JSON: {error}"))
        return None
    return document


def _calls(request: WorkflowRequest) -> list[RecordCall]:
    return plan_workflow(request)[0]


def _call_problems(
    call: RecordCall, adapters: Mapping[str, SourceAdapter], label: str
) -> list[Result]:
    adapter = adapters.get(call.provider)
    if adapter is None:
        message = _unknown_provider(call.provider, sorted(adapters))
        return [_entry("error", "provider", message, label)]
    try:
        adapter.capability(call.capability)
    except KeyError:
        return [
            _entry(
                "error",
                "provider",
                f"{call.provider} has no operation {call.capability!r}; run "
                f"`pergamon capabilities {call.provider}` for the list",
                label,
            )
        ]
    return [
        _entry("error", "options", f"{problem} ({call.provider}/{call.capability})", label)
        for problem in check_source.option_problems(adapter, call.capability, call.options)
    ]


def _check_plan(
    request: WorkflowRequest, adapters: Mapping[str, SourceAdapter], label: str
) -> list[Result]:
    results: list[Result] = []
    calls = _calls(request)
    for call in calls:
        results += _call_problems(call, adapters, label)
    for name in sorted({call.provider for call in calls}):
        if name not in adapters:
            continue
        source = adapters[name].descriptor
        if not (source.license or "").strip() or not (source.attribution or "").strip():
            results.append(_entry("error", "attribution", f"{name} needs credit and terms", label))
        else:
            results.append(_entry("ok", "attribution", f"{name} · {source.attribution}", label))
    return results


def recipe_checks(path: Path, adapters: Mapping[str, SourceAdapter]) -> list[Result]:
    results: list[Result] = []
    document = _document(path, results)
    if document is None:
        return results
    if not isinstance(document, dict):
        results.append(
            _entry(
                "error",
                "recipe",
                "A recipe is a JSON object with workflow, inputs and optional limit.",
            )
        )
        return results
    if "steps" in document:
        try:
            recipe = InvestigationRecipe.model_validate(document)
        except ValidationError as exc:
            return [_entry("error", "recipe", "; ".join(_format_validation(exc)))]
        return [r for name, step in recipe.steps.items() for r in _check_plan(step, adapters, name)]
    extra = sorted(set(document) - _RECIPE_KEYS)
    if {"id", "title", "summary", "recipe"} <= set(document):
        results.append(
            _entry(
                "error",
                "recipe",
                "This file is a gallery entry with id, title and summary; check it with "
                "`check_contribution.py gallery` instead.",
            )
        )
        return results
    if extra:
        results.append(
            _entry(
                "error",
                "recipe",
                f"A recipe holds only workflow, inputs and limit, not {', '.join(extra)}. "
                "The workflow editor saves exactly those three keys; pass --preview and --fresh "
                "on the command.",
            )
        )
        return results
    try:
        request = parse_workflow_request(document)
    except ValidationError as exc:
        results.append(_entry("error", "recipe", "; ".join(_format_validation(exc))))
        return results
    results.append(
        _entry("ok", "recipe", f"valid {request.workflow} recipe, limit {request.limit}")
    )
    results.extend(_check_plan(request, adapters, request.workflow))
    return results


def gallery_checks(
    path: Path, adapters: Mapping[str, SourceAdapter], published_ids: Collection[str]
) -> list[Result]:
    results: list[Result] = []
    document = _document(path, results)
    if document is None:
        return results
    try:
        if isinstance(document, list):
            entries = _GALLERY_SHAPE.validate_python(document)
            if not entries or len({entry.id for entry in entries}) != len(entries):
                results.append(
                    _entry("error", "gallery", "Expected a nonempty gallery with unique recipe IDs")
                )
                return results
        else:
            entries = [GalleryItem.model_validate(document)]
    except ValidationError as exc:
        results.append(_entry("error", "gallery", "; ".join(_format_validation(exc))))
        return results
    for entry in entries:
        calls = _calls(entry.example)
        if entry.id in published_ids:
            results.append(
                _entry(
                    "warning",
                    "gallery",
                    f"id {entry.id!r} is already in docs/assets/recipes.json; preserve the "
                    "published inputs so their dated checks stay reproducible",
                    entry.id,
                )
            )
        else:
            results.append(
                _entry("ok", "gallery", f"{entry.title}: {len(calls)} provider call(s)", entry.id)
            )
        results.extend(_check_plan(entry.example, adapters, entry.id))
    return results


def manifest_checks(
    path: Path, conv: Conventions, adapters: Mapping[str, SourceAdapter]
) -> list[Result]:
    results: list[Result] = []
    document = _document(path, results)
    if document is None:
        return results
    if not isinstance(document, dict):
        results.append(_entry("error", "manifest", "A manifest is a JSON object."))
        return results
    try:
        manifest = ProviderManifest.model_validate(document)
    except ValidationError as exc:
        results.append(_entry("error", "manifest", "; ".join(_format_validation(exc))))
        return results
    results.append(
        _entry(
            "ok",
            "manifest",
            f"{manifest.id}: {len(manifest.capabilities)} capabilities, "
            f"license {manifest.license!r}, credit {manifest.attribution!r}",
        )
    )
    if not (manifest.license or "").strip() or not (manifest.attribution or "").strip():
        results.append(_entry("error", "attribution", "Supply attribution and license."))
    if manifest.publication is not None:
        # The same rules the build applies, with the categories of providers that do not
        # publish themselves: a published manifest takes its category from its task card.
        try:
            publish(load_task_source(), [manifest], explorer_categories())
            results.append(
                _entry(
                    "ok",
                    "publication",
                    f"task {manifest.publication.task!r} exists and the provider is not listed yet",
                )
            )
        except PublicationError as exc:
            results.append(_entry("error", "publication", str(exc)))
        try:
            reject_claimed(
                published_examples([manifest]),
                {(case.provider, case.capability) for case in declared_cases()} | set(AUTH_CASES),
            )
            results.append(_entry("ok", "publication", "no example replaces an existing live case"))
        except PublicationError as exc:
            results.append(_entry("error", "publication", str(exc)))
    adapter = adapters.get(manifest.id)
    if adapter is None:
        results.append(
            _entry(
                "unverified",
                "registry",
                "not registered in this checkout yet; save the file under "
                "src/pergamon/manifests/<id>.json to load it automatically, then rerun",
            )
        )
    elif conv.manifests.get(manifest.id) != manifest:
        results.append(
            _entry("error", "registry", "The registered manifest differs from this file.")
        )
    else:
        results += check_source.check_offline(adapter, conv)
    return results


async def _adapters() -> dict[str, SourceAdapter]:
    http = HttpGateway(Settings(_env_file=None))
    try:
        return {a.provider_id: a for a in build_adapters(Settings(_env_file=None), http)}
    finally:
        await http.close()


async def run_checks(kind: Kind, target: str) -> Report | None:
    if kind in {"provider", "mapping"}:
        report = await check_source.run(target, live=False)
        if report is None:
            return None
        return Report(
            kind=kind,
            target=target,
            summary=f"{report.provider} ({report.name}), offline",
            results=(
                report.results
                if kind == "provider"
                else [r for r in report.results if r.check == "primitives"]
                or [_entry("error", "mapping", "No mapping checks found.")]
            ),
        )
    with check_source.clean_environment():
        adapters = await _adapters()
    path = Path(target)
    if kind == "recipe":
        results = recipe_checks(path, adapters)
    elif kind == "gallery":
        results = gallery_checks(path, adapters, {item.id for item in gallery_items()})
    else:
        results = manifest_checks(path, Conventions.load(), adapters)
    if not results:
        results = [_entry("error", kind, "the file holds nothing to check")]
    return Report(kind=kind, target=target, summary=f"{target}, offline", results=results)


def _line(result: Result) -> str:
    return f"  {result.status:<11}{result.check:<14}{result.operation or '-':<18} {result.message}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check a proposed contribution offline against the project's own parsers."
    )
    parser.add_argument("kind", choices=["recipe", "gallery", "manifest", "provider", "mapping"])
    parser.add_argument(
        "target", help="JSON file for recipe, gallery and manifest; provider id for the rest"
    )
    parser.add_argument("--strict", action="store_true", help="fail on warnings too")
    args = parser.parse_args(argv)
    try:
        report = asyncio.run(run_checks(args.kind, args.target))
    except (PublicationError, ValidationError, OSError, ValueError) as exc:
        print(f"Cannot check contributions in this checkout:\n{exc}", file=sys.stderr)
        return 1
    if report is None:
        return 2
    print(f"{args.kind} {report.target}: {report.summary}")
    for result in report.results:
        print(_line(result))
    counts = ", ".join(f"{report.count(s)} {s}" for s in _STATUSES)
    verdict = "FAILED" if report.failed(strict=args.strict) else "passed"
    print(f"{verdict}: {counts}")
    return 1 if report.failed(strict=args.strict) else 0


if __name__ == "__main__":
    sys.exit(main())
