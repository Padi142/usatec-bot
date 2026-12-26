"""Inline previews of social posts (X, Instagram, TikTok, Reddit, Bluesky), YouTube videos and Alza products.

The platforms themselves block bots, so each platform has an ordered list of providers: public
"fix embed" services (fxtwitter, InstaFix, fxTikTok, vxReddit, ...), Bluesky's public API and
YouTube's oEmbed API. The first one that returns a usable post wins, so a dead service just
falls through to the next. A YouTube video comes as its channel, title and thumbnail, never the
video itself: YouTube blocks downloads from data-center IPs, and most videos are far over the cap.

Only known hosts are ever fetched: a link has to match a platform's URL pattern, the provider
URLs are fixed, and the media URLs they return, and every redirect on the way, have to be https
on that platform's media hosts. Every connection also checks that the host resolves only to
public addresses, so an allowed name pointing at a private network gets nothing. Responses are
requested uncompressed, so the size caps apply to what's actually stored. Media is downloaded
into a temporary directory, which is removed once the caller is done with it.
"""

import asyncio
import ipaddress
import json
import logging
import re
import socket
import tempfile
from collections.abc import Iterable
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Literal
from urllib.parse import urlencode, urljoin, urlsplit

import httpcore
import httpx

log = logging.getLogger(__name__)

Platform = Literal["x", "instagram", "tiktok", "reddit", "bluesky", "youtube", "alza"]
MediaKind = Literal["image", "video"]

# Links embedded per message, so a pasted list of links can't turn into a flood.
MAX_LINKS = 3
# Attachments per post.
MAX_MEDIA = 4
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_VIDEO_BYTES = 50 * 1024 * 1024
# All of a post's media together, since Signal gets them base64-encoded in one request.
MAX_TOTAL_BYTES = 60 * 1024 * 1024
MAX_TEXT_CHARS = 2000
# Per request, and for a whole post including its media.
REQUEST_TIMEOUT = 10.0
EMBED_TIMEOUT = 60.0
MAX_REDIRECTS = 5
MAX_PAGE_BYTES = 2 * 1024 * 1024
# X videos come in several bitrates. The best one under this keeps a 1-minute clip around 20 MB.
MAX_VIDEO_BITRATE = 2_500_000

# Fix-embed services only render embeds for link-preview bots.
USER_AGENT = "Mozilla/5.0 (compatible; Discordbot/2.0; +https://discordapp.com)"
# FxBluesky only links a post's video for Telegram.
TELEGRAM_USER_AGENT = "TelegramBot (like TwitterBot)"

IMAGE_TYPES = frozenset({"image/jpeg", "image/png", "image/webp", "image/gif"})
VIDEO_TYPES = frozenset({"video/mp4"})


class EmbedError(Exception):
    pass


@dataclass(frozen=True)
class PostLink:
    """A link to a post, as the path its providers expect, like "/jack/status/20"."""
    platform: Platform
    path: str


@dataclass(frozen=True)
class Media:
    kind: MediaKind
    url: str


@dataclass(frozen=True)
class Post:
    author: str | None
    text: str | None
    media: tuple[Media, ...] = ()

    def __post_init__(self) -> None:
        # Raised inside the provider's call, so bad provider data falls through to the next one.
        for name in ("author", "text"):
            if not isinstance(getattr(self, name), str | None):
                raise TypeError(f"Post {name} isn't a string")


@dataclass(frozen=True)
class Embed:
    """A fetched post: the reply text, and its media as (content type, file) in a temporary directory."""
    text: str
    files: tuple[tuple[str, Path], ...]

    def attachments(self) -> list[tuple[str, bytes]]:
        return [(content_type, path.read_bytes()) for content_type, path in self.files]


# --- link detection ------------------------------------------------------------

_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
# What may follow a post's ID, so "/status/20abc" isn't post 20.
_END = r"(?=$|[/?#])"
# Punctuation around a link in a sentence, like "(see https://x.com/a/status/1)."
_TRAILING = ".,;:!?)]}…"
# YouTube video IDs are always 11 of these.
_YOUTUBE_ID = r"([A-Za-z0-9_-]{11})"


def _fxalza_host(country: str) -> str:
    return "fxalza.cz" if country == "cz" else f"{country}.fxalza.cz"


# Each pattern matches host + path (without the scheme) and builds the path its providers take.
_LINK_PATTERNS: tuple[tuple[Platform, re.Pattern[str], Callable[[re.Match[str]], str]], ...] = (
    (
        "x",
        re.compile(
            r"(?:www\.|mobile\.)?(?:twitter|x|fxtwitter|vxtwitter|fixupx|fixvx)\.com"
            r"/(\w{1,15})/status(?:es)?/(\d{1,25})" + _END,
            re.IGNORECASE,
        ),
        lambda m: f"/{m[1]}/status/{m[2]}",
    ),
    (
        "instagram",
        re.compile(
            r"(?:www\.)?instagram\.com/(?:[\w.]{1,30}/)?(p|reels?|tv)/([\w-]{5,40})" + _END, re.IGNORECASE,
        ),
        lambda m: f"/{'reel' if m[1].lower().startswith('reel') else m[1].lower()}/{m[2]}/",
    ),
    (
        "tiktok",
        re.compile(r"(?:www\.|m\.)?tiktok\.com/(@[\w.-]{1,40})/(video|photo)/(\d{1,25})" + _END, re.IGNORECASE),
        lambda m: f"/{m[1]}/{m[2].lower()}/{m[3]}",
    ),
    (
        # Share links, which fxTikTok resolves itself.
        "tiktok",
        re.compile(r"(?:vm|vt)\.tiktok\.com/([\w-]{5,20})" + _END, re.IGNORECASE),
        lambda m: f"/{m[1]}/",
    ),
    (
        "tiktok",
        re.compile(r"(?:www\.)?tiktok\.com/t/([\w-]{5,20})" + _END, re.IGNORECASE),
        lambda m: f"/t/{m[1]}/",
    ),
    (
        "reddit",
        re.compile(
            r"(?:www\.|old\.|new\.|m\.)?reddit\.com/r/(\w{1,30})/(?:comments/(\w{3,12})|s/(\w{5,20}))" + _END,
            re.IGNORECASE,
        ),
        lambda m: f"/comments/{m[2]}" if m[2] else f"/r/{m[1]}/s/{m[3]}",
    ),
    (
        "reddit",
        re.compile(r"redd\.it/(\w{3,12})" + _END, re.IGNORECASE),
        lambda m: f"/comments/{m[1]}",
    ),
    (
        "bluesky",
        re.compile(r"bsky\.app/profile/([\w.:-]{3,253})/post/(\w{5,20})" + _END, re.IGNORECASE),
        lambda m: f"/profile/{m[1]}/post/{m[2]}",
    ),
    (
        # Products only, whose pages end in "-d<id>.htm". fxalza.cz serves the other countries on subdomains,
        # so this path starts with the host.
        "alza",
        re.compile(
            r"(?:(?:www\.|m\.)?alza\.(?P<tld>cz|sk|hu|de|at)|(?:www\.|(?P<sub>sk|hu|de|at)\.)?fxalza\.cz)"
            r"(?P<path>/[\w%.~/-]{0,300}-d\d{1,12}\.htm)" + _END,
            re.IGNORECASE | re.ASCII,
        ),
        lambda m: _fxalza_host((m["sub"] or m["tld"] or "cz").lower()) + m["path"],
    ),
    # Every form of a YouTube link becomes its watch path, so the same video posted twice is one link.
    # Only the host and path words ignore case: IDs are case-sensitive, and a case-insensitive
    # [A-Za-z] would also match look-alikes such as the Kelvin sign.
    (
        # The ID is in the query here, as the first v parameter, anywhere among the others.
        "youtube",
        re.compile(
            r"(?i:(?:www\.|m\.|music\.)?youtube\.com/watch)\?(?:(?!v=)[^#&]*&)*v=" + _YOUTUBE_ID + r"(?=$|[&#])"
        ),
        lambda m: f"/watch?v={m[1]}",
    ),
    (
        "youtube",
        re.compile(r"(?i:(?:(?:www\.|m\.)?youtube\.com/(?:shorts|live)|youtu\.be))/" + _YOUTUBE_ID + r"(?=$|[?#])"),
        lambda m: f"/watch?v={m[1]}",
    ),
)


def find_post_links(text: str) -> list[PostLink]:
    """The post links in a message, in order, without duplicates, at most MAX_LINKS."""
    links: list[PostLink] = []
    for url in _URL_RE.findall(text):
        rest = url.split("://", 1)[1].rstrip(_TRAILING)
        for platform, pattern, to_path in _LINK_PATTERNS:
            if (m := pattern.match(rest)) is not None:
                link = PostLink(platform, to_path(m))
                if link not in links:
                    links.append(link)
                break
        if len(links) == MAX_LINKS:
            break
    return links


# --- host checks ---------------------------------------------------------------

def host_allowed(url: str, hosts: frozenset[str]) -> bool:
    """Whether url is https, on the default port, on one of hosts or a subdomain of one."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not host or port not in (None, 443):
        return False
    return any(host == h or host.endswith("." + h) for h in hosts)


def is_public_ip(ip: str) -> bool:
    """Whether an address is globally routable, so not private, loopback, link-local or reserved."""
    try:
        address = ipaddress.ip_address(ip.split("%", 1)[0])  # without an IPv6 zone
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    # is_global alone lets through some reserved and site-local IPv6 ranges, like 4000::1 and fec0::1.
    return address.is_global and not (
        address.is_multicast or address.is_reserved or address.is_private or address.is_loopback
        or address.is_link_local or address.is_unspecified
        or (isinstance(address, ipaddress.IPv6Address) and address.is_site_local)
    )


async def public_addresses(host: str, port: int) -> list[str]:
    """The addresses host resolves to, if all of them are public. Raises httpcore.ConnectError otherwise."""
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as e:
        raise httpcore.ConnectError(f"Can't resolve {host}: {e}") from e
    addresses = list(dict.fromkeys(str(info[4][0]) for info in infos))
    if not addresses or not all(is_public_ip(a) for a in addresses):
        raise httpcore.ConnectError(f"{host} resolves to a non-public address: {addresses}")
    return addresses


class PublicOnlyBackend(httpcore.AsyncNetworkBackend):
    """Connects only to public addresses, checked when each connection opens, redirects included.

    It connects to the checked address itself, so the name can't resolve differently in between.
    TLS still verifies the certificate against the hostname, which httpcore passes separately.
    """

    def __init__(self, inner: httpcore.AsyncNetworkBackend):
        self._inner = inner

    async def connect_tcp(
        self, host: str, port: int, timeout: float | None = None, local_address: str | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        error: Exception | None = None
        for address in await public_addresses(host, port):
            try:
                return await self._inner.connect_tcp(address, port, timeout, local_address, socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as e:
                error = e
        assert error is not None
        raise error

    async def connect_unix_socket(
        self, path: str, timeout: float | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise httpcore.ConnectError("Unix sockets aren't allowed")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def public_only_transport() -> httpx.AsyncHTTPTransport:
    """httpx's usual transport, with its connection pool connecting through PublicOnlyBackend.

    httpx has no public option for the network backend, so this swaps it on the pool.
    """
    transport = httpx.AsyncHTTPTransport()
    pool = transport._pool
    pool._network_backend = PublicOnlyBackend(pool._network_backend)
    return transport


# --- OpenGraph parsing ---------------------------------------------------------

class _MetaParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, list[str]] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "meta":
            return
        values = dict(attrs)
        key = values.get("property") or values.get("name")
        content = values.get("content")
        if key and content is not None:
            self.meta.setdefault(key.lower(), []).append(content)


def parse_meta(html: str) -> dict[str, list[str]]:
    """The <meta> tags of a page, as property or name -> contents in page order."""
    parser = _MetaParser()
    parser.feed(html)
    return parser.meta


def _first(meta: dict[str, list[str]], *keys: str) -> str | None:
    """The first non-blank value of keys, as it is: post text keeps its own spacing."""
    for key in keys:
        for value in meta.get(key, []):
            if value.strip():
                return value
    return None


def og_media(meta: dict[str, list[str]], base_url: str) -> tuple[Media, ...]:
    """The videos, or else the images, of a page's OpenGraph tags, with relative URLs resolved.

    Videos come first: a video post's og:image is just its thumbnail.
    """
    def urls(*keys: str) -> list[str]:
        found: list[str] = []
        for key in keys:
            for value in meta.get(key, []):
                url = urljoin(base_url, value.strip())
                if value.strip() and url not in found:
                    found.append(url)
        return found

    videos = urls("og:video:secure_url", "og:video:url", "og:video", "twitter:player:stream")
    if videos:
        return tuple(Media("video", u) for u in videos[:1])
    return tuple(Media("image", u) for u in urls("og:image", "twitter:image")[:MAX_MEDIA])


def og_post(meta: dict[str, list[str]], base_url: str) -> Post:
    """The common shape: the author in the title, the post text in the description."""
    return Post(
        author=_first(meta, "twitter:title", "og:title"),
        text=_first(meta, "og:description", "twitter:description"),
        media=og_media(meta, base_url),
    )


def instafix_post(meta: dict[str, list[str]], base_url: str) -> Post:
    """InstaFix's pages, which answer a post it can't get with a "Post not found" page."""
    post = og_post(meta, base_url)
    if not post.media and (post.text or "").strip() == "Post not found":
        raise EmbedError("InstaFix couldn't get the post")
    return post


_VXREDDIT_SITE_RE = re.compile(r"^(u/\S+ on r/\S+)")


def vxreddit_post(meta: dict[str, list[str]], base_url: str) -> Post:
    """vxReddit puts "u/name on r/sub - ⬆️ 123 | 💬 4" in og:site_name, the title in og:title
    and the body in og:description. A post without a body has its title in og:description and
    "vxReddit" as og:title, which is also all an error page has.
    """
    description = _first(meta, "og:description")
    if description is not None and description.startswith("Failed to get data"):
        raise EmbedError("vxReddit couldn't get the post")
    site = _first(meta, "og:site_name") or ""
    author = m[1] if (m := _VXREDDIT_SITE_RE.match(site)) else None
    title = _first(meta, "og:title")
    if title is not None and title.strip() == "vxReddit":
        title = None
    text = "\n\n".join(t for t in (title, description) if t) or None
    return Post(author, text, og_media(meta, base_url))


def fxbsky_post(meta: dict[str, list[str]], base_url: str) -> Post:
    """FxBluesky shows the author's avatar as og:image when a post has no pictures."""
    post = og_post(meta, base_url)
    media = tuple(m for m in post.media if "/img/avatar" not in m.url)
    return Post(post.author, post.text, media)


def fxalza_post(meta: dict[str, list[str]], base_url: str) -> Post:
    """fxalza's product pages: name and price in the title, price history and details in the description.

    A product it doesn't know, or a link that isn't one, gets a page without a picture.
    """
    post = og_post(meta, base_url)
    if not post.media:
        raise EmbedError("fxalza doesn't know the product")
    return Post(post.author, "\n\n".join(t for t in (post.text, base_url) if t), post.media)


# --- JSON parsing --------------------------------------------------------------

def _best_mp4(formats: object) -> str | None:
    """The highest-bitrate mp4 at most MAX_VIDEO_BITRATE, or the smallest one if all are bigger."""
    if not isinstance(formats, list):
        return None
    mp4s = [
        (f["bitrate"], f["url"]) for f in formats
        if isinstance(f, dict) and isinstance(f.get("url"), str) and isinstance(f.get("bitrate"), int)
        and (f.get("container") == "mp4" or f.get("content_type") == "video/mp4")
    ]
    if not mp4s:
        return None
    fitting = [m for m in mp4s if m[0] <= MAX_VIDEO_BITRATE]
    return max(fitting)[1] if fitting else min(mp4s)[1]


def fxtwitter_post(data: object) -> Post:
    """A post from api.fxtwitter.com: {"tweet": {"text", "author": {...}, "media": {"all": [...]}}}."""
    tweet = data.get("tweet") if isinstance(data, dict) else None
    if not isinstance(tweet, dict):
        raise EmbedError("fxtwitter returned no tweet")
    author = tweet.get("author") or {}
    name, handle = author.get("name"), author.get("screen_name")
    media: list[Media] = []
    for item in (tweet.get("media") or {}).get("all") or []:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "photo" and isinstance(item.get("url"), str):
            media.append(Media("image", item["url"]))
        elif item.get("type") in ("video", "gif"):
            url = _best_mp4(item.get("variants")) or item.get("url")
            if isinstance(url, str):
                media.append(Media("video", url))
    return Post(_author(name, handle), tweet.get("text") or None, tuple(media))


def vxtwitter_post(data: object) -> Post:
    """A post from api.vxtwitter.com: flat, with "media_extended": [{"type", "url"}]."""
    if not isinstance(data, dict) or "tweetID" not in data:
        raise EmbedError("vxtwitter returned no tweet")
    media = tuple(
        Media("image" if m.get("type") == "image" else "video", m["url"])
        for m in data.get("media_extended") or []
        if isinstance(m, dict) and isinstance(m.get("url"), str) and m.get("type") in ("image", "video", "gif")
    )
    return Post(_author(data.get("user_name"), data.get("user_screen_name")), data.get("text") or None, media)


def bluesky_post(data: object) -> Post:
    """A post from app.bsky.feed.getPostThread.

    Videos are HLS playlists, which can't be attached, so their download fails and the next
    provider gets a go at the video. The thumbnail is there for when none can.
    """
    post = ((data.get("thread") if isinstance(data, dict) else None) or {}).get("post")
    if not isinstance(post, dict):
        raise EmbedError("Bluesky returned no post")
    author = post.get("author") or {}
    text = (post.get("record") or {}).get("text") or None
    embed = post.get("embed") or {}
    if embed.get("$type") == "app.bsky.embed.recordWithMedia#view":
        embed = embed.get("media") or {}
    media: list[Media] = []
    match embed.get("$type"):
        case "app.bsky.embed.images#view":
            media = [Media("image", i["fullsize"]) for i in embed.get("images") or []
                     if isinstance(i, dict) and isinstance(i.get("fullsize"), str)]
        case "app.bsky.embed.video#view":
            media = [Media(kind, embed[key]) for kind, key in (("video", "playlist"), ("image", "thumbnail"))
                     if isinstance(embed.get(key), str)]
    return Post(_author(author.get("displayName"), author.get("handle")), text, tuple(media))


def youtube_post(data: object) -> Post:
    """A video from YouTube's oEmbed API: the channel as the author, the title as the text, and
    the thumbnail as its only picture. oEmbed never links the video itself.
    """
    if not isinstance(data, dict) or not isinstance(data.get("title"), str):
        raise EmbedError("YouTube returned no video")
    thumbnail = data.get("thumbnail_url")
    media = (Media("image", thumbnail),) if isinstance(thumbnail, str) else ()
    return Post(data.get("author_name") or None, data["title"] or None, media)


def _author(name: object, handle: object) -> str | None:
    name = name if isinstance(name, str) and name.strip() else None
    handle = handle if isinstance(handle, str) and handle.strip() else None
    if name and handle and name != handle:
        return f"{name} (@{handle})"
    return f"@{handle}" if handle else name


# --- providers -----------------------------------------------------------------

@dataclass(frozen=True)
class Page:
    """A fetched provider response. url is where it ended up after redirects."""
    url: str
    content_type: str
    body: bytes


Fetch = Callable[[str, str], Awaitable[Page]]  # (url, user agent)


def _same_path(link: PostLink) -> str:
    return link.path


@dataclass(frozen=True)
class JsonProvider:
    """A JSON API at base + path(link)."""
    name: str
    base: str
    parse: Callable[[object], Post]
    path: Callable[[PostLink], str] = _same_path

    async def post(self, link: PostLink, fetch: Fetch) -> Post:
        page = await fetch(self.base + self.path(link), USER_AGENT)
        try:
            data = json.loads(page.body)
        except ValueError as e:
            raise EmbedError(f"{self.name} returned invalid JSON") from e
        return self.parse(data)


@dataclass(frozen=True)
class OgProvider:
    """A fix-embed page at base + the link's path, read through its OpenGraph tags."""
    name: str
    base: str
    parse: Callable[[dict[str, list[str]], str], Post] = og_post
    user_agent: str = USER_AGENT

    async def post(self, link: PostLink, fetch: Fetch) -> Post:
        page = await fetch(self.base + link.path, self.user_agent)
        if page.content_type != "text/html":
            raise EmbedError(f"{self.name} didn't return a page")
        return self.parse(parse_meta(page.body.decode("utf-8", "replace")), page.url)


Provider = JsonProvider | OgProvider


def _bluesky_path(link: PostLink) -> str:
    _, _, handle, _, rkey = link.path.split("/")
    return f"/xrpc/app.bsky.feed.getPostThread?uri=at://{handle}/app.bsky.feed.post/{rkey}&depth=0&parentHeight=0"


def _youtube_path(link: PostLink) -> str:
    return "/oembed?" + urlencode({"url": f"https://www.youtube.com{link.path}", "format": "json"})


@dataclass(frozen=True)
class PlatformConfig:
    providers: tuple[Provider, ...]
    # Hosts media and redirects may come from, besides the providers' own.
    media_hosts: frozenset[str]

    @property
    def hosts(self) -> frozenset[str]:
        """Every host this platform's requests may go to."""
        return self.media_hosts | {urlsplit(p.base).hostname or "" for p in self.providers} - {""}


PLATFORMS: dict[Platform, PlatformConfig] = {
    "x": PlatformConfig(
        (
            JsonProvider("fxtwitter", "https://api.fxtwitter.com", fxtwitter_post),
            JsonProvider("vxtwitter", "https://api.vxtwitter.com", vxtwitter_post),
        ),
        frozenset({"pbs.twimg.com", "video.twimg.com"}),
    ),
    "instagram": PlatformConfig(
        # Both run InstaFix. Media URLs point back at them and redirect to Instagram's CDN.
        (
            OgProvider("eeinstagram", "https://eeinstagram.com", instafix_post),
            OgProvider("toinstagram", "https://toinstagram.com", instafix_post),
        ),
        frozenset({"cdninstagram.com", "fbcdn.net"}),
    ),
    "tiktok": PlatformConfig(
        (OgProvider("fxTikTok", "https://tnktok.com"),),
        frozenset({"tiktokcdn.com", "tiktokcdn-us.com", "tiktokcdn-eu.com", "tiktokv.com", "tiktokv.us"}),
    ),
    "reddit": PlatformConfig(
        (OgProvider("vxReddit", "https://vxreddit.com", vxreddit_post),
         OgProvider("rxddit", "https://rxddit.com", vxreddit_post)),
        frozenset({"i.redd.it", "preview.redd.it", "external-preview.redd.it", "v.redd.it", "i.imgur.com"}),
    ),
    "bluesky": PlatformConfig(
        (
            JsonProvider("Bluesky", "https://public.api.bsky.app", bluesky_post, _bluesky_path),
            OgProvider("FxBluesky", "https://fxbsky.app", fxbsky_post, TELEGRAM_USER_AGENT),
        ),
        # FxBluesky's videos go through fxtwitter's redirector to its own cache.
        frozenset({"cdn.bsky.app", "video.bsky.app", "video.cdn.bsky.app", "api.fxtwitter.com", "pds-cache.fxbsky.app"}),
    ),
    "youtube": PlatformConfig(
        # Unknown and private videos are an HTTP error, so they get no embed.
        (JsonProvider("YouTube", "https://www.youtube.com", youtube_post, _youtube_path),),
        frozenset({"i.ytimg.com"}),
    ),
    "alza": PlatformConfig(
        # Alza itself blocks data centers. The host is part of the link's path.
        (OgProvider("fxalza", "https://", fxalza_post),),
        frozenset({"fxalza.cz", "image.alza.cz", "cdn.alza.cz"}),
    ),
}


def _trim_blank_lines(text: str) -> str:
    lines = text.split("\n")
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines)


def has_text(post: Post) -> bool:
    return bool(post.text and post.text.strip())


def format_post(post: Post) -> str:
    """The author's line, then the text as posted, cut at MAX_TEXT_CHARS with an ellipsis."""
    text = _trim_blank_lines(post.text or "")
    if len(text) > MAX_TEXT_CHARS:
        text = text[: MAX_TEXT_CHARS - 1] + "…"
    author = _trim_blank_lines(post.author or "")
    return "\n".join(part for part in (author, text) if part)


# Anything a provider's odd response can make a parser raise, besides our own errors.
INSTAGRAM_OEMBED_URL = "https://www.instagram.com/api/v1/oembed/"
_PROVIDER_ERRORS = (httpx.HTTPError, EmbedError, ValueError, TypeError, KeyError, IndexError, AttributeError)


# --- client --------------------------------------------------------------------

class EmbedClient:
    def __init__(self, platforms: dict[Platform, PlatformConfig] = PLATFORMS):
        self.platforms = platforms
        # Redirects are followed by hand, so each hop's host gets checked. Uncompressed, so a
        # small compressed response can't expand past the size caps. No proxies from the
        # environment, so DNS stays on this machine where the address check runs.
        self._http = httpx.AsyncClient(
            transport=public_only_transport(), timeout=REQUEST_TIMEOUT, follow_redirects=False,
            trust_env=False, headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity"},
        )

    async def close(self) -> None:
        await self._http.aclose()

    @asynccontextmanager
    async def embed(self, link: PostLink) -> AsyncIterator[Embed | None]:
        """Fetch a post and its media, or None if no provider could. The files go away on exit."""
        with tempfile.TemporaryDirectory(prefix="embed-") as tmp:
            embed = None
            try:
                async with asyncio.timeout(EMBED_TIMEOUT):
                    embed = await self._embed(link, self.platforms[link.platform], Path(tmp))
            except TimeoutError:
                log.warning("Embedding %s%s took over %ss", link.platform, link.path, EMBED_TIMEOUT)
            yield embed

    async def unavailable_reason(self, link: PostLink) -> str | None:
        """Why a post that couldn't be embedded can't be, when the platform says: a reply, or None.

        Only Instagram says, through its oEmbed API: age-restricted posts and limited accounts
        come back as a 400 with a "gating" notice, deleted or private posts as a 404.
        """
        if link.platform != "instagram":
            return None
        url = f"{INSTAGRAM_OEMBED_URL}?url=https://www.instagram.com{link.path}"
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT), self._http.stream("GET", url) as resp:
                if resp.status_code == 404:
                    return "I can't show this Instagram post: it was deleted, or the account is private."
                if resp.status_code != 400 or resp.headers.get("content-encoding", "identity") not in ("", "identity"):
                    return None
                body = await _read_capped(resp, MAX_PAGE_BYTES)
        except (httpx.HTTPError, TimeoutError) as e:
            log.info("Instagram oEmbed failed for %s: %s", link.path, e)
            return None
        try:
            notice = json.loads(body or b"")
        except ValueError:
            return None
        title = notice.get("title") if isinstance(notice, dict) and notice.get("gating_type") else None
        if not isinstance(title, str) or not title.strip():
            return None
        # Instagram's own words, like "People under 18 can't see this content".
        return f"I can't show this Instagram post without logging in. Instagram says: {title.strip()[:200]}"

    async def _embed(self, link: PostLink, config: PlatformConfig, tmp: Path) -> Embed | None:
        """The text of the first provider that has it, with the media of the first whose media all downloaded.

        When no provider's media all downloaded, the most media any of them got. Later providers
        are only asked when an earlier one fell short, and their text is often rougher.
        """
        hosts = config.hosts
        text: str | None = None
        best: tuple[tuple[str, Path], ...] = ()
        for i, provider in enumerate(config.providers):
            try:
                post = await provider.post(link, lambda url, user_agent: self._get(url, hosts, user_agent))
            except _PROVIDER_ERRORS as e:
                log.info("%s failed for %s: %s", provider.name, link.path, e)
                continue
            media = post.media[:MAX_MEDIA]
            files = tuple(await self._download_all(media, hosts, tmp / str(i)))
            if text is None and has_text(post):
                text = format_post(post)
            if len(files) > len(best):
                best = files
            if (files or has_text(post)) and len(files) == len(media):
                # A text-only answer doesn't throw away media an earlier provider got.
                return Embed(text or format_post(post), files if len(files) >= len(best) else best)
            log.info("%s got %d of %d media for %s", provider.name, len(files), len(media), link.path)
        if text is None and not best:
            return None
        return Embed(text or "", best)

    async def _download_all(self, media: tuple[Media, ...], hosts: frozenset[str], tmp: Path) -> list[tuple[str, Path]]:
        """The media that downloaded, within MAX_TOTAL_BYTES together."""
        tmp.mkdir()
        files: list[tuple[str, Path]] = []
        budget = MAX_TOTAL_BYTES
        for i, item in enumerate(media):
            try:
                if (file := await self._download(item, hosts, tmp / str(i), budget)) is not None:
                    files.append(file)
                    budget -= file[1].stat().st_size
            except (httpx.HTTPError, EmbedError) as e:
                log.info("Skipping a %s: %s", item.kind, e)
        return files

    async def _get(self, url: str, hosts: frozenset[str], user_agent: str = USER_AGENT) -> Page:
        """GET a page or API response of at most MAX_PAGE_BYTES."""
        async with self._stream(url, hosts, user_agent) as resp:
            body = await _read_capped(resp, MAX_PAGE_BYTES)
            if body is None:
                raise EmbedError(f"{url} is too big")
            content_type = resp.headers.get("content-type", "").split(";")[0].strip().lower()
            return Page(str(resp.url), content_type, body)

    @asynccontextmanager
    async def _stream(self, url: str, hosts: frozenset[str], user_agent: str = USER_AGENT) -> AsyncIterator[httpx.Response]:
        """GET url, following only redirects that stay on allowed hosts. The body is left unread."""
        for _ in range(MAX_REDIRECTS + 1):
            if not host_allowed(url, hosts):
                raise EmbedError(f"Not fetching {urlsplit(url).hostname}: not an allowed host")
            async with self._http.stream("GET", url, headers={"User-Agent": user_agent}) as resp:
                if resp.is_redirect and (location := resp.headers.get("location")):
                    url = urljoin(url, location)
                    continue
                resp.raise_for_status()
                encoding = resp.headers.get("content-encoding", "identity").strip().lower()
                if encoding not in ("", "identity"):
                    raise EmbedError(f"{url} came {encoding}-compressed, though it was asked not to be")
                yield resp
                return
        raise EmbedError("Too many redirects")

    async def _download(
        self, media: Media, hosts: frozenset[str], dest: Path, budget: int,
    ) -> tuple[str, Path] | None:
        """Save one image or video to dest, or None when it's over its cap or the budget left."""
        allowed, limit = (IMAGE_TYPES, MAX_IMAGE_BYTES) if media.kind == "image" else (VIDEO_TYPES, MAX_VIDEO_BYTES)
        limit = min(limit, budget)
        async with self._stream(media.url, hosts) as resp:
            content_type = resp.headers.get("content-type", "").split(";")[0].strip().lower()
            if content_type not in allowed:
                raise EmbedError(f"Unexpected content type {content_type or 'none'}")
            length = resp.headers.get("content-length")
            if length is not None and length.isdigit() and int(length) > limit:
                log.info("Skipping a %s of %s bytes", media.kind, length)
                return None
            size = 0
            with dest.open("wb") as f:
                # _stream turned away compressed responses, so these are as big as they look.
                async for chunk in resp.aiter_bytes():
                    size += len(chunk)
                    if size > limit:
                        log.info("Skipping a %s over %s bytes", media.kind, limit)
                        return None
                    f.write(chunk)
        return content_type, dest


async def _read_capped(resp: httpx.Response, limit: int) -> bytes | None:
    """A response's body, or None once it passes limit. _stream turned away compressed ones."""
    body = bytearray()
    async for chunk in resp.aiter_bytes():
        body += chunk
        if len(body) > limit:
            return None
    return bytes(body)
