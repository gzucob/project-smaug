"""Profiler timings and comparison output preserve deterministic values."""

import argparse
from datetime import date
from decimal import Decimal

import pytest


def test_nested_profile_times_are_exclusive(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("resource")
    from scripts import profile_analysis

    seconds = iter([1.0, 2.0, 4.0, 7.0])
    monkeypatch.setattr(profile_analysis.time, "perf_counter", lambda: next(seconds))
    timings = profile_analysis.Timings()
    with timings.measure("total"):
        with timings.measure("database"):
            pass

    assert timings.seconds == {"total": 4.0, "database": 2.0}
    assert timings.calls == {"total": 1, "database": 1}
    assert profile_analysis.canonical(
        {
            "run_id": "ephemeral",
            "history": (date(2025, 12, 31), Decimal("1.20")),
        }
    ) == {"history": ["2025-12-31", "1.20"]}


async def test_profile_requires_an_explicit_disposable_database_acknowledgement() -> (
    None
):
    pytest.importorskip("resource")
    from scripts import profile_analysis

    with pytest.raises(SystemExit, match="configuring disposable databases"):
        await profile_analysis.main(argparse.Namespace(isolated=False))
