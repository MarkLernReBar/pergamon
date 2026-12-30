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
# USAspending moved most grants to the F codes in fiscal year 2026.
_GRANT_CODES = ("02", "03", "04", "05", "F001", "F002")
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
_OUTPUT_DATASET = re.compile(
    r"(?i)\s+(?:(?:and\s+)?(?:deliver|return|export|save|produce|compile)\s+"
    r"(?:(?:it|them|the (?:result|record)s?)\s+)?(?:as\s+)?|(?:as|into)\s+)"
    r"(?:a\s+)?(?:(?:single|deduplicated|deduped|cited|structured|csv|json)\s+)*dataset\b"
)
# "The postal dataset puts it there" names a source inside another question. A catalog request
# has the dataset as its object, followed by a connector, a topic or nothing.
_SOURCE_SUBJECT = re.compile(
    r"(?i:\b(?:the|that|this|its|their)\s+(?:[\w'-]+\s+){0,2}?data\s?set)\s+([a-z]+)\b"
)
_MUNICIPAL = re.compile(
    r"(?i)\b(?:city|cities|municipal(?:ity|ities)?|county|town|village|borough|"
    r"local\s+government|open[\s-]?data\s+portal)\b"
)
# Catalog vocabulary is punctuation around the subject, never part of it.
_DATASET_WORDS = frozenset(
    "data open datasets dataset portal portals catalog catalogue catalogs catalogues".split()
)
_PLACE_WORDS = frozenset(
    "city cities town towns county counties village borough district municipal municipality "
    "council councils state government".split()
)
_ADJECTIVE_WORDS = frozenset("public official available downloadable free".split())
# A question names the portal before or after the subject; the rest is command grammar.
_COMMAND_WORDS = frozenset(
    """show list find get give tell search look browse view explore check display return pull read
    query which what where who whom whose me us we i you please can could would should may
    might do does did is are was were be been being have has had there here the a an this
    that these those its their his her our my your all any some from of for on in at to
    about covering regarding concerning related such including into over by via with named
    called publish publishes published provide provides provided contain contains containing
    include includes covers cover hold holds present presents offer offers offered
    files file mention mentions""".split()
)
_CONNECT_WORDS = frozenset(
    "and or with plus also using via that which in on for of to from by at about into over "
    "under as per".split()
)
_TRAILING = frozenset(
    """the a an all any some me us please published available public official list does do are is
    information info details""".split()
)
# Trailing removal stays noun-shaped so a subject like "land cover" keeps its head word.
_TRAIL_WORDS = _CONNECT_WORDS | _DATASET_WORDS | _PLACE_WORDS | _TRAILING
_FILLER_ONLY = frozenset(
    """information info details public official available new recent latest current free
    some any all data open catalog rows row records record entries entry observations
    points values""".split()
)
_ROWS = re.compile(r"(?i)\b(?:rows?|records?|entries|observations|data\s?points|raw\s+data)\b")

# A proper-noun run is a name; these lowercase words may sit inside one.
_NAME_CONNECTORS = frozenset(
    "of the de la le du des del da dos das e y et van von der den di el lo al".split()
)
# Host labels that name portal machinery rather than the publisher.
_HOST_SKIP = frozenset(
    """data catalog catalogue ckan www opendata api open datahub dashboard datos donnees
    dados dati geo gis datasets portal opendatasoft explore city search browse query
    find""".split()
)
_NAME_SKIP = frozenset(
    """open data portal catalog catalogue datasets dataset city of the and for county state
    district region area community national federal government gov official website site
    home page welcome datos dados dati donnees opendata hub platform transparency public
    resources resource repository archive library center centre institute university
    council association foundation authority bureau research development transport health
    ministry regional municipal commons wiki laboratory observatory museum survey reports""".split()
)
# Top-level suffixes carry no publisher identity of their own.
_SUFFIX = frozenset(
    """gov gob gouv go org com net edu mil int us uk gb au ca nz fr de es it nl be ch at dk
    se no fi ie pt gr pl cz ro hu bg hr sk si lt lv ee mt cy lu jp cn in br mx sg za kr tw
    hk""".split()
)


@lru_cache(maxsize=1)
def _portal_hosts() -> dict[str, Publisher]:
    """Portal identity when the question names the portal's own host."""
    return {publisher.host: publisher for publisher in publishers()}


def _brand(site: Publisher) -> str:
    """The label the publisher itself owns, ignoring portal machinery and suffixes."""
    labels = [label for label in (urlsplit(site.base).hostname or "").split(".") if label]
    for label in labels:
        if label in _HOST_SKIP or label in _SUFFIX or label.isdigit() or len(label) < 4:
            continue
        return label[6:] if label.startswith("cityof") else label
    return ""


def _primary(site: Publisher) -> bool:
    return (urlsplit(site.base).hostname or "").split(".")[0] in {"data", "opendata"}


def _name_keys(name: str) -> set[str]:
    words: list[tuple[str, bool]] = []
    for raw in re.findall(r"[A-Za-z0-9]+", name):
        folded = raw.casefold()
        if folded in _NAME_SKIP or folded.isdigit() or not raw[0].isupper():
            continue
        if len(raw) < 3 or (len(raw) < 4 and not raw.isupper()):
            continue
        words.append((folded, raw.isupper()))
    keys: set[str] = set()
    for size in (3, 2, 1):
        for start in range(len(words) - size + 1):
            joined = "".join(word for word, _ in words[start : start + size])
            if size == 1 and len(joined) < 4 and not words[start][1]:
                continue
            keys.add(joined)
    return keys


def _ownership(key: str, brand: str) -> bool:
    """Whether this key is the publisher's own name, not a parent domain it sits under."""
    if not brand:
        return False
    return (
        key == brand
        or (len(key) >= 5 and brand.startswith(key))
        or (len(brand) >= 5 and key.startswith(brand))
    )


@lru_cache(maxsize=1)
def _portal_keys() -> dict[str, tuple[tuple[int, bool, bool], list[Publisher]]]:
    """Prefer publisher labels to parent domains. Retain ties for clarification."""
    index: dict[str, tuple[tuple[int, bool, bool], list[Publisher]]] = {}

    def offer(key: str, site: Publisher, is_host: bool, tier: int) -> None:
        rank = (tier, is_host, _primary(site))
        current = index.get(key)
        if current is None or rank > current[0]:
            index[key] = (rank, [site])
        elif rank == current[0]:
            current[1].append(site)

    for site in publishers():
        labels = [label for label in (urlsplit(site.base).hostname or "").split(".") if label]
        brand = _brand(site)
        names = _name_keys(site.name)
        hosts: set[str] = set()
        for label in labels:
            if label in _HOST_SKIP or len(label) < 4 or label.isdigit():
                continue
            hosts.add(label[6:] if label.startswith("cityof") else label)
        for key in (names | hosts) - _COMMAND_WORDS - _DATASET_WORDS - _HOST_SKIP:
            if key in _NAME_SKIP:
                continue
            tier = 2 if _ownership(key, brand) else 1 if key in names else 0
            if tier:
                offer(key, site, key in hosts, tier)
    return index


def _tokens(question: str) -> list[str]:
    return re.findall(r"[^\W_]+(?:['’][^\W_]+)*", question)


def _runs(tokens: list[str]) -> list[tuple[int, int]]:
    """Index ranges of proper-noun runs, joined across a lowercase connector."""
    runs: list[tuple[int, int]] = []
    start: int | None = None
    for index, token in enumerate(tokens):
        if token[:1].isupper():
            if start is None:
                start = index
            continue
        joined = (
            start is not None
            and token.casefold() in _NAME_CONNECTORS
            and index + 1 < len(tokens)
            and tokens[index + 1][:1].isupper()
        )
        if joined:
            continue
        if start is not None:
            runs.append((start, index))
            start = None
    if start is not None:
        runs.append((start, len(tokens)))
    return runs


def _word(token: str) -> str:
    """Squashed token without a possessive suffix, so Boston's reads as Boston."""
    return _squash(re.sub(r"['’]s$", "", token))


def _lead_word(token: str) -> bool:
    return _squash(token) in _COMMAND_WORDS


def _trim_lead(tokens: list[str]) -> list[str]:
    kept = list(tokens)
    while kept and _lead_word(kept[0]):
        kept.pop(0)
    return kept


def _places(question: str) -> list[str]:
    """Proper names the question puts in a place slot, earliest first."""
    tokens = _tokens(question)
    found: dict[int, str] = {}
    for begin, end in _runs(tokens):
        words = _trim_lead(tokens[begin:end])
        if not words:
            continue
        before = _squash(tokens[begin - 1]) if begin else ""
        after = [_squash(token) for token in tokens[end : end + 3]]
        introduced = before in {"in", "for", "from", "at", "of", "by", "near", "across"}
        attached = bool(_DATASET_WORDS & set(after))
        if introduced or attached:
            found[begin] = " ".join(words)
    return [found[position] for position in sorted(found)]


def _mark(question: str, start: int, stop: int) -> frozenset[int]:
    """Token indices covered by the character span, so extraction can skip the mention."""
    return frozenset(range(len(_tokens(question[:start])), len(_tokens(question[:stop]))))


_COUNTRIES = {"uk": "United Kingdom", "usa": "United States", "us": "United States"}


def _portal(question: str) -> tuple[list[Publisher], frozenset[int]]:
    """Find the named publisher in a catalog phrase. Never choose one on list order."""
    hosts = _portal_hosts()
    named = [
        m
        for m in re.finditer(r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", question)
        if m.group().casefold() in hosts
    ]
    if named:
        return [hosts[m.group().casefold()] for m in named], _mark(
            question, named[0].start(), named[0].end()
        )
    tokens = _tokens(question)
    words = [_word(t) for t in tokens]
    index = _portal_keys()
    best = (0, 0, 0)
    found: dict[str, Publisher] = {}
    marks = frozenset[int]()
    for begin in range(len(tokens)):
        for end in range(begin + 1, min(begin + 4, len(tokens)) + 1):
            if any(w in _DATASET_WORDS for w in words[begin:end]):
                break
            key = "".join(words[begin:end])
            if key not in index:
                continue
            (tier, _, _), sites = index[key]
            prior = words[begin - 1] if begin else ""
            following = words[end : end + 4]
            span = end
            if following and following[0] in _PLACE_WORDS:
                span += 1
                if following[0] == "state" and any("cityof" in s.host for s in sites):
                    states = [
                        site
                        for site in publishers()
                        if re.fullmatch(
                            re.escape(" ".join(tokens[begin:end]))
                            + r" (?:state )?open data(?: portal)?",
                            site.name,
                            re.I,
                        )
                        and "cityof" not in site.host
                    ]
                    if not states:
                        continue
                    sites = states
            if span < len(words):
                for length in (3, 2, 1):
                    region = " ".join(words[span : span + length])
                    country = _COUNTRIES.get(region, region)
                    regional = [p for p in sites if p.country.casefold() == country.casefold()]
                    if regional:
                        sites = regional
                        span += len(region.split())
                        break
            if span < len(words) and words[span] in _PLACE_WORDS:
                span += 1
            attached = span < len(words) and words[span] in _DATASET_WORDS
            if prior == "the" and begin > 1:
                prior = words[begin - 2]
            introduced = prior in {"from", "in", "by", "via", "on", "of", "at"}
            if prior in {"search", "browse", "explore"} and "for" in following:
                introduced = True
            publisher = span < len(words) and words[span] in {"offer", "publish", "publishes"}
            if prior in {"about", "regarding", "covering", "mention"}:
                continue
            if not (
                attached or introduced or publisher or following and following[0] in _PLACE_WORDS
            ):
                continue
            # A portal name before "open data" is a stronger signal than a
            # topic immediately before "datasets", e.g. "housing datasets".
            portal_cue = attached and words[span] not in {"dataset", "datasets"}
            if not portal_cue and not publisher and tokens[begin][:1].islower():
                if not (introduced and tier == 2):
                    continue
            rank = (4 if portal_cue else 3 if introduced or publisher else 2, tier, len(key))
            if rank < best:
                continue
            if rank > best:
                found.clear()
                best = rank
                marks = frozenset(range(begin, span))
            found.update((p.id, p) for p in sites)
    # "Boston and New York City open data" names two publishers. A
    # conjunction inside a search phrase, e.g. "parks and recreation", does not.
    start = min(marks, default=0)
    if start > 1 and words[start - 1] in {"and", "or"}:
        stop = start - 1
        if words[stop - 1] in _PLACE_WORDS:
            stop -= 1
        for begin in range(max(stop - 4, 0), stop):
            neighbor = "".join(words[begin:stop])
            if neighbor in index and tokens[begin][:1].isupper():
                found.update((p.id, p) for p in index[neighbor][1])
                break
    return list(found.values()), marks


def _segments(tokens: list[str], marks: frozenset[int]) -> list[list[str]]:
    segments: list[list[str]] = []
    current: list[str] = []
    for position, token in enumerate(tokens):
        if position in marks:
            if current:
                segments.append(current)
            current = []
            continue
        current.append(token)
    if current:
        segments.append(current)
    return segments


def _reduce(segment: list[str]) -> str:
    """The subject a segment carries, with catalog vocabulary and command words removed."""
    kept: list[str] = []
    for position, token in enumerate(segment):
        folded = _squash(token)
        if folded in {"open", "data"}:
            if folded == "open" and (
                position + 1 < len(segment) and _word(segment[position + 1]) not in _DATASET_WORDS
            ):
                kept.append(token)
            continue
        if folded in _DATASET_WORDS or folded in {"row", "rows", "entries"}:
            continue
        if (
            folded in _PLACE_WORDS
            and position + 1 < len(segment)
            and _word(segment[position + 1])
            in {"of", "publish", "publishes", "open", "data", "portal"}
        ):
            continue
        ahead = segment[position + 1 : position + 2]
        if (token.isdigit() or folded in _NUMBERS) and ahead and _word(ahead[0]) in {"row", "rows"}:
            continue
        if (folded in _ADJECTIVE_WORDS or token.isdigit()) and any(
            _squash(word) in _DATASET_WORDS for word in ahead
        ):
            continue
        if folded == "first" and ahead and (ahead[0].isdigit() or _word(ahead[0]) in _NUMBERS):
            continue
        if folded == "available" and not any(_word(w) not in _COMMAND_WORDS for w in kept):
            continue
        kept.append(token)
    while kept and _lead_word(kept[0]):
        kept.pop(0)
    while kept and _squash(kept[-1]) in _TRAIL_WORDS:
        kept.pop()
    value = _tidy(" ".join(kept))
    for pattern in _TEMPORAL:
        value = pattern.sub(" ", value)
    value = _tidy(value)
    if not value or all(_squash(word) in _FILLER_ONLY for word in value.split()):
        return ""
    return value[:200]


def _subject(question: str, marks: frozenset[int]) -> str:
    """The subject the question asks the catalog about, read around the publisher mention."""
    best = ""
    for segment in _segments(_tokens(question), marks):
        candidate = _reduce(segment)
        if len(candidate.split()) > len(best.split()):
            best = candidate
    return best


class CatalogRoute(Route):
    read_rows: bool = False
    country: str = ""


def _without_source_subject(question: str) -> str:
    def drop(match: re.Match[str]) -> str:
        word = match[1]
        request = _TRAIL_WORDS | _COMMAND_WORDS | _ADJECTIVE_WORDS | {"search", "listing"}
        return match[0] if word in request else " "

    return _SOURCE_SUBJECT.sub(drop, question)


def catalog(question: str) -> Route | None:
    # An output format alone says nothing about which catalog to query.
    question = _without_source_subject(_OUTPUT_DATASET.sub(" ", question))
    if not _DATASET.search(question):
        return None
    # These research repositories publish DOIs in DataCite. They are not place names.
    if re.search(r"\b(?:dryad|figshare|datacite|osf)\b", question, re.I):
        return None
    repo = re.search(
        r"\b(harvard dataverse|research repository|zenodo|arcgis(?:\s+online)?)\b", question, re.I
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
        marks = _mark(question, repo.start(), repo.end())
        subject = _subject(question, marks)
        if not subject:
            return Route(clarify="What dataset topic should I search for?")
        return CatalogRoute(
            calls=[call(*target, query=subject)], scope=f"Dataset metadata from {target[0]}"
        )
    choices, marks = _portal(question)
    if len(choices) > 1:
        names = ", ".join(f"{v.host} ({v.country})" for v in choices[:4])
        return Route(clarify=f"Which publisher should I search? {names}", kind="dataset")
    if not choices:
        if places := _places(question):
            return Route(
                unsupported=f"This registry has no open-data portal for {places[0]!r}; catalog "
                "search covers registered publishers only.",
                kind="dataset",
                scope=f"No registered portal for {places[0]}",
            )
        if not _MUNICIPAL.search(question):
            return None
        return Route(
            clarify="Which city's or publisher's open-data portal should I search?",
            kind="dataset",
            scope="Dataset catalog search needs a portal",
        )
    publisher = choices[0]
    phrase = _subject(question, marks)
    read_rows = bool(_ROWS.search(question)) and not re.search(
        r"(?i)\b(?:datasets|catalogs?|catalogues?)\b", question
    )
    row_count = None
    if read_rows and (m := re.search(r"(?i)\b(\d+|[a-z]+)\s+rows?\b", question)):
        row_count = int(m[1]) if m[1].isdecimal() else _NUMBERS.get(m[1].casefold())
    if row_count is not None and not 1 <= row_count <= 200:
        return Route(clarify="Choose a window between 1 and 200 rows.", kind="dataset")
    if read_rows and publisher.platform == "socrata" and publisher.sample:
        key = re.search(r"(?i)\b(?:dataset|id|table)\s+([a-z0-9]{4}-[a-z0-9]{4})\b", question)
        if key:
            size = row_count or 5
            return CatalogRoute(
                country=publisher.country,
                calls=[
                    call(
                        publisher.id,
                        "records.query",
                        dataset_id=key[1].lower(),
                        limit=min(25, size),
                    )
                ],
                scope=f"First {size} rows from {publisher.host}, dataset {key[1]}",
                limit=size,
            )
    if read_rows and not phrase:
        return Route(
            clarify=f"Which dataset in {publisher.name} should I read? A row read needs one "
            "named dataset from the catalog.",
            kind="dataset",
            scope=f"Dataset rows need a named dataset in {publisher.name}",
        )
    options: dict[str, JsonValue] = {}
    if phrase:
        options["query"] = phrase
    limit = _count(question)
    if limit is not None:
        options["limit"] = min(limit, 25)
    host = urlsplit(publisher.base).hostname
    label = f"dataset catalog search in {publisher.name} ({host})"
    label += f" for {phrase!r}" if phrase else " (browse the catalog)"
    return CatalogRoute(
        country=publisher.country,
        read_rows=read_rows,
        calls=[call(publisher.id, "datasets.search", **options)],
        kind="dataset",
        limit=row_count or limit,
        scope=label,
    )


_HANDLERS = (_awards, _procurement, catalog)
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
