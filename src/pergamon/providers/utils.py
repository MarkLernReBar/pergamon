from __future__ import annotations

import re
from collections.abc import Awaitable, Iterable
from itertools import accumulate
from typing import TypeVar

from pydantic import JsonValue

from pergamon.errors import UpstreamError
from pergamon.http import note_unread
from pergamon.prospect_identity import host

_T = TypeVar("_T")
_SCHEME = re.compile(r"(https?)(?::/*|/{2,})", re.IGNORECASE)
_ADDRESS = re.compile(
    r"((?:[^\W_][\w-]*\.)+(?:[^\W\d_]{2,}|xn--[a-z0-9-]+))\.?((?::\d{1,5})?)((?:[/?#]\S*)?)",
    re.IGNORECASE,
)
# The last part of a file name, which no web address ends its host with.
_FILE = re.compile(r"\.(?:[sx]?html?|php|aspx?|jsp|cfm|pdf|jpe?g|png|gif)$", re.IGNORECASE)
_NO_SITE = (
    "", "0", "http", "https", "na", "nil", "none", "null", "notapplicable", "notavailable"
)  # fmt: skip
_JOINING = ("and", "or", "og", "eller", "und", "oder", "et", "ou", "en", "of", "y")
# After these no letter of the host can be missing.
_WHOLE = (".com", ".org", ".net", ".edu", ".gov")


async def if_read(reading: Awaitable[_T]) -> _T | None:
    """A part that only adds to the answer, or None when it could not be read.

    The answer is then marked as incomplete. Say in it what is missing.
    """
    try:
        return await reading
    except UpstreamError:
        note_unread()
        return None


def as_object(value: JsonValue, *, context: str = "upstream payload") -> dict[str, JsonValue]:
    if not isinstance(value, dict):
        raise UpstreamError(f"Expected object in {context}")
    return value


def as_list(value: JsonValue, *, context: str = "upstream payload") -> list[JsonValue]:
    if not isinstance(value, list):
        raise UpstreamError(f"Expected array in {context}")
    return value


def optional_object(value: JsonValue | None) -> dict[str, JsonValue] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise UpstreamError("Expected object in upstream payload")
    return value


def optional_int(value: JsonValue | None) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def identified(record: dict[str, JsonValue], *keys: str, context: str) -> dict[str, JsonValue]:
    """A record must carry its own ID. A blank or foreign one is not an answer."""
    if not any(record.get(key) for key in keys):
        named = context[:1].upper() + context[1:]
        raise UpstreamError(f"{named} has no {keys[0]}, so it could not be read")
    return record


def unread_note(skipped: int, sent: int, *, context: str) -> dict[str, JsonValue]:
    """Say how many rows were left out. Raise when no row could be read: that is not "none"."""
    if not skipped:
        return {}
    if skipped >= sent:
        raise UpstreamError(
            f"None of the {sent} rows in {context} could be read, so this is not evidence "
            "that nothing exists"
        )
    return {"note": f"{skipped} of {sent} rows in {context} could not be read and are left out."}


def named_rows(
    records: list[dict[str, JsonValue]], sent: int, *names: str, context: str
) -> tuple[list[dict[str, JsonValue]], dict[str, JsonValue]]:
    """Keep the records that carry one of these fields, and say how many rows were left out."""
    kept = [row for row in records if any(row.get(name) not in (None, "") for name in names)]
    return kept, unread_note(sent - len(kept), sent, context=context)


def listed(
    value: JsonValue | None,
    *,
    context: str,
    total: int | None = None,
    start: int = 0,
    left_out_when_empty: bool = False,
) -> list[JsonValue]:
    """The rows of one page. A reply that does not say "none" raises and is never an empty page.

    ``total`` is the publisher's own count and ``start`` the number of rows before this page. Set
    ``left_out_when_empty`` only for a publisher that sends no list at all when nothing fits. Its
    total must then say so.
    """
    named = context[:1].upper() + context[1:]
    past_the_end = total is not None and start >= total
    if not isinstance(value, list):
        if value is None and left_out_when_empty and past_the_end:
            return []
        raise UpstreamError(
            f"{named} has no list of results. The answer could not be read, so it is not "
            "evidence that nothing exists"
        )
    if not value and total is not None and not past_the_end:
        raise UpstreamError(
            f"{named} lists nothing but gives a total of {total}, so it is not evidence that "
            "nothing exists"
        )
    return value


def _address(word: str, *, add_scheme: bool = True) -> str | None:
    """One web address with its scheme, or None when the word is anything else."""
    scheme, rest = "https" if add_scheme else "", word.lstrip("/")
    while found := _SCHEME.match(rest):
        scheme, rest = found[1].lower(), rest[found.end() :]
    if not (whole := _ADDRESS.fullmatch(rest)):
        return None
    site, port, path = whole.groups()
    if _FILE.search(site) or "." not in site.casefold().removeprefix("www."):
        return None
    return f"{scheme}://{site.lower()}{port}{path}".removeprefix("://")


def web_address(text: str) -> str:
    """The text as a web address when it is one. Any other text stays as published."""
    return _address(text.strip()) or text


def named_after(address: str, names: Iterable[object]) -> bool:
    """Whether this is the front page of a site that bears the name of the organization."""
    front = re.fullmatch(r"(?:https?://)?([^/?#]+)/?", address)
    site = host(address) if front else None
    if site is None:
        return False
    label = [part for part in site.split(".")[:-1] if part != "co"][-1]
    for name in names:
        words = re.findall(r"[^\W_]+|&", name.casefold()) if isinstance(name, str) else []
        letters = accumulate("n" if word in ("and", "&") else word[0] for word in words)
        if label in accumulate(word for word in words if word != "&") or (
            len(label) > 2 and label in letters
        ):
            return True
    return False


def _addresses(text: str, *, add_scheme: bool) -> tuple[list[str], bool]:
    """The web addresses in a text, and whether it holds nothing else.

    A space can stand inside an address by mistake, as in "www.example.co m". So an address next
    to another word counts only when nothing of it can be missing.
    """
    parts: list[tuple[str, str | None, bool, bool]] = []
    for word in re.sub(r"(?i)[;,|](?=https?:|www\.)", " ", text).split():
        bare = word.strip("<>[]\"'").lstrip("(").rstrip(".,;:|")
        while bare.endswith(")") and bare.count(")") > bare.count("("):
            bare = bare[:-1].rstrip(".,;:|")
        split = [bare] if _address(bare) else re.split(r"[;,|]", bare)
        for n, part in enumerate(split):
            starts = n > 0 or not word.startswith(part)
            ends = n + 1 < len(split) or not word.endswith(part)
            parts.append((part, _address(part, add_scheme=add_scheme), starts, ends))

    def other(part: str, address: str | None) -> bool:
        return not address and bool(re.search(r"\w", part)) and part.casefold() not in _JOINING

    found: list[str] = []
    only = not any(other(part, address) for part, address, _, _ in parts)
    for n, (part, address, starts, ends) in enumerate(parts):
        if address is None:
            continue
        if n and not starts and not re.match(r"(?i)/*(?:https?:|www\.)", part):
            before, its_address, _, closed = parts[n - 1]
            if not closed and other(before, its_address):
                continue
        if n + 1 < len(parts) and not ends:
            after, its_address, opened, _ = parts[n + 1]
            if not opened and other(after, its_address) and re.match(r"[\w./-]", after):
                site = re.sub(r"(?<![:/])/.*", "", address)
                if site == address and not address.endswith(_WHOLE):
                    continue
                address = site
        found.append(address)
    return found, only


def site_fields(
    value: object, *names: object, own_hosts: Iterable[str] = (), add_scheme: bool = True
) -> dict[str, JsonValue]:
    """What a source prints as the website of a company, as ``website``, ``web_page`` and
    ``website_text``.

    A page on a social network, a review site or a directory is no site of the company, so it goes
    to web_page. The front page of such a site is the website of the company that runs it, so pass
    the ``names`` of the company. The first address that is a site counts. website_text keeps the
    printed text when it is anything but one plain address. "N/A" and the like give nothing, and
    so does a link inside the directory that prints it. ``own_hosts`` are the hosts of that
    directory.
    """
    # The directories read their own links with this module too.
    from pergamon.providers.directories import company_site

    text = " ".join(value.split()) if isinstance(value, str) else ""
    fields: dict[str, JsonValue] = dict.fromkeys(("website", "web_page", "website_text"))
    if re.sub(r"[\W_]", "", text).casefold() in _NO_SITE:
        return fields
    found, only = _addresses(text, add_scheme=add_scheme)
    if not found and re.fullmatch(r"(?i)(?:[/#?]|javascript:)\S*", text):
        return fields
    pages: list[str] = []
    for address in found:
        site, page = company_site(address, own_hosts)
        if site or (page and named_after(page, names)):
            fields["website"] = address
            break
        pages += [page] if page else []
    else:
        # A front page says less about the company than a page of its own.
        pages.sort(key=lambda page: not re.search(r"[^/:]/[^/]", page))
        fields["web_page"] = pages[0] if pages else None
    if not only or len(found) != 1 or not (fields["website"] or fields["web_page"]):
        fields["website_text"] = text
    return fields
