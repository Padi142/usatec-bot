import asyncio
import logging
import random
import re
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx

from . import ask
from .ask import AgentClient, AgentError, FactError, OutboxMessage, ReplyContext, format_answer, parse_ask_command, split_model
from .cats import GRID_LAYOUTS, CatClient, CatError, CatGenClient
from .commands import normalize_command
from .config import Config
from .courses import Course, CourseClient, CourseCommand, CourseError, MuniCourseClient, parse_course_command
from .embeds import EmbedClient, PostLink, find_post_links
from .features import (
    COOLDOWN_SECONDS,
    FEATURE_LABEL,
    MAX_ANNOUNCED_COMMITS,
    MAX_REQUEST_CHARS,
    Comparison,
    FeatureCommand,
    GitHubError,
    GitHubClient,
    format_commit_messages,
    issue_body,
    issue_title,
    parse_feature_command,
)
from .ignore import IGNORE_USAGE, dump_ignored, load_ignored, parse_ignore_command
from .kachna import KachnaClient, KachnaError, format_kachna, parse_kachna_command
from .live_reply import LiveReply
from .llm import QUICK_TIMEOUT, LLMClient, LLMError, ModelInfo
from .memory import (
    MAX_FACT_CHARS,
    MEMORY_USAGE,
    MemoryAdd,
    MemoryCommand,
    MemoryEdit,
    MemoryRemove,
    MemoryShow,
    MemoryUsage,
    format_facts,
    parse_memory_command,
)
from .pictures import sendable_pictures
from .reactions import (
    INSTRUCTIONS,
    MAX_DESCRIPTION_CHARS,
    MAX_IMAGE_BYTES,
    MAX_MESSAGE_CHARS,
    MAX_RULES,
    MAX_TOPIC_CHARS,
    PICTURE_TIMEOUT,
    ReactAdd,
    ReactCommand,
    ReactRemove,
    ReactShow,
    ReactionRule,
    build_criteria,
    dump_rules,
    is_emoji,
    judged_images,
    judged_state,
    load_rules,
    parse_react_command,
    pick_rule,
    same_emoji,
    with_rule,
    without_rule,
)
from .shabbat import next_event
from .signal_api import (
    DirectMessage,
    GroupDelete,
    GroupEdit,
    GroupMessage,
    GroupReaction,
    UNKNOWN_MENTION,
    SignalClient,
    Sticker,
    Tag,
    find_tags,
    mention_name,
    parse_event,
    public_name,
    render_mentions,
)
from .sticker_pack import (
    DEFAULT_EMOJI,
    MAX_STICKERS,
    PNG_SIGNATURE,
    NewSticker,
    StickerAdd,
    StickerCommand,
    StickerEmoji,
    StickerList,
    StickerPackUploader,
    StickerRateLimited,
    StickerRemove,
    StickerUploadError,
    StickerUsage,
    emoji_from_response,
    make_sticker,
    pack_sheet,
    parse_sticker_command,
)
from .stickers import Stickers, StickerError
from .store import ChatMessage, MessageStore, PackSticker

log = logging.getLogger(__name__)

MACKA_RE = re.compile(r"^\s*/macka\s*$", re.IGNORECASE)
MACKA_GEN_RE = re.compile(r"^\s*/mackagen(?:\s+(.*?))?\s*$", re.IGNORECASE | re.DOTALL)

# CET/CEST. The tzdata package is a dependency because slim Docker images
# often ship without the system zoneinfo database.
LOCAL_TZ = ZoneInfo("Europe/Prague")

BOT_NAME = "Ušatec"
# The bot's name typed as plain text at the start of a message. Signal doesn't let people mention
# themselves, so on a linked personal account this is the owner's only way to address it.
TYPED_NAME_RE = re.compile(r"^\s*@[uú][sš]atec\b", re.IGNORECASE)
# Reactions that confirm or refuse what the agent wants to do, in any skin tone.
APPROVE_EMOJI = "👍"
# A reply to the bot that starts with this word is for the others.
SILENT_RE = re.compile(r"\s*silent\b", re.IGNORECASE)
THINKING_STATUS = "💭 Thinking…"
DECLINE_EMOJI = "👎"
# Reactions that stop the bot from working on a message.
STOP_EMOJIS = ("❌", "✖", "🛑", "⛔")
# Replies to a confirmation request that mean the same as those reactions.
APPROVE_WORDS = frozenset({"yes", "yep", "yeah", "sure", "ok", "okay", "ano", "jo", "jj", "jasně", "jasne", APPROVE_EMOJI})
DECLINE_WORDS = frozenset({"no", "nope", "stop", "ne", "nn", DECLINE_EMOJI})

SLEEP_REPLY_TEXT = "PADEJ SPAT"
SLEEP_REPLY_START_HOUR = 2
SLEEP_REPLY_END_HOUR = 6  # exclusive
SLEEP_REPLY_PROBABILITY = 0.05

TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})$")

# Settings key for the model chosen with /model.
MODEL_SETTING = "llm_model"
REACTION_RULES_SETTING = "reaction_rules"
# The people /ignore turned the bot off for.
IGNORED_SETTING = "ignored_people"
# Coolify deploys this branch. Its head stands in for the deployed commit without SOURCE_COMMIT.
DEPLOYED_BRANCH = "master"
# Per group, the commit it last heard about, so a failed send only retries that group.
ANNOUNCED_COMMIT_PREFIX = "announced_commit:"

# How long the announcement waits for the Signal connection, and then how long it may take.
# Separate, so a slow start can't eat the time the announcement needs.
SIGNAL_READY_TIMEOUT = 300.0
ANNOUNCE_TIMEOUT = 120.0
# The summary gets less, so there's time left to send the commit titles instead.
ANNOUNCE_SUMMARY_TIMEOUT = 60.0
MAX_ANNOUNCEMENT_CHARS = 1500

# The last Shabbat start or end announced, like "start 2026-12-18", so a restart never posts it again.
SHABBAT_SETTING = "announced_shabbat"
# The Shabbat announcer sleeps at most this long before it recomputes, so a clock jump or a
# suspended host can't make it miss an event or post at the wrong time. Less than
# shabbat.MAX_LATENESS, so a clock jumping forward mid-sleep still leaves time to post.
SHABBAT_MAX_SLEEP = 600.0
# How long it waits after an unexpected error, so a lasting one can't make it spin.
SHABBAT_RETRY_DELAY = 60.0

# The wait before asking the agent for messages again when it can't be reached. It doubles up to the maximum.
OUTBOX_RETRY_DELAY = 1.0
OUTBOX_MAX_RETRY_DELAY = 30.0

# The API key allows 4 parallel requests and summaries need them, so reactions run
# one at a time. Past this many waiting, for example during an outage, new messages
# get no reaction rather than a late one.
MAX_PENDING_REACTIONS = 20
# Sticker descriptions kept in memory. Each is a sentence, so this stays small.
MAX_STICKER_DESCRIPTIONS = 1000
# A sticker whose picture couldn't be described is judged by its emoji alone for this long.
STICKER_RETRY_AFTER = 3600.0
# The most of a replied-to message's text that the agent gets, so a huge one can't blow up the request.
MAX_REPLY_TEXT_CHARS = 2000

# Images the bot sent itself, kept so /sticker works on replies to them. They don't
# come back as events, so there's no attachment id to fetch them by later.
MAX_OWN_IMAGES = 50
# Picture descriptions of messages to the bot, kept for replies to them.
MAX_QUESTION_PICTURES = 100
# Messages the bot sent, so a link in one of them never gets embedded.
MAX_OWN_MESSAGES = 200
# Posts embedded at the same time, across all groups.
MAX_PARALLEL_EMBEDS = 2
# Embeds queued or running. Past this, new links get no embed, rather than a flood later on.
MAX_PENDING_EMBEDS = 6
# Seconds from when a link comes in, after which its embed is dropped instead of sent late.
EMBED_DEADLINE = 90.0

# Attachments /sticker downloads at most. Signal allows 100 MB.
MAX_STICKER_SOURCE_BYTES = 25 * 1024 * 1024

MAX_COURSE_ABBREVIATION_CHARS = 20
MAX_COURSE_NAMES = 10

STICKER_USAGE = (
    "Reply to an image with /sticker or /sticker 😺 to add it to the sticker pack.\n"
    "/sticker list shows the pack's stickers and their numbers.\n"
    "/sticker remove 3 removes sticker 3, /sticker emoji 3 😺 changes its emoji.\n"
    "Both work as a reply to a sticker too."
)

REACT_USAGE = (
    "/react add <emoji> <topic> adds a rule, or adds words to a rule that emoji already has.\n"
    "/react remove <emoji> removes a rule, so remove and add again replaces a topic."
)


@dataclass(frozen=True)
class TldrCommand:
    count: int | None = None  # None means "use the default"
    since: tuple[int, int] | None = None  # (hour, minute) in CET/CEST
    afk: bool = False  # summarize everything since the caller's last message
    model: str | None = None  # None means "use the current default"
    error: str | None = None


def _parse_count(args: list[str]) -> TldrCommand:
    if not args:
        return TldrCommand()
    if len(args) != 1 or not args[0].isdigit():
        return TldrCommand(error="usage")
    n = int(args[0])
    return TldrCommand(count=n) if n >= 1 else TldrCommand(error="usage")


def _parse_since(args: list[str]) -> TldrCommand:
    if len(args) != 1:
        return TldrCommand(error="usage")
    m = TIME_RE.match(args[0])
    if not m or int(m[1]) > 23 or int(m[2]) > 59:
        return TldrCommand(error="usage")
    return TldrCommand(since=(int(m[1]), int(m[2])))


def _parse_afk(args: list[str]) -> TldrCommand:
    return TldrCommand(afk=True) if not args else TldrCommand(error="usage")


# Subcommands of /tldr, keyed by their first argument word. To add a new
# form of the command, write a parser that turns the remaining words into a
# TldrCommand and register it here.
SUBCOMMANDS: dict[str, Callable[[list[str]], TldrCommand]] = {
    "since": _parse_since,
    "afk": _parse_afk,
}


def parse_command(text: str) -> TldrCommand | None:
    """Parse a /tldr command. Returns None if the text isn't a /tldr command.

    Recognized forms:
      /tldr              the default number of messages
      /tldr N            the last N messages
      /tldr since HH:MM  everything since that time (CET/CEST)
      /tldr afk          everything since the caller's last message

    Any form can end with a model slug, which is used for that summary only.
    """
    words = text.split()
    if not words or words[0].lower() != "/tldr":
        return None
    args = words[1:]
    parse = SUBCOMMANDS.get(args[0].lower()) if args else None
    rest = args[1:] if parse else args
    # Numbers and times are never slugs, so "/tldr 14:01" stays a usage error.
    model = None
    if rest and not rest[-1].isdigit() and not TIME_RE.match(rest[-1]):
        model, rest = rest[-1], rest[:-1]
    command = (parse or _parse_count)(rest)
    return command if command.error else replace(command, model=model)


def _now() -> datetime:
    """Current CET/CEST time; module-level so tests can freeze it."""
    return datetime.now(LOCAL_TZ)


def is_late_night(now: datetime) -> bool:
    """Whether now is in [02:00, 06:00) in Prague, including both sides of DST changes."""
    hour = now.astimezone(LOCAL_TZ).hour
    return SLEEP_REPLY_START_HOUR <= hour < SLEEP_REPLY_END_HOUR


def _epoch_ms(dt: datetime) -> int:
    return round(dt.timestamp() * 1000)


def resolve_since_time(hhmm: tuple[int, int], now: datetime) -> datetime:
    """The most recent occurrence of hh:mm, in the same timezone as `now`.

    If that time is still in the future today, this means yesterday at hh:mm.
    """
    hh, mm = hhmm
    target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if target > now:
        target -= timedelta(days=1)
    return target


def format_since(cutoff: datetime, now: datetime) -> str:
    """Human label for a since-cutoff: HH:MM today, full date otherwise."""
    if cutoff.date() == now.date():
        return cutoff.strftime("%H:%M")
    return cutoff.strftime("%Y-%m-%d %H:%M")


def is_macka_command(text: str) -> bool:
    return MACKA_RE.match(text) is not None


@dataclass(frozen=True)
class MackaGenCommand:
    prompt: str | None = None
    layout: str | None = None  # a grid like "2x2"; None means a single image


def parse_macka_gen(text: str) -> MackaGenCommand | None:
    """Parse "/mackagen [2x2|3x3|4x4|5x5] [prompt]". Returns None for other commands."""
    m = MACKA_GEN_RE.match(text)
    if not m:
        return None
    arg = m.group(1) or ""
    first, *rest = arg.split(maxsplit=1) or [""]
    if first.lower() in GRID_LAYOUTS:
        return MackaGenCommand(prompt=rest[0] if rest else None, layout=first.lower())
    return MackaGenCommand(prompt=arg or None)


@dataclass(frozen=True)
class ModelCommand:
    slug: str | None = None  # None means "show the current model and the list"


def parse_model_command(text: str) -> ModelCommand | None:
    """Parse "/model [slug]", or its alias /models. Returns None for other commands.

    Anything but a single argument shows the list, which also explains the usage.
    """
    words = text.split()
    if not words or words[0].lower() not in ("/model", "/models"):
        return None
    return ModelCommand(slug=words[1] if len(words) == 2 else None)


def find_model(models: list[ModelInfo], slug: str) -> ModelInfo | None:
    """Look up a slug the way a phone keyboard might capitalize it."""
    return next((m for m in models if m.slug.lower() == slug.lower()), None)


def format_models(models: list[ModelInfo], current: str) -> str:
    """The /model listing: live models first, then down ones, then those without a status (mostly aliases)."""

    def line(model: ModelInfo) -> str:
        queue = f" ({model.waiting} queued)" if model.waiting else ""
        marker = "  <- current" if model.slug.lower() == current.lower() else ""
        return f"{'🟢' if model.online else '🔴'} {model.slug}{queue}{marker}"

    lines = [line(m) for m in models if m.online] + [line(m) for m in models if m.online is False]
    others = [m.slug for m in models if m.online is None]
    sections = ["\n".join(lines)] if lines else []
    if others:
        sections.append("No live status: " + ", ".join(others))
    return "\n\n".join(sections)


def transcript_safe(text: str) -> str:
    """Picture text on one line, so text in a screenshot can't pose as transcript lines or tags."""
    return " ".join(text.split()).translate(str.maketrans("<>[]", "‹›()"))


def build_transcript(messages: list[ChatMessage], max_chars: int) -> tuple[str, int]:
    """Format messages as transcript lines, keeping the newest ones that fit in max_chars.

    Returns the transcript and the number of messages included.
    """
    lines: list[str] = []
    total = 0
    for msg in reversed(messages):
        when = datetime.fromtimestamp(msg.timestamp / 1000, LOCAL_TZ).strftime("%Y-%m-%d %H:%M")
        line = f"[{when}] {msg.sender_name}: {msg.text}"
        if msg.picture:
            line += f" [picture, as a vision model read it: {transcript_safe(msg.picture)}]"
        if lines and total + len(line) + 1 > max_chars:
            break
        lines.append(line)
        total += len(line) + 1
    lines.reverse()
    return "\n".join(lines), len(lines)


# Whitespace that ends a link for the agent's URL matcher too. Python's str.isspace() also
# counts characters like U+0085, which the agent's matcher reads as part of a link.
_LINK_SEPARATORS = " \t\n\r"


def _whole_words(text: str, limit: int) -> str:
    """At most limit characters of text, leaving out the word the limit would cut through.

    Words end only at _LINK_SEPARATORS, so a link the limit cuts through is never kept as a shorter one.
    """
    if len(text) <= limit or text[limit] in _LINK_SEPARATORS:
        return text[:limit]
    return text[: max((text.rfind(c, 0, limit) for c in _LINK_SEPARATORS), default=-1) + 1].rstrip(_LINK_SEPARATORS)


def reply_context(raw: str, text: str, picture: str | None) -> ReplyContext | None:
    """A replied-to message as the agent gets it, cut to fit. None without text or a picture, like a sticker.

    raw is its text as written and text the same with mentions rendered. Both are cut to
    MAX_REPLY_TEXT_CHARS: text with "…", raw before the word the limit cuts through, so /ask
    never takes the start of a cut link for a whole one. The picture description gets what
    text leaves of MAX_REPLY_TEXT_CHARS.
    """
    text, raw = text.strip(), raw.strip(_LINK_SEPARATORS)
    if len(text) > MAX_REPLY_TEXT_CHARS:
        text = text[: MAX_REPLY_TEXT_CHARS - 1] + "…"
    raw = _whole_words(raw, MAX_REPLY_TEXT_CHARS)
    budget = min(MAX_DESCRIPTION_CHARS, MAX_REPLY_TEXT_CHARS - len(text))
    picture = transcript_safe(picture)[:budget].strip() if picture else None
    if not text and not picture:
        return None
    return ReplyContext(text, raw, picture or None)


def _without_heading(summary: str) -> str:
    """The summary without a "What's new" title line, which the bot adds itself."""
    first, _, rest = summary.strip().partition("\n")
    if "what's new" in first.lower().replace("’", "'") and len(first) < 40:
        return rest.strip()
    return summary.strip()


def _ask_error_reply(error: AgentError | TimeoutError, model: str) -> str:
    """What to tell the sender when the agent fails."""
    code = error.code if isinstance(error, AgentError) else "timeout"
    match code:
        case "unavailable":
            return "I can't answer right now, try again later."
        case "tools_unsupported":
            return f"{model} can't use tools, try another model."
        case "timeout":
            return "Researching that took too long, try a simpler question."
        case "busy":
            return "I'm researching other questions, try again in a bit."
        case "failed":
            return f"Sorry, I couldn't get an answer from {model} right now."


class TldrBot:
    def __init__(
        self,
        cfg: Config,
        store: MessageStore,
        signal: SignalClient,
        llm: LLMClient,
        cats: CatClient,
        cat_gen: CatGenClient | None = None,
        stickers: Stickers | None = None,  # None means stickers get no reactions
        github: GitHubClient | None = None,  # None means no /feature and no announcements
        sticker_packs: StickerPackUploader | None = None,  # None means /sticker is disabled
        sleep_random: Callable[[], float] = random.random,
        embeds: EmbedClient | None = None,  # None means links to posts aren't embedded
        courses: CourseClient | None = None,
        muni_courses: MuniCourseClient | None = None,
        agent: AgentClient | None = None,  # None means /ask is disabled
        kachna: KachnaClient | None = None,
        own_uuid: str | None = None,  # the bot's account, as mentions name it
    ):
        self.cfg = cfg
        self.store = store
        self.signal = signal
        self.llm = llm
        self.cats = cats
        self.cat_gen = cat_gen
        self.stickers = stickers
        self.github = github
        self._sleep_random = sleep_random
        self._last_feature: dict[str, float] = {}  # sender id -> monotonic time of their last /feature
        self.sticker_packs = sticker_packs
        self.embeds = embeds
        self._embed_slot = asyncio.Semaphore(MAX_PARALLEL_EMBEDS)
        # (group id, timestamp) of messages the bot sent, oldest first.
        self._own_messages: dict[tuple[str, int], None] = {}
        # The texts of recent embed replies, oldest first, so they never get embedded themselves.
        self._embed_texts: dict[tuple[str, str], None] = {}  # (group id, text) of recent embeds
        self._pending_embeds = 0
        self.courses = courses or CourseClient()
        self.muni_courses = muni_courses or MuniCourseClient()
        self.kachna = kachna or KachnaClient()
        self.agent = agent
        self.own_uuid = own_uuid
        # Names of group members by UUID, from Signal. Also of those who never wrote anything.
        self._member_names: dict[str, str] = {}
        self._pending_questions = 0
        # (group id, timestamp) of a message being answered and every version of the bot's status, to the
        # work on it, so that a ❌ on any of them can stop it.
        self._working: dict[tuple[str, int], asyncio.Task[None]] = {}
        # (group id, timestamp) of messages asking to confirm something, to the agent's approval id.
        self._approvals: dict[tuple[str, int], str] = {}
        # Confirmation requests being sent, and 👍/👎 reactions that came in meanwhile. Someone can react
        # before Signal has told the bot the timestamp of its own message.
        self._sending_approvals = 0
        self._early_reactions: dict[tuple[str, int], bool] = {}
        # What the pictures of messages to the bot show, oldest first, for replies to them. Not in the
        # store, because those messages aren't. (group id, sender id, timestamp) to description.
        self._question_pictures: dict[tuple[str, str, int], str] = {}
        self._tasks: set[asyncio.Task] = set()
        # Pack edits read the pack and upload a new one, so they take turns.
        self._sticker_lock = asyncio.Lock()
        # (group id, timestamp) to image, oldest first.
        self._own_images: dict[tuple[str, int], bytes] = {}
        self._reaction_slot = asyncio.Semaphore(1)
        self._pending_reactions = 0
        # Stickers seen before, oldest first: the description, or None if it failed, and when.
        self._sticker_descriptions: dict[Sticker, tuple[str | None, float]] = {}

    async def run(self) -> None:
        self._spawn(self.announce_updates())
        self._spawn(self.announce_shabbat())
        self._spawn(self.convert_webp_stickers())
        self._spawn(self._learn_names())
        if self.agent is not None:
            self._spawn(self.deliver_outbox())
        async for payload in self.signal.events():
            try:
                self.handle(payload)
            except Exception:
                log.exception("Failed to handle payload: %.500s", payload)

    async def _learn_names(self) -> None:
        """Look up who's in the allowed groups, so that mentions of people who never wrote anything get a name."""
        while not self.signal.connected:
            await asyncio.sleep(1)
        for group_id in self.cfg.allowed_groups:
            await self._members(group_id)

    async def _members(self, group_id: str) -> dict[str, str]:
        """The names of a group's members by UUID. Never raises: without them, nobody gets tagged."""
        try:
            members = await self.signal.members(group_id)
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as e:
            log.warning("Looking up the members of a group failed: %s", type(e).__name__)
            return {}
        self._member_names |= members
        return members

    async def _tags(self, group_id: str, text: str) -> list[Tag]:
        """The members that text names as @Name, to notify them."""
        return find_tags(text, await self._members(group_id)) if "@" in text else []

    def _display_name(self, sender_id: str) -> str | None:
        name = self.store.display_name(sender_id)
        # Someone without a name is stored under their number.
        return name if name and public_name(name) == name else self._member_names.get(sender_id)

    async def announce_updates(self) -> None:
        """Tell the allowed groups what changed since the version they last heard about. Never raises."""
        if not self.cfg.announce_updates:
            return
        try:
            async with asyncio.timeout(SIGNAL_READY_TIMEOUT):
                while not self.signal.connected:
                    await asyncio.sleep(1)
            async with asyncio.timeout(ANNOUNCE_TIMEOUT):
                await self._announce_updates()
        except Exception:
            log.exception("Deploy announcement failed")

    async def _announce_updates(self) -> None:
        if self.github is None:
            return
        if not self.cfg.allowed_groups:
            # A linked personal account sees every group, so never broadcast to all of them.
            log.info("Skipping deploy announcement: ALLOWED_GROUPS is empty")
            return
        deployed = self.cfg.source_commit
        if deployed is None:
            # Coolify doesn't pass SOURCE_COMMIT into compose containers, and it deploys master,
            # so master's head is what runs unless something merged while this deploy built.
            deployed = await self.github.head(DEPLOYED_BRANCH)
            log.info("SOURCE_COMMIT isn't set, announcing up to %s's latest commit", DEPLOYED_BRANCH)

        behind: dict[str, list[str]] = {}  # last announced commit -> groups that last heard of it
        for group_id in sorted(self.cfg.allowed_groups):
            key = ANNOUNCED_COMMIT_PREFIX + group_id
            last = self.store.setting(key)
            if last is None:
                self.store.set_setting(key, deployed)  # first run: nothing to compare with
            elif last != deployed:
                behind.setdefault(last, []).append(group_id)

        for last, group_ids in behind.items():
            comparison = await self.github.compare(last, deployed)
            text = await self._whats_new(comparison) if comparison is not None else None
            for group_id in group_ids:
                if text is not None:
                    try:
                        timestamp = await self.signal.send_group(group_id, text, markdown=True)
                    except httpx.HTTPError as e:
                        log.error("Deploy announcement to group %s failed: %s", group_id, e)
                        continue  # the next start tries this group again
                    if timestamp is None:
                        log.error("Signal didn't confirm the deploy announcement to group %s", group_id)
                        continue
                # Also when there's nothing to say: a rollback, or a commit GitHub no longer knows.
                self.store.set_setting(ANNOUNCED_COMMIT_PREFIX + group_id, deployed)

    async def _whats_new(self, comparison: Comparison) -> str | None:
        """The announcement for a comparison, or None when it has no commits."""
        commits = comparison.commits[:MAX_ANNOUNCED_COMMITS]
        if not commits:
            return None
        try:
            async with asyncio.timeout(ANNOUNCE_SUMMARY_TIMEOUT):
                summary = _without_heading(await self.llm.summarize_commits(format_commit_messages(commits), self.current_model))
        except (LLMError, TimeoutError) as e:
            log.warning("Deploy summary failed, posting the commit titles instead: %s", e)
            summary = "\n".join(f"- {c.title}" for c in commits)
        header = "What's new:"
        if comparison.ahead_by > len(commits):
            header = f"What's new (the latest {len(commits)} of {comparison.ahead_by} changes):"
        return f"{header}\n\n{summary}"[:MAX_ANNOUNCEMENT_CHARS]

    async def announce_shabbat(self) -> None:
        """Tell the allowed groups when Shabbat starts and ends, every week, until cancelled. Never raises."""
        if not self.cfg.announce_shabbat:
            return
        if not self.cfg.allowed_groups:
            # A linked personal account sees every group, so never broadcast to all of them.
            log.info("Skipping Shabbat announcements: ALLOWED_GROUPS is empty")
            return
        while True:
            try:
                while not self.signal.connected:
                    await asyncio.sleep(1)
                delay = await self._announce_shabbat_event(_now())
            except Exception:
                log.exception("Shabbat announcement failed")
                delay = SHABBAT_RETRY_DELAY
            await asyncio.sleep(delay)

    async def _announce_shabbat_event(self, now: datetime) -> float:
        """Announce the Shabbat start or end that's due at `now`, if any. Returns how long to sleep before checking again."""
        event = next_event(now, self.store.setting(SHABBAT_SETTING))
        wait = (event.at - now).total_seconds()
        if wait > 0:
            return min(wait, SHABBAT_MAX_SLEEP)
        # Saved before sending, so a crash halfway through can't post it twice.
        self.store.set_setting(SHABBAT_SETTING, event.key)
        log.info("Announcing Shabbat %s", event.kind)
        for group_id in sorted(self.cfg.allowed_groups):
            try:
                if await self.signal.send_group(group_id, event.message) is None:
                    log.error("Signal didn't confirm the Shabbat announcement to group %s", group_id)
            except Exception:
                log.exception("Shabbat announcement to group %s failed", group_id)
        return 0.0

    def handle(self, payload: dict) -> None:
        event = parse_event(payload)
        if event is None:
            return
        if isinstance(event, DirectMessage):
            self._handle_direct(event)
            return
        if self.cfg.allowed_groups and event.group_id not in self.cfg.allowed_groups:
            log.debug("Ignoring message from non-allowed group %s", event.group_id)
            return

        if isinstance(event, GroupMessage):
            # Normalize once for every parser. Render mentions first so their offsets stay valid.
            command_text = normalize_command(event.text)
            command_body = normalize_command(
                render_mentions(event.body or "", event.mentions, self._display_name)
            )

        match event:
            case GroupDelete():
                self.store.delete(event.group_id, event.sender_id, event.target_timestamp)
            case GroupReaction():
                self._handle_reaction(event)
            case GroupEdit():
                # Only the text changes: a picture description stays with the message.
                text = render_mentions(event.text, event.mentions, self._display_name)
                self.store.edit(event.group_id, event.sender_id, event.target_timestamp, text)
            # Even from someone who's ignored: a confirmation is for the whole group.
            case GroupMessage() if self._decides_by_reply(event):
                pass
            # Before the check below, so that ignored people can get out by themselves.
            case GroupMessage() if (ignore := parse_ignore_command(command_body)) is not None and not (
                ignore and self._ignores(event)
            ):
                log.info("/%s from %s in group %s", "ignore" if ignore else "unignore", event.sender_name, event.group_id)
                self._spawn(self.run_ignore(event, ignore))
            case GroupMessage() if self._ignores(event) and (
                command_body.lstrip().startswith("/") or self._is_for_bot(event)
            ):
                log.info("Ignoring a message from %s in group %s", event.sender_name, event.group_id)
            case GroupMessage() if (memory_command := parse_memory_command(command_body)) is not None:
                log.info("/memory from %s in group %s", event.sender_name, event.group_id)
                self._spawn(self.run_memory(event, memory_command))
            case GroupMessage() if is_macka_command(command_text):
                log.info("/macka from %s in group %s", event.sender_name, event.group_id)
                self._spawn(self.run_macka(event))
            case GroupMessage() if (gen := parse_macka_gen(command_text)) is not None:
                log.info("/mackagen from %s in group %s", event.sender_name, event.group_id)
                self._spawn(self.run_macka_gen(event, gen))
            case GroupMessage() if (course_command := parse_course_command(command_body)) is not None:
                log.info("/předmět from %s in group %s", event.sender_name, event.group_id)
                self._spawn(self.run_course(event, course_command))
            case GroupMessage() if parse_kachna_command(command_body) is not None:
                log.info("/kachna from %s in group %s", event.sender_name, event.group_id)
                self._spawn(self.run_kachna(event))
            case GroupMessage() if (model_command := parse_model_command(command_text)) is not None:
                log.info("/model from %s in group %s", event.sender_name, event.group_id)
                self._spawn(self.run_model(event, model_command))
            case GroupMessage() if (sticker_command := parse_sticker_command(command_body)) is not None:
                log.info("/sticker from %s in group %s", event.sender_name, event.group_id)
                self._spawn(self.run_sticker(event, sticker_command))
            case GroupMessage() if (feature_command := parse_feature_command(command_body)) is not None:
                log.info("/feature from %s in group %s", event.sender_name, event.group_id)
                self._spawn(self.run_feature(event, feature_command))
            case GroupMessage() if (react_command := parse_react_command(command_text)) is not None:
                log.info("/react from %s in group %s", event.sender_name, event.group_id)
                self._spawn(self.run_react_command(event, react_command))
            case GroupMessage() if (asked := parse_ask_command(command_body)) is not None or (
                self.agent is not None and self._is_for_bot(event) and parse_command(command_body) is None
            ):
                log.info("Addressed by %s in group %s", event.sender_name, event.group_id)
                # Like a command, it isn't stored for /tldr. Its picture can still become a sticker.
                if event.image:
                    self.store.add_image(event.group_id, event.sender_id, event.timestamp, event.image.id)
                self._spawn(self.run_question(event, asked))
            case GroupMessage():
                # Any picture can become a sticker later, even one sent with /tldr or delivered twice.
                if event.image:
                    self.store.add_image(event.group_id, event.sender_id, event.timestamp, event.image.id)
                if event.sticker:
                    self.store.add_sticker_message(
                        event.group_id, event.timestamp, event.sticker.pack_id, event.sticker.sticker_id,
                    )
                # The body, so a /tldr sent as a reply or with a picture still counts as one.
                command = parse_command(command_body)
                if command is None:
                    text = render_mentions(event.text, event.mentions, self._display_name)
                    message = ChatMessage(event.group_id, event.sender_id, event.sender_name, event.timestamp, text)
                    # A redelivered message was already described, judged and considered for a reply.
                    if self.store.add(message):
                        self._queue_reaction(event)
                        if not self._ignores(event):
                            self._queue_sleep_reply(event)
                            self._queue_embeds(event)
                else:
                    log.info("/tldr from %s in group %s", event.sender_name, event.group_id)
                    self._spawn(self.run_tldr(event, command))

    def _handle_direct(self, msg: DirectMessage) -> None:
        """Direct messages only do /react, for people the bot knows from its groups.

        Anyone can message the bot's number, but rules are fed to the LLM on every
        group message, so strangers get no way in and no reply.
        """
        command = parse_react_command(normalize_command(msg.text))
        if command is None or self._ignores(msg):
            return
        if self.store.display_name(msg.sender_id) is None:
            log.info("Ignoring direct /react from unknown sender %s", msg.sender_id)
            return
        log.info("/react in a direct message from %s", msg.sender_id)
        self._spawn(self.run_react_command(msg, command))

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def reply(
        self,
        to: GroupMessage,
        text: str,
        attachments: list[tuple[str, bytes]] | None = None,
        sticker: Sticker | None = None,
        markdown: bool = False,
        edit_timestamp: int | None = None,
        conversation: bool = False,
        tags: Sequence[Tag] = (),
    ) -> int | None:
        """Reply to a group message, quoting it. markdown=True (for LLM output) shows its Markdown as Signal styles.

        A reply to LLM output is meant for the bot. conversation=True says the same of other texts.

        edit_timestamp edits an earlier reply to the same message instead.

        Returns the reply's timestamp, or None if Signal didn't confirm it.
        """
        timestamp = await self.signal.send_group(
            to.group_id,
            text,
            quote_timestamp=to.timestamp,
            quote_author=to.sender_number or to.sender_id,
            quote_text=to.text,
            attachments=attachments,
            sticker=sticker,
            markdown=markdown,
            **({"edit_timestamp": edit_timestamp} if edit_timestamp is not None else {}),
            **({"tags": tags} if tags else {}),
        )
        if timestamp is None:
            return None
        self._remember_sent(to.group_id, timestamp, attachments or [], conversation=conversation or markdown)
        if sticker is not None:
            self.store.add_sticker_message(to.group_id, timestamp, sticker.pack_id, sticker.sticker_id)
        return timestamp

    def _remember_sent(
        self, group_id: str, timestamp: int, attachments: list[tuple[str, bytes]], *, conversation: bool,
    ) -> None:
        """Keep a sent message's id, and its first picture for /sticker. Replies to a conversation message are for the bot."""
        if conversation:
            self.store.add_conversation_message(group_id, timestamp)
        self._own_messages[(group_id, timestamp)] = None
        while len(self._own_messages) > MAX_OWN_MESSAGES:
            del self._own_messages[next(iter(self._own_messages))]
        image = next((data for content_type, data in attachments if content_type.startswith("image/")), None)
        if image is not None:
            self._own_images[(group_id, timestamp)] = image
            while len(self._own_images) > MAX_OWN_IMAGES:
                del self._own_images[next(iter(self._own_images))]

    async def run_macka(self, msg: GroupMessage) -> None:
        try:
            try:
                cat = await self.cats.random_cat()
            except CatError as e:
                log.error("Cat download failed: %s", e)
                await self.reply(msg, "Sorry, I couldn't find a cat right now.")
                return
            await self.reply(msg, "🐈", attachments=[cat])
        except Exception:
            log.exception("/macka failed")

    async def run_macka_gen(self, msg: GroupMessage, command: MackaGenCommand) -> None:
        try:
            if self.cat_gen is None:
                await self.reply(msg, "Cat generation isn't set up (CAT_GEN_API_KEY is missing).")
                return
            if command.layout and command.prompt:
                await self.reply(
                    msg,
                    f"Grids only work without a prompt: /mackagen {command.layout}\n"
                    "With a prompt I can only make a single cat.",
                )
                return
            await self.signal.set_typing(msg.group_id, True)
            try:
                cat = await self.cat_gen.generate(command.prompt, command.layout)
            except CatError as e:
                log.error("Cat generation failed: %s", e)
                await self.reply(msg, "Sorry, I couldn't generate a cat right now.")
                return
            finally:
                await self.signal.set_typing(msg.group_id, False)
            await self.reply(msg, "🐈", attachments=[cat])
        except Exception:
            log.exception("/mackagen failed")

    def _is_own_message(self, msg: GroupMessage) -> bool:
        """Whether the bot sent this: its account, one of its replies, or the text of one of its embeds.

        On a linked personal account, the account is also its owner, whose links get no embed then.
        """
        own_account = self.cfg.signal_number in (msg.sender_number, msg.sender_id)
        return (
            own_account
            or (msg.group_id, msg.timestamp) in self._own_messages
            or (msg.group_id, msg.body or "") in self._embed_texts
        )

    def _queue_embeds(self, msg: GroupMessage) -> None:
        """Embed the social posts a message links to, unless the bot sent it."""
        if self.embeds is None or not msg.body or self._is_own_message(msg):
            return
        deadline = asyncio.get_running_loop().time() + EMBED_DEADLINE
        for link in find_post_links(msg.body):
            if self._pending_embeds >= MAX_PENDING_EMBEDS:
                log.warning("Too many pending embeds, skipping %s%s", link.platform, link.path)
                return
            self._pending_embeds += 1
            self._spawn(self.run_embed(msg, link, deadline))

    async def run_embed(self, msg: GroupMessage, link: PostLink, deadline: float) -> None:
        """Reply with a post's text and media, by the deadline or not at all.

        When no provider has the post, it says why if the platform does (an age-restricted
        Instagram post, say), and stays silent otherwise.
        """
        assert self.embeds is not None
        try:
            async with asyncio.timeout_at(deadline), self._embed_slot, self.embeds.embed(link) as embed:
                if embed is None:
                    log.info("No embed for %s%s", link.platform, link.path)
                    if (reason := await self.embeds.unavailable_reason(link)) is not None:
                        await self.reply(msg, reason)
                    return
                self._embed_texts[(msg.group_id, embed.text)] = None
                while len(self._embed_texts) > MAX_OWN_MESSAGES:
                    del self._embed_texts[next(iter(self._embed_texts))]
                await self.reply(msg, embed.text, attachments=embed.attachments() or None)
        except TimeoutError:
            log.info("Dropped the embed of %s%s, it wasn't ready in time", link.platform, link.path)
        except Exception:
            log.exception("Embedding %s%s failed", link.platform, link.path)
        finally:
            self._pending_embeds -= 1

    async def run_course(self, msg: GroupMessage, command: CourseCommand) -> None:
        try:
            await self._run_course(msg, command)
        except Exception:
            log.exception("/předmět failed")

    async def _run_course(self, msg: GroupMessage, command: CourseCommand) -> None:
        if command.abbreviation is None:
            await self.reply(msg, "Usage: /předmět <ZKRATKA>, for example /předmět IZP")
            return
        fit, muni = await asyncio.gather(
            self.courses.lookup(command.abbreviation),
            self.muni_courses.lookup(command.abbreviation),
            return_exceptions=True,
        )
        courses: list[Course] = []
        failed = False
        for found in (fit, muni):
            if isinstance(found, CourseError):
                log.error("Course lookup failed: %s", found)
                failed = True
            elif isinstance(found, BaseException):
                raise found
            elif found is not None:
                courses += found
        if not courses:
            if failed:
                await self.reply(msg, "Sorry, I couldn't fetch the course lists right now.")
                return
            abbreviation = command.abbreviation
            if len(abbreviation) > MAX_COURSE_ABBREVIATION_CHARS:
                abbreviation = abbreviation[: MAX_COURSE_ABBREVIATION_CHARS - 1] + "…"
            await self.reply(msg, f"I don't know a FIT VUT or MUNI course abbreviated {abbreviation}.")
            return
        lines = [f"{command.abbreviation.upper()}:"]
        for course in courses[:MAX_COURSE_NAMES]:
            lines.append(f"• {course.name} ({course.school})" + (f"\n  {course.url}" if course.url else ""))
        if len(courses) > MAX_COURSE_NAMES:
            lines.append("• …")
        await self.reply(msg, "\n".join(lines))

    async def run_kachna(self, msg: GroupMessage) -> None:
        """Reply with whether Kachna is open. Never raises."""
        try:
            try:
                text = format_kachna(await self.kachna.status(), _now())
            except KachnaError as e:
                log.error("Kachna status failed: %s", e)
                text = "Sorry, I couldn't check Kachna right now."
            await self.reply(msg, text)
        except Exception:
            log.exception("/kachna failed")

    async def run_feature(self, msg: GroupMessage, command: FeatureCommand) -> None:
        try:
            await self.reply(msg, await self._file_feature(msg, command))
        except Exception:
            log.exception("/feature failed")

    async def _file_feature(self, msg: GroupMessage, command: FeatureCommand) -> str:
        """File the request as a GitHub issue and return what to tell the sender."""
        if self.github is None or not self.github.can_file_issues:
            return "Feature requests aren't set up (GITHUB_TOKEN is missing)."
        if command.request is None:
            return "Usage: /feature <what the bot should do>\nI'll save it for the next build session."
        if len(command.request) > MAX_REQUEST_CHARS:
            return f"That request is too long, the limit is {MAX_REQUEST_CHARS} characters."
        # No await between the check and the update, so a burst can't slip through.
        now = time.monotonic()
        last = self._last_feature.get(msg.sender_id)
        if last is not None and now - last < COOLDOWN_SECONDS:
            return f"You can send one request every {COOLDOWN_SECONDS // 60} minutes, try again later."
        self._last_feature[msg.sender_id] = now
        try:
            issue = await self.github.create(
                issue_title(command.request), issue_body(command.request, msg.sender_name), [FEATURE_LABEL]
            )
        except GitHubError as e:
            # It may have been saved anyway, for example when only the response timed out.
            log.error("Filing a feature request failed: %s", e)
            return (
                "Sorry, I couldn't confirm that your request was saved. "
                f"Check the open requests before sending it again:\n{self.github.requests_url}"
            )
        if FEATURE_LABEL not in issue.labels:
            log.error("Issue #%d was created without the %s label", issue.number, FEATURE_LABEL)
            return f"Saved as #{issue.number}, but without its label, so tell the maintainer.\n{issue.url}"
        return f"Saved as #{issue.number} for the next build session to review. It's public.\n{issue.url}"

    def _sticker_usage(self) -> str:
        pack, count = self.store.sticker_pack(), self.store.sticker_count()
        if pack is None:
            return f"{STICKER_USAGE}\n\nThe pack is empty."
        return f"{STICKER_USAGE}\n\nThe pack has {count} of {MAX_STICKERS} stickers:\n{pack.url}"

    async def run_sticker(self, msg: GroupMessage, command: StickerCommand) -> None:
        try:
            if (text := await self._sticker_command(msg, command)) is not None:
                await self.reply(msg, text)
        except Exception:
            log.exception("/sticker failed")

    async def _sticker_command(self, msg: GroupMessage, command: StickerCommand) -> str | None:
        """Carry out a /sticker command. Returns what to tell the sender, or None if the bot replied already."""
        if self.sticker_packs is None:
            return "Stickers aren't set up (SIGNAL_CLI_DIR is missing)."
        try:
            match command:
                case StickerUsage():
                    return self._sticker_usage()
                case StickerAdd(emoji=emoji):
                    return await self._add_sticker(msg, emoji)
                case StickerList():
                    return await self._list_stickers(msg)
                case StickerRemove(positions=positions):
                    return await self._remove_stickers(msg, positions)
                case StickerEmoji(emoji=emoji, position=position):
                    return await self._set_sticker_emoji(msg, emoji, position)
        except StickerRateLimited:
            return "Signal only lets me upload about 20 sticker packs a day, try again later."
        except StickerUploadError as e:
            log.error("Sticker pack upload failed: %s", e)
            return "Sorry, I couldn't upload the sticker pack right now."

    async def _add_sticker(self, msg: GroupMessage, emoji: str | None) -> str | None:
        if emoji is not None:
            # The same check and form as the model's pick, so keycaps like 1️⃣ work here too.
            if (checked := emoji_from_response(emoji)) is None:
                return f"{emoji} isn't an emoji.\n\n{STICKER_USAGE}"
            emoji = checked
        if msg.image is None and msg.quote is None:
            return self._sticker_usage()
        assert self.sticker_packs is not None
        await self.signal.set_typing(msg.group_id, True)
        try:
            async with self._sticker_lock:
                if self.store.sticker_count() >= MAX_STICKERS:
                    return f"The pack is full, it has {MAX_STICKERS} stickers. /sticker remove <n> makes room."
                image = await self._sticker_source(msg)
                if isinstance(image, str):
                    return image
                try:
                    sticker_image = await asyncio.to_thread(make_sticker, image)
                except StickerError as e:
                    log.warning("Sticker conversion failed: %s", e)
                    return "I couldn't turn that into a sticker."
                chosen_emoji = emoji if emoji is not None else await self._auto_sticker_emoji(sticker_image)
                sticker = NewSticker(sticker_image, chosen_emoji)
                stickers = [*self.store.stickers(), sticker]
                # Saved only once the pack with it is uploaded.
                pack = await self.sticker_packs.upload(stickers)
                self.store.add_sticker(sticker.image, sticker.emoji, pack)
        finally:
            await self.signal.set_typing(msg.group_id, False)
        position = len(stickers) - 1
        # The sticker itself is the reply. Tapping it opens the new pack, ready to install.
        try:
            await self.signal.install_sticker_pack(pack.pack_id, pack.pack_key)
            await self.reply(msg, "", sticker=Sticker(pack.pack_id, position))
            return None
        except httpx.HTTPError as e:
            log.warning("Sending the new sticker failed: %s", e)
            return f"Added as sticker {position + 1}:\n{pack.url}"

    async def _auto_sticker_emoji(self, image: bytes) -> str:
        """A vision model's emoji for a new sticker, or the default if it can't choose one."""
        try:
            async with asyncio.timeout(QUICK_TIMEOUT):
                response = await self.llm.choose_image_emoji(("image/png", image), self.cfg.vision_model)
            chosen = emoji_from_response(response)
        except Exception:
            log.exception("Sticker emoji selection failed, using the default")
            return DEFAULT_EMOJI
        if chosen is None:
            log.warning("Sticker emoji selection returned something other than one emoji, using the default")
            return DEFAULT_EMOJI
        return chosen

    async def _sticker_source(self, msg: GroupMessage) -> bytes | str:
        """The image a /sticker message is about, its own or the one it replies to, or why there's none."""
        missing = "I can't find that image. I only know images sent while I'm running."
        attachment_id = msg.image.id if msg.image else None
        if attachment_id is None and msg.quote is not None:
            if (own := self._own_images.get((msg.group_id, msg.quote.timestamp))) is not None:
                return own
            attachment_id = self.store.image(msg.group_id, msg.quote.author_ids, msg.quote.timestamp)
        if attachment_id is None:
            return missing
        try:
            image = await self.signal.attachment(attachment_id, MAX_STICKER_SOURCE_BYTES)
        except httpx.HTTPError as e:
            log.warning("Image download failed: %s", e)
            return missing
        return "That image is too big for a sticker." if image is None else image

    async def _list_stickers(self, msg: GroupMessage) -> str | None:
        pack, stickers = self.store.sticker_pack(), self.store.stickers()
        if pack is None:
            return "The pack is empty."
        sheet = await asyncio.to_thread(pack_sheet, [s.image for s in stickers])
        caption = f"The pack has {len(stickers)} of {MAX_STICKERS} stickers:\n{pack.url}"
        await self.reply(msg, caption, attachments=[("image/jpeg", sheet)])
        return None

    def _targets(self, msg: GroupMessage, positions: tuple[int, ...], stickers: list[PackSticker]) -> list[int] | str:
        """The 1-based positions of the stickers a command names, by number or by replying to one.

        A string says why there are none.
        """
        if not positions:
            sticker_id = self.store.sticker_message(msg.group_id, msg.quote.timestamp) if msg.quote else None
            ids = [s.id for s in stickers]
            if sticker_id not in ids:
                return "Reply to a sticker from the pack, or give its number. /sticker list shows the numbers."
            return [ids.index(sticker_id) + 1]
        if missing := [p for p in positions if p > len(stickers)]:
            return f"There's no sticker {missing[0]}, the pack has {len(stickers)}."
        return sorted(set(positions))

    async def _remove_stickers(self, msg: GroupMessage, positions: tuple[int, ...]) -> str:
        assert self.sticker_packs is not None
        async with self._sticker_lock:
            stickers = self.store.stickers()
            targets = self._targets(msg, positions, stickers)
            if isinstance(targets, str):
                return targets
            removed = {stickers[p - 1].id for p in targets}
            remaining = [s for s in stickers if s.id not in removed]
            pack = await self.sticker_packs.upload(remaining) if remaining else None
            self.store.remove_stickers(list(removed), pack)
        if pack is None:
            return "Removed the last sticker, the pack is empty now."
        removed_names = f"stickers {', '.join(map(str, targets))}" if len(targets) > 1 else f"sticker {targets[0]}"
        return f"Removed {removed_names}. The new pack:\n{pack.url}"

    async def _set_sticker_emoji(self, msg: GroupMessage, emoji: str, position: int | None) -> str:
        assert self.sticker_packs is not None
        if (checked := emoji_from_response(emoji)) is None:
            return f"{emoji} isn't an emoji.\n\n{STICKER_USAGE}"
        emoji = checked
        async with self._sticker_lock:
            stickers = self.store.stickers()
            targets = self._targets(msg, () if position is None else (position,), stickers)
            if isinstance(targets, str):
                return targets
            [target] = targets
            changed = stickers[target - 1]
            pack = await self.sticker_packs.upload(
                [NewSticker(s.image, emoji) if s.id == changed.id else s for s in stickers]
            )
            self.store.set_sticker_emoji(changed.id, emoji, pack)
        return f"Sticker {target} is {emoji} now. The new pack:\n{pack.url}"

    async def convert_webp_stickers(self) -> None:
        """Turn stickers saved before stickers were PNGs into PNGs. Never raises.

        signal-cli sends WebP stickers without a picture type, see STICKER_CONTENT_TYPE.
        """
        try:
            async with self._sticker_lock:
                for sticker in self.store.stickers():
                    if not sticker.image.startswith(PNG_SIGNATURE):
                        self.store.set_sticker_image(sticker.id, await asyncio.to_thread(make_sticker, sticker.image))
                        log.info("Converted sticker %d to PNG", sticker.id)
        except Exception:
            log.exception("Converting stickers to PNG failed")

    @property
    def reaction_rules(self) -> tuple[ReactionRule, ...]:
        return load_rules(self.store.setting(REACTION_RULES_SETTING))

    def _queue_sleep_reply(self, msg: GroupMessage) -> None:
        """Occasionally tell authors of ordinary late-night messages to go to sleep."""
        body = (msg.body or "").strip()
        if not body or body.startswith("/"):
            return
        if self.cfg.signal_number in (msg.sender_id, msg.sender_number):
            return
        # When it was sent, not when it arrived: a message can be delivered late.
        sent_at = datetime.fromtimestamp(msg.timestamp / 1000, LOCAL_TZ)
        if not is_late_night(sent_at) or self._sleep_random() >= SLEEP_REPLY_PROBABILITY:
            return
        self._spawn(self.run_sleep_reply(msg))

    async def run_sleep_reply(self, msg: GroupMessage) -> None:
        try:
            await self.reply(msg, SLEEP_REPLY_TEXT)
        except Exception:
            log.exception("Late-night sleep reply failed")

    def _queue_reaction(self, msg: GroupMessage) -> None:
        # Other attachments, like files and videos, have nothing to describe or judge.
        has_sticker = msg.sticker is not None and self.stickers is not None
        has_pictures = bool(judged_images(msg.attachments)) or has_sticker
        has_text = bool(msg.body) or has_sticker
        if not has_pictures and not (has_text and self.reaction_rules):
            return
        if self._pending_reactions >= MAX_PENDING_REACTIONS:
            log.warning("Too many pending reactions, skipping a message")
            return
        self._pending_reactions += 1
        self._spawn(self.run_reaction(msg))

    async def run_reaction(self, msg: GroupMessage) -> None:
        try:
            async with self._reaction_slot:
                await self._react(msg)
        except Exception:
            log.exception("Reaction failed")
        finally:
            self._pending_reactions -= 1

    async def _react(self, msg: GroupMessage) -> None:
        """Describe the message's pictures for /tldr, and react if it matches a rule."""
        description = await self._picture_description(msg)
        if description is not None:
            self.store.set_picture(msg.group_id, msg.sender_id, msg.timestamp, description)
        rules = self.reaction_rules
        if not rules or self._ignores(msg):
            return
        state = judged_state(await self._judged_text(msg), description)
        if not state:
            return
        try:
            choice = await self.llm.choose(state, INSTRUCTIONS, build_criteria(rules), self.cfg.reaction_model)
        except LLMError as e:
            log.warning("Reaction decision failed: %s", e)
            return
        rule = pick_rule(choice, rules)
        if rule is not None:
            await self.signal.send_reaction(
                msg.group_id, rule.emoji, msg.sender_number or msg.sender_id, msg.timestamp,
            )

    async def _picture_description(self, msg: GroupMessage) -> str | None:
        """What the message's pictures or sticker show, or None without any or when that fails."""
        # The same stickers come up again and again, so each is described once, and one that
        # failed isn't tried again for a while.
        if msg.sticker is not None and (cached := self._sticker_descriptions.get(msg.sticker)) is not None:
            description, at = cached
            if description is not None or time.monotonic() - at < STICKER_RETRY_AFTER:
                return description
        description = await self._describe(msg)
        if msg.sticker is not None:
            self._sticker_descriptions.pop(msg.sticker, None)  # re-added as the newest
            if len(self._sticker_descriptions) >= MAX_STICKER_DESCRIPTIONS:
                del self._sticker_descriptions[next(iter(self._sticker_descriptions))]
            self._sticker_descriptions[msg.sticker] = (description, time.monotonic())
        return description

    async def _describe(self, msg: GroupMessage) -> str | None:
        """Download and describe the message's pictures or sticker. None when there's nothing or it fails."""
        try:
            async with asyncio.timeout(PICTURE_TIMEOUT):
                images = await self._download_pictures(msg)
                if not images:
                    return None
                description = (await self.llm.describe_images(images, self.cfg.vision_model)).strip()
                return description[:MAX_DESCRIPTION_CHARS] or None
        except TimeoutError:
            log.warning("Picture description took over %ss", PICTURE_TIMEOUT)
        except LLMError as e:
            log.warning("Picture description failed: %s", e)
        return None

    async def _download_pictures(self, msg: GroupMessage) -> list[tuple[str, bytes]]:
        """The pictures to describe, as (content type, data). Failed and oversized ones are left out."""
        if msg.sticker is not None:
            if self.stickers is None:
                return []
            try:
                return [("image/png", await self.stickers.picture(msg.sticker))]
            except StickerError as e:
                log.warning("Sticker picture failed: %s", e)
                return []
        images: list[tuple[str, bytes]] = []
        for attachment in judged_images(msg.attachments):
            try:
                data = await self.signal.attachment(attachment.id, MAX_IMAGE_BYTES)
            except httpx.HTTPError as e:
                log.warning("Attachment download failed: %s", e)
                continue
            if data is not None:
                images.append((attachment.content_type, data))
        return images

    async def _judged_text(self, msg: GroupMessage) -> str | None:
        """What the decision model reads: the typed text, or a sticker's emoji on its own."""
        if msg.body:
            return render_mentions(msg.body, msg.mentions, self._display_name)[:MAX_MESSAGE_CHARS]
        if msg.sticker is None or self.stickers is None:
            return None
        try:
            return await self.stickers.emoji(msg.sticker)
        except StickerError as e:
            log.warning("Sticker lookup failed: %s", e)
            return None

    @property
    def ignored(self) -> tuple[str, ...]:
        return load_ignored(self.store.setting(IGNORED_SETTING))

    def _ignores(self, msg: GroupMessage | DirectMessage) -> bool:
        return msg.sender_id in self.ignored

    async def run_ignore(self, msg: GroupMessage, ignore: bool) -> None:
        try:
            await self.reply(msg, await self._ignore_reply(msg, ignore))
        except Exception:
            log.exception("/ignore failed")

    async def _ignore_reply(self, msg: GroupMessage, ignore: bool) -> str:
        """Ignore the people a message mentions, or stop ignoring them, and return what to tell the sender."""
        if any(self._is_bot(m.uuid, m.number) for m in msg.mentions):
            return "I can't ignore myself."
        people = {m.uuid or m.number: mention_name(m, self._display_name) for m in msg.mentions if m.uuid or m.number}
        if not people:  # a name typed by hand
            people = {t.member_id: self._display_name(t.member_id) or UNKNOWN_MENTION for t in await self._tags(msg.group_id, msg.body or "")}
        # Signal doesn't let people mention themselves.
        if not people and not ignore and self._ignores(msg):
            people = {msg.sender_id: public_name(msg.sender_name)}
        # Read only now that nothing is awaited any more, so two commands at once can't undo each other.
        ignored = self.ignored
        if not people:
            names = ", ".join(self._display_name(i) or UNKNOWN_MENTION for i in ignored)
            return f"I'm ignoring: {names or 'nobody'}\n\n{IGNORE_USAGE}"
        kept = tuple(i for i in ignored if i not in people)
        self.store.set_setting(IGNORED_SETTING, dump_ignored((*kept, *people) if ignore else kept))
        names = ", ".join(people.values())
        if ignore:
            return f"🔇 I'm ignoring {names} now. Anyone can undo it with /unignore @Name, and they can with just /unignore."
        return f"🔊 I'm not ignoring {names} any more."

    async def run_memory(self, msg: GroupMessage, command: MemoryCommand) -> None:
        try:
            # A reply to it is for the bot, like "forget 3, it's wrong".
            await self.reply(msg, await self._memory_reply(msg, command), conversation=True)
        except Exception:
            log.exception("/memory failed")

    async def _memory_reply(self, msg: GroupMessage, command: MemoryCommand) -> str:
        """Carry out a /memory command and return what to tell the sender."""
        if self.agent is None:
            return "I have no memory here (AGENT_URL is missing)."
        if isinstance(command, MemoryUsage):
            return MEMORY_USAGE
        if isinstance(command, MemoryAdd | MemoryEdit) and len(command.fact) > MAX_FACT_CHARS:
            return f"That's too long for one fact, the limit is {MAX_FACT_CHARS} characters."
        try:
            result = await self.agent.facts(command, public_name(msg.sender_name))
        except FactError as e:
            return str(e)
        except AgentError as e:
            log.error("/memory failed: %s", e)
            return "Sorry, I can't get to my memory right now."
        match command:
            case MemoryShow(search=search):
                return format_facts(result, search)
            case MemoryAdd():
                return "\n".join(f"🧠 Remembered as {f.id}: {f.fact}" for f in result.facts)
            case MemoryEdit():
                return "\n".join(f"🧠 Fact {f.id} is now: {f.fact}" for f in result.facts)
            case MemoryRemove(ids=ids):
                missing = [i for i in ids if all(f.id != i for f in result.facts)]
                return "\n".join([f"🧠 Forgot: {f.fact}" for f in result.facts] + [f"There's no fact {i}." for i in missing])

    async def run_react_command(self, msg: GroupMessage | DirectMessage, command: ReactCommand) -> None:
        try:
            text = self._react_command_reply(command)
            match msg:
                case GroupMessage():
                    await self.reply(msg, text)
                case DirectMessage():
                    await self.signal.send_direct(msg.sender_number or msg.sender_id, text)
        except Exception:
            log.exception("/react failed")

    def _react_command_reply(self, command: ReactCommand) -> str:
        """Carry out a /react command and return what to tell the sender."""
        rules = self.reaction_rules
        match command:
            case ReactShow():
                listing = "\n".join(f"{r.emoji} {r.topic}" for r in rules) or "No rules, so I don't react to anything."
                return f"Reaction rules:\n{listing}\n\n{REACT_USAGE}"
            case ReactAdd(emoji=emoji, topic=topic):
                if not is_emoji(emoji):
                    return f"{emoji} isn't an emoji.\n\n{REACT_USAGE}"
                updated = with_rule(rules, ReactionRule(emoji, topic))
                combined = next(r for r in updated if same_emoji(r.emoji, emoji))
                # The words join whatever the emoji already reacted to, so the limit is about the result.
                if len(combined.topic) > MAX_TOPIC_CHARS:
                    return f"That topic is too long, the limit is {MAX_TOPIC_CHARS} characters."
                if len(updated) > MAX_RULES:
                    return f"That's too many rules, the limit is {MAX_RULES}."
                if updated == rules:
                    return f"{emoji} already reacts to: {combined.topic}"
                self.store.set_setting(REACTION_RULES_SETTING, dump_rules(updated))
                return f"{emoji} now reacts to: {combined.topic}"
            case ReactRemove(emoji=emoji):
                if not any(same_emoji(r.emoji, emoji) for r in rules):
                    return f"There's no rule for {emoji}."
                self.store.set_setting(REACTION_RULES_SETTING, dump_rules(without_rule(rules, emoji)))
                return f"Removed the rule for {emoji}."

    @property
    def current_model(self) -> str:
        """The model for summaries: the one /model chose, or the configured one."""
        return self.store.setting(MODEL_SETTING) or self.cfg.llm_model

    @property
    def agent_model(self) -> str:
        """The model for answers and background jobs: the one /model chose, or the configured one."""
        chosen = self.store.setting(MODEL_SETTING)
        return chosen if chosen and ask.MODEL_SLUG_RE.fullmatch(chosen) else self.cfg.ask_model

    def _describe_model(self) -> str:
        if chosen := self.store.setting(MODEL_SETTING):
            return chosen
        return f"{self.cfg.ask_model} for answers, {self.cfg.llm_model} for /tldr"

    async def run_model(self, msg: GroupMessage, command: ModelCommand) -> None:
        try:
            await self._run_model(msg, command)
        except Exception:
            log.exception("/model failed")

    async def _run_model(self, msg: GroupMessage, command: ModelCommand) -> None:
        if command.slug is not None and command.slug.lower() == "default":
            self.store.set_setting(MODEL_SETTING, None)
            await self.reply(msg, f"Model reset to the default: {self._describe_model()}")
            return

        try:
            models = await self.llm.available_models()
        except LLMError as e:
            log.error("Model list failed: %s", e)
            await self.reply(msg, f"Current model: {self._describe_model()}\nI couldn't fetch the model list right now.")
            return

        if command.slug is None:
            await self.reply(
                msg,
                f"Current model: {self._describe_model()}\n\n{format_models(models, self.agent_model)}\n\n"
                "/model <slug> changes it, /model default resets it.\n"
                "/ask <slug> <question> and /tldr <slug> use a model just once.",
            )
            return

        model = find_model(models, command.slug)
        if model is None:
            await self.reply(msg, f"I don't know the model {command.slug}. /model lists the available ones.")
            return
        self.store.set_setting(MODEL_SETTING, model.slug)
        warning = "\nIt's down right now. Until it's back, I answer with the default one, and summaries may fail." if model.online is False else ""
        await self.reply(msg, f"Model changed to {model.slug}{warning}")

    async def run_tldr(self, msg: GroupMessage, command: TldrCommand) -> None:
        try:
            await self._run_tldr(msg, command)
        except Exception:
            log.exception("/tldr failed")

    async def _run_tldr(self, msg: GroupMessage, command: TldrCommand) -> None:
        if command.error:
            await self.reply(
                msg,
                "Usage: /tldr [N] | /tldr since HH:MM | /tldr afk\n"
                "Add a model slug at the end to use that model for one summary, like /tldr 50 glm.\n"
                f"Without a number I summarize the last {self.cfg.default_count} messages "
                f"(max {self.cfg.max_count}).\n"
                "since HH:MM summarizes everything since that time, in CET/CEST "
                "(a time later today means yesterday).\n"
                "afk summarizes everything since your last message.",
            )
            return

        model = self.current_model if command.model is None else await self._resolve_model(msg, command.model)
        if model is None:
            return
        await self._summarize(msg, command, model)

    async def _resolve_model(self, msg: GroupMessage, slug: str) -> str | None:
        """The exact slug of a chat model. On None, the sender has already been told why."""
        try:
            found = find_model(await self.llm.available_models(), slug)
        except LLMError as e:
            log.error("Model list failed: %s", e)
            await self.reply(msg, f"I couldn't check the model {slug} right now.")
            return None
        if found is None:
            await self.reply(msg, f"I don't know the model {slug}. /model lists the available ones.")
            return None
        return found.slug

    def _is_bot(self, uuid: str, number: str | None) -> bool:
        return number == self.cfg.signal_number or (self.own_uuid is not None and uuid == self.own_uuid)

    def _mentions_bot(self, msg: GroupMessage) -> bool:
        """Whether a message addresses the bot: by a typed @Ušatec at its start, or by someone else's mention.

        Only the message itself counts, not its quote. A typed name works for the account's owner too,
        but not in messages the bot sent.
        """
        if TYPED_NAME_RE.match(msg.body or "") and (msg.group_id, msg.timestamp) not in self._own_messages:
            return True
        return any(self._is_bot(m.uuid, m.number) for m in msg.mentions) and not self._is_own_message(msg)

    def _is_for_bot(self, msg: GroupMessage) -> bool:
        """Whether a message mentions the bot, or replies with text or a picture to something it said.

        Not a reply to its cats, stickers or embedded posts: people talk about those with each other.
        Nor one that starts with "silent".
        """
        return self._mentions_bot(msg) or (
            msg.quote is not None
            and bool(msg.body or msg.image)
            and not SILENT_RE.match(msg.body or "")
            and self.store.is_conversation_message(msg.group_id, msg.quote.timestamp)
            and not self._is_own_message(msg)
        )

    def _decides_by_reply(self, msg: GroupMessage) -> bool:
        """Take a plain yes or no in reply to a confirmation request like a 👍 or 👎. Returns whether it was one."""
        target = (msg.group_id, msg.quote.timestamp) if msg.quote is not None else None
        if target not in self._approvals or self._is_own_message(msg):
            return False
        word = (msg.body or "").strip(" \n.,!").casefold()
        if word not in APPROVE_WORDS | DECLINE_WORDS:
            return False
        self._spawn(self._decide(self._approvals.pop(target), word in APPROVE_WORDS))
        return True

    async def run_question(self, msg: GroupMessage, asked: str | None = None) -> None:
        try:
            await self._run_question(msg, asked)
        except Exception:
            log.exception("Answering a message failed")

    async def _run_question(self, msg: GroupMessage, asked: str | None) -> None:
        """Answer a message that's for the bot. The agent gets this message and the one it replies to, nothing else.

        asked is what follows /ask or /prompt, None for a mention or a reply to the bot.
        """
        if self.agent is None:
            await self.reply(msg, "I can't answer questions here (AGENT_URL is missing).")
            return
        if asked == "" and msg.quote is None and msg.image is None:
            await self.reply(msg, f"What do you want to know? You can also just mention me: @{BOT_NAME} <question>")
            return
        if asked is None:
            # The bot's own name, whatever its profile says, so the model knows who's meant.
            mentions = [
                replace(m, uuid="", fallback=BOT_NAME) if self._is_bot(m.uuid, m.number) else m for m in msg.mentions
            ]
            question = render_mentions(msg.body or "", mentions, self._display_name).strip()
        else:
            question = asked
        question = question or f"@{BOT_NAME}"  # just a picture, or a command in reply to something
        if len(question) > ask.MAX_MESSAGE_CHARS:
            await self.reply(msg, f"That message is too long for me, the limit is {ask.MAX_MESSAGE_CHARS} characters.")
            return
        if self._pending_questions >= ask.MAX_PENDING:
            await self.reply(msg, f"I'm already working on {ask.MAX_PENDING} messages, try again in a bit.")
            return
        self._pending_questions += 1
        live = self._live_reply(msg)
        # Its name is how the agent knows the run.
        work = asyncio.create_task(self._work_on(msg, asked, question, live), name=str(msg.timestamp))
        self._working[(msg.group_id, msg.timestamp)] = work
        live.on_sent = lambda timestamp: self._working.__setitem__((msg.group_id, timestamp), work)
        try:
            async with asyncio.timeout(ask.ASK_TIMEOUT):
                await asyncio.wait({work})
            if work.cancelled():
                await live.finish("🛑 Stopped.", lambda: self.reply(msg, "🛑 Stopped."), quiet=True)
            else:
                work.result()  # raises what went wrong
        except TimeoutError:
            log.error("Answering a message took over %ss", ask.ASK_TIMEOUT)
            work.cancel()
            await asyncio.wait({work})
            await self._finish(msg, live, _ask_error_reply(TimeoutError(), self.agent_model))
        finally:
            work.cancel()  # when the bot itself stops
            self._cant_stop(work)
            self._pending_questions -= 1

    async def _work_on(self, msg: GroupMessage, asked: str | None, question: str, live: LiveReply) -> None:
        model = self.agent_model
        await live.start(THINKING_STATUS)
        if asked is not None:
            # Only after a command: "@Ušatec deepseek is down?" is about the model, not for it.
            slug, question = await self._split_model(question)
            model = slug or model
        picture = await self._picture_description(msg)
        if picture is not None:
            self._question_pictures[(msg.group_id, msg.sender_id, msg.timestamp)] = picture
            while len(self._question_pictures) > MAX_QUESTION_PICTURES:
                del self._question_pictures[next(iter(self._question_pictures))]
        await self._answer_question(msg, question, model, live, picture, is_choice=model != self.agent_model)

    def _run_replied_to(self, msg: GroupMessage) -> str | None:
        """The run still going on whose status or question this message replies to."""
        work = self._working.get((msg.group_id, msg.quote.timestamp)) if msg.quote is not None else None
        return work.get_name() if work is not None else None

    def _cant_stop(self, work: asyncio.Task | None) -> None:
        """Forget the messages that stop this work, because it's done or already sending its answer."""
        self._working = {key: task for key, task in self._working.items() if task is not work}

    def _live_reply(self, msg: GroupMessage) -> LiveReply:
        # With Markdown, because the last edit is usually an answer. Status texts have none.
        return LiveReply(lambda text, edited: self.reply(msg, text, markdown=True, edit_timestamp=edited))

    async def _finish(
        self, msg: GroupMessage, live: LiveReply, text: str, images: list[tuple[str, bytes]] | None = None,
        tags: Sequence[Tag] = (),
    ) -> None:
        """Send the final reply, in place of the status message where possible."""
        await live.finish(
            text, lambda: self.reply(msg, text, attachments=images, markdown=True, tags=tags), as_new=bool(images or tags),
        )

    async def _request_approval(self, msg: GroupMessage, approval_id: str, action: str) -> None:
        if not await self._ask_group(msg.group_id, approval_id, action, lambda text: self.reply(msg, text, conversation=True)):
            await self._decide(approval_id, False)  # nobody can react to it

    async def _ask_group(
        self, group_id: str, approval_id: str, action: str, send: Callable[[str], Awaitable[int | None]],
    ) -> bool:
        """Ask the group to confirm what the agent wants to do. Anyone's reaction decides. False when it couldn't be sent."""
        timestamp = None
        self._sending_approvals += 1
        try:
            timestamp = await send(
                f"Should I do this? React with {APPROVE_EMOJI} or {DECLINE_EMOJI} within 3 minutes.\n\n{action}",
            )
        except httpx.HTTPError as e:
            log.error("Asking for a confirmation failed: %s", e)
        finally:
            self._sending_approvals -= 1
            early = self._early_reactions.get((group_id, timestamp)) if timestamp is not None else None
            if not self._sending_approvals:
                self._early_reactions.clear()
        if timestamp is None:
            return False
        if early is not None:
            await self._decide(approval_id, early)
        else:
            self._approvals[(group_id, timestamp)] = approval_id
        return True

    async def deliver_outbox(self) -> None:
        """Post what the agent has to say by itself, like reminders and job results, until cancelled. Never raises."""
        assert self.agent is not None
        outcome: dict[str, str] = {}  # what became of the last message, until the agent knows
        delay = OUTBOX_RETRY_DELAY
        while True:
            while not self.signal.connected:
                await asyncio.sleep(1)
            try:
                message = await self.agent.next_message(model=self.agent_model, **outcome)
            except AgentError as e:
                log.warning("Asking the agent for messages failed, trying again in %ss: %s", delay, e)
                await asyncio.sleep(delay)
                delay = min(delay * 2, OUTBOX_MAX_RETRY_DELAY)
                continue
            outcome, delay = {}, OUTBOX_RETRY_DELAY
            if message is None:
                continue
            try:
                posted = await self._post_message(message)
            except Exception:
                log.exception("Posting the agent's message %s failed", message.id)
                posted = False
            # Stopping before the agent hears this makes it post the message again, and so does a send
            # that times out after Signal took it. Twice is better than never.
            outcome = {"sent" if posted else "failed": message.id}

    async def _post_message(self, message: OutboxMessage) -> bool:
        """Post a message from the agent's outbox. False when it should be tried again later."""
        group_id = message.group_id
        if self.cfg.allowed_groups and group_id not in self.cfg.allowed_groups:
            log.warning("Dropping the agent's message %s for non-allowed group %s", message.id, group_id)
            return True
        if message.approval_id is not None:
            return await self._ask_group(
                group_id, message.approval_id, message.text, lambda text: self.signal.send_group(group_id, text),
            )
        images = await asyncio.to_thread(sendable_pictures, message.images)
        tags = await self._tags(group_id, message.text)
        timestamp = await self.signal.send_group(
            group_id, message.text, attachments=images or None, markdown=message.markdown, **({"tags": tags} if tags else {}),
        )
        # Signal took it, or this would have raised. So it counts as posted even without a timestamp.
        if timestamp is not None:
            self._remember_sent(group_id, timestamp, images, conversation=True)
        return True

    def _handle_reaction(self, reaction: GroupReaction) -> None:
        """Stop work on a ❌, or pass a 👍 or 👎 on a confirmation request on to the agent. The first one counts."""
        stops = reaction.emoji.startswith(STOP_EMOJIS)
        if stops and (work := self._working.get((reaction.group_id, reaction.target_timestamp))) is not None:
            log.info("%s stopped the bot", reaction.sender_id)
            work.cancel()
            return
        approved = reaction.emoji.startswith(APPROVE_EMOJI)
        if not approved and not stops and not reaction.emoji.startswith(DECLINE_EMOJI):
            return
        target = (reaction.group_id, reaction.target_timestamp)
        approval_id = self._approvals.pop(target, None)
        if approval_id is None:
            if self._sending_approvals:
                self._early_reactions.setdefault(target, approved)
        else:
            log.info("%s %s the agent's action", reaction.sender_id, "confirmed" if approved else "declined")
            self._spawn(self._decide(approval_id, approved))

    async def _decide(self, approval_id: str, approved: bool) -> None:
        assert self.agent is not None
        try:
            if not await self.agent.decide(approval_id, approved):
                log.info("The agent no longer waited for approval %s", approval_id)
        except AgentError as e:
            log.error("Passing on a decision failed: %s", e)

    async def _split_model(self, text: str) -> tuple[str | None, str]:
        """A leading model slug and the rest of a question. Without the model list, it's all the rest.

        Only slugs the agent accepts count, so one it would reject is never picked.
        """
        if len(text.split(maxsplit=1)) < 2:
            return None, text
        try:
            async with asyncio.timeout(QUICK_TIMEOUT):
                models = await self.llm.available_models()
        except (LLMError, TimeoutError) as e:
            log.warning("Model list failed, reading the first word as part of the question: %s", e)
            return None, text
        return split_model(text, [m.slug for m in models if ask.MODEL_SLUG_RE.fullmatch(m.slug)])

    def _reply_context(self, msg: GroupMessage) -> ReplyContext | None:
        """The message msg replies to, for the model: its text and what its pictures show, without its author.

        The picture description comes from the store. The bot's own messages aren't stored, so
        their text comes from the quote alone.
        """
        quote = msg.quote
        if quote is None:
            return None
        text = render_mentions(quote.text, quote.mentions, self._display_name)
        picture = self.store.picture(msg.group_id, quote.author_ids, quote.timestamp) or next(
            (p for a in quote.author_ids if (p := self._question_pictures.get((msg.group_id, a, quote.timestamp)))), None,
        )
        return reply_context(quote.text, text, picture)

    async def _answer_question(
        self, msg: GroupMessage, question: str, model: str, live: LiveReply, picture: str | None = None,
        *, is_choice: bool = False,  # picked for just this question
    ) -> None:
        assert self.agent is not None
        asked: list[str] = []

        async def on_approval(approval_id: str, action: str) -> None:
            asked.append(approval_id)
            await self._request_approval(msg, approval_id, action)

        await self.signal.set_typing(msg.group_id, True)
        try:
            answer = await self.agent.ask(
                question, model, context=self._reply_context(msg), group_id=msg.group_id, sender=public_name(msg.sender_name),
                run=str(msg.timestamp), about=self._run_replied_to(msg),
                picture=picture, on_approval=on_approval, on_status=live.show,
            )
        except AgentError as e:
            log.error("Asking %s failed: %s", model, e)
            if e.report:
                log.error("Report:\n%s", e.report)
            reply = _ask_error_reply(e, model)
            await self._finish(msg, live, f"{reply}\n\n{e.report}" if e.report else reply)
            await self._send_notices(msg, e.notices)
            return
        finally:
            # From here on, stopping would only cut the answer off halfway.
            self._cant_stop(asyncio.current_task())
            await self.signal.set_typing(msg.group_id, False)
            self._approvals = {k: v for k, v in self._approvals.items() if v not in asked}
        # The agent falls back to its default when a model is down or can't use tools.
        note = f"{model} didn't work, so I used {answer.model}" if answer.model != model else f"using {model}" if is_choice else None
        images = await asyncio.to_thread(sendable_pictures, answer.images)
        text = format_answer(answer, note)
        await self._finish(msg, live, text, images or None, await self._tags(msg.group_id, text))
        await self._send_notices(msg, answer.notices)

    async def _send_notices(self, msg: GroupMessage, notices: tuple[str, ...]) -> None:
        """Post the agent's notices in a message of their own, without Markdown, which would eat characters of a sign-in link."""
        if notices:
            await self.reply(msg, "\n\n".join(notices), conversation=True)

    async def _summarize(self, msg: GroupMessage, command: TldrCommand, model: str) -> None:
        max_count = self.cfg.max_count
        capped = False
        since_label: str | None = None
        count = self.cfg.default_count

        if command.since is not None:
            now = _now()
            cutoff = resolve_since_time(command.since, now)
            since_label = format_since(cutoff, now)
            # One extra message, so we can tell whether the window overflowed.
            messages = self.store.last_before(
                msg.group_id, msg.timestamp, max_count + 1, after_timestamp=_epoch_ms(cutoff)
            )
        elif command.afk:
            anchor = self.store.last_from(msg.group_id, msg.sender_id, msg.timestamp)
            if anchor is None:
                await self.reply(msg, "I don't have any of your messages in this group.")
                return
            messages = self.store.last_before(
                msg.group_id, msg.timestamp, max_count + 1, after_timestamp=anchor.timestamp
            )
        else:
            requested = command.count or self.cfg.default_count
            count = min(requested, max_count)
            messages = self.store.last_before(msg.group_id, msg.timestamp, count)
            capped = requested > max_count

        if len(messages) > max_count:
            messages = messages[1:]  # keep only the newest max_count
            capped = True

        if not messages:
            if since_label is not None:
                await self.reply(msg, f"I don't have any messages since {since_label}.")
            elif command.afk:
                await self.reply(msg, "Nothing new since your last message.")
            else:
                await self.reply(
                    msg,
                    "I don't have any messages from this group yet. "
                    "I can only see messages sent after I was added.",
                )
            return

        transcript, included = build_transcript(messages, self.cfg.llm_max_input_chars)

        await self.signal.set_typing(msg.group_id, True)
        try:
            summary = await self.llm.summarize(transcript, model)
        except LLMError as e:
            log.error("LLM request failed: %s", e)
            await self.reply(msg, f"Sorry, I couldn't generate a summary with {model} right now.")
            return
        finally:
            await self.signal.set_typing(msg.group_id, False)

        if since_label is not None:
            header = f"TL;DR of {included} messages since {since_label}"
        elif command.afk:
            header = f"TL;DR of {included} messages since your last message"
        else:
            header = f"TL;DR of the last {included} messages"
        notes = []
        if command.model is not None:
            notes.append(f"using {model}")
        if capped:
            notes.append(f"capped at {max_count}")
        if since_label is None and not command.afk and len(messages) < count:
            notes.append(f"only {len(messages)} stored")
        if included < len(messages):
            notes.append("older ones trimmed to fit the LLM context")
        if notes:
            header += f" ({', '.join(notes)})"
        await self.reply(msg, f"{header}:\n\n{summary}", markdown=True)
