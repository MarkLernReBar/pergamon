"""Export the project's one-line Agent Skills frontmatter and bodies for distribution."""

from pathlib import Path

from pydantic import TypeAdapter

from pergamon.guides import Skill
from pergamon.sales_facts import fact_map

ROOT = Path(__file__).resolve().parents[1]
FACT_GUIDE = ROOT / "skills/pergamon-sales-research/SKILL.md"


def with_facts(text: str) -> str:
    """Fill the guide's tables from the same map that ranks search results."""
    facts = fact_map()
    rows = ["| Fact | Best source, then alternates | What to know |", "| --- | --- | --- |"]
    for fact in facts.facts:
        routes = "<br>".join(f"`{route}`" for route in fact.routes)
        needs = f" Set `{fact.needs}`." if fact.needs else ""
        rows.append(f"| {fact.label} | {routes} | {fact.limits}{needs} |")
    gaps = [
        f"- {gap.label}: {gap.source}." + (f" {gap.help}" if gap.help else "")
        for gap in facts.not_covered
    ]
    for name, lines in (("facts", rows), ("not-covered", gaps)):
        start, end = f"<!-- {name} -->", f"<!-- /{name} -->"
        before, rest = text.split(start, 1)
        text = before + start + "\n" + "\n".join(lines) + "\n" + end + rest.split(end, 1)[1]
    return text


def collect() -> list[Skill]:
    skills = []
    for path in sorted((ROOT / "skills").glob("*/SKILL.md")):
        source = path.read_text(encoding="utf-8")
        start, fields, body = source.split("---\n", 2)
        if start or len(fields.splitlines()) != 2:
            raise ValueError(f"Expected name and description in {path}")
        values = dict(row.split(": ", 1) for row in fields.splitlines())
        skill = Skill.model_validate({**values, "instructions": body.strip()})
        if skill.name != path.parent.name:
            raise ValueError(f"Skill name and folder differ in {path}")
        skills.append(skill)
    if not skills:
        raise ValueError("No skills found")
    return skills


if __name__ == "__main__":
    FACT_GUIDE.write_text(with_facts(FACT_GUIDE.read_text(encoding="utf-8")), encoding="utf-8")
    skills = collect()
    for skill in skills:
        relative = Path("skills") / skill.name / "SKILL.md"
        target = ROOT / "plugins/pergamon" / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((ROOT / relative).read_bytes())
    data = TypeAdapter(list[Skill]).dump_json(skills, indent=2)
    (ROOT / "src/pergamon/data/skills.json").write_bytes(data + b"\n")
    print(f"Exported {len(skills)} skills")
