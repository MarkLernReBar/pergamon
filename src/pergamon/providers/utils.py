from __future__ import annotations

from pydantic import JsonValue

from pergamon.errors import UpstreamError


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
        raise UpstreamError(f"{context} has no {keys[0]}, so it could not be read")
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
