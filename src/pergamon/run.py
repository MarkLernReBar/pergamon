"""One question, one bounded call budget and one ordered set of receipts."""

from __future__ import annotations

from typing import Generic, NamedTuple, TypeVar

from pergamon.questions import AskRequest, CitedTable, Fact, Report, Row
from pergamon.research import Record, RecordCall, RecordsRequest, Research
from pergamon.tables import record_row


class Pick(NamedTuple):
    source: int
    record: Record

    def row(self) -> Row:
        return record_row(self.source, self.record)

    def fact(self, path: str) -> Fact:
        group, _, key = path.partition(".")
        data = self.record.model_dump(mode="json")
        value = data[group][key] if key else data[group]
        if value is None:
            raise ValueError("Missing value for " + path)
        return Fact(value=value, source=self.source, record_id=self.record.id, path=path)


_Table = TypeVar("_Table", bound=CitedTable)


class TableRun(Generic[_Table]):
    def __init__(
        self, service: Research, report: _Table, request_id: str, *, max_calls: int, fresh: bool
    ) -> None:
        self.service = service
        self.max_calls = max_calls
        self.fresh = fresh
        self.report = report
        self.request_id = request_id
        self.incomplete = False

    @property
    def remaining(self) -> int:
        return self.max_calls - len(self.report.sources)

    def note(self, message: str, *, incomplete: bool = False) -> None:
        if message not in self.report.coverage.limitations:
            self.report.coverage.limitations.append(message)
        self.incomplete |= incomplete

    async def read_many(
        self, calls: list[RecordCall], size: int, *, columns: tuple[str, ...] = ()
    ) -> list[list[Pick]]:
        scheduled = calls[: self.remaining]
        if len(scheduled) < len(calls):
            self.note("Call budget reached before every step ran.", incomplete=True)
        if not scheduled:
            return []
        allowed = self.report.coverage.possible_providers
        if allowed is not None:
            outside = sorted({c.provider for c in scheduled}.difference(allowed))
            if outside:
                self.note(
                    "Skipped a step outside the previewed sources: " + ", ".join(outside),
                    incomplete=True,
                )
                return [[] for _ in scheduled]
        if self.fresh:
            scheduled = [c.model_copy(update={"cache_ttl_seconds": 0}) for c in scheduled]
        # Question answers cite the precision the publisher supplied. The lower-level
        # record API retains its normalized timestamps for existing integrations.
        if any(
            call.provider
            in {
                "artic",
                "clevelandart",
                "openlibrary",
                "loc",
                "internetarchive",
                "crossref",
                "datacite",
                "pubmed",
                "europepmc",
                "doaj",
                "hal",
            }
            for call in scheduled
        ):
            columns = (*columns, "date_display")
        request = RecordsRequest(calls=scheduled, limit=min(size, 20))
        response = await self.service.read(
            request, f"{self.request_id}:{len(self.report.sources)}", columns=columns
        )
        # In a sequential license investigation a lost count or vendor page can
        # affect the entire cohort. Retry that precise read once, within budget.
        if len(scheduled) == 1 and self.remaining > 1:
            first = response.sources[0]
            if (
                first.call.provider in {"socrata", "usaspending"}
                and first.error
                and first.error.code == "deadline_exceeded"
                and first.error.retryable
                and first.error.retry_after_seconds is None
            ):
                self.report.sources.append(first)
                response = await self.service.read(
                    request, f"{self.request_id}:{len(self.report.sources)}", columns=columns
                )
                outcome = "recovered on retry" if not response.sources[0].error else "retry failed"
                self.note(f"{first.call.provider} {first.call.capability} timed out and {outcome}.")
        result: list[list[Pick]] = []
        for source in response.sources:
            index = len(self.report.sources)
            self.report.sources.append(source)
            if source.incomplete:
                self.note("Part of the publisher lookup failed.", incomplete=True)
            if source.limitations:
                self.note(source.limitations)
            # Every record presented as a fact must have external provenance.
            if source.records and (not source.provenance or not source.provenance.source_urls):
                self.note("A directory entry without a publisher fetch is only a reference.")
                result.append([])
            else:
                result.append([Pick(index, r) for r in source.records])
        return result

    async def read(
        self, call: RecordCall, size: int = 10, *, columns: tuple[str, ...] = ()
    ) -> list[Pick]:
        """Follow adapter-generated continuation links only, stopping at the requested window."""
        found: list[Pick] = []
        seen: set[str] = set()
        while len(found) < size:
            key = call.model_dump_json()
            if key in seen:
                self.note("Publisher repeated a page cursor.", incomplete=True)
                break
            seen.add(key)
            chunk = await self.read_many([call], size - len(found), columns=columns)
            if not chunk or not chunk[0]:
                break
            found.extend(chunk[0])
            source = self.report.sources[chunk[0][0].source]
            if source.next_call is None:
                break
            call = source.next_call
        return found

    def conclude(self, rows: list[Row]) -> None:
        report = self.report
        report.rows = rows
        if rows:
            if self.incomplete or any(r.gaps or r.conflicts for r in rows):
                report.status = "partial"
            else:
                report.status = "complete"
        elif self.incomplete or any(s.status == "error" for s in report.sources):
            report.status = "failed"
        else:
            report.status = "empty"
        errors = [s for s in report.sources if s.error]
        for source in errors:
            if source.error:
                self.note(f"{source.call.provider} · {source.error.code} · {source.error.message}")
        if not rows:
            report.guidance = (
                "No supported records returned. Review source errors and any retry delays."
                if report.status == "failed"
                else "No matching records in the checked scope. This cannot establish absence."
            )
        elif report.status == "partial":
            report.guidance = "Use the cited fields only. Review missing evidence and conflicts."
        else:
            report.guidance = (
                "Cite the selected records with their source URLs and retrieval times."
            )
        if len(report.calls) != len(report.sources):
            report.guidance += (
                f" The plan has {len(report.calls)} starting calls. "
                f"The run used {len(report.sources)} of {self.max_calls} logical calls. "
                "See sources for every result."
            )
        if report.status == "partial" and report.coverage.exhaustive:
            report.guidance += (
                " The base register is complete within scope. Follow-up evidence has gaps. "
                "A missing row on a partial refresh stays unobserved."
            )


class Run(TableRun[Report]):
    def __init__(self, service: Research, request: AskRequest, report: Report, request_id: str):
        super().__init__(
            service, report, request_id, max_calls=request.max_calls,
            fresh=request.fresh or request.previous is not None,
        )
        self.request = request
