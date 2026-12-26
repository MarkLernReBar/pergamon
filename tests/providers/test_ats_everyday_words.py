from __future__ import annotations

import pytest

from pergamon.providers.b2b_intelligence import _analyze_jobs


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("Own a segment of our customers each workday and spark ideas.", set()),
        ("You react fast, remove rust and paint a stripe.", set()),
        ("Meet the Segment Lead for our Growth Segment.", set()),
        ("We use Segment, Workday and Apache Spark.", {"Segment", "Workday", "Apache Spark"}),
        ("Built with React and Rust. Payments run on Stripe.", {"React", "Rust", "Stripe"}),
    ],
)
def test_everyday_words_are_no_products(text: str, found: set[str]) -> None:
    technologies, _, _ = _analyze_jobs("bramblewick", [{"title": "Clerk", "content": text}])
    assert {row["vendor"] for row in technologies} == found
