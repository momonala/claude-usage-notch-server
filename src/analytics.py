"""Turn usage slices into the chart data served by GET /api/analytics.

Days, months and hours follow the caller's time zone, which is the zone of `now` and of every slice.
"""

from collections import defaultdict
from collections.abc import Callable
from collections.abc import Iterable
from datetime import datetime
from datetime import timedelta
from enum import StrEnum

from src.baseline import Position
from src.baseline import average_by
from src.baseline import baseline_days
from src.baseline import baseline_hours
from src.baseline import day_of_week
from src.baseline import hour_of_day
from src.baseline import hour_of_week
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
    session_percent: dict[datetime, float],
    weekly_percent: dict[datetime, float],
) -> dict:
    """`history` is all usage by hour; `last_24h` is by minute, for the 5-hour session.

    The two `percent` arguments hold quota use at each of the baseline's hours.
    """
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
        "hourly_activity": _hourly_activity(history, slots[0], period, now),
        **_series(history, slots, period, now),
        "session_buckets": _token_buckets(last_24h, now - timedelta(hours=24), now, timedelta(minutes=1)),
        "weekly_buckets": _token_buckets(week, days_back(now, WEEK_DAYS), now, timedelta(hours=1)),
        "session_baseline": _window_baseline(
            history, session_percent, hour_of_day, now - timedelta(hours=24), now, buckets_per_hour=60
        ),
        "weekly_baseline": _window_baseline(
            history, weekly_percent, hour_of_week, days_back(now, WEEK_DAYS), now, buckets_per_hour=1
        ),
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


def _series(history: list[UsageSlice], slots: list[datetime], period: Period, now: datetime) -> dict:
    cost: dict[datetime, float] = defaultdict(float)
    session_ids: dict[datetime, set[str]] = defaultdict(set)
    for s in history:
        slot = _slot_of(s.start, period)
        cost[slot] += s.usd
        session_ids[slot].add(s.session_id)
    sessions = {slot: len(ids) for slot, ids in session_ids.items()}

    match period:
        case Period.DAY:
            position, past_slots = hour_of_day, baseline_hours(midnight(now))
        case Period.WEEK | Period.MONTH:
            position, past_slots = day_of_week, baseline_days(midnight(now))
        case Period.ALL:
            position, past_slots = _any_month, slots[1:-1]

    def points(values: dict[datetime, float]) -> list[dict]:
        baseline = average_by(position, values, past_slots)
        return [
            {
                "date": format_timestamp(slot),
                "value": values.get(slot, 0),
                "baseline": baseline.get(position(slot), 0),
            }
            for slot in slots
        ]

    return {"cost_series": points(cost), "session_series": points(sessions)}


def _any_month(_: datetime) -> None:
    """Months are all compared with one average."""


def _hourly_activity(history: list[UsageSlice], start: datetime, period: Period, now: datetime) -> list[dict]:
    """Average requests per hour of day, counting days from the first request when that is later than `start`."""
    selected = _since(history, start)
    first = max(start, min((s.start for s in selected), default=now))
    days = 1 if period is Period.DAY else (now.date() - first.date()).days + 1
    requests = [0] * 24
    for s in selected:
        requests[s.start.hour] += s.requests

    by_hour = _sum_by_hour(history, lambda s: s.requests)
    baseline = average_by(hour_of_day, by_hour, baseline_hours(midnight(now)))
    return [
        {"hour": hour, "value": count / days, "baseline": baseline[hour]}
        for hour, count in enumerate(requests)
    ]


def _sum_by_hour(slices: list[UsageSlice], amount: Callable[[UsageSlice], int]) -> dict[datetime, int]:
    totals: dict[datetime, int] = defaultdict(int)
    for s in slices:
        totals[s.start] += amount(s)
    return totals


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


def _new_tokens(s: UsageSlice) -> int:
    """Tokens without cache reads, which would dwarf the rest."""
    return s.tokens.total - s.tokens.cache_read


def _token_buckets(slices: list[UsageSlice], start: datetime, now: datetime, width: timedelta) -> list[dict]:
    """Tokens per bucket from `start` to `now`."""
    grouped: dict[str, int] = defaultdict(int)
    for s in slices:
        grouped[format_timestamp(s.start)] += _new_tokens(s)
    first = start.replace(second=0, microsecond=0)
    count = int((now - first) / width) + 1
    return [
        {"timestamp": (key := format_timestamp(first + width * i)), "tokens": grouped[key]}
        for i in range(count)
    ]


def _window_baseline(
    history: list[UsageSlice],
    percent: dict[datetime, float],
    position: Position,
    start: datetime,
    now: datetime,
    buckets_per_hour: int,
) -> list[dict]:
    """Normal quota use and tokens per bucket, at each hour from `start` to `now`."""
    past_hours = baseline_hours(midnight(now))
    percent_baseline = average_by(position, percent, past_hours)
    token_baseline = average_by(position, _sum_by_hour(history, _new_tokens), past_hours)
    first = _slot_of(start, Period.DAY)
    count = int((now - first) / timedelta(hours=1)) + 1
    hours = [first + timedelta(hours=h) for h in range(count)]
    return [
        {
            "timestamp": format_timestamp(hour),
            "percent_used": percent_baseline[position(hour)],
            "tokens": token_baseline[position(hour)] / buckets_per_hour,
        }
        for hour in hours
    ]
