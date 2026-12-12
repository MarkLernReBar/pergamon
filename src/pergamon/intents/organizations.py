"""Route English questions about legal entities, charities and research organizations."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from typing import TYPE_CHECKING

from pydantic import JsonValue

from pergamon.intents import Route, call

if TYPE_CHECKING:
    from pergamon.questions import Row
    from pergamon.run import Pick, Run


def _flat(text: str) -> str:
    words = re.findall(r"\w+", unicodedata.normalize("NFKC", text).casefold())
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
    r"\b(" + _COUNTRY_PATTERN + r")\s+(?:company|business|firm|entity|charity|"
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
    r"organisation)\b",
    re.I,
)
_STATE_CODE_CUED = re.compile(
    r"(?:\bin\b|,|state\s+of)\s+([A-Z]{2})\b(?!\s+(?:[A-Z]{2}\b))"
)
_STATE_CODE_BEFORE = re.compile(r"\b([A-Z]{2})\s+(?:non-?profit|charity|foundation)\b")
_STATE_CODE_AFTER = re.compile(r"\bstate\s+([A-Z]{2})\b")
_STATE_NAME_BEFORE = re.compile(r"\b(" + _STATE_PATTERN + r")\s+state\b", re.I)
_US_CODES = set(_US_STATES.values())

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
    r"IRS|ProPublica|Nonprofit\s+Explorer)\b",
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
_SCOTLAND_NI = re.compile(r"\b(?:Scotland|Scottish|Northern\s+Ireland)\b", re.I)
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
_OTHER_DOMAIN = re.compile(
    r"\b(?:FDIC|Federal\s+Deposit\s+Insurance|business\s+licen[cs]es?|licen[cs]es?\s+number|"
    r"permits?|jobs?|hiring|careers?|vacanc(?:y|ies)|salar(?:y|ies)|compensation|"
    r"government\s+contracts?|federal\s+contracts?|contract\s+awards?|procurement|tenders?|"
    r"trademarks?|patents?|copyright|domain\s+names?|stock\s+price|share\s+price|"
    r"market\s+cap|earnings|valuation|funding\s+round|phone\s+(?:number|no\.?)|"
    r"telephone\s+(?:number|no\.?)|email\s+address|website|"
    r"contact\s+(?:details|information|info|person|number|email)|annual\s+report|filings?|"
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
_SCOTTISH_NI_CHARITY = re.compile(r"\b(?:SC\d{6}|NIC\d{6})\b", re.I)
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
_REGISTERED_AS = re.compile(
    r"\b(?:registered|known|listed|traded|operating)\s+as\s+(.+)", re.I
)
_NAMED = re.compile(r"\b(?:named|called|known\s+as)\s+(.+)", re.I)
_TASK_OF = re.compile(
    r"\b(?:legal\s+name|official\s+name|registered\s+name|company\s+name|business\s+name|"
    r"trading\s+name|trade\s+name|legal\s+title|official\s+title|registered\s+title|"
    r"corporate\s+title|company\s+title|registered\s+address|registered\s+office|"
    r"legal\s+address|head(?:quarters| office)|HQ|jurisdiction|registration\s+number|"
    r"registration\s+date|registration\s+status|company\s+number|registered\s+number|"
    r"country\s+of\s+registration|place\s+of\s+registration|domicile|legal\s+form|"
    r"company\s+type|date\s+of\s+incorporation|incorporation\s+date|date\s+of\s+registration|"
    r"place\s+of\s+incorporation|country\s+of\s+incorporation|"
    r"legal\s+status|company\s+status|status|address|"
    r"LEI|SIREN|SIRET|CNPJ|EIN|ROR(?:\s+ID)?|charity\s+number|VAT\s+number|"
    r"org\.?\s*(?:number|no\.?)|organisasjonsnummer|organisasjonsnr|"
    r"organi[sz]ation\s+number|business\s+ID|Y-tunnus|yritystunnus)\b"
    r"\s+(?:of|for|on)\s+(.+)",
    re.I,
)
_TASK_IS = re.compile(
    r"\b(?:legal\s+name|official\s+name|registered\s+name|company\s+name|"
    r"business\s+name|legal\s+title|official\s+title|registered\s+title)\b"
    r"\s+(?:is|was|reads)\s+(.+)",
    re.I,
)
_POSSESSIVE = re.compile(
    r"(.+?)['’]s\s+(?:legal\s+name|official\s+name|registered\s+name|company\s+name|"
    r"business\s+name|legal\s+title|official\s+title|registered\s+title|"
    r"registered\s+address|registered\s+office|legal\s+address|head(?:quarters| office)|"
    r"HQ|jurisdiction|registration\s+number|registration\s+date|registration\s+status|"
    r"company\s+number|registered\s+number|country\s+of\s+registration|"
    r"place\s+of\s+registration|domicile|legal\s+form|legal\s+status|company\s+status|status|"
    r"company\s+type|date\s+of\s+incorporation|incorporation\s+date|date\s+of\s+registration|"
    r"place\s+of\s+incorporation|country\s+of\s+incorporation|"
    r"corporate\s+title|company\s+title|trading\s+name|trade\s+name|"
    r"LEI|SIREN|SIRET|CNPJ|EIN|ROR(?:\s+ID)?|charity\s+number|VAT\s+number|"
    r"org\.?\s*(?:number|no\.?)|organisasjonsnummer|organisasjonsnr|"
    r"organi[sz]ation\s+number|business\s+ID|Y-tunnus|yritystunnus|address)\b",
    re.I,
)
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
_ACTION_ENTITY = re.compile(
    r"\b" + _ACTION + r"\s+(?:me\s+)?(?:the\s+|a\s+|an\s+)?(?:\d+\s+)?"
    r"(?:(?:French|Norwegian|Finnish|Brazilian|German|British|American|Canadian|"
    r"Australian|Italian|Spanish|Dutch|Belgian|Swiss|Swedish|Danish|Irish|Polish|"
    r"Portuguese|Mexican|Japanese|Chinese|Indian|Korean|Israeli|Austrian|Czech|"
    r"Greek|Turkish|Russian|Argentine|Chilean|Colombian|Peruvian|Egyptian|Nigerian|"
    r"Kenyan|Saudi|Emirati)\s+)?(?:registered\s+)?"
    + _ENTITY_NOUN
    + r"\s*(?:named|called)?\s*(.+)",
    re.I,
)
_ACTION_PLAIN = re.compile(
    r"\b" + _ACTION + r"\s+(?:me\s+)?(?:the\s+)?(.+)", re.I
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
_SOURCE_PREFIX = re.compile(
    r"^(?:" + _SOURCE.pattern + r")\s*(?:record|entry|profile|page|api)?\s+(.+)",
    re.I,
)
_NAME_OF_COMPANY = re.compile(
    r"\b(?:company|business|firm|legal\s+entity)\s+name\s+(?:of|for)\s+(.+)|"
    r"\b(?:official|legal|registered|full|company|business)?\s*name\s+of\s+(?:the\s+)?"
    r"(?:company|business|firm|entity)\s+(.+)",
    re.I,
)
_NAME_OF_ANY = re.compile(
    r"\b(?:official|legal|registered|full|company|business)?\s*name\s+of\s+(.+)",
    re.I,
)
_MATCH_NAME = re.compile(
    r"\b(?:matching|match(?:es)?|with\s+the\s+name|under\s+the\s+name|whose\s+name\s+is|"
    r"with\s+the\s+(?:exact|legal|official|registered|full)\s+name|the\s+name\s+is)"
    r"\s+(.+)",
    re.I,
)
_STATE_TRAILING = re.compile(r",\s*(?:the\s+)?(" + _STATE_PATTERN + r")\b", re.I)
_WHERE_IS = re.compile(
    r"\b(?:where|in\s+which\s+country|which\s+country)\s+(?:is|was)\s+(.+?)\s+"
    r"(?:registered|incorporated|headquartered|based|located|domiciled)\b",
    re.I,
)
_WHERE_DOES = re.compile(
    r"\bwhere\s+does\s+(.+?)\s+(?:have|hold|keep)\s+(?:its|their)\s+"
    r"(?:registered\s+office|registered\s+address|legal\s+address|head(?:quarters| office)|HQ)\b",
    re.I,
)
_IS_REGISTERED = re.compile(
    r"\bis\s+(.+?)\s+(?:still\s+)?(?:registered|incorporated|active|in\s+good\s+standing|"
    r"dissolved|struck\s+off)\b",
    re.I,
)
_DOES_EXIST = re.compile(
    r"\bdoes\s+(.+?)\s+(?:still\s+)?(?:exist|operate|have\s+a\s+registration)\b",
    re.I,
)
_WHEN_REGISTERED = re.compile(
    r"\bwhen\s+(?:was|did)\s+(.+?)\s+(?:incorporated|registered)\b", re.I
)
_IS_A = re.compile(
    r"\b(?:is|was)\s+(.+?)\s+(?:a|an)\s+(?:registered\s+)?(?:company|business|corporation|"
    r"university|college|institute|charity|non-?profit)\b",
    re.I,
)
_JURISDICTION = re.compile(
    r"\b(?:which|what)\s+jurisdiction\s+(?:is|does)\s+(.+?)(?:\s+(?:in|under|fall|"
    r"belong|come))?\b",
    re.I,
)

# Label-only requests are used to ask for a missing identifier without inventing a search.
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

_PREFIX_DESCRIPTOR = re.compile(
    r"^(.+?)\s+(?:non-?profit|charity|company|business|firm|corporation)\b",
    re.I,
)
_DESCRIPTOR_NAME = re.compile(
    r"^(?:the\s+)?(?:(?:" + _COUNTRY_PATTERN + r"|" + _STATE_PATTERN + r")\s+)?"
    r"(?:registered\s+)?(?:company|business|firm|corporation|charity|non-?profit|"
    r"foundation|trust)\s+(.+)",
    re.I,
)
_RESEARCH_DESCRIPTOR = re.compile(
    r"^(?:the\s+)?(?:" + _COUNTRY_PATTERN + r"|" + _STATE_PATTERN + r")\s+"
    r"(?:university|college|institute|research\s+(?:organization|institution))\s+(.+)",
    re.I,
)
_PREFIX_TASK = re.compile(
    r"^(.+?)\s+(?:['’]s\s+)?(?:ROR(?:\s+ID)?|LEI|SIREN|SIRET|CNPJ|EIN|charity\s+number|"
    r"VAT\s+number|org\.?\s*(?:number|no\.?)|organisasjonsnummer|organisasjonsnr|"
    r"organi[sz]ation\s+number|business\s+ID|Y-tunnus|yritystunnus|"
    r"legal\s+name|official\s+name|registered\s+name|registered\s+address|"
    r"registered\s+office|legal\s+address|jurisdiction|registration\s+number|"
    r"registration\s+date|registration\s+status|company\s+number|legal\s+form|"
    r"company\s+type|date\s+of\s+incorporation|incorporation\s+date|date\s+of\s+registration|"
    r"place\s+of\s+incorporation|country\s+of\s+incorporation|"
    r"legal\s+status|company\s+status|status|corporate\s+title|company\s+title|"
    r"trading\s+name|trade\s+name|headquarters|head\s+office|address)\s*\??$",
    re.I,
)
_PREFIX_GEO = re.compile(
    r"^(.+?)\s+(?:in|of|based\s+in|located\s+in|registered\s+in)\s+(?:the\s+)?(?:"
    + _COUNTRY_PATTERN
    + r"|"
    + _STATE_PATTERN
    + r")\s*\??$",
    re.I,
)
_PREFIX_STATE_CODE = re.compile(r"^(.+?)\s*,\s*([A-Z]{2})\s*\??$")
_PREFIX_STATE_TRAILING = re.compile(
    r"^(.+?)\s*,\s*(?:the\s+)?(?:" + _STATE_PATTERN + r")\s*\??$", re.I
)
_PREFIX_GEO_PAREN = re.compile(
    r"^(.+?)\s*\(\s*(?:" + _COUNTRY_PATTERN + r"|" + _STATE_PATTERN + r")\s*\)\s*\??$",
    re.I,
)
_GEO_BASED_PREFIX = re.compile(
    r"^(?:the\s+)?(?:" + _COUNTRY_PATTERN + r"|" + _STATE_PATTERN + r")-based\s+(.+)",
    re.I,
)
_ACTION_COUNTRY = re.compile(
    r"\b(?:find|search(?:\s+for)?|look\s*up|identify|verify|resolve|locate)\s+(?!the\b)"
    r"(.+?)\s+(?:in|of)\s+(?:the\s+)?(?:France|Norway|Finland|Brazil)\b",
    re.I,
)
_WHERE_RESEARCH = re.compile(
    r"\bwhere\s+(?:is|was)\s+(?:the\s+)?(.+?(?:universit(?:y|ies)|college|institute|"
    r"polytechnic|academy))\b",
    re.I,
)
_IS_IN_SOURCE = re.compile(
    r"\b(?:is|does)\s+(?:the\s+)?(.+?)\s+(?:in|listed\s+in|part\s+of|registered\s+in|"
    r"appear\s+in)\s+(?:the\s+)?(?:ROR|Research\s+Organization\s+Registry)\b",
    re.I,
)
_WHEN_FOUNDED_RESEARCH = re.compile(
    r"\bwhen\s+(?:was|did)\s+(.+?)\s+(?:founded|established)\b", re.I
)
_RESEARCH_PHRASE = re.compile(
    r"\b((?:[A-Z][\w'’&.-]*\s+){0,6}(?:University|College|Institute|Polytechnic|Academy)"
    r"(?:\s+(?:of|for|at)\s+[A-Z][\w'’&.-]*(?:\s+[A-Z][\w'’&.-]*){0,5}|"
    r"\s+[A-Z][\w'’&.-]*(?:\s+[A-Z][\w'’&.-]*){0,2})?)\b"
)

# A proper-name run: capitalized tokens joined by capitalization or a lowercase link
# word ("University of Oxford", "Bank of America", "Johnson and Johnson"). Punctuation
# ends the run, so a trailing appositive ("..., the German chemicals company") is dropped.
_PROPER = r"[A-Z][\w'’&./\-]*"
_PROPER_LINK = (
    r"(?:of|the|and|for|de|del|della|der|den|van|von|da|di|du|la|le|und|y|e)"
)
_PROPER_RUN = _PROPER + r"(?:(?:\s+(?:" + _PROPER + r"|" + _PROPER_LINK + r")))*"
# Questions name a subject after the field they ask about: "the city of X", "the LEI for X".
_FIELD_NAME = re.compile(
    r"(?:(?P<lead>" + _PROPER_RUN + r")\s+)?\b(?P<word>(?i:of|for))\s+(?:(?i:the)\s+)?"
    r"(?P<name>" + _PROPER_RUN + r")"
)
# A name that still contains registry vocabulary or ends in a function word is a
# fragment of the request, never an organization.
_ASK_WORDS = re.compile(
    r"\b(?:LEI|ROR(?:\s+ID)?|SIREN|SIRET|CNPJ|EIN|VAT|IRS|charity\s+number|"
    r"address|jurisdiction|registration|registered\s+office|head\s*office|"
    r"headquarters|HQ)\b",
    re.I,
)
_STOP_END = re.compile(
    r"\b(?:the|a|an|of|for|and|or|in|at|on|to|by|with|its|their|that|which|who|"
    r"from|as)\s*$",
    re.I,
)
_LEADING_PRONOUN = re.compile(r"^(?:i|i['’]m|we|we['’]re|me|my|our)\b", re.I)
_INDIRECT_SUBJECT = re.compile(
    r"\b(?:the|this|that)\s+(?:" + _ENTITY_NOUN + r")\s+"
    r"(?:that|which|who|whose|behind|making|producing|operating|running|owning)\b",
    re.I,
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
            return _state_code(match.group(1))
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
        (r"\bEIN\b|ProPublica|Nonprofit\s+Explorer|\bIRS\b", "US"),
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


def _clean_name(raw: str) -> str | None:
    name = raw.strip().strip("\"'‘’“”").strip()
    patterns = (
        r"^(?:find|search(?:\s+for)?|look\s*up|identify|verify|resolve|check|confirm|"
        r"get|retrieve|locate|show|list)\s+",
        r"^(?:the|a|an)\s+",
        r"^(?:\d{1,3}|one|two|three|four|five|six|seven|eight|nine|ten)\.?\s+",
        r"^(?:what|which|who|where|when|why|how|tell|please|give|provide|show|find|"
        r"search(?:\s+for)?|look\s*up|identify|verify|resolve|check|confirm|get|retrieve|"
        r"locate)\b.*?\b(?:is|are|was|were|about|for|of)\s+",
        r"^(?:the|a|an)\s+",
        r"^(?:(?:" + _COUNTRY_PATTERN + r"|" + _STATE_PATTERN + r")\s+)?"
        r"(?:registered\s+)?(?:company|business|firm|corporation|legal\s+entity|entity|"
        r"organi[sz]ation|charity|non-?profit|foundation|trust)\s+",
        r"\s+with\s+(?:the\s+)?state\s+[A-Z]{2}\s*$",
        r"\s+(?:in|at|from|based\s+in|located\s+in|registered\s+in|headquartered\s+in|"
        r"incorporated\s+in)\s+(?:the\s+)?(?:"
        + _COUNTRY_PATTERN
        + r"|"
        + _STATE_PATTERN
        + r")\b.*$",
        r",\s*(?:" + _COUNTRY_PATTERN + r"|" + _STATE_PATTERN + r")\s*$",
        r"\s*\(\s*(?:" + _COUNTRY_PATTERN + r"|" + _STATE_PATTERN + r")\s*\)\s*$",
        r"\s+(?:in|on|at)\s+(?:the\s+)?(?:[A-Za-z'’\-]+\s+){0,4}"
        r"(?:registry|register|database|records|api)\b.*$",
        r"\s+(?:non-?profit|charity|company|business|firm)\s*$",
    )
    for pattern in patterns:
        name = re.sub(pattern, "", name, flags=re.I)
    name = re.split(
        r"\s+(?:which|that|who|whose|where|when|and\s+its)\b", name, maxsplit=1, flags=re.I
    )[0]
    name = re.sub(r",\s*(?:a|an|the)\s+.*$", "", name, flags=re.I)
    name = re.sub(r"[\s,;:.?!\-]+$", "", name)
    if (
        not name
        or len(name) < 2
        or _country_code(name)
        or _state_code(name)
        or _SOURCE.fullmatch(name)
        or _ASK_WORDS.search(name)
        or _STOP_END.search(name)
        or _LEADING_PRONOUN.match(name)
    ):
        return None
    if re.match(
        r"^(?:what|which|who|where|when|why|how|tell|please|give|provide|show|find|"
        r"search|look|identify|verify|resolve|check|confirm|get|retrieve|locate|that|this|"
        r"it|they|behind|after|matching|with|under|in|at|from|of|the)\b",
        name,
        re.I,
    ):
        return None
    if re.fullmatch(
        r"(?:find|search|look|identify|verify|resolve|check|confirm|get|retrieve|locate|"
        r"show|list|tell|please|give|provide|explain|describe|about|id|identifier|record|"
        r"profile|api|number|code|lei|siren|siret|cnpj|ein|ror|vat|charity)",
        name,
        re.I,
    ):
        return None
    if re.fullmatch(
        r"(?:companies|businesses|firms|organizations|organisations|entities|"
        r"universities|colleges|institutes|charities|nonprofits|non-profits|"
        r"research\s+(?:organizations|organisations|institutes)|university|college|"
        r"institute|charity|nonprofit|non-profit|foundation|company|business)",
        name,
        re.I,
    ):
        return None
    return name


def _first_name(text: str, patterns: tuple[re.Pattern[str], ...]) -> str | None:
    for pattern in patterns:
        match = pattern.search(text)
        if match:
            captured = next((group for group in match.groups() if group), None)
            if captured:
                name = _clean_name(captured)
                if name:
                    return name
    return None


def _extract_name(text: str) -> str | None:
    quoted = _QUOTED.search(text) or _QUOTED_SINGLE.search(text)
    if quoted:
        name = _clean_name(quoted.group(1))
        if name:
            return name
    name = _first_name(
        text,
        (
            _REGISTERED_AS,
            _TASK_OF,
            _TASK_IS,
            _POSSESSIVE,
            _NAME_OF_COMPANY,
            _NAME_OF_ANY,
            _NAMED,
            _MATCH_NAME,
            _REGISTRY_FOR,
            _SOURCE_FOR,
            _SOURCE_AFTER,
        ),
    )
    if name:
        return name
    entity_hint = bool(
        _COMPANY_TERM.search(text)
        or _COMPANY_SUFFIX.search(text)
        or _NONPROFIT_SPECIFIC.search(text)
        or _NONPROFIT_AMBIGUOUS.search(text)
        or _RESEARCH_TERM.search(text)
        or _SOURCE.search(text)
    )
    prefixes: tuple[re.Pattern[str], ...] = (
        _SOURCE_PREFIX,
        _PREFIX_TASK,
        _WHERE_RESEARCH,
        _IS_IN_SOURCE,
        _WHEN_FOUNDED_RESEARCH,
        _ACTION_COUNTRY,
        _PREFIX_DESCRIPTOR,
        _DESCRIPTOR_NAME,
        _RESEARCH_DESCRIPTOR,
        _GEO_BASED_PREFIX,
    )
    if entity_hint:
        prefixes += (_PREFIX_GEO, _PREFIX_STATE_TRAILING, _PREFIX_GEO_PAREN, _PREFIX_STATE_CODE)
    name = _first_name(text, prefixes)
    if name:
        return name
    name = _field_name(text)
    if name:
        return name
    name = _first_name(
        text,
        (
            _WHERE_IS,
            _WHERE_DOES,
            _IS_REGISTERED,
            _DOES_EXIST,
            _WHEN_REGISTERED,
            _IS_A,
            _JURISDICTION,
        ),
    )
    if name:
        return name
    match = _ACTION_ENTITY.search(text)
    if match:
        name = _clean_name(match.group(1))
        if name:
            return name
    if _RESEARCH_TERM.search(text):
        return _first_name(text, (_ACTION_PLAIN, _RESEARCH_PHRASE))
    return None


def _field_name(text: str) -> str | None:
    """Take the subject named after the field a question asks about.

    A multi-part request stacks field labels ("LEI, jurisdiction, city of X"), which
    makes label-anchored captures swallow the whole list. The subject is instead the
    last capitalized run introduced by "of"/"for", keeping a name that itself
    contains "of" ("University of Oxford").
    """
    for match in reversed(list(_FIELD_NAME.finditer(text))):
        lead, word, tail = match.group("lead"), match.group("word"), match.group("name")
        raw = f"{lead} {word} {tail}" if lead else tail
        name = _clean_name(raw)
        if name:
            return name
    return None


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
    cnpj_value = _CNPJ_VALUE.search(text)
    if cnpj_value:
        return _get(
            "brasilapi", "companies.get", "Brazilian company registration by CNPJ",
            cnpj=_digits(cnpj_value.group(1)),
        )
    cnpj_formatted = _CNPJ_FORMATTED.search(text)
    if cnpj_formatted:
        return _get(
            "brasilapi", "companies.get", "Brazilian company registration by CNPJ",
            cnpj=_digits(cnpj_formatted.group(0)),
        )
    cnpj_context = _CNPJ_CONTEXT.search(text)
    if cnpj_context:
        return _get(
            "brasilapi", "companies.get", "Brazilian company registration by CNPJ",
            cnpj=cnpj_context.group(1),
        )
    if _SCOTTISH_NI_CHARITY.search(text) and re.search(
        r"\bcharit(?:y|ies|able)\b", text, re.I
    ):
        return Route(
            unsupported="The Scottish and Northern Ireland charity registers are not "
            "available; this route covers England and Wales."
        )
    uk_charity = _UK_CHARITY_ID.search(text)
    if uk_charity:
        return _get(
            "uk-findthatcharity", "organizations.get",
            "England and Wales charity registration", orgid=f"GB-CHC-{uk_charity.group(1)}",
        )
    for found in _UK_CHARITY_NUMBER.finditer(text):
        value = next(group for group in found.groups() if group)
        return _get(
            "uk-findthatcharity", "organizations.get",
            "England and Wales charity registration", orgid=f"GB-CHC-{value}",
        )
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
    if _SCOTLAND_NI.search(text):
        return Route(
            unsupported="The Scottish and Northern Ireland charity registers are not "
            "available; this route covers England and Wales."
        )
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
            return _gleif_search(name, limit, unique)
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
        return _gleif_search(name, limit, unique)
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
    if company or _LEGAL_TASK.search(text) or registry_search or country_action:
        return _gleif_search(name, limit, unique)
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


def _gleif_search(name: str, limit: int | None, unique: bool) -> Route:
    return OrganizationRoute(
        calls=[
            call(
                "gleif",
                "lei-records.search",
                query=name,
                field="entity.legalName",
            )
        ],
        alternatives=[
            call(
                "gleif",
                "lei-records.search",
                query=name,
                field="fulltext",
            )
        ],
        scope="GLEIF legal entity records",
        subject=name,
        unique=unique,
        kind="company" if unique else "lookup",
        limit=limit,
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
    return OrganizationRoute(
        calls=[call(provider, capability, **{option: name})],
        alternatives=[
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
_LEGAL_FORM = frozenset(
    "inc incorporated llc ltd limited plc gmbh ag se sa sas sarl bv nv ab oy oyj "
    "as asa pty corp corporation company co holdings group lp llp kk spa srl".split()
)


def _names(pick: Pick) -> set[str]:
    record = pick.record
    values = (record.title, record.facts.get("name"), record.facts.get("legal_name"))
    return {_flat(value) for value in values if isinstance(value, str)}


def _carries(pick: Pick, target: str) -> bool:
    for name in _names(pick):
        if name == target:
            return True
        if name.startswith(target + " "):
            tail = name[len(target) + 1 :].split()
            if tail and all(word.strip(".") in _LEGAL_FORM for word in tail):
                return True
    return False


def _mentioned(pick: Pick, target: str) -> bool:
    padded = " " + target + " "
    return any(padded in " " + name + " " for name in _names(pick))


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
    for group in groups:
        for pick in group:
            if pick.record.id not in seen:
                seen.add(pick.record.id)
                records.append(pick)
    target = _flat(route.subject or "")
    exact = [pick for pick in records if target and _carries(pick, target)]
    selected = exact or [pick for pick in records if target and _mentioned(pick, target)]
    if route.banking and len(selected) > 1:
        # INSEE NAF 64.1 covers monetary intermediation. Compare like-named entities only.
        banks = [p for p in selected if p.record.identifiers.get("naf") in ("64.11Z","64.19Z")]
        if banks:
            selected = banks
            run.note("Narrowed same-name records to French monetary intermediation (NAF 64.1). "
                     "The activity classification alone cannot establish authorization.")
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
    if len(rows) > 1 or not exact:
        for row in rows:
            for fact in row.fields.values():
                fact.confidence = "candidate"
    return rows


# --------------------------------------------------------------------------- entry point


def interpret(question: str) -> Route | None:
    text = question.strip()
    if not text:
        return None
    if _URL.search(text) and not _ROR_URL.search(text):
        return None
    if _OTHER_DOMAIN.search(text) or _BANK_BRANCH.search(text):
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
    if entity_context and _OWNERSHIP.search(text):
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
