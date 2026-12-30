from __future__ import annotations

from array import array
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import InvalidOptions, ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers import health_records as module

EPIC = ("Epic Systems Corporation", "EpicCare Ambulatory Base")
ATHENA = ("athenahealth, Inc.", "athenaClinicals")
ADD_ON = ("Surescripts, LLC", "Record Locator")
NPIS = [f"10000000{n:02}" for n in range(12)]
HEADER = "url,api_information_source_name,created_at,updated,list_source,api_developer_name"


def year(groups: list[list[Any]], sets: list[list[tuple[str, str]]], rows: list[tuple[int, int]]):
    rows = sorted(rows)
    return {
        "groups": groups,
        "sets": sets,
        "npis": array("I", [npi for npi, _ in rows]),
        "members": array("H", [group for _, group in rows]),
    }


@pytest.fixture(autouse=True)
def prepared(monkeypatch: pytest.MonkeyPatch) -> None:
    """Three groups. The first one moved from athenahealth to Epic."""
    people = [int(npi) for npi in NPIS]
    now = year(
        [["Group", "OH", 9, 0], ["Group", "KY", 3, 1], ["Individual", "OH", 1, 2]],
        [[EPIC, ADD_ON], [ATHENA], [ADD_ON]],
        [*((n, 0) for n in people[:6]), *((n, 1) for n in people[5:8]), (people[8], 2)],
    )
    before = year(
        [["Group", "OH", 8, 0], ["Group", "KY", 3, 0]],
        [[ATHENA]],
        [*((n, 0) for n in people[:4]), *((n, 1) for n in people[6:8])],
    )
    data = module._unpack(module.pack_clinicians({2023: before, 2024: now}, "2026-12-25"))
    hospital = {
        "street": "1 Main St", "city": "LIMA", "state": "OH", "zip": "45801", "county": "ALLEN",
        "phone": "(555) 555-0100", "meets_program": "Y", "period": ["01/01/2025", "12/31/2025"],
        "certification_id": "2025CEXAMPLE001", "shared_by": 9,
    }  # fmt: skip
    hospitals = [
        hospital | {"ccn": "360001", "name": "EXAMPLE LAKE HOSPITAL", "named_by": [],
                    "system": "Epic", "basis": "same_certification_id", "agreeing": 7,
                    "disagreeing": 1},
        hospital | {"ccn": "360002", "name": "EXAMPLE HILL HOSPITAL",
                    "named_by": ["Epic", "MEDITECH"], "system": None, "basis": None,
                    "agreeing": None, "disagreeing": None, "city": "AKRON"},
    ]  # fmt: skip
    monkeypatch.setattr(module, "_clinicians", lambda: data)
    monkeypatch.setattr(module, "_hospital_file", lambda: ("2026-12-25", hospitals))
    module._changes.cache_clear()
    module._all_systems.cache_clear()
    yield
    module._changes.cache_clear()
    module._all_systems.cache_clear()


def daily(*lines: str) -> str:
    filler = [
        f"https://x.test/{n},Filler {n},,12/24/26 1:00,https://l.test,MDLAND" for n in range(99)
    ]
    return "\n".join([HEADER, *lines, *filler]) + "\n"


async def ask(settings, capability: str, options: dict[str, object], serve=None) -> Any:
    http = HttpGateway(
        settings, transport=httpx.MockTransport(serve or (lambda r: 1 / 0)), resolve_dns=False
    )
    try:
        return await call_adapter(module.build_adapters(settings, http)[0], capability, options)
    finally:
        await http.close()


def test_one_name_for_each_system() -> None:
    assert module.record_system("Cerner Corporation") == "Oracle Health (Cerner)"
    assert module.record_system("Oracle Health") == "Oracle Health (Cerner)"
    assert module.record_system("eClinicalWorks, LLC") == "eClinicalWorks"
    assert module.record_system("Some Small  Vendor") == "Some Small Vendor"
    assert module.resolve_system("cerner") == "Oracle Health (Cerner)"
    with pytest.raises(InvalidOptions, match="No record system here is called Nosuch"):
        module.resolve_system("Nosuch")


def test_same_hospital_name_in_two_spellings() -> None:
    assert module.name_key("ST. MARY'S MED CTR, INC") == module.name_key(
        "Saint Marys Medical Center"
    )


async def test_clinician_with_products_and_year_before(settings) -> None:
    result = await ask(settings, "clinicians.lookup", {"npis": [NPIS[0], "1999999999"]})
    person = result.data["clinicians"][0]
    assert person["record_systems"] == ["Epic"]
    assert [(r["year"], r["record_systems"]) for r in person["reports"]] == [
        (2024, ["Epic"]),
        (2023, ["athenahealth"]),
    ]
    assert [p["add_on"] for p in person["reports"][0]["certified_products"]] == [False, True]
    assert result.data["not_found"] == ["1999999999"]
    assert result.primitives[0].identifiers == {"npi": NPIS[0]}


async def test_practice_system_needs_one_group_with_a_third_of_the_people(settings) -> None:
    whole = await ask(settings, "clinicians.lookup", {"npis": NPIS[:6]})
    assert whole.data["practice"]["record_systems"] == ["Epic"]
    assert whole.data["practice"]["year"] == 2024
    # Two of eight people report through another employer, which proves nothing for this practice.
    assert module.practice_system([*NPIS[6:8], *range(2_000_000_000, 2_000_000_006)]) is None
    assert module.practice_system([NPIS[0], NPIS[7]]) is None
    # An add-on is not a record system.
    assert module.practice_system([NPIS[8]]) is None
    assert module.practice_system([2_000_000_000]) is None


async def test_practice_that_reported_together_only_the_year_before(settings) -> None:
    strangers = [str(2_000_000_000 + n) for n in range(6)]
    asked = [NPIS[0], NPIS[6], *strangers[:2]]
    result = await ask(settings, "clinicians.lookup", {"npis": asked})
    assert result.data["practice"] is None
    assert result.data["practice_the_year_before"] is None
    assert (
        "no group that names a record system holds a third of these 4"
        in (result.data["practice_note"])
    )

    # The people of one group in 2023 are spread over several groups in 2024.
    data = module._clinicians()
    newest = replace(data.years[0], npis=array("I", [int(NPIS[0])]), members=array("H", [0]))
    moved = replace(data, years=(newest, data.years[1]))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(module, "_clinicians", lambda: moved)
        result = await ask(settings, "clinicians.lookup", {"npis": [*NPIS[:4], *strangers]})
    assert result.data["practice"] is None
    before = result.data["practice_the_year_before"]
    assert (before["year"], before["record_systems"]) == (2023, ["athenahealth"])
    assert before["clinicians_in_that_report"] == 4
    assert "For 2023, 4 of the 10 reported through one group of 8" in result.data["practice_note"]


async def test_groups_by_system_state_and_change(settings) -> None:
    result = await ask(settings, "groups.search", {"system": "epic", "state": "Ohio"})
    row = result.data["groups"][0]
    assert (row["clinicians"], row["clinicians_in_file"], row["record_systems"]) == (9, 6, ["Epic"])
    assert row["changed_system"] is True
    assert row["systems_the_year_before"] == {"athenahealth": 4}
    assert row["sample_npis"] == NPIS[:6]
    stayed = await ask(settings, "groups.search", {"changed": False, "state": "KY"})
    assert [r["record_systems"] for r in stayed.data["groups"]] == [["athenahealth"]]
    # Nobody can say whether a group without a record system changed it.
    assert (await ask(settings, "groups.search", {"changed": True})).data["total"] == 1


async def test_hospitals_say_how_the_system_is_known(settings) -> None:
    result = await ask(settings, "hospitals.search", {"query": "Example", "state": "OH"})
    hill, lake = result.data["hospitals"]
    assert (lake["record_system"], lake["basis"]) == ("Epic", "same_certification_id")
    assert (lake["names_that_support_it"], lake["names_against_it"]) == (7, 1)
    assert (lake["period_start"], lake["period_end"]) == ("2025-01-01", "2025-12-31")
    assert (hill["record_system"], hill["listed_by_several"]) == (None, ["Epic", "MEDITECH"])
    only = await ask(settings, "hospitals.search", {"state": "OH", "system": "Epic"})
    assert [r["ccn"] for r in only.data["hospitals"]] == ["360001"]
    assert "1 other hospitals in the same search have no known system" in only.data["note"]
    with pytest.raises(ResourceNotFound, match="990001"):
        await ask(settings, "hospitals.search", {"ccn": "990001"})
    with pytest.raises(InvalidOptions, match="No hospital here is matched"):
        await ask(settings, "hospitals.search", {"state": "OH", "system": "athenahealth"})


async def test_daily_list_ranks_a_customer_before_a_place_of_service(settings) -> None:
    today = datetime.now(UTC).date()
    text = daily(
        'https://a.test,"Example Clinic East;Other Home",,12/24/26 1:00,https://a.list,'
        '"athenahealth, Inc."',
        "https://e.test/r4,Example Clinic,,12/25/26 1:00,https://e.list,Epic Systems Corporation",
        "https://e.test/dstu2,Example Clinic,,12/25/26 1:00,https://e.list,"
        "Epic Systems Corporation",
    )
    seen: list[str] = []

    def serve(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if f"{today - timedelta(days=1):%m_%d_%Y}" not in request.url.path:
            return httpx.Response(404)
        return httpx.Response(200, text=text)

    result = await ask(settings, "organizations.search", {"query": "Example Clinic"}, serve)
    assert len(seen) == 2
    first, second = result.data["organizations"]
    assert (first["name"], first["record_system"], first["listed_as"]) == (
        "Example Clinic",
        "Epic",
        "customer",
    )
    assert (first["endpoint_count"], first["last_checked"]) == (2, "2026-12-25")
    assert (second["listed_as"], second["listed_with"]) == ("one_of_several_places", ["Other Home"])
    assert result.data["file_day"] == (today - timedelta(days=1)).isoformat()


@pytest.mark.parametrize(
    ("reply", "message"),
    [
        (httpx.Response(200, text="<html>Not here</html>"), "has no column"),
        (httpx.Response(200, text=f"{HEADER}\n"), "only 0 named systems"),
        (httpx.Response(404), "no Lantern file in the last 8 days"),
        (httpx.Response(403), "403"),
    ],
)
async def test_foreign_reply_is_an_error(settings, reply, message: str) -> None:
    with pytest.raises(UpstreamError, match=message):
        await ask(settings, "organizations.search", {"query": "Example"}, lambda r: reply)


@pytest.mark.parametrize(
    ("capability", "options"),
    [
        ("clinicians.lookup", {"npis": ["12345"]}),
        ("groups.search", {}),
        ("groups.search", {"state": "OH", "min_clinicians": 9, "max_clinicians": 2}),
        ("hospitals.search", {"known_only": True}),
        ("organizations.search", {}),
    ],
)
async def test_bad_options(settings, capability: str, options: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        await ask(settings, capability, options)


def test_shipped_files_open() -> None:
    from importlib.resources import files
    from lzma import decompress

    folder = files("pergamon.data")
    data = module._unpack(decompress(folder.joinpath(module.CLINICIAN_FILE).read_bytes()))
    assert [year.year for year in data.years] == [2024, 2023]
    for one in data.years:
        assert len(one.npis) == len(one.members) > 250_000
        assert all(a <= b for a, b in zip(one.npis, one.npis[1:], strict=False))
        assert max(one.members) < len(one.groups)
    assert max(data.years[0].npis) < 2_000_000_000
