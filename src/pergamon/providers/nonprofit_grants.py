"""Grants found by who received them, from the grant lists inside Form 990 and 990-PF returns.

A return names the receivers of its giver, so one return cannot say who else gave to a food bank.
The Urban Institute posts every line of those lists as one Parquet file for each tax year. The two
newest years are about 120 MB. They are read once, cut down to the columns used here and kept, in
``PERGAMON_LAKEHOUSE_DIR`` or for as long as the program runs. DuckDB then answers in a second.

Gifts to private persons are left out.
"""

from __future__ import annotations

import asyncio
import re
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast
from xml.etree.ElementTree import Element, ParseError

from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import fromstring
from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.banks import US_STATES
from pergamon.company_names import WantedName, fold, name_words
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page
from pergamon.errors import InvalidOptions, UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitives import Award, Organization, Primitive
from pergamon.providers.bulk_files import Memory, read_pieces
from pergamon.providers.lakehouse import _import_duckdb, _sql_path

CAPABILITY = "grants.search"
PROVIDER = "nonprofit-filings"
HOST = "nccs-efile.s3.us-east-1.amazonaws.com"
_ROOT = f"https://{HOST}"
_HOME = "https://nccs.urban.org/nccs/catalogs/catalog-efile.html"
_MAX_FILE_BYTES = 400_000_000
_TIMEOUT_SECONDS = 120.0
_YEARS = 2  # Read when no year is named. The newest one is still filling up.
_MOST_ROWS = 100_000
_SHAPE = "3"  # Part of the file name. Raise it when the columns below change.
Facts = dict[str, JsonValue]
Giver = Literal["foundation", "charity"]
_EIN = re.compile(r"(?<!\d)(\d{2})[-\s]?(\d{7})(?!\d)")


def _ein(value: object) -> object:
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value).zfill(9)
    found = _EIN.search(value) if isinstance(value, str) else None
    return found[1] + found[2] if found else value


class GrantSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    """Find grants by receiver, place or purpose."""

    receiver: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description="Words in the name of the receiving organization, such as food bank.",
    )
    receiver_ein: str | None = Field(
        default=None,
        pattern=r"^\d{9}$",
        description="EIN of the receiver. Only charities state it, private foundations do not.",
    )
    state: str | None = Field(default=None, description="State of the receiver.")
    city: str | None = Field(
        default=None, min_length=2, max_length=60, description="City of the receiver."
    )
    zip_code: str | None = Field(default=None, pattern=r"^\d{5}$")
    purpose: str | None = Field(
        default=None,
        min_length=3,
        max_length=120,
        description="Words in the stated purpose, such as after school. Many givers write only "
        "general support.",
    )
    giver: str | None = Field(
        default=None, min_length=2, max_length=120, description="Words in the name of the giver."
    )
    giver_ein: str | None = Field(default=None, pattern=r"^\d{9}$")
    giver_type: Giver | None = Field(
        default=None,
        description="foundation is a private foundation (Form 990-PF). charity is any other "
        "nonprofit (Form 990), donor advised funds among them.",
    )
    min_amount: float | None = Field(default=None, ge=0, description="US dollars for one grant.")
    max_amount: float | None = Field(default=None, ge=0)
    tax_year: int | None = Field(
        default=None,
        ge=2015,
        le=2100,
        description="Year the giver's tax period began. Default is the two newest years. The first "
        "call for a year takes 10 to 40 seconds.",
    )
    group_by: Literal["grant", "giver", "receiver"] = Field(
        default="grant",
        description="giver adds up what each giver gave to the receivers that fit. receiver adds "
        "up what each receiver got.",
    )
    limit: int = Field(default=20, ge=1, le=200)
    offset: int = Field(default=0, ge=0, le=100_000)

    _eins = field_validator("receiver_ein", "giver_ein", mode="before")(_ein)

    @field_validator("state")
    @classmethod
    def check_state(cls, value: str | None) -> str | None:
        if value is None:
            return None
        code = US_STATES.get(" ".join(value.lower().split()), value.upper())
        if not re.fullmatch(r"[A-Z]{2}", code):
            raise ValueError(f"{value} is not a US state")
        return code

    @model_validator(mode="after")
    def check_filters(self) -> GrantSearch:
        names = (self.receiver, self.giver, self.purpose)
        if not any(
            (*names, self.receiver_ein, self.giver_ein, self.city, self.zip_code, self.state)
        ):
            raise ValueError("Name a receiver, a giver, a purpose or a place")
        if any(name and not name_words(name) for name in names):
            raise ValueError("A name or purpose has no letters or digits")
        if self.min_amount and self.max_amount and self.min_amount > self.max_amount:
            raise ValueError("min_amount is larger than max_amount")
        return self


@dataclass(frozen=True, slots=True)
class _Table:
    """One of the two grant lists. ``folder`` has a version at its end."""

    kind: Giver
    form: str
    folder: str
    file: str
    columns: dict[str, str]


_GIVER = {
    "giver_ein": "ORG_EIN",
    "giver": "concat_ws(' ', ORG_NAME_L1, ORG_NAME_L2)",
    "return_id": "OBJECTID",
    "return_url": "URL",
    "tax_year": "TAX_YEAR",
    "period_ended": "TAX_PERIOD_END_DATE",
    "sent": "RETURN_TIME_STAMP",
}
_CHARITY = "SI_02_GRANT_US_ORG_"
_FOUNDATION = "PF_15_G_PAID_"
TABLES = (
    _Table(
        "charity",
        "990 Schedule I",
        "efile_v",
        "SI-P02-T01-GRANTS-US-ORGS-GOVTS-",
        {
            "receiver": f"concat_ws(' ', {_CHARITY}NAME_L1, {_CHARITY}NAME_L2)",
            "receiver_ein": f"{_CHARITY}EIN",
            "address": f"concat_ws(' ', {_CHARITY}ADDR_L1, {_CHARITY}ADDR_L2)",
            "city": f"{_CHARITY}ADDR_CITY",
            "state": f"{_CHARITY}ADDR_STATE",
            "zip_code": f"{_CHARITY}ADDR_ZIP",
            "purpose": f"{_CHARITY}PURPOSE",
            "cash": f"{_CHARITY}AMT_CASH",
            "goods": f"{_CHARITY}AMT_NONCSH",
            "standing": f"{_CHARITY}IRC_SECTION",
            "relationship": "NULL",
        },
    ),
    _Table(
        "foundation",
        "990-PF",
        "efilepf_v",
        "PF-P15-T01-SUPPLEMENTARY-INFO-GRANT-PAID-",
        {
            "receiver": f"concat_ws(' ', {_FOUNDATION}RECIP_NAME_ORG_L1, "
            f"{_FOUNDATION}RECIP_NAME_ORG_L2)",
            "receiver_ein": "NULL",
            "address": f"concat_ws(' ', {_FOUNDATION}RECIP_ADDR_L1, {_FOUNDATION}RECIP_ADDR_L2)",
            "city": f"{_FOUNDATION}RECIP_ADDR_CITY",
            "state": f"{_FOUNDATION}RECIP_ADDR_STATE",
            "zip_code": f"{_FOUNDATION}RECIP_ADDR_ZIP",
            "purpose": f"{_FOUNDATION}PURPOSE",
            "cash": f"{_FOUNDATION}AMT",
            "goods": "NULL",
            "standing": f"{_FOUNDATION}RECIP_STAT",
            "relationship": f"{_FOUNDATION}RELATIONSHIP",
        },
    ),
)
_NO_NAME = "SEE |VARIOUS |SCHEDULE |LIST |ATTACHED |STATEMENT |REFER |PLEASE SEE |NONE $"
# A foundation marks a gift to a person with I. Many also mark organizations so by mistake, and
# some years lack the mark. So a name without any of these words is a person's where the mark or
# the purpose says so.
_FOR_A_PERSON = (
    "SCHOLARSHIP|TUITION|STUDENT |STUDENTS |INDIVIDUAL|FELLOWSHIP|MEDICAL EXPENSE|STIPEND"
)
_FIRM_WORDS = (
    "INC|FOUNDATION|CHURCH|SCHOOLS?|UNIVERSITY|COLLEGE|SOCIETY|ASSOCIATION|CENTER|CENTRE|FUND|CLUB|"
    "HOSPITAL|MUSEUM|COUNCIL|MINISTRIES|MINISTRY|OF|FOR|THE|HOUSE|COMMUNITY|NATIONAL|AMERICAN|"
    "TRUST|LEAGUE|LIBRARY|SERVICES|THEATRE|THEATER|PROJECT|ALLIANCE|NETWORK|BANK|CITY|COUNTY|"
    "ACADEMY|AID|ANIMAL|ARMY|ARTS|BALLET|CARE|CATHOLIC|CHARITIES|CHILDREN|CHILDRENS|CHRISTIAN|"
    "COALITION|CORPS|CROSS|DEPARTMENT|DEPT|FAMILIES|FIRE|FOOD|FOODBANK|GROUP|HABITAT|HEALTH|"
    "HOSPICE|HUMANE|INITIATIVE|INSTITUTE|INTERNATIONAL|JEWISH|KIDS|LLC|MISSION|MISSIONS|OPERA|"
    "ORCHESTRA|ORGANIZATION|PANTRY|PARTNERS|PARTNERSHIP|PROGRAM|PUBLIC|RESCUE|SHELTER|SYMPHONY|"
    "TEMPLE|UNITED|VETERANS|WOMEN|WOMENS|WORLD|YMCA|YOUTH|YWCA"
)
# Help that mostly goes to people. An organization can also get it, so it only counts beside a
# name in the shape of a person's and no word on the standing of the receiver.
_HELP = (
    "HARDSHIP|FINANCIAL AID|FINANCIAL ASSIST|EMERGENCY ASSIST|RENT |RENTAL ASSIST|LIVING EXP|"
    "BURIAL|FUNERAL|AWARD|PRIZE|EMPLOYEE|SCHOLAR"
)
_PERSON_SHAPE = "^( [A-Z]+){2,4} $"
_NEAR_THE_GIVER = "EMPLOYEE|RELATIVE|FRIEND|SPOUSE|WIDOW|STUDENT|INDIVIDUAL"


@dataclass(frozen=True, slots=True)
class _File:
    table: _Table
    year: int
    key: str
    changed: str
    size: int

    @property
    def name(self) -> str:
        stamp = re.sub(r"\D", "", self.changed)
        return f"grants-{self.table.kind}-{self.year}-{stamp}-{_SHAPE}.parquet"


@dataclass(frozen=True, slots=True)
class _Kept:
    file: _File
    path: Path
    rows: int
    newest: str  # The day the newest return in it was sent to the IRS.


def _words_sql(column: str) -> str:
    """The text as ``name_words`` reads it, with one space around every word."""
    plain = f"replace(upper(strip_accents(coalesce({column}, ''))), '&', ' AND ')"
    plain = f"regexp_replace({plain}, '[''’`.]', '', 'g')"
    return f"concat(' ', trim(regexp_replace({plain}, '[^A-Z0-9]+', ' ', 'g')), ' ')"


def _database(scratch: Path) -> Any:
    """DuckDB takes most of the memory it finds unless told otherwise."""
    con = _import_duckdb().connect()
    con.execute("SET memory_limit='500MB'; SET threads=4; SET preserve_insertion_order=false")
    con.execute(f"SET temp_directory='{_sql_path(scratch)}'")
    return con


def _cut_down(source: Path, target: Path, table: _Table) -> None:
    """Keep the newest return of each period, without gifts to persons and lines without a name."""
    duckdb = _import_duckdb()
    con = _database(source.parent)
    try:
        found = {
            row[0]
            for row in con.execute(
                f"SELECT name FROM parquet_schema('{_sql_path(source)}')"
            ).fetchall()
        }
        columns = {**_GIVER, **table.columns}
        for name in ("standing", "relationship"):  # Not in the file of every year.
            if columns[name] not in found:
                columns[name] = "NULL"
        needed = {
            name for text in columns.values() for name in re.findall(r"[A-Z][A-Z0-9_]{2,}", text)
        } - {"NULL"}
        if missing := needed - found:
            raise UpstreamError(f"The list of grants has no column {sorted(missing)[0]} now")
        picked = ", ".join(f"nullif(trim({text}), '') AS {name}" for name, text in columns.items())
        partial = target.with_suffix(".partial")
        con.execute(
            f"""
            COPY (
              WITH listed AS (SELECT {picked} FROM read_parquet('{_sql_path(source)}')),
              known AS (
                SELECT * EXCLUDE (sent, cash, goods, tax_year, period_ended, zip_code, return_id),
                  {_words_sql("receiver")} AS receiver_words,
                  {_words_sql("giver")} AS giver_words,
                  {_words_sql("purpose")} AS purpose_words,
                  coalesce(try_cast(cash AS DOUBLE), 0) + coalesce(try_cast(goods AS DOUBLE), 0)
                    AS amount,
                  try_cast(tax_year AS INTEGER) AS tax_year,
                  left(period_ended, 10) AS period_ended,
                  left(zip_code, 5) AS zip_code,
                  replace(return_id, 'OID-', '') AS return_id,
                  left(sent, 10) AS sent,
                  dense_rank() OVER (
                    PARTITION BY giver_ein, period_ended ORDER BY sent DESC, return_id DESC
                  ) AS copy
                FROM listed
              )
              SELECT * EXCLUDE (copy) FROM known
              WHERE copy = 1 AND receiver IS NOT NULL AND giver_ein IS NOT NULL
                AND NOT regexp_matches(
                  receiver_words,
                  '^ ({_NO_NAME})')
                AND (
                  regexp_matches(receiver_words, ' ({_FIRM_WORDS}) ')
                  OR NOT (
                    coalesce(upper(standing), '') IN ('I', 'INDIVIDUAL', 'INDIVIDUALS')
                    OR regexp_matches(purpose_words, ' ({_FOR_A_PERSON})')
                    OR (
                      receiver_ein IS NULL
                      AND regexp_matches(receiver_words, '{_PERSON_SHAPE}')
                      AND (
                        regexp_matches(upper(coalesce(relationship, '')), '{_NEAR_THE_GIVER}')
                        OR (
                          regexp_matches(purpose_words, ' ({_HELP})')
                          AND regexp_replace(upper(coalesce(standing, '')), '[^A-Z0-9]', '', 'g')
                            IN ('', 'NA', 'NONE', 'NC')
                        )
                      )
                    )
                  )
                )
            ) TO '{_sql_path(partial)}' (FORMAT PARQUET, COMPRESSION ZSTD)
            """
        )
        partial.replace(target)
    except duckdb.Error as exc:
        raise UpstreamError("The list of grants could not be read as a table") from exc
    finally:
        con.close()


def _measured(file: _File, path: Path) -> _Kept:
    con = _import_duckdb().connect()
    try:
        rows, newest = con.execute(
            f"SELECT count(*), max(sent) FROM read_parquet('{_sql_path(path)}')"
        ).fetchone()
    finally:
        con.close()
    if not rows:
        raise UpstreamError("The list of grants holds no grants")
    return _Kept(file, path, rows, str(newest))


def _where(options: GrantSearch) -> tuple[str, list[Any]]:
    parts: list[str] = []
    bound: list[Any] = []

    def add(sql: str, value: object) -> None:
        parts.append(sql)
        bound.append(value)

    for column, text in (
        ("receiver_words", options.receiver),
        ("giver_words", options.giver),
        ("purpose_words", options.purpose),
    ):
        for forms in WantedName(text).starts() if text else []:
            parts.append(f"({' OR '.join(f'{column} LIKE ?' for _ in forms)})")
            bound.extend(f"% {form}%" for form in forms)
    if options.receiver_ein:
        add("receiver_ein = ?", options.receiver_ein)
    if options.giver_ein:
        add("giver_ein = ?", options.giver_ein)
    if options.state:
        add("upper(state) = ?", options.state)
    if options.city:
        add("upper(strip_accents(city)) = ?", " ".join(fold(options.city).split()))
    if options.zip_code:
        add("zip_code = ?", options.zip_code)
    if options.min_amount is not None:
        add("amount >= ?", options.min_amount)
    if options.max_amount is not None:
        add("amount <= ?", options.max_amount)
    return " AND ".join(parts), bound


_ONE_GRANT = (
    "giver, giver_ein, giver_type, receiver, receiver_ein, address, city, state, zip_code, "
    "purpose, amount, tax_year, period_ended, standing, relationship, return_id, return_url"
)
# One row can stand for many grants. The newest and the largest of them are each picked whole and by
# every column that can differ, so the text of a row is the same on every read and never mixes two
# grants.
_WHOLE = ", ".join(
    f"{name}: {name}"
    for name in "receiver giver giver_type state purpose return_id return_url".split()
)
_ALL = (
    "sum(amount) AS amount, count(*) AS grants, max(amount) AS largest_grant, "
    "list(DISTINCT tax_year ORDER BY tax_year) AS tax_years, "
    f"max({{period: coalesce(period_ended, ''), size: amount, {_WHOLE}}}) AS newest, "
    f"max({{size: amount, period: coalesce(period_ended, ''), {_WHOLE}}}) AS largest, "
)
# What makes one row, what is counted over its grants, and what the row shows.
_BY_GIVER = (
    "giver_ein",
    "count(DISTINCT receiver_words) AS receivers",
    "newest.giver AS giver, key AS giver_ein, newest.giver_type AS giver_type, amount, grants, "
    "receivers, largest_grant, largest.receiver AS largest_to, "
    "largest.purpose AS largest_purpose, tax_years, newest.return_url AS return_url",
)
_COMMON = "ORDER BY period_ended DESC, amount DESC, receiver DESC, city DESC"
_BY_RECEIVER = (
    # Foundations give no EIN, so a name and a state stand for one receiver.
    "concat_ws('|', regexp_replace(receiver_words, '^ THE | INC $', ' '), upper(state))",
    f"mode(receiver {_COMMON}) AS receiver, max(receiver_ein) AS receiver_ein, "
    f"mode(city {_COMMON}) AS city, count(DISTINCT giver_ein) AS givers",
    "receiver, receiver_ein, city, newest.state AS state, amount, grants, givers, largest_grant, "
    "largest.giver AS largest_from, tax_years, largest.return_url AS return_url",
)


def _ask(
    kept: Sequence[_Kept], options: GrantSearch
) -> tuple[list[Facts], int, float, dict[str, int]]:
    """The page of rows, how many there are, and what all the grants add up to."""
    where, bound = _where(options)
    tables = " UNION ALL BY NAME ".join(
        f"SELECT *, '{one.file.table.kind}' AS giver_type "
        f"FROM read_parquet('{_sql_path(one.path)}')"
        for one in kept
    )
    con = _database(kept[0].path.parent / "spill")
    try:
        con.execute(f"CREATE TEMP TABLE fits AS SELECT * FROM ({tables}) WHERE {where}", bound)
        total_amount = con.execute("SELECT coalesce(sum(amount), 0) FROM fits").fetchone()[0]
        page = [options.limit, options.offset]
        if options.group_by == "grant":
            total = con.execute("SELECT count(*) FROM fits").fetchone()[0]
            asked = con.execute(
                f"SELECT {_ONE_GRANT} FROM fits ORDER BY amount DESC, receiver, giver_ein, "
                "return_id, purpose, address LIMIT ? OFFSET ?",
                page,
            )
        else:
            key, counted, shown = _BY_GIVER if options.group_by == "giver" else _BY_RECEIVER
            total = con.execute(f"SELECT count(DISTINCT {key}) FROM fits").fetchone()[0]
            # The page is chosen first, so only its grants are put in order.
            asked = con.execute(
                f"""
                WITH page AS (
                  SELECT {key} AS key, sum(amount) AS size FROM fits
                  GROUP BY ALL ORDER BY size DESC, key LIMIT ? OFFSET ?
                ),
                many AS (
                  SELECT key, {_ALL}{counted} FROM fits JOIN page ON {key} = key GROUP BY key
                )
                SELECT {shown} FROM many ORDER BY amount DESC, key
                """,
                page,
            )
        names = [column[0] for column in asked.description]
        rows = [
            {name: value for name, value in zip(names, row, strict=True) if value not in (None, "")}
            for row in asked.fetchall()
        ]
        years = dict(
            con.execute(
                "SELECT tax_year::VARCHAR, count(*) FROM fits GROUP BY 1 ORDER BY 1"
            ).fetchall()
        )
    finally:
        con.close()
    return rows, total, float(total_amount), years


class GrantTable:
    """The search over the lists. ``NonprofitFilingsAdapter`` offers it."""

    descriptor = CapabilityDescriptor(
        id=CAPABILITY,
        summary=(
            "Who gave grants to this organization, or which nonprofits in a city or state received "
            "grants for a purpose? Search every grant in Form 990 and 990-PF returns by receiver, "
            "place, purpose or giver, with the amount and tax year."
        ),
        input_model=GrantSearch,
    )

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._settings = settings
        self._http = http
        self._memory = Memory()
        self._one_by_one = asyncio.Lock()
        self._scratch: tempfile.TemporaryDirectory[str] | None = None

    # Files

    async def _list(self, prefix: str, **more: str) -> Element:
        result = await self._http.get(
            f"{_ROOT}/",
            params={"list-type": "2", "prefix": prefix, **more},
            allowed_hosts=(HOST,),
        )
        ensure_success(result, provider=PROVIDER)
        try:
            listing: Element = fromstring(result.content)
        except (ParseError, DefusedXmlException) as exc:
            raise UpstreamError("The Urban Institute sent a file list that is not XML") from exc
        for element in listing.iter():
            element.tag = element.tag.rpartition("}")[2]
        if listing.tag != "ListBucketResult" or listing.findtext("IsTruncated") == "true":
            raise UpstreamError("The Urban Institute did not send its whole list of files")
        return listing

    async def _files(self) -> dict[Giver, dict[int, _File]]:
        """The newest version of each list that has Parquet files, by tax year."""

        async def build() -> dict[Giver, dict[int, _File]]:
            folders = [
                folder.text or ""
                for folder in (await self._list("public/efile", delimiter="/")).findall(
                    "CommonPrefixes/Prefix"
                )
            ]
            found: dict[Giver, dict[int, _File]] = {}
            for table in TABLES:
                versions = sorted(
                    (
                        (int(match[1]), int(match[2]), folder)
                        for folder in folders
                        if (match := re.fullmatch(rf"public/{table.folder}(\d+)_(\d+)/", folder))
                    ),
                    reverse=True,
                )
                for _, _, folder in versions:
                    years = {}
                    listing = await self._list(f"{folder}{table.file}")
                    for item in listing.findall("Contents"):
                        key = item.findtext("Key") or ""
                        if match := re.search(r"-(\d{4})\.parquet$", key):
                            years[int(match[1])] = _File(
                                table,
                                int(match[1]),
                                key,
                                item.findtext("LastModified") or "",
                                int(item.findtext("Size") or 0),
                            )
                    if years:
                        found[table.kind] = years
                        break
                else:
                    raise UpstreamError("The Urban Institute no longer posts its lists of grants")
            return found

        return await self._memory.remember("files", build)

    def _folder(self) -> Path:
        if self._settings.lakehouse_dir:
            folder = self._settings.lakehouse_dir / "cache" / "grants"
            folder.mkdir(parents=True, exist_ok=True)
            return folder
        if self._scratch is None:
            self._scratch = tempfile.TemporaryDirectory(prefix="pergamon-grants-")
        return Path(self._scratch.name)

    async def _keep(self, file: _File) -> _Kept:
        async def build() -> _Kept:
            folder = self._folder()
            target = folder / file.name
            if not target.is_file():
                with tempfile.TemporaryDirectory(dir=folder) as scratch:
                    raw = Path(scratch) / "raw.parquet"
                    with raw.open("wb") as out:
                        async for piece in read_pieces(
                            self._http,
                            self._settings,
                            provider=PROVIDER,
                            url=f"{_ROOT}/{file.key}",
                            allowed_hosts=(HOST,),
                            max_bytes=_MAX_FILE_BYTES,
                            timeout_seconds=_TIMEOUT_SECONDS,
                        ):
                            out.write(piece.content)
                    async with self._one_by_one:  # Each takes up to half a gigabyte.
                        await asyncio.to_thread(_cut_down, raw, target, file.table)
                for old in folder.glob(f"grants-{file.table.kind}-{file.year}-*.parquet"):
                    if old != target:
                        old.unlink(missing_ok=True)
            return await asyncio.to_thread(_measured, file, target)

        return await self._memory.remember(file.name, build)

    # Search

    async def search(self, options: GrantSearch) -> AdapterResult:
        _import_duckdb()  # Say so before a long download.
        files = await self._files()
        kinds: list[Giver] = [options.giver_type] if options.giver_type else [*files]
        if options.receiver_ein and not options.giver_type:
            kinds = ["charity"]
        chosen = []
        for kind in kinds:
            years = files[kind]
            if options.tax_year is None:
                chosen += [years[year] for year in sorted(years)[-_YEARS:]]
            elif options.tax_year in years:
                chosen.append(years[options.tax_year])
            else:
                raise InvalidOptions(
                    f"The lists of grants cover the tax years {min(years)} to {max(years)}"
                )
        kept = await asyncio.gather(*map(self._keep, chosen))
        rows, total, amount, years_found = await asyncio.to_thread(_ask, kept, options)
        wanted = WantedName(options.receiver) if options.receiver else None
        if wanted and options.group_by != "giver":
            for row in rows:
                row["name_match"] = wanted.label(str(row.get("receiver") or ""))
        end = options.offset + len(rows)
        return AdapterResult(
            data={
                "group_by": options.group_by,
                {"grant": "grants", "giver": "givers", "receiver": "receivers"}[
                    options.group_by
                ]: cast(JsonValue, rows),
                "count": len(rows),
                "total": total,
                "amount_of_all": amount,
                "grants_by_tax_year": cast(JsonValue, years_found),
                "lists_read": [
                    {
                        "giver_type": one.file.table.kind,
                        "form": one.file.table.form,
                        "tax_year": one.file.year,
                        "grants": one.rows,
                        "newest_return": one.newest,
                    }
                    for one in kept
                ],
                "note": _note(options, bool(rows)),
            },
            primitives=[_primitive(row, options.group_by) for row in rows],
            source_urls=[_HOME, *(f"{_ROOT}/{one.file.key}" for one in kept)],
            page=Page(total=total, next_cursor=str(end) if rows and end < total else None),
            license="Public IRS records. No separate license was confirmed for this copy.",
            attribution="Internal Revenue Service, tables by the Urban Institute (NCCS)",
        )


def _note(options: GrantSearch, found: bool) -> str:
    parts = [] if found else ["No grant fits. Try fewer words, or leave out the place or purpose."]
    parts.append(
        "Givers report a grant up to 18 months after they paid it, and the newest tax year is not "
        "complete. Missing are gifts that look like help for a person, returns on paper, lists "
        "that a giver only attached, and the people behind a donor advised fund. A charity lists "
        "only grants over $5,000. amount adds money and goods."
    )
    if options.receiver_ein and options.giver_type != "foundation":
        parts.append("Private foundations give no EIN of a receiver. Search its name for them.")
    if options.receiver:
        parts.append(
            "Givers write a receiver's name in their own way. A name is a candidate and no proof, "
            "so check the city or the EIN."
        )
    if options.group_by == "receiver":
        parts.append("Receivers are joined by name and state, so one can still stand twice.")
    parts.append("return_url is the giver's whole return.")
    return " ".join(parts)


def _primitive(row: Facts, group: str) -> Primitive:
    amount = cast(float, row.get("amount") or 0)
    url = cast(str | None, row.get("return_url"))
    if group == "grant":
        ident = f"{row['return_id']}:{row['receiver']}:{amount:.0f}:{row.get('purpose', '')}"
        return Award(
            id=f"{PROVIDER}:grant:{ident}"[:300],
            provider=PROVIDER,
            title=f"{row['giver']} to {row['receiver']}",
            url=url,
            summary=f"{row.get('purpose') or 'Grant'}, from {row['giver']}",
            recipient_name=str(row["receiver"]),
            recipient_location=", ".join(str(row[key]) for key in ("city", "state") if row.get(key))
            or None,
            amount=amount,
            currency="USD",
            awarding_agency=str(row["giver"]),
            attributes={**row},
        )
    name = str(row["giver"] if group == "giver" else row["receiver"])
    ident = str(row["giver_ein"] if group == "giver" else f"{name}:{row.get('state')}")
    verb = "gave" if group == "giver" else "got"
    return Organization(
        id=f"{PROVIDER}:{group}:{ident}",
        provider=PROVIDER,
        title=name,
        name=name,
        url=url,
        summary=f"{name} {verb} ${amount:,.0f} in {row['grants']} grants.",
        attributes={**row},
    )
