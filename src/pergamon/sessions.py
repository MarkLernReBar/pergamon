"""Workflow checkpoints. Only the host, never a tool argument, chooses the directory."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Annotated, Literal, Self
from uuid import uuid4

from pydantic import BaseModel, Field, StringConstraints, ValidationError, model_validator

from pergamon.collection import combine, next_request
from pergamon.errors import InvalidOptions
from pergamon.objectives import Objective
from pergamon.private_files import write_private
from pergamon.questions import Changes
from pergamon.research import Research
from pergamon.tables import compare_entries, row_fingerprints
from pergamon.web_evidence import WebObservation
from pergamon.workflow_models import WorkflowReport, WorkflowRequest
from pergamon.workflows import run_workflow

Handle = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{32}$")]


class Session(BaseModel, extra="forbid"):
    version: Literal[1, 2] = 1
    id: Handle = Field(default_factory=lambda: uuid4().hex)
    baseline: Handle | None = None
    pages: list[WorkflowReport]
    objective: Objective | None = None
    observations: list[WebObservation] | None = None

    @model_validator(mode="after")
    def check_chain(self) -> Self:
        if self.version == 1 and (
            not self.pages or self.objective or self.observations is not None
        ):
            raise ValueError("Version 1 requires a publisher report and no external evidence.")
        if self.version == 2 and self.objective is None:
            raise ValueError("Research sessions require an objective.")
        if not self.pages and self.baseline:
            raise ValueError("A web handoff has no publisher baseline.")
        previous: WorkflowRequest | None = None
        for i, page in enumerate(self.pages):
            if page.snapshot is None or page.status not in ("complete", "partial", "empty"):
                raise ValueError("Only saved workflow results can be resumed.")
            if i and (not previous or previous.query_hash() != page.recipe.query_hash()):
                raise ValueError("Saved pages are out of sequence or from different queries.")
            previous = next_request([page])
        return self

    def report(self) -> WorkflowReport:
        if not self.pages:
            raise InvalidOptions("No publisher table in this session. Use show or attach.")
        return combine(self.pages)

    def changes_since(self, before: Session) -> Changes:
        if not before.pages or not self.pages:
            raise InvalidOptions("Only publisher tables can be compared.")
        if before.pages[0].recipe.query_hash() != self.pages[0].recipe.query_hash():
            raise InvalidOptions("Compare only the same original query and limits.")

        current = self.report()
        sources = [source for page in self.pages for source in page.sources]
        return compare_entries(
            row_fingerprints(before.report()),
            row_fingerprints(current),
            exhaustive=(
                current.status in ("complete", "empty")
                and current.coverage.exhaustive
                # A row that could not be read is unknown. It is not gone.
                and not any(one.provenance and one.provenance.failed_reads for one in sources)
                and next_request(self.pages) is None
            ),
        )


class SessionStore:
    """Memory belongs to one client. Configured, persistent handles are bearer references."""

    def __init__(self, directory: Path | None = None):
        self.directory = directory
        self._memory: dict[str, str] = {}

    def _load(self, token: str) -> Session:
        if len(token) != 32 or not all(c in "0123456789abcdef" for c in token):
            raise InvalidOptions("Expected the session ID returned by an agent run.")
        try:
            if self.directory is None:
                data = self._memory[token]
            else:
                path = self.directory / f"{token}.json"
                if path.is_symlink():
                    raise InvalidOptions("A session must be a regular file.")
                data = path.read_text(encoding="utf-8")
            session = Session.model_validate_json(data)
        except (KeyError, OSError, ValidationError, UnicodeError) as exc:
            raise InvalidOptions("Unknown or invalid session in this workspace.") from exc
        if session.id != token:
            raise InvalidOptions("The saved session ID does not match.")
        return session

    async def load(self, token: str) -> Session:
        return await asyncio.to_thread(self._load, token)

    def _save(self, session: Session) -> None:
        payload = session.model_dump_json(exclude_none=True)
        if self.directory is None:
            self._memory[session.id] = payload
        else:
            write_private(self.directory / f"{session.id}.json", payload)

    async def checkpoint(
        self,
        objective: Objective,
        prior: Session | None = None,
        observation: WebObservation | None = None,
    ) -> Session:
        """Save a question or branch on a supplied passage, without changing publisher rows."""
        observations = list(prior.observations or []) if prior else []
        if observation and observation not in observations:
            observations.append(observation)
        session = Session(
            version=2,
            objective=objective,
            observations=observations,
            pages=prior.pages if prior else [],
            baseline=prior.baseline if prior else None,
        )
        await asyncio.to_thread(self._save, session)
        return session

    async def collect(
        self,
        service: Research,
        request: WorkflowRequest,
        max_pages: int,
        *,
        prior: Session | None = None,
        objective: Objective | None = None,
        refresh: bool = False,
    ) -> tuple[Session | None, WorkflowReport | None]:
        """Branch on resume so parallel readers never replace another agent's evidence."""
        if max_pages < 1 or request.preview:
            raise InvalidOptions("Collection requires a live request and a positive page budget.")
        objective = prior.objective if prior else objective
        token = uuid4().hex
        pages = list(prior.pages) if prior and not refresh else []
        baseline = (prior.id if refresh else prior.baseline) if prior else None
        session = None
        for _ in range(max_pages):
            page = await run_workflow(service, request, token)
            if page.status == "failed":
                return session or (prior if not refresh else None), page
            pages.append(page)
            session = Session(
                id=token,
                baseline=baseline,
                pages=pages,
                version=2 if objective else 1,
                objective=objective,
                observations=prior.observations if prior else None,
            )
            await asyncio.to_thread(self._save, session)
            following = next_request(pages)
            if following is None:
                break
            request = following
        return session, None
