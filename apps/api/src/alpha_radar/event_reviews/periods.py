from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from datetime import date as Date
from typing import Literal
from zoneinfo import ZoneInfo

Period = Literal["daily", "weekly", "monthly"]
LOCAL = ZoneInfo("Asia/Kuala_Lumpur")


def midnight(day: date) -> datetime:
    return datetime.combine(day, time(), LOCAL).astimezone(UTC)


def month_after(day: date) -> date:
    return date(day.year + (day.month == 12), day.month % 12 + 1, 1)


def month_before(day: date) -> date:
    return date(day.year - (day.month == 1), (day.month - 2) % 12 + 1, 1)


@dataclass(frozen=True, slots=True)
class Window:
    start: datetime
    end: datetime
    cutoff: datetime
    date: Date
    previous_date: Date
    next_date: Date


def window(period: Period, day: date, now: datetime) -> Window:
    if period == "daily":
        first, previous, after = day, day - timedelta(days=1), day + timedelta(days=1)
    elif period == "weekly":
        first = day - timedelta(days=day.weekday())
        previous, after = first - timedelta(days=7), first + timedelta(days=7)
    else:
        first = day.replace(day=1)
        previous, after = month_before(first), month_after(first)
    start, end = midnight(first), midnight(after)
    return Window(start, end, min(now, end), first, previous, after)


def comparable(window_: Window, previous: Window) -> Window | None:
    if window_.cutoff == window_.end:
        return previous
    elapsed = window_.cutoff - window_.start
    if elapsed > previous.end - previous.start:
        return None
    return Window(
        previous.start,
        previous.end,
        previous.start + elapsed,
        previous.date,
        previous.previous_date,
        previous.next_date,
    )


def days_in(window_: Window) -> list[date]:
    end = window_.cutoff.astimezone(LOCAL)
    last = end.date()
    if window_.cutoff == midnight(last):
        last -= timedelta(days=1)
    return [window_.date + timedelta(days=i) for i in range((last - window_.date).days + 1)]
