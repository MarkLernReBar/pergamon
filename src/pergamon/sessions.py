"""Workflow checkpoints. Only the host, never a tool argument, chooses the directory."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Annotated, Literal, Self
from uuid import uuid4

from pydantic import BaseModel, Field, StringConstraints, ValidationError, model_validator

from pergamon.collection import combine, next_request
from pergamon.errors import InvalidOptions
from pergamon.private_files import write_private
from pergamon.questions import Changes
from pergamon.research import Research
from pergamon.tables import compare_entries, row_fingerprints
from pergamon.workflow_models import WorkflowReport, WorkflowRequest
from pergamon.workflows import run_workflow

Handle = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{32}$")]


class Session(BaseModel, extra="forbid"):
    version: Literal[1] = 1
    id: Handle = Field(default_factory=lambda: uuid4().hex)
    baseline: Handle | None = None
    pages: list[WorkflowReport] = Field(min_length=1)

    @model_validator(mode="after")
    def check_chain(self) -> Self:
        previous: WorkflowRequest | None = None
        for i, page in enumerate(self.pages):
            if page.snapshot is None or page.status not in ("complete", "partial", "empty"):
                raise ValueError("Only saved workflow results can be resumed.")
            if i and (not previous or previous.query_hash() != page.recipe.query_hash()):
                raise ValueError("Saved pages are out of sequence or from different queries.")
            previous = next_request([page])
        return self

    def report(self) -> WorkflowReport:
        return combine(self.pages)

    def changes_since(self, before: Session) -> Changes:
        if before.pages[0].recipe.query_hash() != self.pages[0].recipe.query_hash():
            raise InvalidOptions("Compare only the same original query and limits.")

        current = self.report()
        return compare_entries(
            row_fingerprints(before.report()),
            row_fingerprints(current),
            exhaustive=(
                current.status in ("complete", "empty")
                and current.coverage.exhaustive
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

    async def collect(
        self,
        service: Research,
        request: WorkflowRequest,
        max_pages: int,
        *,
        prior: Session | None = None,
        refresh: bool = False,
    ) -> tuple[Session | None, WorkflowReport | None]:
        """Branch on resume so parallel readers never replace another agent's evidence."""
        if max_pages < 1 or request.preview:
            raise InvalidOptions("Collection requires a live request and a positive page budget.")
        token = uuid4().hex
        pages = list(prior.pages) if prior and not refresh else []
        baseline = (prior.id if refresh else prior.baseline) if prior else None
        session = None
        for _ in range(max_pages):
            page = await run_workflow(service, request, token)
            if page.status == "failed":
                return session or (prior if not refresh else None), page
            pages.append(page)
            session = Session(id=token, baseline=baseline, pages=pages)
            await asyncio.to_thread(self._save, session)
            following = next_request(pages)
            if following is None:
                break
            request = following
        return session, None
