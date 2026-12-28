"""Plants and water utilities that the EPA regulates, with violations, penalties and contacts.

Two services of the U.S. Environmental Protection Agency (EPA) answer. ECHO holds permits,
inspections, violations and penalties. A search there gives a number, and a second request reads the
rows behind that number. Envirofacts holds the Toxics Release Inventory (TRI), where large plants
name a public contact each year, and the federal register of public water systems.

ECHO ignores an option it does not know and a name of one or two letters. So every option here was
checked against a count, and short names get a harmless ending. It has no date limit for penalties,
so the rows are cut here.
"""

from __future__ import annotations

import asyncio
import csv
import io
import re
import time
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime, timedelta
from difflib import get_close_matches
from typing import Any, Literal, Self, cast

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.banks import STATE_CODES, US_STATES
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import InvalidOptions, ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, ensure_success, note_unread
from pergamon.primitives import Organization, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import Memory
from pergamon.providers.greenchill import GreenChill, GreenChillStores
from pergamon.providers.utils import if_read

_HOSTS = ("echodata.epa.gov", "data.epa.gov")
_ECHO = "https://echodata.epa.gov/echo"
_FACTS = "https://data.epa.gov/efservice"
_REPORT = "https://echo.epa.gov/detailed-facility-report?fid="
_TTL_SECONDS = 21_600
_TIMEOUT_SECONDS = 60.0
# A finished TRI year has about 21,500 plants. Reports are due on July 1 of the next year.
_FULL_TRI_YEAR = 15_000
_MAX_BLOCKS = 6
# A broad search takes ECHO up to 10 seconds a block. After this no further block is asked for.
_MAX_SECONDS = 5.0
# A name in more sites than this is a common word, such as north, and takes ECHO too long.
_MAX_NAMED = 12_000
_MAX_TRI_IDS = 5
_MAX_OFFSET = 20_000
_TERRITORIES = {
    "puerto rico": "PR",
    "guam": "GU",
    "virgin islands": "VI",
    "us virgin islands": "VI",
    "american samoa": "AS",
    "northern mariana islands": "MP",
}
_CODES = STATE_CODES | frozenset(_TERRITORIES.values())
_LEGAL = frozenset(
    "inc incorporated llc lp llp corp corporation co company ltd limited plc".split()
)
_LINKING = frozenset({"and", "the"})
# Words that ECHO reads as search commands. They make it fail, so the last letter goes out as _,
# which stands for any one letter.
_COMMANDS = frozenset(
    "about accum and bt btg bti btp equiv fuzzy haspath inpath minus near not nt ntg nti ntp or "
    "pt rt sqe syn tr trsyn tt within".split()
)
_PLACE_WORDS = {"saint": "st", "fort": "ft", "mount": "mt"}
_CITIES = {"nyc": "newyork", "newyorkcity": "newyork"}
_COUNTY_ENDING = re.compile(
    r" (?:county|co|parish|borough|municipio|municipality|census area|city and borough)$"
)
# New York writes AMHERST (T) for a town, and New Jersey writes LONG BRANCH CITY-1325.
_PLACE_CODE = re.compile(r"\s*\([^)]*\)?$|[\s.-]*\d{4,}\W*$")
_PLACE_TYPE = re.compile(r"\W+(?:CITY|TOWN|TWP|BORO|VILLAGE)\W*$", re.I)
# Everyday names of industries that the official list words another way.
_INDUSTRIES = {
    **dict.fromkeys(("oil refinery", "refinery", "refiner"), ["32411"]),
    **dict.fromkeys(("power plant", "power station", "power generation"), ["22111"]),
    **dict.fromkeys(("wastewater", "wastewater treatment", "sewage treatment", "sewer"), ["22132"]),
    **dict.fromkeys(("water treatment", "water utility", "drinking water"), ["22131"]),
    **dict.fromkeys(("gas station", "fuel station"), ["447", "4571"]),
    **dict.fromkeys(("dry cleaner", "dry cleaning"), ["8123"]),
    **dict.fromkeys(("meat packing", "slaughterhouse", "meat"), ["3116"]),
    **dict.fromkeys(("car", "auto", "automotive"), ["3361", "3362", "3363"]),
    **dict.fromkeys(("auto part", "car part"), ["3363"]),
    **dict.fromkeys(("aerospace", "aircraft"), ["3364"]),
    **dict.fromkeys(("metal fabrication", "metal fabricator"), ["332"]),
    **dict.fromkeys(("landfill",), ["562212"]),
    **dict.fromkeys(("pharma", "drug", "pharmaceutical"), ["3254"]),
    **dict.fromkeys(("data center",), ["518"]),
    **dict.fromkeys(("beer",), ["31212"]),
    **dict.fromkeys(
        ("warehouse", "distribution", "distribution center", "warehouse distribution"), ["493"]
    ),
    **dict.fromkeys(("cold storage",), ["49312"]),
    **dict.fromkeys(
        ("oil", "oil gas", "oil field", "oilfield"), ["211", "213111", "213112", "23712"]
    ),
    **dict.fromkeys(("mine", "mining"), ["212", "213113", "213114", "213115"]),
    **dict.fromkeys(("coal mine", "coal mining"), ["2121"]),
    **dict.fromkeys(("quarry",), ["2123"]),
    **dict.fromkeys(("farm", "farming", "agriculture"), ["111", "112"]),
    **dict.fromkeys(("dairy farm",), ["11212"]),
    **dict.fromkeys(("forestry", "logging"), ["113"]),
    **dict.fromkeys(("waste", "waste management"), ["562"]),
    **dict.fromkeys(("recycling", "recycler"), ["56292", "42393"]),
    **dict.fromkeys(("electric utility", "electric"), ["2211"]),
    **dict.fromkeys(("construction", "contractor"), ["23"]),
    **dict.fromkeys(("retail", "retailer", "store"), ["44", "45"]),
    **dict.fromkeys(("bank", "banking"), ["522"]),
    **dict.fromkeys(("insurance",), ["524"]),
    **dict.fromkeys(("real estate",), ["531"]),
    **dict.fromkeys(("school",), ["611"]),
    **dict.fromkeys(("health care", "healthcare"), ["621", "622", "623"]),
    **dict.fromkeys(("hospital",), ["622"]),
    **dict.fromkeys(("nursing home",), ["623"]),
    **dict.fromkeys(("medical device",), ["3391"]),
    **dict.fromkeys(("shipyard", "shipbuilding", "shipbuilder"), ["3366"]),
    **dict.fromkeys(("ethanol",), ["325193"]),
    **dict.fromkeys(("pet food",), ["311111"]),
    **dict.fromkeys(("car dealer", "car dealership"), ["4411"]),
    **dict.fromkeys(("auto repair", "car repair"), ["8111"]),
    **dict.fromkeys(("car wash",), ["811192"]),
}
_MAKING = frozenset(
    "factory industrial maker making manufacture manufacturer manufacturing mill packing plant "
    "processing processor producer production".split()
)
_PLAIN = frozenset("business company facility firm industry sector site".split())
_LAWS = {
    "CAA": "air",
    "CWA": "water",
    "RCRA": "hazardous waste",
    "SDWA": "drinking water",
    "EP313": "toxic release reports",
    "EPCRA": "toxic release reports",
    "TSCA": "chemicals",
    "FIFRA": "pesticides",
    "CERCLA": "superfund",
}

# ECHO columns as number, name and our name. The number picks a column and the name checks it.
_COLUMNS = {
    "RegistryID": (6, "registry_id"),
    "FacName": (1, "name"),
    "FacStreet": (2, "street"),
    "FacCity": (3, "city"),
    "FacCounty": (7, "county_as_reported"),
    "FacStdCountyName": (188, "county"),
    "FacState": (4, "state"),
    "FacZip": (5, "zip"),
    "FacLat": (19, "latitude"),
    "FacLong": (20, "longitude"),
    "FacFederalAgencyName": (10, "federal_agency"),
    "FacIndianCntryFlg": (11, "on_tribal_land"),
    "FacActiveFlag": (97, "has_active_permit"),
    "FacMajorFlag": (75, "is_major"),
    "CAAPermitTypes": (32, "air_permit_type"),
    "CWAPermitTypes": (33, "water_permit_type"),
    "RCRAPermitTypes": (34, "hazardous_waste_type"),
    "SDWASystemTypes": (35, "drinking_water_type"),
    "FacComplianceStatus": (38, "status"),
    "CurrVioFlag": (162, "in_violation_now"),
    "CurrSvFlag": (160, "in_serious_violation_now"),
    "ViolFlag": (161, "in_violation_past_3_years"),
    "FacQtrsWithNC": (37, "quarters_in_violation_of_12"),
    "Fac3yrComplianceHistory": (77, "status_by_quarter"),
    "CAAComplianceStatus": (39, "air_status"),
    "CWAComplianceStatus": (40, "water_status"),
    "RCRAComplianceStatus": (41, "hazardous_waste_status"),
    "SDWAComplianceStatus": (42, "drinking_water_status"),
    "FacInspectionCount": (43, "inspections_5_years"),
    "FacDateLastInspection": (45, "last_inspection_date"),
    "FacDateLastInspectionEPA": (145, "last_inspection_by_epa_date"),
    "FacDateLastInspectionState": (146, "last_inspection_by_state_date"),
    "FacInformalCount": (51, "violation_notices_5_years"),
    "FacDateLastInformalAction": (76, "last_violation_notice_date"),
    "FacFormalActionCount": (56, "enforcement_actions_5_years"),
    "FacDateLastFormalAction": (57, "last_enforcement_action_date"),
    "FacTotalPenalties": (62, "penalties_5_years_usd"),
    "FacPenaltyCount": (63, "penalty_count_5_years"),
    "FacDateLastPenalty": (64, "last_penalty_date"),
    "FacLastPenaltyAmt": (65, "last_penalty_usd"),
    "CAAPenalties": (66, "air_penalties_5_years_usd"),
    "CWAPenalties": (67, "water_penalties_5_years_usd"),
    "RCRAPenalties": (68, "hazardous_waste_penalties_5_years_usd"),
    "FecNumberOfCases": (141, "federal_cases_5_years"),
    "FecLastCaseDate": (142, "last_federal_case_date"),
    "FecTotalPenalties": (143, "federal_case_penalties_5_years_usd"),
    "TRIReleasesTransfers": (70, "toxic_releases_lb"),
    "TRIOnSiteReleases": (138, "toxic_releases_on_site_lb"),
    "TRIOffSiteTransfers": (139, "toxic_transfers_off_site_lb"),
    "GHGCO2Releases": (69, "greenhouse_gas_metric_tons"),
}
_CODE_LISTS = {"FacNAICSDescs": (18, "industries"), "FacSICDescs": (16, "older_sic_industries")}
_ID_LISTS = {
    "AIRIDs": (21, "air"),
    "NPDESIDs": (23, "water"),
    "RCRAIDs": (24, "hazardous_waste"),
    "SDWAIDs": (27, "drinking_water"),
    "TRIIDs": (28, "toxic_release"),
    "GHGIDs": (30, "greenhouse_gas"),
    "RmpIDs": (25, "risk_plan"),
    "SemsIDs": (26, "superfund"),
    "TscaIDs": (31, "chemicals"),
    "EisIDs": (29, "emissions_inventory"),
    "CamdIDs": (22, "clean_air_markets"),
}
_NAME_LISTS = {
    "AIRNames": 191,
    "NPDESNames": 192,
    "RCRANames": 193,
    "SDWANames": 194,
    "TRINames": 195,
    "RmpNames": 196,
    "GHGNames": 198,
}
_ECHO_NAMES = (*_COLUMNS, *_CODE_LISTS, *_ID_LISTS, *_NAME_LISTS)
_ECHO_NUMBERS = ",".join(
    str(number)
    for number in (
        *(number for part in (_COLUMNS, _CODE_LISTS, _ID_LISTS) for number, _ in part.values()),
        *_NAME_LISTS.values(),
    )
)
_SORTS = {
    "name": 1,
    "latest_penalty": 64,
    "largest_penalties": 62,
    "latest_enforcement_action": 57,
    "latest_violation_notice": 76,
    "latest_inspection": 45,
    "most_quarters_in_violation": 37,
    "largest_toxic_releases": 70,
    "largest_greenhouse_gas": 69,
}
_EVENTS = {
    "inspection": ("p_ysl", "p_ysly", "latest_inspection"),
    "violation_notice": ("p_iea", "p_ieay", "latest_violation_notice"),
    "enforcement_action": ("p_fea", "p_feay", "latest_enforcement_action"),
}
_VIOLATIONS = {
    "current": {"p_cs": "2"},
    "serious": {"p_cs": "3"},
    "repeated": {"p_qiv": "GT2"},
}
_PROGRAMS = {
    "air": "A",
    "water": "W",
    "hazardous_waste": "R",
    "drinking_water": "S",
    "toxic_releases": "T",
}
_COUNTS = {
    "in_violation_now": "CVRows",
    "in_serious_violation_now": "SVRows",
    "in_violation_past_3_years": "V3Rows",
    "with_violation_notice_5_years": "InfFEARows",
    "with_enforcement_action_5_years": "FEARows",
    "inspected_5_years": "INSPRows",
}

# Fields of the sections in one facility report.
_PERMIT = {
    "Statute": "law",
    "EPASystem": "system",
    "SourceID": "permit_id",
    "FacilityName": "name_on_permit",
    "Universe": "type",
    "FacilityStatus": "status",
    "ExpDate": "expires_date",
    "Areas": "covers",
}
_SUMMARY = {
    "Statute": "law",
    "CurrentStatus": "status",
    "QtrsInNC": "quarters_in_violation_of_12",
    "QtrsInSNC": "quarters_in_serious_violation_of_12",
    "Inspections": "inspections_5_years",
    "LastInspection": "last_inspection_date",
    "InformalActions": "violation_notices_5_years",
    "FormalActions": "enforcement_actions_5_years",
    "TotalPenalties": "penalties_5_years_usd",
    "Cases": "federal_cases_5_years",
    "TotalCasePenalties": "federal_case_penalties_5_years_usd",
}
_INSPECTION = {
    "Date": "date",
    "Statute": "law",
    "InspectionType": "type",
    "LeadAgency": "agency",
    "Finding": "finding",
    "SourceID": "permit_id",
}
_NOTICE = {
    "NoticeDate": "date",
    "Statute": "law",
    "ActionType": "type",
    "LeadAgency": "agency",
    "SourceID": "permit_id",
}
_ACTION = {
    "ActionDate": "date",
    "Statute": "law",
    "ActionType": "type",
    "LeadAgency": "agency",
    "PenaltyAmount": "penalty_usd",
    "SourceID": "permit_id",
}
_CASE = {
    "SettlementDate": "settled_date",
    "IssueDate": "issued_date",
    "StatuteCode": "law",
    "LawSectionCode": "law_section",
    "CaseID": "case_id",
    "CaseName": "case_name",
    "CaseType": "type",
    "LeadAgency": "agency",
    "FederalPenalty": "federal_penalty_usd",
    "StateLocalPenalty": "state_penalty_usd",
    "SepCost": "extra_project_usd",
    "CompActionCost": "cost_to_comply_usd",
    "TotalCostRecovery": "cost_recovery_usd",
}
_AIR_VIOLATION = {
    "AirPollutants": "about",
    "AirPrograms": "rule",
    "ERPType": "type",
    "Agency": "agency",
    "SourceID": "permit_id",
}
_AIR_KINDS = {"HPV": "high priority violation", "FRV": "federally reportable violation"}
_WASTE_VIOLATION = {
    "Violation": "about",
    "ViolationType": "rule",
    "Agency": "agency",
    "SourceID": "permit_id",
}
_WATER_VIOLATION = {
    "ContaminantName": "about",
    "FederalRule": "rule",
    "ViolationCategoryDesc": "type",
    "ViolationMeasure": "measured",
    "FederalMCL": "federal_limit",
    "StateMCL": "state_limit",
    "NonCompliancePeriodBeginDate": "found_date",
    "ResolvedDate": "resolved_date",
    "Status": "status",
    "SourceID": "permit_id",
}
_RELEASE = {
    "Year": "year",
    "TotalReleasesTransfers": "total_lb",
    "TotalOnSiteReleases": "on_site_lb",
    "TotalOffSiteReleases": "off_site_lb",
    "TotalAirEmissions": "air_lb",
    "SurfaceWaterDischarges": "surface_water_lb",
    "UndergroundInjections": "underground_lb",
    "ReleasesToLand": "land_lb",
    "OffSiteTransfersPOTWS": "sewage_works_lb",
    "SourceID": "tri_id",
}
_AIR_REPORT = {
    "ReportSubmissionDate": "date",
    "ReportDocType": "type",
    "DocumentName": "file_name",
    "DocumentLink": "url",
}
_SITE = {
    "facility_name": "name",
    "tri_facility_id": "tri_id",
    "street_address": "street",
    "city_name": "city",
    "county_name": "county",
    "state_abbr": "state",
    "zip_code": "zip",
    "parent_co_name": "parent_company",
    "standardized_parent_company": "parent_company_standard_name",
    "parent_co_db_num": "parent_duns",
    "foreign_parent_co_name": "foreign_parent_company",
    "standardized_foreign_parent_company": "foreign_parent_standard_name",
    "foreign_parent_co_db_num": "foreign_parent_duns",
    "asgn_agency": "federal_agency",
    "mail_name": "mailing_name",
    "mail_street_address": "mailing_street",
    "mail_city": "mailing_city",
    "mail_state_abbr": "mailing_state",
    "mail_zip_code": "mailing_zip",
    "mail_country": "mailing_country",
}
_WATER = {
    "pwsid": "water_system_id",
    "pws_name": "name",
    "population_served_count": "people_served_count",
    "service_connections_count": "connections_count",
    "pws_type_code": "type",
    "owner_type_code": "owner",
    "primary_source_code": "water_source",
    "is_wholesaler_ind": "sells_to_other_systems",
    "is_school_or_daycare_ind": "is_school_or_daycare",
    "is_grant_eligible_ind": "can_get_federal_grants",
    "outstanding_performer": "outstanding_performer",
    "source_water_protection_code": "has_source_protection_plan",
    "primacy_agency_code": "regulator",
}
_WATER_CODES = {
    "type": {
        "CWS": "community",
        "NTNCWS": "school or workplace",
        "TNCWS": "stop for passing visitors",
    },
    "owner": {
        "F": "federal government",
        "L": "local government",
        "M": "public and private",
        "N": "Native American",
        "P": "private",
        "S": "state government",
    },
    "water_source": {
        "GW": "groundwater",
        "GWP": "groundwater, purchased",
        "SW": "surface water",
        "SWP": "surface water, purchased",
        "GU": "groundwater under surface influence",
        "GUP": "groundwater under surface influence, purchased",
    },
}
_WATER_TYPES = {"community": "CWS", "school_or_workplace": "NTNCWS", "transient": "TNCWS"}
_OWNERS = {
    "local_government": "L",
    "private": "P",
    "public_and_private": "M",
    "native_american": "N",
    "state_government": "S",
    "federal_government": "F",
}
_NEEDED = {
    "tri_facility_history": {
        *_SITE,
        "reporting_year",
        "asgn_public_contact",
        "asgn_public_phone",
        "asgn_public_phone_ext",
        "asgn_public_contact_email",
    },
    "tri_reporting_form": {
        "tri_facility_id",
        "reporting_year",
        "certif_name",
        "certif_official_title",
        "certif_date_signed",
        "cas_chem_name",
    },
    "tri_submission_naics": {"tri_facility_id", "naics_code"},
    "water_system": {
        *_WATER,
        "org_name",
        "admin_name",
        "email_addr",
        "phone_number",
        "phone_ext_number",
        "alt_phone_number",
        "fax_number",
        "address_line1",
        "address_line2",
        "city_name",
        "state_code",
        "zip_code",
    },
    "geographic_area": {"pwsid", "city_served", "county_served", "zip_code_served"},
}
_PARENTS = (
    "parent_co_name",
    "standardized_parent_company",
    "foreign_parent_co_name",
    "standardized_foreign_parent_company",
)
_CONTACT_LABEL = "A named person's work contact from the TRI report for {year}. They may have left."
_SIGNER_LABEL = "The official who signed the TRI report for {year}. They may have left."
_WATER_LABEL = (
    "The administrative contact in the federal water register, which gives no date. On a small "
    "system the name, address, phone or email may be personal."
)
_ECHO_NOTE = (
    "Violations are alleged, and a missing or late report also counts, even as a serious one. "
    "Penalty totals cover five years. A settlement for a whole company is shown in full at each "
    "of its sites, so do not add sites up. In status_by_quarter the oldest quarter is first, _ "
    "is no violation, V is a violation, S is a serious one and U is unknown. Toxic releases are "
    "pounds in the latest report year."
)
_TRI_NOTE = (
    "The Toxics Release Inventory covers plants with 10 or more full-time workers that use listed "
    "chemicals above a set amount. Smaller and cleaner plants are not in it."
)
_WATER_NOTE = (
    "The register lists people served at home, not customers of a system that sells to other "
    "systems. A water system on tribal land may be listed under an EPA region and not a state. In "
    "New York (C), (T) and (V) after a place mean city, town and village."
)

Row = dict[str, JsonValue]


def _fold(value: str) -> str:
    plain = unicodedata.normalize("NFKD", value.casefold())
    return re.sub(r"['\u2019`]", "", "".join(c for c in plain if not unicodedata.combining(c)))


def _words(value: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9]+", _fold(value)) if w not in _LINKING]


def _name_words(value: str) -> list[str]:
    """The words of a company name without Inc, LLC and the like."""
    return _core(_words(value))


def _core(words: list[str]) -> list[str]:
    while len(words) > 1 and words[-1] in _LEGAL:
        words = words[:-1]
    return words


def _one(word: str) -> str:
    """The word without a plural s. A short name such as Argos keeps it."""
    return word[:-1] if len(word) > 5 and word[-1] == "s" and word[-2] != "s" else word


def _same_name(typed: str, name: str) -> bool:
    """Whether the typed name is in the name, however it is spaced, such as Du Pont and DuPont."""
    wanted, words = _name_words(typed), _words(name)
    joined = _one("".join(wanted))
    # P&G is not the start of PG&E, so two letters typed with & have to stand apart.
    least = 2 if len(joined) == 2 and "&" in typed else 1
    size = range(len(words))
    if any(
        _one("".join(words[i:j])) == joined for i in size for j in range(i + least, len(words) + 1)
    ):
        return True
    if max(map(len, wanted)) < 3:
        return False
    return len(wanted) > 1 and {w.rstrip("s") for w in wanted} <= {w.rstrip("s") for w in words}


def _echo_name(typed: str) -> str:
    """Every likely spelling for ECHO, which finds words side by side. A comma means or."""
    words = _name_words(typed)
    if not words:
        return ""
    # ECHO holds LOWE'S as LOWE S, A.C.M.E. as A C M E, and PROCTER AND GAMBLE with its AND.
    spoken = _fold(re.sub(r"['\u2019`]", " ", typed)).replace("&", " and ")
    linked = re.findall(r"[a-z0-9]+", spoken)
    forms = [
        [_sendable(word) for word in form]
        for form in (
            words,
            _name_words(re.sub(r"[.\-]", "", typed)),
            _core([word for word in linked if word not in _LINKING]),
            _core(linked[1:] if linked[0] == "the" else linked),
            [letter for word in words for letter in (word if len(word) == 2 else [word])],
        )
    ]
    forms += [[*words[:i], words[i] + words[i + 1], *words[i + 2 :]] for i in range(len(words) - 1)]
    if words[-1][-2:] != "ss" and (len(words) > 1 or len(words[0]) > 5):
        plural = words[-1][-1] == "s"
        forms.append([*words[:-1], words[-1][:-1] if plural else f"{words[-1]}s"])
    if len(words) == 1 and len(words[0]) > 4:
        word = words[0]
        last = len(word) if word[-1] == "s" else len(word) - 1
        forms += [[word[:i], word[i:]] for i in range(2, last)]
    # ECHO skips a word such as co, so COST CO would find every COST.
    skipped = _COMMANDS | _LEGAL | _LINKING
    useful = [form for form in forms if form == forms[0] or not skipped & set(form)]
    if "&" in typed:
        useful = [form for form in useful if len(form) > 1 or len(form[0]) > 2]
    text = ",".join(list(dict.fromkeys(map(" ".join, useful)))[:20])
    # ECHO ignores a search for one or two letters, such as GE.
    return text if len(text) > 2 else f"{text} co"


def _sendable(word: str) -> str:
    return f"{word[:-1]}_" if word in _COMMANDS or word == "and" else word


def _place(value: str) -> str:
    """One spelling for a city or county, such as stlouis for Saint Louis and St. Louis County."""
    text = _COUNTY_ENDING.sub("", " ".join(re.findall(r"[a-z0-9]+", _fold(value))))
    key = "".join(_PLACE_WORDS.get(word, word) for word in text.split())
    return _CITIES.get(key, key)


def _in_place(typed: str | None, *found: object) -> bool:
    """Whether one of the found places is the typed one. A water system may list several."""
    if not typed:
        return True
    parts = [part for value in found if value for part in str(value).split(",")]
    bare = [_PLACE_CODE.sub("", part.strip()) for part in parts]
    # A place such as JERSEY CITY-0906 needs its last word and LONG BRANCH CITY-1325 does not.
    bare += [
        _PLACE_TYPE.sub("", name) for name, part in zip(bare, parts, strict=True) if name != part
    ]
    return _place(typed) in {_place(name) for name in bare}


def _state_code(typed: str) -> str | None:
    key = " ".join(re.findall(r"[a-z]+", _fold(typed)))
    code = US_STATES.get(key) or _TERRITORIES.get(key) or key.replace(" ", "").upper()
    return code if code in _CODES else None


def _text(value: object) -> str | None:
    text = " ".join(str(value).split()) if value is not None else ""
    return text if text and text != "NA" else None


def _number(value: object) -> int | float | None:
    text = re.sub(r"[$,\s]", "", str(value or ""))
    if not re.fullmatch(r"-?\d+(?:\.\d+)?", text):
        return None
    return float(text) if "." in text else int(text)


def _day(value: object) -> str | None:
    text = str(value or "")[:10]
    found = re.fullmatch(r"(\d\d)/(\d\d)/(\d{4})", text)
    if found:
        return f"{found[3]}-{found[1]}-{found[2]}"
    return text if re.fullmatch(r"\d{4}-\d\d-\d\d", text) else None


def _phone(value: object) -> str | None:
    digits = re.sub(r"\D", "", str(value or ""))
    if len(digits) == 10:
        return f"{digits[:3]}-{digits[3:6]}-{digits[6:]}"
    return _text(value)


def _convert(name: str, value: object) -> JsonValue:
    """Read a published value by the ending of our name for it."""
    if name.endswith("date"):
        return _day(value)
    if name in ("year", "latitude", "longitude") or name.endswith(
        ("_usd", "_lb", "_tons", "_count", "_5_years", "_of_12")
    ):
        return _number(value)
    if name.startswith(("in_", "is_", "has_", "on_", "can_", "sells_", "outstanding")):
        return {"Y": True, "1": True, "N": False, "0": False}.get(str(value))
    if name == "law":
        return _LAWS.get(str(value), _text(value))
    return _text(value)


def _pick(row: Mapping[str, Any], fields: Mapping[str, str]) -> Row:
    return {name: _convert(name, row.get(column)) for column, name in fields.items()}


def _part(report: Mapping[str, Any], *keys: str) -> list[dict[str, Any]]:
    """Rows of a report section. ECHO sends an empty object when a section has none."""
    value: Any = report
    for key in keys:
        value = value.get(key) if isinstance(value, dict) else None
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def _coded(value: object) -> list[JsonValue]:
    """Split "2211: Power, 221112: Coal" into codes and names."""
    found = re.findall(r"(\d+): (.*?)\s*(?:,\s*(?=\d+: )|$)", str(value or ""))
    return [{"code": code, "name": name} for code, name in found]


def _industry(typed: str, table: Mapping[str, str]) -> list[str]:
    """NAICS codes for words or for a code itself. A shorter code covers the longer ones."""
    if re.fullmatch(r"\d{2,6}", typed):
        if not any(code.startswith(typed) or typed.startswith(code) for code in table):
            raise InvalidOptions(f"{typed} is not a NAICS industry code")
        return [typed]
    words = [_singular(word) for word in _words(typed) if _singular(word) not in _PLAIN]
    if codes := _INDUSTRIES.get(" ".join(words)):
        return codes
    topic = [word for word in words if word not in _MAKING]
    if words and not topic:
        return ["31", "32", "33"]
    if codes := _INDUSTRIES.get(" ".join(topic)):
        return codes
    named = {
        code: [_singular(word) for word in _words(re.sub(r"\(except[^)]*\)", "", name))]
        for code, name in table.items()
    }
    found = [
        code
        for code, name in named.items()
        if topic and all(any(_begins(have, word) for have in name) for word in topic)
    ]
    made = [code for code in found if code[:2] in ("31", "32", "33")]
    if made and len(topic) < len(words):
        found = made
    found = [code for code in found if not any(code != c and code.startswith(c) for c in found)]
    if not found:
        known = sorted({word for name in named.values() for word in name if len(word) > 3})
        near = [n for word in topic for n in get_close_matches(word, known, 3, 0.75)]
        hint = f" Close words are {', '.join(near)}." if near else ""
        raise InvalidOptions(
            f"No industry in the NAICS list has the words {typed}.{hint} Use plainer words, such "
            "as plastics, or a NAICS code, such as 326."
        )
    return found


def _singular(word: str) -> str:
    if len(word) < 4 or word.endswith("ss"):
        return word
    return word[:-3] + "y" if word.endswith("ies") else word.removesuffix("s")


def _begins(have: str, word: str) -> bool:
    return have == word or (len(word) > 4 and have.startswith(word))


class _Where(BaseModel, extra="forbid", str_strip_whitespace=True):
    state: str | None = Field(
        default=None,
        min_length=2,
        max_length=40,
        description="US state or territory, as a name or two letters, such as Ohio or OH.",
    )
    county: str | None = Field(
        default=None, min_length=2, max_length=60, description="County, such as Harris. Add state."
    )
    city: str | None = Field(
        default=None, min_length=2, max_length=60, description="City, such as Houston. Add state."
    )
    limit: int = Field(default=10, ge=1, le=100, description="How many to return.")
    offset: int = Field(
        default=0,
        ge=0,
        le=_MAX_OFFSET,
        description="Where to go on. Use next_cursor from the page before.",
    )

    @field_validator("state")
    @classmethod
    def _known_state(cls, value: str | None) -> str | None:
        if not value:
            return None
        if code := _state_code(value):
            return code
        raise ValueError("Use a US state or territory, such as Ohio or OH")

    @field_validator("county", "city")
    @classmethod
    def _real_place(cls, value: str | None) -> str | None:
        if value and not _place(value):
            raise ValueError("Write the place with letters, such as Houston")
        return value

    @model_validator(mode="after")
    def _state_after_place(self) -> Self:
        """Read Houston, TX and Houston TX as the city and its state."""
        for field in ("county", "city"):
            typed = getattr(self, field) or ""
            place, comma, after = typed.partition(",")
            if not comma and field == "city":
                place, _, after = typed.rpartition(" ")
            code = _state_code(after) if comma or len(after) == 2 else None
            same = code and self.state in (None, code)
            if comma and not same:
                raise ValueError(
                    f"{after.strip()} in {field} does not fit state. Write the {field} alone, such "
                    "as Houston, and the state in state"
                )
            if same and _place(place):
                setattr(self, field, place.strip())
                self.state = code
        return self


class _Company(_Where):
    name: str | None = Field(
        default=None,
        min_length=2,
        max_length=100,
        description="Company or plant name, such as Tyson Foods or DuPont.",
    )

    @field_validator("name")
    @classmethod
    def _real_name(cls, value: str | None) -> str | None:
        if value and not _echo_name(value):
            raise ValueError("Write a company name with letters or numbers, such as Tyson Foods")
        return value


class _Plants(_Company):
    zip: str | None = Field(
        default=None, pattern=r"^\d{5}$", description="Five-digit ZIP code of the site."
    )
    industry: str | None = Field(
        default=None,
        min_length=2,
        max_length=80,
        description=(
            "Industry in plain words or a NAICS code, such as food processing, plastics or 325."
        ),
    )


class FacilitySearch(_Plants):
    violation: Literal["current", "serious", "repeated"] | None = Field(
        default=None,
        description=(
            "current is in violation now. serious is in serious violation now. repeated is in "
            "violation in more than 2 of the last 12 quarters."
        ),
    )
    event: Literal["inspection", "violation_notice", "enforcement_action"] | None = Field(
        default=None, description="Only sites that had this in the last within_years years."
    )
    within_years: int | None = Field(
        default=None,
        ge=1,
        le=5,
        description="How far back event and penalized look. Without it, event looks back 1 year.",
    )
    penalized: bool = Field(
        default=False,
        description=(
            "true for sites that got a penalty, newest first. Add within_years for recent ones."
        ),
    )
    program: (
        Literal["air", "water", "hazardous_waste", "drinking_water", "toxic_releases"] | None
    ) = Field(default=None, description="Only sites in this EPA program.")
    major_only: bool = Field(
        default=False, description="true for sites the EPA calls major, usually the large ones."
    )
    include_inactive: bool = Field(
        default=False, description="true to add sites with no active permit, such as closed ones."
    )
    sort: (
        Literal[
            "name",
            "latest_penalty",
            "largest_penalties",
            "latest_enforcement_action",
            "latest_violation_notice",
            "latest_inspection",
            "most_quarters_in_violation",
            "largest_toxic_releases",
            "largest_greenhouse_gas",
        ]
        | None
    ) = Field(
        default=None,
        description=(
            "Leave out for the newest event or penalty first when you ask for one, and the newest "
            "inspection otherwise."
        ),
    )

    @model_validator(mode="after")
    def _years_of_something(self) -> Self:
        if self.within_years and not (self.event or self.penalized):
            raise ValueError("within_years needs event or penalized")
        return self


class FacilityGet(BaseModel, extra="forbid", str_strip_whitespace=True):
    facility_id: str = Field(
        min_length=5,
        max_length=30,
        pattern=r"^[A-Za-z0-9]+$",
        description=(
            "registry_id from facilities.search, tri_id from contacts.search, water_system_id "
            "from water_systems.search or any EPA permit number."
        ),
    )
    history_limit: int = Field(
        default=10, ge=1, le=200, description="How many rows to return in each history list."
    )


class ContactSearch(_Plants):
    pass


class WaterSystemSearch(_Company):
    min_people_served: int | None = Field(
        default=None, ge=0, le=20_000_000, description="Smallest number of people served."
    )
    max_people_served: int | None = Field(
        default=None, ge=0, le=20_000_000, description="Largest number of people served."
    )
    system_type: Literal["community", "school_or_workplace", "transient"] = Field(
        default="community",
        description=(
            "community serves homes all year. school_or_workplace serves the same people daily. "
            "transient serves visitors, such as at a campground."
        ),
    )
    owner: (
        Literal[
            "local_government",
            "private",
            "public_and_private",
            "native_american",
            "state_government",
            "federal_government",
        ]
        | None
    ) = Field(default=None, description="Who owns the system.")
    has_email: bool = Field(
        default=False, description="true for systems whose contact has an email address."
    )

    @model_validator(mode="after")
    def _ordered(self) -> WaterSystemSearch:
        low, high = self.min_people_served, self.max_people_served
        if low is not None and high is not None and low > high:
            raise ValueError("min_people_served is larger than max_people_served")
        return self


def _listed_names(row: Mapping[str, Any]) -> list[str]:
    """The names on each permit. ECHO joins them with commas, and "ACME, INC." is one name."""
    text = ", ".join(str(row[column]) for column in _NAME_LISTS if row[column])
    parts = re.split(r",\s+(?!(?:INC|LLC|L\.L\.C|LLP|LP|L\.P|LTD|CORP|CO)\b)", text)
    return [name for part in parts if (name := part.strip())]


def _echo_row(row: dict[str, Any]) -> Row:
    facts = _pick(row, {column: name for column, (_, name) in _COLUMNS.items()})
    facts["county"] = facts["county"] or facts["county_as_reported"]
    for column, (_, name) in _CODE_LISTS.items():
        facts[name] = _coded(row.get(column))
    others = dict.fromkeys(name for name in _listed_names(row) if name != facts["name"])
    facts["other_names"] = list(others)
    facts["permit_ids"] = {
        name: cast("JsonValue", str(row[column]).split())
        for column, (_, name) in _ID_LISTS.items()
        if row[column]
    }
    facts["report_url"] = f"{_REPORT}{facts['registry_id']}"
    return facts


def _spans(row: Mapping[str, Any]) -> Row:
    """Read quarter cells such as 05/15/2024, ---> and 08/03/2026 as a start and an end."""
    cells = [str(row.get(f"Qtr{n}Status") or "") for n in range(1, 14)]
    dates = [day for cell in cells for day in re.findall(r"\d\d/\d\d/\d{4}", cell)]
    filled = [cell for cell in cells if cell]
    ongoing = bool(filled) and filled[-1].startswith("-")
    resolved = _day(dates[-1]) if len(dates) > 1 and not ongoing else None
    return {
        "found_date": _day(dates[0]) if dates else None,
        "resolved_date": resolved,
        "ongoing": True if ongoing else False if resolved else None,
    }


# The report parts that the history lists come from. ECHO names a part even when it is empty.
_HISTORY_PARTS = (
    "AirCompliance",
    "RCRACompliance",
    "ViolationsEnforcementActions",
    "FormalActions",
    "ICISFormalActions",
    "Notices",
    "ComplianceHistory",
    "CWAEffluentComplianceEXP",
    "TRIHistory",
    "TRIReleases",
    "DmrPollLoads",
    "RCRAWasteHistory",
    "WebFireDocuments",
)


def _violations(report: Mapping[str, Any]) -> list[Row]:
    found: list[Row] = []
    for section, key, law, fields in (
        ("AirCompliance", "HPVProgramsPollutants", "air", _AIR_VIOLATION),
        ("AirCompliance", "FRVProgramsPollutants", "air", _AIR_VIOLATION),
        ("RCRACompliance", "Violations", "hazardous waste", _WASTE_VIOLATION),
    ):
        for source in _part(report, section, "Sources"):
            for row in _part(source, key):
                facts: Row = {"law": law, **_spans(row), **_pick(row, fields)}
                found.append(facts)
                if law == "air":
                    facts["type"] = _AIR_KINDS.get(str(facts["type"]), facts["type"])
    for source in _part(report, "ViolationsEnforcementActions", "Sources"):
        for row in _part(source, "Violations"):
            # A row with no number only holds an old enforcement action.
            if row.get("ViolationID"):
                found.append({"law": "drinking water", **_pick(row, _WATER_VIOLATION)})
    return found


def _over_limit(report: Mapping[str, Any]) -> list[Row]:
    """Pollutants in waste water above the permit limit, by the first day of the quarter."""
    header = (report.get("CWAEffluentComplianceEXP") or {}).get("Header") or {}
    found: list[Row] = []
    for source in _part(report, "CWAEffluentComplianceEXP", "Sources"):
        for row in _part(source, "Parameters"):
            over = {
                str(_day(header.get(f"Qtr{n}Start"))): _text(row[f"Qtr{n}Value"])
                for n in range(1, 14)
                if str(row.get(f"Qtr{n}Value") or "").endswith("%")
            }
            if over:
                found.append(
                    {
                        "pollutant": _text(row["ParameterName"]),
                        "discharge_point": _text(row["DischargePoint"]),
                        "measured_as": _text(row["MeasurementType"]),
                        "over_limit_by_quarter": cast("JsonValue", over),
                        "permit_id": _text(row["SourceID"]),
                    }
                )
    return sorted(
        found, key=lambda f: max(cast("dict[str, str]", f["over_limit_by_quarter"])), reverse=True
    )


def _by_year(section: Any, rows: str, label: str, ending: str) -> list[Row]:
    """Turn columns such as Year10Pounds back into years."""
    header = (_part(section, "Header") or [{}])[0] if isinstance(section, dict) else {}
    found: list[Row] = []
    for row in _part(section, rows) if isinstance(section, dict) else []:
        years = {
            str(year): _number(row.get(f"{key}{ending}"))
            for key, year in sorted(header.items(), key=lambda pair: str(pair[1]), reverse=True)
            if _number(row.get(f"{key}{ending}")) is not None
        }
        if any(years.values()):
            facts: Row = {"name": _text(row.get(label)), "by_year": cast("JsonValue", years)}
            if "SourceID" in row:
                facts["permit_id"] = _text(row["SourceID"])
            found.append(facts)
    return found


def _latest(rows: Iterable[Mapping[str, str]]) -> dict[str, Mapping[str, str]]:
    """The newest TRI row of each plant."""
    ordered = sorted(rows, key=lambda row: row["reporting_year"])
    return {row["tri_facility_id"]: row for row in ordered}


def _tri_contacts(site: Mapping[str, str], forms: Iterable[Mapping[str, str]]) -> list[JsonValue]:
    """The public contact and whoever signed the reports of the same plant and year."""
    year = site["reporting_year"]
    plant = {"plant": _text(site["facility_name"]), "tri_id": site["tri_facility_id"]}
    found: list[JsonValue] = []
    if name := _text(site["asgn_public_contact"]):
        found.append(
            {
                "role": "public contact",
                **plant,
                "name": name,
                "phone": _phone(site["asgn_public_phone"]),
                "extension": _text(site["asgn_public_phone_ext"]),
                "email": (_text(site["asgn_public_contact_email"]) or "").lower() or None,
                "reporting_year": int(year),
                "label": _CONTACT_LABEL.format(year=year),
            }
        )
    signed: dict[tuple[str | None, str | None], str | None] = {}
    for form in sorted(forms, key=lambda form: form["certif_date_signed"], reverse=True):
        key = _text(form["certif_name"]), _text(form["certif_official_title"])
        if key[0]:
            signed.setdefault(key, _day(form["certif_date_signed"]))
    for (person, title), day in signed.items():
        found.append(
            {
                "role": "signed the report",
                **plant,
                "name": person,
                "title": title,
                "signed_date": day,
                "reporting_year": int(year),
                "label": _SIGNER_LABEL.format(year=year),
            }
        )
    return found


def _water_row(row: Mapping[str, str], area: Mapping[str, str]) -> Row:
    facts = _pick(row, _WATER)
    for name, codes in _WATER_CODES.items():
        facts[name] = codes.get(str(facts[name]), facts[name])
    facts["counties_served"] = _text(area.get("county_served"))
    facts["cities_served"] = _text(area.get("city_served"))
    facts["zips_served"] = _text(area.get("zip_code_served"))
    street = [_text(row["address_line1"]), _text(row["address_line2"])]
    facts["contact"] = {
        "name": _text(row["admin_name"]),
        "organization": _text(row["org_name"]),
        "email": (_text(row["email_addr"]) or "").lower() or None,
        "phone": _phone(row["phone_number"]),
        "extension": _text(row["phone_ext_number"]),
        "other_phone": _phone(row["alt_phone_number"]),
        "fax": _phone(row["fax_number"]),
        "street": ", ".join(part for part in street if part) or None,
        "city": _text(row["city_name"]),
        "state": _text(row["state_code"]),
        "zip": _text(row["zip_code"]),
        "label": _WATER_LABEL,
    }
    return facts


class EpaFacilitiesAdapter(SourceAdapter):
    provider_id = "epa-facilities"

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._settings = settings
        self._http = http
        self._memory = Memory(_TTL_SECONDS)
        self._greenchill = GreenChill(http)
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="EPA plants, violations and contacts",
            description=(
                "Industrial plants and water utilities that the EPA regulates, with inspections, "
                "violations, penalties, emissions and the named plant contact."
            ),
            homepage="https://echo.epa.gov/",
            license="U.S. government work in the public domain",
            attribution="U.S. Environmental Protection Agency, ECHO and Envirofacts",
            capabilities=(
                CapabilityDescriptor(
                    id="facilities.search",
                    summary=(
                        "Which plants operate in a city, county or state and industry, and which "
                        "of them had a recent EPA violation, penalty or inspection?"
                    ),
                    input_model=FacilitySearch,
                ),
                CapabilityDescriptor(
                    id="facilities.get",
                    summary=(
                        "What does this plant emit, what permits, violations and penalties does "
                        "it have, and who is the contact there?"
                    ),
                    input_model=FacilityGet,
                ),
                CapabilityDescriptor(
                    id="contacts.search",
                    summary=(
                        "Who is the contact or plant manager at a company's plants, with phone "
                        "and email, by company, parent company, place or industry?"
                    ),
                    input_model=ContactSearch,
                ),
                CapabilityDescriptor(
                    id="water_systems.search",
                    summary=(
                        "Find drinking water utilities in a state, county or city by customers "
                        "served, with the administrator's phone and email."
                    ),
                    input_model=WaterSystemSearch,
                ),
                CapabilityDescriptor(
                    id="greenchill_stores.search",
                    summary=(
                        "Which supermarkets and grocery stores did the EPA certify for their "
                        "refrigeration systems (GreenChill), by chain, city, state and level?"
                    ),
                    input_model=GreenChillStores,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {capability.id for capability in self.descriptor.capabilities}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "facilities.search":
            return await self._facilities(cast(FacilitySearch, options))
        if capability_id == "facilities.get":
            return await self._facility(cast(FacilityGet, options))
        if capability_id == "greenchill_stores.search":
            return await self._greenchill.search(cast(GreenChillStores, options))
        if capability_id == "contacts.search":
            return await self._contacts(cast(ContactSearch, options))
        return await self._water_systems(cast(WaterSystemSearch, options))

    async def _echo(self, service: str, params: Mapping[str, str | int]) -> tuple[Any, str]:
        result = await self._http.get(
            f"{_ECHO}/{service}",
            allowed_hosts=_HOSTS,
            params={"output": "JSON", **params},
            timeout_seconds=_TIMEOUT_SECONDS,
        )
        try:
            body = result.json()
        except UpstreamError:
            ensure_success(result, provider="EPA ECHO")
            raise
        found = body.get("Results") if isinstance(body, dict) else None
        if not isinstance(found, dict):
            ensure_success(result, provider="EPA ECHO")
            raise UpstreamError("EPA ECHO sent an answer with no results in it")
        error = found.get("Error")
        if error:
            message = str(error.get("ErrorMessage") if isinstance(error, dict) else error)
            if "Queryset Limit" in message:
                size = re.search(r"\d+", message)
                raise InvalidOptions(
                    f"ECHO finds {int(size[0]):,} sites and sends at most about 100,000. "
                    "Add a city, a name, an industry, a program or a violation filter."
                    if size
                    else "ECHO finds too many sites. Add a city, a name or an industry."
                )
            if "is invalid" in message:
                raise ResourceNotFound(
                    "ECHO has no site with this ID. Use a registry_id from facilities.search."
                )
            raise UpstreamError(f"EPA ECHO could not run the search. It said: {message[:120]}")
        ensure_success(result, provider="EPA ECHO")
        return found, result.url

    async def _table(self, path: str, keep: Callable[[dict[str, str]], bool]) -> list[Any]:
        """Rows of one Envirofacts table that pass ``keep``. The text stays in memory."""

        async def build() -> str:
            result = await self._http.get(
                f"{_FACTS}/{path}", allowed_hosts=_HOSTS, timeout_seconds=_TIMEOUT_SECONDS
            )
            ensure_success(result, provider="EPA Envirofacts")
            await asyncio.to_thread(rows, result.text)  # A page of another kind is not kept.
            return result.text

        def rows(text: str) -> csv.DictReader[str]:
            reader = csv.DictReader(io.StringIO(text))
            if not text.strip():
                return reader
            missing = _NEEDED[path.split("/")[0].split(".")[-1]] - set(reader.fieldnames or ())
            if missing:
                raise UpstreamError(
                    f"EPA Envirofacts no longer sends these columns: {', '.join(sorted(missing))}"
                )
            return reader

        def read(text: str) -> list[Any]:
            return [row for row in rows(text) if keep(row)]

        # A path such as tri.name lists a few IDs. Only whole tables are worth keeping.
        listed = "." in path.split("/")[0]
        text = await (build() if listed else self._memory.remember(path, build))
        return await asyncio.to_thread(read, text)

    async def _industries(self) -> dict[str, str]:
        async def build() -> dict[str, str]:
            found, _ = await self._echo("rest_lookups.naics_codes", {})
            table = {
                str(row.get("ValueCode")): str(row.get("ValueDescription"))
                for row in _part(found, "LuValues")
                if str(row.get("ValueCode")).isdigit()
            }
            if len(table) < 100:
                raise UpstreamError("EPA ECHO sent no list of industries")
            return table

        return await self._memory.remember("naics", build)

    async def _codes(self, typed: str | None) -> tuple[list[str], list[JsonValue]]:
        if not typed:
            return [], []
        table = await self._industries()
        codes = _industry(typed, table)
        # The list writes these sectors as 31-33 and 44-45.
        names = dict.fromkeys(("31", "32", "33"), "Manufacturing") | table
        names |= dict.fromkeys(("44", "45"), "Retail Trade")
        return codes, [{"code": code, "name": names.get(code)} for code in codes]

    async def _facilities(self, options: FacilitySearch) -> AdapterResult:
        codes, industries = await self._codes(options.industry)
        params: dict[str, str | int] = {}
        if options.name:
            # CONTAINS keeps ECHO from finding BALLFIELD for BALL.
            params |= {"p_fn": _echo_name(options.name), "p_fntype": "CONTAINS"}
        if options.state:
            params["p_st"] = options.state
        # ECHO matches the start of a place and takes % as any letters. Rows are checked below.
        if options.city:
            params["p_ct"] = "%".join(_place(options.city))
        if options.county:
            params["p_co"] = "%".join(_place(options.county))
        if options.zip:
            params["p_zip"] = options.zip
        if codes:
            params["p_ncs"] = ",".join(codes)
        if options.program:
            params["p_med"] = _PROGRAMS[options.program]
        if options.violation:
            params |= _VIOLATIONS[options.violation]
        sort = "latest_inspection"
        if options.event:
            flag, years, sort = _EVENTS[options.event]
            params |= {flag: "W", years: options.within_years or 1}
        if options.penalized:
            params["p_pen"] = "ANY"
            sort = "latest_penalty"
        if options.major_only:
            params["p_maj"] = "Y"
        if not params:
            raise InvalidOptions("Give a name, a place, an industry or a violation filter")
        if not options.include_inactive:
            params["p_act"] = "Y"
        sort = options.sort or sort

        words = _name_words(options.name or "")
        commands = bool(_COMMANDS & set(words))
        since = None
        if options.penalized and options.within_years:
            back = timedelta(days=round(365.25 * options.within_years))
            since = (datetime.now(UTC) - back).date().isoformat()
        checked = bool(options.city or options.county or commands)
        size = (
            max(200 if since else 50, options.limit) if checked or since or words else options.limit
        )

        async def start() -> tuple[dict[str, Any], str, int]:
            answer, url = await self._echo(
                "echo_rest_services.get_facilities", {**params, "responseset": size}
            )
            rows = _number(answer.get("QueryRows"))
            if not isinstance(rows, int) or not answer.get("QueryID"):
                raise UpstreamError("EPA ECHO did not say how many sites it found")
            return answer, url, rows

        began = time.monotonic()
        found, search_url, listed = await start()
        apart = not listed and len(words) > 1 and not commands
        if apart:
            del params["p_fntype"]
            params["p_fn"] = " ".join(words)
            found, search_url, listed = await start()
        if words and listed > _MAX_NAMED:
            raise InvalidOptions(
                f"ECHO finds {listed:,} sites with {options.name} in a name. Add a state, a city "
                "or more of the name."
            )
        order: dict[str, str | int] = {"newsort": _SORTS[sort]}
        if sort != "name":
            order["descending"] = "Y"

        def fits(row: Mapping[str, Any]) -> bool:
            return (
                _in_place(options.city, row["FacCity"])
                and _in_place(options.county, row["FacStdCountyName"] or row["FacCounty"])
                and (not commands or bool(self._matched(str(options.name), row)))
                and (not since or (_day(row["FacDateLastPenalty"]) or "") >= since)
            )

        urls = [search_url]
        kept: list[tuple[int, dict[str, Any]]] = []
        # offset counts the rows that ECHO lists, so a later page need not read the first ones.
        first = options.offset // size
        block = first
        last = listed
        while block * size < last and block < first + _MAX_BLOCKS and len(kept) < options.limit:
            if block > first and time.monotonic() - began > _MAX_SECONDS:
                break
            page, url = await self._echo(
                "echo_rest_services.get_qid",
                {
                    "qid": str(found["QueryID"]),
                    "pageno": block + 1,
                    "qcolumns": _ECHO_NUMBERS,
                    **order,
                },
            )
            urls.append(url)
            rows = _part(page, "Facilities")
            # ECHO hands out search numbers again, so the count shows whose rows these are.
            if _number(page.get("QueryRows")) != listed or not rows:
                raise UpstreamError("EPA ECHO mixed up two searches. Try again.")
            if missing := [name for name in _ECHO_NAMES if name not in rows[0]]:
                raise UpstreamError(f"EPA ECHO no longer sends these columns: {', '.join(missing)}")
            if options.name and block == first:
                self._check_name(options.name, rows)
            if since and sort == "latest_penalty":
                # The rows run from the newest penalty, so nothing after the first old one fits.
                old = (
                    at for at, r in enumerate(rows) if (_day(r["FacDateLastPenalty"]) or "") < since
                )
                last = min(last, block * size + next(old, listed))
            places = enumerate(rows, block * size)
            kept += [(at, row) for at, row in places if at >= options.offset and fits(row)]
            block += 1
        read = min(block * size, last)
        shown = kept[: options.limit]
        facts = [_echo_row(row) for _, row in shown]
        if options.name:
            for (_, row), plant in zip(shown, facts, strict=True):
                plant["matched_name"] = matched = self._matched(options.name, row)
                plant["name_is_current"] = matched == plant["name"] if matched else None
        more = len(kept) > options.limit or read < last
        end = shown[-1][0] + 1 if len(kept) >= options.limit else read
        whole = read == last and options.offset == 0
        cut = since is None or options.offset < last < listed
        total = len(kept) if whole else None if checked or not cut else last

        notes: list[JsonValue] = [_ECHO_NOTE]
        if not options.include_inactive:
            notes.append(
                "Only sites with an active permit are here. Set include_inactive for the others."
            )
        if total is None:
            notes.append(
                f"ECHO lists {listed:,} sites before the place, name and penalty date are checked. "
                f"Rows up to {read:,} were checked, so there is no exact total."
            )
        if apart and listed:
            notes.append(
                "No site has these words side by side. The sites here have all of them, so check "
                "the names."
            )
        elif words:
            notes.append(
                "A site fits when the name is part of any name on its permits, a street or an "
                "older owner included. matched_name shows it, or null for a name that ECHO keeps "
                "to itself. name_is_current is false when only another name fits, and then the "
                "site can belong to someone else today. A shorter name finds more."
            )
        if not facts and options.offset >= listed > 0:
            notes.append(f"offset {options.offset} is past the last match.")
        elif more and not facts:
            notes.append("None of the rows checked fits. Go on with offset from next_cursor.")
        elif not facts:
            notes.append(
                "ECHO has no more sites that fit all of these filters. Try the name on the "
                "plant's permit, fewer filters or include_inactive."
            )
        data: Row = {
            "facilities": cast("JsonValue", facts),
            "total": total,
            "sort": sort,
            "industries_searched": industries,
            "notes": notes,
        }
        if total == listed:
            data["counts"] = {name: _number(found.get(key)) for name, key in _COUNTS.items()}
        return AdapterResult(
            data=data,
            source_urls=urls,
            page=Page(total=total, next_cursor=str(end) if more else None),
            primitives=[self._plant(row) for row in facts],
        )

    @staticmethod
    def _matched(name: str, row: Mapping[str, Any]) -> str | None:
        names = (str(row["FacName"]), *_listed_names(row))
        return next((each for each in names if _same_name(name, each)), None)

    @staticmethod
    def _check_name(name: str, rows: list[dict[str, Any]]) -> None:
        """ECHO drops a name it cannot use and then lists every site. Say so instead."""
        # A few rows can all fit by an older name that ECHO does not send.
        if len(rows) < 10:
            return
        columns = ("FacName", *_NAME_LISTS)
        text = "".join(_words(" ".join(str(row[c] or "") for row in rows for c in columns)))
        if not any(word[:4].rstrip("s") in text for word in _name_words(name)):
            raise InvalidOptions(
                f"ECHO cannot search for the name {name}. Write more of the company name."
            )

    def _plant(self, facts: Row) -> Primitive:
        industries = cast("list[dict[str, str]]", facts["industries"])
        place = ", ".join(str(facts[key]) for key in ("city", "state") if facts[key])
        return Organization(
            id=f"{self.provider_id}:{facts['registry_id']}",
            provider=self.provider_id,
            title=str(facts["name"]),
            name=str(facts["name"]),
            summary=f"{facts['status']}. Penalties in 5 years: "
            f"${facts['penalties_5_years_usd'] or 0:,}",
            url=cast(str, facts["report_url"]),
            identifiers={"epa_registry_id": str(facts["registry_id"])},
            industry=industries[0]["name"] if industries else None,
            location=place or None,
            attributes=facts,
        )

    async def _facility(self, options: FacilityGet) -> AdapterResult:
        wanted = options.facility_id.upper()
        report, url = await self._echo("dfr_rest_services.get_dfr", {"p_id": wanted})
        if sites := _part(report, "MultipleFRSFacilities", "RegistryIDs"):
            choices = " ".join(
                f"{row.get('RegistryID')} is {_text(row.get('FacilityName'))} in "
                f"{_text(row.get('FacilityCity')) or 'no listed city'}, {row.get('FacilityState')}."
                for row in sites
            )
            raise InvalidOptions(
                f"{wanted} belongs to {len(sites)} sites. Pass the number of one of them as "
                f"facility_id. {choices}"
            )
        permits = _part(report, "Permits")
        registry = _text(report.get("RegistryID"))
        if not permits or not registry:
            raise UpstreamError("EPA ECHO sent a facility report with no permits in it")
        site = permits[0]
        urls = [url]
        notes: list[JsonValue] = [
            "Violations are alleged. An action can be in enforcement_actions and in federal_cases, "
            "so do not add the two. A federal case for a whole company shows its full penalty at "
            "each site. For air, resolved_date can be the day an action addressed the violation. "
            "Releases of toxic chemicals are in pounds. EPA gives no unit for "
            "hazardous_waste_amounts. A violation with a found_date only has no end on record.",
        ]
        contacts, parents = await self._site_contacts(permits, urls, notes)

        def dated(rows: Iterable[Row], key: str) -> list[Row]:
            return sorted(rows, key=lambda row: str(row[key] or ""), reverse=True)

        chemicals = _by_year(report.get("TRIReleases"), "Chemicals", "ChemicalName", "Pounds")
        chemicals.sort(
            key=lambda c: next(iter(cast("dict[str, float]", c["by_year"]).items())), reverse=True
        )
        sections: dict[str, list[Row]] = {
            "violations": dated(_violations(report), "found_date"),
            "enforcement_actions": dated(
                (_pick(row, _ACTION) for row in _part(report, "FormalActions", "Action")), "date"
            ),
            "federal_cases": dated(
                (_pick(row, _CASE) for row in _part(report, "ICISFormalActions", "Action")),
                "settled_date",
            ),
            "violation_notices": dated(
                (_pick(row, _NOTICE) for row in _part(report, "Notices", "Notice")), "date"
            ),
            "inspections": dated(
                (
                    _pick(row, _INSPECTION)
                    for row in _part(report, "ComplianceHistory", "Inspection")
                ),
                "date",
            ),
            "waste_water_over_limit": _over_limit(report),
            "toxic_releases": dated(
                (
                    _pick(row, _RELEASE)
                    for source in _part(report, "TRIHistory", "Sources")
                    for row in _part(source, "ReleaseYear")
                ),
                "year",
            ),
            "chemicals_released_lb": chemicals,
            "waste_water_loads": _by_year(
                report.get("DmrPollLoads"), "Loads", "LoadingsType", "Value"
            ),
            "hazardous_waste_amounts": _by_year(
                report.get("RCRAWasteHistory"), "WasteHistory", "WasteType", "Value"
            ),
            "air_reports": dated(
                (_pick(row, _AIR_REPORT) for row in _part(report, "WebFireDocuments")), "date"
            ),
        }
        absent = [name for name in _HISTORY_PARTS if name not in report]
        if len(absent) == len(_HISTORY_PARTS):
            raise UpstreamError("EPA ECHO sent a facility report without its history")
        if absent:
            notes.append(
                f"ECHO sent no {', '.join(absent)} part for this site, so an empty list built "
                "from it is not proof of none."
            )
        counts = {name: len(rows) for name, rows in sections.items()}
        if cut := [name for name, count in counts.items() if count > options.history_limit]:
            notes.append(
                f"These lists are cut at {options.history_limit} rows: {', '.join(cut)}. Raise "
                "history_limit for more. history_counts has the full numbers."
            )
        industries = {
            str(code["NAICSCode"]): _text(code.get("NAICSDesc"))
            for source in _part(report, "NAICS", "Sources")
            for code in _part(source, "NAICSCodes")
        }
        address = {
            "street": _text(site.get("FacilityStreet")),
            "city": _text(site.get("FacilityCity")),
            "county": _text(site.get("FacilityCountyName")),
            "state": _text(site.get("FacilityState")),
            "zip": _text(site.get("FacilityZip")),
        }
        name = _text(site.get("FacilityName")) or registry
        data: Row = {
            "registry_id": registry,
            "name": name,
            "other_names": cast(
                "JsonValue",
                list(
                    dict.fromkeys(
                        other
                        for permit in permits
                        if (other := _text(permit.get("FacilityName"))) and other != name
                    )
                ),
            ),
            **address,
            "latitude": _number(site.get("Latitude")),
            "longitude": _number(site.get("Longitude")),
            "industries": [{"code": code, "name": text} for code, text in industries.items()],
            "parent_companies": parents,
            "contacts": contacts,
            "record_by_law": cast(
                "JsonValue",
                [
                    _pick(row, _SUMMARY)
                    for row in _part(report, "EnforcementComplianceSummaries", "Summaries")
                ],
            ),
            "permits": cast(
                "JsonValue",
                [_pick(row, _PERMIT) for row in permits if row.get("Statute")],
            ),
            **{
                name: cast("JsonValue", rows[: options.history_limit])
                for name, rows in sections.items()
            },
            "history_counts": cast("JsonValue", counts),
            "data_as_of": {
                str(row.get("EPASystem")): _day(row.get("SystemExtractDate"))
                for row in _part(report, "SystemExtractDates", "Dates")
            },
            "report_url": f"{_REPORT}{registry}",
            "notes": notes,
        }
        return AdapterResult(
            data=data,
            source_urls=urls,
            primitives=[
                Organization(
                    id=f"{self.provider_id}:{registry}",
                    provider=self.provider_id,
                    title=name,
                    name=name,
                    url=f"{_REPORT}{registry}",
                    identifiers={"epa_registry_id": registry},
                    industry=next((text for text in industries.values() if text), None),
                    location=", ".join(part for part in (address["city"], address["state"]) if part)
                    or None,
                    attributes={
                        "contacts": contacts,
                        "parent_companies": parents,
                        "history_counts": cast("JsonValue", counts),
                    },
                )
            ],
        )

    async def _site_contacts(
        self, permits: list[dict[str, Any]], urls: list[str], notes: list[JsonValue]
    ) -> tuple[list[JsonValue], list[JsonValue]]:
        """Contacts of a site from its TRI reports and its water system, with the parent."""

        def ids(system: str) -> list[str]:
            found = (str(p.get("SourceID")) for p in permits if p.get("EPASystem") == system)
            return [i for i in dict.fromkeys(found) if i.isalnum()][:_MAX_TRI_IDS]

        contacts: list[JsonValue] = []
        parents: list[JsonValue] = []
        plants, systems = ids("TRI"), ids("SDWIS")
        try:
            if plants:
                listed = ",".join(plants)
                path = f"tri.tri_facility_history/tri_facility_id/in/{listed}/csv"
                urls.append(f"{_FACTS}/{path}")
                sites = _latest(await self._table(path, lambda _: True))
                for tri_id, site in sites.items():
                    path = (
                        f"tri.tri_reporting_form/tri_facility_id/in/{tri_id}"
                        f"/reporting_year/equals/{site['reporting_year']}/csv"
                    )
                    urls.append(f"{_FACTS}/{path}")
                    contacts += _tri_contacts(site, await self._table(path, lambda _: True))
                    for parent in dict.fromkeys(_text(site[column]) for column in _PARENTS):
                        if parent:
                            parents.append(
                                {
                                    "name": parent,
                                    "tri_id": tri_id,
                                    "plant": _text(site["facility_name"]),
                                    "reporting_year": int(site["reporting_year"]),
                                }
                            )
            if systems:
                path = f"sdwis.water_system/pwsid/in/{','.join(systems)}/csv"
                urls.append(f"{_FACTS}/{path}")
                for row in await self._table(path, lambda _: True):
                    system = _water_row(row, {})
                    contacts.append(
                        {
                            "role": "water system administrator",
                            "water_system": system["name"],
                            "water_system_id": system["water_system_id"],
                            **cast("Row", system["contact"]),
                        }
                    )
        except UpstreamError as exc:
            note_unread()
            notes.append(f"The contacts could not be read in full. {exc.message}. Try again.")
        if not plants and not systems:
            notes.append(
                "The EPA publishes no named contact for this site. Only plants that report toxic "
                "releases and public water systems have one."
            )
        return contacts, parents

    async def _tri_year(self) -> int:
        """The newest report year that is nearly complete."""

        async def build() -> int:
            year = datetime.now(UTC).year - 1
            result = await self._http.get(
                f"{_FACTS}/tri_facility_history/reporting_year/{year}/COUNT/JSON",
                allowed_hosts=_HOSTS,
                timeout_seconds=_TIMEOUT_SECONDS,
            )
            ensure_success(result, provider="EPA Envirofacts")
            body = result.json()
            rows = [row for row in body if isinstance(row, dict)] if isinstance(body, list) else []
            count = rows[0].get("TOTALQUERYRESULTS") if rows else None
            if not isinstance(count, int):
                raise UpstreamError("EPA Envirofacts did not say how many plants reported")
            return year if count >= _FULL_TRI_YEAR else year - 1

        return await self._memory.remember("tri-year", build)

    async def _contacts(self, options: ContactSearch) -> AdapterResult:
        codes, industries = await self._codes(options.industry)
        names = ("facility_name", *_PARENTS)

        def fits(row: dict[str, str]) -> bool:
            return (
                (not options.name or any(_same_name(options.name, row[n]) for n in names))
                and _in_place(options.city, row["city_name"])
                and _in_place(options.county, row["county_name"])
                and row["zip_code"].startswith(options.zip or "")
            )

        async def read(year: int) -> tuple[list[Any], list[str]]:
            state = f"/state_abbr/{options.state}" if options.state else ""
            plants = f"tri_facility_history{state}/reporting_year/{year}/CSV"
            if not codes:
                return await self._table(plants, fits), [plants]
            # A report number starts with 13 and the last two digits of its year.
            reports = (
                f"tri_submission_naics/doc_ctrl_num/BEGINNING/13{year % 100:02}/primary_ind/1/CSV"
            )
            rows, coded = await asyncio.gather(
                self._table(plants, fits),
                self._table(reports, lambda row: row["naics_code"].startswith(tuple(codes))),
            )
            chosen = {row["tri_facility_id"] for row in coded}
            return [row for row in rows if row["tri_facility_id"] in chosen], [plants, reports]

        # The count of last year's reports is slow, so the plants are read beside it.
        likely = datetime.now(UTC).year - 1
        year, (found, tables) = await asyncio.gather(self._tri_year(), read(likely))
        if year != likely:
            found, tables = await read(year)
        urls = [f"{_FACTS}/{path}" for path in tables]
        found.sort(key=lambda row: (row["facility_name"], row["tri_facility_id"]))
        shown = found[options.offset : options.offset + options.limit]
        forms: list[Any] = []
        coded: list[Any] = []
        titles: dict[str, str] | None = {}
        if shown:
            ids = ",".join(row["tri_facility_id"] for row in shown)
            paths = (
                f"tri.tri_reporting_form/tri_facility_id/in/{ids}/reporting_year/equals/{year}/csv",
                f"tri.tri_submission_naics/tri_facility_id/in/{ids}/doc_ctrl_num/beginsWith/"
                f"13{year % 100:02}/primary_ind/equals/1/csv",
            )
            urls += [f"{_FACTS}/{path}" for path in paths]
            forms, coded = await asyncio.gather(
                *(self._table(path, lambda _: True) for path in paths)
            )
            titles = await if_read(self._industries())
        facts: list[Row] = []
        for row in shown:
            mine = [form for form in forms if form["tri_facility_id"] == row["tri_facility_id"]]
            own = (r["naics_code"] for r in coded if r["tri_facility_id"] == row["tri_facility_id"])
            facts.append(
                _pick(row, _SITE)
                | {
                    "reporting_year": int(row["reporting_year"]),
                    "industries": [
                        {"code": code, "name": (titles or {}).get(code)}
                        for code in sorted(set(own))
                    ],
                    "chemicals_reported": cast(
                        "JsonValue",
                        sorted({name for form in mine if (name := _text(form["cas_chem_name"]))}),
                    ),
                    "contacts": _tri_contacts(row, mine),
                }
            )
        end = options.offset + len(shown)
        notes: list[JsonValue] = [
            _TRI_NOTE,
            f"Names, titles, phones and emails are as reported for {year}.",
        ]
        if titles is None:
            notes.append("The names of the industry codes could not be read just now.")
        if not facts:
            notes.append(
                f"offset {options.offset} is past the last match."
                if found
                else f"No plant that fits reported for {year}. Try the parent company, a wider "
                "place, or facilities.search, which also has smaller plants."
            )
        return AdapterResult(
            data={
                "plants": cast("JsonValue", facts),
                "total": len(found),
                "reporting_year": year,
                "industries_searched": industries,
                "notes": notes,
            },
            source_urls=urls,
            page=Page(total=len(found), next_cursor=str(end) if 0 < end < len(found) else None),
            primitives=[
                Organization(
                    id=f"{self.provider_id}:tri:{row['tri_id']}",
                    provider=self.provider_id,
                    title=str(row["name"]),
                    name=str(row["name"]),
                    url=urls[0],
                    identifiers={"epa_tri_id": str(row["tri_id"])},
                    location=f"{row['city']}, {row['state']}",
                    attributes=row,
                )
                for row in facts
            ],
        )

    async def _water_systems(self, options: WaterSystemSearch) -> AdapterResult:
        scope = f"pws_type_code/{_WATER_TYPES[options.system_type]}/pws_activity_code/A/CSV"
        if options.state:
            scope = f"primacy_agency_code/{options.state}/{scope}"
        paths = f"water_system/{scope}", f"geographic_area/{scope}"

        def fits(row: dict[str, str]) -> bool:
            people = int(row["population_served_count"] or 0)
            return (
                (not options.name or _same_name(options.name, row["pws_name"]))
                and (options.min_people_served or 0) <= people
                and (options.max_people_served is None or people <= options.max_people_served)
                and (not options.owner or row["owner_type_code"] == _OWNERS[options.owner])
                and (not options.has_email or bool(row["email_addr"]))
            )

        served_places = self._table(paths[1], lambda _: True)
        found, area_rows = await asyncio.gather(
            self._table(paths[0], fits),
            # A search by place needs this table. Otherwise it only adds to the rows.
            served_places if options.city or options.county else if_read(served_places),
        )
        areas = {row["pwsid"]: row for row in area_rows or []}
        if options.city or options.county:
            served = ((row, areas.get(row["pwsid"], {})) for row in found)
            found = [
                row
                for row, area in served
                if _in_place(options.county, area.get("county_served"))
                and _in_place(options.city, area.get("city_served"), row["city_name"])
            ]
        found.sort(key=lambda row: (-int(row["population_served_count"] or 0), row["pwsid"]))
        shown = found[options.offset : options.offset + options.limit]
        facts = [_water_row(row, areas.get(row["pwsid"], {})) for row in shown]
        end = options.offset + len(shown)
        notes: list[JsonValue] = [
            _WATER_NOTE,
            "Pass water_system_id to facilities.get for violations and inspections.",
        ]
        if area_rows is None:
            notes.append("The places that each system serves could not be read just now.")
        if options.city:
            notes.append(
                "A system fits the city if it serves it or if its office is there. Many systems "
                "list no city, so try the county too."
            )
        if not facts:
            notes.append(
                f"offset {options.offset} is past the last match."
                if found
                else "No active water system fits. Try the county, a wider size or another "
                "system_type."
            )
        urls = [f"{_FACTS}/{path}" for path in paths]
        return AdapterResult(
            data={"water_systems": cast("JsonValue", facts), "total": len(found), "notes": notes},
            source_urls=urls,
            page=Page(total=len(found), next_cursor=str(end) if 0 < end < len(found) else None),
            primitives=[
                Organization(
                    id=f"{self.provider_id}:water:{row['water_system_id']}",
                    provider=self.provider_id,
                    title=str(row["name"]),
                    name=str(row["name"]),
                    summary=f"Serves {row['people_served_count'] or 0:,} people",
                    url=urls[0],
                    identifiers={"epa_water_system_id": str(row["water_system_id"])},
                    location=", ".join(
                        str(row[key]) for key in ("counties_served", "regulator") if row[key]
                    ),
                    attributes=row,
                )
                for row in facts
            ],
        )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [EpaFacilitiesAdapter(settings, http)]
