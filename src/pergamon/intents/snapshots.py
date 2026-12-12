"""Read explicit current feeds without treating a filtered request as a global one."""

from __future__ import annotations

import re

from pergamon.intents import Route, call
from pergamon.questions import Row
from pergamon.run import Run

_LEAD = re.compile(
    r"^(?:please )?(?:(?:what(?:'s| is| are)|list|show(?: me)?|fetch|get|give me) )?"
    r"(?:currently )?(?:on )?(?:the )?(?:current |latest )?"
)
_NOW = re.compile(r" (?:right now|now|currently|today)$")
_FRONT = re.compile(
    r"(?:(?:top stories|front page) (?:on|of|from) (?:the )?(?:hacker news|hn)"
    r"|(?:hacker news|hn)(?:'s)? (?:front page|top stories))"
)
_METRICS = {
    "market_cap": re.compile(
        r"(?:(?:global|total|worldwide) ){0,2}crypto(?:currency)? (?:market )?"
        r"cap(?:itali[sz]ation)?(?: in usd)?"
    ),
    "bitcoin_dominance": re.compile(r"(?:bitcoin|btc)(?:'s)? dominance(?: percentage)?"),
}


class MarketSnapshot(Route):
    metrics: list[str]


def interpret(text: str) -> Route | None:
    subject = _LEAD.sub("", text.casefold().replace("’", "'").rstrip("?.! "))
    subject = _NOW.sub("", subject)
    if _FRONT.fullmatch(subject):
        return Route(
            calls=[call("hackernews", "feed.list", feed="top", limit=10)],
            scope="The first stories on the current Hacker News top feed, in publisher order.",
        )
    metrics = []
    for part in re.split(r"(?:,? and |, | & )(?:the )?", subject):
        metric = next((key for key, pattern in _METRICS.items() if pattern.fullmatch(part)), None)
        if not metric:
            return None
        if metric not in metrics:
            metrics.append(metric)
    return MarketSnapshot(
        calls=[call("coinpaprika", "crypto.global")],
        scope="Latest global market snapshot from Coinpaprika, as of the cited retrieval.",
        metrics=metrics,
    )


async def collect(run: Run, route: MarketSnapshot) -> list[Row]:
    # Apply the row limit to the requested series, not the upstream order.
    readings = await run.read(route.calls[0])
    by_metric = {str(r.record.facts.get("metric")): r for r in readings}
    rows = []
    for metric in route.metrics:
        item = by_metric.get(metric)
        if item is None or item.record.facts.get("value") is None:
            run.note(f"Missing global metric {metric}.", incomplete=True)
        else:
            rows.append(item.row())
    if run.request.limit and len(rows) > run.request.limit:
        run.note("The row limit excluded a requested global metric.", incomplete=True)
    return rows[: run.request.limit]
