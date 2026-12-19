import asyncio
from datetime import UTC, datetime

import httpx
import pytest

from tldr_bot.bot import LOCAL_TZ
from tldr_bot.kachna import (
    KachnaClient,
    KachnaCommand,
    KachnaError,
    KachnaState,
    KachnaStatus,
    format_kachna,
    parse_kachna_command,
    parse_state,
)

USER = {"name": "Jana Nováková", "nickname": "jaja", "email": "jana@example.com"}


def api_state(state, start, end, following=None):
    """A state as the API sends it, with the private details the bot must never show."""
    return {
        "state": state, "madeByUser": USER, "start": start, "plannedEnd": end,
        "note": "Klíče má Jana", "eventId": None, "followingState": following, "id": 1,
    }


OPEN_ALL = api_state("OpenAll", "2026-12-20T07:00:00Z", "2026-12-20T20:00:00Z")
CLOSED = api_state("Closed", "2026-12-18T20:50:00.029338Z", "2026-12-20T07:00:00Z", following=OPEN_ALL)

# Saturday evening, CET (UTC+1).
NOW = datetime(2026, 12, 19, 21, 40, tzinfo=LOCAL_TZ)
BAR_TONIGHT = KachnaState("OpenBar", datetime(2026, 12, 19, 17, tzinfo=UTC), datetime(2026, 12, 19, 22, tzinfo=UTC))
ALL_SUNDAY = KachnaState("OpenAll", datetime(2026, 12, 20, 7, tzinfo=UTC), datetime(2026, 12, 20, 20, tzinfo=UTC))
CLOSED_NOW = KachnaState("Closed", datetime(2026, 12, 18, 20, 50, tzinfo=UTC), None)
PRIVATE_NOW = KachnaState("Private", datetime(2026, 12, 19, 17, tzinfo=UTC), datetime(2026, 12, 19, 23, tzinfo=UTC))


@pytest.mark.parametrize(
    "text, expected",
    [
        ("/kachna", KachnaCommand()),
        ("/kachna \n", KachnaCommand()),
        ("/kachna now", None),
        ("/kachnaa", None),
        ("kachna", None),
    ],
)
def test_parse_kachna_command(text, expected):
    assert parse_kachna_command(text) == expected


def test_parse_state_reads_utc_timestamps_with_fractions_and_optional_end():
    assert parse_state(CLOSED) == KachnaState(
        "Closed", datetime(2026, 12, 18, 20, 50, 0, 29338, tzinfo=UTC), datetime(2026, 12, 20, 7, tzinfo=UTC)
    )
    assert parse_state({"state": "OpenBar", "start": "2026-12-19T17:00:00"}) == KachnaState(
        "OpenBar", datetime(2026, 12, 19, 17, tzinfo=UTC), None
    )


@pytest.mark.parametrize(
    "data",
    [
        None,
        ["Closed"],
        {"start": "2026-12-19T17:00:00Z"},
        {"state": "", "start": "2026-12-19T17:00:00Z"},
        {"state": 3, "start": "2026-12-19T17:00:00Z"},
        {"state": "OpenBar"},
        {"state": "OpenBar", "start": "tonight"},
        {"state": "OpenBar", "start": "2026-12-19T17:00:00Z", "plannedEnd": 5},
    ],
)
def test_parse_state_rejects_malformed_states(data):
    with pytest.raises(KachnaError):
        parse_state(data)


@pytest.mark.parametrize(
    "status, expected",
    [
        (KachnaStatus(BAR_TONIGHT, None), "Kachna is open (bar), 18:00–23:00, closes in 1 h 20 min."),
        (
            KachnaStatus(KachnaState("OpenBar", BAR_TONIGHT.start, datetime(2026, 12, 19, 20, tzinfo=UTC)), None),
            "Kachna is open (bar), 18:00–21:00.",  # past its planned end, so no countdown
        ),
        (KachnaStatus(KachnaState("OpenAll", BAR_TONIGHT.start, None), None), "Kachna is open to everyone since 18:00."),
        (
            KachnaStatus(KachnaState("OpenChillzone", BAR_TONIGHT.start, BAR_TONIGHT.planned_end), None),
            "Kachna is open (OpenChillzone), 18:00–23:00, closes in 1 h 20 min.",
        ),
        (
            KachnaStatus(CLOSED_NOW, ALL_SUNDAY),
            "Kachna is closed. Next opening: Sun 20 Dec, 08:00–21:00, open to everyone.",
        ),
        (
            KachnaStatus(CLOSED_NOW, KachnaState("OpenTearoom", ALL_SUNDAY.start, None)),
            "Kachna is closed. Next opening: Sun 20 Dec, from 08:00, open (tearoom).",
        ),
        (KachnaStatus(CLOSED_NOW, None), "Kachna is closed, and no opening is planned."),
        (
            KachnaStatus(PRIVATE_NOW, ALL_SUNDAY),
            "Kachna is closed to the public (private event). "
            "Next public opening: Sun 20 Dec, 08:00–21:00, open to everyone.",
        ),
        (
            KachnaStatus(PRIVATE_NOW, None),
            "Kachna is closed to the public (private event), and no public opening is planned.",
        ),
    ],
)
def test_format_kachna(status, expected):
    assert format_kachna(status, NOW) == expected


def kachna_client(responses: dict[str, httpx.Response | dict]):
    """A client whose API answers each path from `responses`, and the paths it asked for."""
    asked = []

    def handler(request: httpx.Request):
        path = request.url.path.rsplit("/", 1)[-1]
        asked.append(path)
        answer = responses[path]
        return answer if isinstance(answer, httpx.Response) else httpx.Response(200, json=answer)

    client = KachnaClient()
    client._http._transport = httpx.MockTransport(handler)
    return client, asked


@pytest.mark.parametrize(
    "current, expected",
    [
        (api_state("OpenBar", "2026-12-19T17:00:00Z", "2026-12-19T22:00:00Z"), "Kachna is open (bar), 18:00–23:00"),
        (CLOSED, "Kachna is closed. Next opening: Sun 20 Dec, 08:00–21:00, open to everyone."),
    ],
)
async def test_replies_never_show_who_set_the_state_or_its_note(current, expected):
    client, _ = kachna_client({"current": current})
    try:
        reply = format_kachna(await client.status(), NOW)
    finally:
        await client.close()
    assert reply.startswith(expected)
    for private in (*USER.values(), "Jana", "Klíče"):
        assert private not in reply


async def test_status_uses_the_following_opening_and_a_burst_makes_one_request():
    client, asked = kachna_client({"current": CLOSED})
    try:
        first, second = await asyncio.gather(client.status(), client.status())
        assert first == second == KachnaStatus(parse_state(CLOSED), parse_state(OPEN_ALL))
        assert await client.status() == first
        assert asked == ["current"]

        client._cached = (0.0, first)  # expired
        await client.status()
        assert asked == ["current", "current"]
    finally:
        await client.close()


@pytest.mark.parametrize(
    "following, next_answer, expected_next",
    [
        (None, OPEN_ALL, parse_state(OPEN_ALL)),
        (api_state("Private", "2026-12-19T17:00:00Z", "2026-12-19T23:00:00Z"), OPEN_ALL, parse_state(OPEN_ALL)),
        (None, httpx.Response(404, json={"title": "No such state"}), None),
        (None, api_state("Private", "2026-12-20T17:00:00Z", None), None),
    ],
)
async def test_status_asks_for_the_next_opening_when_the_following_state_is_not_one(following, next_answer, expected_next):
    current = api_state("Closed", "2026-12-18T20:50:00Z", None, following=following)
    client, asked = kachna_client({"current": current, "next": next_answer})
    try:
        assert await client.status() == KachnaStatus(parse_state(current), expected_next)
    finally:
        await client.close()
    assert asked == ["current", "next"]


async def test_status_does_not_look_ahead_while_open():
    client, asked = kachna_client({"current": api_state("OpenBar", "2026-12-19T17:00:00Z", None)})
    try:
        assert (await client.status()).next_opening is None
    finally:
        await client.close()
    assert asked == ["current"]


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(500),
        httpx.Response(404),
        httpx.Response(200, text="<html>maintenance</html>"),
        httpx.Response(200, json={"state": "Closed"}),
    ],
)
async def test_status_turns_bad_answers_into_kachna_errors(answer):
    client, _ = kachna_client({"current": answer})
    try:
        with pytest.raises(KachnaError):
            await client.status()
    finally:
        await client.close()


async def test_status_times_out_and_retries_on_the_next_call():
    calls = 0

    async def handler(request: httpx.Request):
        nonlocal calls
        calls += 1
        if calls == 1:
            await asyncio.sleep(1)
        return httpx.Response(200, json=api_state("OpenBar", "2026-12-19T17:00:00Z", None))

    client = KachnaClient(timeout=0.05)
    client._http._transport = httpx.MockTransport(handler)
    try:
        with pytest.raises(KachnaError, match="timed out"):
            await client.status()
        assert (await client.status()).current.kind == "OpenBar"
    finally:
        await client.close()
