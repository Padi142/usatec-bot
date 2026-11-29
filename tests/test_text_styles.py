import pytest

from tldr_bot.text_styles import Span, Style, markdown_to_styled, parse_markdown

B, I, S, M, P = Style.BOLD, Style.ITALIC, Style.STRIKETHROUGH, Style.MONOSPACE, Style.SPOILER


def signal_parse(markup: str) -> tuple[str, set[tuple[int, int, str]]]:
    """A port of signal-cli-rest-api's styled-mode parser (src/utils/textstyleparser.go).

    Returns the text Signal shows and its (start, length, style) ranges in UTF-16 units.
    Zero-width spaces the bot adds stay in, as Signal receives them.
    """
    out, ranges, stack, prev = "", set(), [], ""
    names = {"*": ["ITALIC"], "**": ["BOLD"], "***": ["BOLD", "ITALIC"], "~": ["STRIKETHROUGH"],
             "`": ["MONOSPACE"], "||": ["SPOILER"]}

    def u16(s):
        return len(s.encode("utf-16-le")) // 2

    def token(t):
        if stack and stack[-1][1] == t:
            start, _ = stack.pop()
            ranges.update((start, u16(out) - start, n) for n in names[t])
        else:
            stack.append((u16(out), t))

    i = 0
    while i < len(markup):
        c, nxt = markup[i], markup[i + 1] if i + 1 < len(markup) else ""
        if c == "*":
            t = "***" if markup.startswith("***", i) else "**" if nxt == "*" else "*"
            i += len(t)
            if prev == "\\":
                out += t
            else:
                token(t)
        elif c == "|" and nxt == "|":
            i += 2
            if prev == "\\":
                out += "||"
            else:
                token("||")
        elif c in "~`":
            i += 1
            if prev == "\\":
                out += c
            else:
                token(c)
        elif c == "\\" and nxt in ("*", "`", "|", "~"):
            i += 1
        else:
            out += c
            i += 1
        prev = c
    return out, ranges


@pytest.mark.parametrize(
    ("markdown", "spans"),
    [
        ("**bold** and *italic*", [Span("bold", frozenset({B})), Span(" and "), Span("italic", frozenset({I}))]),
        ("__bold__ _italic_", [Span("bold", frozenset({B})), Span(" "), Span("italic", frozenset({I}))]),
        ("~~gone~~ ||secret||", [Span("gone", frozenset({S})), Span(" "), Span("secret", frozenset({P}))]),
        ("***both***", [Span("both", frozenset({B, I}))]),
        ("**bold *and italic***", [Span("bold ", frozenset({B})), Span("and italic", frozenset({B, I}))]),
        ("*a **b** c*", [Span("a ", frozenset({I})), Span("b", frozenset({I, B})), Span(" c", frozenset({I}))]),
    ],
)
def test_emphasis(markdown, spans):
    assert parse_markdown(markdown) == spans


@pytest.mark.parametrize(
    "text",
    ["2*3*4", "5 * 3 * 2", "my_var_name", "~5 minutes", "a | b || c", "**", "*not closed", "price: $5*"],
)
def test_text_that_isnt_markdown_stays_as_written(text):
    assert parse_markdown(text) == [Span(text)]


def test_code_spans_are_monospace_and_not_styled_inside():
    assert parse_markdown("run `a*b*c` or ``x ` y``") == [
        Span("run "), Span("a*b*c", frozenset({M})), Span(" or "), Span("x ` y", frozenset({M})),
    ]


def test_code_blocks_drop_their_fences():
    assert parse_markdown("before\n```python\nx = **y**\n```\nafter") == [
        Span("before\n"), Span("x = **y**", frozenset({M})), Span("\nafter"),
    ]


def test_headings_bullets_and_links():
    markdown = "## Plan\n- [docs](https://x.cz) first\n  * then **this**\n1. numbered"
    assert parse_markdown(markdown) == [
        Span("Plan", frozenset({B})),
        Span("\n• docs (https://x.cz) first\n  • then "),
        Span("this", frozenset({B})),
        Span("\n1. numbered"),
    ]


def test_urls_and_escapes_stay_literal():
    assert parse_markdown(r"see https://x.cz/a_b_c_ and \*this\*") == [
        Span("see https://x.cz/a_b_c_ and *this*"),
    ]


@pytest.mark.parametrize(
    ("markdown", "text", "ranges"),
    [
        ("**bold** *it*", "bold it", {(0, 4, "BOLD"), (5, 2, "ITALIC")}),
        ("***x***", "x", {(0, 1, "BOLD"), (0, 1, "ITALIC")}),
        # Literal markup characters next to markers. The invisible separators the bot adds to
    # keep Signal's parser from misreading them are part of the text Signal receives.
        ("2*3*4 **a*b** ||x|y||", "2*3*4 a*b x|y", {(6, 3, "BOLD"), (10, 3, "SPOILER")}),
        ("**2\\*** x", "2*\u200b x", {(0, 3, "BOLD")}),
        ("**a**_b_", "a\u200bb", {(0, 1, "BOLD"), (2, 1, "ITALIC")}),
        ("||a\\||| b", "a|\u200b b", {(0, 3, "SPOILER")}),
        ("x\\ **y**", "x\\ y", {(3, 1, "BOLD")}),
        ("`C:\\`**b**", "C:\\\u200bb", {(0, 4, "MONOSPACE"), (4, 1, "BOLD")}),
        ("`~a~` `||`", "~a~ ||", {(0, 3, "MONOSPACE"), (4, 2, "MONOSPACE")}),
        # Ranges count UTF-16 units, so emoji take two.
        ("🐈 **cat**", "🐈 cat", {(3, 3, "BOLD")}),
        ("🐈 **a**_b_", "🐈 a\u200bb", {(3, 1, "BOLD"), (5, 1, "ITALIC")}),
    ],
)
def test_signal_shows_what_the_markdown_meant(markdown, text, ranges):
    assert signal_parse(markdown_to_styled(markdown)) == (text, ranges)


def test_plain_text_goes_through_unchanged():
    text = "Kiko got a new car (finally) - see https://x.cz?a=1#b"
    assert markdown_to_styled(text) == text


@pytest.mark.parametrize("text", ["~~~5 min", "\\\\server\\share", r"C:\Users\me", r"a \. b \# c"])
def test_lines_and_backslashes_that_look_like_markdown_stay_as_written(text):
    assert parse_markdown(text) == [Span(text)]


def test_a_backtick_block_only_closes_on_backticks():
    assert parse_markdown("```\n~~~ not a fence\n```\nafter") == [
        Span("~~~ not a fence", frozenset({M})), Span("\nafter"),
    ]


def test_emphasis_can_span_lines_of_one_paragraph():
    assert parse_markdown("**first line\nsecond line** x") == [
        Span("first line\nsecond line", frozenset({B})), Span(" x"),
    ]


def test_emphasis_doesnt_cross_a_blank_line():
    assert parse_markdown("*a\n\nb*") == [Span("*a\n\nb*")]
