import csv
import io
import json

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from pergamon import __version__
from pergamon.app import create_app
from pergamon.cli import main
from pergamon.mcp_server import create_server
from pergamon.questions import Report
from pergamon.tables import difference

Q = "What charity has EIN 13-1684331?"


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        (["--version"], f"pergamon {__version__}"),
        (["--help"], f"Pergamon {__version__}"),
        (["ask", "--help"], "rows[].fields"),
    ],
)
def test_offline_version_and_answer_contract(arguments, expected, capsys):
    with pytest.raises(SystemExit) as exit_status:
        main(arguments)
    assert exit_status.value.code == 0
    assert expected in capsys.readouterr().out


@pytest.fixture
def published(settings):
    records = ["First published name"]

    def upstream(request: httpx.Request) -> httpx.Response:
        if records[-1] is None:
            return httpx.Response(404)
        return httpx.Response(
            200,
            json={
                "organization": {
                    "ein": 131684331,
                    "name": records[-1],
                    "city": "New York",
                    "state": "NY",
                }
            },
        )

    settings.enable_ask = True
    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(upstream), resolve_dns=False)
    ) as api:
        yield api, records


def test_replay_uses_a_new_fetch_and_compares_content(published):
    api, records = published
    original = api.post("/v1/ask", json={"question": Q}).json()
    again = {**original["recipe"], "previous": original["snapshot"]}
    stable = api.post("/v1/ask", json=again).json()
    assert stable["changes"]["unchanged"] == 1
    assert not stable["sources"][0]["provenance"]["cache_hit"]
    records.append("Renamed Foundation")
    changed = api.post("/v1/ask", json=again).json()
    assert changed["changes"]["changed"] == [original["rows"][0]["key"]]
    assert changed["rows"][0]["fields"]["title"]["value"] == "Renamed Foundation"
    assert api.post("/v1/ask", json={**again, "limit": 2}).status_code == 422
    records.append(None)
    failure = api.post("/v1/ask", json=again).json()
    assert failure["status"] == "failed" and "snapshot" not in failure
    assert not failure["changes"]["removed"]
    assert failure["changes"]["unobserved"] == [original["rows"][0]["key"]]


def test_export_rejects_changed_citation(published):
    api, _ = published
    report = api.post("/v1/ask", json={"question": Q}).json()
    report["rows"][0]["fields"]["title"]["value"] = "Different Foundation"
    with pytest.raises(ValidationError, match="disagrees"):
        Report.model_validate(report)


def test_csv_protects_spreadsheet_and_retains_qualification(published):
    api, records = published
    records.append("=1+1")
    response = api.post("/v1/ask.csv", json={"question": Q})
    assert response.headers["X-Pergamon-Status"] == "complete"
    assert response.headers["content-type"].startswith("text/csv")
    (row,) = list(csv.DictReader(io.StringIO(response.text)))
    assert row["title"] == "'=1+1"
    ref = json.loads(row["field_sources"])["title"]
    assert ref["record_id"] == row["row_key"] and ref["fetched_at"]
    assert ref["source_urls"][0].endswith("131684331.json")
    empty = api.post("/v1/ask.csv", json={"question": Q, "preview": True})
    assert empty.json()["status"] == "preview"


def test_only_exhaustive_reads_can_report_removal(published):
    api, _ = published
    snapshot = Report.model_validate(api.post("/v1/ask", json={"question": Q}).json()).snapshot
    empty = snapshot.model_copy(update={"entries": {}, "exhaustive": False})
    assert difference(snapshot, empty).unobserved == list(snapshot.entries)
    assert difference(snapshot, empty.model_copy(update={"exhaustive": True})).removed == list(
        snapshot.entries
    )


def test_cli_preview_and_budget_validation(capsys):
    assert main(["ask", Q, "--preview"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["status"] == "preview" and not plan["sources"]
    assert main(["ask", Q, "--max-calls", "0"]) == 2
    assert "max_calls" in capsys.readouterr().err


async def test_mcp_question_opt_in(settings):
    settings.enable_ask = True
    server = create_server(settings, compact=True)
    tools = {x.name: x for x in await server.list_tools()}
    assert len(tools) == 6 and tools["ask"].annotations.readOnlyHint
    result = await server.call_tool("ask", {"question": Q, "preview": True})
    assert result[1]["status"] == "preview"
    assert result[1]["calls"][0]["options"] == {"ein": "131684331"}


def test_identity_evidence_requires_distinct_cited_records(published):
    api, _ = published
    doc = api.post("/v1/ask", json={"question": Q}).json()
    doc["rows"][0]["links"] = {
        "duplicate": {"status": "match", "reason": "same source", "fields": ["title", "id"]}
    }
    with pytest.raises(ValidationError, match="two records"):
        Report.model_validate(doc)
    doc["rows"][0]["links"]["duplicate"]["fields"] = ["title", "invented"]
    with pytest.raises(ValidationError, match="missing field"):
        Report.model_validate(doc)


def test_impossible_coverage_does_not_serialize(published):
    api, _ = published
    doc = api.post("/v1/ask", json={"question": Q}).json()
    doc["coverage"]["investigations"] = {
        "hiring": {"universe": "A jobs board", "considered": 5, "checked": 1, "verified": 2}
    }
    with pytest.raises(ValidationError, match="Impossible research"):
        Report.model_validate(doc)


def test_export_captures_only_the_open_report(published):
    api, records = published
    original = api.post("/v1/ask", json={"question": Q})
    assert original.headers["cache-control"] == "no-store"
    report = original.json()
    records.append("New name after the report was saved")
    changed = api.post("/v1/ask", json={"question": Q, "fresh": True}).json()
    assert changed["rows"][0]["fields"]["title"]["value"] == records[-1]
    response = api.post("/v1/ask/export", json=report).raise_for_status()
    assert response.headers["X-Pergamon-Status"] == "complete"
    (row,) = list(csv.DictReader(io.StringIO(response.text)))
    assert row["title"] == records[0]
    assert json.loads(row["field_sources"])["title"]["record_id"] == row["row_key"]
    preview = api.post("/v1/ask", json={"question": Q, "preview": True}).json()
    assert api.post("/v1/ask/export", json=preview).status_code == 422
    report["recipe"]["question"] = "Changed question"
    assert api.post("/v1/ask/export", json=report).status_code == 422


def test_export_checks_nested_field_types_and_duplicate_citations(published):
    api, _ = published
    doc = api.post("/v1/ask", json={"question": Q}).json()
    records = doc["sources"][0]["records"]
    records[0]["facts"]["metrics"] = [{"amount": 1}]
    field = {**doc["rows"][0]["fields"]["title"], "path": "facts.metrics"}
    doc["rows"][0]["fields"]["metrics"] = field
    field["value"] = [{"amount": True}]
    assert api.post("/v1/ask/export", json=doc).status_code == 422
    field["value"] = [{"amount": 1}]
    records.insert(0, records[0].copy())
    assert api.post("/v1/ask/export", json=doc).status_code == 200
    records[0]["title"] = "Another entity"
    assert api.post("/v1/ask/export", json=doc).status_code == 422


def test_terminal_record_explains_why_a_detail_cannot_be_followed(published, tmp_path, capsys):
    api, _ = published
    data = api.post("/v1/records", json={"calls": [{
        "provider": "propublica-nonprofits",
        "capability": "organizations.get",
        "options": {"ein": "131684331"},
    }]}).json()
    path = tmp_path / "single.json"
    path.write_text(json.dumps(data))
    assert main(["records", str(path), "--follow", "detail"]) != 0
    output = capsys.readouterr()
    assert "has no detail link" in output.err
    assert data["sources"][0]["records"][0]["id"] in output.err
