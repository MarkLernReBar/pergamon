"""Hospitals of clinicians, with made-up people and hospitals in a small copy of the CMS service."""

from __future__ import annotations

import re
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import InvalidOptions, UpstreamError, UpstreamRejected
from pergamon.http import HttpGateway
from pergamon.providers import cms_hospital_affiliations as module
from pergamon.providers.cms_hospital_affiliations import (
    AFFILIATIONS_DATASET,
    HOSPITALS_DATASET,
    AffiliationSearchInput,
    build_adapters,
)


def hospital(ccn: str, name: str, state: str = "OH") -> dict[str, str]:
    return {
        "facility_id": ccn,
        "facility_name": name,
        "address": "1 EXAMPLE AVE",
        "citytown": "SAMPLETON",
        "state": state,
        "zip_code": "00000",
        "telephone_number": "(555) 010-0100",
        "hospital_type": "Acute Care Hospitals",
    }


def work(
    npi: str, last: str, first: str, ccn: str, kind: str = "Hospital", parent: str = ""
) -> dict[str, str]:
    return {
        "npi": npi,
        "ind_pac_id": f"9{npi[1:]}",
        "provider_last_name": last,
        "provider_first_name": first,
        "provider_middle_name": "",
        "suff": "",
        "facility_type": kind,
        "facility_affiliations_certification_number": ccn,
        "facility_type_certification_number": parent,
    }


ANN, BEN, CAL = "1000000001", "1000000002", "1000000003"
HOSPITALS = [
    hospital("360901", "ST ELMO'S HOSPITAL"),
    hospital("360902", "ELMORE COUNTY HOSPITAL"),
    hospital("360903", "SAMPLE & MADEUP MEDICAL CENTER"),
    hospital("100901", "SAINT ELMOS HOSPITAL OF THE COAST", "FL"),
]
WORK = [
    work(ANN, "O'SAMPLE", "ANN", "360901"),
    work(ANN, "O'SAMPLE", "ANN", "100901"),
    work(ANN, "O'SAMPLE", "ANN", "36T903", "Inpatient rehabilitation facility", "360903"),
    work(ANN, "O'SAMPLE", "ANN", "365999", "Nursing home"),
    work(BEN, "MADEUP", "BEN", "360901"),
    work(CAL, "MADEUPSON", "CAL", "360903"),
]


class Cms:
    """Answers the conditions, the order and the pages of the CMS table service."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, dict[str, str]]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        dataset = request.url.path.split("/")[-2]
        self.asked.append((dataset, params))
        rows = {HOSPITALS_DATASET: HOSPITALS, AFFILIATIONS_DATASET: WORK}[dataset]
        index = 0
        while column := params.get(f"conditions[{index}][property]"):
            operator = params[f"conditions[{index}][operator]"]
            start = f"conditions[{index}][value]"
            values = [value for key, value in params.items() if key.startswith(start)]
            if operator == "like":
                parts = (re.escape(part) for part in values[0].split("%"))
                pattern = re.compile(".*".join(parts))
                rows = [row for row in rows if pattern.fullmatch(row[column])]
            else:
                assert operator in ("=", "in")
                rows = [row for row in rows if row[column] in values]
            index += 1
        order = [params[key] for key in params if re.fullmatch(r"sorts\[\d\]\[property\]", key)]
        assert order, "pages need an order"
        rows = sorted(rows, key=lambda row: [row[column] for column in order])
        offset = int(params["offset"])
        page = rows[offset : offset + int(params["limit"])]
        return httpx.Response(200, json={"results": page, "count": len(rows)})


async def ask(handler: Any, **options: Any) -> Any:
    settings = Settings(_env_file=None, min_host_interval_seconds=0)
    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    (adapter,) = build_adapters(settings, http)
    try:
        return await call_adapter(adapter, "affiliations.search", options)
    finally:
        await http.close()


def pairs(result: Any) -> list[tuple[str, str]]:
    return [(row["npi"], row["facility_ccn"]) for row in result.data["affiliations"]]


async def test_a_clinician_has_a_row_for_each_facility() -> None:
    result = await ask(Cms(), npi=ANN)
    assert [ccn for _, ccn in pairs(result)] == ["100901", "360901", "365999", "36T903"]
    assert result.data["total"] == 4
    first, _, home, unit = result.data["affiliations"]
    assert first["hospital_state"] == "FL" and first["hospital_phone"] == "555-010-0100"
    assert "hospital_name" not in home, "the hospital file does not hold nursing homes"
    assert unit["hospital_name"] == "SAMPLE & MADEUP MEDICAL CENTER"
    assert unit["parent_facility_ccn"] == unit["hospital_ccn"] == "360903"
    people = [item for item in result.primitives if item.kind == "person"]
    assert len({item.id for item in people}) == 4
    assert people[0].affiliations == ["SAINT ELMOS HOSPITAL OF THE COAST"]
    assert "does not prove privileges" in result.data["note"]


async def test_a_state_never_drops_out_of_a_search_by_person() -> None:
    result = await ask(Cms(), npi=ANN, state="Florida")
    assert pairs(result) == [(ANN, "100901")]
    assert "name and state are unknown: 1." in result.data["note"]
    result = await ask(Cms(), npi=ANN, state="TX")
    assert result.data["total"] == 0
    assert result.data["note"].startswith("No row fits. That does not show")
    assert pairs(await ask(Cms(), last_name="Madeup", state="TX")) == []


async def test_the_hospitals_of_a_whole_group() -> None:
    result = await ask(Cms(), npis=[ANN, BEN, CAL, "1000000009"], limit=2)
    assert result.data["total"] == 6 and result.page.next_cursor == "2"
    assert result.data["npis_without_a_row"] == ["1000000009"]
    counts = {
        row["facility_ccn"]: row["clinicians_in_this_search"]
        for row in result.data["matched_hospitals"]
    }
    assert counts == {"360901": 2, "360903": 2, "100901": 1}


async def test_marks_and_short_forms_in_names() -> None:
    result = await ask(Cms(), hospital_name="Saint Elmo's Hospital", state="Ohio")
    assert pairs(result) == [(BEN, "360901"), (ANN, "360901")]
    assert [row["name_match"] for row in result.data["matched_hospitals"]] == ["same"]
    result = await ask(Cms(), hospital_name="Sample and Madeup Hospital")
    assert result.data["matched_hospitals"][0]["name_match"] == "general_words_differ"
    assert result.data["note"].startswith("No hospital holds every word")
    assert len(pairs(await ask(Cms(), last_name="O Sample"))) == 4
    result = await ask(Cms(), last_name="madeup")
    assert pairs(result) == [(BEN, "360901"), (CAL, "360903")], "the exact name comes first"


async def test_every_hospital_of_a_state_is_searched(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "_IDS_PER_REQUEST", 1)
    monkeypatch.setattr(module, "_PAGE_ROWS", 2)
    seen: list[tuple[str, str]] = []
    offset, cursor = 0, "0"
    while cursor is not None:
        result = await ask(Cms(), state="OH", limit=1, offset=offset)
        seen += pairs(result)
        assert result.data["matched_hospital_count"] == 3
        cursor = result.page.next_cursor
        offset = int(cursor or 0)
        assert result.data["total"] == (3 if cursor is None else None)
    assert seen == [(BEN, "360901"), (ANN, "360901"), (CAL, "360903")]


async def test_a_place_that_is_no_hospital_needs_its_number() -> None:
    with pytest.raises(InvalidOptions, match="facility_ccn"):
        await ask(Cms(), state="OH", facility_type="Nursing home")
    result = await ask(Cms(), facility_ccn="365999", state="TX")
    assert pairs(result) == [(ANN, "365999")]
    assert "hospital_name and state were unused" in result.data["note"]


async def test_an_unknown_hospital_is_named_as_such() -> None:
    cms = Cms()
    result = await ask(cms, hospital_name="Nowhere Hospital")
    assert result.data["total"] == 0 and result.data["matched_hospitals"] == []
    assert "holds no hospital with this name or state" in result.data["note"]
    assert {dataset for dataset, _ in cms.asked} == {HOSPITALS_DATASET}, (
        "without a hospital the whole file would answer"
    )


@pytest.mark.parametrize(
    "payload",
    [{"other": True}, {"results": []}, {"results": [{"npi": ANN}], "count": 1}, []],
)
async def test_a_foreign_reply_is_an_error(payload: Any) -> None:
    with pytest.raises(UpstreamError):
        await ask(lambda _: httpx.Response(200, json=payload), npi=ANN)


async def test_a_refusal_is_no_empty_list() -> None:
    with pytest.raises(UpstreamRejected):
        await ask(lambda _: httpx.Response(403, text="Access Denied"), npi=ANN)


@pytest.mark.parametrize(
    "options", [{}, {"first_name": "Ann"}, {"npi": "123"}, {"state": "XX"}, {"last_name": "--"}]
)
def test_input_validation(options: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        AffiliationSearchInput(**options)
    parsed = AffiliationSearchInput(state="Ohio", facility_ccn="36t180")
    assert (parsed.state, parsed.facility_ccn) == ("OH", "36T180")


async def test_pin_a_hospital_row_keeps_its_old_id() -> None:
    result = await ask(Cms(), npi=ANN)
    held = [item.id for item in result.primitives if item.kind == "person"]
    assert sum(one.endswith(f":clinician:{ANN}:360901") for one in held) == 1
    # The same number can stand for two kinds of place, so the others say which.
    assert sum(one.count(":") > 3 for one in held) == 2
