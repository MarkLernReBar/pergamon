"""Check one registered provider against the contribution conventions.

    uv run python scripts/check_source.py <provider>          # offline, no network
    uv run python scripts/check_source.py <provider> --live   # also one real request per operation

The offline pass reads the same registry, primitive mappers, manifests, live cases and explorer
examples the project ships, so it fails for the reasons CI would. ``--live`` sends the published
example of each operation through the real gateway (in process, real upstream) and reuses the
checks of ``scripts/live_verify.py``. Nothing is written to disk. Exit status is 0 when every check
passes, 1 when a check fails, 2 when the command line names no registered provider.
"""

from __future__ import annotations

import argparse
import asyncio
import difflib
import json
import os
import re
import sys
import time
import traceback
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from unittest import mock
from urllib.parse import parse_qsl, urlsplit

import export_explorer
import httpx
from live_verify import AUTH_CASES, Case, LiveContext, LiveFailure, RateLimited, cases
from manifest_publication import PublicationError
from pydantic import BaseModel, JsonValue, TypeAdapter, ValidationError

from pergamon.app import create_app
from pergamon.config import Settings
from pergamon.contracts import CapabilityDescriptor, ExecuteRequest
from pergamon.errors import InvalidOptions, ProviderNotConfigured
from pergamon.http import HttpGateway
from pergamon.manifest import ProviderManifest, load_manifests
from pergamon.primitive_mappers import build_primitive_mappers
from pergamon.primitive_utils import PrimitiveMapperRegistry
from pergamon.providers.base import SourceAdapter
from pergamon.providers.factory import build_adapters
from pergamon.registry import ProviderRegistry

ROOT = Path(__file__).resolve().parents[1]

Status = Literal["ok", "warning", "error", "unverified"]
Options = Mapping[str, JsonValue]

_PROVIDER_ID = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_CAPABILITY_ID = re.compile(r"^[a-z0-9][a-z0-9_.-]*$")
_ENV_NAME = re.compile(r"PERGAMON_[A-Z0-9_]+")
_ENV_EXAMPLE_LINE = re.compile(r"^#?\s*(PERGAMON_[A-Z0-9_]+)=", re.MULTILINE)
_SECRET_PARAM = re.compile(r"(^|[_-])(api_?key|key|token|secret|password|auth)$", re.IGNORECASE)
_OPTIONS = TypeAdapter(dict[str, JsonValue])
# Settings the reference documents for every provider. Not a credential for one source.
_GLOBAL_ENV = "PERGAMON_CONTACT_EMAIL"


class Result(BaseModel):
    status: Status
    check: str
    message: str
    operation: str | None = None


class Report(BaseModel):
    provider: str
    name: str
    operations: list[str]
    live: bool
    results: list[Result]

    def count(self, status: Status) -> int:
        return sum(1 for result in self.results if result.status == status)

    def failed(self, *, strict: bool) -> bool:
        if self.count("error") or self.count("unverified"):
            return True
        return strict and bool(self.count("warning"))


@dataclass(frozen=True)
class Conventions:
    """Everything a provider must agree with. Tests build small ones by hand."""

    mappers: PrimitiveMapperRegistry
    examples: Mapping[tuple[str, str], Options]
    cases: Sequence[Case]
    auth_cases: Mapping[tuple[str, str], Mapping[str, object]]
    categories: Mapping[str, str]
    task_groups: Sequence[Sequence[str]]
    env_names: frozenset[str]
    manifests: Mapping[str, ProviderManifest]

    @classmethod
    def load(cls, root: Path = ROOT) -> Conventions:
        categories = export_explorer.categories()
        categories.update(export_explorer.publication().categories)
        tasks = json.loads((root / "docs/assets/tasks.json").read_text(encoding="utf-8"))
        env_example = (root / ".env.example").read_text(encoding="utf-8")
        return cls(
            mappers=build_primitive_mappers(),
            examples=export_explorer.examples(),
            cases=cases(),
            auth_cases=AUTH_CASES,
            categories=categories,
            task_groups=[task["providers"] for task in tasks],
            env_names=frozenset(_ENV_EXAMPLE_LINE.findall(env_example)),
            manifests={manifest.id: manifest for manifest in load_manifests()},
        )


@contextmanager
def clean_environment() -> Iterator[None]:
    """Hide the contributor's PERGAMON_* settings so the offline pass is reproducible."""
    saved = {key: value for key, value in os.environ.items() if key.startswith("PERGAMON_")}
    for key in saved:
        del os.environ[key]
    try:
        yield
    finally:
        os.environ.update(saved)


def _format_validation(error: ValidationError) -> list[str]:
    return [
        f"{'.'.join(str(part) for part in item['loc']) or 'options'}: {item['msg']}"
        for item in error.errors(include_url=False)
    ]


def _shape_problems(capability: CapabilityDescriptor, options: Options) -> list[str]:
    unknown = sorted(options.keys() - capability.input_model.model_fields.keys())
    if unknown:
        return [f"unknown options {unknown}; allowed {sorted(capability.input_model.model_fields)}"]
    try:
        capability.input_model.model_validate(dict(options))
    except ValidationError as exc:
        return _format_validation(exc)
    return []


def option_problems(adapter: SourceAdapter, capability_id: str, options: Options) -> list[str]:
    """Run options through the registry's own validation, the one every call passes."""
    try:
        call = ExecuteRequest(
            provider=adapter.provider_id, capability=capability_id, options=dict(options)
        )
        ProviderRegistry([adapter]).validate(call)
    except ProviderNotConfigured:
        # A missing credential is checked on its own. The options still have to fit the schema.
        return _shape_problems(adapter.capability(capability_id), options)
    except InvalidOptions as exc:
        return [f"{exc.message}: {json.dumps(exc.details, default=str)[:300]}"]
    except ValidationError as exc:
        return _format_validation(exc)
    return []


def schema_gaps(capability: CapabilityDescriptor) -> list[str]:
    """Inputs the contributing guide asks to bound: strings, list lengths and page sizes."""
    gaps: list[str] = []
    properties = capability.input_model.model_json_schema().get("properties", {})
    for name, prop in properties.items():
        variants = [v for v in prop.get("anyOf", [prop]) if v.get("type") != "null"]
        for variant in variants:
            if "enum" in variant or "const" in variant:
                continue
            kind = variant.get("type")
            if kind == "string" and not {"maxLength", "pattern", "format"} & variant.keys():
                gaps.append(f"{name} is a string with no maxLength, pattern or enum")
            elif kind == "array" and "maxItems" not in variant:
                gaps.append(f"{name} is a list with no maxItems")
            elif (
                kind in ("integer", "number")
                and not {"maximum", "exclusiveMaximum"} & variant.keys()
            ):
                gaps.append(f"{name} is a number with no maximum")
    return gaps


class _Offline:
    def __init__(self, adapter: SourceAdapter, conv: Conventions) -> None:
        self.adapter = adapter
        self.conv = conv
        self.pid = adapter.provider_id
        self.results: list[Result] = []
        self.capabilities = adapter.descriptor.capabilities

    def add(self, status: Status, check: str, message: str, operation: str | None = None) -> None:
        self.results.append(
            Result(status=status, check=check, message=message, operation=operation)
        )

    def passed(self, check: str, message: str, operation: str | None = None) -> None:
        self.add("ok", check, message, operation)

    def failed(self, check: str, message: str, operation: str | None = None) -> None:
        self.add("error", check, message, operation)

    def run(self) -> list[Result]:
        self.descriptor()
        self.configuration()
        self.catalog()
        self.manifest()
        self.stale_entries()
        for capability in self.capabilities:
            self.schema(capability)
            self.example(capability)
            self.primitives(capability)
            self.live_case(capability)
        return self.results

    def descriptor(self) -> None:
        d = self.adapter.descriptor
        problems = []
        if not _PROVIDER_ID.fullmatch(d.id) or len(d.id) > 120:
            problems.append(f"id {d.id!r} must be lowercase letters, digits and hyphens")
        if not d.name.strip() or not d.description.strip():
            problems.append("name and description must not be empty")
        if not d.homepage.startswith("https://"):
            problems.append(f"homepage {d.homepage!r} must be an https URL")
        if not (d.license or "").strip():
            problems.append("license is empty: record the upstream terms, public is not a license")
        if not (d.attribution or "").strip():
            problems.append("attribution is empty: say who to credit")
        if not self.capabilities:
            problems.append("declares no capabilities")
        ids = [capability.id for capability in self.capabilities]
        for dup in sorted({i for i in ids if ids.count(i) > 1}):
            problems.append(f"capability {dup!r} is declared twice")
        for capability in self.capabilities:
            if not _CAPABILITY_ID.fullmatch(capability.id) or len(capability.id) > 160:
                problems.append(f"capability id {capability.id!r} is not accepted by the API")
            if not capability.summary.strip():
                problems.append(f"capability {capability.id!r} has no summary")
        if problems:
            for problem in problems:
                self.failed("descriptor", problem)
        else:
            self.passed(
                "descriptor", f"license {d.license!r}, credit {d.attribution!r}, {d.homepage}"
            )

    def configuration(self) -> None:
        manifest = self.conv.manifests.get(self.pid)
        auth_cases = {
            capability: spec
            for (provider, capability), spec in self.conv.auth_cases.items()
            if provider == self.pid
        }
        problems: list[str] = []
        needed: list[str] = []
        try:
            self.adapter.check_configuration()
        except ProviderNotConfigured as exc:
            needed = sorted(set(_ENV_NAME.findall(str(exc))))
            if not needed:
                problems.append(f"the not-configured error names no PERGAMON_* setting: {exc}")
        else:
            if manifest and manifest.auth and manifest.auth.required:
                problems.append(f"{manifest.auth.env} is required but nothing enforces it")
            if auth_cases:
                problems.append(
                    "AUTH_CASES lists this provider but it works without a credential: "
                    f"{sorted(auth_cases)}"
                )
        documented = [manifest.auth.env] if manifest and manifest.auth else []
        for name in dict.fromkeys([*needed, *documented]):
            if name not in self.conv.env_names:
                problems.append(f"{name} is missing from .env.example")
        for name in needed:
            if name == _GLOBAL_ENV:
                continue
            for capability in self.capabilities:
                spec = auth_cases.get(capability.id)
                if spec is None:
                    problems.append(
                        f"{capability.id} needs {name} but has no AUTH_CASES entry in "
                        "scripts/live_verify.py"
                    )
                elif spec.get("env") != name:
                    problems.append(
                        f"AUTH_CASES names {spec.get('env')} but the adapter wants {name}"
                    )
        if problems:
            for problem in problems:
                self.failed("configuration", problem)
        elif needed:
            self.passed(
                "configuration", f"reports provider_not_configured without {', '.join(needed)}"
            )
        else:
            self.passed("configuration", "needs no credential")

    def catalog(self) -> None:
        category = self.conv.categories.get(self.pid)
        if category is None:
            self.failed(
                "catalog",
                f"{self.pid} has no category: add it to src/pergamon/data/categories.json "
                f"(GROUPS in scripts/export_explorer.py)",
            )
            return
        groups = [group for group in self.conv.task_groups if self.pid in group]
        manifest = self.conv.manifests.get(self.pid)
        if not groups and manifest is not None and manifest.publication is not None:
            self.failed(
                "catalog",
                f"docs/assets/tasks.json does not list {self.pid} in task "
                f"{manifest.publication.task!r}: run `make catalog` and commit it",
            )
            return
        if not groups:
            self.failed(
                "catalog",
                f"{self.pid} is in no task card: list it in scripts/tasks.source.json, then run "
                f"`make catalog` to regenerate docs/assets/tasks.json (category {category!r})",
            )
            return
        for group in groups:
            lead = self.conv.categories.get(group[0])
            if lead != category:
                self.failed(
                    "catalog",
                    f"{self.pid} is {category!r} but its task card starts with "
                    f"{group[0]} ({lead!r})",
                )
                return
        self.passed("catalog", f"explorer category {category!r}, listed in a task card")

    def manifest(self) -> None:
        manifest = self.conv.manifests.get(self.pid)
        if manifest is None:
            return
        problems = []
        if not manifest.base_url.startswith("https://"):
            problems.append(f"base_url {manifest.base_url!r} must be https")
        for host in manifest.allowed_hosts:
            if not re.fullmatch(r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?", host):
                problems.append(f"allowed host {host!r} must be a bare lowercase hostname")
        for capability in manifest.capabilities:
            spec = capability.primitive
            if spec and spec.title is None and spec.id is None and "name" not in spec.fields:
                problems.append(f"{capability.id}: primitive has no id, title or name template")
        if problems:
            for problem in problems:
                self.failed("manifest", problem)
        else:
            self.passed("manifest", f"https, allowed hosts {', '.join(manifest.allowed_hosts)}")

    def stale_entries(self) -> None:
        declared = {capability.id for capability in self.capabilities}
        stale = {
            f"{provider}/{capability}"
            for provider, capability in self.conv.examples
            if provider == self.pid and capability not in declared
        }
        problems = [f"explorer example for undeclared operation {key}" for key in sorted(stale)]
        problems += [
            f"mapper registered for undeclared operation {self.pid}/{cap}"
            for cap in sorted(set(self.conv.mappers.coverage().get(self.pid, [])) - declared)
        ]
        problems += [
            f"adapter claims primitives for undeclared operation {cap}"
            for cap in sorted(self.adapter.primitive_capabilities() - declared)
        ]
        problems += [
            f"live case for undeclared operation {case.provider}/{case.capability}"
            for case in self.conv.cases
            if case.provider == self.pid and case.capability not in declared
        ]
        problems += [
            f"AUTH_CASES entry for undeclared operation {provider}/{capability}"
            for provider, capability in self.conv.auth_cases
            if provider == self.pid and capability not in declared
        ]
        for problem in problems:
            self.failed("stale", problem)
        if not problems:
            self.passed("stale", "no example, mapper or case refers to a missing operation")

    def schema(self, capability: CapabilityDescriptor) -> None:
        try:
            gaps = schema_gaps(capability)
        except Exception as exc:  # a model that cannot produce a schema fails in the API too
            self.failed(
                "schema",
                f"input model has no JSON schema: {type(exc).__name__}: {exc}",
                capability.id,
            )
            return
        if gaps:
            self.add("warning", "schema", "; ".join(gaps), capability.id)
        else:
            self.passed("schema", "inputs are bounded", capability.id)

    def example(self, capability: CapabilityDescriptor) -> None:
        options = self.conv.examples.get((self.pid, capability.id))
        if options is None:
            self.failed(
                "example",
                "no published example: add a literal Case, or an entry in examples() in "
                "scripts/export_explorer.py when the case resolves its id from an earlier call",
                capability.id,
            )
            return
        problems = option_problems(self.adapter, capability.id, options)
        required = [n for n, f in capability.input_model.model_fields.items() if f.is_required()]
        if problems:
            for problem in problems:
                self.failed("example", problem, capability.id)
        else:
            self.passed(
                "example",
                f"valid with {sorted(options)}; requires {required or 'nothing'}",
                capability.id,
            )

    def primitives(self, capability: CapabilityDescriptor) -> None:
        owned = capability.id in self.adapter.primitive_capabilities()
        mapped = self.conv.mappers.has_mapper(self.pid, capability.id)
        if owned and mapped:
            self.failed(
                "primitives",
                "both the adapter and a mapper produce primitives; keep one "
                "(see tests/test_registry.py)",
                capability.id,
            )
        elif not (owned or mapped):
            self.failed(
                "primitives",
                "no explicit primitives: the gateway would fall back to generic Entity records. "
                "Add a manifest `primitive` block or register a mapper in "
                "src/pergamon/mappers_*.py",
                capability.id,
            )
        else:
            self.passed(
                "primitives", "adapter primitives" if owned else "registered mapper", capability.id
            )

    def live_case(self, capability: CapabilityDescriptor) -> None:
        key = (self.pid, capability.id)
        literal = [c for c in self.conv.cases if (c.provider, c.capability) == key]
        auth = self.conv.auth_cases.get(key)
        if not literal and auth is None:
            self.failed(
                "live-case",
                "not covered by live verification: add a Case in scripts/cases/<batch>.json "
                "(or AUTH_CASES in scripts/live_verify.py when it needs a credential)",
                capability.id,
            )
            return
        problems = []
        for case in literal:
            if case.resolve is None:
                problems += [
                    f"case options: {p}"
                    for p in option_problems(self.adapter, capability.id, case.options)
                ]
        if auth is not None:
            options = _OPTIONS.validate_python(auth.get("options", {}))
            problems += [
                f"AUTH_CASES options: {p}"
                for p in option_problems(self.adapter, capability.id, options)
            ]
        if problems:
            for problem in problems:
                self.failed("live-case", problem, capability.id)
        else:
            self.passed(
                "live-case",
                "AUTH_CASES entry" if auth is not None else "covered by live_verify",
                capability.id,
            )


def check_offline(adapter: SourceAdapter, conv: Conventions) -> list[Result]:
    return _Offline(adapter, conv).run()


# ---- live -----------------------------------------------------------------------------------


def inspect_response(provider: str, capability: str, body: Mapping[str, JsonValue]) -> list[Result]:
    """Checks on a gateway response beyond the ones live_verify makes."""
    results: list[Result] = []

    def add(status: Status, check: str, message: str) -> None:
        results.append(Result(status=status, check=check, message=message, operation=capability))

    provenance = body.get("provenance")
    records = body.get("primitives")
    if not isinstance(provenance, dict) or not isinstance(records, list):
        add("error", "live", "response has no provenance or primitives")
        return results
    for field in ("license", "attribution"):
        if not str(provenance.get(field) or "").strip():
            add("error", "provenance", f"provenance has no {field}")
    urls = [str(u) for u in provenance.get("source_urls") or []]
    for url in urls:
        parts = urlsplit(url)
        if parts.scheme != "https":
            add("error", "provenance", f"source URL is not https: {url[:120]}")
        leaked = [k for k, _ in parse_qsl(parts.query) if _SECRET_PARAM.search(k)]
        if leaked:
            add("error", "provenance", f"source URL carries a credential-like parameter {leaked}")
    objects = [r for r in records if isinstance(r, dict)]
    placeholder = re.compile(rf"^{re.escape(provider)} {re.escape(capability)} record \d+$")
    wrong = sorted({str(r.get("provider")) for r in objects if r.get("provider") != provider})
    if wrong:
        add("error", "records", f"records name another provider: {wrong}")
    generic = [
        r
        for r in objects
        if placeholder.match(str(r.get("title", "")))
        or (r.get("kind") == "entity" and r.get("entity_type") == f"{provider}.{capability}")
    ]
    if generic:
        add("error", "records", f"{len(generic)} record(s) use the generic fallback, not a mapper")
    blank = [
        r
        for r in objects
        if not str(r.get("title", "")).strip() or not str(r.get("id", "")).strip()
    ]
    if blank:
        add("error", "records", f"{len(blank)} record(s) have an empty id or title")
    ids = [str(r.get("id")) for r in objects]
    if len(set(ids)) != len(ids):
        add("error", "records", "record ids repeat within one page")
    untraceable = [r for r in objects if not r.get("url") and not r.get("identifiers")]
    if objects and len(untraceable) == len(objects):
        add(
            "warning",
            "evidence",
            "no record carries a url or identifiers; only the source URL backs them",
        )
    return results


def _assertion_text(exc: AssertionError) -> str:
    frames = traceback.extract_tb(exc.__traceback__)
    line = frames[-1].line if frames else None
    return f"consistency check failed: {line}" if line else (str(exc) or "consistency check failed")


def _summary(body: Mapping[str, JsonValue], elapsed_ms: int) -> str:
    records = body["primitives"]
    provenance = body["provenance"]
    assert isinstance(records, list) and isinstance(provenance, dict)
    first = records[0] if records and isinstance(records[0], dict) else {}
    urls = provenance.get("source_urls") or [""]
    return (
        f"{elapsed_ms}ms, {len(records)} records, first {str(first.get('id'))[:60]!r} "
        f"{str(first.get('title'))[:60]!r}, source {str(urls[0])[:100]}, "
        f"license {str(provenance.get('license'))[:40]!r}, "
        f"credit {str(provenance.get('attribution'))[:40]!r}"
    )


async def check_live(
    adapter: SourceAdapter,
    conv: Conventions,
    *,
    settings: Settings | None = None,
    http_transport: httpx.AsyncBaseTransport | None = None,
    resolve_dns: bool = True,
) -> list[Result]:
    """Send each operation's published example through the real gateway, once, using gateway retries."""
    demo = {
        str(spec["env"]): str(spec["demo"])
        for (provider, _), spec in conv.auth_cases.items()
        if provider == adapter.provider_id
        and spec.get("demo")
        and not os.environ.get(str(spec["env"]))
    }
    results: list[Result] = []
    with mock.patch.dict(os.environ, demo):
        app = create_app(
            settings or Settings(_env_file=None),
            http_transport=http_transport,
            resolve_dns=resolve_dns,
        )
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://check-source", timeout=120
            ) as client:
                ctx = LiveContext(client)
                for capability in adapter.descriptor.capabilities:
                    options = conv.examples.get((adapter.provider_id, capability.id))
                    if options is None:
                        continue  # the offline pass already failed this operation
                    results += await _live_operation(
                        ctx, adapter.provider_id, capability.id, options
                    )
        finally:
            await app.state.http.close()
            await app.state.cache.close()
    return results


async def _live_operation(
    ctx: LiveContext, provider: str, capability: str, options: Options
) -> list[Result]:
    started = time.monotonic()
    try:
        body = await ctx.call(provider, capability, dict(options))
    except RateLimited as exc:
        message = f"{exc}. A throttled source stays unverified: say so in the pull request."
        return [Result(status="error", check="live", message=message, operation=capability)]
    except LiveFailure as exc:
        if "provider_not_configured" in str(exc):
            message = f"needs a credential or setting, so the live request was not made: {exc}"
            return [
                Result(status="unverified", check="live", message=message, operation=capability)
            ]
        return [Result(status="error", check="live", message=str(exc), operation=capability)]
    except AssertionError as exc:
        return [
            Result(status="error", check="live", message=_assertion_text(exc), operation=capability)
        ]
    except httpx.HTTPError as exc:
        message = f"{type(exc).__name__}: {exc}"
        return [Result(status="error", check="live", message=message, operation=capability)]
    except Exception as exc:  # reported and failed, never swallowed: a crash is a failed check
        message = f"unexpected {type(exc).__name__}: {exc}"
        return [Result(status="error", check="live", message=message, operation=capability)]
    elapsed = round((time.monotonic() - started) * 1000)
    assert isinstance(body, dict)
    found = inspect_response(provider, capability, body)
    ok = Result(status="ok", check="live", message=_summary(body, elapsed), operation=capability)
    return [ok, *found]


# ---- command line ---------------------------------------------------------------------------


def _line(result: Result) -> str:
    return f"  {result.status:<11}{result.check:<14}{result.operation or '-':<18}{result.message}"


def _unknown_provider(provider: str, known: Sequence[str]) -> str:
    near = difflib.get_close_matches(provider, known, n=3)
    hint = f" Did you mean {', '.join(near)}?" if near else ""
    return (
        f"No registered provider {provider!r}.{hint} A manifest in src/pergamon/manifests/ loads "
        "automatically; an adapter must be added to build_adapters() in "
        "src/pergamon/providers/factory.py."
    )


async def run(
    provider: str,
    *,
    live: bool,
    conv: Conventions | None = None,
    settings: Settings | None = None,
    http_transport: httpx.AsyncBaseTransport | None = None,
    resolve_dns: bool = True,
) -> Report | None:
    conv = conv or Conventions.load()
    with clean_environment():
        http = HttpGateway(Settings(_env_file=None))
        try:
            adapters = {a.provider_id: a for a in build_adapters(Settings(_env_file=None), http)}
            adapter = adapters.get(provider)
            if adapter is None:
                print(_unknown_provider(provider, sorted(adapters)), file=sys.stderr)
                return None
            results = check_offline(adapter, conv)
        finally:
            await http.close()
    if live:
        results += await check_live(
            adapter, conv, settings=settings, http_transport=http_transport, resolve_dns=resolve_dns
        )
    return Report(
        provider=provider,
        name=adapter.descriptor.name,
        operations=[c.id for c in adapter.descriptor.capabilities],
        live=live,
        results=results,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check one registered provider against the contribution conventions."
    )
    parser.add_argument("provider", help="provider id as listed by `pergamon providers`")
    parser.add_argument(
        "--live",
        action="store_true",
        help="also send each operation's published example upstream once, through the gateway",
    )
    parser.add_argument(
        "--strict", action="store_true", help="fail on warnings too"
    )
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    args = parser.parse_args(argv)
    try:
        report = asyncio.run(run(args.provider, live=args.live))
    except PublicationError as exc:
        print(f"Cannot publish the manifests in this checkout:\n{exc}", file=sys.stderr)
        return 1
    if report is None:
        return 2
    if args.json:
        print(report.model_dump_json(indent=2))
    else:
        mode = "offline and live" if report.live else "offline"
        count = len(report.operations)
        noun = "operation" if count == 1 else "operations"
        print(f"{report.provider} ({report.name}): {count} {noun}, {mode}")
        for result in report.results:
            print(_line(result))
        counts = ", ".join(
            f"{report.count(s)} {s}" for s in ("error", "warning", "unverified", "ok")
        )
        verdict = "FAILED" if report.failed(strict=args.strict) else "passed"
        print(f"{verdict}: {counts}")
        if not report.live:
            print("Offline only: run again with --live to confirm the upstream still answers.")
    return 1 if report.failed(strict=args.strict) else 0


if __name__ == "__main__":
    sys.exit(main())
