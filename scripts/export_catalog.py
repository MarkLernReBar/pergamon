from __future__ import annotations

import asyncio
import json
from pathlib import Path

from pergamon.app import create_app
from pergamon.config import Settings
from pergamon.coverage import task_coverage


async def main() -> None:
    app = create_app(Settings.model_construct(enable_ask=False))
    try:
        registry = app.state.registry
        coverage = task_coverage()
        for task in coverage:
            for op in task.operations:
                if not registry.exact_capability(op):
                    raise ValueError(f"{task.task} references unknown operation {op}")
        await asyncio.to_thread(
            Path("docs/assets/coverage.json").write_text,
            json.dumps([c.model_dump(mode="json") for c in coverage], ensure_ascii=False, indent=2)
            + "\n",
        )
        lines = [
            "# Pergamon provider catalog",
            "",
            "Generated from the live provider registry. Do not edit by hand.",
            "",
            "| Provider | Capabilities | License / attribution |",
            "|---|---|---|",
        ]
        for summary in registry.summaries():
            license_text = summary.license or "Verify upstream terms"
            attribution = summary.attribution or ""
            lines.append(
                f"| **{summary.name}** (`{summary.id}`) | "
                f"{', '.join(f'`{capability}`' for capability in summary.capabilities)} | "
                f"{license_text} — {attribution} |"
            )
        Path("docs/providers.md").write_text("\n".join(lines) + "\n")  # noqa: ASYNC240
        Path("docs/openapi.json").write_text(  # noqa: ASYNC240
            json.dumps(app.openapi(), indent=2, sort_keys=True) + "\n"
        )
        print(f"Wrote {len(registry.all())} providers to docs/providers.md and docs/openapi.json")
    finally:
        await app.state.http.close()
        await app.state.cache.close()

    questions = create_app(Settings.model_construct(enable_ask=True))
    try:
        await asyncio.to_thread(
            Path("docs/ask-openapi.json").write_text,
            json.dumps(questions.openapi(), indent=2, sort_keys=True) + "\n",
        )
        print("Wrote the opt-in API schema to docs/ask-openapi.json")
    finally:
        await questions.state.http.close()
        await questions.state.cache.close()


if __name__ == "__main__":
    asyncio.run(main())
