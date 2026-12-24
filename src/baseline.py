"""What usage normally looks like: the faint line behind each chart.

A point's baseline is the average for the same hour of day, weekday, or hour of the week over the
last four full weeks. Today is left out, because a part-finished day would pull the average down.
"""

from collections import defaultdict
from collections.abc import Callable
from collections.abc import Hashable
from collections.abc import Iterable
from collections.abc import Mapping
from datetime import datetime
from datetime import timedelta
from statistics import fmean

BASELINE_DAYS = 28

Position = Callable[[datetime], Hashable]


def hour_of_day(at: datetime) -> int:
    return at.hour


def day_of_week(at: datetime) -> int:
    return at.weekday()


def hour_of_week(at: datetime) -> tuple[int, int]:
    return at.weekday(), at.hour


def baseline_days(today: datetime) -> list[datetime]:
    """Midnights of the baseline's days, given today's midnight."""
    return [today - timedelta(days=d) for d in range(BASELINE_DAYS, 0, -1)]


def baseline_hours(today: datetime) -> list[datetime]:
    return [day + timedelta(hours=h) for day in baseline_days(today) for h in range(24)]


def average_by(
    position: Position, values: Mapping[datetime, float], slots: Iterable[datetime]
) -> dict[Hashable, float]:
    """Mean value per position over `slots`; a slot without a value counts as zero."""
    grouped: dict[Hashable, list[float]] = defaultdict(list)
    for slot in slots:
        grouped[position(slot)].append(values.get(slot, 0))
    return {key: fmean(group) for key, group in grouped.items()}
