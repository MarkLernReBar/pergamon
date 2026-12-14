"""Typed lookups for record identifiers a question supplies explicitly.

Three keyless public record shapes are planned, and nothing else:

* one numeric product barcode, read from the food catalog or the cosmetics
  catalog after the question's own vocabulary says which one;
* one public GitHub ``owner/repository`` pair supplied verbatim, read for its
  repository metadata (no authentication, no profile search, no code search);
* one or more four-letter ICAO station codes supplied verbatim, read for the
  current METAR observation only (no forecast, no operational advice).

Every accepted request names the identifier itself.  The module never resolves a
name to a code, guesses a repository owner, reads an arbitrary URL, or infers a
private record, and it declines aviation-advice questions instead of answering
them.
"""

from __future__ import annotations

import re
from typing import Literal

from pergamon.intents import Route, call, locations

IdentifierKind = Literal["product_barcode", "repository", "metar_station", "app_rating", "app"]

_BARCODE_NOUN = re.compile(
    r"\b(?:bar\s?codes?|upc(?:-?[ae])?|ean(?:-?(?:8|13|14))?|gtin(?:-?\d{1,2})?|"
    r"item (?:code|number)|product code)\b",
    re.I,
)
# An identifier is a standalone run of digits, not part of a longer token or decimal.
_BARCODE = re.compile(r"(?<![\w.])([0-9]{8,14})(?!\w|\.\d)")
_BARE_BARCODE = re.compile(r"\d{12,14}[?.]?")
# Barcodes already reserved by other identifier systems, and personal numbers.
_OTHER_IDENTIFIER = re.compile(
    r"\b(?:isbn|issn|doi|cik|lei|npi|imei|vin|ssn|social security|passport)\b", re.I
)
_PERSONAL_IDENTIFIER = re.compile(
    r"\b(?:my|our|employee|badge|order|invoice|receipt|tracking|serial|phone|telephone|"
    r"prescription|patient|medical|student|loyalty)\b",
    re.I,
)
_FOOD = re.compile(
    r"\b(?:food|foods|grocer(?:y|ies)|nutrition|calories?|allergens?|edible|eat|eating|"
    r"drink|beverage|snack|cereal|soda|juice|dairy)\b",
    re.I,
)
_COSMETIC = re.compile(
    r"\b(?:cosmetics?|beauty|skincare|skin care|makeup|make-up|shampoo|conditioner|lotion|"
    r"deodorant|perfume|fragrance|toothpaste|sun(?:screen|block)|personal[- ]care|hygiene|"
    r"mascara|lipstick|nail polish|shaving|cleanser|moisturi[sz]er)\b",
    re.I,
)

_URL = re.compile(r"://|\bgit@|\bssh:\b", re.I)
_GITHUB = re.compile(r"\bgit\s?hub\b", re.I)
_REPOSITORY_WORD = re.compile(
    r"\b(?:repos?|repositor(?:y|ies)|codebase|code base|source tree)\b", re.I
)
_REPOSITORY_METADATA = re.compile(
    r"\b(?:stars?|starred|forks?|watchers?|licen[cs]es?|topics?|default branch|languages?|"
    r"open issues|issue count|archived|visibilit(?:y|ies)|created|updated|pushed)\b",
    re.I,
)
_REPOSITORY_UNSERVED = re.compile(
    r"\b(?:commit(?:s| history)?|latest commit|pull requests?|(?:issue|pr) #|readme|"
    r"file contents?|source files?|raw file|contributors?|releases?|workflows?|"
    r"github actions?|branches? list|tags? list)\b",
    re.I,
)
_REPOSITORY_PRIVATE = re.compile(
    r"\bprivate\b.*\b(?:my|our|access|token|credential|log ?in|authenticat\w*)\b"
    r"|\b(?:my|our|access to|token|credential|log ?in|authenticat\w*)\b.*\bprivate\b",
    re.I,
)
_PROFILE = re.compile(r"\b(?:user|profile|account|who is|who's|organisation|organization)\b", re.I)
_GITHUB_ACCOUNT = re.compile(r"\bgithub\b", re.I)
_PAIR = re.compile(
    r"(?<![\w./:@-])([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9][A-Za-z0-9._-]{0,99})"
    r"(?![\w/-])"
)
_NOT_A_PAIR_PART = frozenset(
    {
        "a",
        "an",
        "and",
        "as",
        "at",
        "for",
        "from",
        "in",
        "is",
        "it",
        "of",
        "on",
        "or",
        "per",
        "the",
        "to",
        "via",
        "vs",
        "with",
    }
)

_AVIATION = re.compile(
    r"\b(?:metars?|aviation|airport|aerodrome|airfield|flight|flying|fly|pilot|aircraft)\b",
    re.I,
)
_CONDITIONS = re.compile(
    r"\b(?:weather|conditions?|observations?|reports?|winds?|visibility|ceiling|"
    r"temperature|metars?)\b",
    re.I,
)
_ADVICE = re.compile(
    r"\b(?:safe|safely|safety|advis\w*|recommend\w*|go/no-go|should (?:i|we|they|he|she)|"
    r"delay|cancel)\b",
    re.I,
)
_NOT_CURRENT = re.compile(
    r"\b(?:forecast|taf|yesterday|tomorrow|last (?:night|week|month)|historical|archive|"
    r"trend|climate)\b",
    re.I,
)
_STATION = re.compile(r"\b[A-Z]{4}\b")
_NOT_STATION = frozenset(
    {
        "ASOS",
        "ATIS",
        "AWOS",
        "FAA",
        "GMT",
        "ICAO",
        "IFR",
        "LIFR",
        "METAR",
        "MVFR",
        "NASA",
        "NOAA",
        "NWS",
        "SPECI",
        "TAF",
        "UTC",
        "VFR",
        "ZULU",
    }
)


class CodeQuery(Route):
    """A typed identifier read; ``identifier`` is absent on clarify/refusal."""

    identifier: str | None = None
    identifier_kind: IdentifierKind | None = None


def interpret(question: str) -> CodeQuery | None:
    """Plan one typed read for an explicitly supplied identifier, or decline."""
    text = " ".join(question.split())
    if not text:
        return None
    if _URL.search(text):
        return CodeQuery(
            unsupported="Use a record identifier such as owner/repository, a barcode "
            "or an ICAO station code. Arbitrary URLs are not read."
        )
    for handler in (_store_listing, _barcode, _repository, _metar):
        if parsed := handler(text):
            return parsed
    return None


def _store_listing(text: str) -> CodeQuery | None:
    if not re.search(r"\bapp store\b", text, re.I):
        return None
    rating = bool(re.search(r"\b(?:stars?|ratings?|rated)\b", text, re.I))
    ids = set(re.findall(r"\bid\s*(?:is\s+|[:#]\s*)?([1-9]\d{0,14})\b", text, re.I))
    if not rating and not ids:
        return None
    if len(ids) != 1:
        return CodeQuery(clarify="Which numeric app ID and App Store country should I check?")
    stores = set(locations._countries(text))
    stores.update(
        country for country in re.findall(r"\b([A-Z]{2}) (?:Apple )?App Store\b", text)
        if country in locations._COUNTRY_ALIAS.values()
    )
    if len(stores) != 1:
        return CodeQuery(clarify="Which App Store country? The listing varies by storefront.")
    country = stores.pop()
    identifier = ids.pop()
    return CodeQuery(
        identifier=identifier,
        identifier_kind="app_rating" if rating else "app",
        calls=[call("itunes", "apps.get", app_id=int(identifier), country=country)],
        scope=f"App Store listing in {country} for the specified app ID",
        unique=True,
    )


def _barcode(text: str) -> CodeQuery | None:
    if _OTHER_IDENTIFIER.search(text) or _PERSONAL_IDENTIFIER.search(text):
        return None
    codes = set(_BARCODE.findall(text))
    if not codes:
        return None
    if not (_BARCODE_NOUN.search(text) or _BARE_BARCODE.fullmatch(text)):
        return None
    if len(codes) > 1:
        return CodeQuery(clarify="Which single barcode should I read?")
    code = codes.pop()
    food = bool(_FOOD.search(text))
    cosmetic = bool(_COSMETIC.search(text))
    if not cosmetic and re.search(
        r"\b(?:ingredients?|vegetarian|vegan|gluten.free)\b", text, re.I
    ):
        food = True
    if food == cosmetic:
        return CodeQuery(clarify="Which catalog holds this barcode, food products or cosmetics?")
    if food:
        return CodeQuery(
            kind="lookup",
            subject=code,
            identifier=code,
            identifier_kind="product_barcode",
            unique=True,
            scope=f"Open Food Facts record for barcode {code}",
            calls=[call("openfoodfacts", "products.get", barcode=code)],
        )
    return CodeQuery(
        kind="lookup",
        subject=code,
        identifier=code,
        identifier_kind="product_barcode",
        unique=True,
        scope=f"Open Beauty Facts record for barcode {code}",
        calls=[call("openbeautyfacts", "products.get", barcode=code)],
    )


def _pairs(text: str) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for owner, raw in _PAIR.findall(text):
        repo = raw.rstrip(".")
        if not repo or repo.endswith(".."):
            continue
        if owner.rstrip("-").lower() in _NOT_A_PAIR_PART:
            continue
        if repo.lower() in _NOT_A_PAIR_PART:
            continue
        if not any(character.isalpha() for character in owner + repo):
            continue
        found.append((owner, repo))
    return found


def _repository(text: str) -> CodeQuery | None:
    pairs = _pairs(text)
    if not _GITHUB.search(text) and re.search(r"\b(?:Packagist|Composer)\b", text, re.I):
        # PHP package coordinates share the owner/name syntax with GitHub repositories.
        return None
    unserved = bool(_REPOSITORY_UNSERVED.search(text))
    private = bool(_REPOSITORY_PRIVATE.search(text))
    named = bool(_GITHUB.search(text) or _REPOSITORY_WORD.search(text))
    metadata = bool(_REPOSITORY_METADATA.search(text))
    # A lone path-like pair is not evidence of a repository, so it needs either
    # repository vocabulary or a request the module must decline explicitly.
    if not (named or (pairs and (metadata or unserved or private))):
        return None
    if private or re.search(r"\bprivate\b", text, re.I):
        return CodeQuery(
            unsupported="Only public repository metadata is read. Private repository "
            "access would require authentication, which this service does not use."
        )
    if unserved:
        return CodeQuery(
            unsupported="The public repository record carries metadata only. Commits, "
            "files, issues, releases and workflows are not read here."
        )
    if not pairs:
        if _GITHUB_ACCOUNT.search(text) and _PROFILE.search(text):
            return CodeQuery(
                unsupported="Only an exact public repository record is read. User "
                "profiles are not looked up or inferred here."
            )
        if _GITHUB.search(text) or _REPOSITORY_WORD.search(text):
            return CodeQuery(
                clarify="Provide the exact owner and repository as owner/repository."
            )
        return None
    distinct = sorted(set(pairs))
    if len(distinct) > 1:
        return CodeQuery(clarify="Which single owner/repository pair should I read?")
    owner, repo = distinct[0]
    return CodeQuery(
        kind="lookup",
        subject=f"{owner}/{repo}",
        identifier=f"{owner}/{repo}",
        identifier_kind="repository",
        unique=True,
        scope=f"Public GitHub metadata for {owner}/{repo}",
        calls=[call("github", "repos.get", owner=owner, repo=repo)],
    )


def _metar(text: str) -> CodeQuery | None:
    if not (_AVIATION.search(text) and _CONDITIONS.search(text)):
        return None
    if _ADVICE.search(text):
        return CodeQuery(
            unsupported="Current METAR observations can be read, but flight safety, "
            "delay and go/no-go judgements are not given here."
        )
    if _NOT_CURRENT.search(text):
        return CodeQuery(
            unsupported="Only current METAR observations are read; forecasts and past "
            "reports are not available here."
        )
    stations = sorted({match for match in _STATION.findall(text) if match not in _NOT_STATION})
    if not stations:
        return CodeQuery(
            clarify="Which four-letter ICAO station code should I read? Airport names "
            "are not resolved to codes here."
        )
    if len(stations) > 8:
        return CodeQuery(clarify="Which at most eight ICAO station codes should I read?")
    joined = ",".join(stations)
    return CodeQuery(
        kind="lookup",
        subject=joined,
        identifier=joined,
        identifier_kind="metar_station",
        scope=f"Current METAR observations for {joined}",
        calls=[call("aviationweather", "metar.current", stations=joined)],
    )
