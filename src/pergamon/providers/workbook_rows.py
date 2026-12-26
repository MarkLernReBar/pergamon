"""Rows of a published Excel sheet as text, with a check of its columns."""

from __future__ import annotations

import io
import zipfile
from collections.abc import Sequence

from openpyxl import load_workbook  # type: ignore[import-untyped]
from openpyxl.utils.exceptions import InvalidFileException  # type: ignore[import-untyped]

from pergamon.errors import UpstreamError

_MOST_UNPACKED = 200_000_000


def _text(value: object) -> str:
    text = " ".join(str(value).split()) if value is not None else ""
    return text[:-2] if isinstance(value, float) and text.endswith(".0") else text


def sheet_rows(
    content: bytes, columns: Sequence[str], *, title: str, sheet: str | None = None
) -> list[dict[str, str]]:
    """Every row below the heading row. The heading must hold all ``columns``.

    A heading that comes twice keeps its first column under its name. Later ones get a number,
    such as ``Sales 2``.
    """
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as packed:
            if sum(part.file_size for part in packed.infolist()) > _MOST_UNPACKED:
                raise UpstreamError(f"{title} unpacks to more than this source can read")
        book = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    except (zipfile.BadZipFile, InvalidFileException, KeyError, OSError, ValueError) as exc:
        raise UpstreamError(f"{title} is not a readable Excel file") from exc
    try:
        if sheet is not None and sheet not in book.sheetnames:
            raise UpstreamError(f"{title} has no sheet named {sheet}")
        page = book[sheet] if sheet is not None else book.worksheets[0]
        heading: list[str] = []
        rows = []
        for cells in page.iter_rows(values_only=True):
            values = [_text(cell) for cell in cells]
            if heading:
                if any(values):
                    rows.append(dict(zip(heading, values, strict=False)))
            elif set(columns) <= set(names := _numbered(values)):
                heading = names
    finally:
        book.close()
    if not heading:
        raise UpstreamError(f"{title} no longer has the expected columns")
    if not rows:
        raise UpstreamError(f"{title} has no rows")
    return rows


def _numbered(values: Sequence[str]) -> list[str]:
    seen: dict[str, int] = {}
    names = []
    for value in values:
        seen[value] = seen.get(value, 0) + 1
        names.append(value if seen[value] == 1 else f"{value} {seen[value]}")
    return names
