from __future__ import annotations

from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.hospital_costs import CMSHospitalsAdapter

ENTRIES = """
<p><a href="menu.html">Home</a> A menu without a date</p>
<p><strong><a href="example_sa.html">Example General Hospital Settlement  Agreement</a> &ndash;
</strong>Resolution of a claim that a hospital in Springfield had no interpreter for a deaf
patient. It pays $40,000 in damages and $50,000 in civil penalty. (4/20/2021)</p>
<li><a href="sample_sa.pdf">Sample Dental</a> -- re: refusal to treat a patient with HIV
( March 24, 2014)</li>
<li><a href="sample_sa.pdf">Sample Dental</a> -- repeated (3/24/14)</li>
"""


def page(rows: int = 45) -> str:
    more = "".join(
        f'<li><a href="n{n}.html">Filler {n} Clinic</a> -- re: a ramp (2/{n % 27 + 1}/18)</li>'
        for n in range(rows)
    )
    return f"<html>{ENTRIES}{more}</html>"


async def ask(settings: Settings, text: str, **options: Any) -> Any:
    transport = httpx.MockTransport(lambda _: httpx.Response(200, text=text))
    http = HttpGateway(settings, transport=transport, resolve_dns=False)
    try:
        adapter = CMSHospitalsAdapter(http)
        result = await call_adapter(adapter, "access_agreements.search", options)
        titles = [item.title for item in result.primitives]
        assert titles == [row["name"] for row in result.data["agreements"]]
        return result.data
    finally:
        await http.close()


async def test_agreements_of_a_hospital(settings: Settings) -> None:
    data = await ask(settings, page(), name="example general hospital")
    (row,) = data["agreements"]
    assert (row["name"], row["date"]) == ("Example General Hospital", "2021-04-20")
    assert row["about_interpreters_or_aids_for_the_deaf"] is True
    assert row["amounts_named"] == ["$40,000", "$50,000"]
    assert row["summary"].startswith("Resolution of a claim")
    assert row["agreement_url"] == "https://archive.ada.gov/example_sa.html"
    assert (data["agreements_in_list"], data["covers"]) == (47, "2014-03-24 to 2021-04-20")
    data = await ask(settings, page(), about_interpreters=True)
    assert data["total"] == 1
    data = await ask(settings, page(), about="HIV")
    assert [one["date"] for one in data["agreements"]] == ["2014-03-24"]
    data = await ask(settings, page(), name="Unknown Hospital")
    assert data["agreements"] == [] and "nothing newer" in data["note"]


async def test_a_changed_page_raises_and_empty_words_are_refused(settings: Settings) -> None:
    with pytest.raises(UpstreamError):
        await ask(settings, "<html>Moved</html>")
    with pytest.raises(ValidationError):
        await ask(settings, page(), name="---")
