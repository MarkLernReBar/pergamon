"""Route natural-language questions about books, artworks, papers and archive items."""

from __future__ import annotations

import re
from typing import Final, NamedTuple

from pydantic import JsonValue

from pergamon.intents import Route, call
from pergamon.research import RecordCall, canonical_doi

_QUOTE_RE = re.compile(
    r'"([^"\n]+)"|“([^”\n]+)”|(?<![A-Za-z])' + r"'([^'\n]{1,200})'(?![A-Za-z])" + r"|‘([^’\n]+)’"
)
_DOI_RE = re.compile(r"(?<![\w.-])(10\.\d{4,9}/[^\s\"'<>]+)", re.I)
_PMID_RE = re.compile(
    r"\bPMID\s*(?:number|no\.?)?\s*[:#]?\s*(\d{1,9})\b"
    r"|\bPubMed(?:\s+(?:ID|identifier|record|article|entry))?\s*"
    r"(?:number|no\.?)?\s*[:#]?\s*(\d{1,9})\b"
    r"|https?://pubmed\.ncbi\.nlm\.nih\.gov/(\d{1,9})",
    re.I,
)
_OL_WORK_RE = re.compile(r"(?:https?://openlibrary\.org/works/)?\b(OL\d{1,12}W)\b", re.I)
_OPENALEX_RE = re.compile(r"\b(W[1-9]\d{0,14})\b")
_ARXIV_RE = re.compile(r"\b(?:arxiv\s*:\s*)?(\d{4}\.\d{4,5}(?:v\d+)?)\b", re.I)
_ARTIC_URL_RE = re.compile(r"https?://(?:www\.)?artic\.edu/artworks/(\d{1,8})", re.I)
_CLEVELAND_URL_RE = re.compile(
    r"https?://(?:www\.)?clevelandart\.org/art/([A-Za-z0-9][A-Za-z0-9._-]{0,39})", re.I
)
_LO_C_URL_RE = re.compile(
    r"https?://(?:www\.)?loc\.gov/item/([A-Za-z0-9][A-Za-z0-9._-]{0,119})", re.I
)
_LO_C_ITEM_RE = re.compile(
    r"\b(?:library of congress|loc)\s+(?:item|record|catalog(?:ue)? record)\s*"
    r"(?:id|identifier|number|no\.?|#|:)\s*([A-Za-z0-9][A-Za-z0-9._-]{0,119})\b",
    re.I,
)
_LO_C_NUMERIC_RE = re.compile(r"\b(?:library of congress|loc)\s+(?:item|record)\s+(\d{3,})\b", re.I)
_IA_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.)?archive\.org/details/([A-Za-z0-9][A-Za-z0-9._-]{0,199})", re.I
)
_IA_ID_RE = re.compile(
    r"\b(?:internet archive|archive\.org)\s+(?:item\s+)?"
    r"(?:identifier|id|item\s+id|accession)\s*[:#]?\s*[\"']?"
    r"([A-Za-z0-9][A-Za-z0-9._-]{0,199})",
    re.I,
)
_IA_ITEM_RE = re.compile(
    r"\b(?:internet archive|archive\.org)\s+item\s+[\"']?"
    r"([A-Za-z0-9][A-Za-z0-9._-]{0,199})",
    re.I,
)
_ART_ID_RE = re.compile(
    r"\b(?:accession|object|object number|object id|catalog(?:ue)? number|"
    r"artwork(?: id| number)?|inventory number|work)\b\s*(?:number|no\.?|id|#)?\s*[:#]?\s*"
    r"([A-Za-z0-9][A-Za-z0-9._-]{0,39})\b",
    re.I,
)
_ISBN_RE = re.compile(
    r"\bISBN(?:-1[03])?\s*[:#]?\s*((?:\d[\s-]?){9}[\dXx]|(?:97[89][\s-]?)?\d[\d\s-]{8,20}[\dXx])\b",
    re.I,
)

_COUNT_WORDS: Final[dict[str, int]] = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "thirteen": 13,
    "fourteen": 14,
    "fifteen": 15,
    "sixteen": 16,
    "seventeen": 17,
    "eighteen": 18,
    "nineteen": 19,
    "twenty": 20,
    "thirty": 30,
    "forty": 40,
    "fifty": 50,
    "hundred": 100,
}
_COUNT = r"(?:\d{1,3}|" + "|".join(_COUNT_WORDS) + r")"
_RESULT_NOUN = (
    r"(?:results?|records?|items?|works?|books?|papers?|articles?|publications?|"
    r"artworks?|paintings?|objects?|entries|editions?)"
)
_LIMIT_RES = (
    re.compile(rf"\b(?:top|first|latest|newest|last)\s+({_COUNT})\b", re.I),
    re.compile(rf"\b({_COUNT})\s+{_RESULT_NOUN}\b", re.I),
)

_SCHOLARLY_NOUN_RE = re.compile(
    r"\b(?:papers?|preprints?|journal articles?|scholarly (?:works?|articles?)|"
    r"research (?:papers?|articles?)|academic (?:papers?|articles?)|"
    r"publications?\b(?!\s+(?:date|year|status|ban|ethics|history|record|information|details))|"
    r"proceedings|dissertations?|theses)\b",
    re.I,
)
_ARTICLE_RE = re.compile(r"\barticles?\b", re.I)
_SCHOLARLY_CONTEXT_RE = re.compile(
    r"\b(?:journal|academic|scholarly|scientific|research|preprint|paper|publication|"
    r"doi|pmid|pubmed|crossref|openalex|datacite|arxiv)\b",
    re.I,
)
_BOOK_NOUN_RE = re.compile(
    r"\b(?:books?|novels?|ebooks?|e-books?|graphic novels?|isbn(?:-1[03])?)\b", re.I
)
_ART_NOUN_RE = re.compile(
    r"\b(?:artworks?|paintings?|sculptures?|drawings?|prints?|masterpieces?|"
    r"art objects?|fine art|visual art|accessions?|object numbers?)\b",
    re.I,
)
_ART_SECONDARY_RE = re.compile(r"\b(?:museums?|galleries|collections?|artists?|exhibits?)\b", re.I)
_ARCHIVE_RE = re.compile(
    r"\b(?:internet archive|archive\.org|archive items?|archived items?|archival items?|"
    r"digitized items?|digital archive|archive collections?|archival collections?|"
    r"archive recordings?|archived recordings?|archival recordings?|"
    r"digitized (?:books?|recordings?|newspapers?|manuscripts?|films?|audio|videos?)|"
    r"archived (?:books?|newspapers?))\b",
    re.I,
)
_GENERIC_ARCHIVE_ID_RE = re.compile(
    r"\b(?:archive|archived|archival|digitized)\s+(?:item|record|object)\s+"
    r"(?:with\s+)?(?:identifier|id|item\s+id)\s*[:#]?\s*[\"']?"
    r"([A-Za-z0-9][A-Za-z0-9._-]{0,199})",
    re.I,
)
_GENERIC_ARCHIVE_CODE_RE = re.compile(
    r"\b(?:archive|archived|archival|digitized)\s+(?:item|record)\s+[\"']?"
    r"([A-Za-z0-9][A-Za-z0-9._-]{2,199})",
    re.I,
)
_LOC_RE = re.compile(r"\b(?:library of congress|loc\.gov)\b", re.I)
_OPENLIBRARY_RE = re.compile(r"\bopen library\b", re.I)
_IA_NAMED_RE = re.compile(r"\b(?:internet archive|archive\.org)\b", re.I)

_ARTIC_NAMED_RE = re.compile(
    r"(?<!clark )\b(?:the\s+)?art institute(?: of chicago)?\b|"
    r"\bchicago['’]s art institute\b|\bart institute of chicago\b|"
    r"\bchicago (?:art )?(?:gallery|museum)\b|"
    r"\bchicago['’]s (?:art )?(?:gallery|museum)\b|"
    r"\bchicago['’]?s? (?:object|artwork|accession)\b",
    re.I,
)
_CLEVELAND_NAMED_RE = re.compile(
    r"\b(?:the\s+)?cleveland (?:museum(?: of art)?|art museum|gallery)\b|"
    r"\bcleveland['’]s (?:museum of art|art museum|gallery)\b|"
    r"\bcleveland['’]?s? (?:object|artwork|accession)\b|"
    r"\bmuseum of art in cleveland\b",
    re.I,
)
_UNSUPPORTED_MUSEUM_RE = re.compile(
    r"\b(?:metropolitan museum(?: of art)?|the met|museum of modern art|moma|"
    r"louvre|mus[ée]e d['’]orsay|centre pompidou|tate modern|tate britain|"
    r"british museum|national gallery(?: of art)?|victoria and albert|v&a|"
    r"rijksmuseum|van gogh museum|prado|museo del prado|thyssen|guggenheim|"
    r"whitney museum|uffizi|hermitage|smithsonian|hirshhorn|national portrait gallery|"
    r"museum of fine arts|fine arts museums?|getty|j\.? paul getty|lacma|moca|"
    r"sfmoma|philadelphia museum of art|brooklyn museum|detroit institute of arts|"
    r"cincinnati art museum|carnegie museum|minneapolis institute of art|"
    r"milwaukee art museum|denver art museum|phoenix art museum|dallas museum of art|"
    r"kimbell|amon carter|huntington|norton simon|de young|legion of honor|"
    r"walker art center|frick|morgan library|gardner museum|peabody essex|"
    r"clark art institute|asia society|rubin museum|mus[ée]e du louvre|"
    r"museum of contemporary art|contemporary art museum|mca chicago)\b",
    re.I,
)
_OTHER_ART_CITY_RE = re.compile(
    r"\b(?:in|at)\s+(?:the\s+)?(?:new york|paris|london|boston|philadelphia|"
    r"san francisco|los angeles|washington|amsterdam|madrid|florence|rome|berlin|"
    r"vienna|st\.?\s*petersburg|moscow|tokyo|beijing|shanghai|seoul|sydney|"
    r"melbourne|toronto|montreal|mexico city|s[ãa]o paulo|buenos aires|mumbai|"
    r"delhi|istanbul|athens|brussels|copenhagen|stockholm|oslo|helsinki|dublin|"
    r"edinburgh|glasgow|manchester|liverpool|birmingham|barcelona|lisbon|porto|"
    r"prague|budapest|warsaw|krakow|kyiv)\b",
    re.I,
)
_OTHER_ART_COUNTRY_RE = re.compile(
    r"\b(?:in|at)\s+(?:the\s+)?(?:france|germany|italy|spain|netherlands|belgium|"
    r"austria|switzerland|uk|united kingdom|england|scotland|wales|ireland|japan|"
    r"china|india|brazil|mexico|canada|australia|russia|sweden|norway|denmark|"
    r"finland|greece|portugal|poland|czech republic|turkey|egypt|south africa|"
    r"argentina|chile|peru|colombia|south korea|korea|europe)\b",
    re.I,
)
_UNSUPPORTED_SCHOLARLY_RE = re.compile(
    r"\b(?:google scholar|jstor|scopus|web of science|researchgate|semantic scholar)\b",
    re.I,
)
_EXPLICIT_SCHOLARLY_RE = re.compile(
    r"\b(?:doi|crossref|pubmed|pmid|openalex|datacite|arxiv|europe pmc|europepmc)\b", re.I
)
_DATASET_RE = re.compile(r"\b(?:datasets?|repositories?|research data|data records?)\b", re.I)
_ART_FALSE_RE = re.compile(
    r"\b(?:painting|art)\s+(?:contractors?|compan(?:y|ies)|business|services?|stores?|"
    r"suppl(?:y|ies)|class(?:es)?|lessons?|courses?|workshops?)\b"
    r"|\bprint\s+(?:shops?|stores?|services?|jobs?|printers?|servers?)\b"
    r"|\bdrawing\s+(?:tablets?|boards?|software|apps?|class(?:es)?|lessons?|pens?|pencils?)\b"
    r"|\bpainting\s+(?:a|the|my|your|our|their)\s+"
    r"(?:house|room|wall|fence|car|door|deck|exterior|interior)\b",
    re.I,
)
_NEWS_SOURCE_RE = re.compile(
    r"\bpaper\s+(?:in|from|on)\s+(?:the\s+)?(?:new york times|washington post|"
    r"wall street journal|the guardian|usa today|los angeles times|chicago tribune|"
    r"financial times|the times|the atlantic|the new yorker|the economist)\b",
    re.I,
)
_BOOK_IDIOM_RE = re.compile(
    r"\b(?:cook(?:ing)?\s+the\s+books?|throw\s+the\s+book\s+at|by\s+the\s+book|"
    r"books?\s+of\s+accounts?)\b",
    re.I,
)
_PAPER_OBJECT_RE = re.compile(
    r"\bpaper\s+(?:on|in|for)\s+(?:the\s+)?(?:wall|floor|table|desk|door|window|"
    r"ground|street|printers?|copiers?|fax|shredders?)\b",
    re.I,
)
_NON_COLLECTION_SITE_RE = re.compile(
    r"\b(?:on|at)\s+(?:wikipedia|amazon|ebay|goodreads|imdb|google books|audible)\b",
    re.I,
)
_ARCHIVE_FALSE_RE = re.compile(
    r"\b(?:e-?mail|mailbox|inbox|outbox|backups?|\.zip|folders?)\b", re.I
)
_DATACITE_DOI_RE = re.compile(
    r"^10\.(?:5281|5061|6084|17605|7910|48550|6073|1594|4225|5479|5285|4121|"
    r"5064|7266|1575|5065|5438)/",
    re.I,
)
_PROCESS_ASK_RE = re.compile(
    r"^(?:please\s+)?(?:summari[sz]e|analy[sz]e|explain|interpret|critique|translate|"
    r"paraphrase|outline)\b"
    r"|\b(?:what|which)\s+(?:does|do)\s+(?:the\s+)?"
    r"(?:papers?|articles?|books?|publications?|works?)\s+"
    r"(?:say|argue|conclude|find|claim|discuss|show)\b"
    r"|^(?:please\s+)?(?:download|borrow|buy|purchase)\b"
    r"|^(?:please\s+)?(?:access|read)\s+(?:the\s+)?(?:full\s+)?"
    r"(?:book|paper|article|publication|text|novel)\b",
    re.I,
)
_METADATA_ONLY_RE = re.compile(
    r"\bfull[- ]text\b|\b(?:pdf|epub)\s+(?:file|download)\b"
    r"|\b(?:get|find|download|read|open|access)\s+(?:the\s+)?(?:full\s+)?"
    r"(?:text|pdf|epub)\b",
    re.I,
)
_ART_MARKET_RE = re.compile(
    r"\b(?:price|value|worth|cost|auction|for sale|sold|buy|purchase)\b", re.I
)
_ART_VISIT_RE = re.compile(r"\b(?:opening hours|hours|tickets?|admission|visit|directions)\b", re.I)

_DATE_ISO_RE = re.compile(r"\b((?:1[0-9]{3}|20[0-9]{2})-(\d{2})-(\d{2}))\b")
_DATE_RANGE_RE = re.compile(
    r"\b(?:published\s+)?(?:from|between)\s+((?:1[0-9]{3}|20[0-9]{2}))\s+"
    r"(?:to|and|through)\s+((?:1[0-9]{3}|20[0-9]{2}))\b",
    re.I,
)
_DATE_YEAR_RE = re.compile(
    r"\b(?:published|publication|released|first published)\s+(?:in|on|during|from)?\s*"
    r"((?:1[0-9]{3}|20[0-9]{2}))\b",
    re.I,
)
_DATE_FROM_RE = re.compile(r"\bfrom\s+((?:1[0-9]{3}|20[0-9]{2}))\b(?!\s*(?:to|through|and))", re.I)
_DATE_PAREN_RE = re.compile(
    r"\b(?:papers?|articles?|books?|novels?|publications?|works?|artworks?|paintings?)\b"
    r"[^.;?]{0,80}?\(\s*((?:1[0-9]{3}|20[0-9]{2}))\s*\)",
    re.I,
)
_DATE_IN_DOMAIN_RE = re.compile(
    r"\b(?:papers?|articles?|publications?|books?|novels?|artworks?|paintings?|works?)\b"
    r"[^.;?]{0,80}?\bin\s+((?:1[0-9]{3}|20[0-9]{2}))\b",
    re.I,
)
_DATE_SINCE_RE = re.compile(
    r"\b(?:published\s+)?(since|after)\s+((?:1[0-9]{3}|20[0-9]{2}))\b", re.I
)
_DATE_BEFORE_RE = re.compile(r"\b(?:published\s+)?before\s+((?:1[0-9]{3}|20[0-9]{2}))\b", re.I)
_MONTHS: Final[dict[str, int]] = {
    "january": 1,
    "february": 2,
    "march": 3,
    "april": 4,
    "may": 5,
    "june": 6,
    "july": 7,
    "august": 8,
    "september": 9,
    "october": 10,
    "november": 11,
    "december": 12,
}
_MONTH = "|".join(_MONTHS)
_MONTH_DAY_RE = re.compile(
    rf"\b(?:published|publication|released)\s+(?:on\s+)?({_MONTH})\s+(\d{{1,2}}),?\s+"
    rf"((?:1[0-9]{{3}}|20[0-9]{{2}}))\b",
    re.I,
)
_DAY_MONTH_RE = re.compile(
    rf"\b(?:published|publication|released)\s+(?:on\s+)?(\d{{1,2}})\s+({_MONTH}),?\s+"
    rf"((?:1[0-9]{{3}}|20[0-9]{{2}}))\b",
    re.I,
)

_DATE_CLAUSE_STOP = (
    r"\s+(?:in|from)\s+(?:1[0-9]{3}|20[0-9]{2})\b|"
    r"\s*\(\s*(?:1[0-9]{3}|20[0-9]{2})\s*\)"
)
_ARTIC_SEARCH_STOP = (
    r"\s+by\s+|\s+(?:published|first published|publication)\b|"
    r"\s+at\s+(?:the\s+)?(?:art institute|cleveland|museum|library|internet archive|open library)|"
    r"\s+in\s+(?:the\s+)?(?:art institute|cleveland|open library|internet archive|"
    r"library of congress|museum)|"
    r"\s+and\s+(?:its|the|give|tell|show|include|find|return)\b|"
    r"\s+(?:was|is|has|had)\s+(?:published|written|released|created)\b|"
    r"[;,.?!]|" + _DATE_CLAUSE_STOP + r""
)
_ART_STOP = (
    r"\s+by\s+|\s+(?:published|first published|publication)\b|"
    r"\s+at\s+(?:the\s+)?(?:art institute|cleveland|museum|library|collection)|"
    r"\s+in\s+(?:the\s+)?(?:art institute|cleveland|museum|collection)|"
    r"\s+and\s+(?:its|the|give|tell|show|include|find|return)\b|"
    r"[;,.?!]|" + _DATE_CLAUSE_STOP + r""
)
_BOOK_STOP = (
    r"\s+by\s+|\s+(?:published|first published|publication)\b|"
    r"\s+at\s+(?:the\s+)?(?:art institute|cleveland|museum|library|internet archive|open library)|"
    r"\s+(?:in|on)\s+(?:the\s+)?(?:open library|internet archive|library of congress|museum)|"
    r"\s+and\s+(?:its|the|give|tell|show|include|find|return)\b|"
    r"\s+(?:was|is|has|had)\s+(?:published|written|released|created)\b|"
    r"[;,.?!]|" + _DATE_CLAUSE_STOP + r""
)
_ARCHIVE_STOP = (
    r"\s+(?:published|released|created)\b|"
    r"\s+(?:at|on|in)\s+(?:the\s+)?(?:internet archive|archive)|"
    r"\s+and\s+(?:its|the|give|tell|show|include|find|return)\b|"
    r"[;,.?!]|" + _DATE_CLAUSE_STOP + r""
)
_AUTHOR_STOP = (
    r"\s+(?:at|in|from|published|first published|with|about|on|concerning|regarding|"
    r"that|which|who|depicting|showing|depicts|shows)\b|"
    r"\s+and\s+(?:published|released|first|the)\b|[,;?!]|$"
)
_SUBJECT_RE = re.compile(
    r"\b(?:about|on|covering|concerning|regarding|related to|dealing with)\s+(.+?)"
    r"(?=\s+(?:published|by|at|in|from|with|and|;|,|\.|\?)|$)",
    re.I,
)
_PARTNER_RE = re.compile(
    r"\s+and\s+(.+?)(?=\s+(?:published|by|at|in|from|with|and)\b|[;,.?!]|$)", re.I
)


class _Dates(NamedTuple):
    first: str
    last: str
    first_year: int
    last_year: int


def _collapse(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def _unquoted(text: str) -> str:
    return _QUOTE_RE.sub(" ", text)


def _quotes(text: str) -> list[tuple[str, int]]:
    found: list[tuple[str, int]] = []
    for match in _QUOTE_RE.finditer(text):
        value = next((group for group in match.groups() if group), None)
        if value:
            found.append((value, match.start()))
    return found


def _trim(value: str) -> str | None:
    value = value.strip(" \t\r\n,;.'\"“”‘’()[]{}")
    value = re.split(r"[;,.?!]", value, maxsplit=1)[0].strip()
    value = re.sub(r"\s+(?:about|on|regarding|concerning)\s*$", "", value, flags=re.I)
    value = _collapse(value)
    if not value or len(value) > 300:
        return None
    generic = re.fullmatch(
        r"(?:the|a|an|this|that|it|them|books?|papers?|articles?|publications?|"
        r"artworks?|paintings?|items?|works?|author|artist|title|metadata|details?|"
        r"information|data|records?)",
        value,
        re.I,
    )
    if generic:
        return None
    if value[0].islower() and re.match(
        r"^(?:by|about|on|from|published|at|in|with|for|written|edited|translated|"
        r"that|this|which|who|whom|whose|where|when|why|how|is|are|was|were|it|a|an|of|"
        r"does|do|has|have|can|could|will|would|should|may|might|contains?|depicts?|"
        r"shows?|held|hold|say|argue|conclude|find|claim|discuss|explain|analy[sz]e|"
        r"describe|explaining|analy[sz]ing|describing|discussing)\b",
        value,
    ):
        return None
    return value


def _after(text: str, keyword: str, stop: str) -> str | None:
    match = re.search(
        rf"\b(?:{keyword})\b\s*(?:(?:titled|called|named|entitled|is)\s*)?(.+)$",
        text,
        re.I,
    )
    if not match:
        return None
    value = re.split(stop, match[1], maxsplit=1, flags=re.I)[0]
    return _trim(value)


def _quoted_title(text: str) -> str | None:
    for value, start in _quotes(text):
        prefix = text[max(0, start - 24) : start]
        if re.search(r"\bby\s*$", prefix, re.I):
            continue
        return _trim(value)
    return None


def _quoted_author(text: str) -> str | None:
    for value, start in _quotes(text):
        if re.search(r"\bby\s*$", text[max(0, start - 24) : start], re.I):
            cleaned = _collapse(value)
            if len(cleaned) <= 120:
                return cleaned
    return None


def _title(text: str, keyword: str, stop: str) -> str | None:
    return _quoted_title(text) or _after(text, keyword, stop) or _after(text, "title", stop)


def _after_for(text: str, keyword: str, stop: str) -> str | None:
    match = re.search(
        rf"\b(?:{keyword})\b\s+for\s+"
        rf"(?:(?:the\s+)?(?:book|novel|work|item|record)\s+)?(.+)$",
        text,
        re.I,
    )
    if not match:
        return None
    return _trim(re.split(stop, match[1], maxsplit=1, flags=re.I)[0])


def _author(text: str) -> str | None:
    quoted = _quoted_author(text)
    if quoted:
        return quoted
    match = re.search(
        r"\b(?:by|written by|authored by)\s+(.+?)(?:" + _AUTHOR_STOP + r")", text, re.I
    )
    if not match:
        return None
    value = _collapse(match[1]).strip(" ,;.?!")
    value = re.sub(r"\s+and\s*$", "", value).strip()
    if not re.search(r"[A-Za-z]", value) or len(value) > 120:
        return None
    if re.fullmatch(
        r"(?:its|the|a|an|my|your|their|this|that)?\s*(?:author|artist|title|book|paper|"
        r"publication|doi|pmid|isbn|accession|object|record|item|identifier|id|number|name)"
        r"(?:\s+of\b.*)?",
        value,
        re.I,
    ):
        return None
    if re.search(r"\b(?:art institute|cleveland museum|library|archive)\b", value, re.I):
        return None
    return value


def _possessive_artist(text: str) -> str | None:
    text = re.sub(
        r"^\s*(?:please\s+)?(?:find|show|get|give|look\s+up|search(?:\s+for)?|locate|"
        r"display|list|tell\s+me\s+about)\s+(?:me\s+)?",
        "",
        text,
        flags=re.I,
    )
    for match in re.finditer(r"\b([A-Z][\w'’.-]*(?:\s+[A-Z][\w'’.-]*){0,3})['’]s\b", text):
        value = _collapse(match[1])
        if value.casefold() in {"chicago", "cleveland", "museum", "art institute", "library"}:
            continue
        if re.search(r"\b(?:museum|institute|library|gallery|collection|archive)\b", value, re.I):
            continue
        if len(value) <= 80:
            return value
    return None


def _possessive_title(text: str, stop: str) -> str | None:
    text = re.sub(
        r"^\s*(?:please\s+)?(?:find|show|get|give|look\s+up|search(?:\s+for)?|locate|"
        r"display|list|tell\s+me\s+about)\s+(?:me\s+)?",
        "",
        text,
        flags=re.I,
    )
    match = re.search(r"\b[A-Z][\w'’.-]*(?:\s+[A-Z][\w'’.-]*){0,3}['’]s\s+(.+)", text)
    if not match:
        return None
    return _trim(re.split(stop, match[1], maxsplit=1, flags=re.I)[0])


def _before_by_title(text: str) -> str | None:
    match = re.search(
        r"\b(?:find|show|get|give|look\s+up|locate|display|list)\s+(?:me\s+)?"
        r"(?:the\s+)?(?:(?:artworks?|paintings?|sculptures?|drawings?|prints?|pieces?)\s+)?"
        r"(.+?)\s+by\s+",
        text,
        re.I,
    )
    if not match:
        return None
    return _trim(match[1])


def _art_remaining(text: str, artist: str | None) -> str | None:
    value = _unquoted(text)
    value = re.sub(
        r"^\s*(?:please\s+)?(?:which|what|where|who|whose)\s+(?:(?:are|is|does|do)\s+)?",
        " ",
        value,
        flags=re.I,
    )
    value = re.sub(
        r"^\s*(?:please\s+)?(?:find|show|get|give|look\s+up|search(?:\s+for)?|locate|"
        r"display|list)\s+(?:me\s+)?",
        " ",
        value,
        flags=re.I,
    ).strip()
    value = re.sub(
        r"^(?:a|an|the)?\s*(?:artworks?|paintings?|sculptures?|drawings?|prints?|pieces?|"
        r"works?\s+of\s+art)\s+(?:of|by|from|titled|called|named|entitled)?\s*",
        " ",
        value,
        flags=re.I,
    )
    value = re.sub(
        r"\s+(?:at|in|from)\s+(?:the\s+)?[^.;?]*(?:art institute|cleveland|museum|gallery|"
        r"collection)\b[^.;?]*$",
        " ",
        value,
        flags=re.I,
    )
    value = re.sub(
        r"\b(?:museum|art|gallery)?\s*collections?\s+(?:for|of|with)?\s*", " ", value, flags=re.I
    )
    value = re.sub(r"\b(?:the\s+)?museum['’]s\s+", " ", value, flags=re.I)
    value = re.sub(r"^\s*for\s+", " ", value, flags=re.I)
    value = re.sub(
        r"\s+(?:at|in)\s+(?:the\s+)?(?:chicago|cleveland)\b[^.;?]*$", " ", value, flags=re.I
    )
    value = _ARTIC_NAMED_RE.sub(" ", value)
    value = _CLEVELAND_NAMED_RE.sub(" ", value)
    value = _UNSUPPORTED_MUSEUM_RE.sub(" ", value)
    if artist:
        value = re.sub(rf"\bby\s+{re.escape(artist)}\b", " ", value, flags=re.I)
        value = re.sub(rf"\b{re.escape(artist)}['’]s\b", " ", value, flags=re.I)
        value = re.sub(rf"^\s*{re.escape(artist)}\b", " ", value, flags=re.I)
    value = re.sub(
        r"^\s*(?:(?:that\s+)?(?:of|depicting|showing)|that\s+(?:shows?|depicts?))\s+",
        " ",
        value,
        flags=re.I,
    )
    value = re.sub(r"\b(?:published|first published)\b.*$", " ", value, flags=re.I)
    value = re.sub(r"[;,.?!].*$", " ", value)
    value = re.sub(r"\s+(?:at|in|from)\s*$", " ", value, flags=re.I)
    value = re.sub(r"\b(?:does|do|is|are|has|have|can|will|hold|held)\b.*$", " ", value, flags=re.I)
    value = re.sub(r"\b(?:in|from)\s+(?:1[0-9]{3}|20[0-9]{2})\b", " ", value, flags=re.I)
    return _trim(value)


def _archive_remaining(text: str) -> str | None:
    value = _unquoted(text)
    value = re.sub(
        r"^\s*(?:please\s+)?(?:find|show|get|give|look\s+up|search|search\s+for|locate|"
        r"display|list)\s+(?:me\s+)?",
        " ",
        value,
        flags=re.I,
    ).strip()
    value = re.sub(
        r"\b(?:on|in|at|from)\s+(?:the\s+)?(?:internet archive|archive\.org|archive)\b",
        " ",
        value,
        flags=re.I,
    )
    value = _ARCHIVE_RE.sub(" ", value)
    value = re.sub(
        r"\b(?:items?|recordings?|records?|audio|videos?|films?|texts?|books?|images?|photos?)\b",
        " ",
        value,
        flags=re.I,
    )
    value = re.sub(
        r"\b(?:with\s+)?(?:identifier|id)\s*[:#]?\s*[A-Za-z0-9._-]+", " ", value, flags=re.I
    )
    value = re.sub(r"^\s*(?:(?:for|about|on|of)\s+)+", " ", value, flags=re.I)
    value = re.sub(r"^\s*(?:(?:a|an|the)\s+)+", " ", value)
    value = re.sub(r"^\s*(?:(?:for|about|on|of)\s+)+", " ", value, flags=re.I)
    value = re.sub(r"^\s*(?:(?:a|an|the)\s+)+", " ", value)
    value = re.sub(r"\b(?:published|released)\b.*$", " ", value, flags=re.I)
    value = re.sub(r"\b(?:in|from)\s+(?:1[0-9]{3}|20[0-9]{2})\b", " ", value, flags=re.I)
    value = re.sub(r"[;,.?!].*$", " ", value)
    return _trim(value)


def _subject(text: str) -> str | None:
    match = _SUBJECT_RE.search(text)
    if not match:
        return None
    value = _trim(match[1])
    if value and re.search(r"\bbetween\b", value, re.I):
        # "between X and Y" is one subject; the "and" joins its two parties.
        if partner := _PARTNER_RE.match(text, match.end(1)):
            value = _trim(f"{value} and {partner[1]}") or value
    if not value or value.casefold() in {
        "the internet archive",
        "internet archive",
        "the open library",
        "open library",
        "canvas",
        "paper",
        "wood",
        "panel",
        "view",
    }:
        return None
    if re.search(
        r"\b(?:internet archive|open library|art institute|cleveland museum)\b", value, re.I
    ):
        return None
    return value


def _limit(text: str) -> int | None:
    cleaned = _unquoted(text)
    for pattern in _LIMIT_RES:
        match = pattern.search(cleaned)
        if not match:
            continue
        raw = match[1].casefold()
        count = _COUNT_WORDS.get(raw, int(raw) if raw.isdigit() else 0)
        if 1 <= count <= 200:
            return count
        if 200 < count < 1000:
            return 200
    return None


def _dates(text: str) -> _Dates | None:
    plain = _unquoted(text)
    match = _DATE_ISO_RE.search(plain)
    if match:
        return _Dates(match[1], match[1], int(match[1][:4]), int(match[1][:4]))
    for regex in (_MONTH_DAY_RE, _DAY_MONTH_RE):
        match = regex.search(plain)
        if match:
            try:
                if regex is _MONTH_DAY_RE:
                    month = _MONTHS[match[1].casefold()]
                    day, year = int(match[2]), int(match[3])
                else:
                    day, month, year = int(match[1]), _MONTHS[match[2].casefold()], int(match[3])
                value = f"{year:04d}-{month:02d}-{day:02d}"
            except (KeyError, ValueError):
                continue
            return _Dates(value, value, year, year)
    match = _DATE_PAREN_RE.search(plain)
    if match:
        year = int(match[1])
        return _Dates(f"{year:04d}-01-01", f"{year:04d}-12-31", year, year)
    match = _DATE_RANGE_RE.search(plain)
    if match:
        first, last = sorted((int(match[1]), int(match[2])))
        return _Dates(f"{first:04d}-01-01", f"{last:04d}-12-31", first, last)
    match = _DATE_YEAR_RE.search(plain) or _DATE_IN_DOMAIN_RE.search(plain)
    if match:
        year = int(match[1])
        return _Dates(f"{year:04d}-01-01", f"{year:04d}-12-31", year, year)
    match = _DATE_FROM_RE.search(plain)
    if match:
        year = int(match[1])
        return _Dates(f"{year:04d}-01-01", f"{year:04d}-12-31", year, year)
    match = _DATE_SINCE_RE.search(plain)
    if match:
        year = int(match[2]) + (1 if match[1].casefold() == "after" else 0)
        return _Dates(f"{year:04d}-01-01", "2100-12-31", year, 2100)
    match = _DATE_BEFORE_RE.search(plain)
    if match:
        year = int(match[1]) - 1
        return _Dates("1000-01-01", f"{year:04d}-12-31", 1000, year)
    return None


def _wants_detail(text: str) -> bool:
    plain = _unquoted(text)
    return bool(
        re.search(
            r"\b(?:full|complete|detailed?|entire)\s+(?:record|metadata|entry|"
            r"catalog(?:ue)? record|work record|item record|object record|description)\b"
            r"|\b(?:full|complete|detailed?|entire)\b[^.;?]{0,40}\b(?:record|metadata|entry)\b"
            r"|\b(?:record|entry)\s+details?\b|\bdetails?\b|\bprovenance\b|\bdimensions?\b"
            r"|\b(?:catalog(?:ue)?|work|item|object|metadata)\s+record\b|\brecord\s+for\b"
            r"|\baccession number\b|\bcredit line\b",
            plain,
            re.I,
        )
    )


def _metadata_only_violation(text: str) -> str | None:
    plain = _unquoted(text)
    if _PROCESS_ASK_RE.search(plain):
        return "Only collection metadata is available, not summaries, analysis or full text."
    if _METADATA_ONLY_RE.search(plain):
        return "Only metadata records are available; full text and downloads are out of scope."
    return None


def _unsupported_institution(text: str) -> str | None:
    if _UNSUPPORTED_SCHOLARLY_RE.search(text):
        return (
            "That scholarly index is not available; use an open index such as Crossref or OpenAlex."
        )
    return None


def _value_after_first(match: re.Match[str], size: int) -> str | None:
    for index in range(size):
        if match[index + 1] is not None:
            return match[index + 1]
    return None


def _doi(text: str) -> str | None:
    for match in _DOI_RE.finditer(text):
        value = match[1].rstrip(".,;:!?)]}>\"'")
        canonical = canonical_doi(value)
        if canonical and len(canonical) <= 300:
            return canonical
    return None


def _pmid(text: str) -> str | None:
    for match in _PMID_RE.finditer(text):
        value = _value_after_first(match, 3)
        if value:
            return str(int(value))
    return None


def _openlibrary_work(text: str) -> str | None:
    match = _OL_WORK_RE.search(text)
    return match[1].upper() if match else None


def _openalex_work(text: str) -> str | None:
    if re.search(r"\bopenalex\b", text, re.I):
        match = _OPENALEX_RE.search(text)
        return match[1].upper() if match else None
    match = re.search(r"\b(W[1-9]\d{7,14})\b", text)
    return match[1].upper() if match else None


def _arxiv(text: str) -> str | None:
    if not re.search(r"\barxiv\b", text, re.I):
        return None
    match = _ARXIV_RE.search(text)
    if match:
        return match[1]
    old = re.search(r"\b([a-z][a-z-]{1,20}/\d{7}(?:v\d+)?)\b", text, re.I)
    return old[1] if old else None


def _loc_item(text: str) -> str | None:
    for regex in (_LO_C_URL_RE, _LO_C_ITEM_RE, _LO_C_NUMERIC_RE):
        match = regex.search(text)
        if match:
            return match[1]
    return None


def archive_item_id(text: str) -> str | None:
    for regex in (_IA_URL_RE, _IA_ID_RE, _GENERIC_ARCHIVE_ID_RE):
        match = regex.search(text)
        if match:
            value = match[1].rstrip(".,;:?!")
            # A request for "the item identifier and title" supplies no code.
            explicit = text[: match.start(1)].rstrip().endswith((":", "#", "'", '"'))
            if regex is not _IA_URL_RE and not explicit and value.casefold() in {
                "and", "or", "of", "for", "from", "in", "on", "is", "does", "did", "the",
            }:
                continue
            return value
    for regex in (_IA_ITEM_RE, _GENERIC_ARCHIVE_CODE_RE):
        match = regex.search(text)
        if match:
            value = match[1].rstrip(".,;:?!")
            if re.search(r"\d", value) or (value.isupper() and len(value) >= 3):
                return value
    if _IA_NAMED_RE.search(text):
        for match in re.finditer(r"\b([A-Z][A-Z0-9._-]{4,199})\b", text):
            value = match[1].rstrip(".,;:?!")
            if sum(char.isdigit() for char in value) >= 3 and any(char.isalpha() for char in value):
                return value
    return None


def _isbn(text: str) -> str | None:
    match = _ISBN_RE.search(text)
    if not match:
        return None
    value = re.sub(r"[\s-]", "", match[1]).upper()
    if len(value) not in {10, 13}:
        return None
    return value


def _art_identifier(text: str) -> str | None:
    stop = {
        "number",
        "numbers",
        "id",
        "no",
        "of",
        "for",
        "the",
        "a",
        "an",
        "at",
        "in",
        "from",
        "by",
        "with",
        "on",
        "and",
        "work",
    }
    for match in _ART_ID_RE.finditer(text):
        value = match[1].rstrip(".,;:?!")
        if value.casefold() not in stop and any(c.isdecimal() for c in value):
            return value
    if _ARTIC_NAMED_RE.search(text) or _CLEVELAND_NAMED_RE.search(text):
        found = re.search(r"\b(\d{4}\.\d{1,6}[A-Za-z0-9.-]*)\b", text)
        if found:
            return found[1]
    return None


def _museum_selection(text: str) -> tuple[list[str], bool]:
    supported: list[str] = []
    if _ARTIC_NAMED_RE.search(text):
        supported.append("artic")
    if _CLEVELAND_NAMED_RE.search(text):
        supported.append("clevelandart")
    lower = text.casefold()
    if "artic" not in supported and re.search(r"\b(?:in|at)\s+(?:the\s+)?chicago\b", lower):
        if re.search(r"\b(?:art|museum|gallery|collection|painting|artwork)\b", lower):
            supported.append("artic")
    if "clevelandart" not in supported and re.search(
        r"\b(?:in|at)\s+(?:the\s+)?cleveland\b", lower
    ):
        if re.search(r"\b(?:art|museum|gallery|collection|painting|artwork)\b", lower):
            supported.append("clevelandart")
    if supported:
        return supported, False
    if (
        _UNSUPPORTED_MUSEUM_RE.search(text)
        or _OTHER_ART_CITY_RE.search(text)
        or _OTHER_ART_COUNTRY_RE.search(text)
    ):
        return [], True
    return ["artic", "clevelandart"], False


def _doi_route(text: str, doi: str) -> Route:
    if re.search(r"\b(cites?|citing|cited (?:by|this|the)|citations? (?:for|to|of))\b", text, re.I):
        return Route(
            calls=[call("opencitations", "citations.list", doi=doi)],
            scope="Works citing this DOI in OpenCitations",
        )
    explicit = re.search(
        r"\b(?:crossref|pubmed|openalex|datacite|zenodo|dryad|figshare|osf|dataverse)\b",
        text,
        re.I,
    )
    dataset = bool(_DATASET_RE.search(text))
    kind = "dataset" if dataset else "papers"
    if explicit and re.search(r"\b(?:datacite|zenodo|dryad|figshare|osf|dataverse)\b", text, re.I):
        return Route(
            calls=[call("datacite", "dois.get", doi=doi)],
            kind=kind,
            scope="DataCite DOI metadata",
        )
    if explicit and re.search(r"\bcrossref\b", text, re.I):
        return Route(
            calls=[call("crossref", "works.get", doi=doi)], kind=kind, scope="Crossref DOI metadata"
        )
    if explicit and re.search(r"\b(?:pubmed|pmid)\b", text, re.I):
        query = f'"{doi}"[doi]'
        return Route(
            calls=[call("pubmed", "articles.search", query=query, limit=3)],
            kind=kind,
            scope="PubMed article metadata by DOI",
        )
    if explicit and re.search(r"\bopenalex\b", text, re.I):
        return Route(
            calls=[call("openalex", "works.get", id=doi)], kind=kind, scope="OpenAlex DOI metadata"
        )
    if re.search(r"\bpmid\b", text, re.I):
        return Route(
            calls=[call("pubmed", "articles.search", query=f'"{doi}"[doi]', limit=3)],
            alternatives=[
                call("crossref", "works.get", doi=doi),
                call("openalex", "works.get", id=doi),
            ],
            kind=kind,
            scope="PubMed article metadata by DOI",
        )
    if re.search(r"\b(?:europe pmc|europepmc)\b", text, re.I):
        return Route(
            calls=[call("europepmc", "articles.search", query=f'DOI:"{doi}"', result_type="lite")],
            kind=kind,
            scope="Europe PMC article metadata by DOI",
        )
    if (dataset or _DATACITE_DOI_RE.match(doi)) and not explicit:
        return Route(
            calls=[
                call("datacite", "dois.get", doi=doi),
                call("openalex", "works.get", id=doi),
            ],
            alternatives=[call("crossref", "works.get", doi=doi)],
            kind="dataset" if dataset else "papers",
            scope="DataCite DOI metadata",
        )
    if re.match(r"10\.48550/", doi, re.I) or re.search(r"\barxiv\b", text, re.I):
        return Route(
            calls=[
                call("openalex", "works.get", id=doi),
                call("datacite", "dois.get", doi=doi),
            ],
            alternatives=[call("crossref", "works.get", doi=doi)],
            kind=kind,
            scope="arXiv and DOI metadata across scholarly indexes",
        )
    return Route(
        calls=[
            call("crossref", "works.get", doi=doi),
            call("openalex", "works.get", id=doi),
        ],
        alternatives=[call("datacite", "dois.get", doi=doi)],
        kind=kind,
        scope="DOI metadata across scholarly indexes",
    )


def _pmid_route(text: str, pmid: str) -> Route:
    if re.search(r"\b(?:europe pmc|europepmc)\b", text, re.I):
        return Route(
            calls=[call("europepmc", "articles.get", id=pmid, source="MED")],
            kind="papers",
            scope="Europe PMC article metadata",
        )
    return Route(
        calls=[call("pubmed", "articles.get", pmid=pmid)],
        kind="papers",
        scope="PubMed article metadata",
    )


def _book_route(text: str, limit: int | None) -> Route:
    title = _after_for(text, r"records?|works?", _BOOK_STOP) or _title(
        text,
        r"books?|novels?|ebooks?|e-books?|graphic novels?|works?|records?",
        _BOOK_STOP,
    )
    author = _author(text)
    subject = _subject(text)
    isbn = _isbn(text)
    dates = _dates(text)
    if not any((title, author, subject, isbn)):
        return Route(
            clarify="Which book? Provide a title, author, ISBN or Open Library work ID.",
            scope="Book catalog metadata",
        )
    parts = [value for value in (title, author) if value]
    query = " ".join(parts) or subject or isbn or ""
    if isbn and not title:
        query = f"isbn:{isbn}"
    if dates and query and not isbn:
        if dates.first_year == dates.last_year:
            query = f"{query} first_publish_year:{dates.first_year}"
        else:
            query = f"{query} first_publish_year:[{dates.first_year} TO {dates.last_year}]"
    kind = "detail" if _wants_detail(text) else "lookup"
    scope = "Open Library book records"
    options: dict[str, JsonValue] = {"query": query[:300]}
    if limit:
        options["limit"] = min(limit, 100)
    primary = call("openlibrary", "books.search", **options)
    if _OPENLIBRARY_RE.search(text) or isbn:
        alternatives: list[RecordCall] = []
    elif _loc_requested(text):
        return _loc_route(text, limit)
    elif _IA_NAMED_RE.search(text):
        return _archive_route(text, limit)
    else:
        loc_query = (title or author or subject or query)[:300]
        archive_query = _archive_query(text, title, author, subject)
        alternatives = [
            call(
                "loc",
                "items.search",
                query=loc_query,
                collection="books",
                limit=min(limit or 10, 100),
            ),
            call(
                "internetarchive", "items.search", query=archive_query, limit=min(limit or 10, 100)
            ),
        ]
    return Route(
        calls=[primary],
        alternatives=alternatives,
        subject=title or author or subject,
        unique=bool(title),
        kind=kind,
        limit=limit,
        scope=scope,
    )


def _loc_collection(text: str) -> str:
    lower = text.casefold()
    if re.search(r"\b(?:map|maps|atlas|atlases)\b", lower):
        return "maps"
    if re.search(r"\b(?:photo|photos|photograph|photographs)\b", lower):
        return "photos"
    if re.search(r"\b(?:manuscript|manuscripts|papers|letters)\b", lower):
        return "manuscripts"
    if re.search(r"\b(?:music|score|scores|notated)\b", lower):
        return "notated-music"
    return "books"


def _loc_route(text: str, limit: int | None) -> Route:
    item_id = _loc_item(text)
    if item_id:
        return Route(
            calls=[call("loc", "items.get", item_id=item_id)],
            scope="Library of Congress item metadata",
        )
    title = _after_for(text, r"records?|items?", _BOOK_STOP) or _title(
        text, r"books?|items?|records?", _BOOK_STOP
    )
    author = _author(text)
    subject = _subject(text)
    if not any((title, author, subject)):
        return Route(
            clarify="Which Library of Congress item? Provide an item ID, title or creator.",
            scope="Library of Congress catalog metadata",
        )
    query = " ".join(value for value in (title, author, subject) if value)[:300]
    return Route(
        calls=[
            call(
                "loc",
                "items.search",
                query=query,
                collection=_loc_collection(text),
                limit=min(limit or 10, 100),
            )
        ],
        subject=title or subject,
        unique=bool(title),
        kind="detail" if _wants_detail(text) else "lookup",
        limit=limit,
        scope="Library of Congress catalog metadata",
    )


def _art_route(text: str, limit: int | None) -> Route:
    museums, _ = _museum_selection(text)
    if not museums:
        return Route(
            unsupported=(
                "Only Art Institute of Chicago and Cleveland Museum of Art collection "
                "metadata is available."
            ),
            scope="Art museum collection metadata",
        )
    if _ART_MARKET_RE.search(_unquoted(text)):
        return Route(
            unsupported=(
                "Only collection metadata is available; sale prices, auctions and "
                "valuations are out of scope."
            ),
            scope="Art museum collection metadata",
        )
    if _ART_VISIT_RE.search(_unquoted(text)):
        return Route(
            unsupported="Only collection metadata is available; visit information is out of scope.",
            scope="Art museum collection metadata",
        )
    identifier = _art_identifier(text)
    if identifier:
        if len(museums) > 1:
            return Route(
                clarify=(
                    "Which museum holds that object: the Art Institute of Chicago or "
                    "the Cleveland Museum of Art?"
                ),
                scope="Art museum collection metadata",
            )
        museum = museums[0]
        if (
            museum == "artic"
            and identifier.isdigit()
            and not re.search(r"\baccession\b", text, re.I)
        ):
            value = int(identifier)
            if 1 <= value <= 99_999_999:
                return Route(
                    calls=[call("artic", "artworks.get", artwork_id=value)],
                    scope="Art Institute of Chicago object metadata",
                )
        capability_id = "artworks.get" if museum == "clevelandart" else "artworks.search"
        if capability_id == "artworks.get":
            return Route(
                calls=[call("clevelandart", "artworks.get", artwork_id=identifier)],
                scope="Cleveland Museum of Art object metadata",
            )
        return Route(
            calls=[call("artic", "artworks.search", query=identifier, limit=min(limit or 10, 100))],
            subject=identifier,
            unique=True,
            kind="detail" if _wants_detail(text) else "lookup",
            limit=limit,
            scope="Art Institute of Chicago object metadata",
        )
    title = (
        _after_for(text, r"records?|works?", _ART_STOP)
        or _title(text, r"artworks?|paintings?|sculptures?|drawings?|prints?|pieces?", _ART_STOP)
        or _possessive_title(text, _ART_STOP)
        or _before_by_title(text)
    )
    artist = _author(text) or _possessive_artist(text)
    subject = _subject(text)
    remaining = _art_remaining(text, artist) if not title else None
    if not any((title, artist, subject, remaining)):
        return Route(
            clarify="Which artwork? Provide an artist, title, accession number or object number.",
            scope="Art museum collection metadata",
        )
    if title and artist:
        query = f"{artist} {title}"
    elif title:
        query = title
    elif artist:
        query = f"{artist} {remaining}" if remaining else artist
    else:
        query = remaining or subject or ""
    dates = _dates(text)
    if dates and dates.first_year == dates.last_year:
        query = f"{query} {dates.first_year}"
    query = query[:300]
    calls = [
        call(museum, "artworks.search", query=query, limit=min(limit or 10, 100))
        for museum in museums
    ]
    scope = (
        "Art Institute of Chicago and Cleveland Museum of Art collection records"
        if len(museums) == 2
        else (
            "Art Institute of Chicago collection records"
            if museums[0] == "artic"
            else "Cleveland Museum of Art collection records"
        )
    )
    return Route(
        calls=calls,
        subject=title or artist or remaining or subject,
        unique=bool(title),
        kind="detail" if _wants_detail(text) else "lookup",
        limit=limit,
        scope=scope,
    )


def _archive_query(text: str, title: str | None, author: str | None, subject: str | None) -> str:
    if title:
        query = f'title:("{title.replace(chr(34), " ")}")'
    elif author:
        query = f'creator:("{author.replace(chr(34), " ")}")'
    else:
        query = subject or ""
    lower = text.casefold()
    media = None
    if re.search(r"\b(?:audio|recordings?|sound|music|songs?)\b", lower):
        media = "audio"
    elif re.search(r"\b(?:video|videos|film|films|movies?)\b", lower):
        media = "movies"
    elif re.search(r"\b(?:texts?|books?|newspapers?|manuscripts?|documents?)\b", lower):
        media = "texts"
    elif re.search(r"\b(?:images?|photos?|photographs?|pictures?)\b", lower):
        media = "image"
    elif re.search(r"\b(?:software|programs?)\b", lower):
        media = "software"
    if media:
        query = f"{query} AND mediatype:({media})" if query else f"mediatype:({media})"
    dates = _dates(text)
    if dates and dates.first_year == dates.last_year:
        query = f"{query} AND year:{dates.first_year}" if query else f"year:{dates.first_year}"
    return query[:300]


def _archive_route(text: str, limit: int | None) -> Route:
    item = archive_item_id(text)
    if item:
        return Route(
            calls=[call("internetarchive", "items.get", identifier=item)],
            scope="Internet Archive item metadata",
        )
    title = _after_for(text, r"records?|items?", _ARCHIVE_STOP) or _title(
        text, r"items?|recordings?|record|books?|films?|texts?", _ARCHIVE_STOP
    )
    author = _author(text)
    subject = _subject(text)
    remaining = _archive_remaining(text)
    if not any((title, author, subject, remaining)):
        return Route(
            clarify="Which Internet Archive item? Provide an identifier or title.",
            scope="Internet Archive item metadata",
        )
    query = _archive_query(text, title, author, subject or remaining)
    if not query:
        return Route(
            clarify="Which Internet Archive item? Provide an identifier or title.",
            scope="Internet Archive item metadata",
        )
    return Route(
        calls=[call("internetarchive", "items.search", query=query, limit=min(limit or 10, 100))],
        subject=title or author or subject or remaining,
        unique=bool(title),
        kind="detail" if _wants_detail(text) else "lookup",
        limit=limit,
        scope="Internet Archive item metadata",
    )


def _scholarly_route(text: str, limit: int | None) -> Route:
    unsupported = _unsupported_institution(text)
    if unsupported:
        return Route(unsupported=unsupported, scope="Scholarly publication metadata")
    explicit = _EXPLICIT_SCHOLARLY_RE.search(text)
    title = _after_for(text, r"records?|works?", _ARTIC_SEARCH_STOP) or _title(
        text,
        r"papers?|articles?|publications?|preprints?|proceedings?|theses?|datasets?|repositories?",
        _ARTIC_SEARCH_STOP,
    )
    author = _author(text)
    subject = _subject(text)
    dates = _dates(text)
    wanted = _DATASET_RE.search(text)
    described = re.search(
        r"\b(?:papers?|articles?|publications?|preprints?|proceedings?)\b", text, re.I
    )
    # A dataset named before any paper is the thing asked for ("the dataset that accompanies
    # the paper on X"); a paper named first is the thing asked for, the dataset only context.
    dataset = wanted is not None and not (described and described.start() < wanted.start())
    if dataset and explicit and explicit[0].casefold() == "doi":
        # Asking for a dataset's DOI names the field wanted, not a source to search.
        explicit = None
    if not any((title, author, subject)):
        return Route(
            clarify=(
                "Which dataset? Provide a title, DOI or repository record."
                if dataset
                else "Which publication? Provide a title, author, DOI or PMID."
            ),
            scope="DataCite DOI metadata" if dataset else "Scholarly publication metadata",
        )
    query = " ".join(value for value in (title, author, subject) if value)[:500]
    kind = "detail" if _wants_detail(text) else ("dataset" if dataset else "papers")
    if dataset and not explicit:
        return Route(
            calls=[call("datacite", "dois.search", query=query, page_size=min(limit or 10, 100))],
            subject=title or subject,
            unique=bool(title),
            kind=kind,
            limit=limit,
            scope="DataCite DOI metadata",
        )
    if explicit and re.search(r"\b(?:pubmed|pmid)\b", text, re.I):
        query = query + (
            f' AND "{dates.first_year}"[dp]'
            if dates and dates.first_year == dates.last_year
            else ""
        )
        return Route(
            calls=[
                call("pubmed", "articles.search", query=query[:500], limit=min(limit or 10, 100))
            ],
            subject=title or subject,
            unique=bool(title),
            kind=kind,
            limit=limit,
            scope="PubMed article metadata",
        )
    if explicit and re.search(r"\bopenalex\b", text, re.I):
        options: dict[str, JsonValue] = {"query": query}
        if dates:
            options["filter"] = (
                f"from_publication_date:{dates.first},to_publication_date:{dates.last}"
            )
        return Route(
            calls=[call("openalex", "works.search", **options)],
            subject=title or subject,
            unique=bool(title),
            kind=kind,
            limit=limit,
            scope="OpenAlex work metadata",
        )
    if explicit and re.search(r"\b(?:datacite|zenodo|dryad|figshare|osf|dataverse)\b", text, re.I):
        return Route(
            calls=[call("datacite", "dois.search", query=query, page_size=min(limit or 10, 100))],
            subject=title or subject,
            unique=bool(title),
            kind="dataset",
            limit=limit,
            scope="DataCite DOI metadata",
        )
    if explicit and re.search(r"\barxiv\b", text, re.I):
        return Route(
            calls=[call("arxiv", "papers.search", query=query, limit=min(limit or 10, 100))],
            subject=title or subject,
            unique=bool(title),
            kind=kind,
            limit=limit,
            scope="arXiv preprint metadata",
        )
    if explicit and re.search(r"\b(?:europe pmc|europepmc)\b", text, re.I):
        return Route(
            calls=[call("europepmc", "articles.search", query=query, result_type="lite")],
            subject=title or subject,
            unique=bool(title),
            kind=kind,
            limit=limit,
            scope="Europe PMC article metadata",
        )
    crossref_options: dict[str, JsonValue] = {"query": query}
    openalex_options: dict[str, JsonValue] = {"query": query}
    if dates:
        crossref_options["filter"] = f"from-pub-date:{dates.first},until-pub-date:{dates.last}"
        openalex_options["filter"] = (
            f"from_publication_date:{dates.first},to_publication_date:{dates.last}"
        )
    if limit:
        crossref_options["limit"] = min(limit, 100)
        openalex_options["limit"] = min(limit, 100)
    return Route(
        calls=[
            call("crossref", "works.search", **crossref_options),
            call("openalex", "works.search", **openalex_options),
        ],
        alternatives=[call("pubmed", "articles.search", query=query, limit=min(limit or 10, 100))],
        subject=title or subject,
        unique=bool(title),
        kind=kind,
        limit=limit,
        scope="Scholarly publication metadata",
    )


def _loc_requested(text: str) -> bool:
    if _LO_C_URL_RE.search(text) or _LO_C_ITEM_RE.search(text):
        return True
    if not _LOC_RE.search(text):
        return False
    if re.search(
        r"\b(?:about|on|regarding|concerning)\s+(?:the\s+)?library of congress\b", text, re.I
    ):
        return False
    return bool(
        re.search(
            r"\b(?:catalog(?:ue)?|collection|item|record|search|look\s+up|find|"
            r"at\s+the|in\s+the|from\s+the)\b",
            text,
            re.I,
        )
    )


_PAPER_FALSE_RE = re.compile(
    r"\b(?:towel|napkin|plate|cup|bag|roll|clip|weight|trail|work|route|tiger|"
    r"lantern|airplane|doll|craft|flower|shredder|printer|document|industry|company|"
    r"mill|money|loss|thin|cut|jam|size|type|stock|product|manufactur|recycl|waste|mario)s?\b",
    re.I,
)


def _is_scholarly_request(text: str) -> bool:
    plain = _unquoted(text)
    for match in _SCHOLARLY_NOUN_RE.finditer(plain):
        token = match[0].casefold()
        if token.startswith("paper"):
            after = plain[match.end() : match.end() + 24]
            if _PAPER_FALSE_RE.match(after.lstrip()) or _PAPER_OBJECT_RE.search(plain):
                continue
            if _NEWS_SOURCE_RE.search(plain):
                continue
        return True
    if _ARTICLE_RE.search(plain) and _SCHOLARLY_CONTEXT_RE.search(plain):
        return True
    if _DATASET_RE.search(plain):
        return True
    return bool(_EXPLICIT_SCHOLARLY_RE.search(plain))


def _is_book_request(text: str) -> bool:
    plain = _unquoted(text)
    lower = plain.casefold()
    if _BOOK_IDIOM_RE.search(plain) and not _OPENLIBRARY_RE.search(plain) and not _isbn(plain):
        return False
    for match in _BOOK_NOUN_RE.finditer(plain):
        token = match[0].casefold()
        after = plain[match.end() : match.end() + 32].casefold()
        if token in {"book", "books"}:
            if re.match(
                r"\s+(?:a|an|the|me|us|your|my)?\s*(?:flight|hotel|room|table|ticket|"
                r"cabin|cruise|tour|appointment|call|demo|trip|car|venue|reservation)\b",
                after,
            ):
                continue
            if re.search(
                r"\bbook\s+(?:value|reviews?|clubs?|stores?|shops?|sales?|covers?|"
                r"summar(?:y|ies)|excerpts?|signings?)\b",
                lower,
            ):
                continue
        if token == "novel" and re.match(
            r"\s+(?:approach|method|idea|way|solution|technique|strategy|use|concept|"
            r"design|algorithm|insight|framework|mechanism|treatment|therapy|drug|"
            r"vaccine|model|system|process|feature|application|coronavirus)\b",
            after,
        ):
            continue
        return True
    return bool(_OPENLIBRARY_RE.search(plain) or _isbn(plain))


def _is_art_request(text: str) -> bool:
    plain = _unquoted(text)
    if _ART_FALSE_RE.search(plain):
        return False
    if _ARTIC_NAMED_RE.search(plain) or _CLEVELAND_NAMED_RE.search(plain):
        return True
    if _ART_NOUN_RE.search(plain) or _UNSUPPORTED_MUSEUM_RE.search(plain):
        return True
    if re.search(r"\b(?:object|accession)\s*(?:number|no\.?|id|#)?\s*[A-Za-z0-9]", plain, re.I):
        return True
    if _ART_SECONDARY_RE.search(plain):
        rest = re.sub(
            r"^\s*(?:please\s+)?(?:find|show|get|give|look\s+up|search(?:\s+for)?|"
            r"locate|display|list)\s+(?:me\s+)?(?:the\s+)?",
            "",
            plain,
            flags=re.I,
        )
        if re.search(r"\b(?:arts?|artists?|paintings?|artworks?|sculptures?)\b", rest, re.I):
            return True
        if _possessive_artist(rest):
            return True
        if re.search(r"\b[A-Z][a-z]{2,}\b", rest):
            return True
        if re.search(
            r"\b(?:museum|gallery)\s+collections?\b|"
            r"\bcollections?\s+(?:at|in|of)\s+(?:the\s+)?(?:museum|gallery)\b",
            plain,
            re.I,
        ):
            return True
    return False


def _is_archive_request(text: str) -> bool:
    plain = _unquoted(text)
    if _ARCHIVE_FALSE_RE.search(plain) and not _IA_NAMED_RE.search(plain):
        return False
    if _IA_NAMED_RE.search(plain) or _ARCHIVE_RE.search(plain):
        return True
    if re.search(r"\b(?:archive|digitized|archived)\b", plain, re.I) and re.search(
        r"\b(?:item|identifier|recording|audio|video|film|manuscript)\b", plain, re.I
    ):
        return True
    return False


def _domain(text: str) -> str | None:
    plain = _unquoted(text)
    if _NON_COLLECTION_SITE_RE.search(plain):
        return None
    book = _is_book_request(text)
    art = _is_art_request(text)
    scholarly = _is_scholarly_request(text)
    archive = _is_archive_request(text)
    if (
        book
        and scholarly
        and not (
            _SCHOLARLY_NOUN_RE.search(plain)
            or _ARTICLE_RE.search(plain)
            or _DATASET_RE.search(plain)
        )
    ):
        scholarly = False
    about_archive = re.search(
        r"\b(?:about|on|regarding|concerning)\s+(?:the\s+)?(?:internet archive|archive\.org)\b",
        plain,
        re.I,
    )
    about_openlibrary = re.search(
        r"\b(?:about|on|regarding|concerning)\s+(?:the\s+)?open library\b", plain, re.I
    )
    if _OPENLIBRARY_RE.search(plain) and not about_openlibrary:
        return "book"
    if _IA_NAMED_RE.search(plain) and not about_archive:
        return "archive"
    if _loc_requested(text):
        return "loc"
    if _EXPLICIT_SCHOLARLY_RE.search(plain) and not (book or art or archive):
        return "scholarly"
    candidates: list[tuple[int, str]] = []
    if book and (match := _BOOK_NOUN_RE.search(plain)):
        candidates.append((match.start(), "book"))
    if art:
        match = (
            _ART_NOUN_RE.search(plain)
            or _UNSUPPORTED_MUSEUM_RE.search(plain)
            or _ART_SECONDARY_RE.search(plain)
        )
        if _ARTIC_NAMED_RE.search(plain) or _CLEVELAND_NAMED_RE.search(plain):
            candidates.append((0, "art"))
        elif match:
            candidates.append((match.start(), "art"))
    if scholarly:
        match = (
            _SCHOLARLY_NOUN_RE.search(plain)
            or _ARTICLE_RE.search(plain)
            or _DATASET_RE.search(plain)
            or _EXPLICIT_SCHOLARLY_RE.search(plain)
        )
        if match:
            candidates.append((match.start(), "scholarly"))
    if archive:
        match = _ARCHIVE_RE.search(plain) or re.search(
            r"\b(?:archive|digitized|archived)\b", plain, re.I
        )
        if match:
            candidates.append((match.start(), "archive"))
    if not candidates:
        return None
    return min(candidates)[1]


def _route_for_domain(text: str, domain: str, limit: int | None) -> Route | None:
    violation = _metadata_only_violation(text)
    if violation:
        return Route(unsupported=violation, scope="Collection metadata")
    if domain == "scholarly":
        return _scholarly_route(text, limit)
    if domain == "book":
        return _book_route(text, limit)
    if domain == "art":
        return _art_route(text, limit)
    if domain == "archive":
        return _archive_route(text, limit)
    if domain == "loc":
        return _loc_route(text, limit)
    return None


def _identifier_route(text: str, route: Route) -> Route:
    unavailable = _unsupported_institution(text)
    if unavailable:
        return Route(unsupported=unavailable, scope="Collection metadata")
    violation = _metadata_only_violation(text)
    if violation:
        return Route(unsupported=violation, scope="Collection metadata")
    return route


def interpret(question: str) -> Route | None:
    text = _collapse(question)
    if not text:
        return None
    if doi := _doi(text):
        return _identifier_route(text, _doi_route(text, doi))
    if pmid := _pmid(text):
        return _identifier_route(text, _pmid_route(text, pmid))
    if openlibrary := _openlibrary_work(text):
        return _identifier_route(
            text,
            Route(
                calls=[call("openlibrary", "works.get", work_id=openlibrary)],
                kind="detail" if _wants_detail(text) else "lookup",
                scope="Open Library work metadata",
            ),
        )
    if openalex := _openalex_work(text):
        return _identifier_route(
            text,
            Route(
                calls=[call("openalex", "works.get", id=openalex)],
                kind="papers",
                scope="OpenAlex work metadata",
            ),
        )
    if arxiv := _arxiv(text):
        return _identifier_route(
            text,
            Route(
                calls=[call("arxiv", "papers.get", id=arxiv)],
                kind="papers",
                scope="arXiv preprint metadata",
            ),
        )
    if artic_url := _ARTIC_URL_RE.search(text):
        return _identifier_route(
            text,
            Route(
                calls=[call("artic", "artworks.get", artwork_id=int(artic_url[1]))],
                scope="Art Institute of Chicago object metadata",
            ),
        )
    if cleveland_url := _CLEVELAND_URL_RE.search(text):
        return _identifier_route(
            text,
            Route(
                calls=[
                    call(
                        "clevelandart",
                        "artworks.get",
                        artwork_id=cleveland_url[1].rstrip(".,;:?!"),
                    )
                ],
                scope="Cleveland Museum of Art object metadata",
            ),
        )
    if loc_item := _loc_item(text):
        return _identifier_route(
            text,
            Route(
                calls=[call("loc", "items.get", item_id=loc_item)],
                scope="Library of Congress item metadata",
            ),
        )
    if archive_item := archive_item_id(text):
        return _identifier_route(
            text,
            Route(
                calls=[call("internetarchive", "items.get", identifier=archive_item)],
                scope="Internet Archive item metadata",
            ),
        )
    if (
        _art_identifier(text)
        and _is_art_request(text)
        and not _is_book_request(text)
        and not _is_scholarly_request(text)
    ):
        route = _art_route(text, _limit(text))
        if route:
            return _identifier_route(text, route)
    if re.search(r"\b(?:project gutenberg|gutendex)\b", text, re.I):
        query = re.sub(
            r"\b(?:on|in|from|at)?\s*(?:project gutenberg|gutendex)\b", "", text, flags=re.I
        )
        query = re.sub(r"(?i)^.*?\bbooks?\s+(?:by|about|titled|named)\s+", "", query)
        query = query.strip(" .'\"?!")
        if not query or re.fullmatch(r"(?i)(find|search|list|show)(?: me)?(?: books?)?", query):
            return Route(clarify="Which author or book?")
        return Route(
            calls=[call("gutendex", "books.search", query=query)], scope="Project Gutenberg books"
        )
    if re.fullmatch(r"https?://\S+", text, re.I):
        return None
    domain = _domain(text)
    if domain is None:
        return None
    return _route_for_domain(text, domain, _limit(text))
