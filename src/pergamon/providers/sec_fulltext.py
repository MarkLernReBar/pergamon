"""Words and event types inside SEC filings, from EDGAR full-text search.

The endpoint behind the SEC's own search page has no published contract. It ignores parameters it
does not know and shows at most 10,000 documents per search, so every reply is checked against the
request. It returns one row per document. Rows are merged here into one row per filing.

An empty query has no published order. The event search therefore reads every 8-K document in its
window before it filters, sorts and pages.
"""

from __future__ import annotations

import asyncio
import re
import unicodedata
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Literal
from urllib.parse import quote

from pydantic import (
    BaseModel,
    BeforeValidator,
    Field,
    JsonValue,
    StringConstraints,
    field_validator,
    model_validator,
)

from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import InvalidOptions, ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitive_utils import parse_datetime, text_value
from pergamon.primitives import Filing, Link, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import as_list, as_object
from pergamon.sec_access import require_contact
from pergamon.sec_financials import SEC_TICKERS_URL, company_list

HOSTS = ("efts.sec.gov",)
TICKER_HOSTS = ("www.sec.gov",)
SEARCH_URL = "https://efts.sec.gov/LATEST/search-index"
ARCHIVE_URL = "https://www.sec.gov/Archives/edgar/data"
PAGE_SIZE = 100
# The publisher shows no document past this position.
MAX_DOCUMENTS = 10_000
SEARCH_PAGES = 3
# Enough for a busy week of 8-K filings. A longer window is read in part and says so.
EVENT_PAGES = 25
PAGES_AT_ONCE = 4
MAX_ROLE_DAYS = 366
MAX_EVENT_DAYS = 31
EARLIEST = date(2001, 1, 1)
# Form 8-K moved to the current item numbers on this day.
EARLIEST_EVENT = date(2004, 8, 23)
CACHE_SECONDS = 900

Event = Literal[
    "executive_change",
    "acquisition_or_sale_completed",
    "major_agreement",
    "agreement_ended",
    "bankruptcy",
    "cyber_incident",
    "results",
    "new_debt",
    "exit_or_layoff_costs",
    "impairment",
    "delisting_notice",
    "auditor_change",
    "restatement",
    "control_change",
    "other",
]

# Item number, section title on Form 8-K, and what the item does not prove.
EVENTS: dict[str, tuple[str, str, str]] = {
    "executive_change": (
        "5.02",
        "Departure of Directors or Certain Officers; Election of Directors; Appointment of "
        "Certain Officers; Compensatory Arrangements of Certain Officers",
        "This item covers departures, appointments, board elections and pay arrangements. It does "
        "not prove a hire or name the role.",
    ),
    "acquisition_or_sale_completed": (
        "2.01",
        "Completion of Acquisition or Disposition of Assets",
        "This item covers both purchases and sales. The company may be the buyer or the seller.",
    ),
    "major_agreement": (
        "1.01",
        "Entry into a Material Definitive Agreement",
        "This item covers any major contract, including loans, mergers and share sales.",
    ),
    "agreement_ended": (
        "1.02",
        "Termination of a Material Definitive Agreement",
        "This item does not say why the agreement ended.",
    ),
    "bankruptcy": (
        "1.03",
        "Bankruptcy or Receivership",
        "The case may involve a parent company or a subsidiary.",
    ),
    "cyber_incident": (
        "1.05",
        "Material Cybersecurity Incidents",
        "Companies use this item only for incidents they judge material. It began in December "
        "2023. Others may be filed under item 8.01.",
    ),
    "results": (
        "2.02",
        "Results of Operations and Financial Condition",
        "The figures are usually in an exhibit.",
    ),
    "new_debt": (
        "2.03",
        "Creation of a Direct Financial Obligation or an Obligation under an Off-Balance Sheet "
        "Arrangement of a Registrant",
        "This item covers loans, notes, leases and other obligations.",
    ),
    "exit_or_layoff_costs": (
        "2.05",
        "Costs Associated with Exit or Disposal Activities",
        "This item covers closures and disposals as well as layoffs.",
    ),
    "impairment": (
        "2.06",
        "Material Impairments",
        "This item reports a write-down in the accounts. It is not a cash loss.",
    ),
    "delisting_notice": (
        "3.01",
        "Notice of Delisting or Failure to Satisfy a Continued Listing Rule or Standard; "
        "Transfer of Listing",
        "This item also covers a planned move to another exchange. A notice is not a delisting.",
    ),
    "auditor_change": (
        "4.01",
        "Changes in Registrant's Certifying Accountant",
        "This item does not prove a dispute with the auditor.",
    ),
    "restatement": (
        "4.02",
        "Non-Reliance on Previously Issued Financial Statements or a Related Audit Report or "
        "Completed Interim Review",
        "This item says earlier statements should not be relied on. New figures may come later.",
    ),
    "control_change": (
        "5.01",
        "Changes in Control of Registrant",
        "Open the filing to see who gained control.",
    ),
    "other": (
        "8.01",
        "Other Events",
        "Companies use this item for anything they choose to report.",
    ),
}

_LINK_NOTE = "Links are built from the filing number and were not opened."


def _no_amendment_mark(value: object) -> object:
    if isinstance(value, str) and value.strip().upper().endswith("/A"):
        raise ValueError(f"Leave /A off {value.strip()}. Amendments are always included")
    return value


FormType = Annotated[
    str,
    BeforeValidator(_no_amendment_mark),
    StringConstraints(
        min_length=1, max_length=20, pattern=r"^[A-Za-z0-9][A-Za-z0-9 -]*$", strip_whitespace=True
    ),
]
Cik = Annotated[str, StringConstraints(pattern=r"^[0-9]{1,10}$", strip_whitespace=True)]

# Pasted curly quotes become straight ones. A backslash could end a quoted phrase early.
_QUERY_MARKS = str.maketrans({"\u201c": '"', "\u201d": '"', "\u201e": '"', "\\": " "})


def _words(text: str) -> list[str]:
    """Quoted phrases stay together. Symbols the publisher reads as commands are dropped."""
    found = (a or b for a, b in re.findall(r'"([^"]+)"|((?:[^\s",;]|,(?=\d))+)', text))
    parts = (part.strip(" ,;:*").lstrip("-") for part in found)
    return [part for part in parts if re.search(r"\w", part)]


def _outside_quotes(text: str) -> str:
    return re.sub(r'"[^"]*"', " ", text)


def _today() -> date:
    return datetime.now(UTC).date()


class FilingSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    query: str = Field(
        min_length=2,
        max_length=200,
        description="Words to find in filings, such as Snowflake or a phrase like data breach.",
    )
    match: Literal["phrase", "all_words", "any_words"] = Field(
        default="phrase",
        description=(
            "phrase finds the exact words in order. all_words needs every word anywhere in one "
            "document. any_words needs one of them. With the last two, quote a phrase to keep it "
            "together."
        ),
    )
    forms: list[FormType] | None = Field(
        default=None,
        min_length=1,
        max_length=10,
        description=(
            "Form types, such as 10-K for annual reports, 10-Q for quarterly or 8-K for news. "
            "Amendments are included, so leave off /A."
        ),
    )
    cik: Cik | None = Field(
        default=None, description="Only filings by this company. Its SEC number, up to 10 digits."
    )
    exclude_cik: Cik | None = Field(
        default=None,
        description=(
            "Leave out filings by this company. Use the vendor's own SEC number to see only what "
            "other companies say about it."
        ),
    )
    from_date: date | None = Field(
        default=None,
        ge=EARLIEST,
        description=(
            "First filing date. Default is 2001-01-01. Results are not in date order, so set this "
            "to see recent filings."
        ),
    )
    to_date: date | None = Field(
        default=None, ge=EARLIEST, description="Last filing date, included. Default is today."
    )
    limit: int = Field(default=20, ge=1, le=100, description="Most filings to return.")
    offset: int = Field(
        default=0,
        ge=0,
        lt=MAX_DOCUMENTS,
        description="Where to start. Pass next_cursor from the last page.",
    )

    @field_validator("query")
    @classmethod
    def plain_marks(cls, query: str) -> str:
        return query.translate(_QUERY_MARKS)

    @model_validator(mode="after")
    def check(self) -> FilingSearch:
        if not _words(self.query):
            raise ValueError("query needs at least one letter or number")
        outside = _outside_quotes(self.query)
        if re.search(r"\b(?:AND|OR|NOT)\b", outside):
            raise ValueError(
                "Leave AND, OR and NOT out of query. Set match to all_words or any_words instead. "
                "If the word is part of a phrase, put the phrase in quotes"
            )
        if self.match == "phrase" and outside != self.query and len(_words(self.query)) > 1:
            raise ValueError(
                "query has other words or phrases beside a quoted phrase. Set match to all_words "
                "or any_words"
            )
        if self.cik and self.exclude_cik and int(self.cik) == int(self.exclude_cik):
            raise ValueError("cik and exclude_cik are the same company")
        self.window()
        return self

    def window(self) -> tuple[date, date]:
        start, end = self.from_date or EARLIEST, self.to_date or _today()
        if start > end:
            raise ValueError("from_date is after to_date")
        return start, end

    def expression(self) -> str:
        if self.match == "phrase":
            phrase = " ".join(self.query.replace('"', " ").split())
            return f'"{phrase}"'
        quoted = [f'"{word}"' for word in _words(self.query)]
        return (" OR " if self.match == "any_words" else " ").join(quoted)


Role = Literal[
    "chief_executive",
    "finance_chief",
    "treasurer",
    "accounting_chief",
    "security_chief",
    "technology_chief",
    "operations_chief",
    "people_chief",
    "legal_chief",
    "revenue_or_marketing_chief",
]
# Titles as 8-K filings write them.
ROLES: dict[str, tuple[str, ...]] = {
    "chief_executive": ("Chief Executive Officer",),
    "finance_chief": ("Chief Financial Officer",),
    "treasurer": ("Treasurer",),
    "accounting_chief": ("Chief Accounting Officer", "Corporate Controller"),
    "security_chief": ("Chief Information Security Officer", "Chief Security Officer"),
    "technology_chief": ("Chief Information Officer", "Chief Technology Officer"),
    "operations_chief": ("Chief Operating Officer",),
    "people_chief": ("Chief Human Resources Officer", "Chief People Officer"),
    "legal_chief": ("General Counsel", "Chief Legal Officer"),
    "revenue_or_marketing_chief": (
        "Chief Revenue Officer",
        "Chief Commercial Officer",
        "Chief Marketing Officer",
    ),
}


class EventSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    event: Event = Field(
        description=(
            "What the company reported. executive_change covers officers and directors joining or "
            "leaving, and their pay."
        )
    )
    role: Role | None = Field(
        default=None,
        description=(
            "With executive_change, keep filings whose text names this title, such as "
            "security_chief. Allows up to 366 days, and the default is the last 30. The title can "
            "belong to someone else in the filing."
        ),
    )
    company: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description=(
            "Whole words in the company name, in any order. Endings such as Inc are ignored. "
            "Without from_date, or for a long range, the company's SEC number is looked up first. "
            "That needs a company with a ticker. Use cik to be sure about one company."
        ),
    )
    cik: Cik | None = Field(
        default=None,
        description="Only this company. Its SEC number, up to 10 digits. Allows any date range.",
    )
    state: str | None = Field(
        default=None,
        pattern=r"^([A-Za-z][A-Za-z0-9]|[0-9][A-Za-z])$",
        description=(
            "State of the company's business address, such as TX. Other countries use SEC codes, "
            "such as L2 for Ireland. Some foreign companies have no code."
        ),
    )
    from_date: date | None = Field(
        default=None,
        ge=EARLIEST_EVENT,
        description=(
            "First filing date. Default is 6 days before to_date, or 365 days for one company. "
            "Without a company keep the range short, because one call reads at most "
            f"{EVENT_PAGES * PAGE_SIZE:,} documents."
        ),
    )
    to_date: date | None = Field(
        default=None, ge=EARLIEST_EVENT, description="Last filing date, included. Default is today."
    )
    limit: int = Field(
        default=20, ge=1, le=100, description="Most filings to return, newest first."
    )
    offset: int = Field(
        default=0,
        ge=0,
        lt=MAX_DOCUMENTS,
        description="Filings to skip. Pass next_cursor from the last page with the same dates.",
    )

    @model_validator(mode="after")
    def check(self) -> EventSearch:
        start, end = self.window()
        if start > end:
            raise ValueError("from_date is after to_date")
        if self.role and self.event != "executive_change":
            raise ValueError("role goes with event executive_change")
        if not self.cik and not self.company and not self.short():
            raise ValueError(
                f"Search at most {self.most_days()} days at a time, or give a company or cik"
            )
        if self.company and not _name_words(self.company):
            raise ValueError("company needs at least one word of the name")
        return self

    def most_days(self) -> int:
        # Few filings name one title, so a longer range fits in one call.
        return MAX_ROLE_DAYS if self.role else MAX_EVENT_DAYS

    def short(self) -> bool:
        """Whether the range is short enough to read the filings of every company."""
        start, end = self.window()
        return (end - start).days < self.most_days()

    def window(self) -> tuple[date, date]:
        end = self.to_date or _today()
        # One company files few reports, so a year of them fits in one call.
        days = timedelta(days=365 if self.cik else 30 if self.role else 6)
        return self.from_date or max(end - days, EARLIEST_EVENT), end


# SEC writes TORO CO where the company writes The Toro Company.
_UNSAID = frozenset(
    "the and inc incorporated corp corporation co company llc lp llp ltd limited pbc plc holding "
    "holdings nv sa ag".split()
)


def _name_words(name: str) -> list[str]:
    plain = unicodedata.normalize("NFKD", name.casefold().replace("&", " and "))
    plain = re.sub(r"[\u0300-\u036f'\u2019]", "", plain)
    # Initials become one word, so A. O. and A O are the same. Other dots split words, as in C3.ai.
    words = re.findall(r"\w+", re.sub(r"\b(\w)[.\s]+(?=\w\b)", r"\1", plain))
    if words[:1] == ["the"]:
        del words[0]
    # The first word is part of the name, as in Co-Diagnostics.
    return words[:1] + [word for word in words[1:] if word not in _UNSAID]


def _is_company(wanted: list[str], name: str) -> bool:
    """Every wanted word is in the name, or only the spacing differs, as in AST Space Mobile."""
    words = _name_words(name)
    if Counter(wanted) <= Counter(words):
        return True
    joined = "".join(wanted)
    return any(
        joined == "".join(words[start:end])
        for start in range(len(words))
        for end in range(start + 1, len(words) + 1)
    )


@dataclass(frozen=True, slots=True)
class Filer:
    name: str
    cik: str
    tickers: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Doc:
    key: str
    accession: str
    filename: str
    form: str
    filed: str
    period: str | None
    filers: tuple[Filer, ...]
    states: tuple[str, ...]
    locations: tuple[str, ...]
    sics: tuple[str, ...]
    items: tuple[str, ...]
    roots: tuple[str, ...]
    file_type: str | None
    description: str | None
    is_main: bool


@dataclass(frozen=True, slots=True)
class Reply:
    docs: list[Doc]
    total: int
    # The publisher stopped counting at its cap, so the true number is higher.
    capped: bool
    url: str
    status: int


@dataclass(slots=True)
class Scan:
    """Documents of a text search, read in the publisher's order and grouped by filing."""

    filings: dict[str, list[Doc]] = field(default_factory=dict)
    replies: list[Reply] = field(default_factory=list)
    next_offset: int | None = None
    repeated: bool = False

    @property
    def total(self) -> int:
        return self.replies[-1].total

    @property
    def changed(self) -> bool:
        return self.repeated or len({reply.total for reply in self.replies}) > 1


def _need(row: dict[str, JsonValue], name: str) -> JsonValue:
    if name not in row:
        raise UpstreamError(f"SEC changed its search results. The field {name} is missing")
    return row[name]


def _texts(row: dict[str, JsonValue], name: str) -> tuple[str, ...]:
    value = _need(row, name)
    if value is None:
        return ()
    return tuple(
        text.strip()
        for text in as_list(value, context=f"SEC field {name}")
        if isinstance(text, str) and text.strip()
    )


def _iso(value: JsonValue) -> str | None:
    try:
        return date.fromisoformat(value).isoformat() if isinstance(value, str) else None
    except ValueError:
        return None


# "BNB Standard Corp  (BNC, BNCWW)  (CIK 0001482541)". Two spaces set the tickers apart from
# brackets that belong to the name.
_DISPLAY = re.compile(r"^(.*?)(?:\s{2,}\(([A-Z0-9][A-Z0-9., -]*)\))?\s*\(CIK (\d{10})\)\s*$")


def _filers(names: tuple[str, ...], ciks: tuple[str, ...]) -> tuple[Filer, ...]:
    out = []
    for position, cik in enumerate(ciks):
        shown = next((n for n in names if f"(CIK {cik})" in n), None)
        if shown is None and len(names) == len(ciks):
            shown = names[position]
        parsed = _DISPLAY.match(shown or "")
        if parsed is None:
            out.append(Filer(shown or f"CIK {cik}", cik, ()))
            continue
        tickers = tuple(t for part in (parsed[2] or "").split(",") if (t := part.strip()))
        out.append(Filer(" ".join(parsed[1].split()), cik, tickers))
    if not out:
        raise UpstreamError("SEC returned a filing without a company number in ciks")
    return tuple(out)


def _doc(raw: JsonValue) -> Doc:
    hit = as_object(raw)
    source = as_object(_need(hit, "_source"))
    key = str(_need(hit, "_id"))
    accession = str(_need(source, "adsh"))
    filename = key.partition(":")[2]
    if not filename or not re.fullmatch(r"\d{10}-\d{2}-\d{6}", accession):
        raise UpstreamError("SEC returned a search result without a filing number and file name")
    filed = _iso(_need(source, "file_date"))
    form = text_value(_need(source, "form"))
    if filed is None or form is None:
        raise UpstreamError("SEC returned a filing without a readable file_date and form")
    return Doc(
        key=key,
        accession=accession,
        filename=filename,
        form=form,
        filed=filed,
        period=_iso(source.get("period_ending")),
        filers=_filers(_texts(source, "display_names"), _texts(source, "ciks")),
        states=_texts(source, "biz_states"),
        locations=_texts(source, "biz_locations"),
        sics=_texts(source, "sics"),
        items=_texts(source, "items"),
        roots=_texts(source, "root_forms"),
        file_type=text_value(source.get("file_type")),
        description=text_value(source.get("file_description")),
        is_main=_need(source, "sequence") in (1, "1"),
    )


def _location_note(doc: Doc) -> str | None:
    notes = []
    if len(doc.filers) > 1:
        notes.append("Locations, states and SIC codes cover every company in this filing.")
    if not doc.locations or not doc.states:
        notes.append("SEC lists no full business address for this filing.")
    return " ".join(notes) or None


def _row(docs: list[Doc], lead: Doc, filer: Filer) -> dict[str, JsonValue]:
    folder = f"{ARCHIVE_URL}/{int(filer.cik)}/{lead.accession.replace('-', '')}"
    index = f"{folder}/{lead.accession}-index.htm"
    documents: list[JsonValue] = [
        {
            "file": doc.filename,
            "type": doc.file_type,
            "description": doc.description,
            "main_document": doc.is_main,
            "url": f"{folder}/{quote(doc.filename)}",
        }
        for doc in docs
    ]
    row: dict[str, JsonValue] = {
        "company": filer.name,
        "ticker": filer.tickers[0] if filer.tickers else None,
        "tickers": list(filer.tickers),
        "cik": filer.cik,
        "form": lead.form,
        "filed": lead.filed,
        "period": lead.period,
        "business_locations": list(lead.locations) or None,
        "business_states": list(lead.states) or None,
        "sic_codes": list(lead.sics) or None,
        "items": list(lead.items),
        "other_filers": [
            {"name": other.name, "cik": other.cik} for other in lead.filers if other != filer
        ],
        "accession_number": lead.accession,
        "matched_documents": documents,
        "filing_url": f"{folder}/{quote(lead.filename)}" if lead.is_main else index,
        "filing_index_url": index,
    }
    if note := _location_note(lead):
        row["location_note"] = note
    return row


def _filing(
    docs: list[Doc], asked_for: Callable[[Filer], bool], provider: str, event: str | None
) -> Filing:
    """One filing, under the company that was asked for. Its attributes are the result row."""
    lead = next((doc for doc in docs if doc.is_main), docs[0])
    filer = next((f for f in lead.filers if asked_for(f)), lead.filers[0])
    row = _row(docs, lead, filer)
    ticker = filer.tickers[0] if filer.tickers else None
    label = f"{filer.name} ({ticker})" if ticker else filer.name
    what = f"{event.replace('_', ' ')}, " if event else ""
    filed = parse_datetime(lead.filed)
    return Filing(
        id=f"{provider}:{lead.accession}",
        provider=provider,
        title=f"{label}: {what}{lead.form} filed {lead.filed}",
        entity_name=filer.name,
        form_type=lead.form,
        filed_at=filed,
        published_at=filed,
        period_end=parse_datetime(lead.period),
        accession_number=lead.accession,
        url=str(row["filing_url"]),
        documents=[
            Link(
                url=str(item["url"]),
                rel="main_document" if item["main_document"] else "exhibit",
            )
            for item in map(as_object, as_list(row["matched_documents"]))
        ],
        identifiers={
            "cik": filer.cik,
            "accession_number": lead.accession,
            **({"ticker": ticker} if ticker else {}),
        },
        labels=[event] if event else [],
        attributes=row,
    )


def _filing_count(number: int) -> str:
    return f"{number:,} filing" + ("" if number == 1 else "s")


_ITEM = re.compile(r"\d{1,2}\.\d{2}")


@dataclass(frozen=True, slots=True)
class Found:
    """What the event filter made of the documents it was given."""

    filings: list[list[Doc]]
    without_items: int
    without_state: int


def _find(docs: list[Doc], code: str, asked_for: Callable[[Filer], bool], state: str) -> Found:
    """Filings that list the item, newest first."""
    if docs and not any(_ITEM.fullmatch(item) for doc in docs for item in doc.items):
        raise UpstreamError("SEC returned no readable 8-K item numbers, so events are unknown")
    grouped: dict[str, dict[str, Doc]] = {}
    for doc in docs:
        if any(asked_for(filer) for filer in doc.filers):
            grouped.setdefault(doc.accession, {})[doc.key] = doc
    found, without_items, without_state = [], 0, 0
    for filing in ([*documents.values()] for documents in grouped.values()):
        items = {item for doc in filing for item in doc.items}
        states = {place for doc in filing for place in doc.states}
        if code not in items:
            readable = items and all(_ITEM.fullmatch(item) for item in items)
            without_items += not readable
        elif state and not states:
            without_state += 1
        elif not state or state in states:
            found.append(filing)
    found.sort(key=lambda filing: filing[0].accession)
    found.sort(key=lambda filing: filing[0].filed, reverse=True)
    return Found(found, without_items, without_state)


class SecFullTextAdapter(SourceAdapter):
    provider_id = "sec-fulltext"
    discovery_hosts = HOSTS

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._settings = settings
        self._http = http
        super().__init__()

    def check_configuration(self) -> None:
        require_contact(self._settings, "SEC filing text search")

    def primitive_capabilities(self) -> set[str]:
        return {"filings.search", "events.search"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="SEC Filing Text Search",
            description=(
                "Search the words inside filings by US public companies since 2001, and list "
                "companies that reported a leadership change, deal, cyber incident or other event."
            ),
            homepage=SEARCH_URL,
            license="U.S. Government public-domain filings",
            attribution="U.S. Securities and Exchange Commission (EDGAR full-text search)",
            capabilities=(
                CapabilityDescriptor(
                    id="filings.search",
                    summary=(
                        "Find public companies that mention a vendor, product, competitor or "
                        "phrase in their annual reports and other SEC filings."
                    ),
                    input_model=FilingSearch,
                ),
                CapabilityDescriptor(
                    id="events.search",
                    summary=(
                        "Find public companies that reported an executive change, such as a "
                        "CFO appointment or departure, or an acquisition, cyber incident, layoffs, "
                        "borrowing or bankruptcy."
                    ),
                    input_model=EventSearch,
                ),
            ),
        )

    async def _page(self, params: dict[str, str | int], start: int) -> Reply:
        response = await self._http.get(
            SEARCH_URL,
            params={**params, "from": start},
            headers={"Accept": "application/json"},
            allowed_hosts=HOSTS,
        )
        ensure_success(response, provider=self.provider_id)
        payload = as_object(response.json())
        shards = payload.get("_shards")
        if payload.get("timed_out") is True or (isinstance(shards, dict) and shards.get("failed")):
            raise UpstreamError("SEC searched only part of its filings. Try again")
        asked = payload.get("query")
        if isinstance(asked, dict) and asked.get("from", start) != start:
            raise UpstreamError("SEC returned a different page from the one requested")
        hits = as_object(_need(payload, "hits"))
        counted = as_object(_need(hits, "total"))
        total = _need(counted, "value")
        if isinstance(total, bool) or not isinstance(total, int):
            raise UpstreamError("SEC returned an unreadable result count")
        rows = as_list(_need(hits, "hits"))
        if len(rows) < min(PAGE_SIZE, total - start):
            raise UpstreamError(
                f"SEC returned {len(rows)} documents where it reported "
                f"{min(PAGE_SIZE, total - start)}. Try again"
            )
        docs = [_doc(row) for row in rows]
        self._check_filters(docs, params)
        capped = _need(counted, "relation") != "eq"
        return Reply(docs, total, capped, response.url, response.status_code)

    @staticmethod
    def _check_filters(docs: list[Doc], params: dict[str, str | int]) -> None:
        """The publisher ignores a parameter it does not accept instead of refusing it."""
        first, last, cik = str(params["startdt"]), str(params["enddt"]), params.get("ciks")
        forms = set(str(params["forms"]).split(",")) if "forms" in params else None
        for doc in docs:
            if not first <= doc.filed <= last:
                raise UpstreamError("SEC ignored the date filter")
            if forms and not forms & {root.upper() for root in doc.roots}:
                raise UpstreamError("SEC ignored the form filter")
            if cik and all(filer.cik != cik for filer in doc.filers):
                raise UpstreamError("SEC ignored the company filter")

    async def _scan(
        self,
        params: dict[str, str | int],
        offset: int,
        limit: int,
        keep: Callable[[Doc], bool],
    ) -> Scan:
        """Read documents in order until the limit, the end or the page budget is reached."""
        scan = Scan()
        seen: set[str] = set()
        start = offset // PAGE_SIZE * PAGE_SIZE
        for _ in range(SEARCH_PAGES):
            reply = await self._page(params, start)
            scan.replies.append(reply)
            for position, doc in enumerate(reply.docs, start):
                if position < offset:
                    continue
                if keep(doc):
                    if doc.accession not in scan.filings and len(scan.filings) == limit:
                        scan.next_offset = position
                        return scan
                    if doc.key not in seen:
                        scan.filings.setdefault(doc.accession, []).append(doc)
                scan.repeated = scan.repeated or doc.key in seen
                seen.add(doc.key)
            start += PAGE_SIZE
            if start >= min(reply.total, MAX_DOCUMENTS):
                return scan
            if len(scan.filings) == limit:
                break
        scan.next_offset = start
        return scan

    async def _window(self, params: dict[str, str | int]) -> list[Reply]:
        """Read every page of a search, up to the page budget."""
        replies = [await self._page(params, 0)]
        end = min(replies[0].total, EVENT_PAGES * PAGE_SIZE)
        starts = range(PAGE_SIZE, end, PAGE_SIZE)
        for at in range(0, len(starts), PAGES_AT_ONCE):
            batch = starts[at : at + PAGES_AT_ONCE]
            replies += await asyncio.gather(*(self._page(params, start) for start in batch))
        return replies

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        self.check_configuration()
        if capability_id == "filings.search" and isinstance(options, FilingSearch):
            return await self._search(options)
        if capability_id == "events.search" and isinstance(options, EventSearch):
            return await self._events(options)
        raise UpstreamError("Expected filings.search or events.search")

    async def _search(self, options: FilingSearch) -> AdapterResult:
        first, last = options.window()
        params: dict[str, str | int] = {
            "q": options.expression(),
            "startdt": first.isoformat(),
            "enddt": last.isoformat(),
        }
        if options.forms:
            params["forms"] = ",".join(dict.fromkeys(form.upper() for form in options.forms))
        cik = options.cik.zfill(10) if options.cik else None
        if cik:
            params["ciks"] = cik
        excluded = options.exclude_cik.zfill(10) if options.exclude_cik else None
        left_out: set[str] = set()

        def keep(doc: Doc) -> bool:
            if excluded and any(filer.cik == excluded for filer in doc.filers):
                left_out.add(doc.accession)
                return False
            return True

        scan = await self._scan(params, options.offset, options.limit, keep)
        capped = scan.replies[-1].capped
        return self._result(
            [
                _filing(docs, lambda filer: filer.cik == cik, self.provider_id, None)
                for docs in scan.filings.values()
            ],
            scan.replies,
            {
                "searched_for": options.expression(),
                "total": scan.total,
                "total_is_minimum": capped,
            },
            self._search_notes(options, scan, len(left_out)),
            (first, last),
            Page(
                total=scan.total,
                next_cursor=str(scan.next_offset) if scan.next_offset is not None else None,
            ),
        )

    @staticmethod
    def _search_notes(options: FilingSearch, scan: Scan, left_out: int) -> list[str]:
        notes = []
        if scan.filings:
            notes.append(
                "Results are in order of relevance, not date. A mention does not prove that the "
                "company is a customer, vendor or partner. Open the document and read the sentence."
            )
        elif scan.next_offset is not None:
            notes.append(
                "No filing to show in the part of the results that was read. Pass next_cursor as "
                "offset to go on."
            )
        elif scan.total:
            notes.append("No filing left to show for this search.")
        else:
            notes.append(
                "No filing matched. Private companies rarely file with the SEC. Text search starts "
                "in 2001."
            )
            if options.forms:
                notes.append("Check that forms uses SEC names, such as 10-K.")
            if options.match == "phrase" and len(_words(options.query.replace('"', " "))) > 1:
                notes.append(
                    "Only the exact phrase was searched. Set match to all_words to find the words "
                    "apart from each other."
                )
        if scan.total:
            notes.append("total counts matching documents, and one filing can have several.")
        if scan.replies[-1].capped or scan.total > MAX_DOCUMENTS:
            notes.append(
                "SEC shows only the first 10,000 documents. Narrow the dates or forms to see the "
                "rest."
            )
        if left_out:
            notes.append(
                f"Left out {_filing_count(left_out)} by the excluded company here. total still "
                "counts their documents."
            )
        if scan.changed:
            notes.append("SEC changed or repeated results between pages, so some may be missing.")
        if scan.filings and (options.offset or scan.next_offset is not None):
            notes.append(
                "A filing can come back on another page when more of its documents match. Match on "
                "accession_number."
            )
        return notes

    async def _number(self, options: EventSearch) -> tuple[Filer | None, str]:
        """The company with this name in the SEC's list of companies that have a ticker."""
        asked = str(options.company)
        wanted = _name_words(asked)
        response = await self._http.get(SEC_TICKERS_URL, allowed_hosts=TICKER_HOSTS)
        ensure_success(response, provider=self.provider_id)
        listed: dict[str, Filer] = {}
        for cik, name, ticker in company_list(as_object(response.json()))[0]:
            known = listed.setdefault(cik, Filer(name, cik, ()))
            listed[cik] = Filer(known.name, cik, (*known.tickers, ticker))
        found = [filer for filer in listed.values() if _is_company(wanted, filer.name)]
        same = [filer for filer in found if sorted(_name_words(filer.name)) == sorted(wanted)]
        if len(found) > 1 and len(same) == 1:
            found = same
        if len(found) == 1:
            return found[0], response.url
        if options.short():
            return None, response.url
        if found:
            names = ", ".join(f"{filer.name} ({int(filer.cik)})" for filer in found[:8])
            more = f" and {len(found) - 8} more" if len(found) > 8 else ""
            raise InvalidOptions(
                f"{len(found)} companies have this name: {names}{more}. Pass the number of the "
                "right one as cik"
            )
        raise ResourceNotFound(
            f"The SEC's list of companies with a ticker has no {asked}. The company may be "
            "private, renamed or no longer listed. Give its cik, or search at most "
            f"{options.most_days()} days at a time by name"
        )

    async def _events(self, options: EventSearch) -> AdapterResult:
        company: Filer | None = None
        looked_up: list[str] = []
        # Someone who gives a few days wants those days, and they can be filtered by name.
        if options.company and not options.cik and not (options.from_date and options.short()):
            company, url = await self._number(options)
            looked_up = [url]
            if company:
                options = options.model_copy(update={"cik": company.cik, "company": None})
        result = await self._read_events(options)
        result.source_urls[:0] = looked_up
        data = as_object(result.data)
        if company:
            data["company_found"] = {
                "name": company.name,
                "cik": company.cik,
                "tickers": list(company.tickers),
            }
        elif looked_up:
            data["note"] = (
                f"{data['note']} The SEC's list of companies with a ticker has no single company "
                "of this name, so only these few days were read. Give cik for a longer range."
            )
        result.data = data
        return result

    async def _read_events(self, options: EventSearch) -> AdapterResult:
        code, title, _ = EVENTS[options.event]
        first, last = options.window()
        params: dict[str, str | int] = {
            "q": " OR ".join(f'"{title}"' for title in ROLES[options.role]) if options.role else "",
            "forms": "8-K",
            "startdt": first.isoformat(),
            "enddt": last.isoformat(),
        }
        if options.cik:
            params["ciks"] = options.cik.zfill(10)
        wanted = _name_words(options.company or "")

        def asked_for(filer: Filer) -> bool:
            return _is_company(wanted, filer.name) and filer.cik == params.get("ciks", filer.cik)

        replies = await self._window(params)
        docs = [doc for reply in replies for doc in reply.docs]
        found = _find(docs, code, asked_for, (options.state or "").upper())
        # A count that moved, or that differs from the documents read, means that some were missed.
        read = len({doc.key for doc in docs})
        everything = {reply.total for reply in replies} == {read} and not replies[-1].capped
        complete = everything and not found.without_items
        matched = len(found.filings)
        end = options.offset + options.limit
        shown = found.filings[options.offset : end]
        total = matched if complete else None
        return self._result(
            [_filing(docs, asked_for, self.provider_id, options.event) for docs in shown],
            replies,
            {
                "event": options.event,
                "role": options.role,
                "item": code,
                "item_title": title,
                "total": total,
                "complete": complete,
                "documents_read": read,
                "documents_in_window": replies[-1].total,
            },
            [
                self._reach_note(options, (first, last), replies[-1], read, everything),
                *self._event_notes(options, found, shown),
            ],
            (first, last),
            Page(total=total, next_cursor=str(end) if end < matched else None),
        )

    @staticmethod
    def _reach_note(
        options: EventSearch, window: tuple[date, date], reply: Reply, read: int, everything: bool
    ) -> str:
        whose = " by this company" if options.cik else ""
        scope = f"8-K filings{whose} from {window[0]} to {window[1]}."
        if everything:
            return f"Read all {read:,} documents in {scope}"
        reach = f"{reply.total:,}{' or more' if reply.capped else ''}"
        note = (
            f"Read {read:,} of {reach} documents in {scope} This list is not complete. Newer "
            "filings may be among those missing."
        )
        if reply.total > EVENT_PAGES * PAGE_SIZE:
            return f"{note} Use fewer days{'' if options.cik else ', or cik for one company'}."
        return f"{note} SEC changed or repeated results between pages. Try again."

    @staticmethod
    def _event_notes(options: EventSearch, found: Found, shown: list[list[Doc]]) -> list[str]:
        caution = EVENTS[options.event][2]
        notes = []
        if shown:
            notes.append(f"{caution} Open the filing to see what happened.")
            if options.role:
                notes.append(
                    f"The text names {' or '.join(ROLES[options.role])}. The person who joined or "
                    "left may hold another role, such as a director. A security chief is often no "
                    "executive officer by SEC rules, and then no 8-K is filed."
                )
            if any(doc.form.endswith("/A") for docs in shown for doc in docs):
                notes.append(
                    "Forms ending in /A amend an earlier report, so the event may not be recent. "
                    "period is the date of the earliest event reported."
                )
            if any(len(doc.filers) > 1 for docs in shown for doc in docs):
                notes.append("Some filings cover several companies. See other_filers.")
        elif found.filings:
            notes.append(f"offset is past the end of {_filing_count(len(found.filings))}.")
        else:
            notes.append(
                f"No matching filing in the documents read. {caution} Foreign companies mostly "
                "report events on Form 6-K, which is not covered."
            )
            if not options.from_date:
                notes.append("Set from_date to look further back.")
            if options.company:
                notes.append("SEC may write the company name another way. Use cik to be sure.")
            if options.state:
                notes.append(f"Check that {options.state.upper()} is the SEC code for that place.")
        if found.without_items:
            notes.append(
                f"SEC lists no readable item number for {_filing_count(found.without_items)}, so "
                "this list may be missing some."
            )
        if found.without_state:
            notes.append(
                f"Left out {_filing_count(found.without_state)} of this event with no business "
                "state listed."
            )
        return notes

    @staticmethod
    def _result(
        filings: list[Filing],
        replies: list[Reply],
        extra: dict[str, JsonValue],
        notes: list[str],
        window: tuple[date, date],
        page: Page,
    ) -> AdapterResult:
        if filings:
            notes.append(_LINK_NOTE)
        return AdapterResult(
            data={
                "filings": [filing.attributes for filing in filings],
                "count": len(filings),
                **extra,
                "from_date": window[0].isoformat(),
                "to_date": window[1].isoformat(),
                "note": " ".join(notes),
            },
            primitives=list[Primitive](filings),
            source_urls=[reply.url for reply in replies],
            upstream_status=replies[-1].status,
            page=page,
            cache_ttl_seconds=CACHE_SECONDS,
        )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [SecFullTextAdapter(settings, http)]
