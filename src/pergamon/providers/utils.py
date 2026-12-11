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
