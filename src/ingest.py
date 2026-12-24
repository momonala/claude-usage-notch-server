"""Write usage records to the DB; shared by `POST /api/records` and the backfill."""

import logging

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from src.database import session_scope
from src.models import UsageRecord

logger = logging.getLogger(__name__)

_USAGE_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_creation_tokens",
    "cache_read_tokens",
    "ephemeral_1h_tokens",
)


def _collapse_by_request(items: list) -> tuple[dict[str, dict], int]:
    """One row per request_id, keeping the line with the most output and the earliest timestamp.

    Claude Code writes one JSONL line per content block, each repeating the request's
    usage; early lines carry a partial output_tokens count.
    """
    rows: dict[str, dict] = {}
    invalid = 0
    for item in items:
        if not isinstance(item, dict) or not item.get("request_id"):
            invalid += 1
            continue
        row = UsageRecord.row_from_json(item)
        kept = rows.get(row["request_id"])
        if kept is None:
            rows[row["request_id"]] = row
            continue
        first_seen = min(kept["timestamp"], row["timestamp"])
        if row["output_tokens"] > kept["output_tokens"]:
            kept = rows[row["request_id"]] = row
        kept["timestamp"] = first_seen
    return rows, invalid


def insert_usage_records(items: list) -> dict:
    """Upsert one row per request and return counts. A stored request only changes when its output grows."""
    rows, invalid = _collapse_by_request(items)
    if invalid:
        logger.warning("insert_usage_records: skipped %d records without a request_id", invalid)
    counts = {"inserted": 0, "updated": 0, "skipped": 0, "invalid": invalid}
    if not rows:
        return counts

    upsert = sqlite_insert(UsageRecord)
    upsert = upsert.on_conflict_do_update(
        index_elements=["request_id"],
        set_={field: upsert.excluded[field] for field in _USAGE_FIELDS},
        where=upsert.excluded.output_tokens > UsageRecord.output_tokens,
    )
    with session_scope() as session:
        stored = select(UsageRecord.request_id, UsageRecord.output_tokens).where(
            UsageRecord.request_id.in_(rows)
        )
        stored_output = dict(session.execute(stored).tuples().all())
        session.execute(upsert, list(rows.values()))

    for request_id, row in rows.items():
        if request_id not in stored_output:
            counts["inserted"] += 1
        elif row["output_tokens"] > stored_output[request_id]:
            counts["updated"] += 1
        else:
            counts["skipped"] += 1
    return counts
