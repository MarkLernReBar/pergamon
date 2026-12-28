"""Route English questions about public job postings and municipal business licences.

Rules only build documented provider options: a verified employer board handle, one
remote-job tag with an optional geography, a register site plus a business name, and a
title filter that selects inside a source page before any paging. Execution, joining,
citation and further filtering belong to the research runner.
"""

from __future__ import annotations

import re

from pydantic import JsonValue

from pergamon.intents import Route
from pergamon.research import RecordCall


def _rx(pattern: str) -> re.Pattern[str]:
    """Compile one case-insensitive English-matching pattern."""
    return re.compile(pattern, re.I)


# ---------------------------------------------------------------------- boundaries
# Jobs and licence registers only. Statistics, climate, security, people and trade
# cohorts belong to other domains and are refused before any source is chosen.
_BLOCKED = _rx(
    r"\b(?:steve\s+jobs|jobs\b[^.?!]{0,30}\b(?:report|growth|added|created|lost|gained|numbers)\b|"
    r"payrolls?|nonfarm|"
    r"unemployment|greenhouse\s+(?:gas\w*|effect|emission\w*|warming)|cves?|vulnerab\w*|malware|"
    r"exploit\w*|cyber\w*|ransomware|phishing|penetration\s+test\w*|pentest\w*|zero[- ]day|"
    r"dark\s+web)\b"
)
_PEOPLE = _rx(
    r"\b(?:employees?|staff|workers?|hiring\s+managers?|recruiters?|talent\s+teams?|applicants?|"
    r"candidates?|who\s+(?:has\s+)?applied|hires?|interviews?|headcount|roster|directory)\b"
)
# Private people data: contact details, individual identities and hire decisions.
_PRIVATE_ASK = _rx(
    r"\b(?:e-?mail\w*|phones?|phone\s+numbers?|mobile|contact\s+(?:details?|info(?:rmation)?)|"
    r"home\s+address|personal\s+(?:data|details?|information)|social\s+security|"
    r"background\s+checks?|date\s+of\s+birth|names?\s+of|who\s+(?:is|are|was|were)|"
    r"applied|new\s+hires?|recent(?:ly)?\s+hires?|hire\s+history|recently\s+hired)\b"
    r"|\bwho\s+(?:did|does|has|have|was|were)\b[^.?!]{0,60}\bhires?\b"
)
_PAY = _rx(
    r"\b(?:salar(?:y|ies)|compensation|pay\s+(?:range|scale|band|data)|wages?|stock\s+options?|"
    r"how\s+much\s+do\w*\b[^.?!]{0,40}\b(?:earn|make)|(?:what|how\s+much)\b[^.?!]{0,40}\bpay\b)\b"
)
# Contractor trade cohorts are an industry-list task, not a named business or board.
_TRADES = _rx(
    r"\b(?:hvac|h\.v\.a\.c|heating|cooling|air[- ]condition\w*|refrigeration|furnaces?|boilers?|"
    r"plumbing|plumbers?|electricians?|roofers?|roofing|landscaping)\b"
)
_COHORT = _rx(
    r"\b(?:contractors?|contracting|service\s+(?:companies|providers)|companies|businesses|firms|"
    r"shops|vendors|installers?|how\s+many|all|every|which|any)\b"
)

# ------------------------------------------------------------------- counts, shape
_COUNT = _rx(
    r"\b(?:top|first|best|latest|show|list|give|return|find)\s+(?:me\s+)?(\d{1,3})\b"
    r"|\b(\d{1,3})\s+(?:[\w.-]+\s+){0,3}(?:jobs?|postings?|openings?|vacanc\w*|roles?|"
    r"positions?|records?|results?|licen[cs]es?)\b"
)
_COUNT_WORDS = (("half a dozen", 6), ("a couple of", 2), ("a couple", 2), ("dozen", 12))


def _limit(question: str) -> int | None:
    match = _COUNT.search(question)
    found = int(match.group(1) or match.group(2)) if match else None
    if found is None:
        folded = question.casefold()
        found = next((n for word, n in _COUNT_WORDS if word in folded), None)
    return min(found, 200) if found else None


def _route(calls: list[RecordCall], scope: str, **fields: object) -> Route:
    present = {key: value for key, value in fields.items() if value is not None}
    return Route(calls=calls, scope=scope, **present)


def _call(
    provider: str, capability: str, options: dict[str, JsonValue], title: str | None = None
) -> RecordCall:
    return RecordCall(provider=provider, capability=capability, options=options, match_title=title)


# ---------------------------------------------------------------------- job boards
# Verified first-party boards. Proof on 2026-12-12: GET
# https://boards-api.greenhouse.io/v1/boards/<token> returned that employer's own name,
# and .../jobs returned the live title count below. Handles are published board slugs.
_GREENHOUSE = dict(
    (alias, int(count))
    for alias, count in (
        item.split(":", 1)
        for item in "stripe:734;figma:147;databricks:802;reddit:183;coinbase:243;airbnb:179;"
        "robinhood:188;flexport:227;discord:28".split(";")
    )
)
# provider -> (capability, option carrying the handle, allowed handle characters)
_BOARD_API: dict[str, tuple[str, str, str]] = {
    "greenhouse": ("jobs.list", "board_token", r"[a-z0-9][a-z0-9-]*"),
    "lever": ("postings.list", "site", r"[a-z0-9][a-z0-9-]*"),
    "ashby": ("board.get", "board_name", r"[a-z0-9][a-z0-9_-]*"),
    "smartrecruiters": ("postings.list", "company", r"[a-z0-9][a-z0-9_-]*"),
    "workable": ("jobs.list", "account", r"[a-z0-9][a-z0-9-]*"),
    "breezy": ("jobs.list", "company", r"[a-z0-9][a-z0-9-]*"),
    "pinpoint": ("jobs.list", "tenant", r"[a-z0-9][a-z0-9-]*"),
    "bamboohr": ("jobs.list", "company", r"[a-z0-9][a-z0-9-]*"),
}
_BOARD_WORD = r"(?:board|jobs?|careers?|postings?|page|handle|token|api|site)"
_STOP_HANDLES = frozenset(
    "job jobs board boards career careers posting postings listing listings opening openings page "
    "pages site token handle api ats company the a an for of in on with and or".split()
)
_ALIAS = _rx(r"\b(?:" + "|".join(sorted(_GREENHOUSE, key=len, reverse=True)) + r")\b")


def _board_call(provider: str, handle: str, title: str | None) -> RecordCall:
    capability, option, _ = _BOARD_API[provider]
    return _call(provider, capability, {option: handle}, title)


def _handle(text: str) -> tuple[str, str] | None:
    """Return (provider, handle) only when the question supplies the handle itself."""
    for provider, (_, _, chars) in _BOARD_API.items():
        patterns = (
            rf"\b{provider}\s*{_BOARD_WORD}\s*(?:for|of|:)?\s*({chars})",
            rf"\b{provider}\s*:\s*({chars})",
            rf"\b({chars})\b(?:'s)?(?:\s+board)?\s+(?:on|at|via|from)\s+{provider}\b",
            rf"\b({chars})\b(?:'s)?\s+{provider}\s+{_BOARD_WORD}\b",
        )
        for pattern in patterns:
            match = re.search(pattern, text, re.I)
            if match and match.group(1).casefold() not in _STOP_HANDLES:
                return provider, match.group(1).casefold()
    return None


def _provider_mentioned(text: str) -> str | None:
    """Name a board provider the question references without a usable handle."""
    for provider in _BOARD_API:
        if re.search(
            rf"\b{provider}\b\s*{_BOARD_WORD}|\b(?:on|at|via|from|using)\s+{provider}\b", text, re.I
        ):
            return provider
    return None


# ------------------------------------------------------------------- title filters
# The role phrase becomes match_title, so one board page is narrowed before paging.
_ROLE = r"(?:jobs?|openings?|positions?|vacanc(?:y|ies)|roles?|postings?|listings?)"
_ROLE_WORD = r"[\w+#./&-]+(?: [\w+#./&-]+){0,3}"
_ROLE_PATTERNS = (
    _rx(rf"\b({_ROLE_WORD})\s+{_ROLE}\b"),
    _rx(rf"\b{_ROLE}\s+(?:for|as)\s+(?:a\s+|an\s+|the\s+)?({_ROLE_WORD})"),
    _rx(
        rf"\b(?:who(?:'s| is| are)? hiring|hiring|recruiting)\s+(?:for\s+)?(?:a\s+|an\s+)?"
        rf"({_ROLE_WORD})"
    ),
)
_STOP_TITLE = frozenset(
    "a an the our your their its this that these those of for in at near on with without and or "
    "jobs job postings posting openings opening vacancies vacancy roles role positions position "
    "available open now currently new remote remotely anywhere hybrid onsite wfh hiring looking "
    "searching find show list give get me please who what which are is was were be been".split()
)


def _title(text: str, blocked: set[str]) -> str | None:
    """Extract the role phrase used as a case-insensitive title filter."""
    text = re.sub(r"['’]s\b", " ", text)  # "Figma's roles" must not yield "s roles"
    for pattern in _ROLE_PATTERNS:
        for match in pattern.finditer(text):
            words: list[str] = []
            for word in match.group(1).casefold().split():
                word = word.strip(".,;:!?)(")
                if not word:
                    continue
                if word in blocked or word in _STOP_TITLE:
                    if words:
                        break  # a filler word after the role ends the phrase
                    continue  # a company name or article before the role is skipped
                words.append(word)
            phrase = " ".join(words)
            if len(phrase) >= 2 and re.search(r"[a-z]", phrase):
                return phrase
    return None


# ---------------------------------------------------------------- remote job feeds
# Single-token tags the remote feeds document. Multi-word intent is mapped below, never
# guessed into a token; a role that maps to no tag becomes a clarification.
_TAGS = frozenset(
    "python java javascript typescript node nodejs react nextjs vue angular svelte rust ruby "
    "rails php laravel django flask fastapi devops kubernetes docker aws gcp azure terraform "
    "ansible linux security blockchain solidity ios android swift kotlin flutter sql postgres "
    "postgresql mysql mongodb redis elasticsearch kafka spark airflow data analytics ml ai nlp "
    "llm mlops figma design ux ui marketing sales seo sem support finance accounting legal hr "
    "recruiting qa testing sre engineering product writing devrel gaming video audio hardware "
    "embedded robotics salesforce hubspot".split()
)
_PHRASE_TAGS = dict(
    item.split("=", 1)
    for item in "machine learning=ml;data science=data;data engineering=data;site reliability=sre;"
    "front end=frontend;front-end=frontend;back end=backend;back-end=backend;full stack=fullstack;"
    "customer success=support;quality assurance=qa;user experience=ux;user interface=ui;"
    "information security=security".split(";")
)
_TAG = _rx(r"\b(?:" + "|".join(sorted(_TAGS, key=len, reverse=True)) + r")\b")
_GEO = dict(
    item.split("=", 1)
    for item in "usa=usa;united states=usa;canada=canada;united kingdom=uk;uk=uk;europe=europe;"
    "emea=emea;apac=apac;asia=asia;latam=latam;africa=africa;australia=australia;"
    "germany=germany;france=france;spain=spain;portugal=portugal;netherlands=netherlands;"
    "ireland=ireland;poland=poland;italy=italy;india=india;singapore=singapore;japan=japan;"
    "brazil=brazil;mexico=mexico;israel=israel;uae=uae".split(";")
)
_GEO_PATTERN = _rx(
    r"\b(?:" + "|".join(re.escape(name) for name in sorted(_GEO, key=len, reverse=True)) + r")\b"
)
_REMOTE = _rx(
    r"\b(?:remote(?:ly)?|work\s+from\s+(?:home|anywhere)|wfh|telecommut\w*|distributed\s+teams?|"
    r"anywhere|remote[- ]first|fully\s+remote)\b"
)
# "posting a parcel" is the verb (to mail), not a job posting.
_VERB_OBJECT = r"(?!\s+(?:a|an|the|my|our|your|his|her|their|this|that|these|those|it|them)\b)"
_JOBS = _rx(
    r"\b(?:jobs?|posting" + _VERB_OBJECT + r"|postings|openings?|vacanc(?:y|ies)|hiring|"
    r"recruiting|recruitment|careers?(?:\s+page)?|employment\s+opportunit(?:y|ies)|(?:open|available)\s+"
    r"(?:roles?|positions?)|(?:roles?|positions?)\s+(?:are|is)\s+(?:open|available))\b"
)
_ROLE_NOUN = _rx(rf"\b(?:{_ROLE}|board|careers?)")


def _tag(text: str) -> tuple[str, str] | None:
    """Return (single-token tag, the words that identified it)."""
    folded = text.casefold()
    phrase = next((p for p in sorted(_PHRASE_TAGS, key=len, reverse=True) if p in folded), None)
    token = _TAG.search(text)
    if phrase and (token is None or folded.index(phrase) <= token.start()):
        return _PHRASE_TAGS[phrase], phrase
    return (token.group(0).casefold(), token.group(0)) if token else None


def _remote_route(text: str, title: str | None, limit: int | None) -> Route:
    tag = _tag(text)
    found = _GEO_PATTERN.search(text)
    geo = _GEO[found.group(0).casefold()] if found else None
    size = min(limit or 10, 50)
    if tag is None:
        if title:
            return Route(
                kind="jobs",
                clarify=f"Which tag should the remote listing be filtered by for '{title}' "
                "(a single token such as python, react or marketing)?",
            )
        return _route(
            [_call("jobicy", "jobs.search", {"count": size})],
            "Recent remote postings from Jobicy; one page does not cover every open role",
            kind="jobs",
            limit=limit,
        )
    options: dict[str, JsonValue] = {"tag": tag[0], "count": size}
    if geo:
        options["geo"] = geo
    jobicy = _call("jobicy", "jobs.search", options)
    remoteok = _call("remoteok", "jobs.search", {"tag": tag[0], "limit": min(limit or 20, 50)})
    prefer_remoteok = not geo and bool(re.search(r"\b(?:remote\s?ok|tagged)\b", text, re.I))
    if geo:
        return _route([jobicy], f"Remote jobs tagged {tag[0]} in {geo}", kind="jobs", limit=limit)
    primary, fallback = (remoteok, jobicy) if prefer_remoteok else (jobicy, remoteok)
    return _route(
        [primary],
        f"Remote postings tagged '{tag[0]}'"
        + (f" in {geo}" if geo else "")
        + "; one page of recent listings does not cover every opening",
        alternatives=[fallback],
        kind="jobs",
        subject=title or tag[0],
        limit=limit,
    )


def _jobs(text: str) -> Route | None:
    limit = _limit(text)
    alias_match = _ALIAS.search(text)
    alias = alias_match.group(0).casefold() if alias_match else None
    handle = _handle(text)
    if not (_JOBS.search(text) or ((alias or handle) and _ROLE_NOUN.search(text))):
        return None
    title = _title(text, set(alias.split()) if alias else set())
    if alias:
        handle = ("greenhouse", alias)
    if handle:
        provider, token = handle
        source = (
            f"{alias.capitalize()}'s first-party Greenhouse board; it lists live titles only"
            if alias
            else f"the {provider} board '{token}' as supplied in the question"
        )
        return _route(
            [_board_call(provider, token, title)],
            f"Open roles on {source}",
            kind="jobs",
            subject=title or token.capitalize(),
            limit=limit,
        )
    mentioned = _provider_mentioned(text)
    if mentioned:
        return Route(
            kind="jobs",
            clarify=f"Which {mentioned} board handle should I read (the company's own board slug)?",
        )
    if _REMOTE.search(text):
        return _remote_route(text, title, limit)
    return Route(
        kind="jobs",
        unsupported="No job board is registered for this search. Name the employer's board or "
        "ask for remote listings with a tag.",
    )


# --------------------------------------------------------------- business licences
_LICENCE = _rx(
    r"\blicen[cs]es?\b|\blicen[cs]ed\b|\blicensee\b|\bpermits?\b|\bbusiness\s+registrations?\b|"
    r"\bregistered\s+(?:business|to\s+do\s+business)\b"
)
_LICENCE_PHRASE = _rx(r"\blicen[cs]\w*|\bpermits?\b|\bregist(?:ration|rations|ered)\b")
# alias -> registered site key; an empty key means no register is registered there.
_LICENCE_PLACES = dict(
    item.split(":", 1)
    for item in "washington dc:;washington, d.c.:;district of columbia:;"
    "washington state:washington;new york city:new-york;los angeles:los-angeles;"
    "new york:new-york;nyc:new-york;"
    "chicago:chicago;seattle:seattle;calgary:calgary;colorado:colorado;denver:colorado;"
    "delaware:delaware;washington:washington;austin:austin".split(";")
)
_PLACE_PATTERN = _rx(
    r"(?<![\w])(?:"
    + "|".join(re.escape(name) for name in sorted(_LICENCE_PLACES, key=len, reverse=True))
    + r")(?![\w])"
)
_SITE_LABEL = dict(
    item.split(":", 1)
    for item in "chicago:Chicago business licences;new-york:New York City issued licences;"
    "los-angeles:Los Angeles active businesses;seattle:Seattle licence tax certificates;"
    "calgary:Calgary business licences;colorado:Colorado registered entities;"
    "delaware:Delaware business licences;washington:Washington UBI registrants;"
    "austin:Austin food-establishment records".split(";")
)
_NAME_BREAK = frozenset(
    "a an the and or of for in at near on with from by to my our your their its this that these "
    "those is are was were be been does do did has have had can could should would will i we you "
    "they he she it who what which when where why how there here many much more most some any "
    "every few several count number tell show find check lookup look search list give get please "
    "me business businesses company companies firm firms establishment establishments license "
    "licenses licence licences licensed licensee permit permits registration registrations "
    "registered record records holder status municipal city state county hold holds own owns run "
    "runs operate operates sell sells serve serves make makes".split()
)
_INDUSTRY = frozenset(
    "restaurant restaurants cafe cafes coffee bar bars salon salons gym gyms bakery bakeries shop "
    "shops store stores retailer retailers vendor vendors food foods liquor contractor contractors "
    "hvac plumber plumbers electrician electricians roofer roofers".split()
)
_SUFFIX = frozenset(
    "inc llc corp corporation co ltd lp llp pllc company group holdings limited "
    "incorporated".split()
)
_TOKEN = re.compile(r"[A-Za-z0-9][\w&'’.-]*")
_QUOTED = re.compile(r"(?<!\w)[\"'`“”‘’]([^\"'`“”‘’\n]{2,120})[\"'`“”‘’](?!\w)")


def _clean_name(name: str) -> str | None:
    words = [w for w in re.split(r"\s+", name.strip(" .,;:!?'’-&")) if w]
    words = [w for w in words if w.casefold() not in _NAME_BREAK]
    if not words or all(w.casefold() in _INDUSTRY for w in words):
        return None
    cleaned = " ".join(words)[:120]
    return cleaned if len(cleaned) >= 2 and re.search(r"[A-Za-z]", cleaned) else None


def _business_name(text: str, place: str | None) -> str | None:
    """Return the business the question names, or None when it names only an industry."""
    quoted = _QUOTED.search(text)
    if quoted and (name := _clean_name(quoted.group(1))):
        return name
    residual = _LICENCE_PHRASE.sub(" ", text)
    if place:
        residual = re.sub(rf"\b{re.escape(place)}\b", " ", residual, flags=re.I)
    best: tuple[tuple[int, int, int], str] | None = None
    run: list[str] = []
    start = 0
    for match in [*_TOKEN.finditer(residual), None]:
        if match is not None and match.group(0).casefold() not in _NAME_BREAK:
            if not run:
                start = match.start()
            run.append(match.group(0))
            if len(run) < 5:
                continue
        if run and (name := _clean_name(" ".join(run))):
            score = (sum(w.casefold() in _SUFFIX for w in run), len(run), -start)
            if best is None or score > best[0]:
                best = (score, name)
        run = []
    return best[1] if best else None


def _licences(text: str) -> Route | None:
    found = _PLACE_PATTERN.search(text)
    place = found.group(0).casefold() if found else None
    site = _LICENCE_PLACES[place] if place else None
    name = _business_name(text, place)
    limit = _limit(text)
    covered = ", ".join(sorted(_SITE_LABEL.values()))
    if site == "":
        return Route(
            kind="licenses",
            unsupported=f"No business-licence register is registered for {place}. "
            f"Covered registers: {covered}.",
        )
    if name and site:
        options: dict[str, JsonValue] = {
            "site": site,
            "query": name,
            "limit": min(limit or 25, 200),
        }
        return _route(
            [_call("business-licenses", "businesses.search", options)],
            f"{name} records in the {_SITE_LABEL[site]} register; one row is one entry of the "
            "register, which in Chicago is one term of a license",
            kind="licenses",
            subject=name,
            limit=limit,
        )
    if name:
        return Route(kind="licenses", clarify=f"Which register holds this business: {covered}?")
    if _COHORT.search(text):
        return None  # an industry cohort, not a named business
    return Route(
        kind="licenses",
        clarify="Which business name should I look up"
        + (f" in the {_SITE_LABEL[site]} register" if site else " (and in which register)")
        + "?",
    )


# ---------------------------------------------------------------------------- entry


def interpret(question: str) -> Route | None:
    """Route one raw English question, or return None when it is out of scope."""
    if not question or len(question) > 300:
        return None
    text = " ".join(question.split())
    if not text or "://" in text or _BLOCKED.search(text):
        return None
    if _PEOPLE.search(text) and _PRIVATE_ASK.search(text):
        return Route(
            kind="jobs",
            unsupported="Individual employees, their contact details and hire decisions are "
            "private; only open postings are public.",
        )
    if _PAY.search(text) and (_JOBS.search(text) or _ALIAS.search(text)):
        return Route(
            kind="jobs", unsupported="These sources publish posting titles and links, not pay data."
        )
    if _TRADES.search(text) and (_COHORT.search(text) or _LICENCE.search(text)):
        return None
    if _LICENCE.search(text):
        return _licences(text)
    return _jobs(text)
