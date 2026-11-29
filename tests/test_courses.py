import asyncio
from pathlib import Path

import httpx
import pytest

from tldr_bot.commands import normalize_command
from tldr_bot.courses import (
    COURSE_CACHE_SECONDS,
    CourseClient,
    CourseCommand,
    CourseError,
    parse_course_command,
    parse_course_html,
)

COURSE_FIXTURE = (Path(__file__).parent / "fixtures" / "fit-courses.html").read_text()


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
        ("/předmět IZP", CourseCommand("IZP")),
        ("/PŘEDMĚT izp", CourseCommand("izp")),
        ("/predmet IZP", CourseCommand("IZP")),
        ("/predmet", CourseCommand()),
        ("/predmet IZP extra", CourseCommand()),
        ("/predmetx IZP", None),
        ("předmět IZP", None),
    ],
)
def test_parse_course_command(text, expected):
    assert parse_course_command(text) == expected


def test_parse_course_html():
    assert parse_course_html(COURSE_FIXTURE) == {
        "izp": ("Základy programování", "Programování & principy systémů"),
        "bpc-sit": ("Počítačové sítě",),
    }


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
        assert await client.lookup("iZp") == ("Základy programování", "Programování & principy systémů")
        assert await client.lookup("IZP") == ("Základy programování", "Programování & principy systémů")
        assert calls == 1

        client._fetched_at -= COURSE_CACHE_SECONDS + 1
        assert await client.lookup("IZP") == ("Nový název", "Programování & principy systémů")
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
            ("Základy programování", "Programování & principy systémů"),
            ("Počítačové sítě",),
        ]
        assert calls == 1
    finally:
        await client.close()


async def test_course_client_wraps_network_errors():
    def handler(request: httpx.Request):
        raise httpx.ConnectError("down", request=request)

    client = CourseClient()
    client._http._transport = httpx.MockTransport(handler)
    try:
        with pytest.raises(CourseError, match="down"):
            await client.lookup("IZP")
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
