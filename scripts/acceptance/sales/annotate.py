"""Show a report on the workflow run page, where one notice holds about 4,000 characters."""

import sys
from pathlib import Path

chunks = [""]
for line in Path(sys.argv[1]).read_text(encoding="utf-8").splitlines():
    if len(chunks[-1]) + len(line) > 3_500:
        chunks.append("")
    chunks[-1] += line + "\n"
for i, chunk in enumerate(chunks[:10], 1):
    text = chunk.replace("%", "%25").replace("\n", "%0A")
    print(f"::notice title=Sales checks {i}::{text}")
