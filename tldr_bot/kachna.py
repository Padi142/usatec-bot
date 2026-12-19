"""Tell whether Kachna, the student club at FIT VUT, is open right now, for /kachna."""

import asyncio
import math
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx

KACHNA_API_URL = "https://su.fit.vut.cz/kachna/api/states"
KACHNA_TIMEOUT_SECONDS = 10.0
KACHNA_CACHE_SECONDS = 60.0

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


def _timestamp(value: object) -> datetime:
    if not isinstance(value, str):
        raise KachnaError(f"A Kachna timestamp wasn't a string: {value!r:.50}")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as e:
        raise KachnaError(f"A Kachna timestamp wasn't ISO 8601: {value!r:.50}") from e
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)  # the API speaks UTC


def parse_state(data: object) -> KachnaState:
    """Read a state object from the API. Raises KachnaError when it's malformed."""
    match data:
        case {"state": str() as kind, "start": start, **rest} if kind:
            end = rest.get("plannedEnd")
            return KachnaState(kind, _timestamp(start), None if end is None else _timestamp(end))
        case _:
            raise KachnaError(f"Not a Kachna state: {data!r:.100}")


def _following_state(data: object) -> KachnaState | None:
    """The state planned right after the current one, when /current includes it."""
    match data:
        case {"followingState": dict() as following}:
            return parse_state(following)
        case _:
            return None


class KachnaClient:
    """Ask the Kachna Online API for the club's state, caching the answer for a minute."""

    def __init__(self, url: str = KACHNA_API_URL, timeout: float = KACHNA_TIMEOUT_SECONDS):
        self.url = url
        self._timeout = timeout
        self._http = httpx.AsyncClient(timeout=timeout, follow_redirects=True)
        self._cached: tuple[float, KachnaStatus] | None = None  # (monotonic expiry, status)
        self._fetch: asyncio.Task[KachnaStatus] | None = None

    async def close(self) -> None:
        await self._http.aclose()

    async def status(self) -> KachnaStatus:
        """The current state and, while closed, the next opening. Raises KachnaError."""
        if self._cached is not None and time.monotonic() < self._cached[0]:
            return self._cached[1]
        # A burst of /kachna shares one request, and one failure.
        if self._fetch is None or self._fetch.done():
            self._fetch = asyncio.create_task(self._download())
        return await asyncio.shield(self._fetch)

    async def _download(self) -> KachnaStatus:
        try:
            # One deadline for both requests, so a reply never waits much longer than this.
            async with asyncio.timeout(self._timeout):
                status = await self._status()
        except TimeoutError as e:
            raise KachnaError("The Kachna API timed out") from e
        self._cached = (time.monotonic() + KACHNA_CACHE_SECONDS, status)
        return status

    async def _status(self) -> KachnaStatus:
        data = await self._get("current")
        current = parse_state(data)
        if current.is_open:
            return KachnaStatus(current, None)
        upcoming = _following_state(data)
        if upcoming is None or not upcoming.is_open:
            # /next answers 404 when nothing is planned, and skips private events for anonymous callers.
            planned = await self._get("next")
            upcoming = None if planned is None else parse_state(planned)
        return KachnaStatus(current, upcoming if upcoming is not None and upcoming.is_open else None)

    async def _get(self, path: str) -> object:
        """The JSON at an API path, or None when it answers 404."""
        try:
            response = await self._http.get(f"{self.url}/{path}")
        except httpx.HTTPError as e:
            raise KachnaError(f"{type(e).__name__}: {e}") from e
        if response.status_code == 404:
            return None
        if response.is_error:
            raise KachnaError(f"The Kachna API answered {response.status_code} for /{path}")
        try:
            return response.json()
        except ValueError as e:
            raise KachnaError(f"The Kachna API sent invalid JSON for /{path}") from e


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
        left = current.planned_end - now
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
