from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from copy import deepcopy
from typing import Any, TypeVar
from weakref import WeakValueDictionary

T = TypeVar("T")


class _Flight:
    """The runs of one key. Only one is under way at a time."""

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.run = 0
        self.waiting = 0
        # How the last run ended, held only for those who waited for it.
        self.ended = 0
        self.result: Any = None
        self.error: Exception | None = None

    def forget(self) -> None:
        self.ended, self.result, self.error = 0, None, None


class SingleFlight:
    """Coalesce concurrent work for the same key within one process.

    Callers that wait for a run get what it brought. Each gets its own copy of the result, or the
    same error, so a publisher that is down is not asked again for each of them. Nothing is kept
    for a later call. A caller that is cancelled ends only its own wait, and the next one does the
    work.

    ``shares`` can say that a result is not for the others. Then each of them runs its own work.

    Flights are held weakly, so an idle key does not leak memory.
    """

    def __init__(self) -> None:
        self._flights: WeakValueDictionary[str, _Flight] = WeakValueDictionary()

    async def run(
        self,
        key: str,
        factory: Callable[[], Awaitable[T]],
        *,
        shares: Callable[[T], bool] = lambda result: True,
    ) -> T:
        flight = self._flights.get(key)
        if flight is None:
            flight = _Flight()
            self._flights[key] = flight
        waited_for = flight.run if flight.lock.locked() else None
        flight.waiting += 1
        try:
            await flight.lock.acquire()
        finally:
            flight.waiting -= 1
        try:
            if waited_for is not None and flight.ended >= waited_for:
                if flight.error:
                    raise flight.error
                shared: T = deepcopy(flight.result)
                return shared
            flight.run += 1
            flight.forget()
            try:
                result = await factory()
            except Exception as exc:
                if flight.waiting:
                    flight.ended, flight.error = flight.run, exc
                raise
            if flight.waiting and shares(result):
                # The first caller can change its answer before the others take theirs.
                flight.ended, flight.result = flight.run, deepcopy(result)
            return result
        finally:
            if not flight.waiting:
                flight.forget()
            flight.lock.release()

    def clear(self) -> None:
        self._flights.clear()
