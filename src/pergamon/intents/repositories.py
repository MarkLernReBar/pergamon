"""Route explicit keyword searches of named public research metadata catalogs.

Zenodo, DataCite, DOAJ, the Open Science Framework, NASA's technical report
server, DOE OSTI, OpenReview and HAL all answer a plain keyword query over
public research metadata. A route here names one of those catalogs, keeps the
words the user actually typed, and sets only the page size the adapter
publishes. Exact persistent identifiers, catalogs outside this family, and
requests that need a filter no adapter supports are left to the caller instead
of being guessed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from pydantic import Field

from pergamon.intents import Route, call

Catalog = Literal["zenodo", "datacite", "doaj", "osf", "nasa-ntrs", "osti", "openreview", "hal"]


@dataclass(frozen=True)
class _Catalog:
    provider: str
    capability: str
    label: str
    query_field: str
    limit_field: str
    limit_cap: int
    query_max: int


CATALOGS: dict[Catalog, _Catalog] = {
    "zenodo": _Catalog(
        provider="zenodo",
        capability="records.search",
        label="Zenodo",
        query_field="query",
        limit_field="size",
        limit_cap=100,
        query_max=500,
    ),
    "datacite": _Catalog(
        provider="datacite",
        capability="dois.search",
        label="DataCite",
        query_field="query",
        limit_field="page_size",
        limit_cap=100,
        query_max=500,
    ),
    "doaj": _Catalog(
        provider="doaj",
        capability="articles.search",
        label="DOAJ",
        query_field="query",
        limit_field="limit",
        limit_cap=100,
        query_max=300,
    ),
    "osf": _Catalog(
        provider="osf",
        capability="projects.search",
        label="Open Science Framework",
        query_field="query",
        limit_field="limit",
        limit_cap=50,
        query_max=200,
    ),
    "nasa-ntrs": _Catalog(
        provider="nasa-ntrs",
        capability="citations.search",
        label="NASA technical report server",
        query_field="query",
        limit_field="limit",
        limit_cap=100,
        query_max=400,
    ),
    "osti": _Catalog(
        provider="osti",
        capability="records.search",
        label="DOE OSTI",
        query_field="query",
        limit_field="limit",
        limit_cap=50,
        query_max=300,
    ),
    "openreview": _Catalog(
        provider="openreview",
        capability="notes.search",
        label="OpenReview",
        query_field="term",
        limit_field="limit",
        limit_cap=100,
        query_max=300,
    ),
    "hal": _Catalog(
        provider="hal",
        capability="publications.search",
        label="HAL",
        query_field="query",
        limit_field="limit",
        limit_cap=100,
        query_max=400,
    ),
}

# Each catalog is named by a mark that identifies it and nothing else. Bare
# acronyms are accepted only in a phrasing that pins the research archive.
ALIASES: dict[Catalog, re.Pattern[str]] = {
    "zenodo": re.compile(r"\bzenodo\b", re.I),
    "datacite": re.compile(r"\bdata ?cite(?:\.org)?\b", re.I),
    "doaj": re.compile(r"\bdoaj\b|\bdirectory of open access journals\b", re.I),
    "osf": re.compile(r"\bopen science framework\b|\bosf(?:\.io)?\b", re.I),
    "nasa-ntrs": re.compile(
        r"\bntrs\b|\bnasa technical reports? (?:server|service)\b"
        r"|\bnasa technical (?:reports?|documents?)\b",
        re.I,
    ),
    "osti": re.compile(
        r"\bosti(?:\.gov)?\b|\boffice of scientific and technical information\b", re.I
    ),
    "openreview": re.compile(r"\bopen ?review(?:\.net)?\b", re.I),
    "hal": re.compile(
        r"\bhal\.science\b|\bccsd hal\b|\bhal open archive\b|\bhal archive\b"
        r"|\bhal (?:deposits?|records?|publications?|preprints?|theses|documents?)\b"
        r"|\b(?:search|find|browse|query|list|show|look for)\s+(?:the\s+)?hal\b"
        r"|\bin (?:the\s+)?hal\b",
        re.I,
    ),
}

# A search of another catalog, or of a name that is not this research archive,
# is never answered from here.
_FOREIGN = re.compile(
    r"\b(?:pubmed|europe ?pmc|medline|arxiv|biorxiv|medrxiv|chemrxiv|ssrn|openalex|crossref|"
    r"semantic scholar|google scholar|scholar\.google|scopus|web of science|jstor|proquest|"
    r"ebsco|ieee|acm digital|dblp|researchgate|academia\.edu|core\.ac\.uk|dataverse|figshare|"
    r"mendeley data|dryad|pangaea|icpsr|re3data|doab|base search|pubchem|chembl|uniprot|"
    r"alphafold|clinicaltrials|nvd|cve|mitre|osv|shodan|virustotal|exploit-db|osf healthcare|"
    r"osf (?:saint|st\.?)|\bhal 9000\b)\b",
    re.I,
)

# An exact identifier belongs to the record lookup path, not to a keyword search.
_IDENTIFIER = re.compile(
    r"\b10\.\d{4,9}/\S+|\bdoi:|\barxiv:\s*\d{4}\.\d{4,5}|\b\d{4}\.\d{4,5}(?:v\d+)?\b"
    r"|\bpmid:?\s*\d+|\bpmc\d+|\bnct\d{8}|\bisbn\b|\bforum\?id=|\bzenodo\.\d+"
    r"|\b(?:record|deposit|item|entry)\s*#?\s*\d{3,}\b",
    re.I,
)

# Sorting, date windows and field filters are not part of these search contracts.
_FILTER = re.compile(
    r"\b(?:sort(?:ed)?\s+by|newest|oldest|most recent|latest|by date|chronological)\b"
    r"|\b(?:from|since|after|before|during|between)\s+(?:the\s+)?(?:year\s+)?(?:19|20)\d{2}\b"
    r"|\b(?:published|deposited|dated|released|updated)\s+(?:in\s+|on\s+)?(?:19|20)\d{2}\b"
    r"|\b(?:19|20)\d{2}\s*(?:-|–|to)\s*(?:19|20)\d{2}\b"
    r"|\b(?:19|20)\d{2}\s+(?:records?|datasets?|publications?|articles?|papers?|reports?"
    r"|deposits?|entries|items)\b"
    r"|\b(?:in|during|of|for|from)\s+(?:the\s+)?(?:19|20)\d{2}\s*(?:[?.!,;]|$)"
    r"|\bby (?:author|authors|creator|creators|corresponding author)\b",
    re.I,
)

_VERB = re.compile(
    r"\b(?:search|find|look(?:ing)? (?:for|up)|list|show|browse|query|retrieve|locate|"
    r"discover|get|give|mention|mentions|discuss|discusses|describe|describes)\b",
    re.I,
)

_CONNECTOR = re.compile(
    r"\b(?:about|on|matching|regarding|concerning|covering|related to|containing|"
    r"mentioning|that mention|for)\b",
    re.I,
)

_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9'’._-]*")
_COUNT = re.compile(
    r"\b(?:top|first|show(?:\s+me)?|list|give\s+me|return|limit(?:ed)?\s+to)\s+(\d{1,3})\b"
    r"|\b(\d{1,3})\s+(?:records?|results?|items?|entries|projects?|datasets?|papers?|articles?|"
    r"publications?|reports?|deposits?|notes?)\b",
    re.I,
)

_CONNECTORS = frozenset(
    {
        "about",
        "on",
        "matching",
        "regarding",
        "concerning",
        "covering",
        "containing",
        "mention",
        "mentions",
        "mentioning",
        "discuss",
        "discusses",
        "discussing",
        "describe",
        "describes",
        "describing",
        "for",
    }
)

_LEADING = frozenset(
    """
    a an the any all some this that these those it its their
    i we you me us my our please kindly thanks thank
    can could would should will shall do does did
    search searching find finding look looking up list listing show showing browse browsing
    query querying retrieve retrieving locate locating discover discovering get give
    want wants need needs want to
    for about on in at from to of into within by with
    records record entries entry items item citations citation metadata datasets dataset
    projects project
    deposits deposit publications publication articles article papers paper preprints preprint
    notes note reports report works work documents document files file dois doi ids id
    texts text results result list lists
    showing describing covering containing mentioning discuss discusses describe describes
    that which
    """.split()
)

_ADJECTIVE = frozenset(
    "open access peer reviewed public scientific technical published academic scholarly "
    "doe nasa department energy office information citations citation".split()
)

# After a connector has already marked the subject, only grammar is dropped:
# "notes about dataset contamination" keeps "dataset" as part of the subject.
_TRIM = frozenset(
    """
    a an the any all some this that these those which
    i we you me us my our please kindly
    can could would should will shall do does did
    search find look up list show browse query retrieve locate discover get give
    for about on in at from to of into within by with that which
    mention mentions mentioning containing covering
    """.split()
)

_PREFIX = _LEADING | _ADJECTIVE

_TRAILING = frozenset(
    """
    in on at from for about into within by with and or
    please thanks thank you
    available public publicly listed stored hosted indexed deposited published open access
    records record entries entry items item citations citation metadata datasets dataset
    projects project
    deposits deposit publications publication articles article papers paper preprints preprint
    notes note reports report works work documents document files file dois doi ids id
    texts text results result lists list
    """.split()
)

_EMPTY = frozenset(
    """
    it this that these those them anything everything something stuff things data records
    documents anything else more
    """.split()
)


class RepositoryQuery(Route):
    """A keyword search against one named research metadata catalog.

    The route lists records rather than following one, so it keeps the
    ``papers`` rendering kind; callers that need the catalog read ``catalog``.
    """

    catalog: Catalog
    query: str = Field(min_length=1)


def _norm(word: str) -> str:
    return word.strip(".,;:?!\"'’()").casefold()


def _scaffold(word: str) -> bool:
    norm = _norm(word)
    return norm.isdigit() or norm in _PREFIX


def _subject(rest: str) -> str | None:
    words = _WORD.findall(rest)
    if not words:
        return None
    cut = [
        index
        for index, word in enumerate(words)
        if _norm(word) in _CONNECTORS and all(map(_scaffold, words[:index]))
    ]
    trim = _TRIM if cut else _LEADING
    if cut:
        words = words[cut[-1] + 1 :]
    elif _CONNECTOR.search(rest):
        # A connector whose left side already carries the subject means the
        # question names two different things; refuse rather than pick one.
        return None
    while words and _norm(words[0]) in trim:
        words = words[1:]
    while len(words) > 1 and _norm(words[-1]) in _TRAILING:
        words = words[:-1]
    subject = " ".join(word.strip(".,;:?!") for word in words).strip()
    if not _usable(subject):
        return None
    return subject


def _usable(subject: str) -> bool:
    tokens = [_norm(token) for token in _WORD.findall(subject)]
    if not tokens or all(token in _EMPTY or token in _LEADING for token in tokens):
        return False
    return re.search(r"[a-z]{2,}", subject) is not None


def _count(text: str) -> int | None:
    for match in _COUNT.finditer(text):
        value = match.group(1) or match.group(2)
        if int(value) > 0:
            return int(value)
    return None


def _alias(text: str) -> tuple[Catalog, re.Match[str]] | None:
    found = [
        (catalog, match)
        for catalog, pattern in ALIASES.items()
        if (match := pattern.search(text)) is not None
    ]
    if len(found) != 1:
        return None
    return found[0]


def interpret(question: str) -> RepositoryQuery | None:
    """Return a catalog search only for an explicit, in-scope request."""
    text = " ".join(question.split())
    if not text or len(text) > 400:
        return None
    if "://" in text or _FOREIGN.search(text) or _IDENTIFIER.search(text):
        return None
    if _FILTER.search(text):
        return None
    if not _VERB.search(text) and not _CONNECTOR.search(text):
        return None
    found = _alias(text)
    if found is None:
        return None
    catalog, match = found
    rest = f"{text[: match.start()]} {text[match.end() :]}"
    query = _subject(rest)
    if query is None:
        return None
    spec = CATALOGS[catalog]
    if len(query) > spec.query_max:
        return None
    options: dict[str, str | int] = {spec.query_field: query}
    limit = _count(text)
    if limit is not None:
        limit = min(limit, spec.limit_cap)
        options[spec.limit_field] = limit
    shown = f" up to {limit} records" if limit is not None else ""
    return RepositoryQuery(
        kind="papers",
        catalog=catalog,
        query=query,
        subject=query,
        limit=limit,
        scope=(
            f"Keyword search of {spec.label} public research metadata for the words "
            f"{query!r}{shown}."
        ),
        calls=[call(spec.provider, spec.capability, **options)],
    )
