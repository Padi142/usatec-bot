import asyncio
import gzip
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from tldr_bot.bot import LOCAL_TZ
from tldr_bot.kachna import (
    KACHNA_MAX_BYTES,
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
        {"state": "OpenBar", "start": "2026-12-19"},  # a date without a time
        {"state": "OpenBar", "start": "2026-12-19T17:00:00Z", "plannedEnd": "9999-12-31T23:59:59Z"},  # overflows in Prague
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


def test_format_kachna_counts_down_across_the_autumn_clock_change():
    first_0245 = datetime(2026, 10, 25, 2, 45, tzinfo=LOCAL_TZ)  # CEST, before the clocks go back
    second_0215 = datetime(2026, 10, 25, 2, 15, fold=1, tzinfo=LOCAL_TZ)  # CET, after
    state = KachnaState("OpenBar", datetime(2026, 10, 24, 18, tzinfo=UTC), second_0215)
    assert format_kachna(KachnaStatus(state, None), first_0245) == "Kachna is open (bar), 20:00–02:15, closes in 30 min."


def kachna_client(responses: dict[str, httpx.Response | dict], clock=lambda: NOW):
    """A client whose API answers each path from `responses`, and the paths it asked for."""
    asked = []

    def handler(request: httpx.Request):
        path = request.url.path.rsplit("/", 1)[-1]
        asked.append(path)
        answer = responses[path]
        return answer if isinstance(answer, httpx.Response) else httpx.Response(200, json=answer)

    client = KachnaClient(clock=clock)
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

        client._cached = (0.0, *client._cached[1:])  # a minute later
        await client.status()
        assert asked == ["current", "current"]
    finally:
        await client.close()


async def test_a_cached_status_is_refetched_once_the_club_opens_or_closes():
    clock = datetime(2026, 12, 20, 6, 59, 50, tzinfo=UTC)  # ten seconds before the 08:00 opening
    responses = {"current": CLOSED}
    client, asked = kachna_client(responses, clock=lambda: clock)
    try:
        assert (await client.status()).current.kind == "Closed"
        responses["current"] = OPEN_ALL
        clock = datetime(2026, 12, 20, 6, 59, 59, tzinfo=UTC)
        assert (await client.status()).current.kind == "Closed"
        clock = datetime(2026, 12, 20, 7, 0, 15, tzinfo=UTC)
        assert (await client.status()).current.kind == "OpenAll"
        assert asked == ["current", "current"]
    finally:
        await client.close()


async def test_a_request_that_was_out_when_the_club_closed_is_asked_again():
    clock = datetime(2026, 12, 19, 21, 59, 58, tzinfo=UTC)  # two seconds before the planned 23:00 close
    open_bar = api_state("OpenBar", "2026-12-19T17:00:00Z", "2026-12-19T22:00:00Z")
    started, release = asyncio.Event(), asyncio.Event()
    asked = []

    async def handler(request: httpx.Request):
        asked.append(clock)
        if len(asked) == 1:
            started.set()
            await release.wait()  # the API still says open, but answers after the close
            return httpx.Response(200, json=open_bar)
        return httpx.Response(200, json=api_state("Closed", "2026-12-19T22:00:00Z", None, following=OPEN_ALL))

    client = KachnaClient(clock=lambda: clock)
    client._http._transport = httpx.MockTransport(handler)
    try:
        before = asyncio.create_task(client.status())
        await started.wait()
        clock = datetime(2026, 12, 19, 22, 0, 1, tzinfo=UTC)
        after = asyncio.create_task(client.status())
        await asyncio.sleep(0)
        release.set()
        # Both answer after the close, so both get the answer from after it.
        assert [s.current.kind for s in await asyncio.gather(before, after)] == ["Closed", "Closed"]
        assert len(asked) == 2
    finally:
        await client.close()


async def test_a_state_past_its_planned_end_when_fetched_stays_cached():
    clock = datetime(2026, 12, 19, 22, 5, tzinfo=UTC)  # still open, five minutes past the planned 23:00 close
    client, asked = kachna_client(
        {"current": api_state("OpenBar", "2026-12-19T17:00:00Z", "2026-12-19T22:00:00Z")}, clock=lambda: clock
    )
    try:
        await client.status()
        clock += timedelta(seconds=30)
        await client.status()
        assert asked == ["current"]
    finally:
        await client.close()


@pytest.mark.parametrize(
    "following, next_answer, expected_next",
    [
        (None, OPEN_ALL, parse_state(OPEN_ALL)),
        (api_state("Private", "2026-12-19T17:00:00Z", "2026-12-19T23:00:00Z"), OPEN_ALL, parse_state(OPEN_ALL)),
        (None, httpx.Response(404, json={"title": "No such state"}), None),
        (None, api_state("Private", "2026-12-20T17:00:00Z", None), None),
        ({"state": "OpenBar"}, OPEN_ALL, parse_state(OPEN_ALL)),  # unreadable
        (api_state("OpenBar", "2026-12-19T17:00:00Z", "2026-12-19T20:00:00Z"), OPEN_ALL, parse_state(OPEN_ALL)),  # over
        (None, api_state("OpenBar", "2026-12-19T17:00:00Z", "2026-12-19T20:00:00Z"), None),  # /next is over too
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
        httpx.Response(200, content=b"[" * 100_000 + b"]" * 100_000),
        httpx.Response(200, headers={"Content-Encoding": "gzip"}, stream=httpx.ByteStream(gzip.compress(json.dumps(OPEN_ALL).encode()))),
    ],
    ids=["500", "404", "html", "malformed", "nested-too-deep", "compressed"],
)
async def test_status_turns_bad_answers_into_kachna_errors(answer):
    client, _ = kachna_client({"current": answer})
    try:
        with pytest.raises(KachnaError):
            await client.status()
    finally:
        await client.close()


@pytest.mark.parametrize("status_code", [200, 500])
async def test_status_stops_reading_an_oversized_answer(status_code):
    chunks_sent = 0

    async def endless_body():
        nonlocal chunks_sent
        while True:
            chunks_sent += 1
            yield b" " * 65536

    client, _ = kachna_client({"current": httpx.Response(status_code, content=endless_body())})
    try:
        with pytest.raises(KachnaError):
            await client.status()
    finally:
        await client.close()
    assert chunks_sent <= KACHNA_MAX_BYTES // 65536 + 1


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
