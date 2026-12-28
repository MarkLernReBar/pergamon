"""Unfamiliar company and nonprofit questions: name reading, jurisdiction and identity.

The cases use invented organizations so that they test the way a question is read and the
way a same-name collision is resolved, not any one entity.
"""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from pergamon import registration
from pergamon.app import create_app
from pergamon.config import Settings
from pergamon.intents import call
from pergamon.intents.organizations import (
    OrganizationRoute,
    _carries,
    _core_name,
    _extract_name,
    _flat,
    _stems,
    collect,
    interpret,
)
from pergamon.mappers_government import _gleif_organization
from pergamon.research import Record, RecordCall
from pergamon.run import Pick


def route_for(question: str) -> OrganizationRoute:
    route = interpret(question)
    assert isinstance(route, OrganizationRoute), (question, route)
    return route


# --------------------------------------------------------------------------- name reading


@pytest.mark.parametrize(
    ("question", "name"),
    [
        (
            "What EIN does the Boise-based Cedar Ridge Alliance have in the IRS "
            "exempt-organization record?",
            "Cedar Ridge Alliance",
        ),
        (
            "Which NTEE code is assigned to Larkfield Academy's Ohio tax-exempt entity?",
            "Larkfield Academy",
        ),
        (
            "Give the IRS ruling date for Tidewater Relief Network's U.S. tax-exempt record.",
            "Tidewater Relief Network",
        ),
        (
            "At what street address is Bellwether Maritime International's registered head "
            "office, according to the French company register?",
            "Bellwether Maritime International",
        ),
    ],
)
def test_a_place_or_possessive_around_a_name_is_not_part_of_it(question: str, name: str) -> None:
    assert route_for(question).subject == name


def test_a_single_word_name_keeps_its_own_possessive() -> None:
    assert _extract_name("Which company number is the charity Marlowe's registered under?") == (
        "Marlowe's"
    )


def test_an_irs_field_asks_for_the_tax_exempt_record_even_when_the_name_has_a_research_word() -> (
    None
):
    route = route_for(
        "Which NTEE category code is assigned to Larkfield Academy's California entity?"
    )
    assert route.calls[0].provider == "propublica-nonprofits"
    assert route.calls[0].options == {"query": "Larkfield Academy"}


def test_the_research_registry_is_still_chosen_when_it_is_named() -> None:
    route = route_for(
        "What founding year and website does the Research Organization Registry give for "
        "Instituto Aurora?"
    )
    assert route.calls[0].provider == "ror"
    assert route.subject == "Instituto Aurora"


def test_a_website_is_not_a_requested_field_of_an_unrelated_register() -> None:
    assert interpret("What is the website of Cedar Ridge Alliance?") is None


def test_a_register_field_names_the_jurisdiction() -> None:
    route = route_for(
        "Under which NAF code is Maison Orchard Frères registered, and in which commune?"
    )
    assert route.calls[0].provider == "fr-recherche-entreprises"


# --------------------------------------------------------------------------- legal forms


def test_a_legal_form_written_before_the_name_is_the_same_form_after_it() -> None:
    assert _stems(_flat("Aksjeselskapet Nordlys Fjord")) == (["nordlys", "fjord"], "as")
    assert _stems(_flat("Nordlys Fjord AS")) == (["nordlys", "fjord"], "as")
    assert _core_name("Aksjeselskapet Nordlys Fjord") == "Nordlys Fjord"
    assert _core_name("Nordlys Fjord ASA") == "Nordlys Fjord"
    assert _core_name("Nordlys Fjord") is None


def test_the_core_name_is_searched_when_the_register_has_no_leading_form() -> None:
    route = route_for(
        "What legal form does Aksjeselskapet Nordlys Fjord have in the Norwegian business register?"
    )
    assert route.calls[0].options == {"name": "Aksjeselskapet Nordlys Fjord"}
    assert call("brreg-enhetsregisteret", "companies.search", name="Nordlys Fjord") in (
        route.alternatives
    )


def test_a_possessive_is_ignored_when_comparing_names() -> None:
    pick = Pick(
        0,
        Record(id="a", kind="organization", title="BELLWETHER MARITIME INTERNATIONAL", facts={}),
    )
    assert _carries(pick, _flat("Bellwether Maritime International's"))


# --------------------------------------------------------------------------- Brazil and UK


def test_a_brazilian_name_is_traced_through_the_lei_directory() -> None:
    route = registration.interpret(
        "In which municipality is Aurora Têxtil S.A. headquartered in the Brazilian company "
        "registry, and when was the registration opened?"
    )
    assert isinstance(route, registration.DomesticRegister)
    assert route.country == "BR"
    assert route.name == "Aurora Têxtil S.A."
    assert route.calls[0].provider == "gleif"


@pytest.mark.parametrize(
    "question",
    [
        "Which Brazilian subsidiary does Aurora Têxtil S.A. own in the registry?",
        "Who are the officers of Aurora Têxtil S.A. in the Brazilian company registry?",
        "What is the weather in Brazil?",
    ],
)
def test_a_brazilian_relationship_or_non_registry_question_is_not_a_registration_lookup(
    question: str,
) -> None:
    assert registration.interpret(question) is None


def test_a_charity_company_number_without_a_country_is_read_as_a_uk_charity() -> None:
    route = registration.interpret(
        "Which company number is the charity Harbourside Trust registered under?"
    )
    assert isinstance(route, registration.DomesticRegister)
    assert route.country == "GB"
    assert route.calls[0].provider == "uk-findthatcharity"


def test_a_us_cue_keeps_a_registered_charity_out_of_the_uk_register() -> None:
    assert (
        registration.interpret(
            "Is Harbourside Trust a registered charity with an EIN in the United States?"
        )
        is None
    )


def test_a_possessive_in_a_register_title_matches_the_question_name() -> None:
    assert registration._key("Marlowe's") == registration._key("MARLOWE'S")
    assert registration._key("Marlowe's") == registration._key("Marlowe")


def test_a_web_address_is_a_published_field_not_a_postal_address_gap() -> None:
    pick = Pick(
        0,
        Record(
            id="uk-findthatcharity:GB-CHC-1",
            kind="organization",
            title="HARBOURSIDE TRUST",
            identifiers={"charity_number": "1"},
            facts={"website": "http://harbourside.example"},
        ),
    )

    def gaps(question: str) -> dict[str, str]:
        route = registration.CharityByNumber(
            calls=[call("uk-findthatcharity", "organizations.get", orgid="GB-CHC-1")],
            number="1",
            question=question,
        )
        return registration._charity_row(route, pick).gaps

    assert gaps("What web address does the register show for Harbourside Trust?") == {}
    assert "address" in gaps("What postal address does the register show for Harbourside Trust?")


# --------------------------------------------------------------------------- the LEI bridge


def _lei(jurisdiction: str, authority: str, number: str) -> Record:
    organization = _gleif_organization(
        "gleif",
        {
            "id": "9" * 20,
            "attributes": {
                "lei": "9" * 20,
                "entity": {
                    "jurisdiction": jurisdiction,
                    "legalName": {"name": "Quaytrade Group"},
                    "registeredAs": number,
                    "registeredAt": {"id": authority},
                },
            },
        },
    )
    return Record(
        id=organization.id,
        kind="organization",
        title=organization.title,
        identifiers=organization.identifiers,
        facts={"jurisdiction": organization.jurisdiction},
    )


@pytest.mark.parametrize(
    ("jurisdiction", "authority", "number", "key", "expected"),
    [
        ("FR", "RA000189", "732 829 320", "siren", "732829320"),
        ("FR", "RA000189", "732829321", "siren", None),
        ("FR", "RA000185", "732829320", "siren", None),
        ("DE", "RA000189", "732829320", "siren", None),
        ("NO", "RA000473", "974760673", "organisation_number", "974760673"),
        ("NO", "RA000473", "974760674", "organisation_number", None),
    ],
)
def test_only_a_checksummed_number_from_its_own_register_is_a_bridge_key(
    jurisdiction: str, authority: str, number: str, key: str, expected: str | None
) -> None:
    assert _lei(jurisdiction, authority, number).identifiers.get(key) == expected


class StubRun:
    def __init__(self, pages: dict[tuple[str, str], list[Record]]) -> None:
        self.pages = pages
        self.request = SimpleNamespace(limit=None)
        self.notes: list[tuple[str, bool]] = []

    def note(self, message: str, *, incomplete: bool = False) -> None:
        self.notes.append((message, incomplete))

    async def read(self, item: RecordCall, size: int = 10, **_: object) -> list[Pick]:
        return [Pick(0, row) for row in self.pages.get((item.provider, item.capability), [])][:size]

    async def read_many(self, items: list[RecordCall], size: int, **_: object):
        return [await self.read(item, size) for item in items]


def _register(siren: str, address: str) -> Record:
    return Record(
        id=f"fr-recherche-entreprises:{siren}",
        kind="organization",
        title="QUAYTRADE GROUP",
        identifiers={"siren": siren},
        facts={"location": address},
    )


def _route() -> OrganizationRoute:
    return OrganizationRoute(
        calls=[call("fr-recherche-entreprises", "companies.search", query="Quaytrade Group")],
        subject="Quaytrade Group",
        unique=True,
        kind="company",
    )


def _pages(*lei: Record) -> dict[tuple[str, str], list[Record]]:
    return {
        ("fr-recherche-entreprises", "companies.search"): [
            _register("111111118", "75008 PARIS"),
            _register("732829320", "69001 LYON"),
        ],
        ("fr-recherche-entreprises", "companies.get"): [_register("732829320", "69001 LYON")],
        ("gleif", "lei-records.search"): list(lei),
    }


async def test_one_exactly_named_lei_record_chooses_among_same_name_register_records() -> None:
    run = StubRun(_pages(_lei("FR", "RA000189", "732829320")))
    rows = await collect(run, _route())
    assert [row.key for row in rows] == ["fr-recherche-entreprises:732829320"]
    assert rows[0].fields["lei"].value == "9" * 20
    assert rows[0].fields["title"].confidence == "corroborated"
    assert rows[0].links["registration"].status == "match"
    assert not any(incomplete for _, incomplete in run.notes)


async def test_an_lei_number_that_matches_no_candidate_leaves_every_candidate_open() -> None:
    run = StubRun(_pages(_lei("FR", "RA000189", "123456782")))
    rows = await collect(run, _route())
    assert len(rows) == 2
    assert all(row.fields["title"].confidence == "candidate" for row in rows)


async def test_two_lei_records_of_the_name_do_not_choose_one() -> None:
    run = StubRun(_pages(_lei("FR", "RA000189", "732829320"), _lei("FR", "RA000189", "111111118")))
    assert len(await collect(run, _route())) == 2


async def test_an_lei_record_from_another_jurisdiction_is_not_a_bridge() -> None:
    run = StubRun(_pages(_lei("NO", "RA000473", "974760673")))
    assert len(await collect(run, _route())) == 2


FRANCE = {
    "siren": "732829320",
    "nom_complet": "QUAYTRADE GROUP",
    "nom_raison_sociale": "QUAYTRADE GROUP",
    "etat_administratif": "A",
    "activite_principale": "70.10Z",
    "siege": {
        "siret": "73282932000011",
        "adresse": "2 RUE EXEMPLE 69001 LYON",
        "code_postal": "69001",
        "libelle_commune": "LYON",
    },
}
NORWAY = {
    "organisasjonsnummer": "974760673",
    "navn": "QUAYTRADE GROUP",
    "organisasjonsform": {"kode": "AS", "beskrivelse": "Aksjeselskap"},
    "naeringskode1": {"kode": "70.100", "beskrivelse": "Hovedkontor"},
    "forretningsadresse": {"adresse": ["Eksempelveien 2"], "poststed": "OSLO"},
}


def _publisher(request: httpx.Request) -> httpx.Response:
    """Two companies of one name in each register, and one LEI record with a number of each."""
    path, asked = request.url.path, request.url.params
    if request.url.host == "recherche-entreprises.api.gouv.fr":
        rows = [FRANCE] if asked["q"] == FRANCE["siren"] else [FRANCE | {"siren": "111111118"}]
        rows = [*rows, FRANCE][: 1 if asked["q"] == FRANCE["siren"] else 2]
        return httpx.Response(200, json={"results": rows, "total_results": len(rows)})
    if request.url.host == "data.brreg.no":
        if path.endswith("974760673"):
            return httpx.Response(200, json=NORWAY)
        both = [NORWAY | {"organisasjonsnummer": "923609016"}, NORWAY]
        return httpx.Response(
            200, json={"_embedded": {"enheter": both}, "page": {"totalElements": 2}}
        )
    assert request.url.host == "api.gleif.org"
    held = [("FR", "RA000189", "732829320", "9"), ("NO", "RA000473", "974760673", "8")]
    data = [
        {
            "id": digit * 20,
            "attributes": {
                "lei": digit * 20,
                "entity": {
                    "jurisdiction": country,
                    "legalName": {"name": "Quaytrade Group"},
                    "registeredAs": number,
                    "registeredAt": {"id": authority},
                    "status": "INACTIVE",
                    "legalAddress": {"addressLines": ["9 Other Street"], "country": country},
                },
            },
        }
        for country, authority, number, digit in held
    ]
    return httpx.Response(200, json={"data": data, "meta": {"pagination": {"total": 2}}})


@pytest.mark.parametrize(
    ("register", "key", "number"),
    [
        ("French company register", "siren", "732829320"),
        ("Norwegian company register", "organisation_number", "974760673"),
    ],
)
def test_an_lei_record_confirms_only_the_name_and_the_number_it_repeats(
    settings: Settings, register: str, key: str, number: str
) -> None:
    app = create_app(
        settings.model_copy(update={"enable_ask": True}),
        http_transport=httpx.MockTransport(_publisher),
        resolve_dns=False,
    )
    question = f"At what address is Quaytrade Group registered, according to the {register}?"
    with TestClient(app) as client:
        report = client.post("/v1/ask", json={"question": question}).raise_for_status().json()
    [row] = report["rows"]
    fields = row["fields"]
    # The LEI record gives another address and status. The register is the only source of its own,
    # and of the other codes that stand beside the number.
    assert {name for name, cell in fields.items() if cell["confidence"] == "corroborated"} == {
        "title",
        key,
    }
    assert (fields[key]["value"], fields[key]["path"]) == (number, f"identifiers.{key}")
    assert len(fields["identifiers"]["value"]) > 1 and fields["identifiers"]["value"][key] == number
    assert {"status", "legal_form", "industry", "location"} & set(fields)
    assert row["links"]["registration"]["fields"] == ["title", key, "lei", "lei_name"]
