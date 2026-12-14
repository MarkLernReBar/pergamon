"""Interpret general English finance questions into registered public-record calls.

Only questions whose task and required inputs are both evident are routed, so
unrelated requests fall through to the general planner.  No advice, no market
predictions, and no defaults for unknown subjects, places, periods or units.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import cast

from pydantic import JsonValue

from pergamon.banks import (
    STATE_CODES,
    US_STATES,
    BankQuery,
    bank_geography,
    branch_street,
    core_name,
    label_name,
    office_geography,
    possessive_state,
    split_place_suffix,
)
from pergamon.intents import Route, call
from pergamon.providers.dbnomics import SERIES as ARCHIVED_MONTHLY
from pergamon.research import RecordCall

# --------------------------------------------------------------------- lexicons

_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
_MONTH_PATTERN = (
    r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|"
    r"aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?"
)

# ISO 3166-1 alpha-2, UN M49 numeric, Treasury label, English aliases.
_COUNTRY_ROWS = (
    ("US", 842, "United States", "united states|usa|america|american|u.s.|us"),
    ("GB", 826, "United Kingdom", "united kingdom|uk|britain|great britain|u.k."),
    ("CN", 156, "China", "china|prc|mainland china"),
    ("JP", 392, "Japan", "japan"),
    ("DE", 276, "Germany", "germany"),
    ("FR", 250, "France", "france"),
    ("IT", 380, "Italy", "italy"),
    ("ES", 724, "Spain", "spain"),
    ("NL", 528, "Netherlands", "netherlands|holland"),
    ("BE", 56, "Belgium", "belgium"),
    ("AT", 40, "Austria", "austria"),
    ("IE", 372, "Ireland", "ireland"),
    ("PT", 620, "Portugal", "portugal"),
    ("GR", 300, "Greece", "greece"),
    ("PL", 616, "Poland", "poland"),
    ("SE", 752, "Sweden", "sweden"),
    ("DK", 208, "Denmark", "denmark"),
    ("FI", 246, "Finland", "finland"),
    ("NO", 578, "Norway", "norway"),
    ("CH", 757, "Switzerland", "switzerland"),
    ("CA", 124, "Canada", "canada"),
    ("MX", 484, "Mexico", "mexico"),
    ("BR", 76, "Brazil", "brazil"),
    ("AR", 32, "Argentina", "argentina"),
    ("CL", 152, "Chile", "chile"),
    ("CO", 170, "Colombia", "colombia"),
    ("IN", 699, "India", "india"),
    ("KR", 410, "South Korea", "south korea|republic of korea"),
    ("ID", 360, "Indonesia", "indonesia"),
    ("VN", 704, "Vietnam", "vietnam|viet nam"),
    ("TH", 764, "Thailand", "thailand"),
    ("MY", 458, "Malaysia", "malaysia"),
    ("PH", 608, "Philippines", "philippines"),
    ("SG", 702, "Singapore", "singapore"),
    ("AU", 36, "Australia", "australia"),
    ("NZ", 554, "New Zealand", "new zealand"),
    ("RU", 643, "Russia", "russia|russian federation"),
    ("TR", 792, "Turkey", "turkey|turkiye"),
    ("SA", 682, "Saudi Arabia", "saudi arabia"),
    ("AE", 784, "United Arab Emirates", "united arab emirates|uae"),
    ("IL", 376, "Israel", "israel"),
    ("ZA", 710, "South Africa", "south africa"),
    ("NG", 566, "Nigeria", "nigeria"),
    ("EG", 818, "Egypt", "egypt"),
    ("KE", 404, "Kenya", "kenya"),
    ("CZ", 203, "Czechia", "czechia|czech republic"),
    ("SK", 703, "Slovakia", "slovakia"),
    ("HU", 348, "Hungary", "hungary"),
    ("RO", 642, "Romania", "romania"),
    ("BG", 100, "Bulgaria", "bulgaria"),
    ("HR", 191, "Croatia", "croatia"),
    ("SI", 705, "Slovenia", "slovenia"),
    ("LT", 440, "Lithuania", "lithuania"),
    ("LV", 428, "Latvia", "latvia"),
    ("EE", 233, "Estonia", "estonia"),
    ("LU", 442, "Luxembourg", "luxembourg"),
    ("MT", 470, "Malta", "malta"),
    ("CY", 196, "Cyprus", "cyprus"),
    ("UA", 804, "Ukraine", "ukraine"),
    ("PK", 586, "Pakistan", "pakistan"),
    ("BD", 50, "Bangladesh", "bangladesh"),
)
_CASE_SENSITIVE_COUNTRIES = frozenset({"us", "uk", "u.s.", "u.k."})
_EU = frozenset(
    {"AT", "BE", "BG", "HR", "CY", "CZ", "DK", "EE", "FI", "FR", "DE", "GR", "HU", "IE",
     "IT", "LV", "LT", "LU", "MT", "NL", "PL", "PT", "RO", "SK", "SI", "ES", "SE"}
)
_EUROSTAT_GEO = {"GR": "EL"}
# Treasury's own series labels name the U.S. federal debt without naming a country.
_US_DEBT = re.compile(
    r"national debt|federal debt|debt to the penny|treasury|public debt outstanding|"
    r"total public debt|debt outstanding|gross federal debt",
    re.I,
)
# A foreign currency in the question identifies the country whose rate is quoted.
_CURRENCY_COUNTRY = {
    "EUR": "Euro Zone",
    "GBP": "United Kingdom",
    "JPY": "Japan",
    "CAD": "Canada",
    "CHF": "Switzerland",
    "AUD": "Australia",
    "NZD": "New Zealand",
    "CNY": "China",
    "INR": "India",
    "BRL": "Brazil",
    "MXN": "Mexico",
    "KRW": "South Korea",
    "SGD": "Singapore",
    "HKD": "Hong Kong",
    "ZAR": "South Africa",
    "SEK": "Sweden",
    "NOK": "Norway",
    "DKK": "Denmark",
    "PLN": "Poland",
    "ILS": "Israel",
    "THB": "Thailand",
    "TRY": "Turkey",
    "CZK": "Czechia",
    "HUF": "Hungary",
    "IDR": "Indonesia",
    "MYR": "Malaysia",
    "PHP": "Philippines",
    "ISK": "Iceland",
    "RON": "Romania",
}
# Treasury's own country labels where they differ from the common English name.
_TREASURY_COUNTRY = {
    "South Korea": "Korea",
    "Germany": "Germany Frg",
    "Czechia": "Czech Republic",
    "Slovakia": "Slovak Republic",
}
# Treasury "average interest rate" rows are named by security.  The needle is a
# distinctive part of the published description, so a different security never matches.
_SECURITY_ROWS = (
    (r"\bTIPS\b|(?i:inflation[- ]protected|inflation[- ]indexed)", "Treasury Inflation-Protected"),
    (r"(?i:floating[- ]rate\s+notes?)|\bFRNs?\b", "Floating Rate Notes"),
    (r"(?i:(?:treasury\s+|t-)bills?\b)", "Treasury Bills"),
    (r"(?i:(?:treasury\s+|t-)notes?\b)", "Treasury Notes"),
    (r"(?i:(?:treasury\s+|t-)bonds?\b)", "Treasury Bonds"),
    (r"(?i:federal\s+financing\s+bank)", "Federal Financing Bank"),
    (r"(?i:savings\s+(?:bonds?|securities))", "Savings Securities"),
    (
        r"(?i:state\s+and\s+local\s+government\s+series|\bslgs\b)",
        "State and Local Government Series",
    ),
    (r"(?i:total\s+marketable)", "Total Marketable"),
    (r"(?i:total\s+non-?marketable)", "Total Non-marketable"),
    (r"(?i:total\s+interest[- ]bearing)", "Total Interest-bearing Debt"),
)


def _quoted_country(question: str) -> str | None:
    """The foreign country whose currency the question quotes against the dollar."""
    foreign = [iso for _, _, iso in _country_participants(question) if iso != "US"]
    if foreign:
        return _country_label(foreign[0])
    for _, _, code in _currency_mentions(question):
        if code != "USD" and code in _CURRENCY_COUNTRY:
            return _CURRENCY_COUNTRY[code]
    return None

_COUNTRY_ALIASES: tuple[tuple[str, str, int, str], ...] = tuple(
    sorted(
        (
            (alias, iso, m49, display)
            for iso, m49, display, aliases in _COUNTRY_ROWS
            for alias in aliases.split("|")
        ),
        key=lambda row: -len(row[0]),
    )
)

_CURRENCY_ROWS = (
    ("USD", "us dollar|american dollar|dollar|dollars|greenback|buck|bucks"),
    ("EUR", "euro|euros"), ("GBP", "pound sterling|british pound|sterling|pound|pounds"),
    ("JPY", "japanese yen|yen"), ("CHF", "swiss franc"), ("CAD", "canadian dollar|loonie"),
    ("AUD", "australian dollar|aussie dollar"), ("NZD", "new zealand dollar|kiwi dollar"),
    ("CNY", "chinese yuan|renminbi|rmb|yuan"), ("INR", "indian rupee|rupee|rupees"),
    ("BRL", "brazilian real|brazilian reais"), ("MXN", "mexican peso"),
    ("ZAR", "south african rand|rand"), ("SEK", "swedish krona|swedish kronor"),
    ("NOK", "norwegian krone|norwegian kroner"), ("DKK", "danish krone|danish kroner"),
    ("PLN", "polish zloty|zloty"), ("CZK", "czech koruna|koruna"),
    ("HUF", "hungarian forint|forint"), ("TRY", "turkish lira|lira"),
    ("KRW", "south korean won|korean won"), ("SGD", "singapore dollar"),
    ("HKD", "hong kong dollar"), ("ILS", "israeli shekel|shekel"),
    ("THB", "thai baht|baht"), ("IDR", "indonesian rupiah|rupiah"),
    ("MYR", "malaysian ringgit|ringgit"), ("PHP", "philippine peso"),
    ("ISK", "icelandic krona|icelandic kronur"), ("RON", "romanian leu"),
)
_CURRENCY_CODES = frozenset(code for code, _ in _CURRENCY_ROWS)
_CURRENCY_ALIASES: tuple[tuple[str, str], ...] = tuple(
    sorted(
        ((alias, code) for code, names in _CURRENCY_ROWS for alias in names.split("|")),
        key=lambda row: -len(row[0]),
    )
)
_CURRENCY_SYMBOLS = {"$": "USD", "€": "EUR", "£": "GBP", "¥": "JPY"}

_US_STATES = US_STATES
_STATE_CODES = STATE_CODES

_WB_TEXT = (
    "gdp per capita ppp=NY.GDP.PCAP.PP.CD|gdp per capita=NY.GDP.PCAP.CD|"
    "gdp growth rate=NY.GDP.MKTP.KD.ZG|gdp growth=NY.GDP.MKTP.KD.ZG|"
    "economic growth=NY.GDP.MKTP.KD.ZG|gross domestic product=NY.GDP.MKTP.CD|"
    "gni per capita=NY.GNP.PCAP.CD|gross national income=NY.GNP.MKTP.CD|"
    "consumer price inflation=FP.CPI.TOTL.ZG|consumer price index=FP.CPI.TOTL.ZG|"
    "consumer prices=FP.CPI.TOTL.ZG|government debt=GC.DOD.TOTL.GD.ZS|"
    "national debt=GC.DOD.TOTL.GD.ZS|public debt=GC.DOD.TOTL.GD.ZS|"
    "foreign direct investment=BX.KLT.DINV.CD.WD|military spending=MS.MIL.XPND.GD.ZS|"
    "defense spending=MS.MIL.XPND.GD.ZS|health spending=SH.XPD.CHEX.GD.ZS|"
    "health expenditure=SH.XPD.CHEX.GD.ZS|education spending=SE.XPD.TOTL.GD.ZS|"
    "lending interest rate=FR.INR.LEND|real interest rate=FR.INR.RINR|"
    "current account=BN.CAB.XOKA.CD|life expectancy=SP.DYN.LE00.IN|"
    "remittances=BX.TRF.PWKR.CD.DT|unemployment=SL.UEM.TOTL.ZS|literacy=SE.ADT.LITR.ZS|"
    "lending rate=FR.INR.LEND|poverty=SI.POV.DDAY|inflation=FP.CPI.TOTL.ZG|"
    "gdp=NY.GDP.MKTP.CD|gni=NY.GNP.MKTP.CD|fdi=BX.KLT.DINV.CD.WD|"
    "population=SP.POP.TOTL|total population=SP.POP.TOTL|"
    "population growth=SP.POP.GROW|population density=EN.POP.DNST|"
    "birth rate=SP.DYN.CBRT.IN|death rate=SP.DYN.CDRT.IN|"
    "infant mortality=SP.DYN.IMRT.IN|fertility rate=SP.DYN.TFRT.IN|"
    "access to electricity=EG.ELC.ACCS.ZS|internet users=IT.NET.USER.ZS|"
    "used the internet=IT.NET.USER.ZS|internet use=IT.NET.USER.ZS|"
    "gini index=SI.POV.GINI"
)
# A narrowing word the question adds to an indicator ("female", "urban").  Each must be
# honoured by a published variant of the indicator or the question is not answered with
# the unqualified series.
_WB_QUALIFIERS = {
    "female": r"\b(?:female|females|women|girls)\b",
    "male": r"\b(?:male|males|men|boys)\b",
    "urban": r"\b(?:urban|urbani[sz]ed|cities)\b",
    "rural": r"\b(?:rural|countryside)\b",
    "youth": r"\b(?:youth|young people|ages?\s+15)\b",
    "age group": (
        r"\b(?:aged?\s+\d|over\s+\d+|under\s+\d+|children|elderly|seniors?|"
        r"working[- ]age|\d+\s*\+)"
    ),
}
# indicator -> (qualifier -> variant code)
_WB_VARIANTS: dict[str, dict[str, str]] = {
    "SP.POP.TOTL": {
        "urban": "SP.URB.TOTL",
        "rural": "SP.RUR.TOTL",
        "female": "SP.POP.TOTL.FE.IN",
        "male": "SP.POP.TOTL.MA.IN",
    },
    "SP.DYN.LE00.IN": {"female": "SP.DYN.LE00.FE.IN", "male": "SP.DYN.LE00.MA.IN"},
    "SL.UEM.TOTL.ZS": {
        "female": "SL.UEM.TOTL.FE.ZS",
        "male": "SL.UEM.TOTL.MA.ZS",
        "youth": "SL.UEM.1524.ZS",
    },
    "SE.ADT.LITR.ZS": {"female": "SE.ADT.LITR.FE.ZS", "male": "SE.ADT.LITR.MA.ZS"},
}
# Population as a share of the total rather than a head count.
_WB_SHARE_VARIANTS = {
    "urban": "SP.URB.TOTL.IN.ZS",
    "rural": "SP.RUR.TOTL.ZS",
    "female": "SP.POP.TOTL.FE.ZS",
    "male": "SP.POP.TOTL.MA.ZS",
}
_SHARE = re.compile(r"\bshare\b|\bpercent(?:age)?\b|%|\bproportion\b|\bfraction\b|what portion")
# "how many people lived in ..." is a head count of a place's population.
_PEOPLE_COUNT = re.compile(
    r"\bhow\s+many\s+(?:people|persons|inhabitants|residents|women|men|females|males)\s+"
    r"(?:\w+\s+){0,2}?"
    r"(?:live[ds]?|living|resid\w+|inhabit\w*)\b"
    r"|\bnumber\s+of\s+(?:people|persons|inhabitants|residents|women|men)\s+(?:living|residing)\b"
    r"|\binhabitants\b",
    re.I,
)
_WB_INDICATORS = tuple(
    sorted((part.split("=") for part in _WB_TEXT.split("|")), key=lambda row: -len(row[0]))
)
_BLS_TEXT = (
    "core cpi=CUUR0000SA0L1E|core consumer price=CUUR0000SA0L1E|"
    "consumer price index=CUUR0000SA0|average hourly earnings=CES0500000003|"
    "labor force participation=LNS11300000|nonfarm payrolls=CES0000000001|"
    "producer price index=WPU00000000|unemployment rate=LNS14000000|"
    "nonfarm payroll=CES0000000001|jobs report=CES0000000001|"
    "job openings=JTS000000000000000JOL|payrolls=CES0000000001|"
    "underemployment=LNS13327709|consumer prices=CUUR0000SA0|"
    "producer prices=WPU00000000|cpi=CUUR0000SA0|ppi=WPU00000000|"
    "u-6=LNS13327709|unemployment=LNS14000000|inflation=CUUR0000SA0"
)
_BLS_SERIES = tuple(
    sorted((part.split("=") for part in _BLS_TEXT.split("|")), key=lambda row: -len(row[0]))
)
_HS_TEXT = (
    "vehicles=87|cars=87|automobiles=87|auto parts=87|pharmaceuticals=30|medicines=30|"
    "drugs=30|machinery=84|computers=84|electronics=85|semiconductors=85|aircraft=88|"
    "planes=88|oil=27|petroleum=27|crude oil=27|natural gas=27|steel=72|iron=72|"
    "plastics=39|furniture=94|clothing=61|apparel=61|footwear=64|shoes=64|coffee=09|"
    "tea=09|cereals=10|wheat=10|rice=10|meat=02|beef=02|fish=03|seafood=03|wine=22|"
    "beverages=22|toys=95|gold=71|copper=74|aluminium=76|aluminum=76|wood=44|paper=48|"
    "ships=89|fertilizers=31|rubber=40"
)
_HS_CHAPTERS = dict(part.split("=") for part in _HS_TEXT.split("|"))
_NAME_STOP = frozenset(
    "what which who when where how why is are was were do does did show list find get give "
    "tell can could please in for of on at and or but if my our their its this that these "
    "those has have had will would should may might must not no yes provide report display "
    "return name thanks thank hi hello fdic cert certificate number id code hq about much "
    "many any me we you i it them all".split()
)
_NAME_CONNECTORS = frozenset({"of", "the", "and", "&", "de", "del", "la", "di", "van", "von"})
_NAME_ALWAYS_DROP = frozenset({"bank", "banks", "banco", "trust", "savings", "thrift"})
_BANK_MORPHEME = re.compile(
    r"\bbank(?:s|ing)?\b|\bbancorp\w*|\bbancshares\b|\bbanco\b|\bthrift\b|\btrust (?:company|co)\b"
)
_TLD = r"(?:com|net|org|us|coop|bank|biz|info|financial|banking)"
_HOST = re.compile(
    rf"(?<![\w.@/])((?:[a-z0-9](?:[a-z0-9-]{{0,61}}[a-z0-9])?\.)+{_TLD})(?![a-z0-9-])", re.I
)


def _website(text: str) -> tuple[str | None, str | None]:
    """The registrable label of a hostname the question mentions.

    A website the user names is only a key for the public registry; it is never
    fetched or presented as a source by this interpreter.
    """
    for match in _HOST.finditer(text):
        labels = [part for part in match[1].lower().strip(".").split(".") if part]
        if len(labels) < 2 or labels[-2] in {"www", "co", "com", "org", "net"}:
            continue
        label = re.sub(r"[^a-z0-9]", "", labels[-2])
        if len(label) >= 3:
            return label, match[1].lower().removeprefix("www.")
    return None, None


# ------------------------------------------------------------------ date parsing


@dataclass(frozen=True)
class _Period:
    start: date
    end: date
    precision: str

    def years(self) -> list[int]:
        return list(range(self.start.year, self.end.year + 1))


def _month_number(name: str) -> int | None:
    return _MONTHS.get(name.lower()[:3])


def _end_of_month(year: int, month: int) -> date:
    if month == 12:
        return date(year, 12, 31)
    return date(year, month + 1, 1) - timedelta(days=1)


def _quarter_end(value: date) -> date:
    return _end_of_month(value.year, ((value.month - 1) // 3) * 3 + 3)


def _quarter_days(number: int, year: int) -> _Period:
    first = (number - 1) * 3 + 1
    return _Period(date(year, first, 1), _end_of_month(year, first + 2), "quarter")


def _single_date(text: str) -> _Period | None:
    if match := re.search(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", text):
        try:
            iso_day = date(int(match[1]), int(match[2]), int(match[3]))
        except ValueError:
            return None
        return _Period(iso_day, iso_day, "day")
    if match := re.search(r"\b(\d{1,2})/(\d{1,2})/(\d{4}|\d{2})\b", text):
        first, second, year = int(match[1]), int(match[2]), int(match[3])
        if year < 100:
            year += 2000 if year < 50 else 1900
        if first > 12 and second <= 12:
            first, second = second, first
        try:
            slash_day = date(year, first, second)
        except ValueError:
            return None
        return _Period(slash_day, slash_day, "day")
    if match := re.search(
        rf"\b({_MONTH_PATTERN})\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(\d{{4}})\b", text, re.I
    ):
        month = _month_number(match[1])
        if month:
            try:
                named_day = date(int(match[3]), month, int(match[2]))
            except ValueError:
                return None
            return _Period(named_day, named_day, "day")
    if match := re.search(
        rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?({_MONTH_PATTERN}),?\s+(\d{{4}})\b",
        text,
        re.I,
    ):
        month = _month_number(match[2])
        if month:
            try:
                named_day = date(int(match[3]), month, int(match[1]))
            except ValueError:
                return None
            return _Period(named_day, named_day, "day")
    if match := re.search(rf"\b({_MONTH_PATTERN})\s+(?:of\s+)?(\d{{4}})\b", text, re.I):
        month = _month_number(match[1])
        if month:
            named_year = int(match[2])
            return _Period(
                date(named_year, month, 1), _end_of_month(named_year, month), "month"
            )
    if match := re.search(r"\bq([1-4])\s*(?:of\s*)?(\d{4})\b", text, re.I) or re.search(
        r"\b([1-4])q\s*(\d{4})\b", text, re.I
    ):
        return _quarter_days(int(match[1]), int(match[2]))
    if match := re.search(
        r"\b(first|second|third|fourth)\s+quarter\s+(?:of\s+)?(\d{4})\b", text, re.I
    ):
        return _quarter_days(
            {"first": 1, "second": 2, "third": 3, "fourth": 4}[match[1].lower()], int(match[2])
        )
    if re.search(r"\btoday\b|\bnow\b|\bcurrent\b", text, re.I):
        today = date.today()
        return _Period(today, today, "day")
    if re.search(r"\byesterday\b", text, re.I):
        value = date.today() - timedelta(days=1)
        return _Period(value, value, "day")
    if match := re.search(r"\b(19\d{2}|20\d{2})\b", text):
        year = int(match[1])
        return _Period(date(year, 1, 1), date(year, 12, 31), "year")
    return None


def _period(text: str) -> _Period | None:
    # Preserve a year written after the comma in a date range.
    text = re.sub(r"(?<=\d),\s+(?=\d{4}\b)", " ", text)
    if match := re.search(r"\b(19\d{2}|20\d{2})\s*[-–—]\s*(19\d{2}|20\d{2})\b", text):
        first_year, last_year = sorted((int(match[1]), int(match[2])))
        return _Period(date(first_year, 1, 1), date(last_year, 12, 31), "range")
    if match := re.search(
        r"\b(19\d{2}|20\d{2})\s+(?:to|through|until)\s+(19\d{2}|20\d{2})\b", text
    ):
        first_year, last_year = sorted((int(match[1]), int(match[2])))
        return _Period(date(first_year, 1, 1), date(last_year, 12, 31), "range")
    if match := re.search(
        r"\b(?:between|from)\s+(.+?)\s+(?:and|to|through|until)\s+(.+?)(?=[,.?;]|$)",
        text,
        re.I,
    ):
        left, right = _single_date(match[1]), _single_date(match[2])
        if left is None or right is None:
            known = left or right
            if known is not None:
                left = left or _single_date(f"{match[1]} {known.start.year}")
                right = right or _single_date(f"{match[2]} {known.end.year}")
        if left is not None and right is not None:
            start, end = sorted((left.start, right.end))
            return _Period(start, end, "range")
    if match := re.search(
        r"\b(?:end\s+of|year[- ]end|(?:last|final)\s+day\s+of)\s+(?:the\s+year\s+)?(\d{4})\b",
        text,
        re.I,
    ):
        value = date(int(match[1]), 12, 31)
        return _Period(value, value, "day")
    if match := re.search(r"\bsince\s+(\d{4})\b", text, re.I):
        return _Period(date(int(match[1]), 1, 1), date.today(), "open")
    if match := re.search(r"\b(?:last|past)\s+(\d{1,2})\s+years?\b", text, re.I):
        years = max(1, min(50, int(match[1])))
        this_year = date.today().year
        return _Period(date(this_year - years + 1, 1, 1), date(this_year, 12, 31), "range")
    if re.search(r"\blast year\b", text, re.I):
        year = date.today().year - 1
        return _Period(date(year, 1, 1), date(year, 12, 31), "year")
    if re.search(r"\bthis year\b", text, re.I):
        year = date.today().year
        return _Period(date(year, 1, 1), date(year, 12, 31), "year")
    return _single_date(text)


# --------------------------------------------------------------------- helpers


def _country_mentions(text: str) -> list[tuple[int, int, str]]:
    hits: list[tuple[int, int, str]] = []
    for alias, iso, _, _ in _COUNTRY_ALIASES:
        sensitive = alias in _CASE_SENSITIVE_COUNTRIES
        pattern = re.escape(alias.upper() if sensitive else alias)
        for match in re.finditer(rf"(?<!\w){pattern}(?!\w)", text, 0 if sensitive else re.I):
            hits.append((match.start(), match.end(), iso))
    hits.sort(key=lambda hit: (hit[0], -hit[1]))
    found: list[tuple[int, int, str]] = []
    for hit in hits:
        if not found or hit[0] >= found[-1][1]:
            found.append(hit)
    return found


def _country_codes(text: str) -> list[str]:
    codes: list[str] = []
    for _, _, iso in _country_mentions(text):
        if iso not in codes:
            codes.append(iso)
    return codes


_MONEY_WORD = re.compile(
    r"\s*(?:-?\s*(?:dollars?|bucks?|cents?|currency|denominated)\b|\$)", re.I
)


def _country_participants(text: str) -> list[tuple[int, int, str]]:
    """Country mentions that act as a party, not as the name of a currency.

    'U.S. dollar value' states a unit of account; it does not make the United
    States a reporter or partner of the trade being described.
    """
    kept: list[tuple[int, int, str]] = []
    for hit in _country_mentions(text):
        if _MONEY_WORD.match(text, hit[1]):
            continue
        kept.append(hit)
    return kept


def _country_label(iso: str) -> str:
    for row_iso, _, display, _ in _COUNTRY_ROWS:
        if row_iso == iso:
            return display
    return iso


def _country_m49(iso: str) -> int | None:
    for row_iso, m49, _, _ in _COUNTRY_ROWS:
        if row_iso == iso:
            return m49
    return None


def _currency_mentions(text: str) -> list[tuple[int, int, str]]:
    hits: list[tuple[int, int, str]] = []
    for code in _CURRENCY_CODES:
        for match in re.finditer(rf"\b{code}\b", text):
            hits.append((match.start(), match.end(), code))
    for alias, code in _CURRENCY_ALIASES:
        for match in re.finditer(rf"(?<!\w){re.escape(alias)}s?(?!\w)", text, re.I):
            hits.append((match.start(), match.end(), code))
    for symbol, code in _CURRENCY_SYMBOLS.items():
        for match in re.finditer(re.escape(symbol), text):
            hits.append((match.start(), match.end(), code))
    hits.sort(key=lambda hit: (hit[0], -hit[1]))
    found: list[tuple[int, int, str]] = []
    for hit in hits:
        if not found or hit[0] >= found[-1][1]:
            found.append(hit)
    return found


def _count(text: str) -> int | None:
    words = {
        "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
        "eight": 8, "nine": 9, "ten": 10, "fifteen": 15, "twenty": 20,
    }
    if match := re.search(r"\b(?:top|first|largest|biggest|smallest)\s+(\d{1,3})\b", text, re.I):
        return max(1, min(100, int(match[1])))
    if match := re.search(
        r"\b(\d{1,3})\s+(?:largest|biggest|smallest|banks|institutions)\b", text, re.I
    ):
        return max(1, min(100, int(match[1])))
    for word, value in words.items():
        if re.search(rf"\b{word}\s+(?:largest|biggest|smallest|banks|institutions)\b", text, re.I):
            return value
    return None


def _latest(text: str) -> bool:
    return bool(
        re.search(r"\b(latest|current|currently|today|now|recent|most recent)\b", text, re.I)
    )


def _cert(text: str) -> int | None:
    patterns = (
        r"\b(?:fdic\s+)?(?:cert(?:ificate)?)\s*(?:number|no\.?|#|id)?\s*[:#]?\s*(\d{1,6})\b",
        r"\bfdic\s*(?:number|no\.?|#)\s*[:#]?\s*(\d{1,6})\b",
    )
    for pattern in patterns:
        if match := re.search(pattern, text, re.I):
            value = int(match[1])
            if 1 <= value <= 999_999:
                return value
    return None


def _money(text: str) -> bool:
    return bool(
        re.search(
            r"[$€£¥]\s?\d[\d,]*(?:\.\d+)?|\b\d[\d,]*(?:\.\d+)?\s*"
            r"(?:trillion|billion|million|thousand|tn|bn|[mkb])\b",
            text,
            re.I,
        )
    )


def _bank_name(text: str) -> str | None:
    run = re.compile(
        r"\b[A-Z][A-Za-z0-9'’.-]*(?:(?:\s*&\s*|\s+(?:(?:of|the|and|de|del|la|di|van|von)\s+)*)"
        r"[A-Z][A-Za-z0-9'’.-]*)*"
    )
    candidates: list[tuple[int, int, str, bool]] = []
    segments: list[tuple[int, int, list[str]]] = []
    for match in run.finditer(text):
        tokens: list[str] = []
        first = last = position = match.start()
        for token in match[0].split():
            at = text.index(token, position)
            position = at + len(token)
            key = token.strip(".,'’\"").lower()
            if key in _NAME_CONNECTORS and tokens:
                tokens.append(token)
                last = position
                continue
            if key in _NAME_STOP:
                # A stop word ends one candidate; a name can follow it in the same run
                # ("... RSSD ID of Stockman Bank of Montana").
                if tokens:
                    segments.append((first, last, tokens))
                    tokens = []
                continue
            if not tokens:
                first = at
            tokens.append(token)
            last = position
            # A name never continues past the end of its own sentence.
            if re.search(r"[.!?;]$", token) and not re.fullmatch(r"(?:[A-Z]\.){2,}", token):
                break
        if tokens:
            segments.append((first, last, tokens))
    for start, end, tokens in segments:
        name = re.sub(r"['’]s$", "", " ".join(tokens)).strip(" ,.;:?\"'’")
        lowered = name.lower()
        if len(name) < 3 or lowered in _NAME_ALWAYS_DROP:
            continue
        if lowered in _US_STATES or lowered in _STATE_CODES:
            continue
        if any(lowered == alias for alias, _, _, _ in _COUNTRY_ALIASES):
            continue
        if all(token.isupper() for token in name.split()) and len(name) <= 6:
            continue
        before = text[max(0, start - 10) : start].lower()
        after = text[end : end + 32].lower()
        # "the Burke & Herbert bank": a lowercase institution word right after a
        # capitalised run belongs to the name even though it is not capitalised.
        # A lone capitalised word that opens a sentence ("Largest bank in ...") is only
        # the first word of a phrase.
        sentence_start = not re.search(r"\w[^.!?;:]*$", text[: start])
        trailing = re.match(
            r"\s+(?:bank|bancorp\w*|bancshares|banco|thrift)\b", text[end :]
        )
        morpheme = bool(_BANK_MORPHEME.search(lowered)) or (
            trailing is not None and not (sentence_start and len(tokens) == 1)
        )
        # A capitalised word the question itself calls a name: "the X name", "X in its
        # name", "named X".
        cue = bool(
            re.search(
                r"^\s*(?:['’]s\s+)?(?:name|brand)\b"
                r"|^\s*,\s*(?:the|an?)\s+(?:[\w-]+\s+){0,3}(?:bank|lender|institution)\b"
                r"|^\s*in\s+(?:its|their|the)\s+(?:\w+\s+)?name\b"
                r"|^\s+(?:is|was)\s+(?:part|a\s+word|one\s+word)\s+of\s+(?:the|its|their)\s+"
                r"(?:\w+\s+)?name\b"
                r"|['’]s?\s*(?:fdic|cert|headquarter|branches?|financial|assets|deposits|"
                r"active|operating|status|closed|failed|charter|hq\b)",
                after,
            )
            or re.search(r"\b(?:named|called)\s+$", before)
        )
        if re.search(r"\b(in|at|near|from|across|throughout)\s+$", before) and not morpheme:
            continue
        score = (3 if morpheme else 0) + (2 if cue else 0) + (1 if not re.search(
            r"\b(in|at|near|from|across|throughout)\s+$", before
        ) else 0)
        if score >= 2:
            candidates.append((score, -start, name, morpheme))
    if not candidates:
        return None
    candidates.sort(reverse=True)
    return candidates[0][2]


def _years(period: _Period | None, *, default: list[int] | None = None) -> list[int]:
    if period is None:
        return default or []
    return period.years()


# -------------------------------------------------------------------------- FDIC

def _one(scope: str, provider: str, capability: str, **options: JsonValue) -> Route:
    return Route(calls=[call(provider, capability, **options)], scope=scope)


_BANK_NOISE = (
    "food bank", "blood bank", "sperm bank", "egg bank", "river bank", "canal bank",
    "snow bank", "memory bank", "data bank", "gene bank", "seed bank", "piggy bank",
    "toy bank", "bank on", "bank account", "bank statement", "bank loan", "bank fee",
    "bank transfer", "bank wire", "bank card", "bank robbery", "bank heist",
    "bank holiday", "bank vault", "bank teller", "bank of england", "european central bank",
    "bank of japan", "people's bank of china", "reserve bank of", "central bank",
    "investment bank", "world bank",
)


def _fdic_search(
    name: str | None,
    state: str | None,
    active: bool,
    limit: int,
    *,
    sort: str | None = None,
) -> RecordCall:
    options: dict[str, JsonValue] = {"active": active, "limit": limit}
    if name:
        options["name"] = name
    if state:
        options["state"] = state
    if sort:
        options["sort_by"] = "ASSET"
        options["sort_order"] = sort
    return call("fdic-banks", "institutions.search", **options)


def _report_date(period: _Period) -> tuple[date | None, str | None]:
    if period.precision == "quarter":
        return period.end, None
    if period.precision == "month":
        if period.start.month in (3, 6, 9, 12):
            return _end_of_month(period.start.year, period.start.month), None
        return None, (
            "FDIC financial reports are quarterly; use a quarter-end month "
            "(March, June, September, or December)."
        )
    if period.precision == "day":
        if period.start == _quarter_end(period.start):
            return period.start, None
        return None, "FDIC financial reports are quarterly; use a quarter-end date."
    return None, "Which quarter-end report date (for example 2024-03-31)?"


def _bank_metric(lowered: str) -> str | None:
    for phrase, metric in (
        ("net income", "net_income"),
        ("net loans", "net_loans_and_leases"),
        ("equity capital", "equity_capital"),
        ("total assets", "total_assets"),
        ("assets", "total_assets"),
        ("total deposits", "deposits"),
        ("deposits", "deposits"),
    ):
        if phrase in lowered:
            return metric
    return None


_HELD_DEPOSITS = re.compile(
    r"\b(?:hold|holds|holding|held|keep|keeps|keeping|kept)\s+(?:the\s+|its\s+|their\s+)?"
    r"(?:\w+\s+)?deposits\b"
)


def _fdic(question: str) -> Route | None:
    lowered = question.lower()
    if any(noise in lowered for noise in _BANK_NOISE):
        return None
    cert = _cert(question)
    cue = bool(
        re.search(
            r"\b(fdic|bank(?:s|ing)?|bancorp\w*|bancshares|banco|thrift|credit union|lender)\b"
            r"|federal deposit insurance|deposit insurance certificate",
            lowered,
        )
    )
    if not (cue or (cert and "certificate" in lowered)):
        return None
    if "credit union" in lowered and "fdic" in lowered:
        return Route(unsupported="Credit unions are insured by the NCUA, not the FDIC.")
    if _money(question) and re.search(r"\bassets?\b|\bdeposits?\b", lowered) and re.search(
        r"more than|over|above|under|less than|below|at least|at most|between|with", lowered
    ):
        return Route(unsupported="FDIC BankFind search does not filter by asset or deposit size.")
    name, period = _bank_name(question), _period(question)
    domain, host = _website(question)
    street = branch_street(question)
    branches = bool(re.search(r"\bbranch(?:es)?\b", lowered))
    # A street address, or "its office in X", asks for a published office record.
    main_words = bool(
        re.search(r"\b(?:head|main|home|principal|corporate)\s+office\b|\bheadquarters\b", lowered)
    )
    office_words = bool(
        re.search(
            r"\b(?:street\s+address|mailing\s+address|(?<!web\s)(?<!email\s)(?<!e-mail\s)address"
            r"|offices?)\b",
            lowered,
        )
    )
    state_hint: str | None = None
    if (branches or office_words) and (name or domain) and not main_words:
        head_city, head_state, branch_city, branch_state, state_hint = office_geography(
            question, name
        )
    else:
        head_city, head_state, branch_city, branch_state = bank_geography(question, name)
    name_place: str | None = None
    if name:
        _, name = possessive_state(name)
        name, name_place, place_state = split_place_suffix(question, name)
        head_city, head_state = head_city or name_place, head_state or place_state
    # A report is a reported balance-sheet figure, not a deposit the user holds.
    # "holds the deposits of a customer" names the customer's money, not a reported total.
    deposit_context = _HELD_DEPOSITS.sub(" ", lowered)
    report = bool(
        re.search(
            r"financial report|financials|call report|balance sheet|net income|equity capital|"
            r"total assets|total deposits|deposits (?:of|for|in)\b|reported? .{0,24}deposits|"
            r"reported (?:total )?(?:assets|net income)",
            deposit_context,
        )
    )
    charter = bool(
        re.search(
            r"chartering\s+state|state\s+charter|which\s+state\s+charters?|charter\s+(?:class|"
            r"authority)|under\s+which\s+(?:state\s+)?charter",
            lowered,
        )
    )
    status = bool(
        re.search(
            r"\b(active|operating|in business|still open|closed|failed|shut down|status)\b",
            lowered,
        )
    )
    hq = bool(re.search(r"headquarter|headquartered|\bbased in\b|\bhq\b", lowered))
    wants_office = branches or (
        office_words and bool(name or domain) and not report and not charter
    )
    if wants_office:
        if cert:
            return _one(
                f"FDIC branch offices for certificate {cert}",
                "fdic-banks",
                "locations.search",
                cert=cert,
                limit=100,
            )
        if name or domain:
            subject = core_name(name) if name else label_name(domain or "")
            return BankQuery(
                calls=[_fdic_search(subject, head_state, True, 20)],
                kind="related",
                subject=name or subject,
                domain=domain,
                host=host,
                unique=True,
                wants="branches",
                name_place=name_place,
                head_state=head_state,
                state_hint=state_hint,
                branch_city=branch_city,
                branch_state=branch_state,
                branch_street=street,
                main_office=not branches
                and branch_city is None
                and branch_state is None
                and street is None,
                scope=f"FDIC institution search for {subject} (certificate needed for branches)",
            )
        return Route(
            clarify="Which bank (name or FDIC certificate number) do you want branches for?"
        )
    if (
        report
        and period is None
        and re.search(r"\b(most|largest|highest|top|rank)\b", lowered)
        and "deposit" in lowered
    ):
        return Route(unsupported="FDIC BankFind search ranks institutions by assets, not deposits.")
    if report and period is None and re.search(r"total assets", lowered) and (name or cert):
        report = False
    if (
        report
        and period is None
        and not (name or cert)
        and re.search(r"largest|biggest|most|top|highest", lowered)
    ):
        report = False
    if report:
        if period is None:
            return Route(clarify="Which quarter-end report date (for example 2024-03-31)?")
        reported, problem = _report_date(period)
        if reported is None:
            return Route(clarify=problem or "Which quarter-end report date?")
        if reported < date(2000, 1, 1):
            return Route(unsupported="FDIC financial reports begin in 2000.")
        if cert:
            return _one(
                f"FDIC financial report for certificate {cert} on {reported.isoformat()}",
                "fdic-banks",
                "financials.get",
                cert=cert,
                report_date=reported.isoformat(),
            )
        if name or domain:
            subject = core_name(name) if name else label_name(domain or "")
            return BankQuery(
                calls=[_fdic_search(subject, head_state, True, 20)],
                kind="related",
                subject=name or subject,
                domain=domain,
                host=host,
                unique=True,
                wants="financials",
                name_place=name_place,
                head_city=head_city,
                head_state=head_state,
                report_date=reported,
                metric=_bank_metric(lowered),
                scope=f"FDIC institution search for {subject} on {reported.isoformat()}",
            )
        return Route(clarify="Which bank name or FDIC certificate number?")
    if cert:
        return BankQuery(
            calls=[call("fdic-banks", "institutions.get", cert=cert)],
            wants="institution",
            wants_charter=charter,
            scope=f"FDIC institution certificate {cert}",
        )
    if name or domain:
        if status and name:
            return Route(
                calls=[
                    _fdic_search(name, head_state, True, 5),
                    _fdic_search(name, head_state, False, 5),
                ],
                subject=name,
                unique=True,
                scope=f"FDIC active and inactive records for {name}",
            )
        subject = core_name(name) if name else label_name(domain or "")
        return BankQuery(
            calls=[
                _fdic_search(
                    subject,
                    head_state,
                    True,
                    20,
                    sort="DESC" if re.search(r"largest|biggest", lowered) else None,
                )
            ],
            subject=name or subject,
            domain=domain,
            host=host,
            unique=True,
            wants="institution",
            name_place=name_place,
            head_city=head_city,
            head_state=head_state,
            wants_charter=charter,
            rssd=bool(re.search(r"\brssd\b|federal reserve (?:identifier|id|number)", lowered)),
            scope=f"FDIC institutions matching {subject}",
        )
    stated = _count(question)
    largest = bool(re.search(r"largest|biggest", lowered))
    smallest = bool(re.search(r"smallest", lowered))
    singular = bool(re.search(r"\b(?:largest|biggest|smallest)\s+(?:bank|institution)\b", lowered))
    plural = bool(re.search(r"\bbanks\b|\binstitutions\b|\bwhich banks\b|\blist\b", lowered))
    if (status or hq or branches or report) and not (plural or largest or smallest):
        return Route(clarify="Which bank name or FDIC certificate number?")
    if head_state:
        limit = stated or (
            1 if (largest or smallest) and singular else (10 if largest or smallest else 20)
        )
        return Route(
            calls=[
                _fdic_search(
                    None,
                    head_state,
                    True,
                    limit,
                    sort="ASC" if smallest else ("DESC" if largest else None),
                )
            ],
            limit=stated or (1 if (largest or smallest) and singular else None),
            scope=f"FDIC institutions in {head_state}",
        )
    if largest or smallest or re.search(r"\btop\b|\bmost\b|\bhighest\b", lowered):
        limit = stated or (1 if singular else 10)
        return Route(
            calls=[_fdic_search(None, None, True, limit, sort="ASC" if smallest else "DESC")],
            limit=stated or (1 if singular else None),
            scope=("Smallest" if smallest else "Largest") + " FDIC-insured institutions by assets",
        )
    if re.search(
        r"which bank|what bank|any bank|the bank|banks? (?:in|near|with|that|headquartered)|"
        r"headquarter|branch|financial|assets|deposits|active|operating|status|closed|"
        r"failed|certificate|\bcert\b|insured",
        lowered,
    ):
        return Route(clarify="Which bank name, state, or FDIC certificate number?")
    return None


# --------------------------------------------------------------------- Treasury


def _gdp_share(lowered: str) -> bool:
    return bool(re.search(r"%\s*of\s*gdp|percent of gdp|share of gdp|debt[- ]to[- ]gdp", lowered))


def _treasury(question: str) -> Route | None:
    lowered = question.lower()
    treasury = "treasury" in lowered or "fiscal data" in lowered
    debt = bool(
        re.search(
            r"(?:national|public|federal|government|treasury)\s+debt|debt outstanding|"
            r"debt to the penny|total public debt",
            lowered,
        )
    )
    if debt and not re.search(r"ceiling", lowered) and not re.search(
        r"(?:household|student|credit card|mortgage|corporate|consumer|personal|medical)\s+debt",
        lowered,
    ):
        if _gdp_share(lowered):
            return None
        codes = _country_codes(question)
        if codes and "US" not in codes:
            return None
        if not codes and not _US_DEBT.search(lowered):
            if _period(question) is None and not re.search(r"\bdata\b|\bstatistics\b", lowered):
                return None
            return Route(clarify="Which country's government debt?")
        period = _period(question)
        if period is None:
            end = date.today()
            start = end - timedelta(days=7)
            return Route(
                calls=[
                    call(
                        "treasury-fiscaldata",
                        "debt_to_penny.series",
                        start_date=start.isoformat(),
                        end_date=end.isoformat(),
                        page_size=7,
                        sort="-record_date",
                    )
                ],
                scope="Latest available U.S. Treasury public debt outstanding (USD)",
            )
        if period.start > date.today():
            return Route(unsupported="Treasury debt data is not published for future dates.")
        start, end = period.start, period.end
        if (end - start).days > 3_660:
            start = end - timedelta(days=3_659)
        calls = [
            call(
                "treasury-fiscaldata",
                "debt_to_penny.series",
                start_date=start.isoformat(),
                end_date=end.isoformat(),
                page_size=min(1_000, max(1, (end - start).days + 1)),
                sort="-record_date" if period.precision == "day" else "record_date",
            )
        ]
        alternatives: list[RecordCall] = []
        if period.precision == "day" and period.start.weekday() >= 5:
            alternatives = [
                call(
                    "treasury-fiscaldata",
                    "debt_to_penny.series",
                    start_date=(start - timedelta(days=3)).isoformat(),
                    end_date=(end + timedelta(days=1)).isoformat(),
                    page_size=5,
                    sort="-record_date",
                )
            ]
        return Route(
            calls=calls,
            alternatives=alternatives,
            scope="U.S. Treasury daily public debt outstanding (USD)",
        )
    if treasury and re.search(r"rates? of exchange|reporting rates?|exchange rates?", lowered):
        # A foreign currency or country names the quoted side; "U.S. Treasury" alone
        # only names the publisher.
        country = _quoted_country(question)
        if country is None:
            if [iso for _, _, iso in _country_participants(question)] == ["US"]:
                return Route(
                    unsupported="Treasury reporting rates quote foreign currency per U.S. dollar."
                )
            return Route(clarify="Which country's Treasury reporting rate of exchange?")
        country = _TREASURY_COUNTRY.get(country, country)
        period = _period(question)
        if period is None or period.precision == "open":
            start = end = _quarter_end(date.today() - timedelta(days=92))
        elif period.precision in ("year", "range"):
            start, end = period.start, period.end
        else:
            start = end = _quarter_end(period.end)
        return Route(
            calls=[
                call(
                    "treasury-fiscaldata",
                    "rates_of_exchange.series",
                    start_date=start.isoformat(),
                    end_date=end.isoformat(),
                    country=country,
                    page_size=100,
                )
            ],
            scope=f"Treasury quarterly reporting rate of exchange for {country}",
        )
    if treasury and re.search(
        r"\byield\b|auction|10[- ]year|30[- ]year|2[- ]year|ten[- ]year", lowered
    ):
        return Route(
            unsupported=(
                "Treasury Fiscal Data reports average interest rates on outstanding "
                "securities, not market yields or auction results."
            )
        )
    security = next(
        (
            needle
            for pattern, needle in _SECURITY_ROWS
            if re.search(pattern, question)
        ),
        None,
    )
    if (treasury or security) and re.search(
        r"interest rate|average interest|interest on|\brates?\b", lowered
    ):
        period = _period(question)
        if period is None or _latest(question):
            today = date.today()
            start = date(today.year, today.month, 1) - timedelta(days=62)
            end = today
        elif period.precision == "day":
            # The series reports once a month, dated at the month end.
            start = end = _end_of_month(period.start.year, period.start.month)
        elif period.precision in ("month", "quarter"):
            start = end = period.end
        else:
            start, end = period.start, period.end
        if (end - start).days > 3_660:
            start = end - timedelta(days=3_659)
        return Route(
            calls=[
                RecordCall(
                    provider="treasury-fiscaldata",
                    capability="avg_interest_rates.series",
                    options={
                        "start_date": start.isoformat(),
                        "end_date": end.isoformat(),
                        "page_size": 1_000,
                    },
                    match_title=security,
                )
            ],
            scope=f"Treasury average interest rates on {security or 'outstanding securities'}",
        )
    return None


# -------------------------------------------------------------------------- BLS

_BLS_ID = re.compile(
    r"\b(?:LN[SU]|CE[SU]|CU[UR]|CW[UR]|SU[UR]|WP[US]|JT[SU])[A-Z0-9]{5,20}\b"
)


def _bls_ids(question: str) -> list[str]:
    ids = _BLS_ID.findall(question)
    if not ids and re.search(r"\bbls\b|bureau of labor statistics|\bseries\b", question, re.I):
        ids = [
            token
            for token in re.findall(r"\b[A-Z][A-Z0-9]{7,24}\b", question)
            if any(char.isdigit() for char in token)
        ]
    return ids[:3]


def _bls(question: str) -> Route | None:
    lowered = question.lower()
    explicit = bool(re.search(r"\bbls\b|bureau of labor statistics", lowered))
    ids = _bls_ids(question)
    phrase = next(
        (
            (name, code)
            for name, code in _BLS_SERIES
            if re.search(rf"\b{re.escape(name)}\b", lowered)
        ),
        None,
    )
    if not (explicit or ids or phrase):
        return None
    if re.search(r"\bclaims\b", lowered):
        return None
    if phrase is None and not ids:
        return None
    codes = _country_codes(question)
    if codes and "US" not in codes:
        return None
    if re.search(r"euro\s*area|eurozone|european union", lowered) or re.search(
        r"\bEU\b", question
    ):
        return None
    period = _period(question)
    if not codes and not explicit and not ids:
        if period is None and not re.search(r"\bdata\b|\bstatistics\b|\brate\b", lowered):
            return None
        return Route(clarify="Which country's statistics? BLS publishes U.S. series.")
    if period is None:
        years = [date.today().year - 1, date.today().year]
    else:
        years = period.years()
    years = [year for year in years if 2000 <= year <= 2100]
    if not years:
        return Route(unsupported="BLS public API series begin in 2000.")
    start, end = years[0], years[-1]
    if end - start > 29:
        start = end - 29
    series = ids or [phrase[1] if phrase else ""]
    calls: list[RecordCall] = []
    for first in range(start, end + 1, 10):
        last = min(first + 9, end)
        calls.append(
            call(
                "bls",
                "series.observations",
                series_ids=cast(JsonValue, series),
                start_year=first,
                end_year=last,
            )
        )
    alternatives: list[RecordCall] = []
    if period and period.precision == "month":
        month = period.start.strftime("%B %Y")
        calls = [item.model_copy(update={"match_title": month}) for item in calls]
        if (
            len(series) == 1
            and series[0] in ARCHIVED_MONTHLY
            and period.start < date.today().replace(day=1)
            and not explicit
            and not re.search(r"\b(?:current|latest|revised|only)\b", lowered)
        ):
            alternatives.append(
                call(
                    "dbnomics",
                    "observations.get",
                    series_id=series[0],
                    month=period.start.strftime("%Y-%m"),
                )
            )
    label = ", ".join(series)
    window = str(start) if start == end else f"{start}-{end}"
    return Route(
        calls=calls[:3],
        alternatives=alternatives,
        scope=f"BLS series {label} ({window})",
    )


# --------------------------------------------------------------------- Eurostat


def _eurostat(question: str) -> Route | None:
    lowered = question.lower()
    explicit = "eurostat" in lowered
    debt = bool(re.search(r"government debt|public debt|sovereign debt|gross debt", lowered))
    inflation = bool(
        re.search(
            r"inflation|\bhicp\b|consumer prices|consumer price index|\bcpi\b|cost of living",
            lowered,
        )
    )
    codes = [code for code in _country_codes(question) if code in _EU]
    area = None
    if re.search(r"euro\s*area|eurozone", lowered):
        area = "EA20"
    elif re.search(r"\bEU\b|\bE\.U\.", question) or re.search(
        r"european union", lowered
    ):
        area = "EU27_2020"
    if not (explicit or ((codes or area) and (debt or inflation))):
        return None
    period = _period(question)
    calls: list[RecordCall] = []
    if debt and (codes or area):
        years = _years(period)
        if not years:
            return Route(clarify="Which year's government debt?")
        unit = None
        if _gdp_share(lowered):
            unit = "PC_GDP"
        elif re.search(r"\beuros?\b|\beur\b", lowered):
            unit = "MIO_EUR"
        elif "national currency" in lowered:
            unit = "MIO_NAC"
        geos = codes[:3] or ([area] if area else [])
        for year in years[-3:]:
            for geo in geos:
                filters = {"na_item": "GD", "sector": "S13"}
                if unit:
                    filters["unit"] = unit
                calls.append(
                    call(
                        "eurostat",
                        "macro.dataset",
                        dataset="gov_10dd_edpt1",
                        geo=_EUROSTAT_GEO.get(geo, geo),
                        time=str(year),
                        filters=cast(JsonValue, filters),
                    )
                )
    if inflation and (codes or area):
        years = _years(period, default=[date.today().year - 1])
        coicop = "CP00"
        if re.search(r"\bfood\b", lowered):
            coicop = "CP011"
        elif re.search(r"\bhousing\b|\brent\b", lowered):
            coicop = "CP04"
        elif re.search(r"\btransport\b", lowered):
            coicop = "CP07"
        countries = [_EUROSTAT_GEO.get(code, code) for code in codes[:5]]
        if not countries and area:
            countries = ["EA" if area == "EA20" else "EU"]
        for year in years[-3:]:
            calls.append(
                call(
                    "eurostat",
                    "cost_of_living.index",
                    countries=cast(JsonValue, countries),
                    year=year,
                    coicop=coicop,
                )
            )
    if not calls:
        if explicit and (debt or inflation):
            return Route(clarify="Which Eurostat dataset and country?")
        return None
    return Route(calls=calls[:3], scope="Eurostat European economic statistics")


# -------------------------------------------------------------------- World Bank

_WB_CODE = re.compile(r"\b([A-Z]{2,3}\.[A-Z0-9]{2,}(?:\.[A-Z0-9]{1,4}){0,3})\b")


# World Bank country codes (ISO 3166-1 alpha-2) for names the shared table above lacks.
# The World Bank accepts the code directly, so no other publisher's label is needed.
_WB_EXTRA_TEXT = (
    "afghanistan=AF|albania=AL|algeria=DZ|angola=AO|armenia=AM|azerbaijan=AZ|bahamas=BS|"
    "bahrain=BH|barbados=BB|belarus=BY|benin=BJ|bhutan=BT|bolivia=BO|"
    "bosnia and herzegovina=BA|bosnia=BA|botswana=BW|brunei=BN|burkina faso=BF|burundi=BI|"
    "cambodia=KH|cameroon=CM|cape verde=CV|cabo verde=CV|chad=TD|costa rica=CR|"
    "cote d'ivoire=CI|ivory coast=CI|cuba=CU|democratic republic of the congo=CD|"
    "dr congo=CD|djibouti=DJ|dominican republic=DO|ecuador=EC|el salvador=SV|eritrea=ER|"
    "eswatini=SZ|ethiopia=ET|fiji=FJ|gabon=GA|gambia=GM|georgia=GE|ghana=GH|guatemala=GT|"
    "guinea-bissau=GW|guinea=GN|guyana=GY|haiti=HT|honduras=HN|hong kong=HK|iceland=IS|"
    "iran=IR|iraq=IQ|jamaica=JM|jordan=JO|kazakhstan=KZ|kosovo=XK|kuwait=KW|kyrgyzstan=KG|"
    "laos=LA|lebanon=LB|lesotho=LS|liberia=LR|libya=LY|madagascar=MG|malawi=MW|maldives=MV|"
    "mali=ML|mauritania=MR|mauritius=MU|moldova=MD|mongolia=MN|montenegro=ME|morocco=MA|"
    "mozambique=MZ|myanmar=MM|namibia=NA|nepal=NP|nicaragua=NI|niger=NE|north korea=KP|"
    "north macedonia=MK|oman=OM|panama=PA|papua new guinea=PG|paraguay=PY|peru=PE|qatar=QA|"
    "rwanda=RW|senegal=SN|serbia=RS|sierra leone=SL|somalia=SO|south sudan=SS|sri lanka=LK|"
    "sudan=SD|suriname=SR|syria=SY|tajikistan=TJ|tanzania=TZ|togo=TG|"
    "trinidad and tobago=TT|tunisia=TN|turkmenistan=TM|uganda=UG|uruguay=UY|uzbekistan=UZ|"
    "venezuela=VE|yemen=YE|zambia=ZM|zimbabwe=ZW"
)
_WB_EXTRA_COUNTRIES = tuple(
    sorted(
        (tuple(part.split("=")) for part in _WB_EXTRA_TEXT.split("|")),
        key=lambda row: -len(row[0]),
    )
)


def _wb_country_codes(text: str) -> list[str]:
    """Countries the World Bank can be asked about, in the order the question names them."""
    hits = list(_country_mentions(text))
    for name, iso in _WB_EXTRA_COUNTRIES:
        for match in re.finditer(rf"(?<!\w){re.escape(name)}(?!\w)", text, re.I):
            hits.append((match.start(), match.end(), iso))
    hits.sort(key=lambda hit: (hit[0], -(hit[1] - hit[0])))
    kept: list[tuple[int, int, str]] = []
    for hit in hits:
        if not kept or hit[0] >= kept[-1][1]:
            kept.append(hit)
    codes: list[str] = []
    for _, _, iso in kept:
        if iso not in codes:
            codes.append(iso)
    return codes


def _wb_qualified(code: str, lowered: str) -> tuple[str | None, str]:
    """Apply the narrowing words in the question to the indicator they describe.

    Returns the published variant, the indicator itself when nothing narrows it, or
    no code and the reason, so the generic series is never answered for a narrower
    question such as a female or urban subset.
    """
    found = [name for name, pattern in _WB_QUALIFIERS.items() if re.search(pattern, lowered)]
    share = bool(_SHARE.search(lowered))
    if code == "SP.POP.TOTL" and share:
        if len(found) == 1 and found[0] in _WB_SHARE_VARIANTS:
            return _WB_SHARE_VARIANTS[found[0]], ""
        return None, (
            "Which share of the population (urban, rural, female or male)? The World "
            "Bank publishes those shares separately from the total."
        )
    if not found:
        return code, ""
    variants = _WB_VARIANTS.get(code, {})
    if len(found) == 1 and found[0] in variants:
        return variants[found[0]], ""
    return None, (
        f"No World Bank indicator for the {' and '.join(found)} subset of this measure was "
        "identified. Name the indicator or its code."
    )


def _worldbank(question: str) -> Route | None:
    lowered = question.lower()
    explicit = "world bank" in lowered
    code_match = _WB_CODE.search(question)
    indicator = next(
        (
            (name, code)
            for name, code in _WB_INDICATORS
            if re.search(rf"\b{re.escape(name)}\b", lowered)
        ),
        None,
    )
    if indicator is None and re.search(
        r"\blabou?r force\b.*\bunemployed\b|\bunemployed\b.*\blabou?r force\b", lowered
    ):
        indicator = ("unemployment", "SL.UEM.TOTL.ZS")
    if indicator is None and _PEOPLE_COUNT.search(question):
        indicator = ("population", "SP.POP.TOTL")
    if not (explicit or code_match or indicator):
        return None
    code = code_match[1] if code_match else (indicator[1] if indicator else None)
    if code is None:
        return None
    if not code_match and indicator:
        resolved, problem = _wb_qualified(indicator[1], lowered)
        if resolved is None:
            return Route(clarify=problem)
        code = resolved
        if code == "NY.GDP.MKTP.CD":
            # The default GDP series is a current-dollar level; a question about change
            # asks for the annual growth rate, and a constant-price level is not it.
            if re.search(r"\b(?:grow\w*|chang\w*|expan\w*|contract\w*)\b", lowered):
                code = "NY.GDP.MKTP.KD.ZG"
            elif re.search(r"\b(?:real|constant|inflation[- ]adjusted)\b", lowered):
                return Route(
                    clarify="The World Bank constant-price GDP level was not identified. "
                    "Name the indicator or its code, or ask for the annual growth rate."
                )
    codes = _wb_country_codes(question)
    aggregate = None
    # "the World Bank" names the publisher, not the world aggregate.
    if re.search(r"\bworld\b|\bglobal\b", re.sub(r"\bworld\s+bank\b", " ", lowered)):
        aggregate = "WLD"
    elif re.search(r"euro\s*area|eurozone", lowered):
        aggregate = "EMU"
    if not codes and aggregate is None:
        if _period(question) is None and not explicit and not code_match and not re.search(
            r"\bdata\b|\bstatistics\b|\bindicator\b|\bvalue\b|\bfigure\b", lowered
        ):
            return None
        return Route(clarify="Which country?")
    if code in {"GC.DOD.TOTL.GD.ZS"} and re.search(
        r"\b(dollars?|usd|euros?|eur|trillion|billion)\b", lowered
    ):
        return Route(
            unsupported=(
                "World Bank government debt is reported as a share of GDP, not in "
                "currency units."
            )
        )
    countries = codes[:3] or ([aggregate] if aggregate else [])
    years = set(re.findall(r"\b(?:19|20)\d{2}\b", question))
    if len(years) > 1:
        return Route(clarify="Choose a single reference year for this indicator.")
    year = int(next(iter(years))) if years else None
    calls = [
        call(
            "worldbank",
            "indicators.series",
            country=country,
            indicator=code.upper(),
            per_page=100,
            **({"year": year} if year else {}),
        )
        for country in countries
    ]
    return Route(calls=calls, scope=f"World Bank indicator {code.upper()}")


# ---------------------------------------------------------------------- Comtrade

_TRADE_NOISE = (
    "trade register", "trade registry", "company register", "business register",
    "commercial register", "register of companies", "trade name", "trade secret",
    "trade mark", "trademark", "trade show", "trade fair", "trade school",
    "trade union", "trade association", "trade mission", "trade policy",
    "trade agreement", "trade deal", "trade war", "trade embargo", "trade sanctions",
    "trade route", "trade license", "trade permit",
)


def _trade_flows(lowered: str) -> list[str]:
    flows: list[str] = []
    if re.search(r"\bimports?\b|\bimported\b|\bimporting\b", lowered):
        flows.append("M")
    if re.search(r"\bexports?\b|\bexported\b|\bexporting\b", lowered):
        flows.append("X")
    if not flows and re.search(
        r"trade deficit|trade surplus|trade balance|bilateral trade|trade flows?|"
        r"trade volume|trade value|trade data|trade statistics|\btrade\b",
        lowered,
    ):
        flows = ["M", "X"]
    return flows


def _comtrade(question: str) -> Route | None:
    lowered = question.lower()
    explicit = "comtrade" in lowered
    if any(noise in lowered for noise in _TRADE_NOISE):
        return None
    flows = _trade_flows(lowered)
    if not (explicit or flows):
        return None
    mentions = _country_participants(question)
    seen: set[str] = set()
    unique: list[tuple[int, int, str]] = []
    for hit in mentions:
        if hit[2] not in seen:
            seen.add(hit[2])
            unique.append(hit)
    mentions = unique
    directional = bool(
        re.search(r"\b(imports?|imported|importing|exports?|exported|exporting)\b", lowered)
    )
    if not directional and not explicit and not mentions:
        return None
    if not mentions:
        return Route(clarify="Which reporting country's trade?")
    period = _period(question)
    years = _years(period)
    if not years:
        return Route(clarify="Which year (UN Comtrade preview covers 2018 onward)?")
    if years[0] < 2018:
        return Route(unsupported="UN Comtrade public preview covers 2018 onward.")
    if years[-1] > 2030:
        return Route(unsupported="UN Comtrade public preview covers years through 2030.")
    reporter: int | None = None
    partner: int | None = 0
    if len(mentions) == 1:
        only = mentions[0]
        before = question[max(0, only[0] - 24) : only[0]].lower()
        if re.search(r"\bfrom\s+$", before) and "M" in flows and "X" not in flows:
            return Route(clarify="Which reporting country's imports?")
        if re.search(r"\bto\s+$", before) and "X" in flows and "M" not in flows:
            return Route(clarify="Which reporting country's exports?")
        reporter = _country_m49(only[2])
    else:
        first, second = mentions[0], mentions[1]
        before_second = question[max(0, second[0] - 9) : second[0]].lower()
        before_first = question[max(0, first[0] - 9) : first[0]].lower()
        from_second = bool(re.search(r"\bfrom\s+$", before_second))
        to_second = bool(re.search(r"\bto\s+$", before_second))
        from_first = bool(re.search(r"\bfrom\s+$", before_first))
        to_first = bool(re.search(r"\bto\s+$", before_first))
        if flows == ["M"] and from_second:
            reporter, partner = _country_m49(first[2]), _country_m49(second[2])
        elif flows == ["M"] and to_second:
            reporter, partner = _country_m49(second[2]), _country_m49(first[2])
        elif flows == ["X"] and to_second:
            reporter, partner = _country_m49(first[2]), _country_m49(second[2])
        elif flows == ["X"] and from_second:
            reporter, partner = _country_m49(second[2]), _country_m49(first[2])
        elif flows == ["M"] and from_first:
            reporter, partner = _country_m49(second[2]), _country_m49(first[2])
        elif flows == ["X"] and to_first:
            reporter, partner = _country_m49(second[2]), _country_m49(first[2])
        else:
            reporter, partner = _country_m49(first[2]), _country_m49(second[2])
    if reporter is None:
        return Route(clarify="Which reporting country's trade?")
    if partner is None:
        partner = 0
    cmd_code = "TOTAL"
    hs = re.search(
        r"\b(?:hs|h\.s\.)\s*(?:code|heading|chapter|tariff)?\s*[:#]?\s*(\d{2,6})\b",
        question,
        re.I,
    ) or re.search(r"\b(?:chapter|heading)\s+(\d{1,2})\b", question, re.I)
    if hs:
        cmd_code = hs[1].zfill(2)
    else:
        of_match = re.search(
            r"\b(?:imports?|exports?)\s+of\s+(?:the\s+)?(.{2,40}?)(?:\s+(?:from|to|into|in|during|for)\b|[,?.]|$)",
            question,
            re.I,
        )
        if of_match:
            product = of_match[1].strip().lower()
            if "services" in product:
                return Route(unsupported="UN Comtrade HS trade covers goods, not services.")
            if product in _HS_CHAPTERS:
                cmd_code = _HS_CHAPTERS[product]
            elif product not in {"goods", "merchandise", "products", "total"}:
                return Route(clarify="Which HS commodity code?")
    if len(flows) == 2:
        years = years[-1:]
    else:
        years = years[-3:]
    limit = _count(question) or 25
    calls = [
        call(
            "comtrade",
            "trade.preview",
            reporter_code=reporter,
            year=year,
            flow=flow,
            cmd_code=cmd_code,
            partner_code=partner,
            max_records=min(100, limit),
        )
        for year in years
        for flow in flows
    ]
    label = "imports and exports" if len(flows) == 2 else (
        "imports" if flows[0] == "M" else "exports"
    )
    window = str(years[0]) if len(years) == 1 else f"{years[0]}-{years[-1]}"
    return Route(
        calls=calls[:3],
        limit=_count(question),
        scope=f"UN Comtrade goods {label} ({window})",
    )


# ------------------------------------------------------------------ exchange rates

_FX_CUE = re.compile(
    r"\b(exchange|converted?|conversion|forex|worth|against)\b|rate of exchange", re.I
)
# The currency whose quantity the question asks for is the quote; the currency
# being converted is the base.  "How many euros did a US dollar buy?" prices the
# dollar in euros, so the dollar is the base wherever the words sit, and the same
# reading serves the inverse question.  Direction comes from the sentence, never
# from which unit looks bigger or more familiar.
_HOW_MANY = re.compile(r"\bhow\s+(?:many|much)\b", re.I)
_SLOT_END = re.compile(
    r"\b(?:did|do|does|is|are|was|were|would|will|can|could|should|shall|may|might|"
    r"has|have|had|buys?|bought|costs?|fetches?|gets?|got|brings?|brought|"
    r"purchases?|purchased|equals?|equalled|equaled|converts?|converted)\b",
    re.I,
)
# "dollars per euro" names the quote first and the base after "per".
_PER_PAIR = re.compile(
    r"[\s,]*(?:(?:one|a|an|the|single|1)\s+)?per\s+(?:(?:one|a|an|the|single|1)\s+)?",
    re.I,
)
# Neither currency is described as the one converted, so the order is not a meaning.
_SYMMETRIC = re.compile(r"\b(?:vs|versus|compared\s+(?:to|with))\b", re.I)
_AMOUNT_BEFORE = re.compile(r"\d[\d,]*(?:\.\d+)?\s*[$€£¥]?\s*$")


def _amount_before(question: str, hit: tuple[int, int, str]) -> bool:
    """True when a stated amount sits immediately before this currency."""
    if _AMOUNT_BEFORE.search(question[max(0, hit[0] - 16) : hit[0]]):
        return True
    if question[hit[0] : hit[1]] in _CURRENCY_SYMBOLS:
        return bool(re.match(r"\s*\d", question[hit[1] : hit[1] + 16]))
    return False


def _requested_quote(
    question: str, mentions: list[tuple[int, int, str]]
) -> tuple[tuple[int, int, str] | None, re.Match[str] | None]:
    """The currency named in "how many/much ...": the one whose quantity is asked."""
    asked = _HOW_MANY.search(question)
    if asked is None:
        return None, None
    end = len(question)
    if stop := _SLOT_END.search(question, asked.end()):
        end = stop.start()
    for hit in mentions:
        if asked.end() <= hit[0] and hit[1] <= end:
            return hit, asked
    return None, asked


def _per_pair(question: str, mentions: list[tuple[int, int, str]]) -> tuple[str, str] | None:
    """A stated "X per Y" names the quote first and the base after "per"."""
    for left, right in zip(mentions, mentions[1:], strict=False):
        if left[2] != right[2] and _PER_PAIR.fullmatch(question[left[1] : right[0]]):
            return right[2], left[2]
    return None


def _converted_base(
    mentions: list[tuple[int, int, str]],
    quote: tuple[int, int, str],
    asked: re.Match[str],
) -> tuple[int, int, str] | None:
    """The other currency, preferring the one named after the asked-about one."""
    others = [hit for hit in mentions if hit[2] != quote[2]]
    after = [hit for hit in others if hit[0] >= quote[1]]
    before = [hit for hit in others if hit[1] <= asked.start()]
    pool = after or before or others
    return pool[0] if pool else None


# A question can ask for one dated value at the end of a longer period.
_POINT_IN_TIME = re.compile(
    r"(?:\bclose|\bend)\s+of\b|\bat\s+the\s+(?:close|end)\b|\bas\s+of\b|"
    r"\b(?:final|last)\s+(?:trading\s+)?(?:day|business\s+day|rate)\b|\bby\s+the\s+end\b",
    re.I,
)


def _fx(question: str) -> Route | None:
    lowered = question.lower()
    pair = re.search(r"\b([A-Z]{3})\s*[/-]\s*([A-Z]{3})\b", question) or re.search(
        r"\b([A-Z]{3})([A-Z]{3})\b", question
    )
    base: str | None = None
    quote: str | None = None
    if pair and pair[1] in _CURRENCY_CODES and pair[2] in _CURRENCY_CODES:
        base, quote = pair[1], pair[2]
    else:
        mentions = _currency_mentions(question)
        if not mentions:
            if re.search(r"exchange rate|currency conversion|forex", lowered):
                return Route(clarify="Which currency pair?")
            return None
        if len(mentions) == 1 and re.search(r"\bconvert\b", lowered):
            return Route(clarify="Which two currencies and reference date should I use?")
        if len(mentions) < 2 and not _FX_CUE.search(lowered):
            return None
        # "What were those exports worth, in US dollars?" reports a trade value
        # recorded in dollars; it is not a request for the dollar's own rate.
        if (
            len({hit[2] for hit in mentions}) == 1
            and _trade_flows(lowered)
            and _country_participants(question)
            and not re.search(r"exchange rate|currency conversion|forex", lowered)
        ):
            return None
        first = mentions[0]
        second = next((hit for hit in mentions[1:] if hit[2] != first[2]), None)
        requested, asked = _requested_quote(question, mentions)
        converted = (
            _converted_base(mentions, requested, asked)
            if requested is not None and asked is not None
            else None
        )
        per = _per_pair(question, mentions)
        if per is not None:
            base, quote = per
        elif requested is not None and converted is not None:
            base, quote = converted[2], requested[2]
        elif second is not None:
            amount_first = _amount_before(question, first)
            if _amount_before(question, second) and not amount_first:
                base, quote = second[2], first[2]
            else:
                base, quote = first[2], second[2]
        else:
            base = first[2]
        if (
            quote is not None
            and second is not None
            and per is None
            and converted is None
            and not _amount_before(question, first)
            and not _amount_before(question, second)
            and (
                _SYMMETRIC.search(lowered[first[1] : second[0]])
                or (
                    re.search(r"\bbetween\s+(?:the\s+)?$", lowered[: first[0]])
                    and re.search(r"\band\b", lowered[first[1] : second[0]])
                )
            )
        ):
            return Route(
                clarify=f"Should I return {quote} per {base}, "
                f"or how many {base} per {quote}?"
            )
    if base is None:
        return None
    period = _period(question)
    symbols = [quote] if quote else []
    if period is None or _latest(question):
        return Route(
            calls=[
                call("frankfurter", "rates.latest", base=base, symbols=cast(JsonValue, symbols))
            ],
            scope=f"{base}/{quote} reference exchange rate" if quote else f"{base} reference rates",
        )
    if period.start > date.today():
        return Route(unsupported="Frankfurter publishes reference rates for past dates only.")
    if period.start < date(1999, 1, 4):
        return Route(unsupported="Frankfurter daily reference rates begin on 1999-01-04.")
    if (period.end - period.start).days > 366:
        return Route(unsupported="Frankfurter date ranges are limited to 366 days.")
    # A month, quarter or year with an end-of-period cue selects that day's rate,
    # so the selected row is the published value for the date asked about.
    anchor = period.start
    end_date = period.end
    if period.precision in ("month", "quarter", "year") and _POINT_IN_TIME.search(question):
        anchor = end_date = period.end
    alternatives: list[RecordCall] = []
    if anchor == end_date and anchor.weekday() >= 5:
        alternatives = [
            call(
                "frankfurter",
                "rates.range",
                start_date=(anchor - timedelta(days=3)).isoformat(),
                end_date=(anchor + timedelta(days=1)).isoformat(),
                base=base,
                symbols=cast(JsonValue, symbols),
            )
        ]
    return Route(
        calls=[
            call(
                "frankfurter",
                "rates.range",
                start_date=anchor.isoformat(),
                end_date=end_date.isoformat(),
                base=base,
                symbols=cast(JsonValue, symbols),
            )
        ],
        alternatives=alternatives,
        scope=f"{base}/{quote} reference exchange rates" if quote else f"{base} reference rates",
    )


# ------------------------------------------------------------------------ router

_ADVICE = re.compile(
    r"\b(should (?:i|we)|good (?:time|idea) to (?:buy|sell|invest)|good investment|"
    r"worth investing|buy or sell|"
    r"price target|stock picks?|best (?:stocks?|funds?|crypto)|will .{0,40} "
    r"(?:go up|rise|fall|drop|crash)|market forecast)\b",
    re.I,
)
_MARKET = re.compile(
    r"\b(stocks?|shares?|invest\w*|crypto\w*|bitcoin|ethereum|portfolio|etf|fund|"
    r"markets?|gold|bonds?|recession|inflation|dollar|euro|currency|forex)\b",
    re.I,
)


def interpret(question: str) -> Route | None:
    """Return a route for a finance task, or None when the question is elsewhere."""
    text = question.strip()
    if not text or "://" in text:
        return None
    if re.search(r"\b(?:legal[- ]entity identifier|lei|siren|cnpj|VAT number)\b", text, re.I):
        return None
    if _ADVICE.search(text) and _MARKET.search(text):
        return Route(
            unsupported="Pergamon does not provide investment advice or market predictions."
        )
    explicit = (
        (r"fdic", _fdic),
        (r"treasury", _treasury),
        (r"bureau of labor statistics|\bbls\b", _bls),
        (r"eurostat", _eurostat),
        (r"world bank", _worldbank),
        (r"comtrade", _comtrade),
    )
    lowered = text.lower()
    for pattern, handler in explicit:
        if re.search(pattern, lowered):
            route = handler(text)
            if route is not None:
                return route
    for handler in (_fdic, _treasury, _fx, _bls, _eurostat, _worldbank, _comtrade):
        route = handler(text)
        if route is not None:
            return route
    return None


__all__ = ["interpret"]
