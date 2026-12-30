"""Read usage history from the DB, grouped in SQL and priced.

Grouping in SQL turns ~100K requests into ~10K rows, so one query can cover all of history.
That still takes about a second on the Pi, so `load_history` reuses the result until a record changes.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC
from datetime import datetime
from enum import IntEnum
from functools import cached_property
from zoneinfo import ZoneInfo

from sqlalchemy import func
from sqlalchemy import select
from sqlalchemy.orm import Session

from src.models import UsageRecord
from src.models import naive_utc
from src.models import project_from_cwd
from src.pricing import LONG_PROMPT_TOKENS
from src.pricing import Tokens
from src.pricing import cost_by_category
from src.pricing import rates_for


class Resolution(IntEnum):
    """How many characters of a stored 'YYYY-MM-DD HH:MM:SS' timestamp to group by."""

    HOUR = 13
    MINUTE = 16


@dataclass(frozen=True)
class UsageSlice:
    """Requests that share an hour (or minute), session, project, model and skill."""

    start: datetime
    session_id: str
    project: str
    model: str
    skill: str | None
    long_prompt: bool
    requests: int
    tokens: Tokens

    @cached_property
    def usd_by_category(self) -> dict[str, float]:
        return cost_by_category(self.model, self.tokens, self.long_prompt)

    @cached_property
    def usd(self) -> float:
        return sum(self.usd_by_category.values())


def load_usage(
    db: Session, resolution: Resolution, tz: ZoneInfo, since: datetime | None = None
) -> list[UsageSlice]:
    """All usage, or usage from `since`, with each slice's `start` in `tz`."""
    prompt_tokens = (
        UsageRecord.input_tokens + UsageRecord.cache_creation_tokens + UsageRecord.cache_read_tokens
    )
    keys = (
        func.substr(UsageRecord.timestamp, 1, int(resolution)).label("start"),
        UsageRecord.session_id,
        UsageRecord.cwd,
        UsageRecord.model,
        UsageRecord.attribution_skill,
        (prompt_tokens > LONG_PROMPT_TOKENS).label("long_prompt"),
    )
    query = select(
        *keys,
        func.count().label("requests"),
        func.sum(UsageRecord.input_tokens).label("input"),
        func.sum(UsageRecord.output_tokens).label("output"),
        func.sum(UsageRecord.cache_creation_tokens).label("cache_write"),
        func.sum(UsageRecord.ephemeral_1h_tokens).label("cache_write_1h"),
        func.sum(UsageRecord.cache_read_tokens).label("cache_read"),
    ).group_by(*(key.name for key in keys))
    if since is not None:
        query = query.where(UsageRecord.timestamp >= naive_utc(since))

    return [
        UsageSlice(
            start=datetime.fromisoformat(row.start).replace(tzinfo=UTC).astimezone(tz),
            session_id=row.session_id,
            project=project_from_cwd(row.cwd),
            model=row.model,
            skill=row.attribution_skill,
            long_prompt=row.long_prompt,
            requests=row.requests,
            tokens=Tokens(row.input, row.output, row.cache_write, row.cache_write_1h, row.cache_read),
        )
        for row in db.execute(query)
    ]


_history: tuple[tuple, list[UsageSlice]] | None = None


def load_history(db: Session, tz: ZoneInfo) -> list[UsageSlice]:
    """All usage by hour, reused while nothing has been written.

    Every write adds a record or raises one's `output_tokens` (see `ingest.py`), so the count and
    the total output identify the stored data, whichever process wrote it.
    """
    global _history
    count, output = db.execute(select(func.count(), func.sum(UsageRecord.output_tokens))).one()
    key = (tz.key, count, output)
    cached = _history
    if cached is None or cached[0] != key:
        cached = _history = (key, load_usage(db, Resolution.HOUR, tz))
    return cached[1]


def unpriced_models(slices: Iterable[UsageSlice]) -> list[str]:
    """Models that used tokens but have no price, so their cost counts as 0."""
    return sorted({s.model for s in slices if s.tokens.total and rates_for(s.model) is None})
