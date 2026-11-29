"""Emoji reactions: the editable rules, the /react command and the decision model's question."""

import json
import unicodedata
from dataclasses import asdict, dataclass

from .commands import normalize_command
from .llm import Choice
from .signal_api import Attachment

MAX_RULES = 67
MAX_TOPIC_CHARS = 200
# Only the start of a long message is judged, which is plenty to find its topic.
MAX_MESSAGE_CHARS = 2000

# Pictures the vision model describes for /tldr and the decision model. Signal sends GIFs as video.
IMAGE_TYPES = frozenset({"image/jpeg", "image/png", "image/webp"})
MAX_IMAGES = 4
# Signal compresses photos well below this. Larger ones are skipped, not judged slowly.
MAX_IMAGE_BYTES = 5_000_000
MAX_DESCRIPTION_CHARS = 1000
# Downloading and describing a message's pictures together. Reactions run one at a time,
# so a stuck download would hold up every other message.
PICTURE_TIMEOUT = 30.0

# Most messages should get no reaction, so the label for them can't be a rule's emoji.
NO_REACTION = "none"
INSTRUCTIONS = "Which topic is this chat message about? Most messages are about none of them."
# Correct matches scored at least 0.68 on a Czech and English test set, so below this it's a guess.
MIN_CONFIDENCE = 0.6

_VARIATION_SELECTOR = "️"
_EMOJI_CATEGORIES = {"So", "Sk", "Mn", "Cf"}  # symbols, skin tones, variation selectors, joiners


@dataclass(frozen=True)
class ReactionRule:
    emoji: str
    topic: str  # what a message has to be about, as the decision model reads it


DEFAULT_RULES = (
    ReactionRule("🐈", "cats"),
    ReactionRule("🐦", "birds"),
    ReactionRule("🍺", "beer"),
    ReactionRule("🚲", "bicycles and cycling"),
    ReactionRule("🛏️", "sleep, being tired, going to bed"),
)


def load_rules(raw: str | None) -> tuple[ReactionRule, ...]:
    """Rules from their stored JSON. None means they were never edited."""
    if raw is None:
        return DEFAULT_RULES
    return tuple(ReactionRule(**rule) for rule in json.loads(raw))


def dump_rules(rules: tuple[ReactionRule, ...]) -> str:
    return json.dumps([asdict(rule) for rule in rules], ensure_ascii=False)


def is_emoji(text: str) -> bool:
    return bool(text) and unicodedata.category(text[0]) == "So" and all(
        unicodedata.category(c) in _EMOJI_CATEGORIES for c in text
    )


def same_emoji(a: str, b: str) -> bool:
    """Keyboards differ on the invisible variation selector, as in 🛏 and 🛏️."""
    return a.replace(_VARIATION_SELECTOR, "") == b.replace(_VARIATION_SELECTOR, "")


def _topic_parts(topic: str) -> list[str]:
    return [part.strip() for part in topic.split(",") if part.strip()]


def merge_topics(old: str, new: str) -> str:
    """Words added to a topic that already exists. Parts it already has change nothing."""
    parts = _topic_parts(old)
    have = {part.lower() for part in parts}
    added: list[str] = []
    for part in _topic_parts(new):
        key = part.lower()
        if key not in have:
            have.add(key)
            added.append(part)
    return ", ".join(parts + added) if added else old


def with_rule(rules: tuple[ReactionRule, ...], rule: ReactionRule) -> tuple[ReactionRule, ...]:
    """Add a rule. For an emoji that already has one, the new words join its topic."""
    if not any(same_emoji(r.emoji, rule.emoji) for r in rules):
        return (*rules, ReactionRule(rule.emoji, merge_topics("", rule.topic)))
    # The stored emoji stays as it is, keeping its variation selector and letting no-ops compare equal.
    return tuple(
        ReactionRule(r.emoji, merge_topics(r.topic, rule.topic)) if same_emoji(r.emoji, rule.emoji) else r
        for r in rules
    )


def without_rule(rules: tuple[ReactionRule, ...], emoji: str) -> tuple[ReactionRule, ...]:
    return tuple(r for r in rules if not same_emoji(r.emoji, emoji))


def judged_images(attachments: tuple[Attachment, ...]) -> tuple[Attachment, ...]:
    """The attachments that get described: the first few pictures of a readable type and size."""
    return tuple(
        a for a in attachments
        if a.content_type in IMAGE_TYPES and (a.size is None or a.size <= MAX_IMAGE_BYTES)
    )[:MAX_IMAGES]


def judged_state(text: str | None, description: str | None) -> str | None:
    """What the decision model reads: the message's text, then what its pictures show."""
    parts = [text] if text else []
    if description:
        parts.append(f"[picture: {description}]")
    return "\n".join(parts) or None


def build_criteria(rules: tuple[ReactionRule, ...]) -> dict[str, str]:
    """The labels a decision model picks from: one per rule's emoji, plus NO_REACTION."""
    return {rule.emoji: rule.topic for rule in rules} | {NO_REACTION: "Anything else"}


def pick_rule(choice: Choice, rules: tuple[ReactionRule, ...]) -> ReactionRule | None:
    """The rule a decision selects. An unsure or unexpected one means no reaction."""
    if choice.confidence < MIN_CONFIDENCE:
        return None
    return next((rule for rule in rules if rule.emoji == choice.label), None)


@dataclass(frozen=True)
class ReactShow:
    """Show the rules and the usage. Also the answer to malformed commands."""


@dataclass(frozen=True)
class ReactAdd:
    emoji: str
    topic: str


@dataclass(frozen=True)
class ReactRemove:
    emoji: str


ReactCommand = ReactShow | ReactAdd | ReactRemove


def parse_react_command(text: str) -> ReactCommand | None:
    """Parse a /react command. Returns None if the text isn't one.

    Recognized forms:
      /react                       the rules and this usage
      /react add <emoji> <topic>   add a rule, or add words to the topic of that emoji
      /react remove <emoji>        remove a rule
    """
    words = normalize_command(text).split()
    if not words or words[0].lower() != "/react":
        return None
    match [word.lower() if i == 0 else word for i, word in enumerate(words[1:])]:
        case ["add", emoji, *topic] if _topic_parts(" ".join(topic)):
            return ReactAdd(emoji, " ".join(topic))
        case ["remove", emoji]:
            return ReactRemove(emoji)
        case _:
            return ReactShow()
