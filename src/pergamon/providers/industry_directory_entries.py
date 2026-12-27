"""The data model for industry directories, and how a question finds the right ones.

Every directory is one entry in ``data/industry_directories/*.json``. An entry says where the list
is, which column holds which fact and which rows are current companies. The readers in
``industry_directory_readers.py`` do the rest, so a new directory needs no code.

``data/industry_directory_catalog.json`` holds directories that are known but not read here.
``data/industry_directories/elsewhere.json`` holds lists that other providers already serve.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, timedelta
from functools import cached_property, lru_cache
from importlib import resources
from itertools import permutations
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    JsonValue,
    TypeAdapter,
    model_validator,
)

from pergamon.associations import _STATE_NAMES, state_code_for_name
from pergamon.errors import InvalidOptions
from pergamon.providers import industry_directory_points as points
from pergamon.providers.census_business import (
    _LOOSE_WORDS,
    _last_words,
    _listed,
    _shared,
    _words,
)
from pergamon.providers.sba_loans import _other_codes
from pergamon.providers.table_query import Filter
from pergamon.providers.tax_preparers import _zip_state

Kind = Literal[
    "license_register",
    "government",
    "association",
    "certification",
    "dealer_locator",
    "partner_directory",
    "marketplace",
    "ranking",
    "trade_publication",
    "exhibitor_list",
    "other",
]
ReaderName = Literal[
    "socrata",
    "ckan",
    "opendatasoft",
    "data_fair",
    "dkan",
    "arcgis",
    "table_file",
    "html_cards",
    "json_list",
    "schema_org",
    "wild_apricot",
]
WEB_READERS = frozenset({"html_cards", "json_list", "schema_org", "wild_apricot"})
# Tables where one company can only be read by asking the publisher for its key columns.
TABLE_READERS = frozenset(
    {"socrata", "ckan", "opendatasoft", "data_fair", "dkan", "arcgis", "table_file"}
)
SQL_READERS = frozenset({"socrata", "ckan"})
# A source that every entry with repeats has: how many rows of the file are about one company.
ROWS_OF_COMPANY = "@rows"
# A source of a web page: the last heading before a company, such as @above:h2 for its state.
ABOVE = "@above:"

_PLAIN_FIELDS = (
    "website",
    "phone",
    "email",
    "address.street",
    "address.city",
    "address.region",
    "address.postal_code",
    "address.country",
    "county",
    "services",
    "license.number",
    "license.type",
    "license.status",
    "license.issued",
    "license.expires",
    "parent",
    "manager",
    "source_url",
)
_NAMED_FIELD = re.compile(r"(size|facts)\.[a-z][a-z0-9_]*")
# What a caller can ask for, and the listing field that holds it.
_FACTS = {
    "name": "name",
    "trade_name": "trade_name",
    "website": "website",
    "phone": "phone",
    "email": "email",
    "street": "address.street",
    "city": "address.city",
    "region": "address.region",
    "postal_code": "address.postal_code",
    "country": "address.country",
    "county": "county",
    "services": "services",
    "license": "license.",
    "parent": "parent",
    "manager": "manager",
}
_SAME_FACT = {
    "address": "street",
    "domain": "website",
    "licence": "license",
    "manager_company": "manager",
    "owner_company": "parent",
    "parent_company": "parent",
    "state": "region",
    "telephone": "phone",
    "url": "website",
    "zip": "postal_code",
    "zip_code": "postal_code",
}
# Facts worth naming when a directory does not have them.
_WANTED = ("phone", "website", "email", "street", "license", "size")

_ID = r"^[a-z0-9]+(-[a-z0-9]+)*$"
_HTTPS = r"^https://[^\s]+$"
_NAICS = re.compile(r"\d{2,6}")
_PLACEHOLDER = re.compile(r"\{([a-z_]+)\}")
_IS_NO_PARAMETER = re.compile(r"^each\.|[\s:>@.#=\[]")


class Strict(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


# ------------------------------------------------------------------------ one directory we read


def _as_column(value: object) -> object:
    if isinstance(value, str):
        return _plain_column(value)
    if isinstance(value, list):
        return {"source": value}
    return value


class Column(Strict):
    """Where one fact comes from. Text alone means one source column. A list joins several.

    The source is a column ID for a table, a path such as ``title.raw`` or ``tags.*.name`` for JSON,
    and a CSS selector such as ``h3 a@href`` for a web page.
    """

    source: tuple[str, ...] = Field(min_length=1, max_length=5)
    sep: str = Field(default=" ", max_length=5)
    first: bool = Field(default=False, description="Take the first filled source. Do not join.")
    case: Literal["title", "upper", "lower"] | None = None
    values: dict[str, str] = Field(default_factory=dict, description="Publisher code to words.")
    date: str | None = Field(default=None, description="Date format, such as %m/%d/%Y.")
    pattern: str | None = Field(default=None, description="Keep group 1 of this expression.")
    blank: tuple[str, ...] = Field(default=(), description="Values that mean nothing is there.")
    pad: int | None = Field(
        default=None, ge=2, le=14, description="Digits of a number that lost its first zeros."
    )
    split: str | None = Field(
        default=None,
        min_length=1,
        max_length=3,
        description="Sign between several values in one cell. Each one is cleaned on its own.",
    )
    html: bool = Field(default=False, description="The cells of this table hold HTML.")
    template: str | None = Field(
        default=None,
        pattern=r"^[^{}]*\{\}[^{}]*$",
        description="Text around the value, such as https://www.example.org/member/{}.",
    )

    @model_validator(mode="after")
    def check(self) -> Column:
        if self.pattern is not None and re.compile(self.pattern).groups != 1:
            raise ValueError("pattern needs exactly one group")
        return self

    @property
    def plain(self) -> bool:
        """The publisher's own value, unchanged, so a filter on it can go to the publisher."""
        changed = self.pattern or self.values or self.date or self.pad or self.html or self.template
        return len(self.source) == 1 and not (changed or self.split)

    @property
    def cut(self) -> bool:
        """The value is a piece of one source, so the source holds its text."""
        changed = self.values or self.date or self.pad or self.html or self.template or self.split
        return len(self.source) == 1 and self.pattern is not None and not changed


ColumnField = Annotated[Column, BeforeValidator(_as_column)]


@lru_cache(maxsize=8192)
def _plain_column(name: str) -> Column:
    """Most columns are one name that many lists share, so one object serves them all."""
    return Column(source=(name,))


class Industry(Strict):
    """Everyday words for one trade, and which rows of the register belong to it."""

    words: tuple[str, ...] = Field(min_length=1, max_length=40)
    where: dict[str, str | tuple[str, ...]] = Field(
        default_factory=dict,
        description=(
            "Column to value or values. A value may start or end with * to match part of the text. "
            "* CO$ fits a text that ends with a blank and CO. "
            "Leave empty when the whole list is this trade."
        ),
    )
    mixed: bool = Field(
        default=False,
        description=(
            "true when the publisher keeps different trades in one group, such as banks and salons "
            "under Services. An answer then names them all and says to check"
        ),
    )

    @model_validator(mode="after")
    def check(self) -> Industry:
        _check_patterns(self.where)
        if self.mixed and len(self.words) < 2:
            raise ValueError("A mixed group needs the words of two trades or more")
        return self

    @cached_property
    def phrases(self) -> tuple[Phrase, ...]:
        return tuple(map(_phrase, self.words))

    @cached_property
    def topics(self) -> frozenset[str]:
        """Every word that says what one of these trades does."""
        return frozenset(word for phrase in self.phrases for word in phrase.topic)

    @property
    def label(self) -> str:
        """What a row is called. In a mixed group nobody knows which of the trades it is."""
        return " or ".join(self.words[:4]) if self.mixed else self.words[0]


def _check_patterns(where: Mapping[str, str | tuple[str, ...]]) -> None:
    for column, given in where.items():
        values = (given,) if isinstance(given, str) else given
        if not values or any(not 1 <= len(value.strip("* ")) <= 300 for value in values):
            raise ValueError(f"{column} needs values of 1 to 300 letters")


class PlaceColumns(Strict):
    """Columns to filter by. Each defaults to the plain column of the same address field."""

    city: str | None = None
    region: str | None = None
    postal_code: str | None = None
    county: str | None = None
    country: str | None = None


class SiteFilter(Strict):
    """A filter of the site itself, sent as a query parameter."""

    param: str
    style: Literal["as_typed", "code", "name", "slug", "lower"] = "as_typed"
    loose: bool = Field(
        default=False, description="The site also matches other text, so names are checked here."
    )


def _as_filter(value: object) -> object:
    return {"param": value} if isinstance(value, str) else value


def _as_values(value: object) -> object:
    if value == "A-Z":
        return {letter: letter for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"}
    return {str(v): str(v) for v in value} if isinstance(value, list) else value


class Pages(Strict):
    """How to walk the pages of a site."""

    rows: str = Field(
        default="",
        description=(
            "CSS selector of one company card, or the path to the list in a JSON reply. "
            "Empty means the reply is the list."
        ),
    )
    frame: str | None = Field(
        default=None,
        description=(
            "CSS selector of the element that holds the list. It must be on the page even when no "
            "company fits. Without it the page counts as a changed layout or a block page."
        ),
    )
    flat: bool = Field(
        default=False,
        description=(
            "html_cards only. The page has no box around a company. rows is then the element a "
            "company starts with, such as h3, and the card goes on up to the next one."
        ),
    )
    next: Literal["none", "page", "offset", "link"] = "none"
    param: str = Field(default="page", description="Query parameter for the page or offset.")
    first: int = Field(default=1, ge=0)
    size: int | None = Field(default=None, ge=1, le=1000, description="Companies on a full page.")
    size_param: str | None = None
    more: str | None = Field(
        default=None, description="CSS selector or JSON path of the next page link."
    )
    last: str | None = Field(
        default=None,
        description="CSS selector of the last page link. The checker counts the list with it.",
    )
    total: str | None = Field(
        default=None,
        description=(
            "CSS selector, JSON path or header:NAME that holds the count. text: and an expression "
            "with one group finds it anywhere in the reply."
        ),
    )
    send: Literal["query", "form", "json"] = Field(
        default="query",
        description=(
            "form: the site takes its parameters as a posted form. json: as a posted JSON object."
        ),
    )
    page_form: str | None = Field(
        default=None,
        description=(
            "Only with send form. CSS selector of a form on the page at base. Its hidden fields "
            "are read first and posted together with the parameters."
        ),
    )
    body: dict[str, JsonValue] = Field(
        default_factory=dict,
        description=(
            "Only with send json. The object that is posted, with lists and numbers as the site "
            "wants them. Parameters are put into it at the top."
        ),
    )
    script: str | None = Field(
        default=None,
        description="json_list only. CSS selector of the script in the page that holds the JSON.",
    )
    row_divider: str | None = Field(
        default=None,
        description=(
            "json_list only. Each row is one text, and this stands between its cells. The position "
            "of a cell is its column name, such as 0 or 1."
        ),
    )
    script_after: str | None = Field(
        default=None,
        description=(
            "json_list only. Expression for the text right before the JSON in the page, such as "
            "MARKERS\\s*=\\s*. Whatever follows the JSON is left alone. The JSON may stand in "
            "quotes or in base64, or in the pushed texts of a Next.js page."
        ),
    )
    html_in: str | None = Field(
        default=None,
        description=(
            "html_cards only. The reply is JSON, and this is the path to the text with the cards. "
            "total is then a path in the JSON too, and frame is not needed."
        ),
    )
    params: dict[str, str] = Field(default_factory=dict, description="Always sent.")
    each: dict[str, Annotated[dict[str, str], BeforeValidator(_as_values)]] = Field(
        default_factory=dict,
        description=(
            "Lists that must be read one at a time, such as letter, category or region. "
            "Use A-Z, a list, or our code to the site's value. Fills {name} in base and in params, "
            "or else is sent as the parameter name."
        ),
    )
    filters: dict[
        Literal["city", "region", "postal_code", "country", "query"],
        Annotated[SiteFilter, BeforeValidator(_as_filter)],
    ] = Field(default_factory=dict)
    trades_on_row: bool = Field(
        default=False,
        description=(
            "where of a trade names sources of the row, because the site has no filter for it. "
            "The rows are checked here."
        ),
    )
    max_per_call: int = Field(default=5, ge=1, le=10)
    sitemap: str | None = Field(default=None, pattern=_HTTPS)
    company_page: str | None = Field(
        default=None, description="Expression that a company address in the sitemap matches."
    )
    types: tuple[str, ...] = Field(default=("LocalBusiness", "Organization"))


class Item(Strict):
    """The page of one company. {key} stands for the publisher's own key.

    Columns are read from that page. Leave them out when it holds the same fields as the list.
    """

    url: str = Field(pattern=_HTTPS)
    columns: dict[str, ColumnField] = Field(default_factory=dict)
    html: bool = Field(
        default=False,
        description=(
            "For a json_list whose page of one company is a web page. The columns are then CSS "
            "selectors, as in html_cards."
        ),
    )

    @model_validator(mode="after")
    def check(self) -> Item:
        if self.html and not self.columns:
            raise ValueError("html needs columns with CSS selectors")
        return self


class NewestFile(Strict):
    """How to find a file whose address changes with every edition. ``base`` is then the page."""

    link: str = Field(description="Expression that the address of the file matches.")
    date: str | None = Field(
        default=None,
        description=(
            "Date format of group 1 of link, such as %Y%m%d. The latest one is read. Leave it out "
            "when the first link that matches is the newest."
        ),
    )
    text: str | None = Field(
        default=None,
        description=(
            "Expression that the words of the link match, such as ^Pumpers$. For addresses that "
            "are only a number."
        ),
    )
    count: int = Field(
        default=1,
        ge=1,
        le=24,
        description="Read this many of the latest files, when each holds only its own month.",
    )

    @model_validator(mode="after")
    def check(self) -> NewestFile:
        if re.compile(self.link).groups != int(self.date is not None):
            raise ValueError("link needs one group for the date, and none without a date")
        if self.count > 1 and self.date is None:
            raise ValueError("count needs a date in link")
        re.compile(self.text or "")
        return self


class FileRequest(Strict):
    """A file that the site makes when it is asked for. ``base`` is the address of that form.

    The reply is the file itself, JSON that names the file (``path``), or a page with the number of
    the file (``page_form``, ``find`` and ``then``).
    """

    form: dict[str, str | tuple[str, ...]] = Field(
        description="The form that is sent. A list sends one name several times."
    )
    path: str | None = Field(
        default=None, min_length=1, description="Path to the address of the file in a JSON reply."
    )
    page_form: str | None = Field(
        default=None,
        description=(
            "CSS selector of the form on the page at base. It is read first and sent back with its "
            "own values, and form fills in the rest."
        ),
    )
    find: str | None = Field(
        default=None, description="Expression with one group that finds the file in the reply page."
    )
    then: str | None = Field(
        default=None,
        pattern=r"^https://[^{}\s]*\{\}[^{}\s]*$",
        description="Address of the file. {} stands for what find found.",
    )

    @property
    def sends_the_file(self) -> bool:
        """The reply to the form is the file itself."""
        return self.path is None and self.page_form is None

    @model_validator(mode="after")
    def check(self) -> FileRequest:
        by_page = (self.page_form, self.find, self.then)
        if (self.path and any(by_page)) or (any(by_page) and None in by_page):
            raise ValueError("Give path, or page_form with find and then, or none of them")
        if self.find and re.compile(self.find).groups != 1:
            raise ValueError("find needs exactly one group")
        return self


_ON_PAGES = (
    "Expression for a line that every page of this list has, such as the name of its section. "
    "Other pages of the file are not read."
)


class PdfTable(Strict):
    """A table that is published as a PDF."""

    on_pages: str | None = Field(default=None, description=_ON_PAGES)

    columns: dict[str, float | None] = Field(
        description=(
            "Every name that is printed above the table, from left to right. The number is the "
            "left edge of the column in points. Leave all numbers out and the reader finds the "
            "edges. Write #2 after a name that is there twice."
        )
    )
    titled: bool = Field(default=True, description="False when no page prints the names.")
    starts: str | None = Field(
        default=None,
        description="Column with one line in every row. It tells where a row is. Default: first.",
    )
    starts_with: str | None = Field(
        default=None, description="Expression that this column matches, such as ^\\d+$."
    )
    wrap: Literal["below", "around", "above"] | None = Field(
        default=None,
        description=(
            "Where the other lines of a cell stand, seen from the line of the starts column. "
            "Leave it out when every row has one line or drawn lines part the rows."
        ),
    )
    skip: tuple[str, ...] = Field(
        default=(), description="Expressions for lines that are no rows, such as a footer."
    )
    beside: bool = Field(
        default=False,
        description=(
            "true: the table is wider than the paper, and the second half of the pages holds the "
            "right-hand columns of the first half. Left edges there count from 2000."
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def names_only(cls, value: Any) -> Any:
        if isinstance(value, dict) and isinstance(names := value.get("columns"), list):
            if len(set(names)) != len(names):
                raise ValueError("Write #2 after a name that is there twice")
            return {**value, "columns": dict.fromkeys(names)}
        return value

    @model_validator(mode="after")
    def check(self) -> PdfTable:
        edges = [edge for edge in self.columns.values() if edge is not None]
        if edges and (len(edges) != len(self.columns) or edges != sorted(set(edges))):
            raise ValueError("Give the left edge of every column, rising, or of none")
        if not self.titled and not edges:
            raise ValueError("A table without printed names needs the left edges")
        if self.starts is not None and self.starts not in self.columns:
            raise ValueError("starts must be one of the columns")
        for text in (*self.skip, self.starts_with or "", self.on_pages or ""):
            re.compile(text)
        return self


class PdfHeading(Strict):
    """A line above a group of cards, such as the county of all companies below it."""

    lefts: tuple[float, ...] = Field(
        min_length=1,
        max_length=6,
        description="Where the heading starts in each column of cards, in points.",
    )
    fits: str = Field(min_length=1, description="Expression that the whole heading matches.")


class TextRows(Strict):
    """A list that is running text. One expression finds each company. Its groups are columns."""

    row: str = Field(
        description=(
            "Expression with named groups, such as (?P<name>.+)\\nLicense: (?P<number>\\d+). Each "
            "group is a column. ^ and $ fit the start and end of a line. Spaces are single and "
            "blank lines are gone."
        )
    )
    mark: str = Field(
        description=(
            "Expression that stands once in the text of every company, such as License:. When it "
            "fits more often than row, companies would be lost, so the list fails."
        )
    )

    @model_validator(mode="after")
    def check(self) -> TextRows:
        if "name" not in re.compile(self.row).groupindex:
            raise ValueError("row needs named groups, one of them for the name")
        re.compile(self.mark)
        return self


class PdfCards(Strict):
    """A list in a PDF that prints each company as a block of lines, often two blocks abreast."""

    on_pages: str | None = Field(default=None, description=_ON_PAGES)
    gap: float = Field(
        default=1.8,
        ge=1,
        le=20,
        description=(
            "A card ends where the space to the next line is larger than this many letter sizes. "
            "Give more when a card has a wide space inside."
        ),
    )
    after_gap: bool = Field(
        default=False,
        description=(
            "true: a card starts only after a space larger than gap, or at the top of a column. "
            "For cards whose first line is a bare name."
        ),
    )
    headings: dict[str, PdfHeading] = Field(
        default_factory=dict,
        max_length=3,
        description=(
            "Name to a heading above the cards. It counts for all cards after it, down the column, "
            "then in the next column and on the next page. The names are source columns too."
        ),
    )

    cards: tuple[float, ...] = Field(
        min_length=1,
        max_length=6,
        description="The left edge of each column of cards in points, from left to right.",
    )
    starts_with: str = Field(
        min_length=1, description="Expression for the first line of every card, such as Type:."
    )
    fields: dict[str, str] = Field(
        min_length=1,
        description=(
            "Name to an expression with one group. It reads the lines of a card, with a bar "
            "between them. The names are the source columns."
        ),
    )

    @model_validator(mode="after")
    def check(self) -> PdfCards:
        if list(self.cards) != sorted(set(self.cards)):
            raise ValueError("Give the left edges from left to right")
        re.compile(self.starts_with)
        re.compile(self.on_pages or "")
        for name, heading in self.headings.items():
            if name in self.fields or len(heading.lefts) != len(self.cards):
                raise ValueError(f"{name} needs its own name and one left edge for each of cards")
            re.compile(heading.fits)
        for name, text in self.fields.items():
            if re.compile(text).groups != 1:
                raise ValueError(f"The expression of {name} needs exactly one group")
        return self


# Frozen, so every entry without its own can hold the same object.
_NO_PAGES = Pages()
_NO_PLACE_COLUMNS = PlaceColumns()

# Common software behind many directories. An entry names a preset and gives only what differs.
PRESETS: dict[str, dict[str, Any]] = {
    # WordPress GeoDirectory. Proved on the member lists of two sites.
    "geodirectory": {
        "reader": "json_list",
        "key_column": "id",
        "name_column": "title.raw",
        "columns": {
            "address.street": "street",
            "address.city": "city",
            "address.region": "region",
            "address.postal_code": "zip",
            "address.country": "country",
            "website": "website",
            "email": "email",
            "services": {"source": ["post_category.*.name"], "blank": ["Uncategorized"]},
            "source_url": "link",
        },
        "pages": {
            "next": "page",
            "size": 100,
            "size_param": "per_page",
            "total": "header:x-wp-total",
            "params": {
                "_fields": "id,title,link,street,city,region,zip,country,website,email,"
                "post_category"
            },
            "filters": {
                "city": "city",
                "region": {"param": "region", "style": "name"},
                "country": {"param": "country", "style": "name"},
                "query": {"param": "search", "loose": True},
            },
        },
    },
    # Wild Apricot member directories. base is the directory page. Proved on one site.
    "wild_apricot": {
        "reader": "wild_apricot",
        "key_column": "id",
        "name_column": "type.9",
        "columns": {"website": "type.2", "phone": "type.23", "email": "type.5"},
        "pages": {"trades_on_row": True},
    },
    # Member directories of Novi AMS. base ends with /members/directory-customer-list, and
    # directoryID in params is a number in the source of the directory page. Seen on two sites.
    "novi_ams": {
        "reader": "html_cards",
        "key_column": {"source": [".on-hover a.btn@href"], "pattern": r"/([^/?]+)/?(?:\?.*)?$"},
        "name_column": ".name",
        "columns": {
            "phone": ".phone",
            "website": ".social-icons a:has(.novicon-networking)@href",
            "address.street": {
                "source": [".address@lines"],
                "pattern": r"^(\d[^|]*|P\.? ?O[^|]*) \|",
            },
            "address.city": {"source": [".address@lines"], "pattern": r"([^|,]+), [A-Z]{2} "},
            "address.region": {"source": [".address@lines"], "pattern": r", ([A-Z]{2}) "},
            "address.postal_code": {
                "source": [".address@lines"],
                "pattern": r", [A-Z]{2} (\d{5}(?:-\d{4})?|[A-Z]\d[A-Z] ?\d[A-Z]\d)",
            },
            "source_url": ".on-hover a.btn@href",
        },
        "pages": {
            "html_in": "Html",
            "total": "TotalCount",
            "rows": ".member",
            "send": "form",
            "next": "page",
            "param": "pageNumber",
            "size": 12,
            "max_per_call": 10,
        },
    },
}


def _merged(preset: Mapping[str, Any], given: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(preset)
    for key, value in given.items():
        held = out.get(key)
        both = isinstance(held, dict) and isinstance(value, dict)
        out[key] = _merged(held, value) if both else value  # type: ignore[arg-type]
    return out


def _as_tuple(value: object) -> object:
    return [value] if isinstance(value, (str, dict)) else value


Countries = Annotated[
    tuple[Annotated[str, Field(pattern=r"^([A-Z]{2}|WORLD)$")], ...],
    Field(min_length=1),
    BeforeValidator(_as_tuple),
]


class Directory(Strict):
    """One directory that Pergamon reads."""

    id: str = Field(pattern=_ID, max_length=80)
    name: str = Field(min_length=3, max_length=160)
    publisher: str = Field(min_length=2, max_length=160)
    homepage: str = Field(pattern=_HTTPS)
    kind: Kind
    country: Countries
    regions: tuple[str, ...] = Field(
        default=(), description="State or province codes. Empty means the whole country."
    )
    industries: dict[Annotated[str, Field(pattern=r"^\d{2,6}$")], Industry] = Field(min_length=1)
    preset: Literal["geodirectory", "wild_apricot", "novi_ams"] | None = None
    reader: ReaderName
    base: str = Field(pattern=_HTTPS)
    dataset: str | None = Field(default=None, max_length=150)
    sql: bool = Field(default=True, description="False when a CKAN portal closed its SQL address.")
    delimiter: str = Field(default=",", min_length=1, max_length=1)
    encoding: Literal["utf-8-sig", "cp1252", "utf-16"] = "utf-8-sig"
    quotes: bool = Field(
        default=True,
        description=(
            "table_file only. False when a quote sign is a plain letter, as in many files with "
            "tabs. Else a name with one sign swallows the rows after it."
        ),
    )
    max_megabytes: int = Field(default=30, ge=1, le=120)
    file_host: str | None = Field(
        default=None,
        pattern=r"^[a-z0-9.-]+\.[a-z]+$",
        description="table_file only. A second host that the file address moves to.",
    )
    more_files: tuple[Annotated[str, Field(pattern=_HTTPS)], ...] = Field(
        default=(),
        max_length=20,
        description="table_file only. More files on the same host with the same columns.",
    )
    header: tuple[str, ...] = Field(
        default=(),
        description="table_file only. Names for the columns of a file without a line of names.",
    )
    state_file: str | None = Field(
        default=None,
        description=(
            "table_file only. Address of the part of the file for one state, with {region} where "
            "its two letters go. It is read when the question names a state, which is faster."
        ),
    )
    text_rows: TextRows | None = Field(
        default=None,
        description="table_file only. For a text file or a web page that is running text.",
    )
    every_sheet: bool = Field(
        default=False,
        description="table_file only. Read all sheets of an Excel file, not only the first.",
    )
    sheet: str | None = Field(
        default=None,
        min_length=1,
        max_length=60,
        description="table_file only. The name of the one sheet to read, when it is not the first.",
    )
    in_zip: str | None = Field(
        default=None,
        description=(
            "table_file only. Expression for the name of the one file to read, when a ZIP file "
            "holds several tables, such as outlet.*\\.csv$."
        ),
    )
    newest_file: NewestFile | None = Field(
        default=None,
        description=(
            "table_file only. base is the page that links to the file, and this finds the link."
        ),
    )
    file_request: FileRequest | None = Field(
        default=None,
        description=(
            "table_file only. The site makes the file on request. form is posted to base, and the "
            "reply says where the file is."
        ),
    )
    box_files: str | None = Field(
        default=None,
        description=(
            "table_file only. base is the page of a public Box folder, and this expression matches "
            "the names of the files to read. All that match are read. They need the same columns."
        ),
    )
    pdf: PdfTable | PdfCards | None = Field(
        default=None,
        description=(
            "table_file only. The file is a PDF with a table or with cards. In a table NAME@lines "
            "is a source that puts a bar between the lines of a cell."
        ),
    )
    key_column: Annotated[tuple[ColumnField, ...], BeforeValidator(_as_tuple)] = Field(
        min_length=1, max_length=4
    )
    name_column: ColumnField
    trade_name_column: ColumnField | None = None
    columns: dict[str, ColumnField] = Field(default_factory=dict)
    active: tuple[Filter, ...] = Field(
        default=(),
        description=(
            "A current row passes all of these. A date moves by itself: {today-365} is a day such "
            "as 2025-12-31, {year-1} a year and {yy-1} its last two digits. Write "
            "{year-1:number} to send a number. active_words and not_words take them too."
        ),
    )
    active_words: dict[str, str | tuple[str, ...]] = Field(
        default_factory=dict,
        description="Column to values, written as in where. A current row fits every column.",
    )
    not_words: dict[str, str | tuple[str, ...]] = Field(
        default_factory=dict,
        description="Column to values, written as in where. A row that fits one is left out.",
    )
    active_until: ColumnField | None = Field(
        default=None, description="Column with the last valid day. Earlier rows are not current."
    )
    active_from: ColumnField | None = Field(
        default=None, description="Column with the first valid day. Later rows are not current yet."
    )
    newest: str | None = Field(
        default=None,
        description="Column such as export_date or school_year. Only its newest value is current.",
    )
    repeats: bool = Field(
        default=False,
        description=(
            "The table has several rows for one company. Then companies are counted. In a "
            "table_file the rows of a company become one, and @rows is a source with their number."
        ),
    )
    only_trades: bool = Field(
        default=False,
        description=(
            "Rows outside every trade are never shown. A site that lists companies only for a "
            "chosen trade is read trade by trade."
        ),
    )
    companies_only: tuple[Filter, ...] = Field(
        default=(), description="A company row passes all of these. Other rows are people."
    )
    company_words: dict[str, str | tuple[str, ...]] = Field(
        default_factory=dict,
        description=(
            "Column to values, written as in where. A company row fits at least one of them."
        ),
    )
    person_if_same: tuple[str, str] | None = Field(
        default=None, description="Two columns. A row with the same text in both is a person."
    )
    not_searchable: tuple[str, ...] = Field(
        default=(), description="Columns that the publisher cannot filter. They are checked here."
    )
    cities: tuple[str, ...] = Field(
        default=(), description="Cities that the list covers when it has no column that says so."
    )
    area: tuple[Annotated[str, Field(min_length=2, max_length=60)], ...] = Field(
        default=(),
        max_length=40,
        description=(
            "Towns or counties that the list is about, such as Tucson or San Diego County. It is "
            "then not read for a town far away. Leave it out when firms from the whole state are "
            "on the list. cities says it already."
        ),
    )
    mostly: tuple[Annotated[str, Field(pattern=r"^[A-Z]{2,3}$")], ...] = Field(
        default=(),
        description=(
            "States that nearly all firms of the list are in, when a few are from elsewhere, so "
            "that regions would be wrong. For another state it is read only when no other list "
            "fits."
        ),
    )
    all_in: Literal["city", "region", "country", "county"] | None = Field(
        default=None,
        description=(
            "Every address on the list is in its one city, state or country, as with licensed "
            "nursing homes. Rows without a state or country then get it. county: only the rows "
            "with a county are in the state. Leave it out when a firm from elsewhere can be there."
        ),
    )
    place_columns: PlaceColumns = Field(default_factory=lambda: _NO_PLACE_COLUMNS)
    pages: Pages = Field(default_factory=lambda: _NO_PAGES)
    item: Item | None = None
    always: tuple[str, ...] = Field(default=("name",), min_length=1)
    counted: int | None = Field(default=None, ge=1)
    counted_on: date | None = None
    license: str | None = Field(
        default=None, max_length=200, description="License text of an open table, for credit."
    )
    bought: bool = Field(
        default=False,
        description=(
            "true when the publisher bought or copied the rows from a data company. Trades, staff "
            "and sales are then guesses, so official registers are read first and answers say it."
        ),
    )
    limits: str = Field(min_length=10, max_length=600)

    @model_validator(mode="before")
    @classmethod
    def fill_preset(cls, value: Any) -> Any:
        if isinstance(value, dict) and value.get("preset") in PRESETS:
            whole = _merged(PRESETS[value["preset"]], value)
            if value["preset"] == "geodirectory":
                return {"item": {"url": f"{value.get('base')}/{{key}}"}, **whole}
            return whole
        return value

    @model_validator(mode="after")
    def check(self) -> Directory:
        on_page = {*self.item.columns} - {"name", "trade_name"} if self.item else set()
        for field in (*self.columns, *on_page):
            if field not in _PLAIN_FIELDS and not _NAMED_FIELD.fullmatch(field):
                raise ValueError(
                    f"{field!r} is not a listing field. Use one of {', '.join(_PLAIN_FIELDS)}, "
                    "size.NAME or facts.NAME"
                )
        if self.all_in:
            self._check_all_in(self.all_in)
        for fact in self.always:
            if not self.holds(fact):
                raise ValueError(f"always names {fact!r}, but no column gives it")
        _check_patterns(self.company_words)
        _check_patterns(moving_words(self.active_words, date.today()))
        self.current(date.today())
        _check_patterns(moving_words(self.not_words, date.today()))
        if self.not_words and self.reader == "data_fair":
            raise ValueError("data_fair cannot leave out rows by not_words")
        by_sql = self.reader in SQL_READERS and self.sql
        if self.newest and not (by_sql or self.reader in {"arcgis", "data_fair"}):
            raise ValueError("newest needs socrata, ckan with SQL, arcgis or data_fair")
        layer = self.reader == "arcgis" and len(self.key_column) == 1
        if self.repeats and not (by_sql or layer or self.joins_rows):
            raise ValueError(
                "repeats needs socrata, ckan with SQL, table_file, arcgis with one key column or a "
                "web list on one page"
            )
        if self.person_if_same and not (
            by_sql or self.reader in {"arcgis", "table_file", *WEB_READERS}
        ):
            raise ValueError(
                "person_if_same needs socrata, ckan with SQL, arcgis, table_file or a web page"
            )
        if self.reader in {"opendatasoft", "data_fair"} and self._names_an_end():
            raise ValueError(f"{self.reader} cannot look for the end of a text")
        found = (self.newest_file, self.file_request, self.pdf, self.box_files, not self.quotes)
        for_files = (
            self.file_host,
            self.more_files,
            self.header,
            self.every_sheet,
            self.sheet,
            self.in_zip,
            self.state_file,
            self.text_rows,
            *found,
        )
        if any(for_files) and self.reader != "table_file":
            raise ValueError(
                "file_host, more_files, header, every_sheet, sheet, in_zip, state_file, "
                "text_rows, newest_file, file_request, box_files, quotes and pdf are for table_file"
            )
        several = (self.newest_file, self.file_request, self.more_files, self.box_files)
        if self.state_file:
            if "{region}" not in self.state_file or any(several):
                raise ValueError("state_file needs {region}, and base as the only other file")
            if self.country != ("US",) or not self.state_file.startswith(f"https://{self.host}/"):
                raise ValueError("state_file is for a list of the US, on the host of base")
        if self.sheet and self.every_sheet:
            raise ValueError("Use one of sheet and every_sheet")
        if sum(map(bool, several)) > 1:
            raise ValueError("Use one of newest_file, file_request, more_files and box_files")
        if self.text_rows and self.pdf:
            raise ValueError("Use one of text_rows and pdf")
        for text in (self.box_files, self.in_zip):
            re.compile(text or "")
        if self.pdf:
            self._check_pdf(self.pdf)
        if any(urlsplit(url).hostname != self.host for url in self.more_files):
            raise ValueError("more_files must be on the same host as base")
        if ROWS_OF_COMPANY in self.sources and not (self.repeats and self.reader == "table_file"):
            raise ValueError("@rows needs table_file with repeats")
        if self.reader != "html_cards" and (self.pages.flat or self.headings):
            raise ValueError("pages.flat and @above: are for html_cards")
        known = {name for text in self.header for name in (text, f"{text}@lines")}
        if self.header and (lost := {*self.sources} - {*known, ROWS_OF_COMPANY}):
            raise ValueError(f"header does not name {sorted(lost)[0]!r}")
        each = {name for name in self.sources if name.startswith("each.")}
        if self.reader in WEB_READERS and each - {f"each.{name}" for name in self.pages.each}:
            raise ValueError("each.NAME needs that NAME in pages.each")
        if (self.cities or self.area) and len(self.regions) != 1:
            raise ValueError("cities and area need exactly one region")
        if self.mostly and (self.regions or len(self.country) != 1):
            raise ValueError("mostly needs exactly one country, and it goes without regions")
        if self.regions and len(self.country) != 1:
            raise ValueError("regions needs exactly one country")
        if (self.counted is None) != (self.counted_on is None):
            raise ValueError("counted and counted_on go together")
        if self.reader in TABLE_READERS:
            self._check_table()
        else:
            self._check_pages()
        return self

    def _check_all_in(self, part: str) -> None:
        named = {"country": self.country, "region": self.regions, "city": self.cities}
        one = "region" if part == "county" else part
        if len(named[one]) != 1 or self.country == ("WORLD",):
            raise ValueError(f"all_in {part} needs exactly one {one}")
        if part == "county" and "county" not in self.columns:
            raise ValueError("all_in county needs a county column")

    def _names_an_end(self) -> bool:
        rules = [self.active_words, self.not_words, self.company_words]
        rules += [industry.where for industry in self.industries.values()]
        given = (value for rule in rules for value in rule.values())
        texts = (text for value in given for text in ((value,) if type(value) is str else value))
        return any(text.startswith("*") and text.endswith("$") for text in texts)

    def _check_pdf(self, plan: PdfTable | PdfCards) -> None:
        if self.header or self.delimiter != "," or self.encoding != "utf-8-sig":
            raise ValueError("header, delimiter and encoding do not go with pdf")
        if isinstance(plan, PdfCards):
            known = {*plan.fields, *plan.headings}
        else:
            known = {*plan.columns, *(f"{name}@lines" for name in plan.columns)}
        if lost := {*self.sources} - known - {ROWS_OF_COMPANY}:
            raise ValueError(f"pdf does not name {sorted(lost)[0]!r}")

    def _check_table(self) -> None:
        if (self.dataset is None) == (self.reader != "table_file"):
            raise ValueError(f"{self.reader} needs a dataset, and only table_file has none")
        if "{" in self.base:
            raise ValueError("A table address has no placeholders")
        if self.reader == "arcgis" and not re.search(r"/(Feature|Map)Server$", self.base):
            raise ValueError("base of arcgis ends with FeatureServer or MapServer. dataset is 0")
        if not all(column.plain for column in self.key_column):
            raise ValueError("Each key column of a table must be one unchanged column")

    def _check_pages(self) -> None:
        if self.dataset is not None:
            raise ValueError(f"{self.reader} has no dataset")
        framed = self.pages.frame or self.pages.html_in
        if self.reader == "html_cards" and not (self.pages.rows and framed):
            raise ValueError("html_cards needs pages.rows and pages.frame")
        if self.pages.page_form and self.pages.send != "form":
            raise ValueError("page_form goes with send form")
        if self.pages.body and self.pages.send != "json":
            raise ValueError("pages.body needs send json")
        if self.pages.html_in and self.reader != "html_cards":
            raise ValueError("pages.html_in is for html_cards")
        if self.pages.script_after:
            re.compile(self.pages.script_after)
            if self.reader != "json_list":
                raise ValueError("pages.script_after is for json_list")
        by_page = self.reader in ("html_cards", "wild_apricot")
        if by_page and self.item and "name" not in self.item.columns:
            raise ValueError("The page of one company needs item.columns.name")
        if self.reader == "schema_org" and self.pages.sitemap and not self.pages.company_page:
            raise ValueError("A sitemap needs pages.company_page")
        if not self.pages.trades_on_row:
            self._check_sent_trades()
        known = {"page", "offset", *self.pages.each}
        if unknown := set(_PLACEHOLDER.findall(self.base)) - known:
            raise ValueError(f"Nothing fills {{{sorted(unknown)[0]}}} in base")
        if self.item and "{key}" not in self.item.url:
            raise ValueError("item.url needs {key}")
        if self.item and urlsplit(self.item.url).hostname != self.host:
            raise ValueError("item.url must be on the same host as base")
        if self.pages.sitemap and urlsplit(self.pages.sitemap).hostname != self.host:
            raise ValueError("pages.sitemap must be on the same host as base")

    def _check_sent_trades(self) -> None:
        """The site is sent what where names. It ignores a selector and gives its whole list, and
        then every company would stand under the trade that was asked for."""
        for name in {name for industry in self.industries.values() for name in industry.where}:
            plain = re.sub(r"\[[^\]=]*\]$", "", name)  # a parameter such as category[EMS]
            if name in self.sources or _IS_NO_PARAMETER.search(plain):
                raise ValueError(
                    f"where names {name!r}, which stands on a row. Set pages.trades_on_row to true"
                )

    @cached_property
    def host(self) -> str:
        return urlsplit(self.base).hostname or ""

    @cached_property
    def known_place(self) -> dict[str, str]:
        """The parts of an address that are the same for the whole list."""
        parts = {"country": self.country, "region": self.regions, "city": self.cities}
        upto = {None: 0, "country": 1, "region": 2, "county": 2, "city": 3}[self.all_in]
        return {part: held[0] for part, held in [*parts.items()][:upto]}

    @cached_property
    def facts(self) -> dict[str, tuple[str, ...]]:
        """Facts on every row, and facts that only the page of one company holds."""
        on_row = {"name", *(["trade_name"] if self.trade_name_column else ()), *self.columns}
        on_row |= {f"address.{part}" for part in self.known_place}
        on_page = set(self.item.columns if self.item else ()) - on_row
        return {"rows": _fact_names(on_row), "one_company": _fact_names(on_page)}

    def holds(self, fact: str) -> bool:
        return self._gives(fact, "rows")

    def holds_on_page(self, fact: str) -> bool:
        return self._gives(fact, "one_company")

    def _gives(self, fact: str, where: str) -> bool:
        name, held = fact_name(fact), self.facts[where]
        sized = name == "size" and any(other.startswith("size.") for other in held)
        return sized or name in held or f"size.{name}" in held

    def lacks(self) -> list[str]:
        return [fact for fact in _WANTED if not (self.holds(fact) or self.holds_on_page(fact))]

    def is_checked_here(self, part: str) -> bool:
        """The publisher cannot filter by this part of a place."""
        held = self.columns.get("county" if part == "county" else f"address.{part}")
        source = self.filter_column(part) or (held.source[0] if held else "")
        # A dot reaches into an object, and no table service filters by a part of one.
        return source in self.not_searchable or (self.reader == "socrata" and "." in source)

    @property
    def joins_rows(self) -> bool:
        """The whole list is here at once, so the rows of a company can become one."""
        return self.reader == "table_file" or self.on_one_page

    @cached_property
    def headings(self) -> dict[str, str]:
        """Sources that are read from above a card, with their selectors."""
        return {name: name.removeprefix(ABOVE) for name in self.sources if name.startswith(ABOVE)}

    @property
    def on_one_page(self) -> bool:
        """A web list that one request reads from start to end."""
        pages = self.pages
        more = pages.next != "none" or pages.each or pages.sitemap
        return self.reader in WEB_READERS and not more

    @cached_property
    def around(self) -> tuple[str, ...]:
        """The towns or counties of a list that is not about a whole state."""
        given = self.area or self.cities
        if self.regions[1:] or not self.regions:
            return given
        # "Long Beach, California" is Long Beach, and New York alone is the city.
        plain = (
            name if region_code(end.strip()) == (self.country[0], self.regions[0]) else text
            for text in given
            for name, _, end in [text.partition(",")]
        )
        # The Census Bureau writes a city that is no part of a county as "Richmond city".
        plain = (re.sub(r" city$", "", text) for text in plain)
        city = self.regions == ("NY",)
        return tuple("New York City" if city and t == "New York" else t for t in plain)

    def unknown_area(self) -> list[str]:
        """Names in area that are no town or county of the state, so no distance is known."""
        if not self.area or self.country != ("US",):
            return []
        state = f"US-{self.regions[0]}"
        return [t for t in _with_boroughs(state, self.around) if _located(state, t) is None]

    def current(self, today: date) -> tuple[Filter, ...]:
        """The filters in active, with their moving dates written out."""
        return tuple(
            rule.model_copy(update={"value": [_moved(v, today) for v in rule.value]})
            if isinstance(rule.value, list)
            else rule.model_copy(update={"value": _moved(rule.value, today)})
            for rule in self.active
        )

    def nearness(self, place: Place | None) -> points.Nearness:
        """How far a list of one town or county is from the place that was asked for.

        It is far only when both places are known. All others may hold an answer.
        """
        if not self.around or place is None or not place.home:
            return "unknown"
        state = f"{self.country[0]}-{self.regions[0]}"
        return _nearness(state, self.around, self.all_in is not None, place)

    def in_county(self, place: Place) -> bool:
        """Every address on the list is in the county that was asked for."""
        if not (place.county and self.all_in and self.around and place.home in self.regions):
            return False
        return {*map(same_name, self.around)} <= {
            same_name(f"{place.county} {word}") for word in ("County", "Parish")
        }

    def in_city(self, place: Place) -> bool:
        """The whole list is in the city that was asked for."""
        return place.city is not None and bool({*map(same_name, self.cities)} & place.city_names)

    def covers(self, place: Place) -> bool:
        if not place.covered_by(self.country, self.regions):
            return False
        told = not self.cities or "address.city" in self.columns or self.place_columns.city
        if not (told or place.city is None or self.in_city(place)):
            return False
        return self.nearness(place) != "far"

    def filter_column(self, part: str) -> str | None:
        """The publisher's column to filter a place part by."""
        if given := getattr(self.place_columns, part):
            return str(given)
        column = self.columns.get("county" if part == "county" else f"address.{part}")
        return column.source[0] if column is not None and column.plain else None

    @property
    def tells_trades(self) -> bool:
        """A row itself says which trades it belongs to."""
        return self.reader in TABLE_READERS or self.pages.trades_on_row

    @cached_property
    def sources(self) -> tuple[str, ...]:
        """Every source column that a row must bring along."""
        columns = [*self.key_column, self.name_column, *self.columns.values()]
        extra = (self.trade_name_column, self.active_until, self.active_from)
        columns += [c for c in extra if c is not None]
        names = [name for column in columns for name in column.source]
        names += [f.column for f in (*self.active, *self.companies_only)]
        names += [*self.company_words, *self.active_words, *self.not_words]
        names += self.person_if_same or ()
        names += [self.newest] if self.newest else []
        if self.tells_trades:
            names += [name for ind in self.industries.values() for name in ind.where]
        if self.reader in TABLE_READERS:
            names += [name for name in self.place_columns.model_dump().values() if name]
        return tuple(dict.fromkeys(names))


def _fact_names(fields: Iterable[str]) -> tuple[str, ...]:
    fields = {*fields}
    groups = {field.partition(".")[0] + "." for field in fields if "." in field}
    names = [fact for fact, field in _FACTS.items() if field in fields or field in groups]
    names += sorted(f for f in fields if f.startswith("size."))
    names += sorted(f.removeprefix("facts.") for f in fields if f.startswith("facts."))
    return tuple(names)


def fact_name(asked: str) -> str:
    """The name this provider uses for a fact, so zip and postal code mean the same."""
    plain = re.sub(r"[\s-]+", "_", asked.strip().casefold())
    return _SAME_FACT.get(plain, plain)


# ------------------------------------------------------------- directories we know but do not read


class CatalogEntry(Strict):
    """One line of ``industry_directory_catalog.json``: a directory that Pergamon does not read."""

    name: str = Field(min_length=2, max_length=200)
    publisher: str = Field(min_length=1, max_length=200)
    url: str = Field(pattern=r"^https?://[^\s]+$")
    group: str = Field(min_length=2, max_length=60, description="Broad industry group.")
    words: tuple[str, ...] = Field(min_length=1, max_length=30, description="Trade words.")
    naics: tuple[Annotated[str, Field(pattern=r"^\d{2,6}$")], ...] = Field(
        default=(), description="NAICS codes. Only when sure."
    )
    kind: Kind
    country: Countries
    regions: tuple[str, ...] = ()
    has: tuple[str, ...] = Field(default=(), description="Facts the source is seen to hold.")
    size: str | None = Field(
        default=None, max_length=200, description="How many it lists, in the source's own words."
    )
    status: Literal["not_built", "script_only", "login", "blocked", "paid"] = Field(
        description="script_only: the list opens in a browser and holds nothing for a program."
    )
    why: str | None = Field(
        default=None, min_length=5, max_length=200, description="Why Pergamon does not read it."
    )
    seen: Literal["opened", "search_result"] = Field(
        description="opened: someone read the page. search_result: only a search result was seen."
    )


class Elsewhere(Strict):
    """A list that another Pergamon provider already serves.

    ``{state}``, ``{city}``, ``{postal_code}`` and ``{query}`` in ``options`` are filled from the
    question. An option that stays empty is left out.
    """

    id: str = Field(pattern=_ID, max_length=80)
    name: str = Field(min_length=3, max_length=160)
    industries: dict[Annotated[str, Field(pattern=r"^\d{2,6}$")], tuple[str, ...]] = Field(
        min_length=1
    )
    kind: Kind = "government"
    places: tuple[Annotated[str, Field(pattern=r"^([A-Z]{2}(-[A-Z0-9]{1,3})?|WORLD)$")], ...]
    provider: str
    capability: str
    options: dict[str, JsonValue] = Field(default_factory=dict)
    must_have: tuple[Literal["state", "city", "postal_code", "query"], ...] = Field(
        default=(), description="What the operation cannot run without."
    )
    has: tuple[str, ...] = Field(min_length=1)


_DIRECTORIES = TypeAdapter(list[Directory])
_CATALOG = TypeAdapter(list[CatalogEntry])
_ELSEWHERE = TypeAdapter(list[Elsewhere])


def read_entries(content: bytes | str) -> list[Directory]:
    # The checks of an entry need Python values, so reading them once here is faster.
    return _DIRECTORIES.validate_python(json.loads(content))


def merge_entries(files: Mapping[str, Iterable[Directory]]) -> dict[str, Directory]:
    """All entries by ID. The same ID in two places is a mistake."""
    held: dict[str, Directory] = {}
    origin: dict[str, str] = {}
    for file, entries in files.items():
        for entry in entries:
            if entry.id in held:
                raise ValueError(f"{entry.id} is in {origin[entry.id]} and in {file}")
            held[entry.id], origin[entry.id] = entry, file
    return held


def data_files() -> list[Path]:
    folder = Path(str(resources.files("pergamon.data").joinpath("industry_directories")))
    return sorted(p for p in folder.glob("*.json") if p.name != "elsewhere.json")


@lru_cache(maxsize=1)
def directories() -> dict[str, Directory]:
    return merge_entries({path.name: read_entries(path.read_bytes()) for path in data_files()})


@lru_cache(maxsize=1)
def elsewhere() -> tuple[Elsewhere, ...]:
    path = resources.files("pergamon.data").joinpath("industry_directories/elsewhere.json")
    return tuple(_ELSEWHERE.validate_json(path.read_bytes()))


@lru_cache(maxsize=1)
def catalog() -> tuple[CatalogEntry, ...]:
    path = resources.files("pergamon.data").joinpath("industry_directory_catalog.json")
    return tuple(_CATALOG.validate_json(path.read_bytes()))


# --------------------------------------------------------------------------- industries


# Two ways to name one trade that the shared word list keeps apart.
_SAME_TRADE = {
    "accounting": "accountant",
    "architecture": "architect",
    "centre": "center",
    "engineering": "engineer",
    "lending": "lender",
    "limousine": "limo",
    "management": "manager",
    "mover": "moving",
    "printer": "printing",
    "surveying": "surveyor",
    "tow": "towing",
    "trucker": "trucking",
    "welder": "welding",
}
# Names of one trade that share no word, or only a part. Only true twins belong here: a list of HVAC
# contractors is no list of plumbers, and not every accountant is a CPA.
_SAME_NAME = (
    ("electrical contractors", "electricians"),
    ("child care centers", "day care centers", "daycares", "child care", "day care"),
    ("law firms", "lawyers", "attorneys", "law offices"),
    ("pest control", "exterminators"),
    ("beauty salons", "hair salons", "hairdressers"),
    ("towing companies", "tow truck companies"),
    ("funeral homes", "mortuaries", "funeral parlors"),
    ("pharmacies", "drug stores", "drugstores"),
    ("liquor stores", "package stores"),
    ("gyms", "fitness centers", "health clubs"),
    ("cleaning companies", "janitorial services", "commercial cleaning"),
    ("auto repair shops", "auto repair", "mechanics"),
    ("staffing agencies", "temp agencies", "temporary staffing agencies"),
    ("security guard companies", "security guards", "security companies"),
    ("nursing homes", "skilled nursing facilities", "nursing facilities"),
    ("grocery stores", "supermarkets"),
    ("gas stations", "fuel stations"),
    ("barbers", "barber shops"),
    ("tattoo shops", "tattoo parlors", "tattoo studios"),
    ("bars", "taverns"),
    ("carpenters", "carpentry contractors"),
    ("used car dealers", "used vehicle dealers", "used motor vehicle dealers"),
    ("car dealers", "vehicle dealers", "motor vehicle dealers"),
    ("HVAC contractors", "air conditioning contractors", "heating and air conditioning"),
    ("fence contractors", "fencing contractors"),
    ("veterinary clinics", "animal hospitals"),
    ("real estate agencies", "real estate brokers", "real estate agents"),
    ("optometrists", "eye doctors"),
    ("farm equipment dealers", "farm machinery dealers"),
    ("trucking companies", "motor carriers", "freight carriers"),
    ("tree services", "arborists"),
)
# Words that say what kind of outfit it is, not what it does.
_OUTFIT = _LOOSE_WORDS | {"agent", "contractor"}
_ANY_OUTFIT = frozenset(
    ("agency", "business", "company", "contractor", "firm", "industry", "office", "organization")
    + ("provider", "service", "shop", "store", "vendor", "local", "small", "independent")
)
# Words for what a firm does with a thing. Hotel managers are not hotels, and a list of all kinds of
# managers is not a list of hotel managers.
_ROLES = frozenset(
    ("manager", "manufacturer", "producer", "wholesaler", "supply", "dealer", "seller", "broker")
    + ("consulting", "school", "training", "rental", "software", "inspector", "repair")
    + ("developer", "equipment")
)
# Two trades that share only one of these have nothing in common, such as tennis and health clubs.
_SHARED_BY_MANY = _ROLES.union(
    ("club", "building", "installation", "builder", "maintenance", "shop", "home", "travel")
)
# Solar installers are solar contractors. Used car dealers are not all car dealers.
_SAME_WORK = frozenset(("installation", "builder", "maintenance"))
_VAGUE = frozenset(("general", "new", "other", "special", "specialty"))
_OPPOSITES = ({"commercial", "residential"},)
# These words alone ask for a whole branch, so every kind in a list fits.
_BRANCHES = {
    frozenset(("contractor",)): ("23",),
    frozenset(("farm",)): ("111", "112"),
    frozenset(("manufacturer",)): ("31", "32", "33"),
    frozenset(("shop",)): ("44", "45"),
    frozenset(("wholesaler",)): ("42",),
}
_SECTORS = {"31": "3", "32": "3", "33": "3", "44": "4", "45": "4", "48": "5", "49": "5"}


@dataclass(frozen=True)
class Phrase:
    """The words of a trade, and the ones that say what it does."""

    words: frozenset[str]
    topic: frozenset[str]


@dataclass(frozen=True)
class Asked:
    """An industry as a person typed it, with its words and NAICS codes, best code first."""

    text: str
    phrase: Phrase
    codes: tuple[str, ...]
    by_code: bool

    @cached_property
    def first(self) -> tuple[str, ...]:
        """The best code, in every edition of NAICS."""
        if self.branch:
            return self.branch
        return (self.codes[0], *_other_codes(self.codes[:1])) if self.codes else ()

    @cached_property
    def fits(self) -> dict[str, int]:
        """How well each code fits. Thousands of trades share about a thousand codes."""
        return {}

    @cached_property
    def branch(self) -> tuple[str, ...]:
        """The codes of a whole branch, when someone asks for manufacturers or contractors."""
        return () if self.by_code else _BRANCHES.get(self.phrase.topic, ())

    @cached_property
    def main(self) -> tuple[str, ...]:
        """The codes of the trade itself. The rest are its makers and wholesalers."""
        if not self.codes:
            return ()
        home = _sector(self.codes[0])
        return tuple(c for c in self.codes if c in self.first or _sector(c) == home)


def _sector(code: str) -> str:
    return _SECTORS.get(code[:2], code[:2])


@lru_cache(maxsize=65_536)
def _phrase(text: str) -> Phrase:
    phrase = _read_phrase(text)
    topic = _twins().get(phrase.topic)
    return Phrase((phrase.words - phrase.topic) | topic, topic) if topic else phrase


@lru_cache(maxsize=1)
def _twins() -> dict[frozenset[str], frozenset[str]]:
    """What a trade is about in other words, to the first name of that trade."""
    return {
        _read_phrase(name).topic: _read_phrase(names[0]).topic
        for names in _SAME_NAME
        for name in names[1:]
    }


def _read_phrase(text: str) -> Phrase:
    words = frozenset(_SAME_TRADE.get(word, word) for word in _words(text))
    if words == {"msp"} or ("managed" in words and words <= {"managed", "it", *_OUTFIT}):
        words = frozenset(("managed", "it", "service", "provider"))
    topic = words - _OUTFIT
    return Phrase(words, words if topic <= _VAGUE else topic)


@lru_cache(maxsize=8192)
def asked_industry(text: str) -> Asked:
    plain = text.strip()
    if _NAICS.fullmatch(plain):
        codes = (plain, *sorted(_other_codes([plain])))
        return Asked(plain, Phrase(frozenset(), frozenset()), codes, True)
    words = _words(plain)
    found = _listed(set(words)) or _shared(set(words)) or _last_words(words)
    codes = tuple(found[0]) if found else ()
    codes += tuple(sorted(_other_codes(codes))) if codes else ()
    phrase = _phrase(plain)
    codes = tuple(dict.fromkeys((*codes, *_BRANCHES.get(phrase.topic, ()))))
    codes = tuple(code for code in codes if "-" not in code)
    if not codes and phrase.words <= _ANY_OUTFIT:
        raise InvalidOptions(
            f"industry needs a trade, such as electricians, or a NAICS code. {plain!r} fits any"
        )
    return Asked(plain, phrase, codes, False)


def _code_fit(asked: Asked, code: str) -> int:
    """2 for the same trade, 1 for a wider or a nearby one, 0 for others.

    Solar installers can be electricians or, less often, plumbers. Only the first code is sure.
    """
    held = asked.fits.get(code)
    if held is None:
        near = code.startswith(asked.codes) or _covers(code, asked)
        held = asked.fits[code] = 2 if code.startswith(asked.first) else int(near)
    return held


def _covers(code: str, asked: Asked) -> bool:
    # 62161 and 621610 are one trade. 238 holds many more than 238220.
    return any(want.startswith(code) for want in asked.main)


def _is_kind_of(code: str, wider: str) -> bool:
    """311811 for bakeries is a kind of 311 for food manufacturers. 621610 and 62161 are one."""
    return code.startswith(wider) and len(code.rstrip("0")) > len(wider)


def _is_rest(code: str) -> bool:
    """A code for all other trades, such as 238990, 812990 and 561499.

    The fifth digit is 9 there. 611692 has one too, and it is a trade of its own: driving schools.
    """
    return len(code) > 4 and code[4] == "9" and code[5:] in ("", "0", "8", "9")


def is_wider(code: str, words: Sequence[str], asked: Asked) -> bool:
    """The rows of this trade hold many others too, and nothing on a row tells them apart."""
    if code.startswith(asked.main) or not _covers(code, asked):
        return False
    if any(want.rstrip("0") == code.rstrip("0") for want in asked.main):
        return False
    named = _phrase(words[0]) if words else None
    return asked.by_code or named is None or not asked.phrase.topic <= named.topic


def is_group_of_another(words: Sequence[str], asked: Asked) -> bool:
    """A wide group that goes by the name of one other trade in it. Personal services are called
    hair salons there, and nobody who looks for a cemetery wants those."""
    if asked.by_code or any(asked.phrase.topic <= _phrase(text).topic for text in words):
        return False
    try:
        named = asked_industry(words[0])
    except InvalidOptions:
        return False
    own = named.codes[0].rstrip("0") if named.codes else ""
    makers = "manufacturer" in named.phrase.topic
    # General contractors do every kind of building work, so they stay a group of their own.
    if len(own) < 5 or named.branch or makers or own[:3] == "236" or _is_rest(named.codes[0]):
        return False
    return not any(want.startswith(own) or own.startswith(want.rstrip("0")) for want in asked.main)


def closeness(asked: Asked, codes: Iterable[str], words: Iterable[str]) -> int:
    """How well one trade fits the question.

    5 for the same words, 4 for the same trade in other words, 3 for a kind of it, 2 when only part
    of the words fits, 1 for a wider or a nearby trade and 0 for another one. A shared code alone
    is a nearby trade: gyms and tennis clubs have the same one.
    """
    codes, words = tuple(codes), tuple(words)
    by_code = max((_code_fit(asked, code) for code in codes), default=0)
    unknown = not asked.codes or not codes
    near = any(code[:3] == want[:3] for code in codes for want in asked.main)
    related = any(code[:4] == want[:4] for code in codes for want in asked.main)
    mine, best, alike = asked.phrase, 0, False
    for phrase in map(_phrase, words):
        if not phrase.words or not mine.words:
            continue
        alike = alike or bool((mine.topic & phrase.topic) - _SHARED_BY_MANY)
        alike = alike or phrase.topic in _named_together().get(mine.topic, ())
        if _opposite(phrase, mine):
            continue
        if phrase.words == mine.words:
            best = 5
            break
        other_role = bool((phrase.topic ^ mine.topic) & _ROLES)
        if phrase.topic == mine.topic:
            fit = 4 if unknown or by_code else 2
        elif phrase.topic < mine.topic and (len(phrase.topic) > 1 or len(mine.topic) == 2):
            # Consultants are not computer consultants when the codes tell them apart.
            fit = 3 if unknown or by_code or related else 1
            if fit == 1 and phrase.topic <= _SHARED_BY_MANY:
                continue
            if phrase.topic <= _ROLES or other_role:
                fit = 1
            elif mine.topic - phrase.topic - _SAME_WORK:
                fit = min(fit, 2)
        elif mine.topic < phrase.topic:
            # Auto parts are not autos, and residential solar contractors are solar contractors.
            fit = 1 if other_role else 3 if len(mine.topic) > 1 or by_code == 2 else 2
        else:
            continue
        # Suppliers of moving companies are not movers, and agencies for travel nurses are no
        # travel agencies. Their code tells.
        close = related if mine.topic <= _SHARED_BY_MANY else near
        best = max(best, fit if unknown or by_code or close else 1)
    if asked.by_code:
        best = 3 if by_code == 2 else by_code
    elif by_code:
        # Pool builders and sign installers share a code for everything without one of its own.
        sure = [c for c in codes if _code_fit(asked, c) == 2 and not _is_rest(c)]
        # Bakeries are food manufacturers, and their code says so.
        kind = any(_is_kind_of(code, want) for code in codes for want in asked.first)
        # Movers and wedding planners share only the code for all other services. That is no tie.
        rest = all(_is_rest(code) for code in codes if _code_fit(asked, code))
        if best or alike or kind or not rest:
            best = max(best, 2 if (alike or kind) and sure else 1)
    # The words may name one trade out of many that share the rows, such as all store owners.
    wide = len(codes) == 1 and is_wider(codes[0], words, asked)
    return min(best, 1) if wide else best


@lru_cache(maxsize=1)
def _named_together() -> dict[frozenset[str], frozenset[frozenset[str]]]:
    """Words that the lists use for one trade side by side, such as lawyers and law firms."""
    held: Counter[frozenset[str]] = Counter()
    pairs: Counter[tuple[frozenset[str], frozenset[str]]] = Counter()
    for entry in directories().values():
        for industry in entry.industries.values():
            topics = {_phrase(text).topic for text in industry.words}
            held.update(topics)
            pairs.update(permutations(topics, 2))
    found: dict[frozenset[str], set[frozenset[str]]] = {}
    for (one, other), count in pairs.items():
        if 2 * count >= min(held[one], held[other]):
            found.setdefault(one, set()).add(other)
    return {one: frozenset(others) for one, others in found.items()}


def names_the_trade(entry: Directory, asked: Asked) -> bool:
    """A trade of the directory has every word that was asked for, as restaurants and bars have for
    restaurants. Else only a code or a part fits: some lists name plumbers and HVAC contractors side
    by side, and grain elevators are no elevators."""
    trades = matched_industries(entry, asked)[1].values()
    topics = (_phrase(text).topic for industry in trades for text in industry.words)
    return any(asked.phrase.topic <= topic for topic in topics)


def _opposite(one: Phrase, other: Phrase) -> bool:
    return any(
        len(pair & one.words) == 1
        and len(pair & other.words) == 1
        and pair & one.words != pair & other.words
        for pair in _OPPOSITES
    )


def matched_industries(entry: Directory, asked: Asked) -> tuple[int, dict[str, Industry]]:
    """The trades of an entry that fit, best only: exact words beat a shared code."""
    scores = {}
    for code, industry in entry.industries.items():
        # A whole sector, such as 62 for health care, says nothing about one trade in it.
        codes = (code,) if len(code) > 2 or asked.by_code else ()
        if any(_code_fit(asked, code) for code in codes) or asked.phrase.topic & industry.topics:
            scores[code] = closeness(asked, codes, industry.words)
    # In a mixed group a part of the rows is another trade.
    scores = {c: min(s, 2) if entry.industries[c].mixed else s for c, s in scores.items()}
    best = max(scores.values(), default=0)
    if not best:
        return 0, {}
    kinds = {code for code in entry.industries if asked.branch and code.startswith(asked.branch)}
    if kinds:
        best = max(best, 3)
        kinds |= {code for code, score in scores.items() if score == 5}
        return best, {code: entry.industries[code] for code in entry.industries if code in kinds}
    # Two trades can both carry the exact words, or share the exact code.
    return best, {code: entry.industries[code] for code, s in scores.items() if s == best}


# ------------------------------------------------------------------------------- places

_PROVINCES = {
    "AB": "Alberta",
    "BC": "British Columbia",
    "MB": "Manitoba",
    "NB": "New Brunswick",
    "NL": "Newfoundland and Labrador",
    "NS": "Nova Scotia",
    "NT": "Northwest Territories",
    "NU": "Nunavut",
    "ON": "Ontario",
    "PE": "Prince Edward Island",
    "QC": "Quebec",
    "SK": "Saskatchewan",
    "YT": "Yukon",
}
_PROVINCE_CODES = {name.casefold(): code for code, name in _PROVINCES.items()} | {
    "québec": "QC",
    "newfoundland": "NL",
}
_AUSTRALIA = {
    "ACT": "Australian Capital Territory",
    "NSW": "New South Wales",
    "NT": "Northern Territory",
    "QLD": "Queensland",
    "SA": "South Australia",
    "TAS": "Tasmania",
    "VIC": "Victoria",
    "WA": "Western Australia",
}
# The first digit of an Australian postal code. 2 holds the capital and 0 the Northern Territory.
_AUSTRALIAN_POSTAL = {
    **{"1": "NSW", "2": "NSW", "3": "VIC", "4": "QLD", "5": "SA", "6": "WA", "7": "TAS"},
    **{"8": "VIC", "9": "QLD"},
}
_AUSTRALIA_CODES = {name.casefold(): code for code, name in _AUSTRALIA.items()}
# The first letter of a Canadian postal code. X serves two territories.
_POSTAL_PROVINCES = {
    **dict.fromkeys("GHJ", "QC"),
    **dict.fromkeys("KLMNP", "ON"),
    **{"A": "NL", "B": "NS", "C": "PE", "E": "NB", "R": "MB", "S": "SK", "T": "AB"},
    **{"V": "BC", "Y": "YT"},
}
_FRANCE = (
    *("Auvergne-Rhône-Alpes", "Bourgogne-Franche-Comté", "Bretagne", "Centre-Val de Loire"),
    *("Corse", "Grand Est", "Guadeloupe", "Guyane", "Hauts-de-France", "Île-de-France"),
    *("La Réunion", "Martinique", "Mayotte", "Normandie", "Nouvelle-Aquitaine", "Occitanie"),
    *("Pays de la Loire", "Provence-Alpes-Côte d'Azur"),
)
_BOROUGHS = ("Manhattan", "Brooklyn", "Bronx", "The Bronx", "Queens", "Staten Island")
_COUNTRIES = {
    "AE": "United Arab Emirates",
    "AR": "Argentina",
    "AT": "Austria",
    "AU": "Australia",
    "BE": "Belgium",
    "BR": "Brazil",
    "CA": "Canada",
    "CH": "Switzerland",
    "CL": "Chile",
    "CN": "China",
    "CO": "Colombia",
    "CZ": "Czechia",
    "DE": "Germany",
    "DK": "Denmark",
    "ES": "Spain",
    "FI": "Finland",
    "FR": "France",
    "GB": "United Kingdom",
    "GR": "Greece",
    "HK": "Hong Kong",
    "HU": "Hungary",
    "ID": "Indonesia",
    "IE": "Ireland",
    "IL": "Israel",
    "IN": "India",
    "IT": "Italy",
    "JP": "Japan",
    "KR": "South Korea",
    "LU": "Luxembourg",
    "MX": "Mexico",
    "MY": "Malaysia",
    "NL": "Netherlands",
    "NO": "Norway",
    "NZ": "New Zealand",
    "PE": "Peru",
    "PH": "Philippines",
    "PL": "Poland",
    "PT": "Portugal",
    "RO": "Romania",
    "SA": "Saudi Arabia",
    "SE": "Sweden",
    "SG": "Singapore",
    "SK": "Slovakia",
    "TH": "Thailand",
    "TR": "Turkey",
    "TW": "Taiwan",
    "US": "United States",
    "VN": "Vietnam",
    "ZA": "South Africa",
}
_COUNTRY_CODES = {name.casefold(): code for code, name in _COUNTRIES.items()} | {
    "usa": "US",
    "u.s.": "US",
    "u.s.a.": "US",
    "united states of america": "US",
    "uk": "GB",
    "u.k.": "GB",
    "great britain": "GB",
    "england": "GB",
    "scotland": "GB",
    "wales": "GB",
    "northern ireland": "GB",
    "the netherlands": "NL",
    "czech republic": "CZ",
}
_US_ZIP = re.compile(r"(\d{5})(-\d{4})?")
_CANADA_POSTAL = re.compile(r"([A-Z]\d[A-Z])(?:[ -]?(\d[A-Z]\d))?", re.IGNORECASE)


@dataclass(frozen=True)
class Place:
    text: str
    country: str | None = None
    region: str | None = None
    city: str | None = None
    postal_code: str | None = None
    county: str | None = None

    @property
    def home(self) -> str | None:
        """The state or province, also when only a postal code says it."""
        if self.region or not self.postal_code:
            return self.region
        if self.country == "US":
            return _zip_state(self.postal_code)
        return _POSTAL_PROVINCES.get(self.postal_code[0]) if self.country == "CA" else None

    @cached_property
    def cities(self) -> tuple[str, ...]:
        """The city, and the boroughs that some New York tables print in its place."""
        if self.city is None:
            return ()
        name = fold(self.city)
        if self.region in (None, "NY") and name in ("new york", "new york city"):
            held = ("New York", "New York City", "NYC", "New York (Manhattan)")
            return held + (_BOROUGHS if name == "new york city" else _BOROUGHS[:1])
        if self.region in (None, "QC") and name in ("quebec", "quebec city"):
            return ("Québec", "Quebec City")
        return (self.city,)

    @property
    def city_names(self) -> frozenset[str]:
        return frozenset(map(same_name, self.cities))

    def covered_by(self, countries: Iterable[str], regions: Iterable[str]) -> bool:
        countries, regions = tuple(countries), {r.casefold() for r in regions}
        if self.country and not {self.country, "WORLD"} & {*countries}:
            return False
        return not regions or self.home is None or self.home.casefold() in regions


_NEW_YORK_CITY = ("New York", "Kings", "Queens", "Bronx", "Richmond")


def _located(state: str, text: str) -> points.Area | None:
    """Where a town or a county of this state is."""
    if re.search(r"(?i) (county|parish)$", text):
        return points.county(state, fold_county(text))
    return points.town(state, same_name(text))


def _with_boroughs(state: str, around: tuple[str, ...]) -> tuple[str, ...]:
    """Names that people use for several counties. New York City is five, and people name a borough
    as the city."""
    if state != "US-NY" or not {"New York City", "Long Island"} & {*around}:
        return around
    counties = {"New York City": _NEW_YORK_CITY, "Long Island": ("Nassau", "Suffolk")}
    named = [f"{name} County" for text in around for name in counties.get(text, ())]
    return (*(text for text in around if text not in counties), *named)


_MOVING = re.compile(r"\{(today|year|yy)([+-]\d{1,4})?(:number)?\}")


def _moved(value: Any, today: date) -> Any:
    """A filter value with its moving dates written out for this day."""
    if not isinstance(value, str) or "{" not in value:
        return value

    def written(found: re.Match[str]) -> str:
        step = int(found[2] or 0)
        if found[1] == "today":
            return (today + timedelta(days=step)).isoformat()
        year = str(today.year + step)
        return year if found[1] == "year" else year[-2:]

    text = _MOVING.sub(written, value)
    if "{" in text:
        raise ValueError(f"{value!r} is no moving date. Write {{today-365}}, {{year-1}} or {{yy}}")
    if ":number}" not in value:
        return text
    if not text.isdigit():
        raise ValueError(f"{value!r} is no number. Only a year on its own can be one")
    return int(text)


def moving_words(
    rules: Mapping[str, str | tuple[str, ...]], today: date
) -> dict[str, tuple[str, ...]]:
    """The values in active_words or not_words, with their moving dates written out."""
    return {
        name: tuple(
            str(_moved(text, today)) for text in ((texts,) if isinstance(texts, str) else texts)
        )
        for name, texts in rules.items()
    }


@lru_cache(maxsize=16_384)
def _nearness(
    state: str, around: tuple[str, ...], all_there: bool, place: Place
) -> points.Nearness:
    named = around
    around = _with_boroughs(state, around)
    areas = [_located(state, text) for text in around]
    held = frozenset(county for area in areas if area for county in area.counties)
    of_counties = all(re.search(r"(?i) (county|parish)$", text) for text in around)
    home = f"{place.country or state[:2]}-{place.home}"
    if place.city:
        if place.city_names & {*map(same_name, named)}:
            return "inside"
        asked = next(filter(None, (points.town(home, n) for n in sorted(place.city_names))), None)
    elif place.county:
        asked = points.county(home, fold_county(place.county))
        if asked and asked.counties & held:
            return "inside"
        if asked and None not in areas and all_there:
            return "far"
    elif place.postal_code and home.startswith("US-"):
        asked = points.zip_code(place.postal_code)
    else:
        return "unknown"
    if asked is None or None in areas:
        return "unknown"
    if place.city and of_counties and asked.counties & held:
        return "inside"
    spots = [spot for area in areas if area for spot in area.spots]
    miles = points.miles_apart(spots, asked.spots)
    if place.postal_code and not place.city and miles <= 0:
        return "inside"
    return (
        "near"
        if miles <= (points.NEIGHBOUR_MILES if all_there else points.VISITOR_MILES)
        else "far"
    )


@lru_cache(maxsize=80)
def zip_starts(state: str) -> tuple[str, ...]:
    """The first three digits of the ZIP codes of a state."""
    starts = (f"{number:03}" for number in range(1000))
    return tuple(start for start in starts if _zip_state(f"{start}00") == state)


def region_of_postal(text: str, countries: Iterable[str]) -> tuple[str, str] | None:
    """Country and state of a US, Canadian or Australian postal code, on a list of those only."""
    held = {*countries}
    if held <= {"US", "CA"} and (found := _postal(text, None)):
        _, value, country = found
        region = Place(text, country=country, postal_code=value).home
        return (country, region) if country in held and region else None
    if held == {"AU"} and re.fullmatch(r"\d{4}", text):
        number = int(text)
        if 2600 <= number <= 2618 or 2900 <= number <= 2920 or 200 <= number < 300:
            return "AU", "ACT"
        region = "NT" if 800 <= number < 1000 else _AUSTRALIAN_POSTAL.get(text[0])
        return ("AU", region) if region else None
    return None


def country_code(text: str) -> str | None:
    plain = text.strip()
    if len(plain) == 2 and plain.upper() in _COUNTRIES:
        return plain.upper()
    return _COUNTRY_CODES.get(plain.casefold())


def region_code(text: str, country: str | None = None) -> tuple[str, str] | None:
    """Country and code of a US state, a Canadian province or an Australian state."""
    plain = " ".join(text.split())
    short = plain.replace(".", "").replace(" ", "")
    plain = short if 2 <= len(short) <= 3 else plain
    upper, name = plain.upper(), plain.casefold()
    if country == "AU":
        code = upper if upper in _AUSTRALIA else _AUSTRALIA_CODES.get(name)
        return ("AU", code) if code else None
    if country in (None, "US") and (state := state_code_for_name(plain)):
        return "US", state
    if country in (None, "CA") and (
        code := upper if upper in _PROVINCES else _PROVINCE_CODES.get(name)
    ):
        return "CA", code
    # Victoria is a city first. The short codes that other countries use need the country.
    if country is None and name != "victoria":
        own = ("ACT", "NSW", "QLD", "TAS", "VIC")
        code = upper if upper in own else _AUSTRALIA_CODES.get(name)
        return ("AU", code) if code else None
    return None


def region_name(code: str) -> str:
    named = _STATE_NAMES.get(code) or _PROVINCES.get(code)
    return named or (_AUSTRALIA[code] if code in ("ACT", "NSW", "QLD", "TAS", "VIC") else code)


def country_name(code: str) -> str:
    return _COUNTRIES.get(code, code)


def parse_place(text: str) -> Place:
    """Read ``Loveland, CO``, ``80537``, ``Ontario``, ``Lyon, France`` or ``Kings County, NY``."""
    parts = [" ".join(p.split()) for p in text.split(",") if p.strip()]
    if not parts:
        raise InvalidOptions("place is empty")
    place = Place(text=" ".join(text.split()))
    # A two-letter word is a state first: CA is California and DE is Delaware.
    in_canada = parts[-1] == "CA" and len(parts) > 2 and region_code(parts[-2], "CA")
    if (in_canada or not region_code(parts[-1])) and (code := country_code(parts[-1])):
        place, parts = replace(place, country=code), parts[:-1]
    if parts and (postal := _postal(parts[-1], place.country)):
        before, value, country = postal
        place = replace(place, postal_code=value, country=place.country or country)
        parts = [*parts[:-1], *([before] if before else [])]
    if parts and place.country in (None, "US", "CA", "AU"):
        found = region_code(parts[-1], place.country)
        if found is None and (split := re.fullmatch(r"(.+) ([A-Za-z]{2,3})", parts[-1])):
            if found := region_code(split[2], place.country):
                parts = [*parts[:-1], split[1], split[2]]
        if found:
            place = replace(place, country=found[0], region=found[1])
            parts = parts[:-1]
    elif len(parts) > 1:
        place = replace(place, region=parts[-1])
        parts = parts[:-1]
    if not parts:
        return place
    if len(parts) > 1:
        raise InvalidOptions(
            f"Could not read the place {text!r}. Write it as city, state or city, country."
        )
    name = parts[0]
    if county := re.fullmatch(r"(?i)(.+?) (?:county|parish)", name):
        return replace(place, county=county[1])
    if place.region is None and place.country is None and _ends_with_state(name):
        raise InvalidOptions(f"Put a comma before the state in {text!r}, such as Denver, Colorado.")
    if place.country is None and re.match(r"\d{4,5} \D", name):
        raise InvalidOptions(f"Add the country to {text!r}, such as 75001 Paris, France.")
    if place.country == "FR" and place.region is None:
        regions = {plain_letters(region): region for region in _FRANCE}
        if region := regions.get(plain_letters(name)):
            return replace(place, region=region)
    if fold(name) in ("nyc", "new york city"):
        return replace(place, city="New York City", region="NY", country="US")
    return replace(place, city=name)


def _ends_with_state(name: str) -> bool:
    words = name.split()
    ends = (" ".join(words[-n:]) for n in (1, 2, 3) if n < len(words))
    return any(len(end) > 2 and region_code(end) for end in ends)


def _postal(part: str, country: str | None) -> tuple[str, str, str | None] | None:
    """The words before a postal code, the code itself and its country."""
    before, _, last = part.rpartition(" ")
    if country in (None, "US") and (found := _US_ZIP.fullmatch(last)):
        return before, found[1], "US"
    if country in (None, "CA"):
        found = re.fullmatch(rf"(?i)(.*?)\s*\b({_CANADA_POSTAL.pattern})", part)
        # Three letters alone also start a British code. The whole code is only Canadian.
        if found and (country == "CA" or found[4] or not found[1] or region_code(found[1])):
            code = found[2].upper().replace(" ", "").replace("-", "")
            return found[1], f"{code[:3]} {code[3:]}".strip(), "CA"
    if country not in (None, "US", "CA") and re.search(r"\d", part):
        # 75001 Paris, Paris 75001 and London SW1A 1AA
        words = part.split()
        coded = [re.search(r"\d", word) is not None for word in words]
        names = [word for word, code in zip(words, coded, strict=True) if not code]
        codes = [word for word, code in zip(words, coded, strict=True) if code]
        return " ".join(names), " ".join(codes), country
    return None


_ACCENTS = "àáâãäåçèéêëìíîïñòóôõöùúûüýÿ"
_NO_ACCENTS = "aaaaaaceeeeiiiinooooouuuuyy"
# What translate() of a database does to a lower case text. The last three signs disappear.
LETTERS = (_ACCENTS + "-" + ".'\u2019", _NO_ACCENTS + " ")
_TO_PLAIN = str.maketrans(_ACCENTS + "-", _NO_ACCENTS + " ", ".'\u2019")


def plain_letters(text: str) -> str:
    """Small letters without accents, dots, hyphens and apostrophes."""
    return " ".join(unicodedata.normalize("NFC", text).lower().translate(_TO_PLAIN).split())


# Words that town names print whole or short, as in Port St. Lucie, Ft Worth and Mt. Vernon.
_SHORTENED = {"saint": "st", "mount": "mt", "fort": "ft"}
_WHOLE = {short: whole for whole, short in _SHORTENED.items()}
_ONE_WORD = {**_WHOLE, "saint": "st", "st": "st"}
_SHORT_WORD = re.compile(r"(?i)\b(saint|st|mount|mt|fort|ft)\b\.?(?=[ -]\w)")


@lru_cache(maxsize=65_536)
def fold(text: str) -> str:
    """City names print Saint as St and Fort as Ft, and add notes in brackets."""
    plain = plain_letters(re.sub(r"\([^)]*\)", " ", text))
    return _SHORT_WORD.sub(lambda word: _ONE_WORD.get(word[1], word[1]), plain)


def town_spellings(text: str) -> list[str]:
    """A town as it was typed and with its Saint, Mount or Fort in the other ways."""
    base = " ".join(text.replace("\u2019", "'").split())
    found = _SHORT_WORD.search(base)
    if found is None:
        return [base]
    whole = _WHOLE.get(found[1].lower(), found[1].lower())
    words = (whole.title(), f"{_SHORTENED[whole].title()}.", _SHORTENED[whole].title())
    return list(dict.fromkeys((base, *(_SHORT_WORD.sub(w, base, count=1) for w in words))))


@lru_cache(maxsize=65_536)
def same_name(text: str) -> str:
    """A name to compare. One table writes McLean and La Porte, the next Mc Lean and LAPORTE."""
    return re.sub(r"[\s,;]", "", fold(text))


def fold_county(text: str) -> str:
    return same_name(re.sub(r" (county|parish)$", "", fold(text)))


def spellings(text: str) -> list[str]:
    """The ways a table may print one city. Exact values let the publisher do the filtering."""
    base = " ".join(text.replace("\u2019", "'").split())
    forms = town_spellings(base)
    if found := re.fullmatch(r"(?i)(mc|la|le|de|du)( ?)([a-z].{2,})", base):
        # McLean, Mc Lean, La Porte and LaPorte. A capital or a blank shows where to split.
        if found[1].lower() == "mc" or found[2] or found[3][0].isupper() > base.isupper():
            forms += [f"{found[1]}{glue}{found[3]}" for glue in (" ", "")]
    forms += [form.replace("-", " ") for form in forms]
    forms += [without_accents(form) for form in forms]
    cased = [f for form in forms for f in (form, form.upper(), _title(form), form.lower())]
    return list(dict.fromkeys(cased))


def without_accents(text: str) -> str:
    split = unicodedata.normalize("NFKD", text)
    return "".join(letter for letter in split if not unicodedata.combining(letter))


def _title(text: str) -> str:
    return re.sub(r"(?<!['\u2019\w])\w", lambda m: m[0].upper(), text.lower())
