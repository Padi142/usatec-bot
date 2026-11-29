"""Look up FIT VUT course names by abbreviation for /předmět."""

import asyncio
import time
from dataclasses import dataclass
from html.parser import HTMLParser

import httpx

from .commands import normalize_command

COURSES_URL = "https://www.fit.vut.cz/study/courses/.cs"
COURSE_CACHE_SECONDS = 24 * 60 * 60


@dataclass(frozen=True)
class CourseCommand:
    abbreviation: str | None = None  # None means "show the usage"


def parse_course_command(text: str) -> CourseCommand | None:
    """Parse "/předmět <ZKRATKA>", also accepting /predmet. None for other commands."""
    words = normalize_command(text).split()
    if not words or words[0] != "/predmet":
        return None
    return CourseCommand(abbreviation=words[1] if len(words) == 2 else None)


class _CourseTableParser(HTMLParser):
    """Collect the cells of body rows in the course list's stable table#list."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows: list[list[str]] = []
        self._in_table = False
        self._row: list[str] | None = None
        self._cell: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "table":
            self._in_table = dict(attrs).get("id") == "list"
            return
        if not self._in_table:
            return
        if tag == "tr":
            self._row = []
        elif tag == "td" and self._row is not None:
            self._cell = []
        elif tag == "br" and self._cell is not None:
            self._cell.append(" ")

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "td" and self._cell is not None and self._row is not None:
            self._row.append(" ".join("".join(self._cell).split()))
            self._cell = None
        elif tag == "tr" and self._row is not None:
            self.rows.append(self._row)
            self._row = None
        elif tag == "table" and self._in_table:
            self._in_table = False
            self._row = None
            self._cell = None


def parse_course_html(html: str) -> dict[str, tuple[str, ...]]:
    """Return casefolded abbreviations mapped to distinct course names in source order."""
    parser = _CourseTableParser()
    parser.feed(html)
    courses: dict[str, list[str]] = {}
    for row in parser.rows:
        if len(row) < 2:
            continue
        name, abbreviation = row[:2]
        if not name or not abbreviation:
            continue
        names = courses.setdefault(abbreviation.casefold(), [])
        if name not in names:
            names.append(name)
    return {abbreviation: tuple(names) for abbreviation, names in courses.items()}


class CourseError(Exception):
    pass


class CourseClient:
    """Fetch and parse the FIT course list, refreshing a successful response at most daily."""

    def __init__(self, url: str = COURSES_URL, timeout: float = 20):
        self.url = url
        self._http = httpx.AsyncClient(timeout=timeout, follow_redirects=True)
        self._courses: dict[str, tuple[str, ...]] | None = None
        self._fetched_at = 0.0
        self._lock = asyncio.Lock()

    async def close(self) -> None:
        await self._http.aclose()

    async def lookup(self, abbreviation: str) -> tuple[str, ...] | None:
        """Return every distinct name for an abbreviation, or None when it isn't listed."""
        courses = await self._course_map()
        return courses.get(abbreviation.casefold())

    async def _course_map(self) -> dict[str, tuple[str, ...]]:
        if self._courses is not None and time.monotonic() - self._fetched_at < COURSE_CACHE_SECONDS:
            return self._courses
        # Concurrent first lookups share one download, rather than scraping once each.
        async with self._lock:
            if self._courses is not None and time.monotonic() - self._fetched_at < COURSE_CACHE_SECONDS:
                return self._courses
            self._courses = await self._download()
            self._fetched_at = time.monotonic()
            return self._courses

    async def _download(self) -> dict[str, tuple[str, ...]]:
        try:
            response = await self._http.get(self.url)
            response.raise_for_status()
        except httpx.HTTPError as e:
            raise CourseError(f"{type(e).__name__}: {e}") from e
        courses = parse_course_html(response.text)
        if not courses:
            raise CourseError("The FIT course list contained no courses")
        return courses
