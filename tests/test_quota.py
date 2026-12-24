"""Quota history: the step function the app draws from polled readings."""

from datetime import UTC
from datetime import datetime

from src.database import session_scope
from src.models import QuotaSnapshot
from src.quota import percent_by_hour
from src.quota import quota_history
from src.quota import store_quota_snapshots
from tests.test_routes import _quota

SINCE = datetime(2026, 6, 11, 7, tzinfo=UTC)


def _history(*readings: dict) -> list[dict]:
    store_quota_snapshots([QuotaSnapshot.row_from_json(r) for r in readings])
    with session_scope() as db:
        return quota_history(db, "session", SINCE)


def test_only_the_requested_window_and_span_are_returned():
    history = _history(
        _quota("session", "2026-06-11T06:59:00Z", percent_used=0.9),
        _quota("session", "2026-06-11T08:00:00Z", percent_used=0.5),
        _quota("weekly", "2026-06-11T08:00:00Z", percent_used=0.3),
    )
    assert history == [
        {
            "timestamp": "2026-06-11T08:00:00.000Z",
            "percent_used": 0.5,
            "resets_at": "2026-06-16T17:00:00.000Z",
        }
    ]


def test_runs_collapse_to_their_first_reading_plus_the_final_one():
    history = _history(
        _quota("session", "2026-06-11T08:00:00Z", percent_used=0.5),
        _quota("session", "2026-06-11T08:10:00Z", percent_used=0.5),
        _quota("session", "2026-06-11T08:20:00Z", percent_used=0.7),
        _quota("session", "2026-06-11T08:30:00Z", percent_used=0.7),
        _quota("session", "2026-06-11T08:40:00Z", percent_used=0.7),
    )
    assert [(p["timestamp"][11:16], p["percent_used"]) for p in history] == [
        ("08:00", 0.5),
        ("08:20", 0.7),
        ("08:40", 0.7),
    ]


def test_a_reset_keeps_both_sides_of_the_drop():
    history = _history(
        _quota("session", "2026-06-11T08:00:00Z", percent_used=0.98),
        _quota("session", "2026-06-11T08:02:00Z", percent_used=0.03, resets_at="2026-06-16T22:00:00Z"),
    )
    assert [(p["percent_used"], p["resets_at"][11:16]) for p in history] == [(0.98, "17:00"), (0.03, "22:00")]


def test_reset_times_that_drift_by_milliseconds_become_one():
    history = _history(
        *(
            _quota("session", f"2026-06-11T08:{i}0:00Z", resets_at=f"2026-06-16T17:00:00.{i:03d}Z")
            for i in range(5)
        )
    )
    assert {p["resets_at"] for p in history} == {"2026-06-16T17:00:00.000Z"}


def test_percent_by_hour_holds_a_reading_until_its_reset():
    reading = _quota("session", "2026-06-11T08:30:00Z", percent_used=0.5, resets_at="2026-06-11T11:00:00Z")
    store_quota_snapshots([QuotaSnapshot.row_from_json(reading)])
    hours = [datetime(2026, 6, 11, h, tzinfo=UTC) for h in range(8, 12)]
    with session_scope() as db:
        assert list(percent_by_hour(db, "session", hours).values()) == [0, 0.5, 0.5, 0]


def test_percent_by_hour_starts_from_the_reading_already_in_force():
    reading = _quota("weekly", "2026-06-10T23:50:00Z", percent_used=0.4, resets_at="2026-06-14T00:00:00Z")
    store_quota_snapshots([QuotaSnapshot.row_from_json(reading)])
    midnight = datetime(2026, 6, 11, tzinfo=UTC)
    with session_scope() as db:
        assert percent_by_hour(db, "weekly", [midnight]) == {midnight: 0.4}
