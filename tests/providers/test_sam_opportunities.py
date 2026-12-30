from __future__ import annotations

import asyncio
import csv
import io
import re
import time
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import InvalidOptions, ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers import sam_opportunities as sam
from pergamon.providers.base import EmptyOptions
from pergamon.providers.bulk_files import FilePiece

HEADER = (
    '"NoticeId","Title","Sol#","Department/Ind.Agency","CGAC","Sub-Tier","FPDS Code","Office",'
    '"AAC Code","PostedDate","Type","BaseType","ArchiveType","ArchiveDate","SetASideCode",'
    '"SetASide","ResponseDeadLine","NaicsCode","ClassificationCode","PopStreetAddress","PopCity",'
    '"PopState","PopZip","PopCountry","Active","AwardNumber","AwardDate","Award$","Awardee",'
    '"PrimaryContactTitle","PrimaryContactFullname","PrimaryContactEmail","PrimaryContactPhone",'
    '"PrimaryContactFax","SecondaryContactTitle","SecondaryContactFullname",'
    '"SecondaryContactEmail","SecondaryContactPhone","SecondaryContactFax","OrganizationType",'
    '"State","City","ZipCode","CountryCode","AdditionalInfoLink","Link","Description"'
)
COLUMNS = next(csv.reader([HEADER]))
NOW = datetime(2026, 12, 24, 19, 0, tzinfo=UTC)


def notice(number: int, **cells: str) -> dict[str, str]:
    key = f"{number:032x}"
    return dict.fromkeys(COLUMNS, "") | {
        "NoticeId": key,
        "Title": f"Notice {number}",
        "Sol#": f"SOL-{number}",
        "Department/Ind.Agency": "DEPT OF DEFENSE",
        "Sub-Tier": "DEPT OF THE ARMY",
        "Office": "W076 ENDIST FT WORTH",
        "PostedDate": "2026-12-20 10:00:00",
        "Type": "Solicitation",
        "ResponseDeadLine": "2027-01-15T14:00:00-06:00",
        "Active": "Yes",
        "Link": f"https://sam.gov/workspace/contract/opp/{key}/view",
        **cells,
    }


ROWS = [
    notice(
        1,
        Title="S201--JWC Janitorial Service",
        PostedDate="2026-12-22 09:41:14",
        Type="Combined Synopsis/Solicitation",
        BaseType="Presolicitation",
        ArchiveType="auto15",
        ArchiveDate="2027-01-15",
        CGAC="021",
        OrganizationType="OFFICE",
        ZipCode="76102-0300",
        CountryCode="USA",
        PrimaryContactFax="210-555-0143",
        **{"FPDS Code": "2100", "AAC Code": "W9126G"},
        SetASideCode="SBA",
        SetASide="Small Business Set Aside - Total",
        ResponseDeadLine="2026-12-31T10:00:00-06:00",
        NaicsCode="561720",
        ClassificationCode="S201",
        PopStreetAddress="100 Main St\nBldg 4",
        PopCity="San Antonio",
        PopState="TX",
        PopZip="78201",
        PopCountry="USA",
        PrimaryContactTitle="Contract Specialist",
        PrimaryContactFullname="Avery Example",
        PrimaryContactEmail="avery@example.org.",
        PrimaryContactPhone="210-555-0142 x12",
        SecondaryContactFullname="Jordan Sample 210-555-0177",
        State="TX",
        City="FORT WORTH",
        Description=(
            'Clean the "main" hall,\r\nthree floors \u2013 nightly.\n\n\n\n'
            "Bring cybersecurity badges."
        ),
    ),
    notice(
        2,
        Title="Building Services Contract",
        PostedDate="2026-12-22 23:10:00",
        NaicsCode="561720",
        SetASideCode='["SBA"]',
        Description="Custodial and janitorial services for one site in Waco.",
        PrimaryContactFullname=(
            "Questions regarding this solicitation should be emailed to the buyer."
        ),
        PrimaryContactEmail="buyers@example.org",
        PrimaryContactPhone="0000000000",
    ),
    notice(
        3,
        Title="S201--JWC Janitorial Service",
        **{"Sol#": "SOL-1"},
        PostedDate="2026-12-19 08:00:00",
        NaicsCode="561720",
        PopState="TX",
        ResponseDeadLine="2027-02-01T10:00:00-06:00",
        SetASideCode="SBA",
    ),
    notice(
        4,
        Title="VALVE,SAFETY RELIEF",
        PostedDate="2026-12-19 07:00:00",
        ResponseDeadLine="2026-12-24",
        SetASideCode="NONE",
        SetASide="No Set aside used",
        PopState="N/A",
        PrimaryContactFullname="Telephone: 2155550123",
        **{"Department/Ind.Agency": "VETERANS AFFAIRS, DEPARTMENT OF"},
        **{"Sub-Tier": "VETERANS AFFAIRS, DEPARTMENT OF"},
        Office="ARIZONA STATE OFFICE",
    ),
    notice(
        5,
        Title="Elevator repair",
        PostedDate="2026-12-18 07:00:00",
        Type="Award Notice",
        ResponseDeadLine="",
        AwardNumber="W9126G27C0001",
        AwardDate="2026-12-17T00:00:00-05:00",
        Awardee="SCHINDLER ELEVATOR CORPORATION ",
        **{"Award$": "$604,815.00"},
    ),
    notice(
        6,
        Title="Elevator repair",
        **{"Sol#": "SOL-5", "Award$": "0.00"},
        PostedDate="2026-12-18 06:00:00",
        Type="Award Notice",
        ResponseDeadLine="",
        Awardee=" 92055-5001",
    ),
    notice(7, PostedDate="2026-12-10 06:00:00", ResponseDeadLine="", NaicsCode="541512"),
    notice(
        8,
        Title="Cybersecurity Support",
        PostedDate="2021-05-01 00:00:00",
        NaicsCode="541512",
        ResponseDeadLine="2031-01-01T00:00:00-05:00",
        SetASideCode="SDVOSBC",
    ),
]


def body(rows: list[dict[str, str]], columns: list[str] = COLUMNS) -> bytes:
    out = io.StringIO()
    writer = csv.DictWriter(
        out, columns, quoting=csv.QUOTE_ALL, lineterminator="\n", extrasaction="ignore"
    )
    writer.writeheader()
    writer.writerows(rows)
    return out.getvalue().encode("cp1252")


class Server:
    def __init__(self, content: bytes) -> None:
        self.content = content
        self.etag = '"v1"'
        self.ranges: list[str] = []
        self.fail_at: int | None = None
        self.reading = asyncio.Event()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert str(request.url) == sam.FILE_URL
        assert request.headers["accept-encoding"] == "identity"
        wanted = request.headers["range"]
        self.ranges.append(wanted)
        if self.fail_at is not None and len(self.ranges) > self.fail_at:
            return httpx.Response(403, content=b"no")
        found = re.fullmatch(r"bytes=(\d+)-(\d+)", wanted)
        assert found
        start = int(found[1])
        if start:
            self.reading.set()
        part = self.content[start : int(found[2]) + 1]
        return httpx.Response(
            206,
            content=part,
            headers={
                "ETag": self.etag,
                "Last-Modified": "Thu, 24 Dec 2026 04:30:21 GMT",
                "Content-Range": f"bytes {start}-{start + len(part) - 1}/{len(self.content)}",
            },
        )


@pytest.fixture(autouse=True)
def fixed_time(monkeypatch) -> None:
    monkeypatch.setattr(sam, "_now", lambda: NOW)


def build(settings, content: bytes = b"", *, piece: int | None = None):
    server = Server(content or body(ROWS))
    if piece:
        settings = settings.model_copy(update={"max_response_bytes": piece})
    http = HttpGateway(settings, transport=httpx.MockTransport(server), resolve_dns=False)
    return sam.build_adapters(settings, http)[0], server


async def found(adapter, **options) -> list[int]:
    result = await call_adapter(adapter, "notices.search", options)
    return [int(row["notice_id"], 16) for row in result.data["notices"]]


async def test_a_search_returns_the_notice_as_published(settings) -> None:
    adapter, server = build(settings)
    result = await call_adapter(
        adapter, "notices.search", {"query": "JANITORIAL services", "state": "texas"}
    )

    assert server.ranges == ["bytes=0-0", "bytes=0-19999999"]
    assert result.source_urls == [sam.FILE_URL]
    assert result.data["count"] == result.data["total"] == 1
    assert result.data["file_date"] == "2026-12-24"
    assert result.data["newest_posting"] == "2026-12-22"
    assert result.data["posted_from"] == "2026-09-25"
    assert result.data["notices"] == [
        {
            "notice_id": f"{1:032x}",
            "title": "S201--JWC Janitorial Service",
            "notice_type": "Combined Synopsis/Solicitation",
            "solicitation_number": "SOL-1",
            "original_notice_type": "Presolicitation",
            "department": "DEPT OF DEFENSE",
            "department_code": "021",
            "agency": "DEPT OF THE ARMY",
            "agency_code": "2100",
            "office": "W076 ENDIST FT WORTH",
            "office_code": "W9126G",
            "office_level": "OFFICE",
            "office_city": "FORT WORTH",
            "office_state": "TX",
            "office_zip": "76102-0300",
            "office_country": "USA",
            "state": "TX",
            "state_note": None,
            "posted": "2026-12-22T09:41:14",
            "deadline": "2026-12-31T10:00:00-06:00",
            "deadline_note": None,
            "set_aside": "Small Business Set Aside - Total",
            "set_aside_code": "SBA",
            "naics": "561720",
            "psc": "S201",
            "place_of_performance": "100 Main St Bldg 4, San Antonio, TX, 78201, USA",
            "place_as_published": {
                "street": "100 Main St Bldg 4",
                "city": "San Antonio",
                "state": "TX",
                "zip": "78201",
                "country": "USA",
            },
            "contacts": [
                {
                    "role": "primary contact on the notice",
                    "name": "Avery Example",
                    "title": "Contract Specialist",
                    "email": "avery@example.org",
                    "phone": "210-555-0142 x12",
                    "fax": "210-555-0143",
                    "email_as_published": "avery@example.org.",
                },
                {
                    "role": "secondary contact on the notice",
                    "name": "Jordan Sample",
                    "title": None,
                    "email": None,
                    "phone": "210-555-0177",
                    "fax": None,
                    "name_as_published": "Jordan Sample 210-555-0177",
                },
            ],
            "active": "Yes",
            "archive_date": "2027-01-15",
            "archive_type": "auto15",
            "additional_info_link": None,
            "url": f"https://sam.gov/workspace/contract/opp/{1:032x}/view",
            "description_excerpt": (
                'Clean the "main" hall, three floors \u2013 nightly. Bring cybersecurity badges.'
            ),
            "description_cut": False,
        }
    ]
    event = result.primitives[0]
    assert event.kind == "event"
    assert event.id == f"sam-opportunities:{1:032x}"
    assert event.identifiers == {"notice_id": f"{1:032x}", "solicitation_number": "SOL-1"}
    assert event.start_at == datetime(2026, 12, 22, 9, 41, 14)
    assert event.end_at == datetime(2026, 12, 31, 16, 0, tzinfo=UTC)
    assert event.organizer == "DEPT OF DEFENSE, DEPT OF THE ARMY, W076 ENDIST FT WORTH"
    assert event.location == "100 Main St Bldg 4, San Antonio, TX, 78201, USA"
    assert event.attributes == result.data["notices"][0]


async def test_what_a_search_leaves_out_is_counted(settings) -> None:
    adapter, _ = build(settings)
    result = await call_adapter(
        adapter, "notices.search", {"query": "janitorial services", "naics": "5617"}
    )
    assert result.data["left_out"] == {"older_postings": 1, "words_only_in_description": 1}
    assert "search_descriptions" in result.data["note"]
    result = await call_adapter(adapter, "notices.search", {"naics": "561720", "state": "TX"})
    assert result.data["left_out"] == {"older_postings": 1, "no_state_named": 1}

    assert await found(adapter, naics="561720", state="TX", include_no_state=True) == [1, 2]
    assert await found(adapter, query="janitorial service", search_descriptions=True) == [1, 2]
    assert await found(adapter, query="janitorial", include_older_postings=True) == [1, 3]
    result = await call_adapter(adapter, "notices.search", {"set_aside": "hubzone"})
    assert result.data["notices"] == []
    assert "does not prove there is none" in result.data["note"]
    assert "no_set_aside_stated" not in result.data["left_out"]
    assert "Try a wider search on set_aside or an earlier posted_from." in result.data["note"]
    result = await call_adapter(adapter, "notices.search", {"agency": "army", "set_aside": "8a"})
    assert result.page.total == 0


async def test_filters(settings) -> None:
    adapter, _ = build(settings)
    assert await found(adapter, set_aside="small_business") == [1, 2]
    assert await found(adapter, set_aside="none") == [4]
    assert await found(adapter, set_aside="any") == [1, 2]
    assert await found(adapter, psc="s2") == [1]
    assert await found(adapter, notice_type="solicitation") == [4, 1, 2]
    assert await found(adapter, notice_type="solicitation", due_before="2026-12-31") == [4, 1]
    assert await found(adapter, notice_type="solicitation", due_before="2026-12-30") == [4]
    assert await found(adapter, naics="541512") == []
    assert await found(adapter, naics="541512", open_only=False) == [7]
    assert await found(adapter, naics="541512", posted_from="2021-05-01") == [8]
    assert await found(adapter, naics="541512", posted_from="2021-05-02") == []
    assert await found(adapter, query="sol-2") == [2]


@pytest.mark.parametrize(
    ("agency", "expected"),
    [
        ("Army", [1, 2]),
        ("Department of the Army", [1, 2]),
        ("U.S. Army Corps of Engineers", [1, 2]),
        ("va", [4]),
        ("Veterans Affairs", [4]),
        ("Department of State", []),
        ("Arm", []),
        ("Department of Defense, Department of the Army", [1, 2]),
        ("DEPT OF DEFENSE, DEPT OF THE ARMY, W076 ENDIST FT WORTH", [1, 2]),
        ("DoD Army", [1, 2]),
        ("Army Corps", [1, 2]),
        ("USACE Ft Worth", [1, 2]),
        ("Veteran Affair", [4]),
        ("VHA", [4]),
        ("Department of Veterans Affairs Arizona", [4]),
        ("Department of the Navy", []),
        ("Department of Defense Arizona", []),
    ],
)
async def test_agency_names(settings, agency, expected) -> None:
    adapter, _ = build(settings)
    assert await found(adapter, agency=agency, notice_type="solicitation") == expected


@pytest.mark.parametrize(
    ("query", "title", "expected"),
    [
        ("valves", "48--valve,safety relief", True),
        ("batteries", "battery, storage", True),
        ("security", "securities review", True),
        ("security", "cybersecurity support", False),
        ("C-130", "c130 propeller", True),
        ("O&M", "o & m services", True),
        ("boxes", "box, steel", True),
        ("bus", "buses for lease", True),
        ("bus", "business support", False),
        ("ai", "air compressor", False),
        ("maintenance of elevators", "elevator maintenance", True),
        ("janitorial roofing", "janitorial service", False),
    ],
)
def test_words_match_whole_words_and_plurals(query, title, expected) -> None:
    assert sam._has_words(title, sam._word_tests(query)) is expected


@pytest.mark.parametrize(
    ("deadline", "now", "is_open"),
    [
        ("2026-12-24T14:00:00-05:00", "2026-12-24T18:59:00+00:00", True),
        ("2026-12-24T14:00:00-05:00", "2026-12-24T19:00:00+00:00", False),
        ("2026-12-25T02:00:00+09:00", "2026-12-24T18:00:00+00:00", False),
        # A date alone, or midnight, counts through that day.
        ("2026-12-24T00:00:00-05:00", "2026-12-25T04:59:00+00:00", True),
        ("2026-12-24T00:00:00-05:00", "2026-12-25T05:00:00+00:00", False),
        ("2026-12-24", "2026-12-25T09:59:00+00:00", True),
        ("2026-12-24", "2026-12-25T10:00:00+00:00", False),
        ("2026-12-24T12:00:00", "2026-12-24T21:59:00+00:00", True),
        ("2026-12-24T12:00:00Z", "2026-12-24T12:01:00+00:00", False),
        ("soon", "2026-01-01T00:00:00+00:00", False),
    ],
)
async def test_deadlines_respect_time_zones(settings, monkeypatch, deadline, now, is_open) -> None:
    monkeypatch.setattr(sam, "_now", lambda: datetime.fromisoformat(now))
    adapter, _ = build(settings, body([notice(1, ResponseDeadLine=deadline)]))
    assert await found(adapter, notice_type="solicitation") == ([1] if is_open else [])


async def test_a_deadline_says_when_it_has_no_time_or_zone(settings) -> None:
    rows = [
        notice(1, ResponseDeadLine="2026-12-28"),
        notice(2, ResponseDeadLine="2026-12-28T09:00:00"),
        notice(3, ResponseDeadLine="soon"),
        notice(4, ResponseDeadLine=""),
    ]
    adapter, _ = build(settings, body(rows))
    result = await call_adapter(
        adapter, "notices.search", {"notice_type": "solicitation", "open_only": False}
    )
    seen = {int(row["notice_id"], 16): row for row in result.data["notices"]}
    assert "no time of day" in seen[1]["deadline_note"]
    assert "no time zone" in seen[2]["deadline_note"]
    assert seen[3]["deadline"] is None and "unreadable deadline: soon" in seen[3]["deadline_note"]
    assert seen[4]["deadline"] is None and "gives no deadline" in seen[4]["deadline_note"]


async def test_awards_keep_real_amounts_only(settings) -> None:
    adapter, _ = build(settings)
    result = await call_adapter(adapter, "notices.search", {"notice_type": "award"})
    first, second = result.data["notices"]
    assert first["awardee"] == "SCHINDLER ELEVATOR CORPORATION"
    assert first["award_amount"] == 604815.0
    assert first["award_date"] == "2026-12-17"
    assert result.primitives[0].identifiers["award_number"] == "W9126G27C0001"
    # Both awards share one solicitation, and neither replaces the other.
    assert second["award_amount"] is None and second["award_amount_as_published"] == "0.00"
    assert second["awardee"] is None and second["awardee_text"] == "92055-5001"
    assert (
        "award_amount"
        not in (await call_adapter(adapter, "notices.search", {"psc": "S"})).data["notices"][0]
    )
    text = sam._award(notice(9, **{"Award$": "$35,000,000 Ceiling for all 5"}))
    assert text["award_amount"] is None
    assert text["award_amount_as_published"] == "$35,000,000 Ceiling for all 5"
    assert sam._award(notice(9, AwardDate="in May"))["award_date"] == "in May"
    # A few open notices have award cells too.
    assert sam._facts(notice(9, Awardee=" 92055-5001"))["awardee_text"] == "92055-5001"


async def test_placeholders_are_not_contact_details(settings) -> None:
    adapter, _ = build(settings)
    result = await call_adapter(adapter, "notices.search", {"notice_type": "solicitation"})
    seen = {int(row["notice_id"], 16): row for row in result.data["notices"]}
    assert seen[2]["contacts"] == [
        {
            "role": "primary contact on the notice",
            "name": None,
            "title": None,
            "email": "buyers@example.org",
            "phone": None,
            "fax": None,
            "phone_as_published": "0000000000",
            "name_as_published": (
                "Questions regarding this solicitation should be emailed to the buyer."
            ),
        }
    ]
    assert seen[4]["contacts"][0]["phone"] == "2155550123"
    assert seen[4]["contacts"][0]["name"] is None
    assert seen[4]["state"] is None and seen[4]["place_of_performance"] is None
    assert seen[4]["place_as_published"]["state"] == "N/A"

    def contact(**cells: str):
        return sam._contact(
            notice(1, **{f"PrimaryContact{k}": v for k, v in cells.items()}), "Primary"
        )

    assert contact() is None
    blank = contact(Fullname="N/A", Phone="Not Applicable")
    assert blank["name"] is None and blank["name_as_published"] == "N/A"
    assert blank["phone"] is None and blank["phone_as_published"] == "Not Applicable"
    typed = contact(Email="not an address")
    assert typed["email"] is None and typed["email_as_published"] == "not an address"
    typed = contact(
        Fullname="AVERY EXAMPLE, N1.2, PHONE (215)555-0123, EMAIL A.EXAMPLE@EXAMPLE.ORG"
    )
    assert (typed["name"], typed["phone"], typed["email"]) == (
        None,
        "(215)555-0123",
        "A.EXAMPLE@EXAMPLE.ORG",
    )
    pair = contact(Fullname="Avery Example 215-555-0123 ; Jordan Sample 215-555-0124")
    assert pair["name"] is None and pair["phone"] is None


async def test_pages_join_when_a_deadline_passes_in_between(settings, monkeypatch) -> None:
    # The first four close while the pages are read. Three pairs share a deadline.
    rows = [
        notice(n, ResponseDeadLine=f"2026-12-24T19:0{n // 2}:30Z") for n in (9, 8, 7, 6, 5, 4, 3, 2)
    ]
    adapter, _ = build(settings, body(rows))
    seen: list[int] = []
    cursor: str | None = None
    pages = 0
    while pages == 0 or cursor is not None:
        monkeypatch.setattr(sam, "_now", lambda late=pages: NOW + timedelta(minutes=2 * late))
        options = {"notice_type": "solicitation", "limit": 3}
        result = await call_adapter(
            adapter, "notices.search", options | ({"cursor": cursor} if cursor else {})
        )
        assert result.page.total == 8
        seen += [int(row["notice_id"], 16) for row in result.data["notices"]]
        cursor = result.page.next_cursor
        assert "changed after the first page" not in result.data["note"]
        pages += 1
    assert pages == 3
    assert seen == [2, 3, 4, 5, 6, 7, 8, 9]


async def test_a_cursor_warns_about_a_new_file_and_expires(settings) -> None:
    adapter, _ = build(settings)
    options = {"notice_type": "solicitation", "limit": 1}
    first = await call_adapter(adapter, "notices.search", options)
    assert first.page.next_cursor == "1@2026-12-24T19:00:00Z"
    # The file is dated 04:30 on 24 December.
    late = await call_adapter(
        adapter, "notices.search", options | {"cursor": "1@2026-12-24T04:00:00Z"}
    )
    assert "changed after the first page" in late.data["note"]
    past = await call_adapter(
        adapter, "notices.search", options | {"cursor": "9@2026-12-24T19:00:00Z"}
    )
    assert past.data["notices"] == [] and past.page.next_cursor is None
    for cursor in (
        "20",
        "1@2026-12-23T18:59:59Z",
        "1@2026-12-24T19:00:01Z",
        "1@2026-13-01T00:00:00Z",
    ):
        with pytest.raises(ValidationError):
            sam.NoticeSearch(notice_type="solicitation", cursor=cursor)


def many(count: int) -> list[dict[str, str]]:
    """Notices one day apart, each about 5 KB, so that pieces end inside records."""
    return [
        notice(
            n,
            PostedDate=f"{datetime.fromordinal(NOW.toordinal() - n):%Y-%m-%d} 08:00:00",
            Description='He said "go",\r\nthen "stop"\n' * 180 + str(n),
        )
        for n in range(1, count + 1)
    ]


async def test_reading_stops_early_and_continues_later(settings) -> None:
    content = body(many(60))
    adapter, server = build(settings, content, piece=64_000)
    first = await call_adapter(
        adapter, "notices.search", {"notice_type": "solicitation", "posted_from": "2026-12-20"}
    )
    assert first.data["total"] == 4
    assert first.data["whole_file_searched"] is False
    assert server.ranges == ["bytes=0-0", "bytes=0-63999"]
    assert "Older ones can still be open" in first.data["note"]

    # The third piece arrives while the second is parsed, and the fourth stays unread.
    middle = await call_adapter(
        adapter, "notices.search", {"notice_type": "solicitation", "posted_from": "2026-11-24"}
    )
    assert middle.data["total"] == 30
    assert server.ranges[1:] == ["bytes=0-63999", "bytes=64000-127999", "bytes=128000-191999"]

    everything = await call_adapter(
        adapter, "notices.search", {"notice_type": "solicitation", "posted_from": "2008-01-01"}
    )
    assert everything.data["total"] == 60
    assert everything.data["whole_file_searched"] is True
    assert everything.data["posted_from"] == "2026-10-25"
    assert len(server.ranges) == len(set(server.ranges)) == 1 + -(-len(content) // 64_000)

    before = len(server.ranges)
    again = await call_adapter(
        adapter, "notices.search", {"notice_type": "solicitation", "posted_from": "2026-12-20"}
    )
    assert again.data == first.data
    assert len(server.ranges) == before


async def test_a_day_that_spans_two_pieces_is_read_whole(settings) -> None:
    rows = [row | {"PostedDate": "2026-12-20 08:00:00"} for row in many(30)]
    adapter, _ = build(settings, body(rows), piece=64_000)
    result = await call_adapter(
        adapter, "notices.search", {"notice_type": "solicitation", "posted_from": "2026-12-20"}
    )
    assert result.data["total"] == 30


async def test_get_finds_a_newer_posting_later_on_the_same_day(settings) -> None:
    rows = [row | {"PostedDate": "2026-12-20 08:00:00"} for row in many(30)]
    rows[-1] |= {"Title": "Notice 1", "Sol#": "SOL-1", "PostedDate": "2026-12-20 09:00:00"}
    adapter, _ = build(settings, body(rows), piece=64_000)
    result = await call_adapter(adapter, "notices.get", {"notice_id": f"{1:032x}"})
    assert result.data["notices"][0]["newer_posting"]["notice_id"] == f"{30:032x}"


async def test_a_new_file_replaces_the_old_one(settings, monkeypatch) -> None:
    monkeypatch.setattr(sam, "_CHECK_VERSION_SECONDS", 0.0)
    adapter, server = build(settings)
    assert await found(adapter, query="valve") == [4]
    server.content = body([notice(9, Title="New valve")])
    server.etag = '"v2"'
    assert await found(adapter, query="valve") == [9]


async def test_a_failed_read_is_an_error_and_the_next_call_recovers(settings) -> None:
    adapter, server = build(settings, body(many(60)), piece=64_000)
    server.fail_at = 2
    options = {"notice_type": "solicitation", "posted_from": "2008-01-01"}
    with pytest.raises(UpstreamError):
        await call_adapter(adapter, "notices.search", options)
    server.fail_at = None
    result = await call_adapter(adapter, "notices.search", options)
    assert result.data["total"] == 60


async def test_a_file_replaced_during_the_read_is_an_error(settings) -> None:
    adapter, server = build(settings, body(many(60)), piece=64_000)
    await call_adapter(adapter, "notices.search", {"psc": "S", "posted_from": "2026-12-20"})
    server.etag = '"v2"'
    with pytest.raises(UpstreamError, match="replaced its file"):
        await call_adapter(adapter, "notices.search", {"psc": "S", "posted_from": "2008-01-01"})


@pytest.mark.parametrize("size", [1, 7, 101, 997, 64_000, 10_000_000])
def test_odd_pieces_give_the_same_records(size) -> None:
    rows = [*ROWS, *(row | {"PostedDate": "2020-01-01 00:00:00"} for row in many(2))]
    content = body(rows)
    truth = list(csv.DictReader(io.StringIO(content.decode("cp1252"), newline="")))
    archive = sam._Archive("v1", None)
    for start in range(0, len(content), size):
        archive.add(FilePiece(content[start : start + size], start, len(content), "u", None))
    assert archive.complete
    assert [archive.record(index) for index in range(len(archive.rows))] == [
        {name: row[name] for name in sam._COLUMNS} for row in truth
    ]


@pytest.mark.parametrize("column", ["PostedDate", "ResponseDeadLine", "Link", "Award$"])
async def test_a_missing_column_is_named(settings, column) -> None:
    adapter, _ = build(settings, body(ROWS, [name for name in COLUMNS if name != column]))
    with pytest.raises(UpstreamError, match=re.escape(column)):
        await found(adapter, query="valve")


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (body(ROWS[::-1]), "order of posting date"),
        (body([notice(1, PostedDate="Dec 24 2026")]), "not a date"),
        (body(ROWS) + b'"short","row"\n', "different column count"),
        (body(ROWS) + b'"never ends', "not a readable CSV"),
        (body([]), "no notices"),
    ],
)
async def test_a_changed_file_is_an_error(settings, content, message) -> None:
    adapter, _ = build(settings, content)
    with pytest.raises(UpstreamError, match=message):
        await found(adapter, query="valve", posted_from="2008-01-01")


async def test_a_byte_order_mark_does_not_hide_the_first_column(settings) -> None:
    adapter, _ = build(settings, b"\xef\xbb\xbf" + body(ROWS))
    assert await found(adapter, query="valve") == [4]


async def test_callers_that_arrive_together_share_one_read(settings) -> None:
    adapter, server = build(settings, body(many(60)), piece=64_000)
    options = {"notice_type": "solicitation", "posted_from": "2008-01-01"}
    results = await asyncio.gather(
        *(call_adapter(adapter, "notices.search", options) for _ in range(5))
    )
    assert [result.data["total"] for result in results] == [60] * 5
    assert len(server.ranges) == len(set(server.ranges))


async def test_a_caller_that_leaves_does_not_spoil_the_next_read(settings) -> None:
    adapter, server = build(settings, body(many(60)), piece=64_000)
    options = {"notice_type": "solicitation", "posted_from": "2008-01-01"}
    task = asyncio.create_task(call_adapter(adapter, "notices.search", options))
    await server.reading.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    result = await call_adapter(adapter, "notices.search", options)
    assert result.data["total"] == 60


async def test_get_reads_one_notice_in_full(settings) -> None:
    adapter, server = build(settings)
    result = await call_adapter(adapter, "notices.get", {"notice_id": f"{1:032X}"})
    row = result.data["notices"][0]
    assert row["description"] == (
        'Clean the "main" hall,\r\nthree floors \u2013 nightly.\n\n\n\nBring cybersecurity badges.'
    )
    assert row["description_cut"] is False
    assert row["newer_posting"] is None
    assert row["contacts"][0]["email"] == "avery@example.org"
    assert result.data["count"] == 1
    assert result.source_urls == [sam.FILE_URL]
    assert result.primitives[0].id == f"sam-opportunities:{1:032x}"

    old = await call_adapter(adapter, "notices.get", {"notice_id": f"{3:032x}"})
    assert old.data["notices"][0]["newer_posting"] == {
        "notice_id": f"{1:032x}",
        "posted": "2026-12-22T09:41:14",
        "deadline": "2026-12-31T10:00:00-06:00",
        "url": f"https://sam.gov/workspace/contract/opp/{1:032x}/view",
    }
    assert "newer posting replaced this one" in old.data["note"]


async def test_get_stops_when_found_and_reads_all_before_not_found(settings) -> None:
    content = body(many(60))
    adapter, server = build(settings, content, piece=64_000)
    await call_adapter(adapter, "notices.get", {"notice_id": f"{2:032x}"})
    assert len(server.ranges) == 2
    with pytest.raises(ResourceNotFound, match="no notice"):
        await call_adapter(adapter, "notices.get", {"notice_id": "f" * 32})
    assert len(server.ranges) == 1 + -(-len(content) // 64_000)


async def test_only_the_publisher_cuts_a_description(settings) -> None:
    whole, cut = "word " * 6_000, "\u00e2\u20ac\u2122" + "\n" * 31_996 + "b..."
    adapter, _ = build(settings, body([notice(1, Description=whole), notice(2, Description=cut)]))
    for number, text in ((1, whole), (2, cut)):
        result = await call_adapter(adapter, "notices.get", {"notice_id": f"{number:032x}"})
        assert result.data["notices"][0]["description"] == sam._tidy(text)
        assert result.data["notices"][0]["description_cut"] is (text is cut)
        assert ("Open url for the rest" in result.data["note"]) is (text is cut)

    result = await call_adapter(adapter, "notices.search", {"query": "1 sol"})
    row = result.data["notices"][0]
    assert row["description_excerpt"] == whole[:300] and row["description_cut"] is True
    assert "notices.get has the rest" in result.data["note"]


def test_double_encoded_text_is_repaired() -> None:
    assert sam._line("Health Care System â€“ Building") == "Health Care System – Building"
    assert sam._line("façade 40° T\x19IIS") == "façade 40° T'IIS"
    assert sam._line("faÃ§ade") == "façade"
    assert sam._line(" \n ") is None


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"open_only": True, "posted_from": "2026-01-01"},
        {"query": "!!"},
        {"naics": "54151x"},
        {"naics": "5"},
        {"state": "Ontario"},
        {"set_aside": "SBA"},
        {"notice_type": "bids"},
        {"state": "TX", "limit": 101},
        {"state": "TX", "cursor": "-1"},
        {"state": "TX", "due_before": "2026-12-23"},
        {"state": "TX", "posted_from": "2026-12-26"},
        {"state": "TX", "search_descriptions": True},
        {"query": "roof", "include_no_state": True},
        {"state": "TX", "posted_from": "1999-01-01"},
        {"state": "TX", "url": "https://example.org"},
    ],
)
def test_bad_search_options_are_refused(settings, options) -> None:
    adapter, _ = build(settings)
    with pytest.raises(ValidationError):
        adapter.capability("notices.search").input_model.model_validate(options)


async def test_other_bad_calls_are_refused(settings) -> None:
    adapter, _ = build(settings)
    with pytest.raises(ValidationError):
        adapter.capability("notices.get").input_model.model_validate({"notice_id": "../x"})
    with pytest.raises(InvalidOptions):
        await adapter.execute("notices.search", EmptyOptions(), request_id="test")


def test_decided_notices_are_not_limited_to_open_ones() -> None:
    assert sam.NoticeSearch(notice_type="award").open_only is False
    assert sam.NoticeSearch(notice_type="award", open_only=True).open_only is True
    assert sam.NoticeSearch(notice_type="sources_sought").open_only is True
    assert sam.NoticeSearch(notice_type="award", due_before="2026-12-23").open_only is False
    assert sam.NoticeSearch(state="Washington, D.C.").state == "DC"
    assert sam.NoticeSearch(state="pr").state == "PR"


def test_every_operation_has_typed_records(settings) -> None:
    adapter, _ = build(settings)
    ids = {capability.id for capability in adapter.descriptor.capabilities}
    assert adapter.primitive_capabilities() == ids == {"notices.search", "notices.get"}
    assert adapter.descriptor.homepage == "https://sam.gov/"


STAGES = ["Special Notice", "Sources Sought", "Presolicitation", "Solicitation"]


@pytest.mark.parametrize("later", STAGES)
@pytest.mark.parametrize("earlier", STAGES)
async def test_only_a_later_stage_replaces_a_notice(settings, earlier, later) -> None:
    same = {"Title": "Water project", "Sol#": "W-1"}
    rows = [
        notice(2, **same, PostedDate="2026-12-21 09:00:00", Type=later),
        notice(1, **same, PostedDate="2026-12-18 09:00:00", Type=earlier),
    ]
    adapter, _ = build(settings, body(rows))
    replaced = STAGES.index(later) >= STAGES.index(earlier)
    assert await found(adapter, query="water") == ([2] if replaced else [2, 1])
    old = await call_adapter(adapter, "notices.get", {"notice_id": f"{1:032x}"})
    assert bool(old.data["notices"][0]["newer_posting"]) is replaced


@pytest.mark.parametrize("order", [(1, 2), (2, 1)])
async def test_a_solicitation_wins_a_tie_with_its_presolicitation(settings, order) -> None:
    kinds = {1: "Solicitation", 2: "Presolicitation"}
    rows = [notice(n, Title="Valve", Type=kinds[n], **{"Sol#": "N-1"}) for n in order]
    adapter, _ = build(settings, body(rows))
    assert await found(adapter, query="valve") == [1]


async def test_older_postings_go_even_with_closed_notices_listed(settings) -> None:
    rows = [
        notice(1, Title="48--Pump", PostedDate="2026-12-21 09:00:00", **{"Sol#": "P-1"}),
        notice(2, Title="Pump", PostedDate="2026-12-20 09:00:00", **{"Sol#": "P-1"}),
        notice(3, Title="Pump", PostedDate="2026-12-19 09:00:00", **{"Sol#": "P-2"}),
    ]
    adapter, _ = build(settings, body(rows))
    assert await found(adapter, query="pump", open_only=False) == [1, 3]


async def test_an_older_posting_that_alone_matches_is_counted_apart(settings) -> None:
    same = {"Title": "Pump", "Sol#": "P-1"}
    rows = [
        notice(
            1, **same, PostedDate="2026-12-21 09:00:00", ResponseDeadLine="2026-12-22T09:00:00Z"
        ),
        notice(2, **same, PostedDate="2026-12-18 09:00:00"),
    ]
    adapter, _ = build(settings, body(rows))
    result = await call_adapter(adapter, "notices.search", {"query": "pump"})
    assert result.data["total"] == 0
    assert result.data["left_out"] == {"only_older_posting_matches": 1}
    assert "older postings of these notices" not in result.data["note"]
    assert await found(adapter, query="pump", include_older_postings=True) == [2]


async def test_gaps_in_a_notice_are_counted(settings) -> None:
    rows = [
        notice(1, ResponseDeadLine=""),
        notice(2, ResponseDeadLine="soon"),
        notice(3, ResponseDeadLine="2026-01-06T15:00:00-05:00"),
        notice(4, SetASideCode="SBA"),
        notice(5, PopState="TX"),
        notice(6),
        notice(7, PopState="TX", SetASideCode="SBA"),
        notice(8, Type="Award Notice", ResponseDeadLine=""),
        notice(9, ResponseDeadLine="2026-12-22T15:00:00-05:00"),
    ]
    adapter, _ = build(settings, body(rows))
    result = await call_adapter(adapter, "notices.search", {"agency": "army"})
    assert result.data["left_out"] == {
        "no_deadline": 1,
        "unreadable_deadline": 1,
        "deadline_before_posting": 1,
    }
    assert "no deadline (1), unreadable deadline (1), deadline before" in result.data["note"]
    options = {"set_aside": "small_business", "state": "TX", "posted_from": "2026-12-01"}
    result = await call_adapter(adapter, "notices.search", options)
    assert result.data["total"] == 1
    assert result.data["left_out"] == {
        "no_state_named": 1,
        "no_set_aside_stated": 1,
        "two_or_more_reasons": 4,
    }
    shown = await call_adapter(
        adapter, "notices.search", {"notice_type": "solicitation", "open_only": False}
    )
    notes = {int(row["notice_id"], 16): row["deadline_note"] for row in shown.data["notices"]}
    assert "before the posting date" in notes[3]
    assert notes[4] is None


async def test_a_deadline_without_a_time_ends_with_its_day(settings) -> None:
    rows = [
        notice(1, ResponseDeadLine="2026-12-24T00:00:00-05:00"),
        notice(2, ResponseDeadLine="2026-12-24"),
        notice(3, ResponseDeadLine="2026-12-24T17:00:00-05:00"),
    ]
    adapter, _ = build(settings, body(rows))
    result = await call_adapter(adapter, "notices.search", {"notice_type": "solicitation"})
    ends = {event.id[-1]: event.end_at.isoformat() for event in result.primitives}
    assert ends == {
        "1": "2026-12-24T23:59:59-05:00",
        "2": "2026-12-24T23:59:59-10:00",
        "3": "2026-12-24T17:00:00-05:00",
    }
    assert result.primitives[0].attributes["deadline"].startswith("2026-12-24")


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("ResponseDeadLine", "01/15/2027 14:00"),
        ("Type", "RFP"),
        ("SetASideCode", "Total small business"),
        ("NaicsCode", "561720 Janitorial"),
        ("PopState", "Texas"),
    ],
)
async def test_a_new_cell_format_is_an_error(settings, column, value) -> None:
    odd = [notice(n, **{column: value}) for n in range(1, 31)]
    adapter, _ = build(settings, body(odd))
    with pytest.raises(UpstreamError, match=f"new format in its {column} column"):
        await found(adapter, query="valve")
    # A few odd cells are the agency's typing and not a new format.
    adapter, _ = build(settings, body([*odd[:3], *(notice(n) for n in range(40, 60))]))
    assert len(await found(adapter, query="notice", open_only=False)) == 20


@pytest.mark.parametrize(
    ("cell", "name", "street", "city", "state"),
    [
        ("ACME PUMPS, LLC 12 ELM ST DAYTON OH USA 45402-1234 Dayton OH 45402-1234 USA",)
        + ("ACME PUMPS, LLC", "12 ELM ST", "Dayton", "OH"),
        ("ACME PUMPS INC 12 ELM ST NEW YORK NY USA 10005 YORK NY 10005 USA",)
        + ("ACME PUMPS INC", "12 ELM ST", None, "NY"),
        ("ACME PUMPS INC 12 KNOTS LNDG RENO NV USA 89502 Reno NV 89502 USA",)
        + ("ACME PUMPS INC", "12 KNOTS LNDG", "Reno", "NV"),
        # Nothing shows where this street ends.
        ("ACME PUMPS INC 12 KNOTS LNDG NEW YORK NY USA 10005 YORK NY 10005 USA",)
        + ("ACME PUMPS INC", None, None, "NY"),
        ("ACME PUMPS INC 12 POST OAK PLACE DR RENO NV 89502 USA",)
        + ("ACME PUMPS INC", None, None, "NV"),
        ("ACME PUMPS INC 12 DR ELM JR ST N STE 200 Reno NV 89502 USA",)
        + ("ACME PUMPS INC", "12 DR ELM JR ST N STE 200", "Reno", "NV"),
        ("ACME PUMPS INC El Paso TX 79901 USA", "ACME PUMPS INC", None, "El Paso", "TX"),
        ("ACME PUMPS INC PASO TX 79901 USA", "ACME PUMPS INC", None, None, "TX"),
        ("AVERY EXAMPLE 41835 SAMPLE TER Aldie VA 20105-4608 USA",)
        + ("AVERY EXAMPLE", "41835 SAMPLE TER", "Aldie", "VA"),
        ("Avery Example 118 Sample Road Asheville NC 288042243 USA",)
        + ("Avery Example", "118 Sample Road", "Asheville", "NC"),
        ("AVERY EXAMPLE PO BOX 26 Middlesboro KY 40965 USA",)
        + ("AVERY EXAMPLE", "PO BOX 26", "Middlesboro", "KY"),
        ("EXAMPLE, AVERY 47079 220TH AVE Chariton IA 50049 USA",)
        + ("EXAMPLE, AVERY", "47079 220TH AVE", "Chariton", "IA"),
        ("AVERY EXAMPLE 12 COMPANY ST Aldie VA 20105 USA",)
        + ("AVERY EXAMPLE", "12 COMPANY ST", "Aldie", "VA"),
        ("AVERY EXAMPLE Aldie VA 20105 USA", "AVERY EXAMPLE", None, "Aldie", "VA"),
        ("AMERICAN PUMP CO 47061 ELM CT Sioux Falls SD 57108 USA",)
        + ("AMERICAN PUMP CO", "47061 ELM CT", "Sioux Falls", "SD"),
        ("3M", "3M", None, None, None),
        ("3M COMPANY Saint Paul MN 55144 USA", "3M COMPANY", None, "Saint Paul", "MN"),
        ("1st Choice", "1st Choice", None, None, None),
        ("1ST CHOICE LLC 5 ELM ST Reno NV 89502 USA",)
        + ("1ST CHOICE LLC", "5 ELM ST", "Reno", "NV"),
        ("CAP 360 LLC", "CAP 360 LLC", None, None, None),
        ("STAGE 4 SOLUTIONS, INCORPORATED Reno NV 89502 USA",)
        + ("STAGE 4 SOLUTIONS, INCORPORATED", None, "Reno", "NV"),
        ("TEAM 21ST CENTURY PUMPS Reno NV 89502 USA",)
        + ("TEAM 21ST CENTURY PUMPS", None, "Reno", "NV"),
        ("GALE COMPANY OF ILLINOIS LLC Joliet IL 60432 USA",)
        + ("GALE COMPANY OF ILLINOIS LLC", None, "Joliet", "IL"),
        ("SORI CO.,LTD 150, SAMPLE-GIL GUNSAN-SI", "SORI CO.,LTD", None, None, None),
        ("DASIT S.P.A. Milano MI 20122 ITA", "DASIT S.P.A.", None, "Milano", None),
        ("ACME PUMPS INC Reno OH 89502 USA", "ACME PUMPS INC", None, "Reno", None),
        ("12 ELM ST Reno NV 89502 USA", None, None, None, "NV"),
        # The street type is not on any list, and CO is Colorado.
        ("AVERY EXAMPLE 12 ASPEN AV AURORA CO USA 80011-1530 AURORA 80011-1530 USA",)
        + ("AVERY EXAMPLE", None, None, "CO"),
        ("AVERY EXAMPLE 12 ASPEN RUN AURORA CO 80011 USA", "AVERY EXAMPLE", None, None, "CO"),
        ("AVERY EXAMPLE 12 COMPANY RUN Aldie VA 20105 USA",) + ("AVERY EXAMPLE", None, None, "VA"),
        ("AVERY EXAMPLE N12W345 ASPEN XING Aldie VA 20105 USA",)
        + ("AVERY EXAMPLE", None, None, "VA"),
        ("AVERY EXAMPLE 12 Aspen Run Aldie, VA 20105 ACME LLC",)
        + ("AVERY EXAMPLE", None, None, None),
        ("12 ASPEN RUN Reno NV 89502 USA", None, None, None, "NV"),
        ("12-34 ASPEN COMPANY Reno NV 89502 USA", None, None, None, "NV"),
        ("PUMP 8, LP Austin TX 78738 USA", "PUMP 8, LP", None, "Austin", "TX"),
        ("NV 89502 USA", None, None, None, None),
    ],
)
def test_an_awardee_cell_is_read_and_kept(cell, name, street, city, state) -> None:
    winner = sam._winner(f" {cell} ")
    assert winner["awardee_text"] == cell
    assert (
        winner["awardee"],
        winner["awardee_street"],
        winner["awardee_city"],
        winner["awardee_state"],
    ) == (name, street, city, state)
    if winner["awardee_note"]:
        assert re.search(r"\d", cell)
        assert "may be cut short" in winner["awardee_note"] or name is None


def test_an_unsure_name_says_so() -> None:
    assert "may end with the city" in sam._winner("PUMP WORKS YORK NY 10005 USA")["awardee_note"]
    assert "may be cut short" in sam._winner("TEAM 360 PUMPS Reno NV 89502 USA")["awardee_note"]


@pytest.mark.parametrize(
    ("cell", "at_home"),
    [
        ("AVERY EXAMPLE 41835 SAMPLE TER Aldie VA 20105 USA", True),
        ("ACME PUMPS LLC 12 ELM ST APT 3 Aldie VA 20105 USA", True),
        ("ACME PUMPS LLC 12 ELM ST Aldie VA 20105 USA", False),
        ("ACME PUMPS 12 ELM ST STE 3 Aldie VA 20105 USA", False),
        ("SAMPLE UNIVERSITY 12 ELM ST Aldie VA 20105 USA", False),
        ("AVERY EXAMPLE Aldie VA 20105 USA", False),
    ],
)
def test_an_address_that_may_be_a_home_is_labeled(cell, at_home) -> None:
    note = sam._winner(cell)["awardee_address_note"]
    assert note == ("This may be a home address." if at_home else None)


@pytest.mark.parametrize(
    ("cells", "state"),
    [
        ({"PopZip": "77030"}, "TX"),
        ({"PopZip": "77030-1234", "PopCountry": "USA", "State": ""}, "TX"),
        ({"PopStreetAddress": "12 Elm St, Hanahan, SC 29410"}, "SC"),
        ({"PopZip": "AR 72114"}, "AR"),
        ({"PopZip": "06390"}, "NY"),
        ({"PopZip": "96913"}, "GU"),
        ({"PopCountry": "VIR"}, "VI"),
        # Government mail codes under 205 are in Washington, Maryland and Virginia.
        ({"PopZip": "20598"}, None),
        ({"PopZip": "00000"}, None),
        ({"PopZip": "09012"}, None),
        ({"PopStreetAddress": "Norfolk, VA 23511 and Mayport, FL 32228"}, None),
        ({"PopStreetAddress": "12 Elm St, Reno, NV 32228"}, None),
        # The address names another state than the ZIP code.
        ({"PopStreetAddress": "NSA Bethesda, Maryland", "PopZip": "20374"}, None),
        ({"PopStreetAddress": "Fort Drum, NY", "PopZip": "01760"}, None),
        ({"PopStreetAddress": "5 Elm St, Washington, DC", "PopZip": "20374"}, "DC"),
        ({"PopStreetAddress": "Houston, VA Medical Center", "PopZip": "77030"}, "TX"),
        # The buying office is in Germany and the country is blank.
        ({"PopZip": "66877", "State": "AE"}, None),
        ({"PopZip": "66877", "PopCountry": "DEU"}, None),
    ],
)
def test_a_blank_state_comes_from_the_zip_code(cells, state) -> None:
    facts = sam._facts(notice(1, **{"State": "TX", **cells}))
    assert facts["state"] == state
    assert bool(facts["state_note"]) is (state is not None)


async def test_a_state_search_uses_zip_codes_and_skips_work_abroad(settings) -> None:
    rows = [
        notice(1, State="TX", PopZip="77030"),
        notice(2, PopCountry="DEU", PopCity="Ansbach"),
        notice(3, PopCountry="USA"),
        notice(4, PopState="TX"),
    ]
    adapter, _ = build(settings, body(rows))
    result = await call_adapter(adapter, "notices.search", {"state": "TX"})
    seen = {int(row["notice_id"], 16): row["state_note"] for row in result.data["notices"]}
    assert seen == {1: "The state cell is blank. This one comes from the ZIP code.", 4: None}
    assert result.data["left_out"] == {"no_state_named": 1}
    assert await found(adapter, state="TX", include_no_state=True) == [1, 3, 4]


def test_the_zip_table_has_one_state_for_each_prefix() -> None:
    spans = sam._names("zip_prefixes")
    assert set(spans) == {"", *sam._PLACE_CODES}
    codes = [
        number
        for text in spans.values()
        for span in str(text).split()
        for number in range(int(span.split("-")[0]), int(span.split("-")[-1]) + 1)
        if len(span.split("-")[0]) == 3
    ]
    assert len(codes) == len(set(codes))
    # The first and last ZIP code of a few states, from the postal service.
    for code, state in {
        "01001": "MA",
        "05501": "MA",
        "05901": "VT",
        "19970": "DE",
        "20101": "VA",
        "24701": "WV",
        "39901": "GA",
        "73301": "TX",
        "73960": "TX",
        "88595": "TX",
        "83128": "WY",
        "99950": "AK",
        "42223": None,
        "20501": None,
        "99999": None,
        "34001": None,
    }.items():
        assert sam._zip_state(code) == state, code


@pytest.mark.parametrize(
    ("typed", "code"),
    [
        ("U.S. Virgin Islands", "VI"),
        ("US Virgin Islands", "VI"),
        ("Hawai'i", "HI"),
        ("Hawai\u02bbi", "HI"),
        ("CNMI", "MP"),
        ("New York State", "NY"),
        ("State of Texas", "TX"),
        ("Washington", "WA"),
        ("West Virginia", "WV"),
    ],
)
def test_official_state_names_are_read(typed, code) -> None:
    assert sam.NoticeSearch(state=typed).state == code


async def test_an_unknown_agency_is_named_as_the_reason(settings) -> None:
    adapter, _ = build(settings)
    result = await call_adapter(adapter, "notices.search", {"agency": "Ministry of Magic"})
    assert "No agency or office in these notices" in result.data["note"]
    result = await call_adapter(adapter, "notices.search", {"agency": "Army", "naics": "11"})
    assert result.data["total"] == 0
    assert "No agency or office" not in result.data["note"]


async def test_marine_corps_offices_are_found_by_their_numbers(settings) -> None:
    navy = {"Sub-Tier": "DEPT OF THE NAVY", "Office": "COMMANDER"}
    rows = [notice(1, **navy, **{"Sol#": "m0026427Q0001"}), notice(2, **navy)]
    adapter, _ = build(settings, body(rows))
    assert await found(adapter, agency="Marine Corps") == [1]
    assert await found(adapter, agency="USMC") == [1]
    assert await found(adapter, agency="Navy") == [1, 2]


@pytest.mark.parametrize("query", ["SPRHA5-27-R-0170", "SPRHA527R0170", "sprha5 27 r 0170"])
async def test_a_number_is_found_with_and_without_dashes(settings, query) -> None:
    adapter, _ = build(settings, body([notice(1, **{"Sol#": "SPRHA5-27-R-0170"}), notice(2)]))
    assert await found(adapter, query=query) == [1]


INTERIOR = "INTERIOR, DEPARTMENT OF THE"
DEFENSE = "DEPT OF DEFENSE"
ARMY = f"{DEFENSE}|DEPT OF THE ARMY"
NAVY = f"{DEFENSE}|DEPT OF THE NAVY"


@pytest.mark.parametrize(
    ("names", "agency"),
    [
        ("BLM; Bureau of Land Management", f"{INTERIOR}|DEPARTMENTAL OFFICES|BLM ACTIVITY"),
        ("Interior, Bureau of Land Management", f"{INTERIOR}|BUREAU OF LAND MANAGEMENT|UTAH"),
        ("FWS; USFWS; US Fish and Wildlife Service", f"{INTERIOR}|DEPARTMENTAL OFFICES|FWS"),
        ("USGS; U.S. Geological Survey", f"{INTERIOR}|DEPARTMENTAL OFFICES|USGS ACTIVITY"),
        ("Bureau of Reclamation; USBR", f"{INTERIOR}|DEPARTMENTAL OFFICES|RECLAMATION ACTIVITY"),
        ("National Guard; National Guard Bureau", f"{ARMY}|W7N3 USPFO ACTIVITY UT ARNG"),
        ("Army National Guard; ARNG", f"{ARMY}|W7N3 USPFO ACTIVITY UT ARNG"),
        ("Air National Guard; National Guard", f"{ARMY}|W7MX USPFO ACTIVITY CAANG 129"),
        ("USACE Fort Worth District; Corps of Engineers", f"{ARMY}|W076 ENDIST FT WORTH"),
        ("MICC; Mission and Installation Contracting Command", f"{ARMY}|W6QM MICC-FT DRUM"),
        ("NAVSEA; Naval Sea Systems Command", f"{NAVY}|NSWC CRANE"),
        ("NAVAIR; Naval Air Systems Command", f"{NAVY}|NAWC TRAINING SYSTEMS DIV"),
        ("Space Force; USSF", f"{DEFENSE}|DEPT OF THE AIR FORCE|FA8806 SSC/BCK"),
        ("Department of War", f"{DEFENSE}|MISSILE DEFENSE AGENCY (MDA)|"),
        ("NCA; National Cemetery Administration", "VETERANS AFFAIRS||NATIONAL CEMETERY ADMIN"),
        ("CISA; Cybersecurity and Infrastructure Security Agency", "|OPO|CISA ACTIVITY"),
        ("US Embassy Guatemala", "STATE, DEPARTMENT OF||U.S.EMBASSY GUATEMALA CITY"),
        ("FCC; Federal Communications Commission", "FEDERAL COMMUNICATIONS COMMISSION||FCC"),
        ("NCIS", f"{NAVY}|NCIS QUANTICO VA"),
        ("Department of Education", "EDUCATION, DEPARTMENT OF||"),
    ],
)
def test_common_names_find_the_offices_of_an_agency(names, agency) -> None:
    for name in names.split("; "):
        assert sam._agency_test(name)(agency), name


@pytest.mark.parametrize(
    ("name", "agency"),
    [
        ("Air National Guard", f"{ARMY}|W7N3 USPFO ACTIVITY UT ARNG"),
        ("Department of Education", f"{DEFENSE}|DEPT OF DEFENSE EDUCATION ACTIVITY (DODEA)|"),
        ("FCC", "JUSTICE, DEPARTMENT OF|BUREAU OF PRISONS|FCC COLEMAN"),
        ("NCI", f"{NAVY}|NCIS QUANTICO VA"),
        ("NCIS", "HEALTH AND HUMAN SERVICES, DEPARTMENT OF|NATIONAL INSTITUTES OF HEALTH|NIH NCI"),
        ("Defense Intelligence Agency", f"{DEFENSE}|GEOSPATIAL-INTELLIGENCE AGENCY (NGA)|"),
        ("GSA", f"{ARMY}|W7N3 USPFO ACTIVITY UT ARNG"),
    ],
)
def test_common_names_do_not_find_other_agencies(name, agency) -> None:
    assert not sam._agency_test(name)(agency)


def test_each_agency_name_is_listed_once() -> None:
    names = [name for name, _ in sam._agency_names()]
    assert len(names) == len(set(names))


async def test_addresses_and_mailboxes_come_back_as_published(settings) -> None:
    text = "Call Avery Example, avery.example@Yahoo.com. Offers to buyer@example.org."
    street = "Ask avery@hotmail.co.uk " + "at gate 4 " * 40
    cell = "AVERY EXAMPLE 41835 SAMPLE TER Aldie VA 20105-4608 USA"
    rows = [
        notice(
            1,
            Title="Freezer for avery.example@gmail.com",
            Type="Award Notice",
            Awardee=cell,
            PopStreetAddress=street,
            Description=text,
        )
    ]
    adapter, _ = build(settings, body(rows))
    for capability, options, field in (
        ("notices.search", {"query": "freezer", "open_only": False}, "description_excerpt"),
        ("notices.get", {"notice_id": f"{1:032x}"}, "description"),
    ):
        row = (await call_adapter(adapter, capability, options)).data["notices"][0]
        assert row["title"] == "Freezer for avery.example@gmail.com"
        assert row["awardee_text"] == cell
        assert row["place_of_performance"] == row["place_as_published"]["street"] == street.strip()
        assert row[field] == text


def test_personal_mail_is_kept_with_a_label() -> None:
    def contact(name: str, email: str = "", phone: str = ""):
        cells = {"Fullname": name, "Email": email, "Phone": phone}
        return sam._contact(
            notice(1, **{f"PrimaryContact{k}": v for k, v in cells.items()}), "Primary"
        )

    found = contact("Avery Example", "avery.example@Gmail.com", "210-555-0142")
    assert found["email"] == "avery.example@Gmail.com"
    assert found["email_note"] == "This may be a personal mailbox."
    found = contact("Avery Example avery@yahoo.com")
    assert found["name_as_published"] == "Avery Example avery@yahoo.com"
    assert found["email"] == "avery@yahoo.com" and found["email_note"]
    assert "email_note" not in contact("Avery Example", "avery@mygmail.example.org")
    fax = contact("Avery Example Fax 210-555-0142")
    assert fax["phone"] is None and "Fax 210-555-0142" in fax["name_as_published"]
    assert contact("Avery Example 210-555-0142")["phone"] == "210-555-0142"


def test_a_very_long_name_cell_stays_fast() -> None:
    began = time.perf_counter()
    for text in ("a " * 20_000, "1" * 60_000, "x" * 60_000):
        sam._tidy(text)
        sam._contact(notice(1, PrimaryContactFullname=text), "Primary")
    assert time.perf_counter() - began < 1


async def test_every_set_aside_code_and_type_label_is_searchable(settings) -> None:
    codes = {
        "small_business": ["SBA", "SBP", "ESB"],
        "8a": ["8A", "8AN"],
        "hubzone": ["HZC", "HZS"],
        "service_disabled_veteran": ["SDVOSBC", "SDVOSBS"],
        "women_owned": ["WOSB", "EDWOSB", "WOSBSS", "EDWOSBSS"],
        "veteran": ["VSA", "VSS"],
        "indian": ["ISBEE", "IEE", "BICiv"],
        "none": ["NONE"],
    }
    labels = {
        "solicitation": ["Solicitation", "Combined Synopsis/Solicitation"],
        "presolicitation": ["Presolicitation"],
        "sources_sought": ["Sources Sought"],
        "special_notice": ["Special Notice"],
        "award": ["Award Notice"],
        "justification": ["Justification", "Justification and Approval (J&A)"],
        "modification": ["Modification/Amendment/Cancel"],
        "surplus_sale": ["Sale of Surplus Property"],
        "bundling": ["Consolidate/(Substantially) Bundle"],
    }
    for option, column, groups in (
        ("set_aside", "SetASideCode", codes),
        ("notice_type", "Type", labels),
    ):
        cells = [(group, cell) for group, members in groups.items() for cell in members]
        rows = [notice(n, **{column: cell}) for n, (_, cell) in enumerate(cells, 1)]
        adapter, _ = build(settings, body(rows))
        for group in groups:
            wanted = [n for n, (name, _) in enumerate(cells, 1) if name == group]
            assert await found(adapter, **{option: group}, open_only=False) == wanted


def test_a_record_that_never_ends_is_an_error() -> None:
    archive = sam._Archive("v1", None)
    start = body(ROWS) + b'"'
    archive.add(FilePiece(start, 0, 10_000_000, "u", None))
    with pytest.raises(UpstreamError, match="never ends"):
        for at in range(1, 5):
            archive.add(FilePiece(b"x" * 1_000_000, at * 1_000_000, 10_000_000, "u", None))
