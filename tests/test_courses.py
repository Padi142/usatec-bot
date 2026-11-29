import asyncio
from pathlib import Path

import httpx
import pytest

from tldr_bot import courses as courses_module
from tldr_bot.commands import normalize_command
from tldr_bot.courses import (
    COURSE_CACHE_SECONDS,
    COURSE_MAX_BYTES,
    CourseClient,
    Course,
    CourseCommand,
    CourseError,
    MUNI_FACULTIES,
    MuniCourseClient,
    parse_course_command,
    parse_course_html,
)

COURSE_FIXTURE = (Path(__file__).parent / "fixtures" / "fit-courses.html").read_text()
def fit(name: str, page: int) -> Course:
    return Course(name, "FIT VUT", f"https://www.fit.vut.cz/study/course/{page}/.cs")


# A course taught in both semesters keeps the first one's page.
EXPECTED_COURSES = {
    "izp": (fit("Základy programování", 1), fit("Programování & principy systémů", 3)),
    "bpc-sit": (fit("Počítačové sítě", 4),),
    "ipk": (fit("Projektování počítačových systémů", 5),),
}


@pytest.mark.parametrize(
    "text, expected",
    [
        ("/PŘEDMĚT IZP", "/predmet IZP"),
        ("  /ŘEACT ADD 🐈 Kočky", "  /react ADD 🐈 Kočky"),
        ("/PRÖMPT GLM Žádost\nDalší řádek", "/prompt GLM Žádost\nDalší řádek"),
        ("hello /předmět", "hello /předmět"),
        ("", ""),
    ],
)
def test_normalize_command_only_changes_the_command_word(text, expected):
    assert normalize_command(text) == expected


@pytest.mark.parametrize(
    "text, expected",
    [
        ("/predmet IZP", CourseCommand("IZP")),
        ("/PREDMET izp", CourseCommand("izp")),
        ("/predmet", CourseCommand()),
        ("/predmet IZP extra", CourseCommand()),
        ("/predmetx IZP", None),
        ("předmět IZP", None),
    ],
)
def test_parse_course_command(text, expected):
    assert parse_course_command(text) == expected


def test_parse_course_html():
    assert parse_course_html(COURSE_FIXTURE) == EXPECTED_COURSES


def test_nested_tables_do_not_corrupt_course_rows():
    nested_fixture = COURSE_FIXTURE.replace(
        "      </tbody>",
        """<tr><td><table id="list"><tr><td>Nested text</td><td>NESTED</td></tr></table></td></tr>
      </tbody>""",
    )
    assert parse_course_html(nested_fixture) == EXPECTED_COURSES


async def test_course_client_caches_case_insensitively_and_refreshes_after_a_day():
    calls = 0

    def handler(request: httpx.Request):
        nonlocal calls
        calls += 1
        html = COURSE_FIXTURE if calls == 1 else COURSE_FIXTURE.replace("Základy programování", "Nový název")
        return httpx.Response(200, text=html)

    client = CourseClient()
    client._http._transport = httpx.MockTransport(handler)
    try:
        assert await client.lookup("iZp") == EXPECTED_COURSES["izp"]
        assert await client.lookup("IZP") == EXPECTED_COURSES["izp"]
        assert calls == 1

        client._fetched_at -= COURSE_CACHE_SECONDS + 1
        assert [c.name for c in await client.lookup("IZP")] == ["Nový název", "Programování & principy systémů"]
        assert calls == 2
    finally:
        await client.close()


async def test_concurrent_lookups_share_the_first_download():
    calls = 0

    def handler(request: httpx.Request):
        nonlocal calls
        calls += 1
        return httpx.Response(200, text=COURSE_FIXTURE)

    client = CourseClient()
    client._http._transport = httpx.MockTransport(handler)
    try:
        assert await asyncio.gather(client.lookup("IZP"), client.lookup("BPC-SIT")) == [
            EXPECTED_COURSES["izp"],
            EXPECTED_COURSES["bpc-sit"],
        ]
        assert calls == 1
    finally:
        await client.close()


async def test_ten_concurrent_lookups_share_a_failed_fetch_and_its_cooldown():
    calls = 0

    def handler(request: httpx.Request):
        nonlocal calls
        calls += 1
        raise httpx.ConnectError("down", request=request)

    client = CourseClient()
    client._http._transport = httpx.MockTransport(handler)
    try:
        results = await asyncio.gather(*(client.lookup("IZP") for _ in range(10)), return_exceptions=True)
        assert len(results) == 10 and all(isinstance(result, CourseError) for result in results)
        assert calls == 1
        with pytest.raises(CourseError, match="cooling down"):
            await client.lookup("IZP")
        assert calls == 1
    finally:
        await client.close()


async def test_expired_cache_is_served_after_a_failed_refresh_and_during_cooldown():
    calls = 0
    down = False

    def handler(request: httpx.Request):
        nonlocal calls
        calls += 1
        if down:
            raise httpx.ConnectError("down", request=request)
        return httpx.Response(200, text=COURSE_FIXTURE)

    client = CourseClient()
    client._http._transport = httpx.MockTransport(handler)
    try:
        original = await client.lookup("IZP")
        down = True
        client._fetched_at -= COURSE_CACHE_SECONDS + 1
        assert await client.lookup("IZP") == original
        assert await client.lookup("BPC-SIT") == EXPECTED_COURSES["bpc-sit"]
        assert calls == 2
    finally:
        await client.close()


async def test_suspiciously_small_refresh_is_rejected_in_favor_of_the_old_cache():
    calls = 0

    def handler(request: httpx.Request):
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(200, text=COURSE_FIXTURE)
        return httpx.Response(200, text='<table id="list"><tr><td>Počítačové sítě</td><td>BPC-SIT</td></tr></table>')

    client = CourseClient()
    client._http._transport = httpx.MockTransport(handler)
    try:
        await client.lookup("IZP")
        client._fetched_at -= COURSE_CACHE_SECONDS + 1
        assert await client.lookup("IZP") == EXPECTED_COURSES["izp"]
        assert client._courses == EXPECTED_COURSES
        assert calls == 2
    finally:
        await client.close()


async def test_course_client_rejects_a_page_without_course_rows():
    client = CourseClient()
    client._http._transport = httpx.MockTransport(lambda request: httpx.Response(200, text="<p>changed</p>"))
    try:
        with pytest.raises(CourseError, match="no courses"):
            await client.lookup("IZP")
    finally:
        await client.close()


async def test_course_download_is_bounded_by_its_total_timeout(monkeypatch):
    async def handler(request: httpx.Request):
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    monkeypatch.setattr(courses_module, "COURSE_FETCH_TIMEOUT_SECONDS", 0)
    client = CourseClient()
    client._http._transport = httpx.MockTransport(handler)
    try:
        with pytest.raises(CourseError, match="timed out"):
            await client.lookup("IZP")
    finally:
        await client.close()


async def test_course_download_has_a_byte_cap():
    client = CourseClient()
    client._http._transport = httpx.MockTransport(
        lambda request: httpx.Response(200, content=b"x" * (COURSE_MAX_BYTES + 1))
    )
    try:
        with pytest.raises(CourseError, match="5 MiB"):
            await client.lookup("IZP")
    finally:
        await client.close()


# --- MUNI ------------------------------------------------------------------------

MUNI_CHALLENGE = "<html><head><title></title><script>crypto.subtle.digest()</script></head></html>"


def muni_client(handler) -> MuniCourseClient:
    client = MuniCourseClient()
    client._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return client


def muni_page(faculty: str, code: str, name: str) -> httpx.Response:
    return httpx.Response(200, text=f"<html><head><title>{faculty}:{code} {name} - Informace o předmětu</title>")


async def test_muni_asks_every_faculty_and_gets_past_the_challenge():
    seen: dict[str, int] = {}

    def handler(request: httpx.Request):
        seen[request.url.path] = seen.get(request.url.path, 0) + 1
        if request.url.path == "/predmet/fi/IB002":
            # The first visit only gets the challenge, as without IS MU's cookie.
            return httpx.Response(200, text=MUNI_CHALLENGE) if seen[request.url.path] == 1 else (
                muni_page("FI", "IB002", "Algoritmy a\n datové struktury")
            )
        if request.url.path == "/predmet/sci/IB002":
            return muni_page("PřF", "IB002", "Něco jiného")
        return httpx.Response(404)

    client = muni_client(handler)
    assert await client.lookup("IB002") == (
        Course("Algoritmy a datové struktury", "MUNI FI", "https://is.muni.cz/predmet/fi/IB002"),
        Course("Něco jiného", "MUNI PřF", "https://is.muni.cz/predmet/sci/IB002"),
    )
    assert {path.split("/")[2] for path in seen} == set(MUNI_FACULTIES)
    # Cached, including for another spelling.
    assert await client.lookup("ib002") is not None
    assert seen["/predmet/fi/IB002"] == 2


async def test_muni_unknown_codes_and_unsafe_input():
    requests = []

    def handler(request: httpx.Request):
        requests.append(request)
        return httpx.Response(404)

    client = muni_client(handler)
    assert await client.lookup("NOPE1") is None
    assert len(requests) == len(MUNI_FACULTIES)
    for unsafe in ("../x", "a/b", "IB002?x=1", "X" * 21, "ÍB002"):
        assert await client.lookup(unsafe) is None
    assert len(requests) == len(MUNI_FACULTIES)


async def test_muni_failure_raises_and_isnt_cached():
    calls = 0

    def handler(request: httpx.Request):
        nonlocal calls
        calls += 1
        return httpx.Response(503)

    client = muni_client(handler)
    with pytest.raises(CourseError):
        await client.lookup("IB002")
    with pytest.raises(CourseError):
        await client.lookup("IB002")
    assert calls == 2 * 3 * len(MUNI_FACULTIES)  # three tries each


async def test_muni_partial_failure_shows_what_it_found_but_isnt_cached():
    calls = 0

    def handler(request: httpx.Request):
        nonlocal calls
        calls += 1
        if request.url.path == "/predmet/fi/IB002":
            return muni_page("FI", "IB002", "Algoritmy")
        if request.url.path.startswith("/predmet/sci/"):
            return httpx.Response(503)  # every try
        return httpx.Response(404)

    client = muni_client(handler)
    assert [c.name for c in await client.lookup("IB002")] == ["Algoritmy"]
    # Nothing found, but one faculty failed: that's an error, not "no such course".
    with pytest.raises(CourseError):
        await client.lookup("NOPE1")
    await client.lookup("IB002")
    assert calls == 3 * (len(MUNI_FACULTIES) + 2)  # sci tries three times


async def test_muni_ignores_a_page_for_another_code():
    client = muni_client(lambda request: muni_page("FI", "IB999", "Jiný předmět"))
    assert await client.lookup("IB002") is None


async def test_muni_waiting_lookups_are_bounded_and_share_answers(monkeypatch):
    monkeypatch.setattr(courses_module, "MUNI_MAX_PENDING_LOOKUPS", 2)
    release = asyncio.Event()
    calls = 0

    async def handler(request: httpx.Request):
        nonlocal calls
        calls += 1
        await release.wait()
        return httpx.Response(404)

    client = muni_client(handler)
    lookups = [asyncio.create_task(client.lookup(code)) for code in ("A1", "A1", "A1", "B1", "C1")]
    await asyncio.sleep(0)
    release.set()
    results = await asyncio.gather(*lookups, return_exceptions=True)
    assert results[:4] == [None, None, None, None]
    assert isinstance(results[4], CourseError)
    # The repeated A1s shared the first one's requests.
    assert calls == 2 * len(MUNI_FACULTIES)
