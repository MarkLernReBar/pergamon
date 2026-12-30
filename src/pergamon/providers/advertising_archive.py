"""AdViews vintage television commercials, read through Internet Archive's public catalog.

AdViews is Duke University Libraries' digitized set of commercials from the Benton & Bowles and
D'Arcy Masius Benton & Bowles advertising agency archive. Internet Archive hosts the creatives and
publishes keyless item metadata. Only catalog metadata is read here. The creative itself is linked,
never fetched or copied.

What the source does and does not record:
- The advertiser, product and an era come from the item title ("Gillette: TRAC II Razor, 1970s").
  The era is a decade, a decade range, a year or a year range, never an air date.
- Internet Archive's own ``date`` and ``year`` fields hold the upload date (2010-2011), not the
  date the commercial ran. They are deliberately not exposed as an advertising date.
- No market, network, station or placement is recorded.
"""

from __future__ import annotations

import re
from typing import Literal, cast, get_args
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitive_utils import as_dict, primitive_id, text_value
from pergamon.primitives import Document, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import as_list, as_object, optional_int

ARCHIVE_HOSTS = ("archive.org",)

COLLECTION = "adviews"
MEDIUM = "television_commercial"
SOURCE_ARCHIVE = (
    "D'Arcy Masius Benton & Bowles (Benton & Bowles) advertising agency archive, "
    "Duke University Libraries Hartman Center"
)

Category = Literal[
    "Food and Beverage",
    "Health and Beauty",
    "Consumer Goods and Services",
    "Transportation and Travel",
    "Business and Financial Services",
    "Amusement and Entertainment",
    "Automotive",
]
CATEGORIES: tuple[str, ...] = get_args(Category)

DatePrecision = Literal["year", "year_range", "circa_year", "decade", "decade_range"]

_IDENTIFIER = r"dmbb(?:vt)?[0-9]{5}b?"
_TITLE = re.compile(
    r"^(?P<label>.+?),\s*(?P<era>(?:circa\s+)?[0-9]{4}s?(?:\s*-\s*[0-9]{4}s?)?)"
    r"(?:\s*\((?P<suffix>[^)]+)\))?$"
)
_ERA_PART = re.compile(r"^(?P<year>[0-9]{4})(?P<decade>s?)$")


class _Options(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CommercialSearchOptions(_Options):
    query: str = Field(
        min_length=1,
        max_length=80,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9 &'.,-]*$",
        description="Advertiser or product words matched against the commercial title.",
    )
    category: Category | None = None
    limit: int = Field(default=20, ge=1, le=100)
    page: int = Field(default=1, ge=1, le=500)


class CommercialGetOptions(_Options):
    identifier: str = Field(pattern=rf"^{_IDENTIFIER}$")


class AdViewsCommercial(BaseModel):
    """One archived television commercial with the era its title states."""

    model_config = ConfigDict(extra="forbid")

    id: str
    title: str
    advertiser: str
    product: str | None
    medium: Literal["television_commercial"]
    era_label: str
    first_year: int = Field(ge=1900, le=2009)
    last_year: int = Field(ge=1900, le=2009)
    date_precision: DatePrecision
    category: Category | None
    creative_url: str
    source_archive: str


class CommercialSearchData(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str
    category: Category | None
    commercials: list[AdViewsCommercial]
    count: int
    total_matching_titles: int | None
    skipped_without_stated_era: int
    notes: list[str]


class CommercialGetData(BaseModel):
    model_config = ConfigDict(extra="forbid")

    commercial: AdViewsCommercial
    notes: list[str]


NOTES: list[str] = [
    "Era comes from the item title. It is a year, year range, decade or decade range, "
    "not an air date.",
    "No market, network or station is recorded. This is not a placement log.",
    "Internet Archive's own date and year fields are upload dates and are not exposed.",
    "Advertiser and product are read from the title label. Titles without a colon carry the "
    "whole label as the advertiser.",
    "The commercial itself is not fetched. Follow creative_url to Internet Archive.",
]


def _parse_era(era: str) -> tuple[int, int, DatePrecision] | None:
    circa = era.lower().startswith("circa")
    body = era[5:].strip() if circa else era
    parts = [part.strip() for part in body.split("-")]
    spans: list[tuple[int, int, bool]] = []
    for part in parts:
        match = _ERA_PART.match(part)
        if match is None:
            return None
        year = int(match["year"])
        is_decade = bool(match["decade"])
        spans.append((year, year + 9 if is_decade else year, is_decade))
    first = spans[0][0]
    last = spans[-1][1]
    if first > last or first < 1900 or last > 2009:
        return None
    if circa:
        precision: DatePrecision = "circa_year"
    elif len(spans) == 1:
        precision = "decade" if spans[0][2] else "year"
    else:
        precision = "decade_range" if all(span[2] for span in spans) else "year_range"
    return first, last, precision


def _category(description: JsonValue | None) -> Category | None:
    values: list[JsonValue] = description if isinstance(description, list) else [description]
    for value in values:
        text = text_value(value)
        if text in CATEGORIES:
            return cast(Category, text)
    return None


def parse_commercial(doc: dict[str, JsonValue]) -> AdViewsCommercial | None:
    """Return a record only when the identifier, title label and stated era all parse."""
    identifier = text_value(doc.get("identifier"))
    title_value = doc.get("title")
    title = text_value(title_value[0] if isinstance(title_value, list) else title_value)
    if identifier is None or title is None or re.fullmatch(_IDENTIFIER, identifier) is None:
        return None
    match = _TITLE.match(title)
    if match is None:
        return None
    suffix = match["suffix"]
    if suffix is not None and suffix.strip() != identifier:
        return None
    era = _parse_era(match["era"])
    if era is None:
        return None
    first_year, last_year, precision = era
    advertiser, separator, product = match["label"].partition(": ")
    advertiser = advertiser.strip()
    product_text = product.strip() if separator else ""
    if not advertiser:
        return None
    return AdViewsCommercial(
        id=identifier,
        title=title,
        advertiser=advertiser,
        product=product_text or None,
        medium="television_commercial",
        era_label=re.sub(r"\s+", " ", match["era"]),
        first_year=first_year,
        last_year=last_year,
        date_precision=precision,
        category=_category(doc.get("description")),
        creative_url=f"https://archive.org/details/{identifier}",
        source_archive=SOURCE_ARCHIVE,
    )


def _document(commercial: AdViewsCommercial) -> Document:
    attributes = commercial.model_dump(
        mode="json",
        exclude={"id", "title", "creative_url"},
    )
    return Document(
        id=primitive_id("adviews", commercial.id),
        provider="adviews",
        title=commercial.title,
        url=commercial.creative_url,
        document_type=MEDIUM,
        labels=[label for label in (commercial.advertiser, commercial.category) if label],
        identifiers={"internet_archive": commercial.id},
        attributes=cast(dict[str, JsonValue], attributes),
    )


class AdViewsAdapter(SourceAdapter):
    provider_id = "adviews"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"commercials.search", "commercials.get"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="AdViews television commercials",
            description=(
                "Find archived 1940s to 1990s US television commercials by advertiser or "
                "product, each with the era its title states and a link to the creative at "
                "Internet Archive. Eras are decades or years, not air dates, and no market "
                "is recorded."
            ),
            homepage="https://archive.org/details/adviews",
            license=(
                "Catalog metadata published by Internet Archive for the Duke University "
                "Libraries AdViews collection. The commercials are third-party advertising "
                "and rights vary, so this provider links to them and does not copy them."
            ),
            attribution=(
                "AdViews, D'Arcy Masius Benton & Bowles Archives, Hartman Center, "
                "Duke University Libraries, via Internet Archive"
            ),
            capabilities=(
                CapabilityDescriptor(
                    id="commercials.search",
                    summary=(
                        "Search AdViews commercials by advertiser or product words, "
                        "optionally within one category."
                    ),
                    input_model=CommercialSearchOptions,
                ),
                CapabilityDescriptor(
                    id="commercials.get",
                    summary="Read one AdViews commercial record by Internet Archive identifier.",
                    input_model=CommercialGetOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "commercials.search":
            return await self._search(cast(CommercialSearchOptions, options))
        if capability_id == "commercials.get":
            return await self._get(cast(CommercialGetOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _search(self, options: CommercialSearchOptions) -> AdapterResult:
        clauses = [f"collection:{COLLECTION}", "mediatype:movies", f'title:("{options.query}")']
        if options.category is not None:
            clauses.append(f'description:("{options.category}")')
        result = await self._http.get(
            "https://archive.org/advancedsearch.php",
            allowed_hosts=ARCHIVE_HOSTS,
            params={
                "q": " AND ".join(clauses),
                "fl[]": "identifier,title,description",
                "sort[]": "identifier asc",
                "rows": options.limit,
                "page": options.page,
                "output": "json",
            },
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="Internet Archive search response")
        response = as_object(payload.get("response"), context="Internet Archive response body")
        docs = as_list(response.get("docs"), context="Internet Archive docs")
        total = optional_int(response.get("numFound"))
        if not docs and (total or 0) > (options.page - 1) * options.limit:
            raise UpstreamError(
                f"Internet Archive counts {total} matching titles but listed none. "
                "This is not evidence that no commercial matches"
            )
        commercials: list[AdViewsCommercial] = []
        skipped = 0
        for doc in docs:
            commercial = parse_commercial(as_object(doc, context="Internet Archive doc"))
            if commercial is None:
                skipped += 1
            else:
                commercials.append(commercial)
        if docs and not any(
            {"identifier", "title"} <= doc.keys() for doc in docs if isinstance(doc, dict)
        ):
            raise UpstreamError(
                "Internet Archive listed titles that could not be read. "
                "This is not evidence that no commercial matches"
            )
        data = CommercialSearchData(
            query=options.query,
            category=options.category,
            commercials=commercials,
            count=len(commercials),
            total_matching_titles=total,
            skipped_without_stated_era=skipped,
            notes=NOTES,
        )
        if total is not None:
            has_more = options.page * options.limit < total
        else:
            has_more = len(docs) == options.limit
        primitives: list[Primitive] = [_document(item) for item in commercials]
        return AdapterResult(
            data=cast(JsonValue, data.model_dump(mode="json")),
            source_urls=[result.url],
            page=Page(
                next_cursor=str(options.page + 1) if has_more else None,
                total=total,
            ),
            primitives=primitives,
            cache_ttl_seconds=86_400,
        )

    async def _get(self, options: CommercialGetOptions) -> AdapterResult:
        url = f"https://archive.org/metadata/{quote(options.identifier, safe='')}"
        result = await self._http.get(url, allowed_hosts=ARCHIVE_HOSTS)
        if result.status_code == 404:
            raise ResourceNotFound(f"AdViews commercial not found: {options.identifier}")
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="Internet Archive metadata response")
        metadata = as_dict(payload.get("metadata"))
        # Internet Archive answers {} for an unknown item and is_dark for a withdrawn one.
        if not metadata and payload and not payload.get("is_dark"):
            raise UpstreamError(
                "Internet Archive returned an item record that could not be read. "
                "This is not evidence that the commercial does not exist"
            )
        if not metadata:
            raise ResourceNotFound(f"AdViews commercial not found: {options.identifier}")
        collections = metadata.get("collection")
        if not collections:
            raise UpstreamError("The Internet Archive item record has no collection")
        member_of = collections if isinstance(collections, list) else [collections]
        if COLLECTION not in member_of or text_value(metadata.get("mediatype")) != "movies":
            raise ResourceNotFound(
                f"{options.identifier} is not an AdViews commercial in the {COLLECTION} collection"
            )
        # Checked after the collection, because items of other collections may have no title.
        if missing := [name for name in ("identifier", "title") if not metadata.get(name)]:
            raise UpstreamError(f"The Internet Archive item record has no {', '.join(missing)}")
        commercial = parse_commercial(metadata)
        if commercial is None:
            raise ResourceNotFound(
                f"{options.identifier} has no advertiser and stated era in its title"
            )
        if commercial.id != options.identifier:
            raise UpstreamError("AdViews returned a different commercial identifier")
        data = CommercialGetData(commercial=commercial, notes=NOTES)
        return AdapterResult(
            data=cast(JsonValue, data.model_dump(mode="json")),
            source_urls=[result.url],
            primitives=[_document(commercial)],
            cache_ttl_seconds=604_800,
        )
