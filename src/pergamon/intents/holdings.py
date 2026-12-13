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
    _ART_MARKET_RE,
    _ART_VISIT_RE,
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
    archive_item_id,
)
from pergamon.questions import Row
from pergamon.research import RecordCall, clue_word
from pergamon.run import Pick, Run

Collection = Literal["art", "book", "film"]
Museum = Literal["artic", "clevelandart"]

_ART_NOUN_RE = re.compile(
    r"\b(?:paintings?|canvases?|canvas|artworks?|pictures?|portraits?|sculptures?|"
    r"drawings?|prints?|murals?|masterpieces?|watercolou?rs?|landscapes?|cityscapes?|"
    r"seascapes?|still lifes?|altarpieces?|fresco(?:es)?|tapestr(?:y|ies))\b",
    re.I,
)
# "painted in 1860" is a statement about a picture, not about house paint.
_ART_VERB_RE = re.compile(r"\bpainted\s+(?:in|by|around|circa|c\.|about)\b", re.I)
_ARTIST_SUBJECT = re.compile(
    r"^(?:In \d{4},? )?(?P<artist>[A-ZÀ-ÖØ-Þ][\w’'-]+(?: [A-ZÀ-ÖØ-Þ][\w’'-]+){1,3}) "
    r"(?:painted|drew|etched|sketched|sculpted|carved) (?P<subject>[^,.;!?]+)"
)
_BOOK_NOUN_RE = re.compile(
    r"\b(?:books?|novels?|ebooks?|e-books?|graphic novels?|memoirs?|biograph(?:y|ies)|"
    r"monographs?|treatises?)\b",
    re.I,
)
# "the Chicago collection" names a supported museum without saying so.
_SUPPORTED_COLLECTION_RE = re.compile(
    r"\b(?:chicago|cleveland)(?:['’]s)?\s+(?:art\s+)?collection\b", re.I
)
# A catalogue in these words is a book record request, not a shelf lookup.
_BOOK_RECORD_RE = re.compile(
    r"\b(?:catalog(?:ue)?\s+records?|work\s+(?:identifier|id)|title\s+as\s+catalogued|"
    r"catalog(?:ue)?\s+entr(?:y|ies)|reading\s+lists?)\b",
    re.I,
)
_FILM_NOUN_RE = re.compile(
    r"\b(?:films?|movies?|shorts?|silent (?:shorts?|films?)|short films?|motion pictures?|"
    r"documentar(?:y|ies)|footage)\b",
    re.I,
)
# A possession clause describes a work without using a work noun and a topic
# verb: "belongs to an Ohio art museum" or "is preserved in a film archive".
_HOLDING_FRAME_RE = re.compile(
    r"\b(?:belongs? to|is held by|held by|is housed|housed at|hangs (?:at|in)|"
    r"is on (?:display|view)|(?:is\s+)?(?:preserved|archived|kept)\s+(?:at|in|by)|"
    r"permanent collection)\b"
    r"[^.;?!]{0,80}?\b(?:museums?|galleries|gallery|collections?|archives?|"
    r"catalog(?:ue)?s?|librar(?:y|ies)|institutes?)\b",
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
    r"(?:identifier|item\s+id)\b\s*[:#]?\s*[\"']?([A-Za-z0-9][A-Za-z0-9._-]{0,199})",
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
_DATE_ASK_RE = re.compile(
    r"\b(?:year|date|dated|when|publi(?:shed|cation)|appeared|released?|printed|issued|"
    r"first\s+edition)\b",
    re.I,
)
_ARTICLE_START_RE = re.compile(r"^(?:a|an|the)\s+")
_CAPITAL_START_RE = re.compile(r"^[A-Z0-9]")
# A contrast excludes a variant: "not the smaller oil sketch", "excluding study".
_NEGATION_RE = re.compile(
    r"\b(?:not\s+(?:the|a|an|its|their)\s+|excluding\s+|except\s+(?:for\s+)?|"
    r"rather\s+than\s+(?:(?:the|a|an|its|their)\s+)?|"
    r"instead\s+of\s+(?:(?:the|a|an|its|their)\s+)?|"
    r"other\s+than\s+(?:(?:the|a|an|its|their)\s+)?|"
    r"as\s+opposed\s+to\s+(?:(?:the|a|an|its|their)\s+)?)"
    r"(?P<phrase>[^—–,;:!?.()\[\]]{1,80})",
    re.I,
)
# Words in a contrast that name the act of excluding, not the excluded variant.
_NEGATION_FILLER = frozenset(
    "the a an its their for of to and or one ones version versions copy copies "
    "edition editions".split()
)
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
    r"prints?|murals?|masterpieces?|landscapes?|cityscapes?|seascapes?|still lifes?|"
    r"novels?|books?|ebooks?|e-books?|graphic novels?|monographs?|treatises?|"
    r"films?|movies?|silent shorts?|short films?|motion pictures?|documentar(?:y|ies)|classics?)"
)
_INDIRECT_RE = re.compile(
    rf"\b{_WORK_NOUN}\b[^.;?!]{{0,24}}?\b(?:of|about|depicting|showing|featuring|with)\b",
    re.I,
)
# A work noun followed by its topic is how long questions describe a work.
_TOPIC_LINK = (
    r"(?:about|on|that|which|whose|where|depicting|depicts|showing|shows|featuring|"
    r"depicted|introduc\w+|braid\w*|argu\w+|chronicl\w+|explor\w+|describ\w+|tell\w*|"
    r"follow\w*|concern\w+|cover\w+)"
)
_TOPIC_RE = re.compile(rf"\b{_WORK_NOUN}\b[^.;?!]{{0,40}}?\b{_TOPIC_LINK}\b", re.I)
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
    cataloguing cataloging recorded identifiers identifier carries carry assigned gives
    given appears appearance needs need needed wants want wanted lists list canonical
    full titled identifying identify listed listing entries entry per huge vast massive
    enormous giant wide sweeping glowing main principal present presents day monograph
    treatises object objects medium mediums credit credits credited publication
    publications bibliography bibliographies painter painters maker makers introduced
    introduces braids braided describes describe explores explored argues argued
    painted shown displayed seen depicted chronicles chronicled tells telling follows followed
    stated preserved archived housed held displayed viewed
    i'm i've i'd you're we're they're it's don't doesn't isn't aren't
    """.split()
)

# Words that frame the asking ("there's a book that brought the idea ...") rather
# than describe the work.  The publisher query carries only a couple of terms, so
# searching these crowds the real clues out of it.
_FRAMING_WORDS = frozenset(
    """
    brought brings bring weaves weave weaving woven framed frames framing recounts
    recounted recount retells retell retold retelling narrates narrated traces traced
    trace introduction coined popularised popularized popularises popularizes ignited
    sparked spurred shaped shaping idea ideas notion notions rather instead
    piece pieces signature wrote writes write written authored penned includes include included
    contains contain contained
    """.split()
)

# A possessive belongs to an owner, and the owner of "there's", "what's" or "one's"
# is never the maker of a work.
_NOT_A_NAME = frozenset(
    """
    there here it that this these those what which who whose how where when why he she
    they we you i let everyone everybody someone somebody anyone anybody nobody one
    everything something nothing
    """.split()
)
_NOT_A_PERSON_RE = re.compile(
    r"\b(?:museum|institute|library|gallery|collection|archive|catalog(?:ue)?|university|"
    r"press|society|association|company|foundation)\b",
    re.I,
)


class HoldingsRoute(Route):
    """A holdings search whose selected record must be validated after retrieval."""

    collection: Collection = "art"
    title: str | None = None
    creator: str | None = None
    creator_strict: bool = True
    year: int | None = None
    monograph: bool = False
    museum: Museum | None = None
    artwork_type: str | None = None
    terms: tuple[str, ...] = ()
    # Every description word in rank order. `terms` is the few that drive the search;
    # these rank the candidate pages the search returns.
    clues: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    exact: bool = False
    # Whether the question asks for a date. A disagreement over the year only
    # makes the answer partial when the requested fields include it.
    asks_date: bool = True


def _norm(value: str) -> str:
    folded = unicodedata.normalize("NFKD", value.casefold())
    plain = "".join(char for char in folded if not unicodedata.combining(char))
    return " ".join(re.findall(r"[a-z0-9]+", plain))


def _tokens(value: str) -> list[str]:
    return [token for token in _norm(value).split() if token]


_WORD_RE = re.compile(r"[0-9A-Za-z\u00c0-\u00d6\u00d8-\u00f6\u00f8-\u00ff][\w'\u2019.-]*")


def _content_terms(
    text: str,
    title: str | None,
    creator: str | None,
    year: int | None,
    *,
    creator_is_field: bool = True,
    exclude: tuple[str, ...] = (),
    limit: int = 4,
) -> tuple[str, ...]:
    """Clue words for a search, most distinctive first.

    Long questions bury the describing words among framing words.  Names and the
    longer words carry the description, so order by that rather than by the
    position of the first four tokens.  A name that the search already carries in
    its own field is not a clue; one that is only a passing possessive still is.
    """
    names = _tokens(creator or "")
    ignored = set(names if creator_is_field else names[:-1])
    if title:
        ignored.update(_tokens(title))
    if year:
        ignored.add(str(year))
    # Words in an excluded variant do not describe the work being asked for.
    ignored.update(exclude)
    ranked: list[tuple[int, int, int, str]] = []
    seen: set[str] = set()
    for position, match in enumerate(_WORD_RE.finditer(text)):
        raw = match.group()
        # Possessives and compounds carry their parts as separate clues.
        pieces = [piece for piece in re.split(r"[-'\u2019]", raw) if piece]
        for offset, piece in enumerate(pieces):
            token = _norm(piece)
            if not token or " " in token or token in seen or token in ignored:
                continue
            if token.isdigit() or token in _STOPWORDS or token in _FRAMING_WORDS or len(token) < 3:
                continue
            # Participles and adverbs describe the asking, not the work.
            if (len(token) >= 8 and token.endswith("ing")) or (
                len(token) >= 6 and token.endswith("ly")
            ):
                continue
            seen.add(token)
            proper = int(position > 0 and offset == 0 and raw[:1].isupper())
            ranked.append((-proper, -min(len(token), 14), position, token))
    ranked.sort()
    # Preserve four subject clues even when a possessive name is a search term.
    words = [entry[3] for entry in ranked]
    additional = int(bool(names) and names[-1] in words[:4])
    return tuple(words[: limit + additional])


def _negation_tokens(text: str) -> tuple[str, ...]:
    """Words that name a variant the question rules out ("not the oil sketch").

    A contrast is checked against the record's title only.  A phrase such as "the
    smaller oil sketch" contributes its own words, so a record titled for the
    sketch is refused even when the asked-for work shares its title words.
    """
    found: list[str] = []
    for clause in _NEGATION_RE.finditer(text):
        words = [_norm(word[0]) for word in _WORD_RE.finditer(clause["phrase"])]
        for word in words:
            if not word or word in _NEGATION_FILLER or word in found:
                continue
            found.append(word)
    # Keep the phrase's own order and the nearest contrasts; a long question may
    # carry several unrelated negations.
    return tuple(found[:6])


def _excluded(pick: Pick, exclude: tuple[str, ...]) -> bool:
    """True when the record's own title names the variant that was ruled out."""
    if not exclude:
        return False
    title = set(_tokens(pick.record.title))
    if not title:
        return False
    matched = title.intersection(exclude)
    if len(matched) >= 2:
        return True
    head = next((word for word in reversed(exclude) if word not in _STOPWORDS), exclude[-1])
    return head in title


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
        if re.match(r"^\s*(?:id|identifier|number)\s+(?:is|did|do|does|was|has)\b", rest, re.I):
            continue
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
    if re.match(r"^(?:a|an|the)\s+", creator):
        return None
    # A name may carry initials (Ursula K. Le Guin); a sentence may not.
    creator = re.sub(r"(?<=\b[A-Z])\.(?=[A-Z]\b|\s|$)", "", creator)
    creator = re.sub(r"\s+(?:and|et al\.?)$", "", creator, flags=re.I)
    # "by Orme hangs in Chicago" names Orme; a trailing lower-case word starts
    # the next clause instead of extending the name.
    words = creator.split()
    while len(words) > 1 and words[-1].isalpha() and words[-1].islower():
        words.pop()
    creator = " ".join(words)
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
    # "There's a book ..." is possessive, but the stem is not a person.
    if _norm(creator) in _NOT_A_NAME:
        return None
    return creator


_POSSESSIVE_RE = re.compile(
    r"\b([A-ZÀ-ÖØ-Þ][\w'\u2019.-]*(?:\s+[A-ZÀ-ÖØ-Þ][\w'\u2019.-]*){0,3})['\u2019]s\b"
)
# A possessive before one of these heads names the maker of that work.
_WORK_HEAD = (
    r"(?:novel|book|monograph|treatise|painting|canvas|portrait|print|drawing|sculpture|"
    r"film|movie|story|memoir|biography|essay|poem|play|opera|symphony|album|work|piece)"
)


# How many description words rank candidate pages, beyond the few that drive the search.
_WIDE_CLUES = 10

_PLACES = frozenset({"chicago", "cleveland", "illinois", "ohio", "art institute"})


def _possessive_creator(text: str) -> str | None:
    """The first possessive in the question that names a person.

    Narrative introductions are possessive too ("There's a book that ...") and a
    topic owns its subject ("Gödel's theorems"), but neither names the maker, so
    both are skipped rather than displacing the name that does.
    """
    for match in _POSSESSIVE_RE.finditer(text):
        name = _clean_creator(match[1])
        if not name or _norm(name) in _PLACES or _NOT_A_PERSON_RE.search(name):
            continue
        return name
    return None


_NAME = r"[A-ZÀ-ÖØ-Þ][\w'\u2019.-]*(?:\s+[A-ZÀ-ÖØ-Þ][\w'\u2019.-]*){1,3}"
# An author-first form names the maker before the work noun: "the 1962 Carson
# book on pesticides".  A year immediately before or after the name keeps a
# title-like phrase from being read as a person.
_AUTHOR_FIRST_RE = re.compile(
    rf"(?P<name>{_NAME})\s+(?P<after>(?:(?:1[0-9]{{3}}|20[0-9]{{2}})\s+)?)"
    rf"(?:books?|novels?|novellas?|memoirs?|biograph(?:y|ies)|monographs?|treatises?)\b"
)
_YEAR_BEFORE_RE = re.compile(r"(?:1[0-9]{3}|20[0-9]{2})\s*$")
_YEAR_AFTER_RE = re.compile(r"^\s*(?:1[0-9]{3}|20[0-9]{2})\b")
_NOT_A_NAME_BEFORE = frozenset(
    "on of in at by for from with about whose its their".split()
)


# "<Name> wrote a novel about ...": the subject of an authoring verb is the maker.
_AUTHORED_BY_VERB_RE = re.compile(
    rf"(?P<name>{_NAME})\s+(?:wrote|authored|penned|has written|had written)\s+"
    rf"(?:an?|the)\s+(?:[\w'\u2019-]+\s+){{0,2}}"
    rf"(?:books?|novels?|novellas?|memoirs?|biograph(?:y|ies)|monographs?|treatises?)\b"
)


def _author_by_verb(text: str, title: str | None) -> str | None:
    """The maker who is the grammatical subject of an authoring verb before a work noun."""
    for match in _AUTHORED_BY_VERB_RE.finditer(text):
        words = match["name"].split()
        # A capitalized sentence opener ("Today", "Last") is not part of the name.
        while len(words) > 2 and _norm(words[0]) in _STOPWORDS | _FRAMING_WORDS:
            words.pop(0)
        name = _clean_creator(" ".join(words))
        if not name or len(name.split()) < 2:
            continue
        if title and set(_tokens(name)).intersection(_tokens(title)):
            continue
        return name
    return None


def _author_first(text: str, title: str | None) -> str | None:
    """The maker named before a work noun, when a year anchors the phrase."""
    for match in _AUTHOR_FIRST_RE.finditer(text):
        name = _clean_creator(re.sub(r"['’]s$", "", match["name"]))
        if not name:
            continue
        if not (
            _YEAR_BEFORE_RE.search(text, 0, match.start("name"))
            or _YEAR_AFTER_RE.match(match["after"])
        ):
            continue
        # A year and a name before a bare "book" can be a title instead ("the 1860
        # Tide Tables book").  Only a following topic phrase makes it a maker.
        if not re.match(rf"\s+{_TOPIC_LINK}\b", text[match.end() :], re.I):
            continue
        # Title words are not a person: a supplied title owns its own words.
        if title and set(_tokens(name)).intersection(_tokens(title)):
            continue
        before = text[: match.start("name")]
        previous = _WORD_RE.findall(before)
        if previous and _norm(previous[-1]) in _NOT_A_NAME_BEFORE:
            continue
        return name
    return None


def _about_creator(pick: Pick, creator: str) -> bool:
    """A title that discusses the named person is not that person's work."""
    name = _norm(creator)
    if not name:
        return False
    title = pick.record.title
    if name not in _norm(title):
        return False
    surname = name.split()[-1]
    if re.search(rf"\b{re.escape(surname)}['\u2019]s\b", title, re.I):
        return True
    return bool(re.search(r"\b(?:about|on|behind|life of|biography of)\b", _norm(title)))


def _creator_facts(
    text: str, *, title: str | None = None, author_first: bool = False
) -> tuple[str | None, bool]:
    """Return (creator, whether the wording attributes the work to that person).

    A possessive can belong to the maker ("Hopper's painting") or to the topic
    ("Gödel's theorems"), so only an explicit "by" phrase or a possessive before a
    work head makes the name a claim about the record's creator.  Otherwise the
    name is a search clue and the publisher's own creator field decides.
    """
    explicit = _clean_creator(_author(text))
    if explicit:
        return explicit, True
    if author_first and (named := _author_by_verb(text, title) or _author_first(text, title)):
        return named, True
    name = _possessive_creator(text)
    if not name:
        return None, False
    for match in _POSSESSIVE_RE.finditer(text):
        if _norm(_clean_creator(match[1]) or "") != _norm(name):
            continue
        rest = text[match.end() :]
        if re.match(r"^\s*(?:id|identifier|number)\s+(?:is|did|do|does|was|has)\b", rest, re.I):
            continue
        strict = bool(re.match(rf"\s+(?:\d{{4}}\s+)?{_WORK_HEAD}\b", rest, re.I))
        return name, strict
    return name, False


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
        or _ART_VERB_RE.search(text)
        or _ARTIC_NAMED_RE.search(text)
        or _CLEVELAND_NAMED_RE.search(text)
        or _SUPPORTED_COLLECTION_RE.search(text)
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
    if _BOOK_NOUN_RE.search(text) or re.search(r"\bopen library\b", text, re.I):
        return True
    # "Wollstonecraft's argument needs a catalogue record" describes a book
    # without using a book noun; the record request plus a possessive says so.
    return bool(_BOOK_RECORD_RE.search(text) and _possessive_artist(text))


def _film_context(text: str) -> bool:
    return bool(_FILM_NOUN_RE.search(text) and _ARCHIVE_CONTEXT_RE.search(text))


def _indirect(text: str) -> bool:
    return bool(_INDIRECT_RE.search(text))


def _work_topic(text: str) -> bool:
    """True when a work noun is followed by the topic it treats."""
    return bool(_TOPIC_RE.search(text))


def _named_museums(text: str) -> set[Museum]:
    found: set[Museum] = set()
    if _ARTIC_NAMED_RE.search(text):
        found.add("artic")
    if _CLEVELAND_NAMED_RE.search(text):
        found.add("clevelandart")
    return found


def _domain(text: str) -> Collection | None:
    if _DOI_RE.search(text) or _PMID_RE.search(text) or _ARXIV_RE.search(text):
        return None
    art = _art_context(text)
    book = _book_context(text)
    film = _film_context(text)
    # A book can be about music, and a painting can show musicians; music alone
    # is only a veto when nothing else in the question names a collection.
    if _MUSIC_NOUN_RE.search(text) and not (film or art or book):
        return None
    if _SCHOLARLY_NOUN_RE.search(text) and not (art or book or film):
        return None
    if film:
        return "film"
    if art and (_named_museums(text) or _ART_VERB_RE.search(text) or _ACCESSION_RE.search(text)):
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
    # A specific archive item takes precedence over a description of the film.
    if item := archive_item_id(text):
        if any(c.isdigit() for c in item):
            return item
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
        parts.extend(terms[:2])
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


def _names(pick: Pick) -> list[str]:
    names = pick.record.facts.get("authors")
    if not isinstance(names, list):
        names = pick.record.facts.get("creators")
    return [str(value) for value in names] if isinstance(names, list) else []


def _creator_match(creator: str, pick: Pick) -> bool:
    tokens = _tokens(creator)
    if not tokens:
        return False
    surname = tokens[-1]
    return any(surname in _tokens(value) for value in _names(pick))


def _year_values(pick: Pick) -> set[int]:
    values: set[int] = set()
    for name, value in pick.record.facts.items():
        if isinstance(value, int) and (name.endswith("year") or "date" in name):
            values.add(value)
        elif isinstance(value, str) and ("date" in name or name.endswith(("_at", "year"))):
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
    if route.artwork_type and pick.record.facts.get("artwork_type") not in (
        None,
        route.artwork_type,
    ):
        return False
    # A ruled-out variant and a work about the maker are both contradictory
    # candidates, whatever their title, creator or date fields show.
    if _excluded(pick, route.exclude):
        return False
    if route.creator and _about_creator(pick, route.creator):
        return False
    if route.title:
        if _title_score(route.title, pick.record.title) < 0.55:
            return False
        if route.creator_strict and route.creator and not _creator_match(route.creator, pick):
            return False
        return not route.year or _year_match(route.year, pick)
    creator_ok = _creator_match(route.creator, pick) if route.creator else None
    if creator_ok is False and route.creator_strict:
        return False
    hits = _content_hits(terms, pick)
    if route.year:
        if not _year_match(route.year, pick):
            return False
        if not terms or hits:
            return True
    return hits >= 2


def _variant_penalty(pick: Pick, route: HoldingsRoute) -> float:
    if route.collection != "film":
        return 0.0
    title_tokens = _VARIANT_TOKENS & set(_tokens(pick.record.title))
    identifier = pick.record.identifiers.get("internet_archive", "")
    identifier_tokens = set(re.findall(r"[a-z]+", identifier.casefold()))
    return 0.12 * len(title_tokens | (identifier_tokens & _VARIANT_TOKENS))


# Publisher fields the questions ask for, read as cited facts with the record.
_COLUMNS: dict[Collection, tuple[str, ...]] = {
    "book": ("first_publish_year", "edition_count"),
    "art": ("medium", "artwork_type"),
    "film": (),
}


def _ranked(
    pick: Pick, route: HoldingsRoute, terms: tuple[str, ...]
) -> tuple[float, int, int, int, int, int, int, int]:
    title = _title_score(route.title, pick.record.title) if route.title else 0.0
    title -= _variant_penalty(pick, route)
    creator = 1 if route.creator and _creator_match(route.creator, pick) else 0
    year = 1 if route.year and _year_match(route.year, pick) else 0
    spelling = int(
        bool(route.title)
        and unicodedata.normalize("NFC", route.title or "").casefold()
        == unicodedata.normalize("NFC", pick.record.title).casefold()
    )
    # Duplicate titles are common: prefer the record that carries the publisher's
    # own attribution and date, not whichever duplicate the search returned first.
    credited = int(bool(_names(pick)))
    years = _year_values(pick)
    dated = int(bool(years))
    earliest = -min(years) if years else 0
    return (
        title,
        spelling,
        year,
        _content_hits(terms, pick),
        creator,
        credited,
        dated,
        earliest,
    )


def _row(pick: Pick, route: HoldingsRoute) -> Row:
    row = pick.row()
    if route.year and not _year_match(route.year, pick):
        row.gaps["date"] = f"The publisher date does not show {route.year}."
    # Some publishers call the medium "technique".  Read it under the name the
    # question uses, still cited to the same field of the same record.
    technique = pick.record.facts.get("technique")
    if "medium" not in row.fields and isinstance(technique, str) and technique.strip():
        row.fields["medium"] = pick.fact("facts.technique")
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


_GENERIC_TITLES = frozenset(
    {"art", "artwork", "book", "film", "movie", "novel", "painting", "poem", "work"}
)
_MIN_CLUES = 3
# An article about a work says what the title *is* ("is a 1930 painting"); a
# biography says what the person was.
_WORK_TYPE_PATTERNS = {
    "book": (
        r"(?:books?|novels?|novellas?|poems?|plays?|essays?|treatises?|memoirs?|"
        r"stor(?:y|ies)|works?|volumes?|texts?|biograph(?:y|ies)|manuscripts?)"
    ),
    "art": (
        r"(?:paintings?|canvases?|canvas|artworks?|sculptures?|drawings?|prints?|frescos?|"
        r"murals?|photographs?|tapestr(?:y|ies)|portraits?|works?|panels?)"
    ),
    "film": r"(?:films?|movies?|documentar(?:y|ies)|shorts?|features?|pictures?)",
}
_WORK_STATEMENT_RES = {
    collection: re.compile(
        r"\bis\s+(?:one\s+of\s+)?(?:the\s+|an?\s+)?"
        r"(?:(?:[a-z][\w-]*|1[0-9]{3}|20[0-9]{2})\s+){0,4}"
        rf"{pattern}\b",
        re.I,
    )
    for collection, pattern in _WORK_TYPE_PATTERNS.items()
}


# A full stop after one of these ends an abbreviation, not the sentence: "2nd ed. 1970",
# "Vol. 2", "Dr. Smith". A single capital letter is an initial ("Thomas S. Kuhn").
_ABBREVIATIONS = frozenset(
    "ed eds vol vols no nos pt pp ch rev repr trans dr mr mrs ms st mt jr sr vs etc ca "
    "approx".split()
)
_SENTENCE_END = re.compile(r"(\w+)?[.!?]\s+(?=[A-Z0-9\u00c0-\u00de])")


def _first_sentence(text: str) -> str:
    for match in _SENTENCE_END.finditer(text):
        word = match[1] or ""
        if match.group()[len(word)] == "." and (
            word.casefold() in _ABBREVIATIONS or (len(word) == 1 and word.isupper())
        ):
            continue
        return text[: match.end() - len(match.group()) + len(word) + 1]
    return text[:300]


def _work_kind_hits(text: str, collection: Collection) -> int:
    sentence = _first_sentence(text)
    if collection == "art" and re.search(
        r"\bwas (?:painted|sculpted|drawn|created)\b", sentence, re.I
    ):
        return 1
    return len(_WORK_STATEMENT_RES[collection].findall(sentence))


def _page_title(value: str) -> str | None:
    """A work title from an encyclopedia page, without its disambiguator."""
    title = _collapse(value)
    title = re.sub(r"\s*\([^()]{1,60}\)\s*$", "", title).strip()
    if not 3 <= len(title) <= 160:
        return None
    if title.casefold() in _GENERIC_TITLES:
        return None
    if re.match(r"^(?:list|index|timeline|outline|bibliography) of\b", title, re.I):
        return None
    if re.search(r"\bdisambiguation\b", title, re.I):
        return None
    return title


def _joint_art_credit(
    route: HoldingsRoute, title: str, lead: str, reference_words: set[str], catalog: list[Pick]
) -> list[Pick]:
    """Join complementary subject clues only on an exact title and full artist credit."""
    artist = _norm(route.creator or "")
    if route.collection != "art" or len(artist.split()) < 2:
        return []
    credit = re.search(
        rf"\bby ((?:\w+ ){{0,5}}){re.escape(artist)}\b", _norm(_first_sentence(lead))
    )
    if not credit or set(credit[1].split()) & {"of", "and", "about", "showing", "depicting"}:
        return []
    wanted = {clue_word(term) for term in route.terms} - set(artist.split())
    if not wanted.intersection(reference_words):
        return []
    exact = route.model_copy(update={"title": title, "creator_strict": True})
    matches = []
    for pick in catalog:
        if _norm(pick.record.title) != _norm(title) or not _eligible(pick, exact, ()):
            continue
        if not any(_norm(name.split("(")[0].split(",")[0]) == artist for name in _names(pick)):
            continue
        labels = pick.record.facts.get("labels")
        if not isinstance(labels, list):
            continue
        tags = {clue_word(w) for tag in labels if isinstance(tag, str) for w in _tokens(tag)}
        # Count the creator once. A repeated topic does not add another clue.
        combined = wanted & (tags | reference_words)
        if wanted & (tags - reference_words) and len(combined) + 1 >= _MIN_CLUES:
            matches.append(pick)
    return matches


async def _described_title(
    run: Run, route: HoldingsRoute, catalog: list[Pick] | None = None
) -> tuple[str | Pick, Pick] | None:
    """Propose a title for a description, never as a fact and never alone."""
    if not route.terms or not run.remaining:
        return None
    # Only an attribution makes the name a requirement; a possessive that merely
    # mentions a person is one more clue, and the page may never repeat it.
    names = _tokens(route.creator or "")
    attributed = bool(names) and route.creator_strict
    surname = names[-1] if attributed else ""
    # Full-text search wants a few distinctive words, not the whole description.
    parts = [surname] if surname else []
    parts.extend(route.terms[:2] if surname else route.terms[:3])
    queries = [" ".join(parts)[:300]]
    # Full-text search requires every word. When the leading clues share no page,
    # the next clues may still find it; try them once, never more.
    spare = route.terms[2:4] if surname else route.terms[1:4]
    if len(spare) >= 2:
        queries.append(" ".join([*([surname] if surname else []), *spare])[:300])
    scored: list[tuple[tuple[int, int, int], str, Pick]] = []
    corroborated: list[tuple[Pick, Pick]] = []
    for query in queries:
        if not run.remaining:
            break
        pages = await run.read(
            call("wikipedia", "pages.search", query=query, limit=10), 10, columns=("extract",)
        )
        _score_pages(run, route, pages, names, attributed, parts, catalog, scored, corroborated)
        if scored or corroborated:
            break
    if corroborated:
        if len(corroborated) == 1 and not scored:
            return corroborated[0]
        run.note("Multiple works have supporting subject clues.", incomplete=True)
        return None
    if not scored:
        return None
    scored.sort(key=lambda entry: entry[0], reverse=True)
    top = scored[0]
    if any(entry[0] >= top[0] and _norm(entry[1]) != _norm(top[1]) for entry in scored[1:]):
        run.note("The description fits several works equally well.", incomplete=True)
        return None
    return top[1], top[2]


def _score_pages(
    run: Run,
    route: HoldingsRoute,
    pages: list[Pick],
    names: list[str],
    attributed: bool,
    parts: list[str],
    catalog: list[Pick] | None,
    scored: list[tuple[tuple[int, int, int], str, Pick]],
    corroborated: list[tuple[Pick, Pick]],
) -> None:
    """Add the pages that read as the described work, with the evidence for each."""
    wide = route.clues or route.terms
    for page in pages:
        title = _page_title(page.record.title)
        if title is None:
            continue
        if names and _norm(title) == _norm(route.creator or ""):
            continue
        summary = page.record.facts.get("summary")
        body = summary if isinstance(summary, str) else ""
        if route.monograph and re.search(
            r"\b(?:anthology|edited volume|collection of essays|proceedings)\b",
            _first_sentence(body),
            re.I,
        ):
            continue
        kind = _work_kind_hits(body, route.collection)
        if not kind:
            continue
        passage = page.record.facts.get("extract")
        tokens = set(_tokens(" ".join((title, body, passage if isinstance(passage, str) else ""))))
        folded = {clue_word(w) for w in tokens}
        hits = sum(1 for term in route.terms if clue_word(term) in folded)
        # An incidental name may already be counted among the subject clues.
        credit = int(bool(names) and names[-1] not in route.terms and names[-1] in tokens)
        dated = int(bool(route.year) and str(route.year) in tokens)
        if attributed and not credit:
            continue
        # An explicitly credited work can be a candidate for a second lookup.
        # Publisher confirmation below still requires evidence for its subject.
        if not attributed and (not hits or hits + credit + dated < _MIN_CLUES):
            if hits and catalog:
                for item in _joint_art_credit(route, title, body, folded, catalog):
                    corroborated.append((item, page))
            continue
        # A later paragraph can refer to a different work. Give priority to
        # clues in the page's own title and introduction.
        lead = {clue_word(w) for w in _tokens(title + " " + body)}
        named = len(set(_tokens(title)).intersection(parts))
        # The search carries only the few longest clues, which may be common words. Rank
        # the pages that passed above against every clue the description gave, so a page
        # that reflects the whole description outranks one matching a generic word twice.
        wide_lead = sum(1 for term in wide if clue_word(term) in lead)
        wide_all = sum(1 for term in wide if clue_word(term) in folded)
        # One shared title word does not disambiguate equally plausible descriptions.
        evidence = (
            wide_all + credit + dated,
            wide_lead,
            named if named > 1 else 0,
        )
        scored.append((evidence, title, page))


def _creator_in_lead(pick: Pick, page: Pick) -> bool:
    """Require the reference and the catalog to agree on a credited maker."""
    tokens = set(_tokens(str(page.record.facts.get("summary") or "")))
    for name in _names(pick):
        # A museum credit often ends with a nationality and life dates.
        parts = _tokens(name.split("(", 1)[0].split(",", 1)[0])
        if parts and len(parts[-1]) >= 3 and parts[-1] in tokens:
            return True
    return False


def _title_words(title: str) -> list[str]:
    return [w for w in _tokens(title) if w not in {"a", "an", "the", "of"}]


def _book_record(run: Run, picks: list[Pick], route: HoldingsRoute, page: Pick) -> Pick | None:
    """A title can have several work keys. Compare editions only within one author and year."""
    words = _title_words(route.title or "")
    matched = [
        p for p in picks if _eligible(p, route, ()) and _title_words(p.record.title) == words
    ]
    summary = str(page.record.facts.get("summary", ""))
    # A catalog can carry separate records under a surname and a full byline.
    # Prefer the full primary credit that is also present in the reference.
    credited = [
        p
        for p in matched
        if _names(p)
        and len(_tokens(_names(p)[0])) > 1
        and f" {_norm(_names(p)[0])} " in f" {_norm(summary)} "
    ]
    if credited:
        matched = credited
    lead = _first_sentence(summary)
    years = {int(y) for y in _YEAR_RE.findall(lead)}
    dated = [p for p in matched if _year_values(p).intersection(years)]
    if len(years) == 1 and dated:
        matched = dated
    if len(matched) < 2 or len({tuple(_names(p)[:1]) for p in matched}) != 1:
        return _select(matched, route, ())
    first_year = matched[0].record.facts.get("first_publish_year")
    if type(first_year) is not int or not all(
        p.record.facts.get("first_publish_year") == first_year for p in matched
    ):
        return _select(matched, route, ())
    counts = [
        (count, p) for p in matched if type(count := p.record.facts.get("edition_count")) is int
    ]
    counts.sort(key=lambda v: v[0], reverse=True)
    if len(counts) != len(matched) or counts[0][0] == counts[1][0]:
        return None
    run.note(
        "Several catalog records share a title, author and year. "
        "The cited work groups the most editions in the search results."
    )
    return counts[0][1]


async def _confirm_title(
    run: Run, route: HoldingsRoute, found: tuple[str | Pick, Pick]
) -> tuple[Pick, Pick] | None:
    """Ask the publisher for the proposed title and keep only its own record."""
    title, page = found
    if isinstance(title, Pick):
        run.note("The museum and reference agree on title and artist and supply distinct clues.")
        return title, page
    if not run.remaining:
        run.note("Call budget reached before the catalog could confirm the title.", incomplete=True)
        return None
    derived = route.model_copy(update={"title": title, "terms": ()})
    named = route.creator if route.creator_strict else None
    if route.collection == "book":
        # Articles differ between catalogs. Ignore them in the search and verify
        # the returned title and credit before selecting an edition.
        words = _title_words(title)
        query = (
            f"title:({' '.join(words)})"
            if len(words) >= 2
            else _book_query(title, named, route.year, ())
        )
        if not query:
            return None
        calls = [call("openlibrary", "books.search", query=query, limit=20)]
    else:
        museums: list[Museum] = [route.museum] if route.museum else ["artic", "clevelandart"]
        calls = _art_calls(museums, title, named, ())
    groups = await run.read_many(calls, 20, columns=_COLUMNS[route.collection])
    candidates = [pick for group in groups for pick in group]
    picks = [pick for pick in candidates if _creator_in_lead(pick, page)]
    summary = str(page.record.facts.get("summary") or "")
    if route.creator_strict:
        clues = {
            clue_word(w)
            for w in _tokens(summary + " " + str(page.record.facts.get("extract") or ""))
        }
        if not any(clue_word(w) in clues for w in route.terms):
            picks = [p for p in picks if _content_hits(route.terms, p)]
    elif (
        not picks
        and route.collection == "book"
        and not route.creator
        and not re.search(r"\b(?:by|author|written|wrote|published by)\b", summary, re.I)
    ):
        # Only an unambiguous catalog title is worth returning as a candidate.
        matching = [p for p in candidates if _title_words(p.record.title) == _title_words(title)]
        if len(matching) == 1:
            picks = matching
    selected = (
        _book_record(run, picks, derived, page)
        if route.collection == "book"
        else _select(picks, derived, ())
    )
    if selected is None:
        run.note("The publisher's own catalog did not confirm the described work.", incomplete=True)
        return None
    return selected, page


def _medium(text: str) -> str | None:
    kinds = {
        "Painting": r"\b(?:painter|painted|painting|canvas)\b",
        "Photograph": r"\b(?:photographer|photographed|photograph|photo)\b",
    }
    matches = [name for name, regex in kinds.items() if re.search(regex, text, re.I)]
    return matches[0] if len(matches) == 1 else None


def _subject_evidence(pick: Pick, route: HoldingsRoute, clues: set[str]) -> set[str]:
    facts = pick.record.facts
    if facts.get("artwork_type") != route.artwork_type or not facts.get("authors"):
        return set()
    if route.creator and route.creator_strict and not _creator_match(route.creator, pick):
        return set()
    labels = facts.get("labels")
    if not isinstance(labels, list):
        return set()
    # Require distinct whole subject tags, including one word in the object's own title.
    hits = {clue_word(_norm(v)) for v in labels if isinstance(v, str)} & clues
    if len(hits) < _MIN_CLUES or not hits.intersection(map(clue_word, _tokens(pick.record.title))):
        return set()
    return hits


async def _museum_detail(run: Run, route: HoldingsRoute, picks: list[Pick]) -> Pick | None:
    if not route.artwork_type or not run.remaining:
        return None
    # Short words absent from the ranked search can be decisive subject headings.
    clues = {
        clue_word(word)
        for word in _tokens(run.request.question)
        if len(word) >= 3 and word not in _STOPWORDS and word not in _FRAMING_WORDS
    }
    supported = [p for p in picks if _subject_evidence(p, route, clues)]
    if len(supported) != 1 or not (lookup := supported[0].record.detail):
        return None
    candidate = supported[0].record
    detail = await run.read(
        RecordCall.model_validate(lookup.model_dump()), 1, columns=_COLUMNS["art"]
    )
    if len(detail) != 1:
        return None
    item = detail[0].record
    tags = _subject_evidence(detail[0], route, clues)
    if (
        item.id != candidate.id
        or item.title != candidate.title
        or not tags
        or item.facts.get("authors") != candidate.facts.get("authors")
    ):
        return None
    run.note(
        "One object in the retrieved museum page matches the requested medium, a title clue "
        "and these subject headings — " + ", ".join(sorted(tags)) + ". The museum detail "
        "record confirmed the identifier, title and artist."
    )
    return detail[0]


async def collect(run: Run, route: Route) -> list[Row]:
    """Read the search, keep only records the publisher's fields support, cite one."""
    if not isinstance(route, HoldingsRoute):
        raise TypeError("collect() needs a HoldingsRoute")
    if not route.calls:
        return []
    size = 20
    groups = await run.read_many(route.calls, size, columns=_COLUMNS[route.collection])
    picks = [pick for group in groups for pick in group]
    if route.exact:
        if not picks:
            run.note("The publisher returned no record for the requested identifier.")
            return []
        return [_row(picks[0], route)]
    if any(groups) and not all(groups):
        run.note("One requested source returned no records.")
    selected = _select(picks, route, route.terms)
    if not route.title and not route.year and route.collection in ("book", "art"):
        # Subject headings can match other books, studies or scenes by the same
        # artist. Only a unique titular subject can stand on the catalog alone.
        eligible = [p for p in picks if _eligible(p, route, route.terms)]
        if selected and (
            len(eligible) != 1
            or len(set(route.terms).intersection(_tokens(selected.record.title))) < 2
            or route.collection == "book"
        ):
            selected = None
    if picks and not route.title and route.collection == "film":
        comparison = await _reference(run, route, picks)
        if comparison:
            holding, page = comparison
            row = _row(holding, route)
            row.fields.update({"reference_" + k: v for k, v in page.row().fields.items()})
            run.note("Compared the work's title and creator to the encyclopedia record.")
            return [row]
        run.note("Could not verify the described film independently.", incomplete=True)
        return []
    if selected is None and route.alternatives and (route.title or route.year):
        columns = _COLUMNS[route.collection]
        for substitute in route.alternatives:
            whole = await run.read_many([substitute], size, columns=columns)
            alternate = [pick for group in whole for pick in group]
            selected = _select(alternate, route, route.terms)
            if selected is not None:
                run.note("A broader publisher query supplied the match.")
                break
    if selected is None and route.artwork_type:
        selected = await _museum_detail(run, route, picks)
    if selected is None and not route.title and route.collection in ("book", "art"):
        found = await _described_title(run, route, picks)
        if found is not None:
            confirmed = await _confirm_title(run, route, found)
            if confirmed is not None:
                holding, page = confirmed
                row = _row(holding, route)
                row.fields.update({"reference_" + k: v for k, v in page.row().fields.items()})
                if route.collection == "book" and "first_publish_year" in row.fields:
                    summary = str(page.record.facts.get("summary", ""))
                    years = set(_YEAR_RE.findall(_first_sentence(summary)))
                    catalog_year = row.fields["first_publish_year"]
                    if len(years) == 1 and str(catalog_year.value) not in years:
                        if route.asks_date:
                            row.conflicts["first_publish_year"] = [
                                catalog_year,
                                row.fields["reference_summary"],
                            ]
                        run.note(
                            "The catalog's first publication year differs from the date in "
                            "the reference lead. Check the edition before citing a date."
                        )
                if _creator_in_lead(holding, page):
                    run.note(
                        "The catalog and encyclopedia agree on the title and credited creator."
                    )
                else:
                    for cell in row.fields.values():
                        cell.confidence = "candidate"
                    gap = "The title matches but the reference does not verify the catalog credit."
                    row.gaps["creator_confirmation"] = gap
                    run.note(gap, incomplete=True)
                return [row]
    if selected is None:
        run.note(
            "No publisher record matched the requested title, creator and date closely enough.",
            incomplete=True,
        )
        return []
    return [_row(selected, route)]


def _asks_for_list(text: str) -> bool:
    """A plural subject can describe one catalog object, such as a book about prints."""
    plural = _LIST_RE.search(text)
    if plural is None:
        return False
    if re.search(r"\b(?:each|every|both|all|multiple|several|list|enumerate)\b", text, re.I):
        return True
    if re.search(r"\b(?:which|what|how many)\s+$", text[:plural.start()], re.I):
        return True
    return not re.search(
        r"\b(?:work|artwork|object|catalog(?:ue)?|accession|item|book) (?:identifier|number|id)\b",
        text,
        re.I,
    )


def _interpret_art(text: str, suggestion: str | None) -> Route | None:
    named = _named_museums(text)
    if _UNSUPPORTED_MUSEUM_RE.search(text) and not named:
        return None
    if len(named) == 2:
        return Route(
            clarify=(
                "Which museum holds that work: the Art Institute of Chicago or "
                "the Cleveland Museum of Art?"
            ),
            scope="Art museum collection metadata",
        )
    museum, implied = _museum(text)
    if museum is None and (_OTHER_ART_CITY_RE.search(text) or _OTHER_ART_COUNTRY_RE.search(text)):
        return None
    accession = _accession(text)
    if accession:
        if not implied:
            if (
                not named
                and not _ARTIC_NAMED_RE.search(text)
                and not _CLEVELAND_NAMED_RE.search(text)
            ):
                # A bare accession number does not say which of the supported
                # museums the reader means; asking is cheaper than guessing.
                return Route(
                    clarify=(
                        "Which museum holds that object: the Art Institute of Chicago or "
                        "the Cleveland Museum of Art?"
                    ),
                    scope="Art museum collection metadata",
                )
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
    creator, strict = _creator_facts(text, title=title)
    year = _year(text, title)
    exclude = _negation_tokens(text)
    subject = text
    artist = _ARTIST_SUBJECT.match(text)
    if artist and (name := _clean_creator(artist["artist"])):
        creator, strict = name, True
        subject = artist["subject"]
    terms = _content_terms(subject, title, creator, year, exclude=exclude)
    clues = _content_terms(subject, title, creator, year, exclude=exclude, limit=_WIDE_CLUES)
    # An implied museum is still a geographical constraint, and a possession
    # clause describes a work even when its title words are buried.
    named_place = bool(named or _SUPPORTED_COLLECTION_RE.search(text) or implied)
    listing = _asks_for_list(text)
    described = (
        artist is not None or _work_topic(text) or _HOLDING_FRAME_RE.search(text)
    ) and not listing
    if not (
        title
        or suggestion
        or (_indirect(text) and not listing)
        or described
        or (named_place and terms and not listing)
    ):
        return None
    if not any((title, creator, terms)):
        return None
    if not title and (_ART_MARKET_RE.search(text) or _ART_VISIT_RE.search(text)):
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
        artwork_type=_medium(text) if museum == "artic" and not title and not year else None,
        title=title,
        creator=creator,
        creator_strict=strict,
        year=year,
        terms=terms,
        clues=clues,
        exclude=exclude,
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
    creator, strict = _creator_facts(text, title=title, author_first=True)
    year = _year(text, title)
    exclude = _negation_tokens(text)
    terms = _content_terms(
        text, title, creator, year, creator_is_field=strict, exclude=exclude
    )
    clues = _content_terms(
        text, title, creator, year, creator_is_field=strict, exclude=exclude, limit=_WIDE_CLUES
    )
    # A request for several works is a list, not a description of one work.
    listing = _asks_for_list(text)
    described = (
        _work_topic(text) or _HOLDING_FRAME_RE.search(text)
    ) and not listing
    if not (
        title
        or suggestion
        or described
        or (_BOOK_RECORD_RE.search(text) and creator and not listing)
    ):
        return None
    if not any((title, creator, terms)):
        return None
    named = creator if strict else None
    query = _book_query(title, named, year, terms)
    if not query:
        return None
    shorter = _book_query(title, named, None, terms)
    calls = [call("openlibrary", "books.search", query=query, limit=20)]
    alternatives = []
    if shorter and shorter != query:
        alternatives.append(call("openlibrary", "books.search", query=shorter, limit=20))
    if title and named:
        title_only = _book_query(title, None, year, terms)
        if title_only and title_only not in {query, shorter}:
            alternatives.append(call("openlibrary", "books.search", query=title_only, limit=20))
    return HoldingsRoute(
        collection="book",
        monograph=bool(re.search(r"\bmonograph\b", text, re.I)),
        title=title,
        creator=creator,
        creator_strict=strict,
        year=year,
        asks_date=year is not None or bool(_DATE_ASK_RE.search(text)),
        terms=terms,
        clues=clues,
        exclude=exclude,
        calls=calls,
        alternatives=alternatives,
        subject=title or creator or " ".join(terms[:3]),
        scope="Open Library book records",
    )


def _interpret_film(text: str, suggestion: str | None) -> Route | None:
    title = explicit_title(text) or _suggestion(suggestion)
    creator, strict = _creator_facts(text, title=title)
    year = _year(text, title)
    exclude = _negation_tokens(text)
    terms = _content_terms(text, title, creator, year, exclude=exclude)
    described = (
        _work_topic(text) or _HOLDING_FRAME_RE.search(text)
    ) and not _LIST_RE.search(text)
    if not (title or suggestion or _indirect(text) or described):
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
        creator_strict=strict,
        year=year,
        terms=terms,
        exclude=exclude,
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
