"""Route indirect questions about museum, book and film-archive holdings.

The collection parser handles identifiers and quoted titles.  This module adds the
complementary case: a question describes a work without naming it, so the title is
either supplied by the caller's local language model as a *candidate* or inferred
from a bounded publisher search.  Candidate titles are never facts; :func:`collect`
keeps a record only when the publisher's own title, creator or date field supports
it, and cites the selected record through :meth:`Pick.fact`.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Awaitable, Callable
from typing import Literal

from pydantic import Field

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
    # A lower-case verb after the title belongs to the question; the same word
    # capitalised is part of a title-cased name ("Their Eyes Were Watching God").
    r"|\s+(?-i:hangs|is|was|are|were|belongs?|held|survives?|appears?|catalogued?|dates?|"
    r"depicts?|shows?|contains?|comes?|represents?|carries?|have|has|had|do|does|did|"
    r"(?:first\s+)?(?:published|released|printed|issued|appeared|came\s+out))\b"
    # A catalogue named after the title says where to look, not what the work is called.
    r"|\s+(?:in|at|from|of)\s+(?:the\s+)?(?:art\s+institute|cleveland\s+(?:museum|art)|"
    r"open\s+library|internet\s+archive)\b"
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
    r"depicted|introduc\w+|braid\w*|argu\w+|chronicl\w+|explor\w+|examin\w+|describ\w+|tell\w*|"
    r"follow\w*|concern\w+|cover\w+)"
)
_TOPIC_RE = re.compile(rf"\b{_WORK_NOUN}\b[^.;?!]{{0,40}}?\b{_TOPIC_LINK}\b", re.I)
_LIST_RE = re.compile(
    r"\b(?:paintings|artworks|pictures|portraits|sculptures|drawings|prints|murals|books|"
    r"novels|films|movies|works)\b",
    re.I,
)
# A literary form names a work as well: "Woolf's essay A Room of One's Own".
_LITERARY_FORM = r"(?:essays?|poems?|plays?|short stor(?:y|ies)|novellas?)"
_OBJECT_TITLE_RE = re.compile(rf"\b(?:{_WORK_NOUN}|{_LITERARY_FORM})\b", re.I)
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
    shows show depicts depict portrays portray illustrates illustrate represents represent
    say says said assign assigns assigned nonfiction among amongst
    across along around beyond within without toward towards upon onto against behind beside near
    cataloguing cataloging recorded identifiers identifier carries carry assigned gives
    given appears appearance needs need needed wants want wanted lists list canonical
    full titled identifying identify listed listing entries entry per huge vast massive
    enormous giant wide sweeping glowing main principal present presents day monograph
    treatises object objects medium mediums credit credits credited publication
    publications bibliography bibliographies painter painters maker makers introduced
    introduces braids braided describes describe explores explored argues argued
    examines examine examined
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
    # Quoted phrases the question gives as the work's topic ("about "the problem ...").
    phrases: tuple[str, ...] = ()
    exact: bool = False
    # A phrase the wording set off like a title ("..., The Old Guitarist"). It stays a
    # candidate: the publisher's record must carry it, otherwise the description decides.
    candidate_title: str | None = None
    # The searches that describe the work without the candidate title.
    described_calls: list[RecordCall] = Field(default_factory=list)
    # The maker was inferred from word order, not from "by" or a possessive, so it
    # binds only while the publisher's own credits confirm the name.
    creator_inferred: bool = False
    # Broad catalog class the wording names ("painting", "print"), checked against the
    # publisher's own type field when it carries one.
    object_kind: str | None = None
    # The wording places the work in a series ("the sequel", "third book"). Without it a
    # description names the work that introduces its subject, not a later installment.
    series_wording: bool = False
    # The question's own words, which a record's title can echo without being named.
    wording: str = ""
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
_SOURCE_NAME_RE = re.compile(
    r"\b(?:art institute(?: of chicago)?|open library|internet archive)\b", re.I
)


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
    # A word the question sets in quotes is the question's own name for the subject.
    quoted = {token for value, _ in _quotes(text) for token in _tokens(value)}
    # The name of the catalog being asked is not a word of the description.
    text = _SOURCE_NAME_RE.sub(" ", text)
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
            proper = int(
                (position > 0 and offset == 0 and raw[:1].isupper()) or token in quoted
            )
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


def _title_cased(title: str) -> bool:
    """True when every word that is not a connector starts with a capital letter."""
    words = [word for word in title.split() if word.casefold() not in _APPOSITIVE_CONNECTORS]
    return len(words) >= 3 and all(word[:1].isupper() or word[:1].isdigit() for word in words)


def _clean_title(value: str, *, quoted: bool = False) -> str | None:
    title = _trim(value)
    if title is None:
        return None
    if len(title) > 200 or not re.search(r"[A-Za-zÀ-ÿ]", title):
        return None
    # "That Which I Should Have Done" opens like a description but is set as a title.
    if _DESCRIPTION_START_RE.match(title) and not (quoted and _title_cased(title)):
        return None
    if not _CAPITAL_START_RE.match(title):
        return None
    if _ARTICLE_START_RE.match(title):
        remainder = title.split(" ", 1)[1] if " " in title else ""
        if remainder and not _CAPITAL_START_RE.match(remainder):
            return None
    return title


# A quoted phrase after one of these words is the topic of the work, not its title.
_TOPIC_QUOTE_RE = re.compile(
    r"\b(?:about|on|regarding|concerning|dubbed|nicknamed|phrase|term|expression|saying|"
    r"slogan|motto|words|notion|idea|concept)\s+(?:the\s+|a\s+|an\s+)?$",
    re.I,
)
# "is titled X", "called X": the wording itself says what follows is the title.
_MARKED_TITLE_RE = re.compile(r"(?<![-\w])(?:titled|entitled|called)\s+(?=\S)", re.I)


def topic_quote(text: str, start: int) -> bool:
    """True when the quote that opens at ``start`` states what the work discusses."""
    return bool(_TOPIC_QUOTE_RE.search(text[max(0, start - 30) : start]))


def _topic_phrases(text: str) -> tuple[str, ...]:
    """Quoted phrases the question gives as what the work is about, not as its title."""
    found: list[str] = []
    for value, start in _quotes(text):
        phrase = _collapse(value).strip(" ,;.")
        if topic_quote(text, start) and 2 <= len(phrase.split()) <= 10:
            found.append(phrase)
    return tuple(found)


def explicit_title(text: str) -> str | None:
    """Return a title the question itself names, never a description of the work."""
    for value, start in _quotes(text):
        if re.search(r"\bby\s*$", text[max(0, start - 16) : start], re.I):
            continue
        if topic_quote(text, start):
            continue
        cleaned = _clean_title(value, quoted=True)
        if cleaned:
            return cleaned
    for marked in _MARKED_TITLE_RE.finditer(text):
        rest = re.split(_TITLE_STOP, text[marked.end() :], maxsplit=1, flags=re.I)[0]
        cleaned = _clean_title(rest)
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


def _possessed_title(text: str) -> str | None:
    """A capitalised phrase the question gives as a museum's own object.

    "The Cleveland Museum of Art's Krishna Lifting Mount Govardhan" names an object
    in that collection without a work noun.  The phrase is only a candidate: the
    caller keeps it when the museum's own record carries the same title.
    """
    for pattern in (_ARTIC_NAMED_RE, _CLEVELAND_NAMED_RE):
        for match in pattern.finditer(text):
            tail = re.match(r"['\u2019]s\s+(?=\S)", text[match.end() :])
            if not tail:
                continue
            rest = text[match.end() + tail.end() :]
            rest = re.split(_TITLE_STOP, rest, maxsplit=1, flags=re.I)[0]
            cleaned = _clean_title(rest)
            # A lower-case work noun at the end describes an object ("Mary Cassatt print").
            if cleaned and not re.search(rf"(?-i:\b{_WORK_NOUN}$)", cleaned):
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


# Family names often carry lower-case particles: "Vincent van Gogh", "Leonardo da Vinci".
_CAP = r"[A-ZÀ-ÖØ-Þ][\w'\u2019.-]*"
_PARTICLE = r"(?:van|von|der|den|de|del|della|di|da|dos|das|du|la|le|el|al|bin|ibn|ter|ten|af|zu|y)"
_POSSESSIVE_RE = re.compile(rf"\b({_CAP}(?:\s+(?:{_PARTICLE}\s+)*{_CAP}){{0,3}})['\u2019]s\b")
# A possessive before one of these heads names the maker of that work.
_WORK_HEAD = (
    r"(?:novel|book|monograph|treatise|painting|canvas|portrait|print|drawing|sculpture|"
    r"film|movie|story|memoir|biography|essay|poem|play|opera|symphony|album|work|piece|"
    r"watercolou?r|etching|lithograph|woodcut|photograph|mural|landscape|cityscape|seascape|"
    r"masterpiece|sketch|autobiography|trilogy|saga|epic)"
)
# A preposition or verb starts a new clause, so a work head after one of them belongs to
# another noun phrase and the possessive before it does not name that work's maker.
_MODIFIER_STOP = (
    r"(?:of|on|in|at|about|for|with|and|or|but|that|which|who|whose|is|was|are|were|by|from|"
    r"to|has|had|have|does|did|as|when|where|than|into|over|under|after|before|"
    r"a|an|the|this|that|these|those|his|her|its|their|my|our|your)"
)
_MODIFIERS = rf"(?:(?!{_MODIFIER_STOP}\b)[\w'\u2019-]+\s+){{0,3}}"


# How many description words rank candidate pages, beyond the few that drive the search.
_WIDE_CLUES = 10

_PLACES = frozenset({"chicago", "cleveland", "illinois", "ohio", "art institute"})


def _possessors(text: str, title: str | None) -> list[tuple[str, re.Match[str]]]:
    """Possessive names in the question that could be the owner of a work.

    Narrative introductions are possessive too ("There's a book that ...") and a
    topic owns its subject ("Gödel's theorems"), but neither names the maker.  So
    does a museum ("the Cleveland Museum of Art's photograph") and the title itself
    ("Midnight's Children"), so none of them displaces the name that does.
    """
    inside = [
        match.span()
        for pattern in (_ARTIC_NAMED_RE, _CLEVELAND_NAMED_RE, _SOURCE_NAME_RE)
        for match in pattern.finditer(text)
    ]
    titled = set(_tokens(title or ""))
    found: list[tuple[str, re.Match[str]]] = []
    for match in _POSSESSIVE_RE.finditer(text):
        name = _clean_creator(match[1])
        if not name or _norm(name) in _PLACES or _NOT_A_PERSON_RE.search(name):
            continue
        if any(start <= match.start(1) < end for start, end in inside):
            continue
        if titled and set(_tokens(name)) <= titled:
            continue
        found.append((name, match))
    return found


_NAME = rf"{_CAP}(?:\s+(?:{_PARTICLE}\s+)*{_CAP}){{1,3}}"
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


_ART_HEAD = (
    r"(?:paintings?|canvas(?:es)?|portraits?|sculptures?|drawings?|prints?|murals?|"
    r"watercolou?rs?|landscapes?|cityscapes?|seascapes?|still lifes?|altarpieces?|etchings?|"
    r"lithographs?|woodcuts?|photographs?|sketch(?:es)?|masterpieces?|artworks?|pictures?|"
    r"tapestr(?:y|ies))"
)
_BOOK_HEAD = (
    r"(?:books?|novels?|novellas?|memoirs?|biograph(?:y|ies)|autobiograph(?:y|ies)|"
    r"monographs?|treatises?|trilog(?:y|ies)|sagas?)"
)
_NOT_A_MAKER_WORD = frozenset(
    "which what who whom whose another each every any some one this that these those "
    "the a an in on at by of for from with about".split()
)


def _maker_first(text: str, title: str | None, head: str) -> str | None:
    """The person named just before a work noun: "Which Mary Cassatt painting ...".

    A maker is a name of two or more words immediately before the work noun, with at
    most a few describing words between them.  The name is a claim about the creator,
    so the caller keeps it only while the publisher's own records credit that person.
    """
    pattern = re.compile(
        rf"(?P<name>{_NAME})(?:\s+(?!{_MODIFIER_STOP}\b)[a-z0-9][\w'\u2019-]*){{0,3}}?\s+{head}\b"
    )
    for match in pattern.finditer(text):
        words = match["name"].split()
        # A possessive owner ("the Institute's Mary Cassatt print") is another entity.
        for index in range(len(words) - 1, -1, -1):
            if re.search(r"['\u2019]s$", words[index]):
                words = words[index + 1 :]
                break
        while len(words) > 1 and (
            _norm(words[0]) in _NOT_A_MAKER_WORD
            or _norm(words[0]) in _STOPWORDS
            or _norm(words[0]) in _FRAMING_WORDS
        ):
            words.pop(0)
        if len(words) < 2:
            continue
        name = _clean_creator(" ".join(words))
        if not name or len(_tokens(name)) < 2:
            continue
        if _norm(name) in _PLACES or _NOT_A_PERSON_RE.search(name):
            continue
        if title and set(_tokens(name)).intersection(_tokens(title)):
            continue
        return name
    return None


_APPOSITIVE_CONNECTORS = frozenset(
    "of the a an and in on at to for from with de la le du des van von del di".split()
)
_APPOSITIVE_ARTICLES = frozenset("the a an le la les el il der die das".split())
_CLAUSE_OPENERS = frozenset(
    "and but or so also then what which who whom where when why how i it its this that these "
    "those there he she they we you not no yes".split()
)


def _appositive_title(text: str, creator: str | None) -> str | None:
    """A capitalised phrase set off by a comma after a description: "..., The Old Guitarist".

    This is only a candidate title.  It is kept when the publisher's record carries the
    same title (and creator), and dropped otherwise, so a person's name or a place that
    happens to follow a comma cannot become an answer.
    """
    for comma in re.finditer(r",\s+", text):
        if not _OBJECT_TITLE_RE.search(text[: comma.start()]):
            continue
        chunk = re.split(r"[,;:?!()\u2014\u2013]|\.(?=\s|$)", text[comma.end() :], maxsplit=1)[0]
        kept: list[str] = []
        for word in chunk.split():
            if word[:1].isupper() or word[:1].isdigit():
                kept.append(word)
            elif word.casefold() in _APPOSITIVE_CONNECTORS:
                kept.append(word)
            else:
                break
        while kept and kept[-1].casefold() in _APPOSITIVE_CONNECTORS:
            kept.pop()
        if len(kept) < 2 or kept[0].casefold() in _CLAUSE_OPENERS:
            continue
        phrase = " ".join(kept)
        # Two plain capitalised words read as a person; a title has an article, a
        # connecting word or at least three words.
        titled = (
            kept[0].casefold() in _APPOSITIVE_ARTICLES
            or len(kept) >= 3
            or any(word.casefold() in _APPOSITIVE_CONNECTORS for word in kept)
        )
        if not titled or len(phrase) > 80:
            continue
        if _NOT_A_PERSON_RE.search(phrase) or _PLACES.intersection(_tokens(phrase)):
            continue
        if _YEAR_RE.fullmatch(phrase) or (
            creator and set(_tokens(creator)).issubset(_tokens(phrase))
        ):
            continue
        cleaned = _clean_title(phrase)
        if cleaned:
            return cleaned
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
    owners = _possessors(text, title)
    if not owners:
        return None, False
    name = owners[0][0]
    for owner, match in owners:
        if _norm(owner) != _norm(name):
            continue
        rest = text[match.end() :]
        if re.match(r"^\s*(?:id|identifier|number)\s+(?:is|did|do|does|was|has)\b", rest, re.I):
            continue
        strict = bool(re.match(rf"\s+(?:\d{{4}}\s+)?{_MODIFIERS}{_WORK_HEAD}\b", rest, re.I))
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


def _words_only(query: str) -> str:
    """Drop a lone dash or symbol: a museum search reads it as an operator."""
    return " ".join(word for word in query.split() if re.search(r"\w", word))


def _art_calls(
    museums: list[Museum], title: str | None, creator: str | None, terms: tuple[str, ...]
) -> list[RecordCall]:
    if title:
        query = " ".join(part for part in (creator, title) if part)
    else:
        query = " ".join(part for part in (creator, *terms[:4]) if part)
    query = _words_only(query)[:300]
    return [call(museum, "artworks.search", query=query, limit=20) for museum in museums]


def _art_alternatives(
    museums: list[Museum], title: str | None, creator: str | None, terms: tuple[str, ...]
) -> list[RecordCall]:
    if title:
        shorter = title
    else:
        shorter = " ".join(part for part in (creator, *terms[:2]) if part)
    query = _words_only(shorter)[:300]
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


_INFLECTIONS = ("ing", "ers", "er", "ed", "es")


def _stem(token: str) -> str:
    """Fold an inflected word to one stem: bathing and bathers both read as bath."""
    word = clue_word(token)
    for suffix in _INFLECTIONS:
        if word.endswith(suffix) and len(word) - len(suffix) >= 4:
            return word[: -len(suffix)]
    return word


def _content_hits(terms: tuple[str, ...], pick: Pick) -> int:
    haystack = set(_tokens(pick.record.title))
    # The museum's own place and class of object describe the work as well.
    for name in ("place_of_origin", "artwork_type", "object_type"):
        value = pick.record.facts.get(name)
        if isinstance(value, str):
            haystack.update(_tokens(value))
    for value in _names(pick):
        haystack.update(_tokens(value))
    subjects = pick.record.facts.get("subjects")
    if not isinstance(subjects, list):
        subjects = pick.record.facts.get("labels")
    if isinstance(subjects, list):
        for value in subjects:
            haystack.update(_tokens(str(value)))
    description = pick.record.facts.get("description")
    if isinstance(description, str):
        haystack.update(_tokens(description))
    folded = {_stem(word) for word in haystack}
    return sum(1 for term in terms if _stem(term) in folded)


def _eligible(pick: Pick, route: HoldingsRoute, terms: tuple[str, ...]) -> bool:
    if route.artwork_type and pick.record.facts.get("artwork_type") not in (
        None,
        route.artwork_type,
    ):
        return False
    # Either museum names its own class of object; a different class cannot be the work.
    if route.object_kind:
        kind = pick.record.facts.get("artwork_type") or pick.record.facts.get("object_type")
        if isinstance(kind, str) and route.object_kind.casefold() not in kind.casefold():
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
    "art": ("medium", "artwork_type", "object_type"),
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


# The leading fields of `_ranked`: title, spelling, year, description words and creator.
# What follows them (credit, date) only orders duplicates of one work.
_IDENTITY_FIELDS = 5


def _object_class(pick: Pick) -> str:
    kind = pick.record.facts.get("artwork_type") or pick.record.facts.get("object_type")
    return _norm(kind) if isinstance(kind, str) else ""


def _credit_names(pick: Pick) -> frozenset[str]:
    return frozenset(_norm(name) for name in _names(pick) if _norm(name))


def _same_title(
    picks: list[Pick], route: HoldingsRoute, terms: tuple[str, ...]
) -> list[Pick]:
    """Eligible art records that equal the requested title in every identifying field.

    Records that tie there differ only in how complete the publisher's credit and
    date are, which says which duplicate is richer and not which object was meant.
    """
    if route.collection != "art" or not route.title:
        return []
    ranked = [(_ranked(p, route, terms), p) for p in picks if _eligible(p, route, terms)]
    if not ranked:
        return []
    best = max(score[:_IDENTITY_FIELDS] for score, _ in ranked)
    return [p for score, p in ranked if score[:_IDENTITY_FIELDS] == best]


def _distinct_objects(group: list[Pick]) -> bool:
    """True when records sharing one title are different kinds of object or maker."""
    classes = {value for value in map(_object_class, group) if value}
    credits = {value for value in map(_credit_names, group) if value}
    return len(classes) > 1 or len(credits) > 1


def _select(picks: list[Pick], route: HoldingsRoute, terms: tuple[str, ...]) -> Pick | None:
    eligible = [pick for pick in picks if _eligible(pick, route, terms)]
    if not eligible:
        return None
    # A title shared by a painting and a sculpture does not say which was meant, and
    # a fuller credit or an earlier date does not either.
    if _distinct_objects(_same_title(picks, route, terms)):
        return None
    ranked = [(_ranked(p, route, terms), p) for p in eligible]
    best = max(score for score, _ in ranked)
    hits = [p for score, p in ranked if score == best]
    return hits[0] if len(hits) == 1 else None


def _title_candidates(run: Run, route: HoldingsRoute, picks: list[Pick]) -> list[Row]:
    """Label every record that answers to the requested title, when they are different objects."""
    group = _same_title(picks, route, ())
    if not _distinct_objects(group):
        return []
    rows = []
    for pick in group:
        row = _row(pick, route)
        for cell in row.fields.values():
            cell.confidence = "candidate"
        row.gaps["ambiguous"] = (
            f"Several different objects share the title {route.title}; "
            "name the kind of object, the maker or the date to select one."
        )
        rows.append(row)
    run.note(
        f"{len(group)} catalog records share the title {route.title} but are different "
        "objects (" + ", ".join(sorted({_object_class(p) or "unclassified" for p in group}))
        + "). None was selected; each is listed as a candidate.",
        incomplete=True,
    )
    return rows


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
# Encyclopedia searches one description may spend before giving up.
_PAGE_SEARCHES = 5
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
    # A creator's bibliography or catalogue of works is a list, not one of the works.
    if re.search(r"\b(?:bibliography|discography|filmography|catalogue raisonn[ée])$", title, re.I):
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


# (clues met plus credit and date, clues met in the lead, shared title words, clues met)
Evidence = tuple[int, int, int, int]
Described = tuple[Evidence, "str | Pick", Pick]


def _page_queries(route: HoldingsRoute, surname: str) -> tuple[list[str], list[str]]:
    """Encyclopedia searches for a description: the two basic ones, then narrower ones.

    Each search is a few words.  Full-text search requires every word, so one stray
    word ("shows", a place) can empty a search; the narrower ones drop words instead.
    They run only while earlier searches returned pages, so a search that finds nothing
    at all does not fan out into more.
    """
    lead = [surname] if surname else []
    terms = route.terms
    first: list[str] = []
    # A quoted phrase is the surest clue a question can give; search it whole.
    for phrase in route.phrases[:1]:
        first.append(" ".join([*lead, f'"{phrase}"']))
    first.append(" ".join([*lead, *(terms[:2] if surname else terms[:3])]))
    spare = terms[2:4] if surname else terms[1:4]
    if len(spare) >= 2:
        first.append(" ".join([*lead, *spare]))
    narrower: list[str] = []
    if surname:
        # Clues beyond the four that drove the first search, then one clue at a time.
        narrower.extend(
            " ".join([surname, *route.clues[i : i + 2]]) for i in (4, 6) if route.clues[i : i + 2]
        )
        narrower.extend(f"{surname} {term}" for term in terms[1:2] + terms[:1] + terms[2:3])
    elif len(terms) >= 2:
        narrower.append(" ".join(terms[:2]))
    first = list(dict.fromkeys(q[:300] for q in first if q.strip()))
    rest = [q[:300] for q in dict.fromkeys(narrower) if q.strip() and q[:300] not in first]
    return first, rest[: max(0, _PAGE_SEARCHES - len(first))]


Settled = Callable[[list[Described]], Awaitable[bool]]


def _best_titles(scored: list[Described]) -> list[Described]:
    """One entry per work, strongest evidence first."""
    best: dict[str, Described] = {}
    for entry in scored:
        key = _norm(str(entry[1]))
        if key not in best or entry[0] > best[key][0]:
            best[key] = entry
    return sorted(best.values(), key=lambda entry: entry[0], reverse=True)


async def _described_search(
    run: Run,
    route: HoldingsRoute,
    catalog: list[Pick] | None,
    settled: Settled | None = None,
) -> tuple[list[Described], list[tuple[Pick, Pick]]]:
    """Encyclopedia works that fit a description, best evidence first, with their pages.

    Searches run until ``settled`` accepts the works found so far; by default that is
    when one work leads.
    """
    if not route.terms or not run.remaining:
        return [], []
    # Only an attribution makes the name a requirement; a possessive that merely
    # mentions a person is one more clue, and the page may never repeat it.
    names = _tokens(route.creator or "")
    attributed = bool(names) and route.creator_strict
    surname = names[-1] if attributed else ""
    # Full-text search wants a few distinctive words, not the whole description.
    parts = [surname] if surname else []
    parts.extend(route.terms[:2] if surname else route.terms[:3])
    scored: list[Described] = []
    corroborated: list[tuple[Pick, Pick]] = []
    basic, narrower = _page_queries(route, surname)
    seen_pages = False
    for index, query in enumerate([*basic, *narrower]):
        if not run.remaining or (index >= len(basic) and not seen_pages):
            break
        pages = await run.read(
            call("wikipedia", "pages.search", query=query, limit=10), 10, columns=("extract",)
        )
        seen_pages = seen_pages or bool(pages)
        searched = frozenset(clue_word(word) for word in _tokens(query.replace('"', " ")))
        _score_pages(
            run, route, pages, names, attributed, parts, catalog, scored, corroborated, searched
        )
        if corroborated:
            break
        if settled is None:
            # Look further only while the works found cannot be told apart.
            if len(_leaders(scored)) == 1:
                break
        elif await settled(_best_titles(scored)):
            break
    return _best_titles(scored), corroborated


def _leaders(scored: list[Described]) -> set[str]:
    top = max((entry[0] for entry in scored), default=None)
    return {_norm(str(entry[1])) for entry in scored if entry[0] == top}


async def _described_title(
    run: Run, route: HoldingsRoute, catalog: list[Pick] | None = None
) -> tuple[str | Pick, Pick] | None:
    """Propose a title for a description, never as a fact and never alone."""
    ranked, corroborated = await _described_search(run, route, catalog)
    if corroborated:
        if len(corroborated) == 1 and not ranked:
            return corroborated[0]
        run.note("Multiple works have supporting subject clues.", incomplete=True)
        return None
    if not ranked:
        return None
    if len(ranked) > 1 and ranked[1][0] >= ranked[0][0]:
        run.note("The description fits several works equally well.", incomplete=True)
        return None
    return ranked[0][1], ranked[0][2]


def _score_pages(
    run: Run,
    route: HoldingsRoute,
    pages: list[Pick],
    names: list[str],
    attributed: bool,
    parts: list[str],
    catalog: list[Pick] | None,
    scored: list[Described],
    corroborated: list[tuple[Pick, Pick]],
    searched: frozenset[str] = frozenset(),
) -> None:
    """Add the pages that read as the described work, with the evidence for each.

    ``searched`` holds the words of the query that returned these pages: the
    publisher's full-text index matched them in the page, even where the compact
    summary and extract do not show them.  They count toward which clues a page
    meets, never toward whether it qualifies.
    """
    wide = route.clues or route.terms
    # A quoted topic is the clearest clue; its words count even when the search kept others.
    quoted = [w for phrase in route.phrases for w in _tokens(phrase) if _clue_like(w)]
    wide = tuple(dict.fromkeys([*quoted, *wide]))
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
        # The named maker must be credited in the page's own opening sentence, with the
        # full name: a different author of the same surname, or a work that merely
        # mentions the person, does not count as that person's work.
        if attributed and not _credits_maker(body, names):
            continue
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
        wide_all = sum(1 for term in wide if clue_word(term) in folded | searched)
        # One shared title word does not disambiguate equally plausible descriptions.
        # A description names the work that introduces its subject, so a lead that calls
        # the work a later installment counts for less unless the question asks for one.
        later = 2 * int(_installment(body) and not route.series_wording)
        evidence = (
            wide_all + credit + dated - later,
            wide_lead,
            named if named > 1 else 0,
            wide_all,
        )
        scored.append((evidence, title, page))


_ORDINAL = r"(?:second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|final|last|latest|next)"
# A lead that calls the work a later installment: "the sequel to ...", "the third in his series".
_INSTALLMENT_RE = re.compile(
    rf"\b(?:sequels?|prequels?|follow-?ups?|continuations?|{_ORDINAL}\s+(?:in|of)\s+"
    rf"(?:the|his|her|their|a|an)\b|{_ORDINAL}\s+(?:novel|book|installment|instalment|volume|"
    rf"entry|film|part)\b|part\s+(?:two|three|four|ii|iii|iv))",
    re.I,
)
_SERIES_WORDING_RE = re.compile(
    rf"\b(?:sequels?|prequels?|follow-?ups?|series|installments?|instalments?|volumes?|parts?|"
    rf"{_ORDINAL}|book\s+(?:two|three|four|\d)|saga|trilogy)\b",
    re.I,
)


def _installment(summary: str) -> bool:
    """True when the reference's opening sentence calls the work a later installment."""
    return bool(_INSTALLMENT_RE.search(_first_sentence(summary)))


def _clue_like(word: str) -> bool:
    return len(word) >= 3 and word not in _STOPWORDS and word not in _FRAMING_WORDS


def _credited(tokens: set[str], names: list[str]) -> bool:
    """The surname and the given name (or its start) both appear among the tokens."""
    if not names or names[-1] not in tokens:
        return False
    first = names[0]
    if len(names) == 1 or first in tokens:
        return True
    return len(first) >= 3 and any(token[:3] == first[:3] for token in tokens)


def _credits_maker(summary: str, names: list[str]) -> bool:
    """The opening sentence credits the named person as maker ("... novel by X").

    A name later in the sentence ("set in the universe created by X") describes the
    setting, not the work's author, so only the words just after the first "by" count.
    """
    words = _tokens(_first_sentence(summary))
    if "by" in words:
        start = words.index("by") + 1
        return _credited(set(words[start : start + 10]), names)
    return _credited(set(words), names)


def _creator_in_lead(pick: Pick, page: Pick) -> bool:
    """Require the reference and the catalog to agree on a credited maker.

    The credit must stand in the reference's opening sentence with the given name as
    well as the surname, so a sibling or co-author of the same surname, and a work only
    set in the credited person's universe, are not taken for that person's work.
    """
    summary = str(page.record.facts.get("summary") or "")
    for name in _names(pick):
        # A museum credit often ends with a nationality and life dates.
        parts = _tokens(name.split("(", 1)[0].split(",", 1)[0])
        if parts and len(parts[-1]) >= 3 and _credits_maker(summary, parts):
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
    run: Run, route: HoldingsRoute, found: tuple[str | Pick, Pick], *, quiet: bool = False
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
        if not quiet:
            run.note(
                "The publisher's own catalog did not confirm the described work.", incomplete=True
            )
        return None
    return selected, page


# Reference works whose catalog record is looked up after each search.
_CONFIRMATIONS = 3


def _reference_row(run: Run, route: HoldingsRoute, holding: Pick, page: Pick) -> Row:
    """The catalog row for a work identified through its reference article."""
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
        run.note("The catalog and encyclopedia agree on the title and credited creator.")
    else:
        for cell in row.fields.values():
            cell.confidence = "candidate"
        gap = "The title matches but the reference does not verify the catalog credit."
        row.gaps["creator_confirmation"] = gap
        run.note(gap, incomplete=True)
    return row


def _quorum(route: HoldingsRoute) -> int:
    """How many of the description's clues a work must meet to stand as the answer."""
    quoted = {w for phrase in route.phrases for w in _tokens(phrase) if _clue_like(w)}
    clues = len(set(route.clues or route.terms) | quoted)
    return max(2, math.ceil(0.4 * clues)) if clues >= 2 else 1


async def _described_rows(run: Run, route: HoldingsRoute, catalog: list[Pick]) -> list[Row]:
    """Rows for a description with no title: one answer, or labelled candidates."""
    confirmed: dict[str, tuple[Evidence, Pick, Pick]] = {}
    tried: set[str] = set()

    async def settled(ranked: list[Described]) -> bool:
        """Look up the best-evidenced works in the collection; stop once one stands alone."""
        for evidence, title, page in ranked[:_CONFIRMATIONS]:
            key = _norm(str(title))
            if key not in tried and run.remaining:
                tried.add(key)
                if got := await _confirm_title(run, route, (title, page), quiet=True):
                    confirmed[key] = (evidence, *got)
        latest = {_norm(str(entry[1])): entry[0] for entry in ranked}
        for key, (evidence, holding, page) in list(confirmed.items()):
            confirmed[key] = (latest.get(key, evidence), holding, page)
        if not confirmed:
            return False
        top = max(evidence for evidence, _, _ in confirmed.values())
        # One work leads, and it meets enough of the description to stand on it. A
        # later installment leads only until the search has looked further.
        leaders = sum(evidence == top for evidence, _, _ in confirmed.values())
        lead = next(page for evidence, _, page in confirmed.values() if evidence == top)
        later = _installment(str(lead.record.facts.get("summary") or ""))
        return leaders == 1 and top[3] >= quorum and not (later and not route.series_wording)

    quorum = _quorum(route)
    ranked, corroborated = await _described_search(run, route, catalog, settled)
    if corroborated:
        if len(corroborated) == 1 and not ranked:
            found = await _confirm_title(run, route, corroborated[0])
            return [_reference_row(run, route, *found)] if found is not None else []
        run.note("Multiple works have supporting subject clues.", incomplete=True)
        return []
    if not confirmed:
        if ranked:
            run.note(
                "The publisher's own catalog did not confirm the described work.", incomplete=True
            )
        return []
    top = max(evidence for evidence, _, _ in confirmed.values())
    works = [(holding, page) for evidence, holding, page in confirmed.values() if evidence == top]
    later = len(works) == 1 and not route.series_wording
    later = later and _installment(str(works[0][1].record.facts.get("summary") or ""))
    if len(works) == 1 and top[3] >= quorum and not later:
        return [_reference_row(run, route, *works[0])]
    # Several confirmed works fit equally well, or the one found meets too few of the
    # clues, or it is a later installment of a series. Return it as a candidate for the
    # reader to check, not as the answer.
    if len(works) == 1 and later:
        note = "The best match is a later installment; the description may fit an earlier work."
        gap = "Installment: " + note
    elif len(works) == 1:
        note = f"The reference supports {top[3]} of the description's clues, fewer than {quorum}."
        gap = "Weak match: " + note
    else:
        note = "The description fits several works equally well."
        gap = "Several works fit the description; this is one candidate."
    run.note(note, incomplete=True)
    rows = []
    for holding, page in works[:_CONFIRMATIONS]:
        row = _reference_row(run, route, holding, page)
        for cell in row.fields.values():
            cell.confidence = "candidate"
        row.gaps["ambiguous"] = gap
        rows.append(row)
    return rows


_OBJECT_KINDS = {
    "Painting": r"\b(?:paintings?|canvas(?:es)?|oils?)\b",
    "Print": r"\b(?:prints?|etchings?|lithographs?|woodcuts?|woodblocks?|engravings?)\b",
    "Drawing": r"\b(?:drawings?|sketch(?:es)?|pastels?)\b",
    "Sculpture": r"\b(?:sculptures?|statues?|bronze figures?)\b",
    "Photograph": r"\b(?:photographs?|photos?)\b",
}


def _object_kind(text: str) -> str | None:
    """The one broad class of object the wording names, or None when it names several."""
    kinds = [name for name, regex in _OBJECT_KINDS.items() if re.search(regex, text, re.I)]
    return kinds[0] if len(kinds) == 1 else None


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


# A run of this many consecutive words shared with a title is the title, not a coincidence.
_ECHO_WORDS = 4


def _echo(wording: str, pick: Pick) -> int:
    """Longest run of consecutive words the question shares with the record's title.

    Descriptions often quote the title in passing ("which sculpture shows Shiva as Lord
    of the Dance"). The run must also be the whole title, parenthetical aside, so a
    longer title that merely contains the phrase does not count.
    """
    asked = _tokens(wording)
    title = _tokens(re.sub(r"\([^)]*\)", " ", pick.record.title))
    best = 0
    for start in range(len(title)):
        for end in range(len(title), start + best, -1):
            span = title[start:end]
            if any(asked[i : i + len(span)] == span for i in range(len(asked))):
                best = len(span)
                break
    return best if best == len(title) else 0


def _echoed(eligible: list[Pick], route: HoldingsRoute) -> Pick | None:
    """The one eligible record whose whole title the question states in running words."""
    runs = [(_echo(route.wording, pick), pick) for pick in eligible]
    leaders = [pick for run, pick in runs if run >= _ECHO_WORDS]
    return leaders[0] if len(leaders) == 1 else None


def _title_hits(route: HoldingsRoute, pick: Pick) -> set[str]:
    """Description words, folded for inflection, that the record's own title carries."""
    title = {_stem(word) for word in _tokens(pick.record.title)}
    return {_stem(term) for term in route.clues or route.terms} & title


def _settle(picks: list[Pick], route: HoldingsRoute) -> Pick | None:
    """Select one record, holding a description without a title to a stricter standard."""
    selected = _select(picks, route, route.terms)
    if not route.title and not route.year and route.collection in ("book", "art"):
        # Subject headings can match other books, studies or scenes by the same
        # artist. Only a unique titular subject can stand on the catalog alone.
        eligible = [p for p in picks if _eligible(p, route, route.terms)]
        if selected and (
            len(eligible) != 1
            or len(_title_hits(route, selected)) < 2
            or route.collection == "book"
        ):
            selected = None
        if selected is None:
            selected = _echoed(eligible, route)
    return selected


def _renamed(picks: list[Pick], route: HoldingsRoute) -> Pick | None:
    """The one work by the named author that a phrase search on the title returned.

    Open Library matches the title field against every title a work has been
    catalogued under, so a translation or an original-language edition comes back
    under its own title.  With the credited author confirmed and one work returned,
    the catalog itself says this work answers to the requested title.
    """
    query = str(route.calls[0].options.get("query", "")) if route.calls else ""
    if (
        route.collection != "book"
        or not route.title
        or not route.creator
        or not route.creator_strict
        or 'title:"' not in query
        or 'author:"' not in query
    ):
        return None
    works = {
        pick.record.id: pick
        for pick in picks
        if _creator_match(route.creator, pick)
        and not _excluded(pick, route.exclude)
        and not _about_creator(pick, route.creator)
        and (not route.year or _year_match(route.year, pick))
    }
    return next(iter(works.values())) if len(works) == 1 else None


def _confirmed_creator(run: Run, route: HoldingsRoute, picks: list[Pick]) -> HoldingsRoute:
    """Keep an inferred maker only while some returned record credits that person."""
    # With nothing returned there is no evidence either way; keep the reading for now.
    if not (route.creator_inferred and route.creator and picks):
        return route
    if any(_creator_match(route.creator, pick) for pick in picks):
        return route.model_copy(update={"creator_inferred": False})
    run.note(
        f"No returned record credits {route.creator}, so the name was treated as a "
        "description word rather than as the maker."
    )
    return route.model_copy(update={"creator_strict": False, "creator_inferred": False})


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
    route = _confirmed_creator(run, route, picks)
    if route.candidate_title and not route.title:
        # The wording set a phrase off like a title. Accept it only where the
        # publisher's own record carries that title and creator.
        titled = route.model_copy(update={"title": route.candidate_title, "candidate_title": None})
        chosen = _select(picks, titled, ())
        if chosen is not None:
            run.note("The title phrase in the question matches the publisher's own record title.")
            return [_row(chosen, titled)]
        if rows := _title_candidates(run, titled, picks):
            return rows
        if route.described_calls:
            groups = await run.read_many(
                route.described_calls, size, columns=_COLUMNS[route.collection]
            )
            picks = [pick for group in groups for pick in group]
            route = _confirmed_creator(run, route, picks)
    selected = _settle(picks, route)
    if selected is None and (rows := _title_candidates(run, route, picks)):
        return rows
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
    if (
        selected is None
        and route.alternatives
        and (route.title or route.year or (route.creator and route.collection != "film"))
    ):
        columns = _COLUMNS[route.collection]
        for substitute in route.alternatives:
            whole = await run.read_many([substitute], size, columns=columns)
            alternate = [pick for group in whole for pick in group]
            route = _confirmed_creator(run, route, alternate)
            selected = _settle(alternate, route)
            if selected is not None:
                run.note("A broader publisher query supplied the match.")
                break
    if selected is None and (renamed := _renamed(picks, route)) is not None:
        run.note(
            "The publisher's title search returned one work by the credited author under a "
            f"different catalogued title, {renamed.record.title}."
        )
        selected = renamed
    if selected is None and route.artwork_type:
        selected = await _museum_detail(run, route, picks)
    if selected is None and not route.title and route.collection in ("book", "art"):
        described = await _described_rows(run, route, picks)
        if described:
            return described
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
    inferred = False
    if not strict and (maker := _maker_first(text, title, _ART_HEAD)):
        creator, strict, inferred = maker, True, True
    candidate = None if title else _appositive_title(text, creator) or _possessed_title(text)
    year = _year(text, title)
    exclude = _negation_tokens(text)
    subject = text
    artist = _ARTIST_SUBJECT.match(text)
    if artist and (name := _clean_creator(artist["artist"])):
        creator, strict, inferred = name, True, False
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
        or candidate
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
    calls = _art_calls(museums, title or candidate, creator, terms)
    alternatives = _art_alternatives(museums, title, creator, terms)
    if inferred and not title:
        # A name read from word order may be a movement or nationality, not a person.
        alternatives.extend(_art_calls(museums, None, None, terms))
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
        object_kind=_object_kind(text),
        phrases=_topic_phrases(text),
        wording=text,
        title=title,
        candidate_title=candidate,
        creator=creator,
        creator_strict=strict,
        creator_inferred=inferred,
        year=year,
        terms=terms,
        clues=clues,
        exclude=exclude,
        calls=calls,
        described_calls=_art_calls(museums, None, creator, terms) if candidate else [],
        alternatives=[item for item in alternatives if item not in calls],
        subject=title or candidate or creator or " ".join(terms[:3]),
        scope=scope,
    )


def _interpret_book(text: str, suggestion: str | None) -> Route | None:
    # A quoted title belongs to the collection parser; a quoted topic is a clue here.
    if any(
        not re.search(r"\bby\s*$", text[max(0, start - 16) : start], re.I)
        and not topic_quote(text, start)
        and _clean_title(value, quoted=True)
        for value, start in _quotes(text)
    ):
        return None
    title = explicit_title(text) or _suggestion(suggestion)
    creator, strict = _creator_facts(text, title=title, author_first=True)
    inferred = False
    if not strict and (maker := _maker_first(text, title, _BOOK_HEAD)):
        creator, strict, inferred = maker, True, True
    candidate = None if title else _appositive_title(text, creator)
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
        or candidate
        or suggestion
        or described
        or (_BOOK_RECORD_RE.search(text) and creator and not listing)
    ):
        return None
    if not any((title, creator, terms)):
        return None
    named = creator if strict else None
    query = _book_query(title or candidate, named, year, () if candidate else terms)
    if not query:
        return None
    shorter = _book_query(title or candidate, named, None, () if candidate else terms)
    calls = [call("openlibrary", "books.search", query=query, limit=20)]
    alternatives = []
    described_calls: list[RecordCall] = []
    if candidate and (said := _book_query(None, named, year, terms)):
        described_calls.append(call("openlibrary", "books.search", query=said, limit=20))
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
        candidate_title=candidate,
        phrases=_topic_phrases(text),
        wording=text,
        series_wording=bool(_SERIES_WORDING_RE.search(text)),
        creator=creator,
        creator_strict=strict,
        creator_inferred=inferred,
        year=year,
        asks_date=year is not None or bool(_DATE_ASK_RE.search(text)),
        terms=terms,
        clues=clues,
        exclude=exclude,
        calls=calls,
        described_calls=described_calls,
        alternatives=alternatives,
        subject=title or candidate or creator or " ".join(terms[:3]),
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
