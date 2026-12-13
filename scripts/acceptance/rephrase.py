"""Rebuild an alternate wording panel without copying or changing the answer key."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Literal

from checks import load_suite
from pydantic import BaseModel, Field, JsonValue, TypeAdapter


class Panel(BaseModel, extra="forbid"):
    questions_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    controls_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    prompts: dict[str, str] = Field(min_length=140, max_length=140)


def rebuild(
    name: Literal["cases", "field", "confirmation", "transfer", "validation", "publication"],
    output: Path,
) -> None:
    root = Path(__file__).parent
    original = root / {
        "confirmation": "cases",
        "transfer": "field",
        "validation": "field",
        "publication": "field",
    }.get(name, name)
    panel = Panel.model_validate_json((root / "rephrased" / f"{name}.json").read_bytes())
    questions, controls, _ = load_suite(original)
    if set(panel.prompts) != {entry.id for entry in [*questions, *controls]}:
        raise ValueError("Question identifiers differ from the original panel")
    result: dict[str, bytes] = {}
    for filename, expected in (
        ("questions.json", panel.questions_sha256),
        ("controls.json", panel.controls_sha256),
    ):
        records = TypeAdapter(list[dict[str, JsonValue]]).validate_json(
            (original / filename).read_bytes()
        )
        for row in records:
            row["question"] = panel.prompts[str(row["id"])]
        body = (json.dumps(records, ensure_ascii=False, indent=2) + "\n").encode()
        if hashlib.sha256(body).hexdigest() != expected:
            raise ValueError(f"The frozen {filename} was not reproduced")
        result[filename] = body
    output.mkdir(parents=True, exist_ok=False)
    for filename, body in result.items():
        (output / filename).write_bytes(body)
    # load_suite also validates the original identity labels. These are not new pairs.
    (output / "identities.json").write_bytes((original / "identities.json").read_bytes())
    load_suite(output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "panel", choices=("cases", "field", "confirmation", "transfer", "validation", "publication")
    )
    parser.add_argument("--output", type=Path, required=True, help="A new directory")
    args = parser.parse_args()
    rebuild(args.panel, args.output)
