"""Inline previews of social posts (X, Instagram, TikTok, Reddit, Bluesky), via fix-embed proxies.

The platforms themselves block bots, so each platform has an ordered list of providers: public
"fix embed" services (fxtwitter, InstaFix, fxTikTok, vxReddit, ...) and Bluesky's public API.
The first one that returns a usable post wins, so a dead service just falls through to the next.

Only known hosts are ever fetched: a link has to match a platform's URL pattern, the provider
URLs are fixed, and the media URLs they return, and every redirect on the way, have to be https
on that platform's media hosts. Media is downloaded into a temporary directory with size caps,
and the directory is removed once the caller is done with it.
"""

import asyncio
import json
import logging
import re
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Literal
from urllib.parse import urljoin, urlsplit

import httpx

log = logging.getLogger(__name__)

Platform = Literal["x", "instagram", "tiktok", "reddit", "bluesky"]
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


@dataclass(frozen=True)
class Embed:
    """A fetched post: the reply text, and its media as (content type, file) in a temporary directory."""
    text: str
    files: tuple[tuple[str, Path], ...]

    def attachments(self) -> list[tuple[str, bytes]]:
        return [(content_type, path.read_bytes()) for content_type, path in self.files]


# --- link detection ------------------------------------------------------------

_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)

# Each pattern matches host + path (without the scheme) and builds the path its providers take.
_LINK_PATTERNS: tuple[tuple[Platform, re.Pattern[str], Callable[[re.Match[str]], str]], ...] = (
    (
        "x",
        re.compile(
            r"(?:www\.|mobile\.)?(?:twitter|x|fxtwitter|vxtwitter|fixupx|fixvx)\.com"
            r"/(\w{1,15})/status(?:es)?/(\d{1,25})",
            re.IGNORECASE,
        ),
        lambda m: f"/{m[1]}/status/{m[2]}",
    ),
    (
        "instagram",
        re.compile(
            r"(?:www\.)?instagram\.com/(?:[\w.]{1,30}/)?(p|reels?|tv)/([\w-]{5,40})", re.IGNORECASE,
        ),
        lambda m: f"/{'reel' if m[1].lower().startswith('reel') else m[1].lower()}/{m[2]}/",
    ),
    (
        "tiktok",
        re.compile(r"(?:www\.|m\.)?tiktok\.com/(@[\w.-]{1,40})/(video|photo)/(\d{1,25})", re.IGNORECASE),
        lambda m: f"/{m[1]}/{m[2].lower()}/{m[3]}",
    ),
    (
        # Share links, which fxTikTok resolves itself.
        "tiktok",
        re.compile(r"(?:vm|vt)\.tiktok\.com/([\w-]{5,20})", re.IGNORECASE),
        lambda m: f"/{m[1]}/",
    ),
    (
        "tiktok",
        re.compile(r"(?:www\.)?tiktok\.com/t/([\w-]{5,20})", re.IGNORECASE),
        lambda m: f"/t/{m[1]}/",
    ),
    (
        "reddit",
        re.compile(
            r"(?:www\.|old\.|new\.|m\.)?reddit\.com/r/(\w{1,30})/(?:comments/(\w{3,12})|s/(\w{5,20}))",
            re.IGNORECASE,
        ),
        lambda m: f"/comments/{m[2]}" if m[2] else f"/r/{m[1]}/s/{m[3]}",
    ),
    (
        "reddit",
        re.compile(r"redd\.it/(\w{3,12})(?=$|[/?#])", re.IGNORECASE),
        lambda m: f"/comments/{m[1]}",
    ),
    (
        "bluesky",
        re.compile(r"bsky\.app/profile/([\w.:-]{3,253})/post/(\w{5,20})", re.IGNORECASE),
        lambda m: f"/profile/{m[1]}/post/{m[2]}",
    ),
)


def find_post_links(text: str) -> list[PostLink]:
    """The post links in a message, in order, without duplicates, at most MAX_LINKS."""
    links: list[PostLink] = []
    for url in _URL_RE.findall(text):
        rest = url.split("://", 1)[1]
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
    for key in keys:
        for value in meta.get(key, []):
            if value.strip():
                return value.strip()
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
    if title == "vxReddit":
        title = None
    text = "\n\n".join(t for t in (title, description) if t) or None
    return Post(author, text, og_media(meta, base_url))


def fxbsky_post(meta: dict[str, list[str]], base_url: str) -> Post:
    """FxBluesky shows the author's avatar as og:image when a post has no pictures."""
    post = og_post(meta, base_url)
    media = tuple(m for m in post.media if "/img/avatar" not in m.url)
    return Post(post.author, post.text, media)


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
    """A post from app.bsky.feed.getPostThread. Videos are HLS streams, so they get their thumbnail."""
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
        case "app.bsky.embed.video#view" if isinstance(embed.get("thumbnail"), str):
            media = [Media("image", embed["thumbnail"])]
    return Post(_author(author.get("displayName"), author.get("handle")), text, tuple(media))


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


Fetch = Callable[[str], Awaitable[Page]]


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
        page = await fetch(self.base + self.path(link))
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

    async def post(self, link: PostLink, fetch: Fetch) -> Post:
        page = await fetch(self.base + link.path)
        if page.content_type != "text/html":
            raise EmbedError(f"{self.name} didn't return a page")
        return self.parse(parse_meta(page.body.decode("utf-8", "replace")), page.url)


Provider = JsonProvider | OgProvider


def _bluesky_path(link: PostLink) -> str:
    _, _, handle, _, rkey = link.path.split("/")
    return f"/xrpc/app.bsky.feed.getPostThread?uri=at://{handle}/app.bsky.feed.post/{rkey}&depth=0&parentHeight=0"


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
        (OgProvider("eeinstagram", "https://eeinstagram.com"), OgProvider("toinstagram", "https://toinstagram.com")),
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
            OgProvider("FxBluesky", "https://fxbsky.app", fxbsky_post),
        ),
        frozenset({"cdn.bsky.app", "video.bsky.app", "video.cdn.bsky.app"}),
    ),
}


def format_post(post: Post) -> str:
    text = (post.text or "").strip()
    if len(text) > MAX_TEXT_CHARS:
        text = text[: MAX_TEXT_CHARS - 1].rstrip() + "…"
    return "\n".join(part for part in (post.author, text) if part)


# --- client --------------------------------------------------------------------

class EmbedClient:
    def __init__(self, platforms: dict[Platform, PlatformConfig] = PLATFORMS):
        self.platforms = platforms
        # Redirects are followed by hand, so each hop's host gets checked.
        self._http = httpx.AsyncClient(
            timeout=REQUEST_TIMEOUT, follow_redirects=False, headers={"User-Agent": USER_AGENT},
        )

    async def close(self) -> None:
        await self._http.aclose()

    @asynccontextmanager
    async def embed(self, link: PostLink) -> AsyncIterator[Embed | None]:
        """Fetch a post and its media, or None if no provider could. The files go away on exit."""
        config = self.platforms[link.platform]
        hosts = config.hosts
        with tempfile.TemporaryDirectory(prefix="embed-") as tmp:
            embed = None
            try:
                async with asyncio.timeout(EMBED_TIMEOUT):
                    embed = await self._embed(link, config, hosts, Path(tmp))
            except TimeoutError:
                log.warning("Embedding %s%s took over %ss", link.platform, link.path, EMBED_TIMEOUT)
            yield embed

    async def _embed(self, link: PostLink, config: PlatformConfig, hosts: frozenset[str], tmp: Path) -> Embed | None:
        post = await self.post(link, config, hosts)
        if post is None:
            return None
        files: list[tuple[str, Path]] = []
        budget = MAX_TOTAL_BYTES
        for i, media in enumerate(post.media[:MAX_MEDIA]):
            try:
                if (file := await self._download(media, hosts, tmp / str(i), budget)) is not None:
                    files.append(file)
                    budget -= file[1].stat().st_size
            except (httpx.HTTPError, EmbedError) as e:
                log.info("Skipping %s from %s: %s", media.kind, link.platform, e)
        text = format_post(post)
        if not files and not (post.text or "").strip():
            return None
        return Embed(text, tuple(files))

    async def post(self, link: PostLink, config: PlatformConfig, hosts: frozenset[str]) -> Post | None:
        """The post from the first provider that has it, or None when none does."""
        fetch: Fetch = lambda url: self._get(url, hosts)
        for provider in config.providers:
            try:
                post = await provider.post(link, fetch)
            except (httpx.HTTPError, EmbedError) as e:
                log.info("%s failed for %s: %s", provider.name, link.path, e)
                continue
            if post.text or post.media:
                return post
            log.info("%s had nothing for %s", provider.name, link.path)
        return None

    async def _get(self, url: str, hosts: frozenset[str]) -> Page:
        """GET a page or API response of at most MAX_PAGE_BYTES."""
        async with self._stream(url, hosts) as resp:
            body = bytearray()
            async for chunk in resp.aiter_bytes():
                body += chunk
                if len(body) > MAX_PAGE_BYTES:
                    raise EmbedError(f"{url} is too big")
            content_type = resp.headers.get("content-type", "").split(";")[0].strip().lower()
            return Page(str(resp.url), content_type, bytes(body))

    @asynccontextmanager
    async def _stream(self, url: str, hosts: frozenset[str]) -> AsyncIterator[httpx.Response]:
        """GET url, following only redirects that stay on allowed hosts."""
        for _ in range(MAX_REDIRECTS + 1):
            if not host_allowed(url, hosts):
                raise EmbedError(f"Not fetching {urlsplit(url).hostname}: not an allowed host")
            async with self._http.stream("GET", url) as resp:
                if resp.is_redirect and (location := resp.headers.get("location")):
                    url = urljoin(url, location)
                    continue
                resp.raise_for_status()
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
                async for chunk in resp.aiter_bytes():
                    size += len(chunk)
                    if size > limit:
                        log.info("Skipping a %s over %s bytes", media.kind, limit)
                        return None
                    f.write(chunk)
        return content_type, dest
