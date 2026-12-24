"""Tests for the records, quota and analytics API."""

from datetime import UTC
from datetime import datetime
from datetime import timedelta
from unittest.mock import Mock

import pytest
from sqlalchemy import select

from src import routes
from src.app import create_app
from src.database import session_scope
from src.models import QuotaSnapshot
from src.models import UsageRecord
from src.models import format_timestamp


def _record(request_id: str, timestamp: str, **overrides) -> dict:
    base = {
        "request_id": request_id,
        "session_id": "d8e25c22",
        "timestamp": timestamp,
        "cwd": "/Users/mnalavadi/code/projects/ClaudeUsageNotch",
        "git_branch": "main",
        "model": "claude-sonnet-4-6",
        "attribution_skill": "swift",
        "is_sidechain": False,
        "input_tokens": 2,
        "output_tokens": 183,
        "cache_creation_tokens": 7684,
        "cache_read_tokens": 12081,
        "ephemeral_1h_tokens": 7684,
    }
    base.update(overrides)
    return base


def _usage_rows() -> list:
    with session_scope() as session:
        return session.execute(select(UsageRecord).order_by(UsageRecord.timestamp)).scalars().all()


def _quota_rows() -> list[tuple[str, str]]:
    with session_scope() as session:
        rows = session.execute(
            select(QuotaSnapshot.window_type, QuotaSnapshot.timestamp).order_by(QuotaSnapshot.timestamp)
        ).all()
        return [(w, format_timestamp(t)) for w, t in rows]


@pytest.fixture
def client():
    app = create_app()
    app.config.update(TESTING=True)
    with app.test_client() as c:
        yield c


def test_oversized_body_is_rejected(client):
    resp = client.post("/api/records", data=b"x" * (5 * 1024 * 1024 + 1), content_type="application/json")
    assert resp.status_code == 413


def test_post_inserts_one_row_per_request(client):
    records = [
        _record("req-a", "2026-06-09T12:00:00.000Z"),
        _record("req-b", "2026-06-09T13:00:00.000Z"),
    ]
    resp = client.post("/api/records", json=records)
    assert resp.status_code == 200
    assert resp.get_json() == {"inserted": 2, "updated": 0, "skipped": 0}
    assert [r.request_id for r in _usage_rows()] == ["req-a", "req-b"]


def test_post_collapses_lines_of_one_request_keeping_most_output_and_first_time(client):
    partial = _record("req-a", "2026-06-09T12:00:00.000Z", output_tokens=3)
    full = _record("req-a", "2026-06-09T12:00:40.000Z", output_tokens=153)
    assert client.post("/api/records", json=[partial, full]).get_json() == {
        "inserted": 1,
        "updated": 0,
        "skipped": 0,
    }

    [row] = _usage_rows()
    assert row.output_tokens == 153
    assert format_timestamp(row.timestamp) == "2026-06-09T12:00:00.000Z"


def test_later_post_with_more_output_updates_the_request(client):
    partial = _record("req-a", "2026-06-09T12:00:00.000Z", output_tokens=3)
    full = _record("req-a", "2026-06-09T12:00:40.000Z", output_tokens=153)
    client.post("/api/records", json=[partial])

    assert client.post("/api/records", json=[full]).get_json() == {"inserted": 0, "updated": 1, "skipped": 0}
    [row] = _usage_rows()
    assert row.output_tokens == 153
    assert format_timestamp(row.timestamp) == "2026-06-09T12:00:00.000Z"

    # A retry or another machine re-sending the partial line changes nothing.
    assert client.post("/api/records", json=[partial]).get_json() == {
        "inserted": 0,
        "updated": 0,
        "skipped": 1,
    }
    assert _usage_rows()[0].output_tokens == 153


def test_post_skips_records_without_request_id(client):
    resp = client.post("/api/records", json=[_record("", "2026-06-09T12:00:00.000Z"), {"no": "request_id"}])
    assert resp.get_json() == {"inserted": 0, "updated": 0, "skipped": 0}
    assert _usage_rows() == []


@pytest.mark.parametrize("path", ["/api/records", "/api/quota_snapshots"])
def test_post_rejects_non_array(client, path):
    assert client.post(path, json={"not": "an array"}).status_code == 400


def test_post_large_batch_stays_under_variable_limit(client):
    # A first sync can push the whole history at once; this must not exceed
    # SQLite's bound-variable ceiling.
    records = [_record(f"req-{i}", "2026-06-09T12:00:00.000Z") for i in range(1500)]
    resp = client.post("/api/records", json=records)
    assert resp.status_code == 200
    assert resp.get_json() == {"inserted": 1500, "updated": 0, "skipped": 0}
    assert len(_usage_rows()) == 1500


# ---------------------------------------------------------------------------
# Quota snapshots endpoint
# ---------------------------------------------------------------------------


def _quota(window_type: str, timestamp: str, **overrides) -> dict:
    base = {
        "window_type": window_type,
        "timestamp": timestamp,
        "percent_used": 0.42,
        "resets_at": "2026-06-16T17:00:00.000Z",
    }
    base.update(overrides)
    return base


def test_quota_post_inserts(client):
    snapshots = [
        _quota("session", "2026-06-16T12:00:00.000Z"),
        _quota("weekly", "2026-06-16T12:00:00.000Z", percent_used=0.1),
    ]
    resp = client.post("/api/quota_snapshots", json=snapshots)
    assert resp.status_code == 200
    assert resp.get_json() == {"inserted": 2, "skipped": 0}
    assert sorted(_quota_rows()) == [
        ("session", "2026-06-16T12:00:00.000Z"),
        ("weekly", "2026-06-16T12:00:00.000Z"),
    ]


def test_quota_post_is_idempotent_by_window_type_and_timestamp(client):
    snap = _quota("session", "2026-06-16T12:00:00.000Z")
    assert client.post("/api/quota_snapshots", json=[snap]).get_json() == {"inserted": 1, "skipped": 0}
    assert client.post("/api/quota_snapshots", json=[snap]).get_json() == {"inserted": 0, "skipped": 1}
    assert len(_quota_rows()) == 1


def test_quota_post_stores_only_changes_and_a_periodic_heartbeat(client):
    """Unchanged readings are dropped until the heartbeat interval keeps the step's right end recent."""
    posts = [
        _quota("session", "2026-06-16T12:00:00.000Z"),
        _quota("session", "2026-06-16T12:01:00.000Z"),
        _quota("session", "2026-06-16T12:02:00.000Z", percent_used=0.5),
        _quota("session", "2026-06-16T12:09:00.000Z", percent_used=0.5),
        _quota("session", "2026-06-16T12:12:00.000Z", percent_used=0.5),
        _quota("weekly", "2026-06-16T12:01:00.000Z"),
    ]
    for snapshot in posts:
        client.post("/api/quota_snapshots", json=[snapshot])

    assert _quota_rows() == [
        ("session", "2026-06-16T12:00:00.000Z"),
        ("weekly", "2026-06-16T12:01:00.000Z"),
        ("session", "2026-06-16T12:02:00.000Z"),
        ("session", "2026-06-16T12:12:00.000Z"),
    ]


def test_quota_post_skips_missing_fields(client):
    resp = client.post("/api/quota_snapshots", json=[{"window_type": "session"}])
    assert resp.get_json() == {"inserted": 0, "skipped": 0}


# ---------------------------------------------------------------------------
# Analytics endpoint
# ---------------------------------------------------------------------------


def test_analytics_on_an_empty_db_has_every_field_the_app_decodes(client):
    body = client.get("/api/analytics?period=30D&tz=Europe/Berlin").get_json()
    assert body.keys() == {
        "costs",
        "daily_average",
        "unpriced_models",
        "cache_hit_rate",
        "token_types",
        "models",
        "projects",
        "skills",
        "hourly_activity",
        "cost_series",
        "session_series",
        "session_buckets",
        "weekly_buckets",
        "session_baseline",
        "weekly_baseline",
        "session_quota_history",
        "weekly_quota_history",
        "credit_quota_history",
    }
    assert body["costs"] == {"session": 0, "today": 0, "week": 0, "month": 0, "lifetime": 0}
    assert len(body["cost_series"]) == 30


def test_analytics_serves_recent_usage_and_quota(client):
    recent = format_timestamp(datetime.now(UTC) - timedelta(minutes=5))
    client.post("/api/records", json=[_record("req-a", recent)])
    client.post("/api/quota_snapshots", json=[_quota("session", recent)])

    body = client.get("/api/analytics?period=1D&tz=UTC").get_json()

    assert body["costs"]["session"] == pytest.approx(body["costs"]["lifetime"])
    assert body["costs"]["lifetime"] > 0
    assert [p["percent_used"] for p in body["session_quota_history"]] == [0.42]


@pytest.mark.parametrize(
    "query",
    ["", "period=30D", "period=2W&tz=UTC", "period=1D&tz=Mars/Base", "period=1D&tz=UTC&session_since=x"],
)
def test_analytics_rejects_invalid_parameters(client, query):
    assert client.get(f"/api/analytics?{query}").status_code == 400


def test_post_records_tags_metrics_with_device_and_counts_rejected(client, monkeypatch):
    metrics = Mock()
    monkeypatch.setattr(routes, "metrics", metrics)
    headers = {"X-Device-Name": "Mohit%E2%80%99s%20Air"}

    client.post(
        "/api/records",
        json=[_record("req-a", "2026-06-09T12:00:00.000Z"), {"no": "request_id"}],
        headers=headers,
    )
    client.post("/api/records", json={"not": "an array"}, headers=headers)

    metrics.increment.assert_any_call("records_inserted", 1, tags={"device": "Mohit’s Air"})
    metrics.increment.assert_any_call(
        "payload_rejected", 1, tags={"device": "Mohit’s Air", "reason": "missing_request_id"}
    )
    metrics.increment.assert_any_call(
        "payload_rejected", tags={"device": "Mohit’s Air", "reason": "not_array"}
    )
