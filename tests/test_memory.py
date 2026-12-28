import json

import httpx
import pytest

from tests.test_ask import client
from tests.test_bot import make_bot, send_command
from tldr_bot.ask import FactError
from tldr_bot.memory import (
    MemoryAdd,
    MemoryEdit,
    MemoryRemove,
    MemoryShow,
    MemoryUsage,
    parse_memory_command,
)


@pytest.mark.parametrize("text, expected", [
    ("/memory", MemoryShow()),
    ("/memory find  sýr ", MemoryShow("sýr")),
    ("/memory add Bob is vegan", MemoryAdd("Bob is vegan")),
    ("/memory EDIT 3 Bob eats fish", MemoryEdit(3, "Bob eats fish")),
    ("/memory remove 3, 5 3", MemoryRemove((3, 5))),
    ("/memory remove cheese", MemoryUsage()),
    ("/memory add", MemoryUsage()),
    ("/memory edit 3", MemoryUsage()),
    ("/memoryx", None),
    ("a /memory", None),
])
def test_parse_memory_command(text, expected):
    assert parse_memory_command(text) == expected


async def test_memory_commands_reach_the_agent_and_say_what_changed():
    requests = []
    vegan, cat = {"id": 3, "fact": "Bob má rád sýr", "added_by": "Bob"}, {"id": 5, "fact": "Eve has a cat", "added_by": "Eve"}

    def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        facts = {"list": [vegan, cat], "add": [cat], "edit": [vegan], "remove": [vegan]}[body["action"]]
        return httpx.Response(200, json={"facts": facts, "used": 1234, "max": 30000})

    bot = make_bot()
    bot.agent = client(handler)
    assert await send_command(bot, "/paměť", 1) == (
        "🧠 2 facts, 1,234 of 30,000 characters\n\n3. Bob má rád sýr (Bob)\n5. Eve has a cat (Eve)"
    )
    assert await send_command(bot, "/memory find SYR", 2) == "🧠 1 fact\n\n3. Bob má rád sýr (Bob)"
    assert await send_command(bot, "/memory add Eve has a cat", 3) == "🧠 Remembered as 5: Eve has a cat"
    assert await send_command(bot, "/memory edit 3 Bob má rád sýr", 4) == "🧠 Fact 3 is now: Bob má rád sýr"
    assert await send_command(bot, "/memory remove 3 9", 5) == "🧠 Forgot: Bob má rád sýr\nThere's no fact 9."
    assert requests[2:] == [
        {"action": "add", "fact": "Eve has a cat", "sender": "Alice"},
        {"action": "edit", "id": 3, "fact": "Bob má rád sýr", "sender": "Alice"},
        {"action": "remove", "ids": [3, 9]},
    ]
    assert "limit is 500" in await send_command(bot, "/memory add " + "x" * 501, 6)
    assert len(requests) == 5


async def test_memory_failures_are_explained():
    with pytest.raises(FactError, match="full"):
        await client(lambda request: httpx.Response(409, json={"error": "full"})).facts(MemoryAdd("x"), "Bob")
    bot = make_bot()
    bot.agent = client(lambda request: httpx.Response(500, text="oops"))
    assert await send_command(bot, "/memory", 1) == "Sorry, I can't get to my memory right now."
