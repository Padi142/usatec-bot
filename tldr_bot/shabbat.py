"""When Shabbat starts and ends in Prague, for the weekly announcements.

Everything here is pure: callers pass `now`, so tests can pick any moment.
"""

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Literal
from zoneinfo import ZoneInfo

from astral import Observer
from astral.sun import dusk, sunset

PRAGUE = Observer(latitude=50.0755, longitude=14.4378)
PRAGUE_TZ = ZoneInfo("Europe/Prague")

CANDLE_LIGHTING_BEFORE_SUNSET = timedelta(minutes=18)
NIGHTFALL_DEPRESSION = 8.5  # degrees below the horizon
# An event this far in the past isn't announced any more: a post hours late would be confusing.
MAX_LATENESS = timedelta(minutes=30)

FRIDAY = 4  # date.weekday()


def prague_sunset(day: date) -> datetime:
    """Sunset in Prague on that day, in UTC."""
    return sunset(PRAGUE, day, tzinfo=PRAGUE_TZ).astimezone(timezone.utc)


@dataclass(frozen=True)
class Shabbat:
    """One week's Shabbat, from Friday candle lighting to Saturday nightfall. Both in UTC."""

    start: datetime
    end: datetime

    @classmethod
    def of(cls, friday: date) -> "Shabbat":
        saturday = friday + timedelta(days=1)
        return cls(
            start=prague_sunset(friday) - CANDLE_LIGHTING_BEFORE_SUNSET,
            end=dusk(PRAGUE, saturday, depression=NIGHTFALL_DEPRESSION, tzinfo=PRAGUE_TZ).astimezone(timezone.utc),
        )


@dataclass(frozen=True)
class ShabbatEvent:
    shabbat: Shabbat
    kind: Literal["start", "end"]

    @property
    def at(self) -> datetime:
        return self.shabbat.start if self.kind == "start" else self.shabbat.end

    @property
    def key(self) -> str:
        """Identifies the event in settings, like "start 2026-12-18".

        The day rather than the exact time, so a recalculation that differs by a few seconds
        (a newer astral, say) still recognizes an event that was already announced.
        """
        return f"{self.kind} {self.at.astimezone(PRAGUE_TZ).date().isoformat()}"

    @property
    def message(self) -> str:
        if self.kind == "start":
            ends = self.shabbat.end.astimezone(PRAGUE_TZ)
            return f"🕯️ Shabbat begins. Shabbat shalom! It ends tomorrow at {ends:%H:%M}."
        return "✨ Shabbat is over. Shavua tov!"


def events_from(now: datetime) -> Iterator[ShabbatEvent]:
    """Every Shabbat start and end in order, from the week of `now`'s latest Friday on."""
    today = now.astimezone(PRAGUE_TZ).date()
    friday = today - timedelta(days=(today.weekday() - FRIDAY) % 7)
    while True:
        shabbat = Shabbat.of(friday)
        yield ShabbatEvent(shabbat, "start")
        yield ShabbatEvent(shabbat, "end")
        friday += timedelta(days=7)


def _announced_through(last_announced: str | None) -> date | None:
    """The day of the last announced event, from its key. None if there's none, or it's unreadable."""
    try:
        return date.fromisoformat(last_announced.split(" ", 1)[1]) if last_announced else None
    except (IndexError, ValueError):
        return None


def next_event(now: datetime, last_announced: str | None) -> ShabbatEvent:
    """The next event to announce: due when its `at` isn't after `now`, otherwise the one to wait for.

    Skips events more than MAX_LATENESS ago, and every event up to the day of `last_announced`'s,
    so a clock set back can't repeat one. Starts and ends never fall on the same day.
    """
    through = _announced_through(last_announced)
    return next(
        e for e in events_from(now)
        if e.at >= now - MAX_LATENESS and (through is None or e.at.astimezone(PRAGUE_TZ).date() > through)
    )
