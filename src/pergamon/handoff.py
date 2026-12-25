"""Offline next actions for a plan, in the caller's language.

Everything here is computed locally from an already validated plan. The CLI argv is
a list for subprocess, never a shell string, and the MCP action names an installed
tool with arguments that validate against the same models the server uses. A plan
with missing inputs carries the guide only: no executable action is offered.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Literal

from pydantic import BaseModel, ConfigDict, JsonValue

from pergamon.guides import list_skills
from pergamon.research import RecordCall
from pergamon.workflow_plans import WorkflowPlan

_SKILL_URI = "pergamon://skills/{}"

# One installed guide per named workflow. E-rate points at procurement, which
# carries the Form 470 counting and paging rules; the money-workflows guide names
# the licensing-signal, counterparty and property tasks it covers.
_WORKFLOW_SKILLS: dict[str, str] = {
    "company": "pergamon-company",
    "market": "pergamon-local-business",
    "hiring": "pergamon-hiring",
    "spending": "pergamon-public-spending",
    "financials": "pergamon-company",
    "paper": "pergamon-paper",
    "licenses": "pergamon-local-business",
    "growth-signals": "pergamon-money-workflows",
    "counterparty-risk": "pergamon-money-workflows",
    "property-risk": "pergamon-money-workflows",
    "monitor": "pergamon-ask",
    "erate": "pergamon-procurement",
    "prospect": "pergamon-account-research",
}

# Provider and identifier guides where the installed catalog matches the records
# involved. Identifiers without a matching guide carry no skill suggestion.
_PROVIDER_SKILLS: dict[str, str] = {
    "gleif": "pergamon-company",
    "sec": "pergamon-company",
    "fr-recherche-entreprises": "pergamon-company",
    "brreg-enhetsregisteret": "pergamon-company",
    "propublica-nonprofits": "pergamon-nonprofit",
    "pubmed": "pergamon-paper",
    "openalex": "pergamon-paper",
    "crossref": "pergamon-paper",
    "clinicaltrials": "pergamon-research-data",
    "ror": "pergamon-research-data",
    "openlibrary": "pergamon-collections",
    "artic": "pergamon-collections",
    "musicbrainz": "pergamon-collections",
    "greenhouse": "pergamon-hiring",
    "ashby": "pergamon-hiring",
    "workable": "pergamon-hiring",
    "lever": "pergamon-hiring",
    "usaspending": "pergamon-public-spending",
    "sam-opportunities": "pergamon-procurement",
    "fmcsa-safer": "pergamon-money-workflows",
    "consolidated-screening-list": "pergamon-money-workflows",
    "fema-nfhl": "pergamon-money-workflows",
    "noaa-storm-events": "pergamon-money-workflows",
    "texas-tdlr-licenses": "pergamon-money-workflows",
    "texas-comptroller-franchise-tax": "pergamon-money-workflows",
    "zippopotam": "pergamon-local-weather",
    "openmeteo": "pergamon-local-weather",
}

# The guide for the free-substitute flow itself.
_ALTERNATIVES_SKILL = "pergamon-alternatives"

_PREVIEW_GUIDANCE = (
    "Preview offline with this command or tool; run live only after checking "
    "the inputs and sources."
)
_GUIDE_GUIDANCE = "Read the guide, resolve the missing inputs, then plan again."
_READ_GUIDANCE = "Preview this read offline; no source is contacted until you run it live."


class HandoffAction(BaseModel):
    """One MCP tool call that previews offline. Never a live read."""

    model_config = ConfigDict(extra="forbid")

    tool: Literal["research", "read_records"]
    arguments: dict[str, JsonValue]


class Handoff(BaseModel):
    """The next action for a plan plus the guide that explains the records involved.

    ``cli_argv`` is a subprocess argument list and ``mcp`` the equivalent MCP tool
    call, both offline previews. Fields left unset disappear under
    ``model_dump(mode="json", exclude_none=True)``.
    """

    model_config = ConfigDict(extra="forbid")

    guidance: str
    skill: str | None = None
    skill_uri: str | None = None
    cli_argv: list[str] | None = None
    mcp: HandoffAction | None = None


def keep_objective(handoff: Handoff, task: str, inputs: dict[str, JsonValue]) -> None:
    """A raw workflow call only carries publisher inputs. Replay the full task instead."""
    handoff.cli_argv = ["pergamon", "agent", task, "--inputs", json.dumps(inputs)]
    handoff.mcp = HandoffAction(
        tool="research", arguments={"topic":"agent", "query":task, "inputs":inputs, "preview":True}
    )


def _skill(name: str | None) -> tuple[str, str] | None:
    """The name and URI only when that guide exists in the installed catalog."""
    if name and any(entry.name == name for entry in list_skills()):
        return name, _SKILL_URI.format(name)
    return None


def for_workflow(plan: WorkflowPlan) -> Handoff | None:
    """The preview action for a ready workflow, or its guide while inputs are missing."""
    guide = _skill(_WORKFLOW_SKILLS.get(plan.name))
    if plan.research is None:
        # Missing or unusable inputs: name the guide, offer no executable action.
        if not guide:
            return None
        return Handoff(guidance=_GUIDE_GUIDANCE, skill=guide[0], skill_uri=guide[1])
    arguments: dict[str, JsonValue] = {
        **plan.research.model_dump(mode="json", exclude_none=True),
        "view": "brief",
    }
    guidance = _PREVIEW_GUIDANCE
    if plan.name == "erate":
        guidance += (
            " Count applications separately from prior funding. Pre-discount costs are"
            " historical. Check the solicitation and amendments for a proposal deadline."
            " The allowable contract date concerns signing."
        )
    return Handoff(
        guidance=guidance,
        skill=guide[0] if guide else None,
        skill_uri=guide[1] if guide else None,
        cli_argv=[
            "pergamon",
            "workflow",
            plan.name,
            "--inputs",
            json.dumps(plan.research.inputs),
            "--preview",
        ],
        mcp=HandoffAction(tool="research", arguments=arguments),
    )


def for_calls(calls: Sequence[RecordCall], *, skill: str | None) -> Handoff | None:
    """The offline read action for validated calls, or the guide while inputs are missing."""
    guide = _skill(skill)
    if not calls:
        # Missing inputs or configuration: name the guide, offer no executable action.
        if not guide:
            return None
        return Handoff(guidance=_GUIDE_GUIDANCE, skill=guide[0], skill_uri=guide[1])
    payload = [call.model_dump(mode="json", exclude_none=True) for call in calls]
    return Handoff(
        guidance=_READ_GUIDANCE,
        skill=guide[0] if guide else None,
        skill_uri=guide[1] if guide else None,
        cli_argv=["pergamon", "records", json.dumps(payload), "--preview"],
        mcp=HandoffAction(
            tool="read_records",
            arguments={"calls": payload, "preview": True, "view": "brief"},
        ),
    )
