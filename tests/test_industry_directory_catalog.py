from __future__ import annotations

import importlib.util
import json
import re
from collections import Counter
from importlib import resources
from pathlib import Path
from types import ModuleType
from typing import get_args
from urllib.parse import urlsplit

import pytest

from pergamon.providers.industry_directory_entries import CatalogEntry, Elsewhere, directories

SCRIPT = Path(__file__).parents[1] / "scripts/build_industry_directory_catalog.py"
DATA = resources.files("pergamon.data")
SOURCE = DATA.joinpath("industry_directory_catalog.json").read_bytes()
ROWS = json.loads(SOURCE)


def _script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("build_industry_directory_catalog", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _row(**changes: object) -> dict[str, object]:
    return {
        "name": "Example Roofers member list",
        "publisher": "Example Roofers Association",
        "url": "https://roofers.example.com/members",
        "country": "US",
        "regions": [],
        "industry": "home services",
        "subindustry": "roofers",
        "kind": "association",
        "evidence": "search_result",
        "value": 3,
        **changes,
    }


def _write(folder: Path, name: str, *rows: dict[str, object]) -> None:
    text = "".join(json.dumps(row) + "\n" for row in rows)
    (folder / name).write_text(text, encoding="utf-8")


def test_every_line_fits_the_model() -> None:
    entries = [CatalogEntry.model_validate(row) for row in ROWS]

    # Lists leave this file when an entry reads them or their page is gone.
    assert len(entries) > 900
    assert len(SOURCE) < 1_200_000
    statuses = get_args(CatalogEntry.model_fields["status"].annotation)
    assert {entry.status for entry in entries} <= set(statuses)
    for entry in entries:
        address = urlsplit(entry.url)
        assert address.scheme in ("http", "https") and "." in address.netloc, entry.url


def test_no_list_is_there_twice() -> None:
    def address(url: str) -> str:
        bare = re.sub(r"^https?://(www\.)?", "", url.casefold())
        return bare.split("#")[0].rstrip("/")

    addresses = Counter(address(row["url"]) for row in ROWS)
    names = Counter((row["name"].casefold(), row["publisher"].casefold()) for row in ROWS)

    assert [url for url, times in addresses.items() if times > 1] == []
    assert [name for name, times in names.items() if times > 1] == []


def test_every_group_is_there_and_no_other() -> None:
    groups = Counter(row["group"] for row in ROWS)

    assert set(groups) == set(_script().GROUPS.values())
    assert min(groups.values()) > 80


def test_every_list_that_needs_a_browser_says_why() -> None:
    assert [row["url"] for row in ROWS if row["status"] == "script_only" and "why" not in row] == []


def test_no_line_is_a_list_that_an_entry_reads() -> None:
    address = _script().address
    read = {
        address(url) for entry in directories().values() for url in (entry.base, entry.homepage)
    }

    assert [row["url"] for row in ROWS if address(row["url"]) in read] == []


def test_lists_elsewhere_are_named_once() -> None:
    held = json.loads(
        DATA.joinpath("industry_directories", "elsewhere.json").read_text(encoding="utf-8")
    )
    entries = [Elsewhere.model_validate(row) for row in held]
    calls = Counter(
        (e.provider, e.capability, json.dumps(e.options, sort_keys=True)) for e in entries
    )

    assert [call for call, times in calls.items() if times > 1] == []
    for entry in entries:
        filled = {f"{{{slot}}}" for slot in entry.must_have}
        assert filled <= {str(value) for value in entry.options.values()}, entry.id


def test_later_research_is_taken_in(tmp_path: Path) -> None:
    script = _script()
    _write(tmp_path, "home_services.jsonl", _row())
    before, _, _ = script.build(tmp_path)
    _write(
        tmp_path,
        "later.jsonl",
        _row(url="http://www.roofers.example.com/members/", evidence="page_read"),
        _row(
            name="Example Plumbers member list",
            publisher="Example Plumbers Association",
            url="https://plumbers.example.com/members",
            subindustry="plumbers",
            words=["plumbers"],
        ),
        _row(name="A recalled list", url="https://recalled.example.com", evidence="memory"),
    )
    after, left, asks = script.build(tmp_path)

    assert [row["name"] for row in before] == ["Example Roofers member list"]
    assert [row["name"] for row in after] == [
        "Example Plumbers member list",
        "Example Roofers member list",
    ]
    assert after[1]["seen"] == "opened"
    assert after[1]["words"] and after[1]["group"] == "home services"
    assert left["merged with the same list"] == 1
    assert left["written from memory or already in Pergamon"] == 1
    assert asks == []
    assert script.build(tmp_path)[0] == after


@pytest.mark.parametrize("part", ["drop", "drop_where"])
def test_hand_corrections_leave_a_list_out(tmp_path: Path, part: str) -> None:
    key = "https://roofers.example.com/members" if part == "drop" else "Example Roofers"
    _write(tmp_path, "home_services.jsonl", _row())
    notes = {part: {key: "a list of people, not of companies"}}
    (tmp_path / "corrections.json").write_text(json.dumps(notes), encoding="utf-8")

    entries, left, _ = _script().build(tmp_path)

    assert entries == []
    assert left["a list of people, not of companies"] == 1


def test_hand_corrections_change_and_merge_lists(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "home_services.jsonl",
        _row(),
        _row(name="Roofers of Example", url="https://roofers.example.com/find"),
    )
    notes = {
        "fix": {"https://roofers.example.com/members": {"status": "login"}},
        "same_list": {"https://roofers.example.com/find": "https://roofers.example.com/members"},
    }
    (tmp_path / "corrections.json").write_text(json.dumps(notes), encoding="utf-8")

    entries, left, _ = _script().build(tmp_path)

    assert [(row["url"], row["status"]) for row in entries] == [
        ("https://roofers.example.com/members", "login")
    ]
    assert left["merged with the same list"] == 1
