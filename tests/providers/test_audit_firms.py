from __future__ import annotations

import csv
import io
import json
import zipfile
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.audit_firms import build_adapters

AUDITS, CLIENTS, CHANGES, FIRMS = (
    "audits.search",
    "clients.search",
    "changes.search",
    "firms.rank",
)
COMPANY = "Issuer, other than Employee Benefit Plan or Investment Company"
FUND, PLAN = "Investment Company", "Employee Benefit Plan"
HEAD = [
    "Form Filing ID",
    "Latest Form AP Filing",
    "Firm ID",
    "Firm Name",
    "Firm Other Name",
    "Firm Country",
    "Amendment Previous Filing",
    "Amendment Firm Identification",
    "Amendment Audit Report",
    "Amendment Other Firms",
    "Amendment Divided Responsibility",
    "Amendment Participants > 5%",
    "Amendment Participants < 5%",
    "Amendment Audit Divided",
    "Amendment Certified Firm",
    "Amendment Certified Firm Info",
    "Audit Report Type",
    "Issuer ID",
    "Issuer Name",
    "Issuer CIK",
    "Issuer Ticker \n(Not Available)",
    "Issuer CIK None",
    "Audit Fund Series",
    "Audit Report Date",
    "Fiscal Period End Date",
    "Engagement Partner Last Name",
    "Engagement Partner First Name",
    "Engagement Partner Middle Name",
    "Engagement Partner Suffix",
    "Engagement Partner ID",
    "Engagement Partner Other Ids",
    "Firm Issuing Country",
    "Firm Issuing City",
    "Firm Issuing State",
    "Is Multiple Audit Period",
    "Audit Period Information",
    "Dual Dated",
    "Audit Dual Date",
    "Secondary Engagement Partner Last Name",
    "Secondary Engagement Partner First Name",
    "Secondary Engagement Partner Middle Name",
    "Secondary Engagement Partner Suffix",
    "Secondary Engagement Partner ID",
    "Secondary Engagement Partner Other Ids",
    "Is Audit Not Divided",
    "Is Audit Divided",
    "Use Range",
    "Audit Not Divided Percent Information",
    "Number of Participants",
    "Participant Percentage",
    "Participant Range",
    "Audit Divided Information",
    "Signed Last Name",
    "Signed First Name",
    "Signed Date",
    "Signed Business Title",
    "Signed Capacity",
    "Signed Phone Number",
    "Signed Email Address",
    "Original Firm Form ID",
    "Amends Firm Form ID",
    "Filing Date",
]
# Firm ID to name, country, office city and office state.
OFFICES = {
    "42": ("Ernst & Young LLP", "United States", "Dallas", "Texas"),
    "1263": ("EY Toronto LLP", "Canada", "Toronto", ""),
    "900": ("Maple Audit LLP", "United States", "St. Louis", "Missouri"),
    "901": ("Harbor CPAs, P.C.", "United States", "NEW YORK", "New York"),
    "902": ("Old Mill Group LLP", "United States", "Austin", "Texas"),
}
NUMBERS = iter(range(1, 10_000))


def us(day: str) -> str:
    year, month, date = day.split("-")
    return f"{int(month)}/{int(date)}/{year}"


def form(
    name: str, cik: str, firm: str, period: str, report: str, partner: str = "1 Ash", **more: Any
) -> dict[str, str]:
    """One published row. The partner is a number and a last name."""
    title, country, city, state = OFFICES[firm]
    number, last = partner.split()
    row = dict.fromkeys(HEAD, "") | {
        "Form Filing ID": str(next(NUMBERS)),
        "Latest Form AP Filing": "1",
        "Firm ID": firm,
        "Firm Name": title,
        "Firm Country": country,
        "Audit Report Type": COMPANY,
        "Issuer ID": f"7{cik}",
        "Issuer Name": name,
        "Issuer CIK": cik,
        "Audit Report Date": f"{us(report)} 12:00:00 AM",
        "Fiscal Period End Date": f"{us(period)} 12:00:00 AM",
        "Engagement Partner Last Name": last,
        "Engagement Partner First Name": "Robin",
        "Engagement Partner Middle Name": "Lee",
        "Engagement Partner ID": f"{int(firm):05d}{int(number):05d}",
        "Firm Issuing Country": country,
        "Firm Issuing City": city,
        "Firm Issuing State": state,
        "Signed Last Name": "Signer",
        "Signed First Name": "Sam",
        "Signed Date": f"{us(report)} 12:00:00 AM",
        "Signed Business Title": "Partner",
        "Signed Capacity": "Partner",
        "Signed Phone Number": "214-555-0100",
        "Signed Email Address": "sam@example.org",
        "Filing Date": f"{us(more.pop('filed', report))} 04:21:09 PM",
    }
    return row | more


def yearly(name: str, cik: str, plan: str, last: int = 2025, **more: Any) -> list[dict[str, str]]:
    """One audit a year up to the last one. The plan names a firm and partner for each year."""
    steps = plan.split(", ")
    first = last - len(steps) + 1
    out = []
    for year, step in enumerate(steps, first):
        firm, _, partner = step.partition(" ")
        partner = partner or "1 Ash"
        out.append(form(name, cik, firm, f"{year}-12-31", f"{year + 1}-02-20", partner, **more))
    return out


def series(*names: str) -> str:
    return json.dumps([{"FundSeriesID": "", "FundName": name} for name in names])


SHARED = json.dumps(
    [
        {
            "FirmID": "1263",
            "IsNoFirmID": "0",
            "FirmName": "Ernst & Young LLP",
            "FirmStatus": "1",
            "Country": "Canada",
            "City": "Toronto",
            "State": "",
            "Percentage": "",
            "Range": "10% to less than 20%",
        },
        {
            "FirmID": "",
            "IsNoFirmID": "1",
            "FirmName": "Tiny Audit SA",
            "FirmStatus": "",
            "Country": "Peru",
            "City": "Lima",
            "State": "",
            "Percentage": "7",
            "Range": "",
        },
    ]
)
DIVIDED = json.dumps(
    [
        {
            "FirmID": "900",
            "IsNoFirmID": "",
            "AuditorName": "Maple Audit LLP",
            "FirmStatus": "1",
            "Country": "United States",
            "City": "Reno",
            "State": "Nevada",
            "Criterion": "Other",
            "OtherCriterion": "Equity Investments",
            "DollarAmount": "707415000",
            "Percentage": "38",
        }
    ]
)


def rows() -> list[dict[str, str]]:
    # Acme had Maple until 2022, then EY. Its lead partner changed for 2025.
    acme = yearly("ACME WIDGETS CORP /DE/", "0000000101", "900, 900, 900")
    for row, year in zip(acme, (2020, 2021, 2022), strict=True):
        row["Fiscal Period End Date"] = f"12/31/{year} 12:00:00 AM"
        row["Audit Report Date"] = f"2/20/{year + 1} 12:00:00 AM"
        row["Filing Date"] = f"3/1/{year + 1} 01:00:00 PM"
    acme += yearly("Acme Holdings, Inc.", "101", "42 2 Birch, 42 2 Birch, 42 3 Cedar")
    acme[-1] |= {
        "Audit Not Divided Percent Information": SHARED,
        "Number of Participants": "4",
        "Participant Range": "Less than 5%",
        "Audit Divided Information": DIVIDED,
        "Audit Dual Date": "2026-03-02",
        "Secondary Engagement Partner Last Name": "Dogwood",
        "Secondary Engagement Partner First Name": "Pat",
        "Secondary Engagement Partner ID": "0004200009",
        "Secondary Engagement Partner Other Ids": "0004200007#^#0004200008",
        "Audit Period Information": "as of December 31, 2025 and 2024",
    }
    # The first version of this form named another partner. The second form still says it is new.
    wrong = form("Beta Foods Inc", "102", "900", "2024-12-31", "2025-03-01", "8 Wrong")
    again = form("Beta Foods Inc", "102", "900", "2024-12-31", "2025-03-01", "8 Wrong")
    right = form("Beta Foods Inc", "102", "900", "2024-12-31", "2025-03-01", filed="2025-06-05")
    wrong["Latest Form AP Filing"] = "0"
    first = wrong["Form Filing ID"]
    again |= {"Original Firm Form ID": first, "Amends Firm Form ID": first}
    right |= {
        "Amendment Previous Filing": "true",
        "Amendment Audit Report": "true",
        "Original Firm Form ID": first,
        "Amends Firm Form ID": again["Form Filing ID"],
    }
    # Gamma went from Old Mill to Harbor and back, then left Old Mill in 2026. Its last partner at
    # Old Mill has one name under two IDs.
    gamma = yearly("J.P. Gamma & Co.", "103", "902, 901, 902, 902 5 Ash, 42")
    # One partner of Delta is listed under a second ID, so nothing changed there.
    delta = yearly("Délta Café S.A.", "104", "1263 1 Elm, 1263 2 Elmwood")
    delta[-1]["Engagement Partner Other Ids"] = "0126300001#^#0077700001"
    old = yearly("Epsilon Mines", "105", "900", last=2019)
    # Two firms share this trust. The change at the end is only a new series.
    trust = yearly("Zeta Trust", "106", "900, 901, 900", **{"Audit Report Type": FUND})
    trust += [
        form("Zeta Trust", "106", "42", "2026-01-31", "2026-03-02", **{"Audit Report Type": FUND})
    ]
    for row, name in zip(trust, ("Bond", "Stock", "Bond", "Gold"), strict=True):
        row["Audit Fund Series"] = series(f"Zeta {name} Fund")
    moved = yearly("Eta Trust", "107", "900, 901", **{"Audit Report Type": FUND})
    for row in moved:
        row["Audit Fund Series"] = series("Eta Bond Fund")
    # Two plans file under the CIK of Acme.
    plans = yearly("Acme 401(k) Plan", "101", "900, 901", **{"Audit Report Type": PLAN})
    plans += yearly("Acme Union Plan", "101", "902", **{"Audit Report Type": PLAN})
    bank = yearly("Theta Bank", "", "900")
    bank += yearly("Iota Bank", "108", "900") + yearly("IOTA BANK, INC.", "", "900", last=2024)
    swap = yearly("Kappa Mines Ltd", "109", "1263, 42")
    joined = [
        row
        for number in range(200, 210)
        for row in yearly(f"Client {number} Inc", str(number), "902, 901")
    ]
    beta = [wrong, again, right]
    parts = (acme, beta, gamma, delta, old, trust, moved, plans, bank, swap, joined)
    return [row for part in parts for row in part]


def packed(table: list[dict[str, str]], name: str = "FirmFilings.csv") -> bytes:
    text = io.StringIO()
    writer = csv.DictWriter(text, [*table[0]])
    writer.writeheader()
    writer.writerows(table)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(name, "\ufeff" + text.getvalue())
    return out.getvalue()


TABLE = rows()


@pytest.fixture
def provider(settings):
    def build(content: bytes | None = None, status: int = 200):
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(status, content=packed(TABLE) if content is None else content)

        http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
        adapter = build_adapters(settings, http)[0]
        return adapter, seen

    return build


@pytest.fixture
def ask(provider):
    adapter, _ = provider()

    async def call(capability: str, **options: Any) -> dict[str, Any]:
        result = await call_adapter(adapter, capability, options)
        return result.data

    return call


@pytest.fixture
def ask_about(provider):
    """Answers from the given forms only."""

    async def call(table: list[dict[str, str]], capability: str, **options: Any) -> dict[str, Any]:
        adapter, _ = provider(packed(table))
        return (await call_adapter(adapter, capability, options)).data

    return call


def names(data: dict[str, Any], key: str) -> list[str]:
    return [row["company"] for row in data[key]]


async def test_reads_the_published_file_once(provider):
    adapter, seen = provider()
    one = await call_adapter(adapter, AUDITS, {"cik": "101"})
    await call_adapter(adapter, FIRMS, {})
    assert [str(request.url) for request in seen] == [
        "https://assets.pcaobus.org/firm-filings/FirmFilings.zip"
    ]
    assert one.source_urls == [str(seen[0].url), "https://pcaobus.org/resources/auditorsearch"]
    text = f"{adapter.descriptor.license} {adapter.descriptor.attribution}"
    assert "automated tools" in text and "without written consent" in text
    assert "www.pcaobus.org" in text
    assert {c.id for c in adapter.descriptor.capabilities} == {AUDITS, CLIENTS, CHANGES, FIRMS}


async def test_company_history(ask):
    data = await ask(AUDITS, company="acme", history_limit=4)
    (acme,) = data["companies"]
    assert acme["company"] == "Acme Holdings, Inc."
    assert acme["other_names"] == ["ACME WIDGETS CORP /DE/"]
    assert acme["cik"] == "101"
    assert acme["sec_filings_url"].endswith("CIK=0000000101")
    assert acme["auditor_since_period"] == "2023-12-31"
    assert acme["auditor_periods"] == 3
    assert "auditor_since_label" not in acme
    assert "several_firms_label" not in acme
    assert "old_label" not in acme
    assert (acme["partner_since_period"], acme["partner_periods"]) == ("2025-12-31", 1)
    assert [
        (one["firm_id"], one["first_period"], one["last_period"], one["reports"])
        for one in acme["auditors"]
    ] == [("42", "2023-12-31", "2025-12-31", 3), ("900", "2020-12-31", "2022-12-31", 3)]
    assert [one["partner"] for one in acme["auditors"][0]["partners"]] == [
        "Robin Lee Cedar",
        "Robin Lee Birch",
    ]
    periods = [one["period_end"][:4] for one in acme["audits"]]
    assert periods == ["2025", "2024", "2023", "2022"]
    assert acme["audits"][-1]["company_name_then"] == "ACME WIDGETS CORP /DE/"
    assert acme["audit_count"] == 6
    assert "Raise history_limit" in data["note"]
    assert "2 of type employee_plan also fit" in data["note"]
    assert data["file_covers"] == "Forms filed from 2020-02-20 to 2026-03-02"


async def test_every_published_fact_of_one_audit(ask):
    audit = (await ask(AUDITS, cik="CIK 0000000101"))["companies"][0]["latest_audit"]
    assert audit["firm"] == "Ernst & Young LLP"
    assert audit["partner"] == "Robin Lee Cedar"
    assert "PCAOB publishes" in audit["partner_label"]
    assert audit["partner_id"] == "0004200003"
    assert (audit["office_city"], audit["office_state"]) == ("Dallas", "Texas")
    assert (audit["period_end"], audit["report_date"]) == ("2025-12-31", "2026-02-20")
    assert audit["other_firms"] == [
        {
            "firm": "Ernst & Young LLP",
            "firm_id": "1263",
            "city": "Toronto",
            "country": "Canada",
            "firm_status": "1",
            "firm_status_label": "A PCAOB code. Its data dictionary does not explain it.",
            "share_of_hours": "10% to less than 20%",
        },
        {
            "firm": "Tiny Audit SA",
            "firm_id_label": "The form says this firm has no PCAOB ID.",
            "city": "Lima",
            "country": "Peru",
            "share_of_hours": "7%",
        },
    ]
    assert audit["small_firm_count"] == 4
    assert audit["small_firms_share_of_hours"] == "Less than 5%"
    (shared,) = audit["firms_sharing_responsibility"]
    assert shared["measure"] == "Equity Investments"
    assert (shared["amount_usd"], shared["share_of_measure"]) == (707415000, "38%")
    assert "share_of_hours" not in shared
    assert audit["second_report_date"] == "2026-03-02"
    assert audit["second_report_partner"] == "Pat Dogwood"
    assert audit["second_report_partner_earlier_ids"] == ["0004200007", "0004200008"]
    assert audit["signed_by"] == "Sam Signer"
    assert audit["signer_phone"] == "214-555-0100"
    assert audit["signer_email"] == "sam@example.org"
    assert "for business" in audit["signer_label"]
    assert "amended" not in audit


async def test_amended_form_replaces_the_earlier_ones(ask):
    (beta,) = (await ask(AUDITS, company="Beta Foods"))["companies"]
    audit = beta["latest_audit"]
    assert beta["audit_count"] == 1
    assert audit["partner"] == "Robin Lee Ash"
    assert (audit["filed"], audit["amended"]) == ("2025-03-01", "2025-06-05")
    assert audit["amended_parts"] == ["audit report"]
    assert int(audit["original_form_id"]) + 1 == int(audit["replaces_form_id"])
    assert "no earlier auditor" in beta["auditor_since_label"]


@pytest.mark.parametrize(
    ("typed", "found"),
    [
        ("JP Gamma", "J.P. Gamma & Co."),
        ("j p gamma and company", "J.P. Gamma & Co."),
        ("delta cafe", "Délta Café S.A."),
        ("Acme Widgets", "Acme Holdings, Inc."),
        ("Holdings Acme", "Acme Holdings, Inc."),
        ("Epsilom Mines", "Epsilon Mines"),
    ],
)
async def test_company_names_match_however_typed(ask, typed, found):
    data = await ask(AUDITS, company=typed)
    assert names(data, "companies") == [found]
    row = data["companies"][0]
    assert ("nearest spellings" in data["note"]) == (typed == "Epsilom Mines")
    assert row.get("name_that_fits") == (
        "ACME WIDGETS CORP /DE/" if typed == "Acme Widgets" else None
    )


async def test_nearest_company_comes_first(ask):
    data = await ask(AUDITS, company="mines")
    # Epsilon stopped filing years ago, so the shorter current name leads.
    assert names(data, "companies") == ["Kappa Mines Ltd", "Epsilon Mines"]
    assert "Several names fit" in data["note"]
    assert "from 2020-02-20" in data["companies"][1]["old_label"]
    assert names(await ask(AUDITS, company="mine"), "companies") == []
    assert names(await ask(AUDITS, company="lta"), "companies") == []


async def test_why_nothing_was_found(ask):
    data = await ask(AUDITS, company="ZZZQ")
    assert data["total"] == 0
    assert "ticker does not work" in data["note"]
    assert "Private companies" in data["note"]
    data = await ask(AUDITS, company="Zeta Trust")
    assert "1 of type fund also fit. Set issuer_type to fund" in data["note"]


async def test_bank_without_sec_number(ask):
    (theta,) = (await ask(AUDITS, company="Theta Bank"))["companies"]
    assert "cik" not in theta and "sec_filings_url" not in theta
    assert "no SEC number" in theta["cik_label"]
    # A form without a number joins the one company with the same name.
    (iota,) = (await ask(AUDITS, company="Iota Bank"))["companies"]
    assert (iota["cik"], iota["audit_count"]) == ("108", 2)


async def test_trust_with_two_firms_has_no_change(ask):
    (zeta,) = (await ask(AUDITS, company="Zeta Trust", issuer_type="fund"))["companies"]
    assert "More than one firm" in zeta["several_firms_label"]
    assert {one["firm_id"] for one in zeta["auditors"]} == {"900", "901", "42"}
    assert zeta["latest_audit"]["fund_series"] == [{"name": "Zeta Gold Fund"}]
    data = await ask(CHANGES, issuer_type="fund", filed_from="2017-01-01")
    assert names(data, "changes") == ["Eta Trust"]


async def test_changes_of_auditor(ask):
    data = await ask(CHANGES)
    assert (data["filed_from"], data["filed_to"]) == ("2025-12-02", "2026-03-02")
    assert data["total"] == 12
    assert (await ask(CHANGES, filed_from="2026-02-20"))["total"] == 12
    assert (await ask(CHANGES, filed_from="2026-02-21"))["total"] == 0
    gamma = next(row for row in data["changes"] if row["cik"] == "103")
    assert (gamma["old_firm"], gamma["new_firm"]) == ("Old Mill Group LLP", "Ernst & Young LLP")
    assert gamma["last_audit_before"]["period_end"] == "2024-12-31"
    assert gamma["first_audit_after"]["period_end"] == "2025-12-31"
    assert gamma["change_filed"] == "2026-02-20"
    assert "move_label" not in gamma
    kappa = next(row for row in data["changes"] if row["cik"] == "109")
    assert "start alike" in kappa["move_label"]
    client = next(row for row in data["changes"] if row["cik"] == "200")
    assert client["issuers_with_same_move"] == 11
    assert "few clients left" in client["move_label"]
    assert "1 of type fund also fit" in data["note"]
    assert "1 of type employee_plan also fit" in data["note"]
    assert "8-K" in data["note"]


async def test_change_filters(ask):
    old = {"filed_from": "2017-01-01"}
    data = await ask(CHANGES, old_firm="maple", new_firm="ey", **old)
    assert names(data, "changes") == ["Acme Holdings, Inc."]
    assert data["changes"][0]["change_filed"] == "2024-02-20"
    assert names(await ask(CHANGES, new_firm="42", filed_to="2025-01-01", **old), "changes") == [
        "Acme Holdings, Inc."
    ]
    data = await ask(CHANGES, city="Dallas, TX", **old)
    assert len(data["changes"]) == 3
    data = await ask(CHANGES, city="Boston", new_firm="42", **old)
    assert "No auditor change" in data["note"]
    assert "Offices that do include Dallas (Texas)." in data["note"]
    data = await ask(CHANGES, filed_from="2010-01-01", filed_to="2012-01-01")
    assert "no forms from these dates" in data["note"]
    data = await ask(CHANGES, filed_from="2010-01-01")
    assert "earlier changes are missing" in data["note"]


async def test_changes_of_partner(ask):
    data = await ask(CHANGES, changed="partner", filed_from="2017-01-01")
    assert names(data, "changes") == ["Acme Holdings, Inc."]
    (acme,) = data["changes"]
    assert (acme["old_partner"], acme["new_partner"]) == ("Robin Lee Birch", "Robin Lee Cedar")
    assert "issuers_with_same_move" not in acme
    assert data["changed"] == "partner"


async def test_clients_of_a_firm_and_office(ask):
    data = await ask(CLIENTS, firm="Ernst and Young", state="tx")
    assert names(data, "clients") == ["Kappa Mines Ltd", "J.P. Gamma & Co.", "Acme Holdings, Inc."]
    assert data["firms_matched"] == [
        {"firm": "Ernst & Young LLP", "firm_id": "42", "country": "United States", "rows": 3}
    ]
    assert "2 firms fit" in data["note"]
    assert data["clients"][2]["auditor_since_period"] == "2023-12-31"
    data = await ask(CLIENTS, firm="EY", country="canada")
    assert names(data, "clients") == ["Délta Café S.A."]
    data = await ask(CLIENTS, city="Saint Louis")
    assert names(data, "clients") == ["Iota Bank", "Theta Bank", "Beta Foods Inc"]
    assert "1 more fit, but the last report is more than 18 months old" in data["note"]
    data = await ask(CLIENTS, city="st louis", include_old=True)
    assert names(data, "clients")[-1] == "Epsilon Mines"
    assert len((await ask(CLIENTS, city="NYC", limit=100))["clients"]) == 10


async def test_clients_of_a_trust_and_a_plan(ask):
    data = await ask(CLIENTS, firm="maple", issuer_type="fund")
    assert names(data, "clients") == ["Zeta Trust"]
    assert data["clients"][0]["period_end"] == "2025-12-31"
    data = await ask(CLIENTS, firm="harbor", issuer_type="employee_plan")
    assert names(data, "clients") == ["Acme 401(k) Plan"]
    assert (await ask(CLIENTS, issuer_type="any", limit=100))["total"] == 23


async def test_clients_of_a_fiscal_year(ask):
    data = await ask(CLIENTS, firm="900", fiscal_year=2021)
    assert [(row["company"], row["period_end"]) for row in data["clients"]] == [
        ("Acme Holdings, Inc.", "2021-12-31")
    ]
    data = await ask(CLIENTS, fiscal_year=2099)
    assert "The file ends on 2026-03-02" in data["note"]
    assert "forms start in 2017" in (await ask(CLIENTS, fiscal_year=2015))["note"]


async def test_clients_of_a_partner(ask):
    by_name = await ask(CLIENTS, partner="Robin Elmwood")
    by_id = await ask(CLIENTS, partner="0126300001")
    assert names(by_name, "clients") == names(by_id, "clients") == ["Délta Café S.A."]
    delta = by_id["clients"][0]
    assert delta["partner_since_period"] == "2024-12-31"
    assert delta["partner_earlier_ids"] == ["0126300001", "0077700001"]
    assert "Try the last name alone" in (await ask(CLIENTS, partner="Nobody"))["note"]


async def test_firm_names(ask):
    data = await ask(CLIENTS, firm="Mapel Audit")
    assert "nearest name, Maple Audit LLP." in data["note"]
    assert data["total"] == 3
    assert "No audit firm in the file is called Qqqq" in (await ask(CLIENTS, firm="Qqqq"))["note"]
    assert "No form in the file has firm ID 7" in (await ask(CLIENTS, firm="007"))["note"]


async def test_firms_that_won_and_lost(ask):
    data = await ask(FIRMS)
    best = data["firms"][0]
    assert (best["firm"], best["gained"], best["net"]) == ("Harbor CPAs, P.C.", 10, 10)
    assert best["clients_now"] == 10
    assert best["gained_from"] == [{"firm": "Old Mill Group LLP", "firm_id": "902", "clients": 10}]
    data = await ask(FIRMS, sort="net_lost", limit=1)
    worst = data["firms"][0]
    assert (worst["firm_id"], worst["lost"], worst["net"]) == ("902", 11, -11)
    assert worst["clients_now"] == 0
    assert [one["clients"] for one in worst["lost_to"]] == [10, 1]
    data = await ask(FIRMS, sort="clients", state="Texas")
    assert [(row["firm_id"], row["clients_now"]) for row in data["firms"]] == [
        ("42", 3),
        ("902", 0),
    ]
    assert data["firms"][1]["lost"] == 11
    data = await ask(FIRMS, sort="gained", firm="EY", issuer_type="any")
    assert [(row["firm_id"], row["gained"], row["lost"]) for row in data["firms"]] == [
        ("42", 2, 0),
        ("1263", 0, 1),
    ]
    data = await ask(FIRMS, sort="lost", filed_from="2025-02-01", filed_to="2025-04-01")
    fresh = {row["firm_id"]: row["first_time_clients"] for row in data["firms"]}
    assert fresh == {"900": 2, "901": 0, "902": 10, "42": 0, "1263": 2}


async def test_paging(provider):
    adapter, _ = provider()
    first = await call_adapter(adapter, CLIENTS, {"firm": "901", "limit": 6})
    assert (first.page.total, first.page.next_cursor) == (10, "6")
    second = await call_adapter(adapter, CLIENTS, {"firm": "901", "limit": 6, "offset": 6})
    assert (len(second.data["clients"]), second.page.next_cursor) == (4, None)
    seen = {row["cik"] for page in (first, second) for row in page.data["clients"]}
    assert len(seen) == 10
    past = await call_adapter(adapter, CLIENTS, {"firm": "901", "offset": 50})
    assert past.data["note"].startswith("The offset is past the last of 10 rows")


async def test_records(provider):
    adapter, _ = provider()
    result = await call_adapter(adapter, AUDITS, {"cik": "101"})
    filing = result.primitives[0]
    form_id = result.data["companies"][0]["latest_audit"]["form_id"]
    assert filing.id == f"pcaob-form-ap:form:{form_id}"
    assert filing.title == "Acme Holdings, Inc., audited by Ernst & Young LLP"
    assert filing.identifiers == {"form_ap_id": form_id, "pcaob_firm_id": "42", "cik": "101"}
    assert filing.period_end.date().isoformat() == "2025-12-31"
    change = (
        await call_adapter(adapter, CHANGES, {"old_firm": "902", "new_firm": "42"})
    ).primitives
    assert "auditor changed from Old Mill Group LLP to Ernst & Young LLP" in change[0].title
    firm = (await call_adapter(adapter, FIRMS, {"limit": 1})).primitives[0]
    assert (firm.kind, firm.identifiers) == ("organization", {"pcaob_firm_id": "901"})


@pytest.mark.parametrize(
    ("capability", "options"),
    [
        (AUDITS, {}),
        (AUDITS, {"company": "Acme", "cik": "101"}),
        (AUDITS, {"company": "!!"}),
        (AUDITS, {"cik": "000"}),
        (AUDITS, {"cik": "12345678901"}),
        (AUDITS, {"company": "Acme", "limit": 26}),
        (AUDITS, {"company": "Acme", "history_limit": 201}),
        (AUDITS, {"company": "Acme", "ticker": "ACME"}),
        (CLIENTS, {"state": "Ontario"}),
        (CLIENTS, {"state": "TX", "country": "Canada"}),
        (CLIENTS, {"limit": 101}),
        (CLIENTS, {"offset": 100_001}),
        (CLIENTS, {"fiscal_year": 1999}),
        (CHANGES, {"filed_from": "2026-02-01", "filed_to": "2026-01-01"}),
        (CHANGES, {"changed": "city"}),
        (FIRMS, {"sort": "size"}),
    ],
)
async def test_refuses_options(provider, capability, options):
    adapter, seen = provider()
    with pytest.raises(ValidationError):
        await call_adapter(adapter, capability, options)
    assert not seen


def changed(**cells: str) -> bytes:
    return packed([TABLE[0] | cells])


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (b"not a zip", "cannot be read"),
        (packed(TABLE[:1], "readme.txt"), "no CSV file"),
        (packed([{k: v for k, v in TABLE[0].items() if k != "Firm ID"}]), "Missing columns"),
        (changed(**{"Audit Report Type": "Broker"}), "added an issuer type"),
        (changed(**{"Audit Report Date": "soon"}), "date that cannot be read"),
        (changed(**{"Latest Form AP Filing": "0"}), "no forms"),
        (changed(**{"Audit Fund Series": "[{"}), "list that cannot be read"),
    ],
)
async def test_damaged_file(provider, content, reason):
    adapter, _ = provider(content)
    with pytest.raises(UpstreamError, match=reason):
        await call_adapter(adapter, AUDITS, {"cik": "101"})


async def test_publisher_error(provider):
    adapter, _ = provider(b"", 500)
    with pytest.raises(UpstreamError):
        await call_adapter(adapter, FIRMS, {})


async def test_auditor_that_comes_back_is_a_change(ask_about):
    table = yearly(
        "Lambda Tools Inc", "300", "42 1 Ash, 900, 900, 42 2 Birch, 42 1 Ash, 42 2 Birch"
    )
    (row,) = (await ask_about(table, AUDITS, cik="300"))["companies"]
    assert (row["auditor_since_period"], row["auditor_periods"]) == ("2023-12-31", 3)
    assert (row["partner_since_period"], row["partner_periods"]) == ("2025-12-31", 1)
    assert not {"auditor_since_label", "several_firms_label"} & {*row}
    assert [one["firm_id"] for one in row["auditors"]] == ["42", "900", "42"]
    data = await ask_about(table, CHANGES, filed_from="2017-01-01")
    moves = [(one["old_firm"][:5], one["new_firm"][:5]) for one in data["changes"]]
    assert moves == [("Maple", "Ernst"), ("Ernst", "Maple")]
    assert "audited this issuer before" in data["changes"][0]["return_label"]
    assert "return_label" not in data["changes"][1]
    data = await ask_about(table, CHANGES, changed="partner", filed_from="2017-01-01")
    assert data["total"] == 2
    data = await ask_about(table, FIRMS, firm="42", filed_from="2017-01-01")
    assert (data["firms"][0]["gained"], data["firms"][0]["lost"]) == (1, 1)
    assert data["firms"][0]["first_time_clients"] == 1


async def test_two_firms_for_one_period(ask_about):
    table = yearly("Mu Foods Inc", "301", "42, 42, 42")
    table.append(form("Mu Foods Inc", "301", "900", "2024-12-31", "2025-02-10"))
    (row,) = (await ask_about(table, AUDITS, cik="301"))["companies"]
    assert "last for the one to 2024-12-31" in row["several_firms_label"]
    assert row["auditor_since_period"] == "2023-12-31"
    assert (await ask_about(table, CHANGES, filed_from="2017-01-01"))["total"] == 0
    # The new firm audits the last year again and then stays.
    table.append(form("Mu Foods Inc", "301", "900", "2025-12-31", "2026-05-10"))
    table.append(form("Mu Foods Inc", "301", "900", "2026-06-30", "2026-08-10"))
    table.pop(3)
    (row,) = (await ask_about(table, AUDITS, cik="301"))["companies"]
    assert row["auditor_since_period"] == "2025-12-31"
    assert "several_firms_label" not in row
    assert (await ask_about(table, CHANGES, filed_from="2017-01-01"))["total"] == 1


async def test_periods_of_merged_companies_make_no_extra_change(ask_about):
    # The shell and the target close their books in turn. The report dates show one change.
    table = [
        form("Shell Corp", "302", "900", "2023-12-31", "2024-02-20"),
        form("Target Inc", "302", "42", "2024-06-30", "2025-10-05"),
        form("Shell Corp", "302", "900", "2024-12-31", "2025-03-16"),
        form("Target Inc", "302", "42", "2025-06-30", "2025-10-05"),
    ]
    data = await ask_about(table, CHANGES, filed_from="2017-01-01")
    assert [(row["old_firm"][:5], row["new_firm"][:5]) for row in data["changes"]] == [
        ("Maple", "Ernst")
    ]
    assert "name the company differently" in data["changes"][0]["name_label"]


async def test_form_with_the_number_of_another_company(ask_about):
    table = yearly("Nu Phones Inc", "303", "42, 42, 42") + yearly("Pi Group Inc", "304", "900")
    table.append(form("Pi Group Inc", "303", "900", "2024-06-30", "2025-04-15"))
    assert (await ask_about(table, CHANGES, filed_from="2017-01-01"))["total"] == 0
    (row,) = (await ask_about(table, AUDITS, company="Pi Group"))["companies"]
    assert (row["cik"], row["audit_count"]) == ("304", 2)


async def test_note_counts_what_the_next_call_returns(ask_about):
    table = yearly("Rho Inc", "305", "42") + yearly("Sigma Plan", "306", "42", last=2020)
    for number, last in ((310, 2025), (311, 2019), (312, 2019)):
        fund = {"Audit Report Type": FUND}
        table += yearly(f"Fund {number}", str(number), "42", last=last, **fund)
    data = await ask_about(table, CLIENTS, firm="42")
    assert "1 of type fund also fit" in data["note"]
    assert "employee_plan" not in data["note"]
    assert (await ask_about(table, CLIENTS, firm="42", issuer_type="fund"))["total"] == 1
    data = await ask_about(table, CLIENTS, firm="42", include_old=True)
    assert "3 of type fund also fit" in data["note"]
    data = await ask_about(table, CLIENTS, firm="42", include_old=True, issuer_type="fund")
    assert data["total"] == 3


@pytest.mark.parametrize(
    ("typed", "found"),
    [
        ("E&Y", {"42", "1263"}),
        ("e & y", {"42", "1263"}),
        ("E.Y.", {"42", "1263"}),
        ("EY LLP", {"42", "1263"}),
        ("Ernst & Young U.S.", {"42"}),
        ("EY US", {"42"}),
        ("E&Y Canada", {"1263"}),
        ("Ernst & Young Toronto LLP", {"1263"}),
        ("Harbo", {"901"}),
        ("Old Mill Group USA", {"902"}),
    ],
)
async def test_firm_names_match_however_typed(ask, typed, found):
    data = await ask(CLIENTS, firm=typed, include_old=True, issuer_type="any")
    assert {row["firm_id"] for row in data["firms_matched"]} <= found
    assert ("firms fit" in data["note"]) == (len(found) == 2)
    ranked = await ask(FIRMS, firm=typed, issuer_type="any", filed_from="2017-01-01")
    assert {row["firm_id"] for row in ranked["firms"]} == found
    if typed == "Harbo":
        assert "nearest name, Harbor CPAs, P.C. " in data["note"]
    if typed == "EY US":
        assert "EY US was read as EY in United States." in data["note"]


async def test_plan_filed_as_a_company(ask_about):
    table = yearly("Tau Bancorp", "320", "42, 42")
    table.append(form("Tau Bank 401(k)", "320", "900", "2025-12-31", "2026-06-26"))
    data = await ask_about(table, AUDITS, company="Tau Bancorp")
    (row,) = data["companies"]
    assert (row["company"], row["latest_audit"]["firm_id"]) == ("Tau Bancorp", "42")
    assert "issuer_type_label" not in row
    assert "1 of type employee_plan also fit" in (await ask_about(table, AUDITS, cik="320"))["note"]
    data = await ask_about(table, CLIENTS, issuer_type="employee_plan")
    assert names(data, "clients") == ["Tau Bank 401(k)"]
    assert "name says it is an employee plan" in data["clients"][0]["issuer_type_label"]
    assert (await ask_about(table, CHANGES, issuer_type="any"))["total"] == 0


async def test_office_that_lost_the_client(ask_about):
    houston = {"Firm Issuing City": "Houston"}
    table = yearly("Upsilon Inc", "330", "42, 900") + yearly("Phi Inc", "331", "42, 900")
    table[2] |= houston
    table += yearly("Chi Inc", "332", "900, 42")
    options = {"filed_from": "2025-06-01", "city": "Dallas"}
    left = await ask_about(table, CHANGES, old_firm="42", **options)
    assert names(left, "changes") == ["Upsilon Inc"]
    (firm,) = (await ask_about(table, FIRMS, firm="42", **options))["firms"]
    assert (firm["lost"], firm["gained"]) == (left["total"], 1)
    assert names(await ask_about(table, CHANGES, **options), "changes") == ["Chi Inc"]
    both = {"old_firm": "42", "new_firm": "900", "filed_from": "2025-06-01"}
    data = await ask_about(table, CHANGES, city="St. Louis, MO", **both)
    assert data["total"] == 2


async def test_short_words_are_part_of_a_name(ask_about):
    table = yearly("Energy Fuels Inc", "340", "42") + yearly("NV Energy Inc", "341", "42")
    table += yearly("Qiadem N.V.", "342", "42")
    table[0]["Engagement Partner First Name"] = "Sa"
    table[1]["Engagement Partner First Name"] = "Na"
    assert names(await ask_about(table, AUDITS, company="NV Energy"), "companies") == [
        "NV Energy Inc"
    ]
    assert names(await ask_about(table, AUDITS, company="qiadem"), "companies") == ["Qiadem N.V."]
    assert names(await ask_about(table, CLIENTS, partner="Na Ash"), "clients") == ["NV Energy Inc"]


async def test_partner_of_earlier_audits(ask_about):
    table = yearly("Psi Inc", "350", "42 1 Ash, 42 1 Ash, 42 2 Birch")
    for typed in ("Robin Ash", "0004200001"):
        data = await ask_about(table, CLIENTS, partner=typed)
        assert data["total"] == 0
        assert "up to the report of 2025-02-20" in data["note"]
        assert "Set fiscal_year to 2024" in data["note"]
        assert "last name" not in data["note"]
        assert (await ask_about(table, CLIENTS, partner=typed, fiscal_year=2024))["total"] == 1
    data = await ask_about(table, CLIENTS, partner="0004200009")
    assert "No form in the file has this partner ID" in data["note"]
    data = await ask_about(table, CLIENTS, partner="Robin Ash", firm="42", country="Canada")
    assert "in the file, but not with this firm, place" in data["note"]


async def test_year_lists_both_firms_that_audited_it(ask_about):
    table = yearly("Omega Inc", "351", "42, 42")
    table.append(form("Omega Inc", "351", "900", "2025-12-31", "2026-05-01"))
    for firm in ("42", "900"):
        data = await ask_about(table, CLIENTS, firm=firm, fiscal_year=2025)
        assert (data["total"], data["clients"][0]["firm_id"]) == (1, firm)


@pytest.mark.parametrize(
    "place",
    [
        {"city": "Toronto, Ontario"},
        {"city": "toronto, ON"},
        {"city": "Toronto, Canada"},
        {"city": "Toronto, Ontario, Canada"},
        {"country": "The Canada"},
    ],
)
async def test_places_match_however_typed(ask, place):
    assert names(await ask(CLIENTS, **place), "clients") == ["Délta Café S.A."]


async def test_more_places(ask, ask_about):
    assert (await ask(CLIENTS, city="Dallas TX"))["total"] == 3
    assert (await ask(CLIENTS, city="Dallas, TX, USA"))["total"] == 3
    data = await ask(CLIENTS, city="Toronto, Texas")
    assert data["total"] == 0
    note = (await ask(CLIENTS, city="Oslo"))["note"]
    assert "No office in Oslo fits." in note and "Offices that do" not in note
    assert "Offices that do include Dallas (Texas)." in (await ask(CLIENTS, city="Dalas"))["note"]
    note = (await ask(CLIENTS, city="Oslo", firm="harbor"))["note"]
    assert "Offices that do include New York (New York)." in note
    table = yearly("Dyke Inc", "360", "42", **{"Firm Issuing Country": "Netherlands"})
    table += yearly("Bay Inc", "361", "42", **{"Firm Issuing Country": "Hong Kong"})
    assert names(await ask_about(table, CLIENTS, country="Holland"), "clients") == ["Dyke Inc"]
    data = await ask_about(table, CLIENTS, country="Hong Kong SAR")
    assert names(data, "clients") == ["Bay Inc"]


async def test_paging_through_a_long_history(ask):
    data = await ask(AUDITS, cik="101", history_limit=4, history_offset=4)
    assert [one["period_end"][:4] for one in data["companies"][0]["audits"]] == ["2021", "2020"]
    assert "Older audits" not in data["note"]
    data = await ask(AUDITS, cik="101", history_limit=4)
    assert "set history_offset to 4" in data["note"]
    data = await ask(AUDITS, cik="101", history_offset=9)
    assert "history_offset is past the last of 6 audits" in data["note"]


async def test_dates_after_the_file_ends(ask):
    data = await ask(CHANGES, filed_from="2030-01-01")
    assert data["filed_from"] == data["filed_to"] == "2030-01-01"
    assert data["note"].startswith("The file has no forms from these dates.")
    assert "No auditor change" not in data["note"]


async def test_name_of_today_beats_a_former_name(ask_about):
    table = yearly("Orion Inc", "370", "42", last=2020)
    table += yearly("Orion Inc", "371", "42") + yearly("Vega Inc", "371", "42", last=2026)
    data = await ask_about(table, AUDITS, company="Orion")
    assert [row["cik"] for row in data["companies"]] == ["370", "371"]


async def test_near_name_does_not_hide_an_exact_fund(ask_about):
    table = yearly("Alpha Trusts", "380", "42")
    table += yearly("Alpha Trust", "381", "42", **{"Audit Report Type": FUND})
    data = await ask_about(table, AUDITS, company="Alpha Trust")
    assert names(data, "companies") == ["Alpha Trusts"]
    assert "1 of type fund also fit" in data["note"]


async def test_member_firm_by_its_full_name(ask_about):
    table = yearly("Asia Inc", "390", "1263", **{"Firm Name": "Ernst & Young Red Lake LLP"})
    table += yearly("Rhine Inc", "391", "42", **{"Firm Name": "EY GmbH"})
    table += yearly("Delta Inc", "392", "900", **{"Firm Name": "PricewaterhouseCoopers Blue LLP"})
    table += yearly("Lima Inc", "393", "901", **{"Firm Name": "PwC Peru S.C."})
    for typed, found in (
        ("Ernst & Young Red Lake LLP", ["Asia Inc"]),
        ("E&Y Red Lake", ["Asia Inc"]),
        ("PricewaterhouseCoopers Blue LLP", ["Delta Inc"]),
        ("Price Waterhouse Coopers Peru", ["Lima Inc"]),
    ):
        assert names(await ask_about(table, CLIENTS, firm=typed), "clients") == found
