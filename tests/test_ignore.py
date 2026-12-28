from tests.test_ask import mention_bot
from tests.test_bot import GROUP, envelope, finish_tasks, group_data
from tldr_bot.llm import Choice

BOB = {"start": 8, "length": 1, "uuid": "uuid-bob", "name": "Bob"}


async def say(bot, text, ts, who="bob", **extra):
    """Have someone send a message, and return what the bot sent back."""
    before = len(bot.signal.sent)
    bot.handle(envelope(group_data(text, ts=ts, **extra), uuid=f"uuid-{who}", name=who.capitalize()))
    await finish_tasks(bot)
    return [text for _, text, _ in bot.signal.sent[before:]]


async def ignoring_bot():
    bot = mention_bot()
    assert "ignoring Bob now" in (await say(bot, "/ignore \ufffc", 1, "alice", mentions=[BOB]))[0]
    return bot


async def test_an_ignored_person_gets_nothing_but_still_counts_for_summaries():
    bot = await ignoring_bot()
    bot.llm.reaction_choice = Choice("🍺", 0.9)
    assert await say(bot, "@usatec hi", 2) == []
    assert await say(bot, "/macka", 3) == []
    assert await say(bot, "/ignore @usatec", 4) == []
    assert await say(bot, "going for a beer", 5) == []
    assert bot.agent.questions == [] and bot.signal.reactions == []
    assert [m.text for m in bot.store.last_before(GROUP, 99, 10)] == ["going for a beer"]
    # Everyone else is unaffected.
    assert await say(bot, "/macka", 6, "alice") == ["🐈"]


async def test_anyone_can_undo_it_and_so_can_they():
    bot = await ignoring_bot()
    assert await say(bot, "/unignore", 2) == ["🔊 I'm not ignoring Bob any more."]
    assert await say(bot, "/macka", 3) == ["🐈"]

    bot = await ignoring_bot()
    assert await say(bot, "/unignore \ufffc", 2, "carol", mentions=[{**BOB, "start": 10}]) == ["🔊 I'm not ignoring Bob any more."]
    assert await say(bot, "/macka", 3) == ["🐈"]


async def test_a_typed_name_works_and_no_name_shows_the_list():
    bot = mention_bot()
    bot.signal.names = {"uuid-bob": "Bob"}
    assert (await say(bot, "/ignore", 1, "alice"))[0].startswith("I'm ignoring: nobody")
    assert "ignoring Bob now" in (await say(bot, "/ignore @bob", 2, "alice"))[0]
    assert (await say(bot, "/unignore", 3, "alice"))[0].startswith("I'm ignoring: Bob\n")
    assert await say(bot, "/macka", 4) == []


async def test_it_cant_ignore_itself():
    bot = mention_bot()
    assert await say(bot, "/ignore \ufffc", 1, "alice", mentions=[{**BOB, "uuid": "uuid-bot"}]) == ["I can't ignore myself."]


async def test_an_ignored_person_still_has_a_say_in_confirmations():
    bot = await ignoring_bot()
    bot._approvals[(GROUP, 50)] = "approval-1"
    quote = {"id": 50, "authorUuid": "uuid-bot", "text": "Should I do this?"}
    assert await say(bot, "no", 2, quote=quote) == []
    assert bot.agent.decisions == [("approval-1", False)]
