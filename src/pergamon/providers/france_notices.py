"""Company events in France since 2008, from the official gazette of commercial notices.

BODACC prints a notice when a company starts, buys a business, enters insolvency, changes, files
accounts or closes. The portal holds one row per notice. The parties, the judgment and the sale sit
in columns that hold JSON as text, and the courts word them in many ways.

The portal compares words without accents or capitals. A town needs more care, because many towns
share a word. One extra read lists every town that holds it, and the others are left out by name.

The page Données ouvertes et API says that DILA offers this API to ease reuse of the notices and
that it is free to use. The robots.txt of the site asks crawlers to stay out of /api/. This module
is not a crawler. It sends a few reads for each question and never uses the bulk exports.
"""

from __future__ import annotations

import asyncio
import json
import re
import unicodedata
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from functools import cache
from importlib import resources
from typing import Annotated, Any, Literal, cast

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitives import Filing, Organization, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import as_list, as_object, if_read

HOST = "www.bodacc.fr"
ALLOWED_HOSTS = (HOST,)
_RECORDS = f"https://{HOST}/api/explore/v2.1/catalog/datasets/annonces-commerciales/records"
_HOME = f"https://{HOST}/pages/annonces-commerciales/"
_TIMEOUT_SECONDS = 30.0
_CACHE_SECONDS = 21_600
_NEWEST = "dateparution desc, id desc"
_MAX_TOWNS = 2_000
_MAX_NAMED_TOWNS = 300

Facts = dict[str, JsonValue]
Event = Literal[
    "opened",
    "sold",
    "insolvency",
    "liquidation",
    "insolvency_any",
    "closed",
    "dissolved",
    "changed",
    "moved_in",
    "merger",
    "accounts",
    "conciliation",
    "other",
]
_MERGER_WORDS = (
    "fusion",
    "fusiont",
    "apport partiel",
    "apports partiels",
    "scission",
    "transfrontaliere",
)


_TEXTS = (
    "commercant",
    "listepersonnes",
    "listeetablissements",
    "listeprecedentproprietaire",
    "listeprecedentexploitant",
    "jugement",
    "acte",
    "modificationsgenerales",
    "divers",
    "tribunal",
)


def _any(conditions: Iterable[str]) -> str:
    return "(" + " or ".join(conditions) + ")"


# An absorption or a split has no establishment. Its text names the operation.
_MERGER = "(listeetablissements is null and " + (
    _any(f'acte like "{words}"' for words in _MERGER_WORDS) + ")"
)


def _judged(*phrases: str) -> str:
    return _any(f'jugement like "{words}"' for words in phrases)


# Lists of claims, bans on a manager and appeals also use the words for an opening.
_NEW_CASE = "not " + _judged(
    "creances nees",
    "avis liste",
    "depot liste creances",
    "depot etat creances",
    "depots etat creances",
    "interdiction gerer",
    "arret cour appel",
    "avoir lieu ouverture",
    "retractation",
)
# Judicial courts file many openings as another decision, and only the text says what it is.
_OPENING = _judged(
    "ouverture",
    "ouvre procedure redressement",
    "ouvre procedure sauvegarde",
    "ouvre liquidation",
)
_ORDERED = "({} and not {})".format(
    _judged(
        "prononce liquidation",
        "prononcant liquidation",
        "ouvert procedure liquidation",
        "ouvert procedure redressement",
    ),
    _judged("cloture", "reprise", "faillite personnelle"),
)
_CONVERTED = _judged("conversion")
_TURNED = _judged("ouverture", "ouvre liquidation", "conversion", "resolution", "extension")
_EVENTS: dict[Event, str] = {
    "opened": 'familleavis = "creation"',
    "sold": f'(familleavis = "vente" and not {_MERGER})',
    "insolvency": (
        f'(familleavis = "collective" and ({_OPENING} or ({_ORDERED} and not {_CONVERTED})) '
        f"and {_NEW_CASE})"
    ),
    "liquidation": (
        f'(familleavis = "collective" and jugement like "liquidation" '
        f'and ({_TURNED} or {_ORDERED}) and not jugement like "cloture" and {_NEW_CASE})'
    ),
    "insolvency_any": 'familleavis = "collective"',
    "closed": 'familleavis = "radiation"',
    "dissolved": '(familleavis = "modification" and modificationsgenerales like "dissolution")',
    "changed": 'familleavis = "modification"',
    "moved_in": 'familleavis = "immatriculation"',
    "merger": f'(familleavis = "vente" and {_MERGER})',
    "accounts": 'familleavis = "dpc"',
    "conciliation": 'familleavis = "conciliation"',
    "other": 'familleavis in ("divers", "retablissement_professionnel", "cbc", "inconnue")',
}
# French kind of notice to the plain English kind and a sentence for it.
_KINDS = {
    "creation": ("opened", "New business registered"),
    "vente": ("sold", "Business sold or transferred"),
    "collective": ("insolvency", "Insolvency proceedings"),
    "radiation": ("closed", "Closed and struck off the register"),
    "modification": ("changed", "Company details changed"),
    "immatriculation": ("moved_in", "Registered after a move or a takeover"),
    "dpc": ("accounts", "Annual accounts filed"),
    "conciliation": ("conciliation", "Agreement with creditors"),
    "retablissement_professionnel": ("debt_relief", "Debt relief for a trader"),
    "cbc": ("tax_report", "Report on profit tax by country filed"),
    "divers": ("other", "Other legal notice"),
}
_UNREADABLE = ("other", "Notice of an unknown kind")
_NOTICE_TYPES = {
    "rectificatif": "corrects an earlier notice",
    "annulation": "cancels an earlier notice",
}
_CANCELS = _NOTICE_TYPES["annulation"]
_MONTHS = (
    "janvier fevrier mars avril mai juin juillet aout septembre octobre novembre decembre".split()
)
_LEGAL_FORMS = frozenset("sa sas sasu sarl sarlu eurl sci snc selarl selas scp scop ste".split())
_SAINTS = {"st": ("saint",), "saint": ("st",), "sainte": ("ste",)}
_ENGLISH_TOWNS = {
    "marseilles": "marseille",
    "lyons": "lyon",
    "rheims": "reims",
    "dunkirk": "dunkerque",
}
# Paris, Lyon and Marseille have one postal code for each district, counted from this number.
_DISTRICTS = {"paris": (75_000, 20), "lyon": (69_000, 9), "marseille": (13_000, 16)}
_ROMAN = "i ii iii iv v vi vii viii ix x xi xii xiii xiv xv xvi xvii xviii xix xx".split()

_PRIVATE = "Sole trader, a private person. The address can be a home."
_NO_NUMBER = (
    "About one insolvency notice in eleven carries no SIREN, so also search the name for those. "
)
_BUYER_ONLY = "address of the buyer"
_MANAGERS = "As printed. A change notice says who came and who left. Can name private persons."
_NO_DAY = "The day of the newest issue could not be read just now. "
_NOTE = (
    "The courts write the notices and the gazette prints them. Fields without a value are left "
    "out. Labels in English are ours and the French text decides. Managers and sole traders are "
    "private persons, and French privacy law covers the use of their details. The gazette has no "
    "phone, email or website. For size, activity code and branches, look the SIREN up in "
    "fr-recherche-entreprises. Credit DILA, BODACC and the date in data_through."
)


@cache
def _words() -> dict[str, Any]:
    path = resources.files("pergamon.data").joinpath("france_notices_words.json")
    return cast(dict[str, Any], json.loads(path.read_text(encoding="utf-8")))


# Text


def _fold(text: str) -> str:
    """Small letters without accents or punctuation."""
    plain = unicodedata.normalize("NFKD", text.replace("œ", "oe").replace("Œ", "oe").lower())
    letters = "".join(c for c in plain if not unicodedata.combining(c))
    return " ".join(re.findall(r"[a-z0-9]+", letters))


def _town_key(town: str) -> str:
    """Lyon Cedex 03, LYON and Lyon 3e Arrondissement are all lyon. St is saint."""
    text = re.sub(r"\b(cedex.*|\d+ ?(er|e|eme)?|arrondissement)\b", " ", _fold(town))
    text = re.sub(r"\bst\b", "saint", re.sub(r"\bste\b", "sainte", text))
    key = " ".join(text.split())
    return _ENGLISH_TOWNS.get(key, key)


def _say(value: Any) -> str:
    """One line of text from a value that can be a text, a list or missing."""
    if isinstance(value, list):
        return " ".join(filter(None, map(_say, value)))
    text = "" if value is None or isinstance(value, dict) else str(value)
    return " ".join(text.split())


def _mend(run: re.Match[str]) -> str:
    codes = b"".join(c.encode("cp1252", "ignore") or c.encode("latin-1", "ignore") for c in run[0])
    try:
        return codes.decode("utf-8")
    except UnicodeError:
        return run[0]


def _repair(text: str) -> str:
    """Some notices from 2016 to 2018 had their accents broken by a wrong encoding."""
    broken = "\u00c3" in text or "\u00e2\u20ac" in text
    return re.sub(r"[^\x00-\x7f]+", _mend, text) if broken else text


def _obj(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _many(value: Any) -> list[dict[str, Any]]:
    return [item for item in (value if isinstance(value, list) else [value]) if _obj(item)]


def _day(value: Any) -> str | None:
    """An ISO date from 2026-12-24, 24/12/2026 or 24 décembre 2026. Other text stays as it is."""
    text = _say(value)
    if found := re.fullmatch(r"(\d{1,2})[/.](\d{1,2})[/.](\d{4})", text):
        day, month, year = map(int, found.groups())
    elif found := re.fullmatch(r"(\d{1,2})(?:er)? ([a-z]+) (\d{4})", _fold(text)):
        if found[2] not in _MONTHS:
            return text
        day, month, year = int(found[1]), _MONTHS.index(found[2]) + 1, int(found[3])
    else:
        return text or None
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return text


def _amount(text: Any) -> float | None:
    """The number in 20000.00, 99 999, 99.999,99 or 99999,99."""
    digits = re.sub(r"\s", "", _say(text)).rstrip(".,")
    if re.fullmatch(r"\d{1,3}(\.\d{3})+(,\d+)?", digits):
        digits = digits.replace(".", "")
    try:
        return float(digits.replace(",", "."))
    except ValueError:
        return None


def _price(text: str, lead: str) -> float | None:
    found = re.search(lead + r"(\d[\d .,]*)\s*(?:€|eur)", text, re.IGNORECASE)
    return _amount(found[1]) if found else None


def _filled(**facts: Any) -> Facts:
    return {key: value for key, value in facts.items() if value not in (None, "", [], {})}


def _label(group: str, text: Any) -> str | None:
    return cast(str | None, _words()[group].get(_fold(_say(text))))


def _stems(group: str, text: str) -> list[str]:
    """Every English label whose French stem starts a word of the text, once each."""
    folded = f" {_fold(text)}"
    return list(dict.fromkeys(label for stem, label in _words()[group] if f" {stem}" in folded))


def _step(text: str) -> str | None:
    """What a judgment decides, from the first part of its text that names a decision."""
    for part in re.split(r"\s-\s|\.\s", text):
        words = [f" {word}" for word in _fold(part).split()[:45]]
        for stems, label in _words()["steps"]:
            if all(any(word.startswith(f" {stem}") for word in words) for stem in stems.split()):
                return cast(str, label)
    return None


# The people and firms in a notice

_ROLE = (
    r"(?:administrateurs?(?: judiciaires?)?|mandataires? judiciaires?(?: au redressement et)?"
    r"(?: à la liquidation)?(?: des entreprises)?|mandataires? liquidateurs?"
    r"|liquidateurs?(?: judiciaires?)?(?: à la liquidation(?: judiciaire)?)?"
    r"|commissaires? à l['’]exécution du plan"
    r"|représentants? des créanciers|mandataires?(?=\s*:))"
)
# A firm can state its profession in its own name, such as X - Mandataires Judiciaires prise en.
_NEXT_ROLE = rf"{_ROLE}\b(?!\s*,?\s*(?:pris|représent))"
_HANDLER = re.compile(
    r"(?P<lead>désign\w*(?: du| de l['’])?|nomm\w*|mission (?:de l['’]|du |des )"
    rf"|auprès du |[,;.:(-]|^|\s(?={_ROLE}\s*:))"
    r"\s*:?\s*(?:en qualité de |en tant que |comme )?(?:le |la |l['’])?"
    rf"(?P<role>{_ROLE})\b\s*(?:\(loi[^)]*\)\s*)?(?P<sep>:?)\s*(?P<body>.*?)"
    rf"(?=\s*(?:;|avec (?:les |pour )|[,.–-]\s*{_NEXT_ROLE}|\s{_ROLE}\s*:"
    r"|(?:et )?mettant fin"
    r"|\.?\s*les déclaration"
    r"|\.?\s*les créances|n° ?rg|\brg ?(?:n°|:|\d)|\bdate (?:de|provisoire)|\bjuge[- ]commissaire"
    r"|\bfixe|\bautoris|$))",
    re.IGNORECASE,
)
# Words that start a sentence or a remark, not a name.
_NO_NAME = re.compile(
    r"(?:associe|aucune?|dans les|et|ce|cet|cette|ces|provisoire|prise?s? en|loi)\b"
)
_FIRM = re.compile(r"(?:la )?(?:selarl|selas|scp|sas|ma[iî]tre|me)\b", re.IGNORECASE)
_NAME_END = re.compile(
    r"[\s,–-]+(?=\d)|[\s,–-]+(?=(?:imm|immeuble|résidence|espace|zone|z\.?[ai]|bp|cs|km|demeurant"
    r"|centre commercial|rue|avenue|boulevard|bd|place|quai|cours|route|chemin|impasse)\b)",
    re.IGNORECASE,
)


def _role_name(role: str) -> str:
    text = _fold(role)
    if "liquidat" in text:
        return "liquidator"
    if "administrat" in text:
        return "administrator"
    if text.startswith("mandataire") and "judiciaire" not in text:
        return "liquidator or creditors' representative"
    return "plan supervisor" if "plan" in text else "creditors' representative"


def _handlers(text: str) -> list[JsonValue]:
    """Who the court named, with an address. Read from the wording, so the text stays beside it."""
    found: list[tuple[set[str], dict[str, JsonValue]]] = []
    for match in _HANDLER.finditer(text):
        lead, body = match["lead"].lower(), match["body"].strip(" ,.:-")
        if match["body"].startswith(".") and not _FIRM.match(body):
            continue
        named = lead.startswith(("désign", "nomm", "mission")) or match["sep"]
        if not named and not re.match(r"[A-ZÉ(]|me |la s", body):
            continue
        name, address = body, ""
        if end := _NAME_END.search(body):
            name, address = body[: end.start()], body[end.end() :]
            if whole := re.match(
                r".*?\b\d{5}\b.*?(?=\s-\s\D|[.;]|,? o[uù]\b| avec | Les cré|$)", address
            ):
                address = whole[0]
        name = re.sub(r"[\s,]+(?:sise?|demeurant|domicili\w+)$", "", name.strip(" ,.:-"))
        if not 3 <= len(name) <= 160 or _NO_NAME.match(_fold(name)):
            continue
        ended = lead.startswith("mission")
        role = _role_name(match["role"]) + (", mission ended" if ended else "")
        address = re.sub(r"^demeurant[\s-]*", "", address, flags=re.IGNORECASE)
        entry = _filled(role=role, name=name, address=address.strip(" ,.–-"))
        # Some courts name the same person twice, once with the name of the firm. Keep the fuller.
        words = {word for word in _fold(name).split() if len(word) > 2}
        for index, (had, old) in enumerate(found):
            if old["role"] == role and (words <= had or had <= words):
                if len(words) > len(had):
                    if len(str(old.get("address", ""))) > len(address):
                        entry["address"] = old["address"]
                    found[index] = (words, entry)
                break
        else:
            found.append((words, entry))
    return [entry for _, entry in found]


def _address(raw: Mapping[str, Any]) -> str | None:
    country = _say(raw.get("pays"))
    parts = [
        " ".join(filter(None, (_say(raw.get(k)) for k in ("numeroVoie", "typeVoie", "nomVoie")))),
        *(_say(raw.get(key)) for key in ("complGeographique", "BP", "localite")),
        " ".join(filter(None, (_say(raw.get("codePostal")), _say(raw.get("ville"))))),
        "" if country.lower() == "france" else country,
    ]
    return ", ".join(filter(None, parts)) or None


def _siren(raw: Mapping[str, Any]) -> str | None:
    number = _obj(raw.get("numeroImmatriculation")).get("numeroIdentification") or _obj(
        raw.get("inscriptionRM")
    ).get("numeroIdentificationRM")
    digits = re.sub(r"\D", "", _say(number))
    return digits if len(digits) == 9 else None


def _party(raw: Mapping[str, Any], role: str) -> Facts:
    say = {key: _say(value) for key, value in raw.items()}
    person = " ".join(filter(None, (say.get("prenom"), say.get("nom"))))
    private = raw.get("typePersonne") == "pp" or bool(person and not say.get("denomination"))
    place = next(
        filter(
            None,
            (
                _obj(raw.get(key))
                for key in ("adresseSiegeSocial", "adressePP", "adresseEtablissementPrincipal")
            ),
        ),
        {},
    )
    capital = _obj(raw.get("capital"))
    activity = say.get("activite", "")
    return _filled(
        role=role,
        name=say.get("denomination") or person or say.get("denominationEIRL"),
        siren=_siren(raw),
        personal_label=_PRIVATE if private else None,
        name_in_use=say.get("nomUsage"),
        pseudonym=say.get("pseudonyme"),
        trades_as=say.get("nomCommercial"),
        shop_sign=say.get("enseigne"),
        short_name=say.get("sigle"),
        legal_form=say.get("formeJuridique"),
        capital=_amount(capital.get("montantCapital")),
        capital_currency=_say(capital.get("devise")),
        variable_capital=_say(capital.get("capitalVariable")),
        managers=say.get("administration"),
        managers_label=_MANAGERS if say.get("administration") else None,
        activity=None
        if re.match(r"non (précis|communiq|renseign)", activity.lower())
        else activity,
        address=_address(place),
        postal_code=_say(place.get("codePostal")),
        town=_say(place.get("ville")),
        registered_in=_say(_obj(raw.get("numeroImmatriculation")).get("nomGreffeImmat")),
    )


def _parties(raw: Any, role: str) -> list[Facts]:
    return [
        _party(person, role) for holder in _many(raw) for person in _many(holder.get("personne"))
    ]


_PRICE_LEAD = (
    r"(?:prix stipulé(?: de)?|évaluée? à|évaluée?\s*:|prix de|montant de"
    r"|^(?:achat|création|apport)(?=\s+\d))\s*"
)


def _business(raw: Mapping[str, Any]) -> Facts:
    place, terms = _obj(raw.get("adresse")), _say(raw.get("origineFonds"))
    return _filled(
        shop_sign=_say(raw.get("enseigne")),
        activity=_say(raw.get("activite")),
        address=_address(place),
        postal_code=_say(place.get("codePostal")),
        town=_say(place.get("ville")),
        kind_fr=_say(raw.get("qualiteEtablissement")),
        terms_fr=terms,
        price_eur=_price(terms, _PRICE_LEAD),
    )


# One notice


def _entries(notice: Facts, key: str) -> list[Facts]:
    return [as_object(item) for item in as_list(notice.get(key, []))]


def _summary(notice: Facts) -> str:
    """The notice in one English line."""
    cancels = notice.get("notice_type") == _CANCELS
    by_role: dict[JsonValue, list[str]] = {}
    for party in _entries(notice, "parties"):
        by_role.setdefault(party.get("role"), []).append(str(party.get("name") or "not named"))
    buyers, sellers = by_role.get("buyer"), by_role.get("seller")
    price = cast(float | None, notice.get("price_eur"))
    paid = f" for {price:,.0f} EUR" if price is not None else ""
    if buyers and sellers and not cancels:
        return f"{', '.join(buyers)} took over a business from {', '.join(sellers)}{paid}"
    town = f" in {notice['town']}" if notice.get("town") else ""
    return f"{notice.get('name') or 'Company not named'}{town}. {notice['event']}{paid}"


def _json(row: Facts, column: str) -> Any:
    text = _say(row.get(column))
    try:
        return json.loads(_repair(text)) if text else {}
    except ValueError as exc:
        raise UpstreamError(f"BODACC sent a {column} column that is not JSON") from exc


def _deed(act: Mapping[str, Any]) -> Facts:
    """The part of a notice on a sale, a new registration or a move."""
    kind = next((key for key in ("vente", "immatriculation", "creation") if act.get(key)), "")
    raw = _obj(act.get(kind))
    paper = _obj(raw.get("publiciteLegale"))
    text = _say(act.get("descriptif"))
    return _filled(
        category_fr=_say(raw.get("categorie" + kind.capitalize())),
        started_trading_on=_day(act.get("dateCommencementActivite")),
        registered_on=_day(act.get("dateImmatriculation")),
        effective_on=_day(raw.get("dateEffet")),
        legal_notice_in=_say(paper.get("titre")),
        legal_notice_on=_day(paper.get("date")),
        objections_to=_say(raw.get("opposition")),
        claims_to=_say(raw.get("declarationCreance")),
        text_fr=text,
    )


def _judgment(raw: Mapping[str, Any]) -> Facts:
    text = _say(raw.get("complementJugement"))
    stopped = re.search(
        r"cessation des paiements(?: au| le|\s*:)?\s*"
        r"(\d{1,2}(?:er)? \w+ \d{4}|\d{1,2}[/.]\d{1,2}[/.]\d{4})",
        text,
        re.IGNORECASE,
    )
    nature = _fold(_say(raw.get("nature")))
    vague = nature.startswith(("autre jugement", "autres jugements"))
    return _filled(
        step=(_step(text) if vague else None) or _label("judgments", raw.get("nature")),
        step_fr=_say(raw.get("nature")),
        decided_on=_day(raw.get("date")),
        payments_stopped_on=_day(stopped[1]) if stopped else None,
        handled_by=_handlers(text),
        text_fr=text,
    )


def _earlier(row: Facts) -> Facts:
    raw = _obj(_json(row, "parutionavisprecedent"))
    issue, number = _say(raw.get("numeroParution")), _say(raw.get("numeroAnnonce"))
    known = issue and number not in ("", "0")
    return _filled(
        notice_id=f"{_say(raw.get('nomPublication'))[-1:]}{issue}{number}" if known else None,
        published_on=_day(raw.get("dateParution")),
    )


def _notice(row: Facts) -> Facts:
    family = _say(row.get("familleavis"))
    kind, event = _KINDS.get(family, _UNREADABLE)
    act = _obj(_json(row, "acte"))
    businesses = [
        _business(item)
        for holder in _many(_json(row, "listeetablissements"))
        for item in _many(holder.get("etablissement"))
    ]
    deed, judgment = _deed(act), _judgment(_obj(_json(row, "jugement")))
    change, removal = (
        _obj(_json(row, column)) for column in ("modificationsgenerales", "radiationaurcs")
    )
    accounts, other = (_obj(_json(row, column)) for column in ("depot", "divers"))
    text = str(deed.get("text_fr") or "")
    if family == "vente" and not businesses:
        folded = f" {_fold(text)} "
        if any(all(f" {w} " in folded for w in words.split()) for words in _MERGER_WORDS):
            kind, event = "merger", "Planned merger, split or transfer of assets"
    sold = kind == "sold"
    prices = {b["price_eur"] for b in businesses if "price_eur" in b}
    price = next(iter(prices)) if len(prices) == 1 else None
    if sold and not prices:
        price = _price(text, r"(?:\bprix\b[^€]{0,160}?\(?|\bachat pour un montant de\s*)")
    change_text = _say(change.get("descriptif"))
    changes = _stems("changes", change_text)
    reason = _say(removal.get("commentaire"))
    parties = [
        *_parties(
            _json(row, "listepersonnes"),
            "buyer" if sold else "merging company" if kind == "merger" else "company",
        ),
        *_parties(_json(row, "listeprecedentproprietaire"), "seller" if sold else "former owner"),
        *_parties(_json(row, "listeprecedentexploitant"), "former operator"),
        *_parties(change.get("listeprecedentExploitant"), "former operator"),
    ]
    event = str(
        (kind != "merger" and _label("categories", deed.get("category_fr")))
        or judgment.get("step")
        or ". ".join(changes)
        or next(iter(_stems("removals", reason)), "")
        or event
    )
    row_type = _say(row.get("typeavis"))
    if row_type == "annulation":
        event = f"Cancels an earlier notice: {event}"
    notice = _filled(
        notice_id=row.get("id"),
        published_on=_say(row.get("dateparution"))[:10],
        kind=kind,
        event=event,
        kind_fr=row.get("familleavis_lib"),
        notice_type=_NOTICE_TYPES.get(row_type),
        earlier_notice=_earlier(row),
        name=_repair(_say(row.get("commercant"))),
        town=_repair(_say(row.get("ville"))),
        postal_code=row.get("cp"),
        department=row.get("numerodepartement"),
        department_name=row.get("departement_nom_officiel"),
        region=row.get("region_nom_officiel"),
        court=_repair(_say(row.get("tribunal"))),
        price_eur=price,
        parties=parties,
        businesses=businesses,
        deed=deed,
        insolvency=judgment,
        accounts=_filled(
            year_end=_day(accounts.get("dateCloture")),
            type_fr=_say(accounts.get("typeDepot")),
            text_fr=_say(accounts.get("descriptif")),
        ),
        change=_filled(
            labels=[*changes],
            started_trading_on=_day(change.get("dateCommencementActivite")),
            effective_on=_day(change.get("dateEffet")),
            text_fr=change_text,
        ),
        closing=_filled(
            stopped_trading_on=_day(
                removal.get("dateCessationActivitePP")
                or _obj(removal.get("radiationPP")).get("dateCessationActivitePP")
            ),
            reason_fr=reason,
        ),
        other=_filled(
            title_fr=_say(other.get("titreAnnonce")), text_fr=_say(other.get("contenuAnnonce"))
        ),
        issue=row.get("parution"),
        number_in_issue=row.get("numeroannonce"),
        url=row.get("url_complete"),
    )
    return {"summary": _summary(notice), **notice}


# Options


def _spellings(word: str) -> set[str]:
    """Ways a court can write a word. SNCF is also S.N.C.F and mcdonalds is also mcdonald's."""
    plain = re.sub(r"\W", "", word)
    found = {word, word.replace(".", ""), plain}
    if re.fullmatch(r"[^\W\d]{3,5}", plain):
        found.add(".".join(plain))
    if re.match(r"[ld][aeiouyhéè]", plain) and len(plain) > 4:
        found.add(f"{plain[0]}'{plain[1:]}")
    if re.search(r"[^\W\d]{4}s$", plain):
        found.add(f"{plain[:-1]}'s")
    return found | set(_SAINTS.get(plain, ()))


def _name_query(typed: str) -> str:
    """Every word in any order, or all of them as one word. A legal form is left out."""
    text = re.sub(r"[^\w'.&+]", " ", typed.lower().replace("’", "'"))
    text = re.sub(r"\b([ld]) (?=[^\W\d]{2})", r"\1'", text)
    words = [word for word in text.split() if re.search(r"\w", word)]
    words = [word for word in words if _fold(word) not in _LEGAL_FORMS] or words
    apart = " and ".join(_like(("commercant",), sorted(_spellings(word))) for word in words)
    joined = _like(("commercant",), sorted(_spellings("".join(words))))
    return apart if len(words) == 1 else f"(({apart}) or {joined})"


def _like(columns: Iterable[str], phrases: Iterable[str]) -> str:
    """Any column that holds every word of a phrase, in any order."""
    phrases = list(phrases)
    return _any(f'{column} like "{phrase}"' for column in columns for phrase in phrases)


def _singular(text: str) -> str:
    return " ".join(
        re.sub(r"([^s])s$", r"\1", re.sub(r"ies$", "y", word)) for word in _fold(text).split()
    )


def _trade(typed: str) -> tuple[str | None, list[str]]:
    """An English trade as the French words for it. An unknown trade stays as typed."""
    key = _singular(typed)
    short = re.sub(r" (shop|store|company|business|firm|owner)$", "", key)
    for wanted in (key, short):
        for name, entry in _words()["trades"].items():
            if wanted in map(_singular, (name, *entry["also"])):
                return name, entry["words"]
    return None, [_fold(typed)]


@cache
def _regions() -> dict[str, str]:
    return {_area(region): region for _, region in _words()["departments"].values()}


def _area(name: str) -> str:
    """La Réunion is also Reunion."""
    return _fold(name).removeprefix("la ")


def _department(typed: str) -> str:
    departments, key = _words()["departments"], _area(typed)
    code = typed.strip().upper().zfill(2)
    for number, (name, _) in departments.items():
        if code == number or key == _area(name):
            return cast(str, number)
    raise ValueError(
        f"{typed} is not a French department. Use a number such as 33 or 2A, or a name such as "
        "Gironde"
    )


@dataclass(frozen=True, slots=True)
class _Place:
    """What a person means by a town. A district or a postal code can be typed with it."""

    key: str
    codes: tuple[str, ...] = ()
    department: str | None = None


def _ordinal(word: str) -> int | None:
    """8 from 8, 8e, 8eme, 8th, viii or viiie."""
    if found := re.fullmatch(r"(\d{1,3})(?:er|e|eme|ieme|st|nd|rd|th)?", word):
        return int(found[1])
    roman = word if word in _ROMAN else re.sub(r"(er|e|eme)$", "", word)
    return _ROMAN.index(roman) + 1 if roman in _ROMAN else None


def _place(town: str) -> _Place:
    text = _fold(re.sub(r"\s*[,(]\s*france\)?\s*$", "", town, flags=re.IGNORECASE))
    codes = re.findall(r"\b\d{5}\b", text)
    text = re.sub(r"\b\d{5}\b", " ", text)
    words = re.sub(r"\b(\d+) (?=(?:er|e|eme|th)\b)", r"\1", text).split()
    words = [_ENGLISH_TOWNS.get(word, word) for word in words]
    city = next((name for name in _DISTRICTS if name in words), "")
    rest = [w for w in words if w not in (city, "cedex", "arrondissement", "district", "de")]
    number = _ordinal(rest[0]) if len(rest) == 1 else None
    if city and (number is not None or not rest):
        first, last = _DISTRICTS[city]
        if number is not None and number * 1_000 != first:
            if not 1 <= number <= last:
                raise ValueError(f"{city.title()} has the districts 1 to {last}, not {number}")
            codes.append(str(first + number))
        codes = [code for code in dict.fromkeys(codes) if code != str(first)]
        if "75016" in codes:
            codes.append("75116")
        return _Place("" if codes else city, tuple(codes))
    department = None
    if "cedex" not in words and (found := re.search(r" (\d+|2[ab])\s*$", text)):
        department = _department(found[1])
        text = text[: found.start()]
    return _Place(_town_key(text), tuple(codes), department)


def _real_town(value: str | None) -> str | None:
    if value is not None and not ((place := _place(value)).key or place.codes):
        raise ValueError("Give the name of a town. A number goes in postal_code or department")
    return value


def _has_letters(value: str | None) -> str | None:
    if value is not None and not _fold(value):
        raise ValueError("Use at least one letter or digit")
    return value


_EVENT_HELP = (
    "opened is a new business. sold is a shop or business that changed hands. insolvency is a "
    "case that just opened, also after a plan failed. liquidation is any order to wind up through "
    "the court. insolvency_any adds plans, claims lists, appeals and case endings. closed is "
    "struck off. dissolved is a decision to wind up. changed covers managers, address, name and "
    "capital. moved_in is a company that came from another court district or took over a "
    "business. merger is a planned merger or split. Leave it out for every kind."
)
_Events = Annotated[list[Event], Field(min_length=1, max_length=13)]


class NoticeSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    events: Event | _Events | None = Field(
        default=None, description=_EVENT_HELP + " A list finds any of them."
    )
    trade: str | None = Field(
        default=None,
        min_length=3,
        max_length=60,
        description=(
            "Kind of business in English, such as restaurant, bakery, hairdresser, garage, builder "
            "or shop. Any other word is searched as typed, so use French for those."
        ),
    )
    name: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description="Company name, as buyer, seller or subject. Accents and capitals do not count.",
    )
    town: str | None = Field(
        default=None,
        min_length=1,
        max_length=60,
        description=(
            "Town of the company or the business, such as Lyon, St Etienne, Paris 8 or 75008 Paris."
        ),
    )
    postal_code: str | None = Field(
        default=None, pattern=r"^\d{5}$", description="French postal code, such as 69001."
    )
    department: str | None = Field(
        default=None,
        max_length=40,
        description="Department number or name, such as 33 or Gironde. It is that of the court.",
    )
    region: str | None = Field(
        default=None, max_length=40, description="Region name, such as Bretagne or Occitanie."
    )
    words: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description=(
            "Words anywhere in the notice, such as a shop sign, a liquidator or a street. All must "
            "be there."
        ),
    )
    since: date | None = Field(
        default=None, description="Published on or after this date. Notices start in 2008."
    )
    until: date | None = Field(default=None, description="Published on or before this date.")
    companies_only: bool = Field(
        default=False,
        description=(
            "Leave out notices about a sole trader, who is a private person. The seller in a sale "
            "can still be one."
        ),
    )
    limit: int = Field(default=20, ge=1, le=100, description="How many notices to return.")
    offset: int = Field(
        default=0, ge=0, le=9_900, description="How many of the newest notices to skip."
    )

    _letters = field_validator("trade", "name", "words")(_has_letters)
    _town = field_validator("town")(_real_town)

    @field_validator("department")
    @classmethod
    def _known_department(cls, value: str | None) -> str | None:
        return _department(value) if value else None

    @field_validator("region")
    @classmethod
    def _known_region(cls, value: str | None) -> str | None:
        if value and _area(value) not in _regions():
            raise ValueError("Use one of these regions: " + ", ".join(sorted(_regions().values())))
        return _regions()[_area(value)] if value else None

    @model_validator(mode="after")
    def _check(self) -> NoticeSearch:
        if self.since and self.until and self.since > self.until:
            raise ValueError("since is after until")
        if not any((self.events, self.trade, self.name, self.town, self.postal_code, self.words)):
            if not (self.department or self.region):
                raise ValueError("Give an event, a trade, a name, a place or some words")
        return self


class CompanyGet(BaseModel, extra="forbid", str_strip_whitespace=True):
    siren: str = Field(
        max_length=25,
        description=(
            "The 9-digit SIREN, with or without spaces. A 14-digit SIRET or a French VAT number "
            "also works. notices.search returns it for a name."
        ),
    )
    events: Event | _Events | None = Field(
        default=None, description="Only these kinds of notice. The names are as in notices.search."
    )
    oldest_first: bool = Field(
        default=False, description="Start with the oldest notice instead of the newest."
    )
    limit: int = Field(default=50, ge=1, le=100, description="How many notices to return.")
    offset: int = Field(default=0, ge=0, le=9_900, description="How many notices to skip.")

    @field_validator("siren")
    @classmethod
    def _nine_digits(cls, value: str) -> str:
        text = re.sub(r"[\s.-]", "", value.upper())
        if found := re.fullmatch(r"(?:FR[0-9A-Z]{2})?(\d{9})(?:\d{5})?", text):
            return found[1]
        raise ValueError("A SIREN has 9 digits. Find it with notices.search and a name")


def _event_filter(events: Event | list[Event] | None) -> str | None:
    listed = events if isinstance(events, list) else [events] if events else []
    return _any(_EVENTS[event] for event in listed) if listed else None


def _filters(options: NoticeSearch) -> dict[str, str]:
    """The query for each option, by option name. The town is added later."""
    text = ("listeetablissements", "listepersonnes")
    words = re.findall(r"[\w']+", (options.words or "").replace("’", "'"))
    events = _event_filter(options.events)
    found = {
        "events": f'{events} and not typeavis = "annulation"' if events else None,
        "trade": _like(text, _trade(options.trade)[1]) if options.trade else None,
        "name": _name_query(options.name) if options.name else None,
        "postal_code": f'cp like "{options.postal_code}"' if options.postal_code else None,
        "department": f'numerodepartement = "{options.department}"' if options.department else None,
        "region": f'region_nom_officiel = "{options.region}"' if options.region else None,
        "words": " and ".join(_like(_TEXTS, (word,)) for word in words),
        "since": f"dateparution >= date'{options.since}'" if options.since else None,
        "until": f"dateparution <= date'{options.until}'" if options.until else None,
        "companies_only": 'not listepersonnes like "pp"' if options.companies_only else None,
    }
    return {name: query for name, query in found.items() if query}


def _where(filters: Mapping[str, str]) -> str:
    return " and ".join(filters.values())


def _town_like(key: str) -> str:
    """The portal drops the l of L'Isle, so a single letter cannot be searched."""
    words = " ".join(word for word in key.split() if len(word) > 1) or key
    short = re.sub(r"\bsaint(e?)\b", r"st\1", words)
    return _like(("ville",), dict.fromkeys((words, short)))


def _in_town(towns: str, key: str) -> bool:
    return any(_town_key(town) == key for town in towns.split(","))


def _moment(day: JsonValue) -> datetime | None:
    try:
        return datetime.fromisoformat(str(day)).replace(tzinfo=UTC)
    except ValueError:
        return None


@dataclass(frozen=True, slots=True)
class _Towns:
    query: str
    mine: list[Facts]
    others: list[Facts]
    whole: bool

    @staticmethod
    def listed(rows: Iterable[Facts], limit: int = 8) -> list[JsonValue]:
        return [
            _filled(
                town=_repair(_say(row["ville"])),
                department=row["numerodepartement"],
                notices=row["n"],
            )
            for row in [*rows][:limit]
        ]

    def note(self, typed: str) -> str:
        """Warn when the name fits several towns, or when a longer name is the likely one."""
        note = ""
        if not self.whole:
            note += "Many towns share this word, so the total can hold a few others. "
        if self.others and not self.mine:
            return (
                f"No notice names a town called exactly {typed}. other_towns_left_out lists towns "
                "that share its words. Ask again with one of them. "
            )
        mine, others = (
            sum(cast(int, row["n"]) for row in rows) for rows in (self.mine, self.others)
        )
        if others > mine:
            note += "A town with a longer name has more notices. See other_towns_left_out. "
        sizes = Counter[JsonValue]()
        for row in self.mine:
            sizes[row["numerodepartement"]] += cast(int, row["n"])
        if len(top := sizes.most_common(2)) == 2 and top[1][1] * 10 >= top[0][1]:
            note += (
                f"The notices named {typed} come from courts in several departments, mostly "
                f"{top[0][0]} and {top[1][0]}. Set department to pick one. "
            )
        return note


def _unread() -> UpstreamError:
    return UpstreamError(
        "BODACC sent an answer that could not be read, so it is not evidence that no notice exists"
    )


def _total(reply: Facts) -> int:
    total = reply.get("total_count")
    if not isinstance(total, int):
        raise _unread()
    return total


class FranceNoticesAdapter(SourceAdapter):
    provider_id = "france-bodacc"

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"notices.search", "companies.get"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="French Company Notices (BODACC)",
            description=(
                "Find French companies that opened, were sold, became insolvent, "
                "changed or closed, with buyers, prices, liquidators and dates since 2008."
            ),
            homepage=_HOME,
            license="Licence Ouverte 2.0 (etalab-2.0)",
            attribution="Direction de l'information légale et administrative (DILA), BODACC",
            capabilities=(
                CapabilityDescriptor(
                    id="notices.search",
                    summary=(
                        "Which French businesses in this town or department opened, closed, were "
                        "sold or became insolvent, who bought them, and which liquidator or "
                        "administrator handles the case?"
                    ),
                    input_model=NoticeSearch,
                ),
                CapabilityDescriptor(
                    id="companies.get",
                    summary=(
                        "What happened to this French company? Shows its dated official notices by "
                        "SIREN, such as its start, sales, insolvency, managers, accounts and "
                        "closing."
                    ),
                    input_model=CompanyGet,
                ),
            ),
        )

    async def _query(self, **params: str | int) -> Facts:
        result = await self._http.get(
            _RECORDS, params=params, allowed_hosts=ALLOWED_HOSTS, timeout_seconds=_TIMEOUT_SECONDS
        )
        ensure_success(result, provider=self.provider_id)
        reply = as_object(result.json())
        if not isinstance(reply.get("results"), list):
            raise _unread()
        return reply

    async def _rows(self, **params: str | int) -> list[Facts]:
        return [as_object(row) for row in as_list((await self._query(**params))["results"])]

    async def _count(self, filters: Mapping[str, str]) -> int:
        reply = await self._query(where=_where(filters), select="id", limit=1)
        return _total(reply)

    async def _latest(self) -> str:
        """The day of the newest issue. The license asks for the date of the data."""
        rows = await self._rows(select="max(dateparution) as last", limit=1)
        if not rows or not rows[0].get("last"):
            raise _unread()
        return _say(rows[0]["last"])[:10]

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "notices.search" and isinstance(options, NoticeSearch):
            return await self._search(options)
        if capability_id == "companies.get" and isinstance(options, CompanyGet):
            return await self._get(options)
        raise UpstreamError(f"{self.provider_id} has no {capability_id}")

    def _filing(self, notice: Facts) -> Filing:
        accounts = as_object(notice.get("accounts", {}))
        parties = _entries(notice, "parties")
        return Filing(
            id=f"{self.provider_id}:{notice['notice_id']}",
            provider=self.provider_id,
            title=f"{notice.get('name') or 'Company not named'}: {notice['event']}",
            summary=str(notice["summary"]),
            url=cast(str | None, notice.get("url")),
            identifiers={"siren": str(parties[0]["siren"])}
            if parties and "siren" in parties[0]
            else {},
            published_at=_moment(notice.get("published_on")),
            entity_name=str(notice.get("name") or "Company not named"),
            form_type=str(notice["kind"]),
            filed_at=_moment(notice.get("published_on")),
            period_end=_moment(accounts.get("year_end")),
            accession_number=str(notice["notice_id"]),
            attributes=notice,
        )

    # notices.search

    async def _towns(self, filters: Mapping[str, str], key: str) -> _Towns:
        """Which spellings are this town, and which other towns share its words."""
        like = _town_like(key)
        rows = await self._rows(
            select="ville, numerodepartement, count(*) as n",
            where=_where({**filters, "town": like}),
            group_by="ville, numerodepartement",
            order_by="n desc",
            limit=_MAX_TOWNS,
        )
        mine = [row for row in rows if _in_town(_repair(_say(row["ville"])), key)]
        others = [row for row in rows if row not in mine]
        names = list(dict.fromkeys(_say(row["ville"]).replace('"', "") for row in others))
        if names:
            listed = ", ".join(f'"{name}"' for name in names[:_MAX_NAMED_TOWNS])
            like = f"{like} and not ville in ({listed})"
        whole = len(rows) < _MAX_TOWNS and len(names) <= _MAX_NAMED_TOWNS
        return _Towns(like, mine, others, whole)

    async def _why_empty(self, filters: Mapping[str, str]) -> str:
        """How many notices there would be without each filter."""
        if len(filters) < 2:
            return "Nothing in the gazette fits. "
        names = [name for name in filters if name != "until" or "since" not in filters]
        dates = ("since", "until")
        counts = await asyncio.gather(
            *(
                self._count(
                    {
                        key: query
                        for key, query in filters.items()
                        if key != name and not (name == "since" and key in dates)
                    }
                    or {"all": "id is not null"}
                )
                for name in names
            )
        )
        lines = [
            f"Without {'dates' if name == 'since' else name} there would be {count:,}."
            for name, count in zip(names, counts, strict=True)
            if count
        ]
        if not lines:
            return "No notice fits, even when any one filter is dropped. Drop two or more. "
        return "No notice fits all filters together. " + " ".join(lines) + " "

    async def _near_names(self, typed: str) -> list[JsonValue]:
        clean = " ".join(re.findall(r"[\w']+", typed.replace("’", "'")))
        rows = await self._rows(
            select="commercant, count(*) as n",
            where=f'search(commercant, "{clean}")',
            group_by="commercant",
            order_by="n desc",
            limit=8,
        )
        return [_repair(_say(row["commercant"])) for row in rows if row.get("commercant")]

    async def _search(self, options: NoticeSearch) -> AdapterResult:
        filters, note, extra = _filters(options), "", Facts()
        place = _place(options.town) if options.town else _Place("")
        key, codes = place.key, place.codes
        if codes:
            filters["postal_code" if key else "town"] = _like(("cp",), codes)
        if place.department and not options.department:
            filters["department"] = f'numerodepartement = "{place.department}"'
            note += f"The number in town was read as department {place.department}. "
        if key:
            towns = await self._towns(filters, key)
            filters["town"] = towns.query
            note += towns.note(options.town or "")
            if towns.others:
                extra["other_towns_left_out"] = towns.listed(towns.others)
            if towns.others and not towns.mine:
                return self._answer(options, [], 0, await if_read(self._latest()), extra, note)
        if options.postal_code:
            codes = (options.postal_code,)
        reply, latest = await asyncio.gather(
            self._query(
                where=_where(filters),
                order_by=_NEWEST,
                limit=options.limit,
                offset=options.offset,
            ),
            if_read(self._latest()),
        )
        total = _total(reply)
        rows = [as_object(row) for row in as_list(reply["results"])]
        read = len(rows)
        if key:
            rows = [row for row in rows if _in_town(_repair(_say(row.get("ville"))), key)]
        notices = [_notice(row) for row in rows]
        for notice in notices:
            self._mark(notice, options, key, codes)
        if away := sum(notice.get("town_found_in") == _BUYER_ONLY for notice in notices):
            note += (
                f"In {away} of the sales on this page only the buyer has an address in this place, "
                "and the business is elsewhere. See town_found_in. "
            )
        if not total:
            note += await self._why_empty(filters)
            if options.name and (similar := await self._near_names(options.name)):
                extra["near_names"] = similar
                note += "near_names lists similar names in the gazette. "
            elif options.name:
                note += "No similar name was found. Check the spelling or try the words apart. "
            if options.name:
                note += "A shop sign can differ from the company name, so try it in words. "
        elif not read:
            note += "The offset is past the last notice. "
        note += self._hints(options, total)
        return self._answer(options, notices, total, latest, extra, note, read=read)

    @staticmethod
    def _mark(notice: Facts, options: NoticeSearch, key: str, codes: Sequence[str]) -> None:
        """Say where the trade and the town were found, as both can sit in a side detail."""
        businesses, parties = _entries(notice, "businesses"), _entries(notice, "parties")
        if options.trade:
            phrases = _trade(options.trade)[1]
            places = {
                "activity": [item.get("activity") for item in (*businesses, *parties)],
                "name or sign": [
                    item.get(field)
                    for item in (*businesses, *parties)
                    for field in ("name", "trades_as", "shop_sign", "name_in_use")
                ],
            }
            notice["trade_found_in"] = [
                place
                for place, texts in places.items()
                if any(
                    set(phrase.split()) <= set(_fold(_say(text)).split())
                    for text in texts
                    for phrase in phrases
                )
            ] or ["other text, such as an address"]
        if (key or codes) and businesses and notice["kind"] == "sold":
            here = any(
                (not key or _in_town(str(item.get("town", "")), key))
                and (not codes or item.get("postal_code") in codes)
                for item in businesses
            )
            notice["town_found_in"] = "business that was sold" if here else _BUYER_ONLY

    @staticmethod
    def _hints(options: NoticeSearch, total: int) -> str:
        events = options.events if isinstance(options.events, list) else [options.events]
        some = {"changed", "dissolved", None} & set(events)
        note = ""
        if (options.town or options.postal_code) and some:
            note += (
                "About one change notice in six has no address, and about half before 2019, so a "
                "town misses those. Use the department for them. "
            )
        if options.trade and {"closed", "changed", "dissolved", "accounts", None} & set(events):
            note += (
                "Notices of a closing, a change or accounts seldom state the activity, so a trade "
                "finds them mostly by name. "
            )
        if options.trade and not _trade(options.trade)[0]:
            note += (
                "This trade has no French word list, so it was searched as typed. These have one: "
                f"{', '.join(_words()['trades'])}. "
            )
        elif options.trade and total:
            note += (
                "A trade_found_in of other text means the words sit in an address or a side "
                "detail, so check that notice. "
            )
        if options.events:
            note += (
                "Notices that cancel an earlier one are left out here. companies.get shows whether "
                "a notice was cancelled later. "
            )
        if {"insolvency", "liquidation"} & set(events):
            note += "Rulings of an appeal court are only in insolvency_any. "
        if total > 10_000:
            note += "Only the newest 10,000 can be paged. Narrow the dates for the rest. "
        return note

    def _answer(
        self,
        options: NoticeSearch,
        notices: Sequence[Facts],
        total: int,
        latest: str | None,
        extra: Facts,
        note: str,
        *,
        read: int = 0,
    ) -> AdapterResult:
        end = options.offset + read
        if options.trade:
            extra["trade_words"] = [*_trade(options.trade)[1]]
        data: Facts = {
            "notices": [*notices],
            "count": len(notices),
            "total": total,
            **extra,
            "data_through": latest,
            "note": note + ("" if latest else _NO_DAY) + _NOTE,
        }
        return AdapterResult(
            data=data,
            primitives=[self._filing(notice) for notice in notices],
            source_urls=[_HOME, _RECORDS],
            page=Page(
                total=total, next_cursor=str(end) if read and end < min(total, 9_901) else None
            ),
            cache_ttl_seconds=_CACHE_SECONDS,
        )

    # companies.get

    async def _get(self, options: CompanyGet) -> AdapterResult:
        # A craft trader can have the number in the text only, written in groups of three.
        spaced = " ".join(re.findall(r"\d{3}", options.siren))
        mine = {
            "siren": f'(registre = "{options.siren}" or '
            f'(registre is null and listepersonnes like "{spaced}"))'
        }
        filters = dict(mine)
        if events := _event_filter(options.events):
            filters["events"] = events
        reply, kinds, latest = await asyncio.gather(
            self._query(
                where=_where(filters),
                order_by="dateparution asc, id asc" if options.oldest_first else _NEWEST,
                limit=options.limit,
                offset=options.offset,
            ),
            if_read(
                self._rows(
                    select="familleavis, count(*) as n, min(dateparution) as a, "
                    "max(dateparution) as b",
                    where=_where(mine),
                    group_by="familleavis",
                    limit=20,
                )
            ),
            if_read(self._latest()),
        )
        total = _total(reply)
        if kinds is None and not total:
            raise _unread()  # Without the counts, no notice of these kinds is no answer.
        notices = [_notice(as_object(row)) for row in as_list(reply["results"])]
        later = {
            str(as_object(notice["earlier_notice"]).get("notice_id")): notice
            for notice in notices
            if "earlier_notice" in notice
        }
        for notice in notices:
            roles = [
                party["role"]
                for party in _entries(notice, "parties")
                if party.get("siren") == options.siren
            ]
            notice["role_of_company"] = roles[0] if roles else "named in the notice"
            if after := later.get(str(notice["notice_id"])):
                word = "cancelled" if "cancels" in str(after.get("notice_type")) else "corrected"
                notice[f"{word}_by"] = after["notice_id"]
                notice["summary"] = f"{notice['summary']}. {word.capitalize()} by a later notice"
        company = self._company(options, notices)
        company["notices_by_kind"] = (
            None
            if kinds is None
            else [
                {
                    "kind": "sold or merger"
                    if row["familleavis"] == "vente"
                    else _KINDS.get(_say(row["familleavis"]), _UNREADABLE)[0],
                    "kind_fr": row["familleavis"],
                    "count": row["n"],
                    "first": _say(row["a"])[:10],
                    "last": _say(row["b"])[:10],
                }
                for row in sorted(kinds, key=lambda row: _say(row["b"]), reverse=True)
            ]
        )
        end = options.offset + len(notices)
        data: Facts = {
            "company": company,
            "notices": [*notices],
            "count": len(notices),
            "total": total,
            "data_through": latest,
            "note": self._company_note(options, kinds != [], len(notices), total)
            + ("The counts by kind could not be read just now. " if kinds is None else "")
            + ("" if latest else _NO_DAY)
            + _NO_NUMBER
            + _NOTE,
        }
        items: list[Primitive] = [self._filing(notice) for notice in notices]
        if notices:
            items.insert(0, self._organization(company, notices))
        return AdapterResult(
            data=data,
            primitives=items,
            source_urls=[_HOME, _RECORDS],
            page=Page(
                total=total,
                next_cursor=str(end) if notices and end < min(total, 9_901) else None,
            ),
            cache_ttl_seconds=_CACHE_SECONDS,
        )

    @staticmethod
    def _company(options: CompanyGet, notices: Sequence[Facts]) -> Facts:
        """The newest value of each fact, and the last step of an insolvency."""
        company: Facts = {"siren": options.siren}
        newest = notices[::-1] if options.oldest_first else notices
        names: dict[JsonValue, None] = {}
        for notice in newest:
            for party in _entries(notice, "parties"):
                if party.get("siren") != options.siren:
                    continue
                names[party.get("name")] = None
                for field, value in party.items():
                    company.setdefault(field, value)
            void = notice.get("notice_type") == _CANCELS or "cancelled_by" in notice
            if notice["kind"] == "insolvency" and not void:
                case = as_object(notice.get("insolvency", {}))
                step = _filled(
                    step=notice["event"],
                    published_on=notice["published_on"],
                    decided_on=case.get("decided_on"),
                )
                company.setdefault("last_insolvency_step", step)
                if "handled_by" in case:
                    company.setdefault("last_named_by_court", case["handled_by"])
        company.pop("role", None)
        if len(names) > 1:
            company["other_names"] = [name for name in names if name and name != company["name"]]
        return company

    @staticmethod
    def _company_note(options: CompanyGet, known: bool, count: int, total: int) -> str:
        if not known:
            return (
                f"The gazette has no notice for SIREN {options.siren} since 2008. Check the "
                "number. An association, a public body, a self-employed professional or a company "
                "without a filing since then is not in it. "
            )
        if not total:
            return "The company has notices, but none of these kinds. See notices_by_kind. "
        if not count:
            return "The offset is past the last notice. "
        if count < total:
            return (
                f"This page holds {count} of {total} notices, and the facts about the company come "
                "from this page only. "
            )
        return ""

    def _organization(self, company: Facts, notices: Sequence[Facts]) -> Organization:
        newest = max(notices, key=lambda notice: str(notice["published_on"]))
        name = str(company.get("name") or newest.get("name") or company["siren"])
        address = cast(str | None, company.get("address"))
        return Organization(
            id=f"{self.provider_id}:{company['siren']}",
            provider=self.provider_id,
            title=name,
            summary=str(newest["summary"]),
            name=name,
            legal_name=name,
            headquarters=address,
            location=address,
            jurisdiction="FR",
            industry=cast(str | None, company.get("activity")),
            identifiers={"siren": str(company["siren"])},
            url=cast(str | None, newest.get("url")),
            attributes=company,
        )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [FranceNoticesAdapter(settings, http)]
