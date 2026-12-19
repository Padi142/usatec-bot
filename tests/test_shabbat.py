import asyncio
from datetime import date, datetime, time, timedelta

import httpx
import pytest

from tests.test_bot import GROUP, make_bot
from tldr_bot.bot import SHABBAT_MAX_SLEEP, SHABBAT_SETTING
from tldr_bot.shabbat import MAX_LATENESS, PRAGUE_TZ, Shabbat, ShabbatEvent, next_event, prague_sunset

OTHER_GROUP = "other-group"
WEEK = Shabbat.of(date(2026, 12, 18))
NEXT_WEEK = Shabbat.of(date(2026, 12, 25))


def prague(*args: int) -> datetime:
    return datetime(*args, tzinfo=PRAGUE_TZ)


@pytest.mark.parametrize("day, earliest, latest", [
    (date(2026, 6, 26), time(21, 5), time(21, 25)),
    (date(2026, 12, 21), time(15, 50), time(16, 10)),
])
def test_prague_sunset_is_in_a_sane_range(day, earliest, latest):
    assert earliest <= prague_sunset(day).astimezone(PRAGUE_TZ).time() <= latest


@pytest.mark.parametrize("now, last, expected", [
    pytest.param(prague(2026, 12, 18, 12), None, ShabbatEvent(WEEK, "start"), id="friday-before-candle-lighting"),
    pytest.param(WEEK.start + timedelta(minutes=10), None, ShabbatEvent(WEEK, "start"), id="a-bit-late-is-still-due"),
    pytest.param(WEEK.start + timedelta(hours=2), None, ShabbatEvent(WEEK, "end"), id="too-late-is-skipped"),
    pytest.param(
        WEEK.start + timedelta(minutes=10), "start 2026-12-18", ShabbatEvent(WEEK, "end"), id="already-announced",
    ),
    pytest.param(prague(2026, 12, 19, 12), "start 2026-12-18", ShabbatEvent(WEEK, "end"), id="during-shabbat"),
    pytest.param(WEEK.end + timedelta(hours=1), None, ShabbatEvent(NEXT_WEEK, "start"), id="after-nightfall"),
    pytest.param(prague(2026, 12, 21, 9), "end 2026-12-19", ShabbatEvent(NEXT_WEEK, "start"), id="monday"),
    pytest.param(WEEK.start + MAX_LATENESS, None, ShabbatEvent(WEEK, "start"), id="exactly-the-lateness-limit"),
    pytest.param(
        WEEK.start + MAX_LATENESS + timedelta(seconds=1), None, ShabbatEvent(WEEK, "end"), id="past-the-lateness-limit",
    ),
    pytest.param(
        WEEK.start + timedelta(minutes=1), "end 2026-12-19", ShabbatEvent(NEXT_WEEK, "start"), id="clock-set-back",
    ),
    pytest.param(WEEK.start, "garbage", ShabbatEvent(WEEK, "start"), id="unreadable-setting"),
])
def test_next_event(now, last, expected):
    assert next_event(now, last) == expected


def shabbat_bot(**overrides):
    return make_bot(**({"allowed_groups": frozenset({GROUP, OTHER_GROUP})} | overrides))


async def test_each_event_is_announced_once_to_every_group():
    bot = shabbat_bot()
    assert await bot._announce_shabbat_event(WEEK.start - timedelta(minutes=5)) == 300
    assert bot.signal.sent == []

    await bot._announce_shabbat_event(WEEK.start + timedelta(seconds=1))
    text = "🕯️ Shabbat begins. Shabbat shalom! It ends tomorrow at 16:57."
    assert bot.signal.sent == [(GROUP, text, {}), (OTHER_GROUP, text, {})]
    assert bot.store.setting(SHABBAT_SETTING) == "start 2026-12-18"

    # A restart a minute later waits for the end instead of posting again.
    assert await bot._announce_shabbat_event(WEEK.start + timedelta(minutes=1)) == SHABBAT_MAX_SLEEP
    assert len(bot.signal.sent) == 2

    await bot._announce_shabbat_event(WEEK.end)
    over = "✨ Shabbat is over. Shavua tov!"
    assert bot.signal.sent[2:] == [(GROUP, over, {}), (OTHER_GROUP, over, {})]


async def test_a_failed_send_doesnt_stop_the_other_groups():
    bot = shabbat_bot()
    send = bot.signal.send_group

    async def flaky_send(group_id, text, **kwargs):
        if group_id == GROUP:  # sorted first
            raise httpx.ConnectError("down")
        return await send(group_id, text, **kwargs)

    bot.signal.send_group = flaky_send
    await bot._announce_shabbat_event(WEEK.end)
    assert [g for g, _, _ in bot.signal.sent] == [OTHER_GROUP]


@pytest.mark.parametrize("overrides", [{"allowed_groups": frozenset()}, {"announce_shabbat": False}])
async def test_announces_nothing_without_allowed_groups_or_the_switch(monkeypatch, overrides):
    monkeypatch.setattr("tldr_bot.bot._now", lambda: WEEK.start)
    bot = shabbat_bot(**overrides)
    await asyncio.wait_for(bot.announce_shabbat(), 1)  # returns instead of looping
    assert bot.signal.sent == [] and bot.store.setting(SHABBAT_SETTING) is None
