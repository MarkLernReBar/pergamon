from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime

from pydantic import JsonValue

from pergamon.crossref_details import work_date
from pergamon.errors import PrimitiveMappingError
from pergamon.primitive_utils import (
    PrimitiveMapperRegistry,
    as_dict,
    as_list,
    parse_datetime,
    primitive_id,
    string_value,
    strip_html,
)
from pergamon.primitives import Dataset, Organization, Primitive, Publication


def _require_dict(value: JsonValue | None, context: str) -> dict[str, JsonValue]:
    result = as_dict(value)
    if result is None:
        raise PrimitiveMappingError(f"Expected object for {context}")
    return result


def _require_list(value: JsonValue | None, context: str) -> list[JsonValue]:
    result = as_list(value)
    if result is None:
        raise PrimitiveMappingError(f"Expected array for {context}")
    return result


def _crossref_publication(provider: str, record: dict[str, JsonValue]) -> Publication:
    doi = string_value(record.get("DOI"))
    title_value = record.get("title")
    title = None
    if isinstance(title_value, list):
        title = next((string_value(item) for item in title_value if string_value(item)), None)
    elif isinstance(title_value, str):
        title = title_value
    authors: list[str] = []
    for author_value in _require_list(record.get("author", []), "Crossref authors"):
        author = as_dict(author_value)
        if author is None:
            continue
        name = " ".join(
            part
            for part in (
                string_value(author.get("given")),
                string_value(author.get("family")),
            )
            if part
        )
        if name:
            authors.append(name)
    container = record.get("container-title")
    venue = None
    if isinstance(container, list):
        venue = next((string_value(item) for item in container if string_value(item)), None)
    identifiers = {"doi": doi} if doi else {}
    issn = record.get("ISSN")
    if isinstance(issn, list) and issn:
        first_issn = string_value(issn[0])
        if first_issn:
            identifiers["issn"] = first_issn
    published_at, display, _ = work_date(record)
    attributes = dict(record)
    if display:
        attributes["date_display"] = display
    return Publication(
        id=primitive_id(provider, doi or record.get("URL") or title),
        provider=provider,
        title=title or doi or "Untitled Crossref work",
        summary=strip_html(record.get("abstract")),
        url=string_value(record.get("URL")) or (f"https://doi.org/{doi}" if doi else None),
        identifiers=identifiers,
        published_at=published_at,
        authors=authors,
        abstract=strip_html(record.get("abstract")),
        venue=venue,
        doi=doi,
        attributes=attributes,
    )


def crossref_works_search(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "Crossref search data")
    items = _require_list(payload.get("items"), "Crossref items")
    return [_crossref_publication(provider, _require_dict(item, "Crossref item")) for item in items]


def crossref_articles(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "Crossref article search")
    items = _require_list(payload.get("items"), "Crossref works")
    articles = _require_list(payload.get("articles"), "Crossref article metadata")
    if len(items) != len(articles):
        raise PrimitiveMappingError("Crossref article and work counts differ")
    records: list[Primitive] = []
    for item, article in zip(items, articles, strict=True):
        paper = _crossref_publication(provider, _require_dict(item, "Crossref work"))
        fields = _require_dict(article, "Crossref article")
        if not paper.doi or paper.doi != fields["doi"]:
            raise PrimitiveMappingError("Missing or inconsistent Crossref article DOI")
        for key in ("year", "date_source", "date_precision", "cited_by_count"):
            paper.attributes[key] = fields[key]
        records.append(paper)
    return records


def crossref_work(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "Crossref work data")
    return [_crossref_publication(provider, _require_dict(payload.get("work"), "Crossref work"))]


def crossref_journal(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "Crossref journal data")
    journal = _require_dict(payload.get("journal"), "Crossref journal")
    title = string_value(journal.get("title")) or "Crossref journal"
    publisher = string_value(journal.get("publisher"))
    issns = as_list(journal.get("ISSN")) or []
    identifiers = {"issn": string_value(issns[0])} if issns and string_value(issns[0]) else {}
    return [
        Organization(
            id=primitive_id(provider, identifiers.get("issn") or title),
            provider=provider,
            title=title,
            name=title,
            legal_name=publisher,
            description=f"Publisher: {publisher}" if publisher else None,
            url=string_value(journal.get("URL")),
            identifiers=identifiers,
            attributes=dict(journal),
        )
    ]


def crossref_journal_works(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "Crossref journal works data")
    items = _require_list(payload.get("items"), "Crossref journal works items")
    return [_crossref_publication(provider, _require_dict(item, "Crossref item")) for item in items]


def crossref_work_updates(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    """One publication per recorded notice or update target, with the relation as labels."""
    payload = _require_dict(data, "Crossref updates data")
    subject = string_value(payload.get("doi"))
    primitives: list[Primitive] = []
    for field in ("updated_by", "update_to"):
        for value in _require_list(payload.get(field, []), f"Crossref {field}"):
            notice = _require_dict(value, "Crossref update notice")
            related = string_value(notice.get("related_doi"))
            if not related:
                continue
            kind = string_value(notice.get("type"))
            label = string_value(notice.get("label")) or kind or "Update"
            direction = string_value(notice.get("direction")) or field.replace("_", "-")
            updated = parse_datetime(notice.get("updated"))
            attributes = dict(notice)
            attributes["subject_doi"] = subject
            primitives.append(
                Publication(
                    id=primitive_id(provider, "update", subject, direction, related, kind),
                    provider=provider,
                    title=string_value(notice.get("title")) or f"{label}: {related}",
                    url=f"https://doi.org/{related}",
                    identifiers={"doi": related},
                    labels=[x for x in (kind, direction) if x],
                    published_at=updated,
                    doi=related,
                    attributes=attributes,
                )
            )
    return primitives


def _reference_year(value: JsonValue | None) -> datetime | None:
    text = string_value(value)
    if text and len(text) >= 4 and text[:4].isdigit() and 1 <= int(text[:4]) <= 9999:
        return datetime(int(text[:4]), 1, 1, tzinfo=UTC)
    return None


def crossref_work_references(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "Crossref references data")
    citing = string_value(payload.get("doi"))
    primitives: list[Primitive] = []
    for value in _require_list(payload.get("items", []), "Crossref references"):
        ref = _require_dict(value, "Crossref reference")
        doi = string_value(ref.get("doi"))
        key = string_value(ref.get("key"))
        title = (
            string_value(ref.get("article_title"))
            or string_value(ref.get("volume_title"))
            or string_value(ref.get("series_title"))
            or string_value(ref.get("unstructured"))
            or doi
            or key
            or "Untitled reference"
        )
        author = string_value(ref.get("author"))
        attributes = dict(ref)
        attributes["cited_by_doi"] = citing
        primitives.append(
            Publication(
                id=primitive_id(provider, "reference", citing, doi or key or title),
                provider=provider,
                title=title,
                url=f"https://doi.org/{doi}" if doi else None,
                identifiers={"doi": doi} if doi else {},
                labels=["cited-reference"],
                published_at=_reference_year(ref.get("year")),
                authors=[author] if author else [],
                venue=string_value(ref.get("journal_title")),
                doi=doi,
                attributes=attributes,
            )
        )
    return primitives


def _pubmed_publication(
    provider: str, record: dict[str, JsonValue], abstract: str | None = None
) -> Publication:
    uid = string_value(record.get("uid"))
    title = string_value(record.get("title")) or "Untitled PubMed record"
    authors: list[str] = []
    for author_value in as_list(record.get("authors")) or []:
        author = as_dict(author_value)
        if author is None:
            continue
        name = string_value(author.get("name"))
        if name:
            authors.append(name)
    identifiers = {"pmid": uid} if uid else {}
    for article_id in as_list(record.get("articleids")) or []:
        item = as_dict(article_id)
        if item is None:
            continue
        id_type = string_value(item.get("idtype"))
        value = string_value(item.get("value"))
        if id_type and value:
            identifiers[id_type] = value
    doi = identifiers.get("doi")
    return Publication(
        id=primitive_id(provider, uid or doi or title),
        provider=provider,
        title=title,
        summary=abstract or string_value(record.get("sortfirstauthor")),
        url=f"https://pubmed.ncbi.nlm.nih.gov/{uid}/" if uid else None,
        identifiers=identifiers,
        published_at=parse_datetime(record.get("pubdate")),
        authors=authors,
        abstract=abstract,
        venue=string_value(record.get("source")),
        doi=doi,
        attributes=dict(record),
    )


def pubmed_search(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "PubMed search data")
    summaries = _require_list(payload.get("summaries"), "PubMed summaries")
    return [
        _pubmed_publication(provider, _require_dict(item, "PubMed summary")) for item in summaries
    ]


def pubmed_get(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "PubMed record")
    summary = _require_dict(payload.get("summary"), "PubMed summary")
    abstract = string_value(payload.get("abstract"))
    return [_pubmed_publication(provider, summary, abstract)]


def _europepmc_publication(provider: str, record: dict[str, JsonValue]) -> Publication:
    source = string_value(record.get("source"))
    external_id = string_value(record.get("id"))
    title = string_value(record.get("title")) or "Untitled Europe PMC record"
    identifiers: dict[str, str] = {}
    if source and external_id:
        identifiers[source] = external_id
    doi = string_value(record.get("doi"))
    if doi:
        identifiers["doi"] = doi
    return Publication(
        id=primitive_id(provider, source, external_id or doi or title),
        provider=provider,
        title=title,
        summary=string_value(record.get("abstractText")),
        url=f"https://europepmc.org/article/{source}/{external_id}"
        if source and external_id
        else None,
        identifiers=identifiers,
        published_at=parse_datetime(record.get("firstPublicationDate") or record.get("pubYear")),
        authors=[
            part.strip()
            for part in (string_value(record.get("authorString")) or "").split(",")
            if part.strip()
        ],
        abstract=string_value(record.get("abstractText")),
        venue=string_value(record.get("journalTitle")),
        doi=doi,
        attributes=dict(record),
    )


def europepmc_search(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "Europe PMC data")
    records = _require_list(payload.get("records"), "Europe PMC records")
    return [
        _europepmc_publication(provider, _require_dict(item, "Europe PMC record"))
        for item in records
    ]


def europepmc_get(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "Europe PMC record")
    return [
        _europepmc_publication(provider, _require_dict(payload.get("record"), "Europe PMC record"))
    ]


def _arxiv_publication(provider: str, record: dict[str, JsonValue]) -> Publication:
    arxiv_id = string_value(record.get("id"))
    title = string_value(record.get("title")) or "Untitled arXiv paper"
    authors = [
        value
        for value in (string_value(item) for item in as_list(record.get("authors")) or [])
        if value
    ]
    doi = string_value(record.get("doi"))
    identifiers = {"arxiv": arxiv_id} if arxiv_id else {}
    if doi:
        identifiers["doi"] = doi
    return Publication(
        id=primitive_id(provider, arxiv_id or doi or title),
        provider=provider,
        title=title,
        summary=string_value(record.get("summary")),
        url=(
            arxiv_id.replace("http://arxiv.org/abs/", "https://arxiv.org/abs/", 1)
            if arxiv_id and arxiv_id.startswith("http://arxiv.org/abs/")
            else arxiv_id
        ),
        identifiers=identifiers,
        labels=[
            value
            for value in (string_value(item) for item in as_list(record.get("categories")) or [])
            if value
        ],
        published_at=parse_datetime(record.get("published")),
        updated_at=parse_datetime(record.get("updated")),
        authors=authors,
        abstract=string_value(record.get("summary")),
        doi=doi,
        attributes=dict(record),
    )


def arxiv_search(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "arXiv data")
    entries = _require_list(payload.get("entries"), "arXiv entries")
    return [_arxiv_publication(provider, _require_dict(item, "arXiv entry")) for item in entries]


def arxiv_get(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "arXiv paper")
    return [_arxiv_publication(provider, _require_dict(payload.get("paper"), "arXiv paper"))]


def _datacite_publication(provider: str, record: dict[str, JsonValue]) -> Publication:
    attributes = as_dict(record.get("attributes")) or {}
    doi = string_value(attributes.get("doi")) or string_value(record.get("id"))
    titles = as_list(attributes.get("titles")) or []
    title = None
    if titles:
        first_title = as_dict(titles[0])
        if first_title:
            title = string_value(first_title.get("title"))
    creators = as_list(attributes.get("creators")) or []
    authors: list[str] = []
    for creator_value in creators:
        creator = as_dict(creator_value)
        if creator:
            name = string_value(creator.get("name"))
            if name:
                authors.append(name)
    types = as_dict(attributes.get("types")) or {}
    return Publication(
        id=primitive_id(provider, doi or title),
        provider=provider,
        title=title or doi or "Untitled DataCite record",
        url=string_value(attributes.get("url")) or (f"https://doi.org/{doi}" if doi else None),
        identifiers={"doi": doi} if doi else {},
        published_at=parse_datetime(attributes.get("publicationYear")),
        authors=authors,
        venue=string_value(types.get("resourceTypeGeneral")),
        doi=doi,
        attributes={**record, "publicationYear": attributes.get("publicationYear")},
    )


def datacite_search(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "DataCite data")
    records = _require_list(payload.get("records"), "DataCite records")
    return [
        _datacite_publication(provider, _require_dict(item, "DataCite record")) for item in records
    ]


def datacite_get(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "DataCite record")
    return [
        _datacite_publication(provider, _require_dict(payload.get("record"), "DataCite record"))
    ]


def _zenodo_dataset(provider: str, record: dict[str, JsonValue]) -> Dataset:
    metadata = as_dict(record.get("metadata")) or {}
    record_id = string_value(record.get("id"))
    title = string_value(metadata.get("title")) or "Untitled Zenodo record"
    creators = as_list(metadata.get("creators")) or []
    authors: list[str] = []
    for creator_value in creators:
        creator = as_dict(creator_value)
        if creator:
            name = string_value(creator.get("name"))
            if name:
                authors.append(name)
    files = as_list(record.get("files")) or []
    distributions = []
    for file_value in files:
        file_record = as_dict(file_value)
        if file_record is None:
            continue
        links = as_dict(file_record.get("links")) or {}
        url = string_value(links.get("self")) or string_value(file_record.get("url"))
        if url:
            distributions.append(
                {
                    "url": url,
                    "format": string_value(file_record.get("type")),
                    "title": string_value(file_record.get("key")),
                }
            )
    identifiers = {"zenodo": record_id} if record_id else {}
    doi = string_value(metadata.get("doi"))
    if doi:
        identifiers["doi"] = doi
    links = as_dict(record.get("links")) or {}
    return Dataset(
        id=primitive_id(provider, record_id or doi or title),
        provider=provider,
        title=title,
        name=title,
        summary=strip_html(metadata.get("description")),
        description=strip_html(metadata.get("description")),
        url=string_value(links.get("html")) or string_value(links.get("self_html")),
        identifiers=identifiers,
        labels=[
            value
            for value in (string_value(item) for item in as_list(metadata.get("keywords")) or [])
            if value
        ],
        published_at=parse_datetime(metadata.get("publication_date")),
        publisher="Zenodo",
        distributions=distributions,
        attributes={"record": record, "creators": authors},
    )


def zenodo_search(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "Zenodo data")
    records = _require_list(payload.get("records"), "Zenodo records")
    return [_zenodo_dataset(provider, _require_dict(item, "Zenodo record")) for item in records]


def zenodo_get(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "Zenodo record")
    return [_zenodo_dataset(provider, _require_dict(payload.get("record"), "Zenodo record"))]


def register(registry: PrimitiveMapperRegistry) -> None:
    registry.register("crossref", "works.search", crossref_works_search)
    registry.register("crossref", "articles.search", crossref_articles)
    registry.register("crossref", "works.get", crossref_work)
    registry.register("crossref", "journals.get", crossref_journal)
    registry.register("crossref", "works.updates", crossref_work_updates)
    registry.register("crossref", "works.references", crossref_work_references)
    registry.register("crossref", "journals.works", crossref_journal_works)
    registry.register("pubmed", "articles.search", pubmed_search)
    registry.register("pubmed", "articles.get", pubmed_get)
    registry.register("europepmc", "articles.search", europepmc_search)
    registry.register("europepmc", "articles.get", europepmc_get)
    registry.register("arxiv", "papers.search", arxiv_search)
    registry.register("arxiv", "papers.get", arxiv_get)
    registry.register("datacite", "dois.search", datacite_search)
    registry.register("datacite", "dois.get", datacite_get)
    registry.register("zenodo", "records.search", zenodo_search)
    registry.register("zenodo", "records.get", zenodo_get)
