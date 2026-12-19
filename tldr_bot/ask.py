"""/ask: answer a question with the web-research agent in agent/ (see its src/server.ts).

The agent only ever gets the question text, the message it replies to (if any) and a model
slug: no chat history, no names, no secrets. It runs in its own container with nothing but
the LLM, Exa and E2B keys.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

import httpx

from .llm import ReplyContext, redact

ASK_RE = re.compile(r"^\s*/ask(?:\s+(.*?))?\s*$", re.IGNORECASE | re.DOTALL)

# The model slugs the agent accepts (agent/src/agent.ts), so a stranger one is never picked.
MODEL_SLUG_RE = re.compile(r"[A-Za-z0-9._:/-]{1,100}")
MAX_QUESTION_CHARS = 1000
# Questions answered at once, across all groups. Research takes many model calls.
MAX_PARALLEL_ASKS = 1
# The agent gives up after 600 s; this leaves it time to say so.
ASK_TIMEOUT = 610.0
MAX_SOURCES = 5


@dataclass(frozen=True)
class AskCommand:
    text: str | None = None  # everything after /ask, possibly starting with a model slug; None shows the usage


def parse_ask_command(text: str) -> AskCommand | None:
    """Parse "/ask [slug] <question>". Returns None for other commands.

    Whether the first word is a slug depends on the model list, see split_model.
    """
    m = ASK_RE.match(text)
    return AskCommand(text=m[1] or None) if m else None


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


AgentErrorCode = Literal["unavailable", "tools_unsupported", "timeout", "busy", "failed"]


# A report longer than this is cut, so a broken agent can't make the bot post a wall of text.
MAX_REPORT_CHARS = 2000


class AgentError(Exception):
    def __init__(self, code: AgentErrorCode, detail: str, report: str | None = None):
        super().__init__(f"{code}: {detail}")
        self.code = code
        # What went wrong, from the agent, for the group. None when the agent didn't send one.
        self.report = report


_STATUS_CODES: dict[int, AgentErrorCode] = {422: "tools_unsupported", 429: "busy", 504: "timeout"}


class AgentClient:
    """HTTP client for the agent service, which only listens on the compose network."""

    def __init__(self, base_url: str, timeout: float = ASK_TIMEOUT, transport: httpx.AsyncBaseTransport | None = None):
        self._http = httpx.AsyncClient(base_url=base_url, timeout=timeout, transport=transport)

    async def close(self) -> None:
        await self._http.aclose()

    async def ask(self, question: str, model: str, context: ReplyContext | None = None) -> AskAnswer:
        """The agent's answer. context is the chat message the question replies to. Raises AgentError."""
        body: dict[str, object] = {"question": question, "model": model}
        if context is not None:
            fields = {"text": context.text, "raw": context.raw, "picture": context.picture}
            body["quote"] = {name: value for name, value in fields.items() if value}
        try:
            resp = await self._http.post("/ask", json=body)
        except httpx.TimeoutException as e:
            raise AgentError("timeout", type(e).__name__) from e
        except httpx.HTTPError as e:
            raise AgentError("unavailable", f"{type(e).__name__}: {redact(str(e))}") from e
        if resp.status_code != 200:
            # The status says which error it is. The agent may add a report of what went wrong.
            raise AgentError(_STATUS_CODES.get(resp.status_code, "failed"), f"HTTP {resp.status_code}", _report(resp))
        try:
            data = resp.json()
            answer = data["answer"]
            if not isinstance(answer, str) or not answer.strip():
                raise ValueError("no answer")
            sources = tuple(
                Source(str(s.get("title") or s["url"]), str(s["url"]))
                for s in data.get("sources") or []
                if isinstance(s, dict) and isinstance(s.get("url"), str) and s["url"].startswith(("https://", "http://"))
            )
            return AskAnswer(answer.strip(), sources, bool(data.get("search")), str(data.get("model") or model))
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            raise AgentError("failed", f"Malformed response: {type(e).__name__}") from e


def _report(resp: httpx.Response) -> str | None:
    """The report in an agent error response, or None."""
    try:
        report = resp.json().get("report")
    except (ValueError, AttributeError):
        return None
    if not isinstance(report, str) or not report.strip():
        return None
    report = report.strip()
    return report if len(report) <= MAX_REPORT_CHARS else report[:MAX_REPORT_CHARS] + "…"


def format_answer(answer: AskAnswer, model_note: str | None) -> str:
    """The reply: the answer, its sources as a short list of URLs, and notes about how it was made."""
    parts = [answer.answer]
    if answer.sources:
        parts.append("Sources:\n" + "\n".join(f"- {s.url}" for s in answer.sources[:MAX_SOURCES]))
    notes = []
    if model_note is not None:
        notes.append(f"using {model_note}")
    if not answer.search:
        notes.append("web search isn't set up, so I could only read pages")
    if notes:
        parts.append(f"({', '.join(notes)})")
    return "\n\n".join(parts)
