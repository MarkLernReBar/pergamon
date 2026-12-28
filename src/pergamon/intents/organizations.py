"""Route English questions about legal entities, charities and research organizations."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from typing import TYPE_CHECKING

from pydantic import JsonValue

from pergamon import registration
from pergamon.intents import Route, call
from pergamon.questions import Link

if TYPE_CHECKING:
    from pergamon.questions import Row
    from pergamon.run import Pick, Run


def _flat(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    folded = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    # "Hermès International's" and the register's "HERMES INTERNATIONAL" are one name.
    words = re.findall(r"\w+", re.sub(r"['’]s\b", "", folded.replace(".", "").casefold()))
    if len(words) > 1 and words[0] == "the":
        words = words[1:]
    return " ".join(words)


class OrganizationRoute(Route):
    """A lookup that names one organization and must still find that name.

    A register answers a free-text name with every entity that mentions it, so the
    returned records are not yet answers. ``collect`` reads the calls and keeps only
    records that carry the requested name; a name match alone never proves which
    operator was meant, so more than one match stays a candidate.
    """
    banking: bool = False
    # The jurisdiction and the places the question names, kept to choose between records
    # that carry the same name.
    region: str | None = None
    places: list[str] = []


# --------------------------------------------------------------------------- lexicons

def _codes(code: str, *names: str) -> dict[str, str]:
    return dict.fromkeys(names, code)


_COUNTRY_ALIASES: dict[str, str] = {
    **_codes("US", "United States of America", "United States", "USA", "U.S.A.", "U.S.",
             "US", "America", "American"),
    **_codes("GB", "United Kingdom", "Great Britain", "Britain", "British", "UK", "U.K.",
             "England", "English", "Wales", "Welsh", "Scotland", "Scottish", "Northern Ireland"),
    **_codes("FR", "France", "French"),
    **_codes("NO", "Norway", "Norwegian"),
    **_codes("FI", "Finland", "Finnish"),
    **_codes("BR", "Brazil", "Brasil", "Brazilian"),
    **_codes("CA", "Canada", "Canadian"),
    **_codes("AU", "Australia", "Australian"),
    **_codes("DE", "Germany", "German"),
    **_codes("IT", "Italy", "Italian"),
    **_codes("ES", "Spain", "Spanish"),
    **_codes("NL", "Netherlands", "Dutch"),
    **_codes("BE", "Belgium", "Belgian"),
    **_codes("CH", "Switzerland", "Swiss"),
    **_codes("SE", "Sweden", "Swedish"),
    **_codes("DK", "Denmark", "Danish"),
    **_codes("IE", "Ireland", "Irish"),
    **_codes("PL", "Poland", "Polish"),
    **_codes("PT", "Portugal", "Portuguese"),
    **_codes("MX", "Mexico", "Mexican"),
    **_codes("JP", "Japan", "Japanese"),
    **_codes("CN", "China", "Chinese"),
    **_codes("IN", "India", "Indian"),
    **_codes("KR", "South Korea", "Korean"),
    **_codes("SG", "Singapore"),
    **_codes("NZ", "New Zealand"),
    **_codes("ZA", "South Africa"),
    **_codes("IL", "Israel", "Israeli"),
    **_codes("AT", "Austria", "Austrian"),
    **_codes("CZ", "Czech Republic", "Czechia", "Czech"),
    **_codes("GR", "Greece", "Greek"),
    **_codes("TR", "Turkey", "Türkiye", "Turkish"),
    **_codes("RU", "Russia", "Russian"),
    **_codes("AR", "Argentina", "Argentine", "Argentinian"),
    **_codes("CL", "Chile", "Chilean"),
    **_codes("CO", "Colombia", "Colombian"),
    **_codes("PE", "Peru", "Peruvian"),
    **_codes("EG", "Egypt", "Egyptian"),
    **_codes("NG", "Nigeria", "Nigerian"),
    **_codes("KE", "Kenya", "Kenyan"),
    **_codes("SA", "Saudi Arabia", "Saudi"),
    **_codes("AE", "United Arab Emirates", "UAE"),
    **_codes("LU", "Luxembourg"),
    **_codes("HU", "Hungary", "Hungarian"),
    **_codes("RO", "Romania", "Romanian"),
    **_codes("BG", "Bulgaria", "Bulgarian"),
    **_codes("HR", "Croatia", "Croatian"),
    **_codes("SI", "Slovenia", "Slovenian"),
    **_codes("SK", "Slovakia", "Slovak"),
    **_codes("EE", "Estonia", "Estonian"),
    **_codes("LV", "Latvia", "Latvian"),
    **_codes("LT", "Lithuania", "Lithuanian"),
    **_codes("IS", "Iceland", "Icelandic"),
    **_codes("MT", "Malta", "Maltese"),
    **_codes("CY", "Cyprus", "Cypriot"),
}

_US_STATES: dict[str, str] = {
    "Alabama": "AL", "Alaska": "AK", "Arizona": "AZ", "Arkansas": "AR", "California": "CA",
    "Colorado": "CO", "Connecticut": "CT", "Delaware": "DE", "District of Columbia": "DC",
    "Florida": "FL", "Georgia": "GA", "Hawaii": "HI", "Idaho": "ID", "Illinois": "IL",
    "Indiana": "IN", "Iowa": "IA", "Kansas": "KS", "Kentucky": "KY", "Louisiana": "LA",
    "Maine": "ME", "Maryland": "MD", "Massachusetts": "MA", "Michigan": "MI",
    "Minnesota": "MN", "Mississippi": "MS", "Missouri": "MO", "Montana": "MT",
    "Nebraska": "NE", "Nevada": "NV", "New Hampshire": "NH", "New Jersey": "NJ",
    "New Mexico": "NM", "New York": "NY", "North Carolina": "NC", "North Dakota": "ND",
    "Ohio": "OH", "Oklahoma": "OK", "Oregon": "OR", "Pennsylvania": "PA", "Puerto Rico": "PR",
    "Rhode Island": "RI", "South Carolina": "SC", "South Dakota": "SD", "Tennessee": "TN",
    "Texas": "TX", "Utah": "UT", "Vermont": "VT", "Virginia": "VA", "Washington": "WA",
    "West Virginia": "WV", "Wisconsin": "WI", "Wyoming": "WY",
}

_EU_VAT = {
    "AT", "BE", "BG", "CY", "CZ", "DE", "DK", "EE", "EL", "ES", "FI", "FR", "HR",
    "HU", "IE", "IT", "LT", "LU", "LV", "MT", "NL", "PL", "PT", "RO", "SE", "SI",
    "SK", "XI",
}

# --------------------------------------------------------------------------- patterns

_CASE_SENSITIVE_ALIASES = {"US", "USA", "U.S.", "U.S.A.", "UK", "U.K."}


def _alternation(values: Iterable[str]) -> str:
    return "|".join(re.escape(value) for value in sorted(values, key=len, reverse=True))


def _alias(alias: str) -> str:
    escaped = re.escape(alias)
    return f"(?-i:{escaped})" if alias in _CASE_SENSITIVE_ALIASES else escaped


_COUNTRY_PATTERN = "|".join(
    _alias(alias) for alias in sorted(_COUNTRY_ALIASES, key=len, reverse=True)
)
_STATE_PATTERN = _alternation(_US_STATES)
_VAT_PATTERN = "|".join(sorted(_EU_VAT))

_COUNTRY_LOOKUP = {
    re.sub(r"[.'’]", "", name).casefold(): code for name, code in _COUNTRY_ALIASES.items()
}
_STATE_LOOKUP = {name.casefold(): code for name, code in _US_STATES.items()}

_COUNTRY_CUED = re.compile(
    r"\b(?:in|at|from|based\s+in|located\s+in|registered\s+in|headquartered\s+in|"
    r"incorporated\s+in)\s+(?:the\s+)?(" + _COUNTRY_PATTERN + r")\b",
    re.I,
)
_COUNTRY_TRAILING = re.compile(
    r",\s*(" + _COUNTRY_PATTERN + r")\s*(?:$|[.?!])", re.I
)
_COUNTRY_BEFORE = re.compile(
    r"\b(" + _COUNTRY_PATTERN + r")\s+(?:compan(?:y|ies)|business|firm|entity|charity|"
    r"non-?profit|foundation|universit(?:y|ies)|college|colleges|institute|institutes|"
    r"research\s+(?:organization|organisation|institution|centre|center)|registry|register)\b",
    re.I,
)
_COUNTRY_BASED = re.compile(r"\b(" + _COUNTRY_PATTERN + r")-based\b", re.I)
_COUNTRY_PAREN = re.compile(r"\(\s*(" + _COUNTRY_PATTERN + r")\s*\)", re.I)

_STATE_CUED = re.compile(
    r"\b(?:in|of|based\s+in|located\s+in|registered\s+in|state\s+of)\s+(?:the\s+)?("
    + _STATE_PATTERN
    + r")\b",
    re.I,
)
_STATE_BASED = re.compile(r"\b(" + _STATE_PATTERN + r")-based\b", re.I)
_STATE_PAREN = re.compile(r"\(\s*(" + _STATE_PATTERN + r")\s*\)", re.I)
_STATE_BEFORE = re.compile(
    r"\b(" + _STATE_PATTERN + r")\s+(?:non-?profit|charity|foundation|organization|"
    r"organisation|tax-exempt)\b",
    re.I,
)
_STATE_CODE_CUED = re.compile(
    r"(?:\bin\b|,|state\s+of)\s+([A-Z]{2})\b(?!\s+(?:[A-Z]{2}\b))"
)
_STATE_CODE_BEFORE = re.compile(r"\b([A-Z]{2})\s+(?:non-?profit|charity|foundation)\b")
_STATE_CODE_AFTER = re.compile(r"\bstate\s+([A-Z]{2})\b")
_STATE_NAME_BEFORE = re.compile(r"\b(" + _STATE_PATTERN + r")\s+state\b", re.I)
_US_CODES = set(_US_STATES.values())

_STATE_TRAILING = re.compile(r",\s*(?:the\s+)?(" + _STATE_PATTERN + r")\b", re.I)

_COMPANY_TERM = re.compile(
    r"\b(?:compan(?:y|ies)|business(?:es)?|firms?|corporations?|corp\b|enterprises?|"
    r"legal\s+entit(?:y|ies)|entit(?:y|ies)|organi[sz]ations?|startups?|"
    r"holding\s+compan(?:y|ies)|parent\s+compan(?:y|ies)|subsidiar(?:y|ies)|"
    r"manufacturers?|retailers?)\b",
    re.I,
)
_COMPANY_SUFFIX = re.compile(
    r"(?:(?<![A-Za-z])(?:Inc|LLC|Ltd|Limited|PLC|GmbH|AG|SA|SAS|SARL|BV|NV|AB|Oy|Oyj|"
    r"AS|ASA|Pty|Corp|Corporation|Holdings|Group)(?![A-Za-z]))"
)
_RESEARCH_TERM = re.compile(
    r"\b(?:universit(?:y|ies)|colleges?|institutes?|institutions?|polytechnics?|academ(?:y|ies)|"
    r"research\s+(?:organi[sz]ations?|institutions?|centres?|centers?)|higher\s+education)\b",
    re.I,
)
_NONPROFIT_SPECIFIC = re.compile(
    r"\b(?:non-?profit|not-for-profit|tax[- ]exempt|501\s*\(\s*c\s*\)\s*\(\s*3\s*\)|"
    r"IRS|ProPublica|Nonprofit\s+Explorer|NTEE|exempt[- ]organi[sz]ations?|"
    r"(?:IRS\s+)?ruling\s+date)\b",
    re.I,
)
_NONPROFIT_AMBIGUOUS = re.compile(
    r"\b(?:charit(?:y|ies|able)|foundations?|endowments?)\b", re.I
)
_UK_CHARITY = re.compile(
    r"\b(?:UK|British|England|Wales|English|Welsh|Scotland|Scottish|Northern\s+Ireland)\b"
    r".*\b(?:charit(?:y|ies|able)|registered\s+charity)\b|"
    r"\b(?:charit(?:y|ies|able)|registered\s+charity)\b.*"
    r"\b(?:UK|British|England|Wales|English|Welsh|Scotland|Scottish|Northern\s+Ireland)\b|"
    r"\b(?:Charity\s+Commission|registered\s+charity|charity\s+number|GB-CHC|findthatcharity)\b",
    re.I,
)
_US_MARKER = re.compile(
    r"\b(?:United\s+States|(?-i:USA|U\.S\.A?\.?|US)|America|American|IRS|ProPublica|"
    r"Nonprofit\s+Explorer)\b",
    re.I,
)
_SOURCE = re.compile(
    r"\b(?:GLEIF|ROR|Research\s+Organization\s+Registry|ProPublica|Nonprofit\s+Explorer|"
    r"Brreg|Brønnøysund|Enhetsregisteret|PRH|YTJ|recherche-entreprises|"
    r"annuaire-entreprises|BrasilAPI|Receita\s+Federal|Charity\s+Commission|"
    r"findthatcharity|VIES)\b",
    re.I,
)
_LEGAL_TASK = re.compile(
    r"\b(?:legal\s+name|official\s+name|registered\s+name|company\s+name|business\s+name|"
    r"trading\s+name|trade\s+name|legal\s+title|official\s+title|registered\s+title|"
    r"corporate\s+title|company\s+title|registered\s+address|registered\s+office|"
    r"legal\s+address|head(?:quarters| office)|HQ|jurisdiction|registration\s+number|"
    r"registration\s+date|registration\s+status|company\s+number|registered\s+number|"
    r"country\s+of\s+registration|place\s+of\s+registration|domicile|domiciled|legal\s+form|"
    r"company\s+type|date\s+of\s+incorporation|incorporation\s+date|date\s+of\s+registration|"
    r"place\s+of\s+incorporation|country\s+of\s+incorporation|"
    r"registered\s+as|registered|incorporated|based|active|in\s+good\s+standing|dissolved|"
    r"struck\s+off|legal\s+status|company\s+status|exist|operate|LEI|SIREN|SIRET|CNPJ|EIN|"
    r"ROR(?:\s+ID)?|charity\s+number|"
    r"VAT\s+number|organi[sz]ation\s+number|business\s+ID)\b",
    re.I,
)
_PERSONAL = re.compile(
    r"\b(?:CEO|chief\s+executive|CFO|COO|CTO|directors?|board\s+members?|officers?|"
    r"employees?|staff|founders?|co-?founders?|owners?|presidents?|"
    r"chair(?:man|woman|person)?|managers?|contact\s+person|head\s+of|"
    r"who\s+works\s+at|staff\s+directory|who\s+(?:co-?)?founded)\b",
    re.I,
)
_PERSON_OF_ENTITY = re.compile(
    r"\b(?:CEO|chief\s+executive|CFO|COO|CTO)\b.*\bof\s+(?:the\s+)?[A-Z][\w&.'-]*",
    re.I,
)
_OWNERSHIP = re.compile(
    r"\b(?:who\s+owns|owner\s+of|parent\s+(?:company|organization|organisation)|"
    r"subsidiar(?:y|ies)|shareholders?|beneficial\s+owner|acquired\s+by|merger|"
    r"(?:that|which)\s+owns|owns|branches?|branch\s+(?:locations?|offices?)|registered\s+agent)\b",
    re.I,
)
# A sentence can define an entity by its place in a group: "the parent company is X".
# That names a registrant; it does not ask who owns whom.
_OWNERSHIP_DEFINITION = re.compile(
    r"\b(?:parent(?:\s+(?:company|organization|organisation))?|owner|subsidiar(?:y|ies)|"
    r"holding\s+company)\b[^.;:]{0,40}?\b(?:is|are|was|were)\s+(?:the\s+)?[A-Z]",
    re.I,
)
_OTHER_DOMAIN = re.compile(
    r"\b(?:FDIC|Federal\s+Deposit\s+Insurance|business\s+licen[cs]es?|licen[cs]es?\s+number|"
    r"permits?|jobs?|hiring|careers?|vacanc(?:y|ies)|salar(?:y|ies)|compensation|"
    r"government\s+contracts?|federal\s+contracts?|contract\s+awards?|procurement|tenders?|"
    r"trademarks?|patents?|copyright|domain\s+names?|stock\s+price|share\s+price|"
    r"market\s+cap|earnings|valuation|funding\s+round|phone\s+(?:number|no\.?)|"
    r"telephone\s+(?:number|no\.?)|email\s+address|website|"
    r"contact\s+(?:details|information|info|person|number|email)|annual\s+report|"
    r"filings?(?!\s+(?:address|city|state|location))|"
    r"lawsuit|latest\s+news|news\s+(?:about|on|for)|news\s+articles?|"
    r"grants?\s+(?:from|to)|grant\s+(?:funding|program|applications?)|revenue\s+(?:of|for|in)|"
    r"annual\s+revenue|tuition|admissions|scholarships?|rankings?|"
    r"best\s+universit(?:y|ies))\b|\b(?:news|phone|email|contact|grants?|revenue|funding|stock)\s*$",
    re.I,
)
_BANK_BRANCH = re.compile(
    r"\b(?:bank|credit\s+union|savings\s+institution)\b.*\bbranches?\b|"
    r"\bbranches?\b.*\b(?:bank|credit\s+union|savings\s+institution)\b",
    re.I,
)
_URL = re.compile(r"https?://|www\.", re.I)
# An explicitly excluded company can otherwise become the highest-ranked name.
_NAME_RUN = (
    r"[\"“]?[A-ZÀ-Ý][\w.&'’-]*(?:\s+(?:(?:of|the|and|&|de|van)\s+)*[A-ZÀ-Ý][\w.&'’-]*)*[\"”]?"
)
# The register's English title reads as a capitalized name; its own short name is a label.
_BRREG_TITLE = re.compile(
    r"(?:the\s+)?(?:Norwegian\s+)?Central\s+Coordinating\s+Register\s+for\s+Legal\s+Entities",
    re.I,
)
_EXCLUDED = re.compile(
    rf"\s*\(\s*(?i:not|excluding|except|unlike|rather than|instead of|other than)\s+"
    rf"(?i:the\s+)?{_NAME_RUN}\s*\)"
    rf"|,?\s+(?i:and\s+)?(?i:not|excluding|rather than|instead of|other than)\s+"
    rf"(?i:the\s+)?{_NAME_RUN}"
)
_ROR_URL = re.compile(r"(?:https?://)?(?:www\.)?ror\.org/", re.I)

# --------------------------------------------------------------------------- identifier patterns

_LEI_LABEL = re.compile(r"\b(?:LEI|legal\s+entity\s+identifier)\b", re.I)
_LEI_VALUE = re.compile(
    r"\b(?:LEI|legal\s+entity\s+identifier)\b(?:\s*(?:number|no\.?|id|identifier|code|"
    r"record|value))?\s*[:#=]?\s*([A-Za-z0-9]{20})\b",
    re.I,
)
_LEI_BARE = re.compile(r"\b([A-Za-z0-9]{20})\b")

_ROR_LABEL = re.compile(r"\b(?:ROR|Research\s+Organization\s+Registry)\b", re.I)
_ROR_URL_VALUE = re.compile(
    r"(?:https?://)?(?:www\.)?ror\.org/(0[A-Za-z0-9]{8})\b", re.I
)
_ROR_LABEL_VALUE = re.compile(
    r"\b(?:ROR|Research\s+Organization\s+Registry)\b(?:\s*(?:ID|identifier|record|profile|"
    r"number|code))?\s*[:#=]?\s*(0[A-Za-z0-9]{8})\b",
    re.I,
)
_ROR_BARE = re.compile(r"\b(0[A-Za-z0-9]{8})\b")

_SIRET_LABEL = re.compile(
    r"\bSIRET\b[^0-9]{0,40}(\d{3}\s?\d{3}\s?\d{3}\s?\d{5}|\d{14})\b",
    re.I,
)
_SIREN_LABEL = re.compile(
    r"\bSIREN\b[^0-9]{0,40}(\d{3}\s?\d{3}\s?\d{3})\b",
    re.I,
)
_SIREN_FRENCH = re.compile(
    r"\b(?:French|France)\s+(?:company|business|firm|entity)\b.{0,30}?"
    r"(\d{3}\s?\d{3}\s?\d{3})\b",
    re.I,
)
_SIREN_IN_FRANCE = re.compile(
    r"\b(?:company|business|firm|entity)\s+(?:in|of)\s+France\b.{0,30}?"
    r"(\d{3}\s?\d{3}\s?\d{3})\b",
    re.I,
)

_NORWAY_LABEL = re.compile(
    r"\b(?:organisasjonsnummer|organisasjonsnr|org\.?\s*(?:nr\.?|number|no\.?)"
    r"|organi[sz]ation\s+(?:number|no\.?)"
    r"|Norwegian\s+(?:company\s+)?(?:registration\s+)?(?:number|no\.?)"
    r"|Brreg|Brønnøysund|Enhetsregisteret)\b[^0-9]{0,40}"
    r"(\d{3}\s?\d{3}\s?\d{3})\b",
    re.I,
)
_NORWAY_CONTEXT = re.compile(
    r"\b(?:Norwegian|Norway)\s+(?:company|business|firm|entity)\b.{0,30}?"
    r"(\d{3}\s?\d{3}\s?\d{3})\b|"
    r"\b(?:company|business|firm|entity)\s+(?:in|of)\s+Norway\b.{0,30}?"
    r"(\d{3}\s?\d{3}\s?\d{3})\b",
    re.I,
)

_CNPJ_LABEL = re.compile(r"\bCNPJ\b", re.I)
_CNPJ_VALUE = re.compile(
    r"\bCNPJ\b[^0-9]{0,40}(\d{2}\.?\d{3}\.?\d{3}\/?\d{4}-?\d{2})\b",
    re.I,
)
_CNPJ_FORMATTED = re.compile(r"\b\d{2}\.\d{3}\.\d{3}/\d{4}-\d{2}\b")
_CNPJ_CONTEXT = re.compile(
    r"\b(?:Brazil|Brazilian|Brasil|Receita\s+Federal|BrasilAPI)\b.{0,30}?(\d{14})\b",
    re.I,
)

_EIN_DASHED = re.compile(r"\b(\d{2})-(\d{7})\b")
_EIN_LABEL = re.compile(
    r"\b(?:EIN|Employer\s+Identification\s+Number)\b[^0-9]{0,40}(\d{2}-?\d{7})\b",
    re.I,
)
_EIN_US_CONTEXT = re.compile(
    r"\b(?:(?-i:US)|United\s+States|American|IRS)\b.{0,30}?(?:charity|non-?profit|"
    r"tax[- ]exempt|organization|organisation)\b.{0,20}?(\d{9})\b|"
    r"\b(?:charity|non-?profit|tax[- ]exempt|organization|organisation)\b.{0,20}?"
    r"\b(?:(?-i:US)|United\s+States|American|IRS)\b.{0,20}?(\d{9})\b|"
    r"\b(?:charity|non-?profit|tax[- ]exempt|organization|organisation)\b.{0,30}?"
    r"(\d{9})\b.{0,20}?\b(?:(?-i:US)|United\s+States|American|IRS)\b",
    re.I,
)

_UK_CHARITY_ID = re.compile(r"\bGB-CHC-(\d{5,7})\b", re.I)
_UK_CHARITY_NUMBER = re.compile(
    r"\b(?:registered\s+charity|charity\s+commission|charity\s+number|charity\s+no\.?|"
    r"charity\s+registration|charity\s+reg\.?)\b[^0-9]{0,40}(\d{5,7})\b|"
    r"\bcharity\s+(\d{5,7})\b|"
    r"\bcharity\b[^0-9]{0,40}\b(?:number|no\.?|registration)\b[^0-9]{0,20}(\d{5,7})\b|"
    r"\b(?:UK|British|England|Wales)\s+(?:registered\s+)?charity\b[^0-9]{0,40}(\d{5,7})\b|"
    r"\b(\d{5,7})\s+(?:registered\s+charity|charity\s+number|charity\s+commission)\b",
    re.I,
)
_UK_COMPANY_NUMBER = re.compile(
    r"\b(?:Companies\s+House|UK\s+company\s+(?:number|registration)|British\s+company\s+"
    r"(?:number|registration))\b",
    re.I,
)

_VAT_LABEL = re.compile(
    r"\b(?:VAT|VIES)\b(?:\s*(?:number|no\.?|id|registration(?:\s+number)?|"
    r"check|validation|status))?\s*(?:for|of|:|=|is)?\s*"
    r"(?=(?:" + _VAT_PATTERN + r"))([A-Za-z]{2})[ .-]?"
    r"([0-9A-Za-z](?:[ .-]?[0-9A-Za-z]){1,14})\b",
    re.I,
)
_VAT_TOKEN = re.compile(
    r"\b(" + _VAT_PATTERN + r")\s?([0-9A-Za-z](?=[0-9A-Za-z .-]*\d)(?:[ .-]?[0-9A-Za-z]){1,14})\b",
    re.I,
)

_FINLAND_LABEL = re.compile(
    r"\b(?:Finnish\s+)?(?:business\s+ID|Y-tunnus|yritystunnus)\b"
    r"[^0-9]{0,40}(\d{7}-\d)\b",
    re.I,
)
_FINLAND_CONTEXT = re.compile(
    r"\b(?:Finland|Finnish|PRH|YTJ)\b.{0,30}?(\d{7}-\d)\b|"
    r"\b(\d{7}-\d)\b.{0,30}?\b(?:Finland|Finnish|PRH|YTJ)\b",
    re.I,
)

# --------------------------------------------------------------------------- name patterns

_QUOTED = re.compile(r"[\"“”]([^\"“”]{2,160})[\"“”]")
_QUOTED_SINGLE = re.compile(r"(?<!\w)['‘]([^'’]{2,160})['’](?!\w)")

_ACTION = (
    r"(?:find|search(?:\s+for)?|look\s*up|identify|verify|resolve|check|confirm|get|"
    r"retrieve|locate|show|list)"
)
_ENTITY_NOUN = (
    r"(?:compan(?:y|ies)|business(?:es)?|firms?|corporations?|legal\s+entit(?:y|ies)|"
    r"entit(?:y|ies)|organi[sz]ations?|charit(?:y|ies)|non-?profits?|foundations?|"
    r"universit(?:y|ies)|colleges?|institutes?|research\s+(?:organi[sz]ations?|"
    r"institutions?))"
)
_INDIRECT_SUBJECT = re.compile(
    r"\b(?:the|this|that)\s+(?:" + _ENTITY_NOUN + r")\s+"
    r"(?:that|which|who|whose|behind|making|producing|operating|running|owning)\b",
    re.I,
)
_REGISTRY_FOR = re.compile(
    r"\b(?:search|look\s*up|find|query|check)\s+(?:the\s+)?"
    r"(?:[A-Za-z'’\-]+\s+){0,4}(?:registry|register|database)\s+(?:for|of)\s+(.+)",
    re.I,
)
_SOURCE_FOR = re.compile(
    _SOURCE.pattern
    + r"\s*(?:record|entry|profile|page|api)?\s*(?:(?:for|of)\s+|:\s*)(.+)",
    re.I,
)
_SOURCE_AFTER = re.compile(
    r"\b" + _ACTION + r"\s+(?:me\s+)?(?:the\s+)?(.+?)\s+(?:in|on|at)\s+(?:the\s+)?"
    r"(?:" + _SOURCE.pattern + r"|(?:[A-Za-z'’\-]+\s+){0,4}(?:registry|register|database))"
    r"\b",
    re.I,
)
_ACTION_COUNTRY = re.compile(
    r"\b" + _ACTION + r"\s+(?!the\b)(.+?)\s+(?:in|of)\s+(?:the\s+)?(?:"
    + _COUNTRY_PATTERN
    + r"|"
    + _STATE_PATTERN
    + r")\b",
    re.I,
)

# Label-only requests ask for a missing identifier rather than naming a subject.
_LEI_REQUEST = _LEI_LABEL
_ROR_REQUEST = _ROR_LABEL
_SIREN_REQUEST = re.compile(r"\bSIREN\b|\bSIRET\b", re.I)
_EIN_REQUEST = re.compile(r"\b(?:EIN|Employer\s+Identification\s+Number)\b", re.I)
_NORWAY_REQUEST = re.compile(
    r"\b(?:organisasjonsnummer|organisasjonsnr|org\.?\s*(?:nr\.?|number|no\.?)"
    r"|organi[sz]ation\s+number"
    r"|Norwegian\s+(?:company\s+)?(?:registration\s+)?(?:number|no\.?)"
    r"|Brreg|Brønnøysund|Enhetsregisteret)\b",
    re.I,
)
_FINLAND_REQUEST = re.compile(
    r"\b(?:Finnish\s+)?(?:business\s+ID|Y-tunnus|yritystunnus)\b|\bPRH\b|\bYTJ\b", re.I
)
_VAT_REQUEST = re.compile(r"\b(?:VAT|VIES)\b", re.I)
_NON_EU = (
    r"(?-i:UK|GB|NO|CH|IS|LI)|"
    r"(?:Switzerland|Swiss|Norway|Norwegian|United Kingdom|British|Iceland|Icelandic|Liechtenstein)"
)
_NON_EU_VAT = re.compile(
    r"\b(?:" + _NON_EU + r")\b.{0,20}?\bVAT\b|"
    r"\bVAT\b.{0,30}?\b(?:" + _NON_EU + r")\b|"
    r"\bVAT\b.{0,30}?\b(?-i:GB|NO|CH|IS|LI)(?=[0-9A-Z])",
    re.I,
)

# Every word that labels a requested field or a source, never the registrant.
_ASK_WORDS = re.compile(
    r"\b(?:LEI|legal\s+entity\s+identifier|ROR(?:\s+ID)?|SIREN|SIRET|CNPJ|EIN|VAT|VIES|"
    r"IRS|charity\s+number|registration\s+number|registration\s+date|company\s+number|"
    r"legal\s+form|legal\s+name|official\s+name|registered\s+name|company\s+name|"
    r"address|mailing\s+address|registered\s+office|registered\s+address|legal\s+address|"
    r"head\s*office|headquarters|HQ|jurisdiction|status|NTEE|NAF|NACE|CNAE)\b",
    re.I,
)

# A proper name is a run of capitalized words joined by lowercase connectors
# ("University of Oxford", "Johnson and Johnson"). Reading tokens instead of matching a
# fixed list of sentence shapes keeps the name independent of where a long question
# puts it and of the roles, fields and places wrapped around it.
_TOKEN = re.compile(r"[\w'’&./\-]+|[^\w\s]")
_CONNECTOR = frozenset(
    "of the and or nor for de des du della der den van von da di la le und y e et &".split()
)
_DETERMINER = frozenset("the a an this that these those".split())
# Capitalized words that open a sentence, question or clause: a run cannot begin with one.
_CLAUSE_HEAD = frozenset(
    """what which who whom whose where when why how is are was were be been being
    does do did has have had can could should would will may might must
    i we you he she it they me us them my our your his her its their
    find search look show give tell provide get retrieve locate identify verify confirm
    check list name quote explain describe compare cite report
    for from with by about on at in into over under between among after before during
    and or but also however additionally furthermore please note see use using according
    regarding concerning regards re per verifying
    """.split()
)
_IMPERATIVE = frozenset("take consider".split())
# Words that introduce a named subject: "the ROR of X", "held by X", "X is ...".
_FRAME = frozenset(
    "of for by as from is was are were named called registered filed known trading".split()
)
_VERB_AFTER = frozenset(
    "is are was were has have had files holds carries operates appears runs owns needs".split()
)
# A hyphen followed by lowercase ("New York-based") makes a compound adjective that
# qualifies a later name, not part of it.
_COMPOUND = re.compile(r"^[A-Z][\w'’.]*-[a-z][\w'’\-]*$")
# "San Francisco-based Internet Archive": the place and its participle qualify the name
# that follows. They are never part of it, so the whole run is dropped.
_PLACE_MODIFIER = re.compile(
    r"-(?:based|headquartered|registered|incorporated|domiciled|located|listed|founded|"
    r"owned|run|operated|funded|backed|area|wide)$",
    re.I,
)
# Single words that are registry vocabulary rather than a name.
_LABEL = re.compile(
    r"^(?:lei|ror|siren|siret|cnpj|ein|vat|vies|irs|hq|naf|nace|cnae|ntee|id|ids|gleif|"
    r"propublica|brasilapi|brreg|brønnøysund|enhetsregisteret|prh|ytj|registry|register|"
    r"database)$",
    re.I,
)
_LABEL_PATTERNS = (
    _LEI_LABEL,
    _ROR_LABEL,
    _SIREN_REQUEST,
    _EIN_REQUEST,
    _NORWAY_REQUEST,
    _FINLAND_REQUEST,
    _VAT_REQUEST,
    _CNPJ_LABEL,
    _ASK_WORDS,
)

# A register may append a legal form the caller abbreviates or spells out. Grouping the
# forms lets "Siemens AG" match the register's "Siemens Aktiengesellschaft" without
# treating two different names as equal.
_FORM_CLASS: dict[str, str] = {
    "inc": "inc", "incorporated": "inc",
    "ltd": "ltd", "limited": "ltd", "public limited company": "plc", "plc": "plc",
    "llc": "llc",
    "gmbh": "gmbh", "gesellschaft mit beschrankter haftung": "gmbh",
    "ag": "ag", "aktiengesellschaft": "ag", "se": "se", "societas europaea": "se",
    "sa": "sa", "societe anonyme": "sa", "sociedad anonima": "sa",
    "sas": "sas", "societe par actions simplifiee": "sas",
    "sarl": "sarl", "societe a responsabilite limitee": "sarl",
    "bv": "bv", "besloten vennootschap": "bv",
    "nv": "nv", "naamloze vennootschap": "nv",
    "ab": "ab", "aktiebolag": "ab",
    "oy": "oy", "osakeyhtio": "oy", "oyj": "oyj", "julkinen osakeyhtio": "oyj",
    "as": "as", "asa": "asa", "allmennaksjeselskap": "asa",
    "pty": "pty", "proprietary limited": "pty",
    "spa": "spa", "societa per azioni": "spa",
    "srl": "srl", "societa a responsabilita limitata": "srl",
    "corp": "corp", "corporation": "corp", "co": "co", "company": "co",
    "holdings": "holdings", "group": "group", "lp": "lp", "llp": "llp", "kk": "kk",
}
# A legal form some languages write before the name ("Aktieselskapet Vinmonopolet") where the
# register prints it after ("VINMONOPOLET AS").
_LEADING_FORM: dict[str, str] = {
    "aktieselskapet": "as", "aksjeselskapet": "as", "aksjeselskap": "as",
    "aktieselskab": "as", "aktieselskabet": "as",
}
# The long form a register may print where the caller abbreviated the legal form.
_FORM_LONG: dict[str, str] = {
    "inc": "Incorporated",
    "ltd": "Limited",
    "plc": "Public Limited Company",
    "gmbh": "Gesellschaft mit beschränkter Haftung",
    "ag": "Aktiengesellschaft",
    "se": "Societas Europaea",
    "sa": "Société Anonyme",
    "sas": "Société par Actions Simplifiée",
    "sarl": "Société à Responsabilité Limitée",
    "bv": "Besloten Vennootschap",
    "nv": "Naamloze Vennootschap",
    "ab": "Aktiebolag",
    "oy": "Osakeyhtiö",
    "oyj": "Julkinen Osakeyhtiö",
    "asa": "Allmennaksjeselskap",
    "pty": "Proprietary Limited",
    "spa": "Società per Azioni",
    "srl": "Società a responsabilità limitata",
}
# Entity words that end a registered name but are not exchangeable legal forms.
_ENTITY_SUFFIX = frozenset(
    "foundation trust society association institute institut university college "
    "academy polytechnic organisation organization council authority".split()
)
# --------------------------------------------------------------------------- helpers


def _digits(value: str) -> str:
    return re.sub(r"\D", "", value)


def _valid_lei(value: str) -> bool:
    upper = value.upper()
    if len(upper) != 20 or not upper.isalnum() or upper[4:6] != "00":
        return False
    digits = "".join(str(ord(char) - 55) if char.isalpha() else char for char in upper)
    return int(digits) % 97 == 1


def _country_code(value: str) -> str | None:
    key = re.sub(r"[.'’]", "", value).casefold()
    return _COUNTRY_LOOKUP.get(key)


def _country(text: str) -> str | None:
    for pattern in (
        _COUNTRY_CUED,
        _COUNTRY_BEFORE,
        _COUNTRY_BASED,
        _COUNTRY_TRAILING,
        _COUNTRY_PAREN,
    ):
        match = pattern.search(text)
        if match:
            return _country_code(match.group(1))
    return None


def _state_code(value: str) -> str | None:
    return _STATE_LOOKUP.get(value.casefold())


_OWN_CODE = re.compile(r"(?:\s+[A-Z][\w.]*)*\s*,\s*(D\.C\.|[A-Z]{2})(?!\w)")


def _us_state(text: str) -> str | None:
    for pattern in (
        _STATE_CUED,
        _STATE_BEFORE,
        _STATE_BASED,
        _STATE_PAREN,
        _STATE_NAME_BEFORE,
        _STATE_TRAILING,
    ):
        match = pattern.search(text)
        if match:
            # "Washington, DC" and "Kansas City, MO" name a city that shares its word with
            # a state; the code written after it is the state of the record.
            own = _OWN_CODE.match(text, match.end())
            code = own and own.group(1).replace(".", "")
            return code if code in _US_CODES else _state_code(match.group(1))
    for pattern in (_STATE_CODE_CUED, _STATE_CODE_BEFORE, _STATE_CODE_AFTER):
        match = pattern.search(text)
        if match and match.group(1) in _US_CODES:
            return match.group(1)
    return None


def _implied_country(text: str) -> str | None:
    for pattern, code in (
        (r"\bSIREN\b|\bSIRET\b|recherche-entreprises|annuaire-entreprises", "FR"),
        (r"\borganisasjonsnummer\b|\borg\.?\s*nr\b|Brreg|Brønnøysund|Enhetsregisteret", "NO"),
        (r"\bY-tunnus\b|\byritystunnus\b|\bPRH\b|\bYTJ\b", "FI"),
        (r"\bCNPJ\b|BrasilAPI|Receita\s+Federal", "BR"),
        (r"\bCNAE\b", "BR"),
        (r"\bNAF\b|\bINSEE\b|Infogreffe", "FR"),
        (
            r"\bEIN\b|ProPublica|Nonprofit\s+Explorer|\bIRS\b|\bNTEE\b|"
            r"501\s*\(\s*c\s*\)|exempt[- ]organi[sz]ation|\bruling\s+date\b",
            "US",
        ),
        (r"Charity\s+Commission|GB-CHC|findthatcharity", "GB"),
    ):
        if re.search(pattern, text, re.I):
            return code
    return None


def _limit(text: str) -> int | None:
    words = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
             "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10}
    number = r"(\d{1,3}|" + "|".join(words) + r")"
    noun = (
        r"(?:companies|businesses|firms|results|records|matches|entries|universities|"
        r"colleges|institutes|charities|non-?profits|organi[sz]ations|entities|names)"
    )
    match = re.search(r"\b" + number + r"\s+" + noun + r"\b", text, re.I)
    if not match:
        match = re.search(
            r"\b(?:list|show|give|return|find|get|top|first|limit(?:\s+to)?)\s+"
            r"(?:me\s+)?(?:the\s+)?" + number + r"\b",
            text,
            re.I,
        )
    if not match:
        return None
    raw = match.group(1).casefold()
    value = words.get(raw, int(raw) if raw.isdigit() else 0)
    return min(value, 200) if value >= 1 else None


def _exact_name(text: str) -> bool:
    return bool(
        _QUOTED.search(text)
        or _QUOTED_SINGLE.search(text)
        or re.search(
            r"\b(?:exactly|legally|formally|officially)\s+(?:named|called|registered)|"
            r"\bexact\s+(?:name|legal\s+name)|\bthe\s+name\s+is\s+exactly|\bregistered\s+as\b",
            text,
            re.I,
        )
    )


def _form_key(token: str) -> str | None:
    return _FORM_CLASS.get(token.strip(".,;:()").replace(".", "").casefold())


def _expanded_form(name: str) -> str | None:
    """Spell out a trailing abbreviated legal form, e.g. "AG" as "Aktiengesellschaft".

    A register may index the entity under the spelled-out form only; the spelled-out
    search is an extra attempt, and a returned record must still carry the name.
    """
    words = name.split()
    if not words:
        return None
    long_form = _FORM_LONG.get(_form_key(words[-1]) or "")
    if not long_form or long_form.casefold() == words[-1].strip(".,").casefold():
        return None
    return " ".join([*words[:-1], long_form])


def _possessive(token: str) -> bool:
    return token.endswith(("'s", "’s"))


def _place_abbreviation(token: str) -> bool:
    letters = token.replace(".", "")
    return 2 <= len(letters) <= 3 and letters.isupper() and _geographic(token.rstrip("."))


def _closes_name(token: str) -> bool:
    base = re.sub(r"['’]s$", "", token)
    return _form_key(base) is not None or base.strip(".").casefold() in _ENTITY_SUFFIX


def _geographic(token: str) -> bool:
    base = re.sub(r"['’]s$", "", token)
    return _country_code(base) is not None or _state_code(base) is not None


def _tokens(text: str) -> list[tuple[str, int]]:
    return [(found.group(0), found.start()) for found in _TOKEN.finditer(text)]


def _runs(tokens: list[tuple[str, int]]) -> list[list[int]]:
    """Index runs of capitalized words joined by connectors, split at clause and label words."""
    runs: list[list[int]] = []
    current: list[int] = []
    for index, (token, _) in enumerate(tokens):
        low = token.casefold()
        head = low.split("'")[0].split("’")[0]
        if token[0].isupper() and low not in _DETERMINER and head not in _DETERMINER:
            if low in _CLAUSE_HEAD or head in _CLAUSE_HEAD or _label_word(token):
                if current:
                    runs.append(current)
                current = []
                continue
            current.append(index)
            if _PLACE_MODIFIER.search(token):
                current = []
            elif _COMPOUND.match(token):
                runs.append(current)
                current = []
            elif len(current) > 1 and _possessive(token) and _closes_name(token):
                # The possessive ending a corporate suffix separates the next qualifier.
                runs.append(current)
                current = []
            elif (
                len(current) > 1
                and _possessive(token)
                and index + 1 < len(tokens)
                and (
                    _place_abbreviation(tokens[index + 1][0])
                    or _state_code(tokens[index + 1][0]) is not None
                )
            ):
                # "the Mozilla Foundation's U.S. status", "Khan Academy's California
                # entity": a possessive followed by a place states the place of the
                # name's own record, so the name ends at the possessive. A demonym
                # ("Danish parent") stays with the run.
                runs.append(current)
                current = []
            continue
        elif current and low in _CONNECTOR:
            current.append(index)
        elif current:
            runs.append(current)
            current = []
    if current:
        runs.append(current)
    return runs


def _neighbour(
    tokens: list[tuple[str, int]], start: int, step: int
) -> tuple[str, int] | None:
    index = start + step
    while 0 <= index < len(tokens):
        token = tokens[index][0]
        if any(character.isalnum() for character in token):
            return token, index
        if token not in ("\"", "“", "”", "'", "‘", "’"):
            return token, index
        index += step
    return None


def _trim_place(name: str, text: str) -> str:
    """Drop a trailing "of New York" that names the question's jurisdiction, not the entity.

    "Bank of England" and "University of Cape Town" keep their place because the
    question does not read it as a jurisdiction.
    """
    country, state = _country(text), _us_state(text)
    match = re.match(
        r"^(?P<base>.+?)\s+(?:of|in|at|from)\s+(?:the\s+)?(?P<place>[A-Za-z][\w'’.\- ]*)$",
        name,
    )
    if not match:
        return name
    place = match.group("place")
    if (state and _state_code(place) == state) or (country and _country_code(place) == country):
        return match.group("base")
    return name


def _label_word(word: str) -> bool:
    """True for a word that names the requested field or its source."""
    token = word.strip(".,;:?!\"“”")
    if not token:
        return False
    return any(pattern.fullmatch(token) for pattern in (*_LABEL_PATTERNS, _LABEL))


def _candidate_name(
    text: str, tokens: list[tuple[str, int]], run: list[int]
) -> tuple[str, int, int] | None:
    indices = list(run)
    words = [tokens[index][0] for index in indices]
    while words and words[-1].casefold() in _CONNECTOR:
        words.pop()
        indices.pop()
    if not words:
        return None
    # A leading label is the step being asked for ("the SIREN of X"), not the name.
    trimmed = False
    while words and (_label_word(words[0]) or (trimmed and words[0].casefold() in _CONNECTOR)):
        trimmed = True
        words.pop(0)
        indices.pop(0)
    # A multi-word label can lead a run too ("legal entity identifier of X").
    while words:
        joined = " ".join(words)
        cut = 0
        for pattern in (*_LABEL_PATTERNS, _ASK_WORDS):
            found = pattern.match(joined)
            if found:
                cut = max(cut, len(found.group(0).split()))
        if not cut or cut >= len(words):
            break
        del words[:cut]
        del indices[:cut]
        while words and words[0].casefold() in _CONNECTOR:
            words.pop(0)
            indices.pop(0)
    if not words:
        return None
    # "registered in Norway for Yara International ASA": a place joined to the name by "for"
    # and cued by a locative preposition is the register searched, not part of the name.
    if "for" in words[1:-1] and indices[0] and tokens[indices[0] - 1][0].casefold() in {
        "in", "at", "from", "within", "across"
    }:
        cut = words.index("for", 1)
        place = " ".join(words[:cut])
        if _country_code(place) or _state_code(place):
            del words[: cut + 1]
            del indices[: cut + 1]
    # An imperative that opens the sentence ("Take Acme Society Inc, ...") is not part of a
    # multi-word name; a lone capitalized word is left for the other rules to judge.
    if len(words) > 1 and words[0].casefold() in _IMPERATIVE:
        words.pop(0)
        indices.pop(0)
    # A possessive place or person in front of a run is a qualifier, not the name.
    if _possessive(words[0]) and sum(word[0].isupper() for word in words) > 2:
        words.pop(0)
        indices.pop(0)
    if not words:
        return None
    last = words[-1]
    if _possessive(last):
        base = re.sub(r"['’]s$", "", last)
        if len(words) > 1:
            # A multi-word name rarely ends in a possessive of its own ("Hermès
            # International's registered office"). Registers and the name comparison
            # both ignore the possessive, so a name that really ends in 's still matches.
            words[-1] = base
        elif following := _neighbour(tokens, indices[-1], 1):
            field = following[0].strip(".,;:?!\"“”")
            if field.casefold() in {"entry", "record"} or _LABEL.fullmatch(field):
                words[-1] = base
    name = " ".join(words).strip(" \t,;:?!\"“”")
    while name.endswith(".") and name.split()[-1].count(".") < 2:
        name = name[:-1].rstrip(" \t,;:?!")
    if len(name) < 2:
        return None
    if any(_LABEL.fullmatch(word.strip(".,;:?!\"“”")) for word in name.split()):
        return None
    if _SOURCE.fullmatch(name) or _ASK_WORDS.search(name):
        return None
    for pattern in _LABEL_PATTERNS:
        if pattern.search(name):
            return None
    named = [word for word in name.split() if word[0].isupper()]
    if named and all(_geographic(word) for word in named):
        return None
    if re.fullmatch(_ENTITY_NOUN, name, re.I):
        return None
    return _trim_place(name, text), indices[0], indices[-1]


def _score(tokens: list[tuple[str, int]], start: int, end: int, name: str) -> float:
    words = name.split()
    value = 2.0 * (len(words) - 1)
    suffix = _form_key(words[-1])
    if suffix is not None or words[-1].strip(".").casefold() in _ENTITY_SUFFIX:
        value += 6.0
    if any(word.casefold() in _CONNECTOR for word in words):
        value += 1.5
    if len(words) > 1 and _geographic(words[-1]):
        value -= 4.0
    if _possessive(words[0]):
        value -= 3.0
    if _possessive(tokens[end][0]):
        # "The LEGO Group's Danish parent company is LEGO A/S": a name that is only the
        # possessor of a qualifier does not outrank the name the question goes on to give.
        value -= 6.0
    elif any(_possessive(word) for word in words[1:]):
        value -= 2.0
    before = _neighbour(tokens, start, -1)
    if before:
        head = before[0].casefold().strip(".,;:?!\"“”")
        if head in _FRAME:
            value += 2.0
        elif head == "the":
            value += 1.0
        elif re.fullmatch(r"[a-z][a-z'’\-]*", head):
            value += 1.0
        if head in {"in", "near", "around"} and len(words) == 1 and suffix is None:
            # "Legrand France in Limoges": a lone word after a locative is a place.
            value -= 3.0
    after = _neighbour(tokens, end, 1)
    if after:
        tail = after[0].casefold().strip(".,;:?!\"“”")
        if tail in _VERB_AFTER:
            value += 1.5
        elif after[0] == ",":
            value += 1.0
    return value


def _extract_name(text: str) -> str | None:
    """Read the one registrant a question names, independent of its word order.

    Quoted names are exact. Otherwise every run of capitalized words is a candidate;
    a run carrying a legal or entity suffix, a connector and a naming frame outranks a
    lone capitalized word or a role description.
    """
    quoted = _QUOTED.search(text) or _QUOTED_SINGLE.search(text)
    if quoted:
        name = quoted.group(1).strip()
        if len(name) >= 2:
            return name
    tokens = _tokens(text)
    found: list[tuple[float, int, str]] = []
    for run in _runs(tokens):
        candidate = _candidate_name(text, tokens, run)
        if candidate:
            name, start, end = candidate
            found.append((_score(tokens, start, end, name), start, name))
    if not found:
        return None
    # Prefer the best-supported name; ties go to the longer, earlier run.
    found.sort(key=lambda item: (item[0], len(item[2]), -item[1]), reverse=True)
    return found[0][2]

def _source(text: str) -> str | None:
    for pattern, key in (
        (r"\bGLEIF\b", "gleif"),
        (r"\bROR\b|Research\s+Organization\s+Registry", "ror"),
        (r"\bProPublica\b|Nonprofit\s+Explorer", "us-nonprofit"),
        (r"\bBrreg\b|Brønnøysund|Enhetsregisteret", "norway"),
        (r"\bPRH\b|\bYTJ\b", "finland"),
        (r"recherche-entreprises|annuaire-entreprises", "france"),
        (r"\bBrasilAPI\b|Receita\s+Federal", "brazil"),
        (r"Charity\s+Commission|findthatcharity", "uk-charity"),
        (r"\bVIES\b", "vat"),
    ):
        if re.search(pattern, text, re.I):
            return key
    return None


def _generic_research_query(text: str) -> str | None:
    for pattern, query in (
        (r"research\s+(?:institutes?|organi[sz]ations?|centres?|centers?)", "research institute"),
        (r"\buniversit(?:y|ies)\b", "university"),
        (r"\bcolleges?\b", "college"),
        (r"\bpolytechnics?\b", "polytechnic"),
        (r"\bacadem(?:y|ies)\b", "academy"),
        (r"\binstitutes?\b", "institute"),
    ):
        if re.search(pattern, text, re.I):
            return query
    return None


# --------------------------------------------------------------------------- identifiers


def _get(provider: str, capability: str, scope: str, **options: JsonValue) -> Route:
    return Route(calls=[call(provider, capability, **options)], scope=scope)


def cnpj_route(text: str) -> Route | None:
    """A CNPJ typed in the question names one Brazilian registration, whatever else is asked.

    Its digits can also read as a postcode, so a caller that sees a CNPJ should route here
    before any place lookup.
    """
    for pattern in (_CNPJ_VALUE, _CNPJ_FORMATTED, _CNPJ_CONTEXT):
        if found := pattern.search(text):
            return _get(
                "brasilapi", "companies.get", "Brazilian company registration by CNPJ",
                cnpj=_digits(found[found.lastindex or 0]),
            )
    return None


def _identifier_route(text: str) -> Route | None:
    ror_url = _ROR_URL_VALUE.search(text)
    ror_labelled = _ROR_LABEL_VALUE.search(text)
    ror_found = ror_url or ror_labelled
    if ror_found:
        return _get(
            "ror", "organizations.get", "ROR research organization record",
            ror_id=ror_found.group(1).lower(),
        )
    if _ROR_LABEL.search(text) or _RESEARCH_TERM.search(text):
        bare = _ROR_BARE.search(text)
        if bare:
            return _get(
                "ror", "organizations.get", "ROR research organization record",
                ror_id=bare.group(1).lower(),
            )
    lei = _LEI_VALUE.search(text)
    if lei:
        return _get(
            "gleif", "lei-records.get", "GLEIF legal entity record by LEI",
            lei=lei.group(1).upper(),
        )
    for found in _LEI_BARE.finditer(text):
        if _valid_lei(found.group(1)):
            return _get(
                "gleif", "lei-records.get", "GLEIF legal entity record by LEI",
                lei=found.group(1).upper(),
            )
    siret = _SIRET_LABEL.search(text)
    if siret:
        return _get(
            "fr-recherche-entreprises", "companies.get",
            "French company registration by SIREN", siren=_digits(siret.group(1))[:9],
        )
    for pattern in (_SIREN_LABEL, _SIREN_FRENCH, _SIREN_IN_FRANCE):
        siren_match = pattern.search(text)
        if siren_match:
            return _get(
                "fr-recherche-entreprises", "companies.get",
                "French company registration by SIREN", siren=_digits(siren_match.group(1)),
            )
    norway = _NORWAY_LABEL.search(text) or _NORWAY_CONTEXT.search(text)
    if norway:
        value = _digits(norway.group(1) if norway.re.groups == 1 else
                        next(group for group in norway.groups() if group))
        return _get(
            "brreg-enhetsregisteret", "companies.get",
            "Norwegian company registration by organisation number",
            organisation_number=value,
        )
    if cnpj := cnpj_route(text):
        return cnpj
    if regional := registration.regional_charity(text):
        return regional
    if uk_charity := _UK_CHARITY_ID.search(text):
        return registration.by_number(text, "ew", uk_charity.group(1))
    for found in _UK_CHARITY_NUMBER.finditer(text):
        value = next(group for group in found.groups() if group)
        return registration.by_number(text, "ew", value)
    vat = _VAT_LABEL.search(text)
    if not vat and _VAT_REQUEST.search(text):
        vat = _VAT_TOKEN.search(text)
    if vat:
        country = vat.group(1).upper()
        country = "EL" if country == "GR" else country
        if country not in _EU_VAT:
            return Route(
                unsupported="This source validates EU VAT numbers only; the given country is "
                "outside the VIES member states."
            )
        return _get(
            "eu-vies", "companies.vat_check", "EU VAT registration validation",
            country_code=country, vat_number=re.sub(r"[ .-]", "", vat.group(2)).upper(),
        )
    ein = _EIN_DASHED.search(text)
    if ein:
        return _get(
            "propublica-nonprofits", "organizations.get",
            "US nonprofit registration by EIN", ein=ein.group(1) + ein.group(2),
        )
    ein = _EIN_LABEL.search(text)
    if ein:
        return _get(
            "propublica-nonprofits", "organizations.get",
            "US nonprofit registration by EIN", ein=_digits(ein.group(1)),
        )
    ein = _EIN_US_CONTEXT.search(text)
    if ein:
        return _get(
            "propublica-nonprofits", "organizations.get",
            "US nonprofit registration by EIN", ein=next(g for g in ein.groups() if g),
        )
    finland = _FINLAND_LABEL.search(text) or _FINLAND_CONTEXT.search(text)
    if finland:
        return _finland_identifier(next(g for g in finland.groups() if g))
    return None


def _finland_identifier(value: str) -> Route:
    return _get(
        "gleif", "lei-records.search", "GLEIF legal entity search by Finnish business ID",
        query=value, field="fulltext",
    )


# --------------------------------------------------------------------------- named route


_LOCAL = {
    "FR": ("fr-recherche-entreprises", "query", "French company register"),
    "NO": ("brreg-enhetsregisteret", "name", "Norwegian company register"),
    "FI": ("finland-prh", "name", "Finnish company register"),
}
_SOURCE_REGION = {"france": "FR", "norway": "NO", "finland": "FI"}
_SOURCE_CLARIFY = {
    "gleif": "Provide the legal entity name or its 20-character LEI.",
    "ror": "Provide the research organization name or its ROR ID.",
    "us-nonprofit": "Provide the US nonprofit name and state, or its 9-digit EIN.",
    "france": "Provide the French company name or its 9-digit SIREN.",
    "norway": "Provide the Norwegian company name or its 9-digit organisation number.",
    "finland": "Provide the Finnish company name or its business ID (1234567-8).",
    "brazil": "Provide the 14-digit CNPJ (digits only).",
    "uk-charity": "Provide the England and Wales registered charity number (5-7 digits).",
    "vat": "Provide the EU member state and VAT number, for example IE6388047V.",
}
_LABEL_CLARIFY = (
    (_LEI_REQUEST, "Provide the legal entity name or its 20-character LEI."),
    (_SIREN_REQUEST, "Provide the French company name or its 9-digit SIREN."),
    (_NORWAY_REQUEST, "Provide the Norwegian company name or its 9-digit organisation number."),
    (_FINLAND_REQUEST, "Provide the Finnish company name or its business ID (1234567-8)."),
    (_EIN_REQUEST, "Provide the US nonprofit name and state, or its 9-digit EIN."),
    (_ROR_REQUEST, "Provide the research organization name or its ROR ID."),
)


def _local(region: str, name: str, limit: int | None, unique: bool) -> Route:
    provider, option, scope = _LOCAL[region]
    return _local_search(
        provider, "companies.search", scope, name, limit, unique, option=option
    )


def _uk_charity_clarify(text: str) -> Route:
    return Route(clarify="Provide the England and Wales registered charity number (5-7 digits).")


def _named_route(text: str) -> Route | None:
    name = _extract_name(text)
    state = _us_state(text)
    region = _country(text) or _implied_country(text) or ("US" if state else None)
    limit = _limit(text)
    unique = _exact_name(text)
    source = _source(text)
    research = bool(_RESEARCH_TERM.search(text))
    company = bool(_COMPANY_TERM.search(text) or _COMPANY_SUFFIX.search(text))
    specific_nonprofit = bool(_NONPROFIT_SPECIFIC.search(text))
    ambiguous_nonprofit = bool(_NONPROFIT_AMBIGUOUS.search(text))
    us_marker = bool(_US_MARKER.search(text)) or state is not None
    uk_charity = bool(_UK_CHARITY.search(text))
    registry_search = bool(
        _REGISTRY_FOR.search(text) or _SOURCE_FOR.search(text) or _SOURCE_AFTER.search(text)
    )
    country_action = bool(_ACTION_COUNTRY.search(text))

    if _VAT_REQUEST.search(text):
        return (
            Route(
                unsupported="This source validates EU VAT numbers only; the given country is "
                "outside the VIES member states."
            )
            if _NON_EU_VAT.search(text)
            else Route(
                clarify="Provide the EU member state and VAT number, for example IE6388047V."
            )
        )
    if _CNPJ_LABEL.search(text):
        return Route(clarify="Provide the 14-digit CNPJ (digits only).")
    if uk_charity or re.search(r"\bcharity\s+(?:number|no\.?|registration)\b", text, re.I):
        return _uk_charity_clarify(text)
    if _UK_COMPANY_NUMBER.search(text):
        return Route(
            unsupported="UK Companies House records are not available from this route; use the "
            "20-character LEI or the legal name."
        )

    if name:
        if _SIREN_REQUEST.search(text):
            return _local("FR", name, limit, unique)
        if _NORWAY_REQUEST.search(text):
            return _local("NO", name, limit, unique)
        if _FINLAND_REQUEST.search(text):
            return _local("FI", name, limit, unique)
        if _LEI_REQUEST.search(text):
            return _gleif_search(name, limit, unique, region, _places(text, name))
        if _ROR_REQUEST.search(text) and not research:
            return _ror_search(name, region, limit, unique)
        if _EIN_REQUEST.search(text):
            return _propublica_search(name, state, limit, unique)

    if not name and _INDIRECT_SUBJECT.search(text):
        # "The nonprofit that operates X" describes a role, not a registrant. A name
        # match alone would pick a different organization with the same words.
        return Route(
            clarify="A description of what an organization does does not identify one "
            "registrant. Name the organization itself, or give its registry identifier."
        )

    if research and specific_nonprofit and source != "ror":
        # "Khan Academy" and "Mozilla Foundation" can carry a research word in the name;
        # an IRS or NTEE field asks for the tax-exempt record, not the ROR entry.
        research = False
    if research:
        if name:
            return _ror_search(name, region, limit, unique)
        query = _generic_research_query(text)
        generic_ok = bool(region) or bool(
            re.search(
                r"\b(?:universities|colleges|institutes|polytechnics|academies|"
                r"research\s+(?:institutes|organizations|organisations))\b",
                text,
                re.I,
            )
        ) or bool(
            re.search(r"\b(?:list|show|which|what|all|some|several|many|search)\b", text, re.I)
        )
        if query and generic_ok:
            return _ror_search(query, region, limit, False, specific=False)
        return Route(
            clarify="Provide the research organization name, ROR ID, or a country to search."
        )

    if uk_charity:
        return _uk_charity_clarify(text)

    if specific_nonprofit or ambiguous_nonprofit:
        if region and region != "US":
            if region == "GB":
                return _uk_charity_clarify(text)
            return Route(
                unsupported="The nonprofit source covers US IRS records only; no register for "
                "this jurisdiction is available."
            )
        if specific_nonprofit or us_marker:
            if not name:
                return Route(
                    clarify="Provide the US nonprofit name and state, or its 9-digit EIN."
                )
            return _propublica_search(name, state, limit, unique)
        return Route(
            clarify="Specify whether this is a US nonprofit (give a state or EIN) or a UK "
            "registered charity (give its charity number)."
        )

    if not name:
        for label, message in _LABEL_CLARIFY:
            if label.search(text):
                return Route(clarify=message)
        if source in _SOURCE_CLARIFY:
            return Route(clarify=_SOURCE_CLARIFY[source])
        if (
            re.search(_ACTION, text, re.I)
            or _LEGAL_TASK.search(text)
            or registry_search
            or country_action
        ):
            return Route(
                clarify="Provide the company name and any jurisdiction, or a registration "
                "identifier."
            )
        return None

    if source == "gleif":
        return _gleif_search(name, limit, unique, region, _places(text, name))
    if source == "ror":
        return _ror_search(name, region, limit, unique)
    if source == "us-nonprofit":
        return _propublica_search(name, state, limit, unique)
    if source in _SOURCE_REGION:
        return _local(_SOURCE_REGION[source], name, limit, unique)
    if source == "brazil":
        return Route(clarify="Provide the 14-digit CNPJ (digits only).")
    if region in _LOCAL:
        return _local(region, name, limit, unique)
    if not region and re.search(
        r"\bregistration\b|^(?:is|was)\b.*\bregistered\b(?!\s+(?:office|address|name))",
        text, re.I,
    ):
        return Route(
            clarify="Which jurisdiction or registry should I check? A legal name alone "
            "does not identify a domestic registration."
        )
    if company or _LEGAL_TASK.search(text) or registry_search or country_action:
        return _gleif_search(name, limit, unique, region, _places(text, name))
    return None


def _ror_search(
    name: str,
    region: str | None,
    limit: int | None,
    unique: bool,
    *,
    specific: bool = True,
) -> Route:
    options = {"query": name}
    if region:
        options["country_code"] = region
    kind = OrganizationRoute if specific else Route
    return kind(
        calls=[call("ror", "organizations.search", **options)],
        scope=(
            "ROR research organizations in " + region
            if region
            else "ROR research organizations"
        ),
        subject=name if specific else None,
        unique=unique,
        limit=limit,
    )


def _propublica_search(
    name: str, state: str | None, limit: int | None, unique: bool
) -> Route:
    options = {"query": name}
    if state:
        options["state"] = state
    return OrganizationRoute(
        calls=[call("propublica-nonprofits", "organizations.search", **options)],
        scope="US tax-exempt organizations",
        subject=name,
        unique=unique,
        limit=limit,
    )


_LOCATIVE = re.compile(r"\b(?i:in|at|near|from)\s+((?:[A-ZÀ-Ý][\w’'.-]*)(?:\s+[A-ZÀ-Ý][\w’'.-]*)*)")


def _places(text: str, name: str) -> list[str]:
    """Places the question introduces with "in" or "at", other than words of the name."""
    named = set(_flat(name).split())
    found: list[str] = []
    for match in _LOCATIVE.finditer(text):
        place = _flat(match.group(1))
        if place and not set(place.split()) <= named and place not in found:
            found.append(place)
    return found


def _gleif_search(
    name: str,
    limit: int | None,
    unique: bool,
    region: str | None = None,
    places: list[str] | None = None,
) -> Route:
    alternatives = []
    expanded = _expanded_form(name)
    if expanded:
        alternatives.append(
            call("gleif", "lei-records.search", query=expanded, field="entity.legalName")
        )
    alternatives.append(
        call("gleif", "lei-records.search", query=name, field="fulltext")
    )
    return OrganizationRoute(
        calls=[
            call(
                "gleif",
                "lei-records.search",
                query=name,
                field="entity.legalName",
            )
        ],
        alternatives=alternatives,
        scope="GLEIF legal entity records",
        subject=name,
        unique=unique,
        kind="company" if unique else "lookup",
        limit=limit,
        region=region,
        places=places or [],
    )


def _local_search(
    provider: str,
    capability: str,
    scope: str,
    name: str,
    limit: int | None,
    unique: bool,
    *,
    option: str = "query",
) -> Route:
    core = _core_name(name)
    return OrganizationRoute(
        calls=[call(provider, capability, **{option: name})],
        alternatives=[
            *([call(provider, capability, **{option: core})] if core else []),
            call(
                "gleif",
                "lei-records.search",
                query=name,
                field="entity.legalName",
            )
        ],
        scope=scope,
        subject=name,
        unique=unique,
        kind="company" if unique else "lookup",
        limit=limit,
    )


# --------------------------------------------------------------------------- selection


# Legal forms a register appends to the name the caller already gave.
_LEGAL_FORM = frozenset(_FORM_CLASS)


def _stems(name: str) -> tuple[list[str], str | None]:
    """Split a flattened name into its words and its trailing legal-form class."""
    words = name.split()
    forms: list[str] = []
    while words:
        for size in (4, 3, 2, 1):
            if size > len(words):
                continue
            key = _FORM_CLASS.get(" ".join(words[-size:]))
            if key is not None:
                forms.insert(0, key)
                del words[-size:]
                break
        else:
            break
    if words and (lead := _LEADING_FORM.get(words[0])) and len(words) > 1:
        forms.insert(0, lead)
        del words[0]
    return words, "".join(forms) or None


def _core_name(name: str) -> str | None:
    """The name without a legal form written before or after it, if it has one."""
    words = name.split()
    while len(words) > 1 and (
        _LEADING_FORM.get(_flat(words[0])) or _form_key(words[-1]) is not None
    ):
        if _LEADING_FORM.get(_flat(words[0])):
            words.pop(0)
        else:
            words.pop()
    core = " ".join(words)
    return core if core != name else None


_PARENTHETICAL = re.compile(r"\([^)]*\)|\[[^\]]*\]")


def _names(pick: Pick) -> set[str]:
    record = pick.record
    values = [record.title, record.facts.get("name"), record.facts.get("legal_name")]
    aliases = record.facts.get("alternative_legal_names")
    if isinstance(aliases, list):
        values.extend(value for value in aliases if isinstance(value, str))
    names: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            continue
        names.add(_flat(value))
        # Registers often append a short name in brackets: "NAME (SHORTNAME)".
        base = _PARENTHETICAL.sub(" ", value)
        if base != value:
            names.add(_flat(base))
    return names


def _carries(pick: Pick, target: str) -> bool:
    target_stem, target_form = _stems(target)
    for name in _names(pick):
        if name == target:
            return True
        if name.startswith(target + " "):
            tail = name[len(target) + 1 :].split()
            if tail and all(word.strip(".") in _LEGAL_FORM for word in tail):
                return True
            # A jurisdiction removed for the search may appear in the registered name.
            if len(tail) > 1 and tail[0] in {"of", "in", "at", "from"} and _geographic(
                " ".join(tail[1:])
            ):
                return True
        # The register may spell out a legal form the caller abbreviated.
        stem, form = _stems(name)
        if stem and stem == target_stem and form and form == target_form:
            return True
    return False


# A register's search row is a summary. Once one record is selected, the register's own
# get-by-identifier call is the record that carries every field it publishes.
_DETAIL: dict[str, tuple[str, str, str]] = {
    "gleif": ("lei-records.get", "lei", "lei"),
    "fr-recherche-entreprises": ("companies.get", "siren", "siren"),
    "brreg-enhetsregisteret": ("companies.get", "organisation_number", "organisation_number"),
    "propublica-nonprofits": ("organizations.get", "ein", "ein"),
    "ror": ("organizations.get", "ror_id", "ror"),
}
_DIGIT_IDENTIFIERS = frozenset({"siren", "organisation_number", "ein"})


def _identifier(option: str, value: str) -> str:
    if option in _DIGIT_IDENTIFIERS:
        return re.sub(r"\D", "", value)
    return value.lower() if option == "ror_id" else value.upper()


async def _detail(run: Run, route: OrganizationRoute, pick: Pick, target: str) -> Pick | None:
    """Read the register's full record for one selected identifier, if it publishes one."""
    spec = _DETAIL.get(route.calls[0].provider)
    if spec is None or not target:
        return None
    capability, option, key = spec
    value = pick.record.identifiers.get(key)
    if not value:
        return None
    found = await run.read(
        call(route.calls[0].provider, capability, **{option: _identifier(option, value)}),
        1,
    )
    if not found:
        run.note("Detail unavailable. Only the search result is cited.", incomplete=True)
        return None
    observed = found[0].record.identifiers.get(key, "")
    if _identifier(option, observed) == _identifier(option, value) and _carries(found[0], target):
        return found[0]
    run.note("The register detail disagrees with the selected name or number.", incomplete=True)
    return None


# A national register answers a name with every entity that bears it. The LEI directory
# publishes the number a legal entity is registered under, so one exactly named LEI
# record can say which of several same-named register records is the one it describes.
_BRIDGE: dict[str, tuple[str, str]] = {
    "fr-recherche-entreprises": ("FR", "siren"),
    "brreg-enhetsregisteret": ("NO", "organisation_number"),
}


async def _corroborate(
    run: Run, route: OrganizationRoute, candidates: list[Pick], target: str
) -> tuple[Pick, Pick] | None:
    """Pick the one register record that the LEI directory names by registration number.

    Returns the register record and the LEI record only when exactly one LEI record in the
    register's jurisdiction carries the requested name, and exactly one candidate carries
    the number that LEI record publishes. Anything else stays a candidate list.
    """
    bridge = _BRIDGE.get(route.calls[0].provider)
    if bridge is None or not target or not route.subject:
        return None
    country, key = bridge
    found = await run.read(
        call("gleif", "lei-records.search", query=route.subject, field="entity.legalName"), 10
    )
    named = [
        pick
        for pick in found
        if pick.record.facts.get("jurisdiction") == country and _carries(pick, target)
    ]
    if len(named) != 1 or not (number := named[0].record.identifiers.get(key)):
        return None
    matching = [
        pick
        for pick in candidates
        if _carries(pick, target)
        and _identifier(key, pick.record.identifiers.get(key, "")) == number
    ]
    return (matching[0], named[0]) if len(matching) == 1 else None


def _registered_in(pick: Pick, place: str) -> bool:
    """Whether the record's own registered (legal) address names the place."""
    address = pick.record.facts.get("location") or pick.record.facts.get("address")
    return isinstance(address, str) and f" {place} " in f" {_flat(address)} "


def _local_script(title: str) -> bool:
    """A title written wholly outside the Latin script cannot be compared with a Latin name."""
    letters = [ch for ch in title if ch.isalpha()]
    return bool(letters) and not any("LATIN" in unicodedata.name(ch, "") for ch in letters)


def _mentioned(pick: Pick, target: str) -> bool:
    padded = " " + target + " "
    return any(padded in " " + name + " " for name in _names(pick))


def _rank(pick: Pick, target: str) -> tuple[int, int]:
    """Order same-name records: exact title, exact field, carried name, then mention."""
    if _flat(pick.record.title) == target:
        tier = 0
    elif target in _names(pick):
        tier = 1
    elif _carries(pick, target):
        tier = 2
    else:
        tier = 3
    facts = pick.record.facts
    filled = sum(
        1
        for key in (
            "registration_number",
            "address",
            "location",
            "industry",
            "registration_date",
            "legal_form",
            "status",
            "jurisdiction",
        )
        if facts.get(key)
    )
    return tier, -(filled + len(pick.record.identifiers))


async def collect(run: Run, route: Route) -> list[Row]:
    """Read the route's calls, then keep only records that carry the requested name."""
    if not isinstance(route, OrganizationRoute):
        raise TypeError("collect() needs an OrganizationRoute")
    size = min(route.limit or run.request.limit or 10, run.request.limit or 200)
    if len(route.calls) == 1:
        groups = [await run.read(route.calls[0], size)]
    else:
        groups = await run.read_many(route.calls, size)
    if not any(groups) and route.alternatives:
        for substitute in route.alternatives:
            alternate = await run.read(substitute, size)
            if alternate:
                run.note(
                    "The primary lookup had no usable records. "
                    f"Results came from {substitute.provider}."
                )
                groups = [alternate]
                break
    if any(groups) and not all(groups):
        run.note("Some requested sources returned no records.", incomplete=True)
    records: list[Pick] = []
    seen: set[str] = set()
    target = _flat(route.subject or "")
    if target and any(groups) and not any(_carries(pick, target) for g in groups for pick in g):
        # The register's name filter is fuzzy: a name that is only mentioned, or a
        # legal form spelled out differently, needs its other index before giving up.
        for substitute in route.alternatives:
            if substitute.provider != route.calls[0].provider:
                continue
            alternate = await run.read(substitute, size)
            if alternate and any(_carries(pick, target) for pick in alternate):
                run.note(
                    "The register's name search returned no record carrying the requested "
                    f"name; results came from its {substitute.capability} index."
                )
                groups = [alternate]
                break
    for group in groups:
        for pick in group:
            if pick.record.id not in seen:
                seen.add(pick.record.id)
                records.append(pick)
    exact = [pick for pick in records if target and _carries(pick, target)]
    selected = exact or [pick for pick in records if target and _mentioned(pick, target)]
    local: list[Pick] = []
    if not selected and target and route.region:
        # A register can hold the entity under its legal name in another script, which its
        # full-text index still finds by the Latin name. One such record in the
        # jurisdiction the question names is a candidate, never a confirmed name match.
        local = [
            pick
            for pick in records
            if _local_script(pick.record.title)
            and pick.record.facts.get("jurisdiction") == route.region
        ]
        if len(local) == 1:
            selected = local
            run.note(
                "The register lists this entity under a legal name in another script, so the "
                "requested name could not be compared with it. It is the only record its "
                f"search returned for {route.region}.",
                incomplete=True,
            )
    if len(selected) > 1:
        # The register's own record for the named entity leads; a fuller record breaks ties.
        selected.sort(key=lambda pick: _rank(pick, target))
    if route.banking and len(selected) > 1:
        # INSEE NAF 64.1 covers monetary intermediation. Compare like-named entities only.
        banks = [p for p in selected if p.record.identifiers.get("naf") in ("64.11Z","64.19Z")]
        if banks:
            selected = banks
            run.note("Narrowed same-name records to French monetary intermediation (NAF 64.1). "
                     "The activity classification alone cannot establish authorization.")
    bridged: Pick | None = None
    if len(selected) > 1:
        if (match := await _corroborate(run, route, selected, target)) is not None:
            selected, bridged = [match[0]], match[1]
            exact = selected
    if len(selected) > 1 and route.places:
        # The question says where the registered address is. Branch and other-address
        # records of the same name rarely share it with the entity itself.
        for place in route.places:
            there = [pick for pick in selected if _registered_in(pick, place)]
            if len(there) == 1 and _carries(there[0], target):
                run.note(
                    f"{len(selected)} records carry this name. Only one has its registered "
                    f"address in {place.title()}, the place the question names; the others "
                    "are set aside."
                )
                selected, exact = there, there
                break
    if len(selected) == 1 and local != selected:
        detailed = await _detail(run, route, selected[0], target)
        if detailed is not None:
            selected = [detailed]
    if not selected:
        run.note(
            "No returned record carries the requested name. The register may list this "
            "entity under a different name or legal form.",
            incomplete=True,
        )
        return []
    if len(selected) > 1 or not exact:
        run.note(
            "A matching name does not by itself identify one legal entity; confirm the "
            "record against a registration identifier or jurisdiction.",
            incomplete=True,
        )
    rows = [pick.row() for pick in selected[:size]]
    if bridged is not None:
        run.note(
            "Several register records share this name. The LEI directory lists exactly one "
            "entity of the name in this jurisdiction, and it gives this record's registration "
            "number. Other same-name registrations without an LEI cannot be ruled out."
        )
        row = rows[0]
        _, number = _BRIDGE[route.calls[0].provider]
        row.fields[number] = selected[0].fact("identifiers." + number)
        row.fields["lei"] = bridged.fact("identifiers.lei")
        row.fields["lei_name"] = bridged.fact("title")
        row.links["registration"] = Link(
            status="match",
            reason="The LEI record and the register record carry the same registration number.",
            fields=["title", number, "lei", "lei_name"],
        )
        # The LEI record repeats the name and this one number. Other codes in ``identifiers``,
        # such as an industry or an establishment, have the register as their only source.
        row.fields["title"].confidence = row.fields[number].confidence = "corroborated"
    if len(rows) > 1 or not exact:
        for row in rows:
            for fact in row.fields.values():
                fact.confidence = "candidate"
    return rows


# --------------------------------------------------------------------------- entry point


# These two registers publish the organization's own web address, so "website" there is a
# requested field of the record rather than a request for a different kind of lookup.
_WEBSITE_REGISTERS = frozenset({"ror", "uk-charity"})


def _other_domain(text: str) -> bool:
    found = [match.group(0).casefold() for match in _OTHER_DOMAIN.finditer(text)]
    if found and set(found) == {"website"} and _source(text) in _WEBSITE_REGISTERS:
        return False
    return bool(found)


def explicit_register(text: str) -> bool:
    """A registry named by the caller outranks an industry word in a company name."""
    return bool(
        _BRREG_TITLE.search(text)
        or _NORWAY_REQUEST.search(text)
        or re.search(r"\b(?:business|company|enterprise) regist(?:er|ry)\b", text, re.I)
    )


def interpret(question: str) -> Route | None:
    text = _BRREG_TITLE.sub("Brreg", _EXCLUDED.sub("", question.strip()))
    if not text:
        return None
    if _URL.search(text) and not _ROR_URL.search(text):
        return None
    if _other_domain(text) or _BANK_BRANCH.search(text):
        return None
    route = _identifier_route(text)
    if route is not None:
        return route
    if re.search(r"(?<!\d)\d{9}(?!\d)", text) and not (
        _SIREN_REQUEST.search(text)
        or _EIN_REQUEST.search(text)
        or _NORWAY_REQUEST.search(text)
        or _VAT_REQUEST.search(text)
    ):
        return None
    entity_context = bool(
        _COMPANY_TERM.search(text)
        or _COMPANY_SUFFIX.search(text)
        or _NONPROFIT_SPECIFIC.search(text)
        or _NONPROFIT_AMBIGUOUS.search(text)
        or _RESEARCH_TERM.search(text)
        or _SOURCE.search(text)
        or _LEGAL_TASK.search(text)
        or _PERSON_OF_ENTITY.search(text)
    )
    if entity_context and _PERSONAL.search(text):
        return Route(
            unsupported="Officer, employee and other personal details are not part of the "
            "public registration records this route serves."
        )
    if entity_context and _OWNERSHIP.search(text) and not _OWNERSHIP_DEFINITION.search(text):
        return Route(
            unsupported="Ownership, branch and subsidiary relationships are not established by "
            "these legal entity registration records."
        )
    selected = _named_route(text)
    if (
        isinstance(selected, OrganizationRoute)
        and selected.calls[0].provider == "fr-recherche-entreprises"
        and re.search(r"\b(?:bank|banking|banque)\b", text, re.I)
    ):
        selected.banking = True
    return selected
