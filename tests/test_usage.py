from zoneinfo import ZoneInfo

from src.database import session_scope
from src.ingest import insert_usage_records
from src.usage import UsageSlice
from src.usage import load_history
from tests.test_routes import _record

BERLIN = ZoneInfo("Europe/Berlin")


def _history(tz: ZoneInfo = BERLIN) -> list[UsageSlice]:
    with session_scope() as db:
        return load_history(db, tz)


def test_history_is_reused_until_a_record_is_added_or_grows():
    insert_usage_records([_record("a", "2026-06-11T12:00:00Z", output_tokens=5)])
    first = _history()
    assert _history() is first

    insert_usage_records([_record("a", "2026-06-11T12:00:00Z", output_tokens=9)])
    assert [s.tokens.output for s in _history()] == [9]

    insert_usage_records([_record("b", "2026-06-11T15:00:00Z", output_tokens=0)])
    assert len(_history()) == 2


def test_history_follows_the_requested_time_zone():
    insert_usage_records([_record("a", "2026-06-11T12:00:00Z")])
    assert [_history(tz)[0].start.hour for tz in (BERLIN, ZoneInfo("Asia/Tokyo"))] == [14, 21]
