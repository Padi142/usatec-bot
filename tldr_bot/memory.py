"""/memory: show and edit the facts the agent remembers, without asking the model. They live in the agent's database."""

import re
from dataclasses import dataclass

from .commands import plain

MEMORY_RE = re.compile(r"^\s*/(?:memory|pamet)(?:\s+(.*?))?\s*$", re.IGNORECASE | re.DOTALL)
# The agent's limit for one fact (agent/src/store.ts).
MAX_FACT_CHARS = 500

MEMORY_USAGE = (
    "/memory shows everything I remember, /memory find <text> only what matches.\n"
    "/memory add <fact> saves a fact.\n"
    "/memory edit 3 <fact> rewords fact 3.\n"
    "/memory remove 3 5 deletes facts 3 and 5."
)


@dataclass(frozen=True)
class MemoryShow:
    search: str | None = None  # None means "show everything"


@dataclass(frozen=True)
class MemoryAdd:
    fact: str


@dataclass(frozen=True)
class MemoryEdit:
    id: int
    fact: str


@dataclass(frozen=True)
class MemoryRemove:
    ids: tuple[int, ...]


@dataclass(frozen=True)
class MemoryUsage:
    pass


MemoryCommand = MemoryShow | MemoryAdd | MemoryEdit | MemoryRemove | MemoryUsage


@dataclass(frozen=True)
class Fact:
    id: int
    fact: str
    added_by: str


@dataclass(frozen=True)
class Facts:
    """What a /memory command was about: all facts, or those it added, edited or removed."""
    facts: tuple[Fact, ...]
    used: int  # characters of all facts together
    max: int


def parse_memory_command(text: str) -> MemoryCommand | None:
    """Parse "/memory [...]", or its alias /paměť. Returns None for other commands."""
    m = MEMORY_RE.match(text)
    if m is None:
        return None
    if not m[1]:
        return MemoryShow()
    action, _, rest = m[1].partition(" ")
    rest = rest.strip()
    match action.lower():
        case "find" if rest:
            return MemoryShow(rest)
        case "add" if rest:
            return MemoryAdd(rest)
        case "edit" if edit := re.fullmatch(r"(\d{1,9})\s+(.+)", rest, re.DOTALL):
            return MemoryEdit(int(edit[1]), edit[2])
        case "remove" | "delete" | "forget" if re.fullmatch(r"\d{1,9}(?:[\s,]+\d{1,9})*", rest):
            return MemoryRemove(tuple(dict.fromkeys(int(i) for i in re.findall(r"\d+", rest))))
    return MemoryUsage()


def format_facts(result: Facts, search: str | None = None) -> str:
    """The list for /memory, with the numbers that edit and remove take."""
    facts = [f for f in result.facts if search is None or plain(search) in plain(f.fact)]
    if not facts:
        return f"I don't remember anything about {search}." if search else f"I don't remember anything yet.\n\n{MEMORY_USAGE}"
    heading = f"🧠 {len(facts)} {'fact' if len(facts) == 1 else 'facts'}"
    if search is None:
        heading += f", {result.used:,} of {result.max:,} characters"
    lines = "\n".join(f"{f.id}. {f.fact} ({f.added_by})" for f in facts)
    return f"{heading}\n\n{lines}"
