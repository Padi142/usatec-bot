import httpx
import pytest

from tests.test_bot import GROUP, envelope, finish_tasks, group_data, make_bot
from tldr_bot import embeds
from tldr_bot.embeds import (
    MAX_LINKS,
    EmbedClient,
    Media,
    Post,
    PostLink,
    bluesky_post,
    find_post_links,
    format_post,
    fxtwitter_post,
    host_allowed,
    og_post,
    parse_meta,
    vxreddit_post,
    vxtwitter_post,
)

JPEG = b"\xff\xd8\xff" + b"0" * 100
MP4 = b"\x00\x00\x00\x18ftypmp42" + b"0" * 100


def client(handler) -> EmbedClient:
    c = EmbedClient()
    c._http = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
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
])
def test_ignores_other_links(text):
    assert find_post_links(text) == []


def test_links_are_deduplicated_and_capped():
    text = " ".join(f"https://x.com/a/status/{i} https://twitter.com/a/status/{i}" for i in range(MAX_LINKS + 2))
    assert find_post_links(text) == [PostLink("x", f"/a/status/{i}") for i in range(MAX_LINKS)]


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
    assert bluesky_post(video).media == (Media("image", "https://video.bsky.app/thumb.jpg"),)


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


def test_format_post_truncates():
    assert format_post(Post("a", "b")) == "a\nb"
    assert format_post(Post(None, "x" * 5000)).endswith("…")
    assert len(format_post(Post(None, "x" * 5000))) == embeds.MAX_TEXT_CHARS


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
    assert requested == ["https://api.fxtwitter.com/jack/status/20", "https://pbs.twimg.com/redirect.jpg"]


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
