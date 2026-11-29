"""Look up FIT VUT and MUNI course names by abbreviation for /předmět."""

import asyncio
import re
import logging
import time
from dataclasses import dataclass
from html.parser import HTMLParser

import httpx

log = logging.getLogger(__name__)

COURSES_URL = "https://www.fit.vut.cz/study/courses/.cs"
COURSE_CACHE_SECONDS = 24 * 60 * 60
COURSE_RETRY_COOLDOWN_SECONDS = 5 * 60
COURSE_FETCH_TIMEOUT_SECONDS = 30.0
COURSE_MAX_BYTES = 5 * 1024 * 1024


@dataclass(frozen=True)
class CourseCommand:
    abbreviation: str | None = None  # None means "show the usage"


def parse_course_command(text: str) -> CourseCommand | None:
    """Parse normalized "/predmet <ZKRATKA>". Returns None for other commands."""
    words = text.split()
    if not words or words[0].lower() != "/predmet":
        return None
    return CourseCommand(abbreviation=words[1] if len(words) == 2 else None)


class _CourseTableParser(HTMLParser):
    """Collect body rows in table#list without letting nested tables corrupt them."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows: list[list[str]] = []
        self._table_depth = 0
        self._row: list[str] | None = None
        self._cell: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "table":
            if self._table_depth:
                self._table_depth += 1
            elif dict(attrs).get("id") == "list":
                self._table_depth = 1
            return
        if self._table_depth != 1:
            return
        if tag == "tr":
            self._row = []
        elif tag == "td" and self._row is not None:
            self._cell = []
        elif tag == "br" and self._cell is not None:
            self._cell.append(" ")

    def handle_data(self, data: str) -> None:
        # Nested table text belongs to the surrounding cell, not to a new course row.
        if self._cell is not None:
            self._cell.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "table":
            if self._table_depth:
                self._table_depth -= 1
                if not self._table_depth:
                    self._row = None
                    self._cell = None
            return
        if self._table_depth != 1:
            return
        if tag == "td" and self._cell is not None and self._row is not None:
            self._row.append(" ".join("".join(self._cell).split()))
            self._cell = None
        elif tag == "tr" and self._row is not None:
            self.rows.append(self._row)
            self._row = None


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
    """Cache the FIT course list daily, with bounded downloads and stale-on-failure refreshes."""

    def __init__(self, url: str = COURSES_URL, timeout: float = COURSE_FETCH_TIMEOUT_SECONDS):
        self.url = url
        self._http = httpx.AsyncClient(timeout=timeout, follow_redirects=True)
        self._courses: dict[str, tuple[str, ...]] | None = None
        self._fetched_at = 0.0
        self._retry_at = 0.0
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
        # Concurrent lookups share one download or failure, rather than hammering FIT each time.
        async with self._lock:
            if self._courses is not None and time.monotonic() - self._fetched_at < COURSE_CACHE_SECONDS:
                return self._courses
            if time.monotonic() < self._retry_at:
                if self._courses is not None:
                    return self._courses
                raise CourseError("The FIT course list fetch is cooling down after a failure")
            try:
                courses = await self._download()
                if self._courses is not None and len(courses) * 2 < len(self._courses):
                    raise CourseError(
                        f"The FIT course list shrank suspiciously from {len(self._courses)} to {len(courses)} entries"
                    )
            except CourseError as e:
                self._retry_at = time.monotonic() + COURSE_RETRY_COOLDOWN_SECONDS
                if self._courses is not None:
                    log.warning("FIT course list refresh failed; using the stale cache: %s", e)
                    return self._courses
                raise
            self._courses = courses
            self._fetched_at = time.monotonic()
            self._retry_at = 0.0
            return self._courses

    async def _download(self) -> dict[str, tuple[str, ...]]:
        try:
            # The outer deadline covers connection, headers and a slowly streamed body together.
            async with asyncio.timeout(COURSE_FETCH_TIMEOUT_SECONDS):
                async with self._http.stream("GET", self.url) as response:
                    response.raise_for_status()
                    encoding = response.encoding or "utf-8"
                    chunks: list[bytes] = []
                    size = 0
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        if size > COURSE_MAX_BYTES:
                            raise CourseError("The FIT course list exceeded the 5 MiB download limit")
                        chunks.append(chunk)
        except TimeoutError as e:
            raise CourseError("The FIT course list download timed out") from e
        except httpx.HTTPError as e:
            raise CourseError(f"{type(e).__name__}: {e}") from e
        try:
            html = b"".join(chunks).decode(encoding)
        except (UnicodeDecodeError, LookupError) as e:
            raise CourseError("The FIT course list wasn't readable text") from e
        courses = parse_course_html(html)
        if not courses:
            raise CourseError("The FIT course list contained no courses")
        return courses


# --- MUNI -----------------------------------------------------------------------

MUNI_COURSE_URL = "https://is.muni.cz/predmet/{faculty}/{code}"
# The faculty slugs IS MU uses in course URLs.
MUNI_FACULTIES = ("fi", "sci", "phil", "law", "med", "ped", "econ", "fss", "fsps", "pharm")
MUNI_CODE_RE = re.compile(r"[A-Za-z0-9_]{1,20}")
# "FI:IB002 Algoritmy a datové struktury - Informace o předmětu"
MUNI_TITLE_RE = re.compile(r"<title>\s*([^:<]+):(\S+)\s+(.*?)\s+-\s+Informace o předmětu", re.DOTALL)
MUNI_PAGE_MAX_BYTES = 1024 * 1024
MUNI_CACHE_SIZE = 1000
# Each lookup asks every faculty, so lookups take turns.
MUNI_CONCURRENT_LOOKUPS = 2


class MuniCourseClient:
    """Look up MUNI courses by code on IS MU, asking every faculty at once.

    IS MU has no public list, but each faculty's course page has the course name in its title.
    It answers a first visit with a JavaScript challenge and a session cookie; with the cookie,
    the next request gets the page, so each page is tried twice. Answers, including "no such
    course", are cached for a day.
    """

    def __init__(self, timeout: float = COURSE_FETCH_TIMEOUT_SECONDS):
        self._http = httpx.AsyncClient(timeout=timeout, follow_redirects=True)
        self._cache: dict[str, tuple[float, tuple[str, ...] | None]] = {}
        self._slots = asyncio.Semaphore(MUNI_CONCURRENT_LOOKUPS)

    async def close(self) -> None:
        await self._http.aclose()

    async def lookup(self, code: str) -> tuple[str, ...] | None:
        """Every faculty's name for a course code, like "Algoritmy a datové struktury (MUNI FI)", or None."""
        if not MUNI_CODE_RE.fullmatch(code):
            return None  # never put arbitrary text into the URL
        key = code.casefold()
        if (cached := self._cache.get(key)) is not None and time.monotonic() - cached[0] < COURSE_CACHE_SECONDS:
            return cached[1]
        async with self._slots:
            pages = await asyncio.gather(*(self._course(f, code) for f in MUNI_FACULTIES), return_exceptions=True)
        if all(isinstance(p, BaseException) for p in pages):
            raise CourseError(f"IS MU didn't answer for {code}: {pages[0]}")
        names = tuple(p for p in pages if isinstance(p, str)) or None
        self._cache[key] = (time.monotonic(), names)
        while len(self._cache) > MUNI_CACHE_SIZE:
            del self._cache[next(iter(self._cache))]
        return names

    async def _course(self, faculty: str, code: str) -> str | None:
        url = MUNI_COURSE_URL.format(faculty=faculty, code=code)
        for _ in range(2):  # the first answer can be the challenge that sets the cookie
            html = await self._page(url)
            if match := MUNI_TITLE_RE.search(html):
                faculty_label, _code, name = match.groups()
                return f"{' '.join(name.split())} (MUNI {faculty_label.strip()})"
            if "crypto.subtle" not in html:
                return None  # a real page without a course: this faculty doesn't have it
        raise CourseError(f"IS MU kept answering {url} with its challenge")

    async def _page(self, url: str) -> str:
        """The start of a page, or "" when IS MU says it doesn't exist."""
        try:
            async with asyncio.timeout(COURSE_FETCH_TIMEOUT_SECONDS):
                async with self._http.stream("GET", url) as response:
                    if response.status_code == 404:
                        return ""
                    response.raise_for_status()
                    chunks: list[bytes] = []
                    size = 0
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        if size > MUNI_PAGE_MAX_BYTES:
                            break  # the title is near the top
                        chunks.append(chunk)
        except TimeoutError as e:
            raise CourseError(f"{url} timed out") from e
        except httpx.HTTPError as e:
            raise CourseError(f"{url}: {type(e).__name__}: {e}") from e
        return b"".join(chunks).decode(response.encoding or "utf-8", errors="replace")
