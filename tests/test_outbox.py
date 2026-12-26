"""Messages the agent posts without being asked: reminders, job results and what jobs need confirmed."""

import asyncio
import base64
import json

import httpx
import pytest

from tests.test_ask import FakeAgent, bot_mention, client
from tests.test_bot import GROUP, envelope, finish_tasks, group_data, make_bot
from tldr_bot import bot as bot_module
from tldr_bot.ask import AgentError, OutboxMessage

REMINDER = OutboxMessage("reminder:1:5", GROUP, "⏰ Reminder from Bob:\nbuy *beer*", False)


class Outbox(FakeAgent):
    """Plays through the given replies to next_message, and then has nothing more to say."""

    def __init__(self, *replies):
        super().__init__()
        self.replies = list(replies)
        self.outcomes = []
        self.done = asyncio.Event()

    async def next_message(self, **outcome):
        assert outcome.pop("model") == "agentic"
        self.outcomes.append(outcome)
        if not self.replies:
            self.done.set()
            await asyncio.Event().wait()
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def outbox_bot(*replies, **config):
    bot = make_bot(**config)
    bot.own_uuid = "uuid-bot"
    bot.agent = Outbox(*replies)
    return bot


async def deliver(bot):
    """Run the delivery until the agent has nothing more to say."""
    task = asyncio.create_task(bot.deliver_outbox())
    try:
        async with asyncio.timeout(5):
            await bot.agent.done.wait()
    finally:
        task.cancel()


@pytest.fixture(autouse=True)
def fast_retries(monkeypatch):
    monkeypatch.setattr(bot_module, "OUTBOX_RETRY_DELAY", 0.001)


async def test_posts_messages_as_they_are_and_confirms_each():
    result = OutboxMessage("post:2", GROUP, "✅ **done**", True, (b"\xff\xd8\xffJPEG",))
    bot = outbox_bot(REMINDER, None, result)
    await deliver(bot)
    first, second = bot.signal.sent
    assert first[:2] == (GROUP, REMINDER.text) and first[2]["markdown"] is False
    assert second[2] == {"attachments": [("image/jpeg", b"\xff\xd8\xffJPEG")], "markdown": True}
    assert bot.agent.outcomes == [{}, {"sent": "reminder:1:5"}, {}, {"sent": "post:2"}]


async def test_a_message_signal_didnt_take_is_reported_so_the_agent_keeps_it():
    bot = outbox_bot(REMINDER, REMINDER)
    send_group = bot.signal.send_group

    async def fail_once(*args, **kwargs):
        bot.signal.send_group = send_group
        raise httpx.ConnectError("down")

    bot.signal.send_group = fail_once
    await deliver(bot)
    assert bot.agent.outcomes == [{}, {"failed": "reminder:1:5"}, {"sent": "reminder:1:5"}]
    assert len(bot.signal.sent) == 1


async def test_reconnects_and_still_says_what_was_posted():
    down = AgentError("unavailable", "ConnectError")
    bot = outbox_bot(down, REMINDER, down, down, None)
    await deliver(bot)
    sent = {"sent": "reminder:1:5"}
    assert bot.agent.outcomes == [{}, {}, sent, sent, sent, {}]
    assert len(bot.signal.sent) == 1


async def test_takes_nothing_while_signal_is_disconnected():
    bot = outbox_bot(REMINDER)
    bot.signal.connected = False
    task = asyncio.create_task(bot.deliver_outbox())
    await asyncio.sleep(0.02)
    task.cancel()
    assert bot.agent.outcomes == []


async def test_never_posts_into_a_group_that_isnt_allowed():
    bot = outbox_bot(REMINDER, allowed_groups=frozenset({"another"}))
    await deliver(bot)
    assert bot.signal.sent == []
    assert bot.agent.outcomes[-1] == {"sent": "reminder:1:5"}  # or it would come again forever


async def test_a_jobs_action_is_confirmed_with_a_reaction_while_nothing_is_asked():
    bot = outbox_bot(OutboxMessage("approval:a", GROUP, "For J1, shopping:\nBuy cheese", False, (), "approval-1"))
    await deliver(bot)
    [(group, text, _)] = bot.signal.sent
    assert group == GROUP and text.startswith("Should I do this?") and text.endswith("Buy cheese")
    # Answering a mention in between must not forget it.
    bot.handle(envelope(group_data("\ufffc hi", ts=2, mentions=[bot_mention()])))
    await finish_tasks(bot)
    reaction = {"emoji": "👍", "targetAuthorUuid": "uuid-bot", "targetSentTimestamp": 10_001}
    bot.handle(envelope({**group_data(None), "reaction": reaction}, name="Eve", uuid="uuid-eve"))
    await finish_tasks(bot)
    assert bot.agent.decisions == [("approval-1", True)]


async def test_a_confirmation_signal_didnt_take_is_tried_again_instead_of_declined():
    bot = outbox_bot(OutboxMessage("approval:a", GROUP, "Buy cheese", False, (), "approval-1"))

    async def fail(*args, **kwargs):
        raise httpx.ConnectError("down")

    bot.signal.send_group = fail
    await deliver(bot)
    assert bot.agent.outcomes[-1] == {"failed": "approval:a"}
    assert bot.agent.decisions == []


async def test_mentions_are_answered_while_the_outbox_is_down():
    bot = outbox_bot(*[AgentError("failed", "HTTP 404")] * 3)
    delivery = asyncio.create_task(bot.deliver_outbox())
    bot.handle(envelope(group_data("\ufffc hi", ts=2, mentions=[bot_mention()])))
    await finish_tasks(bot)
    delivery.cancel()
    assert bot.signal.sent[-1][1].startswith("Python 3.15 is out.")


async def test_client_reads_messages():
    bodies = []
    message = {"id": "post:1", "group": GROUP, "text": "hi", "markdown": True, "images": [base64.b64encode(b"\xff\xd8\xffJPEG").decode()]}
    replies = [httpx.Response(200, json=message), httpx.Response(204), httpx.Response(200, json={"id": "x"}), httpx.Response(500)]

    def handler(request):
        bodies.append((request.url.path, json.loads(request.content)))
        return replies.pop(0)

    agent = client(handler)
    assert await agent.next_message() == OutboxMessage("post:1", GROUP, "hi", True, (b"\xff\xd8\xffJPEG",))
    assert await agent.next_message(sent="post:1") is None
    for _ in range(2):
        with pytest.raises(AgentError):
            await agent.next_message(failed="post:2")
    assert bodies[:2] == [("/outbox", {}), ("/outbox", {"sent": "post:1"})]
