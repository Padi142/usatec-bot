"""Shared normalization for text commands parsed by the bot."""

import re
import unicodedata

_COMMAND_RE = re.compile(r"^(\s*)(/\S+)(.*)$", re.DOTALL)


def normalize_command(text: str) -> str:
    """Casefold the command word and remove its diacritics, leaving its arguments untouched.

    Every text-command parser applies this before matching its command name. This makes
    ASCII spellings of accented commands work without changing case-sensitive arguments.
    """
    match = _COMMAND_RE.match(text)
    if match is None:
        return text
    decomposed = unicodedata.normalize("NFKD", match[2])
    command = "".join(char for char in decomposed if unicodedata.category(char) != "Mn")
    return f"{match[1]}{command.casefold()}{match[3]}"
