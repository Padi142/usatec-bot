"""Messages for the bot: mentions, replies to it, and /ask or /prompt. The agent in agent/ answers them all
(see its src/server.ts).

The agent only ever gets the message addressed to the bot, its sender's display name, the message
it replies to (if any) and a model slug, never other messages of the group. It runs in its own
container, without the bot's secrets.
"""

import asyncio
import base64
import binascii
import json
import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import asdict, dataclass
from typing import Literal

import httpx

from .llm import ModelUse, redact
from .memory import Fact, Facts, MemoryAdd, MemoryEdit, MemoryRemove, MemoryShow

log = logging.getLogger(__name__)

ASK_RE = re.compile(r"^\s*/(?:ask|prompt)(?:\s+(.*?))?\s*$", re.IGNORECASE | re.DOTALL)

# The model slugs the agent accepts (agent/src/agent.ts), so a stranger one is never picked.
MODEL_SLUG_RE = re.compile(r"[A-Za-z0-9._:/-]{1,100}")
# The agent gives up after 8 hours; this leaves it time to say so.
ASK_TIMEOUT = 28830.0
MAX_SOURCES = 5
# How long the agent may hold a request for its next message. It answers after 25 s at the latest.
OUTBOX_TIMEOUT = 40.0
# The longest message that the agent gets. Keys and sign-in addresses have to fit.
MAX_MESSAGE_CHARS = 16_000
# Messages answered at the same time. Only there so that a flood of them can't use up everything.
MAX_PENDING = 15


@dataclass(frozen=True)
class ReplyContext:
    """The message that one for the bot replies to, as the agent gets it. Never its author. Has text, a picture or both."""
    text: str  # its text, with mentions shown as @Name
    raw: str  # its text as its sender wrote it, mentions still placeholders
    picture: str | None = None  # what the vision model read in its pictures, on one line


def parse_ask_command(text: str) -> str | None:
    """What follows /ask or /prompt, which do the same as a mention. Empty for the command alone, None for other messages.

    It can start with a model slug, see split_model.
    """
    m = ASK_RE.match(text)
    return (m[1] or "") if m else None


def split_model(text: str, slugs: Sequence[str]) -> tuple[str | None, str]:
    """Take a leading model slug off a question, if it names one of slugs (in any case).

    Returns (the exact slug or None, the question). A question of one word is never a slug.
    """
    words = text.split(maxsplit=1)
    if len(words) < 2:
        return None, text
    first, rest = words
    slug = next((s for s in slugs if s.lower() == first.lower()), None)
    return (slug, rest) if slug is not None else (None, text)


@dataclass(frozen=True)
class Source:
    title: str
    url: str


@dataclass(frozen=True)
class AskAnswer:
    answer: str
    sources: tuple[Source, ...]
    search: bool  # whether the agent had web search, or could only fetch pages
    model: str
    # Lines to send exactly as they are, like sign-in links.
    notices: tuple[str, ...] = ()
    # Pictures and screenshots, in any format.
    images: tuple[bytes, ...] = ()


@dataclass(frozen=True)
class OutboxMessage:
    """Something the agent wants to post without being asked: a reminder, a job's result or its request to confirm something."""
    id: str
    group_id: str
    text: str
    markdown: bool
    images: tuple[bytes, ...] = ()  # in any format
    approval_id: str | None = None  # set when the group has to confirm what text says


# Called with an approval's id and what the agent wants to do, for the group to confirm.
OnApproval = Callable[[str, str], Awaitable[None]]

# Called with what the agent is doing right now, in a few words.
OnStatus = Callable[[str], None]

AgentErrorCode = Literal["unavailable", "tools_unsupported", "timeout", "busy", "failed"]


# A report longer than this is cut, so a broken agent can't make the bot post a wall of text.
MAX_REPORT_CHARS = 2000


class AgentError(Exception):
    def __init__(self, code: AgentErrorCode, detail: str, report: str | None = None, notices: tuple[str, ...] = ()):
        super().__init__(f"{code}: {detail}")
        self.code = code
        # What went wrong, from the agent, for the group. None when the agent didn't send one.
        self.report = report
        # Lines the group has to get anyway, about what was done before it failed.
        self.notices = notices


class FactError(Exception):
    """Why the agent refused to change its facts, as text for the group."""


_FACT_ERRORS = {
    "full": "My memory is full. Remove something first, /memory shows what's there.",
    "looks_like_key": "That looks like a key or password, and everyone can see facts. Send it to me in a normal message and I'll store it safely.",
    "not_found": "I don't have a fact with that number. /memory shows them all.",
}

_ERROR_CODES: dict[str, AgentErrorCode] = {"tools_unsupported": "tools_unsupported", "timeout": "timeout"}


class AgentClient:
    """HTTP client for the agent service, which only listens on the compose network."""

    def __init__(self, base_url: str, timeout: float = ASK_TIMEOUT, transport: httpx.AsyncBaseTransport | None = None):
        self._http = httpx.AsyncClient(base_url=base_url, timeout=timeout, transport=transport)
        self._counting: set[asyncio.Task[None]] = set()

    async def close(self) -> None:
        await asyncio.gather(*self._counting)
        await self._http.aclose()

    async def ask(
        self,
        question: str,
        model: str,
        context: ReplyContext | None = None,
        *,
        group_id: str | None = None,
        run: str | None = None,
        about: str | None = None,
        sender: str | None = None,
        picture: str | None = None,
        on_approval: OnApproval | None = None,
        on_status: OnStatus | None = None,
    ) -> AskAnswer:
        """The agent's answer. Raises AgentError.

        group_id is where later messages about it go, like reminders. The model never sees it.
        run names this question while the agent works on it, and about is the run whose message it replies to,
        so that people can ask what the bot is up to.
        context is the chat message the question replies to, and picture describes the question's own
        pictures. The agent waits at an approval until decide() is called with its id, or gives up on it.
        """
        body: dict[str, object] = {"question": question, "model": model}
        for name, value in (("group", group_id), ("run", run), ("about", about)):
            if value:
                body[name] = value
        if sender:
            body["sender"] = sender[:200]
        if picture:
            body["picture"] = picture
        if context is not None:
            fields = {"text": context.text, "raw": context.raw, "picture": context.picture}
            body["quote"] = {name: value for name, value in fields.items() if value}
        try:
            async with self._http.stream("POST", "/ask", json=body) as resp:
                if resp.status_code != 200:
                    raise AgentError("busy" if resp.status_code == 429 else "failed", f"HTTP {resp.status_code}")
                async for line in resp.aiter_lines():
                    event = _event(line)
                    match event.get("type"):
                        case "approval" if on_approval is not None:
                            await on_approval(str(event.get("id")), str(event.get("action")))
                        case "status" if on_status is not None:
                            on_status(str(event.get("status")))
                        case "answer":
                            return _answer(event, model)
                        case "error":
                            code = str(event.get("error"))
                            raise AgentError(
                                _ERROR_CODES.get(code, "failed"), code, _report(event.get("report")), _notices(event),
                            )
        except httpx.TimeoutException as e:
            raise AgentError("timeout", type(e).__name__) from e
        except httpx.HTTPError as e:
            raise AgentError("unavailable", f"{type(e).__name__}: {redact(str(e))}") from e
        raise AgentError("failed", "The agent stopped without an answer")

    async def decide(self, approval_id: str, approved: bool) -> bool:
        """Tell the agent what the group decided. False when it no longer waits for it. Raises AgentError."""
        try:
            resp = await self._http.post(f"/approvals/{approval_id}", json={"approved": approved}, timeout=10)
        except httpx.HTTPError as e:
            raise AgentError("unavailable", type(e).__name__) from e
        return resp.status_code == 200

    async def facts(self, command: MemoryShow | MemoryAdd | MemoryEdit | MemoryRemove, sender: str) -> Facts:
        """Carry out a /memory command and return the facts it was about. Raises FactError or AgentError."""
        match command:
            case MemoryShow():
                body: dict[str, object] = {"action": "list"}
            case MemoryAdd(fact=fact):
                body = {"action": "add", "fact": fact, "sender": sender}
            case MemoryEdit(id=id, fact=fact):
                body = {"action": "edit", "id": id, "fact": fact, "sender": sender}
            case MemoryRemove(ids=ids):
                body = {"action": "remove", "ids": ids}
        try:
            resp = await self._http.post("/facts", json=body, timeout=10)
        except httpx.HTTPError as e:
            raise AgentError("unavailable", type(e).__name__) from e
        try:
            data = resp.json()
            if resp.status_code == 409:
                raise FactError(_FACT_ERRORS[data["error"]])
            if resp.status_code != 200:
                raise AgentError("failed", f"HTTP {resp.status_code}")
            return Facts(tuple(Fact(f["id"], f["fact"], f["added_by"]) for f in data["facts"]), data["used"], data["max"])
        except (ValueError, KeyError, TypeError) as e:
            raise AgentError("failed", f"Malformed facts: {type(e).__name__}") from e

    def count(self, use: ModelUse) -> None:
        """Have the agent add a model call that the bot made itself to the tokens used. Nobody waits for it."""
        task = asyncio.create_task(self._count(use))
        self._counting.add(task)
        task.add_done_callback(self._counting.discard)

    async def _count(self, use: ModelUse) -> None:
        try:
            (await self._http.post("/usage", json=asdict(use), timeout=10)).raise_for_status()
        except httpx.HTTPError as e:
            log.warning("Counting tokens failed: %s", type(e).__name__)

    async def next_message(self, *, model: str | None = None, sent: str | None = None, failed: str | None = None) -> OutboxMessage | None:
        """Wait for the next message to post, or None when there's none for now. Raises AgentError.

        sent or failed is the id of the last one, which the agent keeps until it hears that it was posted.
        model is the one for background jobs, None for the agent's default.
        """
        outcome = {name: value for name, value in (("sent", sent), ("failed", failed), ("model", model)) if value is not None}
        try:
            resp = await self._http.post("/outbox", json=outcome, timeout=OUTBOX_TIMEOUT)
        except httpx.HTTPError as e:
            raise AgentError("unavailable", type(e).__name__) from e
        if resp.status_code == 204:
            return None
        if resp.status_code != 200:
            raise AgentError("failed", f"HTTP {resp.status_code}")
        try:
            data = resp.json()
            return OutboxMessage(
                str(data["id"]), str(data["group"]), str(data["text"]), bool(data["markdown"]),
                tuple(base64.b64decode(i, validate=True) for i in data["images"]), data.get("approval"),
            )
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            raise AgentError("failed", f"Malformed message: {type(e).__name__}") from e


def _event(line: str) -> dict:
    try:
        event = json.loads(line)
    except ValueError as e:
        raise AgentError("failed", "Malformed event") from e
    if not isinstance(event, dict):
        raise AgentError("failed", "Malformed event")
    return event


def _notices(data: dict) -> tuple[str, ...]:
    notices = data.get("notices")
    return tuple(str(n) for n in notices) if isinstance(notices, list) else ()


def _answer(data: dict, model: str) -> AskAnswer:
    try:
        answer = data["answer"]
        if not isinstance(answer, str) or not answer.strip():
            raise ValueError("no answer")
        sources = tuple(
            Source(str(s.get("title") or s["url"]), str(s["url"]))
            for s in data.get("sources") or []
            if isinstance(s, dict) and isinstance(s.get("url"), str) and s["url"].startswith(("https://", "http://"))
        )
        images = tuple(base64.b64decode(i, validate=True) for i in data.get("images") or [])
        return AskAnswer(
            answer.strip(), sources, bool(data.get("search")), str(data.get("model") or model), _notices(data), images,
        )
    except (ValueError, KeyError, TypeError, AttributeError, binascii.Error) as e:
        raise AgentError("failed", f"Malformed answer: {type(e).__name__}") from e


def _report(report: object) -> str | None:
    """The report in an agent error, cut to MAX_REPORT_CHARS, or None."""
    if not isinstance(report, str) or not report.strip():
        return None
    report = report.strip()
    return report if len(report) <= MAX_REPORT_CHARS else report[:MAX_REPORT_CHARS] + "…"


def format_answer(answer: AskAnswer, model_note: str | None = None) -> str:
    """The reply: the answer, its sources as a short list of URLs, and notes about how it was made."""
    parts = [answer.answer]
    if answer.sources:
        parts.append("Sources:\n" + "\n".join(f"- {s.url}" for s in answer.sources[:MAX_SOURCES]))
    notes = []
    if model_note is not None:
        notes.append(model_note)
    if not answer.search:
        notes.append("web search isn't set up, so I could only read pages")
    if notes:
        parts.append(f"({', '.join(notes)})")
    return "\n\n".join(parts)
