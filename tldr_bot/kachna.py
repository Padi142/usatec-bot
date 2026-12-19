"""Tell whether Kachna, the student club at FIT VUT, is open right now, for /kachna."""

import asyncio
import json
import logging
import math
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx

log = logging.getLogger(__name__)

KACHNA_API_URL = "https://su.fit.vut.cz/kachna/api/states"
KACHNA_TIMEOUT_SECONDS = 10.0
KACHNA_CACHE_SECONDS = 60.0
KACHNA_MAX_BYTES = 256 * 1024  # a state is well under 1 KiB

# A date with a time, like 2026-12-20T07:00:00Z. fromisoformat alone would take a bare date too.
TIMESTAMP_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}")

# Every state in Kachna Online's StateType enum (KachnaOnline.Dto/ClubStates/StateType.cs).
STATE_LABELS = {
    "OpenBar": "open (bar)",
    "OpenEvent": "open (public event)",
    "OpenTearoom": "open (tearoom)",
    "OpenAll": "open to everyone",
    "Private": "closed (private event)",
    "Closed": "closed",
}
CLOSED_STATES = frozenset({"Closed", "Private"})


@dataclass(frozen=True)
class KachnaCommand:
    pass


def parse_kachna_command(text: str) -> KachnaCommand | None:
    """Parse normalized "/kachna". Returns None for anything else, including "/kachna" with arguments."""
    return KachnaCommand() if text.split() == ["/kachna"] else None


@dataclass(frozen=True)
class KachnaState:
    """One state of the club. Who set it and its note are left out on purpose: they're never shown."""

    kind: str  # the API's name, like "OpenBar"; unknown names are kept as they are
    start: datetime  # timezone-aware
    planned_end: datetime | None

    @property
    def is_open(self) -> bool:
        """Anything but Closed and Private is open, including states this code doesn't know yet."""
        return self.kind not in CLOSED_STATES

    @property
    def label(self) -> str:
        return STATE_LABELS.get(self.kind, f"open ({self.kind})")


@dataclass(frozen=True)
class KachnaStatus:
    current: KachnaState
    next_opening: KachnaState | None  # only looked up while the club is closed


class KachnaError(Exception):
    pass


# Errors from here on name the problem and the field, never a value: states also hold staff
# names, emails and notes, and the bot logs these errors.


def _timestamp(value: object, field: str) -> datetime:
    if not isinstance(value, str) or not TIMESTAMP_RE.match(value):
        raise KachnaError(f"A Kachna state's {field} isn't a date and time")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise KachnaError(f"A Kachna state's {field} isn't a valid date and time") from None
    # Times in the first or last year datetime allows overflow when shown in Prague time.
    if not datetime.min.year < parsed.year < datetime.max.year:
        raise KachnaError(f"A Kachna state's {field} is out of range")
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)  # the API speaks UTC


def parse_state(data: object) -> KachnaState:
    """Read a state object from the API. Raises KachnaError when it's malformed."""
    if not isinstance(data, dict):
        raise KachnaError("A Kachna state wasn't a JSON object")
    kind = data.get("state")
    if not isinstance(kind, str) or not kind:
        raise KachnaError("A Kachna state had no state name")
    end = data.get("plannedEnd")
    return KachnaState(kind, _timestamp(data.get("start"), "start"), None if end is None else _timestamp(end, "plannedEnd"))


def _following_state(data: object) -> KachnaState | None:
    """The state planned after the current one, when /current includes a readable one."""
    following = data.get("followingState") if isinstance(data, dict) else None
    if following is None:
        return None
    try:
        return parse_state(following)
    except KachnaError as e:
        log.warning("Ignoring Kachna's followingState, asking /next instead: %s", e)
        return None


def _is_upcoming(state: KachnaState, now: datetime) -> bool:
    """Whether a state is an opening that hasn't ended yet."""
    return state.is_open and (state.planned_end is None or state.planned_end > now)


def _utc_now() -> datetime:
    return datetime.now(UTC)


class KachnaClient:
    """Ask the Kachna Online API for the club's state, caching the answer for a minute.

    `clock` is the current time, which decides when a cached answer has gone out of date.
    """

    def __init__(
        self,
        url: str = KACHNA_API_URL,
        timeout: float = KACHNA_TIMEOUT_SECONDS,
        clock: Callable[[], datetime] = _utc_now,
    ):
        self.url = url
        self._timeout = timeout
        self._clock = clock
        # No redirects: httpx would read a redirect's whole body before following it. Uncompressed,
        # so the size cap counts what's really in memory, not a small gzip that expands past it.
        self._http = httpx.AsyncClient(timeout=timeout, headers={"Accept-Encoding": "identity"})
        self._cached: tuple[float, datetime, KachnaStatus] | None = None  # (monotonic expiry, fetched at, status)
        self._fetch: asyncio.Task[KachnaStatus] | None = None

    async def close(self) -> None:
        await self._http.aclose()

    async def status(self) -> KachnaStatus:
        """The current state and, while closed, the next opening. Raises KachnaError."""
        # A second round when the club opened or closed while the request was out: the answer
        # can then be from before the change. The second request starts after it, so it's current.
        for _ in range(2):
            if (cached := self._fresh()) is not None:
                return cached
            # A burst of /kachna shares one request, and one failure.
            if self._fetch is None or self._fetch.done():
                self._fetch = asyncio.create_task(self._download())
            status = await asyncio.shield(self._fetch)
        return status

    def _fresh(self) -> KachnaStatus | None:
        """The cached status, unless it's a minute old or the club has opened or closed since."""
        if self._cached is None:
            return None
        expires, fetched_at, status = self._cached
        upcoming = status.next_opening
        changes = (status.current.planned_end, upcoming.start if upcoming else None)
        now = self._clock()
        # Only changes since the fetch count, so a state running past its planned end stays cached.
        if time.monotonic() >= expires or any(t is not None and fetched_at < t <= now for t in changes):
            return None
        return status

    async def _download(self) -> KachnaStatus:
        fetched_at = self._clock()
        try:
            # One deadline for both requests, so a reply never waits much longer than this.
            async with asyncio.timeout(self._timeout):
                status = await self._status(fetched_at)
        except TimeoutError as e:
            raise KachnaError("The Kachna API timed out") from e
        self._cached = (time.monotonic() + KACHNA_CACHE_SECONDS, fetched_at, status)
        return status

    async def _status(self, now: datetime) -> KachnaStatus:
        data = await self._get("current")
        current = parse_state(data)
        if current.is_open:
            return KachnaStatus(current, None)
        upcoming = _following_state(data)
        if upcoming is None or not _is_upcoming(upcoming, now):
            # /next answers 404 when nothing is planned, and skips private events for anonymous callers.
            planned = await self._get("next")
            upcoming = None if planned is None else parse_state(planned)
        return KachnaStatus(current, upcoming if upcoming is not None and _is_upcoming(upcoming, now) else None)

    async def _get(self, path: str) -> object:
        """The JSON at an API path, or None when it answers 404. Reads at most KACHNA_MAX_BYTES."""
        try:
            async with self._http.stream("GET", f"{self.url}/{path}") as response:
                if response.status_code == 404:
                    return None
                if not response.is_success:
                    raise KachnaError(f"The Kachna API answered {response.status_code} for /{path}")
                if response.headers.get("content-encoding", "identity").strip().lower() not in ("", "identity"):
                    raise KachnaError(f"The Kachna API sent /{path} compressed, though it was asked not to")
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(body) + len(chunk) > KACHNA_MAX_BYTES:
                        raise KachnaError(f"The Kachna API's answer for /{path} was over {KACHNA_MAX_BYTES} bytes")
                    body += chunk
        except httpx.HTTPError as e:
            raise KachnaError(f"{type(e).__name__}: {e}") from e
        try:
            return json.loads(body)
        except (ValueError, RecursionError):  # RecursionError: JSON nested too deep
            raise KachnaError(f"The Kachna API sent invalid JSON for /{path}") from None


def _clock(moment: datetime, now: datetime) -> str:
    return f"{moment.astimezone(now.tzinfo):%H:%M}"


def _duration(delta: timedelta) -> str:
    """Like "1 h 20 min", rounded up to whole minutes. Only for positive durations."""
    hours, minutes = divmod(math.ceil(delta.total_seconds() / 60), 60)
    return " ".join(part for part in (f"{hours} h" if hours else "", f"{minutes} min" if minutes else "") if part)


def _hours(state: KachnaState, now: datetime) -> str:
    start = _clock(state.start, now)
    return f"from {start}" if state.planned_end is None else f"{start}–{_clock(state.planned_end, now)}"


def format_kachna(status: KachnaStatus, now: datetime) -> str:
    """The /kachna reply. Times are shown in now's time zone, so pass a Prague-local now."""
    current = status.current
    if current.is_open:
        if current.planned_end is None:
            return f"Kachna is {current.label} since {_clock(current.start, now)}."
        # In UTC: Python subtracts two times in the same zone as wall clock times, ignoring DST changes.
        left = current.planned_end.astimezone(UTC) - now.astimezone(UTC)
        closes = f", closes in {_duration(left)}" if left > timedelta(0) else ""
        return f"Kachna is {current.label}, {_hours(current, now)}{closes}."

    private = current.kind == "Private"
    closed = "Kachna is closed to the public (private event)" if private else "Kachna is closed"
    public = "public " if private else ""
    upcoming = status.next_opening
    if upcoming is None:
        return f"{closed}, and no {public}opening is planned."
    day = upcoming.start.astimezone(now.tzinfo)
    return f"{closed}. Next {public}opening: {day:%a} {day.day} {day:%b}, {_hours(upcoming, now)}, {upcoming.label}."
