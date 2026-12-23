"""The lead example on the site must match the claims made about it."""

import json
from collections import Counter
from pathlib import Path

DATA = Path(__file__).resolve().parents[1] / "docs" / "assets" / "chicago-licenses.json"


def test_saved_licenses_support_the_published_claims() -> None:
    saved = json.loads(DATA.read_text())
    rows = saved["licenses"]
    assert saved["window"] == ["2026-12-09", "2026-12-21"]
    assert len(rows) == len({row["license"] for row in rows}) == 30
    assert all("2026-12-09" <= row["issued"] <= "2026-12-21" for row in rows)
    assert all("Dining" in row["activity"] for row in rows)
    repeated = {account for account, n in Counter(r["account"] for r in rows).items() if n > 1}
    assert repeated == {"526688"}
    pair = [row for row in rows if row["account"] == "526688"]
    assert {row["legal_name"] for row in pair} == {"KHAOSAN999 INC"}
    assert sorted(row["issued"] for row in pair) == ["2026-12-10", "2026-12-16"]
