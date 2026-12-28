from __future__ import annotations

import csv
import io
import re
import zipfile
from datetime import UTC, datetime

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import InvalidOptions, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers import cms_owners
from pergamon.providers.bulk_files import Memory
from pergamon.providers.cms_owners import (
    _CHANGE_COLUMNS,
    _CHANGE_OWNER_COLUMNS,
    _CHANGE_OWNERS,
    _CHANGES,
    _ENROLLMENT_COLUMNS,
    _ENROLLMENTS,
    _NURSING_ORG_TYPES,
    _ORG_TYPES,
    _OWNER_COLUMNS,
    _OWNERS,
    _PARTY_ROLE_COLUMNS,
    _ROLE_OF,
    _SERVICE_CODES,
    _SERVICE_COLUMNS,
    build_adapters,
)

OAK, ELM, PINE = "O20200101000001", "O20200101000002", "O20200101000003"
SNF_OWNERS = _OWNERS["nursing_home"].uuid
SNF_PLACES = _ENROLLMENTS["nursing_home"].uuid
SNF_CHANGES = _CHANGES["nursing_home"].uuid
FILES = "https://data.cms.gov/files"


def place(enrollment, ccn, **over):
    return dict.fromkeys(
        (*_ENROLLMENT_COLUMNS, "NURSING HOME PROVIDER NAME", "TELEPHONE NUMBER"), ""
    ) | {
        "ENROLLMENT ID": enrollment,
        "ENROLLMENT STATE": "TX",
        "PROVIDER TYPE TEXT": "PART A PROVIDER - SKILLED NURSING FACILITY",
        "NPI": f"1000000{ccn[-3:]}",
        "MULTIPLE NPI FLAG": "N",
        "CCN": ccn,
        "ASSOCIATE ID": "9000000001",
        "ORGANIZATION NAME": "OAK STREET OPERATIONS LLC",
        "INCORPORATION DATE": "1969-09-01",
        "INCORPORATION STATE": "DE",
        "ORGANIZATION TYPE STRUCTURE": "LLC",
        "PROPRIETARY NONPROFIT": "P",
        "AFFILIATION ENTITY NAME": "",
        "AFFILIATION ENTITY ID": "",
        "ADDRESS LINE 1": "100 OAK ST",
        "CITY": "SAINT JO",
        "STATE": "TX",
        "ZIP CODE": "762650001",
        **over,
    }


PLACES = [
    place(
        OAK,
        "675001",
        **{
            "DOING BUSINESS AS NAME": "ST. MARY'S CARE CENTER",
            "NURSING HOME PROVIDER NAME": "ST MARY'S CARE CENTER OF ST JO",
            "AFFILIATION ENTITY NAME": "THE EXAMPLE GROUP",
            "AFFILIATION ENTITY ID": "507",
        },
    ),
    place(
        ELM,
        "675002A",
        **{
            "ORGANIZATION NAME": "ELM HEALTHCARE INC",
            "DOING BUSINESS AS NAME": "ELM CARE HOME",
            "CITY": "WACO",
            "ZIP CODE": "76701",
        },
    ),
    place(
        PINE,
        "365003",
        **{
            "ORGANIZATION NAME": "PINE COUNTY HOSPITAL DISTRICT",
            "DOING BUSINESS AS NAME": "PRIMROSE MANOR",
            "STATE": "OH",
            "ENROLLMENT STATE": "KY",
            "CITY": "DAYTON",
            "PROPRIETARY NONPROFIT": "D",
            "INCORPORATION DATE": "",
        },
    ),
]


def owner(enrollment, pac_id, code, text, **over):
    return dict.fromkeys((*_OWNER_COLUMNS, *_NURSING_ORG_TYPES), "") | {
        "ENROLLMENT ID": enrollment,
        "ORGANIZATION NAME": next(
            p["ORGANIZATION NAME"] for p in PLACES if p["ENROLLMENT ID"] == enrollment
        ),
        "ASSOCIATE ID - OWNER": pac_id,
        "ASSOCIATE ID": "9000000001",
        "TYPE - OWNER": "O",
        "ROLE CODE - OWNER": code,
        "ROLE TEXT - OWNER": text,
        "ASSOCIATION DATE - OWNER": "2022-07-01",
        **over,
    }


def company(enrollment, pac_id, code, text, name, **over):
    flags = dict.fromkeys((*_ORG_TYPES, *_NURSING_ORG_TYPES), "N")
    return owner(
        enrollment,
        pac_id,
        code,
        text,
        **{
            **flags,
            "ORGANIZATION NAME - OWNER": name,
            "ADDRESS LINE 1 - OWNER": "1 MAIN ST",
            "ADDRESS LINE 2 - OWNER": "STE 5",
            "CITY - OWNER": "PLANO",
            "STATE - OWNER": "TX",
            "ZIP CODE - OWNER": "750240001",
            **over,
        },
    )


def person(enrollment, pac_id, code, text, first, last, **over):
    return owner(
        enrollment,
        pac_id,
        code,
        text,
        **{
            "TYPE - OWNER": "I",
            "FIRST NAME - OWNER": first,
            "LAST NAME - OWNER": last,
            **over,
        },
    )


ZIP_OWNER = "ZIP CODE - OWNER"
INDIRECT = "5% OR GREATER INDIRECT OWNERSHIP INTEREST"
DIRECT = "5% OR GREATER DIRECT OWNERSHIP INTEREST"
OWNERS = [
    person(
        OAK,
        "100",
        "41",
        "CORPORATE DIRECTOR",
        "PAT",
        "O'EXAMPLE",
        **{"TITLE - OWNER": "BOARD MEMBER", "PERCENTAGE OWNERSHIP": "0"},
    ),
    company(
        OAK,
        "200",
        "35",
        INDIRECT,
        "THE EXAMPLE GROUP, INC.",
        **{
            "PERCENTAGE OWNERSHIP": "62.5",
            "PRIVATE EQUITY COMPANY - OWNER": "Y",
            "CORPORATION - OWNER": "Y",
            "OTHER TYPE TEXT - OWNER": "CHAIN",
            "DOING BUSINESS AS NAME - OWNER": "EXAMPLE NURSING HOMES",
        },
    ),
    company(OAK, "201", "34", DIRECT, "OAK HOLDINGS LLC", **{"PERCENTAGE OWNERSHIP": "100"}),
    company(ELM, "202", "72", "ADP OF THE SNF", "", **{"PRIVATE EQUITY COMPANY - OWNER": "Y"}),
    company(ELM, "200", "43", "OPERATIONAL/MANAGERIAL CONTROL", "THE EXAMPLE GROUP INC"),
    company(ELM, "203", "34", DIRECT, "NONEXAMPLED PARTNERS LLC", **{"REIT - OWNER": ""}),
    person(PINE, "101", "40", "CORPORATE OFFICER", "SAM", "PLACEHOLDER", **{}),
    person(PINE, "102", "99", "NEW ROLE", "SAMUEL", "PLACEHOLDERS", **{}),
]


def change(buyer_id, seller_id, day, code="CH", **over):
    return dict.fromkeys(_CHANGE_COLUMNS, "") | {
        "ENROLLMENT ID - BUYER": buyer_id,
        "ENROLLMENT STATE - BUYER": "TX",
        "PROVIDER TYPE TEXT - BUYER": "PART A PROVIDER - SKILLED NURSING FACILITY",
        "ASSOCIATE ID - BUYER": "9000000001",
        "MULTIPLE NPI FLAG - BUYER": "Y",
        "NPI - BUYER": "1000000001",
        "CCN - BUYER": "675001",
        "ORGANIZATION NAME - BUYER": "OAK STREET OPERATIONS LLC",
        "CHOW TYPE CODE": code,
        "CHOW TYPE TEXT": {
            "CH": "CHANGE OF OWNERSHIP",
            "AM": "ACQUISITION/MERGER",
            "CO": "CONSOLIDATION",
        }[code],
        "EFFECTIVE DATE": day,
        "ENROLLMENT ID - SELLER": seller_id,
        "ENROLLMENT STATE - SELLER": "NJ",
        "PROVIDER TYPE TEXT - SELLER": "PART A PROVIDER - SKILLED NURSING FACILITY",
        "NPI - SELLER": "1000000009",
        "ASSOCIATE ID - SELLER": "9000000009",
        "MULTIPLE NPI FLAG - SELLER": "N",
        "CCN - SELLER": "675009",
        "ORGANIZATION NAME - SELLER": "OLD OWNER CORP",
        **over,
    }


GONE = "O20190101000009"
CHANGES = [
    change(GONE, "O1", "2023-02-01", **{"ENROLLMENT STATE - BUYER": "OH"}),
    change(OAK, "O2", "2025-08-01"),
    change(
        ELM,
        "O3",
        "2024-12-31",
        "AM",
        **{
            "ORGANIZATION NAME - BUYER": "ELM HEALTHCARE INC",
            "DOING BUSINESS AS NAME - SELLER": "WILLOW HOME",
            "CCN - SELLER": "",
        },
    ),
]


def csv_file(rows, encoding="utf-8"):
    out = io.StringIO()
    writer = csv.DictWriter(out, list(rows[0]))
    writer.writeheader()
    writer.writerows(rows)
    return out.getvalue().encode(encoding)


def zip_file(**members):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for name, content in members.items():
            archive.writestr(f"{name}_2026.09.29.csv", content)
    return out.getvalue()


class Cms:
    """Acts like the CMS data service, which ignores a filter it does not understand."""

    def __init__(self, **tables):
        self.tables = {SNF_OWNERS: OWNERS, SNF_PLACES: PLACES, SNF_CHANGES: CHANGES} | tables
        # The files beside every table, by file name.
        self.files: dict[str, bytes] = {}
        self.requests: list[httpx.Request] = []
        self.status = 200
        self.release_status = 200
        self.ignore_filters = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "data.cms.gov"
        self.requests.append(request)
        if request.url.path.startswith("/files/"):
            return httpx.Response(200, content=self.files[request.url.path.split("/")[-1]])
        path = request.url.path.removeprefix("/data-api/v1/")
        if path.startswith("dataset-resources/"):
            files = [
                {"name": "Data Dictionary", "downloadURL": "https://data.cms.gov/a/Dictionary.pdf"},
                {
                    "name": "SNF Nov 2026",
                    "downloadURL": "https://data.cms.gov/a/SNF_All_Owners_2026.11.12.csv",
                },
            ]
            files += [{"name": n, "downloadURL": f"{FILES}/{n}"} for n in self.files]
            return httpx.Response(self.release_status, json={"data": files})
        if self.status != 200:
            return httpx.Response(self.status, text="down")
        rows = self.tables[path.split("/")[1]]
        params = dict(request.url.params)
        kept = rows if self.ignore_filters else [r for r in rows if self._keeps(r, params)]
        if path.endswith("/stats"):
            return httpx.Response(200, json={"found_rows": len(kept), "total_rows": len(rows)})
        start = int(params["offset"])
        page = kept[start : start + int(params["size"])]
        if columns := params.get("column"):
            page = [{c: r[c] for c in columns.split(",") if c in r} for r in page]
        return httpx.Response(200, json=page)

    @staticmethod
    def _keeps(row, params) -> bool:
        groups = {
            found[1]
            for key in params
            if (found := re.fullmatch(r"filter\[(\w+)\]\[group\].*", key))
        }
        results: dict[str, list[bool]] = {}
        for key, column in params.items():
            if not (found := re.fullmatch(r"filter\[(\w+)\]\[condition\]\[path\]", key)):
                continue
            base = f"filter[{found[1]}][condition]"
            if column not in row:
                continue
            values = [v.upper() for k, v in params.items() if k.startswith(f"{base}[value]")]
            operator = params[f"{base}[operator]"]
            text = row[column].upper()
            passed = {
                "=": text == values[0],
                "IN": text in values,
                # CMS reads an underscore as any one character.
                "CONTAINS": re.search(re.escape(values[0]).replace("_", "."), text) is not None,
            }[operator]
            results.setdefault(params.get(f"{base}[memberOf]", found[1]), []).append(passed)
        return all(any(r) if name in groups else all(r) for name, r in results.items())

    def read(self, name: str) -> int:
        return sum(request.url.path.endswith(f"/{name}") for request in self.requests)

    def sent(self, uuid: str) -> list[dict[str, str]]:
        return [dict(r.url.params) for r in self.requests if r.url.path.endswith(f"/{uuid}/data")]


@pytest.fixture
def cms() -> Cms:
    return Cms()


def connector(cms: Cms, settings: Settings):
    http = HttpGateway(settings, transport=httpx.MockTransport(cms), resolve_dns=False)
    return build_adapters(settings, http)[0]


async def owners(cms, settings, **options):
    options = {"facility_type": "nursing_home", **options}
    return await call_adapter(connector(cms, settings), "owners.search", options)


async def changes(cms, settings, **options):
    options = {"facility_type": "nursing_home", **options}
    return await call_adapter(connector(cms, settings), "ownership_changes.search", options)


async def facilities(cms, settings, **options):
    options = {"facility_type": "nursing_home", **options}
    return await call_adapter(connector(cms, settings), "facilities.search", options)


async def parties(cms, settings, **options):
    return await call_adapter(connector(cms, settings), "service_parties.search", options)


def test_describes_four_typed_capabilities(cms, settings):
    adapter = connector(cms, settings)
    ids = {capability.id for capability in adapter.descriptor.capabilities}
    assert ids == adapter.primitive_capabilities()
    assert ids == {
        "owners.search",
        "ownership_changes.search",
        "facilities.search",
        "service_parties.search",
    }
    assert adapter.descriptor.homepage.startswith("https://data.cms.gov/")
    # CMS publishes one ID for each kind of table. These are the ones for all owners.
    assert {kind: table.uuid[:8] for kind, table in _OWNERS.items()} == {
        "hospital": "029c119f",
        "nursing_home": "afe44b85",
        "hospice": "e983965e",
        "home_health_agency": "fc009b2d",
        "rural_health_clinic": "ab03c9bc",
        "community_health_center": "ed289c89",
    }
    kinds = (_OWNERS, _ENROLLMENTS, _CHANGES, _CHANGE_OWNERS)
    uuids = [t.uuid for tables in kinds for t in tables.values()]
    assert len(uuids) == len(set(uuids)) == 16


async def test_company_owner_row_field_by_field(cms, settings):
    result = await owners(cms, settings, owner="Example Group", role="owner")
    assert result.data["total"] == result.data["count"] == 1
    row = result.data["owners"][0]
    link = row.pop("record_url")
    assert row == {
        "facility": "ST MARY'S CARE CENTER OF ST JO",
        "facility_legal_name": "OAK STREET OPERATIONS LLC",
        "facility_city": "SAINT JO",
        "facility_state": "TX",
        "ccn": "675001",
        "npi": "1000000001",
        "enrollment_id": OAK,
        "facility_pac_id": "9000000001",
        "owner": "THE EXAMPLE GROUP, INC.",
        "owner_note": None,
        "owner_type": "organization",
        "owner_trade_name": "EXAMPLE NURSING HOMES",
        "owner_title": None,
        "role": "owner",
        "role_code": "35",
        "role_text": INDIRECT,
        "percent": 62.5,
        "since": "2022-07-01",
        "owner_address": "1 MAIN ST, STE 5, PLANO, TX 75024-0001",
        "organization_types": ["corporation", "private equity company", "CHAIN"],
        "private_equity": True,
        "reit": False,
        "holding_company": False,
        "parent_company": False,
        "created_to_buy_facility": None,
        "owned_by_others": None,
        "pac_id": "200",
    }
    assert dict(httpx.URL(link).params) == {
        "filter[ENROLLMENT ID]": OAK,
        "filter[ASSOCIATE ID - OWNER]": "200",
    }
    item = result.primitives[0]
    assert (item.kind, item.id) == ("organization", f"cms-ownership:{OAK}:200:35")
    assert item.identifiers == {"cms_enrollment_id": OAK, "pac_id": "200"}
    assert result.data["file_date"] == "2026-11-12" and "2026-11-12" in result.data["note"]
    assert _OWNERS["nursing_home"].page in result.source_urls
    assert result.cache_ttl_seconds == 86_400


async def test_owner_filters_are_sent_to_cms(cms, settings):
    await owners(cms, settings, owner="The Example Group, Inc.", role="owner", private_equity=True)
    sent = cms.sent(SNF_OWNERS)[0]
    assert sent["size"] == "5000" and sent["offset"] == "0"
    contains = [k for k, v in sent.items() if v == "CONTAINS"]
    values = {sent[k.replace("operator", "value")] for k in contains}
    assert {"XAMPLE", "ROUP"} <= values and "THE" not in values
    assert "OR" in sent.values()
    flag = next(k for k, v in sent.items() if v == "PRIVATE EQUITY COMPANY - OWNER")
    assert sent[flag.replace("path", "value")] == "Y"
    role = next(k for k, v in sent.items() if v == "ROLE CODE - OWNER")
    assert {"34", "35", "85"} <= {
        v for k, v in sent.items() if k.startswith(role.replace("[path]", "[value]"))
    }


async def test_owner_words_do_not_match_inside_other_words(cms, settings):
    result = await owners(cms, settings, owner="group EXAMPLE")
    assert [row["pac_id"] for row in result.data["owners"]] == ["200", "200"]
    # CMS itself also returns NONEXAMPLED PARTNERS for this word.
    result = await owners(cms, settings, owner="example", owner_type="organization")
    assert {row["pac_id"] for row in result.data["owners"]} == {"200"}


async def test_punctuation_and_initials_do_not_change_a_match(cms, settings):
    cms.tables[SNF_OWNERS] = [
        *OWNERS,
        company(ELM, "300", "34", DIRECT, "U.S. SAMPLE-CARE & CO., L.L.C."),
    ]
    for words in ("US Sample Care", "u.s. sample care l.l.c", "Sample-Care & Co., LLC"):
        result = await owners(cms, settings, owner=words)
        assert [row["pac_id"] for row in result.data["owners"]] == ["300"], words


@pytest.mark.parametrize(
    ("published", "typed"),
    [
        ("SAMPLE HEALTHCARE LLC", "Sample Health Care"),
        ("SAMPLE HEALTH CARE LLC", "Sample Healthcare"),
        ("SAMPLE HEALTHCARE LLC", "sample healthcare llc"),
        ("SAMPLEHEALTH INC", "Sample Health"),
        ("COMMON SAMPLE", "CommonSample"),
        ("SAM CARE INC", "SamCare"),
        ("SAM-CARE INC", "SamCare"),
        ("SAMPLE CHILDREN'S", "Sample Childrens"),
        ("ST LUKE'S SAMPLE", "Saint Lukes Sample"),
        ("ST LUKES SAMPLE", "St. Luke's Sample"),
        ("ST. MARY\u2019S SAMPLE", "St Marys"),
        ("LEE'S SAMPLE", "Lees Sample"),
        ("O'SAMPLE HOMES", "OSample"),
        ("O SAMPLE HOMES", "O'Sample"),
        ("O'DEA HOMES", "ODea"),
        ("U.S. HOMES", "US"),
        ("H.C.A. HOMES", "HCA"),
    ],
)
async def test_owner_spelling_does_not_matter(cms, settings, published, typed):
    cms.tables[SNF_OWNERS] = [*OWNERS, company(ELM, "300", "34", DIRECT, published)]
    result = await owners(cms, settings, owner=typed)
    assert [row["pac_id"] for row in result.data["owners"]] == ["300"]


@pytest.mark.parametrize("typed", ["Pat OExample", "pat o'example", "Pat O Example"])
async def test_people_are_found_without_the_apostrophe(cms, settings, typed):
    result = await owners(cms, settings, owner=typed)
    assert [row["pac_id"] for row in result.data["owners"]] == ["100"]


PEOPLE = [
    ("ROBERT", "A", "EXAMPLE"),
    ("ROBERTA", "", "EXAMPLE"),
    ("JOHN", "S.", "RAY"),
    ("PAT", "G", "RAY"),
    ("PAT", "", "GRAY"),
    ("MARY", "ANN", "SAMPLETON"),
    ("J", "T", "SAMPLE"),
    ("PAT", "", "VAN DYKE"),
    ("PAT", "MC", "SAMPLE"),
    ("PAT", "", "DE LA SAMPLE"),
    ("SAM", "B", "DELASAMPLE"),
    ("SAM", "D", "ANGLE"),
    ("SAM", "", "D ANGELO"),
    ("SAM", "", "HOPKINS"),
]


@pytest.mark.parametrize(
    ("typed", "found"),
    [
        ("Roberta Example", ["ROBERTA EXAMPLE"]),
        ("Example, Robert", ["ROBERT A EXAMPLE"]),
        ("Robert A Example", ["ROBERT A EXAMPLE"]),
        ("Johns", []),
        ("Gray", ["PAT GRAY"]),
        ("Pat G. Ray", ["PAT G RAY"]),
        ("John S Ray", ["JOHN S. RAY"]),
        ("Maryann Sampleton", ["MARY ANN SAMPLETON"]),
        ("JT Sample", ["J T SAMPLE"]),
        ("Pat McSample", ["PAT MC SAMPLE"]),
        ("Pat VanDyke", ["PAT VAN DYKE"]),
        ("Pat DeLaSample", ["PAT DE LA SAMPLE"]),
        ("Sam de la Sample", ["SAM B DELASAMPLE"]),
        ("Sam Dangelo", ["SAM D ANGELO"]),
        ("Dangle", []),
        ("Hopkins", ["SAM HOPKINS"]),
    ],
)
async def test_an_initial_is_not_part_of_the_name_beside_it(cms, settings, typed, found):
    rows = [
        person(ELM, str(300 + n), "40", "OFFICER", first, last, **{"MIDDLE NAME - OWNER": middle})
        for n, (first, middle, last) in enumerate(PEOPLE)
    ]
    cms.tables[SNF_OWNERS] = [*OWNERS, *rows]
    result = await owners(cms, settings, owner=typed)
    assert [row["owner"] for row in result.data["owners"]] == found


async def test_long_questions_still_fit_in_one_address(cms, settings):
    await owners(
        cms,
        settings,
        owner="Example Healthcare Operations Investors Management Partnership of Oklahoma",
        role=list(cms_owners._ROLE_CODES),
        private_equity=True,
        reit=True,
        holding_company=True,
    )
    sent = [r for r in cms.requests if r.url.path.endswith(f"/{SNF_OWNERS}/data")]
    assert len(str(sent[0].url)) < 8_000
    assert "RATIONS" not in dict(sent[0].url.params).values()


TRUST = "This owner is a trust or an estate. Its address may be a home."
ONE_PERSON = "This owner may be one person. Its address may be a home."


@pytest.mark.parametrize(
    ("name", "over", "label"),
    [
        ("DOE FAMILY TRUST", {}, TRUST),
        ("JANE DOE LIVING TR", {}, TRUST),
        ("ESTATE OF JANE DOE", {}, TRUST),
        ("DOE 2012 GRAT", {"TRUST OR TRUSTEE - OWNER": "Y"}, TRUST),
        ("DOE 2012", {"OTHER TYPE TEXT - OWNER": "GRANTOR TRUST"}, TRUST),
        ("JANE DOE", {"OTHER TYPE TEXT - OWNER": "INDIVIDUAL"}, ONE_PERSON),
        ("JANE Q. DOE", {}, ONE_PERSON),
        ("MARY DOE, CPA", {}, ONE_PERSON),
        ("DOE FAMILY HOLDINGS LLC", {}, None),
        ("EXAMPLE TRUST COMPANY, N.A.", {"FINANCIAL INSTITUTION - OWNER": "Y"}, None),
        ("EXAMPLE TRUST COMPANY", {"TRUST OR TRUSTEE - OWNER": "Y"}, None),
        ("EXAMPLE REAL ESTATE INVESTMENT TRUST", {}, None),
        ("EXAMPLE COUNTY HOSPITAL AUTHORITY", {"OTHER TYPE TEXT - OWNER": "PUBLIC TRUST"}, None),
        ("MARY EXAMPLE HOSPITAL", {}, None),
        ("EXAMPLE HEALTHCARE", {}, None),
    ],
)
async def test_every_address_is_shown_and_a_likely_home_is_labelled(
    cms, settings, name, over, label
):
    street = {"ADDRESS LINE 1 - OWNER": "9 HOME LN", "ADDRESS LINE 2 - OWNER": "APT 5"}
    cms.tables[SNF_OWNERS] = [
        OWNERS[-1],
        company(ELM, "300", "34", DIRECT, name, **{**street, **over}),
    ]
    result = await owners(cms, settings, enrollment_id=ELM)
    row = result.data["owners"][0]
    assert row["owner_address"] == "9 HOME LN, APT 5, PLANO, TX 75024-0001"
    assert result.primitives[0].headquarters == row["owner_address"]
    assert row["owner_note"] == label
    assert "no address for people" not in result.data["note"]


async def test_people_match_whole_names_and_have_no_address_at_cms(cms, settings):
    result = await owners(cms, settings, owner="placeholder, sam")
    assert [row["owner"] for row in result.data["owners"]] == ["SAM PLACEHOLDER"]
    result = await owners(cms, settings, owner="Pat O'Example")
    person = result.primitives[0]
    assert person.kind == "person" and person.family_name == "O'EXAMPLE"
    assert person.roles == ["CORPORATE DIRECTOR", "BOARD MEMBER"]
    assert person.affiliations == ["ST MARY'S CARE CENTER OF ST JO"]
    row = result.data["owners"][0]
    assert row["percent"] == 0.0 and row["owner_address"] is None and row["owner_note"] is None
    assert row["private_equity"] is None and row["role"] == "director"
    assert "CMS publishes no address for people" in result.data["note"]


async def test_an_organization_without_an_address_is_pointed_out(cms, settings):
    blank = {f"{c} - OWNER": "" for c in ("ADDRESS LINE 1", "ADDRESS LINE 2", "CITY", "STATE")}
    blank["ZIP CODE - OWNER"] = ""
    cms.tables[SNF_OWNERS] = [OWNERS[-1], company(ELM, "300", "34", DIRECT, "EXAMPLE LLC", **blank)]
    result = await owners(cms, settings, enrollment_id=ELM)
    assert result.data["owners"][0]["owner_address"] is None
    assert "CMS left the address of some organizations here blank" in result.data["note"]
    result = await owners(cms, settings, enrollment_id=OAK)
    assert "left the address" not in result.data["note"]


async def test_cells_that_cannot_be_read_come_back_as_text(cms, settings):
    odd = {
        "PERCENTAGE OWNERSHIP": "ABOUT 50",
        "ASSOCIATION DATE - OWNER": "SPRING 2020",
        "REIT - OWNER": "MAYBE",
        "DOING BUSINESS AS NAME - OWNER": "N/A",
    }
    cms.tables[SNF_OWNERS] = [OWNERS[-1], company(ELM, "300", "34", DIRECT, "EXAMPLE LLC", **odd)]
    row = (await owners(cms, settings, enrollment_id=ELM)).data["owners"][0]
    assert (row["percent"], row["since"]) == ("ABOUT 50", "SPRING 2020")
    assert (row["reit"], row["owner_trade_name"]) == ("MAYBE", "N/A")
    cms.tables[SNF_CHANGES] = [change(OAK, "O2", "SOON")]
    result = await changes(cms, settings)
    assert result.data["changes"][0]["effective_date"] == "SOON"
    assert result.primitives[0].start_at is None


async def test_a_trade_name_of_na_is_shown_but_does_not_name_the_facility(cms, settings):
    cms.tables[SNF_PLACES] = [PLACES[1] | {"DOING BUSINESS AS NAME": "N/A"}]
    row = (await facilities(cms, settings, state="TX")).data["facilities"][0]
    assert (row["name"], row["trade_name"]) == ("ELM HEALTHCARE INC", "N/A")


async def test_one_facility_lists_owners_first(cms, settings):
    result = await owners(cms, settings, facility="saint mary's care")
    assert [row["pac_id"] for row in result.data["owners"]] == ["201", "200", "100"]
    assert result.data["enrollment_count"] == 1
    assert result.data["rows_by_role"] == {"owner": 2, "director": 1}
    sent = cms.sent(SNF_OWNERS)[0]
    assert OAK in sent.values() and ELM not in sent.values()
    assert (await owners(cms, settings, facility="care", owner="pat nobody")).data["total"] == 0
    many = await owners(cms, settings, facility="saint mary's", role=["director", "officer"])
    assert [row["pac_id"] for row in many.data["owners"]] == ["100"]


async def test_a_director_with_a_stake_still_follows_the_owners(cms, settings):
    cms.tables[SNF_OWNERS] = [
        row | {"PERCENTAGE OWNERSHIP": "90"} if row["ROLE CODE - OWNER"] == "41" else row
        for row in OWNERS
    ]
    result = await owners(cms, settings, enrollment_id=OAK)
    assert [row["percent"] for row in result.data["owners"]] == [100.0, 62.5, 90.0]


async def test_enrollment_id_state_and_percent_narrow_the_rows(cms, settings):
    result = await owners(cms, settings, enrollment_id=OAK.lower())
    assert result.data["total"] == 3
    assert (await owners(cms, settings, enrollment_id=OAK, facility="elm")).data["total"] == 0
    result = await owners(cms, settings, enrollment_id=OAK, min_percent=62.5)
    assert [row["percent"] for row in result.data["owners"]] == [100.0, 62.5]
    result = await owners(cms, settings, enrollment_id=OAK, min_percent=62.6)
    assert [row["percent"] for row in result.data["owners"]] == [100.0]
    result = await owners(cms, settings, owner="placeholder", state="oh")
    assert result.data["total"] == 1
    # The Kentucky head office does not make this Ohio facility a Kentucky one.
    assert (await owners(cms, settings, owner="placeholder", state="KY")).data["total"] == 0


async def test_flags_say_how_many_rows_are_owners_and_blank_names_stay_blank(cms, settings):
    result = await owners(cms, settings, private_equity=True)
    assert result.data["rows_by_role"] == {"owner": 1, "additional_disclosable_party": 1}
    assert "Only 1 of these 2 rows are owners" in result.data["note"]
    unnamed = result.data["owners"][1]
    assert unnamed["owner"] is None and unnamed["owner_note"]
    assert unnamed["percent"] is None
    assert result.primitives[1].name == "Name not published (PAC ID 202)"
    # A blank mark means not reported, which is not the same as no.
    result = await owners(cms, settings, enrollment_id=ELM, reit=False)
    assert {row["pac_id"] for row in result.data["owners"]} == {"200", "202"}


async def test_marks_come_with_a_warning_that_they_can_be_wrong(cms, settings):
    warning = "some marked owners are not that kind of company"
    assert warning in (await owners(cms, settings, private_equity=True)).data["note"]
    assert warning not in (await owners(cms, settings, owner="example")).data["note"]


async def test_hospital_units_are_not_counted_as_hospitals(settings):
    ccns = ["450001", "45S001", "45TA01", "450001A", "450002B", "67Z003"]
    ids = [f"O2020010100001{n}" for n in range(len(ccns))]
    rows = [place(i, ccn, NPI="1000000001") for i, ccn in zip(ids, ccns, strict=True)]
    owned = [
        company(OAK, "200", "34", DIRECT, "THE EXAMPLE GROUP") | {"ENROLLMENT ID": i} for i in ids
    ]
    owned.append(company(OAK, "201", "34", DIRECT, "SOMEONE ELSE"))
    cms = Cms(**{_ENROLLMENTS["hospital"].uuid: rows, _OWNERS["hospital"].uuid: owned})
    result = await owners(cms, settings, facility_type="hospital", owner="example group")
    assert result.data["enrollment_count"] == 6 and result.data["hospital_ccn_count"] == 2
    assert "hospital_ccn_count leaves out the units" in result.data["note"]
    nursing = await owners(Cms(), settings, owner="example group")
    assert "hospital_ccn_count" not in nursing.model_dump_json()


@pytest.mark.parametrize(
    ("role", "codes"),
    [
        ("owner", {"01", "03", "34", "35", "38", "39", "85", "86"}),
        ("lender", {"36", "37"}),
        ("officer", {"40"}),
        ("director", {"41", "63"}),
        ("managing_employee", {"25", "42"}),
        ("managing_control", {"43"}),
        ("other", {"44"}),
        ("trustee", {"71"}),
        ("additional_disclosable_party", {"72"}),
    ],
)
async def test_every_published_role_code_has_its_group(cms, settings, role, codes):
    cms.tables[SNF_OWNERS] = [
        company(ELM, f"3{code}", code, "ROLE", "EXAMPLE") for code in sorted({*_ROLE_OF, "99"})
    ] + OWNERS[-1:]
    assert len(_ROLE_OF) == 19
    for scope in ({"enrollment_id": ELM}, {"owner": "example"}):
        result = await owners(cms, settings, role=role, **scope)
        assert {row["pac_id"][1:] for row in result.data["owners"]} == codes
        assert {row["role"] for row in result.data["owners"]} == {role}


async def test_unknown_role_code_keeps_the_published_text(cms, settings):
    result = await owners(cms, settings, owner="Samuel Placeholders")
    assert result.data["owners"][0]["role"] is None
    assert result.data["owners"][0]["role_text"] == "NEW ROLE"


async def test_owner_pages_join_up(cms, settings):
    everything = await owners(cms, settings, facility="oak street", limit=100)
    seen, offset = [], 0
    while True:
        result = await owners(cms, settings, facility="oak street", limit=2, offset=offset)
        assert result.page.total == 3
        seen += [item.id for item in result.primitives]
        if result.page.next_cursor is None:
            break
        offset = int(result.page.next_cursor)
    assert seen == [item.id for item in everything.primitives]
    assert len(set(seen)) == 3


async def test_reads_every_page_of_a_table(cms, settings, monkeypatch):
    monkeypatch.setattr(cms_owners, "_PAGE_ROWS", 2)
    result = await owners(cms, settings, facility="oak street")
    assert result.data["total"] == 3
    assert [p["offset"] for p in cms.sent(SNF_PLACES)] == ["0", "2"]


async def test_no_address_asks_for_more_than_75_facilities(cms, settings):
    ids = [f"O20200101{n:06d}" for n in range(1, 161)]
    cms.tables[SNF_PLACES] = [place(i, "675001") for i in ids]
    cms.tables[SNF_OWNERS] = [*OWNERS, OWNERS[0] | {"ENROLLMENT ID": GONE}]
    await owners(cms, settings, facility="oak street")
    asked = [[v for k, v in sent.items() if "[value]" in k] for sent in cms.sent(SNF_OWNERS)]
    assert sorted(map(len, asked)) == [10, 75, 75]
    assert sorted(i for part in asked for i in part) == ids


async def test_many_facilities_are_read_in_groups(cms, settings, monkeypatch):
    monkeypatch.setattr(cms_owners, "_IDS_PER_REQUEST", 1)
    result = await owners(cms, settings, facility="care")
    assert result.data["total"] == 6 and result.data["enrollment_count"] == 2
    assert len(cms.sent(SNF_OWNERS)) == 2
    result = await owners(cms, settings, facility="hospital manor dayton")
    assert result.data["enrollment_count"] == 1
    monkeypatch.setattr(cms_owners, "_MAX_FACILITIES", 0)
    with pytest.raises(InvalidOptions, match="1 facilities fit"):
        await owners(cms, settings, facility="oak street")
    # A narrow owner still answers when the facility words are broad.
    result = await owners(cms, settings, facility="oak street", owner="example")
    assert result.data["enrollment_count"] == 1 and result.data["total"] == 1


async def test_no_match_is_empty_with_a_reason(cms, settings):
    result = await owners(cms, settings, facility="nowhere at all")
    assert result.data["owners"] == [] and result.data["total"] == 0
    assert "No current Medicare enrollment has a facility" in result.data["note"]
    assert cms.sent(SNF_OWNERS) == []
    result = await owners(cms, settings, owner="nobody")
    assert result.data["total"] == 0 and result.page.next_cursor is None
    assert "No published row fits" in result.data["note"]
    before = len(cms.sent(SNF_OWNERS))
    result = await owners(cms, settings, enrollment_id=GONE)
    assert result.data["total"] == 0 and "has this ID" in result.data["note"]
    assert "words" not in result.data["note"] and len(cms.sent(SNF_OWNERS)) == before


async def test_too_broad_owner_words_are_refused(cms, settings, monkeypatch):
    with pytest.raises(InvalidOptions, match="distinctive"):
        await owners(cms, settings, owner="LLC")
    monkeypatch.setattr(cms_owners, "_MAX_OWNER_ROWS", 1)
    with pytest.raises(InvalidOptions, match="fit about 2 rows"):
        await owners(cms, settings, owner="group")
    with pytest.raises(InvalidOptions, match="at least one letter"):
        await owners(cms, settings, owner="!!")


async def test_odd_start_dates_are_pointed_out(cms, settings):
    cms.tables[SNF_OWNERS] = [
        row | {"ASSOCIATION DATE - OWNER": "2099-12-31"} if row["ENROLLMENT ID"] == OAK else row
        for row in OWNERS
    ]
    result = await owners(cms, settings, facility="oak street")
    assert result.data["owners"][0]["since"] == "2099-12-31"
    assert "typing errors" in result.data["note"]
    assert "typing errors" not in (await owners(cms, settings, facility="elm")).data["note"]


async def test_an_ignored_filter_is_an_error(cms, settings):
    cms.ignore_filters = True
    with pytest.raises(UpstreamError, match="ignored the filter"):
        await owners(cms, settings, owner="example")


async def test_rows_that_do_not_fit_the_filter_are_an_error(cms, settings):
    class Loose(Cms):
        @staticmethod
        def _keeps(row, params):
            return row["ENROLLMENT ID"] != PINE

    loose = Loose()
    loose.tables[SNF_PLACES] = PLACES[:2]
    with pytest.raises(UpstreamError, match="do not fit the filter"):
        await owners(loose, settings, owner="example")


async def test_a_short_reply_is_an_error(cms, settings):
    def short(request: httpx.Request) -> httpx.Response:
        reply = cms(request)
        if request.url.path.endswith(f"/{SNF_PLACES}/data"):
            return httpx.Response(200, json=reply.json()[:-1])
        return reply

    http = HttpGateway(settings, transport=httpx.MockTransport(short), resolve_dns=False)
    with pytest.raises(UpstreamError, match="counted 3 rows"):
        await call_adapter(
            build_adapters(settings, http)[0],
            "facilities.search",
            {"facility_type": "nursing_home", "state": "TX"},
        )


@pytest.mark.parametrize(
    ("uuid", "column", "search"),
    [
        (SNF_OWNERS, "PERCENTAGE OWNERSHIP", lambda c, s: owners(c, s, owner="example")),
        (SNF_PLACES, "CCN", lambda c, s: facilities(c, s, state="TX")),
        (SNF_CHANGES, "EFFECTIVE DATE", lambda c, s: changes(c, s)),
    ],
)
async def test_a_missing_column_is_named(cms, settings, uuid, column, search):
    cms.tables[uuid] = [{k: v for k, v in r.items() if k != column} for r in cms.tables[uuid]]
    with pytest.raises(UpstreamError, match=column):
        await search(cms, settings)


@pytest.mark.parametrize(
    ("uuid", "search"),
    [
        (SNF_OWNERS, lambda c, s: owners(c, s, enrollment_id=OAK)),
        (SNF_PLACES, lambda c, s: facilities(c, s, state="TX")),
        (SNF_CHANGES, lambda c, s: changes(c, s)),
    ],
)
async def test_an_empty_table_is_not_an_empty_answer(cms, settings, uuid, search):
    cms.tables[uuid] = []
    with pytest.raises(UpstreamError, match="empty"):
        await search(cms, settings)


async def test_cells_that_are_not_text(cms, settings):
    cms.tables[SNF_OWNERS] = [row | {"TITLE - OWNER": None} for row in OWNERS]
    result = await owners(cms, settings, enrollment_id=OAK)
    assert result.data["total"] == 3 and result.data["owners"][0]["owner_title"] is None
    # A number may already have lost the leading zeros of an ID.
    cms.tables[SNF_OWNERS] = [row | {"ASSOCIATE ID - OWNER": 200} for row in OWNERS]
    with pytest.raises(UpstreamError, match="not text in ASSOCIATE ID - OWNER"):
        await owners(cms, settings, enrollment_id=OAK)


@pytest.mark.parametrize("search", [owners, changes, facilities])
async def test_an_upstream_failure_is_not_an_empty_answer(cms, settings, search):
    cms.status = 404
    options = {"owner": "example"} if search is owners else {"state": "TX"}
    with pytest.raises(UpstreamError):
        await search(cms, settings, **options)


async def test_a_missing_file_date_is_said_and_not_guessed(cms, settings):
    cms.release_status = 404
    result = await facilities(cms, settings, state="TX")
    assert result.data["count"] == 2 and result.data["file_date"] is None
    assert "did not give a file date" in result.data["note"]


async def test_changes_come_newest_first(cms, settings):
    result = await changes(cms, settings)
    rows = result.data["changes"]
    assert [row["effective_date"] for row in rows] == ["2025-08-01", "2024-12-31", "2023-02-01"]
    assert result.data["newest_change_in_file"] == "2025-08-01"
    assert result.data["oldest_change_in_file"] == "2023-02-01"
    assert "from 2023-02-01 to 2025-08-01" in result.data["note"]
    link = rows[0].pop("record_url")
    assert rows[0] == {
        "facility": "ST MARY'S CARE CENTER OF ST JO",
        "facility_state": "TX",
        "facility_address": "100 OAK ST, SAINT JO, TX 76265-0001",
        "effective_date": "2025-08-01",
        "change_type": "change_of_ownership",
        "change_type_text": "CHANGE OF OWNERSHIP",
        "buyer": "OAK STREET OPERATIONS LLC",
        "buyer_trade_name": None,
        "seller": "OLD OWNER CORP",
        "seller_trade_name": None,
        "ccn": "675001",
        "npi": "1000000001",
        "has_more_npis": True,
        "seller_ccn": "675009",
        "seller_npi": "1000000009",
        "seller_has_more_npis": False,
        "facility_kind": "skilled nursing facility",
        "buyer_facility_kind": "skilled nursing facility",
        "buyer_enrollment_id": OAK,
        "buyer_enrollment_state": "TX",
        "buyer_pac_id": "9000000001",
        "buyer_still_enrolled": True,
        "seller_enrollment_id": "O2",
        "seller_enrollment_state": "NJ",
        "seller_pac_id": "9000000009",
    }
    assert httpx.URL(link).params["filter[ENROLLMENT ID - SELLER]"] == "O2"
    event = result.primitives[0]
    assert event.kind == "event" and event.organizer == "OAK STREET OPERATIONS LLC"
    assert event.start_at == datetime(2025, 8, 1, tzinfo=UTC)
    assert event.name == (
        "OAK STREET OPERATIONS LLC took over ST MARY'S CARE CENTER OF ST JO from OLD OWNER CORP"
    )
    assert event.identifiers["ccn"] == "675001" and event.identifiers["npi"] == "1000000001"
    merger = result.primitives[1]
    assert merger.name == "ELM HEALTHCARE INC acquired WILLOW HOME from OLD OWNER CORP"
    # The buyer's address is not the address of the facility it absorbed.
    assert rows[1]["facility_address"] is None and rows[1]["seller_ccn"] is None
    assert rows[2]["buyer_still_enrolled"] is False and rows[2]["facility"] is None
    assert len({item.id for item in result.primitives}) == 3


@pytest.mark.parametrize(
    ("options", "sellers"),
    [
        ({"state": "tx"}, ["O2", "O3"]),
        ({"state": "NJ"}, []),
        ({"from_date": "2024-12-31"}, ["O2", "O3"]),
        ({"to_date": "2024-12-31"}, ["O3", "O1"]),
        ({"from_date": "2024-12-31", "to_date": "2024-12-31"}, ["O3"]),
        ({"change_type": "acquisition_merger"}, ["O3"]),
        ({"change_type": "consolidation"}, []),
        ({"query": "home willow"}, ["O3"]),
        ({"query": "St. Mary's"}, ["O2"]),
        ({"query": "old owner", "state": "OH"}, ["O1"]),
        ({"query": "willow old elm"}, []),
    ],
)
async def test_change_filters(cms, settings, options, sellers):
    result = await changes(cms, settings, **options)
    assert [row["seller_enrollment_id"] for row in result.data["changes"]] == sellers
    assert result.data["total"] == len(sellers)
    assert ("No published change" in result.data["note"]) is (not sellers)


async def test_a_sale_shows_the_state_of_the_facility_and_not_of_the_buyer(cms, settings):
    # Pine is in Ohio and its owner enrolled it from Kentucky.
    kentucky = {"ENROLLMENT STATE - BUYER": "KY"}
    cms.tables[SNF_CHANGES] = [
        change(PINE, "O4", "2025-03-01", **kentucky),
        change(PINE, "O5", "2025-02-01", "AM", **kentucky),
        change(PINE, "O6", "2025-01-01", "CO", **kentucky),
        change(GONE, "O7", "2024-01-01", **{"ENROLLMENT STATE - BUYER": ""}),
    ]
    result = await changes(cms, settings)
    rows = result.data["changes"]
    assert [row["facility_state"] for row in rows] == ["OH", "KY", "KY", "NJ"]
    assert rows[0]["facility_address"].endswith("DAYTON, OH 76265-0001")
    assert [row["change_type"] for row in rows[1:3]] == ["acquisition_merger", "consolidation"]
    assert rows[2]["facility_address"] is None
    assert result.primitives[3].location == "NJ"
    for state, sellers in {"oh": ["O4"], "KY": ["O5", "O6"]}.items():
        found = (await changes(cms, settings, state=state)).data["changes"]
        assert [row["seller_enrollment_id"] for row in found] == sellers


async def test_change_pages(cms, settings):
    first = await changes(cms, settings, limit=2)
    assert first.page.next_cursor == "2" and first.page.total == 3
    last = await changes(cms, settings, limit=2, offset=2)
    assert last.data["count"] == 1 and last.page.next_cursor is None


async def test_facility_row_field_by_field(cms, settings):
    result = await facilities(cms, settings, chain="example group")
    assert result.data["total"] == 1
    row = result.data["facilities"][0]
    assert row.pop("record_url").endswith(f"filter%5BENROLLMENT+ID%5D={OAK}")
    assert row == {
        "name": "ST MARY'S CARE CENTER OF ST JO",
        "legal_name": "OAK STREET OPERATIONS LLC",
        "trade_name": "ST. MARY'S CARE CENTER",
        "facility_kind": "skilled nursing facility",
        "address": "100 OAK ST, SAINT JO, TX 76265-0001",
        "city": "SAINT JO",
        "state": "TX",
        "phone": None,
        "ccn": "675001",
        "npi": "1000000001",
        "has_more_npis": False,
        "enrollment_id": OAK,
        "enrollment_state": "TX",
        "pac_id": "9000000001",
        "chain": "THE EXAMPLE GROUP",
        "chain_id": "507",
        "organization_type": "LLC",
        "organization_type_text": None,
        "profit_status": "for profit",
        "profit_code": "P",
        "incorporated": "1969-09-01",
        "incorporated_in": "DE",
        "location_type": None,
        "location_type_text": None,
        "hospital_types": [],
        "became_rural_emergency_hospital": None,
        "converted_on": None,
        "former_ccns": None,
    }
    item = result.primitives[0]
    assert item.kind == "organization" and item.location == row["address"]
    assert item.identifiers == {
        "cms_enrollment_id": OAK,
        "pac_id": "9000000001",
        "ccn": "675001",
        "npi": "1000000001",
    }


@pytest.mark.parametrize(
    ("options", "found"),
    [
        ({"state": "tx"}, [ELM, OAK]),
        ({"state": "KY"}, []),
        ({"city": "St. Jo"}, [OAK]),
        ({"ccn": "675002"}, [ELM]),
        ({"ccn": "675002a"}, [ELM]),
        ({"npi": "1000000003"}, [PINE]),
        ({"query": "HEALTH"}, [ELM]),
        ({"query": "rose"}, []),
        ({"query": "dayton primrose"}, [PINE]),
        ({"query": "dayton"}, []),
        ({"chain": "example", "state": "OH"}, []),
        ({"query": "Elm Health Care"}, [ELM]),
        ({"query": "Prim Rose Manor"}, [PINE]),
        ({"query": "Oak Street SaintJo"}, []),
        ({"city": "!!"}, []),
    ],
)
async def test_facility_filters(cms, settings, options, found):
    result = await facilities(cms, settings, **options)
    assert [row["enrollment_id"] for row in result.data["facilities"]] == found


@pytest.mark.parametrize(
    ("published", "typed"),
    [
        ("O FALLON", "O'Fallon"),
        ("COEUR D ALENE", "Coeur d'Alene"),
        ("SUGARLAND", "Sugar Land"),
        ("LA FOLLETTE", "LaFollette"),
        ("SAINT LOUIS", "St. Louis"),
    ],
)
async def test_city_spelling_does_not_matter(cms, settings, published, typed):
    cms.tables[SNF_PLACES] = [PLACES[0], PLACES[1] | {"CITY": published}]
    for options in ({"city": typed}, {"query": f"elm care home {typed}"}):
        result = await facilities(cms, settings, **options)
        assert [row["enrollment_id"] for row in result.data["facilities"]] == [ELM], options


@pytest.mark.parametrize(
    ("published", "typed"),
    [("EXAMPLEHEALTH", "Example Health"), ("EXAMPLE HEALTH CARE", "Example Healthcare")],
)
async def test_chain_spacing_does_not_matter(cms, settings, published, typed):
    cms.tables[SNF_PLACES] = [PLACES[0] | {"AFFILIATION ENTITY NAME": published}, PLACES[1]]
    result = await facilities(cms, settings, chain=typed)
    assert [row["enrollment_id"] for row in result.data["facilities"]] == [OAK]


@pytest.mark.parametrize(
    ("sent", "shown"),
    [
        ("21142621", "02114-2621"),
        ("7821234", "00782-1234"),
        ("2114", "02114"),
        ("782", "00782"),
        ("76701", "76701"),
        ("767010001", "76701-0001"),
        ("", None),
    ],
)
async def test_lost_zip_zeros_are_put_back(cms, settings, sent, shown):
    cms.tables[SNF_PLACES] = [PLACES[0] | {"ZIP CODE": sent}]
    result = await facilities(cms, settings, state="TX")
    address = "100 OAK ST, SAINT JO, TX" + (f" {shown}" if shown else "")
    assert result.data["facilities"][0]["address"] == address
    assert result.primitives[0].location == address
    changed = await changes(cms, settings, query="St Mary's")
    assert changed.data["changes"][0]["facility_address"] == address


async def test_a_blank_practice_state_falls_back_to_the_enrollment_state(cms, settings):
    cms.tables[SNF_PLACES] = [PLACES[0], PLACES[2] | {"STATE": ""}]
    result = await facilities(cms, settings, state="KY")
    assert [row["enrollment_id"] for row in result.data["facilities"]] == [PINE]
    assert result.data["facilities"][0]["state"] == "KY"


async def test_an_npi_with_no_match_says_which_npis_can_be_found(cms, settings):
    result = await facilities(cms, settings, npi="1999999999")
    assert result.data["total"] == 0
    assert "main NPI of each enrollment only. Set include_details" in result.data["note"]
    result = await facilities(cms, settings, query="nowhere")
    assert result.data["total"] == 0 and "main NPI" not in result.data["note"]


async def test_unexplained_profit_code_and_blank_date_stay_blank(cms, settings):
    row = (await facilities(cms, settings, query="primrose")).data["facilities"][0]
    assert row["profit_status"] is None and row["profit_code"] == "D"
    assert row["incorporated"] is None


async def test_the_enrollment_table_is_read_once(cms, settings):
    adapter = connector(cms, settings)
    for state in ("TX", "OH"):
        await call_adapter(
            adapter, "facilities.search", {"facility_type": "nursing_home", "state": state}
        )
    assert len(cms.sent(SNF_PLACES)) == 1


async def test_hospital_columns_and_underscore_spelling(settings):
    extra = {
        "SUBGROUP - PSYCHIATRIC": "Y",
        "SUBGROUP - GENERAL": "N",
        "SUBGROUP - OTHER": "Y",
        "SUBGROUP - OTHER TEXT": "BURN UNIT",
        "LOCATION OTHER TYPE TEXT": "ANNEX",
        "ORGANIZATION TYPE STRUCTURE": "OTHER",
        "ORGANIZATION OTHER TYPE TEXT": "DISTRICT",
        "REH CONVERSION FLAG": "Y",
        "REH CONVERSION DATE": "2025-02-10",
        "CAH OR HOSPITAL CCN": "451315|45Z315",
    }
    row = place(OAK, "450001", **extra)
    row["PROPRIETARY_NONPROFIT"] = row.pop("PROPRIETARY NONPROFIT").replace("P", "N")
    cms = Cms(**{_ENROLLMENTS["hospital"].uuid: [row]})
    result = await facilities(cms, settings, facility_type="hospital", state="TX")
    shown = result.data["facilities"][0]
    assert shown["hospital_types"] == ["psychiatric", "BURN UNIT"]
    assert shown["profit_status"] == "nonprofit"
    assert (shown["organization_type"], shown["organization_type_text"]) == ("OTHER", "DISTRICT")
    assert shown["location_type_text"] == "ANNEX"
    assert shown["became_rural_emergency_hospital"] is True
    assert (shown["converted_on"], shown["former_ccns"]) == ("2025-02-10", "451315|45Z315")


# Files listed beside the tables

HHA_NPIS, HHA_SITES = (
    "HHA_Additional_NPIs_2026.09.29.csv",
    "HHA_Additional_Addresses_2026.09.29.csv",
)
SITE = {
    "ENROLLMENT ID": OAK,
    "ADDRESS LINE 1": "5 BRANCH RD",
    "ADDRESS LINE 2": "STE 2",
    "CITY": "AUSTIN",
    "STATE": "TX",
    "ZIP CODE": "787010001",
}


@pytest.fixture
def agencies():
    cms = Cms(**{_ENROLLMENTS["home_health_agency"].uuid: PLACES})
    cms.files = {
        HHA_NPIS: csv_file(
            [{"ENROLLMENT ID": i, "NPI": n} for i, n in ((OAK, "1999999991"), (OAK, "1999999992"))]
        ),
        HHA_SITES: csv_file(
            [
                {**SITE, "PRACTICE LOCATION TYPE": "HHA BRANCH", "LOCATION OTHER TYPE TEXT": ""}
                | {"TELEPHONE NUMBER": "5125550100"},
                {**SITE, "PRACTICE LOCATION TYPE": "", "LOCATION OTHER TYPE TEXT": "ANNEX"}
                | {"TELEPHONE NUMBER": "", "ADDRESS LINE 2": "", "ZIP CODE": "78701"},
            ]
        ),
    }
    return cms


async def test_details_add_extra_npis_and_addresses(agencies, settings):
    hha = {"facility_type": "home_health_agency", "state": "TX"}
    result = await facilities(agencies, settings, **hha, include_details=True)
    elm, oak = result.data["facilities"]
    assert oak["enrollment_id"] == OAK and oak["other_npis"] == ["1999999991", "1999999992"]
    assert oak["other_addresses"] == [
        {
            "address": "5 BRANCH RD, STE 2, AUSTIN, TX 78701-0001",
            "city": "AUSTIN",
            "state": "TX",
            "phone": "5125550100",
            "location_type": "HHA BRANCH",
            "location_type_text": None,
        },
        {
            "address": "5 BRANCH RD, AUSTIN, TX 78701",
            "city": "AUSTIN",
            "state": "TX",
            "phone": None,
            "location_type": None,
            "location_type_text": "ANNEX",
        },
    ]
    assert elm["other_npis"] == elm["other_addresses"] == []
    assert result.source_urls[-2:] == [f"{FILES}/{HHA_NPIS}", f"{FILES}/{HHA_SITES}"]
    assert result.primitives[1].attributes["other_npis"] == oak["other_npis"]
    assert "Set include_details" not in result.data["note"]


async def test_the_extra_files_are_read_only_when_asked(agencies, settings):
    hha = {"facility_type": "home_health_agency", "state": "TX"}
    result = await facilities(agencies, settings, **hha)
    assert "other_npis" not in result.data["facilities"][0]
    assert "Set include_details" in result.data["note"]
    assert agencies.read(HHA_NPIS) == 0
    adapter = connector(agencies, settings)
    for _ in range(2):
        await call_adapter(adapter, "facilities.search", {**hha, "include_details": True})
    assert agencies.read(HHA_NPIS) == agencies.read(HHA_SITES) == 1


async def test_an_extra_npi_finds_its_facility_with_details(agencies, settings):
    hha = {"facility_type": "home_health_agency", "npi": "1999999992"}
    assert (await facilities(agencies, settings, **hha)).data["total"] == 0
    result = await facilities(agencies, settings, **hha, include_details=True)
    assert [row["enrollment_id"] for row in result.data["facilities"]] == [OAK]
    nobody = hha | {"npi": "1999999999", "include_details": True}
    assert "main NPI" not in (await facilities(agencies, settings, **nobody)).data["note"]


async def test_nursing_homes_have_no_file_of_extra_addresses(cms, settings):
    cms.files = {
        "SNF_Additional_NPIs_2026.11.12.csv": csv_file([{"ENROLLMENT ID": OAK, "NPI": "1"}])
    }
    result = await facilities(cms, settings, query="oak street", include_details=True)
    row = result.data["facilities"][0]
    assert (row["other_npis"], row["other_addresses"]) == (["1"], None)
    assert "no file of extra addresses for nursing homes" in result.data["note"]


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (b"ENROLLMENT ID,CODE\r\nO1,2\r\n", "Missing: \\['NPI'\\]"),
        (b"ENROLLMENT ID,NPI\r\n", "empty"),
        (b"ENROLLMENT ID,NPI\r\nO1\r\n", "damaged"),
        (None, "no longer lists"),
    ],
)
async def test_a_changed_extra_file_leaves_the_rows(agencies, settings, content, message):
    """X5: the extra NPIs are null and named. A search by NPI needs the file, so it fails."""
    agencies.files.pop(HHA_NPIS)
    if content is not None:
        agencies.files[HHA_NPIS] = content
    hha = {"facility_type": "home_health_agency", "include_details": True}
    result = await facilities(agencies, settings, state="TX", **hha)
    assert result.data["facilities"]
    assert {row["other_npis"] for row in result.data["facilities"]} == {None}
    assert "The file of extra NPIs could not be read" in result.data["note"]
    with pytest.raises(UpstreamError, match=message):
        await facilities(agencies, settings, npi="1999999992", **hha)


HOSPICE_ZIP, HOSPICE_NPIS = "Hospice_CHOW_2026.09.29.zip", "Hospice_Additional_NPIs_2026.09.29.csv"
SOLD = [
    change(GONE, "", "02/01/2023"),
    change(OAK, "O2", "08/01/2025", **{"DOING BUSINESS AS NAME - SELLER": "OLD \u2013 HOME"}),
]
SOLD_BY = [
    {column: row[column] for column in _CHANGE_OWNER_COLUMNS}
    for row in (
        OWNERS[0] | {"ASSOCIATION DATE - OWNER": "07/01/2022"},
        OWNERS[2],
        OWNERS[4] | {"ENROLLMENT ID": "O2", "ORGANIZATION NAME - OWNER": "DOE FAMILY TRUST"},
    )
]


@pytest.fixture
def hospices():
    cms = Cms(**{_ENROLLMENTS["hospice"].uuid: PLACES})
    cms.files = {
        HOSPICE_NPIS: csv_file([{"ENROLLMENT ID": "O2", "NPI": "1999999993"}]),
        HOSPICE_ZIP: zip_file(
            Hospice_CHOW_Owners=csv_file(SOLD_BY), Hospice_CHOW=csv_file(SOLD, "cp1252")
        ),
    }
    return cms


async def test_changes_that_cms_publishes_only_as_a_zip_file(hospices, settings):
    result = await changes(hospices, settings, facility_type="hospice")
    first, last = result.data["changes"]
    assert (first["effective_date"], last["effective_date"]) == ("2025-08-01", "2023-02-01")
    assert first["facility"] == "ST MARY'S CARE CENTER OF ST JO"
    assert first["seller_trade_name"] == "OLD \u2013 HOME"
    assert last["seller_enrollment_id"] is None
    assert result.primitives[0].start_at == datetime(2025, 8, 1, tzinfo=UTC)
    assert result.data["oldest_change_in_file"] == "2023-02-01"
    # A ZIP file has no page for one row.
    assert first["record_url"] == result.source_urls[-1] == f"{FILES}/{HOSPICE_ZIP}"
    assert result.data["file"] == HOSPICE_ZIP and result.data["file_date"] == "2026-09-29"
    assert "buyer_owners" not in first and hospices.read(HOSPICE_NPIS) == 0
    only = await changes(hospices, settings, facility_type="hospice", from_date="2025-08-01")
    assert only.data["total"] == 1


async def test_change_details_list_the_people_on_both_sides(hospices, settings):
    result = await changes(hospices, settings, facility_type="hospice", include_details=True)
    row, unknown = result.data["changes"]
    assert (row["other_npis"], row["seller_other_npis"]) == ([], ["1999999993"])
    assert row["buyer_owners"][0] == {
        "owner": "OAK HOLDINGS LLC",
        "owner_note": None,
        "owner_type": "organization",
        "owner_trade_name": None,
        "owner_title": None,
        "role": "owner",
        "role_code": "34",
        "role_text": DIRECT,
        "percent": 100.0,
        "since": "2022-07-01",
        "owner_address": "1 MAIN ST, STE 5, PLANO, TX 75024-0001",
        "organization_types": [],
        "holding_company": False,
        "created_to_buy_facility": None,
        "pac_id": "201",
    }
    # Owners come before directors, and an address that may be a home is labelled.
    director = row["buyer_owners"][1]
    assert (director["owner"], director["since"]) == ("PAT O'EXAMPLE", "2022-07-01")
    assert [owner["owner_note"] for owner in row["seller_owners"]] == [TRUST]
    assert unknown["buyer_owners"] == unknown["seller_owners"] == []
    assert result.primitives[0].attributes["seller_owners"] == row["seller_owners"]
    assert "buyer_owners and seller_owners list" in result.data["note"]
    assert "not on the day of the change" in result.data["note"]


async def test_nursing_home_change_details_come_from_the_table_of_owners(cms, settings):
    owned = [
        {c: row[c] for c in _CHANGE_OWNER_COLUMNS} | {"ENROLLMENT ID": i}
        for row, i in ((OWNERS[2], OAK), (OWNERS[4], "O2"), (OWNERS[4], "O9"))
    ]
    table = _CHANGE_OWNERS["nursing_home"]
    cms.tables[table.uuid] = owned
    cms.files = {
        "Hospital_CHOW_NPIs_2026.09.29.csv": csv_file([{"ENROLLMENT ID": OAK, "NPI": "2"}]),
        "SNF_CHOW_NPIs_2026.09.29.csv": csv_file([{"ENROLLMENT ID": OAK, "NPI": "1"}]),
    }
    result = await changes(cms, settings, include_details=True, limit=1)
    row = result.data["changes"][0]
    assert [owner["pac_id"] for owner in row["buyer_owners"]] == ["201"]
    assert [owner["pac_id"] for owner in row["seller_owners"]] == ["200"]
    assert row["other_npis"] == ["1"]
    asked = {v for k, v in cms.sent(table.uuid)[0].items() if "[value]" in k}
    assert asked == {OAK, "O2"}
    assert table.rows in result.source_urls


@pytest.mark.parametrize(
    "content", [b"not a zip", zip_file(Other=b"x"), zip_file(Hospice_CHOW=csv_file(SOLD))]
)
async def test_a_changed_zip_file_is_an_error(hospices, settings, content):
    hospices.files[HOSPICE_ZIP] = content
    with pytest.raises(UpstreamError, match="ZIP file"):
        await changes(hospices, settings, facility_type="hospice")


def service(enrollment, pac_id, code, since="01/02/2020", **over):
    return dict.fromkeys(_SERVICE_COLUMNS, "") | {
        "ENROLLMENT ID": enrollment,
        "ASSOCIATE ID - OWNER": pac_id,
        "ADDP SRVCS TYPE CD": code,
        "ADDP SRVCS TYPE DESC": f"SERVICE {code}",
        "EFCTV DT": since,
        **over,
    }


def party_role(enrollment, pac_id, party_id, party):
    return dict.fromkeys(_PARTY_ROLE_COLUMNS, "") | {
        "ENROLLMENT ID": enrollment,
        "ASSOCIATE ID - OWNER": pac_id,
        "SUB ROLE CD": "76",
        "SUB ROLE DESC": "DIRECT OWNER OF ANY ADP",
        "ADDP PECOS ASCT CNTL ID": party_id,
        "ADDP SUB ORG NAME": party,
        "EFCTV DT": "03/04/2021",
    }


SERVICES_FILE = "SNF_Owners_ADP_Services_2026.11.12.csv"
ROLES_FILE = "SNF_Owner_ADP_Association_2026.11.12.csv"
GROUP = {"ORGANIZATION NAME - OWNER": "THE EXAMPLE GROUP INC"}
SAM = {"FIRST NAME - OWNER": "SAM", "LAST NAME - OWNER": "PLACEHOLDER"}


@pytest.fixture
def served(cms):
    cms.tables[SNF_OWNERS] = [
        *OWNERS,
        company(ELM, "200", "34", DIRECT, "THE EXAMPLE GROUP INC"),
        OWNERS[0] | {"ENROLLMENT ID": GONE},
    ]
    cms.files = {
        SERVICES_FILE: csv_file(
            [
                service(ELM, "200", "02", **GROUP),
                service(ELM, "200", "10", "05/06/2024", **GROUP),
                service(ELM, "202", "09"),
                service(ELM, "299", "09"),
                service(OAK, "200", "01", **GROUP),
                service(PINE, "101", "10", **SAM),
            ]
        ),
        ROLES_FILE: csv_file(
            [
                party_role(ELM, "203", "202", "JANE Q DOE"),
                party_role(ELM, "200", "900", "SAMPLE PHARMACY LLC"),
            ]
        ),
    }
    return cms


async def test_service_party_row_field_by_field(served, settings):
    result = await parties(
        served, settings, party="example group", state="TX", service="accounting"
    )
    assert result.data["total"] == 1
    row = result.data["parties"][0]
    assert row.pop("record_url") == _OWNERS["nursing_home"].record(enrollment=ELM, owner="200")
    assert row == {
        "facility": "ELM CARE HOME",
        "facility_legal_name": "ELM HEALTHCARE INC",
        "facility_address": "100 OAK ST, WACO, TX 76701",
        "facility_state": "TX",
        "chain": None,
        "ccn": "675002A",
        "npi": "100000002A",
        "enrollment_id": ELM,
        "party": "THE EXAMPLE GROUP INC",
        "party_note": None,
        "party_type": "organization",
        "party_trade_name": None,
        "party_middle_name": None,
        "party_titles": [],
        "party_address": "1 MAIN ST, STE 5, PLANO, TX 75024-0001",
        "organization_types": [],
        "private_equity": False,
        "reit": False,
        "roles": [DIRECT, "OPERATIONAL/MANAGERIAL CONTROL"],
        "name_in_party_file": None,
        "services": [
            {
                "service": "managerial_control",
                "service_code": "02",
                "service_text": "SERVICE 02",
                "since": "2020-01-02",
            },
            {
                "service": "accounting",
                "service_code": "10",
                "service_text": "SERVICE 10",
                "since": "2024-05-06",
            },
        ],
        "roles_in_service_parties": [
            {
                "party": "SAMPLE PHARMACY LLC",
                "party_pac_id": "900",
                "role_code": "76",
                "role_text": "DIRECT OWNER OF ANY ADP",
                "since": "2021-03-04",
            }
        ],
        "pac_id": "200",
    }
    item = result.primitives[0]
    assert (item.kind, item.id) == ("organization", f"cms-ownership:service:{ELM}:200")
    assert item.summary == "SERVICE 02, SERVICE 10 for ELM CARE HOME"
    assert item.headquarters == row["party_address"]
    assert result.source_urls[-2:] == [f"{FILES}/{SERVICES_FILE}", f"{FILES}/{ROLES_FILE}"]
    assert result.data["file_date"] == "2026-11-12"


async def test_a_blank_party_name_is_filled_from_the_other_file(served, settings):
    result = await parties(served, settings, enrollment_id=ELM)
    assert [row["pac_id"] for row in result.data["parties"]] == ["202", "200", "299"]
    borrowed, _, unnamed = result.data["parties"]
    assert borrowed["party"] == borrowed["name_in_party_file"] == "JANE Q DOE"
    assert borrowed["party_note"] == (
        "This party may be one person. Its address may be a home. "
        "CMS left this name blank here and gave it in its list of party owners."
    )
    # The table of owners does not know this one.
    assert unnamed["party"] is None and unnamed["party_type"] is None
    assert unnamed["party_note"] == "CMS published this row without a name."
    assert unnamed["party_address"] is None and unnamed["roles"] == []
    assert result.primitives[2].name == "Name not published (PAC ID 299)"


@pytest.mark.parametrize(
    ("options", "found"),
    [
        ({"state": "tx"}, ["202", "200", "299", "200"]),
        ({"state": "KY"}, []),
        ({"service": "accounting"}, ["200", "101"]),
        ({"service": ["operational_control", "accounting"]}, ["200", "101", "200"]),
        ({"service": "cash_management"}, []),
        ({"party": "placeholder, sam"}, ["101"]),
        ({"party": "placehold"}, []),
        ({"party": "jane"}, ["202"]),
        ({"party": "sample pharmacy"}, []),
        # The trade name of a firm with another legal name.
        ({"party": "nursing homes"}, ["200"]),
        # Words from two names do not add up to one.
        ({"party": "group homes"}, []),
        ({"state": "TX", "party_type": "organization"}, ["202", "200", "200"]),
        ({"service": "accounting", "party_type": "person"}, ["101"]),
        ({"facility": "elm care"}, ["202", "200", "299"]),
        ({"chain": "example"}, ["200"]),
        ({"enrollment_id": OAK.lower()}, ["200"]),
    ],
)
async def test_service_party_filters(served, settings, options, found):
    result = await parties(served, settings, **options)
    assert [row["pac_id"] for row in result.data["parties"]] == found
    assert result.data["total"] == len(found)
    assert ("No published party" in result.data["note"]) is (not found)


async def test_a_party_known_only_by_its_trade_name_is_found(served, settings):
    adp = (PINE, "300", "72", "ADP OF THE SNF")
    trade = {"DOING BUSINESS AS NAME - OWNER": "SOLO PHARMACY"}
    served.tables[SNF_OWNERS] = [
        *served.tables[SNF_OWNERS],
        company(*adp, "", **trade),
        company(PINE, "301", "72", "ADP OF THE SNF", ""),
        # A firm with a trade name and no reported service is not a service party.
        company(PINE, "302", "72", "ADP OF THE SNF", "", **trade),
    ]
    served.files[SERVICES_FILE] = csv_file([service(PINE, i, "09") for i in ("300", "301")])
    for options in (
        {"party": "solo pharmacy"},
        {"party": "solo", "party_type": "organization"},
        {"enrollment_id": PINE, "party_type": "organization"},
    ):
        result = await parties(served, settings, **options)
        assert result.data["total"] == 1, options
        row = result.data["parties"][0]
        assert (row["pac_id"], row["party"], row["party_type"]) == (
            "300",
            "SOLO PHARMACY",
            "organization",
        )
        assert row["party_trade_name"] == "SOLO PHARMACY" and row["party_note"] is None
        assert ("party_type leaves those out" in result.data["note"]) is ("party_type" in options)
    # A party without any name keeps its published type.
    both = (await parties(served, settings, enrollment_id=PINE)).data["parties"]
    assert [(row["party"], row["party_type"]) for row in both] == [
        ("SOLO PHARMACY", "organization"),
        (None, "organization"),
    ]


async def test_every_title_of_a_party_is_shown(served, settings):
    """CMS leaves the title and sometimes the address blank with some roles."""
    managing = (PINE, "101", "43", "OPERATIONAL/MANAGERIAL CONTROL", "SAM", "PLACEHOLDER")
    officer = (PINE, "101", "40", "CORPORATE OFFICER", "SAM", "PLACEHOLDER")
    director = (PINE, "101", "41", "CORPORATE DIRECTOR", "SAM", "PLACEHOLDER")
    middle = {"MIDDLE NAME - OWNER": "Q"}
    blank = {f"{c} - OWNER": "" for c in ("ADDRESS LINE 1", "ADDRESS LINE 2", "CITY", "STATE")}
    served.tables[SNF_OWNERS] = [
        person(*managing, **middle),
        person(*officer, **middle, **{"TITLE - OWNER": "CFO"}),
        person(*director, **middle, **{"TITLE - OWNER": "BOARD CHAIR"}),
        person(PINE, "101", "72", "ADP OF THE SNF", "SAM", "PLACEHOLDER", **middle),
        person(PINE, "101", "63", "GOVERNING BODY", "SAM", "PLACEHOLDER", **middle)
        | {"TITLE - OWNER": "BOARD CHAIR"},
        company(ELM, "200", "34", DIRECT, "THE EXAMPLE GROUP INC", **blank, **{ZIP_OWNER: ""}),
        company(ELM, "200", "72", "ADP OF THE SNF", "THE EXAMPLE GROUP INC"),
    ]
    result = await parties(served, settings, party="sam placeholder")
    row = result.data["parties"][0]
    assert row["roles"][0] == "OPERATIONAL/MANAGERIAL CONTROL"
    assert (row["party_titles"], row["party_middle_name"]) == (["CFO", "BOARD CHAIR"], "Q")
    assert result.primitives[0].roles[-2:] == ["CFO", "BOARD CHAIR"]
    group = await parties(served, settings, party="example group", state="TX", facility="elm")
    assert group.data["parties"][0]["party_address"] == "1 MAIN ST, STE 5, PLANO, TX 75024-0001"


async def test_a_new_release_takes_the_place_of_the_old_one(served, settings):
    adapter = connector(served, settings)
    adapter._memory = Memory(ttl_seconds=0)
    served.files["SNF_Additional_NPIs_2026.11.12.csv"] = csv_file(
        [{"ENROLLMENT ID": OAK, "NPI": "1"}]
    )
    kept = []
    for release in ("2026.11.12", "2026.12.12"):
        served.files = {n.replace("2026.11.12", release): c for n, c in served.files.items()}
        result = await call_adapter(adapter, "service_parties.search", {"state": "TX"})
        assert result.data["file_date"] == release.replace(".", "-")
        await call_adapter(
            adapter,
            "facilities.search",
            {"facility_type": "nursing_home", "state": "TX", "include_details": True},
        )
        kept.append(set(adapter._memory._kept))
    assert kept[0] == kept[1]


async def test_service_parties_are_people_too_and_pages_join_up(served, settings):
    everything = await parties(served, settings, service=list(_SERVICE_CODES.values()))
    assert everything.data["enrollment_count"] == 3
    assert everything.data["party_pac_id_count"] == 4
    person = next(item for item in everything.primitives if item.kind == "person")
    assert person.name == "SAM PLACEHOLDER" and person.roles == ["CORPORATE OFFICER"]
    assert person.affiliations == ["PRIMROSE MANOR"]
    adapter, seen = connector(served, settings), []
    for offset in (0, 2, 4):
        options = {"service": list(_SERVICE_CODES.values()), "limit": 2, "offset": offset}
        page = await call_adapter(adapter, "service_parties.search", options)
        seen += [item.id for item in page.primitives]
    assert seen == [item.id for item in everything.primitives]
    assert page.page.next_cursor is None and page.page.total == 5
    assert served.read(SERVICES_FILE) == 2


async def test_owner_details_add_services_and_roles_in_service_parties(served, settings):
    plain = await owners(served, settings, enrollment_id=ELM)
    assert "services" not in plain.data["owners"][0] and served.read(SERVICES_FILE) == 0
    result = await owners(served, settings, enrollment_id=ELM, include_details=True)
    rows = {row["pac_id"]: row for row in result.data["owners"]}
    assert [s["service_code"] for s in rows["200"]["services"]] == ["02", "10"]
    assert rows["203"]["services"] == []
    assert [r["party_pac_id"] for r in rows["203"]["roles_in_service_parties"]] == ["202"]
    assert rows["202"]["owner"] is None and rows["202"]["name_in_party_file"] == "JANE Q DOE"
    assert f"{FILES}/{ROLES_FILE}" in result.source_urls
    # Details only add fields.
    for before, after in zip(plain.data["owners"], result.data["owners"], strict=True):
        assert before == {key: after[key] for key in before}


def test_every_published_service_code_has_a_name():
    assert sorted(_SERVICE_CODES) == [f"{n:02d}" for n in range(1, 11)]
    assert len(set(_SERVICE_CODES.values())) == 10


@pytest.mark.parametrize(
    ("capability", "options"),
    [
        ("owners.search", {"facility_type": "nursing_home"}),
        ("owners.search", {"facility_type": "nursing_home", "state": "TX", "role": "owner"}),
        ("owners.search", {"facility_type": "nursing_home", "private_equity": False}),
        (
            "owners.search",
            {
                "facility_type": "hospital",
                "owner": "example",
                "owner_type": "person",
                "private_equity": True,
            },
        ),
        ("owners.search", {"facility_type": "bank", "owner": "example"}),
        ("owners.search", {"facility_type": "hospital", "owner": "example", "role": "boss"}),
        ("owners.search", {"facility_type": "hospital", "owner": "example", "limit": 101}),
        ("owners.search", {"facility_type": "hospital", "owner": "example", "min_percent": 101}),
        ("owners.search", {"facility_type": "hospital", "enrollment_id": "675001"}),
        ("owners.search", {"facility_type": "hospice", "owner": "a b", "include_details": True}),
        ("ownership_changes.search", {"facility_type": "bank"}),
        ("service_parties.search", {}),
        ("service_parties.search", {"party_type": "person"}),
        ("service_parties.search", {"service": "cooking"}),
        ("service_parties.search", {"service": []}),
        ("service_parties.search", {"state": "TX", "limit": 101}),
        ("service_parties.search", {"enrollment_id": "675001"}),
        (
            "ownership_changes.search",
            {"facility_type": "hospital", "from_date": "2025-02-01", "to_date": "2025-01-01"},
        ),
        ("facilities.search", {"facility_type": "hospital"}),
        ("facilities.search", {"facility_type": "hospital", "chain": "example"}),
        ("facilities.search", {"facility_type": "hospital", "state": "Texas"}),
        ("facilities.search", {"facility_type": "hospital", "state": "TX", "extra": 1}),
    ],
)
async def test_invalid_options(cms, settings, capability, options):
    with pytest.raises(ValidationError):
        await call_adapter(connector(cms, settings), capability, options)
    assert cms.requests == []
