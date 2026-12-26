"""@Name in what the bot writes becomes a Signal mention."""

import json

import httpx
import pytest

from tests.test_ask import bot_mention, mention_bot
from tests.test_bot import GROUP, envelope, finish_tasks, group_data
from tests.test_outbox import deliver, outbox_bot
from tests.test_text_styles import signal_parse
from tldr_bot.ask import OutboxMessage
from tldr_bot.signal_api import SignalClient, Tag, find_tags

MEMBERS = {
    "u-del": "Delmento", "u-tom": "Tomáš Krejčí", "u-vit": "vít 💅", "u-one": "I_One", "u-ahoj": "ahoj",
    "u-bob1": "Bob", "u-bob2": "bob",
}


@pytest.mark.parametrize("text, tagged", [
    ("@Delmento (Umamusume navždy 🐴), @Tomáš Krejčí a @vít 💅", ["@Delmento", "@Tomáš Krejčí", "@vít 💅"]),
    ("@delmento! a @vít, pojďte", ["@delmento", "@vít"]),
    ("**@I_One**", ["@I_One"]),
    # Part of a longer word, a name two people have, nobody's name, no @, and addresses.
    ("@Delmentovi @Bob @Tomáš Delmento me@ahoj.cz https://x.com/@ahoj", []),
])
def test_finds_members(text, tagged):
    assert [text[t.start : t.end] for t in find_tags(text, MEMBERS)] == tagged


def test_a_full_name_wins_over_a_shortened_one():
    assert find_tags("@vít", {"u-1": "vít 💅", "u-2": "vít"}) == [Tag(0, 4, "u-2")]


def client(handler):
    signal = SignalClient("http://signal", "+420999")
    signal._http._transport = httpx.MockTransport(handler)
    return signal


@pytest.mark.parametrize("markdown", [True, False])
async def test_mentions_point_at_the_right_place(markdown):
    bodies = []
    signal = client(lambda request: (bodies.append(json.loads(request.content)), httpx.Response(201, json={}))[1])
    text = "😄 **2\\*3** `a*b` *@I_One*: @vít 💅\n- **@Delmento** ~x\n```@ahoj\ncode\n```\n@Tomáš Krejčí"
    await signal.send_group(GROUP, text, markdown=markdown, tags=find_tags(text, MEMBERS))
    body = bodies[0]
    shown = signal_parse(body["message"])[0] if markdown else body["message"]
    units = shown.encode("utf-16-le")
    at = [units[2 * m["start"] : 2 * (m["start"] + m["length"])].decode("utf-16-le") for m in body["mentions"]]
    assert set(at) == {"\ufffc"}
    # The line that opens a code block isn't shown, so neither is the name on it.
    assert [m["author"] for m in body["mentions"]] == ["u-one", "u-vit", "u-del", *([] if markdown else ["u-ahoj"]), "u-tom"]
    assert shown.count("\ufffc") == len(at)


async def test_members_are_the_groups_other_people_with_a_name():
    def handler(request):
        if "/groups/" in request.url.path:
            return httpx.Response(200, json={"members": ["u-1", "+420222", "+420999", "u-4"]})
        return httpx.Response(200, json=[
            {"uuid": "u-1", "number": "", "profile": {"given_name": "Jastrobaron", "lastname": "SVK"}},
            {"uuid": "u-2", "number": "+420222", "profile": {"given_name": "Eve", "lastname": None}},
            {"uuid": "u-me", "number": "+420999", "profile": {"given_name": "Ušatec"}},
            {"uuid": "u-4", "number": "", "profile": {"given_name": ""}},
            {"uuid": "u-5", "number": "", "profile": {"given_name": "Stranger"}},
        ])

    assert await client(handler).members(GROUP) == {"u-1": "Jastrobaron SVK", "u-2": "Eve"}


async def test_an_answer_that_tags_someone_is_a_new_message():
    bot = mention_bot(answer="prohra @Delmento")
    bot.signal.names = MEMBERS
    bot.handle(envelope(group_data("\ufffc prohra", ts=1, mentions=[bot_mention()])))
    await finish_tasks(bot)
    answer = next(kwargs for _, text, kwargs in bot.signal.sent if text.startswith("prohra"))
    assert [t.member_id for t in answer["tags"]] == ["u-del"] and "edit_timestamp" not in answer


async def test_reminders_tag_people():
    bot = outbox_bot(OutboxMessage("reminder:1:5", GROUP, "⏰ @Tomáš Krejčí koš", False))
    bot.signal.names = MEMBERS
    await deliver(bot)
    assert [t.member_id for t in bot.signal.sent[0][2]["tags"]] == ["u-tom"]


async def test_mentions_of_people_who_never_wrote_get_a_name():
    bot = mention_bot()
    bot.signal.names = {"u-abi": "Abi"}
    await bot._members(GROUP)
    abi = {"start": 6, "length": 1, "uuid": "u-abi", "name": None}
    bot.handle(envelope(group_data("\ufffc tag \ufffc", ts=1, mentions=[bot_mention(), abi])))
    await finish_tasks(bot)
    assert bot.agent.questions[0][0] == "@Ušatec tag @Abi"
