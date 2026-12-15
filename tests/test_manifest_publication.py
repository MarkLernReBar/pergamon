"""A reviewed manifest can publish itself: cases, explorer entry and task listing from one file."""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from dataclasses import replace
from importlib import resources
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from pydantic import ValidationError

import pergamon.manifest as manifest_module
from pergamon.config import Settings
from pergamon.http import HttpGateway
from pergamon.manifest import (
    DeclarativeAdapter,
    ManifestExample,
    ManifestPublication,
    ProviderManifest,
    load_manifests,
)

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
NEW = "gem-index"


@pytest.fixture
def scripts(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    monkeypatch.syspath_prepend(str(SCRIPTS))
    import check_source
    import export_explorer
    import live_verify
    import manifest_publication

    return SimpleNamespace(
        check_source=check_source,
        export_explorer=export_explorer,
        live_verify=live_verify,
        publication=manifest_publication,
    )


def reviewed(**changes: object) -> dict[str, object]:
    """A reviewed keyless JSON REST manifest, shaped like the bundled ones, with a publication."""
    raw = json.loads(
        (resources.files("pergamon.manifests") / "crates.json").read_text(encoding="utf-8")
    )
    raw.update(
        id=NEW,
        name="Gem Index",
        homepage="https://index.example.org",
        base_url="https://index.example.org/api/v1",
        allowed_hosts=["index.example.org"],
        publication={
            "task": "packages",
            "examples": [
                {"capability": "crates.search", "options": {"query": "serde", "limit": 2}},
                {"capability": "crates.get", "options": {"crate": "serde"}},
            ],
        },
    )
    for capability in raw["capabilities"]:  # a reviewed manifest bounds every input
        for prop in capability["input"]["properties"].values():
            if prop["type"] == "string" and "enum" not in prop:
                prop["maxLength"] = 200
            if prop["type"] == "integer":
                prop["maximum"] = prop.get("maximum", 1000)
    raw.update(changes)
    return raw


def install(
    monkeypatch: pytest.MonkeyPatch, scripts: SimpleNamespace, *extra: dict[str, object]
) -> list[ProviderManifest]:
    """Make the build see bundled manifests plus these. Nothing is written to the repository."""
    loaded = [*load_manifests(), *(ProviderManifest.model_validate(item) for item in extra)]
    for module in (
        manifest_module,
        scripts.check_source,
        scripts.export_explorer,
        scripts.live_verify,
    ):
        monkeypatch.setattr(module, "load_manifests", lambda: loaded)
    return loaded


def test_bundled_catalog_is_generated_from_the_task_source(scripts: SimpleNamespace) -> None:
    pub = scripts.publication
    source = pub.TASKS_SOURCE.read_text(encoding="utf-8")
    assert pub.render_tasks(pub.load_task_source()) == source
    built = scripts.export_explorer.publication()
    assert pub.render_tasks(built.tasks) == pub.TASKS_OUTPUT.read_text(encoding="utf-8"), (
        "docs/assets/tasks.json is stale. Run make catalog."
    )
    # Published manifests are appended; with none published the catalog equals the source.
    published = [m for m in load_manifests() if m.publication]
    if not published:
        assert source == pub.TASKS_OUTPUT.read_text(encoding="utf-8")


def test_a_reviewed_manifest_publishes_with_no_python_edit() -> None:
    manifest = ProviderManifest.model_validate(reviewed())
    assert manifest.publication is not None
    assert {e.capability for e in manifest.publication.examples} == {
        c.id for c in manifest.capabilities
    }


async def test_every_build_step_picks_the_manifest_up(
    monkeypatch: pytest.MonkeyPatch, scripts: SimpleNamespace, settings: Settings
) -> None:
    # Both builds must sample the ISS position at the same instant, even across a second boundary.
    instant = scripts.live_verify.time.time()
    monkeypatch.setattr(scripts.live_verify, "time", SimpleNamespace(time=lambda: instant))
    before_sources = {s.id: s for s in await scripts.export_explorer.directory()}
    before_tasks = scripts.export_explorer.publication().tasks
    before_cases = scripts.live_verify.cases()
    loaded = install(monkeypatch, scripts, reviewed())

    # Live verification: one case per capability, with the manifest's own options.
    cases = scripts.live_verify.cases()
    added = [c for c in cases if c.provider == NEW]
    assert [(c.capability, c.options) for c in added] == [
        ("crates.search", {"query": "serde", "limit": 2}),
        ("crates.get", {"crate": "serde"}),
    ]
    assert cases[: len(before_cases)] == before_cases

    # Explorer: category inherited from the lead of the "packages" task, example validated.
    after_sources = {s.id: s for s in await scripts.export_explorer.directory()}
    assert after_sources[NEW].category == after_sources["pypi"].category == "Technology & software"
    assert {op.id: op.example for op in after_sources[NEW].operations} == {
        "crates.search": {"query": "serde", "limit": 2},
        "crates.get": {"crate": "serde"},
    }
    assert {k: v for k, v in after_sources.items() if k != NEW} == before_sources

    # Task card: appended after the existing providers, everything else untouched.
    after_tasks = scripts.export_explorer.publication().tasks
    changed = [(b, a) for b, a in zip(before_tasks, after_tasks, strict=True) if b != a]
    assert len(changed) == 1
    old, new = changed[0]
    assert new.providers == [*old.providers, NEW] and new.providers[0] == old.providers[0]
    assert new.model_copy(update={"providers": old.providers}) == old

    # Offline source check: every check passes once the generated task file is current ...
    conv = scripts.check_source.Conventions.load()
    current = replace(conv, task_groups=[task.providers for task in after_tasks])
    report = await scripts.check_source.run(NEW, live=False, conv=current)
    assert report is not None
    assert [r for r in report.results if r.status != "ok"] == []
    # ... and says so by name when the committed file was not regenerated.
    stale = await scripts.check_source.run(NEW, live=False, conv=conv)
    assert stale is not None
    messages = [r.message for r in stale.results if r.status == "error"]
    assert len(messages) == 1 and "make catalog" in messages[0]

    # The generated entry works: the manifest's own example runs through the adapter.
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "index.example.org"
        assert request.url.path == "/api/v1/crates/serde"
        return httpx.Response(
            200, json={"crate": {"id": "serde", "name": "serde", "description": "x"}}
        )

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    try:
        adapter = DeclarativeAdapter(next(m for m in loaded if m.id == NEW), http)
        options = adapter.capability("crates.get").input_model.model_validate({"crate": "serde"})
        result = await adapter.execute("crates.get", options, request_id="test")
    finally:
        await http.close()
    assert result.primitives[0].title == "serde"


def _examples(raw: dict[str, object]) -> list[dict[str, object]]:
    publication = raw["publication"]
    assert isinstance(publication, dict)
    return publication["examples"]


def _publication(raw: dict[str, object]) -> dict[str, object]:
    publication = raw["publication"]
    assert isinstance(publication, dict)
    return publication


def _no_examples() -> dict[str, object]:
    raw = reviewed()
    _publication(raw)["examples"] = []
    return raw


def _bad_task_name() -> dict[str, object]:
    raw = reviewed()
    _publication(raw)["task"] = "Packages!"
    return raw


def _misspelled_field() -> dict[str, object]:
    raw = reviewed()
    _publication(raw)["tasks"] = ["packages"]
    return raw


def _remote_manifest() -> dict[str, object]:
    raw = reviewed()
    _publication(raw)["url"] = "https://example.org/manifest.json"
    return raw


def _unknown_capability() -> dict[str, object]:
    raw = reviewed()
    _examples(raw)[1]["capability"] = "crates.delete"
    return raw


def _missing_example() -> dict[str, object]:
    raw = reviewed()
    del _examples(raw)[1]
    return raw


def _duplicate_example() -> dict[str, object]:
    raw = reviewed()
    _examples(raw).append(copy.deepcopy(_examples(raw)[0]))
    return raw


def _wrong_type() -> dict[str, object]:
    raw = reviewed()
    _examples(raw)[1]["options"] = {"crate": 7}
    return raw


def _unknown_option() -> dict[str, object]:
    raw = reviewed()
    _examples(raw)[0]["options"] = {"query": "serde", "colour": "red"}
    return raw


def _missing_required() -> dict[str, object]:
    raw = reviewed()
    _examples(raw)[0]["options"] = {"limit": 2}
    return raw


def _keyed() -> dict[str, object]:
    raw = reviewed()
    raw["auth"] = {"env": "PERGAMON_GEM_KEY", "in": "header", "name": "X-Key"}
    return raw


@pytest.mark.parametrize(
    ("build", "message"),
    [
        (_no_examples, "examples"),
        (_bad_task_name, "task"),
        (_misspelled_field, "tasks"),
        (_remote_manifest, "url"),
        (_unknown_capability, "unknown capability"),
        (_missing_example, "no example for capabilities"),
        (_duplicate_example, "more than one example"),
        (_wrong_type, "invalid example"),
        (_unknown_option, "colour"),
        (_missing_required, "query"),
        (_keyed, "keyless"),
    ],
)
def test_an_invalid_publication_is_rejected_when_the_manifest_loads(
    build: Callable[[], dict[str, object]], message: str
) -> None:
    with pytest.raises(ValidationError) as caught:
        ProviderManifest.model_validate(build())
    assert message in str(caught.value)


def test_publication_holds_only_a_task_id_and_examples() -> None:
    assert set(ManifestPublication.model_fields) == {"task", "examples"}
    assert set(ManifestExample.model_fields) == {"capability", "options"}


def test_a_manifest_without_publication_is_still_valid() -> None:
    plain = reviewed()
    del plain["publication"]
    assert ProviderManifest.model_validate(plain).publication is None


def _unbound_task() -> dict[str, object]:
    raw = reviewed()
    _publication(raw)["task"] = "no-such-task"
    return raw


@pytest.mark.parametrize(
    ("build", "message"),
    [
        (_unbound_task, "not a card"),
        (lambda: reviewed(id="pypi"), "already has an explorer category"),
        (lambda: reviewed(id="portal-abertos-sergas-gal"), "already has an explorer category"),
    ],
)
def test_unbound_and_colliding_manifests_stop_the_catalog(
    monkeypatch: pytest.MonkeyPatch,
    scripts: SimpleNamespace,
    build: Callable[[], dict[str, object]],
    message: str,
) -> None:
    install(monkeypatch, scripts, build())
    with pytest.raises(scripts.publication.PublicationError, match=message):
        scripts.export_explorer.publication()


def test_two_manifests_cannot_publish_the_same_provider(
    monkeypatch: pytest.MonkeyPatch, scripts: SimpleNamespace
) -> None:
    install(monkeypatch, scripts, reviewed(), reviewed())
    with pytest.raises(scripts.publication.PublicationError, match="already has"):
        scripts.export_explorer.publication()


def test_a_task_whose_lead_has_no_category_cannot_receive_a_provider(
    scripts: SimpleNamespace,
) -> None:
    pub = scripts.publication
    source = [pub.TaskCard(id="packages", title="t", terms="x", providers=["ghost"])]
    with pytest.raises(pub.PublicationError, match="no explorer category"):
        pub.publish(source, [ProviderManifest.model_validate(reviewed())], {})


def test_an_example_may_not_take_over_a_declared_live_case(
    monkeypatch: pytest.MonkeyPatch, scripts: SimpleNamespace
) -> None:
    live = scripts.live_verify
    monkeypatch.setattr(live, "declared_cases", lambda: [live.Case(NEW, "crates.get", {})])
    install(monkeypatch, scripts, reviewed())
    with pytest.raises(scripts.publication.PublicationError, match="collide"):
        live.cases()
