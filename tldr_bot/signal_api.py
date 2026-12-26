"""Thin client for bbernhard/signal-cli-rest-api running in MODE=json-rpc."""

import asyncio
import base64
import json
import logging
import re
import unicodedata
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from urllib.parse import parse_qs, urlsplit
from dataclasses import dataclass, field

import httpx
import websockets

from .text_styles import markdown_to_styled, parse_markdown, styled

log = logging.getLogger(__name__)

MENTION_PLACEHOLDER = "￼"
# Shown for a mentioned person whose name isn't known. Never their number.
UNKNOWN_MENTION = "someone"
# What signal-cli gives in place of a name when it has none: a phone number or a UUID.
_IDENTIFIER_RE = re.compile(r"\+?[\s().-]*\d[\d\s().-]*|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)


@dataclass(frozen=True)
class Mention:
    start: int
    length: int
    uuid: str
    fallback: str
    number: str | None = None


@dataclass(frozen=True)
class Sticker:
    pack_id: str  # hex, as signal-cli and the sticker CDN write it
    sticker_id: int


@dataclass(frozen=True)
class Attachment:
    id: str  # what signal-cli saved it as, for GET /v1/attachments/{id}
    content_type: str
    size: int | None = None  # in bytes, when signal-cli reports it


@dataclass(frozen=True)
class Quote:
    """The message a reply quotes. Authors show up by UUID, number or both."""
    timestamp: int
    author_ids: tuple[str, ...]
    # Its text as the reply carries it, with mention placeholders. Empty for a picture or sticker without text.
    text: str = ""
    mentions: list[Mention] = field(default_factory=list)


@dataclass(frozen=True)
class GroupMessage:
    group_id: str
    sender_id: str
    sender_name: str
    sender_number: str | None
    timestamp: int
    text: str
    mentions: list[Mention] = field(default_factory=list)
    # What the sender typed, without the quote and attachment markers `text` has.
    body: str | None = None
    sticker: Sticker | None = None
    attachments: tuple[Attachment, ...] = ()
    quote: Quote | None = None

    @property
    def image(self) -> Attachment | None:
        """The first picture, which /sticker turns into a sticker."""
        return next((a for a in self.attachments if a.content_type.startswith("image/")), None)


@dataclass(frozen=True)
class DirectMessage:
    sender_id: str
    sender_number: str | None
    text: str


@dataclass(frozen=True)
class GroupEdit:
    group_id: str
    sender_id: str
    target_timestamp: int
    text: str
    mentions: list[Mention] = field(default_factory=list)


@dataclass(frozen=True)
class GroupDelete:
    group_id: str
    sender_id: str
    target_timestamp: int


@dataclass(frozen=True)
class GroupReaction:
    """Someone's emoji reaction to a group message. Taking one back isn't an event."""
    group_id: str
    sender_id: str
    target_timestamp: int
    emoji: str


Event = GroupMessage | GroupEdit | GroupDelete | GroupReaction | DirectMessage


def to_rest_group_id(internal_id: str) -> str:
    return "group." + base64.b64encode(internal_id.encode()).decode()


def _describe(data: dict) -> str | None:
    """Text content of a dataMessage, with placeholders for non-text content."""
    text = data.get("message")
    if not text:
        if data.get("sticker"):
            text = "[sticker]"
        elif data.get("attachments"):
            text = "[attachment]"
        else:
            return None  # receipts, group updates, ...
    elif data.get("attachments"):
        text = f"[attachment] {text}"

    quote = data.get("quote")
    if quote and quote.get("text"):
        snippet = " ".join(quote["text"].split())
        if len(snippet) > 80:
            snippet = snippet[:77] + "..."
        text = f'(replying to "{snippet}") {text}'
    return text


def _sticker(data: dict) -> Sticker | None:
    sticker = data.get("sticker") or {}
    pack_id, sticker_id = sticker.get("packId"), sticker.get("stickerId")
    if isinstance(pack_id, str) and isinstance(sticker_id, int):
        return Sticker(pack_id.lower(), sticker_id)
    return None


def _attachments(data: dict) -> tuple[Attachment, ...]:
    return tuple(
        Attachment(a["id"], a["contentType"].lower(), a.get("size") if isinstance(a.get("size"), int) else None)
        for a in data.get("attachments") or []
        if isinstance(a.get("id"), str) and isinstance(a.get("contentType"), str)
    )


def _quote(data: dict) -> Quote | None:
    quote = data.get("quote") or {}
    authors = tuple(a for a in (quote.get("authorUuid"), quote.get("authorNumber")) if isinstance(a, str) and a)
    if isinstance(quote.get("id"), int) and authors:
        text = quote.get("text")
        return Quote(quote["id"], authors, text if isinstance(text, str) else "", _mentions(quote))
    return None


def _mentions(data: dict) -> list[Mention]:
    return [
        Mention(
            start=m.get("start", 0),
            length=m.get("length", 1),
            uuid=m.get("uuid", ""),
            # signal-cli may put the number or UUID in "name", which render_mentions leaves out.
            fallback=m.get("name") or UNKNOWN_MENTION,
            number=m.get("number"),
        )
        for m in data.get("mentions") or []
    ]


def _is_note_to_self(sent: dict, account: str | None) -> bool:
    return account is not None and account in (sent.get("destinationNumber"), sent.get("destination"))


def parse_event(payload: dict) -> Event | None:
    """Turn a raw websocket payload into an event we care about, or None."""
    env = payload.get("envelope")
    if not env:
        return None

    sender_id = env.get("sourceUuid") or env.get("sourceNumber") or env.get("source")
    if not sender_id:
        return None
    sender_name = env.get("sourceName") or env.get("sourceNumber") or "Unknown"
    sender_number = env.get("sourceNumber")

    if edit := env.get("editMessage"):
        data = edit.get("dataMessage") or {}
        group_id = (data.get("groupInfo") or {}).get("groupId")
        text = _describe(data)
        if group_id and text and edit.get("targetSentTimestamp"):
            return GroupEdit(group_id, sender_id, edit["targetSentTimestamp"], text, _mentions(data))
        return None

    data = env.get("dataMessage")
    is_sync = data is None
    if is_sync:
        # Messages sent from the account's primary device show up as sync messages
        # when the bot runs as a linked device.
        data = (env.get("syncMessage") or {}).get("sentMessage")
    if not data:
        return None

    group_id = (data.get("groupInfo") or {}).get("groupId")
    if not group_id:
        # On a linked account, synced direct messages are private chats with other
        # people. Only Note to Self is addressed to the bot.
        text = data.get("message")
        if not text or (is_sync and not _is_note_to_self(data, payload.get("account"))):
            return None
        return DirectMessage(sender_id, sender_number, text)

    if delete := data.get("remoteDelete"):
        return GroupDelete(group_id, sender_id, delete["timestamp"])

    if reaction := data.get("reaction"):
        emoji, target = reaction.get("emoji"), reaction.get("targetSentTimestamp")
        if reaction.get("isRemove") or not isinstance(emoji, str) or not isinstance(target, int):
            return None
        return GroupReaction(group_id, sender_id, target, emoji)

    text = _describe(data)
    if text is None:
        return None
    timestamp = data.get("timestamp") or env.get("timestamp")
    return GroupMessage(
        group_id, sender_id, sender_name, sender_number, timestamp, text, _mentions(data), data.get("message"),
        _sticker(data), _attachments(data), _quote(data),
    )


def public_name(name: str) -> str:
    """A sender's display name, or UNKNOWN_MENTION when signal-cli only has their number or UUID."""
    return UNKNOWN_MENTION if _IDENTIFIER_RE.fullmatch(name.strip()) else name


# What isn't part of a word at the end of a name, mostly emojis.
_NAME_END_RE = re.compile(r"[^\w.)]+$")


def mention_name(mention: Mention, name_for: Callable[[str], str | None]) -> str:
    """A mentioned person's display name, or UNKNOWN_MENTION. Never a phone number or UUID.

    A stored name can be a number too: a sender without a profile name is stored under their number.
    """
    for name in (name_for(mention.uuid), mention.fallback):
        if name and not _IDENTIFIER_RE.fullmatch(name.strip()):
            return name
    return UNKNOWN_MENTION


def render_mentions(text: str, mentions: list[Mention], name_for: Callable[[str], str | None]) -> str:
    """Replace Signal's mention placeholder characters with @Name.

    Signal counts mention offsets in UTF-16 code units, where an emoji takes two, so this works on UTF-16.
    """
    units = text.encode("utf-16-le")
    placeholder = MENTION_PLACEHOLDER.encode("utf-16-le")
    for m in sorted(mentions, key=lambda m: m.start, reverse=True):
        start, end = 2 * m.start, 2 * (m.start + m.length)
        if m.start < 0 or m.length < 1 or units[start:end] != placeholder * m.length:
            continue
        units = units[:start] + f"@{mention_name(m, name_for)}".encode("utf-16-le") + units[end:]
    return units.decode("utf-16-le")


def sent_timestamp(response: object) -> int | None:
    """The timestamp of a sent message from a /v2/send response, or None if it doesn't have one.

    Newer REST API versions answer with a list, one entry per send, and report recipients that
    didn't get it under "errors" while still returning 201. Those are logged: the group got it.
    """
    entry = response[0] if isinstance(response, list) and response else response
    if not isinstance(entry, dict):
        return None
    failed = (entry.get("errors") or {}).get("recipients") or []
    if failed:
        log.warning("%d recipients didn't get a message: %s", len(failed), {r.get("reason") for r in failed})
    try:
        # The REST API sends the timestamp as a decimal string.
        return int(entry["timestamp"])
    except (ValueError, KeyError, TypeError):
        return None


@dataclass(frozen=True)
class Tag:
    """Where a text names a group member as @Name, to send as a mention that notifies them."""
    start: int
    end: int
    member_id: str


def find_tags(text: str, members: Mapping[str, str]) -> list[Tag]:
    """Every @Name of a member in text. members maps their ids to their names.

    The case doesn't matter, nor do emojis at the end of a name. A name that several members have is left alone.
    """
    ids: dict[str, str | None] = {}  # None when it's ambiguous
    full = [(name, member_id) for member_id, name in members.items()]
    # Full names first, so that "vít" is the one called just that, and not also "vít 💅".
    for names in (full, [(_NAME_END_RE.sub("", name), member_id) for name, member_id in full]):
        found: dict[str, str | None] = {}
        for name, member_id in names:
            key = unicodedata.normalize("NFC", name).strip().lower()
            if key:
                found[key] = member_id if found.get(key, member_id) == member_id else None
        ids = found | ids
    if not ids:
        return []
    names_re = "|".join(re.escape(name) for name in sorted(ids, key=len, reverse=True))
    # Not in addresses, like bob@example.com or https://example.com/@bob.
    matches = re.finditer(rf"(?<![\w/=])@({names_re})(?!\w)", text, re.IGNORECASE)
    return [Tag(m.start(), m.end(), member_id) for m in matches if (member_id := ids.get(m[1].lower()))]


# Stand-ins for tags while Markdown is parsed: one private character each, which no text needs.
_FIRST_STAND_IN = 0xE000
_STAND_IN_RE = re.compile("[\ue000-\uf8ff]")


def _message(text: str, markdown: bool, tags: Sequence[Tag] = ()) -> dict[str, object]:
    """The /v2/send fields for text. The mode is always set, so the server's default doesn't matter."""
    if not tags:
        return {"message": markdown_to_styled(text) if markdown else text, "text_mode": "styled" if markdown else "normal"}
    parts: list[str] = []
    end = 0
    for i, tag in enumerate(tags):
        parts += [_STAND_IN_RE.sub("", text[end : tag.start]), chr(_FIRST_STAND_IN + i)]
        end = tag.end
    text = "".join(parts) + _STAND_IN_RE.sub("", text[end:])
    message, seen = styled(parse_markdown(text)) if markdown else (text, text)
    return {
        "message": _STAND_IN_RE.sub(MENTION_PLACEHOLDER, message),
        "text_mode": "styled" if markdown else "normal",
        # Signal counts in UTF-16 code units, where an emoji takes two.
        "mentions": [
            {"start": len(seen[: m.start()].encode("utf-16-le")) // 2, "length": 1, "author": tags[ord(m[0]) - _FIRST_STAND_IN].member_id}
            for m in _STAND_IN_RE.finditer(seen)
        ],
    }


class SignalClient:
    def __init__(self, base_url: str, number: str):
        self.base_url = base_url
        self.number = number
        # True while the websocket for incoming messages is open.
        self.connected = False
        self._http = httpx.AsyncClient(base_url=base_url, timeout=30)

    async def close(self) -> None:
        await self._http.aclose()

    async def events(self) -> AsyncIterator[dict]:
        """Yield incoming payloads forever, reconnecting on failure."""
        ws_url = self.base_url.replace("http://", "ws://", 1).replace("https://", "wss://", 1)
        ws_url = f"{ws_url}/v1/receive/{self.number}"
        backoff = 1
        while True:
            try:
                async with websockets.connect(ws_url, ping_interval=30, max_size=None) as ws:
                    log.info("Connected to %s", ws_url)
                    self.connected = True
                    backoff = 1
                    async for raw in ws:
                        try:
                            yield json.loads(raw)
                        except json.JSONDecodeError:
                            log.warning("Ignoring non-JSON frame: %.200s", raw)
            except (OSError, websockets.WebSocketException) as e:
                log.warning("Websocket disconnected (%s); reconnecting in %ss", e, backoff)
            finally:
                self.connected = False
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)

    async def send_group(
        self,
        group_id: str,
        text: str,
        quote_timestamp: int | None = None,
        quote_author: str | None = None,
        quote_text: str | None = None,
        attachments: list[tuple[str, bytes]] | None = None,
        sticker: Sticker | None = None,
        markdown: bool = False,
        edit_timestamp: int | None = None,
        tags: Sequence[Tag] = (),
    ) -> int | None:
        """Send a group message and return its timestamp. attachments are (content type, data) pairs.

        edit_timestamp makes it an edit of the bot's message with that timestamp. To edit it again, use
        the timestamp this returns. An edit without the quote removes it.

        A sticker has to be from a pack the account has installed. With markdown (for LLM output),
        text's Markdown is shown as Signal text styles; by default text is sent exactly as written.
        tags, from find_tags(text, ...), become mentions, which notify people.
        """
        body: dict = {
            "number": self.number,
            "recipients": [to_rest_group_id(group_id)],
            **_message(text, markdown, tags),
        }
        if sticker:
            body["sticker"] = f"{sticker.pack_id}:{sticker.sticker_id}"
        if edit_timestamp is not None:
            body["edit_timestamp"] = edit_timestamp
        if attachments:
            body["base64_attachments"] = [
                f"data:{content_type};base64,{base64.b64encode(data).decode()}"
                for content_type, data in attachments
            ]
        if quote_timestamp and quote_author:
            body |= {
                "quote_timestamp": quote_timestamp,
                "quote_author": quote_author,
                "quote_message": quote_text or "",
            }
        resp = await self._http.post("/v2/send", json=body)
        resp.raise_for_status()
        try:
            return sent_timestamp(resp.json())
        except ValueError:
            return None

    async def members(self, group_id: str) -> dict[str, str]:
        """The names of a group's other members by their UUID, without those whose name isn't known."""
        group = await self._http.get(f"/v1/groups/{self.number}/{to_rest_group_id(group_id)}")
        contacts = await self._http.get(f"/v1/contacts/{self.number}", params={"all_recipients": "true"})
        group.raise_for_status()
        contacts.raise_for_status()
        # UUIDs, or numbers of people who share theirs. A group the account isn't in comes back as null.
        in_group = set((group.json() or {}).get("members") or [])
        names: dict[str, str] = {}
        for contact in contacts.json():
            uuid, number = contact.get("uuid"), contact.get("number")
            if not uuid or number == self.number or not in_group & {uuid, number}:
                continue
            profile = contact.get("profile") or {}
            name = " ".join(part for part in (profile.get("given_name"), profile.get("lastname")) if part).strip()
            if name and public_name(name) == name:
                names[uuid] = name
        return names

    async def install_sticker_pack(self, pack_id: str, pack_key: str) -> None:
        """Install a pack, so the account can send its stickers. signal-cli downloads it first."""
        resp = await self._http.post(
            f"/v1/sticker-packs/{self.number}", json={"pack_id": pack_id, "pack_key": pack_key}, timeout=180,
        )
        resp.raise_for_status()

    async def send_direct(self, recipient: str, text: str, markdown: bool = False) -> None:
        """Send a direct message to a phone number or UUID. markdown works as in send_group."""
        resp = await self._http.post(
            "/v2/send", json={"number": self.number, "recipients": [recipient], **_message(text, markdown)},
        )
        resp.raise_for_status()

    async def send_reaction(self, group_id: str, emoji: str, target_author: str, timestamp: int) -> None:
        """React to the group message that target_author sent at timestamp."""
        resp = await self._http.post(
            f"/v1/reactions/{self.number}",
            json={
                "reaction": emoji,
                "recipient": to_rest_group_id(group_id),
                "target_author": target_author,
                "timestamp": timestamp,
            },
        )
        resp.raise_for_status()

    async def attachment(self, attachment_id: str, max_bytes: int) -> bytes | None:
        """The contents of an attachment signal-cli has downloaded, or None if it's over max_bytes.

        The download stops as soon as it passes max_bytes.
        """
        async with self._http.stream("GET", f"/v1/attachments/{attachment_id}") as resp:
            resp.raise_for_status()
            data = bytearray()
            async for chunk in resp.aiter_bytes():
                data += chunk
                if len(data) > max_bytes:
                    return None
            return bytes(data)

    async def sticker_pack_key(self, pack_id: str) -> str | None:
        """The hex key of a sticker pack the account has seen, or None if it hasn't."""
        resp = await self._http.get(f"/v1/sticker-packs/{self.number}")
        resp.raise_for_status()
        for pack in resp.json():
            if str(pack.get("pack_id", "")).lower() == pack_id:
                # The pack's share link: https://signal.art/addstickers/#pack_id=...&pack_key=...
                keys = parse_qs(urlsplit(str(pack.get("url", ""))).fragment).get("pack_key")
                return keys[0] if keys else None
        return None

    async def set_typing(self, group_id: str, typing: bool) -> None:
        """Best-effort typing indicator; failures are only logged."""
        try:
            # httpx's .delete() doesn't take a body, hence .request().
            resp = await self._http.request(
                "PUT" if typing else "DELETE",
                f"/v1/typing-indicator/{self.number}",
                json={"recipient": to_rest_group_id(group_id)},
            )
            resp.raise_for_status()
        except httpx.HTTPError as e:
            log.debug("Typing indicator failed: %s", e)
