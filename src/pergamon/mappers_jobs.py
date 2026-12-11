from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from html import unescape

from pydantic import JsonValue

from pergamon.errors import PrimitiveMappingError
from pergamon.primitive_utils import (
    PrimitiveMapperRegistry,
    as_dict,
    as_list,
    parse_datetime,
    primitive_id,
    string_value,
    strip_html,
)
from pergamon.primitives import Compensation, JobPosting, Primitive


def _require_dict(value: JsonValue | None, context: str) -> dict[str, JsonValue]:
    result = as_dict(value)
    if result is None:
        raise PrimitiveMappingError(f"Expected object for {context}")
    return result


def _require_list(value: JsonValue | None, context: str) -> list[JsonValue]:
    result = as_list(value)
    if result is None:
        raise PrimitiveMappingError(f"Expected array for {context}")
    return result


def _epoch_ms(value: JsonValue | None) -> datetime | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.fromtimestamp(float(value) / 1000, tz=UTC)
    return parse_datetime(value)


def _compensation(record: Mapping[str, JsonValue]) -> Compensation | None:
    raw = as_dict(record.get("compensation")) or as_dict(record.get("salaryRange")) or {}
    minimum = raw.get("min") or raw.get("minimum") or raw.get("minValue")
    maximum = raw.get("max") or raw.get("maximum") or raw.get("maxValue")
    currency = string_value(raw.get("currency") or raw.get("currencyCode"))
    interval = string_value(raw.get("interval") or raw.get("period"))
    if minimum is None and maximum is None:
        return None

    def to_float(value: JsonValue | None) -> float | None:
        if isinstance(value, bool) or value is None:
            return None
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, str):
            try:
                return float(value.replace(",", "").replace("$", ""))
            except ValueError:
                return None
        return None

    return Compensation(
        minimum=to_float(minimum),
        maximum=to_float(maximum),
        currency=currency,
        interval=interval,
    )


def _greenhouse_job(provider: str, record: dict[str, JsonValue]) -> JobPosting:
    job_id = string_value(record.get("id"))
    title = string_value(record.get("title")) or "Untitled job"
    location = as_dict(record.get("location")) or {}
    location_name = string_value(location.get("name"))
    url = string_value(record.get("absolute_url"))
    return JobPosting(
        id=primitive_id(provider, job_id or url or title),
        provider=provider,
        title=title,
        organization=string_value(record.get("company_name")),
        url=url,
        locations=[location_name] if location_name else [],
        posted_at=parse_datetime(record.get("first_published")),
        updated_at=parse_datetime(record.get("updated_at")),
        description=strip_html(unescape(string_value(record.get("content")) or "")),
        attributes=dict(record),
    )


def greenhouse_jobs(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "Greenhouse data")
    if capability == "jobs.get":
        return [_greenhouse_job(provider, _require_dict(payload.get("job"), "Greenhouse job"))]
    jobs = _require_list(payload.get("jobs"), "Greenhouse jobs")
    return [_greenhouse_job(provider, _require_dict(item, "Greenhouse job")) for item in jobs]


def _lever_posting(provider: str, record: dict[str, JsonValue]) -> JobPosting:
    posting_id = string_value(record.get("id"))
    title = string_value(record.get("text")) or "Untitled posting"
    categories = as_dict(record.get("categories")) or {}
    location = string_value(categories.get("location"))
    team = string_value(categories.get("team"))
    commitment = string_value(categories.get("commitment"))
    url = string_value(record.get("hostedUrl"))
    return JobPosting(
        id=primitive_id(provider, posting_id or url or title),
        provider=provider,
        title=title,
        url=url,
        locations=[location] if location else [],
        employment_type=commitment,
        labels=[value for value in (team, commitment) if value],
        posted_at=_epoch_ms(record.get("createdAt")),
        description=strip_html(record.get("descriptionPlain") or record.get("description")),
        attributes=dict(record),
    )


def lever_postings(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "Lever data")
    if capability == "postings.get":
        return [_lever_posting(provider, _require_dict(payload.get("posting"), "Lever posting"))]
    postings = _require_list(payload.get("postings"), "Lever postings")
    return [_lever_posting(provider, _require_dict(item, "Lever posting")) for item in postings]


def _ashby_job(provider: str, record: dict[str, JsonValue]) -> JobPosting:
    job_id = string_value(record.get("id"))
    title = string_value(record.get("title")) or "Untitled job"
    location = string_value(record.get("location"))
    return JobPosting(
        id=primitive_id(provider, job_id or title),
        provider=provider,
        title=title,
        url=string_value(record.get("jobUrl")),
        locations=[location] if location else [],
        employment_type=string_value(record.get("employmentType")),
        workplace_type=string_value(record.get("workplaceType")),
        posted_at=parse_datetime(record.get("publishedAt")),
        description=strip_html(record.get("descriptionPlain") or record.get("descriptionHtml")),
        compensation=_compensation(record),
        attributes=dict(record),
    )


def ashby_jobs(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "Ashby data")
    jobs = _require_list(payload.get("jobs"), "Ashby jobs")
    return [_ashby_job(provider, _require_dict(item, "Ashby job")) for item in jobs]


def _smartrecruiters_job(provider: str, record: dict[str, JsonValue]) -> JobPosting:
    posting_id = string_value(record.get("id"))
    title = string_value(record.get("name")) or "Untitled posting"
    location = as_dict(record.get("location")) or {}
    location_parts = [
        string_value(location.get("city")),
        string_value(location.get("region")),
        string_value(location.get("country")),
    ]
    location_text = ", ".join(part for part in location_parts if part)
    job_ad = as_dict(record.get("jobAd")) or {}
    sections = as_dict(job_ad.get("sections")) or {}
    description_section = as_dict(sections.get("jobDescription")) or {}
    employment = as_dict(record.get("typeOfEmployment")) or {}
    return JobPosting(
        id=primitive_id(provider, posting_id or title),
        provider=provider,
        title=title,
        url=string_value(record.get("postingUrl")) or string_value(record.get("applyUrl")),
        locations=[location_text] if location_text else [],
        employment_type=string_value(employment.get("label")),
        posted_at=parse_datetime(record.get("releasedDate")),
        description=strip_html(description_section.get("text")),
        attributes=dict(record),
    )


def smartrecruiters_jobs(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "SmartRecruiters data")
    if capability == "postings.get":
        return [
            _smartrecruiters_job(
                provider, _require_dict(payload.get("posting"), "SmartRecruiters posting")
            )
        ]
    postings = _require_list(payload.get("postings"), "SmartRecruiters postings")
    return [
        _smartrecruiters_job(provider, _require_dict(item, "SmartRecruiters posting"))
        for item in postings
    ]


def _workable_job(provider: str, record: dict[str, JsonValue]) -> JobPosting:
    shortcode = string_value(record.get("shortcode"))
    title = string_value(record.get("title")) or "Untitled job"
    location = as_dict(record.get("location")) or {}
    location_parts = [
        string_value(location.get("city")),
        string_value(location.get("region")),
        string_value(location.get("country")),
    ]
    location_text = ", ".join(part for part in location_parts if part)
    return JobPosting(
        id=primitive_id(provider, shortcode or title),
        provider=provider,
        title=title,
        url=string_value(record.get("url")),
        locations=[location_text] if location_text else [],
        employment_type=string_value(record.get("employment_type")),
        workplace_type="remote" if record.get("telecommuting") is True else None,
        posted_at=parse_datetime(record.get("published_on")),
        description=strip_html(record.get("description")),
        attributes=dict(record),
    )


def workable_jobs(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "Workable data")
    if capability == "jobs.get":
        return [_workable_job(provider, _require_dict(payload.get("job"), "Workable job"))]
    jobs = _require_list(payload.get("jobs"), "Workable jobs")
    return [_workable_job(provider, _require_dict(item, "Workable job")) for item in jobs]


def _workday_job(provider: str, record: dict[str, JsonValue]) -> JobPosting:
    title = string_value(record.get("title")) or "Untitled job"
    path = string_value(record.get("externalPath"))
    info = as_dict(record.get("jobPostingInfo")) or {}
    if info:
        title = string_value(info.get("title")) or title
        description = strip_html(info.get("jobDescription"))
        location = string_value(info.get("location"))
        posted = parse_datetime(info.get("startDate"))
        job_id = string_value(info.get("jobReqId")) or path
        url = string_value(info.get("externalUrl"))
    else:
        description = None
        location = string_value(record.get("locationsText"))
        posted = parse_datetime(record.get("postedOn"))
        job_id = path
        url = None
    return JobPosting(
        id=primitive_id(provider, job_id or title),
        provider=provider,
        title=title,
        url=url,
        locations=[location] if location else [],
        posted_at=posted,
        description=description,
        attributes=dict(record),
    )


def workday_jobs(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "Workday data")
    if capability == "jobs.get":
        return [_workday_job(provider, _require_dict(payload.get("job"), "Workday job"))]
    jobs = _require_list(payload.get("jobs"), "Workday jobs")
    return [_workday_job(provider, _require_dict(item, "Workday job")) for item in jobs]


def _register_base(registry: PrimitiveMapperRegistry) -> None:
    registry.register("greenhouse", "jobs.list", greenhouse_jobs)
    registry.register("greenhouse", "jobs.get", greenhouse_jobs)
    registry.register("lever", "postings.list", lever_postings)
    registry.register("lever", "postings.get", lever_postings)
    registry.register("ashby", "board.get", ashby_jobs)
    registry.register("smartrecruiters", "postings.list", smartrecruiters_jobs)
    registry.register("smartrecruiters", "postings.get", smartrecruiters_jobs)
    registry.register("workable", "jobs.list", workable_jobs)
    registry.register("workable", "jobs.get", workable_jobs)
    registry.register("workday", "jobs.search", workday_jobs)
    registry.register("workday", "jobs.get", workday_jobs)


def _breezy_job(provider: str, record: dict[str, JsonValue]) -> JobPosting:
    job_id = string_value(record.get("id"))
    title = string_value(record.get("name")) or "Untitled job"
    location = as_dict(record.get("location")) or {}
    location_name = string_value(location.get("name"))
    job_type = as_dict(record.get("type")) or {}
    company = as_dict(record.get("company")) or {}
    return JobPosting(
        id=primitive_id(provider, job_id or title),
        provider=provider,
        title=title,
        organization=string_value(company.get("name")),
        url=string_value(record.get("url")),
        locations=[location_name] if location_name else [],
        employment_type=string_value(job_type.get("name")),
        workplace_type="remote" if location.get("is_remote") is True else None,
        posted_at=parse_datetime(record.get("published_date")),
        attributes=dict(record),
    )


def breezy_jobs(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "Breezy data")
    jobs = _require_list(payload.get("jobs"), "Breezy jobs")
    return [_breezy_job(provider, _require_dict(item, "Breezy job")) for item in jobs]


def _pinpoint_job(provider: str, record: dict[str, JsonValue]) -> JobPosting:
    job_id = string_value(record.get("id"))
    title = string_value(record.get("title")) or "Untitled job"
    location = as_dict(record.get("location")) or {}
    compensation = None
    minimum = record.get("compensation_minimum")
    maximum = record.get("compensation_maximum")
    currency = string_value(record.get("compensation_currency"))
    frequency = string_value(record.get("compensation_frequency"))
    if isinstance(minimum, (int, float)) or isinstance(maximum, (int, float)):
        compensation = Compensation(
            minimum=float(minimum) if isinstance(minimum, (int, float)) else None,
            maximum=float(maximum) if isinstance(maximum, (int, float)) else None,
            currency=currency,
            interval=frequency,
        )
    return JobPosting(
        id=primitive_id(provider, job_id or title),
        provider=provider,
        title=title,
        url=string_value(record.get("url")),
        locations=[string_value(location.get("name"))] if location.get("name") else [],
        employment_type=string_value(record.get("employment_type_text")),
        workplace_type=string_value(record.get("workplace_type_text")),
        compensation=compensation,
        description=strip_html(record.get("description")),
        attributes=dict(record),
    )


def pinpoint_jobs(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "Pinpoint data")
    if capability == "jobs.get":
        return [_pinpoint_job(provider, _require_dict(payload.get("job"), "Pinpoint job"))]
    jobs = _require_list(payload.get("jobs"), "Pinpoint jobs")
    return [_pinpoint_job(provider, _require_dict(item, "Pinpoint job")) for item in jobs]


def _bamboohr_job(provider: str, record: dict[str, JsonValue]) -> JobPosting:
    job_id = string_value(record.get("id"))
    title = string_value(record.get("jobOpeningName")) or "Untitled job"
    location = as_dict(record.get("location")) or {}
    location_name = ", ".join(
        part
        for part in (
            string_value(location.get("city")),
            string_value(location.get("state")),
            string_value(location.get("addressCountry")),
        )
        if part
    )
    return JobPosting(
        id=primitive_id(provider, job_id or title),
        provider=provider,
        title=title,
        url=string_value(record.get("jobOpeningShareUrl")),
        locations=[location_name] if location_name else [],
        employment_type=string_value(record.get("employmentStatusLabel")),
        posted_at=parse_datetime(record.get("datePosted")),
        description=strip_html(record.get("description")),
        attributes=dict(record),
    )


def bamboohr_jobs(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "BambooHR data")
    if capability == "jobs.get":
        return [_bamboohr_job(provider, _require_dict(payload.get("job"), "BambooHR job"))]
    jobs = _require_list(payload.get("jobs"), "BambooHR jobs")
    return [_bamboohr_job(provider, _require_dict(item, "BambooHR job")) for item in jobs]


# Register the additional job-board mappers.
def register(registry: PrimitiveMapperRegistry) -> None:
    _register_base(registry)
    registry.register("breezy", "jobs.list", breezy_jobs)
    registry.register("pinpoint", "jobs.list", pinpoint_jobs)
    registry.register("pinpoint", "jobs.get", pinpoint_jobs)
    registry.register("bamboohr", "jobs.list", bamboohr_jobs)
    registry.register("bamboohr", "jobs.get", bamboohr_jobs)
