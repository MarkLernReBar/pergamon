"""Route indirect questions about museum, book and film-archive holdings.

The collection parser handles identifiers and quoted titles.  This module adds the
complementary case: a question describes a work without naming it, so the title is
either supplied by the caller's local language model as a *candidate* or inferred
from a bounded publisher search.  Candidate titles are never facts; :func:`collect`
keeps a record only when the publisher's own title, creator or date field supports
it, and cites the selected record through :meth:`Pick.fact`.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Literal

from pergamon.intents import Route, call
from pergamon.intents.collections import (
    _ART_FALSE_RE,
    _ARTIC_NAMED_RE,
    _CLEVELAND_NAMED_RE,
    _OTHER_ART_CITY_RE,
    _OTHER_ART_COUNTRY_RE,
    _UNSUPPORTED_MUSEUM_RE,
    _author,
    _collapse,
    _possessive_artist,
    _quotes,
    _trim,
    _unquoted,
)
from pergamon.questions import Row
from pergamon.research import RecordCall
from pergamon.run import Pick, Run

Collection = Literal["art", "book", "film"]
Museum = Literal["artic", "clevelandart"]

_ART_NOUN_RE = re.compile(
    r"\b(?:paintings?|canvases?|canvas|artworks?|pictures?|portraits?|sculptures?|"
    r"drawings?|prints?|murals?|masterpieces?|watercolou?rs?)\b",
    re.I,
)
_BOOK_NOUN_RE = re.compile(
    r"\b(?:books?|novels?|ebooks?|e-books?|graphic novels?|memoirs?|biograph(?:y|ies))\b",
    re.I,
)
_FILM_NOUN_RE = re.compile(
    r"\b(?:films?|movies?|silent (?:shorts?|films?)|short films?|motion pictures?|"
    r"documentar(?:y|ies)|footage)\b",
    re.I,
)
_ARCHIVE_CONTEXT_RE = re.compile(
    r"\b(?:archives?|archived|archival|digitized|digital|open-access|public)\b", re.I
)
_MUSIC_NOUN_RE = re.compile(
    r"\b(?:music|songs?|albums?|audio|recordings?|singers?|musicians?|orchestras?|"
    r"symphon(?:y|ies)|operas?|jazz)\b",
    re.I,
)
_SCHOLARLY_NOUN_RE = re.compile(
    r"\b(?:papers?|journal articles?|scholarly articles?|preprints?|dissertations?|"
    r"theses?|datasets?)\b",
    re.I,
)
_BOOK_FALSE_RE = re.compile(
    r"\bbook\s+(?:value|reviews?|clubs?|stores?|shops?|sales?|covers?|summar(?:y|ies)|"
    r"excerpts?|signings?)\b|\bnovel\s+(?:approach|method|idea|way|solution|technique|"
    r"strategy|use|concept|design|algorithm|insight|framework|mechanism|treatment|"
    r"therapy|drug|vaccine|model|system|process|feature|application|coronavirus)\b",
    re.I,
)
_DOI_RE = re.compile(r"(?<![\w.-])(10\.\d{4,9}/[^\s\"'<>]+)", re.I)
_PMID_RE = re.compile(r"\bPMID\s*(?:number|no\.?)?\s*[:#]?\s*(\d{1,9})\b", re.I)
_ARXIV_RE = re.compile(r"\b(?:arxiv\s*:\s*)?(\d{4}\.\d{4,5}(?:v\d+)?)\b", re.I)
_OL_WORK_RE = re.compile(r"\b(OL\d{1,12}W)\b", re.I)
_IA_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.)?archive\.org/details/([A-Za-z0-9][A-Za-z0-9._-]{0,199})", re.I
)
_IA_ID_RE = re.compile(
    r"\b(?:internet archive|archive\.org)?\s*(?:item\s+)?"
    r"(?:identifier|item\s+id)\s*[:#]?\s*[\"']?([A-Za-z0-9][A-Za-z0-9._-]{0,199})",
    re.I,
)
_ACCESSION_RE = re.compile(
    r"\b(?:accession|object|catalog(?:ue)?)\s*(?:number|no\.?|id|#)?\s*[:#]?\s*"
    r"([A-Za-z]{0,3}[\d][A-Za-z0-9._:-]{0,39})",
    re.I,
)
_OBJECT_NUMBER_RE = re.compile(
    r"\b(?:object|artwork)\s*(?:number|no\.?|id|#)\s*[:#]?\s*(\d{1,9})\b", re.I
)
_CREATOR_YEAR_RE = re.compile(r"(?:'s|’s)\s*((?:1[0-9]{3}|20[0-9]{2}))\b")
_YEAR_RE = re.compile(r"\b(1[0-9]{3}|20[0-9]{2})\b")
_ARTICLE_START_RE = re.compile(r"^(?:a|an|the)\s+")
_CAPITAL_START_RE = re.compile(r"^[A-Z0-9]")
# A copy or derivative of a film, not the film record itself.
_VARIANT_TOKENS = frozenset(
    "color colour colored coloured colourized tinted black white restored remastered "
    "version trailer clip excerpt fragment sample sound subtitled subtitles hd 4k "
    "1080 720 tmdb av av1 x264 x265".split()
)

# An object description starts with these words, not with a title.
_DESCRIPTION_START_RE = re.compile(
    r"^(?:of|about|depicting|depicts|showing|shows|featuring|that|which|who|whose|where|"
    r"when|with|for|in|on|at|from|by|to)\b",
    re.I,
)
_TITLE_STOP = (
    r"\s+(?:and|plus)\s+(?:report|give|tell|list|return|include|find|show|what|which|"
    r"who|where|when|state|look|search)\b"
    r"|\s+(?:report|give|tell|list|return|include|find|show|state|look|search)\b"
    r"|\s+(?:hangs|is|was|are|were|belongs?|held|survives?|appears?|catalogued?|dates?|"
    r"depicts?|shows?|contains?|comes?|represents?|carries?)\b"
    r"|\s+by\s+"
    r"|[;,.?!]"
)
_WORK_NOUN = (
    r"(?:paintings?|canvases?|canvas|artworks?|pictures?|portraits?|sculptures?|drawings?|"
    r"prints?|murals?|masterpieces?|novels?|books?|ebooks?|e-books?|graphic novels?|"
    r"films?|movies?|silent shorts?|short films?|motion pictures?|documentar(?:y|ies)|classics?)"
)
_INDIRECT_RE = re.compile(
    rf"\b{_WORK_NOUN}\b[^.;?!]{{0,24}}?\b(?:of|about|depicting|showing|featuring|with)\b",
    re.I,
)
_LIST_RE = re.compile(
    r"\b(?:paintings|artworks|pictures|portraits|sculptures|drawings|prints|murals|books|"
    r"novels|films|movies|works)\b",
    re.I,
)
_OBJECT_TITLE_RE = re.compile(rf"\b{_WORK_NOUN}\b", re.I)
_ATTR_RE = re.compile(r"^(?:titled|called|named|entitled)\s+", re.I)

_STOPWORDS = frozenset(
    """
    the a an and or of to in on at by for from with about into over under beneath during
    before after between through is are was were be been being has have had do does did can
    could would should may might will this that these those it its they their them he she his
    her you your we our i my me as not no but if so than then there here which who whom whose
    what when where why how all any some more most other such only own same very just also
    look looks looked find finds search get give tell report state identify identifies
    identified catalogued catalog catalogue record records open public digital archive
    archived archival collection collections museum museums gallery held hold holds survives
    survived belongs belong hangs hang signature major classic famous well known original
    final smaller large small work works painting paintings canvas artwork artworks picture
    short film films movie movies book books novel novels silent openaccess access number
    numbers identifier id title titled called named entitled year years date dates medium
    artist author creator oil executed shown carry carries start beginning starting
    corresponds unknown celebrated renowned famed landmark another one two first last new old
    early late only holding working depicting showing featuring sitting standing walking
    wearing looking playing reading viewing flying running made created produced published
    item items ol main spanish french german italian latin english language edition volume
    chicago illinois cleveland ohio art arts plus together accession up
    """.split()
)


class HoldingsRoute(Route):
    """A holdings search whose selected record must be validated after retrieval."""

    collection: Collection = "art"
    title: str | None = None
    creator: str | None = None
    year: int | None = None
    museum: Museum | None = None
    terms: tuple[str, ...] = ()
    exact: bool = False


def _norm(value: str) -> str:
    folded = unicodedata.normalize("NFKD", value.casefold())
    plain = "".join(char for char in folded if not unicodedata.combining(char))
    return " ".join(re.findall(r"[a-z0-9]+", plain))


def _tokens(value: str) -> list[str]:
    return [token for token in _norm(value).split() if token]


def _content_terms(
    text: str, title: str | None, creator: str | None, year: int | None
) -> tuple[str, ...]:
    ignored = set(_tokens(creator or ""))
    if title:
        ignored.update(_tokens(title))
    if year:
        ignored.add(str(year))
    terms: list[str] = []
    for token in _tokens(text):
        if token in ignored or token.isdigit() or token in _STOPWORDS or len(token) < 2:
            continue
        if token not in terms:
            terms.append(token)
    return tuple(terms[:4])


def _clean_title(value: str) -> str | None:
    title = _trim(value)
    if title is None:
        return None
    if len(title) > 200 or not re.search(r"[A-Za-zÀ-ÿ]", title):
        return None
    if _DESCRIPTION_START_RE.match(title):
        return None
    if not _CAPITAL_START_RE.match(title):
        return None
    if _ARTICLE_START_RE.match(title):
        remainder = title.split(" ", 1)[1] if " " in title else ""
        if remainder and not _CAPITAL_START_RE.match(remainder):
            return None
    return title


def explicit_title(text: str) -> str | None:
    """Return a title the question itself names, never a description of the work."""
    for value, start in _quotes(text):
        if re.search(r"\bby\s*$", text[max(0, start - 16) : start], re.I):
            continue
        cleaned = _clean_title(value)
        if cleaned:
            return cleaned
    for match in _OBJECT_TITLE_RE.finditer(text):
        rest = text[match.end() :]
        rest = re.sub(r"^\s*(?:titled|called|named|entitled)\s+", "", rest, flags=re.I)
        rest = re.sub(r"^\s*(?:1[0-9]{3}|20[0-9]{2})\s+", "", rest)
        rest = re.split(_TITLE_STOP, rest, maxsplit=1, flags=re.I)[0]
        cleaned = _clean_title(rest)
        if cleaned:
            return cleaned
    return None


def _clean_creator(value: str | None) -> str | None:
    if not value:
        return None
    creator = _collapse(value).strip(" ,;.'\"“”‘’()[]{}")
    creator = re.sub(r"\s+(?:and|et al\.?)$", "", creator, flags=re.I)
    if not 2 <= len(creator) <= 80 or not re.search(r"[A-Za-zÀ-ÿ]", creator):
        return None
    if re.search(r"[.?;!]", creator) or len(creator.split()) > 6:
        return None
    if re.search(
        r"\b(?:museum|gallery|library|archive|collection|catalog|accession|institute|"
        r"a|an|the|this|that|its|their)\b",
        creator,
        re.I,
    ) and not any(token[:1].isupper() for token in creator.split()[1:]):
        return None
    if not any(token[:1].isupper() for token in creator.split()):
        return None
    if _norm(creator) in {"museum", "archive", "library", "collection", "gallery"}:
        return None
    return creator


def _creator(text: str) -> str | None:
    return _clean_creator(_possessive_artist(text)) or _clean_creator(_author(text))


def _year(text: str, title: str | None) -> int | None:
    match = _CREATOR_YEAR_RE.search(text)
    if match:
        return int(match[1])
    if title:
        found = _YEAR_RE.search(title)
        if found:
            return int(found[1])
    found = _YEAR_RE.search(text.replace(".", " "))
    return int(found[1]) if found else None


def _art_context(text: str) -> bool:
    if _ART_FALSE_RE.search(text):
        return False
    return bool(
        _ART_NOUN_RE.search(text)
        or _ARTIC_NAMED_RE.search(text)
        or _CLEVELAND_NAMED_RE.search(text)
        or re.search(
            r"\b(?:art museums?|museum of art|museum'?s? (?:collection|records?|catalog)|"
            r"open-access catalog|accession)\b",
            text,
            re.I,
        )
    )


def _book_context(text: str) -> bool:
    if _BOOK_FALSE_RE.search(text):
        return False
    return bool(_BOOK_NOUN_RE.search(text) or re.search(r"\bopen library\b", text, re.I))


def _film_context(text: str) -> bool:
    return bool(_FILM_NOUN_RE.search(text) and _ARCHIVE_CONTEXT_RE.search(text))


def _indirect(text: str) -> bool:
    return bool(_INDIRECT_RE.search(text))


def _domain(text: str) -> Collection | None:
    if _DOI_RE.search(text) or _PMID_RE.search(text) or _ARXIV_RE.search(text):
        return None
    art = _art_context(text)
    book = _book_context(text)
    film = _film_context(text)
    if _MUSIC_NOUN_RE.search(text) and not film:
        return None
    if _SCHOLARLY_NOUN_RE.search(text) and not (art or book or film):
        return None
    if film:
        return "film"
    if art and (_ART_NOUN_RE.search(text) or _ACCESSION_RE.search(text)):
        return "art"
    if book:
        return "book"
    if art:
        return "art"
    return None


def _museum(text: str) -> tuple[Museum | None, bool]:
    """Return (one supported museum, whether geography implied it)."""
    if _ARTIC_NAMED_RE.search(text):
        return "artic", False
    if _CLEVELAND_NAMED_RE.search(text):
        return "clevelandart", False
    if re.search(r"\b(?:chicago|illinois)\b", text, re.I):
        return "artic", True
    if re.search(r"\b(?:cleveland|ohio)\b", text, re.I):
        return "clevelandart", True
    return None, False


def _valid_archive_identifier(text: str) -> str | None:
    if match := _IA_URL_RE.search(text):
        return match[1].rstrip(".,;:?!")
    for match in _IA_ID_RE.finditer(text):
        value = match[1].rstrip(".,;:?!")
        if len(value) >= 3 and value.casefold() not in _STOPWORDS:
            if any(char.isdigit() for char in value) or len(value) >= 4:
                return value
    return None


def _accession(text: str) -> str | None:
    match = _ACCESSION_RE.search(text)
    if not match:
        return None
    value = match[1].rstrip(".,;:?!")
    return value if any(char.isdigit() for char in value) else None


def wants_suggestion(question: str) -> bool:
    """True when the question implies a work but names no title or identifier."""
    text = _collapse(_unquoted(question))
    if not text:
        return False
    if explicit_title(_collapse(question)):
        return False
    if _OL_WORK_RE.search(text) or _valid_archive_identifier(question):
        return False
    if _DOI_RE.search(text) or _PMID_RE.search(text):
        return False
    domain = _domain(text)
    if domain is None:
        return False
    if explicit_title(text):
        return False
    if domain == "art":
        if _accession(text):
            return False
        if _UNSUPPORTED_MUSEUM_RE.search(text):
            return False
        if (_OTHER_ART_CITY_RE.search(text) or _OTHER_ART_COUNTRY_RE.search(text)) and not (
            _ARTIC_NAMED_RE.search(text) or _CLEVELAND_NAMED_RE.search(text)
        ):
            return False
    if _LIST_RE.search(text):
        return False
    return True


def _suggestion(value: str | None) -> str | None:
    if not value:
        return None
    title = _collapse(value).strip(" \"'“”‘’")
    if not 2 <= len(title) <= 120 or len(title.split()) > 14 or re.search(r"[?!]", title):
        return None
    return title


def _query_value(value: str) -> str:
    return value.replace('"', " ").strip()[:200]


def _art_calls(
    museums: list[Museum], title: str | None, creator: str | None, terms: tuple[str, ...]
) -> list[RecordCall]:
    if title:
        query = " ".join(part for part in (creator, title) if part)
    else:
        query = " ".join(part for part in (creator, *terms[:4]) if part)
    query = query[:300]
    return [call(museum, "artworks.search", query=query, limit=20) for museum in museums]


def _art_alternatives(
    museums: list[Museum], title: str | None, creator: str | None, terms: tuple[str, ...]
) -> list[RecordCall]:
    if title:
        shorter = title
    else:
        shorter = " ".join(part for part in (creator, *terms[:2]) if part)
    query = shorter[:300]
    if not query:
        return []
    return [call(museum, "artworks.search", query=query, limit=20) for museum in museums]


def _book_query(
    title: str | None, creator: str | None, year: int | None, terms: tuple[str, ...]
) -> str:
    parts: list[str] = []
    if title:
        parts.append(f'title:"{_query_value(title)}"')
    if creator:
        parts.append(f'author:"{_query_value(creator)}"')
    if not title:
        parts.extend(terms[:3])
    if year:
        parts.append(f"first_publish_year:{year}")
    return " ".join(parts)[:300]


def _film_query(
    title: str | None, creator: str | None, year: int | None, terms: tuple[str, ...]
) -> str:
    parts: list[str] = []
    if title:
        parts.append(f'title:("{_query_value(title)}")')
    if creator:
        parts.append(f'creator:("{_query_value(creator)}")')
    if year:
        parts.append(f"year:{year}")
    if not title and terms:
        parts.append("(" + " OR ".join(terms[:4]) + ")")
    parts.append("mediatype:(movies)")
    return " AND ".join(parts)[:300]


def _title_score(wanted: str, found: str) -> float:
    query = set(_tokens(wanted))
    record = set(_tokens(found))
    if not query or not record:
        return 0.0
    overlap = len(query & record)
    return 0.65 * (overlap / len(query)) + 0.35 * (overlap / len(record))


def _creator_match(creator: str, pick: Pick) -> bool:
    tokens = _tokens(creator)
    if not tokens:
        return False
    surname = tokens[-1]
    names = pick.record.facts.get("authors")
    if not isinstance(names, list):
        names = pick.record.facts.get("creators")
    values = [str(value) for value in names] if isinstance(names, list) else []
    for value in values:
        if surname in _tokens(value):
            return True
    return False


def _year_values(pick: Pick) -> set[int]:
    values: set[int] = set()
    for name, value in pick.record.facts.items():
        if isinstance(value, int) and (name.endswith("year") or "date" in name):
            values.add(value)
        elif isinstance(value, str):
            values.update(int(found) for found in _YEAR_RE.findall(value))
    if found := _YEAR_RE.search(pick.record.title):
        values.add(int(found[1]))
    return values


def _year_match(year: int, pick: Pick) -> bool:
    return year in _year_values(pick)


def _content_hits(terms: tuple[str, ...], pick: Pick) -> int:
    haystack = set(_tokens(pick.record.title))
    subjects = pick.record.facts.get("subjects")
    if not isinstance(subjects, list):
        subjects = pick.record.facts.get("labels")
    if isinstance(subjects, list):
        for value in subjects:
            haystack.update(_tokens(str(value)))
    description = pick.record.facts.get("description")
    if isinstance(description, str):
        haystack.update(_tokens(description))
    return sum(1 for term in terms if term in haystack)


def _eligible(pick: Pick, route: HoldingsRoute, terms: tuple[str, ...]) -> bool:
    if route.title:
        if _title_score(route.title, pick.record.title) < 0.55:
            return False
        if route.creator and not _creator_match(route.creator, pick):
            return False
        return not route.year or _year_match(route.year, pick)
    creator_ok = _creator_match(route.creator, pick) if route.creator else None
    if creator_ok is False:
        return False
    hits = _content_hits(terms, pick)
    if route.year:
        if not _year_match(route.year, pick):
            return False
        if not terms or hits:
            return True
    if creator_ok:
        if hits >= 2:
            return True
        if hits >= 1 and not route.year:
            return True
        return False
    return hits >= 2


def _variant_penalty(pick: Pick, route: HoldingsRoute) -> float:
    if route.collection != "film":
        return 0.0
    title_tokens = _VARIANT_TOKENS & set(_tokens(pick.record.title))
    identifier = pick.record.identifiers.get("internet_archive", "")
    identifier_tokens = set(re.findall(r"[a-z]+", identifier.casefold()))
    return 0.12 * len(title_tokens | (identifier_tokens & _VARIANT_TOKENS))


def _ranked(
    pick: Pick, route: HoldingsRoute, terms: tuple[str, ...]
) -> tuple[float, int, int, int, int]:
    title = _title_score(route.title, pick.record.title) if route.title else 0.0
    title -= _variant_penalty(pick, route)
    creator = 1 if route.creator and _creator_match(route.creator, pick) else 0
    year = 1 if route.year and _year_match(route.year, pick) else 0
    spelling = int(
        bool(route.title)
        and unicodedata.normalize("NFC", route.title or "").casefold()
        == unicodedata.normalize("NFC", pick.record.title).casefold()
    )
    return (title, spelling, year, _content_hits(terms, pick), creator)


def _row(pick: Pick, route: HoldingsRoute) -> Row:
    row = pick.row()
    if route.year and not _year_match(route.year, pick):
        row.gaps["date"] = f"The publisher date does not show {route.year}."
    return row


def _select(picks: list[Pick], route: HoldingsRoute, terms: tuple[str, ...]) -> Pick | None:
    eligible = [pick for pick in picks if _eligible(pick, route, terms)]
    if not eligible:
        return None
    ranked = [(_ranked(p, route, terms), p) for p in eligible]
    best = max(score for score, _ in ranked)
    hits = [p for score, p in ranked if score == best]
    return hits[0] if len(hits) == 1 else None


async def _reference(run: Run, route: HoldingsRoute, picks: list[Pick]) -> tuple[Pick, Pick] | None:
    """Cross-check untitled descriptions before selecting among similar works."""
    if not route.creator or not route.terms or not run.remaining:
        return None
    query = " ".join((route.creator, *route.terms))
    pages = await run.read(call("wikipedia", "pages.search", query=query, limit=10), 10)
    matches: dict[str, list[tuple[Pick, Pick]]] = {}
    for page in pages:
        summary = _norm(str(page.record.facts.get("summary", "")))
        if _norm(route.creator) not in summary:
            continue
        if route.year and str(route.year) not in summary.split():
            continue
        subject = _norm(page.record.title.split(" (")[0])
        if subject == _norm(route.creator):
            continue
        for p in picks:
            title = _norm(p.record.title)
            if not _creator_match(route.creator, p):
                continue
            if route.year and not _year_match(route.year, p):
                continue
            if f" {subject} " not in f" {title} ":
                continue
            matches.setdefault(subject, []).append((p, page))
    if len(matches) != 1:
        return None
    versions = next(iter(matches.values()))
    if len(versions) > 1:
        # Prefer the copy whose title identifies the creator and date. Never prefer
        # a restored or alternate release solely by its position in a results page.
        run.note("Several copies share this title. The selected record is one catalog edition.")

    def credit(item: tuple[Pick, Pick]) -> tuple[float, bool, bool, str]:
        p, _ = item
        title = _norm(p.record.title)
        return (
            _variant_penalty(p, route),
            _norm(route.creator or "") not in title,
            str(route.year) not in title,
            p.record.id,
        )

    return min(versions, key=credit)


async def collect(run: Run, route: Route) -> list[Row]:
    """Read the search, keep only records the publisher's fields support, cite one."""
    if not isinstance(route, HoldingsRoute):
        raise TypeError("collect() needs a HoldingsRoute")
    if not route.calls:
        return []
    size = 20
    if len(route.calls) == 1:
        groups = [await run.read(route.calls[0], size)]
    else:
        groups = await run.read_many(route.calls, size)
    picks = [pick for group in groups for pick in group]
    if route.exact:
        if not picks:
            run.note("The publisher returned no record for the requested identifier.")
            return []
        return [_row(picks[0], route)]
    if any(groups) and not all(groups):
        run.note("One requested source returned no records.")
    selected = _select(picks, route, route.terms)
    if picks and not route.title and (route.collection == "film" or selected is None):
        comparison = await _reference(run, route, picks)
        if comparison:
            holding, page = comparison
            row = _row(holding, route)
            row.fields.update({"reference_" + k: v for k, v in page.row().fields.items()})
            run.note("Compared the work's title and creator to the encyclopedia record.")
            return [row]
        if route.collection == "film":
            run.note("Could not verify the described film independently.", incomplete=True)
            return []
    if selected is None and route.alternatives:
        for substitute in route.alternatives:
            alternate = await run.read(substitute, size)
            selected = _select(alternate, route, route.terms)
            if selected is not None:
                run.note("The narrower publisher query had no match; a broader query supplied it.")
                break
    if selected is None:
        run.note(
            "No publisher record matched the requested title, creator and date closely enough.",
            incomplete=True,
        )
        return []
    return [_row(selected, route)]


def _interpret_art(text: str, suggestion: str | None) -> Route | None:
    if _UNSUPPORTED_MUSEUM_RE.search(text) and not (
        _ARTIC_NAMED_RE.search(text) or _CLEVELAND_NAMED_RE.search(text)
    ):
        return None
    museum, implied = _museum(text)
    if museum is None and (_OTHER_ART_CITY_RE.search(text) or _OTHER_ART_COUNTRY_RE.search(text)):
        return None
    accession = _accession(text)
    if accession:
        if not implied:
            return None
        if museum is None:
            return Route(
                clarify=(
                    "Which museum holds that object: the Art Institute of Chicago or "
                    "the Cleveland Museum of Art?"
                ),
                scope="Art museum collection metadata",
            )
        if museum == "artic" and accession.isdigit():
            return HoldingsRoute(
                collection="art",
                museum=museum,
                exact=True,
                calls=[call("artic", "artworks.get", artwork_id=int(accession))],
                scope="Art Institute of Chicago object metadata",
            )
        return HoldingsRoute(
            collection="art",
            museum=museum,
            exact=True,
            calls=[call("clevelandart", "artworks.get", artwork_id=accession)],
            scope="Cleveland Museum of Art object metadata",
        )
    if _OBJECT_NUMBER_RE.search(text) and not implied:
        return None
    title = explicit_title(text) or _suggestion(suggestion)
    creator = _creator(text)
    year = _year(text, title)
    terms = _content_terms(text, title, creator, year)
    if not (title or suggestion or _indirect(text)):
        return None
    if not any((title, creator, terms)):
        return None
    museums: list[Museum] = [museum] if museum else ["artic", "clevelandart"]
    calls = _art_calls(museums, title, creator, terms)
    alternatives = _art_alternatives(museums, title, creator, terms)
    scope = (
        "Art Institute of Chicago and Cleveland Museum of Art collection records"
        if len(museums) == 2
        else (
            "Art Institute of Chicago collection records"
            if museums[0] == "artic"
            else "Cleveland Museum of Art collection records"
        )
    )
    return HoldingsRoute(
        collection="art",
        museum=museum,
        title=title,
        creator=creator,
        year=year,
        terms=terms,
        calls=calls,
        alternatives=[item for item in alternatives if item not in calls],
        subject=title or creator or " ".join(terms[:3]),
        scope=scope,
    )


def _interpret_book(text: str, suggestion: str | None) -> Route | None:
    if any(
        not re.search(r"\bby\s*$", text[max(0, start - 16) : start], re.I)
        for _, start in _quotes(text)
    ):
        return None
    title = explicit_title(text) or _suggestion(suggestion)
    creator = _creator(text)
    year = _year(text, title)
    terms = _content_terms(text, title, creator, year)
    if not (title or suggestion or _indirect(text)):
        return None
    if not any((title, creator, terms)):
        return None
    query = _book_query(title, creator, year, terms)
    if not query:
        return None
    shorter = _book_query(title, creator, None, terms)
    calls = [call("openlibrary", "books.search", query=query, limit=20)]
    alternatives = []
    if shorter and shorter != query:
        alternatives.append(call("openlibrary", "books.search", query=shorter, limit=20))
    if title and creator:
        title_only = _book_query(title, None, year, terms)
        if title_only and title_only not in {query, shorter}:
            alternatives.append(call("openlibrary", "books.search", query=title_only, limit=20))
    return HoldingsRoute(
        collection="book",
        title=title,
        creator=creator,
        year=year,
        terms=terms,
        calls=calls,
        alternatives=alternatives,
        subject=title or creator or " ".join(terms[:3]),
        scope="Open Library book records",
    )


def _interpret_film(text: str, suggestion: str | None) -> Route | None:
    title = explicit_title(text) or _suggestion(suggestion)
    creator = _creator(text)
    year = _year(text, title)
    terms = _content_terms(text, title, creator, year)
    if not (title or suggestion or _indirect(text)):
        return None
    query = _film_query(title, creator, year, terms)
    if not query or not any((title, creator, terms)):
        return None
    alternatives: list[RecordCall] = []
    if year and (title or terms):
        broader = _film_query(title, creator, None, terms)
        if broader != query:
            alternatives.append(call("internetarchive", "items.search", query=broader, limit=20))
    if creator and (title or year or terms):
        creator_only = f'creator:("{_query_value(creator)}") AND mediatype:(movies)'
        if creator_only not in {query, *(item.options["query"] for item in alternatives)}:
            alternatives.append(
                call("internetarchive", "items.search", query=creator_only, limit=20)
            )
    return HoldingsRoute(
        collection="film",
        title=title,
        creator=creator,
        year=year,
        terms=terms,
        calls=[call("internetarchive", "items.search", query=query, limit=20)],
        alternatives=alternatives,
        subject=title or creator or " ".join(terms[:3]),
        scope="Internet Archive film item metadata",
    )


def interpret(question: str, *, suggestion: str | None = None) -> Route | None:
    """Plan a holdings lookup.  ``suggestion`` is a candidate title, never a fact."""
    text = _collapse(question)
    if not text:
        return None
    if _OL_WORK_RE.search(text) or _valid_archive_identifier(question):
        return None
    if _DOI_RE.search(text) or _PMID_RE.search(text) or _ARXIV_RE.search(text):
        return None
    domain = _domain(text)
    if domain is None:
        return None
    if domain == "film":
        return _interpret_film(text, suggestion)
    if domain == "book":
        return _interpret_book(text, suggestion)
    return _interpret_art(text, suggestion)
