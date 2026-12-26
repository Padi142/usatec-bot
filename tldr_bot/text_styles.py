"""Turn the Markdown that LLMs write into Signal text styles.

Signal doesn't render Markdown, but it has native styles (bold, italic, strikethrough,
monospace, spoiler). signal-cli-rest-api's /v2/send applies them with `text_mode: "styled"`,
which parses its own markup (**bold**, *italic*, ~strike~, `mono`, ||spoiler||) into ranges.
That markup isn't Markdown and has quirks of its own, so we parse the Markdown here into
styled spans and write them back out in markup that parser reads exactly as meant.
"""

import re
from dataclasses import dataclass
from enum import Enum


class Style(Enum):
    # Values are the markers signal-cli-rest-api's styled mode uses.
    BOLD = "**"
    ITALIC = "*"
    STRIKETHROUGH = "~"
    MONOSPACE = "`"
    SPOILER = "||"


@dataclass(frozen=True)
class Span:
    text: str
    styles: frozenset[Style] = frozenset()


# Inline delimiters, longest first so "**" isn't read as two "*".
_DELIMITERS: tuple[tuple[str, frozenset[Style]], ...] = (
    ("***", frozenset({Style.BOLD, Style.ITALIC})),
    ("___", frozenset({Style.BOLD, Style.ITALIC})),
    ("**", frozenset({Style.BOLD})),
    ("__", frozenset({Style.BOLD})),
    ("~~", frozenset({Style.STRIKETHROUGH})),
    ("||", frozenset({Style.SPOILER})),
    ("*", frozenset({Style.ITALIC})),
    ("_", frozenset({Style.ITALIC})),
)
# Only markup characters: "\\" stays two backslashes, so paths like \\server survive.
_ESCAPABLE = set("`*_~|[]")
_LINK_RE = re.compile(r"\[([^\]\n]+)\]\(([^)\s]+)\)")
_URL_RE = re.compile(r"https?://[^\s<>]+[^\s<>.,;:!?)\]'\"]")
# Only ``` fences: a line like "~~~5 min" is text. A closing fence has no info string.
_FENCE_OPEN_RE = re.compile(r"^\s{0,3}```[^`]*$")
_FENCE_CLOSE_RE = re.compile(r"^\s{0,3}```\s*$")
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.*?)(?:\s+#+)?\s*$")
_BULLET_RE = re.compile(r"^(\s*)[-*+]\s+(.*)$")


def parse_markdown(text: str) -> list[Span]:
    """Split Markdown into plain-text spans with the styles each one has.

    Covers emphasis, strikethrough, spoilers, code spans and blocks, headings (bold),
    bullets ("• ") and links ("text (url)"). Anything that isn't clearly Markdown, like the
    asterisks in "2*3*4" or the underscores in snake_case, stays as written.
    """
    spans: list[Span] = []
    in_fence = False
    paragraph: list[str] = []  # plain lines, parsed together so emphasis can span lines

    def flush_paragraph() -> None:
        if paragraph:
            spans.extend(_inline("\n".join(paragraph), frozenset()))
            paragraph.clear()

    def newline() -> None:
        flush_paragraph()
        if spans:
            spans.append(Span("\n"))

    first = True
    for line in text.split("\n"):
        if (_FENCE_CLOSE_RE if in_fence else _FENCE_OPEN_RE).match(line):
            in_fence = not in_fence
            continue  # the fence line itself isn't shown
        heading = None if in_fence else _HEADING_RE.match(line)
        bullet = None if in_fence or heading else _BULLET_RE.match(line)
        if in_fence or heading or bullet or not line.strip():
            if not first:
                newline()
            if in_fence:
                spans.append(Span(line, frozenset({Style.MONOSPACE})))
            elif heading:
                spans.extend(_inline(heading[1], frozenset({Style.BOLD})))
            elif bullet:
                spans.append(Span(f"{bullet[1]}• "))
                spans.extend(_inline(bullet[2], frozenset()))
            else:
                spans.append(Span(line))
        elif paragraph:
            paragraph.append(line)
        else:
            if not first:
                newline()
            paragraph.append(line)
        first = False
    flush_paragraph()
    return _merge(spans)


def _inline(s: str, styles: frozenset[Style]) -> list[Span]:
    spans: list[Span] = []
    literal: list[str] = []

    def flush() -> None:
        if literal:
            spans.append(Span("".join(literal), styles))
            literal.clear()

    i = 0
    while i < len(s):
        ch = s[i]
        if ch == "\\" and i + 1 < len(s) and s[i + 1] in _ESCAPABLE:
            literal.append(s[i + 1])
            i += 2
            continue
        if ch == "`":
            run = _run_length(s, i, "`")
            close = s.find("`" * run, i + run)
            while close != -1 and _run_length(s, close, "`") != run:
                close = s.find("`" * run, close + _run_length(s, close, "`"))
            if close == -1:
                literal.append("`" * run)
                i += run
                continue
            code = s[i + run : close]
            if len(code) > 1 and code.startswith(" ") and code.endswith(" ") and code.strip():
                code = code[1:-1]
            flush()
            spans.append(Span(code, styles | {Style.MONOSPACE}))
            i = close + run
            continue
        if url := _URL_RE.match(s, i):
            literal.append(url[0])  # never style inside a URL
            i = url.end()
            continue
        if ch == "[" and (link := _LINK_RE.match(s, i)):
            flush()
            label, url = link[1], link[2]
            spans += _inline(label, styles)
            if label != url:
                spans.append(Span(f" ({url})", styles))
            i = link.end()
            continue
        for delimiter, added in _DELIMITERS:
            if s.startswith(delimiter, i) and _can_open(s, i, delimiter):
                close = _find_closer(s, i + len(delimiter), delimiter)
                if close is not None:
                    flush()
                    spans += _inline(s[i + len(delimiter) : close], styles | added)
                    i = close + len(delimiter)
                    break
        else:
            literal.append(ch)
            i += 1
    flush()
    return spans


def _run_length(s: str, i: int, ch: str) -> int:
    j = i
    while j < len(s) and s[j] == ch:
        j += 1
    return j - i


def _can_open(s: str, i: int, delimiter: str) -> bool:
    after = i + len(delimiter)
    if after >= len(s) or s[after].isspace() or s[after] == delimiter[0]:
        return False
    return i == 0 or not s[i - 1].isalnum()


def _can_close(s: str, i: int, delimiter: str) -> bool:
    after = i + len(delimiter)
    if s[i - 1].isspace() or (after < len(s) and (s[after].isalnum() or s[after] == delimiter[0])):
        return False
    return True


def _find_closer(s: str, start: int, delimiter: str) -> int | None:
    """Where the delimiter opened before start closes, skipping escapes, code and longer runs."""
    i = start
    while i < len(s):
        if s[i] == "\\" and i + 1 < len(s) and s[i + 1] in _ESCAPABLE:
            i += 2
        elif s[i] == "`":
            run = _run_length(s, i, "`")
            close = s.find("`" * run, i + run)
            i = i + run if close == -1 else close + run
        elif s[i] == delimiter[0]:
            run = _run_length(s, i, delimiter[0])
            if run == len(delimiter):
                if _can_close(s, i, delimiter):
                    return i
            elif run > len(delimiter):
                # A longer run, like "**" inside "*...*": skip the span it opens, if it opens one.
                longer = s[i : i + run]
                inner = _find_closer(s, i + run, longer) if _can_open(s, i, longer) else None
                if inner is not None:
                    i = inner + run
                    continue
                if _can_close(s, i + run - len(delimiter), delimiter):
                    return i + run - len(delimiter)
            i += run
        else:
            i += 1
    return None


def _merge(spans: list[Span]) -> list[Span]:
    merged: list[Span] = []
    for span in spans:
        if not span.text:
            continue
        if merged and merged[-1].styles == span.styles:
            merged[-1] = Span(merged[-1].text + span.text, span.styles)
        else:
            merged.append(span)
    return merged


# Characters signal-cli-rest-api's styled parser treats as markup.
_MARKUP_CHARS = set("*`|~")
_ESCAPE = "\\"
_ESCAPED_RE = re.compile(r"\\([*`|~])")
# Invisible separator for spots where that parser would otherwise misread the markup.
_ZWSP = "​"
# Outer to inner; "*" markers go innermost so their opening and closing runs stay apart.
_MARKER_ORDER = (Style.SPOILER, Style.STRIKETHROUGH, Style.MONOSPACE, Style.BOLD, Style.ITALIC)


def to_styled_markup(spans: list[Span]) -> str:
    """The markup of styled(), without the text it turns into."""
    return styled(spans)[0]


def styled(spans: list[Span]) -> tuple[str, str]:
    """Write spans in the markup signal-cli-rest-api parses when text_mode is "styled".

    Each span is wrapped in its own markers, and literal markup characters are escaped.
    That parser joins "*" next to "*" (and "|" next to "|") into one token, even across an
    escape, and a literal backslash escapes the marker after it. A zero-width space goes
    between the two wherever that would happen.

    Returns the markup and the text people see, which is what positions in a message refer to.
    """
    pieces: list[tuple[str, bool]] = []  # (text, is_marker)
    for span in spans:
        markers = [s.value for s in _MARKER_ORDER if s in span.styles]
        if Style.BOLD in span.styles and Style.ITALIC in span.styles:
            markers = [m for m in markers if m not in ("**", "*")] + ["***"]
        escaped = "".join(_ESCAPE + c if c in _MARKUP_CHARS else c for c in span.text)
        pieces += [(m, True) for m in markers]
        pieces.append((escaped, False))
        pieces += [(m, True) for m in reversed(markers)]

    out: list[str] = []
    seen: list[str] = []
    prev: tuple[str, bool] | None = None
    for text, is_marker in pieces:
        if prev is not None and (is_marker or prev[1]) and _would_merge(prev, (text, is_marker)):
            out.append(_ZWSP)
            seen.append(_ZWSP)
        out.append(text)
        if not is_marker:
            seen.append(_ESCAPED_RE.sub(r"\1", text))
        prev = (text, is_marker)
    return "".join(out), "".join(seen)


def _would_merge(prev: tuple[str, bool], nxt: tuple[str, bool]) -> bool:
    last, first = prev[0][-1], nxt[0][0]
    if last == first and last in "*|":
        return True
    # A literal backslash (one not escaping anything) right before a marker escapes it.
    # Escaped text never ends in an escaping backslash, so a trailing one is literal.
    return nxt[1] and not prev[1] and last == _ESCAPE


def markdown_to_styled(text: str) -> str:
    """Markdown in, markup for signal-cli-rest-api's styled text mode out."""
    return to_styled_markup(parse_markdown(text))
