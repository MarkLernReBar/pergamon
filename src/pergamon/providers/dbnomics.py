"""Exact monthly historical observations with a visible archive vintage."""

from __future__ import annotations

import calendar
from datetime import UTC, date, datetime
from typing import Annotated, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    Field,
    JsonValue,
    ValidationError,
    field_validator,
)

from pergamon.contracts import AdapterResult, CapabilityDescriptor, ProviderDescriptor
from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitive_utils import primitive_id
from pergamon.primitives import Observation
from pergamon.providers.base import SourceAdapter

Series = Literal["LNS14000000", "CUUR0000SA0"]
Month = Annotated[str, Field(pattern=r"^\d{4}-(?:0[1-9]|1[0-2])$")]


class MonthlySeries(BaseModel, frozen=True):
    dataset: str
    unit: str
    description: str
    seasonal: Literal["S", "U"]


SERIES = {
    "LNS14000000": MonthlySeries(
        dataset="ln", unit="percent", description="US unemployment rate", seasonal="S"
    ),
    "CUUR0000SA0": MonthlySeries(
        dataset="cu", unit="index (1982–84 = 100)", description="US all-items CPI-U", seasonal="U"
    ),
}


class HistoricalMonth(BaseModel, extra="forbid"):
    series_id: Series
    month: Month = Field(description="One completed month in YYYY-MM format")

    @field_validator("month")
    @classmethod
    def completed(cls, value: str) -> str:
        if date.fromisoformat(value + "-01") >= datetime.now(UTC).date().replace(day=1):
            raise ValueError("Only completed calendar months can be checked in the archive")
        return value


class _SeriesData(BaseModel):
    provider_code: Literal["BLS"]
    dataset_code: str
    series_code: Series
    frequency: Literal["monthly"] = Field(alias="@frequency")
    indexed_at: AwareDatetime
    dimensions: dict[str, str]
    period: list[Month] = Field(min_length=1)
    period_start_day: list[date]
    value: list[Annotated[float, Field(strict=True, allow_inf_nan=False)] | Literal["NA"] | None]


class _Results(BaseModel):
    num_found: Literal[1]
    docs: tuple[_SeriesData]


class _Envelope(BaseModel):
    series: _Results


class DBnomicsAdapter(SourceAdapter):
    provider_id = "dbnomics"

    def __init__(self, http: HttpGateway) -> None:
        self.http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"observations.get"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="DBnomics",
            description="Historical BLS monthly observations with archive dates and coverage.",
            homepage="https://db.nomics.world/",
            license="DBnomics aggregate under ODbL. BLS source terms apply.",
            attribution="Bureau of Labor Statistics via DBnomics",
            capabilities=(
                CapabilityDescriptor(
                    id="observations.get",
                    summary="Get a historical US unemployment rate or all-items CPI-U by month.",
                    input_model=HistoricalMonth,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "observations.get" or not isinstance(options, HistoricalMonth):
            raise UpstreamError("Invalid DBnomics historical series request")
        code, month = options.series_id, options.month
        spec = SERIES[code]
        result = await self.http.get(
            f"https://api.db.nomics.world/v22/series/BLS/{spec.dataset}/{code}",
            params={"observations": 1},
            allowed_hosts=("api.db.nomics.world",),
        )
        ensure_success(result, provider=self.provider_id)
        try:
            (series,) = _Envelope.model_validate(result.json()).series.docs
        except ValidationError as exc:
            raise UpstreamError("DBnomics did not return one valid monthly BLS series") from exc
        if (
            series.series_code != code
            or series.dataset_code != spec.dataset
            or series.dimensions.get("seasonal") != spec.seasonal
            or len(series.period) != len(series.value)
            or series.period != sorted(set(series.period))
            or [d.isoformat() for d in series.period_start_day]
            != [m + "-01" for m in series.period]
        ):
            raise UpstreamError("DBnomics series, adjustment or observation dates do not match")
        through = series.period[-1]
        point = dict(zip(series.period, series.value, strict=True)).get(month)
        if not isinstance(point, float):
            raise ResourceNotFound(f"No observation for {month}. DBnomics series ends {through}.")
        stamp = datetime.fromisoformat(month + "-01").replace(tzinfo=UTC)
        period_name = calendar.month_name[stamp.month]
        indexed = series.indexed_at.isoformat()
        warning = (
            f"DBnomics archive indexed {indexed}, series through {through}. "
            "Later BLS revisions may differ. This is a historical observation."
        )
        dimensions: dict[str, JsonValue] = {
            "period": f"M{stamp.month:02d}",
            "period_name": period_name,
            "seasonally_adjusted": spec.seasonal == "S",
            "series_through": through,
            "indexed_at": indexed,
        }
        observation = Observation(
            provider=self.provider_id,
            id=primitive_id(self.provider_id, "BLS", code, month),
            title=f"{spec.description} · {period_name} {stamp.year} (DBnomics archive)",
            metric=code,
            value=point,
            unit=spec.unit,
            dimensions=dimensions,
            identifiers={"bls_series_id": code},
            observed_at=stamp,
            url=result.source_url(),
        )
        return AdapterResult(
            data={
                "series_id": code,
                "month": month,
                "value": point,
                "unit": spec.unit,
                "dimensions": dimensions,
                "limitations": warning,
                "count": 1,
            },
            primitives=[observation],
            source_urls=[result.source_url()],
            upstream_status=result.status_code,
        )
