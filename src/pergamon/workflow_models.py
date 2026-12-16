"""Public contracts for a named workflow, its evidence and its next run."""

from __future__ import annotations

from datetime import date
from typing import Annotated, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    RootModel,
    ValidationError,
    field_validator,
    model_validator,
)

from pergamon.errors import InvalidOptions
from pergamon.providers.france_market import ACTIVITY_PATTERN, DEPARTMENT_PATTERN
from pergamon.providers.gleif_parents import LEI_PATTERN
from pergamon.providers.licenses_sources import SiteKey
from pergamon.questions import CitedTable, Snapshot
from pergamon.research import Limit, Query, RecordCall, canonical_doi
from pergamon.sec_financials import Taxonomy
from pergamon.tables import digest


class _Inputs(BaseModel, extra="forbid", str_strip_whitespace=True):
    pass


class CompanyInputs(_Inputs):
    lei: str | None = Field(default=None, pattern=LEI_PATTERN)
    legal_name: Query | None = None
    jurisdiction: str | None = Field(default=None, pattern=r"^[A-Z]{2}(-[A-Z0-9]{1,3})?$")

    cik: str | None = Field(default=None, pattern=r"^[0-9]{1,10}$")
    source: Literal["edgar-snapshot", "sec"] | None = Field(
        default=None, description="Required only with a CIK. A snapshot reads the local import."
    )

    @model_validator(mode="after")
    def one_subject(self) -> Self:
        if self.cik or self.source:
            if not (self.cik and self.source) or self.lei or self.legal_name or self.jurisdiction:
                raise ValueError("Use a CIK and filing source together, without a name or LEI.")
            return self
        if bool(self.lei) == bool(self.legal_name) or (self.lei and self.jurisdiction):
            raise ValueError("Use an LEI alone, or a legal name and optional jurisdiction.")
        return self


class MarketInputs(_Inputs):
    activity: str = Field(pattern=ACTIVITY_PATTERN, description="French NAF activity code")
    department: str = Field(pattern=DEPARTMENT_PATTERN, description="Local INSEE department")
    page: int = Field(default=1, ge=1, le=10_000)


class HiringInputs(_Inputs):
    provider: Literal["greenhouse", "lever", "ashby", "workable"]
    board: str = Field(min_length=1, max_length=120, pattern=r"^[A-Za-z0-9_-]+$")
    title: Query | None = None
    description: Query | None = Field(
        default=None, description="Phrase to find in the full job description before limiting rows"
    )


class SpendingInputs(_Inputs):
    keyword: Query | None = None
    recipient: str | None = Field(default=None, min_length=1, max_length=100)
    start_date: date
    end_date: date
    page: int = Field(default=1, ge=1, le=1_000)

    @model_validator(mode="after")
    def boundaries(self) -> Self:
        if not (self.keyword or self.recipient):
            raise ValueError("Specify a contract keyword or recipient name.")
        if self.start_date > self.end_date:
            raise ValueError("start_date must not follow end_date.")
        return self


class FinancialInputs(_Inputs):
    source: Literal["sec", "edgar-snapshot"]
    cik: str = Field(pattern=r"^[0-9]{1,10}$")
    taxonomy: Taxonomy = "us-gaap"
    concept: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,199}$")
    unit: str = Field(pattern=r"^[A-Za-z0-9_./-]{1,40}$")
    form: str = Field(min_length=1, max_length=40)


class PaperInputs(_Inputs):
    doi: Query

    @field_validator("doi")
    @classmethod
    def check_doi(cls, value: str) -> str:
        key = canonical_doi(value)
        if not key:
            raise ValueError("Supply a DOI or doi.org link.")
        return key


class LicenseInputs(_Inputs):
    site: SiteKey
    query: str = Field(min_length=1, max_length=120)
    industry: str | None = Field(default=None, min_length=1, max_length=80)
    offset: int = Field(default=0, ge=0, le=10_000)


class MonitorInputs(_Inputs):
    calls: list[RecordCall] = Field(min_length=1, max_length=20)


class GrowthSignalsInputs(_Inputs):
    license_type: str = Field(default="AIRREF", pattern=r"^[A-Z0-9_-]{1,40}$")
    name: str = Field(min_length=2, max_length=60)


class CounterpartyRiskInputs(_Inputs):
    carrier_usdot: str = Field(pattern=r"^\d{1,8}$")
    name: str = Field(min_length=2, max_length=200)


class PropertyRiskInputs(_Inputs):
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    year: int = Field(default=2025, ge=1950, le=2026)
    state: str = Field(min_length=2, max_length=50)
    event_type: str | None = Field(default=None, min_length=2, max_length=80)


class ErateInputs(_Inputs):
    """One page of certified Form 470 requests for a state, with prior funded FRNs."""

    state: str = Field(pattern=r"^[A-Z]{2}$", description="Two-letter US state or territory")
    funding_year: int = Field(ge=2016, le=9999, description="E-rate funding year")
    start_date: date
    end_date: date = Field(lt=date.max)
    page: int = Field(default=1, ge=1, le=10_000)

    @model_validator(mode="after")
    def boundaries(self) -> Self:
        if self.start_date > self.end_date:
            raise ValueError("start_date must not follow end_date.")
        return self


class ProspectInputs(_Inputs):
    query: str = Field(
        min_length=2,
        max_length=120,
        description="Company or category. Events search name, license or activity.",
    )
    location: str = Field(
        min_length=2,
        max_length=80,
        description="US city and state or ZIP. License events cover Chicago, IL.",
    )
    mode: Literal["company", "market", "new_licenses", "moves"] = "company"
    website: str | None = Field(
        default=None,
        min_length=1,
        max_length=500,
        description="Known company website to match locally. Never fetched.",
    )
    phone: str | None = Field(
        default=None,
        min_length=1,
        max_length=60,
        description="Known business phone to match locally.",
    )
    start_date: date | None = Field(
        default=None, description="First issue date for license events."
    )
    end_date: date | None = Field(
        default=None, lt=date.max, description="Last issue date for license events."
    )

    page: int = Field(default=1, ge=1, le=10_000, description="License event page, starting at 1.")

    @model_validator(mode="after")
    def scope(self) -> Self:
        if self.page != 1 and self.mode not in ("new_licenses", "moves"):
            raise ValueError("Only license events have numbered pages.")
        if self.mode != "company" and (self.website or self.phone):
            raise ValueError("Only company lookups accept website or phone hints.")
        if self.mode in ("new_licenses", "moves"):
            if self.location.casefold() != "chicago, il":
                raise ValueError("License events require Chicago, IL.")
            if not self.start_date or not self.end_date:
                raise ValueError("Supply start_date and end_date for the license issue window.")
            if self.start_date > self.end_date:
                raise ValueError("start_date must not follow end_date.")
        elif self.start_date or self.end_date:
            raise ValueError("Only license events accept a date window.")
        return self


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid")
    limit: Limit = Field(default=5, description="Records per starting source, before linked detail")
    preview: bool = False
    fresh: bool = False
    previous: Snapshot | None = None

    def query_hash(self) -> str:
        payload = self.model_dump(mode="json", exclude={"preview", "fresh", "previous"})
        # Preserve saved recipes made before description filters were available.
        inputs = payload["inputs"]
        if isinstance(self, Hiring) and self.inputs.description is None:
            inputs.pop("description")
        elif isinstance(self, Monitor):
            for call in inputs["calls"]:
                if call.get("match_description") is None:
                    call.pop("match_description", None)
        return digest(payload)

    @model_validator(mode="after")
    def same_recipe(self) -> Self:
        if self.previous and self.previous.query_hash != self.query_hash():
            raise ValueError("A refresh requires the original workflow, inputs and limit.")
        return self


class Company(_Request):
    workflow: Literal["company"]
    inputs: CompanyInputs


class Market(_Request):
    workflow: Literal["market"]
    inputs: MarketInputs


class Hiring(_Request):
    workflow: Literal["hiring"]
    inputs: HiringInputs


class Spending(_Request):
    workflow: Literal["spending"]
    inputs: SpendingInputs


class Financials(_Request):
    workflow: Literal["financials"]
    inputs: FinancialInputs


class Paper(_Request):
    workflow: Literal["paper"]
    inputs: PaperInputs


class Licenses(_Request):
    workflow: Literal["licenses"]
    inputs: LicenseInputs


class Monitor(_Request):
    workflow: Literal["monitor"]
    inputs: MonitorInputs


class GrowthSignals(_Request):
    workflow: Literal["growth-signals"]
    inputs: GrowthSignalsInputs


class CounterpartyRisk(_Request):
    workflow: Literal["counterparty-risk"]
    inputs: CounterpartyRiskInputs


class PropertyRisk(_Request):
    workflow: Literal["property-risk"]
    inputs: PropertyRiskInputs


class Erate(_Request):
    workflow: Literal["erate"]
    inputs: ErateInputs


class Prospect(_Request):
    workflow: Literal["prospect"]
    inputs: ProspectInputs


WorkflowRequest = Annotated[
    Company
    | Market
    | Hiring
    | Spending
    | Financials
    | Paper
    | Licenses
    | Monitor
    | GrowthSignals
    | CounterpartyRisk
    | PropertyRisk
    | Erate
    | Prospect,
    Field(discriminator="workflow"),
]


class _WorkflowEnvelope(RootModel[WorkflowRequest]):
    pass


def parse_workflow_request(value: object) -> WorkflowRequest:
    """Validate the discriminated request before a local or remote call."""
    return _WorkflowEnvelope.model_validate(value).root


class WorkflowInfo(BaseModel, extra="forbid"):
    id: str
    title: str
    scope: str
    limitations: list[str]
    input_schema: dict[str, JsonValue]
    example: WorkflowRequest


class WorkflowReport(CitedTable):
    recipe: WorkflowRequest
    conditional: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_workflow(self) -> Self:
        if self.status in ("unsupported", "clarify"):
            raise ValueError("Named workflows require validated inputs.")
        if self.snapshot and self.snapshot.query_hash != self.recipe.query_hash():
            raise ValueError("The snapshot belongs to a different workflow.")
        if self.snapshot and self.snapshot.entries.keys() != {row.key for row in self.rows}:
            raise ValueError("The snapshot does not identify the returned rows.")
        return self

    def revalidated(self) -> Self:
        """Check held, mutable evidence again before using it as a baseline or CSV."""
        try:
            return type(self).model_validate(self.model_dump())
        except ValidationError as error:
            problem = error.errors(include_url=False, include_input=False)[0]
            raise InvalidOptions(f"Invalid saved workflow report: {problem['msg']}") from error

    def refresh(self) -> WorkflowRequest:
        saved = self.revalidated()
        if not saved.snapshot or saved.status not in ("complete", "partial", "empty"):
            raise InvalidOptions("Refresh a saved workflow result with a snapshot.")
        return saved.recipe.model_copy(
            update={"previous": saved.snapshot, "preview": False, "fresh": True}
        )
