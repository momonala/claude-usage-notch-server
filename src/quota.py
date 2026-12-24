"""Polled quota readings: which ones to store, and how to serve them as a step function."""

import threading
from collections import deque
from datetime import UTC
from datetime import datetime
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from src.database import session_scope
from src.models import QuotaSnapshot
from src.models import format_timestamp
from src.models import naive_utc

HEARTBEAT_INTERVAL = timedelta(minutes=10)
RESET_QUANTUM_SECONDS = 60

_last_stored: dict[str, tuple[tuple, datetime]] = {}
_last_stored_lock = threading.Lock()


def quantize_reset(value: datetime) -> datetime:
    """Snap to the minute: the provider derives `resets_at` from poll time, so it drifts by milliseconds."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    snapped = round(value.timestamp() / RESET_QUANTUM_SECONDS) * RESET_QUANTUM_SECONDS
    return datetime.fromtimestamp(snapped, tz=UTC)


def _signature(percent_used: float, resets_at: datetime | None) -> tuple:
    return percent_used, quantize_reset(resets_at) if resets_at else None


def store_quota_snapshots(rows: list[dict]) -> int:
    """Store readings that changed or are due as a heartbeat; return how many were new.

    Keyed by (window_type, timestamp), so a repeated POST is a no-op.
    """
    due = [row for row in sorted(rows, key=lambda row: row["timestamp"]) if _claim(row)]
    if not due:
        return 0
    statement = sqlite_insert(QuotaSnapshot).on_conflict_do_nothing(
        index_elements=["window_type", "timestamp"]
    )
    with session_scope() as db:
        return db.connection().execute(statement, due).rowcount


def _claim(row: dict) -> bool:
    signature = _signature(row["percent_used"], row["resets_at"])
    with _last_stored_lock:
        if last := _last_stored.get(row["window_type"]):
            last_signature, last_timestamp = last
            if signature == last_signature and row["timestamp"] < last_timestamp + HEARTBEAT_INTERVAL:
                return False
        _last_stored[row["window_type"]] = (signature, row["timestamp"])
        return True


def _readings(db: Session, window_type: str, since: datetime) -> list:
    return db.execute(
        select(QuotaSnapshot.timestamp, QuotaSnapshot.percent_used, QuotaSnapshot.resets_at)
        .where(QuotaSnapshot.window_type == window_type, QuotaSnapshot.timestamp >= naive_utc(since))
        .order_by(QuotaSnapshot.timestamp)
    ).all()


def percent_by_hour(db: Session, window_type: str, hours: list[datetime]) -> dict[datetime, float]:
    """Percent used at the start of each hour: the latest reading, or 0 once its window has reset."""
    longest_window = timedelta(days=7)
    readings = deque(_readings(db, window_type, hours[0] - longest_window))
    held = None
    percent = {}
    for hour in hours:
        at = naive_utc(hour)
        while readings and readings[0].timestamp <= at:
            held = readings.popleft()
        has_reset = held is None or (held.resets_at is not None and at >= held.resets_at)
        percent[hour] = 0.0 if has_reset else held.percent_used
    return percent


def quota_history(db: Session, window_type: str, since: datetime) -> list[dict]:
    """Readings where the value or reset time changed, oldest first, plus the final reading.

    The client holds each reading until the next, so a run of equal readings looks the same as its
    first. The final one is kept to mark where the line ends.
    """
    readings = _readings(db, window_type, since)
    history = []
    previous = None
    for reading in readings:
        signature = _signature(reading.percent_used, reading.resets_at)
        if signature == previous and reading is not readings[-1]:
            continue
        previous = signature
        _, reset = signature
        history.append(
            {
                "timestamp": format_timestamp(reading.timestamp),
                "percent_used": reading.percent_used,
                "resets_at": format_timestamp(reset) if reset else None,
            }
        )
    return history
