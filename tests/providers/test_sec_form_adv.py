"""Offline contract and parser tests for sec-form-adv (SEC IAPD Form ADV compilation)."""

from __future__ import annotations

import asyncio
import gzip

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.sec_form_adv import IAPD_FIRM_SUMMARY_BASE, SecFormAdvAdapter

SAMPLE_ADV_XML = """<?xml version="1.0" encoding="ISO-8859-1"?>
<IAPDFirmSECReport GenOn="2026-12-25">
  <Firms>
    <Firm>
      <Info SECRgnCD="NYRO" FirmCrdNb="165796" SECNb="801-78088"
            BusNm="BLACKSTONE STRATEGIC CAPITAL ADVISORS, L.L.C."
            LegalNm="BLACKSTONE STRATEGIC CAPITAL ADVISORS, L.L.C." UmbrRgstn="Y"/>
      <MainAddr Strt1="345 PARK AVENUE" City="NEW YORK" State="NY"
                Cntry="United States" PostlCd="10154" PhNb="212-583-5000"/>
      <Rgstn FirmType="Registered" St="APPROVED" Dt="2013-05-24"/>
      <Filing Dt="2026-03-30" FormVrsn="10/2021"/>
      <FormInfo>
        <Part1A>
          <Item1 Q1I="Y">
            <WebAddrs>
              <WebAddr>https://www.linkedin.com/company/blackstonegroup</WebAddr>
              <WebAddr>https://www.blackstone.com/</WebAddr>
            </WebAddrs>
          </Item1>
          <Item3A OrgFormNm="Limited Liability Company"/>
          <Item5A TtlEmp="53"/>
          <Item5F Q5F1="Y" Q5F2A="15566883089" Q5F2B="0" Q5F2C="15566883089" Q5F2F="21"/>
          <Item7B Q7B="Y"/>
        </Part1A>
      </FormInfo>
    </Firm>
    <Firm>
      <Info SECRgnCD="CHRO" FirmCrdNb="312360" SECNb="802-120553"
            BusNm="MK CAPITAL" LegalNm="MK CAPITAL COMPANY"/>
      <MainAddr Strt1="1799 WILLOW ROAD" City="NORTHFIELD" State="IL"
                Cntry="United States" PostlCd="60062" PhNb="312-909-9377"/>
      <Rgstn FirmType="ERA" St="ACTIVE" Dt="2021-02-16"/>
      <Filing Dt="2026-03-04" FormVrsn="10/2021"/>
      <FormInfo>
        <Part1A>
          <Item1 Q1I="Y">
            <WebAddrs>
              <WebAddr>https://www.mkcapital.com/</WebAddr>
            </WebAddrs>
          </Item1>
          <Item3A OrgFormNm="Limited Partnership"/>
          <Item5A/>
          <Item5F/>
          <Item7B Q7B="Y"/>
        </Part1A>
      </FormInfo>
    </Firm>
    <Firm>
      <Info SECRgnCD="NYRO" FirmCrdNb="105958" SECNb="801-11953"
            BusNm="VANGUARD GROUP INC" LegalNm="THE VANGUARD GROUP, INC."/>
      <MainAddr Strt1="100 VANGUARD BLVD" City="MALVERN" State="PA"
                Cntry="United States" PostlCd="19355"/>
      <Rgstn FirmType="Registered" St="APPROVED" Dt="1976-08-23"/>
      <Filing Dt="2026-12-18" FormVrsn="10/2021"/>
      <FormInfo>
        <Part1A>
          <Item3A OrgFormNm="Corporation"/>
          <Item5A TtlEmp="1702"/>
          <Item5F Q5F1="Y" Q5F2A="11092665107962" Q5F2B="0" Q5F2C="11092665107962" Q5F2F="228"/>
          <Item7B Q7B="N"/>
        </Part1A>
      </FormInfo>
    </Firm>
  </Firms>
</IAPDFirmSECReport>
"""


async def test_sec_form_adv_gzip_parse_date_lookback_and_filters(
    settings: Settings, json_transport
) -> None:
    gz_payload = gzip.compress(SAMPLE_ADV_XML.encode("iso-8859-1"))
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        # Simulate today's feed not yet posted (404), falling back to yesterday (200).
        if calls == 1:
            return httpx.Response(404)
        return httpx.Response(200, content=gz_payload)

    http = HttpGateway(settings, transport=json_transport(handler), resolve_dns=False)
    adapter = SecFormAdvAdapter(settings, http)
    try:
        res = await call_adapter(
            adapter, "advisers.search", {"company_name": "Blackstone", "limit": 5}
        )
        assert calls == 2
        assert res.data["generated_on"] == "2026-12-25"
        assert res.data["firms_indexed"] == 3
        assert res.data["total_matches"] == 1
        adv = res.data["advisers"][0]
        assert adv["crd_number"] == "165796"
        assert adv["sec_number"] == "801-78088"
        assert adv["firm_name"] == "BLACKSTONE STRATEGIC CAPITAL ADVISORS, L.L.C."
        assert adv["city"] == "NEW YORK"
        assert adv["state"] == "NY"
        assert adv["registration_status"] == "APPROVED"
        assert adv["sec_registered"] is True
        assert adv["firm_type"] == "Registered"
        assert adv["aum"] == 15_566_883_089
        assert adv["account_count"] == 21
        assert adv["employees"] == 53
        assert adv["advises_private_funds"] is True
        # Social links skipped in favor of primary company website.
        assert adv["website"] == "https://www.blackstone.com/"
        assert adv["source_url"] == f"{IAPD_FIRM_SUMMARY_BASE}165796"
        assert "@" not in str(adv)
        assert len(res.primitives) == 1
        assert res.primitives[0].kind == "organization"

        # Test CRD lookup & ERA filter (cached, no additional HTTP call).
        res_crd = await call_adapter(
            adapter, "advisers.search", {"crd_number": "312360", "firm_type": "ERA"}
        )
        assert calls == 2
        assert res_crd.data["total_matches"] == 1
        era = res_crd.data["advisers"][0]
        assert era["sec_registered"] is False
        assert era["aum"] is None

        # Test min_aum filter + state normalization.
        res_aum = await call_adapter(
            adapter,
            "advisers.search",
            {"state": "Pennsylvania", "min_aum": 1_000_000_000_000},
        )
        assert res_aum.data["total_matches"] == 1
        assert res_aum.data["advisers"][0]["crd_number"] == "105958"
    finally:
        await http.close()


def test_sec_form_adv_input_validation(settings: Settings) -> None:
    http = HttpGateway(settings, resolve_dns=False)
    adapter = SecFormAdvAdapter(settings, http)
    model = adapter.capability("advisers.search").input_model
    with pytest.raises(ValidationError):
        model.model_validate({})
    with pytest.raises(ValidationError):
        model.model_validate({"crd_number": "abc"})
    with pytest.raises(ValidationError):
        model.model_validate({"state": "ZZ"})


async def test_sec_form_adv_rejects_unreadable_responses(
    settings: Settings, json_transport
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={})

    http = HttpGateway(settings, transport=json_transport(handler), resolve_dns=False)
    adapter = SecFormAdvAdapter(settings, http)
    try:
        with pytest.raises(UpstreamError):
            await call_adapter(adapter, "advisers.search", {"company_name": "Blackstone"})
    finally:
        await http.close()


async def test_sec_form_adv_rejects_dtd_and_xxe_payloads(
    settings: Settings, json_transport
) -> None:
    xxe_xml = (
        b'<?xml version="1.0"?>'
        b'<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
        b'<IAPDFirmSECReport GenOn="2026-12-25"><Firms><Firm>'
        b'<Info FirmCrdNb="1" BusNm="&xxe;"/></Firm></Firms></IAPDFirmSECReport>'
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=gzip.compress(xxe_xml))

    http = HttpGateway(settings, transport=json_transport(handler), resolve_dns=False)
    adapter = SecFormAdvAdapter(settings, http)
    try:
        with pytest.raises(UpstreamError):
            await call_adapter(adapter, "advisers.search", {"company_name": "foo"})
    finally:
        await http.close()


async def test_sec_form_adv_singleflight_and_cancel_shield(settings: Settings) -> None:
    gz_payload = gzip.compress(SAMPLE_ADV_XML.encode("iso-8859-1"))
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return httpx.Response(200, content=gz_payload)

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    adapter = SecFormAdvAdapter(settings, http)
    try:
        first = asyncio.create_task(
            call_adapter(adapter, "advisers.search", {"company_name": "Blackstone"})
        )
        await started.wait()
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first

        # Release the shielded background fetch; second caller must reuse it without re-fetching.
        release.set()
        res_a, res_b = await asyncio.gather(
            call_adapter(adapter, "advisers.search", {"company_name": "Blackstone"}),
            call_adapter(adapter, "advisers.search", {"crd_number": "312360"}),
        )
        assert calls == 1
        assert res_a.data["total_matches"] == 1
        assert res_b.data["total_matches"] == 1
    finally:
        await http.close()
