"""Device makers, against a small stand-in for the openFDA search language."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import InvalidOptions, UpstreamError, UpstreamRateLimited
from pergamon.http import HttpGateway
from pergamon.providers.device_makers import _phone, build_adapters

Row = dict[str, Any]
MAKE = "Manufacture Medical Device"
CONTRACT = "Manufacture Medical Device for Another Party (Contract Manufacturer)"
STERILIZE = "Sterilize Medical Device for Another Party (Contract Sterilizer)"
MASK = ("FXX", "Mask, Surgical", "2", "General, Plastic Surgery")
GLOVE = ("LYY", "Latex Patient Examination Glove", "1", "General Hospital")
SCREW = ("HWC", "Screw, Fixation, Bone", "2", "Orthopedic")
PACER = ("DXY", "Implantable Pacemaker Pulse-Generator", "3", "Cardiovascular")
# Fields that only match in the exact letters published.
KEYWORDS = frozenset(
    "state_code iso_country_code product_code registration_number owner_operator_number zip_code "
    "status_code initial_importer_flag country_code device_class".split()
)


def listing(
    number: str,
    name: str,
    city: str,
    state: str,
    *devices: tuple[str, str, str, str],
    listed: str = "2020-01-02",
    country: str = "US",
    owner: tuple[str, str] | None = None,
    kinds: tuple[str, ...] = (MAKE,),
    brands: tuple[str, ...] = (),
    k: str = "",
    pma: str = "",
    importer: str = "N",
    correspondent: Row | None = None,
    agent: Row | None = None,
    zip_code: str = "",
) -> Row:
    firm, firm_number = owner or (name, f"9{number}")
    return {
        "proprietary_name": list(brands),
        "establishment_type": list(kinds),
        "registration": {
            "registration_number": number if number.isdigit() else "",
            "fei_number": f"30{number}" if number.isdigit() else "",
            "status_code": "1" if number.isdigit() else "5",
            "initial_importer_flag": importer,
            "reg_expiry_date_year": "2027",
            "name": name,
            "address_line_1": "1 Test Road",
            "address_line_2": "--",
            "city": city,
            "state_code": state,
            "iso_country_code": country,
            "zip_code": zip_code,
            "postal_code": "" if country == "US" else "ZZ9",
            "us_agent": agent or {},
            "owner_operator": {
                "firm_name": firm,
                "owner_operator_number": firm_number,
                "official_correspondent": correspondent or {},
                "contact_address": {
                    "address_1": "2 Head Office Way",
                    "address_2": "",
                    "city": city,
                    "state_code": state or "TW-NOTA",
                    "state_province": "",
                    "iso_country_code": country,
                    "postal_code": "73301",
                },
            },
        },
        "pma_number": pma,
        "k_number": k,
        "products": [
            {
                "product_code": code,
                "created_date": listed,
                "owner_operator_number": firm_number,
                "exempt": "",
                "openfda": {
                    "device_name": kind,
                    "medical_specialty_description": specialty,
                    "regulation_number": "",
                    "device_class": risk,
                },
            }
            for code, kind, risk, specialty in devices
        ],
    }


PERSON = {
    "first_name": "Robin",
    "middle_initial": "-",
    "last_name": "Example",
    "subaccount_company_name": "",
    "phone_number": "x-512-5550142-x",
}
AGENT = {
    "name": "Sam Sample",
    "business_name": "Sample Agents LLC",
    "bus_phone_area_code": "206",
    "bus_phone_num": "5550143",
    "bus_phone_extn": "7",
    "fax_area_code": "",
    "fax_num": "",
    "email_address": "sam@example.org",
    "address_line_1": "3 Agent Street",
    "address_line_2": "",
    "city": "Seattle",
    "state_code": "WA",
    "iso_country_code": "US",
    "zip_code": "98101",
    "postal_code": "",
}
LISTINGS = [
    listing("10001", "C.R. ZARD, INC.", "AUSTIN", "TX", MASK, brands=("Zarmask\x99", " "),
            correspondent=PERSON, k="K111111", zip_code="78701", listed="2026-11-20"),
    listing("10001", "C.R. ZARD, INC.", "AUSTIN", "TX", SCREW, MASK, kinds=(MAKE, CONTRACT),
            correspondent=PERSON, zip_code="78701"),
    listing("10002", "Zard Access Systems", "Austin", "TX", GLOVE, owner=("C. R. Zard, Inc.", "91"),
            kinds=(STERILIZE,), importer="Y", zip_code="78702", listed="2026-12-01"),
    listing("10003", "Quell and Sons Company", "South Austin", "TX", GLOVE, zip_code="79901"),
    listing("10004", "Quell & Daughters", "Austin", "MN", PACER, pma="P990001"),
    listing("10005", "Tessa Medi-Vision Co., Ltd.", "Austin Tainan", "", MASK, SCREW, country="TW",
            agent=AGENT, brands=("Tessa",)),
    listing("10006", "Orb SCHOLL'S Clinic", "St. Louis", "MO", GLOVE),
    listing("10007", "Orb Healthcare Diagnostics", "Munchen Bavaria", "", GLOVE, country="DE"),
    listing("new", "Fresh Start Devices", "Austin", "TX", GLOVE, owner=("Fresh Start", "77"),
            listed="2026-12-10"),
]  # fmt: skip


def clearance(number: str, applicant: str, name: str, day: str, **more: str) -> Row:
    return {
        "k_number": number,
        "applicant": applicant,
        "device_name": name,
        "decision_date": day,
        "date_received": "2026-06-01",
        "decision_code": "SESE",
        "decision_description": "Substantially Equivalent",
        "clearance_type": "Traditional",
        "third_party_flag": "N",
        "expedited_review_flag": "",
        "statement_or_summary": "Summary",
        "contact": "Robin  Example",
        "address_1": "1 Test Road",
        "address_2": "",
        "city": "Austin",
        "state": "TX",
        "country_code": "US",
        "zip_code": "78701",
        "postal_code": "78701",
        "product_code": "FXX",
        "advisory_committee_description": "Orthopedic",
        "openfda": {"device_name": "Mask, Surgical", "device_class": "2"},
        **more,
    }


CLEARED = [
    clearance("K260001", "Zard , Inc.", "Zarmask Two", "2026-10-05"),
    clearance("K260002", "Quell & Daughters", "Quell Screw", "2026-12-01", third_party_flag="Y"),
    clearance("DEN260003", "Tessa Co., Ltd.", "Tessa Scan", "2026-11-01", state="",
              country_code="TW", city="Taipei"),
]  # fmt: skip


def approval(number: str, change: str, applicant: str, day: str, code: str = "APPR") -> Row:
    return {
        "pma_number": number,
        "supplement_number": change,
        "applicant": applicant,
        "trade_name": "Pacer One",
        "generic_name": "Pacemaker",
        "decision_date": day,
        "date_received": "2026-01-05",
        "decision_code": code,
        "supplement_type": "30-Day Notice" if change else "",
        "supplement_reason": "Process Change" if change else "",
        "ao_statement": "Approval for the Pacer One.",
        "docket_number": "",
        "expedited_review_flag": "Y",
        "street_1": "4 Heart Lane",
        "street_2": "",
        "city": "Galway",
        "state": "",
        "zip": "H91",
        "zip_ext": "",
        "product_code": "DXY",
        "advisory_committee_description": "Cardiovascular",
        "openfda": {},
    }


APPROVED = [
    approval("P990001", "", "Quell Pacing", "2026-09-01"),
    approval("P990001", "S002", "Quell Pacing", "2026-12-02", "OK30"),
    approval("P880001", "", "Zard, Inc.", "1999-01-01", "APWD"),
]
Test = Callable[[Row], bool]


def _values(row: Any, path: list[str]) -> list[str]:
    if isinstance(row, list):
        return [value for item in row for value in _values(item, path)]
    if path:
        return _values(row[path[0]], path[1:]) if path[0] in row else []
    return [str(row)]


def _tokens(text: str) -> list[str]:
    return re.findall(r"\w+(?:[.']\w+)*", text.casefold())


def _wildcard(text: str) -> re.Pattern[str]:
    """An unquoted word, where a star is any run of signs and a backslash escapes the next one."""
    parts = re.findall(r"\\(.)|(\*)|(.)", text)
    return re.compile("".join(".*" if star else re.escape(a or b) for a, star, b in parts))


class _Search:
    """AND, OR, NOT, brackets, phrases, stars and ranges, as openFDA reads them."""

    def __init__(self, text: str) -> None:
        self.parts = re.findall(
            r'"(?:\\.|[^"\\])*"|\[[^\]]*\]|[():]|(?:\\.|[^\s():"\[\]\\])+', text
        )
        self.test = self._any(None)
        assert not self.parts, self.parts

    def _any(self, field: str | None) -> Test:
        tests = [self._all(field)]
        while self.parts and self.parts[0] == "OR":
            self.parts.pop(0)
            tests.append(self._all(field))
        return lambda row: any(test(row) for test in tests)

    def _all(self, field: str | None) -> Test:
        tests = [self._one(field)]
        while self.parts and self.parts[0] == "AND":
            self.parts.pop(0)
            tests.append(self._one(field))
        return lambda row: all(test(row) for test in tests)

    def _one(self, field: str | None) -> Test:
        part = self.parts.pop(0)
        if part == "NOT":
            test = self._one(field)
            return lambda row: not test(row)
        if part == "(":
            test = self._any(field)
            assert self.parts.pop(0) == ")"
            return test
        if self.parts and self.parts[0] == ":":
            self.parts.pop(0)
            return self._one(part)
        assert field, f"no field for {part}"
        return self._term(field, part)

    @staticmethod
    def _term(field: str, part: str) -> Test:
        exact = field.endswith(".exact")
        path = field.removesuffix(".exact").split(".")
        word = re.sub(r"\\(.)", r"\1", part[1:-1]) if part[0] == '"' else part

        def fits(value: str) -> bool:
            if part.startswith("["):
                low, high = part[1:-1].split(" TO ")
                return low <= value <= high
            star = part[0] != '"' and "*" in part
            if exact or path[-1] in KEYWORDS:
                return bool(_wildcard(part).fullmatch(value)) if star else value == word
            held, wanted = _tokens(value), _tokens(word)
            if star:
                return any(_wildcard(part.casefold()).fullmatch(token) for token in held)
            size = len(wanted)
            return any(held[i : i + size] == wanted for i in range(len(held) - size + 1))

        return lambda row: any(fits(value) for value in _values(row, path))


class Site:
    tables = {"registrationlisting": LISTINGS, "510k": CLEARED, "pma": APPROVED}

    def __init__(self, **tables: list[Row]) -> None:
        self.tables = {**self.tables, **tables}
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        asked = request.url.params
        limit, skip = int(asked["limit"]), int(asked.get("skip", 0))
        search = asked.get("search", "")
        if limit > 1000 or skip > 25_000 or not search.isascii():
            return httpx.Response(400, json={"error": {"code": "BAD_REQUEST"}})
        rows = self.tables[request.url.path.split("/")[-1].removesuffix(".json")]
        if search:
            test = _Search(search).test
            rows = [row for row in rows if test(row)]
        meta: Row = {"last_updated": "2026-12-14"}
        results: list[Row]
        if "count" in asked:
            path = asked["count"].removesuffix(".exact").split(".")
            counts = Counter(value for row in rows for value in set(_values(row, path)))
            results = [{"term": k, "count": n} for k, n in counts.most_common(limit)]
        else:
            if "sort" in asked:
                field, _, way = asked["sort"].partition(":")
                assert way == "desc"
                rows = sorted(rows, key=lambda r: max(_values(r, field.split("."))), reverse=True)
            results = rows[skip : skip + limit]
            meta["results"] = {"skip": skip, "limit": limit, "total": len(rows)}
        if not results:
            body = {"error": {"code": "NOT_FOUND", "message": "No matches found!"}}
            return httpx.Response(404, json=body)
        return httpx.Response(200, json={"meta": meta, "results": results})


async def _ask(
    settings: Settings, operation: str, site: Callable[..., httpx.Response] | None = None, **o: Any
) -> Any:
    http = HttpGateway(settings, transport=httpx.MockTransport(site or Site()), resolve_dns=False)
    try:
        return await call_adapter(build_adapters(settings, http)[0], operation, o)
    finally:
        await http.close()


async def _sites(settings: Settings, **options: Any) -> list[str]:
    data = (await _ask(settings, "establishments.search", **options)).data
    assert data["count"] == len(data["establishments"])
    return [row["registration_number"] for row in data["establishments"]]


async def test_one_site_with_all_its_published_facts(settings: Settings) -> None:
    result = await _ask(settings, "establishments.search", city="Austin, TX", limit=1)
    data = result.data
    assert (data["count"], data["total"], data["more_than_1000"]) == (1, 2, False)
    address = {"country": "US", "country_name": "United States"}
    url = "https://api.fda.gov/device/registrationlisting.json"
    assert data["establishments"][0] == {
        "name": "C.R. ZARD, INC.",
        "registration_number": "10001",
        "fei_number": "3010001",
        "registration_status": "Active",
        "registered_through": "2027",
        "initial_importer": False,
        "address": "1 Test Road",
        "city": "AUSTIN",
        "state": "TX",
        "zip": "78701",
        **address,
        "owner_operator": {
            "name": "C.R. ZARD, INC.",
            "number": "910001",
            "address": "2 Head Office Way",
            "city": "AUSTIN",
            "state": "TX",
            "zip": "73301",
            **address,
        },
        "official_correspondent": {
            "name": "Robin Example",
            "company": None,
            "phone": "512-555-0142",
        },
        "us_agent": None,
        "record_url": f"{url}?search=registration.registration_number:10001",
        "activities": [MAKE, CONTRACT],
        "listings": 2,
        "device_types": [
            {"name": "Mask, Surgical", "product_code": "FXX", "listings": 2},
            {"name": "Screw, Fixation, Bone", "product_code": "HWC", "listings": 1},
        ],
        "device_type_count": 2,
        "brand_names": ["Zarmask\u2122"],
        "brand_name_count": 1,
        "first_listed": "2020-01-02",
        "last_listed": "2026-11-20",
    }
    assert data["as_of"] == "2026-12-14"
    assert "do not mean that the FDA approved" in data["note"]
    assert "may name a person with a direct phone or email" in data["note"]
    assert "1 more listings belong to companies that still wait" in data["note"]
    assert (result.page.total, result.page.next_cursor) == (2, "1")
    item = result.primitives[0]
    assert (item.kind, item.id) == ("organization", "fda-device-registrations:10001")
    assert item.identifiers["fda_owner_operator_number"] == "910001"
    assert item.location == "AUSTIN, TX, United States"


async def test_a_site_abroad_names_its_us_agent(settings: Settings) -> None:
    data = (await _ask(settings, "establishments.search", country="Taiwan")).data
    row = data["establishments"][0]
    assert (row["zip"], row["state"], row["country_name"]) == ("ZZ9", None, "Taiwan")
    assert row["owner_operator"]["state"] is None
    assert row["official_correspondent"] is None
    agent = row["us_agent"]
    assert (agent["name"], agent["company"]) == ("Sam Sample", "Sample Agents LLC")
    assert (agent["phone"], agent["fax"]) == ("206-555-0143 ext. 7", None)
    assert (agent["email"], agent["zip"], agent["state"]) == ("sam@example.org", "98101", "WA")


@pytest.mark.parametrize(
    ("published", "clean"),
    [
        ("x-512-5550142-x", "512-555-0142"),
        ("1-512-5550142-x", "512-555-0142"),
        ("001-512-5550142-22", "512-555-0142 ext. 22"),
        ("92-314-5550142-x", "+92 314 5550142"),
        ("44-20-55501422-x", "+44 20 55501422"),
        ("", None),
        (None, None),
    ],
)
def test_phone(published: str | None, clean: str | None) -> None:
    assert _phone(published) == clean


@pytest.mark.parametrize(
    ("typed", "numbers"),
    [
        ("C.R. Zard", ["10001", "10002"]),
        ("C R Zard Inc", ["10001", "10002"]),
        ("cr zard", ["10001", "10002"]),
        ("Z\u00e1rd\u2122", ["10001", "10002"]),
        ("Quell and Sons", ["10003"]),
        ("The Quell & Sons Co.", ["10003"]),
        ("Quell and Daughters", ["10004"]),
        ("Medi Vision", ["10005"]),
        ("MediVision", ["10005"]),
        ("Medivision", []),
        ("Orb Scholls", ["10006"]),
        ("Orb Scholl's", ["10006"]),
        ("Orb Scholl\u2019s Clinic", ["10006"]),
        ("Orb Health Care", ["10007"]),
        ("Orb Diagnostics", ["10007"]),
        ("quelldaughters", ["10004"]),
    ],
)
async def test_names_people_type(settings: Settings, typed: str, numbers: list[str]) -> None:
    assert await _sites(settings, company=typed) == numbers


@pytest.mark.parametrize("typed", ["Orb Scholls", "Medi Vision", "cr zard", "Orb Health Care"])
async def test_another_spelling_is_an_exact_match(settings: Settings, typed: str) -> None:
    result = await _ask(settings, "establishments.search", company=typed)
    assert result.data["total"] and len(result.source_urls) == 4
    assert "Read " not in result.data["note"] and "No name has" not in result.data["note"]


async def test_a_looser_name_match_says_so(settings: Settings) -> None:
    data = (await _ask(settings, "establishments.search", company="Orb Diagnostics")).data
    assert "No name has Orb Diagnostics in one piece" in data["note"]
    data = (await _ask(settings, "establishments.search", company="quelldaughters")).data
    assert "Read quelldaughters as Quell & Daughters." in data["note"]
    data = (await _ask(settings, "establishments.search", company="Tesso Medi")).data
    assert data["total"] == 0 and data["establishments"] == []
    data = (await _ask(settings, "establishments.search", company="Quelk and Sons")).data
    assert "No company name in this table fits Quelk and Sons" in data["note"]
    assert "Names close to it are Quell and Sons Company" in data["note"]
    with pytest.raises(InvalidOptions):
        await _ask(settings, "establishments.search", company="&&")


@pytest.mark.parametrize(
    ("options", "numbers"),
    [
        ({"city": "Austin"}, ["10001", "10002", "10004", "10005"]),
        ({"city": "austin tx"}, ["10001", "10002"]),
        ({"city": "Austin TX"}, ["10001", "10002"]),
        ({"city": "Austin", "state": "Minnesota"}, ["10004"]),
        ({"city": "Austin", "country": "USA"}, ["10001", "10002", "10004"]),
        ({"city": "Austin, Taiwan"}, ["10005"]),
        ({"city": "Saint Louis"}, ["10006"]),
        ({"city": "M\u00fcnchen"}, ["10007"]),
        ({"city": "Munich", "country": "Germany"}, ["10007"]),
        ({"city": "Bavaria"}, ["10007"]),
        ({"country": "DE"}, ["10007"]),
        ({"zip": "787"}, ["10001", "10002"]),
        ({"zip": "78702"}, ["10002"]),
        ({"activity": "sterilize"}, ["10002"]),
        ({"activity": "contract_manufacture"}, ["10001"]),
        ({"activity": "import"}, ["10002"]),
        ({"product": "surgical masks"}, ["10001", "10005"]),
        ({"product": "patient gloves", "state": "TX"}, ["10002", "10003"]),
        ({"product": "Zarmask"}, ["10001"]),
        ({"product_code": "fxx"}, ["10001", "10005"]),
        ({"specialty": "Cardiovascular"}, ["10004"]),
        ({"device_class": 3}, ["10004"]),
        ({"since": "2026-11-20"}, ["10001", "10002"]),
        ({"since": "2026-11-01", "until": "2026-11-30"}, ["10001"]),
        ({"until": "2019-01-01"}, []),
        ({"registration_number": "10003"}, ["10003"]),
        ({"clearance_number": "k111111"}, ["10001"]),
        ({"clearance_number": "P990001"}, ["10004"]),
        ({"limit": 2, "offset": 2}, ["10003", "10004"]),
    ],
)
async def test_filters(settings: Settings, options: dict[str, Any], numbers: list[str]) -> None:
    assert await _sites(settings, **options) == numbers


async def test_sites_that_wait_for_a_number(settings: Settings) -> None:
    data = (await _ask(settings, "establishments.search", waiting=True)).data
    row = data["establishments"][0]
    assert (data["total"], row["name"]) == (1, "Fresh Start Devices")
    assert row["registration_number"] is None and row["fei_number"] is None
    assert row["registration_status"] == "Active, still waiting for a registration number"
    assert row["record_url"].endswith("owner_operator_number:77")
    assert "total, limit and offset count owners here" in data["note"]


async def test_an_empty_answer_says_why(settings: Settings) -> None:
    async def note(operation: str = "establishments.search", **options: Any) -> str:
        data = (await _ask(settings, operation, **options)).data
        assert data["total"] == 0
        return str(data["note"])

    said = await note(company="Quell", city="Austin", country="US", product="mask")
    assert "Without the company filter 2 records would fit" in said
    assert "Without the product filter 1 records would fit" in said
    said = await note("products.search", product="surgical glove", state="TX")
    assert "Its names with glove are Latex Patient Examination Glove" in said
    assert "Nothing in this table fits the filter." in await note(product_code="AAA")
    said = await note(city="Austinn")
    assert (
        "No address in this table is in the city Austinn" in said
        and "close to it are Austin" in said
    )
    said = await note(state="MN", specialty="Dental", device_class=1, activity="import")
    assert "Nothing fits even if you drop any one filter." in said


async def test_odd_words_are_reported(settings: Settings) -> None:
    data = (await _ask(settings, "products.search", product="medical devices")).data
    assert data["total"] == 9 and "medical devices covers every record" in data["note"]
    data = (await _ask(settings, "establishments.search", city="Austin, Ontario")).data
    assert "Ontario is not a state or country, so it was not used." in data["note"]
    with pytest.raises(InvalidOptions):
        await _ask(settings, "establishments.search", city="Austin, TX", state="MN")
    data = (await _ask(settings, "establishments.search", city="Bavaria")).data
    assert "Read the city Bavaria as Munchen Bavaria." in data["note"]


def _town(number: int, city: str, state: str = "", country: str = "US", name: str = "") -> Row:
    return listing(str(number), name or f"Site {number}", city, state, GLOVE, country=country)


TOWNS = Site(
    registrationlisting=[
        _town(30001, "S Plainfield", "NJ"),
        _town(30002, "SOUTH PLAINFIELD", "NJ"),
        _town(30003, "Plainfield", "NJ"),
        _town(30004, "Santa Fe Spgs", "CA"),
        _town(30005, "PALM BCH GDNS", "FL"),
        _town(30006, "Mc Lean", "VA"),
        _town(30007, "O Fallon", "MO"),
        _town(30008, "The Woodlands", "TX"),
        _town(30009, "WOODLAND", "WA"),
        _town(30010, "Woodlands Park Central Singapore", country="SG"),
        _town(30011, "LYON Auvergne-Rhone-Alpes", country="FR"),
        _town(30012, "BERLIN", country="DE"),
        _town(30013, "Berlin", "NJ"),
        _town(30014, "Mumbai Maharashtra", country="IN"),
        _town(30015, "Tbilisi", country="GE"),
        _town(30016, "Washington", "DC"),
        _town(30017, "WASHINGTON Sunderland", country="GB"),
        _town(30018, "Port Washington", "NY"),
        _town(30019, "Austin", "TX"),
        _town(30020, "HUMACAO", "PR"),
        _town(30021, "Dover", "DE"),
        _town(30022, "Gr\u00e4felfing Bavaria", country="DE"),
        _town(30023, "Duesseldorf North Rhine-Westphalia", country="DE"),
        _town(30024, "Toronto Ontario", country="CA"),
    ]
)


@pytest.mark.parametrize(
    ("options", "numbers"),
    [
        ({"city": "South Plainfield, NJ"}, ["30001", "30002"]),
        ({"city": "s. plainfield nj"}, ["30001", "30002"]),
        ({"city": "Plainfield, NJ"}, ["30003"]),
        ({"city": "Santa Fe Springs"}, ["30004"]),
        ({"city": "Palm Beach Gardens, FL"}, ["30005"]),
        ({"city": "McLean, VA"}, ["30006"]),
        ({"city": "O'Fallon, MO"}, ["30007"]),
        ({"city": "The Woodlands"}, ["30008"]),
        ({"city": "Lyons"}, []),
        ({"city": "Berlin, DE"}, ["30012"]),
        ({"city": "Berlin DE"}, ["30012"]),
        ({"city": "Berlin, NJ"}, ["30013"]),
        ({"city": "Dover, DE"}, ["30021"]),
        ({"city": "Mumbai, IN"}, ["30014"]),
        ({"city": "Mumbai, IN, India"}, ["30014"]),
        ({"city": "Mumbai IN", "country": "India"}, ["30014"]),
        ({"city": "Toronto, CA"}, ["30024"]),
        ({"city": "Toronto Canada"}, ["30024"]),
        ({"city": "Tbilisi, Georgia"}, ["30015"]),
        ({"city": "Washington D.C."}, ["30016"]),
        ({"city": "Washington, D.C."}, ["30016"]),
        ({"city": "Washington, District of Columbia"}, ["30016"]),
        ({"city": "Port Washington"}, ["30018"]),
        ({"city": "Austin Texas"}, ["30019"]),
        ({"country": "Puerto Rico"}, ["30020"]),
        ({"state": "PR"}, ["30020"]),
        ({"city": "Humacao, Puerto Rico"}, ["30020"]),
        ({"city": "Gr\u00e4felfing"}, ["30022"]),
        ({"city": "Graefelfing, Germany"}, ["30022"]),
        ({"city": "D\u00fcsseldorf"}, ["30023"]),
        ({"city": "Dusseldorf"}, ["30023"]),
    ],
)
async def test_cities_people_type(
    settings: Settings, options: dict[str, Any], numbers: list[str]
) -> None:
    data = (await _ask(settings, "establishments.search", TOWNS, **options)).data
    assert [row["registration_number"] for row in data["establishments"]] == numbers


async def test_a_city_read_another_way_says_so(settings: Settings) -> None:
    async def note(city: str, **options: Any) -> str:
        data = (await _ask(settings, "establishments.search", TOWNS, city=city, **options)).data
        return str(data["note"])

    said = await note("Berlin, DE")
    assert "No address is in Berlin, DE, so DE was read as the country Germany." in said
    assert "was read as" not in await note("Dover, DE")
    assert "IN was read as a province" not in await note("Mumbai, IN", country="IN")
    said = await note("Austin, MN")
    assert "in the city Austin, MN. Without MN 1 records would fit" in said
    assert "Cities close to it are LYON" in await note("Lyons")
    data = (await _ask(settings, "listings.rank", TOWNS, country="PR", group_by="state")).data
    assert [row["state"] for row in data["groups"]] == ["PR"]


async def test_the_short_forms_of_cities_stay_out_of_company_names(settings: Settings) -> None:
    rows = [_town(1, "Austin", "TX", name="S Orbit"), _town(2, "Austin", "TX", name="South Orbit")]
    site = Site(registrationlisting=[*rows, listing("10003", "South Orbit", "Austin", "TX", GLOVE)])
    data = (await _ask(settings, "establishments.search", site, company="South Orbit")).data
    assert [row["name"] for row in data["establishments"]] == ["South Orbit"] * 2


async def test_a_name_that_ends_in_s_is_not_cut_short(settings: Settings) -> None:
    names = ["Orbiter Corporation", "ORBITERS WATER", "Orbiter's Clinic", "Fielder Three"]
    site = Site(
        registrationlisting=[_town(40001 + i, "Austin", "TX", name=n) for i, n in enumerate(names)]
    )
    data = (await _ask(settings, "establishments.search", site, company="Orbiters")).data
    assert [row["name"] for row in data["establishments"]] == ["ORBITERS WATER", "Orbiter's Clinic"]
    data = (await _ask(settings, "establishments.search", site, company="Fielders")).data
    assert [row["name"] for row in data["establishments"]] == ["Fielder Three"]
    assert "No name has Fielders. These have fielder." in data["note"]


def _from_abroad(number: str, name: str, city: str, country: str, day: int) -> Row:
    return clearance(number, name, "Scan", f"2026-01-0{day}", city=city, country_code=country,
                     state="")  # fmt: skip


ACCENTS = Site(
    **{
        "510k": [
            _from_abroad("K1", "\u00d6rn Dental SE", "M\u00e5l\u00f8v", "DK", 9),
            _from_abroad("K2", "Oern Dental AG", "Maaloev", "DK", 8),
            _from_abroad("K3", "Orn Dental SE", "S\u00e3o Paulo", "BR", 7),
            _from_abroad("K4", "Olaf Horn Dental SE", "Sao Carlos Sul Paulo", "BR", 6),
            _from_abroad("K5", "Zard Inc", "Sao Paulo", "BR", 5),
            _from_abroad("K6", "Zard Inc", "Besan\u00e7on", "FR", 4),
        ],
        "pma": [
            {**approval("P1", "", "Quell", "2026-01-03"), "city": "B\u00fclach"},
            {**approval("P2", "", "Quell", "2026-01-02"), "city": "M\u00fcnchen"},
            {**approval("P3", "", "Quell", "2026-01-01"), "city": "Munich", "state": "ND"},
        ],
    }
)


@pytest.mark.parametrize(
    ("operation", "options", "numbers"),
    [
        ("clearances", {"company": "\u00d6rn Dental"}, ["K1", "K2", "K3"]),
        ("clearances", {"company": "Oern Dental"}, ["K1", "K2"]),
        ("clearances", {"company": "orn dental"}, ["K1", "K3"]),
        ("clearances", {"city": "M\u00e5l\u00f8v"}, ["K1", "K2"]),
        ("clearances", {"city": "Malov, Denmark"}, ["K1", "K2"]),
        ("clearances", {"city": "S\u00e3o Paulo"}, ["K3", "K5"]),
        ("clearances", {"city": "sao paulo"}, ["K3", "K5"]),
        ("clearances", {"city": "Besancon"}, ["K6"]),
        ("approvals", {"city": "B\u00fclach"}, ["P1"]),
        ("approvals", {"city": "Buelach, Switzerland"}, ["P1"]),
        ("approvals", {"city": "Munich"}, ["P2", "P3"]),
        ("approvals", {"city": "M\u00fcnchen, Germany"}, ["P2"]),
        ("approvals", {"city": "Munich, ND"}, ["P3"]),
    ],
)
async def test_names_published_with_accents(
    settings: Settings, operation: str, options: dict[str, Any], numbers: list[str]
) -> None:
    data = (await _ask(settings, f"{operation}.search", ACCENTS, **options)).data
    key = "clearance_number" if operation == "clearances" else "pma_number"
    assert [row[key] for row in data[operation]] == numbers


async def test_a_name_left_out_for_its_spelling_is_named(settings: Settings) -> None:
    data = (await _ask(settings, "clearances.search", ACCENTS, company="Orn Dental")).data
    assert "Names left out that may be the same are Oern Dental AG." in data["note"]


async def test_a_zip_is_american(settings: Settings) -> None:
    rows = [
        clearance("K1", "Zard Inc", "A", "2026-01-03", zip_code="10011"),
        clearance("K2", "Zard Inc", "B", "2026-01-02", zip_code="10011", country_code="JP"),
        clearance("K3", "Zard Inc", "C", "2026-01-01", zip_code="00969", country_code="PR"),
    ]
    site = Site(**{"510k": rows})
    for typed, numbers in (("100", ["K1"]), ("10011", ["K1"]), ("009", ["K3"])):
        data = (await _ask(settings, "clearances.search", site, zip=typed)).data
        assert [row["clearance_number"] for row in data["clearances"]] == numbers
    data = (await _ask(settings, "clearances.search", site, country="Puerto Rico")).data
    assert [row["clearance_number"] for row in data["clearances"]] == ["K3"]
    rows = [{**approval(f"P{n}", "", "Quell", "2026-01-01"), "zip": "10011"} for n in (1, 2)]
    rows[0]["state"] = "NY"
    data = (await _ask(settings, "approvals.search", Site(pma=rows), zip="100")).data
    assert [row["pma_number"] for row in data["approvals"]] == ["P1"]


async def test_everyday_device_words(settings: Settings) -> None:
    kinds = {
        "50001": "Prosthesis, Hip, Cemented",
        "50002": "Wheelchair, Mechanical",
        "50003": "System, X-Ray, Mobile",
        "50004": "Gas-Machine, Anesthesia",
        "50005": "Analyzer, Anesthesia",
    }
    rows = [
        listing(number, f"Site {number}", "Austin", "TX", ("AAA", kind, "1", "Dental"))
        for number, kind in kinds.items()
    ]
    rows.append(listing("50006", "Brander", "Austin", "TX", GLOVE, brands=("Hover Glove Pro",)))
    site = Site(registrationlisting=rows)

    async def ask(product: str) -> tuple[list[str], str]:
        data = (await _ask(settings, "products.search", site, product=product)).data
        found = [row["establishment"]["registration_number"] for row in data["products"]]
        return found, str(data["note"])

    assert (await ask("hip prostheses"))[0] == ["50001"]
    assert (await ask("wheel chairs"))[0] == ["50002"]
    assert (await ask("wheelchair"))[0] == ["50002"]
    for typed in ("xray", "x-ray", "X ray"):
        assert (await ask(typed))[0] == ["50003"]
    found, note = await ask("xray machine")
    assert found == ["50003"] and "so machine was left out" in note
    found, note = await ask("anesthesia machine")
    assert found == ["50004"] and "Without machine it is 2." in note
    assert "may come from two different devices on one listing" in note
    found, note = await ask("hover glove")
    assert found == ["50006"] and "only brands were matched" in note
    assert "Its names with glove are Latex Patient Examination Glove" in note


async def test_a_de_novo_decision_has_a_label(settings: Settings) -> None:
    row = clearance("DEN1", "Zard", "A", "2026-01-01", decision_code="DENG",
                    decision_description="Unknown")  # fmt: skip
    data = (await _ask(settings, "clearances.search", Site(**{"510k": [row]}))).data
    assert data["clearances"][0]["decision"] == "De Novo granted"


async def test_the_next_page_starts_where_this_one_ends(settings: Settings) -> None:
    result = await _ask(settings, "establishments.search", limit=2, offset=3)
    assert (result.data["total"], result.page.next_cursor) == (7, "5")
    result = await _ask(settings, "establishments.search", limit=4, offset=3)
    assert result.page.next_cursor is None
    data = (await _ask(settings, "establishments.search", offset=60)).data
    assert "offset is past the last of 7 sites" in data["note"]


async def test_quotes_in_a_published_name_are_escaped(settings: Settings) -> None:
    tube = ("ABC", 'Tube, 3" Wide \\ Long', "1", "General Hospital")
    site = Site(registrationlisting=[listing("10009", "Tube Works", "Austin", "TX", tube)])
    row = (await _ask(settings, "listings.rank", site)).data["groups"][0]
    assert (row["device_type"], row["establishments"]) == ('Tube, 3" Wide \\ Long', 1)


async def test_big_sites_are_read_in_parts(settings: Settings) -> None:
    rows = [LISTINGS[0]] * 1100 + [LISTINGS[2]] * 700 + [LISTINGS[3]] * 200 + [LISTINGS[4]] * 300
    site = Site(registrationlisting=rows)
    data = (await _ask(settings, "establishments.search", site)).data
    assert [row["listings"] for row in data["establishments"]] == [1100, 700, 300, 200]
    reads = [request.url.params["search"].count('"') // 2 for request in site.requests[1:]]
    assert reads == [1, 1, 2]
    assert "A site here has more than 1,000 listings" in data["note"]


async def test_a_low_count_loses_no_listings(settings: Settings) -> None:
    class Low(Site):
        """openFDA counts a value a little low when the list of values is long."""

        def __call__(self, request: httpx.Request) -> httpx.Response:
            reply = super().__call__(request)
            if "count" not in request.url.params or reply.status_code != 200:
                return reply
            body = reply.json()
            for row in body["results"]:
                row["count"] = row["count"] * 9 // 10
            return httpx.Response(200, json=body)

    rows = [LISTINGS[0]] * 450 + [LISTINGS[2]] * 400 + [LISTINGS[3]] * 300 + [LISTINGS[4]] * 210
    data = (await _ask(settings, "establishments.search", Low(registrationlisting=rows))).data
    assert sorted(row["listings"] for row in data["establishments"]) == [210, 300, 400, 450]
    assert "more than 1,000 listings" not in data["note"]
    rows = [listing(str(n), f"Site {n}", "Austin", "TX", GLOVE) for n in range(20_000, 20_003)]
    site = Low(registrationlisting=rows * 390)
    data = (await _ask(settings, "establishments.search", site)).data
    assert [row["listings"] for row in data["establishments"]] == [390, 390, 390]
    assert "more than 1,000 listings" not in data["note"]


async def test_the_cap_of_1000_values_is_not_hidden(settings: Settings) -> None:
    rows = [listing(str(n), f"Site {n}", "Austin", "TX", GLOVE) for n in range(10_000, 11_005)]
    site = Site(registrationlisting=rows)
    result = await _ask(settings, "establishments.search", site, limit=1)
    assert result.data["total"] is None and result.data["more_than_1000"] is True
    assert "More than 1,000 sites fit" in result.data["note"]
    assert result.page.next_cursor == "1"
    data = (await _ask(settings, "listings.rank", site, group_by="state")).data
    assert data["groups"][0]["establishments"] == 1000
    assert data["groups"][0]["establishments_is_a_minimum"] is True


async def test_products_newest_first(settings: Settings) -> None:
    site = Site()
    result = await _ask(settings, "products.search", site, company="C.R. Zard", limit=2)
    data = result.data
    assert (data["count"], data["total"], result.page.next_cursor) == (2, 3, "2")
    assert [row["establishment"]["registration_number"] for row in data["products"]] == [
        "10002",
        "10001",
    ]
    row = data["products"][1]
    assert row["brand_names"] == ["Zarmask\u2122"] and row["clearance_number"] == "K111111"
    assert row["devices"] == [
        {
            "device_type": "Mask, Surgical",
            "product_code": "FXX",
            "device_class": "2",
            "specialty": "General, Plastic Surgery",
            "regulation_number": None,
            "listed_on": "2026-11-20",
        }
    ]
    assert row["activities"] == [MAKE]
    assert row["establishment"]["official_correspondent"]["name"] == "Robin Example"
    item = result.primitives[1]
    assert (item.kind, item.name, item.brand) == ("product", "Zarmask\u2122", "Zarmask\u2122")
    assert item.published_at and item.published_at.date().isoformat() == "2026-11-20"
    assert len({item.id for item in result.primitives}) == 2
    assert site.requests[-1].url.params["sort"] == "products.created_date:desc"
    second = await _ask(settings, "products.search", company="C.R. Zard", limit=2, offset=2)
    assert second.data["count"] == 1 and second.page.next_cursor is None
    past = (await _ask(settings, "products.search", company="C.R. Zard", offset=50)).data
    assert past["total"] == 3 and "offset is past the last of 3 records" in past["note"]


async def test_rank_counts_listings_and_sites(settings: Settings) -> None:
    result = await _ask(settings, "listings.rank", limit=2)
    assert [
        (row["device_type"], row["listings"], row["establishments"])
        for row in result.data["groups"]
    ] == [("Latex Patient Examination Glove", 5, 4), ("Mask, Surgical", 3, 2)]
    assert result.data["groups"][0]["establishments_is_a_minimum"] is False
    assert "not always the order by makers" in result.data["note"]
    assert result.page.next_cursor == "2" and result.data["total"] == 4
    assert result.primitives[0].value == 5
    data = (await _ask(settings, "listings.rank", group_by="state")).data
    assert [row["state"] for row in data["groups"]] == ["TX", "MN", "MO"]
    assert "2 listings are outside the USA" in data["note"]
    data = (await _ask(settings, "listings.rank", group_by="country", product="mask")).data
    assert [(row["country_name"], row["listings"]) for row in data["groups"]] == [
        ("United States", 2),
        ("Taiwan", 1),
    ]
    data = (await _ask(settings, "listings.rank", group_by="activity", offset=9)).data
    assert data["groups"] == [] and "offset is past the last of 3 groups" in data["note"]


async def test_clearances(settings: Settings) -> None:
    result = await _ask(settings, "clearances.search", since="2026-10-01")
    data = result.data
    assert [row["clearance_number"] for row in data["clearances"]] == [
        "K260002",
        "DEN260003",
        "K260001",
    ]
    row = data["clearances"][2]
    assert (row["company"], row["contact"]) == ("Zard, Inc.", "Robin Example")
    assert (row["kind"], row["decision"]) == ("510(k)", "Substantially Equivalent")
    assert (row["device_type"], row["device_class"]) == ("Mask, Surgical", "2")
    assert (row["third_party_review"], row["expedited"]) == (False, False)
    assert row["record_url"].endswith("510k.json?search=k_number:K260001")
    assert data["clearances"][0]["third_party_review"] is True
    assert "It is not FDA approval" in data["note"]
    item = result.primitives[0]
    assert (item.kind, item.entity_name, item.form_type) == (
        "filing",
        "Quell & Daughters",
        "510(k)",
    )
    assert item.filed_at and item.filed_at.date().isoformat() == "2026-06-01"


@pytest.mark.parametrize(
    ("options", "numbers"),
    [
        ({"de_novo": True}, ["DEN260003"]),
        ({"clearance_number": "k260001"}, ["K260001"]),
        ({"company": "Zard Inc"}, ["K260001"]),
        ({"product": "screws"}, ["K260002"]),
        ({"product": "surgical mask", "until": "2026-10-31"}, ["K260001"]),
        ({"state": "Texas"}, ["K260002", "K260001"]),
        ({"country": "Taiwan"}, ["DEN260003"]),
        ({"city": "Austin", "limit": 1}, ["K260002"]),
    ],
)
async def test_clearance_filters(
    settings: Settings, options: dict[str, Any], numbers: list[str]
) -> None:
    data = (await _ask(settings, "clearances.search", **options)).data
    assert [row["clearance_number"] for row in data["clearances"]] == numbers


async def test_approvals_leave_out_changes(settings: Settings) -> None:
    result = await _ask(settings, "approvals.search")
    rows = result.data["approvals"]
    assert [row["pma_number"] for row in rows] == ["P990001", "P880001"]
    assert [row["decision"] for row in rows] == ["Approved", "Approval later withdrawn"]
    assert (rows[0]["kind"], rows[0]["expedited"]) == ("PMA approval", True)
    assert (rows[0]["address"], rows[0]["zip"]) == ("4 Heart Lane", "H91")
    assert rows[0]["approval_statement"] == "Approval for the Pacer One."
    assert "Set include_changes to true" in result.data["note"]
    assert "decision is blank" not in result.data["note"]
    result = await _ask(
        settings, "approvals.search", company="Quell", include_changes=True, city="Galway, Ireland"
    )
    rows = result.data["approvals"]
    assert [row["supplement_number"] for row in rows] == ["S002", None]
    assert (rows[0]["change_type"], rows[0]["change_reason"]) == ("30-Day Notice", "Process Change")
    assert rows[0]["decision"] is None and rows[0]["decision_code"] == "OK30"
    assert "decision is blank when this source gives no meaning" in result.data["note"]
    assert "This table has no country" in result.data["note"]
    assert [item.id for item in result.primitives] == [
        "fda-device-registrations:P990001S002",
        "fda-device-registrations:P990001",
    ]
    data = (await _ask(settings, "approvals.search", until="1999-12-31")).data
    assert [row["pma_number"] for row in data["approvals"]] == ["P880001"]
    data = (await _ask(settings, "approvals.search", pma_number="p880001")).data
    assert [row["pma_number"] for row in data["approvals"]] == ["P880001"]


@pytest.mark.parametrize(
    ("operation", "options"),
    [
        ("establishments.search", {"limit": 26}),
        ("establishments.search", {"offset": 1000}),
        ("establishments.search", {"state": "Ontario"}),
        ("establishments.search", {"country": "Germny"}),
        ("establishments.search", {"state": "TX", "country": "Canada"}),
        ("establishments.search", {"zip": "78701-1234"}),
        ("establishments.search", {"since": "2026-02-01", "until": "2026-01-01"}),
        ("establishments.search", {"surprise": 1}),
        ("products.search", {"limit": 101}),
        ("products.search", {"offset": 25_001}),
        ("listings.rank", {"limit": 26}),
        ("clearances.search", {"clearance_number": 'K1" OR x'}),
        ("approvals.search", {"country": "Ireland"}),
        ("clearances.search", {"zip": "10115", "country": "Germany"}),
        ("establishments.search", {"country": "Puerto Rico", "state": "TX"}),
    ],
)
async def test_bad_options(settings: Settings, operation: str, options: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        await _ask(settings, operation, **options)


async def test_the_key_stays_out_of_the_sources(settings: Settings) -> None:
    keyed = settings.model_copy(update={"openfda_api_key": "secret-key"})
    site = Site()
    result = await _ask(keyed, "clearances.search", site)
    assert site.requests[0].url.params["api_key"] == "secret-key"
    assert result.source_urls and "secret-key" not in str(result.model_dump())
    assert result.source_urls[0].startswith("https://api.fda.gov/device/510k.json?limit=10")


async def test_upstream_trouble_is_not_an_empty_answer(settings: Settings) -> None:
    def reply(status: int, **more: Any) -> Callable[[httpx.Request], httpx.Response]:
        return lambda _: httpx.Response(status, **more)

    with pytest.raises(UpstreamRateLimited, match="PERGAMON_OPENFDA_API_KEY"):
        await _ask(settings, "clearances.search", reply(429, headers={"Retry-After": "0"}, json={}))
    with pytest.raises(UpstreamError):
        await _ask(settings, "clearances.search", reply(404, json={"error": {"code": "MOVED"}}))
    with pytest.raises(UpstreamError):
        await _ask(settings, "clearances.search", reply(400, json={"error": {}}))
    with pytest.raises(UpstreamError):
        await _ask(settings, "clearances.search", reply(200, json={"meta": {}}))


def test_every_operation_has_a_question_and_a_mapping(settings: Settings) -> None:
    adapter = build_adapters(settings, HttpGateway(settings))[0]
    ids = {capability.id for capability in adapter.descriptor.capabilities}
    assert adapter.primitive_capabilities() == ids and len(ids) == 5
    assert all(c.summary.endswith("?") for c in adapter.descriptor.capabilities)
    assert "could not open those pages" in adapter.descriptor.license
