"""Resolve a bibliographic question against identifiers and published metadata."""

from __future__ import annotations

import calendar
import html
import math
import re
import unicodedata
from collections.abc import Sequence
from typing import Literal, NamedTuple

from pydantic import Field, JsonValue

from pergamon.intents import Route, call, collections
from pergamon.questions import Link, Row
from pergamon.research import RecordCall, canonical_doi
from pergamon.run import Pick, Run

_BYLINE = re.compile(r"\b(?:[A-Z][\w-]+\s+)?([A-Z][\w-]+)(?:\s+and\s+([A-Z][\w-]+))?['’]s\b")
_QUOTED = re.compile(r"""(?<!\w)["'“‘]([^"'”’\n]{4,120})["'”’](?!\w)""")
_AUTHOR = re.compile(
    r"\bby\s+((?:[A-Z][\w.-]+(?:\s*,\s*(?:(?:and|&)\s+)?(?=[A-Z])|\s+(?:(?:and|&)\s+)?(?=[A-Z]))?){1,8})"
)
_YEAR = re.compile(r"\b(?:1[5-9]|20)\d\d\b")
_DOI_TEXT = re.compile(r"\b10\.\d{4,9}/\S+")
_ARXIV_ID = re.compile(r"\b\d{4}\.\d{4,5}(?:v\d+)?\b")
_POSSESSIVE = re.compile(r"['’]s\b")
_NAME_PART = re.compile(r"^(?:[A-Z][\w'’.-]*|[A-Z]\.)$")
_INITIALISED = re.compile(r"\b((?:[A-Z]\.\s*){1,3})([A-Z][\w-]{1,30})\b")
# Coordinated surnames can stand before the work they wrote without any possessive
# ("<surname> and <surname> paper", "<surname>, <surname> and <surname> 1979 article").
_COORDINATED = re.compile(
    r"\b[A-Z][\w'’-]+(?:\s*(?:,\s*(?:and\s+)?|(?:and|&|und)\s+)[A-Z][\w'’-]+)+"
)
# A given name and surname credited with authoring a work in ordinary prose.
_ATTRIBUTED = re.compile(
    r"\b([A-Z][a-z]{1,20})\s+(?:[A-Z]\.\s+){0,2}([A-Z][\w'’-]{1,30})\s+([a-z]{3,})\b"
)
# "the note in which Shannon set out ..." names the author as the subject of the clause.
_SUBJECT_CLAUSE = re.compile(
    r"\b(?:in\s+which|which|where|who|whom|that)\s+(?:[A-Z][\w'’-]+\s+){0,2}"
    r"([A-Z][\w'’-]+)\s+([a-z]+)\b"
)

# A citation question is recognisable by what it asks for, not by its subject.
_BIBLIOGRAPHY = re.compile(
    r"\b(?:journals?|DOIs?|citations?|cit(?:e|es|ed)|bibliograph\w*|references?|proceedings?|"
    r"preprints?|arxiv|e-?prints?)\b",
    re.I,
)
_WORK = re.compile(
    r"\b(?:papers?|articles?|notes?|essays?|stud(?:y|ies)|preprints?|proposals?|lectures?|"
    r"address(?:es)?|reports?|thes(?:is|es)|monographs?|manuscripts?|memoirs?)\b",
    re.I,
)
# "the 1905 Einstein article": a surname placed directly before the work noun credits it.
_PRENOMINAL = re.compile(
    r"(?<![\w'’-])([A-Z][\w'’-]{2,30})\s+"
    r"(?:papers?|articles?|notes?|essays?|memoirs?|lectures?|manuscripts?|monographs?)\b"
)
# "who wrote it" asks for a byline, which is a bibliographic request without a bibliographic noun.
_ASKS_AUTHOR = re.compile(
    r"\bwho\s+(?:\w+\s+)?(?:wrote|authored)\b|\bwho\s+(?:is|are)\s+(?:its|the)\s+authors?\b"
    r"|\bauthors?\s+of\b",
    re.I,
)
_PREPRINT = re.compile(r"\b(?:preprints?|arxiv|e-?prints?)\b", re.I)
# An arXiv subject class ("hep-th", "cs.LG", "physics.soc-ph") says where a work was filed, so
# it identifies a preprint server record even when the word "preprint" is absent.
_ARCHIVES = (
    r"astro-ph|cond-mat|gr-qc|hep-(?:ex|lat|ph|th)|math-ph|nucl-(?:ex|th)|quant-ph|q-bio|q-fin"
)
_CATEGORY = re.compile(
    rf"(?<![\w./-])(?:(?:{_ARCHIVES})(?:\.[A-Z]{{2}})?|(?:cs|econ|eess|math|stat|nlin)\.[A-Z]{{2}}"
    r"|physics\.[a-z]{2,5}(?:-[a-z]{2})?)(?![\w/-])"
)
_RANGE = re.compile(
    r"\b(?:between|from)\s+(?:1[5-9]|20)\d\d\s+(?:and|to|through|until)\s+(?:1[5-9]|20)\d\d\b"
    r"|\b(?:1[5-9]|20)\d\d\s*[-\u2013]\s*(?:1[5-9]|20)\d\d\b"
)
_MONTHS = (
    "January February March April May June July August September October November December"
).split()
_MONTH = "|".join(_MONTHS)
_MONTH_NAMES = frozenset(month.casefold() for month in _MONTHS)
# An all-capitals token of two to eight letters may name a journal ("PNAS"), so it is read as
# a venue clue first and as a word of the description second.
_ACRONYM = re.compile(r"(?<![\w./-])[A-Z]{2,8}(?![\w./-])")
_VENUE_FILLER = frozenset("a an and for in of on the".split())

# The noun a possessive byline introduces ("Shannon's paper", "Codd's case").
_AUTHORED = frozenset(
    "address algorithm analysis argument article book case claim communication conclusion "
    "construction contribution critique data definition discovery discussion equation essay "
    "finding formula framework hypothesis idea insight investigation law lecture lemma letter "
    "manuscript memoir method model monograph note paper principle proof proposal result review "
    "study survey theorem theory thesis treatment work".split()
)
_AUTHORING_VERB = frozenset(
    "argued coined constructed defined derived described established examined formulated "
    "introduced outlined presented proposed proved published reported set showed studied "
    "wrote".split()
)
# Words that end a personal name in English prose but name an institution here.
_INSTITUTIONS = frozenset(
    "academy administration agency association bank board bureau center centre chamber college "
    "committee company corporation corp council court department foundation gmbh group inc "
    "institute institution laboratory labs ltd ministry office press program project school "
    "service services society trust university".split()
)
_PARTICLES = frozenset("van von de der den da di du le la del della dos das bin ibn al y".split())
_JOINERS = frozenset("and & und et".split())
_SUFFIXES = frozenset("jr sr ii iii iv".split())

# Words that describe the question or the citation rather than the work itself.
_SCAFFOLDING = frozenset(
    """
    a an the and or but if while of in on at to for from with by as is are was were be been
    being it its this that these those there here which what whose where when who whom why how
    i im me my we our you your he she they them his her their
    has have had do does did can could would should will shall may might must not no
    about into over under after before between during through per via than then so such also
    just only very more most same other another each every
    need needs want wants give gives tell tells show shows find finds look looks search searches
    please thanks thank help helps looking finishing writing written wrote prepare preparing
    compile compiling put provide quote quoting
    paper papers article articles note notes essay essays study studies preprint preprints
    proposal proposals lecture lectures address addresses report reports thesis theses
    monograph monographs manuscript manuscripts memoir memoirs
    journal journals periodical periodicals publication publications published publish
    publishes publishing
    author authors byline coauthors
    introduced introduce introduces introducing set sets forth laid lay laying founding founder
    document documents central key important seminal classic famous well known landmark
    literature review reviews bibliography bibliographic entry entries citation citations cite cited
    reference references list lists doi dois pmid pmids isbn arxiv eprint eprints
    title titles word words exactly exact printed print original originally full complete
    correct use used using belong belongs belonging
    question questions answer answers ask asked context
    identifier identifiers classification classifications filed plus carried subject subjects
    name names called appeared appear appearing came come comes out
    first second third last final edition issue volume page pages
    year years decade century
    """.split()
)

# Words that shape the request rather than the work, so they would dilute a search query.
_QUERY_NOISE = frozenset(
    "version versions month months indexed assigned filed book books reprint reprints later "
    "two three four five six seven eight nine ten one dealing launched ran".split()
)

# How the question words the claim ("presented") and the request ("how was it classified")
# is not how the abstract words the contribution ("we propose"), so neither is a clue.
_CONTRIBUTION_NOISE = frozenset(
    """
    present presents presented presenting propose proposes proposed proposing describe
    describes described describing unveil unveils unveiled outline outlines outlined
    demonstrate demonstrates demonstrated develop develops developed developing
    announce announces announced reveal reveals revealed classify classifies classified
    carries carry identify identifies identified identifying
    """.split()
)

# Words that name the register, the registry or the requester's own relationship to the work.
# They describe the request, so no abstract is expected to contain them.
_REQUEST_WORDS = frozenset(
    """
    datacite crossref openalex pubmed europepmc registered registry registration registrations
    listed colleagues collaborators coauthor coauthors team group others titled entitled
    number numbers submitted submission
    """.split()
)

# How far after a possessive to look for the noun it introduces.
_NEXT_NOUN_WINDOW = 3

# A work named by what it introduced rather than by its title is, by construction, one
# of the most cited works of its year. The floor keeps the candidate page small enough
# that a single record can dominate it; it never decides which record that is.
_NOTABLE_CITATIONS = 1000
_CITATION_RANK = re.compile(
    r"\b(?:citation classic|most[- ]cited|most (?:frequently|widely) cited|"
    r"highest citation count)\b", re.I
)

_REFERENCE_TYPES = frozenset(
    {"component", "peer-review", "journal-issue", "journal-volume", "journal", "grant", "dataset"}
)
_ERRATUM = re.compile(
    r"^(?:errata|erratum|corrigenda|corrigendum|correction|retraction|retracted|comment|reply|"
    r"response|addendum)\b"
    r"|\b(?:erratum|errata|corrigendum|corrigenda|correction to|retraction of|retracted article)\b",
    re.I,
)


class PaperRoute(Route):
    doi: str | None = None
    authors: list[str] = Field(default_factory=list)
    year: int | None = None
    preprint: bool = False
    identify: Literal["citation", "contribution"] = "citation"
    # The question's own description of the work: content words, an arXiv subject class,
    # a month, acronyms that may name the journal, and whether a DataCite DOI is wanted.
    clues: list[str] = Field(default_factory=list)
    category: str | None = None
    month: int | None = None
    acronyms: list[str] = Field(default_factory=list)
    registered: bool = False


def _words(text: str) -> list[str]:
    value = unicodedata.normalize("NFKC", html.unescape(text)).casefold()
    return re.findall(r"\w+", value)


def _fold(text: str) -> str:
    value = unicodedata.normalize("NFKD", html.unescape(text))
    return "".join(char for char in value if not unicodedata.combining(char)).casefold()


def _folded_words(text: str) -> list[str]:
    return re.findall(r"\w+", _fold(text))


def _exact(item: RecordCall, doi: str) -> RecordCall:
    return item.model_copy(update={"require_doi": doi})


def exact(route: Route, doi: str) -> PaperRoute:
    return PaperRoute(
        **{
            **route.model_dump(),
            "calls": [_exact(c, doi) for c in route.calls],
            "alternatives": [_exact(c, doi) for c in route.alternatives],
        },
        doi=doi,
    )


def _quoted(text: str) -> str | None:
    """The first quoted span that names a work rather than a venue or a byline."""
    for match in _QUOTED.finditer(text):
        prefix = text[max(0, match.start() - 30) : match.start()]
        if re.search(r"\b(?:by|in|at|from|of)\s*$", prefix, re.I) and not re.search(
            # "the DOI of "<title>"" asks about the quoted work itself.
            r"\b(?:doi|dois|title|authors?|abstract|citations?|year|number|summary)\s+of\s*$",
            prefix,
            re.I,
        ):
            continue
        return match[1]
    return None


def _word_after(text: str, start: int) -> str:
    for word in _folded_words(text[start : start + 40]):
        if word.isdigit() and len(word) == 4:
            continue
        return word
    return ""


def _person(value: str) -> bool:
    candidate = value.strip(" .,;:'’").rstrip(".")
    return (
        2 <= len(candidate) <= 40
        and candidate[0].isalpha()
        and not candidate.isupper()
        and candidate.casefold() not in _AUTHORED
        and candidate.casefold() not in _SCAFFOLDING
        and candidate.casefold() not in _INSTITUTIONS
        and candidate.casefold() not in _PARTICLES
    )


def _names_a_work(text: str, end: int) -> bool:
    """A possessive attributes a work when an authored noun or a title follows it."""
    rest = text[end:]
    if rest.lstrip()[:1] in "'\"“”‘’«":
        return True
    # A date or a month before the venue ("Smith's December 1957 Physical Review paper")
    # says when the work appeared; it does not use up the words that can lead to the noun.
    words = [w for w in _folded_words(rest[:72]) if not w.isdigit() and w not in _MONTH_NAMES]
    return any(word in _AUTHORED for word in words[:_NEXT_NOUN_WINDOW])


def _coordinate_names(text: str, stop: int) -> list[str]:
    """Surnames of the coordinated name group that ends at `stop`."""
    tokens = text[:stop].split()
    walked: list[str] = []
    while tokens:
        raw = tokens[-1]
        token = raw.strip(",;:()'’\"")
        folded = token.casefold()
        if folded in _JOINERS:
            if not walked:
                break
            walked.append(folded)
            tokens.pop()
            continue
        if token and (folded in _PARTICLES or _NAME_PART.match(token)):
            # `walked` is in reversed reading order, so the comma that ends this name
            # goes in before it; without it the names either side would merge.
            if raw.endswith(","):
                walked.append(",")
            walked.append(token)
            tokens.pop()
            continue
        break
    units: list[list[str]] = [[]]
    for token in reversed(walked):
        if token.casefold() in _JOINERS or token == ",":
            units.append([])
        else:
            units[-1].append(token)
    surnames: list[str] = []
    for unit in units:
        if not unit or any(token.casefold() in _INSTITUTIONS for token in unit):
            continue
        if _person(unit[-1]):
            surnames.append(unit[-1])
    return surnames


def _possessive_surnames(text: str) -> list[str]:
    """Every author a possessive byline credits, however the names are joined."""
    surnames: list[str] = []
    for match in _POSSESSIVE.finditer(text):
        if _names_a_work(text, match.end()):
            surnames.extend(_coordinate_names(text, match.start()))
    return surnames


def _quoted_span(text: str, position: int) -> bool:
    """A quoted title is a work, so the capitalized words inside it credit nobody."""
    return any(match.start() < position < match.end() for match in _QUOTED.finditer(text))


def _coordination_surnames(text: str) -> list[str]:
    """Every author a coordinated name group credits when it stands before the work."""
    surnames: list[str] = []
    for match in _COORDINATED.finditer(text):
        if _quoted_span(text, match.start()) or not _names_a_work(text, match.end()):
            continue
        if re.search(r"['’]s$", match[0]):
            # A possessive byline is credited once, by _possessive_surnames.
            continue
        names = re.findall(r"[A-Z][\w'’-]+", match[0])
        if len(names) < 2:
            continue
        # "<surname> and <surname> University study" names an institution, not two people.
        following = _folded_words(text[match.end() : match.end() + 40])
        if following and following[0] in _INSTITUTIONS:
            continue
        if any(name.casefold() in _INSTITUTIONS for name in names):
            continue
        if all(_person(name) for name in names):
            surnames.extend(names)
    return surnames


def _follows_given_name(tokens: list[str]) -> bool:
    """A family name that is also an ordinary word ("He", "Wu") is a name after a given name."""
    if len(tokens) < 2:
        return False
    given, surname = tokens[-2], tokens[-1].rstrip(".")
    if given.endswith(".") and not re.fullmatch(r"[A-Z]\.", given):
        # "...by Smith. The" ends a sentence; it does not continue a name.
        return False
    return (
        surname.isalpha()
        and surname[:1].isupper()
        and 2 <= len(surname) <= 30
        and surname.casefold() not in _INSTITUTIONS | _PARTICLES | _AUTHORED
    )


def _authoring(verb: str) -> bool:
    """An authoring verb in any regular form ("did Smith publish", "Smith publishes")."""
    word = verb.casefold()
    stems = {word, word.removesuffix("es"), word.removesuffix("s"), word.removesuffix("ing")}
    return any(
        form in _AUTHORING_VERB for stem in stems for form in (stem, stem + "d", stem + "ed")
    )


def _authors(text: str) -> list[str]:
    names: list[str] = [*_possessive_surnames(text), *_coordination_surnames(text)]
    # "by" inside a quoted title ("... by Jointly Learning ...") is part of the work's name.
    if match := next(
        (m for m in _AUTHOR.finditer(text) if not _quoted_span(text, m.start())), None
    ):
        byline = match[1]
        if "," in byline and not re.search(r"\b(?:and|&)\b", byline):
            # A comma list is a byline only when a joiner closes it ("A, B and C").
            byline = byline.split(",")[0]
        for part in re.split(r"\s*,\s*(?:(?:and|&)\s+)?|\s+(?:and|&)\s+", byline):
            tokens = part.split()
            if not tokens:
                continue
            surname = tokens[-1].rstrip(".")
            if _person(surname) or _follows_given_name(tokens):
                names.append(surname)
    for match in _INITIALISED.finditer(text):
        surname = match[2]
        # Initials plus a surname identify a person only in an authored context.
        if _word_after(text, match.end()) not in _AUTHORING_VERB | _AUTHORED:
            continue
        if _person(surname):
            names.append(surname)
    for match in _SUBJECT_CLAUSE.finditer(text):
        surname = match[1]
        if match[2] not in _AUTHORING_VERB or surname.casefold() in _INSTITUTIONS:
            continue
        if _person(surname):
            names.append(surname)
    for match in _ATTRIBUTED.finditer(text):
        given, surname, verb = match[1], match[2], match[3]
        if not _authoring(verb):
            continue
        if given.casefold() in _SCAFFOLDING or surname.casefold() in _INSTITUTIONS:
            continue
        if _person(surname):
            names.append(surname)
    if not names:
        # The least specific shape, so it only names an author when nothing else does.
        names.extend(_prenominal_surnames(text))
    return list(dict.fromkeys(name for name in names if name))


def _prenominal_surnames(text: str) -> list[str]:
    """A capitalized word before a work noun, when words (not a sentence start) precede it."""
    surnames: list[str] = []
    for match in _PRENOMINAL.finditer(text):
        before = text[: match.start()].rstrip()
        if not before or before[-1] in ".!?:;" or _quoted_span(text, match.start()):
            continue
        if _person(match[1]) and _folded_words(match[1])[-1] not in _SCAFFOLDING:
            surnames.append(match[1])
    return surnames


def _stated_month(text: str, year: int) -> int | None:
    """The month a question pairs with its year ("December 2014", "March 3, 1999")."""
    before = re.search(
        rf"\b({_MONTH})\b\.?\s+(?:\d{{1,2}}(?:st|nd|rd|th)?,?\s+)?(?:of\s+)?{year}\b", text
    )
    after = re.search(rf"\b{year}\s*,?\s+(?:in\s+|of\s+)?({_MONTH})\b", text)
    found = before or after
    return _MONTHS.index(found[1]) + 1 if found else None


def _acronyms(text: str) -> list[str]:
    """Capitalised abbreviations that could name a journal, outside identifiers and titles."""
    plain = _QUOTED.sub(" ", _CATEGORY.sub(" ", _DOI_TEXT.sub(" ", text)))
    found = [m[0] for m in _ACRONYM.finditer(plain) if m.start() and m[0] not in {"DOI", "PMID"}]
    return list(dict.fromkeys(found))


def _clues(text: str, surnames: list[str], acronyms: list[str]) -> list[str]:
    """What the question says about the work itself, without the request wrapped around it."""
    plain = _QUOTED.sub(" ", _CATEGORY.sub(" ", _DOI_TEXT.sub(" ", text)))
    names = {_fold(name) for name in surnames}
    for surname in surnames:
        preceding = rf"([A-Z][\w'’-]+)\s+(?:[A-Z]\.\s+)?{re.escape(surname)}\b"
        for given in re.finditer(preceding, plain):
            names.add(_fold(given[1]))
    skipped = (
        _CONTRIBUTION_NOISE
        | _AUTHORING_VERB
        | _REQUEST_WORDS
        | _QUERY_NOISE
        | {month.casefold() for month in _MONTHS}
        | {_fold(acronym) for acronym in acronyms}
        | names
    )
    return list(dict.fromkeys(w for w in _content(plain) if w not in skipped))


def _arxiv_query(
    subject: str | None,
    surnames: list[str],
    clues: list[str],
    year: int | None,
    month: int | None,
    category: str | None,
    *,
    widen: bool = False,
    terms: Sequence[str] = (),
) -> str | None:
    """An arXiv API query built only from what the question states about the preprint."""
    if not (subject or surnames or clues):
        return None
    parts: list[str] = []
    if category:
        parts.append(f"cat:{category}")
    if year:
        # A named title is strong evidence, so the year is allowed to differ by one.
        first, last = (year - 1, year + 1) if subject or widen else (year, year)
        month_first = month if not (subject or widen) else None
        stop = calendar.monthrange(last, month_first or 12)[1]
        parts.append(
            f"submittedDate:[{first:04d}{month_first or 1:02d}010000 "
            f"TO {last:04d}{month_first or 12:02d}{stop:02d}2359]"
        )
    parts.extend(f"au:{_fold(name)}" for name in surnames)
    # A stated abbreviation is a word the record itself must carry.
    parts.extend(f"all:{_fold(term)}" for term in terms)
    if subject:
        parts.append('ti:"' + " ".join(subject.replace('"', " ").split()) + '"')
    elif clues:
        parts.append("(" + " OR ".join(f"all:{word}" for word in clues[:10]) + ")")
    return " AND ".join(parts)[:500]


def _inside_identifier(text: str, start: int, end: int) -> bool:
    before = text[start - 1] if start else " "
    after = text[end] if end < len(text) else " "
    if before.isdigit() or after.isdigit() or before == ".":
        return True
    return after == "." and end + 1 < len(text) and text[end + 1].isdigit()


def _stated_year(text: str) -> int | None:
    plain = _QUOTED.sub(" ", _DOI_TEXT.sub(" ", text))
    for match in _YEAR.finditer(plain):
        if _inside_identifier(plain, match.start(), match.end()):
            continue
        return int(match[0])
    return None


def _content(text: str) -> list[str]:
    return [
        word
        for word in _folded_words(text)
        if len(word) > 2 and word not in _SCAFFOLDING and not word.isdigit()
    ]


def _query_words(text: str) -> list[str]:
    return [word for word in _content(text) if word not in _QUERY_NOISE]


def _cognate(left: str, right: str) -> bool:
    """Recognise a translated or inflected form of the same word from shared trigrams."""
    if left == right:
        return True
    shorter, longer = sorted((left, right), key=len)
    if len(shorter) < 6 or len(shorter) * 4 < len(longer) * 3:
        return False
    grams = [{word[i : i + 3] for i in range(len(word) - 2)} for word in (shorter, longer)]
    shared = len(grams[0] & grams[1])
    return 2 * shared / (len(grams[0]) + len(grams[1])) >= 0.5


def _coverage(question: list[str], title: str) -> float:
    """Share of the published title's own words that the question supplies."""
    words = _content(title)
    if not words:
        return 0.0
    hits = sum(1 for word in words if any(_cognate(word, query) for query in question))
    return hits / len(words)


def interpret(text: str) -> Route | None:
    if doi := collections._doi(text):
        route = collections.interpret(text)
        if route and route.calls and route.kind in ("dataset", "papers"):
            # Registry dates describe the registered edition, not every index entry.
            # Read both when asked to cross-check or to supply an index-specific field.
            if (
                len(route.calls) > 1
                and route.calls[0].provider in {"datacite", "crossref"}
                and re.search(r"\b(?:journal|registration|register(?:ed)? title)\b", text, re.I)
                and not re.search(
                    r"\b(?:indices|index(?:es|ed)?|work id|compare|verify|corroborate|"
                    r"cross[- ]?check|sources|both|citations?|agreement|disagree\w*)\b",
                    text,
                    re.I,
                )
            ):
                route = route.model_copy(
                    update={
                        "scope": "DOI registration metadata for the requested publication",
                        "alternatives": route.calls[1:] + route.alternatives,
                        "calls": route.calls[:1],
                    }
                )
            return exact(route, doi)
        return route
    if re.search(r"\bPMID\b(?!\s*[:#]?\s*\d)", text, re.I) and (year := _YEAR.search(text)):
        names = _authors(text)
        if not names and (authors := _BYLINE.search(text)):
            names = [n for n in authors.groups() if n]
        if names:
            query = " AND ".join([*(n + "[Author]" for n in names), year[0] + "[dp]"])
            return PaperRoute(
                calls=[call("pubmed", "articles.search", query=query, limit=20)],
                kind="papers",
                authors=names,
                year=int(year[0]),
                scope="PubMed author and year search, checked against the paper's title",
            )
    category = _CATEGORY.search(text)
    preprint = bool(_PREPRINT.search(text) or category)
    if _ARXIV_ID.search(text):
        return None
    subject = _quoted(text)
    surnames = _authors(text)
    published = _stated_year(text)
    acronyms = _acronyms(text)
    # A byline question with no bibliographic noun still concerns a paper when a year, a work
    # noun and something scholarly (a title, a journal abbreviation, an authoring verb) agree.
    authorship = bool(
        published
        and _ASKS_AUTHOR.search(text)
        and _WORK.search(text)
        and (subject or acronyms or _AUTHORING_VERB & set(_folded_words(text)))
    )
    if not (_BIBLIOGRAPHY.search(text) or preprint or authorship):
        return None
    clues = _clues(text, surnames, acronyms)
    # A preprint named by an abbreviation it defines, plus what that abbreviation stands for
    # ("<ACRONYM>, a bidirectional ... model"), is as specific as a title or a byline.
    defined = bool(preprint and acronyms and len(clues) >= 2 and not published)
    if not (subject or surnames or defined or (published and _WORK.search(text))):
        return None
    if _RANGE.search(text) and not (subject or surnames):
        # A span of years describes a search, not one work.
        return None
    content = _query_words(_CATEGORY.sub(" ", text))
    registered = bool(re.search(r"\bdatacite\b", text, re.I))
    month = _stated_month(text, published) if published else None
    named = {_fold(name) for name in surnames}
    words = [*surnames, *(word for word in content if _fold(word) not in named)]
    query = (" ".join([subject, *surnames]) if subject else " ".join(words))[:400]
    filters = [] if preprint else ["type:journal-article"]
    if published:
        filters += [
            f"from-pub-date:{published:04d}-01-01",
            f"until-pub-date:{published + 1:04d}-01-01",
        ]
    options: dict[str, JsonValue] = {"query": query, "limit": 20}
    if filters:
        options["filter"] = ",".join(filters)
    published_works = call("crossref", "works.search", **options)
    shared: dict[str, object] = {
        "kind": "papers",
        "year": published,
        "preprint": preprint,
        "clues": clues,
        "category": category[0] if category else None,
        "month": month,
        "acronyms": acronyms,
        "registered": registered,
    }
    lookup = (subject or " ".join(clues) or query)[:500]
    registry = [call("datacite", "dois.search", query=lookup)] if registered and lookup else []
    if preprint and published and not (subject or surnames):
        months = {month.casefold() for month in _MONTHS}
        content = [
            word for word in content if word not in _CONTRIBUTION_NOISE | _AUTHORING_VERB | months
        ]
        return PaperRoute.model_validate(
            {
                **shared,
                "calls": [
                    call(
                        "openalex",
                        "works.search",
                        query=" ".join(content[:12])[:400],
                        filter=(
                            f"publication_year:{published},cited_by_count:>{_NOTABLE_CITATIONS}"
                        ),
                        limit=20,
                    )
                ],
                "alternatives": registry,
                "identify": "contribution",
                "subject": None,
                "scope": f"Works published in {published} matching the described contribution",
            }
        )
    if preprint:
        # The preprint server holds the actual preprint record. Crossref stays a fallback for
        # works that were posted elsewhere.
        anchored = defined and not (subject or surnames)
        searched = _arxiv_query(
            subject,
            surnames,
            clues,
            published,
            month,
            category[0] if category else None,
            terms=acronyms if anchored else (),
        )
        if searched:
            return PaperRoute.model_validate(
                {
                    **shared,
                    "calls": [call("arxiv", "papers.search", query=searched, limit=20)],
                    "alternatives": [published_works, *registry],
                    "subject": subject,
                    "authors": surnames,
                    "identify": "citation" if subject else "contribution",
                    "scope": "arXiv records matching the named author, year and title"
                    if subject
                    else "arXiv records matching the described contribution",
                }
            )
    # A work described by what it says rather than by its title or author cannot be found by
    # matching titles. Keep the title search first and offer an abstract-indexed second step.
    follow_up = (
        [
            call(
                "openalex",
                "works.search",
                query=" OR ".join(clues[:10])[:400],
                filter=f"publication_year:{published}",
                limit=20,
            )
        ]
        if published and not (subject or surnames) and len(clues) >= 2
        else []
    )
    return PaperRoute.model_validate(
        {
            **shared,
            "calls": [published_works],
            "alternatives": follow_up,
            "subject": subject,
            "authors": surnames,
            "scope": "Journal articles matching the named author, year and title",
        }
    )


def _combine(row: Row, pick: Pick, name: str, reason: str) -> None:
    other = pick.row()
    row.fields.update({f"{name}_{k}": cell for k, cell in other.fields.items()})
    row.links[name] = Link(
        status="match", reason=reason, fields=["identifiers", f"{name}_identifiers"]
    )
    lead = row.fields["title"]
    if _words(str(lead.value)) != _words(pick.record.title):
        row.conflicts.setdefault("title", [lead]).append(other.fields["title"])
    for field in ("published_at", "venue"):
        if field in row.fields and field in other.fields:
            original, additional = row.fields[field], other.fields[field]
            if field == "published_at":
                shorter, longer = sorted((str(original.value), str(additional.value)), key=len)
                if len(shorter) in {4, 7} and longer.startswith(shorter + "-"):
                    continue
            if _words(str(original.value)) != _words(str(additional.value)):
                row.conflicts.setdefault(field, [original]).append(additional)


async def _by_doi(run: Run, route: PaperRoute, doi: str) -> list[Row]:
    pages = await run.read_many(
        route.calls, 3, columns=("published-print", "published-online", "issued", "publicationYear")
    )
    if not any(pages):
        for alternative in route.alternatives:
            if page := await run.read(alternative, 1):
                pages = [page]
                run.note(f"Only {alternative.provider} returned this DOI.")
                break
    records = [
        p
        for group in pages
        for p in group
        if canonical_doi(p.record.identifiers.get("doi", "")) == doi
    ]
    if not records:
        return []
    primary = records[0]
    row = primary.row()
    row.key = "doi:" + doi
    providers = {run.report.sources[primary.source].call.provider}
    for pick in records[1:]:
        name = run.report.sources[pick.source].call.provider
        if name in providers:
            run.note("One publisher has several records with this DOI.", incomplete=True)
            continue
        providers.add(name)
        _combine(row, pick, name, "Both records report the same canonical DOI.")
    if precision := primary.record.facts.get("date_precision"):
        run.note(f"The primary registry supplies publication dates to the {precision} only.")
    if not all(pages):
        run.note("Only indexes returning the requested DOI are represented.")
    if re.search(r"\b(?:work id|openalex)\b", run.request.question, re.I) and not any(
        p.record.identifiers.get("openalex") for p in records
    ):
        row.gaps["work_id"] = "No OpenAlex work ID was verified."
    if re.search(r"\b(?:pubmed|pmid)\b", run.request.question, re.I) and not any(
        p.record.identifiers.get("pmid") for p in records
    ):
        row.gaps["pmid"] = "No PubMed identifier was verified."
    if row.conflicts:
        run.note(
            "Indexes can report different editions, issue dates or online publication dates. "
            "Use the named source for each field."
        )
    return [row]


def _record_year(pick: Pick) -> int | None:
    # PubMed can publish only a year and month ("1950 Jan"). Preserve that
    # precision and give the same year credit as an ISO timestamp.
    for key in ("published_at", "pubdate"):
        value = pick.record.facts.get(key)
        if isinstance(value, str) and (year := re.match(r"(\d{4})(?=\D|$)", value)):
            return int(year[1])
    return None


def _author_names(pick: Pick) -> list[list[str]]:
    authors = pick.record.facts.get("authors")
    if not isinstance(authors, list):
        return []
    # Medical indexes render the surname before a block of initials. Strip it
    # while case is still available, so matching initials cannot link two authors.
    indexed = pick.record.id.startswith(("pubmed:", "europepmc:"))
    names = [
        _folded_words(re.sub(r"\s+[A-Z]{1,4}\.?$", "", name) if indexed else name)
        for name in authors
        if isinstance(name, str)
    ]
    return [name for name in names if name]


def _surname(tokens: list[str]) -> str:
    """The family name an index prints, once initials and generational suffixes are dropped."""
    body = list(tokens)
    # Some indexes separate each initial with a period.
    while len(body) > 1 and (len(body[-1]) == 1 or body[-1] in _SUFFIXES):
        body.pop()
    return body[-1]


def _recorded_surnames(pick: Pick) -> set[str]:
    return {_surname(name) for name in _author_names(pick)}


def _is_reference_noise(pick: Pick) -> bool:
    value = pick.record.facts.get("type")
    if isinstance(value, str) and value in _REFERENCE_TYPES:
        return True
    return bool(_ERRATUM.search(pick.record.title))


def _venue_words(pick: Pick) -> set[str]:
    venue = pick.record.facts.get("venue")
    return set(_folded_words(venue)) if isinstance(venue, str) else set()


def _names_venue(clue: str, pick: Pick) -> bool:
    """Whether an all-capitals clue is the journal's name or the initials of its title."""
    venue = pick.record.facts.get("venue")
    if not isinstance(venue, str):
        return False
    key = _fold(clue)
    words = _folded_words(venue)
    initials = "".join(word[0] for word in words if word not in _VENUE_FILLER)
    return key in words or (len(key) >= 3 and initials.startswith(key))


def _admits(route: PaperRoute, question: list[str], pick: Pick) -> float | None:
    """Score one candidate on independent evidence, or reject it outright."""
    if _is_reference_noise(pick):
        return None
    year = _record_year(pick)
    if route.year and year is not None and abs(year - route.year) > 1:
        return None
    coverage = _coverage(question, pick.record.title)
    if route.subject and (stated := _content(route.subject)):
        # A quoted title is a claim about one record's whole title. Sharing the title's words
        # is not enough when the record's title leaves most of the quoted words unsupplied
        # ("Temperature measurement" does not carry a longer quoted title), and a record whose
        # words equal the quoted ones is the strongest evidence of the cited work.
        coverage = min(coverage, _coverage(_content(pick.record.title), " ".join(stated)))
    score = 2.0 * coverage
    if route.subject and _words(route.subject) == _words(pick.record.title):
        score += 1.0
    recorded = _recorded_surnames(pick)
    venue = _venue_words(pick)
    found = 0
    for surname in route.authors:
        key = _folded_words(surname)[-1]
        if key in recorded:
            found += 1
        elif key not in venue:
            return None
        # A capitalised word before the work noun ("the 1968 Science essay") can be the
        # journal that printed it. It then supports the match without credit as an author.
    if found:
        score += 3.0 * found / len(route.authors)
        named = recorded | {word for name in _author_names(pick) for word in name}
        if not [word for word in _content(pick.record.title) if word not in named] and any(
            word not in named for word in question
        ):
            # The title only repeats the author's own name: a notice about the person,
            # not the work the question describes.
            return None
    elif score < 1.2:
        # Without an author, the question must supply most of the published title.
        return None
    if route.year and year is not None:
        score += 2.0 if year == route.year else 1.0
    return score


def _page_start(pick: Pick) -> int:
    value = pick.record.facts.get("page")
    if isinstance(value, str):
        first = re.split(r"[-–—]", value.strip(), maxsplit=1)[0].strip()
        if first.isdigit():
            return int(first)
    return 1 << 30


def _same_work(left: Pick, right: Pick) -> bool:
    if _words(left.record.title) != _words(right.record.title):
        return False
    authors = _recorded_surnames(left)
    if not authors:
        return True
    return bool(authors & _recorded_surnames(right))


def _candidates(run: Run, picks: list[Pick], reason: str) -> list[Row]:
    run.note(reason, incomplete=True)
    rows = [p.row() for p in picks[:3]]
    for row in rows:
        for cell in row.fields.values():
            cell.confidence = "candidate"
    return rows


def _window(item: RecordCall, first: int, last: int) -> RecordCall:
    filters = [
        part
        for part in str(item.options.get("filter", "")).split(",")
        if part and not part.startswith(("from-pub-date:", "until-pub-date:"))
    ]
    filters += [f"from-pub-date:{first:04d}-01-01", f"until-pub-date:{last:04d}-01-01"]
    return item.model_copy(update={"options": {**item.options, "filter": ",".join(filters)}})


async def _search(run: Run, route: PaperRoute) -> list[tuple[float, Pick]]:
    """Read a bounded candidate page and keep only records that fit the evidence."""
    if not route.calls:
        return []
    question = _content(run.request.question)
    columns = ("page", "type", "issued", "published-print", "published-online", "pubdate")

    def ranked(page: list[Pick]) -> list[tuple[float, Pick]]:
        scored: list[tuple[float, Pick]] = []
        for pick in page:
            score = _admits(route, question, pick)
            if score is not None:
                scored.append((score, pick))
        return sorted(scored, key=lambda item: item[0], reverse=True)

    found = ranked(await run.read(route.calls[0], 20, columns=columns))
    if found or not route.year or run.remaining <= 0 or route.calls[0].provider != "crossref":
        return found
    # A work can reach the register the year after it appeared. Retry one year either side.
    widened = _window(route.calls[0], route.year - 1, route.year + 2)
    return ranked(await run.read(widened, 20, columns=columns))


def _introduces(text: str, subject: str) -> bool:
    """The proposal and all requested terms must occur together in the abstract."""
    terms = set(_folded_words(subject))
    if not terms:
        return False
    for sentence in re.split(r"[.!?;]\s+", text):
        claim = re.search(
            r"\b(?:we (?:propose|present|introduce)|this (?:paper|work) "
            r"(?:proposes|presents|introduces))\b(.+)",
            sentence,
            re.I,
        )
        if claim and terms.issubset(_folded_words(claim[1])):
            return True
    return False


def _defined_abbreviation(route: PaperRoute) -> bool:
    """A description anchored by an abbreviation, with no author, year or title to go on."""
    anchors = route.authors or route.year or route.subject
    return bool(route.acronyms and route.clues and not anchors)


def _claims(text: str, terms: Sequence[str]) -> bool:
    """Whether one sentence of the abstract announces a contribution carrying every term."""
    for sentence in re.split(r"[.!?;]\s+", text):
        claim = re.search(
            r"\b(?:we (?:propose|present|introduce)|this (?:paper|work) "
            r"(?:proposes|presents|introduces))\b(.+)",
            sentence,
            re.I,
        )
        if claim:
            words = _folded_words(claim[1])
            if all(any(_matches(term, word) for word in words) for term in terms):
                return True
    return False


def _preprint_evidence(route: PaperRoute, identifier: str, indexed: Pick, preprint: Pick) -> bool:
    arxiv = preprint.record.identifiers.get("arxiv", "")
    versionless = re.sub(r"v\d+$", "", arxiv.split("/abs/")[-1])
    return bool(
        identifier.casefold() == versionless.casefold()
        and route.year
        and _record_year(preprint) == route.year == _record_year(indexed)
        and _words(indexed.record.title) == _words(preprint.record.title)
        and _introduces(
            str(preprint.record.facts.get("summary", "")),
            str(route.calls[0].options.get("query", "")),
        )
    )


async def _classic(run: Run, picks: list[Pick], year: int | None) -> Row | None:
    """Compare citation counts only for an exhaustive, fully cross-checked PMID set."""
    source = run.report.sources[picks[0].source]
    if (
        source.call.provider != "pubmed"
        or not run.remaining
        or not year
        or not source.page
        or source.page.total != len(picks)
        or len(picks) < 2
    ):
        return None
    by_id = {p.record.identifiers.get("pmid", ""): p for p in picks}
    if len(by_id) != len(picks) or not all(re.fullmatch(r"\d{1,10}", i) for i in by_id):
        return None
    query = "SRC:MED AND (" + " OR ".join(f"EXT_ID:{i}" for i in by_id) + ")"
    records = await run.read(
        call("europepmc", "articles.search", query=query, limit=len(by_id), result_type="lite"),
        len(by_id),
        columns=("citedByCount",),
    )
    comparison: list[tuple[int, Pick, Pick]] = []
    for item in records:
        count = item.record.facts.get("citedByCount")
        primary = by_id.pop(item.record.identifiers.get("MED", ""), None)
        if (
            not primary
            or type(count) is not int
            or count < 0
            or _record_year(item) != year
            or _record_year(primary) != year
            or _words(primary.record.title) != _words(item.record.title)
        ):
            return None
        comparison.append((count, primary, item))
    if by_id or len(comparison) < 2:
        return None
    comparison.sort(key=lambda triple: triple[0], reverse=True)
    count, top, peer = comparison[0]
    second = comparison[1][0]
    if count <= second or (
        "citation classic" in run.request.question.lower()
        and (count < _NOTABLE_CITATIONS or count < 10 * max(second, 1))
    ):
        return None
    row = top.row()
    _combine(row, peer, "europepmc", "The PMID, title and publication year agree.")
    run.note(
        f"Among {len(picks)} PubMed matches, Europe PMC counted {count} citations for this "
        f"paper and {second} for the runner-up. Counts depend on the index and retrieval date."
    )
    return row


class _Unsettled(NamedTuple):
    """A description the notable-works shortcut could not settle, and why."""

    picks: list[Pick]
    reason: str


def _unsettled(run: Run, outcome: _Unsettled) -> list[Row]:
    if not outcome.picks:
        run.note(outcome.reason, incomplete=True)
        return []
    return _candidates(run, outcome.picks, outcome.reason)


def _matches(clue: str, word: str) -> bool:
    return _cognate(clue, word) or clue.rstrip("s") == word.rstrip("s")


def _clue_hits(
    clues: list[str], text: str, *, venue: Pick | None = None, acronyms: Sequence[str] = ()
) -> int:
    """How many of the described terms the record's own words (or its venue) supply."""
    words = set(_folded_words(text))
    hits = sum(1 for clue in clues if any(_matches(clue, word) for word in words))
    for acronym in acronyms:
        if _fold(acronym) in words or (venue is not None and _names_venue(acronym, venue)):
            hits += 1
    return hits


def _decide(scored: list[tuple[int, Pick]], total: int) -> Pick | None:
    """The one record that carries most of the description and clearly beats the rest."""
    if not scored or not total:
        return None
    scored = sorted(scored, key=lambda item: item[0], reverse=True)
    leader = scored[0][0]
    if leader < min(total, max(3, math.ceil(total / 2))):
        return None
    if len(scored) > 1 and (leader - scored[1][0]) / total < 0.15:
        return None
    return scored[0][1]


def _arxiv_identifier(pick: Pick) -> str:
    value = pick.record.identifiers.get("arxiv", "")
    return re.sub(r"v\d+$", "", value.split("/abs/")[-1])


async def _registered(run: Run, route: PaperRoute, preprint: Pick) -> Row | None:
    """The DataCite registration of an arXiv preprint, which the identifier determines."""
    identifier = _arxiv_identifier(preprint)
    if not (route.registered and identifier and run.remaining):
        return None
    doi = canonical_doi("10.48550/arXiv." + identifier)
    if not doi:
        return None
    found = await run.read(_exact(call("datacite", "dois.get", doi=doi), doi), 1)
    if not found or canonical_doi(found[0].record.identifiers.get("doi", "")) != doi:
        run.note("DataCite returned no registration for the preprint's DOI.", incomplete=True)
        return None
    row = found[0].row()
    row.key = "doi:" + doi
    _combine(row, preprint, "arxiv", "The registered DOI is built from this arXiv identifier.")
    return row


async def _from_arxiv(
    run: Run, route: PaperRoute, earlier: _Unsettled | None = None
) -> list[Row]:
    """Read the preprint server for a work described only by its contents."""
    item = route.calls[0]
    if item.provider != "arxiv":
        query = _arxiv_query(
            None, route.authors, route.clues, route.year, route.month, route.category
        )
        if not query:
            return _unsettled(run, earlier) if earlier else []
        item = call("arxiv", "papers.search", query=query, limit=20)
    picks = await run.read(item, 20)
    if not picks and route.month and run.remaining:
        wider = _arxiv_query(
            None, route.authors, route.clues, route.year, None, route.category
        )
        if wider:
            picks = await run.read(call("arxiv", "papers.search", query=wider, limit=20), 20)
    named = _defined_abbreviation(route)
    scored: list[tuple[int, Pick]] = []
    claimants: list[Pick] = []
    for pick in picks:
        recorded = _recorded_surnames(pick)
        if any(_folded_words(name)[-1] not in recorded for name in route.authors):
            continue
        summary = str(pick.record.facts.get("summary", ""))
        text = f"{pick.record.title} {summary}"
        if named:
            if not all(_fold(a) in _folded_words(text) for a in route.acronyms):
                continue
            if _claims(summary, [*route.clues, *(_fold(a) for a in route.acronyms)]):
                claimants.append(pick)
        scored.append((_clue_hits(route.clues, text), pick))
    if named and len(claimants) == 1:
        run.note(
            "The abstract states that the authors introduce a work with every described term "
            "and the named abbreviation, and no other retrieved preprint says so. This check "
            "cannot establish historical priority."
        )
        return [await _registered(run, route, claimants[0]) or claimants[0].row()]
    if named and len(claimants) > 1:
        return _candidates(
            run,
            claimants,
            "Several preprints state that they introduce this description. "
            "Name the title or an author.",
        )
    leader = _decide(scored, len(route.clues))
    if leader is None:
        # A record that shares at least two described terms is worth showing as a candidate.
        plausible = sorted(
            (item for item in scored if item[0] >= min(2, len(route.clues))),
            key=lambda item: item[0],
            reverse=True,
        )
        if plausible:
            return _candidates(
                run,
                [pick for _, pick in plausible],
                "Several preprints fit this description. Name the title or an author.",
            )
        if earlier is not None:
            return _unsettled(run, earlier)
        run.note("No preprint matched the description and the other stated details.")
        return []
    hits = max(h for h, p in scored if p is leader)
    run.note(
        f"The title and abstract carry {hits} of the {len(route.clues)} described terms, and "
        "no other preprint came close. This check cannot establish historical priority."
    )
    return [await _registered(run, route, leader) or leader.row()]


async def _by_description(run: Run, route: PaperRoute) -> list[Row]:
    """Identify a journal article from what its abstract says, then read its own record."""
    follow_up = route.alternatives[0]
    year = route.year or 0
    terms = [*route.clues, *(_fold(a) for a in route.acronyms)]
    seen: set[tuple[str, ...]] = set()
    best: list[tuple[int, Pick]] = []
    for floor in (_NOTABLE_CITATIONS, 0):
        if not run.remaining:
            break
        options = dict(follow_up.options)
        options["filter"] = f"publication_year:{year}" + (
            f",cited_by_count:>{floor}" if floor else ""
        )
        indexed = await run.read(
            follow_up.model_copy(update={"options": options}), 20, columns=("publication_year",)
        )
        shortlist: list[Pick] = []
        for pick in indexed:
            title = tuple(_words(pick.record.title))
            doi = pick.record.identifiers.get("doi", "")
            if title in seen or not doi or _is_reference_noise(pick):
                continue
            seen.add(title)
            shortlist.append(pick)
        shortlist = shortlist[:5]
        if not shortlist:
            continue
        registered = await run.read_many(
            [call("crossref", "works.get", doi=p.record.identifiers["doi"]) for p in shortlist],
            1,
        )
        scored: list[tuple[int, Pick]] = []
        for indexed_pick, group in zip(shortlist, registered, strict=False):
            pick = group[0] if group else indexed_pick
            text = f"{pick.record.title} {pick.record.facts.get('summary', '')}"
            hits = _clue_hits(route.clues, text, venue=pick, acronyms=route.acronyms)
            scored.append((hits, pick))
        best = scored
        leader = _decide(scored, len(terms))
        if leader is not None and leader.record.id.startswith("crossref:"):
            hits = max(h for h, p in scored if p is leader)
            run.note(
                f"The title, abstract and journal carry {hits} of the {len(terms)} described "
                "terms, and no other work in that year came close. Check the title before citing."
            )
            return [leader.row()]
    if best:
        best.sort(key=lambda item: item[0], reverse=True)
        return _candidates(
            run,
            [pick for _, pick in best],
            "Several works fit this description. Name the title or an author.",
        )
    run.note("No work published that year matched the description.")
    return []


async def _notable_work(run: Run, route: PaperRoute) -> list[Row] | _Unsettled:
    """Identify a work named only by what it introduced, then read its own record."""
    picks = await run.read(route.calls[0], 20, columns=("publication_year",))
    measured: list[tuple[int, Pick]] = []
    for pick in picks:
        value = pick.record.facts.get("cited_by_count")
        if type(value) is int and value >= 0:
            measured.append((value, pick))
    if len(measured) < 6:
        return _Unsettled([], "Too few works matched the description to identify one.")
    measured.sort(key=lambda item: item[0], reverse=True)
    (top, best), (runner_up, _) = measured[0], measured[1]
    # One work that attracted an order of magnitude more citations than the next match
    # is the work the description points at; anything closer is not identifiable here.
    if top < 10 * max(runner_up, 1):
        return _Unsettled(
            [pick for _, pick in measured],
            "Several works match the description. Name the title or author.",
        )
    doi = best.record.identifiers.get("doi", "")
    if match := re.match(r"10\.48550/arxiv\.(\S+)$", doi, re.I):
        if resolved := await run.read(
            call("arxiv", "papers.get", id=match[1]), 1, columns=("primary_category",)
        ):
            preprint = resolved[0]
            if _preprint_evidence(route, match[1], best, preprint):
                row = preprint.row()
                row.key = "arxiv:" + match[1]
                row.fields["index_identifiers"] = best.fact("identifiers")
                row.fields["index_title"] = best.fact("title")
                row.fields["index_published_at"] = best.fact("facts.published_at")
                row.links["index"] = Link(
                    status="match",
                    reason="The registered DOI encodes this preprint ID. Title and year agree.",
                    fields=[
                        "identifiers",
                        "index_identifiers",
                        "title",
                        "index_title",
                        "published_at",
                        "index_published_at",
                    ],
                )
                run.note(
                    "The authors propose the described contribution in the abstract. "
                    "This check cannot establish historical priority."
                )
                return [await _registered(run, route, preprint) or row]
            return _candidates(
                run,
                [preprint],
                "The preprint identifier, title, year or abstract could not confirm the claim.",
            )
    return _candidates(
        run,
        [best],
        "The citation count suggests a candidate. A primary record has yet to confirm it.",
    )


async def _by_contribution(run: Run, route: PaperRoute) -> list[Row]:
    if route.calls[0].provider == "arxiv":
        return await _from_arxiv(run, route)
    outcome = await _notable_work(run, route)
    if not isinstance(outcome, _Unsettled):
        return outcome
    # Citation counts did not single out a work. The preprint server holds the abstract.
    return await _from_arxiv(run, route, outcome)


async def collect(run: Run, route: PaperRoute) -> list[Row]:
    if route.doi:
        return await _by_doi(run, route, route.doi)
    if route.identify == "contribution":
        return await _by_contribution(run, route)
    ranked = await _search(run, route)
    if not ranked and route.calls[0].provider == "arxiv":
        # Not every preprint sits on arXiv; fall back to the register that indexes the rest.
        for alternative in route.alternatives:
            if alternative.provider == "crossref" and run.remaining:
                ranked = await _search(run, route.model_copy(update={"calls": [alternative]}))
                break
    if (
        not ranked
        and route.alternatives
        and route.alternatives[0].provider == "openalex"
        and route.year
    ):
        return await _by_description(run, route)
    if not ranked:
        run.note("No publisher record matched the author, year and title in this question.")
        return []
    if route.calls[0].provider == "pubmed" and _CITATION_RANK.search(run.request.question):
        if classic := await _classic(run, [p for _, p in ranked], route.year):
            return [classic]
        return _candidates(
            run, [p for _, p in ranked], "The citation comparison was inconclusive."
        )
    best_score = ranked[0][0]
    # Scores within the same band describe the same evidence, not a preference order.
    leaders = [pick for score, pick in ranked if score >= best_score - 0.05]
    if len(leaders) > 1:
        parts = [pick for pick in leaders if _same_work(ranked[0][1], pick)]
        if len(parts) != len(leaders):
            return _candidates(
                run,
                [pick for _, pick in ranked],
                "Several papers fit this citation. Name the title or add an identifier.",
            )
        # A work split across issues is one work under several DOIs; cite the first part.
        leaders.sort(key=_page_start)
        if len(leaders) > 1:
            run.note(
                "The publisher registers this work under more than one DOI. "
                "The earliest part is selected; other parts share the same title."
            )
    winner = leaders[0]
    if _coverage(_content(run.request.question), winner.record.title) == 0:
        run.note(
            "The published title shares no words with this question. The match rests on the "
            "named author and year, so check the title before citing."
        )
    if winner.record.id.startswith("arxiv:") and (
        registered := await _registered(run, route, winner)
    ):
        return [registered]
    row = winner.row()
    if re.search(r"\bPMID\b", run.request.question, re.I) and not winner.record.identifiers.get(
        "pmid"
    ):
        row.gaps["pmid"] = "No PubMed identifier was verified."
    return [row]
