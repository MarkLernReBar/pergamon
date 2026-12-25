import json
import re
import shlex
from pathlib import Path

from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.cli import main
from pergamon.guides import get_skill, list_skills
from pergamon.mcp_server import create_server

ROOT = Path(__file__).resolve().parents[1]


def test_distributed_skills_agree_and_examples_plan(settings, capsys):
    names = {s.name for s in list_skills()}
    assert len(names) == 22
    plugin = ROOT / "plugins/pergamon"
    for base in (ROOT, plugin):
        assert {p.parent.name for p in (base / "skills").glob("*/SKILL.md")} == names
    with TestClient(create_app(settings)) as client:
        assert client.get("/v1/skills").json() == [s.model_dump() for s in list_skills()]
        assert client.get("/v1/skills/missing").status_code == 404
        for skill in list_skills():
            path = Path("skills") / skill.name / "SKILL.md"
            text = (ROOT / path).read_text()
            assert text == (plugin / path).read_text()
            assert text.startswith(
                f"---\nname: {skill.name}\ndescription: {skill.description}\n---\n"
            )
            body = get_skill(skill.name).instructions
            assert text.split("---\n", 2)[2].strip() == body
            assert client.get(f"/v1/skills/{skill.name}").json()["instructions"] == body
            if skill.name in {"pergamon", "pergamon-provider-builder"}:
                continue
            (example,) = re.findall(r"```sh\npergamon (.+)\n```", body)
            args = shlex.split(example)
            if skill.name == "pergamon-ask":
                assert args[0] == "ask" and "--preview" in args
                assert main(args) == 0
                prepared = json.loads(capsys.readouterr().out)
                assert prepared["status"] == "preview" and not prepared["sources"]
                assert prepared["calls"] and prepared["recipe"]["max_calls"] == 60
            elif args[0] in {"records", "call"}:
                item = (
                    json.loads(args[1])
                    if args[0] == "records"
                    else {
                        "provider": args[1],
                        "capability": args[2],
                        "options": json.loads(args[args.index("--options") + 1]),
                    }
                )
                plan = client.post(
                    "/v1/plan",
                    json={
                        "task": item["provider"] + ":" + item["capability"],
                        "inputs": item["options"],
                    },
                ).json()
                assert plan["calls"] == [{**item, "start": 0}]
            else:
                assert args[0] == "research"
                provider = [args[i + 1] for i, v in enumerate(args) if v == "--provider"]
                preview = client.post(
                    "/v1/research",
                    json={
                        "topic": args[1],
                        "query": args[2],
                        "providers": provider or None,
                        "preview": True,
                    },
                ).json()
                assert preview["status"] == "preview"


def test_read_skill_offline_and_check_counts(capsys):
    assert main(["skills", "pergamon-company"]) == 0
    assert capsys.readouterr().out.strip() == get_skill("pergamon-company").instructions
    assert main(["skills", "../secret"]) == 1
    assert "Unknown skill" in capsys.readouterr().err
    assert main(["providers", "--count"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "providers": 1847,
        "capabilities": 3881,
        "publisher_catalogs": 1586,
    }


async def test_mcp_compact_guides_do_not_expand_tool_list(settings):
    server = create_server(settings, compact=True)
    assert len(await server.list_tools()) == 5
    (directory,) = await server.read_resource("pergamon://skills")
    index = json.loads(directory.content)
    assert {r["name"] for r in index} == {s.name for s in list_skills()}
    for item in index:
        (content,) = await server.read_resource(item["uri"])
        assert content.content == get_skill(item["name"]).instructions


def test_cli_accepts_plan_calls_in_http_records_format(capsys):
    assert main(["plan", "LEI:INR2EJN1ERAN0W5ZP974"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert main(["records", json.dumps({"calls": plan["calls"], "preview": True})]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["status"] == "preview"
    assert preview["sources"][0]["call"]["options"] == {"lei": "INR2EJN1ERAN0W5ZP974"}

    payload = {"calls": [{"provider": "feeds", "capability": "feeds.list"}], "limit": 1}
    assert main(["records", json.dumps(payload)]) == 0
    assert json.loads(capsys.readouterr().out)["record_count"] == 1
    assert main(["records", json.dumps(payload), "--limit", "2"]) == 0
    assert json.loads(capsys.readouterr().out)["record_count"] == 2
    assert main(["records", json.dumps({**payload, "preveiw": True})]) == 2
    assert "preveiw" in capsys.readouterr().err
