from __future__ import annotations

from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import InvalidOptions, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers import census_languages as module

GROUPS = len(module._LANGUAGES)
SPANISH, VIETNAMESE = 0, module._LANGUAGES.index("Vietnamese")


def people(geo_id: str, total: int, limited: dict[int, int]) -> str:
    """One row: total, English only, then speakers, very well and less than very well."""
    cells = [total, 10, total - sum(limited.values()) * 2, module._NO_MARGIN]
    for n in range(GROUPS):
        some = limited.get(n, 0)
        cells += [some * 2, 5, some, 4, some, 3]
    return "|".join([geo_id, *map(str, cells)]) + "\n"


def homes(geo_id: str, total: int, spanish: int) -> str:
    cells = [total, 9, total - spanish * 2, 9, spanish * 2, 9, spanish, 3, spanish, 9]
    return "|".join([geo_id, *map(str, cells + [0, 9] * 9)]) + "\n"


def named(geo_id: str, state: str, name: str) -> str:
    return "|".join(["ACSSF", state, *[""] * 38, geo_id, name, "", "", ""]) + "\n"


def detail(geo_id: str, total: int, speakers: dict[str, int]) -> str:
    cells = [total, 10, total - sum(speakers.values()), 10]
    for name in module._DETAILED:
        some = speakers.get(name, 0)
        cells += [some, 5, some - some // 4, 4, some // 4, 3]
    return "|".join([geo_id, *map(str, cells)]) + "\n"


class Census:
    """The four files, each with one block for counties and one for the states."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        places = [
            ("0500000US39003", "OH", "Allen County, Ohio", 1000, {SPANISH: 50, VIETNAMESE: 2}),
            ("0500000US39005", "OH", "Allenby County, Ohio", 5000, {SPANISH: 100}),
            ("0500000US21005", "KY", "Do\u00f1a County, Kentucky", 200, {VIETNAMESE: 40}),
        ]
        codes = [f"{n:02}" for n in range(1, 53)]
        rows = [(f"0400000US{code}", "OH" if code == "39" else f"S{code}") for code in codes]
        self.files = {
            module._PEOPLE: "head\n" + "".join(people(g, t, limit) for g, _, _, t, limit in places),
            module._HOMES: "head\n" + "".join(
                homes(g, 400, n) for (g, *_), n in zip(places, (20, 30, 25), strict=True)
            ),
            module._NAMES: "head\n" + "".join(named(g, s, n) for g, s, n, *_ in places),
        }
        blocks = {"county": (3, ("0500000US",), self._after_head())}
        for url, line in (
            (module._PEOPLE, lambda g, s: people(g, 100, {SPANISH: 1})),
            (module._HOMES, lambda g, s: homes(g, 50, 1)),
            (module._NAMES, lambda g, s: named(g, s, f"State {s}")),
        ):
            self.files[url] += "".join(line(g, s) for g, s in rows)
        start = [end for _, end in blocks["county"][2]]
        blocks["state"] = (52, ("0400000US",), [*zip(start, self._sizes(), strict=True)])
        for kind, (count, prefixes, spans) in blocks.items():
            monkeypatch.setitem(module._BLOCKS, kind, module._Block(prefixes, count, *spans))
        country = detail("0100000US", 9000, {"Spanish": 900})
        self.files[module._DETAIL] = country + "".join(
            detail(g, 1000, {"Haitian": 40 if s == "OH" else 4, "Spanish": 8}) for g, s in rows
        )
        monkeypatch.setattr(module, "_US_DETAIL", (0, len(country)))
        size = len(self.files[module._DETAIL])
        monkeypatch.setattr(module, "_STATE_DETAIL", (len(country), size))
        monkeypatch.setattr(module, "_SIZES", {u: len(t.encode()) for u, t in self.files.items()})
        self.grown = 0

    def _sizes(self) -> list[int]:
        urls = (module._PEOPLE, module._HOMES, module._NAMES)
        return [len(self.files[url].encode()) for url in urls]

    def _after_head(self) -> list[tuple[int, int]]:
        return [(5, size) for size in self._sizes()]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        content = self.files[str(request.url)].encode()
        start, end = map(int, request.headers["range"].removeprefix("bytes=").split("-"))
        return httpx.Response(
            206,
            content=content[start : end + 1],
            headers={"content-range": f"bytes {start}-{end}/{len(content) + self.grown}"},
        )


@pytest.fixture
def census(monkeypatch: pytest.MonkeyPatch) -> Census:
    return Census(monkeypatch)


@pytest.fixture
async def ask(settings, census):
    http = HttpGateway(settings, transport=httpx.MockTransport(census), resolve_dns=False)
    adapter = module.build_adapters(settings, http)[0]

    async def run(capability: str, **options: object) -> Any:
        return await call_adapter(adapter, capability, options)

    yield run
    await http.close()


async def test_county_with_people_and_homes(ask) -> None:
    result = await ask("areas.search", query="Allen County, OH")
    # The whole word wins, so Allenby is not in the answer.
    (row,) = result.data["areas"]
    assert (row["name"], row["state"], row["geo_id"]) == ("Allen County, Ohio", "OH", "39003")
    assert (row["people_5_and_over"], row["english_only"]) == (1000, 896)
    assert (row["limited_english"], row["limited_english_percent"]) == (52, 5.2)
    # Twelve margins of 3 add up as the root of the summed squares.
    assert row["limited_english_margin"] == 10
    assert [(g["language"], g["limited_english"]) for g in row["languages"]] == [
        ("Spanish", 50),
        ("Vietnamese", 2),
    ]
    assert (row["households"], row["limited_english_households"]) == (400, 20)
    assert row["period"] == "2020 to 2024"
    assert result.primitives[0].value == 52


async def test_rank_places_by_one_language(ask) -> None:
    result = await ask("areas.search", language="Vietnamese")
    assert [r["asked_language"]["limited_english"] for r in result.data["areas"]] == [40, 2, 0]
    share = await ask("areas.search", sort="limited_english_percent", min_limited_english=10)
    assert [row["geo_id"] for row in share.data["areas"]] == ["21005", "39003", "39005"]
    homes_first = await ask("areas.search", sort="limited_english_households")
    assert [row["geo_id"] for row in homes_first.data["areas"]] == ["39005", "21005", "39003"]
    with pytest.raises(ValidationError, match="no count by language"):
        await ask("areas.search", sort="limited_english_households", language="Spanish")
    accents = await ask("areas.search", query="Dona", state="KY")
    assert accents.data["areas"][0]["name"] == "Do\u00f1a County, Kentucky"


async def test_single_languages_by_state(ask) -> None:
    ranked = await ask("states.languages", language="Haitian Creole", limit=2)
    first = ranked.data["languages"][0]
    assert (first["state"], first["speakers"], first["limited_english"]) == ("OH", 40, 10)
    assert ranked.data["total"] == 52
    ohio = await ask("states.languages", state="Ohio", limit=2)
    assert [row["language"] for row in ohio.data["languages"]] == ["Haitian", "Spanish"]
    country = await ask("states.languages", limit=1)
    assert country.data["languages"][0]["place"] == "United States"
    with pytest.raises(InvalidOptions, match="not one language here"):
        await ask("states.languages", language="Klingon")


async def test_a_new_release_is_an_error_and_not_a_wrong_number(ask, census) -> None:
    census.grown = 7
    with pytest.raises(UpstreamError, match="replaced its 2024 language file"):
        await ask("areas.search", state="OH")


async def test_places_of_another_kind_are_an_error(ask, census) -> None:
    text = census.files[module._PEOPLE]
    census.files[module._PEOPLE] = text.replace("0500000US39003", "0600000US39003")
    with pytest.raises(UpstreamError, match="other places than expected"):
        await ask("areas.search", state="OH")


def test_a_language_finds_its_group() -> None:
    assert module._group("Haitian Creole") == "French, Haitian or Cajun"
    assert module._group("chinese") == module._group("Mandarin") == "Chinese"
    assert module._group("Spanish") == "Spanish"
    assert module._group("Klingon") is None
    assert len(module._DETAILED) == 42


@pytest.mark.parametrize(
    "options",
    [{"kind": "zip", "state": "OH"}, {"language": "Klingon"}, {"kind": "town"}, {"state": "Ohioh"}],
)
async def test_bad_options(ask, options: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        await ask("areas.search", **options)
