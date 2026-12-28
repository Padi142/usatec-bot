"""Shared normalization for text commands parsed by the bot."""

import re
import unicodedata

_COMMAND_RE = re.compile(r"^(\s*)(/\S+)(.*)$", re.DOTALL)


def plain(text: str) -> str:
    """Casefolded and without diacritics, to compare texts the way people type them on a phone."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(char for char in decomposed if unicodedata.category(char) != "Mn").casefold()


def normalize_command(text: str) -> str:
    """Casefold the command word and remove its diacritics, leaving its arguments untouched.

    The dispatch boundary applies this before matching any command name. This makes
    ASCII spellings of accented commands work without changing case-sensitive arguments.
    """
    match = _COMMAND_RE.match(text)
    if match is None:
        return text
    return f"{match[1]}{plain(match[2])}{match[3]}"
