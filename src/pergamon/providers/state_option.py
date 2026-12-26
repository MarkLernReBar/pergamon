"""A US state as an option. It takes two letters or the full name, and gives two letters."""

from __future__ import annotations

from typing import Annotated

from pydantic import BeforeValidator, Field

from pergamon.banks import US_STATES

STATE_NAMES = {code: name.title() for name, code in US_STATES.items()}


def state_code(value: object) -> object:
    if not isinstance(value, str):
        return value
    text = " ".join(value.replace(".", "").split())
    return US_STATES.get(text.lower(), text.upper())


State = Annotated[
    str,
    BeforeValidator(state_code),
    Field(pattern=r"^[A-Z]{2}$", description="State, as two letters or its full name."),
]
