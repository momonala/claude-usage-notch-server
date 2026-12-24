"""Aggregation at a fixed `now`: 11 June 2026, 14:30 in Berlin (12:30 UTC)."""

from datetime import datetime
from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest

from src.analytics import Period
from src.analytics import compute_analytics
from src.database import session_scope
from src.ingest import insert_usage_records
from src.usage import Resolution
from src.usage import load_usage
from tests.test_routes import _record

BERLIN = ZoneInfo("Europe/Berlin")
NOW = datetime(2026, 6, 11, 14, 30, tzinfo=BERLIN)
THREE_DOLLARS = {
    "model": "claude-sonnet-4-6",
    "input_tokens": 1_000_000,
    "output_tokens": 0,
    "cache_creation_tokens": 0,
    "cache_read_tokens": 0,
    "ephemeral_1h_tokens": 0,
}


def _add(timestamp: str, **overrides) -> None:
    record = _record(f"req-{timestamp}-{overrides}", timestamp, **{**THREE_DOLLARS, **overrides})
    insert_usage_records([record])


def _analytics(period: Period = Period.MONTH) -> dict:
    with session_scope() as db:
        return compute_analytics(
            history=load_usage(db, Resolution.HOUR, BERLIN),
            last_24h=load_usage(db, Resolution.MINUTE, BERLIN, since=NOW - timedelta(hours=24)),
            period=period,
            now=NOW,
            session_since=NOW - timedelta(hours=2),
        )


def test_costs_cover_nested_windows_whatever_the_period():
    _add("2026-06-11T11:00:00Z")  # session
    _add("2026-06-11T09:00:00Z")  # today
    _add("2026-06-05T12:00:00Z")  # first day of the week window
    _add("2026-05-13T12:00:00Z")  # first day of the month window
    _add("2026-01-01T12:00:00Z")

    for period in Period:
        assert _analytics(period)["costs"] == pytest.approx(
            {"session": 3, "today": 6, "week": 9, "month": 12, "lifetime": 15}
        )


def test_days_start_at_local_midnight():
    _add("2026-06-10T21:59:00Z")  # 23:59 in Berlin
    _add("2026-06-10T22:00:00Z")  # 00:00 in Berlin

    body = _analytics(Period.WEEK)

    assert body["costs"]["today"] == pytest.approx(3)
    assert [p["value"] for p in body["cost_series"]] == pytest.approx([0, 0, 0, 0, 0, 3, 3])
    assert body["cost_series"][-1]["date"] == "2026-06-10T22:00:00.000Z"
    assert body["hourly_activity"][0]["value"] == pytest.approx(1 / 2)


@pytest.mark.parametrize(
    ("period", "slots", "first"),
    [
        (Period.DAY, 24, "2026-06-10T13:00:00.000Z"),
        (Period.WEEK, 7, "2026-06-04T22:00:00.000Z"),
        (Period.MONTH, 30, "2026-05-12T22:00:00.000Z"),
        (Period.ALL, 3, "2026-03-31T22:00:00.000Z"),
    ],
)
def test_series_covers_every_slot_of_the_period(period, slots, first):
    _add("2026-04-20T12:00:00Z")

    series = _analytics(period)["cost_series"]

    assert len(series) == slots
    assert series[0]["date"] == first


def test_all_time_starts_with_one_empty_month_when_there_is_no_usage():
    assert [p["value"] for p in _analytics(Period.ALL)["cost_series"]] == [0]


def test_sessions_count_once_per_day():
    _add("2026-06-09T08:00:00Z", session_id="s1")
    _add("2026-06-09T09:00:00Z", session_id="s1")
    _add("2026-06-10T08:00:00Z", session_id="s1")
    _add("2026-06-10T09:00:00Z", session_id="s2")

    body = _analytics(Period.WEEK)

    assert [p["value"] for p in body["session_series"]] == [0, 0, 0, 0, 1, 2, 0]
    assert body["daily_average"] == pytest.approx({"sessions": 3 / 30, "cost": 12 / 30})


def test_hourly_activity_averages_from_the_first_request():
    _add("2026-06-02T08:00:00Z")
    _add("2026-06-02T08:30:00Z")

    assert _analytics(Period.ALL)["hourly_activity"][10] == {"hour": 10, "value": pytest.approx(2 / 10)}


def test_breakdowns_rank_by_cost_within_the_period():
    _add("2026-06-10T08:00:00Z", cwd="/code/cheap", model="claude-haiku-4-5", input_tokens=2_000_000)
    _add("2026-06-10T08:00:00Z", cwd="/code/dear", model="claude-opus-5-6", attribution_skill=None)
    _add("2026-05-01T08:00:00Z", cwd="/code/old")

    body = _analytics(Period.WEEK)

    assert [(p["label"], p["cost"]) for p in body["projects"]] == [("dear", 4.0), ("cheap", 2.0)]
    assert [m["label"] for m in body["models"]] == ["Opus 5.6", "Haiku 4.5"]
    assert [(s["label"], s["fraction"]) for s in body["skills"]] == [("swift", pytest.approx(2 / 6))]


def test_token_types_split_cost_and_cache_hit_rate():
    _add(
        "2026-06-10T08:00:00Z",
        output_tokens=100_000,
        cache_creation_tokens=1_000_000,
        ephemeral_1h_tokens=1_000_000,
        cache_read_tokens=2_000_000,
    )

    body = _analytics()

    assert {t["label"]: t["cost"] for t in body["token_types"]} == pytest.approx(
        {"Input": 3.0, "Output": 1.5, "Cache write": 6.0, "Cache read": 0.6}
    )
    assert body["cache_hit_rate"] == pytest.approx(0.5)


def test_long_prompts_are_priced_per_request_not_per_group():
    haiku = {"model": "claude-haiku-5-5", "cwd": "/code/same"}
    _add("2026-06-10T08:00:00Z", **haiku, input_tokens=100_000)
    _add("2026-06-10T08:01:00Z", **haiku, input_tokens=100_001)

    assert _analytics()["costs"]["month"] == pytest.approx(0.01 + 0.0500005)


def test_buckets_exclude_cache_reads_and_end_now():
    _add("2026-06-11T12:30:00Z", input_tokens=100, output_tokens=50, cache_read_tokens=9_000)

    body = _analytics()

    assert body["session_buckets"][-1] == {"timestamp": "2026-06-11T12:30:00.000Z", "tokens": 150}
    assert body["weekly_buckets"][-1] == {"timestamp": "2026-06-11T12:00:00.000Z", "tokens": 150}
    assert len(body["session_buckets"]) == 24 * 60 + 1


def test_unpriced_models_are_reported():
    _add("2026-06-10T08:00:00Z", model="claude-opus-9")
    _add("2026-06-10T08:00:00Z", model="<synthetic>", input_tokens=0)

    assert _analytics()["unpriced_models"] == ["claude-opus-9"]
