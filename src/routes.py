"""HTTP routes.

GET  /status               liveness check
POST /api/records          upsert a batch of JSONL lines as one row per request (idempotent by request_id)
POST /api/quota_snapshots  store a batch of polled quota readings (idempotent by window_type+timestamp)
GET  /api/analytics        chart data for one period
"""

import logging
from datetime import datetime
from datetime import timedelta
from urllib.parse import unquote
from zoneinfo import ZoneInfo
from zoneinfo import ZoneInfoNotFoundError

from flask import Blueprint
from flask import jsonify
from flask import request

from src.analytics import MONTH_DAYS
from src.analytics import WEEK_DAYS
from src.analytics import Period
from src.analytics import compute_analytics
from src.analytics import days_back
from src.analytics import midnight
from src.baseline import baseline_hours
from src.database import session_scope
from src.ingest import insert_usage_records
from src.models import QuotaSnapshot
from src.models import parse_timestamp
from src.quota import percent_by_hour
from src.quota import quota_history
from src.quota import store_quota_snapshots
from src.telemetry import metrics
from src.usage import Resolution
from src.usage import load_history
from src.usage import load_usage

SESSION_LENGTH = timedelta(hours=5)

logger = logging.getLogger(__name__)

bp = Blueprint("api", __name__)


def _device() -> str:
    return unquote(request.headers.get("X-Device-Name", "")) or "unknown"


def _json_array(endpoint: str):
    """The POST body as a list, or None if it isn't a JSON array."""
    payload = request.get_json(silent=True)
    if not isinstance(payload, list):
        logger.warning("%s: rejected non-array body (type=%s)", endpoint, type(payload).__name__)
        return None
    return payload


@bp.get("/status")
def health():
    return jsonify({"status": "ok"})


@bp.post("/api/records")
@metrics.timed("duration")
def post_records():
    tags = {"device": _device()}
    payload = _json_array("POST /api/records")
    if payload is None:
        metrics.increment("payload_rejected", tags={**tags, "reason": "not_array"})
        return jsonify({"error": "expected a JSON array of records"}), 400

    counts = insert_usage_records(payload)
    invalid = counts.pop("invalid")
    logger.debug("POST /api/records: inserted=%d skipped=%d", counts["inserted"], counts["skipped"])
    metrics.increment("records_inserted", counts["inserted"], tags=tags)
    metrics.increment("records_skipped", counts["skipped"], tags=tags)
    if invalid:
        metrics.increment("payload_rejected", invalid, tags={**tags, "reason": "missing_request_id"})
    return jsonify(counts)


@bp.post("/api/quota_snapshots")
@metrics.timed("duration")
def post_quota_snapshots():
    tags = {"device": _device()}
    metrics.increment("received", tags=tags)
    payload = _json_array("POST /api/quota_snapshots")
    if payload is None:
        metrics.increment("payload_rejected", tags={**tags, "reason": "not_array"})
        return jsonify({"error": "expected a JSON array of records"}), 400

    rows = []
    for item in payload:
        if not isinstance(item, dict) or not item.get("window_type") or not item.get("timestamp"):
            logger.warning("POST /api/quota_snapshots: skipping record missing window_type/timestamp")
            metrics.increment("payload_rejected", tags={**tags, "reason": "missing_field"})
            continue
        try:
            rows.append(QuotaSnapshot.row_from_json(item))
        except ValueError:
            logger.warning("POST /api/quota_snapshots: skipping record with invalid timestamp")
            metrics.increment("payload_rejected", tags={**tags, "reason": "invalid_timestamp"})

    inserted = store_quota_snapshots(rows)
    metrics.increment("quota_snapshots_inserted", inserted, tags=tags)
    return jsonify({"inserted": inserted, "skipped": len(rows) - inserted})


@bp.get("/api/analytics")
@metrics.timed("duration")
def get_analytics():
    """Chart data for one period.

    Query params:
        period        "1D", "7D", "30D" or "All"; sets the breakdowns and the per-period series
        tz            IANA time zone that days, months and hours follow, e.g. "Europe/Berlin"
        session_since start of the current 5-hour session (ISO8601); defaults to 5 hours ago
    """
    try:
        period = Period(request.args.get("period", ""))
        tz = ZoneInfo(request.args.get("tz", ""))
        now = datetime.now(tz)
        session_since = (
            parse_timestamp(raw).astimezone(tz)
            if (raw := request.args.get("session_since"))
            else now - SESSION_LENGTH
        )
    except (ValueError, ZoneInfoNotFoundError, OSError) as exc:
        return jsonify({"error": f"invalid parameter: {exc}"}), 400

    with session_scope() as db:
        last_24h = now - timedelta(hours=24)
        past_hours = baseline_hours(midnight(now))
        result = compute_analytics(
            history=load_history(db, tz),
            last_24h=load_usage(db, Resolution.MINUTE, tz, since=last_24h),
            period=period,
            now=now,
            session_since=session_since,
            session_percent=percent_by_hour(db, "session", past_hours),
            weekly_percent=percent_by_hour(db, "weekly", past_hours),
        )
        result["session_quota_history"] = quota_history(db, "session", last_24h)
        result["weekly_quota_history"] = quota_history(db, "weekly", days_back(now, WEEK_DAYS))
        result["credit_quota_history"] = quota_history(db, "monthly", days_back(now, MONTH_DAYS))

    if result["unpriced_models"]:
        logger.warning("GET /api/analytics: no price for %s", ", ".join(result["unpriced_models"]))
    return jsonify(result)
