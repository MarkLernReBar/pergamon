"""Replay contact, office-holder and procurement tasks from the public agent interface."""

import csv
import io
import json

import httpx
import pytest
from test_agent_sessions import local
from test_prospect import INPUTS, TASK, directory

from pergamon.cli import main
from pergamon.errors import InvalidOptions

QUESTION = "Find the published work email of Ada Lovelace at Example (example.org)"
PASSAGE = {
    "url": "https://engineering.example.org/people/ada",
    "observed_at": "2026-12-15T10:00:00Z",
    "excerpt": "Ada Lovelace — Office hours\nada@lab.example.org",
}


@pytest.mark.parametrize(
    "task",
    [
        QUESTION,
        "Find a work email for Ada Lovelace at Example",
        "What is Ada Lovelace's business email at Example?",
    ],
)
def test_domain_check_cannot_answer_a_person_question(settings, task):
    with local(settings) as client:
        check = client.agent(
            {
                "query": task,
                "inputs": {"domain": "example.org", "name": "Ada Lovelace"},
                "preview": True,
            }
        )
        assert check.status == "review" and not check.plan.calls and not check.plan.candidates
        assert check.web_reader.objective.person_name == "Ada Lovelace"
        assert check.assessment.objective.fields == ["person.work_email"]
        assert check.assessment.state == "unresolved"
        assert client.agent(check.run).status == "review"


def test_web_branch_is_private_replayable_and_offline(settings, tmp_path, monkeypatch, capsys):
    settings.session_dir = tmp_path
    with local(settings) as client:
        base = client.agent({"query": QUESTION, "preview": False})
        assert base.publisher_pages == 0 and not base.export
        request = {
            "topic": "session",
            "query": base.session,
            "inputs": {"part": "attach", "observation": PASSAGE},
            "preview": True,
        }
        preview = client.agent(request)
        assert preview.status == "preview" and len(list(tmp_path.iterdir())) == 1
        new = client.agent(preview.run)
        assert new.status == "review" and new.session != base.session
        assert new.assessment.state == "candidate"
        [m] = new.assessment.web.matches
        assert (m.employer_domain, m.page_host, m.mail_domain) == (
            "example.org",
            "engineering.example.org",
            "lab.example.org",
        )
        assert m.origin == "external"
        assert m.excerpt[m.name_start : m.name_end] == "Ada Lovelace"
        assert m.excerpt[m.email_start : m.email_end] == m.value == "ada@lab.example.org"
        assert (
            client.agent({"topic": "session", "query": base.session}).assessment.state
            == "unresolved"
        )
        with pytest.raises(InvalidOptions):
            client.agent({"topic": "session", "query": new.session, "inputs": {"part": "refresh"}})
    assert (tmp_path / f"{new.session}.json").stat().st_mode & 0o777 == 0o600
    cmd = ["agent", "--session-dir", str(tmp_path), "--session", new.session]
    assert main(cmd + ["--part", "observations"]) == 1
    saved = json.loads(capsys.readouterr().out)
    assert saved["observations"][0]["excerpt"] == PASSAGE["excerpt"]
    another = {**PASSAGE, "excerpt": "Ada Lovelace, another@example.org"}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"observation": another})))
    assert main(cmd + ["--part", "attach", "--inputs", "-", "--run"]) == 1
    assert json.loads(capsys.readouterr().out)["assessment"]["state"] == "ambiguous"


def test_office_holder_domain_and_unknown_page_have_narrow_next_steps(settings):
    with local(settings) as client:
        task = "Find Springfield Public Schools superintendent"
        district = client.agent({"query": task, "preview": False})
        assert district.status == "clarify" and "city and state" in district.guidance
        assert not district.plan.candidates and not district.run
        local_district = client.agent({"query": task, "inputs": {"location": "Springfield, IL"}})
        assert local_district.web_reader.objective.role == "superintendent"
        contact = client.agent({"query": "Find contacts at example.org"})
        assert contact.web_reader.objective.domain == "example.org" and not contact.plan.calls
        page = client.agent({"query": PASSAGE["url"], "preview": False})
        assert page.web_reader.objective.url == PASSAGE["url"]
        with pytest.raises(InvalidOptions):
            client.agent(
                {
                    "topic": "session",
                    "query": page.session,
                    "inputs": {
                        "part": "attach",
                        "observation": {**PASSAGE, "url": "https://other.example.org"},
                    },
                }
            )


def test_person_selector_preserves_company_scope_and_cites_only_target(settings, tmp_path, capsys):
    settings.session_dir = tmp_path
    with local(settings, directory) as client:
        ordinary = client.agent({"query": TASK, "preview": False})
        row = client.agent(ordinary.citation).detail.rows[0]
        name = row.fields["contact.1.name"].value
        person = row.fields["contact.1.emails"]
        request = {
            "query": "workflow prospect",
            "inputs": {**INPUTS, "person_name": name},
            "preview": True,
        }
        preview = client.agent(request)
        assert all(name not in c.model_dump_json() for c in preview.preview.calls)
        replanned = client.agent(preview.plan.handoff.mcp.arguments)
        assert replanned.assessment == preview.assessment
        target = client.agent(preview.run)
        [exported] = csv.DictReader(io.StringIO(client.agent(target.export).csv))
        assert exported["claim"] == "person.work_email"
        assert json.loads(exported["value"]) == person.value
        assert json.loads(exported["citation"])["path"] == "facts.emails"
        assert "contact.2" not in str(exported)
        assert client.agent(target.citation).evidence.fields["contact.1.name"].value == name
        narrow = client.agent(
            {
                "topic": "session",
                "query": ordinary.session,
                "inputs": {"part": "evidence", "key": row.key, "record_id": person.record_id},
            }
        )
        assert narrow.evidence.fields["contact.1.emails"].value == person.value
        assert "contact.2." not in narrow.model_dump_json()
        assert target.assessment.state in ("candidate", "ambiguous")
        assert target.assessment.claims[0].references[0].path == "facts.emails"
        assert "contact.2.name" not in target.model_dump_json()
        assert target.result.rows[0].facts["contact.1.emails"] == person.value
        refreshed = client.agent(target.refresh)
        assert refreshed.assessment == target.assessment
        missing = client.agent(
            {**request, "inputs": {**INPUTS, "person_name": "Nobody Listed"}, "preview": False}
        )
        assert missing.assessment.state == "unresolved"
        assert "contact.1.emails" not in missing.model_dump_json()
        owner = client.agent(
            {"query": "Find the CEO of Magnetic Ticket in Dallas, TX", "preview": False}
        )
        assert owner.assessment.objective.role == "CEO" and owner.assessment.state == "candidate"
        assert owner.result.rows[0].facts["contact.1.name"] == name
    assert (
        main(
            [
                "agent",
                "--session-dir",
                str(tmp_path),
                "--session",
                ordinary.session,
                "--part",
                "evidence",
                "--key",
                row.key,
                "--person-name",
                name,
                "--record-id",
                person.record_id,
                "--field",
                "contact.1.emails",
            ]
        )
        == 3
    )
    body = json.loads(capsys.readouterr().out)
    assert list(body["evidence"]["fields"]) == ["contact.1.emails"]
    assert body["evidence"]["fields"]["contact.1.emails"]["value"] == person.value
    assert body["citation"]["inputs"]["key"] == row.key


def test_record_field_objective_distinguishes_missing_fields(settings):
    with local(settings, directory) as client:
        result = client.agent(
            {
                "query": TASK,
                "inputs": {"objective": {"kind": "record", "fields": ["title", "unreported"]}},
                "preview": False,
            }
        )
        assert result.assessment.state == "partial"
        assert [c.state for c in result.assessment.claims] == ["candidate", "unresolved"]


def test_natural_buyer_question_follows_only_real_contact_ids(settings):
    seen = []
    guid = "11111111-2222-4333-8444-555555555555"

    def handler(request):
        seen.append(request)
        if request.method == "POST":
            body = json.loads(request.content)
            assert body["searchCriteria"]["keyword"] == "software"
            assert body["searchCriteria"]["statuses"] == ["Open"]
            return httpx.Response(
                200,
                json={
                    "noticeList": [
                        {
                            "item": {
                                "id": guid,
                                "noticeIdentifier": "VISIBLE",
                                "title": "Software",
                                "noticeStatus": "Open",
                            }
                        }
                    ]
                },
            )
        assert guid in str(request.url)
        return httpx.Response(
            200,
            json={
                "releases": [
                    {
                        "ocid": "ocds-b5fd17-example",
                        "id": guid + "-0001",
                        "date": "2026-01-02T10:00:00Z",
                        "buyer": {"id": "GB-1", "name": "Example Council"},
                        "parties": [
                            {
                                "id": "GB-1",
                                "name": "Example Council",
                                "roles": ["buyer"],
                                "contactPoint": {"email": "buyer@council.example"},
                            }
                        ],
                    }
                ]
            },
        )

    with local(settings, handler) as client:
        search = client.agent(
            {
                "query": "Find published buyer contacts for open UK software contracts",
                "preview": True,
            }
        )
        assert not seen and search.status == "preview"
        notices = client.agent(search.run)
        assert notices.assessment.state == "unresolved" and len(seen) == 1
        assert (
            client.agent(
                notices.result.rows[0].actions[0].model_copy(update={"preview": True})
            ).status
            == "preview"
        )
        preview = client.agent(notices.follow_up.model_copy(update={"preview": True}))
        assert len(seen) == 1 and preview.preview.calls[0].options == {"notice_id": guid}
        answer = client.agent(preview.run)
        assert len(seen) == 2 and answer.assessment.state == "supported"
        assert answer.result.rows[0].facts["contact_email"] == "buyer@council.example"
        assert "organization" in answer.assessment.claims[0].reason
