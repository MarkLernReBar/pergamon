from __future__ import annotations

import gzip
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.contracts import AdapterResult
from pergamon.errors import InvalidOptions, ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers import website_popularity

RANK = "sites.rank"
COMPARE = "sites.compare_months"
RAW = "https://raw.githubusercontent.com/zakird/crux-top-lists/main/data/global"

NEW = """origin,rank
https://app.example.com,1000
https://steady.example,1000
https://www.example.com,5000
http://example.com,10000
https://grower.example,10000
https://m.mobile.example,50000
https://my-example.com,50000
https://example.com.example.org,50000
https://example.com:8443,100000
https://help.example.com,100000
https://homegoods.com,100000
https://shrinker.example,500000
https://newcomer.example,500000
https://xn--bcher-kva.example,500000
https://www2.example.com,1000000
https://edge.example,10000
"""
YEAR_AGO = """origin,rank
https://steady.example,1000
https://shrinker.example,5000
https://www.example.com,10000
https://app.example.com,50000
https://leaver.example,50000
https://grower.example,100000
https://edge.example,500000
https://filler.example,1000000
"""
WIDE_BANDS = """origin,rank
https://steady.example,1000
https://edge.example,10000
https://www.example.com,100000
https://shrinker.example,10000
https://filler.example,1000000
"""
FILES = {"202611": NEW, "202511": YEAR_AGO, "202102": WIDE_BANDS}

Run = Callable[..., Awaitable[AdapterResult]]


class _Clock(datetime):
    @classmethod
    def now(cls, tz: Any = None) -> datetime:
        return datetime(2027, 1, 5, tzinfo=UTC)


@pytest.fixture
def seen() -> list[str]:
    return []


@pytest.fixture
async def run(settings: Settings, monkeypatch: pytest.MonkeyPatch, seen: list[str]) -> Any:
    monkeypatch.setattr(website_popularity, "datetime", _Clock)
    monkeypatch.setattr(website_popularity, "_FEWEST_ROWS", 4)
    monkeypatch.setattr(website_popularity, "_FULL_ROWS", 5)
    files: dict[str, str | bytes | int] = dict(FILES)

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        assert "example" not in str(request.url)
        body = files.get(request.url.path.rsplit("/", 1)[-1].removesuffix(".csv.gz"), 404)
        if isinstance(body, int):
            return httpx.Response(body)
        content = body if isinstance(body, bytes) else gzip.compress(body.encode())
        return httpx.Response(200, content=content)

    gateway = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    adapter = website_popularity.build_adapters(settings, gateway)[0]

    async def go(
        capability: str, replace: dict[str, str | bytes | int] | None = None, **options: Any
    ) -> AdapterResult:
        files.update(replace or {})
        return await call_adapter(adapter, capability, options)

    yield go
    await gateway.close()


def names(result: AdapterResult, key: str = "sites") -> list[str]:
    return [row["site"] for row in result.data[key]]  # type: ignore[index, call-overload]


async def test_a_site_gives_its_band_and_every_address_under_it(run: Run) -> None:
    result = await run(RANK, domains=["example.com"])
    row = result.data["sites"][0]
    assert row["status"] == "listed"
    assert (row["band"], row["places"]) == (5000, "1,001 to 5,000")
    assert row["address"] == "https://www.example.com"
    assert row["own_addresses"] == [
        {"address": "https://www.example.com", "band": 5000},
        {"address": "http://example.com", "band": 10000},
    ]
    assert (row["busiest_band"], row["busiest_places"]) == (1000, "1 to 1,000")
    assert row["busiest_address"] == "https://app.example.com"
    # my-example.com and example.com.example.org are other people's sites.
    assert row["other_addresses"] == [
        {"address": "https://app.example.com", "band": 1000},
        {"address": "https://example.com:8443", "band": 100000},
        {"address": "https://help.example.com", "band": 100000},
        {"address": "https://www2.example.com", "band": 1000000},
    ]
    assert row["other_addresses_total"] == 4
    assert row["why"] == (
        "example.com is in places 1,001 to 5,000 worldwide for 2026-11. https://app.example.com "
        "under it is more popular, in places 1 to 1,000."
    )
    assert result.data["month"] == "2026-11"
    assert result.data["compared_with"] is None
    assert result.data["bands"] == [1000, 5000, 10000, 50000, 100000, 500000, 1000000]
    assert result.data["files"][0]["web_addresses"] == 16
    assert result.data["files"][0]["url"].endswith("/blob/main/data/global/202611.csv.gz")
    assert "not a visit count" in result.data["note"]
    assert result.source_urls == [f"{RAW}/202611.csv.gz"]


async def test_the_record_carries_the_band_and_no_given_text(run: Run) -> None:
    result = await run(RANK, domains=["pat@example.com"])
    [record] = result.primitives
    assert record.kind == "observation"
    assert record.id == "crux-popularity:example.com:2026-11"
    assert (record.metric, record.value) == ("popularity_band", 5000)
    assert record.observed_at == datetime(2026, 11, 1, tzinfo=UTC)
    assert record.identifiers == {"domain": "example.com"}
    assert record.attributes["busiest_band"] == 1000
    assert "pat" not in record.model_dump_json()


async def test_every_way_to_write_a_site_is_one_site(run: Run) -> None:
    given = [
        "example.com",
        "WWW.Example.COM.",
        "http://example.com",
        "https://www.example.com:443/contact?ref=a#top",
        "pat@example.com",
        "Pat Sample <pat@www.example.com>",
        "mailto:pat@example.com",
        "example.com?ref=pat@mail.example",
        "example.com#pat@mail.example",
        "example.com/@pat",
        "mailto:pat@example.com?cc=lee@mail.example",
        "Sales #1 / West <pat@example.com>",
        "https://example.com?next=https://mail.example/",
    ]
    result = await run(RANK, domains=given)
    assert names(result) == ["example.com"]
    assert result.data["sites"][0]["given"] == given
    assert "An email address was read as its domain" in result.data["note"]
    assert "A link was read as its site" in result.data["note"]


async def test_notes_about_links_and_emails_only_come_when_needed(run: Run) -> None:
    result = await run(
        RANK, domains=["https://example.com/?a=1", "example.com?ref=pat@mail.example"]
    )
    assert "email" not in result.data["note"]
    assert "link" not in result.data["note"]
    for link in ("https://www.example.com/@sample", "example.com/~sample"):
        result = await run(RANK, domains=[link])
        assert "A link was read as its site" in result.data["note"]
        assert "email" not in result.data["note"]


async def test_the_note_says_who_is_counted(run: Run) -> None:
    note = (await run(RANK, domains=["example.com"])).data["note"]
    assert "in Chrome on computers and Android. Chrome on iPhone and other browsers are" in note


async def test_a_pasted_text_is_split_and_other_scripts_match(run: Run) -> None:
    result = await run(RANK, domains="steady.example, b\u00fccher.example\ngrower.example")
    assert names(result) == ["steady.example", "grower.example", "xn--bcher-kva.example"]


async def test_a_subdomain_is_its_own_site(run: Run) -> None:
    row = (await run(RANK, domains=["app.example.com"])).data["sites"][0]
    assert (row["site"], row["band"], row["other_addresses_total"]) == ("app.example.com", 1000, 0)


async def test_the_list_of_other_addresses_is_cut_and_counted(run: Run) -> None:
    result = await run(RANK, domains=["example.com"], max_other_addresses=1)
    row = result.data["sites"][0]
    assert [each["band"] for each in row["other_addresses"]] == [1000]
    assert row["other_addresses_total"] == 4


async def test_absent_sites_say_why(run: Run) -> None:
    result = await run(RANK, domains=["nobody.example", "mobile.example", "shop.steady.example"])
    rows = {row["site"]: row for row in result.data["sites"]}
    nobody = rows["nobody.example"]
    assert (nobody["status"], nobody["band"], nobody["places"]) == ("not_listed", None, None)
    assert nobody["why"] == (
        "nobody.example is not in the top 1,000,000 for 2026-11. Either fewer people use it, or "
        "Google leaves it out, as it does with sites closed to search engines. It can still have "
        "visitors."
    )
    assert nobody["parent_site"] is None
    mobile = rows["mobile.example"]
    assert (mobile["status"], mobile["band"]) == ("only_other_addresses", None)
    assert "https://m.mobile.example under it is in places 10,001 to 50,000" in mobile["why"]
    assert rows["shop.steady.example"]["parent_site"] == {
        "site": "steady.example",
        "band": 1000,
        "places": "1 to 1,000",
    }
    assert "steady.example above it" in rows["shop.steady.example"]["why"]
    assert result.data["counts"] == {"only_other_addresses": 1, "not_listed": 2}
    assert len(result.primitives) == 3


async def test_what_is_not_a_site_is_named_with_the_reason(run: Run) -> None:
    given = ["Home Goods", "com.br", "stripes", "192.0.2.1", ""]
    result = await run(RANK, domains=given)
    skipped = {row["given"]: row["why"] for row in result.data["skipped"]}
    assert list(skipped) == given
    assert "The list has homegoods.com. Check" in skipped["Home Goods"]
    assert "ending that many sites share" in skipped["com.br"]
    assert skipped["stripes"].startswith("This is a name")
    assert "The list has" not in skipped["stripes"]
    assert result.data["count"] == 0
    assert result.data["note"].startswith("Values without an answer: 5. See skipped")


async def test_an_ending_that_is_itself_a_listed_site_is_answered(run: Run) -> None:
    more = NEW + "https://www.gov.zz,1000\nhttps://tax.gov.zz,5000\nhttps://www.com.zz,50000\n"
    given = ["www.gov.zz", "https://www.gov.zz/browse", "com.br", "none.com.zz", "www.com"]
    result = await run(RANK, replace={"202611": more}, domains=given)
    rows = {row["site"]: row for row in result.data["sites"]}
    assert (rows["gov.zz"]["band"], rows["gov.zz"]["given"]) == (1000, given[:2])
    assert [row["given"] for row in result.data["skipped"]] == ["com.br"]
    # www.com.zz does not own the sites that end in com.zz.
    assert rows["none.com.zz"]["parent_site"] is None
    assert rows["www.com"]["status"] == "not_listed"
    # A site that left the list is still answered.
    result = await run(
        COMPARE,
        replace={"202511": more, "202610": NEW},
        domains=["gov.zz"],
        to_month="2026-10",
        from_month="2025-11",
    )
    assert [row["change"] for row in result.data["sites"]] == ["left"]


async def test_the_site_above_gives_its_best_band(run: Run) -> None:
    [row] = (await run(RANK, domains=["shop.example.com"])).data["sites"]
    assert (row["parent_site"]["site"], row["parent_site"]["band"]) == ("example.com", 5000)


async def test_an_ending_no_listed_site_has_is_a_likely_typing_mistake(run: Run) -> None:
    more = NEW + "https://www.jsample.com,50000\n"
    given = ["J.Sample", "www.homegoods.con", "nobody.example"]
    result = await run(RANK, replace={"202611": more}, domains=given, beyond=1000000)
    skipped = {row["given"]: row["why"] for row in result.data["skipped"]}
    assert skipped == {
        "J.Sample": (
            "No listed site ends in .sample. Check the spelling. The list has jsample.com. Check "
            "that it is the right company first."
        ),
        "www.homegoods.con": "No listed site ends in .con. Check the spelling.",
    }
    assert names(result) == ["nobody.example"]


@pytest.mark.parametrize(
    ("name", "sites"),
    [
        ("My-Example", "my-example.com"),
        ("My Example", "my-example.com"),
        ("Home-Goods", "homegoods.com"),
        ("Dr. Sample", "drsample.com"),
        ("H\u00f4me Good's", "homegoods.com"),
        ("7-Sample", "7-sample.com and 7sample.com"),
    ],
)
async def test_a_company_name_gets_a_hint(run: Run, name: str, sites: str) -> None:
    more = NEW + "".join(
        f"https://www.{site}.com,50000\n" for site in ("drsample", "7-sample", "7sample")
    )
    result = await run(RANK, replace={"202611": more}, domains=[name])
    [skipped] = result.data["skipped"]
    assert f"The list has {sites}. Check that" in skipped["why"]


async def test_competitors_come_most_popular_first(run: Run) -> None:
    asked = ["nobody.example", "shrinker.example", "example.com", "mobile.example", "edge.example"]
    result = await run(RANK, domains=asked)
    assert names(result) == [
        "example.com",
        "edge.example",
        "shrinker.example",
        "nobody.example",
        "mobile.example",
    ]
    busy = await run(RANK, domains=asked, use_busiest_address=True)
    assert names(busy)[2:4] == ["mobile.example", "shrinker.example"]


async def test_filter_by_size_of_audience(run: Run) -> None:
    asked = ["steady.example", "example.com", "grower.example", "mobile.example", "nobody.example"]
    top = await run(RANK, domains=asked, top=5000)
    assert names(top) == ["steady.example", "example.com"]
    assert names(top, "left_out") == ["grower.example", "mobile.example", "nobody.example"]
    assert top.data["left_out"][0]["band"] == 10000
    assert top.data["note"].startswith("Sites that do not fit the filter: 3. See left_out")
    assert top.page is not None and top.page.total == 2
    small = await run(RANK, domains=asked, beyond=5000)
    assert names(small) == ["grower.example", "mobile.example", "nobody.example"]
    middle = await run(RANK, domains=asked, top=50000, beyond=1000, use_busiest_address=True)
    assert names(middle) == ["grower.example", "mobile.example"]


async def test_compare_with_a_year_ago(run: Run) -> None:
    asked = [
        "steady.example",
        "grower.example",
        "shrinker.example",
        "newcomer.example",
        "leaver.example",
        "nobody.example",
    ]
    result = await run(COMPARE, domains=asked)
    rows = {row["site"]: row for row in result.data["sites"]}
    assert {site: row["change"] for site, row in rows.items()} == {
        "grower.example": "up",
        "newcomer.example": "entered",
        "shrinker.example": "down",
        "leaver.example": "left",
        "steady.example": "same",
        "nobody.example": "not_listed",
    }
    assert names(result) == [
        "grower.example",
        "newcomer.example",
        "shrinker.example",
        "leaver.example",
        "steady.example",
        "nobody.example",
    ]
    assert rows["grower.example"]["why"] == (
        "grower.example rose from places 50,001 to 100,000 in 2025-11 to 5,001 to 10,000 in "
        "2026-11."
    )
    assert "fell from places 1,001 to 5,000" in rows["shrinker.example"]["why"]
    assert "outside the top 1,000,000" in rows["leaver.example"]["why"]
    assert rows["grower.example"]["from"]["band"] == 100000
    assert rows["grower.example"]["to"]["band"] == 10000
    assert (result.data["month"], result.data["compared_with"]) == ("2026-11", "2025-11")
    assert result.source_urls == [f"{RAW}/202511.csv.gz", f"{RAW}/202611.csv.gz"]
    assert "A move of one band can be small" in result.data["note"]
    assert (result.primitives[0].metric, result.primitives[0].value) == (
        "popularity_band_change",
        "up",
    )


async def test_changed_only_and_the_busiest_address(run: Run) -> None:
    result = await run(COMPARE, domains=["example.com", "steady.example"], changed_only=True)
    assert names(result) == ["example.com"]
    assert names(result, "left_out") == ["steady.example"]
    assert result.data["counts"] == {"up": 1, "same": 1}
    busy = await run(COMPARE, domains=["example.com"], use_busiest_address=True)
    assert busy.data["sites"][0]["why"] == (
        "The busiest address under example.com rose from places 5,001 to 10,000 in 2025-11 to "
        "1 to 1,000 in 2026-11."
    )


async def test_a_comparison_names_the_listed_address_under_an_absent_site(run: Run) -> None:
    old = YEAR_AGO + "https://m.mobile.example,100000\nhttps://newcomer.example,5000\n"
    new = NEW.replace("https://newcomer.example", "https://jobs.newcomer.example")
    result = await run(
        COMPARE,
        replace={"202511": old, "202611": new},
        domains=["mobile.example", "newcomer.example", "steady.example"],
        changed_only=True,
    )
    [left] = result.data["sites"]
    assert (left["change"], left["from"]["status"], left["to"]["status"]) == (
        "left",
        "listed",
        "only_other_addresses",
    )
    assert left["why"].endswith(
        "Google leaves it out. https://jobs.newcomer.example under it was in places 100,001 to "
        "500,000 in 2026-11. Set use_busiest_address to true to compare the busiest address."
    )
    assert result.primitives[0].summary == left["why"]
    assert result.data["left_out"] == [
        {
            "site": "steady.example",
            "given": ["steady.example"],
            "change": "same",
            "why": "steady.example stayed in places 1 to 1,000 from 2025-11 to 2026-11.",
        },
        {
            "site": "mobile.example",
            "given": ["mobile.example"],
            "change": "not_listed",
            "why": (
                "mobile.example is not listed in 2025-11 or 2026-11. It is outside the top "
                "1,000,000, or Google leaves it out. https://m.mobile.example under it was in "
                "places 50,001 to 100,000 in 2025-11. https://m.mobile.example under it was in "
                "places 10,001 to 50,000 in 2026-11. Set use_busiest_address to true to compare "
                "the busiest address."
            ),
        },
    ]
    busy = await run(COMPARE, domains=["newcomer.example"], use_busiest_address=True)
    assert "Set use_busiest_address" not in busy.data["sites"][0]["why"]


SHORT = "origin,rank\nhttps://steady.example,1000\nhttps://a.example,1000\n"
SHORT += "https://b.example,1000\nhttps://m.mobile.example,1000000\n"


async def test_an_incomplete_month_does_not_invent_a_change(run: Run) -> None:
    gap = (
        "The 2026-10 list is incomplete, with 4 of 5 web addresses. A site missing from it may "
        "still have been popular."
    )
    asked = ["grower.example", "steady.example", "nobody.example"]
    after = await run(COMPARE, replace={"202610": SHORT}, domains=asked, from_month="2026-10")
    rows = {row["site"]: row for row in after.data["sites"]}
    assert {site: row["change"] for site, row in rows.items()} == {
        "grower.example": "unclear",
        "steady.example": "same",
        "nobody.example": "not_listed",
    }
    assert rows["grower.example"]["why"] == (
        "grower.example was in places 5,001 to 10,000 in 2026-11 and is missing from 2026-10, so "
        f"a change cannot be told. {gap}"
    )
    assert rows["nobody.example"]["why"].endswith(gap)
    assert gap not in rows["steady.example"]["why"]
    assert after.data["note"].startswith(gap)
    before = await run(
        COMPARE, domains=["grower.example"], from_month="2025-11", to_month="2026-10"
    )
    assert before.data["sites"][0]["why"].startswith(
        "grower.example was in places 50,001 to 100,000 in 2025-11 and is missing from 2026-10, so"
    )
    full = await run(COMPARE, domains=["grower.example"])
    assert "incomplete" not in full.data["note"]


async def test_an_incomplete_newest_month_is_named(run: Run) -> None:
    result = await run(
        RANK, replace={"202611": SHORT}, domains=["grower.example", "mobile.example", "a.example"]
    )
    rows = {row["site"]: row["why"] for row in result.data["sites"]}
    assert "The 2026-11 list is incomplete" in rows["grower.example"]
    assert "The 2026-11 list is incomplete" in rows["mobile.example"]
    assert "incomplete" not in rows["a.example"]
    assert result.data["note"].startswith("The 2026-11 list is incomplete")


async def test_the_default_start_is_never_before_the_first_month(run: Run) -> None:
    result = await run(
        COMPARE, replace={"202103": NEW}, domains=["example.com"], to_month="2021-03"
    )
    assert result.data["compared_with"] == "2021-02"


async def test_older_files_with_wider_bands_do_not_invent_a_change(run: Run) -> None:
    result = await run(
        COMPARE,
        domains=["edge.example", "example.com", "steady.example", "shrinker.example"],
        from_month="Feb 2021",
    )
    rows = {row["site"]: row for row in result.data["sites"]}
    # Both files say 10,000. In 2021 that began at place 1,001.
    assert rows["edge.example"]["change"] == "unclear"
    assert rows["edge.example"]["from"]["places"] == "1,001 to 10,000"
    assert "The bands overlap" in rows["edge.example"]["why"]
    assert rows["example.com"]["change"] == "up"
    assert rows["steady.example"]["change"] == "same"
    assert rows["shrinker.example"]["change"] == "down"


@pytest.mark.parametrize(
    "text", ["2025-11", "202511", "11/2025", "Nov 2025", "november 2025", "2025/11"]
)
async def test_months_in_any_spelling(run: Run, text: str) -> None:
    result = await run(COMPARE, domains=["example.com"], from_month=text, to_month="2026-11")
    assert result.data["compared_with"] == "2025-11"


async def test_months_that_have_no_list(run: Run) -> None:
    with pytest.raises(ResourceNotFound, match="no list for 2026-12"):
        await run(COMPARE, domains=["example.com"], to_month="2026-12")
    with pytest.raises(InvalidOptions, match="before 2026-11"):
        await run(COMPARE, domains=["example.com"], from_month="2026-11")


@pytest.mark.parametrize(
    ("capability", "options"),
    [
        (RANK, {"domains": []}),
        (RANK, {"domains": ["a.example"] * 201}),
        (RANK, {"domains": ["a" * 2001]}),
        (RANK, {"domains": ["a.example"], "max_other_addresses": 101}),
        (RANK, {"domains": ["a.example"], "top": 20000}),
        (RANK, {"domains": ["a.example"], "top": 1000, "beyond": 1000}),
        (RANK, {"domains": ["a.example"], "country": "US"}),
        (COMPARE, {"domains": ["a.example"], "from_month": "2021-01"}),
        (COMPARE, {"domains": ["a.example"], "from_month": "2025-13"}),
        (COMPARE, {"domains": ["a.example"], "from_month": "last year"}),
    ],
)
async def test_bad_options(run: Run, capability: str, options: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        await run(capability, **options)


async def test_the_newest_month_is_found_once(run: Run, seen: list[str]) -> None:
    await run(RANK, domains=["example.com"])
    await run(RANK, domains=["steady.example"])
    assert seen == [f"{RAW}/202612.csv.gz", f"{RAW}/202611.csv.gz"]


async def test_only_a_few_months_stay_in_memory(run: Run, seen: list[str]) -> None:
    more = {f"20260{number}": NEW for number in range(1, 5)}
    for number in range(1, 5):
        await run(
            COMPARE,
            replace=more,
            domains=["example.com"],
            from_month=f"2026-0{number}",
            to_month="2026-11",
        )
    assert seen.count(f"{RAW}/202601.csv.gz") == 1
    assert seen.count(f"{RAW}/202611.csv.gz") == 2


async def test_a_refusal_is_not_read_as_a_missing_month(run: Run, seen: list[str]) -> None:
    with pytest.raises(UpstreamError, match="HTTP 403"):
        await run(RANK, replace={"202612": 403}, domains=["example.com"])
    assert len(seen) == 1
    with pytest.raises(UpstreamError, match="HTTP 403"):
        await run(COMPARE, replace={"202511": 403}, domains=["a.example"], to_month="2026-11")


async def test_no_list_for_half_a_year(run: Run, seen: list[str]) -> None:
    with pytest.raises(UpstreamError, match="last six months"):
        await run(RANK, replace={"202611": 404}, domains=["example.com"])
    assert len(seen) == 6


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (NEW.replace("origin,rank", "origin,score"), "no longer has the columns"),
        (NEW + "https://broken.example,many\n", "a row that cannot be read"),
        (NEW + "broken.example,1000\n", "a row that cannot be read"),
        ("origin,rank\nhttps://a.example,1000\n", "has only 1 rows"),
        (gzip.compress(NEW.encode())[:-12], "cut off or not a gzip file"),
        (b"<html>Not a list</html>", "cut off or not a gzip file"),
    ],
)
async def test_a_broken_file_is_an_error_and_not_an_absence(
    run: Run, content: str | bytes, message: str
) -> None:
    with pytest.raises(UpstreamError, match=message):
        await run(RANK, replace={"202611": content}, domains=["example.com"])
    fixed = await run(RANK, replace={"202611": NEW}, domains=["example.com"])
    assert fixed.data["count"] == 1


async def test_a_file_that_unpacks_too_large_is_refused(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(website_popularity, "_MAX_ROWS", 10)
    with pytest.raises(UpstreamError, match="longer than 10 rows"):
        await run(RANK, domains=["example.com"])


def test_the_descriptor(settings: Settings) -> None:
    gateway = HttpGateway(settings, resolve_dns=False)
    adapter = website_popularity.build_adapters(settings, gateway)[0]
    assert adapter.primitive_capabilities() == {RANK, COMPARE}
    assert adapter.primitive_capabilities() == {c.id for c in adapter.descriptor.capabilities}
    assert adapter.cacheable is False
    assert "CC BY 4.0" in (adapter.descriptor.license or "")
    assert "states no license" in (adapter.descriptor.license or "")
