import asyncio
import json

import httpx
import pytest

from tests.test_bot import GROUP, envelope, finish_tasks, group_data, make_bot, quote, send_command, send_reply
from tldr_bot import ask as ask_module
from tldr_bot import live_reply
from tldr_bot.ask import (
    AgentClient,
    AgentError,
    AskAnswer,
    ReplyContext,
    Source,
    format_answer,
    parse_ask_command,
    split_model,
)
from tldr_bot.llm import STATUS_URL, LLMClient, LLMError, ModelInfo, redact
from tldr_bot.sticker_pack import account_uuid
from tldr_bot.store import ChatMessage, MessageStore

PY = Source("Python", "https://www.python.org/downloads/")


class FakeAgent:
    def __init__(self, error=None, search=True, action=None, notices=(), images=(), statuses=(), answer="Python 3.15 is out."):
        self.questions = []
        self.contexts = []
        self.runs = []  # each question's run and the one it's about
        self.senders = []
        self.groups = []
        self.pictures = []
        self.error = error
        self.search = search
        self.action = action  # what it asks the group to confirm before it answers
        self.extras = {"notices": notices, "images": images}
        self.answer = answer
        self.statuses = statuses  # what it says it's doing, a moment apart
        self.falls_back_to = None  # the model it answers with instead of the one it was asked for
        self.decisions = []
        self.decided = asyncio.Event()
        self.gate: asyncio.Event | None = None  # set to make asks hang until it's set

    async def ask(
        self, question, model, context=None, *, group_id=None, run=None, about=None, sender=None, picture=None, on_approval=None, on_status=None,
    ):
        self.questions.append((question, model))
        self.contexts.append(context)
        self.runs.append((run, about))
        self.senders.append(sender)
        self.groups.append(group_id)
        self.pictures.append(picture)
        for status in self.statuses:
            on_status(status)
            await asyncio.sleep(0.02)
        if self.gate is not None:
            await self.gate.wait()
        if self.error:
            raise self.error
        if self.action is not None:
            await on_approval("approval-1", self.action)
            await self.decided.wait()
        return AskAnswer(self.answer, (PY,), self.search, self.falls_back_to or model, **self.extras)

    async def decide(self, approval_id, approved):
        self.decisions.append((approval_id, approved))
        self.decided.set()
        return True


def ask_bot(**kwargs):
    bot = make_bot()
    bot.agent = FakeAgent(**kwargs)
    return bot


# --- parsing --------------------------------------------------------------------

@pytest.mark.parametrize("text, expected", [
    ("/ask", ""),
    ("/prompt   ", ""),
    ("/ask what is new?", "what is new?"),
    ("  /PROMPT  glm-5.3 what\nis new? ", "glm-5.3 what\nis new?"),
    ("/asking questions", None),
    ("/promptx hi", None),
    ("hello /ask what", None),
])
def test_parse_ask_command(text, expected):
    assert parse_ask_command(text) == expected


SLUGS = ["deepseek", "glm-5.3", "kimi-k3"]


@pytest.mark.parametrize("text, expected", [
    ("glm-5.3 what is new?", ("glm-5.3", "what is new?")),
    ("GLM-5.3 what is new?", ("glm-5.3", "what is new?")),
    ("kimi-k3\nwhat is new?", ("kimi-k3", "what is new?")),
    # Looks like a slug, but no model is called that, so it's part of the question.
    ("gpt-5 vs claude, which is better?", (None, "gpt-5 vs claude, which is better?")),
    ("deepseekR1 vs deepseek?", (None, "deepseekR1 vs deepseek?")),
    # A slug alone is a one-word question.
    ("deepseek", (None, "deepseek")),
])
def test_split_model(text, expected):
    assert split_model(text, SLUGS) == expected


# --- formatting -----------------------------------------------------------------

def test_format_answer_lists_sources_and_notes():
    answer = AskAnswer("It's 3.15.", (PY, Source("Wiki", "https://en.wikipedia.org/wiki/Python_(language)")), True, "agentic")
    assert format_answer(answer, None) == (
        "It's 3.15.\n\nSources:\n- https://www.python.org/downloads/\n- https://en.wikipedia.org/wiki/Python_(language)"
    )
    assert format_answer(AskAnswer("Hi.", (), True, "glm"), "using glm") == "Hi.\n\n(using glm)"
    assert format_answer(AskAnswer("Hi.", (), False, "glm"), None).endswith("(web search isn't set up, so I could only read pages)")


# --- agent client ---------------------------------------------------------------

def client(handler):
    return AgentClient("http://agent:8787", transport=httpx.MockTransport(handler))


def ndjson(*events):
    return httpx.Response(200, text="".join(json.dumps(e) + "\n" for e in events))


async def test_agent_client_sends_only_what_it_was_given():
    requests = []

    def handler(request):
        requests.append(request)
        return ndjson({
            "type": "answer",
            "answer": " Ahoj. ",
            "sources": [{"title": "P", "url": "https://p.example/"}, {"url": "javascript:alert(1)"}, "junk", {"title": "no url"}],
            "search": False,
            "model": "glm",
            "notices": ["Remembered"],
            "images": ["SlBFRw=="],
        })

    answer = await client(handler).ask("Kolik je hodin?", "glm")
    assert answer == AskAnswer("Ahoj.", (Source("P", "https://p.example/"),), False, "glm", ("Remembered",), (b"JPEG",))
    assert requests[0].url == "http://agent:8787/ask"
    assert json.loads(requests[0].content) == {"question": "Kolik je hodin?", "model": "glm"}
    await client(handler).ask("Kdo to je?", "glm", context=ReplyContext("@Pepa", "\ufffc"), sender="Bob", picture="A cat.")
    assert json.loads(requests[1].content) == {
        "question": "Kdo to je?", "model": "glm", "sender": "Bob", "picture": "A cat.",
        "quote": {"text": "@Pepa", "raw": "\ufffc"},
    }


@pytest.mark.parametrize("response, code", [
    (ndjson({"type": "error", "error": "tools_unsupported"}), "tools_unsupported"),
    (ndjson({"type": "error", "error": "timeout"}), "timeout"),
    (ndjson({"type": "error", "error": "model_error"}), "failed"),
    (httpx.Response(429, json={"error": "busy"}), "busy"),
    (httpx.Response(400, json={"error": "invalid_request"}), "failed"),
    (ndjson({"type": "answer", "answer": ""}), "failed"),
    (ndjson(), "failed"),  # it stopped without an answer
    (httpx.Response(200, text="not json"), "failed"),
])
async def test_agent_client_errors(response, code):
    with pytest.raises(AgentError) as e:
        await client(lambda request: response).ask("q", "m")
    assert e.value.code == code


async def test_agent_client_keeps_the_agents_report():
    response = ndjson({"type": "error", "error": "model_error", "report": " Details: model_error \n" + "x" * 3000})
    with pytest.raises(AgentError) as e:
        await client(lambda request: response).ask("q", "m")
    assert e.value.report.startswith("Details: model_error \nxxx")
    assert len(e.value.report) == ask_module.MAX_REPORT_CHARS + 1


async def test_agent_client_passes_on_approvals_and_decisions():
    def handler(request):
        if request.url.path == "/ask":
            return ndjson(
                {"type": "status", "status": "Shopping"},
                {"type": "approval", "id": "a1", "action": "Buy cheese"}, {"type": "answer", "answer": "Done"})
        assert request.url.path == "/approvals/a1"
        return httpx.Response(200 if json.loads(request.content) == {"approved": True} else 404)

    asked = []

    async def on_approval(approval_id, action):
        asked.append((approval_id, action))

    statuses = []
    answer = await client(handler).ask("q", "m", on_approval=on_approval, on_status=statuses.append)
    assert answer.answer == "Done"
    assert statuses == ["Shopping"]
    assert asked == [("a1", "Buy cheese")]
    assert await client(handler).decide("a1", True) is True
    assert await client(handler).decide("a1", False) is False


@pytest.mark.parametrize("exception, code", [
    (httpx.ConnectError("no route"), "unavailable"),
    (httpx.ReadTimeout("slow"), "timeout"),
])
async def test_agent_client_transport_errors(exception, code):
    def handler(request):
        raise exception

    with pytest.raises(AgentError) as e:
        await client(handler).ask("q", "m")
    assert e.value.code == code


# --- the command ----------------------------------------------------------------

async def test_ask_replies_with_the_answer_and_sources_in_markdown():
    bot = ask_bot()
    reply = await send_command(bot, "/ask jaká je nejnovější verze Pythonu?", 1)
    assert reply == "Python 3.15 is out.\n\nSources:\n- https://www.python.org/downloads/"
    assert bot.signal.sent[-1][2]["markdown"] is True
    # Only the question, with the default model, and the command isn't stored as chat.
    assert bot.agent.questions == [("jaká je nejnovější verze Pythonu?", "agentic")]
    assert bot.store.last_before(GROUP, 100, 100) == []


async def test_ask_with_a_slug_uses_that_model_and_says_so():
    bot = ask_bot()
    reply = await send_command(bot, "/ASK GLM-5.3 what is new?", 1)
    assert bot.agent.questions == [("what is new?", "glm-5.3")]
    assert reply.endswith("(using glm-5.3)")


async def test_model_switches_what_answers_too():
    bot = mention_bot()
    assert "agentic for answers, m for /tldr" in await send_command(bot, "/model", 1)
    await send_command(bot, "/model glm-5.3", 2)
    assert (await ask_by_mention(bot))[-1][0] == ANSWER  # no note, since it's the usual one now
    assert (await send_command(bot, "/ask deepseek q?", 3)).endswith("(using deepseek)")
    bot.agent.falls_back_to = "agentic"
    assert (await send_command(bot, "/ask q", 4)).endswith("(glm-5.3 didn't work, so I used agentic)")
    bot.agent.falls_back_to = None
    await send_command(bot, "/model default", 5)
    await send_command(bot, "/ask q", 6)
    assert [model for _, model in bot.agent.questions] == ["glm-5.3", "deepseek", "glm-5.3", "agentic"]


async def test_ask_never_picks_a_model_the_agent_would_reject():
    bot = ask_bot()

    async def available_models():
        return [ModelInfo("odd!"), ModelInfo("x" * 101)]

    bot.llm.available_models = available_models
    await send_command(bot, "/ask odd! hi", 1)
    await send_command(bot, f"/ask {'x' * 101} hi", 2)
    assert [model for _, model in bot.agent.questions] == ["agentic", "agentic"]


async def test_ask_reads_an_unknown_first_word_as_part_of_the_question():
    bot = ask_bot()
    await send_command(bot, "/ask python 3.15 changes?", 1)
    assert bot.agent.questions == [("python 3.15 changes?", "agentic")]


async def test_ask_uses_the_default_model_without_the_model_list():
    bot = ask_bot()

    async def fail():
        raise LLMError("down")

    bot.llm.available_models = fail
    reply = await send_command(bot, "/ask glm-5.3 what is new?", 1)
    assert bot.agent.questions == [("glm-5.3 what is new?", "agentic")]
    assert "using" not in reply


@pytest.mark.parametrize("agent, text, expected", [
    (None, "/ask q", "AGENT_URL is missing"),
    (FakeAgent(), "/ask", "just mention me: @Ušatec"),
    (FakeAgent(), "/ask " + "x" * 16_001, "too long"),
    (FakeAgent(AgentError("unavailable", "refused")), "/ask q", "can't answer right now"),
    (FakeAgent(AgentError("tools_unsupported", "400")), "/ask glm-5.3 q?", "glm-5.3 can't use tools, try another model."),
    (FakeAgent(AgentError("timeout", "slow")), "/ask q", "took too long"),
    (FakeAgent(AgentError("failed", "502")), "/ask q", "couldn't get an answer from agentic"),
])
async def test_ask_failures_are_explained(agent, text, expected):
    bot = make_bot()
    bot.agent = agent
    assert expected in await send_command(bot, text, 1)


async def test_ask_as_a_reply_passes_on_the_replied_message():
    bot = ask_bot()
    bot.store.add(ChatMessage(GROUP, "uuid-bob", "Bob", 5, "[attachment]"))
    bot.store.set_picture(GROUP, "uuid-bob", 5, "A receipt for 420 Kč.")
    await send_reply(bot, "/ask is that a lot?", 6, quote("", 5))
    # Not stored, like the bot's own replies. The question limit is only for what was typed.
    long_question = "x" * ask_module.MAX_MESSAGE_CHARS
    long_quote = "y " * 990 + "https://example.com/" + "p" * 100
    await send_reply(bot, f"/ask {long_question}", 7, quote(long_quote, 10_001, uuid="uuid-bot"))
    assert bot.agent.questions == [("is that a lot?", "agentic"), (long_question, "agentic")]
    receipt, cut = bot.agent.contexts
    assert receipt == ReplyContext("", "", "A receipt for 420 Kč.")
    assert cut.text == long_quote[:1999] + "…"
    # The link the limit cuts through is left out of the raw text, so the agent can't fetch part of it.
    assert cut.raw == long_quote[:1979] and "https" not in cut.raw


async def test_ask_failure_shows_the_agents_report():
    bot = ask_bot()
    bot.agent.error = AgentError("failed", "HTTP 502", "Details: model_error, agentic, 64.2 s")
    reply = await send_command(bot, "/ask q", 1)
    assert reply == "Sorry, I couldn't get an answer from agentic right now.\n\nDetails: model_error, agentic, 64.2 s"


async def test_ask_mentions_missing_search():
    bot = ask_bot(search=False)
    assert "web search isn't set up" in await send_command(bot, "/ask q", 1)


async def test_ask_times_out(monkeypatch):
    monkeypatch.setattr(ask_module, "ASK_TIMEOUT", 0.05)
    bot = ask_bot()
    bot.agent.gate = asyncio.Event()
    typing = []

    async def set_typing(group_id, on):
        typing.append(on)

    bot.signal.set_typing = set_typing
    assert "took too long" in await send_command(bot, "/ask q", 1)
    assert typing == [True, False]


async def test_every_way_to_ask_is_the_same_and_they_run_side_by_side():
    bot = mention_bot()
    bot.agent.gate = asyncio.Event()
    bob = {"start": 11, "length": 1, "uuid": "uuid-bob", "name": "Bob"}
    bot.handle(envelope(group_data("/ask who is \ufffc?", ts=1, mentions=[{**bob, "start": 12}])))
    bot.handle(envelope(group_data("/prompt write a poem", ts=2)))
    bot.handle(envelope(group_data("\ufffc deepseek is down?", ts=3, mentions=[bot_mention()])))
    await asyncio.sleep(0.01)
    assert [text for _, text, _ in bot.signal.sent] == ["💭 Thinking…"] * 3
    assert set(bot.agent.questions) == {
        ("who is @Bob?", "agentic"), ("write a poem", "agentic"), ("@Ušatec deepseek is down?", "agentic"),
    }
    bot.agent.gate.set()
    await finish_tasks(bot)


async def test_a_command_alone_is_about_the_message_it_replies_to():
    bot = ask_bot()
    await send_reply(bot, "/ask", 6, quote("The moon is cheese", 5))
    assert bot.agent.questions == [("@Ušatec", "agentic")]
    assert bot.agent.contexts == [ReplyContext("The moon is cheese", "The moon is cheese")]


async def test_the_deadline_covers_the_model_lookup(monkeypatch):
    monkeypatch.setattr(ask_module, "ASK_TIMEOUT", 0.05)
    bot = ask_bot()

    async def slow():
        await asyncio.sleep(1)
        return []

    bot.llm.available_models = slow
    assert "took too long" in await send_command(bot, "/ask glm-5.3 q?", 1)
    assert bot.agent.questions == []


async def test_model_list_skips_entries_without_a_string_id():
    llm = LLMClient("http://llm/v1", "sk-test", 10)
    llm._http._transport = httpx.MockTransport(lambda r: httpx.Response(200, json={"data": [
        {"id": None}, {"id": 42}, "junk", {}, {"id": "glm-5.3"},
    ]}))
    llm._status_http._transport = httpx.MockTransport(lambda r: httpx.Response(200, json=[]))
    assert [m.slug for m in await llm.available_models()] == ["glm-5.3"]


async def test_a_model_list_error_body_is_logged_redacted(caplog):
    bot = ask_bot()
    llm = LLMClient("http://llm/v1", "sk-test", 10)
    fake_key = "-".join(["sk", "fake" * 5])  # built at runtime, so secret scanners skip it
    body = f'{{"error": "Invalid key {fake_key}", "headers": {{"Authorization": "Bearer abc.def"}}}} ' + "x" * 500
    llm._http._transport = httpx.MockTransport(lambda r: httpx.Response(401, text=body))
    bot.llm = llm
    await send_command(bot, "/ask glm-5.3 q?", 1)
    logged = caplog.text
    assert "HTTP 401" in logged
    assert fake_key not in logged and "abc.def" not in logged and "x" * 120 not in logged
    assert bot.agent.questions == [("glm-5.3 q?", "agentic")]


def test_redact():
    assert redact("api_key=hunter2hunter2 and token: 'abc'") == "api_key=[redacted] and token: '[redacted]'"
    assert "eyJhbGciOi" not in redact("Authorization: Bearer eyJhbGciOi")
    assert len(redact("y" * 500)) <= 101


# --- mentions -------------------------------------------------------------------

def bot_mention(start=0):
    return {"start": start, "length": 1, "uuid": "uuid-bot", "number": None, "name": "Some profile name"}


def mention_bot(**kwargs):
    bot = ask_bot(**kwargs)
    bot.own_uuid = "uuid-bot"
    return bot


async def test_a_mention_is_answered_with_only_that_message():
    bot = mention_bot()
    bot.store.add(ChatMessage(GROUP, "uuid-bob", "Bob", 1, "a private message"))
    carol = {"start": 9, "length": 1, "uuid": "uuid-carol", "name": "Carol"}
    bot.handle(envelope(group_data("\ufffc what's \ufffc's name?", ts=2, mentions=[bot_mention(), {**carol, "start": 9}])))
    await finish_tasks(bot)
    assert bot.agent.questions == [("@Ušatec what's @Carol's name?", "agentic")]
    assert bot.agent.senders == ["Alice"]
    assert bot.agent.groups == [GROUP]
    assert bot.agent.contexts == [None]
    assert bot.signal.sent[-1][1].startswith("Python 3.15 is out.")
    # Like a command, it's not chat to summarize.
    assert [m.text for m in bot.store.last_before(GROUP, 99, 10)] == ["a private message"]


async def test_a_mention_in_a_reply_passes_on_the_replied_message():
    bot = mention_bot()
    bot.handle(envelope(group_data("\ufffc is it true?", ts=2, mentions=[bot_mention()], quote=quote("The moon is cheese", 1))))
    await finish_tasks(bot)
    assert bot.agent.contexts == [ReplyContext("The moon is cheese", "The moon is cheese")]


async def test_a_mention_with_a_picture_describes_it():
    bot = mention_bot()
    bot.signal.files["cat.jpg"] = b"JPEG"
    picture = {"id": "cat.jpg", "contentType": "image/jpeg", "size": 4}
    bot.handle(envelope(group_data("\ufffc what is it?", ts=2, mentions=[bot_mention()], attachments=[picture])))
    await finish_tasks(bot)
    assert bot.agent.pictures == ["A black cat."]


async def test_messages_that_dont_mention_the_bot_never_reach_the_agent():
    bot = mention_bot()
    bot.handle(envelope(group_data("Ušatec, what's up?", ts=1)))
    bot.handle(envelope(group_data("\ufffc hi", ts=2, mentions=[{**bot_mention(), "uuid": "uuid-carol"}])))
    # Only the quoted message mentions the bot.
    bot.handle(envelope(group_data("lol", ts=3, quote=quote("\ufffc hi", 1, mentions=[bot_mention()]))))
    # The bot's own message, as a linked device sees it.
    bot.handle(envelope(group_data("\ufffc hi", ts=4, mentions=[bot_mention()]), uuid="+420999"))
    await finish_tasks(bot)
    assert bot.agent.questions == []


async def test_a_typed_name_works_even_for_the_accounts_owner():
    bot = mention_bot()
    owner = {"uuid": "+420999", "sync": True}
    bot.handle(envelope(group_data("@usatec what's new?", ts=1), **owner))
    bot.handle(envelope(group_data("@Ušatec hi", ts=2)))
    bot.handle(envelope(group_data("ask @usatec about it", ts=3), **owner))
    bot.handle(envelope(group_data("@usatecek hi", ts=4), **owner))
    # A message the bot sent itself never triggers it.
    bot._own_messages[(GROUP, 5)] = None
    bot.handle(envelope(group_data("@usatec loop", ts=5), **owner))
    await finish_tasks(bot)
    assert [q for q, _ in bot.agent.questions] == ["@usatec what's new?", "@Ušatec hi"]


async def test_a_mention_by_number_works_without_the_own_uuid():
    bot = ask_bot()
    bot.handle(envelope(group_data("\ufffc hi", ts=1, mentions=[{**bot_mention(), "number": "+420999"}])))
    await finish_tasks(bot)
    assert bot.agent.questions == [("@Ušatec hi", "agentic")]


async def test_only_a_flood_of_messages_is_turned_away():
    bot = mention_bot()
    bot.agent.gate = asyncio.Event()
    for ts in range(1, ask_module.MAX_PENDING + 2):
        bot.handle(envelope(group_data(f"\ufffc {ts}", ts=ts, mentions=[bot_mention()])))
    await asyncio.sleep(0.01)
    assert len(bot.agent.questions) == ask_module.MAX_PENDING
    assert sum("already working on" in text for _, text, _ in bot.signal.sent) == 1
    bot.agent.gate.set()
    await finish_tasks(bot)
    assert bot._pending_questions == 0


@pytest.mark.parametrize("emoji, approved", [("👍🏽", True), ("👎", False)])
async def test_a_reaction_from_anyone_decides_what_the_agent_may_do(emoji, approved):
    bot = mention_bot(action="Buy cheese")
    bot.handle(envelope(group_data("\ufffc buy cheese", ts=1, mentions=[bot_mention()])))
    await asyncio.sleep(0.01)
    assert bot.signal.sent[-1][1].endswith("Buy cheese")
    asked_at = 10_000 + len(bot.signal.sent)

    def react(emoji, target, **extra):
        reaction = {"emoji": emoji, "targetAuthorUuid": "uuid-bot", "targetSentTimestamp": target, **extra}
        bot.handle(envelope({**group_data(None), "reaction": reaction}, name="Eve", uuid="uuid-eve"))

    react("👍", 1)  # another message
    react("❤️", asked_at)
    react("👍", asked_at, isRemove=True)
    react(emoji, asked_at)
    react("👍", asked_at)  # too late, the first one counts
    await finish_tasks(bot)
    assert bot.agent.decisions == [("approval-1", approved)]


async def test_a_reaction_that_beats_the_send_response_still_counts():
    bot = mention_bot(action="Buy cheese")
    send = bot.signal.send_group

    async def slow_send(group_id, text, **kwargs):
        timestamp = await send(group_id, text, **kwargs)
        reaction = {"emoji": "👍", "targetSentTimestamp": timestamp}
        bot.handle(envelope({**group_data(None), "reaction": reaction}, uuid="uuid-eve"))
        await asyncio.sleep(0)
        return timestamp

    bot.signal.send_group = slow_send
    bot.handle(envelope(group_data("\ufffc buy cheese", ts=1, mentions=[bot_mention()])))
    await finish_tasks(bot)
    assert bot.agent.decisions == [("approval-1", True)]
    assert bot._early_reactions == {}


async def test_a_picture_in_a_mention_is_known_to_replies():
    bot = mention_bot()
    bot.signal.files["cat.jpg"] = b"JPEG"
    picture = {"id": "cat.jpg", "contentType": "image/jpeg", "size": 4}
    bot.handle(envelope(group_data("\ufffc what is it?", ts=2, mentions=[bot_mention()], attachments=[picture])))
    await finish_tasks(bot)
    reply = quote("\ufffc what is it?", 2, uuid="uuid-alice", mentions=[bot_mention()])
    bot.handle(envelope(group_data("\ufffc what breed?", ts=3, mentions=[bot_mention()], quote=reply)))
    await finish_tasks(bot)
    assert bot.agent.contexts[-1].picture == "A black cat."


async def test_a_failure_still_posts_what_was_done():
    bot = mention_bot(error=AgentError("failed", "x", "Details", ("🧠 Remembered: Bob is vegan",)))
    bot.handle(envelope(group_data("\ufffc I'm vegan", ts=1, mentions=[bot_mention()])))
    await finish_tasks(bot)
    assert bot.signal.sent[-1][1] == "🧠 Remembered: Bob is vegan"


async def test_an_action_nobody_can_react_to_is_declined():
    bot = mention_bot(action="Buy cheese")

    async def unconfirmed(*args, **kwargs):
        return None

    bot.signal.send_group = unconfirmed
    bot.handle(envelope(group_data("\ufffc buy cheese", ts=1, mentions=[bot_mention()])))
    await finish_tasks(bot)
    assert bot.agent.decisions == [("approval-1", False)]


async def test_screenshots_and_notices_come_with_the_answer():
    bot = mention_bot(images=(b"\xff\xd8\xffJPEG",), notices=("🔑 sign in at https://a.example/?a_b_c=*1*",))
    bot.handle(envelope(group_data("\ufffc connect it", ts=1, mentions=[bot_mention()])))
    await finish_tasks(bot)
    # An edit can't add pictures, so the answer is a message of its own.
    _, answer, done, notice = bot.signal.sent
    assert done[1] == "✅ Done, see below"
    assert answer[2]["attachments"] == [("image/jpeg", b"\xff\xd8\xffJPEG")]
    # Markdown would eat the link's underscores and asterisks.
    assert notice[1].endswith("https://a.example/?a_b_c=*1*")
    assert notice[2]["markdown"] is False


def test_account_uuid(tmp_path):
    assert account_uuid(tmp_path, "+420999") is None
    (tmp_path / "data").mkdir()
    accounts = {"accounts": [{"number": "+420111", "uuid": "other"}, {"number": "+420999", "uuid": "uuid-bot"}]}
    (tmp_path / "data" / "accounts.json").write_text(json.dumps(accounts))
    assert account_uuid(tmp_path, "+420999") == "uuid-bot"
    assert account_uuid(tmp_path, "+420000") is None


# --- the live status ------------------------------------------------------------

def fast_updates(monkeypatch):
    monkeypatch.setattr(live_reply, "FIRST_GAP", 0.001)
    monkeypatch.setattr(live_reply, "GAP_GROWTH", 1)


async def ask_by_mention(bot):
    bot.handle(envelope(group_data("\ufffc cheese?", ts=1, mentions=[bot_mention()])))
    await finish_tasks(bot)
    return [(text, kwargs.get("edit_timestamp")) for _, text, kwargs in bot.signal.sent]


ANSWER = "Python 3.15 is out.\n\nSources:\n- https://www.python.org/downloads/"


async def test_the_reply_is_there_at_once_and_turns_into_the_answer(monkeypatch):
    fast_updates(monkeypatch)
    bot = mention_bot(statuses=("🔎 Searching", "🔌 Using linear"))
    # Every edit names the version before it.
    assert await ask_by_mention(bot) == [
        ("💭 Thinking…", None), ("🔎 Searching", 10_001), ("🔌 Using linear", 10_002), (ANSWER, 10_003),
    ]
    # Without the quote, an edit would remove it.
    assert {kwargs["quote_timestamp"] for _, _, kwargs in bot.signal.sent} == {1}


async def test_a_quick_answer_skips_statuses_that_nobody_would_have_read():
    assert await ask_by_mention(mention_bot(statuses=("🔎 Searching",))) == [("💭 Thinking…", None), (ANSWER, 10_001)]


async def test_a_slow_answer_is_a_message_of_its_own(monkeypatch):
    monkeypatch.setattr(live_reply, "MAX_EDITED_ANSWER_SECONDS", -1)
    assert await ask_by_mention(mention_bot()) == [("💭 Thinking…", None), (ANSWER, None), ("✅ Done, see below", 10_001)]


async def test_a_long_status_goes_on_in_a_new_message_before_signals_edit_limit(monkeypatch):
    fast_updates(monkeypatch)
    sent = await ask_by_mention(mention_bot(statuses=[f"Step {i}" for i in range(20)]))
    starts = [i for i, (_, edited) in enumerate(sent) if edited is None] + [len(sent)]
    assert len(starts) > 2
    # Every message with its edits, the answer included.
    assert max(end - start - 1 for start, end in zip(starts, starts[1:])) <= live_reply.MAX_STATUS_EDITS + 1
    assert sent[-1][0] == ANSWER


async def test_an_answer_survives_a_failed_status_message():
    bot = mention_bot()
    send = bot.signal.send_group
    failures = [httpx.ConnectError("down")]

    async def flaky(*args, **kwargs):
        if failures:
            raise failures.pop()
        return await send(*args, **kwargs)

    bot.signal.send_group = flaky
    assert await ask_by_mention(bot) == [(ANSWER, None)]


# --- replies to the bot ---------------------------------------------------------

def bot_quote(text, ts):
    return quote(text, ts, uuid="uuid-bot")


async def test_a_reply_to_an_answer_needs_no_mention():
    bot = mention_bot()
    await ask_by_mention(bot)
    # Whichever version of the edited message Signal quotes.
    for ts, version in ((2, 10_001), (3, 10_002)):
        await send_reply(bot, "and 3.16?", ts, bot_quote("Python 3.15 is out.", version))
    assert [q for q, _ in bot.agent.questions] == ["@Ušatec cheese?", "and 3.16?", "and 3.16?"]
    assert bot.agent.contexts[-1] == ReplyContext("Python 3.15 is out.", "Python 3.15 is out.")
    assert bot.store.last_before(GROUP, 99, 10) == []


async def test_replies_that_arent_for_the_bot():
    bot = mention_bot()
    await send_command(bot, "/macka", 1)
    await send_reply(bot, "what a cat", 2, bot_quote("", 10_001))
    await ask_by_mention(bot)
    answer = 10_000 + len(bot.signal.sent)
    asked = len(bot.agent.questions)
    await send_reply(bot, "nice", 3, quote("a message by Bob", 5))
    # A command, a sticker, and the bot's own message on a linked device.
    await send_reply(bot, "/kachna", 4, bot_quote("Python", answer))
    bot.handle(envelope(group_data(None, ts=6, quote=bot_quote("Python", answer), sticker={"packId": "ab", "stickerId": 1})))
    bot.handle(envelope(group_data("hi", ts=7, quote=bot_quote("Python", answer)), uuid="+420999"))
    await finish_tasks(bot)
    assert len(bot.agent.questions) == asked


async def test_the_bot_still_knows_its_messages_after_a_restart(tmp_path):
    before = MessageStore(str(tmp_path / "db"), 10)
    before.add_conversation_message(GROUP, 5)
    before.close()
    bot = mention_bot()
    bot.store = MessageStore(str(tmp_path / "db"), 10)
    await send_reply(bot, "go on", 6, bot_quote("Once upon a time", 5))
    assert [q for q, _ in bot.agent.questions] == ["go on"]


@pytest.mark.parametrize("text, approved", [("Yes!", True), ("jo", True), ("ne.", False)])
async def test_a_plain_reply_decides_what_the_agent_may_do(text, approved):
    bot = mention_bot(action="Buy cheese")
    bot.handle(envelope(group_data("\ufffc buy cheese", ts=1, mentions=[bot_mention()])))
    await asyncio.sleep(0.01)
    request = 10_000 + len(bot.signal.sent)
    await send_reply(bot, text, 2, bot_quote("Should I do this?", request))
    assert bot.agent.decisions == [("approval-1", approved)]
    assert len(bot.agent.questions) == 1


# --- stopping -------------------------------------------------------------------

@pytest.mark.parametrize("target", ["question", "first status", "edited status"])
async def test_a_cross_stops_the_bot(monkeypatch, target):
    fast_updates(monkeypatch)
    monkeypatch.setattr(live_reply, "MAX_EDITED_ANSWER_SECONDS", -1)  # as if it took long
    bot = mention_bot(statuses=("🔎 Searching",))
    bot.agent.gate = asyncio.Event()
    bot.handle(envelope(group_data("\ufffc research cheese", ts=1, mentions=[bot_mention()])))
    await asyncio.sleep(0.05)
    timestamp = {"question": 1, "first status": 10_001, "edited status": 10_002}[target]
    reaction = {"emoji": "❌", "targetSentTimestamp": timestamp}
    bot.handle(envelope({**group_data(None), "reaction": reaction}, uuid="uuid-eve"))
    await finish_tasks(bot)
    # Nobody has to be told twice, so it's an edit and no new message.
    assert [(text, kwargs.get("edit_timestamp")) for _, text, kwargs in bot.signal.sent][-1] == ("🛑 Stopped.", 10_002)
    assert bot._working == {} and bot._pending_questions == 0


async def test_a_cross_only_stops_what_its_on():
    bot = mention_bot()
    bot.agent.gate = asyncio.Event()
    for ts in (1, 2):
        bot.handle(envelope(group_data(f"\ufffc {ts}", ts=ts, mentions=[bot_mention()])))
    await asyncio.sleep(0.01)
    for target in (1, 777):
        reaction = {"emoji": "❌", "targetSentTimestamp": target}
        bot.handle(envelope({**group_data(None), "reaction": reaction}, uuid="uuid-eve"))
    await asyncio.sleep(0.01)
    bot.agent.gate.set()
    await finish_tasks(bot)
    texts = [text for _, text, _ in bot.signal.sent]
    assert texts.count("🛑 Stopped.") == 1 and texts.count(ANSWER) == 1


async def test_a_reply_to_a_running_answer_says_which_one_its_about():
    bot = mention_bot()
    bot.agent.gate = asyncio.Event()
    bot.handle(envelope(group_data("\ufffc research cheese", ts=1, mentions=[bot_mention()])))
    await asyncio.sleep(0.01)
    # To the status, then to the question itself, and to something else.
    bot.handle(envelope(group_data("why so long?", ts=2, quote=bot_quote("💭 Thinking…", 10_001))))
    bot.handle(envelope(group_data("\ufffc what's up?", ts=3, mentions=[bot_mention()], quote=quote("research", 1))))
    bot.handle(envelope(group_data("\ufffc hi", ts=4, mentions=[bot_mention()], quote=quote("hello", 777))))
    await asyncio.sleep(0.01)
    assert sorted(bot.agent.runs) == [("1", None), ("2", "1"), ("3", "1"), ("4", None)]
    bot.agent.gate.set()
    await finish_tasks(bot)
    # Once it's done, there's nothing to look at any more.
    await send_reply(bot, "thanks", 5, bot_quote("Python", 10_001))
    assert bot.agent.runs[-1] == ("5", None)


@pytest.mark.parametrize("text, answered", [
    ("silent lol look at this", False), ("Silent: he's wrong", False), ("SILENT", False),
    ("silently judging you", True), ("why so silent?", True),
])
async def test_a_reply_that_starts_with_silent_is_ordinary_chat(text, answered):
    bot = mention_bot()
    bot.store.add_conversation_message(GROUP, 5)
    await send_reply(bot, text, 6, bot_quote("Python 3.15 is out.", 5))
    assert bool(bot.agent.questions) == answered
    assert bool(bot.signal.sent) == answered
    assert len(bot.store.last_before(GROUP, 99, 10)) == (0 if answered else 1)


async def test_tokens_of_the_bots_own_model_calls_reach_the_agent():
    sent = []

    def agent_handler(request: httpx.Request):
        assert request.url.path == "/usage"
        sent.append(json.loads(request.content))
        return httpx.Response(204)

    def llm_handler(request: httpx.Request):
        headers = {"x-litellm-response-cost": "0.5"}
        if request.url.path.endswith("/systemone"):
            answer = {"answers": {"answer": {"choice": "a", "confidence": 0.9}}, "usage": {"input_tokens": 86, "output_tokens": 0}}
            return httpx.Response(200, json=answer, headers=headers)
        usage = {"prompt_tokens": 54, "completion_tokens": 49, "prompt_tokens_details": {"cached_tokens": 20}}
        return httpx.Response(200, json={"choices": [{"message": {"content": "Hi"}}], "usage": usage}, headers=headers)

    agent = AgentClient("http://agent:8787", transport=httpx.MockTransport(agent_handler))
    llm = LLMClient("http://llm/v1", None, 10, on_use=agent.count)
    llm._http._transport = httpx.MockTransport(llm_handler)
    assert await llm.summarize("[t] A: hi", "deepseek") == "Hi"
    await llm.choose("hi", "Which?", {"a": "A"}, "vllm-sr-d3")
    await agent.close()
    assert sent == [
        {"model": "deepseek", "input": 54, "cached": 20, "output": 49, "cost": 0.5},
        {"model": "vllm-sr-d3", "input": 86, "cached": 0, "output": 0, "cost": 0.5},
    ]


async def test_a_summary_doesnt_need_its_tokens_counted():
    def down(request: httpx.Request):
        raise httpx.ConnectError("no agent")

    agent = AgentClient("http://agent:8787", transport=httpx.MockTransport(down))
    llm = LLMClient("http://llm/v1", None, 10, on_use=agent.count)
    for usage in ({"prompt_tokens": 1, "completion_tokens": 1}, None, "odd"):
        body = {"choices": [{"message": {"content": "Hi"}}], "usage": usage}
        llm._http._transport = httpx.MockTransport(lambda r, body=body: httpx.Response(200, json=body))
        assert await llm.summarize("[t] A: hi", "deepseek") == "Hi"
    await agent.close()
