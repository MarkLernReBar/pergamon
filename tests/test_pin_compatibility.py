"""Operations and options that callers saved at an earlier revision still work.

`pin_contract.json` holds the operations at revision 37bb2f2 of every provider that changed after
it, with the default, the allowed values and the highest number of each option. To take one of them
away is a breaking change, so this file fails first.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Iterator
from functools import cache
from pathlib import Path
from typing import Any

import httpx
import pytest

from pergamon.config import Settings
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.factory import build_adapters
from pergamon.registry import ProviderRegistry
from pergamon.sales_facts import fact_map, matching_facts

sys.path.insert(0, str(Path(__file__).parent / "providers"))
import test_osha_violations as osha  # noqa: E402
from old_calls import call  # noqa: E402

PIN: dict[str, dict[str, dict[str, Any]]] = json.loads(
    (Path(__file__).parent / "pin_contract.json").read_text()
)
# A default that had to change. The answer says which year it used.
NEW_DEFAULTS = {("sec-revenue-screens:companies.search", "year"): None}
MOVED = {
    "business-licenses:trade_licenses.search": "business-licenses:pest_control_licenses.search",
    "iapd:advisers.funds": "sec-form-adv:advisers.funds",
    "iapd:advisers.search": "sec-form-adv:advisers.search",
    "layoff-notices:notices.search": "warn-notices:layoffs.search",
    "layoff-notices:states.list": "warn-notices:states.list",
    "osha-enforcement:inspections.get": "osha-violations:inspections.get",
    "osha-enforcement:inspections.search": "osha-violations:inspections.search",
    "sec:companies.by_revenue": "sec-revenue-screens:companies.search",
}


@cache
def registry() -> ProviderRegistry:
    settings = Settings(_env_file=None)
    http = HttpGateway(settings, transport=httpx.MockTransport(lambda _: httpx.Response(500)))
    return ProviderRegistry(build_adapters(settings, http))


def parts(schema: dict[str, Any], names: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """A schema and every schema that it allows in its place or in its list."""
    yield schema
    inner = [*schema.get("anyOf", []), *schema.get("allOf", [])]
    if "$ref" in schema:
        inner.append(names[schema["$ref"].rpartition("/")[2]])
    if isinstance(schema.get("items"), dict):
        inner.append(schema["items"])
    for one in inner:
        yield from parts(one, names)


@pytest.mark.parametrize("operation", PIN)
def test_every_operation_and_option_of_the_pin_is_still_accepted(operation: str) -> None:
    provider, _, capability = operation.partition(":")
    schema = registry().get(provider).capability(capability).input_model.model_json_schema()
    options, names = schema.get("properties", {}), schema.get("$defs", {})
    needed = {name for name, old in PIN[operation].items() if old.get("required")}
    assert set(schema.get("required", [])) <= needed, "an old call leaves out a needed option"
    for name, old in PIN[operation].items():
        assert name in options, name
        held = list(parts(options[name], names))
        if name not in needed:
            default = NEW_DEFAULTS.get((operation, name), old.get("default"))
            assert options[name].get("default") == default, name
        values = {str(value) for one in held for value in one.get("enum", [])}
        values |= {str(one["const"]) for one in held if "const" in one}
        if values:
            assert set(old.get("values", [])) <= values, name
        most = [one["maximum"] for one in held if "maximum" in one]
        if most and "maximum" in old:
            assert max(most) >= old["maximum"], name


def test_the_contract_holds_the_operations_that_moved() -> None:
    assert set(MOVED) <= set(PIN) and len({one.partition(":")[0] for one in PIN}) >= 20


@pytest.mark.parametrize(("old", "new"), MOVED.items())
def test_a_moved_operation_names_what_replaced_it(old: str, new: str) -> None:
    provider, _, capability = old.partition(":")
    adapter = registry().get(provider)
    summary = adapter.capability(capability).summary
    assert summary.startswith(f"Old ID, kept for saved calls. Use {new} instead.")
    assert capability in adapter.primitive_capabilities()
    assert registry().search(old, limit=1)[0].id == provider


def ranked(question: str, limit: int = 25) -> list[str]:
    return [":".join(one) for one in registry().rank_capabilities(question, limit=limit)]


@pytest.mark.parametrize("old", MOVED)
def test_the_exact_old_id_is_found_first(old: str) -> None:
    assert ranked(old)[0] == old


@pytest.mark.parametrize(
    ("question", "old"),
    [
        ("OSHA inspections and fines of a roofing company", "osha-enforcement:inspections.search"),
        ("layoff and plant closing notices in Texas", "layoff-notices:notices.search"),
        ("investment advisers with over 1 billion in assets", "iapd:advisers.search"),
        ("private funds of one investment adviser", "iapd:advisers.funds"),
        ("public companies by annual revenue", "sec:companies.by_revenue"),
        ("licensed pest control companies", "business-licenses:trade_licenses.search"),
        ("licensed asbestos companies", "business-licenses:trade_licenses.search"),
    ],
)
def test_a_moved_operation_never_comes_before_its_replacement(question: str, old: str) -> None:
    found = ranked(question)
    assert not set(found[:1]) & set(MOVED)
    assert MOVED[old] in found or old.startswith("business-licenses:")
    assert old not in found or found.index(MOVED[old]) < found.index(old)


def test_moved_operations_share_the_reader_and_leave_other_providers_alone() -> None:
    held = {one.provider_id: one for one in registry().all()}
    assert len(held) == len(registry().all())
    assert {"filings.search", "companies.by_revenue"} <= {
        one.id for one in held["sec"].describe().capabilities
    }
    for provider in ("osha-enforcement", "layoff-notices"):
        about = held[provider].describe()
        assert about.name.endswith("(old ID)") and about.description.startswith("Old ID")


OSHA_SEARCH = "osha-enforcement:inspections.search"
THIN = "looks incomplete for 2017, 2024, 2025"


def osha_publisher(older: Callable[[], httpx.Response]) -> Callable[..., httpx.Response]:
    """The daily files, which hold too few rows of three years, and the API of the older years."""
    blobs = osha.files()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "data.dol.gov":
            return osha.ranged(request, blobs)
        return older() if "/inspection/" in request.url.path else httpx.Response(204)

    return handler


def old_visit() -> httpx.Response:
    row = {name.lower(): value for name, value in osha.VISITS[0][0].items()}
    return httpx.Response(200, json={"data": [row | {"open_date": "2014-05-01"}]})


@pytest.mark.parametrize("key", [None, osha.KEY])
async def test_the_old_osha_search_keeps_the_warning_about_the_files(
    settings: Settings, key: str | None
) -> None:
    keyed = settings.model_copy(update={"dol_api_key": key})
    found = await call(keyed, osha_publisher(old_visit), OSHA_SEARCH, state="OH")
    note = found.data["note"]
    assert note.count(THIN) == 1
    assert ("900000009" in [r["inspection_number"] for r in found.data["inspections"]]) is bool(key)
    # Each source keeps its own limits, and what both say is said once.
    assert ("lacked about a quarter" in note) is bool(key)
    assert note.count("fines_usd is what is due now") == 1 and "chunk" not in note
    assert found.partial is (key is None)  # Without it the years before 2016 were not read.


async def test_the_old_osha_search_calls_no_unread_years_empty(settings: Settings) -> None:
    """Without the key the years before 2016 were not read, so no row is no clean record."""
    nobody = {"company": "Nobody Example", "state": "OH"}
    found = await call(settings, osha_publisher(old_visit), OSHA_SEARCH, **nobody)
    assert found.data["inspections"] == [] and found.partial
    assert found.provenance.failed_reads and "PERGAMON_DOL_API_KEY" in found.data["note"]
    assert not found.provenance.retry_helps
    recent = {**nobody, "opened_from": "2016-01-01"}
    assert not (await call(settings, osha_publisher(old_visit), OSHA_SEARCH, **recent)).partial


async def test_the_old_osha_search_is_partial_when_the_older_years_fail(settings: Settings) -> None:
    down = True

    def older() -> httpx.Response:
        return httpx.Response(400 if down else 200, json={"data": []})

    keyed = settings.model_copy(update={"dol_api_key": osha.KEY})
    found = await call(keyed, osha_publisher(older), OSHA_SEARCH, state="OH")
    assert found.data["count"] == 4 and found.data["more_may_follow"] is True
    assert "The years before 2016 could not be read." in found.data["note"]
    assert THIN in found.data["note"]
    assert found.partial is True
    # A second page can still ask for them.
    assert found.page and found.page.next_cursor == "4"
    # With no row to show there is only the error, never an empty answer.
    with pytest.raises(UpstreamError):
        await call(keyed, osha_publisher(older), OSHA_SEARCH, state="OH", offset=4)
    down = False
    found = await call(keyed, osha_publisher(older), OSHA_SEARCH, state="OH")
    assert found.partial is False and found.data["more_may_follow"] is False


def test_every_fact_of_the_pin_keeps_its_id() -> None:
    """A caller keeps the IDs of `matching_facts` and `pergamon://facts` in its own tables."""
    pin = json.loads((Path(__file__).parent / "pin_facts.json").read_text())
    known = fact_map()
    ids = [fact.id for fact in known.facts]
    assert set(pin["facts"]) <= set(ids)
    assert set(pin["not_covered"]) <= {gap.id for gap in known.not_covered} | set(ids)
    former = [name for fact in known.facts for name in fact.former_ids]
    assert len({*ids, *former}) == len(ids) + len(former), "one name for two facts"


def test_a_licensing_question_still_names_the_fact_of_the_pin() -> None:
    found = matching_facts("Show licensed pest control companies in Florida with active licenses")
    assert [fact.id for fact in found] == ["trade_licenses", "trade_lists", "licenses"]
    assert found[0].routes[0] == "business-licenses:pest_control_licenses.search"
    assert found[0].former_ids == ("pest_control_licences",)
