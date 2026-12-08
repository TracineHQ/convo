"""Smoke-test that 600-char excerpts don't blow latency vs 20-char baseline."""

from __future__ import annotations

import statistics
import time

import pytest

from convo.db import Database
from convo.read.search import search


@pytest.mark.perf
def test_excerpt_latency_within_2x_baseline(seeded_db_path: str) -> None:
    """600-char excerpts should not exceed 2x the 20-char baseline latency."""
    with Database(seeded_db_path) as db:

        def time_search(excerpt_chars: int) -> float:
            runs = []
            for _ in range(5):
                t0 = time.perf_counter()
                list(search(db, "the", excerpt_chars=excerpt_chars, limit=20))
                runs.append(time.perf_counter() - t0)
            return statistics.median(runs)

        baseline = time_search(20)
        target = time_search(600)
        # Twice the 20-char baseline, with a 10 ms floor for very fast runs.
        budget = max(baseline * 2, 0.01)
        assert target < budget, (
            f"600-char excerpt search took {target:.4f}s, budget {budget:.4f}s "
            f"(2x the 20-char baseline {baseline:.4f}s, floor 0.01s)"
        )
