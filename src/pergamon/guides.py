"""Offline Agent Skills shared by the installed CLI, MCP resources and HTTP API."""

from functools import lru_cache
from importlib import resources

from pydantic import BaseModel, Field, TypeAdapter

from pergamon.errors import ResourceNotFound


class SkillSummary(BaseModel, extra="forbid", frozen=True):
    name: str = Field(pattern=r"^pergamon(-[a-z0-9]+)*$", max_length=64)
    description: str = Field(min_length=1, max_length=1024)


class Skill(SkillSummary):
    instructions: str = Field(min_length=1)


@lru_cache(maxsize=1)
def _skills() -> tuple[Skill, ...]:
    path = resources.files("pergamon.data").joinpath("skills.json")
    return TypeAdapter(tuple[Skill, ...]).validate_json(path.read_bytes())


def list_skills() -> list[SkillSummary]:
    return [SkillSummary(name=s.name, description=s.description) for s in _skills()]


def get_skill(name: str) -> Skill:
    for skill in _skills():
        if name == skill.name:
            return skill
    raise ResourceNotFound("Unknown skill. Use the skill list to select a name.")
