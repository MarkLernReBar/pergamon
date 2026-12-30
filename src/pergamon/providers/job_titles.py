"""Turn a typed job title into a standard occupation, from the O*NET database.

The National Center for O*NET Development posts the database as plain CSV files under a new folder
name for each release. The database page names the current folder. Only the files a question needs
are read, and they stay in memory for a day. Typed titles are matched here and never sent anywhere.

The database links many titles to several occupations, and a few links look odd to a salesperson.
Demand Generation Manager is listed under hydroelectric plants. So a short list of function words
is read from the typed title, and a match in another function is reported as unclear.
"""

from __future__ import annotations

import asyncio
import csv
import io
import re
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from difflib import get_close_matches
from itertools import pairwise
from typing import Any, Literal, cast, get_args

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.primitives import Entity, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import Memory, free_memory, read_file

_HOSTS = ("www.onetcenter.org",)
_SITE = "https://www.onetcenter.org"
_PAGE = f"{_SITE}/database.html"
_FOLDER = re.compile(r"/dl_files/database/db_(\d+)_(\d+)_csv/occupation_data\.csv")
_MAX_FILE_BYTES = 30_000_000
_CODE, _TITLE = "O*NET-SOC Code", "Title"
_ONET_CODE = re.compile(r"\d\d-\d{4}\.\d\d")
_FILES: dict[str, tuple[str, ...]] = {
    "occupation_data": (_CODE, _TITLE, "Description"),
    "job_titles": (_CODE, _TITLE, "Job Title", "Short Title", "Source(s)"),
    "sample_of_reported_titles": (_CODE, "Reported Job Title", "Shown in My Next Move"),
    "software_skills": (
        *(_CODE, _TITLE, "Workplace Example", "Element ID", "Element Name"),
        *("Hot Technology", "In Demand"),
    ),
    "task_statements": (
        *(_CODE, "Task ID", "Task", "Task Type", "Incumbents Responding", "Date"),
        "Domain Source",
    ),
    "job_zones": (_CODE, "Job Zone", "Date", "Domain Source"),
    "job_zone_reference": (
        *("Job Zone", "Name", "Experience", "Education", "Job Training", "Examples"),
        "SVP Range",
    ),
}
_LICENSE = (
    "Creative Commons Attribution 4.0 International License (CC BY 4.0). Credit the O*NET Database "
    "with its version number and the U.S. Department of Labor, Employment and Training "
    "Administration, link to the license and say where changes were made. License page: "
    "https://www.onetcenter.org/license_db.html"
)
# The wording the license page asks for when information was edited or added to.
_CREDIT = (
    "This page includes information from the O*NET {release} Database by the U.S. Department of "
    "Labor, Employment and Training Administration (USDOL/ETA). Used under the CC BY 4.0 license. "
    "O*NET® is a trademark of USDOL/ETA. Pergamon has modified all or some of this information. "
    "USDOL/ETA has not approved, endorsed, or tested these modifications."
)
# Codes explained on the Job Titles page of the data dictionary.
_SOURCES = {
    "01": "Professional associations",
    "02": "Workers and occupational experts",
    "03": "Occupational Code Assignment",
    "04": "SOC index",
    "07": "Government agencies",
    "08": "O*NET Center",
    "09": "User input",
    "10": "Employer job postings",
}
# The major groups of the 2018 Standard Occupational Classification (SOC).
_FAMILIES = {
    "11": "Management",
    "13": "Business and Financial Operations",
    "15": "Computer and Mathematical",
    "17": "Architecture and Engineering",
    "19": "Life, Physical, and Social Science",
    "21": "Community and Social Service",
    "23": "Legal",
    "25": "Educational Instruction and Library",
    "27": "Arts, Design, Entertainment, Sports, and Media",
    "29": "Healthcare Practitioners and Technical",
    "31": "Healthcare Support",
    "33": "Protective Service",
    "35": "Food Preparation and Serving Related",
    "37": "Building and Grounds Cleaning and Maintenance",
    "39": "Personal Care and Service",
    "41": "Sales and Related",
    "43": "Office and Administrative Support",
    "45": "Farming, Fishing, and Forestry",
    "47": "Construction and Extraction",
    "49": "Installation, Maintenance, and Repair",
    "51": "Production",
    "53": "Transportation and Material Moving",
    "55": "Military Specific",
}
Function = Literal[
    "Executive",
    "Sales",
    "Marketing",
    "Customer service",
    "Finance",
    "Human resources",
    "Software and IT",
    "Data and analytics",
    "Engineering",
    "Operations",
    "Procurement",
    "Supply chain",
    "Legal and compliance",
    "Administration",
    "Facilities and security",
    "Research",
    "Design and media",
    "Education",
    "Healthcare",
    "Community service",
    "Hospitality and personal service",
    "Farming",
    "Construction",
    "Maintenance and repair",
    "Production",
    "Transportation",
    "Military",
    "Other management",
    "Other business",
]
_TECHNICAL = frozenset({"Software and IT", "Data and analytics", "Engineering"})
# Pergamon's own grouping for lead routing. The longest code that fits wins.
_FUNCTIONS: dict[Function, str] = {
    "Executive": "11-1011",
    "Sales": "11-2022 41",
    "Marketing": "11-20 13-1121 13-1161 27-3031",
    "Customer service": "43-4051",
    "Finance": "11-3031 13-20 43-30 43-404",
    "Human resources": "11-3111 11-3121 11-3131 13-1071 13-1075 13-1141 13-1151 43-4161",
    "Software and IT": "11-3021 15",
    "Data and analytics": "15-20",
    "Engineering": "11-9041 17",
    "Operations": "11-1021 13-1082 13-1111",
    "Procurement": "11-3061 13-102 43-3061",
    "Supply chain": "11-3071 13-1081 43-50",
    "Legal and compliance": "11-9199.01 11-9199.02 13-1041 23",
    "Administration": "11-3012 43",
    "Facilities and security": "11-3013 11-9199.08 33 37",
    "Research": "11-9121 19",
    "Design and media": "27",
    "Education": "11-903 25",
    "Healthcare": "11-9111 29 31",
    "Community service": "11-9151 21",
    "Hospitality and personal service": "11-9051 11-907 11-9081 11-9179 35 39",
    "Farming": "11-9013 45",
    "Construction": "11-9021 47",
    "Maintenance and repair": "49",
    "Production": "11-3051 51",
    "Transportation": "53",
    "Military": "55",
    "Other management": "11 11-2033",
    "Other business": "13",
}
_FUNCTION_OF = {code: name for name, codes in _FUNCTIONS.items() for code in codes.split()}
# Function words read from a typed title. A title may hold several.
_FUNCTION_WORDS: tuple[tuple[Function, re.Pattern[str]], ...] = tuple(
    (name, re.compile(rf"\b(?:{words})"))
    for name, words in cast(
        "dict[Function, str]",
        {
            "Sales": r"(?:pre)?sales\b|selling|revenue |account executive|account manager|"
            r"business develop",
            "Marketing": r"market(?:ing|er)|(?:demand|lead) gen|brand\b|growth|seo\b|advertising|"
            r"communications|public relations|public information",
            "Customer service": r"customer (?:success|support|service|experience|care)",
            "Finance": r"financ|account(?:ing|ant)|controller|comptroller|treasurer|payroll\b|"
            r"tax\b|audit|bookkeep|payable|receivable",
            "Human resources": r"human resources|people\b|talent|recruit",
            "Software and IT": r"software|(?<!business )developer|devops|cyber|cloud|network|"
            r"(?<!public )information (?:technology|security|systems|officer)|"
            r"technology officer|technical officer|full ?stack",
            "Data and analytics": r"data |analytics|statistic|machine learning|"
            r"artificial intelligence|ai\b|business intelligence",
            "Engineering": r"(?<!software )(?<!devops )engineer",
            "Operations": r"operati(?:ons|ng officer)",
            "Procurement": r"procurement|purchasing|sourcing|buyer",
            "Supply chain": r"supply chain|logistics|warehouse",
            "Legal and compliance": r"legal|counsel\b|attorney|lawyer|compliance",
        },
    ).items()
)
# The same words in another trade. They are left out before the function words are read.
_OTHER_TRADES = re.compile(
    r".*\b(?:teacher|professor|faculty)\b.*|"
    r"\b(?:(?:air|aircraft|approach|attack|document|flight|gas|intercept|inventory|linen|logic|"
    r"materials?|pest|pressure|print|process|quality|route|sound|stock|tower|traffic|vehicle|weed) "
    r"controller|"
    r"(?:career|clothing|content|courses?|courseware|curriculum|economic|estate|film|job|land|"
    r"photograph|print|product|property|training|workforce) developer|"
    r"(?:cod(?:e|ing)|energy|night|quality|safety) audit|"
    r"(?:audio|boat|broadcast|crane|flight|locomotive|operating|railroad|recording|sound|"
    r"stationary|train) engineer|"
    r"talent(?:ed| agent| booker| scout)|internal revenue|revenue (?:cycle|accountant)|"
    r"communications (?:dispatch|equipment|line|operator|tech|tower)|"
    r"data (?:center|entry)|(?<=data )warehouse)"
)
# Work for a department. An assistant or a clerk in it is listed under Administration.
_HELPERS = re.compile(r"\b(?:assistant|secretary|clerk)\b")
# Lead is a rank, but not in lead generation or where it is the metal.
_AFTER_LEAD = frozenset(
    "generation based paint abatement burner furnace ingot miner oxide refiner".split()
)
# Seniority words read from a typed title, highest first.
_LEVELS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (name, re.compile(words))
    for name, words in {
        "owner": r"\b(?:co ?)?founder\b|\bproprietor\b|\bmanaging partner\b|"
        r"(?<!product )(?<!process )(?<!data )(?<!service )(?<!system )\b(?:co ?)?owner\b",
        "c_level": r"\bchief\b.*\bofficer\b|(?<!vice )\bpresident\b|"
        r"\bc(?:eo|fo|oo|to|io|iso|mo|ro|po|hro|co|do|so|ao|lo)\b",
        "vp": r"\bvice president\b",
        "head": r"\bhead of\b|\bhead$",
        "director": r"\bdirector\b",
        "manager": r"\bmanager\b|\bsupervisor\b",
        "lead": rf"\blead(?:er)?\b(?! (?:{'|'.join(sorted(_AFTER_LEAD))})\b)|"
        r"(?<!vice )\bprincipal\b(?=.)",
        "senior": r"\bsenior\b",
        "entry": r"\bjunior\b|\bintern\b|\btrainee\b|\bapprentice\b|\bentry level\b",
    }.items()
)
_BOSSES = re.compile(
    "|".join(
        words.pattern
        for level, words in _LEVELS
        if level in ("owner", "c_level", "vp", "head", "director")
    )
)
# Written the same way on both sides, so VP Sales meets Sales Vice President.
_SHORT = dict(
    pair.split("=")
    for pair in (
        "vp=vice president,svp=senior vice president,sr=senior,jr=junior,"
        "evp=executive vice president,avp=assistant vice president,snr=senior,"
        "hr=human resources,it=information technology,ops=operations,mgr=manager,"
        "dir=director,rep=representative,exec=executive,mktg=marketing,acct=account,"
        "accts=accounts,asst=assistant,assoc=associate,engr=engineer,"
        "bd=business development,pr=public relations,qa=quality assurance,"
        "cofounder=co founder,biz=business,revops=revenue operations,ecommerce=e commerce,"
        "natl=national,mgmt=management,svc=service,intl=international"
    ).split(",")
)
# Short forms salespeople type. The database gives some of them another meaning, so the short form
# is looked up as well. CMO is also a continuous mining operator.
_ACRONYMS = dict(
    pair.split("=")
    for pair in (
        "sdr=sales development representative,ae=account executive,"
        "bdr=business development representative,csm=customer success manager,"
        "cro=chief revenue officer,cmo=chief marketing officer,"
        "cto=chief technology officer,cio=chief information officer,"
        "cfo=chief financial officer,coo=chief operating officer,"
        "ceo=chief executive officer,ciso=chief information security officer,"
        "chro=chief human resources officer,hrbp=human resources business partner,"
        "gm=general manager"
    ).split(",")
)
_UNCLEAR_CHIEFS = frozenset({"cao", "cco", "cdo", "clo", "cpo", "cso"})
_FILLERS = frozenset("a an and at for in of on the to with".split())
_LEVEL_WORDS = frozenset(
    "senior junior deputy interim acting entry level i ii iii iv v 1 2 3 4 5".split()
)
_LEVEL_FIRST = frozenset({"lead", "associate", "principal", "staff", "assistant"})
_LEADERS = frozenset({"manager", "director", "head", "lead", "leader"})
# A title made only of these names a rank and no kind of work.
_RANK_ONLY = (
    _LEADERS
    | _LEVEL_WORDS
    | frozenset({"associate", "principal", "staff"})
    | frozenset(
        "vice president executive owner founder co partner chief officer managing business small "
        "supervisor".split()
    )
)
_SOFTWARE_FILLERS = frozenset({"software", "app", "application", "tool", "the", "com", "inc"})
_BROAD_WORD_LIMIT = 10
_LEAST_USES = 20
_NOT_FROM_DATABASE = (
    "Seniority and function words are read from the title as typed, not from the O*NET database. "
    "Manager can mean a person who manages accounts or projects rather than people."
)
_BASE_NOTE = (
    "job_family is the name of the SOC major group. function is a Pergamon grouping of SOC codes "
    "and is not part of the O*NET database."
)
_MATCH_NOTE = (
    "The titles come from U.S. sources and are in English. ESCO, the European list of occupations, "
    "is not included."
)
_SOFTWARE_NOTE = (
    "A listed product is one that people in the occupation may use. The database does not say how "
    "many use it or at which companies. in_demand means employers often ask for it in job postings "
    "for that occupation. hot_technology means employers often ask for it across all jobs."
)

How = Literal[
    "occupation_title",
    "job_title",
    "same_words",
    "level_words_aside",
    "read_as_manager",
    "longer_title",
    "part_of_typed_title",
    "other_short_form",
]
_HOWS: tuple[How, ...] = get_args(How)
_FIRM: tuple[How, ...] = _HOWS[:4]
_HOW_NOTES: dict[How, str] = {
    "read_as_manager": "A leader word such as VP, Head or Director was read as manager.",
    "longer_title": "Longer titles in the database hold all the typed words.",
    "part_of_typed_title": "Only part of the typed title was found.",
    "other_short_form": "The database also uses the typed short form for another job.",
}


class TitlesMatch(BaseModel, extra="forbid", str_strip_whitespace=True):
    titles: list[str] = Field(
        min_length=1,
        max_length=100,
        description=(
            "Job titles as people write them, such as VP Sales, Sr. Software Engineer II or "
            "Head of People. Leave out names of people. Up to 100 at once."
        ),
    )
    limit: int = Field(
        default=5, ge=1, le=50, description="How many candidate occupations to show per title."
    )

    @field_validator("titles", mode="before")
    @classmethod
    def _one_title(cls, value: object) -> object:
        return [value] if isinstance(value, str) else value

    @field_validator("titles")
    @classmethod
    def _short_titles(cls, value: list[str]) -> list[str]:
        if any(not 1 <= len(title.strip()) <= 200 for title in value):
            raise ValueError("Each title needs 1 to 200 characters")
        return [title.strip() for title in value]


class OccupationGet(BaseModel, extra="forbid", str_strip_whitespace=True):
    occupation: str = Field(
        min_length=2,
        max_length=200,
        description=(
            "An occupation code such as 11-2022.00 or 11-2022, or a job title such as Sales "
            "Manager. A title that fits several occupations returns the choices."
        ),
    )
    include: list[Literal["titles", "tasks", "software"]] = Field(
        default=["titles", "tasks", "software"],
        max_length=3,
        description="Which lists to return beside the description and job zone.",
    )
    limit: int = Field(default=25, ge=1, le=1000, description="How many rows to show per list.")
    offset: int = Field(
        default=0, ge=0, le=10_000, description="How many rows of each list to skip."
    )


class TechnologyOccupations(BaseModel, extra="forbid", str_strip_whitespace=True):
    product: str | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        description="A software product or maker, such as Salesforce, HubSpot, QuickBooks or C++.",
    )
    category: str | None = Field(
        default=None,
        min_length=2,
        max_length=100,
        description="Words from a kind of software, such as CRM, accounting or video conferencing.",
    )
    function: Function | None = Field(
        default=None, description="Only occupations in this function, such as Sales or Finance."
    )
    in_demand: bool = Field(
        default=False,
        description="true for occupations whose employers often ask for the product in postings.",
    )
    limit: int = Field(default=25, ge=1, le=500, description="How many occupations to return.")
    offset: int = Field(default=0, ge=0, le=10_000, description="How many occupations to skip.")

    @model_validator(mode="after")
    def _some(self) -> TechnologyOccupations:
        if not self.product and not self.category:
            raise ValueError("Give a product, a category or both")
        return self


Row = dict[str, str]
# A code may come with a label, or lose its last zero in a spreadsheet.
_CODES = re.compile(r"(?<!\d)(\d\d)[- ]?(\d{4})(\.\d\d?|\d\d)?(?!\d)")


@dataclass(frozen=True, slots=True)
class _File:
    rows: list[Row]
    url: str
    posted: str | None


@dataclass(frozen=True, slots=True)
class _Listed:
    """One title the database links to one occupation."""

    code: str
    title: str
    short: str | None
    sources: tuple[str, ...]
    common: bool = False
    shown: bool = False
    own: bool = False  # The name of the occupation itself.


@dataclass(frozen=True, slots=True)
class _Titles:
    occupations: dict[str, Row]
    listed: list[_Listed]
    spelled: dict[str, list[int]]
    same: dict[frozenset[str], list[int]]
    core: dict[frozenset[str], list[int]]
    leader: dict[frozenset[str], list[int]]
    words: Counter[str]
    files: tuple[_File, ...]


@dataclass(slots=True)
class _Hit:
    code: str
    how: How
    title: str
    common: bool = False
    sources: tuple[str, ...] = ()
    unused: tuple[str, ...] = ()
    own: bool = False

    @property
    def named(self) -> bool:
        """The whole typed title is the name of this occupation."""
        return self.own and self.how in (*_FIRM, "read_as_manager")


def _fold(value: str) -> str:
    plain = unicodedata.normalize("NFKD", value.casefold())
    plain = "".join(c for c in plain if not unicodedata.combining(c))
    return re.sub(r"['\u2019`.]", "", plain)


def _plain(value: str) -> list[str]:
    """Words in lower case with common short forms written out."""
    text = re.sub(r"\b(demand|lead) gen\b", r"\1 generation", _fold(value))
    words = re.findall(r"[^\W_]+", text)
    return [part for word in words for part in _SHORT.get(word, word).split()]


def _single(word: str) -> str:
    # Short forms such as CDOS end in an s of their own.
    if len(word) < 5 or word == "sales" or word.endswith(("ss", "us", "is")):
        return word
    return word[:-3] + "y" if word.endswith("ies") else word.removesuffix("s")


def _tokens(value: str) -> list[str]:
    return [_single(word) for word in _plain(value) if word not in _FILLERS]


def _core(tokens: Sequence[str]) -> list[str]:
    """Without words such as Senior or II."""
    kept = [word for word in tokens if word not in _LEVEL_WORDS]
    while len(kept) > 1 and kept[0] in _LEVEL_FIRST and kept[1] not in _AFTER_LEAD:
        kept = kept[1:]
    return kept


def _leader(tokens: Sequence[str]) -> frozenset[str]:
    """Any leader, such as VP Marketing or Head of Marketing, becomes manager."""
    core = _core(tokens)
    words = set(core)
    leaders = _LEADERS - {a for a, b in pairwise(core) if a == "lead" and b in _AFTER_LEAD}
    for pair in ({"vice", "president"}, {"chief", "officer"}):
        if pair <= words:
            words = words - pair - {"executive"} | {"manager"}
    return frozenset(words - leaders | ({"manager"} if words & leaders else set()))


def _function(code: str) -> str:
    for end in range(len(code), 1, -1):
        if code[:end] in _FUNCTION_OF:
            return _FUNCTION_OF[code[:end]]
    return "Other"


def _facts(row: Row) -> dict[str, JsonValue]:
    code = row[_CODE]
    return {
        "onet_code": code,
        "soc_code": code[:7],
        "occupation": row[_TITLE],
        "job_family": _FAMILIES.get(code[:2]),
        "function": _function(code),
    }


def _link(code: str) -> str:
    return f"https://www.onetonline.org/link/summary/{code}"


def _read_title(words: str) -> dict[str, JsonValue]:
    """Seniority and function words in a typed title. The boss in Assistant to the CEO is not it."""
    own = words.split(" to ")[0]
    helper = own.endswith((" assistant", " secretary"))
    level, found = next(
        ((name, m[0]) for name, words_ in _LEVELS if (m := words_.search(own)) and not helper),
        (None, None),
    )
    work = _OTHER_TRADES.sub(" ", f"{own} ")
    functions = [name for name, words_ in _FUNCTION_WORDS if words_.search(work)]
    return {"seniority": level, "seniority_words": found, "functions": [*functions]}


def _index_titles(files: Sequence[_File]) -> _Titles:
    occupations = {row[_CODE]: row for row in files[0].rows}
    common = {
        (row[_CODE], row["Reported Job Title"]): row["Shown in My Next Move"] == "Y"
        for row in files[2].rows
    }
    listed: list[_Listed] = []
    maps: tuple[defaultdict[Any, list[int]], ...] = tuple(defaultdict(list) for _ in range(4))
    words: Counter[str] = Counter()

    def add(new: _Listed, spellings: set[str]) -> None:
        listed.append(new)
        number = len(listed) - 1
        for spelling in spellings:
            if tokens := _tokens(spelling):
                words.update(tokens)
                keys = ("".join(tokens), frozenset(tokens), frozenset(_core(tokens)))
                for kept, each in zip(maps, (*keys, _leader(tokens)), strict=True):
                    if each and (not kept[each] or kept[each][-1] != number):
                        kept[each].append(number)

    for code, row in occupations.items():
        add(_Listed(code, row[_TITLE], None, (), own=True), {row[_TITLE]})
    for row in files[1].rows:
        code, title, short = row[_CODE], row["Job Title"], row["Short Title"]
        if code not in occupations:
            raise UpstreamError("The O*NET job titles file names an occupation that is not listed")
        spellings = {title, title.split("(")[0], short}
        if short:  # HR VP (Human Resources Vice President) holds both forms.
            spellings.update(re.findall(r"\(([^()]*)\)", title))
        key = (code, title)
        sources = tuple(re.findall(r"\w+", row["Source(s)"]))
        shown = common.get(key, False)
        add(_Listed(code, title, short or None, sources, key in common, shown), spellings)
    return _Titles(
        occupations=occupations,
        listed=listed,
        spelled=dict(maps[0]),
        same=dict(maps[1]),
        core=dict(maps[2]),
        leader=dict(maps[3]),
        words=words,
        files=tuple(files),
    )


def _hits(
    index: _Titles, numbers: Iterable[int], how: How, unused: Sequence[str] = ()
) -> list[_Hit]:
    found = []
    for row in (index.listed[i] for i in numbers):
        kind: How = "occupation_title" if row.own and how == "job_title" else how
        hit = _Hit(row.code, kind, row.title, row.common, row.sources, tuple(unused), row.own)
        found.append(hit)
    return found


def _firm(index: _Titles, tokens: Sequence[str]) -> list[_Hit]:
    """Occupations whose own name or listed title has the same words."""
    if not tokens:
        return []
    spelled, words = "".join(tokens), frozenset(tokens)
    found = _hits(index, index.spelled.get(spelled, ()), "job_title")
    found += _hits(index, index.same.get(words, ()), "same_words")
    core = index.core.get(frozenset(_core(tokens)), ())
    return found or _hits(index, core, "level_words_aside")


def _loose(index: _Titles, tokens: Sequence[str]) -> list[_Hit]:
    words = _leader(tokens)
    if found := index.leader.get(words):
        return _hits(index, found, "read_as_manager")
    longer = [key for key in index.leader if words < key]
    if longer:
        numbers = [i for key in longer for i in index.leader[key]]
        return _hits(index, numbers, "longer_title")
    inside = [key for key in index.leader if key < words and len(key) > 1 and not key <= _RANK_ONLY]
    inside = [key for key in inside if not any(key < other for other in inside)]
    return [
        hit
        for key in inside
        for hit in _hits(
            index,
            index.leader[key],
            "part_of_typed_title",
            [word for word in dict.fromkeys(tokens) if word in words - key],
        )
    ]


def _respell(index: _Titles, tokens: Sequence[str]) -> list[str]:
    """Fix a slip such as Enginer. Only words that many titles use count, so Prompt stays."""
    fixed = []
    for word in tokens:
        if len(word) > 4 and word not in index.words:
            near = [
                other
                for other, uses in index.words.items()
                if uses >= _LEAST_USES and other[0] == word[0] and abs(len(other) - len(word)) < 3
            ]
            word = (get_close_matches(word, near, n=1, cutoff=0.85) or [word])[0]
        fixed.append(word)
    return fixed


def _without_boss(title: str) -> str:
    """Executive Assistant, for Executive Assistant to the CEO or Executive Assistant, CEO."""
    parts = re.match(
        r"(.*?\b(?:assistant|asst\.?|secretary))(\s+to\s|\s*[,/|]|\s+[-\u2013\u2014]\s)(.+)",
        title,
        flags=re.IGNORECASE,
    )
    if parts and (parts[2].strip().lower() == "to" or _BOSSES.search(_spell_out(parts[3]))):
        return parts[1]
    return title


def _clean(title: str) -> str:
    """The title without an employer or a remark in brackets."""
    text = re.sub(r"\s(?:at\s|@).*$", "", title, flags=re.IGNORECASE)
    text = re.sub(r"\([^()]*\)", " ", text)
    return " ".join(text.split()) or title


def _spell_out(text: str) -> str:
    return " ".join(_ACRONYMS.get(word, word) for word in _plain(text))


def _parts(index: _Titles, text: str, tokens: Sequence[str]) -> list[_Hit]:
    """Each half of a double title such as Founder/CEO."""
    found: list[_Hit] = []
    parts = re.split(r"\s*[/|,;&+]\s*|\s+(?:and|-|\u2013|\u2014)\s+", text)
    for part in parts if len(parts) > 1 else ():
        words = _tokens(_spell_out(part))
        hits = _firm(index, words)
        if len(words) == 1 and len({hit.code for hit in hits}) > _BROAD_WORD_LIMIT:
            continue  # Operator in Owner/Operator could be anything.
        for hit in hits:
            if not set(words) <= _RANK_ONLY or _function(hit.code) == "Executive":
                hit.how = "part_of_typed_title"
                hit.unused = tuple(word for word in tokens if word not in words)
                found.append(hit)
    return found


def _match(index: _Titles, title: str, limit: int) -> dict[str, Any]:
    own = _without_boss(title)
    whole = _firm(index, _tokens(_spell_out(own)))
    text = own if whole else _clean(own)
    typed, full = _tokens(text), _spell_out(text)
    tokens = _tokens(full) if re.search(r"[^\W\d_]", text) else []
    read_as = full if tokens and (tokens != typed or text != title) else None
    notes: list[str] = []

    found = _firm(index, tokens)
    if whole and "(" in own:  # The remark in brackets may also be left out.
        rest = _tokens(_spell_out(_clean(own)))
        found += [] if set(rest) <= _RANK_ONLY else _firm(index, rest)
    fixed = tokens if found else _respell(index, tokens)
    if fixed != tokens:
        tokens, full = fixed, " ".join(fixed)
        read_as = full
        notes.append(f"The spelling was read as {full}.")
        found = _firm(index, tokens)
    read = _read_title(full)
    # Partner Manager is a job. Partner, Managing Partner and a bare Assistant are not.
    ranks = set(_core(tokens)) <= _RANK_ONLY and (tokens[:1] != ["partner"] or len(tokens) == 1)
    ranks = ranks or tokens == ["assistant"]
    if not found and not ranks:
        found = _loose(index, tokens)
    found = found or _parts(index, text, tokens)
    ranks = ranks and not any(_function(hit.code) == "Executive" for hit in found)

    wide = len({hit.code for hit in found if hit.how == "longer_title"})
    core = _core(tokens)
    one = len(core) == 1 or any(core == _tokens(each) for each in _SHORT.values())  # QA is one.
    broad = one and wide > _BROAD_WORD_LIMIT
    if broad:
        found = []
        notes.append(
            f"This title is too general. {wide} occupations have longer titles with it. "
            "Add the kind of work."
        )

    asked = set(cast("list[str]", read["functions"]))
    clear = asked - {"Operations"}
    fits = asked | {"Executive"} | (_TECHNICAL if clear & _TECHNICAL else set())
    fits |= {"Administration"} if _HELPERS.search(full) else set()

    def agrees(hit: _Hit) -> bool:
        return not clear or _function(hit.code) in fits

    odd = bool(found) and not any(agrees(hit) or hit.named for hit in found)
    if odd:
        first = min(
            found,
            key=lambda hit: (_HOWS.index(hit.how), len(hit.unused), not hit.common, hit.code),
        )
        notes.append(
            f"The title reads as {' and '.join(sorted(clear))}, but the database lists it under "
            f"{index.occupations[first.code][_TITLE]}, in {_function(first.code)}. Check before "
            "you use it."
        )
        key = _leader(tokens) - set(first.unused)
        more = [
            i
            for other, numbers in index.leader.items()
            if key - {"manager"} and key < other
            for i in numbers
        ]
        found += [hit for hit in _hits(index, more, "longer_title") if agrees(hit)]
    if typed != tokens and len(typed) == 1:
        found += _hits(index, index.spelled.get(typed[0], ()), "other_short_form")
    if len(tokens) == 1 and tokens[0] in _UNCLEAR_CHIEFS:
        odd = True
        notes.append("The short form stands for several jobs, chief officers too. Write it out.")

    def order(hit: _Hit) -> tuple[Any, ...]:
        # The same words in another order are as good as the exact title.
        how = "job_title" if hit.how == "same_words" else hit.how
        words = _tokens(hit.title)
        return (
            *(_HOWS.index(how), not hit.named, not agrees(hit), len(hit.unused)),
            len(words) if how == "longer_title" else -len({*words} & {*tokens}),
            *(not hit.common, -len(hit.sources), _HOWS.index(hit.how), hit.code, hit.title),
        )

    best: dict[str, _Hit] = {}
    for hit in sorted(found, key=order):
        best.setdefault(hit.code, hit)
    hits = list(best.values())
    two_meanings = any(hit.how == "other_short_form" for hit in hits)
    top = hits if two_meanings else [hit for hit in hits if hit.named] or hits
    if not tokens:
        notes.append("The title has no words to look up.")
    elif ranks:
        notes.append(
            "The title names a rank and no kind of work. Add the department."
            + (" The listed occupations may not be the one meant." if hits else "")
        )
    elif len(top) > 1:
        notes.append(f"The title fits {len(hits)} occupations. Pick one by the duties.")
    elif len(hits) > 1:
        notes.append("Other occupations list this title too.")
    elif not hits and not broad:
        notes.append("No title in the database fits. It may be new, rare or not in English.")
    if not hits:
        status = "no_match"
    elif len(top) > 1 or odd or ranks:
        status = "ambiguous"
    else:
        status = "matched" if hits[0].how in _FIRM else "close"
    notes += [note for how, note in _HOW_NOTES.items() if any(hit.how == how for hit in hits)]
    as_typed = {_single(word): word for word in _plain(read_as or text)}
    candidates: list[JsonValue] = []
    for hit in hits[:limit]:
        candidate = _facts(index.occupations[hit.code]) | {
            "matched_on": hit.how,
            "matched_title": hit.title,
            "common_title": hit.common,
            "title_sources": [_SOURCES.get(code, code) for code in hit.sources],
            "url": _link(hit.code),
        }
        if hit.unused:
            candidate["words_not_matched"] = [as_typed.get(word, word) for word in hit.unused]
        candidates.append(candidate)
    return {
        "title": title,
        "status": status,
        "read_as": read_as,
        "read_from_typed_title": read,
        "candidates": candidates,
        "candidates_total": len(hits),
        "note": " ".join(notes) or None,
    }


def _software_words(name: str) -> list[str]:
    words = re.findall(r"[^\W_]+[+#]*", _fold(re.sub(r"\.(?=\w)", " ", name)))
    words = ["microsoft" if word == "ms" else word for word in words]
    return [word for word in words if word not in _SOFTWARE_FILLERS] or words


def _named(product: str, names: Iterable[str]) -> set[str]:
    """Products with the typed words. Whole words only, so SAP does not find WhatsApp."""
    wanted = _software_words(product)
    joined = "".join(wanted)
    words = {name: _software_words(name) for name in names}
    if len(joined) < 2:  # R is a language and also a letter in many names.
        return {name for name, each in words.items() if joined and each == wanted}
    found = {name for name, each in words.items() if joined in each or set(wanted) <= set(each)}
    # PowerBI is written Power BI.
    return found or {
        name
        for name, each in words.items()
        if any(joined == "".join(each[i : i + n]) for n in (2, 3) for i in range(len(each)))
    }


def _kind_words(name: str) -> set[str]:
    text = re.sub(r"\be-?mail\b", "electronic mail", name, flags=re.IGNORECASE)
    return set(_tokens(text)) - {"software"}


def _similar(
    typed: Iterable[str], names: Mapping[str, int], split: Callable[[str], Iterable[str]]
) -> list[str]:
    """The most listed name that holds each typed word, or a word spelled nearly the same."""
    holds: defaultdict[str, list[str]] = defaultdict(list)
    for name in names:
        for word in split(name):
            holds[word].append(name)
    found: list[str] = []
    for word in typed:
        if len(word) > 2 and not word.isdigit():
            alike = sorted(each for each in holds if each[0] == word[0])
            near = [word] if word in holds else get_close_matches(word, alike, 1, 0.8)
            found += [max(holds[each], key=lambda name: names[name]) for each in near]
    return list(dict.fromkeys(found))[:3]


class JobTitlesAdapter(SourceAdapter):
    provider_id = "occupation-titles"

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        super().__init__()
        self._settings = settings
        self._http = http
        self._memory = Memory()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Job titles and occupations (O*NET database)",
            description=(
                "Turns messy job titles into standard occupations with a SOC code, job family and "
                "function for lead routing. Shows other titles for the same occupation, its tasks "
                "and tools. From the O*NET database of the U.S. Department of Labor. Typed "
                "titles are matched locally and are not sent to the publisher."
            ),
            homepage=_PAGE,
            license=_LICENSE,
            attribution=_CREDIT.format(release="31.1"),
            capabilities=(
                CapabilityDescriptor(
                    id="titles.match",
                    summary=(
                        "Clean up a list of job titles into departments, seniority, standard "
                        "occupations and SOC codes for lead routing."
                    ),
                    input_model=TitlesMatch,
                ),
                CapabilityDescriptor(
                    id="occupations.get",
                    summary=(
                        "Build a buyer persona from an occupation: its daily tasks, other titles "
                        "and the tools people in it work with."
                    ),
                    input_model=OccupationGet,
                ),
                CapabilityDescriptor(
                    id="technology.occupations",
                    summary=(
                        "Which occupations and departments work with Salesforce, QuickBooks or "
                        "another product?"
                    ),
                    input_model=TechnologyOccupations,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"titles.match", "occupations.get", "technology.occupations"}

    async def _release(self) -> str:
        async def build() -> str:
            page = await read_file(
                self._http,
                self._settings,
                provider=self.provider_id,
                url=_PAGE,
                allowed_hosts=_HOSTS,
                max_bytes=_MAX_FILE_BYTES,
            )
            found = _FOLDER.findall(page.content.decode("utf-8", "replace"))
            if not found:
                raise UpstreamError("The O*NET database page no longer links its CSV files")
            return "{}.{}".format(*max((int(a), int(b)) for a, b in found))

        return await self._memory.remember("release", build)

    async def _file(self, release: str, name: str) -> _File:
        async def build() -> _File:
            folder = f"db_{release.replace('.', '_')}_csv"
            file = await read_file(
                self._http,
                self._settings,
                provider=self.provider_id,
                url=f"{_SITE}/dl_files/database/{folder}/{name}.csv",
                allowed_hosts=_HOSTS,
                max_bytes=_MAX_FILE_BYTES,
            )
            rows = await asyncio.to_thread(_parse, name, file.content)
            posted = file.modified.date().isoformat() if file.modified else None
            return _File(rows, file.source_url, posted)

        return await self._memory.remember(f"{release}/{name}", build)

    async def _files(self, release: str, *names: str) -> list[_File]:
        return list(await asyncio.gather(*(self._file(release, name) for name in names)))

    async def _titles(self, release: str) -> _Titles:
        async def build() -> _Titles:
            names = ("occupation_data", "job_titles", "sample_of_reported_titles")
            index = await asyncio.to_thread(_index_titles, await self._files(release, *names))
            free_memory()
            return index

        return await self._memory.remember(f"{release}/index", build)

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        release = await self._release()
        if capability_id == "titles.match":
            return await self._match_titles(release, cast(TitlesMatch, options))
        if capability_id == "occupations.get":
            return await self._get(release, cast(OccupationGet, options))
        return await self._technology(release, cast(TechnologyOccupations, options))

    async def _match_titles(self, release: str, options: TitlesMatch) -> AdapterResult:
        index = await self._titles(release)
        rows = await asyncio.to_thread(
            lambda: [_match(index, title, options.limit) for title in options.titles]
        )
        counts = Counter(str(row["status"]) for row in rows)
        found = [candidate for row in rows for candidate in row["candidates"]]
        return self._result(
            release,
            {"titles": cast(JsonValue, rows), "count": len(rows), "titles_by_status": {**counts}},
            [_NOT_FROM_DATABASE, _BASE_NOTE, _MATCH_NOTE],
            [self._entity(index.occupations[c["onet_code"]], {}) for c in found],
            index.files,
        )

    async def _get(self, release: str, options: OccupationGet) -> AdapterResult:
        index = await self._titles(release)
        notes: list[str] = []
        choices: list[JsonValue] = []
        wanted = _CODES.search(options.occupation)
        code: str | None = None
        if wanted:
            soc = f"{wanted[1]}-{wanted[2]}"
            family = [each for each in index.occupations if each.startswith(soc)]
            end = (wanted[3] or "00").lstrip(".").ljust(2, "0")
            code = f"{soc}.{end}" if f"{soc}.{end}" in family else None
            others = [each for each in family if each != code]
            if not family:
                notes.append(
                    f"The O*NET database has no occupation {options.occupation}. It uses 2018 SOC "
                    "codes, so an older code may have changed. Try the job title."
                )
            elif not wanted[3] and others or not code:
                names = ", ".join(f"{index.occupations[c][_TITLE]} ({c})" for c in others)
                notes.append(f"Other occupations under SOC code {soc}: {names}.")
                choices = [_facts(index.occupations[each]) for each in others] if not code else []
        else:
            answer = _match(index, options.occupation, 10)
            first = (answer["candidates"] or [None])[0]
            leader = answer["status"] == "close" and first["matched_on"] == "read_as_manager"
            if leader or answer["status"] == "matched":
                code = first["onet_code"]
                notes.append(f"{options.occupation} was matched to this occupation by its title.")
            choices = [] if code else answer["candidates"]
            notes += [answer["note"]] if answer["note"] else []
        if not code:
            if choices:
                notes.append("Call again with one onet_code from choices.")
            return self._result(
                release,
                {"occupation": None, "choices": choices},
                [*notes, _BASE_NOTE],
                [],
                index.files,
            )
        zones, reference = await self._files(release, "job_zones", "job_zone_reference")
        files = [*index.files, zones, reference]
        row = index.occupations[code]
        facts = _facts(row) | {
            "description": row["Description"],
            "job_zone": _zone(code, zones.rows, reference.rows),
            "url": _link(code),
        }
        lists: dict[str, list[JsonValue]] = {}
        if "titles" in options.include:
            mine = sorted(
                (each for each in index.listed if each.code == code and not each.own),
                key=lambda each: not each.common,
            )
            lists["titles"] = [
                {
                    "title": each.title,
                    "short_title": each.short,
                    "common_title": each.common,
                    "shown_in_my_next_move": each.shown,
                    "sources": [_SOURCES.get(source, source) for source in each.sources],
                }
                for each in mine
            ]
        if "tasks" in options.include:
            (tasks,) = await self._files(release, "task_statements")
            files.append(tasks)
            lists["tasks"] = [_task(each) for each in tasks.rows if each[_CODE] == code]
        if "software" in options.include:
            (software,) = await self._files(release, "software_skills")
            files.append(software)
            used = [each for each in software.rows if each[_CODE] == code]
            lists["software"] = [_product(each) for each in sorted(used, key=_wanted_first)]
            notes += [_SOFTWARE_NOTE] if used else []
            notes.append("This release lists software and no other equipment.")
        end = options.offset + options.limit
        shown: dict[str, JsonValue] = {
            name: rows[options.offset : end] for name, rows in lists.items()
        }
        totals: dict[str, JsonValue] = {name: len(rows) for name, rows in lists.items()}
        empty = [name for name, rows in lists.items() if not rows]
        if empty or facts["job_zone"] is None:
            missing = [*empty, *(["job_zone"] if facts["job_zone"] is None else [])]
            notes.append(
                f"The database has no {' or '.join(missing)} for this occupation. That is usual "
                "for All Other groups and military occupations."
            )
        more = any(len(rows) > end for rows in lists.values())
        if more:
            notes.append("Some lists are longer. Raise limit or offset to see the rest.")
        if options.offset and any(rows and options.offset >= len(rows) for rows in lists.values()):
            notes.append("offset is past the end of at least one list.")
        return self._result(
            release,
            {"occupation": {**facts, **shown}, "list_totals": totals},
            [*notes, "common_title marks titles that workers often report.", _BASE_NOTE],
            [self._entity(row, facts)],
            files,
            Page(next_cursor=str(end) if more else None),
        )

    async def _technology(self, release: str, options: TechnologyOccupations) -> AdapterResult:
        (file,) = await self._files(release, "software_skills")
        rows, notes = file.rows, list[str]()
        every = Counter(row["Workplace Example"] for row in rows)
        listed = kinds = sorted({row["Element Name"] for row in rows})
        if options.category:
            asked = _kind_words(options.category)
            kinds = [kind for kind in listed if asked and asked <= _kind_words(kind)]
            # Accounting software, and not time accounting software, when only accounting is typed.
            kinds = [kind for kind in kinds if _kind_words(kind) == asked] or kinds
            if not kinds:
                notes.append(
                    f"No kind of software in the database is named {options.category}. "
                    "categories_available lists them all."
                )
                near = _similar(asked, {kind: 1 for kind in listed}, _kind_words)
                notes += [f"Similar kinds are {', '.join(near)}."] if near else []
                if known := _named(options.category, every):
                    names = ", ".join(sorted(known, key=lambda name: (-every[name], name))[:3])
                    notes.append(f"Set product instead for listed products such as {names}.")
        rows = [row for row in rows if row["Element Name"] in set(kinds)]
        if options.product:
            named = _named(options.product, every)
            if not named:
                notes.append(
                    f"The database names no product {options.product}. It does not cover every "
                    "product, so this does not mean that nobody uses it."
                )
                typed = _software_words(options.product)
                near = _similar([*typed, "".join(typed)], every, _software_words)
                if near:
                    names = ", ".join(f"{name} ({every[name]})" for name in near)
                    notes.append(
                        f"Similar listed products, with their number of occupations, are {names}."
                    )
            elif not any(row["Workplace Example"] in named for row in rows) and kinds:
                notes.append("The product is listed, but not in that category.")
            rows = [row for row in rows if row["Workplace Example"] in named]
            asked = _kind_words(options.product)
            same = [kind for kind in kinds if asked and asked <= _kind_words(kind)]
            if same and not options.category:
                notes.append(f"For a whole kind of software set category, such as {same[0]}.")
        by_code: defaultdict[str, list[Row]] = defaultdict(list)
        for row in rows:
            by_code[row[_CODE]].append(row)
        before = len(by_code)
        if options.function:
            by_code = _keep(by_code, lambda each: _function(each[0][_CODE]) == options.function)
        if options.in_demand:
            by_code = _keep(by_code, lambda each: any(r["In Demand"] == "Y" for r in each))
        if before and not by_code:
            notes.append(f"{before} occupations use it, but none fit the other filters.")
        found = sorted(
            by_code.values(),
            key=lambda each: (
                *(not any(r["In Demand"] == "Y" for r in each), -len(each), each[0][_CODE]),
            ),
        )
        end = options.offset + options.limit
        shown = found[options.offset : end]
        if found and not shown:
            notes.append(f"offset is past the last of {len(found)} occupations.")
        out: list[dict[str, JsonValue]] = [
            _facts(each[0])
            | {
                "in_demand": any(r["In Demand"] == "Y" for r in each),
                "products": [_product(r) for r in sorted(each, key=_wanted_first)],
                "url": _link(each[0][_CODE]),
            }
            for each in shown
        ]
        functions = Counter(_function(code) for code in by_code)
        products = Counter(row["Workplace Example"] for each in found for row in each)
        if len(products) > 50:
            notes.append(f"products_matched shows the 50 most listed of {len(products)} products.")
        return self._result(
            release,
            {
                "occupations": cast(JsonValue, out),
                "count": len(out),
                "total": len(found),
                "occupations_by_function": dict(functions.most_common()),
                "categories_matched": [*kinds] if options.category else None,
                **({} if kinds else {"categories_available": [*listed]}),
                "products_matched": dict(products.most_common(50)),
            },
            [*notes, _SOFTWARE_NOTE, _BASE_NOTE],
            [self._entity(each[0], facts) for each, facts in zip(shown, out, strict=True)],
            [file],
            Page(total=len(found), next_cursor=str(end) if end < len(found) else None),
        )

    def _result(
        self,
        release: str,
        data: dict[str, JsonValue],
        notes: Sequence[str],
        items: Sequence[Entity],
        files: Sequence[_File],
        page: Page | None = None,
    ) -> AdapterResult:
        unique: dict[str, Primitive] = {item.id: item for item in items}
        return AdapterResult(
            data={
                **data,
                "database_release": f"O*NET {release}",
                "database_posted": max((f.posted for f in files if f.posted), default=None),
                "note": " ".join(notes),
            },
            primitives=list(unique.values()),
            source_urls=[_PAGE, *(file.url for file in files)],
            page=page,
            attribution=_CREDIT.format(release=release),
        )

    def _entity(self, row: Row, facts: dict[str, JsonValue]) -> Entity:
        code = row[_CODE]
        return Entity(
            id=f"{self.provider_id}:occupation:{code}",
            provider=self.provider_id,
            entity_type="occupation",
            title=row[_TITLE],
            name=row[_TITLE],
            summary=row.get("Description"),
            url=_link(code),
            identifiers={"onet_soc_code": code, "soc_code": code[:7]},
            attributes=_facts(row) | facts,
        )


def _keep(rows: dict[str, list[Row]], test: Any) -> defaultdict[str, list[Row]]:
    return defaultdict(list, {code: each for code, each in rows.items() if test(each)})


def _parse(name: str, content: bytes) -> list[Row]:
    reader = csv.DictReader(io.StringIO(content.decode("utf-8-sig"), newline=""))
    rows = list(reader)
    if not rows or not set(_FILES[name]) <= set(reader.fieldnames or ()):
        raise UpstreamError(f"The O*NET file {name}.csv no longer has the expected columns")
    if any(None in row or None in row.values() for row in rows):
        raise UpstreamError(f"The O*NET file {name}.csv has a broken row")
    blank = [column for column in _FILES[name] if not any(row[column] for row in rows)]
    if blank:
        raise UpstreamError(f"The O*NET file {name}.csv has no values in {', '.join(blank)}")
    if _CODE in _FILES[name] and not any(_ONET_CODE.fullmatch(row[_CODE]) for row in rows):
        raise UpstreamError(f"The O*NET file {name}.csv has no readable occupation codes")
    return rows


def _zone(code: str, zones: list[Row], reference: list[Row]) -> JsonValue:
    mine = next((row for row in zones if row[_CODE] == code), None)
    if mine is None:
        return None
    text = next((row for row in reference if row["Job Zone"] == mine["Job Zone"]), {})
    return {
        "job_zone": int(mine["Job Zone"]),
        "name": text.get("Name"),
        "experience": text.get("Experience"),
        "education": text.get("Education"),
        "job_training": text.get("Job Training"),
        "examples": text.get("Examples"),
        "svp_range": text.get("SVP Range"),
        "date": mine["Date"],
        "source": mine["Domain Source"],
    }


def _task(row: Row) -> JsonValue:
    answered = row["Incumbents Responding"]
    return {
        "task_id": row["Task ID"],
        "task": row["Task"],
        "task_type": row["Task Type"] or None,
        "workers_answering": int(answered) if answered.isdigit() else None,
        "date": row["Date"],
        "source": row["Domain Source"],
    }


def _product(row: Row) -> JsonValue:
    return {
        "name": row["Workplace Example"],
        "category": row["Element Name"],
        "category_id": row["Element ID"],
        "hot_technology": row["Hot Technology"] == "Y",
        "in_demand": row["In Demand"] == "Y",
    }


def _wanted_first(row: Row) -> tuple[bool, bool]:
    return (row["In Demand"] != "Y", row["Hot Technology"] != "Y")


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [JobTitlesAdapter(settings, http)]
