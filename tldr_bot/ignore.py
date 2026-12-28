"""/ignore and /unignore: people the bot leaves alone."""

import json
import re

IGNORE_RE = re.compile(r"^\s*/(un)?ignore(?!\S)", re.IGNORECASE)

IGNORE_USAGE = "/ignore @Name makes me ignore someone. Anyone can undo it with /unignore @Name, and they can with just /unignore."


def parse_ignore_command(text: str) -> bool | None:
    """True for /ignore, False for /unignore, None for anything else. Who it's about comes from the message's mentions."""
    m = IGNORE_RE.match(text)
    return None if m is None else m[1] is None


def load_ignored(raw: str | None) -> tuple[str, ...]:
    """The Signal ids of the ignored people from their stored JSON, in the order they were added."""
    return tuple(json.loads(raw)) if raw else ()


def dump_ignored(ids: tuple[str, ...]) -> str:
    return json.dumps(ids)
