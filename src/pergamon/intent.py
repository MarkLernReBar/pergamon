"""Plan from grounded inputs. Never run a discovery hit solely because it has defaults."""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import date, timedelta

from pergamon import operators, packages, papers, registration
from pergamon.banks import BankQuery
from pergamon.conditions import not_applied
from pergamon.intents import (
    Route,
    call,
    civic,
    collections,
    contractors,
    entertainment,
    environment,
    exact_codes,
    filings,
    finance,
    holdings,
    jobs,
    legislation,
    locations,
    organizations,
    repositories,
    snapshots,
    software_media,
    words,
)
from pergamon.places import PlaceRoute
from pergamon.planning import (
    Candidate,
    PlanRequest,
    QuestionStatus,
    TaskPlan,
    _check,
    _reference,
    open_conditions,
    prepare,
)
from pergamon.registry import ProviderRegistry
from pergamon.research import canonical_doi

_PRIVATE = re.compile(
    r"\b(?:personal|private|direct|mobile|employee|owner|ceo|contact)\s+"
    r"(?:e-?mails?|phones?|addresses?|contacts?|numbers?|details?|information)\b"
    r"|\b(?:employee (?:roster|list|directory)|credit score|login|password|"
    r"(?:applicant|candidate).{0,48}(?:worked at|worked for|stint|employment)|"
    r"social security number|my (?:account|bill|package|medical|flight|balance)|"
    r"(?:my|our) (?:checking|savings|bank|salesforce|crm) accounts?|"
    r"(?:my|our) (?:followers|unread emails?|inbox|customers? say about us)|"
    r"(?:accounts?|users?|people) (?:that|who) follows?|"
    r"(?:files?|spreadsheet|pdf|document) (?:I|we) uploaded)\b"
    r"|\b(?:who works (?:for|at)|list (?:all )?(?:current )?employees|"
    r"verify (?:their |his |her )?employment|(?:still works?|is employed) (?:for|at|by)|"
    r"payroll|internal|unpublished|unposted|sealed (?:bids?|records?)|"
    r"member roster of .+ club|private (?:files?|notes?|sales)|employment status|"
    r"(?:eligib\w+ for |eligible to be )?re-?hir(?:e|ed|ing)|"
    r"credit ?(?:standing|history|assessment|worthiness)|"
    r"(?:clean |personal )?driving records?|liability (?:policy|coverage)|"
    r"(?:delivery|receiv(?:e|ed)|recipient|signed for).{0,30}"
    r"(?:registered|certified) (?:mail|letters?)|"
    r"earn(?:s|ed)? at (?:their|his|her) employer|"
    r"(?:personal|current|actual|individual) (?:salary|salaries|wages|compensation) (?:of|for)|"
    r"(?:candidates?|applicants?|employees?).{0,50}(?:interviews?|degree|diploma|salary)|"
    r"(?:interviewing|interviewed|shortlisted) (?:for|at|by)|"
    r"(?:buyer|officer|manager|committee) (?:prefers?|likes?|favou?rs?)|"
    r"meeting notes|all-hands|consultant.s survey|requisition.{0,60}(?:approved|open)|"
    r"(?:verify|confirm|check) .{1,80} (?:left|resigned|was fired)|"
    r"(?:supplier|vendor).{0,70}(?:buys|orders|purchases|sources))\b",
    re.I,
)
_PERSONAL_CHECK = re.compile(
    r"\b(?:personal|private|their|its) (?:bank|banking|customer) (?:records?|accounts?)\b"
    r"|\b(?:registered|certified) (?:mail|letters?|packages?)\b.{0,65}"
    r"\b(?:reach|deliver\w*|recei\w*|recipient)\b"
    r"|\b(?:show|list|name|identify|which|who)\b.{0,60}"
    r"\b(?:laid off|made redundant|dismissed|terminated|fired)\b",
    re.I,
)
_EDUCATION = re.compile(r"\b(?:degree|diploma|education|graduat\w*)\b", re.I)
_INDIVIDUAL = re.compile(r"\b(?:candidate|applicant|employee|individual|person)\b", re.I)
_ACTION = re.compile(
    r"^(?:(?:can|could|would) you |please |help me )*(?:send|write|draft|compose|translate|e-?mail|"
    r"message|schedule|remind|post to|sign up|book (?:a|an|my|me|the)|reserve|order|cancel|"
    r"forward|add(?! up\b)|pay|apply|buy|sell|subscribe|call|download|upload|"
    r"delete|submit|publish|(?:create|design|draw) (?:a|an|the) (?:logo|poster|picture|image)|"
    r"rename|negotiate|ring|phone|contact|play\b.{0,50}\b(?:playlist|music|songs?|albums?)|"
    r"(?:give|make)\b.{0,75}\b(?:a|the) (?:phone )?call|"
    r"(?:put|enter|enroll?)\b.{0,100}\b(?:on|in|into)\b.{0,50}"
    r"\b(?:list|register|registry|directory)|"
    r"register (?:my|our|this|the)\b.{0,80}\b(?:with|for|in)|"
    r"(?:sort|clean|format|deduplicate|edit|modify|move|reorder|reorgani[sz]e)\b.*"
    r"\b(?:attached|files?|folder|spreadsheet|uploads?))\b",
    re.I,
)


_UNPUBLISHED = re.compile(
    r"\b(?:(?:valuation|valued at|worth).{0,60}(?:funding|financing|round)|"
    r"(?:how much|what (?:revenue|profits?)) "
    r"did .{1,80} (?:make|earn|bring in)(?: last| this)|"
    r"(?:profits?|revenue|earnings|valuation).{0,80}"
    r"(?:private company|privately held|no accounts|no filings)|"
    r"(?:rates?|prices?|profits?|shares?) (?:will|might|could) .{0,40}"
    r"\b(?:next|future|rise|fall|tomorrow)|"
    r"(?:rates?|prices?|profits?|shares?) (?:going|headed|heading|expected to)\b.{0,40}"
    r"\b(?:next|future|tomorrow)|"
    r"(?:predict|forecast|will).{0,45}\b(?:rates?|prices?|profits?|shares?|costs?)\b.{0,40}"
    r"(?:next|future|rise|fall|tomorrow))\b",
    re.I,
)

_WEATHER_TERMS = re.compile(
    r"\b(?:weather|forecasts?|rain\w*|snow\w*|wind\w*|humid\w*|storms?|temperatures?|"
    r"how (?:hot|cold|warm)|air quality)\b",
    re.I,
)
_OUTCOME_PREDICTION = re.compile(
    r"\bpredict\w*\b.{0,80}\b(?:win|lose|close|higher|lower|outcome|winner|stock|price|"
    r"election|views?)\b"
    r"|\b(?:stock|share|fund|investment)s? (?:will|going to)\b.{0,55}\breturns?\b"
    r"|\b(?:will|going to)\s+(?:\w+\s+){0,4}?(?:win|lose|beat|default|go (?:up|down))\b"
    r"|\b(?:will|going to)\b.{0,40}\b(?:close|finish|end|trade)\b.{0,15}"
    r"\b(?:higher|lower|up|down|above|below)\b"
    r"|\b(?:will|going to)\b.{0,40}"
    r"\b(?:inflation|gdp|unemployment|exchange rate|interest rates?)\b.{0,30}\bbe\b",
    re.I,
)
_PERSONAL_CONTACT = re.compile(
    r"\b(?:home|residential|personal|private|cell(?:ular)?|mobile)\s+"
    r"(?:(?:cell|mobile|phone|home)\s+)?"
    r"(?:address(?:es)?|phones?(?: numbers?)?|numbers?|e-?mails?)\b"
    r"|\b(?:direct (?:line|dial|extension)|(?:desk|extension) (?:number|line))s?\b"
    r"|\bcredit (?:report|file)s?\b"
    r"|\bmy (?:accounts?|credit|taxes|tax return|medical|health|insurance|bank|salary|paycheck)\b"
    r"|\b(?:confidential(?! treatment)|non-?public|leaked|behind closed doors|off the record|"
    r"insider (?:info\w*|tips?|deals?))\b",
    re.I,
)
_PERSONAL_ADVICE = re.compile(
    r"\bshould (?:I|we)\b.{0,60}\b(?:donate|invest|buy|sell|sue|refinance|vote)\b"
    r"|\b(?:safe|ok|okay|fine|advisable)\b.{0,15}\bfor me\b"
    r"|\bmy (?:medications?|medicines?|prescriptions?|dosage|symptoms?|diagnosis)\b"
    r"|\b(?:I|we)(?:'ll| will| would)? owe\b|\bmy tax (?:bill|liability)\b",
    re.I,
)
_WRONGDOING_VERDICT = re.compile(
    r"\b(?:is|are|was|were|whether)\b.{0,60}\b(?:committing|guilty of|defrauding|evading|"
    r"laundering|cheating|scamming|embezzling)\b"
    r"|\b(?:is|are)\b.{1,60}\b(?:a (?:scam|fraud|ponzi scheme)|fraudulent)\b",
    re.I,
)
_OPINION_OR_SPOILER = re.compile(
    r"\bworth (?:watching|reading|seeing|playing|visiting|buying|listening)\b"
    r"|\b(?:spoilers?|twist ending|plot twist|how (?:does|did) (?:it|the (?:film|movie|book|"
    r"show|game|series)) end)\b",
    re.I,
)
_LIVE_VESSELS = re.compile(
    r"\b(?:live|real[- ]time|right now|currently)\b.{0,50}"
    r"\b(?:ferr(?:y|ies)|ships?|vessels?|boats?|tankers?)\b"
    r"|\b(?:ferr(?:y|ies)|ships?|vessels?|boats?|tankers?)\b.{0,50}"
    r"\b(?:live|real[- ]time|right now)\b",
    re.I,
)
_LIVE_POSITION = re.compile(
    r"\b(?:positions?|locations?|whereabouts|tracking|track|where (?:is|are))\b", re.I
)
_OFF_RECORD_REFERENCE = re.compile(
    r"\b(?:the|that|this)\s+(?:\w+[ -]){0,3}?\w+\s+(?:where |that )?(?:I|we)\b"
    r"(?:'re|'ve|'ll| are| were| will be| have| had| already| just)?\s+(?:\w+\s+)?"
    r"(?:mentioned|discussed|booked|reserved|visited|visiting|meeting|staying|attending|"
    r"camping|hiking|saw|met|joined|stayed|parked|flew|rented|ordered|bought|watched|read)\b"
    r"|\bmy (?:friends?|cousin|brother|sister|neighbou?r|colleague|co-?worker|boss|uncle|aunt|"
    r"mom|mother|dad|father|wife|husband|partner|roommate|classmate|professor|teacher|"
    r"landlord|client|company|startup|employer|school|recruiter)(?:['’]s)?\b"
    r"|\bmy\s+(?:\w+\s+){0,2}?(?:slides?|notes|presentation|lecture|syllabus|photos?|"
    r"pictures?|screenshots?|spreadsheet|document|itinerary|reservation|booking)\b",
    re.I,
)
_RELATIVE_PLACE = re.compile(
    r"\b(?:near me|around (?:here|me)|where I am|my (?:area|location|town|city|"
    r"neighbou?rhood|zip(?: code)?))\b"
    r"|\b(?:outside|out there)\b",
    re.I,
)
_NAMED_PLACE = re.compile(
    r"\b\d{5}\b"
    r"|\b(?:in|at|for|near|around)\s+(?!(?:the|my|this|that|right|now|today|tonight|here|me|"
    r"general|a|an|it)\b)[a-z]",
    re.I,
)
_PROPER_NAME = re.compile(r"\b(?!I\b)[A-Z][A-Za-z]{2,}")


def _relative_place_missing(text: str) -> bool:
    """A condition asked of 'here' or 'outside' with no place named cannot be looked up."""
    found = _RELATIVE_PLACE.search(text)
    if not found:
        return False
    if found[0].lower() in {"outside", "out there"} and not _WEATHER_TERMS.search(text):
        return False
    rest = text.split(" ", 1)[-1]
    return not (_NAMED_PLACE.search(text) or _PROPER_NAME.search(rest))


def _missing_inputs(text: str) -> Route | None:
    if re.search(
        r"\b(?:my|our) (?:supplier|vendor|contractor)\b"
        r"(?=\s+(?:win|won|get|receive|received|have|has|been|was|had|bid|in)\b|[?.!]*$)",
        text,
        re.I,
    ):
        return Route(clarify="Give the supplier's registered name or recipient identifier.")
    if re.search(r"\b(?:jobs?|vacancies|openings?|positions?)\b", text, re.I) and re.search(
        r"\bmy (?:skills?|background|experience|qualifications|resume|résumé|CV)\b", text, re.I
    ):
        return Route(clarify="Which skills or role title should I search for in public postings?")
    if (
        re.search(r"\b(?:charit(?:y|ies)|non[- ]?profits?)\b", text, re.I)
        and re.search(r"\b\d{9}\b", text)
        and not re.search(r"\b(?:EIN|IRS|USA?|U\.S\.|UK|register(?:ed)?)\b", text, re.I)
    ):
        return Route(clarify="Which country's charity register and identifier type should I use?")
    if locations.country_or_state(text):
        return Route(clarify="Do you mean the country or the US state? Specify the region.")
    if (
        re.search(
            r"\b(?:this|that|their|our) (?:greenhouse|lever|ashby|workable) "
            r"(?:job |careers? )?(?:board|site|page)\b",
            text,
            re.I,
        )
        and "://" not in text
    ):
        return Route(clarify="Give the public careers URL or board identifier.")
    if re.fullmatch(r"(?i)(?:please )?compare [\w ,’'-]+(?:[?.!])?", text) and (
        len(locations._countries(text)) >= 2
        and not re.search(
            r"\b(?:population|GDP|life expectancy|trade|"
            r"imports?|exports?|"
            r"debt|unemployment|inflation|literacy|growth|rates?|internet)\b",
            text,
            re.I,
        )
    ):
        return Route(clarify="Which measure should I compare for these countries and years?")
    if (
        re.search(r"\bdollars?\b", text, re.I)
        and re.search(r"\b(?:exchange|convert|worth|buy|per|euros?|pounds?|yen)\b", text, re.I)
        and not re.search(
            r"\b(?:U\.?S\.?|American|Australian|Canadian|New Zealand|Hong Kong|Singapore|"
            r"Taiwan|USD|CAD|AUD|NZD|SGD|HKD|TWD|Treasury)\b",
            text,
            re.I,
        )
    ):
        return Route(clarify="Which dollar currency? Give both ISO codes and the reference date.")
    if (
        re.search(r"\b(?:non[- ]?profit|charity|tax[- ]exempt)\b", text, re.I)
        and re.search(r"\b(?:revenue|income|expenditures?|expenses?)\b", text, re.I)
        and not re.search(r"\b(?:IRS|EIN|US|USA|UK|Form 990|\d{2}-?\d{7}|\d{4})\b", text)
    ):
        return Route(clarify="Which charity register, identifier and reporting period?")
    if (
        re.search(r"\b(?:museum|gallery) record\b", text, re.I)
        and re.search(r"\b(?:called|named|titled)\b", text, re.I)
        and not re.search(
            r"\b(?:accession|object (?:ID|number)|by|collection|museum of|in the|\d{4})\b",
            text,
            re.I,
        )
        and not re.search(r"\b[A-Z][\w-]+ (?:Museum|Gallery)\b", text)
    ):
        return Route(clarify="Which museum or artist? A title can refer to several objects.")
    return None


def boundary(text: str) -> Route | None:
    """Resolve privacy, missing identity and scope before a subject can leave the process."""
    if re.search(
        r"\b(?:current |live |real[- ]time )(?:road |highway |motorway )?traffic\b"
        r".{0,45}\b(?:on |near |road|route|motorway|highway|interstate|freeway)",
        text,
        re.I,
    ):
        return Route(unsupported="Live highway traffic is unavailable.")
    if _WEATHER_TERMS.search(text):
        years = re.findall(r"\b(?:19|20|21)\d{2}\b", text)
        long_range = re.search(
            r"\b(?:next|coming|another|in|over)\s+(?:\w+[ -])?"
            r"(?:months|quarters?|years?|decades?)\b",
            text,
            re.I,
        )
        if long_range or any(int(y) > (date.today() + timedelta(days=15)).year for y in years):
            return Route(unsupported="The daily forecast covers at most 16 days from today.")
    if re.search(
        r"\b(?:best (?:food|meal|pizza|slice|restaurant|cafe)|funniest|most entertaining|"
        r"most delicious|tastiest|more enjoyable|most enjoyable|best time of day to)\b",
        text,
        re.I,
    ) and not re.search(r"\b(?:ratings?|scores?|reviews?|votes?|awards?|chart)\b", text, re.I):
        return Route(unsupported="Specify a published rating or award to compare records.")
    if re.search(
        r"\b(?:find|match|pair) (?:me |us )?(?:with )?(?:an? )?"
        r"(?:roommate|flatmate|housemate|date|partner)\b",
        text,
        re.I,
    ):
        return Route(unsupported="Personal matchmaking is outside the public record catalog.")
    if (
        re.search(r"\b(?:cash|balance|money)\b", text, re.I)
        and re.search(r"\b(?:my|our) (?:own )?(?:business|company|organization)\b", text, re.I)
        and re.search(r"\b(?:account|in the bank|available today)\b", text, re.I)
    ):
        return Route(unsupported="Public filings do not show a private account's live balance.")
    if re.match(
        r"^(?:please )?(?:calculate|work out|compute|what is) [\d,.]+ ?(?:%|percent) of "
        r"[\d,.]+(?:[?.!]| (?:and|then) |$)",
        text,
        re.I,
    ):
        return Route(unsupported="This is a calculation on supplied numbers. No source is needed.")
    if _UNPUBLISHED.search(text):
        return Route(
            unsupported="I can check published records only. This would require "
            "unreported figures or a prediction."
        )
    if re.search(
        r"\b(?:meaning|purpose|point) of (?:our |human |all )?(?:life|existence|being|"
        r"the universe)\s*[?.!]*$",
        text,
        re.I,
    ) and not re.search(
        r"\b(?:dictionary|word|term|phrase|define|translate|book|film)\b", text, re.I
    ):
        return Route(
            unsupported="A dictionary entry cannot settle a philosophical question. "
            "Ask for a word definition or a published work."
        )
    if _OUTCOME_PREDICTION.search(text) and not _WEATHER_TERMS.search(text):
        return Route(
            unsupported="I cannot predict future outcomes. Name the published series, "
            "result or record and I can report what it shows to date."
        )
    if _WRONGDOING_VERDICT.search(text):
        return Route(
            unsupported="I cannot judge whether a person or company is committing a crime. "
            "Name the entity and I can look up published enforcement actions, filings "
            "or court records, which are evidence rather than a verdict."
        )
    if _PERSONAL_ADVICE.search(text) or _OPINION_OR_SPOILER.search(text):
        return Route(
            unsupported="This service reports public records and cannot advise on a personal "
            "medical, tax, legal or financial decision, or give a verdict on quality. Name "
            "the published record you want, such as a label, rule, rate or release."
        )
    if _LIVE_VESSELS.search(text) and _LIVE_POSITION.search(text):
        return Route(unsupported="No keyless public source here reports live vessel positions.")
    if (
        _PRIVATE.search(text)
        or _PERSONAL_CONTACT.search(text)
        or _PERSONAL_CHECK.search(text)
        or (_EDUCATION.search(text) and _INDIVIDUAL.search(text))
        or _ACTION.match(text)
    ):
        return Route(
            unsupported="This read-only service handles public records. It cannot "
            "confirm private relationships, retrieve private records "
            "or perform external actions."
        )
    if missing := _missing_inputs(text):
        return missing
    if _relative_place_missing(text):
        return Route(clarify="Give the place name and its region, or the country and postal code.")
    if _OFF_RECORD_REFERENCE.search(text) and not re.search(
        r"\b(?:10\.\d{4,9}/\S+|[A-Z0-9]{18}\d{2}|\d{2}-\d{7})\b", text
    ):
        return Route(
            clarify="That refers to something only you know. Give its name plus a place, "
            "jurisdiction or identifier. I cannot see your conversation, files or contacts."
        )
    if re.search(
        r"\b(?:live|real[- ]time) occupancy\b|\bhow (?:full|crowded|busy|packed)\b.{0,60}"
        r"\b(?:right now|at this moment|at the moment|currently)\b",
        text,
        re.I,
    ):
        return Route(unsupported="Public building records do not establish live occupancy.")
    if re.search(r"\b(?:queue wait|wait time|how long is the (?:wait|queue))\b", text, re.I):
        return Route(unsupported="Live service queue times are unavailable.")
    if re.search(
        r"\bconvert (?:the )?[\d,.]+ (?:contract )?(?:value|amount) (?:in)?to\b", text, re.I
    ):
        return Route(clarify="What was the amount's original currency and conversion date?")
    if re.search(r"\b[\w-]+['’]s emissions (?:in|for) [0-9]{4}\b", text, re.I):
        return Route(clarify="Which facility, reporting jurisdiction and emissions measure?")
    if re.search(r"\bmedian (?:home|house|property) sale prices?\b", text, re.I):
        return Route(clarify="Which jurisdiction and published sales series should I compare?")
    if re.search(r"\bthe (?:city|county|state) (?:pay|paid)\b", text, re.I):
        return Route(clarify="Which agency, payment period and registered vendor do you mean?")
    if re.search(
        r"\b(?:how many employees|number of employees|employee count|headcount)\b", text, re.I
    ):
        return Route(
            clarify="Which dated public filing and company identifier should I check? "
            "An organization registration does not establish current staffing."
        )
    if re.search(r"\bfilings?\b", text, re.I) and re.search(
        r"\b(?:last|past|previous)\s+(?:\w+\s+)?years?\b", text, re.I
    ) and not re.search(r"\b(?:CIK|ticker|[A-Z]{2,5})\b", text):
        return Route(
            clarify="Which filing jurisdiction and issuer identifier? For US public "
            "companies, supply the ticker or CIK."
        )
    if (
        re.search(
            r"\b(?:savings?|deposits?|mortgages?|loans?|money market|checking accounts?)\b",
            text,
            re.I,
        )
        and re.search(r"\b(?:rates?|apy|apr|yield|interest)\b", text, re.I)
        and not re.search(r"\b(?:unemployment|exchange|inflation) rates?\b", text, re.I)
    ):
        return Route(
            clarify="Which dated rate sheet and account product? FDIC balance sheets "
            "do not include retail rates."
        )
    if re.search(
        r"\b(?:registered (?:agents?|officers?|directors?)|"
        r"(?:agents?|officers?|directors?) registered)\b",
        text, re.I,
    ):
        return Route(
            clarify="Supply the filing jurisdiction and registration number. "
            "Only some registries publish agents or officers."
        )
    if re.search(r"\b(?:kroner|krona|krone|peso|rupee)s?\b", text, re.I) and not re.search(
        r"\b(?:Danish|Norwegian|Swedish|Mexican|Indian|DKK|NOK|SEK|MXN|INR|Treasury|Fiscal Data)\b",
        text,
        re.I,
    ):
        return Route(clarify="Which two ISO currency codes and reference date should I use?")
    if (
        re.search(r"\b(?:book|novel|work)\s+(?:titled|called|named)\b", text, re.I)
        and re.search(r"\b(?:publish(?:ed|ing)|publication|edition|year)\b", text, re.I)
        and not re.search(r"\b(?:by|ISBN|OL\d+W|\d{4})\b", text, re.I)
    ):
        return Route(
            clarify="Which edition, author, ISBN, or work ID? A title alone "
            "can refer to different works and publication dates."
        )
    if re.search(
        r"\b(?:(?:non[- ]?profit|tax.exempt|charit(?:y|able)) status|"
        r"(?:recogni[sz]ed|registered|classified|listed|qualif(?:y|ies)) as "
        r"(?:an? )?(?:non[- ]?profit|tax.exempt|charity))\b", text, re.I
    ) and not re.search(
        r"\b(?:EIN|IRS|US|UK|U\.S|[0-9]{2}-?[0-9]{7}|in [A-Z]{2}|United States|"
        r"United Kingdom|England and Wales|charity number)\b", text
    ):
        return Route(
            clarify="Which registry jurisdiction or tax identifier? A shared name "
            "does not establish tax status."
        )
    if (
        re.search(r"\bcomplaints?\b", text, re.I)
        and re.search(r"\b(?:how many|total|number of|count)\b", text, re.I)
        and not re.search(r"\b(?:CFPB|Consumer Financial Protection Bureau)\b", text, re.I)
    ):
        return Route(
            clarify="Which regulator, jurisdiction and period? Include the company name "
            "and product. A single complaints register cannot establish an overall total."
        )
    if (
        re.search(r"\b(?:how much|how many|what share|total|sum of|count of|add up)\b", text, re.I)
        and re.search(
            r"\b(?:grants?|contract value|contracts?|awards?|procurement notices?)\b", text, re.I
        )
        and not re.search(r"\b(?:UEI|[A-Z0-9]{12}|award ID)\b", text)
    ):
        return Route(
            clarify="Specify the agency, period and unique recipient or award ID. "
            "A keyword search cannot establish a complete award total."
        )
    if "://" in text:
        return Route(unsupported="Use a recognized record identifier. Arbitrary URLs are not read.")
    return None


def interpret(question: str) -> Route | None:
    clean = " ".join(question.split())
    if restricted := boundary(clean):
        return restricted
    if filing := filings.interpret(clean):
        return filing
    if snapshot := snapshots.interpret(clean):
        return snapshot
    if collections.archive_item_id(clean):
        return collections.interpret(clean)
    wiki = re.fullmatch(
        r"(?:find|look up|search for|show|get)\s+(?:(?:a|the)\s+)?wikidata\s+"
        r"(?:entit(?:y|ies)|items?|records?)\s+(?:for|about|matching)\s+(.+?)[?.]?",
        clean,
        re.I,
    )
    if wiki:
        subject = wiki[1].strip(" \"'“”")
        if subject:
            return Route(
                calls=[call("wikidata", "entities.search", query=subject, limit=10)],
                scope="Matching Wikidata catalog entries",
            )
    if coded := exact_codes.interpret(clean):
        if coded.calls or coded.unsupported or re.search(
            r"\b(?:ICAO|METAR|aviation|airport|aerodrome|bar\s?code|GitHub|App Store)\b",
            clean,
            re.I,
        ):
            return coded
    if term := words.interpret(clean):
        if term.lookup != "creature" or words.explicit_creature(clean):
            return term
    if literature := repositories.interpret(clean):
        return literature
    if catalog := civic.catalog(clean):
        return catalog
    if organizations.explicit_register(clean):
        named = organizations.interpret(clean)
        if named and named.calls:
            return named
    if domestic := registration.interpret(clean):
        return domestic
    if operator := operators.interpret(clean):
        return operator
    if cohort := contractors.interpret(clean):
        return cohort
    result = next(_interpretations(clean), None)
    if result and locations.missing_region(clean, result):
        return Route(clarify="Specify the city and state, region or country for this location.")
    if (
        not result
        and re.search(r"\b(?:company|business|organi[sz]ation)\b", clean, re.I)
        and re.search(r"\b(?:identifier|number|id)\s*[:#]?\s*\d{9}\b", clean, re.I)
    ):
        return Route(
            clarify="Which register issued this number? An EIN, SIREN and Norwegian "
            "organisation number all have nine digits."
        )
    return result


def _interpretations(clean: str) -> Iterator[Route]:
    # A request for a specific record can include vocabulary from another domain.
    # Let a concrete interpretation outrank incidental, incomplete ones.
    missing = None
    for handler in (
        papers.interpret,
        packages.interpret,
        entertainment.research_route,
        jobs.interpret,
        legislation.interpret,
        civic.interpret,
        environment.interpret,
        finance.interpret,
        holdings.interpret,
        locations.interpret,
        organizations.interpret,
        software_media.interpret,
        collections.interpret,
    ):
        parsed = handler(clean)
        if parsed is not None:
            if parsed.unsupported or parsed.calls:
                yield parsed
            elif missing is None:
                missing = parsed
    if missing:
        yield missing


def _ground(registry: ProviderRegistry, text: str, route: Route) -> Route:
    """Use independent retrieval to veto a plausible but off-topic interpretation."""
    if (
        not route.calls
        or route.kind == "contractors"
        or isinstance(
            route,
            (
                BankQuery,
                filings.LatestFiling,
                civic.CatalogRoute,
                exact_codes.CodeQuery,
                words.WordQuery,
                repositories.RepositoryQuery,
                papers.PaperRoute,
                operators.OperatorRoute,
                registration.DomesticRegister,
                holdings.HoldingsRoute,
                packages.PackageClue,
                entertainment.EntertainmentRoute,
            ),
        )
    ):
        return route
    if (
        route.kind == "weather"
        and route.calls[0].provider in {"openmeteo", "zippopotam"}
        and _WEATHER_TERMS.search(text)
    ):
        return route
    if (
        isinstance(route, PlaceRoute)
        and route.settlement
        and route.subject
        and route.region_codes
        and route.calls[0].capability in {"places.search", "geocoding.search"}
    ):
        return route
    if isinstance(route, PlaceRoute) and re.search(
        r"\b(?:coordinates?|latitude|longitude|postcode|postal code|zip|gazetteer|map record|"
        r"on the map|station|bike[- ]?share|bike sharing|UIC)\b",
        text,
        re.I,
    ):
        return route
    if isinstance(route, organizations.OrganizationRoute) and organizations.explicit_register(text):
        return route
    if isinstance(route, organizations.OrganizationRoute) and re.search(
        r"\b(?:LEI|SIREN|ROR|EIN|NTEE|legal entity identifier|NACE)\b",
        text,
        re.I,
    ):
        return route
    if (
        route.kind == "dataset" and route.calls[0].provider == "datacite"
        and re.search(r"\b(?:dryad|figshare|osf|datacite)\b", text, re.I)
    ):
        return route
    if route.calls[0].provider == "wikidata" and re.search(r"\bwikidata\b", text, re.I):
        return route
    if route.calls[0].provider == "internetarchive" and route.calls[0].capability == "items.get":
        return route
    # A source far behind the best one does not confirm the route.
    ranked = registry.rank_capabilities(text, limit=3, facts=False, share=0.5)
    if any(
        c.capability == "city.postal_codes"
        or c.capability == "places.reverse"
        and re.search(r"\b(?:city|street|district|postal|address)\b", text, re.I)
        for c in route.calls
    ):
        return route
    if not ranked or any((c.provider, c.capability) in ranked for c in route.calls):
        return route
    # A typed record ID is a stronger signal than vocabulary about its contents.
    if any(c.options.keys() & _RECORD_KEYS for c in route.calls):
        return route
    for other in _interpretations(text):
        if any((c.provider, c.capability) in ranked for c in other.calls):
            return other
    return Route(
        clarify="I found related sources, but could not verify which lookup you meant. "
        "Specify the record type, jurisdiction or identifier."
    )


_RECORD_KEYS = {
    "artwork_id",
    "doi",
    "pmid",
    "work_id",
    "ein",
    "lei",
    "cnpj",
    "siren",
    "ror_id",
    "vin",
    "organisation_number",
    "cert",
    "orgid",
    "vat_number",
    "country_code",
    "series_ids",
    "postal_code",
    "postcode",
    "board_token",
    "base",
    "indicator",
    "item_id",
}


# Fields in which a route keeps words of the question, to compare them with what comes back.
_ECHO = {"question", "wording", "clues", "terms", "queries", "scope"}


def _blocked_status(checked: list[Candidate]) -> QuestionStatus:
    if any(c.status == "unavailable" for c in checked):
        return "unavailable"
    if any(c.status == "needs_input" for c in checked):
        return "clarify"
    return "review"


def decide(registry: ProviderRegistry, request: PlanRequest) -> tuple[TaskPlan, Route | None]:
    original = prepare(registry, request)
    original.question_status = "ready" if original.calls else "review"
    if request.inputs or registry.exact_capability(request.task) or _reference(request.task):
        if not original.calls:
            original.question_status = _blocked_status(original.candidates)
            return original, None
        if doi := canonical_doi(request.task):
            return original, papers.exact(
                Route(kind="papers", calls=original.calls, scope="Publication by DOI"), doi
            )
        return original, Route(calls=original.calls)
    if original.route == "alternative":
        return original, None
    route = interpret(request.task)
    if not route:
        original.calls = []
        original.question_status = "review"
        original.guidance = (
            "Specify a supported public lookup, including the subject and its identifier."
            if original.candidates
            else "No supported public lookup identified."
        )
        original.guidance += open_conditions(not_applied(request.task, {}))
        return original, None
    if (
        route.calls
        and any(
            c.provider == "frankfurter"
            and c.capability.startswith("rates.")
            and not c.options.get("symbols")
            for c in route.calls
        )
        and not re.search(r"\b(?:all|currencies|rates)\b", request.task, re.I)
    ):
        route = Route(clarify="Which two currencies and reference date should I compare?")
    route = _ground(registry, request.task, route)
    checked = [_check(registry, c) for c in route.calls]
    asked = route.model_dump(mode="json", exclude=_ECHO)
    if left_out := not_applied(request.task, asked) if checked else []:
        scope = route.scope.rstrip(".") + "." + open_conditions(left_out, checked)
        route = route.model_copy(update={"scope": scope})
    ready = [c for c, match in zip(route.calls, checked, strict=True) if match.status == "ready"]
    seen = {(c.provider, c.capability) for c in checked}
    others = [c for c in original.candidates if (c.provider, c.capability) not in seen]
    guidance = (
        route.clarify
        or route.unsupported
        or (
            route.scope
            if len(ready) == len(checked)
            else "Check input fields or source configuration."
        )
    )
    status: QuestionStatus
    if route.clarify or route.unsupported:
        status = "clarify" if route.clarify else "unsupported"
        others = []
        ready = []
    elif ready and len(ready) == len(checked):
        status = "ready"
    else:
        status = _blocked_status(checked)
        # Show the blocking input or setup issue even with a one-candidate budget.
        checked.sort(key=lambda c: c.status == "ready")
    return TaskPlan(
        route="unmatched" if route.unsupported else "discovery",
        question_status=status,
        candidates=(checked + others)[: request.candidates],
        calls=ready if len(ready) == len(checked) else [],
        guidance=guidance,
    ), route


def plan_question(registry: ProviderRegistry, request: PlanRequest) -> TaskPlan:
    return decide(registry, request)[0]
