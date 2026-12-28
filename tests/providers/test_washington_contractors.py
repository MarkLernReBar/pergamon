from __future__ import annotations

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.licenses_sources import (
    BusinessLicensesAdapter,
    WashingtonContractorsOptions,
)

OLD = {
    "contractorlicensenumber": "JELECJE881BS",
    "businessname": "A & J Electric",
    "ubi": "602416287",
    "contractorlicensetypecode": "EC",
    "contractorlicensetypecodedesc": "ELECTRICAL CONTRACTOR",
    "contractorlicensestatus": "RE-LICENSED",
    "statuscode": "R",
    "licenseeffectivedate": "2012-01-10T00:00:00.000",
    "licenseexpirationdate": "2020-01-11T00:00:00.000",
    "specialtycode1": "02",
    "specialtycode1desc": "RESIDENTIAL",
    "businesstypecodedesc": "Limited Liability Company",
}
NEW = {
    **OLD,
    "contractorlicensenumber": "JELECJE825QH",
    "businessname": "A & J ELECTRIC",
    "contractorlicensestatus": "ACTIVE",
    "statuscode": "A",
    "licenseexpirationdate": "2028-11-10T00:00:00.000",
}
PERSONAL = ("primaryprincipalname", "phonenumber", "address1", "address2", "city", "state", "zip")


def _gateway(settings, handler) -> HttpGateway:
    return HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)


async def test_name_search_keeps_old_and_new_license_distinct(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "data.wa.gov"
        assert request.url.path == "/resource/m8qx-ubtq.json"
        params = request.url.params
        if params["$where"].startswith("ubi in"):
            assert params["$where"] == "ubi in ('602416287')"
        else:
            assert "like '%AJ%'" in params["$where"]
            assert params["$where"].endswith("and contractorlicensetypecode = 'EC'")
        selected = params["$select"].split(",")
        assert all(column not in selected for column in PERSONAL)
        assert "ubi" in selected
        return httpx.Response(200, json=[NEW, OLD])

    http = _gateway(settings, handler)
    result = await call_adapter(
        BusinessLicensesAdapter(http),
        "contractors.washington",
        {"query": "A & J Electric", "license_type": "ec", "limit": 2},
    )
    await http.close()

    assert result.data["count"] == 2
    assert result.data["license_type"] == "EC"
    assert "not an official verification" in result.data["limitations"]
    assert result.data["source"]["authoritative_lookup"] == "https://secure.lni.wa.gov/verify/"
    new, old = result.data["licenses"]
    assert (new["license_number"], new["status"], new["status_code"]) == (
        "JELECJE825QH",
        "ACTIVE",
        "A",
    )
    assert (old["license_number"], old["status"], old["status_code"]) == (
        "JELECJE881BS",
        "RE-LICENSED",
        "R",
    )
    assert old["effective_date"] == "2012-01-10"
    assert old["expiration_date"] == "2020-01-11"
    assert "suspend_date" not in old
    ids = {primitive.id for primitive in result.primitives}
    assert ids == {
        "business-licenses:washington-contractor:JELECJE825QH",
        "business-licenses:washington-contractor:JELECJE881BS",
    }
    primitive = result.primitives[1]
    assert primitive.identifiers == {
        "contractor_license_number": "JELECJE881BS",
        "ubi": "602416287",
    }
    assert primitive.industry == "ELECTRICAL CONTRACTOR"
    assert primitive.attributes["status"] == "RE-LICENSED"
    assert primitive.attributes["specialty"] == "RESIDENTIAL"
    assert primitive.attributes["expiration_date"] == "2020-01-11"
    assert primitive.url
    detail = httpx.URL(primitive.url)
    assert detail.host == "data.wa.gov" and detail.path == "/resource/m8qx-ubtq.json"
    assert detail.params["contractorlicensenumber"] == "JELECJE881BS"
    assert "licenseexpirationdate" in detail.params["$select"].split(",")
    assert not set(PERSONAL) & set(detail.params["$select"].split(","))
    assert not set(PERSONAL) & set(primitive.attributes)
    assert result.page is not None and result.page.next_cursor is None
    assert new["others_of_this_business"][0]["license_number"] == "JELECJE881BS"
    assert result.license is not None and "PDDL" in result.license
    assert result.attribution == "Washington State Department of Labor & Industries (data.wa.gov)"


async def test_exact_number_lookup_and_final_page(settings) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.params["$where"])
        return httpx.Response(200, json=[OLD])

    http = _gateway(settings, handler)
    result = await call_adapter(
        BusinessLicensesAdapter(http),
        "contractors.washington",
        {"license_number": "jelecje881bs"},
    )
    await http.close()

    assert seen[0] == "upper(contractorlicensenumber) = upper('jelecje881bs')"
    assert result.data["count"] == 1
    assert result.page is not None and result.page.next_cursor is None


async def test_paging_advances_offset(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        rows = [NEW | {"contractorlicensenumber": f"SAMPLE00{n}"} for n in range(5)]
        return httpx.Response(200, json=rows)

    http = _gateway(settings, handler)
    result = await call_adapter(
        BusinessLicensesAdapter(http),
        "contractors.washington",
        {"query": "Electric", "limit": 2, "offset": 2},
    )
    await http.close()
    assert result.page is not None and result.page.next_cursor == "4"


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"query": "Electric", "license_number": "JELECJE881BS"},
        {"license_number": "JELEC'; drop"},
        {"license_number": "SHORT"},
        {"query": "%_"},
        {"query": "Electric", "license_type": "ELEC"},
        {"query": "Electric", "license_type": "E1"},
        {"query": "Electric", "limit": 201},
        {"query": "Electric", "site": "washington"},
    ],
)
def test_invalid_options_are_rejected(options) -> None:
    with pytest.raises(ValidationError):
        WashingtonContractorsOptions.model_validate(options)


async def test_row_without_license_number_is_an_error(settings) -> None:
    http = _gateway(settings, lambda request: httpx.Response(200, json=[{"businessname": "X"}]))
    with pytest.raises(UpstreamError):
        await call_adapter(BusinessLicensesAdapter(http), "contractors.washington", {"query": "X"})
    await http.close()


async def test_upstream_error_is_raised(settings) -> None:
    http = _gateway(settings, lambda request: httpx.Response(500, json={"message": "boom"}))
    with pytest.raises(UpstreamError):
        await call_adapter(BusinessLicensesAdapter(http), "contractors.washington", {"query": "X"})
    await http.close()


async def test_business_name_keeps_its_apostrophe(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["$where"].endswith("like '%OBRIEN%')")
        return httpx.Response(200, json=[])

    http = _gateway(settings, handler)
    try:
        result = await call_adapter(
            BusinessLicensesAdapter(http), "contractors.washington", {"query": "O'Brien"}
        )
        assert result.data["count"] == 0 and result.primitives == []
    finally:
        await http.close()


async def test_an_expired_license_does_not_hide_the_active_one(settings) -> None:
    """The same business is filed with and without a comma, and with a short form."""
    expired = OLD | {
        "contractorlicensenumber": "SAMPLE*111AA",
        "businessname": "SAMPLE CONSTRUCTION INC",
        "contractorlicensestatus": "EXPIRED",
        "ubi": "600000001",
    }
    active = expired | {
        "contractorlicensenumber": "SAMPLE*222BB",
        "businessname": "SAMPLE CONSTR, CO.",
        "contractorlicensestatus": "ACTIVE",
        "licenseexpirationdate": "2099-01-11T00:00:00.000",
    }
    other = active | {
        "contractorlicensenumber": "SAMPLE*333CC",
        "businessname": "SAMPLETON CONSTRUCTION",
        "ubi": "600000002",
    }
    wrong = other | {"contractorlicensenumber": "X", "businessname": "SAMPLE ROOFING"}

    def handler(request: httpx.Request) -> httpx.Response:
        where = request.url.params["$where"]
        rows = [expired, active, other, wrong]
        if where.startswith("ubi in"):
            return httpx.Response(200, json=[row for row in rows if str(row["ubi"]) in where])
        assert "like '%CONSTR%'" in where or "like '%CONST%'" in where
        return httpx.Response(200, json=rows)

    http = _gateway(settings, handler)
    try:
        result = await call_adapter(
            BusinessLicensesAdapter(http),
            "contractors.washington",
            {"query": "Sample Construction, Inc."},
        )
    finally:
        await http.close()
    assert [(row["license_number"], row["name_match"]) for row in result.data["licenses"]] == [
        ("SAMPLE*222BB", "same_but_ending_or_short_form"),
        ("SAMPLE*111AA", "same"),
        ("SAMPLE*333CC", "holds_the_words"),
    ]
    first = result.data["licenses"][0]
    assert first["other_registrations"] == 1
    assert first["others_of_this_business"][0]["status"] == "EXPIRED"
    assert result.data["note"].startswith("2 licenses have this name but for its ending, 1 of")
    # A shortened record keeps how near the name is and the number of the license.
    assert result.primitives[0].attributes["name_match"] == "same_but_ending_or_short_form"
    assert result.primitives[0].attributes["license_number"] == "SAMPLE*222BB"


async def test_x7_a_license_past_its_last_day_is_not_counted_as_active(settings) -> None:
    """L&I can still say ACTIVE for a license whose last day is over."""
    late = OLD | {"contractorlicensestatus": "ACTIVE", "statuscode": "A"}
    http = _gateway(settings, lambda _: httpx.Response(200, json=[late, NEW]))
    try:
        result = await call_adapter(
            BusinessLicensesAdapter(http), "contractors.washington", {"query": "A & J Electric"}
        )
    finally:
        await http.close()
    numbers = [row["license_number"] for row in result.data["licenses"]]
    assert numbers[0] == NEW["contractorlicensenumber"] and len(numbers) == 2
    assert "1 of them active and not past expiration_date" in result.data["note"]


async def test_a_license_past_its_last_day_stands_after_a_valid_one(settings) -> None:
    """The state can still call it active. Its name fits the question better all the same."""
    ended = NEW | {"licenseexpirationdate": "2024-11-10T00:00:00.000"}
    valid = NEW | {"contractorlicensenumber": "JELECLL111AA", "businessname": "A & J Electric LLC"}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[ended, valid])

    http = _gateway(settings, handler)
    result = await call_adapter(
        BusinessLicensesAdapter(http), "contractors.washington", {"query": "A & J Electric"}
    )
    await http.close()
    licenses = result.data["licenses"]
    assert [row["license_number"] for row in licenses] == ["JELECLL111AA", "JELECJE825QH"]
    assert licenses[0]["name_match"] != licenses[1]["name_match"]
