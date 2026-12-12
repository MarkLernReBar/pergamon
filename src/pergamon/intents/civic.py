"""Read-only routes for public spending records and municipal data catalogs.

Three families, each bound to a capability that exists in the installed registry:
USAspending prime awards, non-US procurement notices (TED, UK Contracts Finder,
World Bank projects), and open-data catalog search on a named publisher portal.

Nothing here authenticates, posts or writes.  A filter word is emitted only where the
adapter supports it, so a scope string never claims a filter the call does not apply.
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from functools import lru_cache
from urllib.parse import urlsplit

from pydantic import JsonValue

from pergamon.intents import Route, call
from pergamon.providers.portals import Publisher, publishers

_NUMBERS = dict(one=1, two=2, three=3, four=4, five=5, six=6, seven=7, eight=8, nine=9, ten=10)
_COUNT = re.compile(
    r"\b(?:top|first|show|list|find|give|return)(?:\s+(?:me|us))?\s+(\d{1,3}|[a-z]+)\s+"
    r"(?:[a-z-]+\s+){0,2}(?:results?|matches?|awards?|contracts?|grants?|notices?|"
    r"tenders?|datasets?|records?|portals?)\b",
    re.I,
)
_EDGE = frozenset(
    """a an the and or of for to from by in on at about into over under which what who whom
    whose show list find give get tell me us all any some please are is was were be been being
    do does did has have had this that these those there their they them its received receive
    receives awarded award won win wins went go goes given largest biggest top most highest
    lowest recent latest current i we you your our my data open datasets dataset portal
    catalogs catalog published publish provides provide available total totals sum average
    cover covers covering include includes containing contain city cities town county village
    borough""".split()
)
_TEMPORAL = (
    re.compile(
        r"(?i)\s+(?:in|during|since|from|between|for)\s+(?:19|20)\d{2}"
        r"(?:\s*(?:-|–|to|and|through)\s*(?:19|20)\d{2})?\s*$"
    ),
    re.compile(
        r"(?i)\s+(?:over|in|during|for)?\s*(?:the\s+)?(?:last|past|this|next|current)\s+"
        r"(?:\d+\s+)?(?:year|years|month|months|week|weeks|quarter|quarters|fiscal\s+year)\s*$"
    ),
)
_RANKING = re.compile(
    r"(?i)\b(?:which|what|who)\b[\w\s,'-]{0,40}?\b(?:countr(?:y|ies)|agenc(?:y|ies)|states?|"
    r"industr(?:y|ies)|sectors?|recipients?|compan(?:y|ies)|departments?)\b[\w\s,'-]{0,40}?"
    r"\b(?:most|highest|largest|top)\b"
)
_RANKING_LEFT = re.compile(
    r"(?i)\b(?:most|highest|largest|top|countr(?:y|ies)|agenc(?:y|ies)|states?|industr(?:y|ies)|"
    r"sectors?|recipients?|compan(?:y|ies)|departments?)\b"
)
_ADVICE = re.compile(
    r"(?i)\b(?:how\s+(?:do|can|should|to)|apply|applying|application|eligib\w*|qualif\w*|"
    r"register\w*|sign\s*up|deadline|requirements?)\b"
)


def _tidy(value: str) -> str:
    return " ".join(value.replace("’", "'").split()).strip(" \t,;:.?!-\"'“”‘’")


def _count(question: str) -> int | None:
    match = _COUNT.search(question)
    if match is None:
        return None
    raw = match.group(1).casefold()
    if raw.isalpha():
        return _NUMBERS.get(raw)
    return int(raw)


def _edges(value: str) -> str:
    tokens = value.split()
    while tokens and re.sub(r"[^a-z0-9&]", "", tokens[0].casefold()) in _EDGE:
        tokens.pop(0)
    while tokens and re.sub(r"[^a-z0-9&]", "", tokens[-1].casefold()) in _EDGE:
        tokens.pop()
    return " ".join(tokens)


def _phrase(text: str, drop: re.Pattern[str], keys: set[str] | frozenset[str] = frozenset()) -> str:
    """Reduce a question to the search phrase its domain cares about."""
    value = drop.sub(" ", text)
    value = re.sub(
        r"(?is)^.*\b(?:about|covering|regarding|concerning|related\s+to|such\s+as|including|"
        r"named|called|to|for|on)\b\s*",
        "",
        value,
    )
    value = re.sub(r"^\s*\d{1,2}\s+", "", value)
    for _ in range(3):
        for pattern in _TEMPORAL:
            value = pattern.sub(" ", value)
        value = re.sub(r"^(?:the\s+)?(?:city|town|county|village)\s+of\s+", "", value, flags=re.I)
        if keys:
            value = _drop_keys(value, keys)
        value = _edges(value)
    value = _tidy(value)
    if re.fullmatch(r"(?:19|20)\d{2}(?:\s*[-–]\s*(?:19|20)\d{2})?", value):
        return ""
    return value[:200]


def _drop_keys(value: str, keys: set[str] | frozenset[str]) -> str:
    tokens, kept = value.split(), []
    while tokens:
        for size in (3, 2, 1):
            window = _squash("".join(tokens[:size]))
            if window in keys or (window.endswith("s") and window[:-1] in keys):
                tokens = tokens[size:]
                break
        else:
            kept.append(tokens.pop(0))
    return " ".join(kept)


def _squash(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.casefold())


# ------------------------------------------------------------------- federal awards

_AWARDS = re.compile(
    r"(?i)\b(?:federal\s+(?:awards?|contracts?|grants?|spending|procurement|obligations?)|"
    r"usa\s*spending|usaspending|federal\s+funds?|federal\s+money)\b"
)
_AGENCY = re.compile(r"(?i)\bfederal\s+(?:agenc(?:y|ies)|departments?)\b")
_AWARDS_DROP = re.compile(
    r"(?i)\b(?:federal|awards?|contracts?|grants?|spending|procurement|obligations?|obligated|"
    r"recipients?|awardees?|agenc(?:y|ies)|departments?|money|funds?|funding|dollars|"
    r"government|contractors?)\b"
)
_GRANT_CODES = ("02", "03", "04", "05")
_OPPORTUNITY = re.compile(r"(?i)\b(?:opportunit(?:y|ies)|tenders?|bids?|solicitations?|rfps?)\b")


def _awards(question: str) -> Route | None:
    awarded = _AWARDS.search(question) or (
        _AGENCY.search(question) and re.search(r"(?i)\baward(?:ed|s)?\b", question)
    )
    if not awarded or _OPPORTUNITY.search(question) or _ADVICE.search(question):
        return None
    years = sorted({int(value) for value in re.findall(r"\b(?:19|20)\d{2}\b", question)})
    phrase = _phrase(question, _AWARDS_DROP)
    if not phrase:
        return Route(
            clarify="Which recipient, program or keyword should I search federal awards for?",
            kind="awards",
            scope="Federal award search needs a subject",
        )
    if _RANKING.search(question) and _RANKING_LEFT.search(phrase):
        return Route(
            unsupported="USAspending returns individual award records; it does not rank "
            "agencies, states or industries.",
            kind="awards",
            scope="Federal award rankings are not supported",
        )
    options: dict[str, JsonValue] = {"query": phrase}
    label = f"federal prime award records matching {phrase!r}"
    if years:
        options["start_date"] = date(years[0], 1, 1).isoformat()
        before = question[: question.find(str(years[0]))]
        if not re.search(r"(?i)\b(?:since|after|from)\s*$", before):
            options["end_date"] = date(years[-1], 12, 31).isoformat()
        label += f", {years[0]}" + (f"-{years[-1]}" if len(years) > 1 else "")
    if re.search(r"(?i)\bgrants?\b", question):
        options["award_type_codes"] = list(_GRANT_CODES)
        label += " (grant award types)"
    limit = _count(question)
    if limit is not None:
        options["limit"] = min(limit, 100)
    return Route(
        calls=[call("usaspending", "awards.search", **options)],
        kind="awards",
        limit=limit,
        scope=f"USAspending {label}",
    )


# ---------------------------------------------------------------------- procurement

_PROCURE = re.compile(
    r"(?i)\b(?:procurement|tenders?|tendering|contract\s+notices?|contract\s+opportunit(?:y|ies)|"
    r"bid\s+opportunit(?:y|ies)|request\s+for\s+(?:tender|tenders|proposals?)|pre-?qualification|"
    r"contracts\s+finder|tenders\s+electronic\s+daily)\b"
)
_UK = re.compile(
    r"(?i)\b(?:uk|u\.k\.|united\s+kingdom|britain|british|england|scotland|wales|"
    r"northern\s+ireland|contracts\s+finder)\b"
)
_WORLD = re.compile(r"(?i)\b(?:world\s+bank|worldbank|ibrd|ida)\b")
_EU = re.compile(
    r"(?i)\b(?:eu|e\.u\.|european\s+union|europe|european|ted|tenders\s+electronic\s+daily|"
    r"europa|ireland|france|germany|spain|italy|netherlands|belgium|poland|sweden|denmark|"
    r"finland|austria|portugal|greece|czechia|romania|hungary|bulgaria|croatia|slovakia|"
    r"slovenia|lithuania|latvia|estonia|malta|cyprus|luxembourg|norway)\b"
)
_US = re.compile(r"(?i)\b(?:u\.s\.|usa|united\s+states|federal|american)\b")
_ELSEWHERE = re.compile(
    r"(?i)\b(?:canad(?:a|ian)|australi(?:a|an)|india|japan|china|brazil|mexico|singapore|"
    r"south\s+africa|new\s+zealand|saudi|qatar|uae)\b"
)
_PROCURE_DROP = re.compile(
    r"(?i)\b(?:procurement|tenders?|tendering|notices?|notice|contracts?\s+finder|"
    r"tenders?\s+electronic\s+daily|ted|eu|e\.u\.|european\s+union|europe|european|europa|"
    r"world\s+bank|worldbank|uk|u\.k\.|united\s+kingdom|britain|british|england|scotland|"
    r"wales|northern\s+ireland|public|contract|opportunit(?:y|ies)|bid|bids|open|current|"
    r"latest|new|request\s+for\s+proposals?)\b"
)


def _procurement(question: str) -> Route | None:
    if not _PROCURE.search(question):
        return None
    count = _count(question)
    market = None
    for name, pattern in (("uk", _UK), ("world", _WORLD), ("eu", _EU)):
        if pattern.search(question):
            market = name
            break
    if market is None:
        if _ELSEWHERE.search(question):
            return Route(
                unsupported="Procurement notice search covers the EU (TED), the UK "
                "(Contracts Finder) and World Bank projects only.",
                scope="Procurement coverage is EU, UK and World Bank",
            )
        if _US.search(question):
            return Route(
                unsupported="US federal award records are covered (USAspending); US "
                "contract-opportunity notices are not.",
                scope="US procurement notices are not covered",
            )
        return Route(
            clarify="Which market: the EU (TED), the UK (Contracts Finder) or World Bank projects?",
            scope="Procurement search needs a market",
        )
    phrase = _phrase(question, _PROCURE_DROP)
    if not phrase:
        return Route(
            clarify="Which product or service keyword should I search procurement notices for?",
            scope="Procurement search needs a keyword",
        )
    if _RANKING.search(question) and _RANKING_LEFT.search(phrase):
        return Route(
            unsupported="Procurement search returns individual notices; it does not rank "
            "markets by volume.",
            scope="Procurement rankings are not supported",
        )
    if market in ("uk", "world"):
        uk = market == "uk"
        provider = "contracts-finder" if uk else "worldbank-procurement"
        options: dict[str, JsonValue] = {"keyword": phrase} if uk else {"query": phrase}
        options["size" if uk else "rows"] = min(count or 10, 20 if uk else 25)
        label = "UK Contracts Finder" if uk else "World Bank procurement"
        return Route(
            calls=[call(provider, "notices.search", **options)],
            limit=count,
            scope=f"{label} notices matching {phrase!r}",
        )
    options = {"keywords": phrase, "limit": min(count or 10, 20)}
    after = _published_after(question)
    if after is not None:
        options["published_after"] = after
    label = f"EU procurement notices in TED matching {phrase!r} (full-text keywords"
    label += f", published since {after})" if after else ", no country or sector filter)"
    return Route(calls=[call("ted", "notices.search", **options)], limit=count, scope=label)


def _published_after(question: str) -> str | None:
    low = question.casefold()
    days: int | None = None
    if match := re.search(r"\b(?:past|last|previous)\s+(\d{1,3})\s+days?\b", low):
        days = int(match.group(1))
    else:
        days = next(
            (
                span
                for pattern, span in (
                    (r"(?:past|last|previous|this)\s+week\b", 7),
                    (r"(?:past|last|previous|this)\s+month\b", 30),
                    (r"(?:past|last|previous|this)\s+(?:year|12\s+months)\b", 365),
                )
                if re.search(pattern, low)
            ),
            None,
        )
    return None if days is None else (date.today() - timedelta(days=days)).isoformat()


# ---------------------------------------------------------------- municipal datasets

_DATASET = re.compile(
    r"(?i)\b(?:open[\s-]?data|data\s+portals?|datasets?|data\s+catalog(?:ue)?s?)\b"
)
_MUNICIPAL = re.compile(
    r"(?i)\b(?:city|cities|municipal(?:ity|ities)?|county|town|village|borough|"
    r"local\s+government|open[\s-]?data\s+portal)\b"
)
_DATASET_DROP = re.compile(
    r"(?i)\b(?:open[\s-]?data|data\s+portals?|datasets?|data\s+catalog(?:ue)?s?|"
    r"catalogs?|catalogues?|data)\b"
)
# A place is named in a place position, not wherever a word happens to match a host.
_PLACE_AFTER = re.compile(
    r"(?:\b(?:city|town|county)\s+of|\b(?:in|for|from|at|of|by))\s+"
    r"([\w'’.-]+(?:\s+[\w'’.-]+){0,3})",
    re.I,
)
_PLACE_OWNER = re.compile(
    r"([\w'’.-]+(?:\s+[\w'’.-]+){0,3})\s*(?:'s|’s)\s+"
    r"(?:open[\s-]?data|data\s+portals?|datasets?|data\s+catalog(?:ue)?s?)",
    re.I,
)
_PLACE_BEFORE = re.compile(
    r"([A-Z][\w'’.-]*(?:\s+[A-Z][\w'’.-]*){0,3})\s+(?:'s\s+|’s\s+)?"
    r"(?:open[\s-]?data|data\s+portals?|datasets?|data\s+catalog(?:ue)?s?)"
)
_SPAN_LEAD = frozenset(
    """show me the a an which what find list give tell all any its their this that these
    those please search browse view explore check get datasets dataset data open catalog
    portal portals""".split()
)
_SPAN_STOP = frozenset(
    """about and are as at by covering during for from including into list named of on or
    over show that the through to via with within publish publishes providing provides
    offer offers containing related such using available cover covers include includes
    open data datasets dataset catalog portal portals""".split()
)
_HOST_SKIP = frozenset(
    """data catalog catalogue ckan www opendata api open datahub datos donnees dados dati geo
    gis datasets portal opendatasoft explore city search browse query find""".split()
)
_NAME_SKIP = frozenset(
    """open data portal catalog catalogue datasets dataset city of the and for county state
    district region area community national federal government gov official website site
    home page welcome datos dados dati donnees opendata hub platform transparency public
    resources resource repository archive library center centre institute university
    council association foundation authority bureau research development transport health
    ministry regional municipal commons wiki laboratory observatory museum survey reports""".split()
)


@lru_cache(maxsize=1)
def _portal_hosts() -> dict[str, Publisher]:
    """Portal identity when the question names the portal's own host."""
    return {publisher.host: publisher for publisher in publishers()}


@lru_cache(maxsize=1)
def _portal_keys() -> dict[str, tuple[Publisher, bool]]:
    """One identity per key; a portal's own host label outranks a name fragment."""
    # Prefer the primary data host over a secondary dashboard.
    def priority(site: Publisher, host: bool) -> tuple[bool, bool]:
        return (site.host.split(".")[0] in {"data", "opendata"}, host)

    index: dict[str, tuple[Publisher, bool]] = {}
    for publisher in publishers():
        keys: dict[str, bool] = {}
        for label in (urlsplit(publisher.base).hostname or "").split("."):
            if label in _HOST_SKIP or len(label) < 4 or label.isdigit():
                continue
            keys.setdefault(label[6:] if label.startswith("cityof") else label, True)
        words: list[tuple[str, bool]] = []
        for raw in re.findall(r"[A-Za-z0-9]+", publisher.name):
            folded = raw.casefold()
            if folded in _NAME_SKIP or folded.isdigit() or not raw[0].isupper():
                continue
            if len(raw) < 3 or (len(raw) < 4 and not raw.isupper()):
                continue
            words.append((folded, raw.isupper()))
        for size in (3, 2, 1):
            for start in range(len(words) - size + 1):
                joined = "".join(word for word, _ in words[start : start + size])
                if size == 1 and len(joined) < 4 and not words[start][1]:
                    continue
                keys.setdefault(joined, False)
        for key, is_host in keys.items():
            if key not in index or priority(publisher, is_host) > priority(*index[key]):
                index[key] = (publisher, is_host)
    return index


def _spans(question: str) -> list[str]:
    """Spans where the question names a place, earliest first."""
    found: dict[int, str] = {}
    for pattern in (_PLACE_BEFORE, _PLACE_OWNER, _PLACE_AFTER):
        for match in pattern.finditer(question):
            tokens = match.group(1).split()
            while tokens and re.sub(r"[^a-z0-9]", "", tokens[0].casefold()) in _SPAN_LEAD:
                tokens.pop(0)
            if len(tokens) > 2 and tokens[0].casefold() in {"city", "town", "county"}:
                if tokens[1].casefold() == "of":
                    tokens = tokens[2:]
            keep: list[str] = []
            for token in tokens:
                if keep and re.sub(r"[^a-z0-9]", "", token.casefold()) in _SPAN_STOP:
                    break
                keep.append(token)
            if keep and len(_squash(keep[0])) >= 3 and not keep[0].isdigit():
                found.setdefault(match.start(1), " ".join(keep))
    return [found[position] for position in sorted(found)]


def _portal(question: str) -> tuple[Publisher | None, frozenset[str], list[str]]:
    """The single portal this question names, the keys used, or the choices."""
    for token in re.findall(r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", question):
        if publisher := _portal_hosts().get(token.casefold().rstrip(".")):
            labels = token.casefold().rstrip(".").split(".")
            keys = {_squash(token), _squash("".join(labels[1:]))}
            return publisher, frozenset(keys | {_squash(label) for label in labels}), []
    matches: dict[str, tuple[tuple[int, int, bool], Publisher]] = {}
    used: dict[str, set[str]] = {}
    for order, span in enumerate(_spans(question)):
        tokens = [_squash(token) for token in re.findall(r"[A-Za-z0-9&'’-]+", span)]
        for start in range(len(tokens)):
            window = ""
            for size in range(1, 4):
                if start + size > len(tokens):
                    break
                window += tokens[start + size - 1]
                if len(window) < 3 or window not in _portal_keys():
                    continue
                publisher, is_host = _portal_keys()[window]
                used.setdefault(publisher.id, set()).add(window)
                rank = (-order, len(window), is_host)
                if publisher.id not in matches or rank > matches[publisher.id][0]:
                    matches[publisher.id] = (rank, publisher)
    if not matches:
        return None, frozenset(), []
    top = max(rank for rank, _ in matches.values())
    winners = [publisher for rank, publisher in matches.values() if rank == top]
    if len(winners) > 1:
        return None, frozenset(), sorted(publisher.name for publisher in winners)[:3]
    publisher = winners[0]
    return publisher, frozenset(used[publisher.id]), []


def _datasets(question: str) -> Route | None:
    if not _DATASET.search(question):
        return None
    repo = re.search(
        r"\b(harvard dataverse|research repository|zenodo|arcgis(?: online)?)\b", question, re.I
    )
    if repo:
        name = repo.group().casefold()
        target = (
            ("harvarddataverse", "datasets.search")
            if name.startswith("harvard")
            else (
                ("arcgis", "catalog.search")
                if name.startswith("arcgis")
                else ("zenodo", "records.search")
            )
        )
        match = re.search(r"\b(?:about|for|on)\s+(.+)", question, re.I)
        if not match:
            return Route(clarify="What dataset topic should I search for?")
        subject = re.sub(r"(?i)\s+datasets?$", "", match[1].strip(" .?!"))
        return Route(
            calls=[call(*target, query=subject)], scope=f"Dataset metadata from {target[0]}"
        )
    publisher, keys, choices = _portal(question)
    if publisher is None and choices:
        return Route(
            clarify=f"Which open-data portal: {'; '.join(choices)}?",
            kind="dataset",
            scope="Named open-data portal choice",
        )
    if publisher is None:
        if spans := _spans(question):
            return Route(
                unsupported=f"This registry has no open-data portal for {spans[0]!r}; catalog "
                "search covers registered publishers only.",
                kind="dataset",
                scope=f"No registered portal for {spans[0]}",
            )
        if not _MUNICIPAL.search(question):
            return None
        return Route(
            clarify="Which city's or publisher's open-data portal should I search?",
            kind="dataset",
            scope="Dataset catalog search needs a portal",
        )
    phrase = _phrase(question, _DATASET_DROP, set(keys))
    options: dict[str, JsonValue] = {}
    if phrase:
        options["query"] = phrase
    limit = _count(question)
    if limit is not None:
        options["limit"] = min(limit, 25)
    host = urlsplit(publisher.base).hostname
    label = f"dataset catalog search in {publisher.name} ({host})"
    label += f" for {phrase!r}" if phrase else " (browse the catalog)"
    return Route(
        calls=[call(publisher.id, "datasets.search", **options)],
        kind="dataset",
        limit=limit,
        scope=label,
    )


_HANDLERS = (_awards, _procurement, _datasets)
_OTHER_DOMAIN = re.compile(
    r"(?i)\b(?:fdic|ncua|licen[cs]e[sd]?\b(?!\s+plates?)|licensing|jobs?\s+(?:postings?|openings?|board)|"
    r"vacanc(?:y|ies)|hiring|salar(?:y|ies)|stock\s+price|share\s+price|ein|cik|lei|"
    r"papers?|articles?|journals?|theses|thesis)\b"
)


def interpret(question: str) -> Route | None:
    """Route one raw English question, or return None for another domain."""
    if not question or len(question) > 300:
        return None
    text = _tidy(question)
    if not text or "://" in question or _OTHER_DOMAIN.search(text):
        return None
    for handler in _HANDLERS:
        route = handler(text)
        if route is not None:
            return route
    return None
