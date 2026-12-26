from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import UpstreamError, UpstreamRateLimited, UpstreamRejected
from pergamon.http import HttpGateway
from pergamon.providers import france_notices as module
from pergamon.providers.france_notices import build_adapters

SEARCH, GET = "notices.search", "companies.get"
SOLD, BUYER, SELLER = "A202602461274", "900000001", "900000002"


def dumped(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def firm(name: str, siren: str, **over: Any) -> dict[str, Any]:
    return {
        "typePersonne": "pm",
        "denomination": name,
        "numeroImmatriculation": {
            "numeroIdentification": f"{siren[:3]} {siren[3:6]} {siren[6:]}",
            "codeRCS": "RCS",
            "nomGreffeImmat": "Lyon",
        },
        **over,
    }


def notice(number: str, family: str, **over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": number,
        "dateparution": "2026-12-23",
        "familleavis": family,
        "familleavis_lib": f"Famille {family}",
        "typeavis": "annonce",
        "commercant": "CAFE EXEMPLE",
        "ville": "Lyon",
        "cp": "69002",
        "numerodepartement": "69",
        "departement_nom_officiel": "Rhône",
        "region_nom_officiel": "Auvergne-Rhône-Alpes",
        "tribunal": "Greffe du Tribunal  de Lyon",
        "parution": "20260246",
        "numeroannonce": 1274,
        "url_complete": f"https://www.bodacc.fr/detail?q.id=id:{number}",
    }
    return row | {k: dumped(v) if isinstance(v, (dict, list)) else v for k, v in over.items()}


def sale(number: str = SOLD, **over: Any) -> dict[str, Any]:
    return notice(
        number,
        "vente",
        **{
            "listepersonnes": {
                "personne": firm(
                    "CAFE EXEMPLE",
                    BUYER,
                    formeJuridique="SAS",
                    capital={"montantCapital": "2 500.00", "devise": "EUR"},
                    adresseSiegeSocial={
                        "numeroVoie": "1",
                        "typeVoie": "rue",
                        "nomVoie": "de l'Exemple",
                        "codePostal": "69002",
                        "ville": "Lyon",
                        "pays": "France",
                    },
                )
            },
            "listeprecedentproprietaire": {"personne": firm("ANCIEN EXEMPLE", SELLER)},
            "listeetablissements": {
                "etablissement": {
                    "activite": "Restauration rapide",
                    "origineFonds": "Fonds acquis par achat au prix stipulé de 320 000,50 EUR",
                    "adresse": {"codePostal": "69002", "ville": "Lyon"},
                }
            },
            "acte": {
                "vente": {
                    "categorieVente": "Mise en activité d'une société suite à achat",
                    "publiciteLegale": {"titre": "Journal", "date": "2026-11-09"},
                    "opposition": "Etude Exemple",
                },
                "dateCommencementActivite": "1er décembre 2026",
                "descriptif": "Acte sous seing privé.",
            },
            **over,
        },
    )


def case(number: str, text: str = "", nature: str = "", **over: Any) -> dict[str, Any]:
    judgment = {
        "famille": "Jugement d'ouverture",
        "nature": nature or "Jugement d'ouverture de liquidation judiciaire",
        "date": "2026-12-09",
        "complementJugement": text,
    }
    people = {"listepersonnes": {"personne": firm("CAFE EXEMPLE", BUYER)}}
    return notice(number, "collective", **{"jugement": judgment, **people, **over})


class Portal:
    """Answers like the portal and keeps every query."""

    def __init__(self, *rows: dict[str, Any], total: int | None = None) -> None:
        self.rows = list(rows)
        self.total = len(rows) if total is None else total
        self.towns: list[dict[str, Any]] = []
        self.kinds: list[dict[str, Any]] = []
        self.names: list[str | None] = []
        self.counts: dict[str, int] = {}
        self.asked: list[dict[str, str]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "www.bodacc.fr"
        ask = dict(request.url.params)
        self.asked.append(ask)
        group, select = ask.get("group_by", ""), ask.get("select", "")
        if "max(dateparution)" in select and not group:
            return httpx.Response(200, json={"results": [{"last": "2026-12-24"}]})
        if group.startswith("ville"):
            return httpx.Response(200, json={"results": self.towns})
        if group == "familleavis":
            return httpx.Response(200, json={"results": self.kinds})
        if group == "commercant":
            names = [{"commercant": name, "n": 1} for name in self.names]
            return httpx.Response(200, json={"results": names})
        if select == "id":
            count = next((n for part, n in self.counts.items() if part not in ask["where"]), 0)
            return httpx.Response(200, json={"total_count": count, "results": []})
        return httpx.Response(200, json={"total_count": self.total, "results": self.rows})

    @property
    def main(self) -> dict[str, str]:
        return next(ask for ask in reversed(self.asked) if "offset" in ask)


@pytest.fixture
def settings() -> Settings:
    return Settings(_env_file=None, min_host_interval_seconds=0)


@pytest.fixture(autouse=True)
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(HttpGateway, "_retry_delay", lambda *_, **__: 0.0)


async def run(settings: Settings, handler: Any, capability: str, **options: Any) -> Any:
    gateway = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    try:
        return await call_adapter(build_adapters(settings, gateway)[0], capability, options)
    finally:
        await gateway.close()


async def only(settings: Settings, row: dict[str, Any]) -> dict[str, Any]:
    result = await run(settings, Portal(row), SEARCH, department="69")
    return result.data["notices"][0]


async def test_a_sale_names_buyer_seller_and_price(settings: Settings) -> None:
    portal = Portal(sale(), total=45)
    result = await run(settings, portal, SEARCH, events="sold", department="Rhone", limit=1)
    found = result.data["notices"][0]
    buyer, seller = found["parties"]
    assert found["summary"] == (
        "CAFE EXEMPLE took over a business from ANCIEN EXEMPLE for 320,000 EUR"
    )
    assert found["kind"] == "sold"
    assert found["event"] == "Company started trading with a business it bought"
    assert found["price_eur"] == found["businesses"][0]["price_eur"] == 320000.5
    assert (buyer["role"], buyer["siren"], buyer["capital"]) == ("buyer", BUYER, 2500.0)
    assert buyer["address"] == "1 rue de l'Exemple, 69002 Lyon"
    assert "personal_label" not in buyer
    assert (seller["role"], seller["siren"]) == ("seller", SELLER)
    assert found["deed"]["started_trading_on"] == "2026-12-01"
    assert found["deed"]["objections_to"] == "Etude Exemple"
    assert found["deed"]["text_fr"] == "Acte sous seing privé."
    assert found["court"] == "Greffe du Tribunal de Lyon"
    assert result.data["total"] == 45
    assert result.data["data_through"] == "2026-12-24"
    assert result.page.next_cursor == "1"
    assert result.primitives[0].identifiers == {"siren": BUYER}
    assert result.primitives[0].filed_at.isoformat() == "2026-12-23T00:00:00+00:00"
    where = portal.main["where"]
    assert 'numerodepartement = "69"' in where
    assert 'familleavis = "vente" and not' in where
    assert portal.main["order_by"] == "dateparution desc, id desc"


@pytest.mark.parametrize(
    ("terms", "price"),
    [
        ("acquis par achat au prix stipulé de 30000.00 EUR", 30000.0),
        ("prix stipulé 30 000 euros", 30000.0),
        ("fonds évalué à 99.999,99 €", 99999.99),
        ("prix stipulé de 737000 Francs", None),
        ("Achat 20000 EUR", 20000.0),
        ("acquis par apport au montant évalué : 98 600 euros", 98600.0),
        ("Achat par une société au capital de 5000 EUR", None),
        ("Création", None),
    ],
)
async def test_prices_are_read_as_written(
    settings: Settings, terms: str, price: float | None
) -> None:
    row = sale(listeetablissements={"etablissement": {"origineFonds": terms}})
    found = await only(settings, row)
    assert found.get("price_eur") == price
    assert found["businesses"][0]["terms_fr"] == terms


async def test_two_prices_are_not_added_up(settings: Settings) -> None:
    shops = [{"origineFonds": f"prix stipulé de {n} EUR"} for n in (1000, 2000)]
    found = await only(settings, sale(listeetablissements={"etablissement": shops}))
    assert "price_eur" not in found
    assert [shop["price_eur"] for shop in found["businesses"]] == [1000, 2000]


async def test_a_merger_is_not_a_sale(settings: Settings) -> None:
    row = sale(
        listeetablissements=None,
        listeprecedentproprietaire=None,
        acte={"descriptif": "Projet commun de fusion entre deux sociétés"},
    )
    found = await only(settings, row)
    assert (found["kind"], found["parties"][0]["role"]) == ("merger", "merging company")
    assert found["event"] == "Planned merger, split or transfer of assets"


async def test_a_judgment_names_who_handles_the_case(settings: Settings) -> None:
    text = (
        "Date de cessation des paiements : 24 Juin 2026, désignant administrateur Selarl Exemple "
        "Un, 3 rue des Essais 69003 Lyon, liquidateur Maître Exemple Deux rue Essai 69001 Lyon . "
        "Les déclarations des créances sont à adresser au liquidateur"
    )
    result = await run(settings, Portal(case("A20260246200", text)), SEARCH, events="insolvency")
    found = result.data["notices"][0]
    assert found["event"] == "Liquidation ordered"
    assert found["insolvency"] == {
        "step": "Liquidation ordered",
        "step_fr": "Jugement d'ouverture de liquidation judiciaire",
        "decided_on": "2026-12-09",
        "payments_stopped_on": "2026-06-24",
        "handled_by": [
            {
                "role": "administrator",
                "name": "Selarl Exemple Un",
                "address": "3 rue des Essais 69003 Lyon",
            },
            {
                "role": "liquidator",
                "name": "Maître Exemple Deux",
                "address": "rue Essai 69001 Lyon",
            },
        ],
        "text_fr": text,
    }


OTHER = "Autre jugement et ordonnance"


@pytest.mark.parametrize(
    ("text", "nature", "event"),
    [
        ("Ouvre les opérations de la liquidation judiciaire - N° RG : 1", OTHER, "Liquidation"),
        ("Ouvre la procédure de redressement - Date : x", OTHER, "Court-supervised reorg"),
        ("RLJ Ouverture d'une procédure de sauvegarde - N° RG : 1", OTHER, "Safeguard proceedings"),
        ("Jugement - N° RG : 1 - Ouvre la liquidation judiciaire", OTHER, "Liquidation ordered"),
        (
            "Jugement prononçant la liquidation judiciaire simplifiée ; liquidateur : X",
            "Autre jugement prononçant",
            "Liquidation ordered",
        ),
        ("Clôture pour insuffisance d'actif - Prononce la clôture", OTHER, "Liquidation closed"),
        ("Dit n’y avoir lieu à ouverture d’une procédure collective", OTHER, "Court decided not"),
        ("Rectifie une erreur matérielle", OTHER, "Other court decision"),
        ("", OTHER, "Other court decision"),
    ],
)
async def test_the_step_of_an_other_judgment_comes_from_its_text(
    settings: Settings, text: str, nature: str, event: str
) -> None:
    found = await only(settings, case("A20260246200", text, nature))
    assert found["event"].startswith(event)


async def test_new_cases_are_found_however_the_court_files_them(settings: Settings) -> None:
    portal = Portal()
    await run(settings, portal, SEARCH, events="insolvency")
    opened = portal.main["where"]
    await run(settings, portal, SEARCH, events="liquidation")
    ordered = portal.main["where"]
    for phrase in (
        "ouvre procedure redressement",
        "ouvre procedure sauvegarde",
        "ouvre liquidation",
        "prononcant liquidation",
    ):
        assert f'jugement like "{phrase}"' in opened
    assert 'jugement like "ouvre liquidation"' in ordered
    for where in (opened, ordered):
        left_out = where.rsplit("not (jugement", 1)[1]
        for phrase in ("arret cour appel", "depots etat creances", "avoir lieu ouverture"):
            assert f'like "{phrase}"' in left_out


@pytest.mark.parametrize(
    ("text", "named"),
    [
        (
            "Ouvre la procédure de sauvegarde - Administrateur : EXEMPLE Un, 4 rue de l'Essai, "
            "75006 PARIS - Mandataire : EXEMPLE Deux, 5 rue du Test, 75002 PARIS - Ouvre une "
            "période d'observation",
            [
                ("administrator", "EXEMPLE Un", "4 rue de l'Essai, 75006 PARIS"),
                (
                    "liquidator or creditors' representative",
                    "EXEMPLE Deux",
                    "5 rue du Test, 75002 PARIS",
                ),
            ],
        ),
        (
            "Nomme en qualité de mandataire judiciaire : Me Exemple, sis 18 rue du Test 57200 "
            "Sarreguemines. Les déclarations de créances sont à déposer auprès du mandataire "
            "judiciaire. Ce délai est augmenté de 2 mois",
            [("creditors' representative", "Me Exemple", "18 rue du Test 57200 Sarreguemines")],
        ),
        ("désignation de l'administrateur provisoire emporte suspension des créances", []),
        (
            "auprès du mandataire judiciaire (Loi de juillet 2005) : Maître EXEMPLE, 3, boulevard "
            "du Test, 30000 Nîmes",
            [("creditors' representative", "Maître EXEMPLE", "3, boulevard du Test, 30000 Nîmes")],
        ),
        (
            "désignant liquidateur Selarl Exemple & Associés - Mandataires Judiciaires Prise en la "
            "Personne de Me Exemple 16 rue du Test 38100 Grenoble. Les déclarations",
            [
                (
                    "liquidator",
                    "Selarl Exemple & Associés - Mandataires Judiciaires Prise en la Personne de "
                    "Me Exemple",
                    "16 rue du Test 38100 Grenoble",
                )
            ],
        ),
        (
            "Date de cessation des paiements : 24 juillet 2026 Liquidateur : Maître EXEMPLE Un - "
            "SELARL ESSAI - Rue du Test - 33000 BORDEAUX Les déclarations des créances",
            [("liquidator", "Maître EXEMPLE Un - SELARL ESSAI", "Rue du Test - 33000 BORDEAUX")],
        ),
        (
            "Liquidateur : EXEMPLE Un, 4 rue de l'Essai, 75010 PARIS - Jugement - Liquidateur : "
            "SELAFA ESSAI prise en la personne de Me Un EXEMPLE",
            [
                (
                    "liquidator",
                    "SELAFA ESSAI prise en la personne de Me Un EXEMPLE",
                    "4 rue de l'Essai, 75010 PARIS",
                )
            ],
        ),
        (
            "désignant liquidateur Selarl Exemple 205, avenue du Test - BP 40506 - 50105 Cherbourg",
            [("liquidator", "Selarl Exemple", "205, avenue du Test - BP 40506 - 50105 Cherbourg")],
        ),
    ],
)
async def test_every_person_named_by_the_court_is_read(
    settings: Settings, text: str, named: list[tuple[str, str, str]]
) -> None:
    found = await only(settings, case("A20260246200", text))
    people = found["insolvency"].get("handled_by", [])
    assert [(who["role"], who["name"], who.get("address")) for who in people] == named


async def test_an_ended_mission_is_labelled(settings: Settings) -> None:
    text = "mettant fin à la mission de l'administrateur Selarl Exemple Un"
    found = await only(settings, case("A20260246200", text))
    assert found["insolvency"]["handled_by"] == [
        {"role": "administrator, mission ended", "name": "Selarl Exemple Un"}
    ]


async def test_an_unknown_judgment_keeps_the_french_text(settings: Settings) -> None:
    found = await only(settings, case("A20260246200", nature="Jugement inédit"))
    assert found["event"] == "Insolvency proceedings"
    assert found["insolvency"]["step_fr"] == "Jugement inédit"


async def test_a_sole_trader_is_labelled(settings: Settings) -> None:
    person = {
        "typePersonne": "pp",
        "nom": "EXEMPLE",
        "prenom": "Camille",
        "nationalite": "Française",
        "activite": "non précisée",
        "inscriptionRM": {"numeroIdentificationRM": "900 000 003"},
        "adressePP": {"codePostal": "69003", "ville": "Lyon"},
    }
    found = await only(settings, notice("A1", "creation", listepersonnes={"personne": person}))
    assert found["parties"] == [
        {
            "role": "company",
            "name": "Camille EXEMPLE",
            "siren": "900000003",
            "personal_label": "Sole trader, a private person. The address can be a home.",
            "address": "69003 Lyon",
            "postal_code": "69003",
            "town": "Lyon",
        }
    ]


async def test_changes_accounts_and_closings_are_read(settings: Settings) -> None:
    change = notice(
        "B1",
        "modification",
        ville=None,
        typeavis="rectificatif",
        modificationsgenerales={
            "descriptif": "Dissolution de la société. Modification du capital.",
            "dateEffet": "01/02/2026",
        },
        parutionavisprecedent={
            "nomPublication": "BODACC B",
            "numeroParution": "20260100",
            "numeroAnnonce": "77",
            "dateParution": "2026-05-26",
        },
        listepersonnes={"personne": firm("CAFE EXEMPLE", BUYER, administration="Gérant : X")},
    )
    accounts = notice("C1", "dpc", depot={"dateCloture": "31/12/2025", "typeDepot": "Comptes"})
    closing = notice("B2", "radiation", radiationaurcs={"commentaire": "Texte inédit"})
    result = await run(settings, Portal(change, accounts, closing), SEARCH, department="69")
    first, second, third = result.data["notices"]
    assert first["event"].startswith("Being wound up")
    assert first["change"]["effective_on"] == "2026-02-01"
    assert first["notice_type"] == "corrects an earlier notice"
    assert first["earlier_notice"] == {"notice_id": "B2026010077", "published_on": "2026-05-26"}
    assert "private persons" in first["parties"][0]["managers_label"]
    assert second["accounts"]["year_end"] == "2025-12-31"
    assert result.primitives[1].period_end.date().isoformat() == "2025-12-31"
    assert (third["kind"], third["event"]) == ("closed", "Closed and struck off the register")
    assert third["closing"]["reason_fr"] == "Texte inédit"


@pytest.mark.parametrize(
    ("text", "labels"),
    [
        ("modification survenue sur la dénomination", ["Company renamed"]),
        ("Dissolution sans liquidation de la société", ["Being wound up"]),
        ("Nomination du liquidateur", ["Liquidator named or changed", "Managers changed"]),
        ("Rapport conforme", []),
    ],
)
async def test_a_change_label_needs_the_start_of_a_word(
    settings: Settings, text: str, labels: list[str]
) -> None:
    row = notice("B1", "modification", modificationsgenerales={"descriptif": text})
    assert (await only(settings, row))["change"].get("labels", []) == labels


async def test_a_cancelled_closing_is_not_a_closing(settings: Settings) -> None:
    people = {"listepersonnes": {"personne": firm("CAFE EXEMPLE", BUYER)}}
    before = {"nomPublication": "BODACC B", "numeroParution": "20260079", "numeroAnnonce": "56"}
    cancel = notice(
        "B2026020054", "radiation", typeavis="annulation", parutionavisprecedent=before, **people
    )
    closing = notice("B2026007956", "radiation", dateparution="2026-04-24", **people)
    result = await run(settings, Portal(cancel, closing), GET, siren=BUYER)
    new, old = result.data["notices"]
    label = "Cancels an earlier notice: Closed and struck off the register"
    assert new["event"] == label
    assert new["summary"] == f"CAFE EXEMPLE in Lyon. {label}"
    assert old["cancelled_by"] == "B2026020054"
    assert old["summary"].endswith("Cancelled by a later notice")
    assert result.primitives[0].summary == new["summary"]
    assert result.primitives[1].title == f"CAFE EXEMPLE: {label}"
    sold = await only(settings, sale(typeavis="annulation"))
    assert "Cancels an earlier notice" in sold["summary"]


async def test_a_cancelling_notice_is_not_the_last_step(settings: Settings) -> None:
    text = "désignant liquidateur Selarl Exemple Un"
    rows = [
        case("A2", dateparution="2026-05-01", typeavis="annulation"),
        case("A1", text, dateparution="2026-04-01"),
    ]
    company = (await run(settings, Portal(*rows), GET, siren=BUYER)).data["company"]
    assert company["last_insolvency_step"]["published_on"] == "2026-04-01"
    assert company["last_named_by_court"][0]["name"] == "Selarl Exemple Un"


async def test_a_search_for_an_event_leaves_out_cancelling_notices(settings: Settings) -> None:
    portal = Portal(sale())
    result = await run(settings, portal, SEARCH, events="closed")
    assert 'and not typeavis = "annulation"' in portal.main["where"]
    assert "cancel an earlier one are left out" in result.data["note"]
    await run(settings, portal, GET, siren=BUYER, events="closed")
    assert "typeavis" not in portal.main["where"]


async def test_broken_accents_are_repaired(settings: Settings) -> None:
    broken = "Société Éxemple’s".encode().decode("cp1252", "replace").replace("�", "\x89")
    row = notice(
        "A1", "creation", commercant=broken, listepersonnes={"personne": firm(broken, BUYER)}
    )
    found = await only(settings, row)
    assert found["name"] == found["parties"][0]["name"] == "Société Éxemple’s"


async def test_a_town_leaves_out_longer_names(settings: Settings) -> None:
    portal = Portal(sale(ville="Saint-Étienne Cedex 1"), sale("A2", ville="Ailleurs"))
    portal.towns = [
        {"ville": "Saint-Etienne-du-Test", "numerodepartement": "76", "n": 9},
        {"ville": "SAINT ETIENNE", "numerodepartement": "42", "n": 2},
        {"ville": "Test, St-Étienne", "numerodepartement": "43", "n": 1},
    ]
    result = await run(settings, portal, SEARCH, events="sold", town="St Etienne")
    where = portal.main["where"]
    assert '(ville like "saint etienne" or ville like "st etienne")' in where
    assert 'not ville in ("Saint-Etienne-du-Test")' in where
    assert [item["notice_id"] for item in result.data["notices"]] == [SOLD]
    assert result.data["other_towns_left_out"] == [
        {"town": "Saint-Etienne-du-Test", "department": "76", "notices": 9}
    ]
    assert result.data["note"].startswith("A town with a longer name has more notices.")
    assert "mostly 42 and 43" in result.data["note"]
    assert result.data["notices"][0]["town_found_in"] == "address of the buyer"


async def test_a_town_that_is_only_part_of_a_name(settings: Settings) -> None:
    portal = Portal()
    portal.towns = [{"ville": "Exempleville-sur-Mer", "numerodepartement": "62", "n": 5}]
    result = await run(settings, portal, SEARCH, town="Exempleville")
    assert result.data["notices"] == []
    assert "No notice names a town called exactly Exempleville" in result.data["note"]
    assert result.data["other_towns_left_out"][0]["town"] == "Exempleville-sur-Mer"


@pytest.mark.parametrize(
    ("town", "codes"),
    [
        ("Paris 8", ["75008"]),
        ("Paris 16e", ["75016", "75116"]),
        ("Lyon 3e Arrondissement", ["69003"]),
        ("marseille 1er", ["13001"]),
        ("Paris 75008", ["75008"]),
        ("75016 Paris", ["75016", "75116"]),
        ("Lyon 69003", ["69003"]),
        ("Paris 8th", ["75008"]),
        ("Paris VIII", ["75008"]),
        ("8e arrondissement de Paris", ["75008"]),
        ("Paris Cedex 08", ["75008"]),
    ],
)
async def test_a_city_district_is_a_postal_code(
    settings: Settings, town: str, codes: list[str]
) -> None:
    portal = Portal(sale(ville="Paris"))
    result = await run(settings, portal, SEARCH, town=town)
    listed = " or ".join(f'cp like "{code}"' for code in codes)
    assert f"({listed})" in portal.main["where"]
    assert result.data["count"] == 1


@pytest.mark.parametrize("town", ["Paris (75)", "Paris 75", "Paris, France", "75000 Paris"])
async def test_a_whole_city_can_be_typed_with_its_number(settings: Settings, town: str) -> None:
    portal = Portal(sale(ville="Paris"))
    portal.towns = [{"ville": "Paris", "numerodepartement": "75", "n": 2}]
    result = await run(settings, portal, SEARCH, town=town)
    assert 'ville like "paris"' in portal.main["where"]
    assert "cp like" not in portal.main["where"]
    assert result.data["count"] == 1


async def test_a_number_typed_with_a_town_is_used_or_refused(settings: Settings) -> None:
    portal = Portal(sale(ville="Exempleville"))
    portal.towns = [{"ville": "Exempleville", "numerodepartement": "93", "n": 2}]
    result = await run(settings, portal, SEARCH, town="Exempleville (93)")
    assert 'numerodepartement = "93"' in portal.main["where"]
    assert "read as department 93" in result.data["note"]
    await run(settings, portal, SEARCH, town="Exempleville 93200")
    assert 'cp like "93200"' in portal.main["where"]
    assert 'ville like "exempleville"' in portal.main["where"]
    for town in ("Paris 25", "Lyon 10", "Exempleville 99"):
        with pytest.raises(ValidationError):
            await run(settings, portal, SEARCH, town=town)


@pytest.mark.parametrize("place", [{"town": "Paris 11"}, {"postal_code": "75011"}])
async def test_a_district_says_when_only_the_buyer_is_there(
    settings: Settings, place: dict[str, str]
) -> None:
    here, away = (
        sale(n, listeetablissements={"etablissement": {"adresse": {"codePostal": c}}})
        for n, c in (("A1", "75011"), ("A2", "75003"))
    )
    result = await run(settings, Portal(here, away), SEARCH, events="sold", **place)
    assert [item["town_found_in"] for item in result.data["notices"]] == [
        "business that was sold",
        "address of the buyer",
    ]
    assert "In 1 of the sales on this page only the buyer" in result.data["note"]


def test_every_english_trade_word_has_a_french_list() -> None:
    trades = module._words()["trades"]
    for name, entry in trades.items():
        for alias in (name, *entry["also"]):
            assert module._trade(alias)[0] is not None, alias
    for typed, name in (
        ("cafe", "cafe or bar"),
        ("Bar", "cafe or bar"),
        ("supermarket", "food shop"),
        ("grocery stores", "food shop"),
        ("clothing", "clothing shop"),
        ("barber", "hairdresser"),
        ("barber shops", "hairdresser"),
        ("mechanic", "garage"),
        ("spa", "beauty salon"),
        ("realtor", "estate agent"),
    ):
        assert module._trade(typed)[0] == name
    # These words are common in French addresses and in the objects of property companies.
    assert not {"batiment", "construction"} & set(trades["builder"]["words"])


async def test_a_trade_uses_french_words_and_says_where(settings: Settings) -> None:
    portal = Portal(sale(), sale("A2", listeetablissements={"etablissement": {"activite": "x"}}))
    result = await run(settings, portal, SEARCH, trade="Restaurants", events="sold")
    assert "restauration" in result.data["trade_words"]
    assert 'listeetablissements like "restauration"' in portal.main["where"]
    assert [item["trade_found_in"] for item in result.data["notices"]] == [
        ["activity"],
        ["other text, such as an address"],
    ]
    other = await run(settings, Portal(sale()), SEARCH, trade="zorblax", events="closed")
    assert "searched as typed" in other.data["note"]
    assert "seldom state the activity" in other.data["note"]


@pytest.mark.parametrize(
    ("typed", "parts"),
    [
        ("McExamples SAS", ['"mcexample\'s"', '"mcexamples"']),
        ("LEXEMPLE", ['"l\'exemple"']),
        ("L Exemple", ['"l\'exemple"']),
        ("St-Exemple", ['"saint"', '"st"']),
        ("Saint Exemple", ['"saint"', '"st"']),
        ("Sainte Exemple", ['"sainte"', '"ste"']),
        ("SNXF Réseau", ['"s.n.x.f"', '"réseau"', '"snxfréseau"']),
    ],
)
async def test_a_name_matches_however_it_is_spelled(
    settings: Settings, typed: str, parts: list[str]
) -> None:
    portal = Portal(sale())
    await run(settings, portal, SEARCH, name=typed)
    where = portal.main["where"]
    assert all(f"commercant like {part}" in where for part in parts)
    assert '"sas"' not in where


async def test_filters_reach_the_portal(settings: Settings) -> None:
    portal = Portal(sale())
    await run(
        settings,
        portal,
        SEARCH,
        events=["insolvency", "closed"],
        postal_code="69002",
        region="auvergne rhone alpes",
        words='Maître "Exemple"',
        since="2026-01-01",
        until="2026-02-01",
        companies_only=True,
        limit=7,
        offset=14,
    )
    where = portal.main["where"]
    assert ' or familleavis = "radiation")' in where
    for part in (
        'cp like "69002"',
        'region_nom_officiel = "Auvergne-Rhône-Alpes"',
        'jugement like "Maître"',
        'jugement like "Exemple"',
        "dateparution >= date'2026-01-01'",
        "dateparution <= date'2026-02-01'",
        'not listepersonnes like "pp"',
        'or jugement like "interdiction gerer" or',
    ):
        assert part in where
    assert (portal.main["limit"], portal.main["offset"]) == ("7", "14")


async def test_an_empty_answer_says_which_filter_to_drop(settings: Settings) -> None:
    portal = Portal()
    portal.counts = {'numerodepartement = "69"': 1234}
    portal.names = ["EXEMPLES REUNIS", None]
    result = await run(
        settings, portal, SEARCH, name="Exemple", department="69", since="2026-01-01"
    )
    assert "Without department there would be 1,234." in result.data["note"]
    assert "Without name" not in result.data["note"]
    assert result.data["near_names"] == ["EXEMPLES REUNIS"]
    assert result.page.next_cursor is None
    portal.counts = {}
    result = await run(settings, portal, SEARCH, events="closed", department="69")
    assert "Drop two or more" in result.data["note"]


async def test_a_name_without_a_match_suggests_another_spelling(settings: Settings) -> None:
    result = await run(settings, Portal(), SEARCH, name="Exempledepot")
    assert "Check the spelling or try the words apart" in result.data["note"]


async def test_reunion_needs_no_article(settings: Settings) -> None:
    portal = Portal(sale())
    await run(settings, portal, SEARCH, department="Reunion", region="reunion")
    assert 'numerodepartement = "974"' in portal.main["where"]
    assert 'region_nom_officiel = "La Réunion"' in portal.main["where"]


async def test_dates_are_dropped_together(settings: Settings) -> None:
    portal = Portal()
    portal.counts = {"dateparution": 8}
    result = await run(
        settings, portal, SEARCH, events="closed", since="2026-01-01", until="2026-01-02"
    )
    assert "Without dates there would be 8." in result.data["note"]


async def test_paging_stops_at_the_limit_of_the_portal(settings: Settings) -> None:
    for offset, cursor in ((9_899, "9900"), (9_900, None)):
        portal = Portal(sale(), total=20_000)
        result = await run(settings, portal, SEARCH, events="sold", offset=offset)
        assert result.page.next_cursor == cursor
        assert "Only the newest 10,000" in result.data["note"]
    past = await run(settings, Portal(total=3), SEARCH, events="sold", offset=50)
    assert "past the last notice" in past.data["note"]
    assert past.page.next_cursor is None


async def test_a_town_warns_that_changes_have_no_address(settings: Settings) -> None:
    result = await run(settings, Portal(sale()), SEARCH, events="changed", postal_code="69002")
    assert "Use the department for them" in result.data["note"]
    result = await run(settings, Portal(sale()), SEARCH, events="sold", postal_code="69002")
    assert "Use the department for them" not in result.data["note"]


async def test_a_company_history(settings: Settings) -> None:
    text = "désignant liquidateur Selarl Exemple Un"
    wrong = case("A20260100 50".replace(" ", ""), text)
    fix = case(
        "A20260246200",
        text,
        typeavis="annulation",
        parutionavisprecedent={
            "nomPublication": "BODACC A",
            "numeroParution": "20260100",
            "numeroAnnonce": "50",
        },
    )
    old = sale(
        listepersonnes={"personne": firm("AUTRE EXEMPLE", SELLER)},
        listeprecedentproprietaire={"personne": firm("VIEUX NOM", BUYER)},
    )
    portal = Portal(fix, wrong, old, total=9)
    portal.kinds = [
        {"familleavis": "vente", "n": 1, "a": "2012-01-01", "b": "2012-01-01"},
        {"familleavis": "collective", "n": 8, "a": "2026-05-01", "b": "2026-12-23"},
    ]
    result = await run(settings, portal, GET, siren="FR40 900 000 001", limit=3)
    company, notices = result.data["company"], result.data["notices"]
    assert 'registre = "900000001"' in portal.main["where"]
    assert 'listepersonnes like "900 000 001"' in portal.main["where"]
    assert (company["name"], company["other_names"]) == ("CAFE EXEMPLE", ["VIEUX NOM"])
    assert not {"last_insolvency_step", "last_named_by_court"} & set(company)
    assert "role" not in company
    assert [row["kind"] for row in company["notices_by_kind"]] == ["insolvency", "sold or merger"]
    assert [row["role_of_company"] for row in notices] == ["company", "company", "seller"]
    assert notices[1]["cancelled_by"] == "A20260246200"
    assert "3 of 9 notices" in result.data["note"]
    assert "carries no SIREN" in result.data["note"]
    assert result.page.next_cursor == "3"
    assert result.primitives[0].identifiers == {"siren": BUYER}


async def test_oldest_first_still_shows_the_newest_facts(settings: Settings) -> None:
    rows = [
        notice("A1", "creation", listepersonnes={"personne": firm(name, BUYER)})
        for name in ("VIEUX NOM", "NOUVEAU NOM")
    ]
    portal = Portal(*rows)
    portal.kinds = [{"familleavis": "creation", "n": 2, "a": "2012-01-01", "b": "2013-01-01"}]
    result = await run(settings, portal, GET, siren=f"{BUYER}00012", oldest_first=True)
    assert portal.main["order_by"] == "dateparution asc, id asc"
    assert result.data["company"]["name"] == "NOUVEAU NOM"
    assert result.primitives[0].name == "NOUVEAU NOM"
    assert result.page.next_cursor is None


async def test_an_unknown_company_and_a_missing_kind(settings: Settings) -> None:
    portal = Portal()
    result = await run(settings, portal, GET, siren=BUYER)
    assert "no notice for SIREN 900000001" in result.data["note"]
    assert result.primitives == []
    portal.kinds = [{"familleavis": "dpc", "n": 2, "a": "2012-01-01", "b": "2013-01-01"}]
    result = await run(settings, portal, GET, siren=BUYER, events="closed")
    assert "none of these kinds" in result.data["note"]
    assert 'familleavis = "radiation"' in portal.main["where"]


@pytest.mark.parametrize(
    ("capability", "options", "reason"),
    [
        (SEARCH, {}, "Give an event"),
        (SEARCH, {"town": "12"}, "postal_code"),
        (SEARCH, {"department": "Girond"}, "not a French department"),
        (SEARCH, {"region": "Texas"}, "Use one of these regions"),
        (SEARCH, {"name": "--"}, "at least one letter"),
        (SEARCH, {"events": "sold", "since": "2026-02-01", "until": "2026-01-01"}, "after until"),
        (SEARCH, {"events": "sold", "limit": 101}, "less than or equal to 100"),
        (SEARCH, {"events": "sold", "offset": 9_901}, "less than or equal to 9900"),
        (GET, {"siren": "12345"}, "9 digits"),
        (GET, {"siren": BUYER, "limit": 101}, "less than or equal to 100"),
    ],
)
async def test_bad_options_name_the_fix(
    settings: Settings, capability: str, options: dict[str, Any], reason: str
) -> None:
    with pytest.raises(ValidationError, match=reason):
        await run(settings, Portal(), capability, **options)


@pytest.mark.parametrize(
    ("status", "error"), [(429, UpstreamRateLimited), (403, UpstreamRejected), (503, UpstreamError)]
)
async def test_a_refusal_is_an_error(
    settings: Settings, status: int, error: type[Exception]
) -> None:
    with pytest.raises(error):
        await run(settings, lambda _: httpx.Response(status), SEARCH, events="sold")


async def test_a_broken_column_is_an_error(settings: Settings) -> None:
    with pytest.raises(UpstreamError, match="not JSON"):
        await run(settings, Portal(notice("A1", "vente", acte="{oops")), SEARCH, events="sold")


def test_texts_are_plain(settings: Settings) -> None:
    adapter = build_adapters(settings, HttpGateway(settings))[0]
    about = adapter.describe()
    texts = [about.description, module._NOTE, module._NO_NUMBER, module._MANAGERS, module._PRIVATE]
    for capability in about.capabilities:
        texts.append(capability.summary)
        schema = capability.input_model.model_json_schema()
        texts += [field["description"] for field in schema["properties"].values()]
    assert not [text for text in texts if ";" in text or "\u2014" in text]
    assert "Licence Ouverte 2.0" in about.license
