"""English routing for places, weather, transit, vehicles and public holidays.

Rules only build typed calls; execution, coordinate following, units and time
windows belong to the research runner. Unknown inputs become a specific
clarification rather than a broad default lookup.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date
from functools import cache
from importlib.resources import files
from typing import Literal

from pydantic import JsonValue, TypeAdapter

from pergamon import forecast
from pergamon.intents import Route, call
from pergamon.places import PlaceRoute, clauses, focus_phrase, fold, leading_phrase, trim_edges
from pergamon.research import RecordCall

# Generic geography and vehicle lexicons. No benchmark rows or canned answers.
_ISO_TEXT = """
AD=Andorra;AE=United Arab Emirates;AF=Afghanistan;AG=Antigua and Barbuda;AI=Anguilla;AL=Albania;
AM=Armenia;AO=Angola;AR=Argentina;AS=American Samoa;AT=Austria;AU=Australia;AW=Aruba;
AX=Aland Islands;AZ=Azerbaijan;BA=Bosnia and Herzegovina;BB=Barbados;BD=Bangladesh;BE=Belgium;
BF=Burkina Faso;BG=Bulgaria;BH=Bahrain;BI=Burundi;BJ=Benin;BL=Saint Barthelemy;BM=Bermuda;
BN=Brunei;BO=Bolivia;BQ=Caribbean Netherlands;BR=Brazil;BS=Bahamas;BT=Bhutan;BW=Botswana;
BY=Belarus;BZ=Belize;CA=Canada;CC=Cocos Islands;CD=DR Congo;CF=Central African Republic;CG=Congo;
CH=Switzerland;CI=Ivory Coast;CK=Cook Islands;CL=Chile;CM=Cameroon;CN=China;CO=Colombia;
CR=Costa Rica;CU=Cuba;CV=Cape Verde;CW=Curacao;CX=Christmas Island;CY=Cyprus;CZ=Czechia;
DE=Germany;DJ=Djibouti;DK=Denmark;DM=Dominica;DO=Dominican Republic;DZ=Algeria;EC=Ecuador;
EE=Estonia;EG=Egypt;ER=Eritrea;ES=Spain;ET=Ethiopia;FI=Finland;FJ=Fiji;FK=Falkland Islands;
FM=Micronesia;FO=Faroe Islands;FR=France;GA=Gabon;GB=United Kingdom;GD=Grenada;GE=Georgia;
GF=French Guiana;GG=Guernsey;GH=Ghana;GI=Gibraltar;GL=Greenland;GM=Gambia;GN=Guinea;GP=Guadeloupe;
GQ=Equatorial Guinea;GR=Greece;GT=Guatemala;GU=Guam;GW=Guinea-Bissau;GY=Guyana;HK=Hong Kong;
HN=Honduras;HR=Croatia;HT=Haiti;HU=Hungary;ID=Indonesia;IE=Ireland;IL=Israel;IM=Isle of Man;
IN=India;IQ=Iraq;IR=Iran;IS=Iceland;IT=Italy;JE=Jersey;JM=Jamaica;JO=Jordan;JP=Japan;KE=Kenya;
KG=Kyrgyzstan;KH=Cambodia;KI=Kiribati;KM=Comoros;KN=Saint Kitts and Nevis;KP=North Korea;
KR=South Korea;KW=Kuwait;KY=Cayman Islands;KZ=Kazakhstan;LA=Laos;LB=Lebanon;LC=Saint Lucia;
LI=Liechtenstein;LK=Sri Lanka;LR=Liberia;LS=Lesotho;LT=Lithuania;LU=Luxembourg;LV=Latvia;LY=Libya;
MA=Morocco;MC=Monaco;MD=Moldova;ME=Montenegro;MF=Saint Martin;MG=Madagascar;MH=Marshall Islands;
MK=North Macedonia;ML=Mali;MM=Myanmar;MN=Mongolia;MO=Macau;MP=Northern Mariana Islands;
MQ=Martinique;MR=Mauritania;MS=Montserrat;MT=Malta;MU=Mauritius;MV=Maldives;MW=Malawi;MX=Mexico;
MY=Malaysia;MZ=Mozambique;NA=Namibia;NC=New Caledonia;NE=Niger;NF=Norfolk Island;NG=Nigeria;
NI=Nicaragua;NL=Netherlands;NO=Norway;NP=Nepal;NR=Nauru;NU=Niue;NZ=New Zealand;OM=Oman;PA=Panama;
PE=Peru;PF=French Polynesia;PG=Papua New Guinea;PH=Philippines;PK=Pakistan;PL=Poland;
PM=Saint Pierre and Miquelon;PN=Pitcairn Islands;PR=Puerto Rico;PS=Palestine;PT=Portugal;PW=Palau;
PY=Paraguay;QA=Qatar;RE=Reunion;RO=Romania;RS=Serbia;RU=Russia;RW=Rwanda;SA=Saudi Arabia;
SB=Solomon Islands;SC=Seychelles;SD=Sudan;SE=Sweden;SG=Singapore;SH=Saint Helena;SI=Slovenia;
SJ=Svalbard and Jan Mayen;SK=Slovakia;SL=Sierra Leone;SM=San Marino;SN=Senegal;SO=Somalia;
SR=Suriname;SS=South Sudan;ST=Sao Tome and Principe;SV=El Salvador;SX=Sint Maarten;SY=Syria;
SZ=Eswatini;TC=Turks and Caicos Islands;TD=Chad;TG=Togo;TH=Thailand;TJ=Tajikistan;TK=Tokelau;
TL=Timor-Leste;TM=Turkmenistan;TN=Tunisia;TO=Tonga;TR=Turkiye;TT=Trinidad and Tobago;TV=Tuvalu;
TW=Taiwan;TZ=Tanzania;UA=Ukraine;UG=Uganda;US=United States;UY=Uruguay;UZ=Uzbekistan;
VA=Vatican City;VC=Saint Vincent and the Grenadines;VE=Venezuela;VG=British Virgin Islands;
VI=United States Virgin Islands;VN=Vietnam;VU=Vanuatu;WF=Wallis and Futuna;WS=Samoa;XK=Kosovo;
YE=Yemen;YT=Mayotte;ZA=South Africa;ZM=Zambia;ZW=Zimbabwe;
"""
_COUNTRY_NAMES: dict[str, str] = {}
for _item in _ISO_TEXT.replace("\n", "").split(";"):
    if "=" in _item:
        _code, _name = _item.split("=", 1)
        _COUNTRY_NAMES[_code] = _name

# Only aliases that differ from the canonical name above need listing.
_ALIASES = {
    "US": ("usa", "u.s.a.", "u.s.", "america"),
    "GB": (
        "uk",
        "u.k.",
        "great britain",
        "britain",
        "england",
        "scotland",
        "wales",
        "northern ireland",
    ),
    "CZ": ("czech republic",),
    "TR": ("turkey", "türkiye"),
    "NL": ("holland", "the netherlands"),
    "CI": ("cote d'ivoire", "côte d'ivoire"),
    "CD": ("democratic republic of the congo", "dr congo", "drc"),
    "CG": ("republic of the congo",),
    "MK": ("macedonia",),
    "SZ": ("swaziland",),
    "KR": ("republic of korea", "korea"),
    "KP": ("dprk",),
    "RU": ("russian federation",),
    "VN": ("viet nam",),
    "LA": ("lao",),
    "SY": ("syrian arab republic",),
    "VA": ("holy see", "vatican"),
    "BN": ("brunei darussalam",),
    "MM": ("burma",),
    "TL": ("east timor",),
    "CV": ("cabo verde",),
    "ST": ("são tomé and príncipe", "sao tome"),
    "AE": ("uae",),
    "BA": ("bosnia",),
    "IE": ("republic of ireland",),
}
_COUNTRY_ALIAS: dict[str, str] = {}
for _code, _names in _ALIASES.items():
    for _name in _names:
        _COUNTRY_ALIAS[_name] = _code
for _code, _name in _COUNTRY_NAMES.items():
    _COUNTRY_ALIAS[_name.casefold()] = _code
_COUNTRY_ALIASES_LONGEST = sorted(
    ((alias, code) for alias, code in _COUNTRY_ALIAS.items() if len(alias) >= 4),
    key=lambda item: len(item[0]),
    reverse=True,
)
_DEMONYM_SUFFIX = frozenset({"n", "an", "ian", "ean", "ese", "ish", "i", "ic", "er"})
_VOWEL_ENDINGS = frozenset({"an", "ean"})
_COUNTRY_PATTERN = re.compile(
    r"(?<![a-z0-9])("
    + "|".join(re.escape(name) for name in sorted(_COUNTRY_ALIAS, key=len, reverse=True))
    + r")(?![a-z0-9])"
)
_ADJECTIVES = dict(
    item.split("=", 1)
    for item in """american=US;british=GB;canadian=CA;australian=AU;irish=IE;french=FR;german=DE;
italian=IT;spanish=ES;portuguese=PT;dutch=NL;belgian=BE;swiss=CH;austrian=AT;
danish=DK;swedish=SE;norwegian=NO;finnish=FI;polish=PL;czech=CZ;slovak=SK;
hungarian=HU;romanian=RO;greek=GR;croatian=HR;slovenian=SI;serbian=RS;ukrainian=UA;
russian=RU;turkish=TR;israeli=IL;egyptian=EG;brazilian=BR;mexican=MX;japanese=JP;
chinese=CN;korean=KR;indian=IN;thai=TH;vietnamese=VN;malaysian=MY;indonesian=ID;
filipino=PH;icelandic=IS;luxembourg=LU;""".replace("\n", "").split(";")
    if "=" in item
)

_US_TEXT = """
AL=Alabama;AK=Alaska;AZ=Arizona;AR=Arkansas;CA=California;CO=Colorado;CT=Connecticut;DE=Delaware;
DC=District of Columbia;FL=Florida;GA=Georgia;HI=Hawaii;ID=Idaho;IL=Illinois;IN=Indiana;IA=Iowa;
KS=Kansas;KY=Kentucky;LA=Louisiana;ME=Maine;MD=Maryland;MA=Massachusetts;MI=Michigan;MN=Minnesota;
MS=Mississippi;MO=Missouri;MT=Montana;NE=Nebraska;NV=Nevada;NH=New Hampshire;NJ=New Jersey;
NM=New Mexico;NY=New York;NC=North Carolina;ND=North Dakota;OH=Ohio;OK=Oklahoma;OR=Oregon;
PA=Pennsylvania;RI=Rhode Island;SC=South Carolina;SD=South Dakota;TN=Tennessee;TX=Texas;UT=Utah;
VT=Vermont;VA=Virginia;WA=Washington;WV=West Virginia;WI=Wisconsin;WY=Wyoming
"""
_STATE: dict[str, str] = {}
_STATE_NAME: dict[str, str] = {}
for _item in _US_TEXT.replace("\n", "").split(";"):
    if "=" in _item:
        _sc, _sn = _item.split("=", 1)
        _STATE[_sn.casefold()] = _sc
        _STATE_NAME[_sc] = _sn
_STATE_NAMES = sorted(_STATE, key=len, reverse=True)
_STATE_PATTERN = re.compile(
    r"(?<![a-z])(" + "|".join(re.escape(name) for name in _STATE_NAMES) + r")(?![a-z])"
)
# Zippopotam accepts a full code in these countries; elsewhere Photon is used.
_ZIPPO = {
    "AD",
    "AR",
    "AS",
    "AT",
    "AU",
    "BD",
    "BE",
    "BG",
    "BR",
    "CH",
    "DE",
    "DK",
    "DO",
    "ES",
    "FI",
    "FO",
    "FR",
    "GF",
    "GG",
    "GL",
    "GP",
    "GT",
    "GU",
    "GY",
    "HR",
    "HU",
    "IM",
    "IN",
    "IS",
    "IT",
    "JP",
    "LI",
    "LK",
    "LT",
    "LU",
    "MC",
    "MD",
    "MH",
    "MK",
    "MP",
    "MQ",
    "MX",
    "MY",
    "NO",
    "NZ",
    "PH",
    "PK",
    "PL",
    "PM",
    "PR",
    "PT",
    "RE",
    "RU",
    "SE",
    "SI",
    "SJ",
    "SK",
    "SM",
    "TH",
    "TR",
    "US",
    "VA",
    "VI",
    "YT",
    "ZA",
}
_SWISS = set(
    """switzerland;swiss;sbb;zurich;zuerich;zürich;geneva;geneve;genève;basel;bern;lausanne;lucerne;
luzern;lugano;winterthur;st. gallen;saint gallen;chur;fribourg;neuchatel;neuchâtel;sion;
schaffhausen;thun;montreux;interlaken;zermatt;davos;st. moritz;saint moritz;baden;aarau;
solothurn;biel;bienne;vevey;yverdon;bellinzona;locarno;zug;appenzell;herisau;frauenfeld;glarus;
stans;sarnen;liestal;delémont;delemont;wil;""".replace("\n", "").split(";")
)
_SWISS.discard("")

_MAKES = {}
for _item in """
alfa romeo=Alfa Romeo;aston martin=Aston Martin;land rover=Land Rover;
mercedes-benz=Mercedes-Benz;mercedes benz=Mercedes-Benz;mercedes=Mercedes-Benz;
rolls-royce=Rolls-Royce;rolls royce=Rolls-Royce;harley-davidson=Harley-Davidson;
harley davidson=Harley-Davidson;mclaren=McLaren;lamborghini=Lamborghini;chevrolet=Chevrolet;
chevy=Chevrolet;volkswagen=Volkswagen;vw=Volkswagen;toyota=Toyota;honda=Honda;ford=Ford;
nissan=Nissan;hyundai=Hyundai;kia=Kia;subaru=Subaru;mazda=Mazda;tesla=Tesla;bmw=BMW;audi=Audi;
volvo=Volvo;porsche=Porsche;jaguar=Jaguar;maserati=Maserati;bentley=Bentley;ferrari=Ferrari;
bugatti=Bugatti;maybach=Maybach;mini=Mini;fiat=Fiat;jeep=Jeep;dodge=Dodge;ram=Ram;
chrysler=Chrysler;buick=Buick;cadillac=Cadillac;gmc=GMC;lincoln=Lincoln;mitsubishi=Mitsubishi;
acura=Acura;infiniti=Infiniti;lexus=Lexus;genesis=Genesis;rivian=Rivian;lucid=Lucid;
polestar=Polestar;peugeot=Peugeot;renault=Renault;citroen=Citroen;skoda=Skoda;seat=Seat;
opel=Opel;vauxhall=Vauxhall;saab=Saab;suzuki=Suzuki;isuzu=Isuzu;hummer=Hummer;pontiac=Pontiac;
saturn=Saturn;mercury=Mercury;oldsmobile=Oldsmobile;plymouth=Plymouth;scion=Scion;smart=Smart;
daewoo=Daewoo;
""".replace("\n", "").split(";"):
    if "=" in _item:
        _k, _v = _item.split("=", 1)
        _MAKES[_k] = _v

_MAKE = re.compile(
    r"(?<![a-z0-9])("
    + "|".join(re.escape(name) for name in sorted(_MAKES, key=len, reverse=True))
    + r")(?![a-z0-9])"
)
_WEATHER = re.compile(
    r"\b(?:weather|forecast|temperature|temperatures|rain|raining|rainy|snow|snowing|snowy|"
    r"wind|windy|humidity|humid|sunny|cloudy|storm|stormy|precipitation|"
    r"how (?:hot|cold|warm)|(?:hot|cold|warm)(?=\s+(?:in|at|outside|today|tomorrow)\b|[?.!]*$))\b",
    re.I,
)
_WEATHER_SKIP = re.compile(
    r"\b(?:weather station|weather balloon|weather vane|housing market|stock market|job market|"
    r"economy|economic|inflation|recession|body temperature|fever|cpu|gpu|engine temperature|"
    r"oven|boiling|melting|climate|movie|film|book|game|temperature of the sun|"
    r"room temperature)\b",
    re.I,
)
_COORD_CUE = re.compile(r"(?i)\b(?:coordinates?|latitude|longitude|lat/long|geocoordinates?)\b")
_COORD_REQUEST = re.compile(
    r"(?is)^(?:what(?:'s|\s+(?:are|is))|give\s+me|show\s+me|show|tell\s+me|i\s+need|"
    r"i\s+want|find|get|locate|how\s+(?:do|can)\s+i\s+(?:get|find))\s+(?:the\s+)?"
    r"(?:(?:exact|geographic|geo|gps|map)\s+)?"
    r"(?:coordinates?|latitude\s+and\s+longitude|lat/long|location)\s+(?:of|for)\s+"
)
_APPOSITIVE = re.compile(r"(?i)^(?:the|a|an|which|that|also\s+known\s+as|formerly|aka)\b")
_CLAUSE_CUT = re.compile(
    r"(?i)\?+|\s*;\s*|,\s*(?:and|but|while|plus)\b|"
    r"\s+(?:and|but)\s+(?=(?:what|which|where|when|how|who|list|give|show|is|are|do|does|i)\b)|"
    r"\s*,?\s*(?:as\s+opposed\s+to|rather\s+than|instead\s+of|other\s+than|"
    r"not\s+(?:its|the|their|this|that|those|these))\b"
)
_FOCUS_CUE = re.compile(
    r"(?i)\b(?:of|in|at|near|around|for|serves|serve|serving|operates\s+in|operating\s+in|"
    r"available\s+in|located\s+in|based\s+in)\b\s*"
)
# Isolate the named place between an auxiliary and its predicate.
_AUXILIARY = r"(?:do|does|did|is|are|was|were|has|have|had|can|could|will|would|should)"
_PREDICATE = (
    r"(?:do|does|did|have|has|had|is|are|was|were|can|could|will|would|should|"
    r"sit|sits|sitting|stand|stands|standing|lie|lies|lying|run|runs|running|"
    r"operate|operates|operated|operating|exist|exists|existing|offer|offers|"
    r"offering|provide|provides|serve|serves|serving|available|located|situated|"
    r"found|belong|belongs|use|uses|used|using|list|lists|listed|listing|called|named)"
)
_TAIL_PREPOSITION = frozenset("at on in for of to near around please".split())
_DANGLING_PREPOSITION = re.compile(
    r"(?i)\s+(?:" + "|".join(sorted(_TAIL_PREPOSITION)) + r")$"
)
_NAME_STOP = frozenset(
    "there it its this that these those the a an any some my our one".split()
)
_COORD_AUX = re.compile(
    r"(?is)(?:coordinates?|latitude\s+and\s+longitude|lat/long|geocoordinates?)\b\s+"
    + _AUXILIARY
    + r"\s+(.+)$"
)
_YEAR_OR_DECADE = re.compile(
    r"(?i)^(?:1[5-9]\d{2}|20\d{2})(?:['’]?s)?$|"
    r"^(?:1[5-9]\d{2}|20\d{2})\s*[-–—]\s*(?:1[5-9]\d{2}|20\d{2})$"
)
_SYSTEM_NAME = re.compile(
    r"\b(?:[Tt]he\s+)?([A-Z][\w&.'’-]*(?:[- ][A-Z0-9][\w&.'’-]*){0,2})\s+"
    r"(?i:(?:(?:bike|bicycle|cycle)[\s-]*(?:share|sharing|hire|rental)\s+)?"
    r"(?:system|network|scheme|operator)s?)\b"
)
_BIKE_BRAND = re.compile(
    r"(?<![A-Za-z])([A-Z][\w&.'’]*(?:[- ][A-Z0-9][\w&.'’]*){0,2})(?![A-Za-z])"
)
_BIKE_SYSTEM_WORD = re.compile(r"(?i)(?:bike|bicycle|cycle)")
_BIKE_SHARE_WORD = re.compile(
    r"(?i)\b(?:bike|bicycle|cycle)[\s-]*(?:share|sharing)\b|\bbikeshare\b"
)
# Domain vocabulary alone is not a brand; a brand carries a name of its own.
_BIKE_GENERIC_WORD = frozenset(
    "the a an bike bikes bicycle bicycles cycle cycles share sharing hire rental "
    "system systems network networks scheme schemes operator operators".split()
)
# A named bike-share brand is a network subject when the question asks what it covers.
_BIKE_COVER = re.compile(
    r"(?i)\b(?:list|lists|listed|serve[sd]?|serving|cover(?:s|ed|ing)?|operate[sd]?|"
    r"operating|run|runs|running|provide[sd]?|providing)\b"
)
_NOT_A_NAME = frozenset(
    "which what whose where when how is are was were there this that these those "
    "list show give find any public".split()
)
_RAIL_EDGE = (
    r"the|a|an|main|central|public|railway|rail|train|station|stations|stop|stops|"
    r"located|situated|found|please"
)
_BIKE_EDGE = (
    r"the|a|an|public|bike|bicycle|cycle|share|sharing|hire|rental|system|systems|"
    r"network|networks|scheme|schemes|operator|operators|company|companies"
)
_COMPASS = r"(?:north|south|east|west|[NSEW])"
# Reverse geocoding answers a question about the place or address at the point, not
# about whatever else happens to be there (an aircraft, a weather station, a boat).
_REVERSE_ASK = re.compile(
    r"(?i)\breverse\b|\bgeocod\w*\b|\bwhere\s+(?:is|are)\b|"
    r"\bwhat(?:'s|\s+is)\s+(?:at|located|there)\b|"
    r"\b(?:what|which)\b[^?]{0,40}\b(?:city|town|village|place|country|address|street|"
    r"district|neighbou?rhood|postcode|postal\s*code|building|landmark|location|"
    r"borough|municipality|county|province|state|region)\b"
)
_POSTAL = re.compile(
    r"\b(?:zip|zip\s*code|postal\s*code|post\s*code|postcode)\b|"
    r"\b(?:postal|post|zip)(?:\s*code)?\s+(?:district|area|prefix|sector|zone)s?\b|"
    r"\b(?:outward\s+code|forward\s+sortation\s+area)\b",
    re.I,
)
_POSTAL_NOUN = re.compile(r"(?i)\b(?:zip|postal|post)\s*codes?\b|\bpostcode\b")
_POSTAL_CUE = re.compile(
    r"(?i)\b(?:postal|zip|post)\s+(?:record|records|data|database|directory|lookup|file)\b"
)
# "Map coordinates" is a kind of coordinate, not a request for the map index.
_MAP_CUE = re.compile(
    r"(?i)\b(?:map\b(?!\s+(?:coordinates?|location|position|point|reference)\b)|"
    r"place\s+record|gazetteer)\b"
)
_FIELD_TERMS = {
    "postal": r"zip|postal\s*code|post\s*code|postcode",
    "state": r"state|province|prefecture|region|county|department|governorate|canton|district",
    "country": r"country|nation",
    "coords": r"latitude|longitude|coordinates?|lat/long",
    "city": r"city|town|village|municipality|place",
}
_STATEMENT_CUE = re.compile(r"(?i)\b(?:of|in|at|to|for|on|near|around|from)\b")
_RECORD_VERB = re.compile(
    r"(?i)\b(?:record|recorded|records|list|listed|lists|show|shown|shows|store|stored|state|stated|"
    r"states|give|given|gives|carry|carried|carries|report|reported|reports|hold|held|holds|file|filed)\b"
)
_ASK_START = re.compile(
    r"(?i)^(?:and\s+)?(?:what|which|where|when|how|who|whose|list|give|show|find|tell|do|does|"
    r"did|is|are|was|were|can|could|will|would|should)\b"
)
_BACKREF = re.compile(r"(?i)^(?:it|its|them|they|this|that|these|those|the)\b")
_POSTPOSITION = re.compile(r"(?i)\b(?:for|of|on|in|at)\s+(.+)$")
_NAMING = re.compile(
    r"(?i)\b(?:listed|known|recorded|named|called|referred\s+to)\s+"
    r"(?:simply\s+|only\s+|just\s+)?as\s+(.+)$"
)
_CONCERN_CUE = re.compile(
    r"(?i)\b(?:over|about|because\s+of|due\s+to|regarding|concerning|related\s+to|"
    r"problem\s+with|concern\s+about|"
    # A campaign "covered", "addressed" or "involved" the part or fault it was issued for.
    r"cover(?:s|ed|ing)?|address(?:es|ed|ing)?|involv(?:es|ed|ing)|affect(?:s|ed|ing)?|"
    r"pertain(?:s|ed|ing)?\s+to|relat(?:es|ed|ing)\s+to)\b\s+"
)
_CONCERN_STOP = frozenset(
    """
    the a an and or but their its his her our your my some any this that these those vehicle
    vehicles car cars truck trucks suv model year years recall recalls safety equipment
    system systems issue issues problem problems reported filed
    for with from into onto of on in at by campaign campaigns nhtsa issued opened started
    """.split()
)
_MODEL_FILLER = frozenset(
    """
    recall recalls recalled recalling some any the a an my our your their its his her all both
    these those of for from in on at with and also recent recently new used
    """.split()
)
_PLACE_FIELDS = (
    "postcode",
    "state",
    "city",
    "district",
    "county",
    "country",
    "country_code",
    "street",
    "house_number",
    "admin1",
    "admin2",
    "timezone",
)
_POSTAL_FIELDS = (
    "place_name",
    "state",
    "state_code",
    "postal_code",
    "country",
    "country_code",
    "latitude",
    "longitude",
)
_STATION_FIELDS = ("id", "icon")
_NETWORK_FIELDS = ("city", "country", "company", "latitude", "longitude")
_RECALL_FIELDS = ("campaign", "component", "manufacturer", "reported", "summary")
_RECALL = re.compile(r"\brecall(?:s|ed|ing)?\b", re.I)
_VIN = re.compile(r"\b(?:vin|vehicle identification number)\b", re.I)
_VIN_TOKEN = re.compile(r"(?<![A-Za-z0-9])[A-HJ-NPR-Z0-9]{11,17}(?![A-Za-z0-9])")
_LIMIT = re.compile(
    r"\b(?:top|first|show(?:\s+me)?|give(?:\s+me)?|list|return|find|only)?\s*"
    r"(\d{1,3}|one|two|three|four|five|six|seven|eight|nine|ten)\s+"
    r"(?:[a-z-]+\s+){0,2}(?:results?|matches?|places?|cities?|towns?|networks?|stations?|"
    r"holidays?|recalls?|records?|options?|codes?)\b",
    re.I,
)
_TOP = re.compile(
    r"\b(?:top|first)\s+(\d{1,3}|one|two|three|four|five|six|seven|eight|nine|ten)\b", re.I
)
_NUMBERS = dict(
    (name, int(value))
    for name, value in (
        item.split("=", 1)
        for item in "one=1;two=2;three=3;four=4;five=5;six=6;seven=7;eight=8;nine=9;ten=10".split(
            ";"
        )
    )
)

_OTHER = re.compile(
    r"\b(?:gdp|inflation|unemployment|cpi|consumer price|recession|housing market|stock market|"
    r"interest rate|cost of living|license|licence|licensee|permit|liquor license|headquarters|"
    r"headquartered|incorporated|registered office|order|package|parcel|shipment|refund|invoice|"
    r"receipt|tracking number|flight|booking|reservation|hotel room|job|vacancy|career|salary|"
    r"capital of|population of|time zone|directions to|how far|how long|distance between|"
    r"route from|driving directions|vin|vehicle identification number)\b",
    re.I,
)
_PLACE_SKIP = re.compile(
    r"\b(?:my|our|your|his|her|their|its|best|cheapest|good|recommended|top|meeting|event|"
    r"conference|party|appointment|game|match|concert|show|movie|restaurant|hotel|bar|cafe|job|"
    r"apartment|house for sale|for sale|rent|bathroom|restroom|exit|entrance|elevator|stairs|"
    r"parking|file|document|setting|option|menu|button|page|link|form|error|bug|issue|defined|"
    r"declared|implemented|mentioned|stated|evidence|proof)\b",
    re.I,
)
_POI = re.compile(
    r"\b(?:street|avenue|road|boulevard|lane|drive|building|tower|bridge|museum|park|airport|"
    r"station|university|college|hospital|hotel|restaurant|headquarters|office|address|landmark|"
    r"monument|square|plaza|mall|stadium|arena|theatre|theater|church|cathedral|temple|mosque|"
    r"castle|palace|market|port|harbor|harbour|beach|mountain|lake|river|island)\b",
    re.I,
)
_TFL_LINE = re.compile(
    r"\b(?:piccadilly|victoria|central|northern|jubilee|bakerloo|circle|district|metropolitan|"
    r"hammersmith\s*&\s*city|waterloo\s*&\s*city)\s+line\b",
    re.I,
)
_RADIUS = re.compile(
    r"(?i)\b(?:within|radius(?:\s+of)?)\s+\d+(?:\.\d+)?\s*"
    r"(?:mi|mile|miles|km|kilometers?|kilometres?|m|meters?|metres?)\b|"
    r"\b\d+(?:\.\d+)?\s*(?:mi|miles|km|kilometers?|kilometres?)\s+(?:of|from)\b"
)
_GENERIC = {
    "city",
    "town",
    "village",
    "municipality",
    "county",
    "state",
    "province",
    "region",
    "country",
    "airport",
    "station",
    "museum",
    "park",
    "hospital",
    "school",
    "university",
    "library",
    "beach",
    "mountain",
    "lake",
    "river",
    "port",
    # A pronoun refers back to a place named elsewhere; it is never the name searched.
    "it",
    "its",
    "they",
    "them",
    "this",
    "that",
    "there",
    "here",
}
# Administrative areas a question can ask about for a named place.
_ADMIN = (
    r"(?:city|town|village|municipality|county|state|province|region|country|prefecture|"
    r"department|governorate|canton|district|borough|suburb)"
)
# "Where exactly is it?" after a named settlement, or "which region contains the town of X",
# asks where one place is even when no coordinate word appears.
_LOCATE_CUE = re.compile(
    r"(?i)\bwhere\s+(?:exactly\s+|precisely\s+)?is\s+it\b|"
    r"\b(?:which|what)\s+" + _ADMIN + r"\b[^?]*?\b(?:contains?|includes?|encompass(?:es)?)\s+"
    r"(?:the\s+)?(?:[\w-]+\s+){0,2}(?:city|town|village|municipality|settlement)\b"
)


def _norm(text: str) -> str:
    return " ".join(text.replace("’", "'").split())


def _short(text: str, width: int = 80) -> str:
    return text if len(text) <= width else text[: width - 1].rstrip() + "…"


def _limit(question: str) -> int | None:
    match = _LIMIT.search(question) or _TOP.search(question)
    if not match:
        return None
    raw = match.group(1).casefold()
    value = _NUMBERS.get(raw, 0) if raw.isalpha() else int(raw)
    return value if 1 <= value <= 200 else None


def _opt_limit(question: str, maximum: int, default: int | None = None) -> int | None:
    value = _limit(question)
    return default if value is None else max(1, min(value, maximum))


def _countries(text: str) -> list[str]:
    low = text.casefold()
    found: list[str] = []
    for match in _COUNTRY_PATTERN.finditer(low):
        alias = match.group(1)
        if alias == "jersey" and low[max(0, match.start() - 4) : match.start()] == "new ":
            continue
        code = _COUNTRY_ALIAS[alias]
        if code not in found:
            found.append(code)
    if re.search(r"(?<![A-Za-z])(?:US|U\.S\.)(?![A-Za-z])", text) and "US" not in found:
        found.append("US")
    for word, code in _ADJECTIVES.items():
        if re.search(r"(?<![a-z])" + re.escape(word) + r"(?![a-z])", low) and code not in found:
            found.append(code)
    for word in re.findall(r"\b[a-z]{5,}\b", low):
        named = _demonym(word)
        if named and named not in found:
            found.append(named)
    return found


def _demonym(word: str) -> str | None:
    """A nationality adjective whose country name it starts with ("Chilean" -> Chile)."""
    for alias, code in _COUNTRY_ALIASES_LONGEST:
        if word.startswith(alias) and word[len(alias) :] in _DEMONYM_SUFFIX:
            return code
        # A final vowel gives way to the ending ("Morocco" -> "Moroccan", "Chile" -> "Chilean").
        stem = alias[:-1]
        if alias[-1] in "aeiou" and word.startswith(stem) and word[len(stem) :] in _VOWEL_ENDINGS:
            return code
    return None


def _country_name(code: str) -> str:
    return _COUNTRY_NAMES.get(code, code)


def _us_state(text: str) -> str | None:
    low = text.casefold()
    if re.search(r"\b(?:washington\s*,?\s*d\.?c\.?|d\.?c\.?)\b", low):
        return "DC"
    if re.search(r"\b(?:new york city|nyc)\b", low):
        return "NY"
    match = re.search(r",\s*([a-z]{2})\b", low)
    if match and match.group(1).upper() in _STATE_NAME:
        return match.group(1).upper()
    match = _STATE_PATTERN.search(low)
    if match:
        return _STATE[match.group(1)]
    return None


def _georgia(
    question: str, countries: list[str], state: str | None, *, holidays: bool = False
) -> tuple[list[str], str | None] | Route:
    if "GE" not in countries or state != "GA":
        return countries, state
    if "US" in countries or re.search(
        r"(?i)\b(?:state of georgia|georgia,? usa|us state)\b", question
    ):
        if holidays:
            return Route(
                unsupported="public holiday calendars are available by country, not by US state."
            )
        return [code for code in countries if code != "GE"], state
    if re.search(r"(?i)\bcountry of georgia\b", question):
        return ["GE"], None
    return Route(
        clarify="Do you mean the country of Georgia or the US state of Georgia?",
        scope="Georgia country or state",
    )


def _admin_only(place: str) -> bool:
    low = place.casefold().strip(" .")
    if low in _COUNTRY_ALIAS or low.removeprefix("the ") in _COUNTRY_ALIAS:
        return True
    if low.removeprefix("the ") in {"us", "u.s.", "usa", "uk", "u.k."}:
        return True
    if low in _STATE or low in {name.casefold() for name in _STATE_NAME.values()}:
        return True
    if low.endswith(" state") and low[:-6] in _STATE:
        return True
    return low in {"england", "scotland", "wales", "northern ireland"}


def _clean(text: str) -> str:
    value = _norm(text).strip(" \t,;:-")
    value = value.rstrip(" ?.")
    value = re.sub(
        r"(?i)^(?:\d{1,3}|one|two|three|four|five|six|seven|eight|nine|ten)\s+"
        r"(?:places?|cities?|towns?|results?|matches?)\s+(?:named|called|in|for|of)?\s*",
        "",
        value,
    )
    value = re.sub(
        r"(?i)\s+(?:located|on the map|on a map|in the world|please|exactly|today|"
        r"right now|currently|now|situated|found)\s*$",
        "",
        value,
    )
    value = re.sub(
        r"(?i)^(?:the\s+)?(?:location\s+of|city\s+of|town\s+of|village\s+of|"
        r"municipality\s+of|country\s+of|state\s+of|province\s+of|region\s+of|"
        r"prefecture\s+of|department\s+of|governorate\s+of|district\s+of|"
        r"coordinates?\s+of|address\s+of)\s+",
        "",
        value,
    )
    value = re.sub(
        r"(?i)^(?:the\s+)?(?:latitude\s+and\s+longitude|coordinates?)\s+(?:of|for)\s+", "", value
    )
    return value.strip(" \"'“”‘’")


# Proper names in a question. A capitalised span is a name, a country, a region or a data
# source; the question's own punctuation and possessives separate them, so the subject can be
# read without a phrase list for every way a question introduces it.
_TOKEN = re.compile(r"[^\W_][\w'’.\-]*|[,;:()?!]")
_OPENERS = frozenset(
    """
    what which where who whom whose when how why in at on of for to is are was were do does did
    can could will would should give show tell list find name locate i the a an and or but if as
    it its their there this that these those please also then from by with
    zip gps uic vin id ids url api
    """.split()
    # A sentence-initial pronoun contraction opens the sentence; it names nothing.
    + [f"{p}{c}{s}" for p in ("i", "we", "you") for c in "'’" for s in ("m", "ve", "ll", "d", "re")]
)
_SPAN_JOIN = frozenset("of de del di da van von der la le el al".split())
_COMPASS_WORD = frozenset(
    "north south east west central northern southern eastern western upper lower greater".split()
)
_ADMIN_WORD = frozenset(
    """
    department province region county state district prefecture canton territory governorate
    oblast parish municipality
    """.split()
)
# Directories and publishers a question can name as the place it looks the record up in.
_SOURCE_NAMES = frozenset(
    """
    citybikes citybikes api nhtsa zippopotam zippopotamus open-meteo openmeteo photon
    openstreetmap osm wikipedia wikidata sbb gtfs
    """.split()
)
_ANAPHOR = re.compile(
    r"(?i)^(?:the|that|this|its|their|said)\s+(?:same\s+)?"
    r"(?:city|town|village|place|location|capital|municipality|settlement|island|region|"
    r"country|station|network|system)\b"
)


@dataclass(frozen=True)
class Mention:
    """One capitalised phrase in a question and what kind of reference it is."""

    text: str
    kind: Literal["name", "country", "state", "admin", "source"]
    code: str | None = None
    possessive: bool = False
    # "Hobart, Tasmania": a name set directly after a comma qualifies the name before it.
    after_comma: bool = False


def _classify(span: str, *, possessive: bool) -> Mention:
    words = span.split()
    folded = fold(span)
    if folded in _SOURCE_NAMES:
        return Mention(span, "source", None, possessive)
    if len(words) > 1 and words[-1].casefold() in _ADMIN_WORD:
        return Mention(span, "admin", None, possessive)
    for size in (2, 1):
        tail = " ".join(fold(word) for word in words[-size:])
        if tail in _STATE and (
            len(words) == size or all(fold(word) in _COMPASS_WORD for word in words[:-size])
        ):
            return Mention(span, "state", _STATE[tail], possessive)
    countries = _countries(span)
    if countries and (folded in _COUNTRY_ALIAS or _ADJECTIVES.get(folded) is not None):
        return Mention(span, "country", countries[0], possessive)
    if len(countries) == 1 and len(words) == 1:
        return Mention(span, "country", countries[0], possessive)
    return Mention(span, "name", None, possessive)


def mentions(question: str, edge: str = "") -> list[Mention]:
    """Capitalised spans of a question in order, each classified and stripped of possessives."""
    spans: list[tuple[str, bool, bool]] = []
    current: list[str] = []
    pending: list[str] = []
    state = {"adjacent": False, "comma": False}

    def close(possessive: bool = False) -> None:
        nonlocal current, pending
        words = list(current)
        while words and words[0].casefold() in _OPENERS:
            words.pop(0)
        if words and edge:
            # Domain vocabulary ("Bike", "Station") that a sentence capitalises is not a name.
            words = trim_edges(" ".join(words), edge).split()
        if words:
            spans.append((" ".join(words), possessive, state["comma"] and bool(spans)))
        state["adjacent"] = bool(words)
        state["comma"] = False
        current, pending = [], []

    for token in _TOKEN.finditer(_norm(question)):
        word = token.group(0)
        if not word[0].isalnum():
            close()
            state["comma"] = word == "," and state["adjacent"]
            if word != ",":
                state["adjacent"] = False
            continue
        word = word.rstrip(".")
        capital = word[0].isupper() or (word[0].isdigit() and bool(current))
        if capital:
            if current and pending:
                current.extend(pending)
            pending = []
            if re.search(r"['’]s$", word):
                current.append(re.sub(r"['’]s$", "", word))
                close(True)
                continue
            current.append(word)
        elif current and word.casefold() in _SPAN_JOIN and not pending:
            pending = [word]
        else:
            close()
            state["adjacent"] = False
    close()
    found: list[Mention] = []
    for span, possessive, comma in spans:
        mention = _classify(span, possessive=possessive)
        found.append(replace(mention, after_comma=comma) if comma else mention)
    return found


def named_subject(
    question: str, edge: str = "", *, lone: bool = True
) -> tuple[str, tuple[Mention, ...]] | None:
    """The name a question is about and the qualifiers it states, or None.

    A name is the first capitalised span that is neither a country, a region nor a data
    source; the countries and regions beside it qualify it. With no such span, a lone
    country or region is itself the subject.
    """
    found = mentions(question, edge)
    names = [item for item in found if item.kind == "name" and not item.after_comma]
    if names:
        head = found.index(names[0])
        return names[0].text, tuple(
            item
            for index, item in enumerate(found)
            if index != head
            and (item.kind in {"country", "state", "admin"} or item.after_comma)
        )
    regions = [item for item in found if item.kind in {"country", "state", "admin"}]
    return (regions[0].text, ()) if lone and len(regions) == 1 else None


def _locators(qualifiers: tuple[Mention, ...]) -> tuple[str | None, tuple[str, ...]]:
    """The qualifier a geocoder understands best, and the finer ones kept for checking."""
    named = {
        "country": [_country_name(q.code) for q in qualifiers if q.kind == "country" and q.code],
        "comma": [q.text for q in qualifiers if q.after_comma and q.kind == "name"],
        "state": [_STATE_NAME[q.code] for q in qualifiers if q.kind == "state" and q.code],
        "admin": [q.text for q in qualifiers if q.kind == "admin"],
    }
    order = [value for key in ("country", "comma", "state", "admin") for value in named[key]]
    return (order[0], tuple(order[1:])) if order else (None, ())


def _unclean(query: str) -> bool:
    """Whether a candidate still carries a possessive or words that are not part of a name."""
    if re.search(r"['’]s?\b|['’]$", query):
        return True
    words = re.findall(r"[^\W\d_][\w'’.-]*", query)
    lower = [
        word
        for word in words
        if word[:1].islower() and word.casefold() not in _SPAN_JOIN | {"the", "a", "an"}
    ]
    return bool(lower)


def _anchored(query: str | None, question: str, edge: str = "") -> str | None:
    """Prefer the proper name the question states when a lexical cut kept clutter.

    A candidate is replaced only when it is missing, administrative-only, or carries
    possessives, qualifiers or predicate words, and the question states a name that the
    candidate contains (or the candidate states nothing at all).
    """
    found = named_subject(question, edge, lone=False)
    if found is None:
        return query
    name = found[0]
    if query is None or not query.strip():
        return name
    if _admin_only(query) and not _admin_only(name):
        return name
    if _unclean(query) and fold(name) in fold(query):
        return name
    return query


def _repaired_place(query: str, question: str) -> tuple[str, tuple[str, ...]] | None:
    """The stated name with its best qualifier, when a lexical cut left clutter or a pronoun.

    "the city" after "its capital Windhoek" points back to the named place; "Hobart,
    Tasmania located" and "the city of Cusco in Peru's Cuzco Department" carry words that are
    not part of the name. Anything already clean is left alone.
    """
    found = named_subject(question)
    if found is None:
        return None
    name, qualifiers = found
    base = query.split(",", 1)[0].strip()
    anaphor = bool(_ANAPHOR.match(base)) or fold(base) in _GENERIC
    if not anaphor and not (_unclean(query) and fold(name) in fold(query)):
        return None
    locator, extras = _locators(qualifiers)
    return (f"{name}, {locator}" if locator else name), extras


def _place_query(question: str) -> tuple[str, str | None, bool] | None:
    text = re.sub(r"[?]+$", "", _norm(question).strip()).strip()
    text = re.sub(r"(?i)^(?:can you |could you |please )?(?:tell me )?", "", text)
    belongs = re.match(
        r"(?i)^(?:which|what) " + _ADMIN
        + r" does (?:the )?(?:(?:city|town|village|municipality) of )?"
        r"([^,?]+?) belong to\b", text
    )
    if belongs:
        return _finish(belongs[1])
    show = re.match(r"(?is)^show me where\s+(.+?)\s+(?:is|are)$", text)
    if show:
        return _finish(show.group(1))
    where_is = re.match(r"(?is)^where\s+(.+?)\s+(?:is|are)$", text)
    if where_is:
        return _finish(where_is.group(1))
    coordinates = _COORD_REQUEST.match(text)
    if coordinates:
        return _finish(text[coordinates.end() :])
    named_coordinates = _COORD_AUX.search(text)
    if named_coordinates:
        named = _after_predicate(named_coordinates[1])
        # A pronoun or framing word is not a place to search for.
        return _finish(named) if _name_like(named) else None
    match = re.match(
        r"(?is)^(?:where(?:'s| is| are)|locate|map of|what is the country of|"
        r"what is the address (?:of|for)|give me the address of)\s+(.+)$",
        text,
    )
    if not match:
        match = re.match(
            r"(?is)^(?:tell me\s+)?(?:what|which)\s+" + _ADMIN + r"\s+(?:is|are)\s+(.+?)\s+"
            r"(?:located\s+)?in$",
            text,
        )
    if not match:
        match = re.match(
            r"(?is)^in\s+(?:what|which)\s+" + _ADMIN + r"\s+(?:is|are)\s+(.+)$",
            text,
        )
    if not match:
        match = re.match(r"(?is)^where\s+in\s+(.+?)\s+(?:is|are)\s+(.+)$", text)
        if match:
            return _finish(f"{match.group(2)}, {match.group(1)}")
        return None
    value = _clean(match.group(1))
    value = re.sub(r"(?i)^(?:the\s+)?(?:" + _ADMIN + r")\s+of\s+", "", value)
    inside = re.match(r"(?is)^(?:the\s+)?(.+?)\s+in\s+(.+)$", value)
    if inside:
        value = f"{inside.group(1)}, {inside.group(2)}"
    return _finish(value)


def _finish(value: str) -> tuple[str, str | None, bool] | None:
    value = _norm(value).strip(" ,;:-").rstrip(" ?.!")
    value, described = _strip_appositive(value)
    if described:
        names = _countries(described)
        if names and not _countries(value):
            value = f"{value}, {_country_name(names[0])}"
    if not value or len(value) > 200 or re.fullmatch(r"[\d\s.,+\-°nsew]+", value.casefold()):
        return None
    if re.match(r"(?i)^(?:it|they)\s+(?:registered|based|located|recorded)\b", value):
        return None
    if value.casefold() in _GENERIC or (_PLACE_SKIP.search(value) and not _POI.search(value)):
        return None
    low = value.casefold()
    if re.search(r"\b(?:nearest|closest)\b", low):
        near = re.match(
            r"(?is)^(?:the\s+)?(?:nearest|closest)\s+(.+?)\s+(?:to|near)\s+(.+)$", value
        )
        if not near or re.search(
            r"(?i)\b(?:me|here|my\s+(?:location|area|hotel|home|work))\b", near.group(2)
        ):
            return None
        value = f"{near.group(1)} near {near.group(2)}"
    qualifier = _no_comma_qualifier(value)
    if qualifier:
        value = qualifier
    base = re.sub(r"(?i)^the\s+", "", value.split(",", 1)[0]).strip()
    subject = (
        base
        if base and not re.search(r"\d", base) and not re.search(r"\b(?:near|in)\b", value, re.I)
        else None
    )
    unique = (
        subject is not None
        and "," not in value
        and not _POI.search(value)
        and not re.search(r"\b(?:near|in)\b", value.casefold())
    )
    return value, subject, unique


def _pair(text: str) -> tuple[float, float] | None:
    lat = re.search(
        r"(?i)\b(?:latitude|lat)\b\s*[:=]?\s*(-?\d{1,3}(?:\.\d+)?)\s*°?\s*(" + _COMPASS + r")?",
        text,
    )
    lon = re.search(
        r"(?i)\b(?:longitude|lon|lng)\b\s*[:=]?\s*(-?\d{1,3}(?:\.\d+)?)\s*°?\s*("
        + _COMPASS
        + r")?",
        text,
    )
    if lat and lon:
        return _signed(float(lat.group(1)), float(lon.group(1)), lat.group(2), lon.group(2))
    dms = re.findall(
        r"(?i)(\d{1,3})\s*°\s*(\d{1,2})\s*['′]\s*(\d{1,2}(?:\.\d+)?)\s*[\"″]?\s*([NSEW])", text
    )
    if len(dms) >= 2:
        values = [
            (-1 if d.upper() in "SW" else 1) * (float(a) + float(b) / 60 + float(c) / 3600)
            for a, b, c, d in dms[:2]
        ]
        return _signed(values[0], values[1], None, None)
    pair = re.search(
        r"(?i)(-?\d{1,3}(?:\.\d+)?)\s*°?\s*(?P<lat_dir>" + _COMPASS + r")?\s*[,;]\s*"
        r"(-?\d{1,3}(?:\.\d+)?)\s*°?\s*(?P<lon_dir>" + _COMPASS + r")?",
        text,
    )
    if pair:
        return _signed(
            float(pair.group(1)),
            float(pair.group(3)),
            pair.group("lat_dir"),
            pair.group("lon_dir"),
        )
    pair = re.search(
        r"(?i)(-?\d{1,3}(?:\.\d+)?)\s*°?\s*(?P<lat_dir>" + _COMPASS + r")\s+"
        r"(-?\d{1,3}(?:\.\d+)?)\s*°?\s*(?P<lon_dir>" + _COMPASS + r")",
        text,
    )
    if pair:
        return _signed(
            float(pair.group(1)),
            float(pair.group(3)),
            pair.group("lat_dir"),
            pair.group("lon_dir"),
        )
    return None


def _signed(
    lat: float, lon: float, lat_dir: str | None, lon_dir: str | None
) -> tuple[float, float] | None:
    if lat_dir and lat_dir.upper().startswith("S"):
        lat = -abs(lat)
    if lon_dir and lon_dir.upper().startswith("W"):
        lon = -abs(lon)
    if abs(lat) > 90 and abs(lon) <= 90:
        lat, lon = lon, lat
    return (lat, lon) if -90 <= lat <= 90 and -180 <= lon <= 180 else None


def _place_call(
    query: str, question: str, *, geocode_first: bool = False
) -> tuple[RecordCall, list[RecordCall]]:
    limit = _opt_limit(question, 50)
    osm: dict[str, JsonValue] = {"query": query}
    if limit is not None:
        osm["limit"] = limit
    places = call("photon", "places.search", **osm)
    geocoded = call("openmeteo", "geocoding.search", name=query, count=min(limit or 10, 100))
    if geocode_first:
        return geocoded, [places]
    alternatives = [] if _POI.search(query) or re.search(r"\d", query) else [geocoded]
    return places, alternatives


def _strip_appositive(value: str) -> tuple[str, str]:
    """Split a comma-qualified name from descriptive clauses that follow it."""
    parts = [part.strip() for part in value.split(",")]
    kept = [parts[0]]
    dropped: list[str] = []
    for part in parts[1:]:
        if not part:
            continue
        if part[:1].islower() or _APPOSITIVE.match(part):
            dropped.append(part)
        else:
            kept.append(part)
    return ", ".join(part for part in kept if part), " · ".join(dropped)


def _region(text: str) -> str | None:
    countries = _countries(text)
    if countries:
        return _country_name(countries[0])
    state = _us_state(text)
    return _STATE_NAME[state] if state else None


def _clause(text: str) -> str:
    found = clauses(_norm(text))
    return found[0].strip(" ,;:-.!") if found else ""


# "... in the Swiss transport feed" says where to look the record up, not which record.
_SOURCE_NOUN = (
    r"\b(?:timetable|schedule|feed|directory|dataset|database|registry|index|catalogue|"
    r"catalog|listing|api|system|service)"
)
_SOURCE_TAIL = re.compile(
    r"(?i)\s+(?:in|from|via|using|through|within|on|according\s+to)\s+(?:the\s+|its\s+|this\s+)?"
    r"(?:[\w'’-]+\s+){0,3}(?:feed|directory|dataset|database|registry|index|catalogue|catalog|"
    r"listing|api)\b(?=\s*(?:[,.?;]|$|\s(?:and|but|under|with)\b))"
)


def _without_source(question: str) -> str:
    """The question with a phrase that names the directory searched taken out."""
    return _SOURCE_TAIL.sub("", question)


def _trim(value: str, edge: str) -> str:
    """Remove domain words and articles from both ends of a phrase."""
    return trim_edges(_norm(value), edge)


def _cluttered(value: str) -> bool:
    """Whether a candidate name still carries the predicate or verb that follows it."""
    return bool(re.search(r"(?i)\b" + _PREDICATE + r"\b", value))


def _name_like(value: str) -> bool:
    """Whether a phrase opens with a capitalised name rather than framing words."""
    head = value.split(",", 1)[0].strip(" ,;:-")
    if not head:
        return False
    return head[:1].isupper() and head.split()[0].casefold() not in _NAME_STOP | _NOT_A_NAME


def _predicate_trim(part: str) -> str:
    """One comma part of a subject, cut where its predicate begins."""
    part = part.strip()
    match = re.search(r"(?i)\b" + _PREDICATE + r"\b", part)
    value = part if match is None or match.start() == 0 else part[: match.start()]
    value = value.strip(" ,;-:")
    if value.casefold() in _TAIL_PREPOSITION:
        return ""
    trailing = "|".join(sorted(_TAIL_PREPOSITION))
    return re.sub(r"(?i)\s+(?:" + trailing + r")$", "", value)


def _after_predicate(value: str) -> str:
    """The name a phrase states before its predicate, keeping a stated qualifier."""
    parts = [_predicate_trim(part) for part in _norm(value).split(",")]
    return ", ".join(part for part in parts if part)


def _subject_after_aux(clause: str) -> str | None:
    """The place named as the subject of an auxiliary verb in the clause."""
    match = re.search(r"(?i)\b" + _AUXILIARY + r"\b", clause)
    if match is None:
        return None
    phrase = _after_predicate(clause[match.end() :])
    inside = re.match(r"(?is)^(.+?)\s+in\s+(.+)$", phrase)
    if inside and (_countries(inside[2]) or _us_state(inside[2])):
        phrase = f"{inside[1]}, {inside[2]}"
    return phrase if _name_like(phrase) else None


# A statement can open with the place it is about and carry no locating cue: "Barcelona
# has a public bike-share system", "Montreal's bike-share: which network is it".
_OPENING_TAIL = re.compile(
    r"(?i)^(?:['’]s)?(?:\s+(?:stations?|stops?|bike[\s-]*share|bike[\s-]*sharing))?"
    r"\s*(?:[:,;]|$|\s+" + _PREDICATE + r"\b)"
)


def _opening_name(clause: str, edge: str) -> str | None:
    """The name a clause opens with when a punctuation mark or predicate follows it.

    A capitalised first word is only a name when the clause goes on to say something
    about it; an imperative or a question word followed by a domain noun is not.
    """
    phrase = leading_phrase(clause)
    if phrase is None:
        return None
    rest = clause.strip()[len(phrase) :]
    if phrase.endswith(("'s", "’s")):
        rest = phrase[-2:] + rest
        phrase = phrase[:-2]
    if not _OPENING_TAIL.match(rest) or not _name_like(phrase):
        return None
    name = _trim(phrase, edge)
    return name or None


def _subject(text: str, edge: str) -> str | None:
    """The place or station named after the last locating cue in a question clause.

    A cue can leave predicate words behind ("Germany have a public bike-share
    system running"); those words are not part of the name, so the auxiliary
    subject is read instead, and a phrase that still carries them is not searched.
    """
    clause, _ = _strip_appositive(_clause(text))
    named = _named_as(clause)
    if named:
        return _trim(named, edge) or None
    found = list(_FOCUS_CUE.finditer(clause))
    value = _trim(clause[found[-1].end() :], edge) if found else ""
    if not value or _cluttered(value):
        after = _subject_after_aux(clause)
        if after:
            value = _trim(after, edge)
    if not value:
        value = _opening_name(clause, edge) or ""
    value = re.sub(r"(?i)['’]s$", "", value).strip(" ,;:-")
    if _cluttered(value):
        head = _after_predicate(value)
        # A trailing predicate is not part of the name, and a bare administrative
        # word before it is still not a place to search.
        if head and head.casefold() != value.casefold() and not _admin_only(head):
            value = head
    if not value or _cluttered(value):
        return None
    return value


def _network_name(value: str) -> str | None:
    """Capitalizing the question or category does not make it an operator name."""
    name = value.strip(" ,;:-")
    if re.search(r"['’]s?$", name):
        # "Oslo's bike-share system" names the place that owns the system, not the system.
        return None
    head, _, rest = name.partition(" ")
    if head.casefold() in _NOT_A_NAME:
        name = rest
    if set(re.split(r"[\s-]+", name.casefold())) - _BIKE_GENERIC_WORD - _NOT_A_NAME:
        return name or None
    return None


def _bike_brand(text: str) -> str | None:
    """Identify a bike-share brand even when the network noun is omitted."""
    for match in _BIKE_BRAND.finditer(text):
        name = _network_name(match.group(1))
        # The directory a question asks about is not one of the networks it lists.
        if name and fold(name) not in _SOURCE_NAMES and _BIKE_SYSTEM_WORD.search(name):
            return name
    return None


def _named_system(text: str) -> str | None:
    for match in _SYSTEM_NAME.finditer(text):
        name = _network_name(match.group(1))
        if name and fold(name) not in _SOURCE_NAMES:
            return name
    return None


_BIKE_MODIFIER = re.compile(
    r"(?i)(?<![\w'’-])([a-z][\w-]*)\s+(?:bike|bicycle|cycle)[\s-]*(?:share|sharing|hire|rental)s?\s+"
    r"(?:system|network|scheme|operator|service)s?\b"
)
_GENERIC_MODIFIER = frozenset(
    """
    public city local new main official regional national urban municipal free electric shared
    existing municipal local metropolitan citywide city-wide any one other its their his her
    """.split()
)


def _lowercase_system(text: str) -> str | None:
    """A network written the way its operator spells it, with no capital letter.

    The word that modifies the network noun is only a candidate. The directory must return
    a record that carries exactly that name before the question is answered from it.
    """
    for match in _BIKE_MODIFIER.finditer(text):
        word = match.group(1)
        low = word.casefold()
        if low in _GENERIC_MODIFIER or low in _BIKE_GENERIC_WORD or low in _NOT_A_NAME:
            continue
        if low in _NAME_STOP or fold(word) in _SOURCE_NAMES:
            continue
        return word
    return None


def _named_as(clause: str) -> str | None:
    """The name a clause introduces with "listed as", "known as" or "recorded as"."""
    match = _NAMING.search(clause)
    if not match:
        return None
    value = match.group(1).strip(" ,;:-")
    # "the Swiss station known as Brig carry" names Brig, not "Brig carry".
    value = re.split(
        r"(?i)\s+(?:is|are|was|were|carry|carries|hold|holds|have|has|show|shows|"
        r"give|gives|record|records|list|lists|provide|provides|apply|applies)\b",
        value,
    )[0]
    return value.strip(" ,;:-") or None


def _qualify(value: str) -> str:
    """Keep a recognised country or state as the qualifier, drop the description after it."""
    parts = [part.strip() for part in value.split(",")]
    if len(parts) < 2:
        return value
    aliases = sorted(_COUNTRY_ALIAS, key=len, reverse=True)
    pattern = re.compile(
        r"(?i)^(?:(?:the\s+)?country\s+of\s+)?(?:the\s+)?("
        + "|".join(re.escape(alias) for alias in aliases)
        + r")(?:['’]s)?\b"
    )
    kept = [parts[0]]
    for part in parts[1:]:
        if not part:
            continue
        country = pattern.match(part)
        if country:
            kept.append(_country_name(_COUNTRY_ALIAS[country.group(1).casefold()]))
            continue
        state = _us_state(part)
        if state and not _POI.search(part) and len(part.split()) <= 3:
            kept.append(_STATE_NAME[state])
            continue
        kept.append(part)
    return ", ".join(part for part in kept if part)


def _normalize_place(phrase: str) -> str | None:
    """Clean a phrase taken from framing text into a place the lookup can carry."""
    head = re.sub(r"(?i)^(?:the|a|an)\s+", "", phrase)
    if not head[:1].isupper():
        return None
    value = re.sub(r"(?i)^the\s+", "", _clean(phrase))
    if not value or value[:1] in "-+0123456789":
        return None
    inside = re.match(r"(?is)^(.+?)\s+in\s+(.+)$", value)
    if inside and (_countries(inside.group(2)) or _us_state(inside.group(2))):
        value = f"{inside.group(1)}, {inside.group(2)}"
    parsed = _finish(_qualify(value))
    return parsed[0] if parsed else None


def _record_object(part: str) -> str | None:
    """The phrase a record question asks about ("... recorded for Valparaiso, ...")."""
    found = list(_RECORD_VERB.finditer(part))
    if not found:
        return None
    match = _POSTPOSITION.search(part[found[-1].end() :])
    if not match:
        return None
    phrase = match.group(1).strip(" ,;:-")
    if _BACKREF.match(phrase) and not re.search(r"(?<![A-Za-z])[A-Z][a-z]", phrase):
        return None
    return _normalize_place(phrase)


_ITSELF = re.compile(r"(?i)\bthe\s+([a-z][a-z-]+)\s+(?:itself|proper)\b")
_CAPITAL_RUN = re.compile(
    r"[A-Z][\w'’.-]*(?:\s+(?:of|the|de|del|di|da|van|von|der|la|le|el|al|and|&)?"
    r"\s*[A-Z0-9][\w'’.-]*)*"
)
_DESCRIBED_NAME = re.compile(
    r"^(?:The|An?)\s+(?:[a-z][\w'’-]*\s+){1,4}"
    r"([A-Z][\w'’.-]*(?:\s+[A-Z][\w'’.-]*){0,3})\s+" + _PREDICATE + r"\b"
)


def _place_noun(word: str) -> bool:
    """Whether a type word names a kind of place ("island", "city", "waterfall")."""
    return bool(
        _POI.search(word)
        or re.fullmatch(
            r"(?i)(?:city|town|village|municipality|region|country|state|province|county|"
            r"waterfall|falls|valley|peninsula|volcano|glacier|desert|canyon|forest)",
            word,
        )
    )


def _identified_place(question: str) -> str | None:
    """A place the question points back to as "the island itself", named earlier.

    The type word picks the capitalised phrase that carries it ("Mackinac Island"),
    so a capitalised first word of another clause is not taken for the place.
    """
    for noun in (found[1].casefold() for found in _ITSELF.finditer(question)):
        for run in _CAPITAL_RUN.finditer(question):
            words = run.group(0).split()
            if len(words) > 1 and noun in (word.casefold() for word in words):
                return _normalize_place(run.group(0))
    return None


def _described_name(part: str) -> str | None:
    """The name inside a statement's subject: "The two-tiered waterfall Gullfoss is ..."."""
    match = _DESCRIBED_NAME.match(part.strip())
    return _normalize_place(match.group(1)) if match else None


def _asked_place(question: str) -> str | None:
    """The place a long question names, whether in its request clause or its framing."""
    identified = _identified_place(question)
    if identified:
        return identified
    parts = clauses(_norm(question))
    for part in parts:
        if not _ASK_START.match(part):
            continue
        phrase = _record_object(part)
        if phrase:
            return phrase
    for part in parts:
        if _ASK_START.match(part):
            continue
        for candidate in (
            leading_phrase(part),
            _described_name(part),
            focus_phrase(part, _STATEMENT_CUE, proper=True),
        ):
            value = _normalize_place(candidate) if candidate else None
            if value:
                return value
    return _stated_place(question)


def _stated_place(question: str) -> str | None:
    """The one place a question names, with its qualifier, wherever the request puts it.

    A question that states two different names is not read this way; the caller asks.
    """
    found = mentions(question)
    if sum(1 for item in found if item.kind == "name" and not item.after_comma) != 1:
        return None
    stated = named_subject(question)
    if stated is None:
        return None
    name, qualifiers = stated
    locator, _ = _locators(qualifiers)
    return _normalize_place(f"{name}, {locator}" if locator else name)


def _asked_fields(question: str) -> frozenset[str]:
    """Which record fields the question asks for, using its own field vocabulary."""
    low = question.casefold()
    return frozenset(
        name
        for name, pattern in _FIELD_TERMS.items()
        if re.search(r"\b(?:" + pattern + r")\b", low)
    )


def _selected(
    route: Route,
    *,
    target: str | None = None,
    region: str | None = None,
    region_codes: tuple[str, ...] = (),
    fields: tuple[str, ...] = (),
    demand: tuple[str, ...] = (),
    exclude: tuple[str, ...] = (),
) -> Route:
    """Hand a lookup to the selection engine, keeping weather routing untouched."""
    if route.kind != "lookup" or not route.calls:
        return route
    return PlaceRoute(
        calls=route.calls,
        alternatives=route.alternatives,
        subject=route.subject,
        unique=route.unique,
        limit=route.limit,
        scope=route.scope,
        target=target,
        region=region,
        region_codes=region_codes,
        fields=fields,
        demand=demand,
        exclude=exclude,
    )


def _codes_for_city(question: str, city: str, country: str, state: str | None) -> Route | None:
    """Postal codes for a named city, from the postal publisher or the city gazetteer."""
    limit = _limit(question)
    if country == "US":
        if not state:
            return Route(
                clarify=f"Which US state is {city} in?",
                scope="US postal codes by city need a state",
            )
        alternative = call(
            "openmeteo",
            "geocoding.search",
            name=f"{city}, {_STATE_NAME[state]}",
            count=min(limit or 10, 100),
        )
        return _selected(
            Route(
                calls=[
                    call("zippopotam", "city.postal_codes", country="US", state=state, city=city)
                ],
                alternatives=[alternative],
                subject=city,
                limit=limit,
                scope=f"US postal codes for {city}, {_STATE_NAME[state]}",
            ),
            target=city,
            region=_STATE_NAME[state],
            region_codes=("US",),
            fields=_POSTAL_FIELDS,
        )
    name = _country_name(country)
    code = None if country in {"US?", "??"} else country
    return _selected(
        Route(
            calls=[
                call(
                    "openmeteo",
                    "geocoding.search",
                    name=f"{city}, {name}",
                    count=min(limit or 10, 100),
                )
            ],
            subject=city,
            limit=limit,
            scope=f"Geocoded postal codes for {city}, {name}",
        ),
        target=city,
        region_codes=(code,) if code else (),
        fields=_PLACE_FIELDS,
    )


def _postal_for_place(question: str, phrase: str) -> Route | None:
    """The postal codes that serve a place named in framing text."""
    countries = _countries(phrase) or _countries(question)
    state = _us_state(phrase) or _us_state(question)
    if len(countries) > 1:
        return Route(
            clarify="Which country's postal codes do you want?", scope="Postal code country choice"
        )
    country = countries[0] if countries else ("US" if state else None)
    city = re.sub(r"(?i)^the\s+", "", phrase.split(",", 1)[0]).strip(" ,;:-")
    if not city:
        return None
    if country is None:
        return Route(
            clarify=f"Which country is {city} in?", scope="Postal codes by city need a country"
        )
    return _codes_for_city(question, city, country, state)


def _strip_country(text: str, code: str) -> str:
    aliases = {alias for alias, value in _COUNTRY_ALIAS.items() if value == code}
    aliases.add(_country_name(code).casefold())
    for alias in sorted(aliases, key=len, reverse=True):
        text = re.sub(
            r"(?i),?\s*(?:the\s+)?(?:country\s+of\s+)?" + re.escape(alias) + r"\s*$", "", text
        )
    return text.strip(" ,;-")


# Zippopotam keys the United Kingdom by outward code and Canada by forward sortation area.
_PARTIAL_POSTAL = {
    "CA": r"(?<![A-Z0-9])([ABCEGHJ-NPRSTVXY]\d[ABCEGHJ-NPRSTV-Z])(?![A-Z0-9])",
    "GB": r"(?<![A-Z0-9])([A-Z]{1,2}\d[A-Z\d]?)(?![A-Z0-9])",
}


def _postal_code(
    text: str, country: str | None, *, partial: bool = False
) -> tuple[str, str] | None:
    if partial and country in _PARTIAL_POSTAL:
        found = re.search(_PARTIAL_POSTAL[country], text, re.I)
        return (found.group(1).upper(), country) if found else None
    if country == "US":
        plus = re.search(r"(?<![\d.])(\d{5})-(\d{4})(?!\d)", text)
        if plus:
            return plus.group(0), "zip+4"
        match = re.search(r"(?<![\d.])(\d{5})(?!\d)", text)
        return (match.group(0), "US") if match else None
    patterns = {
        "CA": r"(?<![A-Z0-9])([ABCEGHJ-NPRSTVXY]\d[ABCEGHJ-NPRSTV-Z][ -]?\d[ABCEGHJ-NPRSTV-Z]\d)"
        r"(?![A-Z0-9])",
        "GB": r"(?<![A-Z0-9])([A-Z]{1,2}\d[A-Z\d]?\s?\d[A-Z]{2})(?![A-Z0-9])",
        "NL": r"(?<![A-Z0-9])(\d{4}\s?[A-Z]{2})(?![A-Z0-9])",
    }
    if country in patterns:
        match = re.search(patterns[country], text if country in {"CA", "GB", "NL"} else text, re.I)
        return (match.group(1).upper(), country) if match else None
    if country:
        split = re.search(r"(?<![\d.])(\d{3,5})[ -](\d{2,4})(?![\d.])", text)
        if split and not _YEAR_OR_DECADE.match(split.group(0)):
            return split.group(0).upper(), country
        # A local code can be four digits. Only explicit labels override the date check.
        if label := _POSTAL.search(text):
            numbered = re.match(r"\s*[:#]?\s*(\d{4})\b(?![-–—]\d)", text[label.end() :])
            if numbered:
                return numbered[1], country
        match = re.search(
            r"(?<![A-Za-z0-9])([A-Za-z0-9][A-Za-z0-9-]*\d[A-Za-z0-9-]*)"
            r"(?![A-Za-z0-9])",
            text,
        )
        if match and not _YEAR_OR_DECADE.match(match.group(1)):
            return match.group(1).upper(), country
        return None
    for code in ("CA", "GB", "NL"):
        match = re.search(patterns[code], text)
        if match:
            return match.group(1).upper(), code
    for match in re.finditer(r"(?<![\d.])(\d{5})(?!\d)|(?<![\d.])(\d{4,6})(?!\d)", text):
        value = match.group(1) or match.group(2)
        if _YEAR_OR_DECADE.match(value):
            continue
        return value, "US?" if len(value) == 5 else "??"
    return None


def _postal_route(question: str, *, kind: Literal["lookup", "weather"] = "lookup") -> Route | None:
    words = _POSTAL.search(question)
    if words is None and _postal_code(question, None) is None:
        return None
    if words is not None and _pair(question) is not None and _postal_code(question, None) is None:
        # Postal vocabulary beside a coordinate pair is a reverse lookup, not a code.
        return None
    countries = _countries(question)
    state = _us_state(question)
    if "GE" in countries and state == "GA":
        if re.search(r"(?i)\bzip\b", question) and "US" not in countries:
            countries = []
        else:
            georgia = _georgia(question, countries, state)
            if isinstance(georgia, Route):
                return georgia
            countries, state = georgia
    if len(countries) > 1:
        return Route(
            clarify="Which country is the postal code in?", scope="Postal code country choice"
        )
    country = countries[0] if countries else ("US" if state else None)
    word = words.group(0).casefold().replace(" ", "") if words else ""
    if word in {"zip", "zipcode"} and country is None:
        country = "US"
    if country is None and not words and not state:
        inferred = _postal_code(question, None)
        if inferred and inferred[1] in {"CA", "GB", "NL"}:
            country = inferred[1]
        else:
            bare = re.search(
                r"(?i)\b(?:what|which)\s+(?:city|town|place|country)\s+is\s+(\d{5})\b|"
                r"\bwhere\s+is\s+(\d{5})\b",
                question,
            )
            if bare:
                value = bare.group(1) or bare.group(2)
                return Route(
                    clarify=f"Which country is postal code {value} in?",
                    scope="Postal code country choice",
                )
            return None
    probe = question if words else re.sub(r"\b(?:19|20)\d{2}\b", " ", question)
    code = _postal_code(probe, country)
    if code is None and words and country in _PARTIAL_POSTAL:
        # The question names the postal area itself, so a partial code is the subject.
        code = _postal_code(probe, country, partial=True)
    if code is None and not words:
        return None
    if code is None:
        if re.search(r"(?i)\b(?:zip|postal|post)\s*codes\b", question):
            return None
        if _MAP_CUE.search(question):
            return None
        asked = _asked_fields(question)
        if asked - {"postal", "city"} and not _POSTAL_CUE.search(question):
            return None
        if kind == "lookup":
            phrase = _asked_place(question)
            if phrase:
                coded = _postal_for_place(question, phrase)
                if coded is not None:
                    return coded
        return Route(
            clarify=f"Which postal code in {_country_name(country)}?"
            if country
            else "Which postal code and country?",
            scope="Postal code lookup needs a code",
        )
    value, resolved = code
    if resolved == "zip+4":
        return Route(
            clarify="ZIP+4 is not supported; provide the five-digit ZIP code.",
            scope="US ZIP code lookup",
        )
    if resolved in {"US?", "??"}:
        return Route(
            clarify=f"Which country is postal code {value} in?", scope="Postal code country choice"
        )
    if resolved not in _COUNTRY_NAMES:
        return Route(unsupported="Postal-code lookup is not available for that country.")
    if resolved == "CA" and re.fullmatch(r"[a-z]\d[a-z](?:\s*\d[a-z]\d)?", value, re.I):
        prefix = value[:3].upper()
        return _selected(
            Route(
                calls=[call("zippopotam", "postal.lookup", country="CA", postal_code=prefix)],
                kind=kind,
                scope=f"Canadian postal area {prefix}. Locality for the prefix only.",
            ),
            fields=_PLACE_FIELDS,
        )
    if resolved == "GB" and re.fullmatch(r"[A-Z]{1,2}\d[A-Z\d]?", value):
        return _selected(
            Route(
                calls=[call("zippopotam", "postal.lookup", country="GB", postal_code=value)],
                kind=kind,
                scope=f"UK postcode district {value}. Locality for the outward code only.",
            ),
            fields=_PLACE_FIELDS,
        )
    if resolved not in _ZIPPO:
        name = _country_name(resolved)
        options: dict[str, JsonValue] = {"query": f"{value}, {name}"}
        if limit := _opt_limit(question, 50):
            options["limit"] = limit
        return _selected(
            Route(
                calls=[call("photon", "places.search", **options)],
                kind=kind,
                scope=f"Postal code {value} place lookup in {name}",
            ),
            region_codes=(resolved,),
            fields=_PLACE_FIELDS,
        )
    alternatives: list[RecordCall] = []
    query = f"{value}, {_country_name(resolved)}"
    alt: dict[str, JsonValue] = {"query": query}
    if limit := _opt_limit(question, 50):
        alt["limit"] = limit
    if len(query) <= 200:
        alternatives.append(call("photon", "places.search", **alt))
    label = "US ZIP code" if resolved == "US" else f"Postal code {value}"
    return _selected(
        Route(
            calls=[call("zippopotam", "postal.lookup", country=resolved, postal_code=value)],
            alternatives=alternatives,
            kind=kind,
            scope=f"{label} place lookup in {_country_name(resolved)}",
        ),
        target=value,
        region_codes=(resolved,),
        fields=_POSTAL_FIELDS,
    )


def _city_postal(question: str) -> Route | None:
    text = _norm(question).strip().rstrip("?")
    # A directive after the postal noun ("ZIP codes: list the first five") is an
    # instruction for the answer, not part of the place the question names.
    locator = re.split(
        r"\s*[:;]\s*|\s*,\s*(?=(?:list|show|give|return|name|including|with)\b)",
        text,
        maxsplit=1,
    )[0]
    locator = locator if _POSTAL_NOUN.search(locator) else text
    match = re.match(
        r"(?is)^(?:(?:give|show|list|find|return)\s+(?:me\s+)?)?"
        r"(?:what(?:'s| is| are)\s+(?:the\s+)?)?(?:the\s+)?(?:first|top|next\s+)?\s*"
        r"(?:\d{1,3}|one|two|three|four|five|six|seven|eight|nine|ten)?\s*"
        r"(?:(?:zip|postal|post)\s*codes?|postcode|zip)\s+"
        r"(?:for|in|of|(?:that|which)\s+(?:serve[sd]?|serving|cover(?:s|ed|ing)?|"
        r"include[sd]?|including)|serving|covering|including|used\s+by|assigned\s+to|"
        r"belong(?:s)?\s+to)\s+(.+)$",
        locator,
    ) or re.match(
        r"(?is)^(?:what(?:'s| is)\s+)?(?:\d{1,3}\s+)?(.+?)(?:'s)?\s+"
        r"(?:(?:zip|postal|post)\s*codes?|postcode|zip)$",
        locator,
    )
    if not match:
        return None
    tail = re.sub(r"(?i)\s+\d{5}(?:-\d{4})?\s*$", "", match.group(1).strip())
    tail, _ = _strip_appositive(tail)
    if not tail or re.search(r"\d{4,}", tail):
        return None
    if (
        re.search(r"(?i)\b\d+\s+\w", tail)
        and re.search(r"(?i)\b(?:street|st|avenue|ave|road|rd|lane|drive|boulevard|blvd)\b", tail)
    ) or re.search(r"(?i)\b(?:suite|floor|unit|po box|embassy|consulate)\b", tail):
        return Route(unsupported="street-address to postal-code conversion is not available.")
    countries = _countries(tail)
    state = _us_state(tail)
    if "GE" in countries and state == "GA":
        if re.search(r"(?i)\bzip\b", question) and "US" not in countries:
            countries = []
        else:
            georgia = _georgia(question, countries, state)
            if isinstance(georgia, Route):
                return georgia
            countries, state = georgia
    if len(countries) > 1:
        return Route(
            clarify="Which country's postal codes do you want?", scope="Postal code country choice"
        )
    country = countries[0] if countries else ("US" if state else None)
    if country is None and re.search(r"(?i)\bzip\b", question):
        country = "US"
    city = tail
    if state:
        code, name = state, _STATE_NAME[state]
        city = re.sub(r"(?i),\s*(?:" + code + r"|" + re.escape(name) + r")\b", "", city)
        city = re.sub(r"(?i)\s+in\s+(?:" + code + r"|" + re.escape(name) + r")\b", "", city)
    if country:
        aliases = sorted(
            (alias for alias, code in _COUNTRY_ALIAS.items() if code == country),
            key=len,
            reverse=True,
        )
        for alias in aliases:
            city = re.sub(r"(?i),\s*" + re.escape(alias) + r"$", "", city)
            city = re.sub(r"(?i)\s+in\s+" + re.escape(alias) + r"$", "", city)
            city = re.sub(r"(?i),?\s*(?:the\s+)?country of\s+" + re.escape(alias) + r"$", "", city)
    city = _clean(city).strip(" ,;:-")
    city = re.sub(r"(?i)\bnew york city\b|\bnyc\b", "New York", city)
    city = re.sub(r"(?i)\bwashington\s*,?\s*d\.?c\.?\b", "Washington", city)
    city = re.sub(r"(?i)^st\.?\s+", "Saint ", city)
    city = re.sub(r"(?i)^ft\.?\s+", "Fort ", city)
    if not city:
        return None
    if country is None:
        return Route(
            clarify="Which country and, for the US, which state?",
            scope="Postal codes by city need a country",
        )
    return _codes_for_city(question, city, country, state)


def _no_comma_qualifier(value: str) -> str | None:
    if "," in value or len(value.split()) < 2:
        return None
    low = value.casefold()
    qualifiers = sorted(
        (alias for alias in _COUNTRY_ALIAS if low.endswith(" " + alias)), key=len, reverse=True
    )
    qualifiers += [name for name in _STATE_NAMES if low.endswith(" " + name)]
    for qualifier in qualifiers:
        if len(value) <= len(qualifier) + 1:
            continue
        # The preposition that introduced the qualifier is not part of the name.
        head = _DANGLING_PREPOSITION.sub("", value[: -len(qualifier)].rstrip()).strip()
        return f"{head}, {value[-len(qualifier) :]}" if head else value[-len(qualifier) :]
    return None


def _canonical(value: str) -> str:
    result = re.sub(r"(?i)^the\s+US$", "United States", value)
    result = re.sub(r"(?i)^the\s+UK$", "United Kingdom", result)
    result = re.sub(r"(?i),\s*(?:the\s+)?US\b", ", United States", result)
    result = re.sub(r"(?i),\s*(?:the\s+)?UK\b", ", United Kingdom", result)
    for code in _countries(value):
        aliases = [alias for alias, alias_code in _COUNTRY_ALIAS.items() if alias_code == code]
        result = re.sub(
            r"(?i)(?<=[,\s])(?:" + "|".join(re.escape(alias) for alias in aliases) + r")(?=$|[,])",
            _country_name(code),
            result,
        )
    return _norm(result)


def _weather(question: str) -> Route | None:
    if not _WEATHER.search(question) or _WEATHER_SKIP.search(question):
        return None
    if _RADIUS.search(question):
        return Route(
            unsupported="radius-constrained weather lookup is not available.",
            kind="weather",
        )
    if re.search(r"(?i)\b(?:what was|what were|historic|historical)\b", question):
        return Route(
            unsupported="historical weather is not available; current forecasts only.",
            kind="weather",
        )
    if re.search(r"(?i)\b(?:alerts?|warnings?|advisories?)\b", question):
        state = _us_state(question)
        if state:
            return Route(
                calls=[call("nws", "alerts.active", area=state)],
                kind="weather",
                limit=_limit(question),
                scope=f"NWS active weather alerts for {_STATE_NAME[state]}",
            )
        if _countries(question) == ["US"]:
            return Route(
                calls=[call("nws", "alerts.active")],
                kind="weather",
                limit=_limit(question),
                scope="NWS active weather alerts in the United States",
            )
        if _countries(question):
            return Route(
                unsupported="active weather alerts are available for the United States only.",
                kind="weather",
            )
        return Route(
            clarify="Which US state should I check for weather alerts?",
            kind="weather",
            scope="Weather alerts need a US state",
        )
    pair = _pair(question)
    if pair:
        return Route(
            calls=[call("openmeteo", "forecast.get", latitude=pair[0], longitude=pair[1])],
            kind="weather",
            scope=f"Weather at {pair[0]:g}, {pair[1]:g}",
        )
    if (
        _POSTAL.search(question)
        or _countries(question)
        or _us_state(question)
        or _postal_code(question, None)
    ):
        postal = _postal_route(question, kind="weather")
        if postal is not None:
            return postal
    marker = re.search(
        r"(?i)\b(?:weather|forecast|temperatures?|rain|raining|snow|snowing|wind|humidity|"
        r"sunny|cloudy|storm|precipitation|hot|cold|warm)\b",
        question,
    )
    rest = question[marker.end() :] if marker else question
    rest = re.sub(
        r"(?i)\b(?:at the moment|right now|currently)\s+(?=(?:in|at|near)\b)", "", rest
    )
    rest = forecast.strip_period(rest)
    rest = re.sub(
        r"(?i)^\s*(?:will it (?:get|be)|(?:should|can|could) (?:i|we) expect)\b", "", rest
    )
    rest = re.sub(
        r"(?i)^\s*(?:forecast|like|be like|is|will be)?\s*(?:it\s+)?"
        r"(?:(?:in|at|for|around|near|on|of)\b)?\s*",
        "",
        rest,
    )
    rest = re.sub(
        r"(?i)(?:^|\s+)(?:right now|currently)\b.*$",
        "",
        rest,
    ).rstrip("? ")
    rest = re.sub(r"(?i)\s+(?:in|degrees?)\s*(?:celsius|fahrenheit|centigrade|c|f)\b.*$", "", rest)
    rest = re.sub(r"(?i)^\s*(?:celsius|fahrenheit|centigrade|c|f)\b.*$", "", rest)
    rest = re.sub(r"(?i)\s+(?:over|for|on|in|at)\s*$", "", rest)
    place = _clean(rest)
    if not place and marker is not None:
        before = question[: marker.start()]
        before = re.sub(
            r"(?i)^(?:what(?:'s| is)|how(?:'s| is)|is|will|tell me|the|weather|forecast)\b\s*",
            "",
            before,
        )
        place = _clean(before)
    if re.fullmatch(
        r"(?i)(?:the|a|an|it|this|that|there|here|(?:the\s+)?(?:current|local|latest))", place
    ):
        place = ""
    if not place:
        return Route(
            clarify="Which place or coordinates should I use for the weather?",
            kind="weather",
            scope="Weather lookup needs a place",
        )
    if _admin_only(place):
        return Route(
            clarify=f"Which city or postal code in {place}?",
            kind="weather",
            scope="Weather lookup needs a city",
        )
    if re.fullmatch(r"\d{4,6}", place):
        return Route(
            clarify=f"Which country is postal code {place} in?",
            kind="weather",
            scope="Weather lookup needs a country",
        )
    if re.fullmatch(r"(?i)(?:me|here|my\s+(?:location|area|home|work)|where i am)", place):
        return Route(
            clarify="Which city or postal code should I use for the weather?",
            kind="weather",
            scope="Weather lookup needs a place",
        )
    parsed = _finish(place)
    if parsed is None:
        return Route(
            clarify="Which place or postal code should I use for the weather?",
            kind="weather",
            scope="Weather lookup needs a place",
        )
    query, subject, unique = parsed
    name = _canonical(query)
    if "," in name:
        town, _, state = name.partition(",")
        if state.strip() in _STATE_NAME:
            name = f"{town}, {_STATE_NAME[state.strip()]}"
    limit = _opt_limit(question, 100)
    alt: dict[str, JsonValue] = {"query": name}
    if limit is not None:
        alt["limit"] = min(limit, 50)
    return Route(
        calls=[call("openmeteo", "geocoding.search", name=name, count=min(limit or 10, 100))],
        alternatives=[call("photon", "places.search", **alt)],
        kind="weather",
        subject=subject,
        unique=unique,
        limit=limit,
        scope=f"Weather location search for {_short(name)}",
    )


def _reverse(question: str) -> Route | None:
    pair = _pair(question)
    if pair is None:
        if (
            re.search(r"(?i)\b(?:latitude|longitude|lat|lon|lng)\b", question)
            and re.search(r"\d", question)
            and re.search(r"(?i)\b(?:what|where|which|reverse)\b", question)
        ):
            return Route(
                clarify="Provide both latitude and longitude, for example 40.7128, -74.0060.",
                scope="Reverse geocoding needs both coordinates",
            )
        return None
    if _WEATHER.search(question):
        return None
    if not _REVERSE_ASK.search(question) or re.search(
        r"(?i)\b(?:distance|directions|route|how far|drive)\b", question
    ):
        return None
    limit = _opt_limit(question, 20)
    if limit is None and _POI.search(question):
        # A named feature in the question means the enclosing city alone will not do.
        limit = 5
    options: dict[str, JsonValue] = {"latitude": pair[0], "longitude": pair[1]}
    if limit is not None:
        options["limit"] = limit
    return _selected(
        Route(
            calls=[call("photon", "places.reverse", **options)],
            limit=_limit(question),
            scope=f"Reverse geocoding for {pair[0]:g}, {pair[1]:g}",
        ),
        fields=_PLACE_FIELDS,
    )


def _holidays(question: str) -> Route | None:
    if not re.search(r"(?i)\bholidays?\b", question):
        return None
    if re.search(
        r"(?i)\b(?:holiday inn|holiday hotel|holiday resort|holiday park|holiday package|"
        r"holiday deal|school holidays?|university holidays?)\b",
        question,
    ):
        return None
    countries = _countries(question)
    state = _us_state(question)
    explicit = bool(re.search(r"(?i)\b(?:public|national|bank|federal|statutory)\b", question))
    if (
        not explicit
        and not countries
        and not re.search(
            r"(?i)\b(?:19|20)\d{2}\b|january|february|march|april|may|june|july|august|"
            r"september|october|november|december",
            question,
        )
    ):
        return None
    if re.search(r"(?i)\b(?:england|scotland|wales|northern ireland)\b", question):
        return Route(
            unsupported="public holiday calendars are available by country, not by UK nation."
        )
    if len(countries) > 3:
        return Route(
            clarify="Which country's public holidays?", scope="Public holidays need a country"
        )
    if not countries:
        if state:
            return Route(
                unsupported="public holiday calendars are available by country, not by US state."
            )
        return Route(
            clarify="Which country's public holidays?", scope="Public holidays need a country"
        )
    if "GE" in countries and state == "GA":
        georgia = _georgia(question, countries, state, holidays=True)
        if isinstance(georgia, Route):
            return georgia
        countries, state = georgia
    years = [int(value) for value in re.findall(r"\b(19\d{2}|20\d{2}|2100)\b", question)]
    if not years:
        if re.search(r"(?i)\b(?:this year|current year|upcoming|next holiday)\b", question):
            years = [date.today().year]
        elif re.search(r"(?i)\bnext year\b", question):
            years = [date.today().year + 1]
        elif re.search(r"(?i)\blast year\b", question):
            years = [date.today().year - 1]
        elif re.search(
            r"(?i)\b(?:january|february|march|april|may|june|july|august|september|"
            r"october|november|december)\b",
            question,
        ):
            years = [date.today().year]
        else:
            return Route(
                clarify="Which year of public holidays?", scope="Public holidays need a year"
            )
    if len(countries) * len(years) > 3:
        return Route(
            clarify="Which single country and year should I use?",
            scope="Public holidays need one country and year",
        )
    names = ", ".join(_country_name(code) for code in countries)
    return Route(
        calls=[
            call("nagerdate", "holidays.list", year=year, country=code)
            for code in countries
            for year in years
        ],
        limit=_limit(question),
        scope=f"Public holidays for {names} in {', '.join(map(str, years))}",
    )


def _vin(question: str) -> Route | None:
    bare = re.fullmatch(r"[A-HJ-NPR-Z0-9]{17}", question.strip(" ?."), re.I)
    if bare:
        return Route(
            calls=[call("nhtsa", "vehicles.decode_vin", vin=question.strip(" ?.").upper())],
            scope="NHTSA VIN decode",
        )
    if not _VIN.search(question) and not re.search(
        r"(?i)\b(?:decode|decode vin|what car is|what vehicle is)\b", question
    ):
        return None
    compact = re.sub(r"[\s-]", "", question).upper()
    token = _VIN_TOKEN.search(compact) or _VIN_TOKEN.search(question.upper())
    if token is None:
        if re.search(
            r"(?i)\b(?:price|cost|how much|buy|report|service|history|how to|what is a vin|"
            r"where is the vin|location of the vin|meaning)\b",
            question,
        ):
            return None
        return Route(
            clarify="Provide a VIN of 11–17 characters using A–Z and 0–9, excluding I, O and Q.",
            scope="VIN decode needs a VIN",
        )
    if _RECALL.search(question) and not re.search(r"(?i)\bdecode\b", question):
        return Route(
            clarify="NHTSA recall lookup needs make, model and model year, not a VIN alone.",
            scope="Vehicle recalls need make, model and year",
        )
    return Route(
        calls=[call("nhtsa", "vehicles.decode_vin", vin=token.group(0))], scope="NHTSA VIN decode"
    )


_MAKE_I = re.compile(_MAKE.pattern, re.I)
_MODEL_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9'’./+-]*|[,;:.!?]")
_MODEL_STOP = frozenset(
    """
    a an the this that these those my our your his her its their
    any some all both each every no not and or but if then than so as because due when after
    is are was were be been being am do does did have has had can could would should
    will shall may might must about at by for from in into of off on onto over to
    under up via with without i we you he she it they me us them
    please tell show list give find return check provide need want looking
    recall recalls recalled get got subject subjected safety vehicle vehicles car cars
    truck trucks suv suvs auto automobile pickup pickups model year years
    """.split()
)
_MODEL_COMPONENT = frozenset(
    """
    airbag airbags brake brakes tyre tyres tires tire fuel pump seat seats seatbelt
    transmission engine electrical steering suspension wiring battery door doors
    latch latches roof sunroof windshield wiper wipers axle wheel wheels rim rims
    software camera cameras sensor sensors display infotainment
    """.split()
)
_YEAR = re.compile(r"(?:19|20)\d{2}")


def _model_name(question: str, start: int, end: int) -> str:
    """The model badge beside the make, bounded by punctuation or a stop word."""
    names: list[str] = []

    def usable(token: str) -> bool:
        low = token.casefold().strip(".")
        return (
            bool(token)
            and token[0].isalnum()
            and low not in _MODEL_STOP
            and low not in _MODEL_COMPONENT
            and not _YEAR.fullmatch(token)
            and not _MAKE_I.fullmatch(token)
        )

    started = False
    for token in _MODEL_TOKEN.finditer(question[end:]):
        value = token.group(0)
        if not started:
            # Framing words and the model year can sit between the make and the badge.
            if value[:1].isalnum() and (
                value.casefold() in _MODEL_FILLER or _YEAR.fullmatch(value)
            ):
                continue
            if not usable(value):
                break
            started = True
        if not usable(value):
            break
        names.append(value)
        if len(names) == 3 or len(" ".join(names)) >= 40:
            break
    if not names:
        for token in reversed(list(_MODEL_TOKEN.finditer(question[:start]))):
            value = token.group(0)
            if not usable(value):
                break
            names.insert(0, value)
            if len(names) == 3 or len(" ".join(names)) >= 40:
                break
    return " ".join(names).strip(" ,;:-.")


def _singular_model(model: str, *, plural: bool = False) -> str:
    """Drop an English plural from a model badge the way a directory spelling expects."""
    tokens = model.split()
    if not tokens:
        return model
    last = tokens[-1]
    low = last.casefold()
    if low.endswith("as") and not plural:
        return model
    if len(last) < 4 or not low.endswith("s") or low.endswith(("ss", "us", "is")):
        return model
    if low.endswith("ies") and len(last) > 5:
        tokens[-1] = last[:-3] + "y"
    elif low.endswith(("ses", "ches", "shes", "xes", "zes")):
        tokens[-1] = last[:-2]
    else:
        tokens[-1] = last[:-1]
    return " ".join(tokens)


def _concern(question: str, avoid: set[str]) -> tuple[str, ...]:
    """Content words from the defect or symptom the question describes."""
    match = _CONCERN_CUE.search(question)
    if not match:
        return ()
    tail = question[match.end() :]
    tail = re.split(r"(?i)\?|;|,\s*and\b|\.\s|\band\s+(?:which|what|who|when)\b", tail)[0]
    # The vehicle the question names ends the concern: "the driveshaft on the 2015 Subaru".
    year = _YEAR.search(tail)
    if year:
        tail = tail[: year.start()]
    terms: list[str] = []
    for word in re.findall(r"[A-Za-z][A-Za-z-]{2,}", tail):
        low = word.casefold()
        if low in _CONCERN_STOP or low in avoid or low in terms:
            continue
        # A model badge cut at its digit ("CX-5" read as "cx-") is not a concern either.
        if low.endswith("-") and any(item.startswith(low) for item in avoid):
            continue
        terms.append(low)
    return tuple(terms[:6])


# The vehicle's own maker is ruled out as the filer ("rather than Ford", "and not by Ford",
# "other than Ford") or implied out by naming a supplier as the filer.
_FILER_NEGATION = (
    r"(?:rather\s+than|instead\s+of|other\s+than|apart\s+from|aside\s+from|except(?:\s+for)?|"
    r"excluding|besides|not\s+(?:(?:filed|issued|made|reported|submitted|initiated)\s+)?"
    r"(?:by|from))"
)
_SUPPLIER_FILER = re.compile(
    r"(?i)\b(?:filed|issued|made|reported|submitted|initiated|recalled)\s+by\s+(?:an?\s+|the\s+)?"
    r"(?:(?:parts?|component|equipment|tire|tyre|brake|airbag|seat)\s+)?"
    r"(?:suppliers?|vendors?|sub-?contractors?|third[\s-]party)\b"
)


def _excluded_filer(question: str, spelled: str, make: str) -> tuple[str, ...]:
    """The make a recall question rules out as its filer, or nothing."""
    if re.search(
        r"(?i)\b" + _FILER_NEGATION + r"\s+(?:[a-z]+\s+){0,3}" + re.escape(spelled) + r"\b",
        question,
    ):
        return (fold(make),)
    return (fold(make),) if _SUPPLIER_FILER.search(question) else ()


def _vehicle_make(question: str) -> re.Match[str] | None:
    """The make the vehicle carries, not a part word that is also a make ("seat belt").

    Several words in a question can spell a make; the one beside a model year belongs to
    the vehicle. With no year to anchor on, the first is used as before.
    """
    found = list(_MAKE_I.finditer(question))
    years = [m.start() for m in _YEAR.finditer(question)]
    if len(found) < 2 or not years:
        return found[0] if found else None
    return min(found, key=lambda m: min(abs(m.start() - y) for y in years))


def _recalls(question: str) -> Route | None:
    if not _RECALL.search(question):
        return None
    if re.search(
        r"(?i)\b(?:product|food|drug|medical|fda|cpsc|consumer product|generator|"
        r"lawn mower|lawnmower|snowblower|outboard|boat|bicycle)\b",
        question,
    ):
        return None
    question = question.rstrip("? ")
    make_match = _vehicle_make(question)
    if (
        re.search(r"(?i)\b(?:how many|total|number of|count|most|highest|top)\b", question)
        and not make_match
    ):
        return Route(
            unsupported="NHTSA recall search needs one make, model and model year.",
            scope="Vehicle recall aggregate counts are not available",
        )
    make = _MAKES[make_match.group(1).casefold()] if make_match else None
    years = [int(value) for value in re.findall(r"\b(19[5-9]\d|20[0-2]\d|2030)\b", question)]
    if make is None:
        if _VIN.search(question):
            return Route(
                clarify="NHTSA recall lookup needs make, model and model year, not a VIN alone.",
                scope="Vehicle recalls need make, model and year",
            )
        return Route(
            clarify="Which make, model and model year?",
            scope="Vehicle recalls need make, model and year",
        )
    if not years:
        return Route(
            clarify=f"Which model year for the {make}?", scope="Vehicle recalls need a model year"
        )
    if len(years) > 3:
        return Route(
            clarify="Which single model year should I use?",
            scope="Vehicle recalls need one model year",
        )
    model = _model_name(question, make_match.start(), make_match.end()) if make_match else ""
    if not model:
        return Route(clarify=f"Which model of {make}?", scope="Vehicle recalls need a model")
    before = question[:question.casefold().find(model.casefold())]
    plural = bool(re.search(r"(?i)\b(?:some|several|many|all)\s+(?:\w+\s+){0,2}$", before))
    model = _singular_model(model, plural=plural)
    limit = _limit(question)
    fetch = min(max(20, limit or 0), 100)
    avoid = {make.casefold(), *(part.casefold() for part in model.split()), *(map(str, years))}
    demand = _concern(question, avoid)
    exclude = _excluded_filer(question, make_match.group(0), make) if make_match else ()
    if exclude:
        # The filer is judged after reading, so the whole record set has to be read.
        fetch = 100
    return _selected(
        Route(
            calls=[
                call(
                    "nhtsa",
                    "recalls.by_vehicle",
                    make=make,
                    model=model,
                    model_year=year,
                    limit=fetch,
                )
                for year in years
            ],
            limit=limit,
            scope=f"NHTSA vehicle recalls for {', '.join(map(str, years))} {make} {model}",
        ),
        fields=_RECALL_FIELDS,
        demand=demand,
        exclude=exclude,
    )


def _tfl(question: str) -> Route | None:
    london = bool(
        re.search(
            r"(?i)\b(?:london|tfl|underground|overground|dlr|elizabeth line|"
            r"santander cycles|cycle hire|bike points?)\b",
            question,
        )
    ) or bool(_TFL_LINE.search(question))
    if (
        not london
        and re.search(r"(?i)\b(?:tube|underground)\b", question)
        and re.search(r"(?i)\b(?:running|status|line|service|delay|disruption)\b", question)
    ):
        london = True
    if not london:
        return None
    if _BIKE_SHARE_WORD.search(question) and not re.search(
        r"(?i)\b(?:tfl|tube|underground|overground|dlr|elizabeth line|santander cycles|"
        r"cycle hire|bike points?|docking)\b",
        question,
    ):
        return None
    if re.search(
        r"(?i)\b(?:bike point|bike points|docking|dock|cycle hire|santander cycles|"
        r"hire a bike)\b",
        question,
    ):
        query = re.sub(
            r"(?is)^.*?\b(?:santander cycles|cycle hire|bike points?|docking points?|"
            r"docking stations?|docks?|hire a bike)\b",
            "",
            question,
        )
        query = re.sub(
            r"(?is)^\s*(?:docking points?|bike points?|docking stations?|docks?)\b", "", query
        )
        query = _clean(re.sub(r"(?i)^\s*(?:near|at|in|around|by)?\s*", "", query))
        query = "London" if not query or query.casefold() == "the" else query
        limit = _opt_limit(question, 100, 20)
        return Route(
            calls=[call("tfl", "bikepoints.search", query=query, limit=limit)],
            limit=_limit(question),
            scope=f"London cycle-hire docking points near {_short(query)}",
        )
    modes: list[str] = []
    if re.search(r"(?i)\b(?:elizabeth line|crossrail)\b", question):
        modes.append("elizabeth-line")
    if re.search(r"(?i)\bdlr\b|\bdocklands light railway\b", question):
        modes.append("dlr")
    if re.search(r"(?i)\boverground\b", question):
        modes.append("overground")
    if re.search(r"(?i)\btram(?:s|link)?\b", question) and london:
        modes.append("tram")
    if re.search(r"(?i)\b(?:tube|underground)\b", question) or _TFL_LINE.search(question):
        modes.append("tube")
    modes = list(dict.fromkeys(modes))
    if not modes:
        return Route(
            clarify="Which London mode: Tube, Overground, DLR, Elizabeth line or tram?",
            scope="London transit mode choice",
        )
    if len(modes) > 3:
        return Route(
            clarify="Which London modes should I check?", scope="London transit mode choice"
        )
    return Route(
        calls=[call("tfl", "lines.status", mode=mode) for mode in modes],
        scope="Transport for London line status",
    )


def _mbta(question: str) -> Route | None:
    if not re.search(r"(?i)\b(?:mbta|boston)\b", question) or not re.search(
        r"(?i)\b(?:bus|train|subway|transit|vehicles?|route|line|trolley)\b", question
    ):
        return None
    route = None
    match = re.search(r"(?i)\broute\s+([A-Za-z0-9._-]{1,16})\b", question)
    if match:
        route = match.group(1)
    if route is None:
        match = re.search(r"(?i)\b(Red|Orange|Blue|Green|Silver)\s+Line\b", question)
        if match:
            route = match.group(1).title()
    if route is None:
        match = re.search(r"(?i)\b(?:bus|route|line)\s+#?([A-Za-z0-9._-]{1,16})\b", question)
        if match:
            route = match.group(1)
    if route is None:
        return Route(clarify="Which MBTA route?", scope="MBTA vehicles need a route")
    limit = _opt_limit(question, 50, 20)
    return Route(
        calls=[call("mbta", "vehicles.by_route", route=route, limit=limit)],
        limit=_limit(question),
        scope=f"MBTA live vehicles on route {route}",
    )


def _station_name(question: str) -> str | None:
    """The name written directly before the station word ("St. Moritz railway station").

    A phrase after the station ("... in Graubünden") only says where it is, so it must not
    replace the name; the question's own spelling, abbreviation dots included, is kept.
    """
    found = named_subject(question, _RAIL_EDGE, lone=False)
    if found is None:
        return None
    name = r"\.?\s+".join(re.escape(word) for word in found[0].split())
    adjacent = re.search(
        rf"(?<![\w.])({name}\.?)\s+(?:(?:railway|rail|train|main|central)\s+){{0,2}}"
        r"(?:station|stop)s?\b",
        question,
    )
    return adjacent[1] if adjacent else None


# "the station entry named just Sion" states the record's own name, so a place named earlier in
# the question ("In the Valais capital Sion, ...") only says where it is.
_STATION_NAMED = re.compile(
    r"(?i:\b(?:station|stop|halt)s?(?:\s+(?:entry|record|listing|row))?\s+"
    r"(?:named|called|titled|labell?ed)\s+"
    r"(?:(?:just|simply|only|exactly|plainly)\s+)?)"
    r"([^\W\d_a-z][^,;?!]*?)"
    r"(?=\s*(?:[,;?!]|$)|(?i:\s+(?:and|with|in|at|on|that|which|where|for)\b))"
)


def _named_station(clause: str) -> str | None:
    """The station name a clause spells out, with its accents, brackets and slashes intact."""
    for match in _STATION_NAMED.finditer(clause):
        name = match[1].strip()
        if name.count("(") == name.count(")") and not _ANAPHOR.match(name):
            return name
    return None


def _rail(question: str) -> Route | None:
    # A UIC station code is a rail reference; the same letters alone are not.
    uic = bool(re.search(r"(?i)\buic\b", question)) and bool(
        re.search(r"(?i)\b(?:station|code|stop|platform|halt)\b", question)
    )
    rail_word = uic or bool(re.search(r"(?i)\b(?:train|railway|rail|sbb)\b", question))
    station_word = bool(re.search(r"(?i)\bstations?\b|\bstops?\b", question))
    swiss_word = any(word in question.casefold() for word in _SWISS)
    if not (rail_word or (station_word and swiss_word)):
        return None
    if re.search(r"(?i)\b(?:police|fire|gas|petrol|radio|space|weather|power)\s+station", question):
        return None
    if _RADIUS.search(question):
        return Route(unsupported="radius-constrained rail station search is not available.")
    subject_clause = re.split(
        r"(?i)\s+and\s+(?:the\s+)?(?:latitude|longitude|coordinates?)\b"
        r"(?:\s+recorded)?\s+(?:for|of)\s+it\b|\s*\(not\s+",
        _without_source(question),
        maxsplit=1,
    )[0]
    possessive = re.search(
        r"(?i)\b(?:code|identifier|number|id)\s+does\s+([^,?]+?)\s+"
        r"(?:have|carry|use)\b", question
    )
    if possessive and re.search(_SOURCE_NOUN + r"$", possessive[1].strip(), re.I):
        possessive = None
    query = (
        _trim(_named_as(possessive[1]) or possessive[1], _RAIL_EDGE)
        if possessive
        else _subject(subject_clause, _RAIL_EDGE)
    )
    query = _anchored(query, subject_clause, _RAIL_EDGE)
    query = _named_station(subject_clause) or _station_name(subject_clause) or query
    # The feed is one country's, so a country after the station name qualifies the name.
    for code in _countries(query or ""):
        query = _strip_country(query or "", code) or query
    if not query or re.fullmatch(
        r"(?i)(?:me|here|it|them|my\s+(?:location|area)|switzerland|swiss)", query
    ):
        return Route(
            clarify="Which city or station? Rail station records cover Switzerland.",
            scope="Rail stations need a place",
        )
    if not swiss_word and not uic:
        return Route(unsupported="rail station records are available only for Switzerland.")
    # A contrast clause about other stops is not a request to list them.
    wanted = _CLAUSE_CUT.split(question)[0]
    listed = _limit(question) is not None or bool(re.search(r"(?i)\bstations\b|\bstops?\b", wanted))
    limit = _opt_limit(question, 15, 8)
    return PlaceRoute(
        calls=[call("swiss-transport", "locations.search", query=query, limit=limit)],
        subject=query,
        unique=not listed,
        limit=_limit(question),
        target=query,
        fields=_STATION_FIELDS,
        scope=f"Swiss public transport stations matching {_short(query)}",
    )


def _bikes(question: str) -> Route | None:
    # The directory a question names is where to look, so only the rest names the subject.
    stated, question = question, _without_source(question)
    clause = _clause(question)
    brand = _bike_brand(clause)
    if (
        not re.search(
            r"(?i)\b(?:bike|bicycle|cycle)[\s-]*(?:share|sharing|hire|rental)\b", stated
        )
        and not re.search(
            r"(?i)\b(?:bike-share|bikeshare|citybikes?|bicing|velib|vélib)\b", stated
        )
        and not (brand and _BIKE_COVER.search(stated))
    ):
        return None
    if _RADIUS.search(question):
        return Route(unsupported="radius-constrained bike-share search is not available.")
    countries = _countries(question)
    if len(countries) > 1:
        return Route(
            clarify="Which country's bike-share networks?", scope="Bike-share country choice"
        )
    country = countries[0] if countries else None
    query: str
    target: str | None
    system = _named_system(clause) or brand
    lowercase = None if system else _lowercase_system(clause)
    system = system or lowercase
    if system:
        query, target = system, system
    else:
        place = _anchored(_subject(question, _BIKE_EDGE), question, _BIKE_EDGE)
        if place is None:
            return Route(
                clarify="Which city or country for bike-share networks?",
                scope="Bike-share search needs a place",
            )
        place = _strip_country(place, country) if country else place
        # The directory writes a US city with its state code ("Boston, MA").
        state = _us_state(place or "")
        if place and state and state != "DC":
            place = re.sub(
                rf"(?i),?\s*{re.escape(_STATE_NAME[state])}\s*$", f", {state}", place
            )
        place = re.sub(r"(?i)\bnew york city\b|\bnyc\b", "New York", place).strip(" ,")
        query, target = (place or (country or "")), (place or None)
    if not query:
        return Route(
            clarify="Which city, country or network for bike-share?",
            scope="Bike-share search needs a place",
        )
    if re.fullmatch(r"(?i)(?:the\s+)?(?:city|country|world|worldwide|anywhere)", query):
        return Route(
            clarify="Which city or country for bike-share networks?",
            scope="Bike-share search needs a place",
        )
    # A city query can match an operator's company text across many of its locations,
    # so read a wide page and let the selector keep the records for this city.
    limit = _opt_limit(question, 50, 20 if system else 50)
    options: dict[str, JsonValue] = {"query": query[:60], "limit": limit}
    if country:
        options["country"] = country
    label = target or (_country_name(country) if country else query)
    # A city the directory spells in its own language is found through the map, so the
    # lookup that identifies it is disclosed up front.
    named_city = (
        [call("photon", "places.search", query=f"{place}, {_country_name(country)}", limit=5)]
        if not system and place and country
        else []
    )
    return PlaceRoute(
        calls=[call("citybikes", "networks.search", **options)],
        alternatives=named_city,
        limit=_limit(question),
        target=target or query,
        exact_name=lowercase is not None,
        country_name=_country_name(country) if country else None,
        fields=_NETWORK_FIELDS,
        scope=f"CityBikes networks in {_short(label)}",
    )


def _home_sales(question: str) -> Route | None:
    if not re.search(
        r"\b(?:houses?|homes?|flats?|properties|property|real estate)\b", question, re.I
    ):
        return None
    if not re.search(r"\b(?:sales?|sold|sell|selling|paid|prices?)\b", question, re.I):
        return None
    postcode = _postal_code(question, "GB")
    if not postcode:
        return None
    if re.search(
        r"\b(?:median|average|estimated|valuation|current|last|since|20\d\d)\b", question, re.I
    ):
        return Route(unsupported="Only individual recorded sales are available by postcode.")
    compact = postcode[0].replace(" ", "")
    code = compact[:-3] + " " + compact[-3:]
    return Route(
        calls=[
            call(
                "uk-land-registry",
                "house_prices.search",
                postcode=code,
                limit=_opt_limit(question, 25, 10),
            )
        ],
        scope=f"Recorded sales for {code} in England and Wales, in GBP",
        limit=_opt_limit(question, 25),
    )


def _water_sites(question: str) -> Route | None:
    if not re.search(r"(?i)\b(?:USGS|water|stream|river|creek|well|watershed)\b", question):
        return None
    if not re.search(
        r"(?i)\b(?:monitoring (?:sites?|locations?|stations?)|stream ?gauges?)\b", question
    ):
        return None
    point = _pair(question)
    match = re.search(
        rf"\b(\d+(?:\.\d+)?|{'|'.join(_NUMBERS)})\s*"
        r"(km|kilomet(?:er|re)s?|mi|miles?|m|met(?:er|re)s?)\b",
        question,
        re.I,
    )
    if not point or not match:
        return Route(clarify="Which latitude, longitude and search radius should I use?")
    quantity, units = [v.casefold() for v in match.groups()]
    radius = float(_NUMBERS[quantity]) if quantity.isalpha() else float(quantity)
    if units.startswith("mi"):
        radius *= 1.609344
    elif units.startswith("m"):
        radius /= 1000
    if not 0.5 <= radius <= 100:
        return Route(clarify="Use a search radius from 0.5 to 100 kilometres.")
    return Route(
        calls=[
            call(
                "usgs-water",
                "sites.nearby",
                latitude=point[0],
                longitude=point[1],
                radius_km=radius,
                limit=_opt_limit(question, 200, 20),
            )
        ],
        scope=f"USGS stations within {radius:g} km in the retrieved window",
        limit=_limit(question),
    )


def _states_settlement(question: str, target: str) -> bool:
    """Whether the question itself says the target is a city, town or village.

    "the city of Kanazawa", "Kanazawa is a Japanese city" and "Kanazawa, a city in
    Japan" all say so; a settlement is then matched through its translated name.
    """
    name = re.escape(target)
    kind = r"(?:city|town|village|municipality)"
    return bool(
        re.search(
            rf"^{name}:.*\b(?:of|for) the {kind}\b|"
            rf"\b{kind}\s+of\s+{name}\b|"
            rf"\b{name}\s*(?:,|\s+(?:is|was))\s+(?:an?|the)\s+(?:[\w'’-]+\s+){{0,3}}{kind}\b",
            question,
            re.I,
        )
    )


def _unnamed_capital(question: str) -> Mention | None:
    """The country or region whose capital is asked about when no city is named.

    A geocoder matches names, so "Malta's capital" would otherwise return the country
    itself as if it were the city; the capital is read from a registry instead. A question
    that names the capital ("its capital Windhoek") carries a name and is not affected.
    """
    if not re.search(r"(?i)\bcapital(?:\s+city)?\b", question):
        return None
    found = mentions(question)
    if any(item.kind == "name" for item in found):
        return None
    owners = [item for item in found if item.kind in {"country", "state", "admin"}]
    return owners[0] if len(owners) == 1 else None


def _place(question: str) -> Route | None:
    if re.search(r"(?i)\b(?:artifact|maven|dependency|package) coordinates?\b", question):
        return None
    coordinates = bool(_COORD_CUE.search(question))
    if _OTHER.search(question) and not coordinates:
        return None
    if _RADIUS.search(question):
        return Route(unsupported="radius-constrained place search is not available.")
    if owner := _unnamed_capital(question):
        if owner.kind == "country" and owner.code:
            name = _country_name(owner.code)
            return PlaceRoute(
                calls=[call("wikidata", "entities.search", query=name, limit=5, language="en")],
                alternatives=[call("openmeteo", "geocoding.search", name=name, count=10)],
                capital_of=name,
                capital_code=owner.code,
                scope=f"Capital city of {name}",
            )
        return Route(
            clarify=f"Which city is the capital of {owner.text}? "
            "Name the city for its coordinates.",
            scope="A capital needs a country",
        )
    parsed = _place_query(question)
    if parsed is None:
        # A long question can put its request in a later clause ("..., and what latitude ...").
        for part in clauses(question):
            parsed = _place_query(part)
            if parsed is not None:
                break
    if parsed is None and (
        coordinates
        or _MAP_CUE.search(question)
        or _LOCATE_CUE.search(question)
        or _POSTAL.search(question)
    ):
        pointed = _ITSELF.search(question)
        if pointed and _place_noun(pointed[1]) and _identified_place(question) is None:
            # "The island itself" points back to a name that was never stated.
            return Route(
                clarify=f"Which {pointed[1].lower()} do you mean?",
                scope="Place lookup needs the named place",
            )
        phrase = _asked_place(question)
        if phrase:
            parsed = _finish(phrase)
    if parsed is None:
        if re.search(r"(?i)\b(?:nearest|closest)\b", question):
            return Route(
                clarify="Which city or area should I search near?",
                scope="Place search needs a reference location",
            )
        return None
    query, subject, unique = parsed
    qualifiers: tuple[str, ...] = ()
    if repaired := _repaired_place(query, question):
        query, qualifiers = repaired
        subject, unique = query.split(",", 1)[0], True
    # "The island itself" asks about one place, whatever type word its name carries.
    unique = unique or bool(_ITSELF.search(question) and subject)
    if _PLACE_SKIP.search(query):
        return None
    name = _canonical(query)
    if subject and subject.casefold() in {"us", "u.s.", "usa", "uk", "u.k."}:
        subject = name.split(",", 1)[0]
    region = _region(name)
    region_codes: tuple[str, ...] = ()
    country_codes = tuple(_countries(name))
    if country_codes and _country_name(country_codes[0]) == region:
        # The map index may name a country in its own language, so keep its code.
        region_codes = country_codes
    if region is None:
        stated = _countries(question)
        if len(stated) == 1:
            region, region_codes = _country_name(stated[0]), (stated[0],)
        else:
            framed_state = _us_state(question)
            if framed_state:
                region = _STATE_NAME[framed_state]
    settlement = bool(
        re.search(r"(?i)\b(?:city|town|village|municipality|capital|settlement)\b", question)
    )
    # Coordinates for a named settlement come from the geocoder; landmarks use the map index.
    geocode_first = (
        coordinates
        and not _MAP_CUE.search(question)
        and not _POI.search(query)
        and (region is not None or settlement or "," in name)
    ) or (
        # A question about the region that contains a named city is read from the geocoder's
        # administrative fields, which the map index does not carry.
        settlement
        and "state" in _asked_fields(question)
        and not _MAP_CUE.search(question)
        and not _POI.search(query)
    )
    primary, alternatives = _place_call(name, question, geocode_first=geocode_first)
    target = subject or name.split(",", 1)[0].strip()
    if not target:
        return None
    return PlaceRoute(
        calls=[primary],
        alternatives=alternatives,
        subject=subject,
        unique=unique,
        limit=_limit(question),
        target=target,
        settlement=_states_settlement(question, target),
        region=region,
        region_codes=region_codes,
        qualifiers=qualifiers,
        fields=_PLACE_FIELDS,
        scope=f"Place lookup for {_short(name)}",
    )


def interpret(question: str) -> Route | None:
    """Route one raw English question, or return None when it is unrelated."""
    if not question or len(question) > 300:
        return None
    text = _norm(question)
    if not text or "://" in text:
        return None
    handlers: tuple[Callable[[str], Route | None], ...] = (
        _vin,
        _recalls,
        _holidays,
        _home_sales,
        _water_sites,
        _weather,
        _city_postal,
        lambda value: _postal_route(value, kind="lookup"),
        _reverse,
        _tfl,
        _mbta,
        _rail,
        _bikes,
        _place,
    )
    for handler in handlers:
        route = handler(text)
        if route is not None:
            return forecast.plan(route, text) if handler is _weather else route
    return None


@cache
def _ambiguous_places() -> frozenset[str]:
    # Derived from the GeoNames cities15000 data. See NOTICE and scripts/build_place_names.py.
    path = files("pergamon").joinpath("data/ambiguous_places.json")
    return TypeAdapter(frozenset[str]).validate_json(path.read_bytes())


def missing_region(text: str, route: Route) -> bool:
    """Check precision-sensitive place requests before geocoding a bare city name."""
    if not route.calls or not route.subject:
        return False
    name = route.subject.casefold()
    if route.kind == "weather":
        if route.calls[0].capability != "geocoding.search":
            return False
        if re.fullmatch(r"(?:what|how|will|is|are|was|it|be|like|the|there|\s)+", name):
            return True
    elif not isinstance(route, PlaceRoute) or not re.search(
        r"\b(?:latitude|longitude|coordinates?|elevation)\b", text, re.I
    ):
        return False
    if name not in _ambiguous_places():
        return False
    if isinstance(route, PlaceRoute) and (route.region or route.qualifiers or route.capital_of):
        return False
    rest = text.casefold().replace(name, " ")
    if _countries(rest) or _us_state(rest):
        return False
    return not re.search(
        re.escape(name) + r"(?:\s*,\s*|\s+in\s+)(?!today\b|tomorrow\b)[^\W\d_]+", text, re.I
    )


def country_or_state(text: str) -> bool:
    """Some US state names are also countries in national indicator indexes."""
    if not re.search(r"\b(?:population|gdp|unemployment|inflation)\b", text, re.I):
        return False
    if re.search(r"\b(?:U\.?S\.?|USA|state|country|nation|World Bank|Census)\b", text, re.I):
        return False
    return any(
        re.search(r"\b" + re.escape(name) + r"\b", text, re.I)
        for name in _STATE.keys() & _COUNTRY_ALIAS.keys()
    )
