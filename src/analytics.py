"""Turn usage slices into the chart data served by GET /api/analytics.

Days, months and hours follow the caller's time zone, which is the zone of `now` and of every slice.
"""

from collections import defaultdict
from collections.abc import Callable
from collections.abc import Iterable
from datetime import datetime
from datetime import timedelta
from enum import StrEnum

from src.models import format_timestamp
from src.pricing import CATEGORIES
from src.pricing import model_label
from src.usage import UsageSlice
from src.usage import unpriced_models

WEEK_DAYS = 7
MONTH_DAYS = 30
TOP_ITEMS = 5
TOKEN_LABELS = {
    "input": "Input",
    "output": "Output",
    "cache_write": "Cache write",
    "cache_read": "Cache read",
}


class Period(StrEnum):
    DAY = "1D"
    WEEK = "7D"
    MONTH = "30D"
    ALL = "All"


def midnight(at: datetime) -> datetime:
    return at.replace(hour=0, minute=0, second=0, microsecond=0)


def days_back(now: datetime, days: int) -> datetime:
    """Start of a window covering `days` calendar days, today included."""
    return midnight(now) - timedelta(days=days - 1)


def compute_analytics(
    history: list[UsageSlice],
    last_24h: list[UsageSlice],
    period: Period,
    now: datetime,
    session_since: datetime,
) -> dict:
    """`history` is all usage by hour; `last_24h` is by minute, for the 5-hour session."""
    month = _since(history, days_back(now, MONTH_DAYS))
    week = _since(month, days_back(now, WEEK_DAYS))
    slots = _slots(period, history, now)
    selected = _since(history, slots[0])

    return {
        "costs": {
            "session": _cost(_since(last_24h, session_since)),
            "today": _cost(_since(week, midnight(now))),
            "week": _cost(week),
            "month": _cost(month),
            "lifetime": _cost(history),
        },
        "daily_average": {
            "cost": _cost(month) / MONTH_DAYS,
            "sessions": len({(s.start.date(), s.session_id) for s in month}) / MONTH_DAYS,
        },
        "unpriced_models": unpriced_models(history),
        "cache_hit_rate": _cache_hit_rate(selected),
        "token_types": _token_types(selected),
        "models": _ranked(selected, lambda s: model_label(s.model)),
        "projects": _ranked(selected, lambda s: s.project),
        "skills": _ranked(selected, lambda s: s.skill),
        "hourly_activity": _hourly_activity(selected, slots[0], now),
        **_series(selected, slots, period),
        "session_buckets": _token_buckets(last_24h, now - timedelta(hours=24), now, timedelta(minutes=1)),
        "weekly_buckets": _token_buckets(week, days_back(now, WEEK_DAYS), now, timedelta(hours=1)),
    }


def _since(slices: Iterable[UsageSlice], start: datetime) -> list[UsageSlice]:
    return [s for s in slices if s.start >= start]


def _cost(slices: Iterable[UsageSlice]) -> float:
    return sum(s.usd for s in slices)


def _slot_of(at: datetime, period: Period) -> datetime:
    """Start of the hour, day or month that `at` is charted under."""
    match period:
        case Period.DAY:
            return at.replace(minute=0, second=0, microsecond=0)
        case Period.WEEK | Period.MONTH:
            return midnight(at)
        case Period.ALL:
            return midnight(at).replace(day=1)


def _slots(period: Period, history: list[UsageSlice], now: datetime) -> list[datetime]:
    """Every slot the period charts, oldest first, so quiet ones show as zero."""
    last = _slot_of(now, period)
    match period:
        case Period.DAY:
            return [last - timedelta(hours=h) for h in reversed(range(24))]
        case Period.WEEK:
            return [last - timedelta(days=d) for d in reversed(range(WEEK_DAYS))]
        case Period.MONTH:
            return [last - timedelta(days=d) for d in reversed(range(MONTH_DAYS))]
        case Period.ALL:
            slots = [_slot_of(min((s.start for s in history), default=now), period)]
            while slots[-1] < last:
                slots.append(_slot_of(slots[-1] + timedelta(days=31), period))
            return slots


def _series(slices: list[UsageSlice], slots: list[datetime], period: Period) -> dict:
    cost: dict[datetime, float] = defaultdict(float)
    sessions: dict[datetime, set[str]] = defaultdict(set)
    for s in slices:
        slot = _slot_of(s.start, period)
        cost[slot] += s.usd
        sessions[slot].add(s.session_id)
    return {
        "cost_series": [{"date": format_timestamp(slot), "value": cost[slot]} for slot in slots],
        "session_series": [{"date": format_timestamp(slot), "value": len(sessions[slot])} for slot in slots],
    }


def _hourly_activity(slices: list[UsageSlice], start: datetime, now: datetime) -> list[dict]:
    """Average requests per hour of day, counting days from the first request when that is later than `start`."""
    first = max(start, min((s.start for s in slices), default=now))
    days = (now.date() - first.date()).days + 1
    requests = [0] * 24
    for s in slices:
        requests[s.start.hour] += s.requests
    return [{"hour": hour, "value": count / days} for hour, count in enumerate(requests)]


def _cache_hit_rate(slices: list[UsageSlice]) -> float:
    read = sum(s.tokens.cache_read for s in slices)
    prompt = read + sum(s.tokens.input + s.tokens.cache_write for s in slices)
    return read / prompt if prompt else 0.0


def _token_types(slices: list[UsageSlice]) -> list[dict]:
    total = _cost(slices)
    rows = []
    for category in CATEGORIES:
        cost = sum(s.usd_by_category[category] for s in slices)
        rows.append(
            {
                "label": TOKEN_LABELS[category],
                "tokens": sum(s.tokens.by_category()[category] for s in slices),
                "cost": cost,
                "fraction": cost / total if total else 0.0,
            }
        )
    return rows


def _ranked(slices: list[UsageSlice], label_of: Callable[[UsageSlice], str | None]) -> list[dict]:
    """The most expensive groups, each as a share of the period's whole cost."""
    total = _cost(slices)
    cost: dict[str, float] = defaultdict(float)
    tokens: dict[str, int] = defaultdict(int)
    for s in slices:
        if label := label_of(s):
            cost[label] += s.usd
            tokens[label] += s.tokens.total
    top = sorted(cost, key=lambda label: cost[label], reverse=True)[:TOP_ITEMS]
    return [
        {
            "label": label,
            "tokens": tokens[label],
            "cost": cost[label],
            "fraction": cost[label] / total if total else 0.0,
        }
        for label in top
        if tokens[label]
    ]


def _token_buckets(slices: list[UsageSlice], start: datetime, now: datetime, width: timedelta) -> list[dict]:
    """Tokens per bucket from `start` to `now`, without cache reads, which would dwarf the rest."""
    grouped: dict[str, int] = defaultdict(int)
    for s in slices:
        grouped[format_timestamp(s.start)] += s.tokens.total - s.tokens.cache_read
    first = start.replace(second=0, microsecond=0)
    count = int((now - first) / width) + 1
    return [
        {"timestamp": (key := format_timestamp(first + width * i)), "tokens": grouped[key]}
        for i in range(count)
    ]
