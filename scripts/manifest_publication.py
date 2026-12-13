"""Build-time rules for publishing a reviewed manifest.

A bundled manifest may carry a ``publication`` block: an existing task id and one example per
capability. This module turns those blocks into the pieces the build used to take from Python
edits: live-verification examples, the explorer category (inherited from the task's lead
provider) and the provider list of the task card. The result is generated, never fetched or
executed, and every input is checked against the manifests and task cards in the checkout.

``scripts/tasks.source.json`` is the authored list of task cards. ``docs/assets/tasks.json`` is
generated from it plus the manifests, and with no published manifest it is identical to it.
"""

from __future__ import annotations

import json
from collections.abc import Collection, Iterable, Mapping, Sequence
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, JsonValue, TypeAdapter

from pergamon.manifest import ProviderManifest

ROOT = Path(__file__).resolve().parents[1]
TASKS_SOURCE = ROOT / "scripts/tasks.source.json"
TASKS_OUTPUT = ROOT / "docs/assets/tasks.json"


class PublicationError(ValueError):
    """Published manifests that cannot be placed in the catalog. The message lists every problem."""


class TaskCard(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[a-z0-9-]+$")
    title: str = Field(min_length=1)
    terms: str
    subjects: str | None = Field(default=None, min_length=1)
    providers: list[str] = Field(min_length=1)
    operation: str | None = None


class PublishedExample(BaseModel):
    provider: str
    capability: str
    options: dict[str, JsonValue]


class Publication(BaseModel):
    tasks: list[TaskCard]
    categories: dict[str, str]
    examples: list[PublishedExample]


_TASKS = TypeAdapter(list[TaskCard])


def load_task_source(path: Path = TASKS_SOURCE) -> list[TaskCard]:
    return _TASKS.validate_json(path.read_bytes())


def render_tasks(tasks: Sequence[TaskCard]) -> str:
    """One compact card per line, the layout of the committed catalog."""
    lines = (
        json.dumps(task.model_dump(exclude_none=True), ensure_ascii=False, separators=(",", ":"))
        for task in tasks
    )
    return "[\n" + ",\n".join(f"  {line}" for line in lines) + "\n]\n"


def published_examples(manifests: Iterable[ProviderManifest]) -> list[PublishedExample]:
    return [
        PublishedExample(
            provider=manifest.id, capability=example.capability, options=example.options
        )
        for manifest in manifests
        if manifest.publication is not None
        for example in manifest.publication.examples
    ]


def publish(
    source: Sequence[TaskCard],
    manifests: Iterable[ProviderManifest],
    categories: Mapping[str, str],
) -> Publication:
    """Place each published manifest in its task card, or raise listing why it cannot be.

    ``categories`` maps the providers the explorer already knows to a category. A published
    provider takes the category of its task's first provider and must not already be listed.
    """
    cards = [task.model_copy(deep=True) for task in source]
    by_id = {card.id: card for card in cards}
    taken = {key for card in source for key in card.providers} | set(categories)
    inherited: dict[str, str] = {}
    problems: list[str] = []
    published: list[ProviderManifest] = []
    for manifest in manifests:
        publication = manifest.publication
        if publication is None:
            continue
        published.append(manifest)
        card = by_id.get(publication.task)
        if card is None:
            problems.append(
                f"{manifest.id}: task {publication.task!r} is not a card in "
                "scripts/tasks.source.json"
            )
            continue
        if manifest.id in taken:
            problems.append(
                f"{manifest.id}: already has an explorer category or task card; "
                "publication is for a new provider"
            )
            continue
        lead = categories.get(card.providers[0])
        if lead is None:
            problems.append(
                f"{manifest.id}: task {card.id!r} starts with {card.providers[0]!r}, "
                "which has no explorer category"
            )
            continue
        taken.add(manifest.id)
        card.providers.append(manifest.id)
        inherited[manifest.id] = lead
    if problems:
        raise PublicationError("\n".join(problems))
    return Publication(
        tasks=cards, categories=inherited, examples=published_examples(published)
    )


def reject_claimed(
    examples: Iterable[PublishedExample], claimed: Collection[tuple[str, str]]
) -> None:
    """A published operation must not already have a live case or an explorer example."""
    clashes = sorted(
        f"{example.provider}/{example.capability}"
        for example in examples
        if (example.provider, example.capability) in claimed
    )
    if clashes:
        raise PublicationError(
            f"published examples collide with existing cases or examples: {clashes}"
        )
