"""Prepare a portable research action locally, without inventing missing inputs."""

from __future__ import annotations

import re
from datetime import date
from typing import Literal

from pydantic import BaseModel, JsonValue, ValidationError

from pergamon.banks import STATE_CODES, US_STATES
from pergamon.conditions import IN_PLACE, MONTHS, not_applied, split_name, split_place
from pergamon.errors import PergamonError
from pergamon.registry import ProviderRegistry
from pergamon.research import RecordCall
from pergamon.workflow_models import parse_workflow_request
from pergamon.workflows import list_workflows, plan_workflow


class ResearchAction(BaseModel, extra="forbid"):
    """Arguments that can be passed directly to the MCP research tool."""

    topic: Literal["workflow"] = "workflow"
    query: str
    inputs: dict[str, JsonValue]
    preview: Literal[True] = True


class WorkflowPlan(BaseModel, extra="forbid"):
    name: str
    scope: str
    status: Literal["ready", "clarify", "unavailable"]
    research: ResearchAction | None = None
    required: list[str] = []
    # What blocks the plan, and the conditions that a ready one leaves out.
    problems: list[str] = []
    input_schema: dict[str, JsonValue] | None = None


_BOARD_FIELD = {
    "greenhouse": "board_token",
    "ashby": "board_name",
    "workable": "account",
    "lever": "site",
}

# An E-rate request is often phrased without the program name: a school or library
# "asked for" or "requested" internet service. The trigger still needs a US state,
# so a general question about internet access is never turned into this workflow.
_ERNL_WORD = re.compile(r"\b(?:internet|bids?|requests?|470|schools?|libraries)\b", re.I)
_ERNL = re.compile(
    r"\b(?:who|which)\b[^.?!]{0,60}?\b(?:asked|requested|applied)\b[^.?!]{0,60}?\binternet\b"
    r"|\bschools?\b[^.?!]{0,40}?\b(?:requested|asked for|applied for)\b[^.?!]{0,60}?\binternet\b",
    re.I,
)
_ERATE = re.compile(r"\be-?rate\b", re.I)
_FUNDING_YEAR = re.compile(r"\bFY\s*(\d{4})\b|\bfunding year\s+(\d{4})\b", re.I)
_ISO_DAY = re.compile(r"\b((?:19|20)\d{2})-(\d{2})-(\d{2})\b")
# Only one month carries the year, so a range that crosses months stays unresolved.
_MONTH_RANGE = re.compile(
    r"\b(?:between|from)\s+(?P<first>[A-Za-z]+)\.?\s+(?P<from_day>\d{1,2})(?:st|nd|rd|th)?"
    r"\s*(?:and|to|through|until|-|–)\s*(?:(?P<second>[A-Za-z]+)\.?\s+)?"
    r"(?P<until_day>\d{1,2})(?:st|nd|rd|th)?,?\s+(?P<year>(?:19|20)\d{2})\b",
    re.I,
)
_STATE_NAME = {name.casefold(): code for name, code in US_STATES.items()}
_STATE_WORDS = frozenset(_STATE_NAME) | {code.casefold() for code in STATE_CODES}

# "moving from HubSpot to Salesforce" names an employer's tooling change; the phrase
# is the description filter once an employer board is known. Sport relocations
# ("which NHL team moved ...") belong to the entertainment interpreter, and a move
# between US states is geography, not an employer.
_MOVE = re.compile(
    r"\bmoving from\s+(?P<origin>[^,.!?;]{2,60}?)\s+to\s+(?P<destination>[^,.!?;]{2,60}?)"
    r"(?=[,.!?;]|\s|$)",
    re.I,
)
_SPORT = re.compile(
    r"\b(?:nhl|mlb|nba|nfl|hockey|baseball|basketball|soccer|football|cricket|rugby|"
    r"tennis|golf|leagues?|franchises?)\b",
    re.I,
)
_JOBS_WORD = re.compile(
    r"\b(?:jobs?|hiring|openings?|vacanc\w*|roles?|positions?|postings?|careers?)\b", re.I
)


def _iso(year: int, month: int, day: int) -> str | None:
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return None


def _state_codes(text: str) -> list[JsonValue]:
    """States named in the text. A longer name hides the states it contains."""
    found: list[JsonValue] = []
    remainder = text
    for name in sorted(_STATE_NAME, key=len, reverse=True):
        pattern = re.compile(r"(?<![A-Za-z])" + re.escape(name) + r"(?![A-Za-z])", re.I)
        if pattern.search(remainder):
            found.append(_STATE_NAME[name])
            remainder = pattern.sub(" ", remainder)
    for code in sorted(STATE_CODES):
        if re.search(r"(?<![A-Za-z])" + code + r"(?![A-Za-z])", remainder):
            found.append(code)
    return found


def _windows(text: str) -> list[tuple[str, str]]:
    """Certification date ranges stated in the text, or nothing when ambiguous."""
    windows: list[tuple[str, str]] = []
    days = [_iso(int(y), int(m), int(d)) for y, m, d in _ISO_DAY.findall(text)]
    if len(days) == 2:
        first_day, last_day = days
        if first_day and last_day and first_day <= last_day:
            windows.append((first_day, last_day))
    for span in _MONTH_RANGE.finditer(text):
        first = MONTHS.get(span["first"].casefold())
        second = MONTHS.get(span["second"].casefold()) if span["second"] else first
        if not first or second != first:
            continue
        start = _iso(int(span["year"]), first, int(span["from_day"]))
        end = _iso(int(span["year"]), first, int(span["until_day"]))
        if start and end and start <= end:
            windows.append((start, end))
    return windows


def _settle(fields: dict[str, JsonValue], key: str, values: list[JsonValue]) -> None:
    """Fill a missing input once. Supplied inputs win; ambiguity stays unresolved."""
    if key in fields or len(set(values)) != 1:
        return
    fields[key] = values[0]


def _erate_fields(task: str, inputs: dict[str, JsonValue]) -> dict[str, JsonValue]:
    fields = dict(inputs)
    _settle(fields, "state", _state_codes(task))
    years: list[JsonValue] = [
        int(first or second) for first, second in _FUNDING_YEAR.findall(task)
    ]
    _settle(fields, "funding_year", years)
    windows = _windows(task)
    if len(windows) == 1:
        start: list[JsonValue] = [windows[0][0]]
        end: list[JsonValue] = [windows[0][1]]
        _settle(fields, "start_date", start)
        _settle(fields, "end_date", end)
    return fields


def _board_reference(reference: list[RecordCall], fields: dict[str, JsonValue]) -> bool:
    """Read one employer-board link. Conflicting identifiers are dropped, not guessed."""
    if len(reference) != 1:
        return False
    reference_call = reference[0]
    key = _BOARD_FIELD.get(reference_call.provider)
    if not key or key not in reference_call.options or "job_id" in reference_call.options:
        return False
    if ("provider" in fields and fields["provider"] != reference_call.provider) or (
        "board" in fields and fields["board"] != reference_call.options[key]
    ):
        # Conflicting identifiers must be resolved before choosing an employer.
        fields.pop("board", None)
        fields.pop("provider", None)
    else:
        fields.update(provider=reference_call.provider, board=reference_call.options[key])
    return True


def _prospecting(task: str, inputs: dict[str, JsonValue]) -> dict[str, JsonValue] | None:
    """Select only explicit business searches. General place and job queries stay separate."""
    text = task.strip().rstrip("?.")
    event = re.fullmatch(
        r"(?:find|list|show)(?: me)? (new|relocated|moved) (.+?) "
        r"(?:business )?licenses? in ([^,]+, [A-Za-z]{2})(?: (?:from|between) (.+))?",
        text,
        re.I,
    )
    if event:
        fields: dict[str, JsonValue] = {
            "mode": "new_licenses" if event[1].lower() == "new" else "moves",
            "query": event[2].strip(),
            "location": event[3].strip(),
        }
        dates = _windows(text)
        if len(dates) == 1:
            fields.update(start_date=dates[0][0], end_date=dates[0][1])
            rest = _MONTH_RANGE.sub(" ", _ISO_DAY.sub(" ", f"from {event[4]}"))
            opening = r"^\W*(?:(?:from|between|and|to|through|until|both|inclusive)\b\W*)*"
            if rest := re.sub(opening, "", rest).strip(" ,.;()-"):
                fields["condition"] = rest
        return {**fields, **inputs}
    target = re.fullmatch(
        r"(enrich|prospect for|find contacts (?:at|for)|find|list|show)(?: me)? (.+?)"
        rf"(?:{IN_PLACE}(.+))?",
        text,
        re.I,
    )
    if not target:
        return None
    verb, query, location = target.groups()
    mode = "company"
    if verb.casefold() in {"find", "show", "list", "prospect for"}:
        category = re.fullmatch(r"(.+?) (?:businesses|prospects|companies|leads)", query, re.I)
        if category:
            query = category[1]
        elif verb.casefold() != "prospect for" and not re.fullmatch(
            r"(?:plumbers|electricians|roofers|hvac contractors|landscapers|dentists|"
            r"auto repair shops|coffee shops)",
            query,
            re.I,
        ):
            return None
        mode = "market"
    query, count = split_name(query)
    location, rest = split_place(location or "")
    fields = {"query": query.strip(' "“”'), "mode": mode}
    if location:
        fields["location"] = location
    if condition := " ".join(filter(None, (count, rest))):
        fields["condition"] = condition
    return {**fields, **inputs}


def workflow_intent(
    task: str, inputs: dict[str, JsonValue], reference: list[RecordCall]
) -> tuple[str, dict[str, JsonValue]] | None:
    """Require an explicit workflow name or a distinctive task with a bounded scope."""
    if named := re.fullmatch(r"workflow[: ]+([\w-]+)", task, re.I):
        return named[1].lower(), inputs
    if prospects := _prospecting(task, inputs):
        return "prospect", prospects
    identifiers = re.findall(r"\bLEI[: ]+([a-z0-9]{20})\b", task, re.I)
    if identifiers and re.search(r"\b(?:accounting parent|parent company|who owns)\b", task, re.I):
        fields = dict(inputs)
        if len(set(identifiers)) == 1 and not fields.keys() & {"lei", "legal_name", "cik"}:
            fields["lei"] = identifiers[0].upper()
        return "company", fields
    parent = re.fullmatch(
        r"(?:who|what) is ([^?/:]+?)[’']s (?:direct |ultimate )?accounting parent[?.]?",
        task, re.I,
    )
    if parent:
        fields = dict(inputs)
        if not any(key in fields for key in ("lei", "legal_name", "cik")):
            fields["legal_name"] = parent[1].strip()
        return "company", fields
    if _ERATE.search(task) and _ERNL_WORD.search(task):
        return "erate", _erate_fields(task, inputs)
    if _ERNL.search(task):
        fields = _erate_fields(task, inputs)
        if fields.get("state"):
            return "erate", fields
    prose = re.sub(r"https://\S+", " ", task)
    move = _MOVE.search(task)
    if _SPORT.search(task):
        # A sport relocation belongs to the entertainment interpreter, never to hiring.
        move = None
    elif move is not None and _STATE_WORDS & {
        move["origin"].strip().casefold(),
        move["destination"].strip().casefold(),
    }:
        move = None  # a geography relocation is not an employer's tooling change
    descriptions = re.search(r"\b(?:job|posting) descriptions?\b", task, re.I) is not None
    if not (descriptions or move is not None or (_JOBS_WORD.search(prose) and reference)):
        return None
    fields = dict(inputs)
    board_link = _board_reference(reference, fields)
    if not (descriptions or move is not None or board_link):
        return None
    if move is not None:
        fields.setdefault(
            "description", f"{move['origin'].strip()} to {move['destination'].strip()}"
        )
    phrases = re.findall(r'["“]([^"“”]+)["”]', task)
    if len(phrases) == 1:
        fields.setdefault("description", phrases[0])
    return "hiring", fields


LEFT_OUT = "the condition "


def propose(
    registry: ProviderRegistry,
    name: str,
    inputs: dict[str, JsonValue],
    *,
    need_phrase: bool,
    question: str = "",
) -> WorkflowPlan | None:
    """Check a workflow and its inputs. A condition of ``question`` that no input holds is named."""
    info = next((i for i in list_workflows() if i.id == name), None)
    if not info:
        return None
    result = WorkflowPlan(name=name, scope=info.scope, status="clarify")
    if name == "prospect" and "condition" in inputs:
        events = inputs.get("mode") in ("new_licenses", "moves")
        source = "the license register" if events else "the business directories"
        result.problems.append(f"{LEFT_OUT}'{inputs['condition']}', which {source} cannot check")
        # One named company or a dated license can still be read. A list of a whole trade without
        # the condition would only hold firms that nobody has checked.
        if inputs.get("mode") == "market":
            result.input_schema = info.input_schema
            return result
        inputs = {key: value for key, value in inputs.items() if key != "condition"}
    elif question and name != "prospect":
        result.problems.extend(
            f"{LEFT_OUT}'{one}', which this workflow does not apply"
            for one in not_applied(question, inputs, places=name in ("erate", "hiring"))
        )
    if name == "prospect" and inputs.get("mode") in ("new_licenses", "moves"):
        result.required.extend(k for k in ("start_date","end_date") if not inputs.get(k))
    if need_phrase and not inputs.get("description"):
        result.required.append("description")
    try:
        request = parse_workflow_request({"workflow": name, "inputs": inputs, "preview": True})
        calls, _ = plan_workflow(request)
        for call in calls:
            registry.validate(call)
    except ValidationError as exc:
        for error in exc.errors(include_url=False, include_input=False):
            loc = error["loc"]
            path = ".".join(map(str, loc[2:] if loc[:2] == (name, "inputs") else loc))
            if error["type"] == "missing":
                result.required.append(path)
            else:
                result.problems.append(f"{path or 'inputs'}: {error['msg']}")
    except PergamonError as exc:
        result.status = "unavailable"
        result.problems.append(exc.message)
    else:
        if not result.required:
            result.status = "ready"
            result.research = ResearchAction(
                query=name, inputs=request.inputs.model_dump(mode="json", exclude_none=True)
            )
            return result
    result.input_schema = info.input_schema
    return result
