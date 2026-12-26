"""Version-specific official documentation lookup.

Resolves a library name and a release to the documentation URL that is
actually published for that release, and reports what was verified:

* Read the Docs: the public v3 API (``readthedocs.org/api/v3``) is asked for
  the project and the version, and the version must be public, active and
  built. The published page is then fetched once to confirm it answers.
* Python standard library: ``docs.python.org/<major.minor>/`` is fetched and
  the release, last-updated stamp and ``Last-Modified`` header are read from
  the page itself.

No search and no caller-supplied URL: every request is built from validated
slugs on a fixed host list. Each result carries ``evidence.retrieved_at`` (the
upstream ``Date`` header when present) so the answer is dated.
"""

from __future__ import annotations

import html
import re
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import cast
from urllib.parse import quote, urlsplit

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, HttpResult, ensure_success
from pergamon.primitive_utils import parse_datetime
from pergamon.primitives import Document
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import (
    as_list,
    as_object,
    optional_int,
    optional_object,
    unread_note,
)

RTD_API_HOSTS = ("readthedocs.org",)
RTD_DOCS_HOSTS = ("*.readthedocs.io",)
PYTHON_DOCS_HOSTS = ("docs.python.org",)
RTD_API = "https://readthedocs.org/api/v3/projects"
PYTHON_DOCS = "https://docs.python.org"
PROVIDER_ID = "version-docs"

_TITLE = re.compile(r"<title>\s*(.*?)\s*</title>", re.IGNORECASE | re.DOTALL)
_PYTHON_RELEASE = re.compile(
    r"(\d+\.\d+(?:\.\d+)?(?:[a-z]+\d*)?)\s+(?:Documentation|documentation)\b"
)
_PYTHON_UPDATED = re.compile(r"Last updated on ([A-Z][a-z]{2} \d{2}, \d{4} \(\d{2}:\d{2} UTC\))")


class _Options(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ReadTheDocsResolveOptions(_Options):
    project: str = Field(
        min_length=2,
        max_length=63,
        pattern=r"^[a-z0-9][a-z0-9-]*$",
        description="Read the Docs project slug, for example requests or sphinx.",
    )
    version: str = Field(
        min_length=1,
        max_length=64,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$",
        description="Release or version slug, for example 2.9.1, v2.9.1, stable or latest.",
    )


class ReadTheDocsVersionsOptions(_Options):
    project: str = Field(min_length=2, max_length=63, pattern=r"^[a-z0-9][a-z0-9-]*$")
    limit: int = Field(default=25, ge=1, le=100)
    cursor: int = Field(default=0, ge=0, le=100_000, description="Offset returned by next_cursor.")


class PythonDocsOptions(_Options):
    version: str = Field(
        pattern=r"^(?:3\.\d{1,2}|dev)$",
        description="Python minor release such as 3.12, or dev.",
    )
    module: str | None = Field(
        default=None,
        max_length=80,
        pattern=r"^[A-Za-z_][A-Za-z0-9_.]*$",
        description="Optional standard library module page, for example json or os.path.",
    )


def _retrieved_at(result: HttpResult) -> str:
    stamp = result.header("date")
    if stamp:
        try:
            return parsedate_to_datetime(stamp).astimezone(UTC).isoformat()
        except (TypeError, ValueError):
            pass
    return datetime.now(UTC).isoformat()


def _page_title(result: HttpResult) -> str | None:
    match = _TITLE.search(result.text)
    if match is None:
        return None
    title = re.sub(r"\s+", " ", html.unescape(match.group(1))).strip()
    return title or None


def _text(value: JsonValue | None) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _version_candidates(version: str) -> list[str]:
    if version in {"latest", "stable"}:
        return [version]
    alternate = version[1:] if version.lower().startswith("v") else f"v{version}"
    return [version, alternate]


def _document(
    *,
    source_id: str,
    title: str,
    url: str,
    summary: str,
    labels: list[str],
    identifiers: dict[str, str],
    attributes: dict[str, JsonValue],
    updated_at: datetime | None = None,
) -> Document:
    return Document(
        id=f"{PROVIDER_ID}:{source_id}",
        provider=PROVIDER_ID,
        title=title,
        summary=summary,
        url=url,
        document_type="versioned-documentation",
        identifiers=identifiers,
        labels=labels,
        updated_at=updated_at,
        attributes=attributes,
    )


class VersionDocsAdapter(SourceAdapter):
    provider_id = PROVIDER_ID

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Version-specific official documentation",
            description=(
                "Resolve the published documentation URL for a named release of a library "
                "from the Read the Docs public API or docs.python.org, with verified fields."
            ),
            homepage="https://docs.readthedocs.com/platform/stable/api/v3.html",
            license="Documentation URLs and build metadata; each docs site keeps its own licence",
            attribution="Read the Docs; Python Software Foundation (docs.python.org)",
            capabilities=(
                CapabilityDescriptor(
                    id="readthedocs.resolve",
                    summary=(
                        "Resolve a Read the Docs project and release to its verified, built "
                        "documentation URL."
                    ),
                    input_model=ReadTheDocsResolveOptions,
                ),
                CapabilityDescriptor(
                    id="readthedocs.versions",
                    summary="List the active, built, public documentation versions of a project.",
                    input_model=ReadTheDocsVersionsOptions,
                ),
                CapabilityDescriptor(
                    id="python.resolve",
                    summary=(
                        "Verify docs.python.org for a Python minor release, optionally one "
                        "standard library module page."
                    ),
                    input_model=PythonDocsOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"readthedocs.resolve", "readthedocs.versions", "python.resolve"}

    async def execute(
        self,
        capability_id: str,
        options: BaseModel,
        *,
        request_id: str,
    ) -> AdapterResult:
        if capability_id == "readthedocs.resolve":
            assert isinstance(options, ReadTheDocsResolveOptions)
            return await self._rtd_resolve(options)
        if capability_id == "readthedocs.versions":
            assert isinstance(options, ReadTheDocsVersionsOptions)
            return await self._rtd_versions(options)
        if capability_id == "python.resolve":
            assert isinstance(options, PythonDocsOptions)
            return await self._python_resolve(options)
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _rtd_project(self, slug: str) -> tuple[dict[str, JsonValue], HttpResult]:
        result = await self._http.get(
            f"{RTD_API}/{quote(slug, safe='')}/", allowed_hosts=RTD_API_HOSTS
        )
        if result.status_code == 404:
            raise ResourceNotFound(f"Read the Docs project not found: {slug}")
        ensure_success(result, provider=self.provider_id)
        return as_object(result.json(), context="Read the Docs project"), result

    async def _rtd_resolve(self, options: ReadTheDocsResolveOptions) -> AdapterResult:
        project, project_response = await self._rtd_project(options.project)
        slug = _text(project.get("slug")) or options.project
        seen: list[str] = []
        source_urls = [project_response.url]
        for candidate in _version_candidates(options.version):
            result = await self._http.get(
                f"{RTD_API}/{quote(slug, safe='')}/versions/",
                allowed_hosts=RTD_API_HOSTS,
                params={"slug": candidate, "limit": 1},
            )
            ensure_success(result, provider=self.provider_id)
            source_urls.append(result.url)
            rows = as_list(
                as_object(result.json(), context="Read the Docs versions").get("results"),
                context="Read the Docs versions",
            )
            if not rows:
                continue
            version = as_object(rows[0])
            if not {"slug", "active", "built", "privacy_level"} <= set(version):
                raise UpstreamError(
                    "Read the Docs sent a version without its state, so this is not evidence that "
                    "the version does not exist"
                )
            if (
                version.get("slug") != candidate
                or version.get("active") is not True
                or version.get("built") is not True
                or version.get("privacy_level") != "public"
            ):
                seen.append(candidate)
                continue
            urls = optional_object(version.get("urls")) or {}
            docs_url = _text(urls.get("documentation"))
            if docs_url is None:
                raise UpstreamError(f"Read the Docs gives no address for version {candidate}")
            return await self._rtd_result(
                project, version, options.version, docs_url, source_urls, result
            )
        if seen:
            raise ResourceNotFound(
                f"{options.project} {options.version}: version exists but is not built or public; "
                "no documentation is published for it. List published releases with "
                "readthedocs.versions."
            )
        raise ResourceNotFound(
            f"{options.project} {options.version}: no such version on Read the Docs. "
            "List published releases with readthedocs.versions."
        )

    async def _rtd_result(
        self,
        project: dict[str, JsonValue],
        version: dict[str, JsonValue],
        requested: str,
        docs_url: str,
        source_urls: list[str],
        version_response: HttpResult,
    ) -> AdapterResult:
        slug = _text(project.get("slug")) or ""
        host = urlsplit(docs_url).hostname or ""
        if host != f"{slug}.readthedocs.io":
            raise UpstreamError(f"Unexpected Read the Docs documentation host: {host}")
        page = await self._http.get(docs_url, allowed_hosts=RTD_DOCS_HOSTS)
        if page.status_code == 404:
            raise ResourceNotFound(f"Published page not found: {docs_url}")
        ensure_success(page, provider=self.provider_id)
        version_slug = _text(version.get("slug")) or ""
        language = optional_object(project.get("language")) or {}
        programming = optional_object(project.get("programming_language")) or {}
        repository = optional_object(project.get("repository")) or {}
        version_urls = optional_object(version.get("urls")) or {}
        evidence: dict[str, JsonValue] = {
            "retrieved_at": _retrieved_at(page),
            "api_retrieved_at": _retrieved_at(version_response),
            "checks": {
                "version_slug_matches": True,
                "active": True,
                "built": True,
                "privacy_level": "public",
                "page_http_status": page.status_code,
            },
        }
        record: dict[str, JsonValue] = {
            "project": slug,
            "project_name": _text(project.get("name")),
            "requested_version": requested,
            "version": version_slug,
            "version_type": _text(version.get("type")),
            "commit_or_ref": _text(version.get("identifier")),
            "documentation_url": page.url,
            "source_repository": _text(repository.get("url")) or _text(version_urls.get("vcs")),
            "language": _text(language.get("code")),
            "programming_language": _text(programming.get("code")),
            "default_version": _text(project.get("default_version")),
            "page_title": _page_title(page),
            "evidence": evidence,
        }
        title = _text(project.get("name")) or slug
        document = _document(
            source_id=f"rtd:{slug}:{version_slug}",
            title=f"{title} {version_slug} documentation",
            url=page.url,
            summary=f"Official {title} documentation for {version_slug} on Read the Docs.",
            labels=["readthedocs", cast(str, version.get("type") or "version")],
            identifiers={"readthedocs_project": slug, "version": version_slug},
            attributes=record,
        )
        return AdapterResult(
            data={"documentation": record},
            source_urls=[*source_urls, page.url],
            primitives=[document],
            license="Documentation keeps the licence stated by its project",
            attribution="Read the Docs",
        )

    async def _rtd_versions(self, options: ReadTheDocsVersionsOptions) -> AdapterResult:
        project, _ = await self._rtd_project(options.project)
        slug = _text(project.get("slug")) or options.project
        result = await self._http.get(
            f"{RTD_API}/{quote(slug, safe='')}/versions/",
            allowed_hosts=RTD_API_HOSTS,
            params={
                "active": "true",
                "built": "true",
                "limit": options.limit,
                "offset": options.cursor,
            },
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="Read the Docs versions")
        items: list[dict[str, JsonValue]] = []
        primitives: list[Document] = []
        sent = as_list(payload.get("results"), context="Read the Docs versions")
        private = 0
        for entry in sent:
            row = as_object(entry)
            urls = optional_object(row.get("urls")) or {}
            version_slug = _text(row.get("slug"))
            docs_url = _text(urls.get("documentation"))
            level = _text(row.get("privacy_level"))
            if (level and level != "public") or row.get("hidden") is True:
                private += 1
                continue
            if version_slug is None or docs_url is None or level is None:
                continue
            items.append(
                {
                    "version": version_slug,
                    "type": _text(row.get("type")),
                    "commit_or_ref": _text(row.get("identifier")),
                    "documentation_url": docs_url,
                }
            )
            primitives.append(
                _document(
                    source_id=f"rtd:{slug}:{version_slug}",
                    title=f"{_text(project.get('name')) or slug} {version_slug} documentation",
                    url=docs_url,
                    summary="Active, built, public documentation version.",
                    labels=["readthedocs"],
                    identifiers={"readthedocs_project": slug, "version": version_slug},
                    attributes={"version": version_slug, "type": _text(row.get("type"))},
                )
            )
        public = len(sent) - private
        note = unread_note(public - len(items), public, context="the Read the Docs answer")
        total = optional_int(payload.get("count"))
        next_offset = options.cursor + options.limit
        has_next = payload.get("next") is not None and (total is None or next_offset < total)
        return AdapterResult(
            data={
                "project": slug,
                "versions": items,
                "count": len(items),
                "total": total,
                "evidence": {"retrieved_at": _retrieved_at(result)},
                **note,
            },
            source_urls=[result.url],
            page=Page(next_cursor=str(next_offset) if has_next else None, total=total),
            primitives=primitives,
            license="Documentation keeps the licence stated by its project",
            attribution="Read the Docs",
        )

    async def _python_resolve(self, options: PythonDocsOptions) -> AdapterResult:
        path = f"/{options.version}/"
        if options.module:
            path += f"library/{options.module}.html"
        result = await self._http.get(f"{PYTHON_DOCS}{path}", allowed_hosts=PYTHON_DOCS_HOSTS)
        if result.status_code == 404:
            subject = f"module {options.module} in " if options.module else ""
            raise ResourceNotFound(
                f"docs.python.org has no {subject}Python {options.version} documentation page"
            )
        ensure_success(result, provider=self.provider_id)
        title = _page_title(result)
        release = _PYTHON_RELEASE.search(title or "")
        if release is None:
            raise UpstreamError("docs.python.org page did not state a Python release")
        updated = _PYTHON_UPDATED.search(result.text)
        modified = result.header("last-modified")
        last_modified: datetime | None = None
        if modified:
            try:
                last_modified = parsedate_to_datetime(modified).astimezone(UTC)
            except (TypeError, ValueError):
                last_modified = parse_datetime(modified)
        evidence: dict[str, JsonValue] = {
            "retrieved_at": _retrieved_at(result),
            "last_modified": last_modified.isoformat() if last_modified else None,
            "page_last_updated": updated.group(1) if updated else None,
            "checks": {"page_http_status": result.status_code, "release_stated_on_page": True},
        }
        record: dict[str, JsonValue] = {
            "version": options.version,
            "release": release.group(1),
            "module": options.module,
            "documentation_url": result.url,
            "page_title": title,
            "evidence": evidence,
        }
        label = f"{options.module} module" if options.module else "documentation"
        document = _document(
            source_id=f"python:{options.version}:{options.module or 'index'}",
            title=f"Python {release.group(1)} {label}",
            url=result.url,
            summary=f"Official Python {release.group(1)} {label} on docs.python.org.",
            labels=["python", "stdlib"] if options.module else ["python"],
            identifiers={"python_version": options.version, "python_release": release.group(1)},
            attributes=record,
            updated_at=last_modified,
        )
        return AdapterResult(
            data={"documentation": record},
            source_urls=[result.url],
            primitives=[document],
            license="PSF documentation licence",
            attribution="Python Software Foundation",
        )


def build_adapters(http: HttpGateway) -> list[SourceAdapter]:
    return [VersionDocsAdapter(http)]
