from __future__ import annotations

from typing import Any

import httpx
import pytest
from test_schools import COLLEGES, Row, Site, ask, college, names

from pergamon.config import Settings
from pergamon.errors import UpstreamError
from pergamon.providers import pilot_degrees, schools
from pergamon.providers.pilot_degrees import PilotCollege, is_flying, match, read_list

Text = tuple[float, float, str]
HEADINGS: list[Text] = [
    *[(108, 529, "Institution Name"), (230, 529, "Location"), (298, 529, "Degree Program \\(s\\)")],
    *[(487, 529, "Majors\\(s\\)"), (605, 529, "Date of"), (605, 516, "Issued LOA")],
]


def _pdf(*pages: list[Text]) -> bytes:
    """A PDF with these texts at these places."""
    objects = ["<< /Type /Catalog /Pages 2 0 R >>", ""]
    objects.append("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    kids = []
    for texts in pages:
        body = "".join(f"BT /F1 9 Tf {x} {y} Td ({text}) Tj ET\n" for x, y, text in texts)
        objects.append(f"<< /Length {len(body)} >>\nstream\n{body}\nendstream")
        objects.append(
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 792 612] /Resources << /Font << /F1 3 0 R "
            f">> >> /Contents {len(objects)} 0 R >>"
        )
        kids.append(f"{len(objects)} 0 R")
    objects[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>"
    text, places = "%PDF-1.4\n", []
    for number, held in enumerate(objects, 1):
        places.append(len(text))
        text += f"{number} 0 obj\n{held}\nendobj\n"
    table = "".join(f"{at:010} 00000 n \n" for at in places)
    start, size = len(text), len(objects) + 1
    text += f"xref\n0 {size}\n0000000000 65535 f \n{table}trailer\n<< /Size {size} /Root 1 0 R >>\n"
    return (text + f"startxref\n{start}\n%%EOF").encode()


def _row(y: float, name: str, place: str, *majors: str) -> list[Text]:
    """One row, cell by cell, as the FAA file holds it. Majors stand two lines apart."""
    out: list[Text] = [(101, y, name)]
    if place:
        out.append((217, y, place))
    out += [(289, y - 24 * n, "Bachelor of Science") for n in range(len(majors))]
    for n, major in enumerate(majors):
        first, _, second = major.partition("/")
        out.append((424, y - 24 * n, first))
        if second:
            out.append((424, y - 24 * n - 12, second))
    return [*out, (604, y, "1/2/2014")]


def _list() -> bytes:
    front: list[Text] = [(90, 700, "Revised: 11/19/2026"), (90, 680, "Institutions Authorized")]
    foot: Text = (90, 27, "Revised: 11/19/2026")
    first = [*HEADINGS, *_row(503, "Springfield State University", "Springfield, Ohio", "Aviation")]
    first += _row(
        460, "Clark College", "Springfield, Ohio", "Aviation Management", "Flight/Science"
    )
    first += _row(400, "Lost University, Parks School", "Nowhere, Ohio", "Professional Pilot")
    for n in range(8):
        first += _row(370 - 20 * n, f"Filler {n} College", "Waco, Texas", "Aviation")
    # The place of the first row of the next page stands at the foot of this one.
    first += _row(180, "Lake College", "Austin, Texas Erie, Pennsylvania", "Pilot Training")
    # This page goes on without headings, and one line starts a little to the left.
    second = _row(530, "Shore University", "", "Air Traffic Control", "Commercial Aviation")
    second += _row(460, "Hill College", "Provo, Utah", "Unmanned Flight Operations Management")
    second = [(98.6 if text == "Hill College" else x, y, text) for x, y, text in second]
    return _pdf(front, [foot, *first], [foot, *second])


def test_the_table_of_the_faa_file() -> None:
    found = read_list(_list())
    assert found.revised == "2026-11-19"
    held = {one.name: one for one in found.colleges}
    assert len(held) == 14
    clark = held["Clark College"]
    assert (clark.city, clark.state) == ("Springfield", "OH")
    assert clark.subjects == ("Aviation Management", "Flight Science")
    assert clark.flying == ["Flight Science"]
    assert (held["Lake College"].city, held["Lake College"].state) == ("Austin", "TX")
    assert (held["Shore University"].city, held["Shore University"].state) == ("Erie", "PA")
    assert held["Shore University"].flying == ["Commercial Aviation"]
    assert held["Hill College"].state == "UT"


@pytest.mark.parametrize(
    "content",
    [
        b"<html>moved</html>",
        _pdf([(90, 500, "This list has moved")]),
        _pdf([*HEADINGS, *_row(503, "Springfield State University", "Springfield, Ohio", "Pilot")]),
        _pdf([(x + 40, y, text) for x, y, text in HEADINGS]),
    ],
)
def test_a_changed_faa_file_is_an_error(content: bytes) -> None:
    with pytest.raises(UpstreamError):
        read_list(content)


def test_subjects_that_name_flying() -> None:
    assert is_flying("Aeronautics-Pilot Training")
    assert is_flying("Aviation Technology, Professional Piloting Emphasis")
    assert not is_flying("Unmanned Aircraft Systems")
    assert not is_flying("Aviation Management")


def test_names_of_the_list_and_of_the_directory() -> None:
    def listed(name: str, city: str = "Lima") -> PilotCollege:
        return PilotCollege(name, city, "OH", ())

    directory: list[Row] = [
        {"unitid": n, "inst_name": name, "city": city, "state_abbr": "OH"}
        for n, (name, city) in enumerate(
            (
                ("Clark University", "Lima"),
                ("Lake State University-Main Campus", "Lake"),
                ("Lake State University-Lima", "Lima"),
                ("Twin College", "Lima"),
                ("Twin College", "Toledo"),
                ("Hill County Community College District", "Hill"),
            )
        )
    ]
    colleges = [
        listed("Lake State University"),
        listed("Twin College", "Toledo"),
        listed("Hill Community College"),
        listed("Clark University School of Aeronautics"),
        # Another university, whose name holds the same two words.
        listed("Clark Lutheran University"),
        listed("Unknown College"),
    ]
    found, missing = match(colleges, directory)
    assert {unit: one.name for unit, one in found.items()} == {
        "1": "Lake State University",
        "4": "Twin College",
        "5": "Hill Community College",
        "0": "Clark University School of Aeronautics",
    }
    assert [one.name for one in missing] == ["Clark Lutheran University", "Unknown College"]


class WithList(Site):
    def __init__(self) -> None:
        super().__init__()
        self.pdf = httpx.Response(200, content=_list())
        self.tables[schools.COLLEGES.format(year=2025)] += [
            college(100005, "Clark College", 2, institution_level=2),
            college(100006, "Drone University", 2),
        ]
        self.tables[schools.PROGRAMS.format(year=2023)] += [
            {
                "unitid": unit,
                "fips": 39,
                "cipcode_6digit": 490101,
                "award_level": 5,
                "race": 99,
                "sex": 99,
                "awards_6digit": awards,
            }
            for unit, awards in ((100005, 40), (100006, 80))
        ]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        return self.pdf if request.url.host == pilot_degrees.HOST else super().__call__(request)


async def test_pilot_degrees_under_the_general_code(settings: Settings) -> None:
    result = await ask(settings, COLLEGES, WithList(), program="professional pilot", state="OH")
    assert names(result) == ["Clark College", "Springfield State University"]
    first: dict[str, Any] = result.data["colleges"][0]
    assert first["longest_program"] == "two_year"
    assert first["program_graduates"]["total"] == 40
    assert first["program_graduates"]["programs"][0]["cip_code"] == "490101"
    assert first["faa_pilot_degree"] == {
        "named_for_flying": ["Flight Science"],
        "all_accepted_majors": ["Aviation Management", "Flight Science"],
        "taught_in": "Springfield, OH",
        "list_date": "2026-11-19",
    }
    note = result.data["note"]
    assert "1 of the 2 colleges are two-year colleges" in note
    assert "1 colleges that report only this code and are not on the FAA list were left out" in note
    assert "Lost University, Parks School, Nowhere, OH" in note
    assert "Waco" not in note
    assert pilot_degrees.URL in result.source_urls


async def test_pilot_degrees_without_the_faa_list(settings: Settings) -> None:
    site = WithList()
    site.pdf = httpx.Response(500)
    result = await ask(settings, COLLEGES, site, program="pilot", state="OH")
    assert names(result) == ["Springfield State University"]
    assert "FAA list of pilot degrees could not be read" in result.data["note"]
    # A code is taken as it is.
    result = await ask(settings, COLLEGES, WithList(), program="490101", state="OH")
    assert names(result) == ["Drone University", "Clark College"]
    assert "faa_pilot_degree" not in result.data["colleges"][1]
