import asyncio
import gzip
import socket

import httpcore
import httpx
import pytest

from tldr_bot.signal_api import parse_event

from tests.test_bot import GROUP, envelope, finish_tasks, group_data, make_bot
from tldr_bot import bot as bot_module
from tldr_bot import embeds
from tldr_bot.embeds import (
    MAX_LINKS,
    EmbedClient,
    EmbedError,
    Media,
    Post,
    PostLink,
    bluesky_post,
    find_post_links,
    format_post,
    fxalza_post,
    fxtwitter_post,
    host_allowed,
    is_public_ip,
    public_addresses,
    PublicOnlyBackend,
    og_post,
    parse_meta,
    vxreddit_post,
    vxtwitter_post,
    youtube_post,
)

JPEG = b"\xff\xd8\xff" + b"0" * 100
MP4 = b"\x00\x00\x00\x18ftypmp42" + b"0" * 100


def client(handler) -> EmbedClient:
    c = EmbedClient()
    # The real client's headers, with a mock transport instead of the network.
    c._http = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=False, headers=c._http.headers,
    )
    return c


def page(meta: dict[str, str]) -> httpx.Response:
    tags = "".join(f'<meta property="{k}" content="{v}"/>' for k, v in meta.items())
    return httpx.Response(200, html=f"<html><head>{tags}</head><body>hi</body></html>")


FXTWITTER = {"tweet": {
    "text": "just setting up my twttr",
    "author": {"name": "jack", "screen_name": "jack"},
    "media": {"all": [
        {"type": "photo", "url": "https://pbs.twimg.com/media/a.jpg?name=orig"},
        {"type": "video", "url": "https://video.twimg.com/1080.mp4", "variants": [
            {"url": "https://video.twimg.com/pl.m3u8", "bitrate": 0, "content_type": "application/x-mpegURL"},
            {"url": "https://video.twimg.com/360.mp4", "bitrate": 832000, "content_type": "video/mp4"},
            {"url": "https://video.twimg.com/720.mp4", "bitrate": 2176000, "content_type": "video/mp4"},
            {"url": "https://video.twimg.com/1080.mp4", "bitrate": 10368000, "content_type": "video/mp4"},
        ]},
    ]},
}}

# What YouTube's oEmbed API returns, trimmed of the iframe HTML.
YOUTUBE_OEMBED = {
    "title": "Rick Astley - Never Gonna Give You Up (Official Video) (4K Remaster)",
    "author_name": "Rick Astley", "author_url": "https://www.youtube.com/@RickAstleyYT",
    "type": "video", "height": 113, "width": 200, "version": "1.0",
    "provider_name": "YouTube", "provider_url": "https://www.youtube.com/",
    "thumbnail_height": 360, "thumbnail_width": 480,
    "thumbnail_url": "https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg",
    "html": "<iframe></iframe>",
}
RICKROLL = PostLink("youtube", "/watch?v=dQw4w9WgXcQ")


# --- links ---------------------------------------------------------------------

@pytest.mark.parametrize("text, expected", [
    ("look https://x.com/jack/status/20?s=46 lol", PostLink("x", "/jack/status/20")),
    ("https://mobile.twitter.com/jack/status/20", PostLink("x", "/jack/status/20")),
    ("https://fixupx.com/jack/status/20/photo/1", PostLink("x", "/jack/status/20")),
    ("https://www.instagram.com/p/BsOGulcndj-/?igsh=abc", PostLink("instagram", "/p/BsOGulcndj-/")),
    ("https://instagram.com/reels/C3vSJ5bLz6J", PostLink("instagram", "/reel/C3vSJ5bLz6J/")),
    ("https://www.instagram.com/someone/p/BsOGulcndj-/", PostLink("instagram", "/p/BsOGulcndj-/")),
    ("https://www.tiktok.com/@scout2015/video/6718335390845095173?lang=en",
     PostLink("tiktok", "/@scout2015/video/6718335390845095173")),
    ("https://vm.tiktok.com/ZMabc123/", PostLink("tiktok", "/ZMabc123/")),
    ("https://www.tiktok.com/t/ZTabc123/", PostLink("tiktok", "/t/ZTabc123/")),
    ("https://old.reddit.com/r/pics/comments/haucpf/some_title/", PostLink("reddit", "/comments/haucpf")),
    ("https://www.reddit.com/r/pics/s/AbCdE12345", PostLink("reddit", "/r/pics/s/AbCdE12345")),
    ("https://redd.it/haucpf", PostLink("reddit", "/comments/haucpf")),
    ("https://bsky.app/profile/bsky.app/post/3l6oveex3ii2l", PostLink("bluesky", "/profile/bsky.app/post/3l6oveex3ii2l")),
    ("(see https://x.com/jack/status/20).", PostLink("x", "/jack/status/20")),
    ("https://x.com/jack/status/20, and", PostLink("x", "/jack/status/20")),
    ("https://redd.it/haucpf!", PostLink("reddit", "/comments/haucpf")),
    ("https://x.com/jack/status/20#m", PostLink("x", "/jack/status/20")),
    ("https://www.alza.cz/pet/animalin-90-g-d12549313.htm?evt=ac&o=1", PostLink("alza", "fxalza.cz/pet/animalin-90-g-d12549313.htm")),
    ("https://m.alza.sk/x-d1.htm", PostLink("alza", "sk.fxalza.cz/x-d1.htm")),
    ("https://hu.fxalza.cz/x-d1.htm", PostLink("alza", "hu.fxalza.cz/x-d1.htm")),
    ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", RICKROLL),
    ("https://youtube.com/watch?v=dQw4w9WgXcQ&t=42s", RICKROLL),
    ("https://m.youtube.com/watch?t=42s&list=PLx_1&v=dQw4w9WgXcQ&index=2", RICKROLL),
    ("https://music.youtube.com/watch?v=dQw4w9WgXcQ&si=abc", RICKROLL),
    ("https://youtu.be/dQw4w9WgXcQ?si=abc&t=42", RICKROLL),
    ("https://www.youtube.com/shorts/aqz-KE_bpKQ", PostLink("youtube", "/watch?v=aqz-KE_bpKQ")),
    ("https://www.youtube.com/live/jfKfPfyJRdk?si=x", PostLink("youtube", "/watch?v=jfKfPfyJRdk")),
    ("(watch https://youtu.be/dQw4w9WgXcQ).", RICKROLL),
    ("https://www.youtube.com/watch?v=dQw4w9WgXcQ!", RICKROLL),
    ("https://www.youtube.com/watch?v=dQw4w9WgXcQ#t=1", RICKROLL),
    ("https://WWW.YouTube.com/watch?v=dQw4w9WgXcQ", RICKROLL),
    # YouTube plays the first v, and parameter names are case-sensitive.
    ("https://www.youtube.com/watch?v=dQw4w9WgXcQ&v=aqz-KE_bpKQ", RICKROLL),
    ("https://www.youtube.com/watch?V=aqz-KE_bpKQ&v=dQw4w9WgXcQ", RICKROLL),
    ("https://www.youtube.com/watch?v=dQw4w9WgXcQ&V=aqz-KE_bpKQ", RICKROLL),
])
def test_finds_post_links(text, expected):
    assert find_post_links(text) == [expected]


@pytest.mark.parametrize("text", [
    "x.com/jack/status/20",  # no scheme
    "ftp://x.com/jack/status/20",
    "https://x.com/jack",
    "https://evil.com/x.com/jack/status/20",
    "https://x.com.evil.com/jack/status/20",
    "https://www.instagram.com/someone/",
    "https://www.reddit.com/r/pics/",
    "https://redd.it.evil.com/haucpf",
    # An ID has to end where the ID ends.
    "https://x.com/jack/status/20abc",
    "https://www.instagram.com/p/BsOGulcndj-.evil",
    "https://www.tiktok.com/@a/video/123abc",
    "https://www.reddit.com/r/pics/comments/haucpf.x",
    "https://redd.it/haucpf.evil.com",
    "https://bsky.app/profile/a.b/post/3l6oveex3ii2l.x",
    # YouTube pages that aren't one video, and IDs of the wrong length.
    "https://www.alza.cz/mobily/18843445.htm",
    "https://www.alza.cz.evil.com/x-d1.htm",
    "https://notalza.cz/x-d1.htm",
    "https://www.youtube.com/@RickAstleyYT",
    "https://www.youtube.com/playlist?list=PLFgquLnL59alCl_2TQvOiD5Vgm1hCaGSI",
    "https://www.youtube.com/watch?list=PLFgquLnL59alCl_2TQvOiD5Vgm1hCaGSI",
    "https://www.youtube.com/watch?tv=dQw4w9WgXcQ",
    "https://www.youtube.com/watch?v=dQw4w9WgXc",
    "https://youtu.be/dQw4w9WgXcQx",
    "https://www.youtube.com/shorts/dQw4w9WgXcQ.evil",
    "https://youtube.com.evil.com/watch?v=dQw4w9WgXcQ",
    "https://youtu.be/dQw4w9WgXc\u212a",  # a Kelvin sign, which case-insensitive [A-Za-z] matches
    "https://www.youtube.com/watch?V=dQw4w9WgXcQ",
    "https://www.youtube.com/shorts/dQw4w9WgXcQ/extra",
    "https://youtu.be/dQw4w9WgXcQ/extra",
])
def test_ignores_other_links(text):
    assert find_post_links(text) == []


def test_links_are_deduplicated_and_capped():
    text = " ".join(f"https://x.com/a/status/{i} https://twitter.com/a/status/{i}" for i in range(MAX_LINKS + 2))
    assert find_post_links(text) == [PostLink("x", f"/a/status/{i}") for i in range(MAX_LINKS)]


def test_youtube_link_forms_of_one_video_are_one_link():
    text = "https://youtu.be/dQw4w9WgXcQ https://www.youtube.com/watch?v=dQw4w9WgXcQ https://youtube.com/shorts/dQw4w9WgXcQ"
    assert find_post_links(text) == [RICKROLL]


@pytest.mark.parametrize("url, allowed", [
    ("https://video.twimg.com/a.mp4", True),
    ("https://scontent-fra3-2.cdninstagram.com/a.jpg", True),
    ("http://video.twimg.com/a.mp4", False),
    ("https://video.twimg.com:8443/a.mp4", False),
    ("https://evilcdninstagram.com/a.jpg", False),
    ("https://cdninstagram.com.evil.com/a.jpg", False),
    ("https://127.0.0.1/a.jpg", False),
    ("file:///etc/passwd", False),
])
def test_host_allowed(url, allowed):
    assert host_allowed(url, frozenset({"video.twimg.com", "cdninstagram.com"})) is allowed


# --- parsing -------------------------------------------------------------------

def test_fxtwitter_picks_a_moderate_mp4():
    post = fxtwitter_post(FXTWITTER)
    assert post == Post("@jack", "just setting up my twttr", (
        Media("image", "https://pbs.twimg.com/media/a.jpg?name=orig"),
        Media("video", "https://video.twimg.com/720.mp4"),
    ))


def test_vxtwitter():
    post = vxtwitter_post({
        "tweetID": "1", "text": "hi", "user_name": "Ellen", "user_screen_name": "TheEllenShow",
        "media_extended": [{"type": "image", "url": "https://pbs.twimg.com/a.jpg"},
                           {"type": "video", "url": "https://video.twimg.com/a.mp4"}],
    })
    assert post == Post("Ellen (@TheEllenShow)", "hi", (
        Media("image", "https://pbs.twimg.com/a.jpg"), Media("video", "https://video.twimg.com/a.mp4"),
    ))


def test_bluesky_images_and_video_thumbnail():
    def thread(embed):
        return {"thread": {"post": {
            "author": {"handle": "bsky.app", "displayName": "Bluesky"}, "record": {"text": "hello"}, "embed": embed,
        }}}
    images = thread({"$type": "app.bsky.embed.images#view", "images": [{"fullsize": "https://cdn.bsky.app/a"}]})
    assert bluesky_post(images) == Post("Bluesky (@bsky.app)", "hello", (Media("image", "https://cdn.bsky.app/a"),))
    video = thread({"$type": "app.bsky.embed.recordWithMedia#view", "media": {
        "$type": "app.bsky.embed.video#view", "playlist": "https://video.bsky.app/x.m3u8",
        "thumbnail": "https://video.bsky.app/thumb.jpg",
    }})
    # The playlist can't be attached, so its download fails and the next provider is asked for the video.
    assert bluesky_post(video).media == (
        Media("video", "https://video.bsky.app/x.m3u8"), Media("image", "https://video.bsky.app/thumb.jpg"),
    )


def test_og_post_resolves_relative_media_and_prefers_video():
    html = (
        '<meta name="twitter:title" content="@world_record_egg"/>'
        '<meta property="og:description" content="Let&#39;s set a record &amp; more"/>'
        '<meta property="og:image" content="/images/abc/1"/>'
    )
    post = og_post(parse_meta(html), "https://eeinstagram.com/p/abc/")
    assert post == Post("@world_record_egg", "Let's set a record & more", (Media("image", "https://eeinstagram.com/images/abc/1"),))
    meta = parse_meta('<meta property="og:image" content="https://a/t.jpg"><meta property="og:video" content="/v.mp4">')
    assert og_post(meta, "https://tnktok.com/x").media == (Media("video", "https://tnktok.com/v.mp4"),)


def test_vxreddit_shapes():
    link_post = parse_meta(
        '<meta property="og:site_name" content="u/rick on r/pics - ⬆️ 438838 | 💬 18794" />'
        '<meta property="og:title" content="Backstage in Vegas" />'
        '<meta property="og:image" content="https://i.redd.it/a.jpg" />'
    )
    assert vxreddit_post(link_post, "https://vxreddit.com/x") == Post(
        "u/rick on r/pics", "Backstage in Vegas", (Media("image", "https://i.redd.it/a.jpg"),),
    )
    text_post = parse_meta(
        '<meta property="og:title" content="vxReddit" /><meta property="og:description" content="test post" />'
    )
    assert vxreddit_post(text_post, "https://vxreddit.com/x").text == "test post"
    error = parse_meta('<meta property="og:title" content="vxReddit" />'
                       '<meta property="og:description" content="Failed to get data from Reddit" />')
    with pytest.raises(embeds.EmbedError):
        vxreddit_post(error, "https://vxreddit.com/x")


def test_youtube_oembed_is_the_channel_title_and_thumbnail():
    assert youtube_post(YOUTUBE_OEMBED) == Post(
        "Rick Astley", "Rick Astley - Never Gonna Give You Up (Official Video) (4K Remaster)",
        (Media("image", "https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg"),),
    )
    with pytest.raises(embeds.EmbedError):
        youtube_post({"error": "Not Found"})


def test_format_post_keeps_the_text_as_posted():
    text = "\n \n  indented line\n\n\nlast line with spaces   \n\n"
    assert format_post(Post("a", text)) == "a\n  indented line\n\n\nlast line with spaces   "
    long = format_post(Post(None, "x" * 5000))
    assert long == "x" * (embeds.MAX_TEXT_CHARS - 1) + "…"


def test_og_text_keeps_its_spacing():
    meta = parse_meta('<meta property="og:description" content="  two  spaces\n\nand a gap"/>')
    assert og_post(meta, "https://a").text == "  two  spaces\n\nand a gap"


# --- client --------------------------------------------------------------------

async def test_embed_downloads_media_and_cleans_up():
    def handler(request: httpx.Request):
        match request.url.host:
            case "api.fxtwitter.com":
                return httpx.Response(200, json=FXTWITTER)
            case "pbs.twimg.com":
                return httpx.Response(200, content=JPEG, headers={"content-type": "image/jpeg"})
            case "video.twimg.com":
                return httpx.Response(200, content=MP4, headers={"content-type": "video/mp4"})
        return httpx.Response(404)

    async with client(handler).embed(PostLink("x", "/jack/status/20")) as embed:
        assert embed is not None
        assert embed.text == "@jack\njust setting up my twttr"
        assert embed.attachments() == [("image/jpeg", JPEG), ("video/mp4", MP4)]
        tmp = embed.files[0][1].parent
        assert tmp.exists()
    assert not tmp.exists()


async def test_falls_back_to_the_next_provider():
    requested = []

    def handler(request: httpx.Request):
        requested.append(request.url.host)
        if request.url.host == "eeinstagram.com":
            return httpx.Response(502)
        if request.url.host == "toinstagram.com" and request.url.path.startswith("/images/"):
            # InstaFix redirects its media to Instagram's CDN.
            return httpx.Response(302, headers={"location": "https://scontent.cdninstagram.com/a.jpg"})
        if request.url.host == "toinstagram.com":
            return page({"twitter:title": "@egg", "og:description": "an egg", "og:image": "/images/abc/1"})
        return httpx.Response(200, content=JPEG, headers={"content-type": "image/jpeg"})

    async with client(handler).embed(PostLink("instagram", "/p/abc/")) as embed:
        assert embed is not None and embed.text == "@egg\nan egg"
        assert embed.attachments() == [("image/jpeg", JPEG)]
    assert requested == ["eeinstagram.com", "toinstagram.com", "toinstagram.com", "scontent.cdninstagram.com"]


async def test_youtube_embed_attaches_the_thumbnail_not_the_video():
    requested = []

    def handler(request: httpx.Request):
        requested.append(request.url.host)
        if request.url.host == "www.youtube.com" and request.url.path == "/oembed":
            assert dict(request.url.params) == {"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "format": "json"}
            return httpx.Response(200, json=YOUTUBE_OEMBED)
        if request.url.host == "i.ytimg.com":
            return httpx.Response(200, content=JPEG, headers={"content-type": "image/jpeg"})
        return httpx.Response(404)

    [link] = find_post_links("https://youtu.be/dQw4w9WgXcQ?t=42")
    async with client(handler).embed(link) as embed:
        assert embed is not None
        assert embed.text == "Rick Astley\nRick Astley - Never Gonna Give You Up (Official Video) (4K Remaster)"
        assert embed.attachments() == [("image/jpeg", JPEG)]
    assert requested == ["www.youtube.com", "i.ytimg.com"]


async def test_nothing_when_every_provider_fails():
    async with client(lambda r: httpx.Response(500)).embed(PostLink("x", "/jack/status/20")) as embed:
        assert embed is None


async def test_media_from_unknown_hosts_and_redirects_off_them_are_not_fetched():
    requested = []

    def handler(request: httpx.Request):
        requested.append(str(request.url))
        if request.url.host == "api.fxtwitter.com":
            return httpx.Response(200, json={"tweet": {"text": "hi", "media": {"all": [
                {"type": "photo", "url": "https://169.254.169.254/latest/meta-data"},
                {"type": "photo", "url": "http://pbs.twimg.com/a.jpg"},
                {"type": "photo", "url": "https://pbs.twimg.com/redirect.jpg"},
            ]}}})
        return httpx.Response(302, headers={"location": "http://10.0.0.1/secret"})

    async with client(handler).embed(PostLink("x", "/jack/status/20")) as embed:
        assert embed is not None and embed.files == ()
    # vxtwitter is asked too, since none of fxtwitter's media worked. It fails, so fxtwitter's text stays.
    assert requested == [
        "https://api.fxtwitter.com/jack/status/20", "https://pbs.twimg.com/redirect.jpg",
        "https://api.vxtwitter.com/jack/status/20",
    ]


async def test_oversized_and_wrong_type_media_are_skipped(monkeypatch):
    monkeypatch.setattr(embeds, "MAX_IMAGE_BYTES", 50)

    def handler(request: httpx.Request):
        if request.url.host == "api.fxtwitter.com":
            return httpx.Response(200, json={"tweet": {"text": "hi", "media": {"all": [
                {"type": "photo", "url": "https://pbs.twimg.com/big.jpg"},
                {"type": "photo", "url": "https://pbs.twimg.com/page.jpg"},
                {"type": "photo", "url": "https://pbs.twimg.com/small.jpg"},
            ]}}})
        if request.url.path == "/page.jpg":
            return httpx.Response(200, html="<html></html>")
        body = JPEG if request.url.path == "/big.jpg" else b"\xff\xd8\xff"
        # A streamed body, so the cap is enforced while downloading, not by Content-Length.
        async def stream():
            yield body
        return httpx.Response(200, content=stream(), headers={"content-type": "image/jpeg"})

    async with client(handler).embed(PostLink("x", "/jack/status/20")) as embed:
        assert embed is not None
        assert embed.attachments() == [("image/jpeg", b"\xff\xd8\xff")]


# --- bot -----------------------------------------------------------------------

def fxtwitter_only(request: httpx.Request):
    if request.url.host == "api.fxtwitter.com":
        return httpx.Response(200, json={"tweet": {"text": f"tweet {request.url.path}", "author": {"screen_name": "a"}}})
    return httpx.Response(500)


async def test_bot_replies_to_post_links_but_not_to_its_own_or_failed_ones():
    bot = make_bot()
    bot.embeds = client(fxtwitter_only)

    bot.handle(envelope(group_data("look https://x.com/a/status/1", ts=1)))
    await finish_tasks(bot)
    assert [(g, text, kw["quote_timestamp"]) for g, text, kw in bot.signal.sent] == [
        (GROUP, "@a\ntweet /a/status/1", 1),
    ]

    # The bot's own message (by timestamp) doesn't get embedded again.
    own_timestamp = 10_001
    bot.handle(envelope(group_data("https://x.com/a/status/2", ts=own_timestamp)))
    # Every provider failing means no reply at all.
    bot.handle(envelope(group_data("https://bsky.app/profile/a.b/post/3l6oveex3ii2l", ts=3)))
    await finish_tasks(bot)
    assert len(bot.signal.sent) == 1


async def test_bot_replies_to_a_youtube_link_but_not_to_an_unknown_video():
    def handler(request: httpx.Request):
        if request.url.host == "i.ytimg.com":
            return httpx.Response(200, content=JPEG, headers={"content-type": "image/jpeg"})
        if "dQw4w9WgXcQ" in request.url.params.get("url", ""):
            return httpx.Response(200, json=YOUTUBE_OEMBED)
        # YouTube answers an unknown ID with an error status, a 400 or 404.
        return httpx.Response(400, text="Bad Request")

    bot = make_bot()
    bot.embeds = client(handler)
    bot.handle(envelope(group_data("https://www.youtube.com/shorts/AAAAAAAAAAA", ts=1)))
    bot.handle(envelope(group_data("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=42s", ts=2)))
    await finish_tasks(bot)
    [(_, text, kwargs)] = bot.signal.sent
    assert text.startswith("Rick Astley\n") and kwargs["quote_timestamp"] == 2
    assert kwargs["attachments"] == [("image/jpeg", JPEG)]


async def test_bot_without_embeds_ignores_links():
    bot = make_bot()
    bot.handle(envelope(group_data("https://x.com/a/status/1", ts=1)))
    await finish_tasks(bot)
    assert bot.signal.sent == []



async def test_media_stops_at_the_total_budget(monkeypatch):
    monkeypatch.setattr(embeds, "MAX_TOTAL_BYTES", len(JPEG) + 10)

    def handler(request: httpx.Request):
        if request.url.host == "api.fxtwitter.com":
            return httpx.Response(200, json={"tweet": {"text": "hi", "media": {"all": [
                {"type": "photo", "url": f"https://pbs.twimg.com/{i}.jpg"} for i in range(3)
            ]}}})
        return httpx.Response(200, content=JPEG, headers={"content-type": "image/jpeg"})

    async with client(handler).embed(PostLink("x", "/jack/status/20")) as embed:
        assert embed is not None and embed.attachments() == [("image/jpeg", JPEG)]


# --- review fixes --------------------------------------------------------------

@pytest.mark.parametrize("ip, public", [
    ("93.184.216.34", True),
    ("2606:4700::1111", True),
    ("10.0.0.1", False),
    ("172.16.0.1", False),
    ("192.168.1.1", False),
    ("127.0.0.1", False),
    ("169.254.169.254", False),
    ("100.64.0.1", False),  # carrier-grade NAT, like Tailscale
    ("0.0.0.0", False),
    ("240.0.0.1", False),
    ("::1", False),
    ("fe80::1%eth0", False),
    ("fd00::1", False),
    ("::ffff:127.0.0.1", False),
    ("::ffff:10.0.0.1", False),
    ("ff02::1", False),
    ("4000::1", False),  # reserved, though Python calls it global
    ("fec0::1", False),  # site-local, though Python calls it global
])
def test_is_public_ip(ip, public):
    assert is_public_ip(ip) is public


def fake_dns(monkeypatch, answers: dict[str, list[str]]):
    """Make getaddrinfo answer from answers, A and AAAA records alike."""
    async def getaddrinfo(host, port, *, type=0, **kwargs):
        return [
            (socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))
            for ip in answers[host]
        ]
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", getaddrinfo)


@pytest.mark.parametrize("answers", [["10.0.0.1"], ["fd00::1"], ["93.184.216.34", "::1"], []])
async def test_private_dns_answers_are_refused(monkeypatch, answers):
    fake_dns(monkeypatch, {"pbs.twimg.com": answers})
    with pytest.raises(httpcore.ConnectError):
        await public_addresses("pbs.twimg.com", 443)


class RecordingBackend(httpcore.AsyncNetworkBackend):
    def __init__(self):
        self.connected: list[str] = []

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        self.connected.append(host)
        raise httpcore.ConnectError("no network in tests")


async def test_backend_connects_to_the_checked_address(monkeypatch):
    fake_dns(monkeypatch, {"pbs.twimg.com": ["93.184.216.34", "2606:4700::1111"]})
    inner = RecordingBackend()
    with pytest.raises(httpcore.ConnectError):
        await PublicOnlyBackend(inner).connect_tcp("pbs.twimg.com", 443)
    # Each checked address in turn, never the name, so it can't resolve to something else.
    assert inner.connected == ["93.184.216.34", "2606:4700::1111"]


async def test_the_real_client_refuses_private_hosts_on_every_hop(monkeypatch):
    """The real transport, so the check runs where connections open. A private answer means no post."""
    fake_dns(monkeypatch, {"api.fxtwitter.com": ["127.0.0.1"], "api.vxtwitter.com": ["169.254.169.254"]})
    inner = RecordingBackend()
    c = EmbedClient()
    pool = c._http._transport._pool
    pool._network_backend = PublicOnlyBackend(inner)
    async with c.embed(PostLink("x", "/jack/status/20")) as embed:
        assert embed is None
    assert inner.connected == []
    await c.close()


def gzip_bomb() -> bytes:
    return gzip.compress(b"0" * (20 * 1024 * 1024))


async def test_compressed_responses_are_refused():
    requests = []

    def handler(request: httpx.Request):
        requests.append(request)
        if request.url.host == "api.fxtwitter.com":
            return httpx.Response(200, json={"tweet": {"text": "hi", "media": {"all": [
                {"type": "photo", "url": "https://pbs.twimg.com/bomb.jpg"},
            ]}}})
        if request.url.host == "pbs.twimg.com":
            return httpx.Response(200, content=gzip_bomb(), headers={
                "content-type": "image/jpeg", "content-encoding": "gzip",
            })
        # vxtwitter's JSON as a bomb too.
        return httpx.Response(200, content=gzip_bomb(), headers={
            "content-type": "application/json", "content-encoding": "gzip",
        })

    async with client(handler).embed(PostLink("x", "/jack/status/20")) as embed:
        assert embed is not None and embed.text == "hi" and embed.files == ()
    assert {r.headers["accept-encoding"] for r in requests} == {"identity"}


async def test_malformed_provider_data_falls_through():
    def handler(request: httpx.Request):
        if request.url.host == "api.fxtwitter.com":
            # Wrong types all over: "media" a list, "author" a string.
            return httpx.Response(200, json={"tweet": {"text": "x", "author": "jack", "media": ["?"]}})
        return httpx.Response(200, json={"tweetID": "1", "text": "from vx", "user_screen_name": "jack"})

    async with client(handler).embed(PostLink("x", "/jack/status/20")) as embed:
        assert embed is not None and embed.text == "@jack\nfrom vx"


async def test_non_string_post_text_falls_through():
    def handler(request: httpx.Request):
        if request.url.host == "api.fxtwitter.com":
            return httpx.Response(200, json={"tweet": {"text": ["hello"]}})
        return httpx.Response(200, json={"tweetID": "1", "text": "from vx", "user_screen_name": "jack"})

    async with client(handler).embed(PostLink("x", "/jack/status/20")) as embed:
        assert embed is not None and embed.text == "@jack\nfrom vx"


async def test_a_text_only_fallback_keeps_media_already_downloaded():
    def handler(request: httpx.Request):
        if request.url.host == "api.fxtwitter.com":
            return httpx.Response(200, json={"tweet": {"text": "hi", "media": {"all": [
                {"type": "photo", "url": "https://pbs.twimg.com/ok.jpg"},
                {"type": "photo", "url": "https://pbs.twimg.com/gone.jpg"},
            ]}}})
        if request.url.host == "api.vxtwitter.com":
            return httpx.Response(200, json={"tweetID": "1", "text": "hi", "media_extended": []})
        if request.url.path == "/ok.jpg":
            return httpx.Response(200, content=JPEG, headers={"content-type": "image/jpeg"})
        return httpx.Response(404)

    async with client(handler).embed(PostLink("x", "/jack/status/20")) as embed:
        assert embed is not None and embed.attachments() == [("image/jpeg", JPEG)]


async def test_next_provider_supplies_media_the_first_couldnt():
    def handler(request: httpx.Request):
        if request.url.host == "api.fxtwitter.com":
            return httpx.Response(200, json={"tweet": {"text": "hi", "media": {"all": [
                {"type": "photo", "url": "https://pbs.twimg.com/gone.jpg"},
            ]}}})
        if request.url.host == "api.vxtwitter.com":
            return httpx.Response(200, json={"tweetID": "1", "text": "hi", "media_extended": [
                {"type": "image", "url": "https://pbs.twimg.com/ok.jpg"},
            ]})
        if request.url.path == "/ok.jpg":
            return httpx.Response(200, content=JPEG, headers={"content-type": "image/jpeg"})
        return httpx.Response(404)

    async with client(handler).embed(PostLink("x", "/jack/status/20")) as embed:
        assert embed is not None and embed.attachments() == [("image/jpeg", JPEG)]


async def test_bluesky_video_comes_from_fxbsky():
    user_agents = {}

    def handler(request: httpx.Request):
        user_agents[request.url.host] = request.headers["user-agent"]
        match request.url.host:
            case "public.api.bsky.app":
                return httpx.Response(200, json={"thread": {"post": {
                    "author": {"handle": "a.b"}, "record": {"text": "a video"},
                    "embed": {"$type": "app.bsky.embed.video#view",
                              "playlist": "https://video.bsky.app/w/playlist.m3u8",
                              "thumbnail": "https://video.bsky.app/w/thumbnail.jpg"},
                }}})
            case "video.bsky.app" if request.url.path.endswith(".m3u8"):
                return httpx.Response(200, text="#EXTM3U", headers={"content-type": "application/vnd.apple.mpegurl"})
            case "video.bsky.app":
                return httpx.Response(200, content=JPEG, headers={"content-type": "image/jpeg"})
            case "fxbsky.app":
                return page({"og:description": "↩ rougher text", "og:video": "https://api.fxtwitter.com/2/go?url=x"})
            case "api.fxtwitter.com":
                return httpx.Response(302, headers={"location": "https://pds-cache.fxbsky.app/did/cid"})
            case "pds-cache.fxbsky.app":
                return httpx.Response(200, content=MP4, headers={"content-type": "video/mp4"})
        return httpx.Response(404)

    async with client(handler).embed(PostLink("bluesky", "/profile/a.b/post/3l6oveex3ii2l")) as embed:
        assert embed is not None and embed.attachments() == [("video/mp4", MP4)]
        assert embed.text == "@a.b\na video"  # the text stays the API's
    assert user_agents["fxbsky.app"] == embeds.TELEGRAM_USER_AGENT


async def test_bluesky_video_keeps_the_thumbnail_without_fxbsky():
    def handler(request: httpx.Request):
        if request.url.host == "public.api.bsky.app":
            return httpx.Response(200, json={"thread": {"post": {
                "author": {"handle": "a.b"}, "record": {"text": "a video"},
                "embed": {"$type": "app.bsky.embed.video#view", "playlist": "https://video.bsky.app/w/p.m3u8",
                          "thumbnail": "https://video.bsky.app/w/thumbnail.jpg"},
            }}})
        if request.url.path.endswith(".jpg"):
            return httpx.Response(200, content=JPEG, headers={"content-type": "image/jpeg"})
        return httpx.Response(503)

    async with client(handler).embed(PostLink("bluesky", "/profile/a.b/post/3l6oveex3ii2l")) as embed:
        assert embed is not None and embed.attachments() == [("image/jpeg", JPEG)]


async def test_bot_skips_its_own_account_and_its_own_embed_text():
    bot = make_bot()
    bot.embeds = client(fxtwitter_only)

    own = envelope(group_data("https://x.com/a/status/1", ts=1), sync=True)
    own["envelope"]["sourceNumber"] = bot.cfg.signal_number
    bot.handle(own)
    await finish_tasks(bot)
    assert bot.signal.sent == []

    bot.handle(envelope(group_data("https://x.com/a/status/2", ts=2)))
    await finish_tasks(bot)
    [(_, reply, _)] = bot.signal.sent
    # The same text coming back, say relayed by another bot, isn't embedded again.
    bot.handle(envelope(group_data(reply, ts=3), uuid="uuid-bob"))
    await finish_tasks(bot)
    assert len(bot.signal.sent) == 1
    # In another group, the same text is someone else's message.
    elsewhere = parse_event(envelope(group_data(reply, ts=4, groupInfo={"groupId": "other", "type": "DELIVER"}), uuid="uuid-bob"))
    assert not bot._is_own_message(elsewhere)


async def test_bot_drops_embeds_past_the_queue_limit(monkeypatch):
    monkeypatch.setattr(bot_module, "MAX_PENDING_EMBEDS", 2)
    release = asyncio.Event()

    async def slow(request: httpx.Request):
        await release.wait()
        return fxtwitter_only(request)

    bot = make_bot()
    bot.embeds = client(slow)
    for ts in range(1, 4):
        bot.handle(envelope(group_data(f"https://x.com/a/status/{ts}", ts=ts)))
    release.set()
    await finish_tasks(bot)
    assert sorted(text for _, text, _ in bot.signal.sent) == ["@a\ntweet /a/status/1", "@a\ntweet /a/status/2"]


async def test_bot_never_sends_a_stale_embed(monkeypatch):
    # The deadline counts from when the link came in, including the wait for a free slot.
    monkeypatch.setattr(bot_module, "EMBED_DEADLINE", 0.05)
    bot = make_bot()
    bot.embeds = client(fxtwitter_only)
    for _ in range(bot_module.MAX_PARALLEL_EMBEDS):  # every slot busy
        await bot._embed_slot.acquire()
    bot.handle(envelope(group_data("https://x.com/a/status/1", ts=1)))
    await asyncio.sleep(0.1)
    for _ in range(bot_module.MAX_PARALLEL_EMBEDS):
        bot._embed_slot.release()
    await finish_tasks(bot)
    assert bot.signal.sent == []
    assert bot._pending_embeds == 0


def instagram(oembed: httpx.Response):
    """Every embed proxy has nothing, and Instagram's oEmbed answers with oembed."""
    def handler(request: httpx.Request):
        if request.url.path == "/api/v1/oembed/":
            assert request.url.params["url"] == "https://www.instagram.com/reel/DgBGHZ3OLuN/"
            return oembed
        return page({"og:description": "Post not found"})
    return handler


@pytest.mark.parametrize(("oembed", "reply"), [
    (
        httpx.Response(400, json={
            "message": "geoblock_required", "gating_type": "unappealable",
            "title": "People under 18 can't see this content",
        }),
        "I can't show this Instagram post without logging in. Instagram says: People under 18 can't see this content",
    ),
    (httpx.Response(404, text="No Media Match"), "I can't show this Instagram post: it was deleted, or the account is private."),
])
async def test_bot_says_why_an_instagram_post_cant_be_shown(oembed, reply):
    bot = make_bot()
    bot.embeds = client(instagram(oembed))
    bot.handle(envelope(group_data("https://www.instagram.com/reel/DgBGHZ3OLuN/", ts=1)))
    await finish_tasks(bot)
    assert [text for _, text, _ in bot.signal.sent] == [reply]


@pytest.mark.parametrize("oembed", [
    httpx.Response(400, json={"message": "something else"}),  # no gating notice
    httpx.Response(400, text="not json"),
    httpx.Response(500),
])
async def test_bot_stays_silent_when_instagram_doesnt_say_why(oembed):
    bot = make_bot()
    bot.embeds = client(instagram(oembed))
    bot.handle(envelope(group_data("https://www.instagram.com/reel/DgBGHZ3OLuN/", ts=1)))
    await finish_tasks(bot)
    assert bot.signal.sent == []


def test_fxalza_product_has_its_link_and_an_unknown_one_is_an_error():
    url = "https://fxalza.cz/x-d1.htm"
    meta = {"og:title": ["Kočka | 390 Kč"], "og:description": ["390 Kč • Mňau"], "og:image": ["https://image.alza.cz/x.jpg"]}
    assert fxalza_post(meta, url) == Post("Kočka | 390 Kč", f"390 Kč • Mňau\n\n{url}", (Media("image", "https://image.alza.cz/x.jpg"),))
    with pytest.raises(EmbedError):
        fxalza_post({"og:title": ["X"]}, url)
