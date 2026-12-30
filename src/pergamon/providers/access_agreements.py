"""Settlements of the Justice Department with hospitals and clinics over access for patients.

Under the Barrier-Free Health Care Initiative the department listed its agreements with care
providers on one page, with what happened, what the provider promised and what it paid. Most are
about sign language interpreters for deaf patients. The page is an archive that ends in early 2022.
"""

from __future__ import annotations

import html
import re
from datetime import date, datetime
from urllib.parse import urljoin

from pydantic import BaseModel, Field, JsonValue, model_validator

from pergamon.contracts import AdapterResult, Page
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitives import Document
from pergamon.providers.bulk_files import Memory

HOST = "archive.ada.gov"
URL = f"https://{HOST}/barrierfreehealthcare.htm"
_BLOCK = re.compile(r"<(?:p|li|h\d)\b[^>]*>", re.IGNORECASE)
_LINK = re.compile(r"""<a\b[^>]*href=["']([^"']+)["'][^>]*>(.*?)</a>""", re.IGNORECASE | re.DOTALL)
_DATE = re.compile(r"\(\s*(\d{1,2}/\d{1,2}/(?:\d{4}|\d\d)|[A-Z][a-z]+ \d{1,2}, \d{4})\s*\)")
_FORMATS = ("%m/%d/%Y", "%m/%d/%y", "%B %d, %Y")
_ENDING = re.compile(r"\s*(?:Settlement Agreement|Consent Decree)\s*$", re.IGNORECASE)
_HEARING = re.compile(
    r"\binterpret\w*|\bdeaf|hard of hearing|auxiliary aids|sign language|effective communication",
    re.IGNORECASE,
)
_MONEY = re.compile(r"\$\d[\d,]*(?:\.\d\d)?")
_FEWEST = 40


class AccessAgreements(BaseModel, extra="forbid", str_strip_whitespace=True):
    name: str | None = Field(
        default=None,
        min_length=3,
        max_length=150,
        description="Words in the name of the hospital, clinic or company. All must fit.",
    )
    about: str | None = Field(
        default=None,
        min_length=3,
        max_length=150,
        description="Words in the summary, such as HIV, wheelchair or a city. All must fit.",
    )
    about_interpreters: bool = Field(
        default=False,
        description="Only agreements about sign language interpreters or other aids for the deaf.",
    )
    limit: int = Field(default=20, ge=1, le=200)
    offset: int = Field(default=0, ge=0, le=1_000)

    @model_validator(mode="after")
    def _has_words(self) -> AccessAgreements:
        if any(text and not _words(text) for text in (self.name, self.about)):
            raise ValueError("Use at least one word")
        return self


def _words(text: str) -> set[str]:
    return {*re.findall(r"[a-z0-9]+", text.casefold())}


def _plain(markup: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", markup)).split())


def _day(text: str) -> date | None:
    for form in _FORMATS:
        try:
            return datetime.strptime(text, form).date()
        except ValueError:
            continue
    return None


def read_page(text: str) -> list[dict[str, JsonValue]]:
    """One row for each agreement, newest first."""
    out: list[dict[str, JsonValue]] = []
    seen: set[str] = set()
    for block in _BLOCK.split(text):
        links, said = _LINK.findall(block), _plain(block)
        dates = [day for found in _DATE.findall(said) if (day := _day(found))]
        if not links or not dates:
            continue
        link, title = links[0][0], _plain(links[0][1])
        url = urljoin(URL, html.unescape(link))
        if url in seen or not title:
            continue
        seen.add(url)
        summary = _DATE.sub("", said.removeprefix(title)).strip(" -\u2013:.")
        out.append(
            {
                "name": _ENDING.sub("", title),
                "date": max(dates).isoformat(),
                "about_interpreters_or_aids_for_the_deaf": bool(_HEARING.search(summary)),
                "summary": summary,
                "amounts_named": [*dict.fromkeys(_MONEY.findall(summary))],
                "agreement_url": url,
            }
        )
    if len(out) < _FEWEST:
        raise UpstreamError("The Justice Department's page of health care agreements has changed")
    return sorted(out, key=lambda one: str(one["date"]), reverse=True)


class AccessAgreementList:
    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        self._memory = Memory()

    async def search(self, asked: AccessAgreements) -> AdapterResult:
        async def build() -> list[dict[str, JsonValue]]:
            page = await self._http.get(URL, allowed_hosts=(HOST,), timeout_seconds=60.0)
            ensure_success(page, provider="US Justice Department ADA archive")
            return read_page(page.content.decode("utf-8", "replace"))

        rows = await self._memory.remember("page", build)
        name, about = _words(asked.name or ""), _words(asked.about or "")
        found = [
            one
            for one in rows
            if name <= _words(str(one["name"]))
            and about <= _words(f"{one['name']} {one['summary']}")
            and (one["about_interpreters_or_aids_for_the_deaf"] or not asked.about_interpreters)
        ]
        shown = found[asked.offset : asked.offset + asked.limit]
        end = asked.offset + len(shown)
        return AdapterResult(
            data={
                "agreements": [*shown],
                "count": len(shown),
                "total": len(found),
                "agreements_in_list": len(rows),
                "covers": f"{rows[-1]['date']} to {rows[0]['date']}",
                "note": (
                    "This is the archived list of the Justice Department and it has nothing newer. "
                    "A name without a row can still have had a complaint, a later agreement or one "
                    "with the HHS Office for Civil Rights, which this list leaves out. An "
                    "agreement settles a claim and is often not an admission. The list never names "
                    "the interpreter service that a hospital uses."
                ),
            },
            source_urls=[URL],
            page=Page(total=len(found), next_cursor=str(end) if end < len(found) else None),
            primitives=[
                Document(
                    id=f"cms-hospitals:agreement:{one['agreement_url']}",
                    provider="cms-hospitals",
                    title=str(one["name"]),
                    url=str(one["agreement_url"]),
                    document_type="settlement agreement",
                    published_at=datetime.fromisoformat(f"{one['date']}T00:00:00+00:00"),
                    content=str(one["summary"]),
                    attributes={"date": one["date"], "amounts_named": one["amounts_named"]},
                )
                for one in shown
            ],
            license="US government work, public domain",
            attribution="US Department of Justice, Civil Rights Division",
        )
