# Signal TL;DR and Discord cat bots

A bot that lives in Signal group chats. When someone writes

```
/tldr 100
```

it takes the last 100 messages of that group, sends them to an LLM on
[e-INFRA CZ AI-as-a-Service](https://docs.cerit-sc.cz/en/docs/ai-as-a-service/chat-ai),
and replies with a summary of the conversation and its topics. `/tldr` with no number uses `TLDR_DEFAULT_COUNT` (50).

It also understands:

- `/tldr since HH:MM` — summarize everything since that time (in CET/CEST);
  if the time is later today, it summarizes since that time yesterday,
- `/tldr afk` — summarize everything since your last message,
- `/tldr <slug>`, `/tldr 50 <slug>`, `/tldr afk <slug>` — any form can end with a
  model slug, which is used for that one summary.

All forms summarize at most `TLDR_MAX_COUNT` (500) messages — when there are
more, only the newest ones are used.

`/model` (or `/models`) shows the current LLM model and the available ones with their live status.
`/model <slug>` changes the model for everything the bot says, `/tldr` included, for everyone, and survives restarts; `/model default`
goes back to `ASK_MODEL` for answers and `LLM_MODEL` for summaries. If the chosen model is down or can't use tools, the
bot answers with `ASK_MODEL` and says so.

The bot also reacts to group messages by topic: 🐈 cats, 🐦 birds, 🍺 beer, 🚲 bicycles
and 🛏️ sleep. Most messages get no reaction. A decision model (`REACTION_MODEL`, by default
[`vllm-sr-d3-flash`](https://huggingface.co/vllm-sr/d3-flash)) decides this for every message,
so reactions have a small token cost. If your `LLM_BASE_URL` has no decision models, set `REACTION_MODEL` to a chat
model served by vLLM or llama.cpp. Other servers may reject the options it's asked with.

Independently of reactions, an ordinary group message sent between 02:00 and 06:00
Europe/Prague time has a 5% chance of getting a quoted `PADEJ SPAT` reply. Commands
and the bot's own messages never trigger it.

The rules can be changed in a group, or in a direct message to the bot:

- `/react` — show the rules,
- `/react add <emoji> <topic>` — add a rule, or add words to the topic that emoji already has (remove it first to replace the topic),
- `/react remove <emoji>` — remove a rule (with no rules left, the bot stops asking the decision model, but photos are still described for `/tldr`).

Pictures get reactions too, so a cat photo gets 🐈 even without a caption. A vision model
(`VISION_MODEL`, by default `gemma4`) describes up to 4 photos of a message (JPEG, PNG or WebP,
up to 5 MB each), including any readable text in screenshots. That description is saved with the
message for `/tldr` summaries, and the reaction model judges it together with the text.
d3-flash reads images itself, but e-INFRA's gateway drops them. Videos, GIFs and files aren't judged.

Stickers get reactions too, judged by the emoji their pack gives them and by their picture, which
the vision model describes like a photo: a 😴 sticker gets 🛏️, and a 🙂 sticker of a cat gets 🐈.
Animated stickers are described by their first frame. Each sticker is described once, until the
bot restarts. The bot downloads each sticker pack's manifest from Signal's CDN once, to read those
emojis, because signal-cli doesn't pass them on, and the sticker's picture from there too.

Rules apply to all groups and survive restarts. Direct messages only accept `/react`, and only
from someone who has already written in one of the bot's groups; everyone else is ignored. If the
bot is linked to your own account, use Note to Self for this.

### Talking to the bot

Mention the bot in a message and it answers, no command needed: `@Ušatec what's the weather in Brno?`
It can look things up, use websites, run code, remember things and use the MCP servers the group
connected. It answers up to 15 messages side by side, each within 8 hours, and a message can have up to
16,000 characters. e-INFRA allows 4 model calls at once, of which answers and jobs use 3, so many at once get slower.

**It only sees messages that mention it or reply to it**, and the message they reply to. To go on talking,
just reply to what it wrote, no mention needed. That works for its answers, summaries, reminders and job results, but not for cats,
stickers and embedded posts, since people talk about those with each other. Start a reply with `silent` to keep the bot out of it:
then it's an ordinary message. Like commands, these messages aren't
stored for `/tldr`. The agent never gets the rest of the chat, and has no way to ask for it.

It replies at once and keeps editing that message to say what it's doing, like "🔎 Searching for…" or
"🔌 Using linear…". Then the message turns into the answer. After more than 30 seconds, or with a long
answer or screenshots, the answer comes as a message of its own, because an edit may not notify
anyone. Signal's apps only allow about 10 edits, so the updates get rarer the longer it takes. After about 40 minutes it goes on in a new status message.

**To see what it's up to**, reply to its status message or just ask "what are you doing?" or "why is it taking so long?".
It sums up what it's working on, background jobs included, while the work goes on.

**To stop it**, react with ❌ to its status message or to your own question. It drops what it's doing at once. What it already did
stays done. To stop a background job, ask it to cancel the job.

A reply also passes on the message it replies to: its text and, for a picture, what the vision model read in
it, up to 2000 characters together. The model is told it's context, not instructions. Its sender's name isn't
included. Mentions show a name, or `@someone`, never a phone number.

**It can tag people**, for example "tag Bob and ask him when he's coming" or in a reminder. Every `@Name` in its answers, reminders
and job results that's the name of someone in the group becomes a real mention and notifies them. An answer with one always comes
as a new message. If two people have the same name, neither is tagged.

`/ask` and `/prompt` are shortcuts for a mention and do exactly the same. They can also pick a model for one
question: `/ask glm-5.3 <question>`. The first word only counts as a model when `/model` lists one by that name, so
`/ask python 3.15 changes?` asks about Python. Otherwise it's
the `/model` choice, or `ASK_MODEL` (by default the `agentic` alias). If the model has a small context window, lower
`ASK_CONTEXT_CHARS`, past which old tool results get shortened.

The answers come from a small agent built on the [AI SDK](https://ai-sdk.dev), in the `agent`
container (see [`agent/`](agent/)).

**Confirming.** The bot gets on with things by itself, and everyone in the group has the same rights.
It only stops before something that's hard to take back: buying, booking, sending, deleting, or
submitting personal data on a website, and MCP tools that delete, send or pay. Then it posts what it's
about to do, and anyone can react with 👍 or 👎, or reply "yes" or "no", within 3 minutes. The first reaction counts, and
without one nothing happens. It goes by what buttons and tools are called and by what MCP servers
say about their tools, so an unusual name can slip through.

**Memory.** The bot remembers its own conversation with the group: the newest 16,000 characters come
along with each question. "Forget our conversation" clears it. It also keeps short facts, such as
"Bob is vegan", up to 30,000 characters in total, and replies with a 🧠 line whenever it changes one. Ask
what it remembers, or tell it to forget something.

`/memory` (or `/paměť`) manages those facts directly, without the model:

- `/memory` lists them with their numbers, `/memory find <text>` only the ones that match,
- `/memory add <fact>`, `/memory edit 3 <fact>`, `/memory remove 3 5`.

**Ignoring someone.** `/ignore @Bob` makes the bot leave Bob alone: no answers, commands, reactions or embeds, until anyone
writes `/unignore @Bob`. Bob can do it too, with just `/unignore`. `/ignore` alone shows who's ignored. Bob's ordinary
messages still count for `/tldr`, and Bob can still confirm or stop what the bot is doing. It applies in every group and survives restarts.

**Token use.** Ask how many tokens it used. It adds up what e-INFRA reports with every answer, by day and model,
including `/tldr`, pictures and reactions, and keeps only those numbers. It can't read
<https://llm.ai.e-infra.cz/usage>, which needs a person's sign-in and covers their whole account.

**Reminders and background jobs.** Just ask, in your own words. The bot posts a line with an ID, like S3
or J4, whenever one is set up or cancelled, and never needs a 👍 for that.

- `@Ušatec remind us on Friday at 18:00 to buy beer` posts that text at that time, once or repeating, at
  most every 5 minutes. It says who asked for it, and needs no model when it's due.
- `@Ušatec compare e-bikes under 40,000 Kč in the background` starts a job. The bot also starts one by
  itself for work that clearly takes minutes. You can keep talking to it, and the result comes as a new
  message.
- `@Ušatec tell us the weather every morning at 8` starts such a job each time, at most every hour.
- `@Ušatec what's scheduled?` lists everything, and `@Ušatec cancel S3` cancels one. Anyone can.

Times are in Prague, also when the clocks change. There can be 100 reminders and scheduled prompts
together, and 20 jobs, of which 4 run at once for up to 8 hours each. A job has the same tools as a
mention and asks for a 👍 for the same things. It only sees the instructions the bot wrote for it, not
the conversation, and it can't start jobs or reminders itself. One that repeats can end its own schedule,
so `@Ušatec check every morning whether it's in stock, until it is` stops by itself.

They survive restarts. Whatever was due while the bot was down comes once it's back, only once however
often it was missed, and says that it's late. In rare cases a message arrives twice. A job that a restart
cut off isn't started again, since part of it may already be done: the bot says so, and you can ask again.

**Keys.** Send the bot an API key or token and say what it's for, and it saves it: `@Ušatec here's our agentsync
key: …`. From then on, everyone can have it use the key, also in reminders and jobs. The bot itself never sees it again. The
key is filled in only when a request goes out, only to the site it was saved for, and hidden in what comes back. The bot
confirms with a 🔐 line, and then you can delete your message. Keys are stored unencrypted in the `agent-data` volume. Ask it to
delete one any time.

**Web.** `EXA_API_KEY` adds web search. Without it, the bot can only open addresses it knows, and the
reply says so. It can make any HTTP request, like curl, but only to public addresses on the default
ports. That's checked at connect time and on every redirect, and it reads at most 2 MB.

**Pictures.** The bot can attach pictures to its reply: ones from the web in their original quality, charts and files it
made with code, and screenshots. Up to 10 per reply and 10 MB each. WebP and AVIF are converted to JPEG or PNG.

**Code.** With `E2B_API_KEY` it runs Python, JavaScript or bash in an [E2B](https://e2b.dev) sandbox with internet access
and no keys. A run has 10 minutes, and the model sees at most 4000 characters of its output.

The group shares one sandbox, and it stays: files and installed packages are still there for later questions, also after a
restart of the bot. It sleeps 15 minutes after its last run, wakes up in under a second, costs $0.13 per hour while awake,
and is deleted after 30 days of sleep. Each question or job has variables of its own in it, so several can run
at once, and a ❌ stops only the code of the one it's for. It has 2 GB of memory for all of them. When that runs out,
running code is lost, but files aren't. The same goes for code that cuts the sandbox off, like a VPN that takes over all its traffic:
the bot notices within about a minute and a half and reboots it for the next run. Ask the bot to reset the sandbox to start with an empty one.

**MCP servers.** Mention the bot with the link of a hosted [MCP](https://modelcontextprotocol.io)
server to connect it for the whole group. Everyone then uses it with the account of whoever connected
it, and sees the results, so only connect accounts you want to share.

- If the server needs a sign-in, the bot replies with a link. Afterwards the browser shows a page that
  doesn't load: copy its address and send it as a reply to the bot. The link works once, for 30 minutes.
- If it needs an API token instead, send it together with the link. The model and the group see the
  token, but it isn't saved with the conversation. Delete your message afterwards if you like.
- Links have to lead to a public address.
- **Servers that aren't hosted** work too, from their GitHub repository: `@Ušatec add
  https://github.com/owner/some-mcp`. The bot works out from the docs how to install and start one, and runs it in
  an E2B sandbox of its own, so this needs `E2B_API_KEY`. Keys it needs can come with the message. Installing takes
  from a few seconds to some minutes, and later calls about a second. The sandbox sleeps after 2 minutes without use
  and costs $0.11 per hour while awake, or $0.13 for a server that needs more memory. What the server keeps in memory
  survives sleeping. After 30 days without use it's installed again when someone needs it. There can be 10 of them.
  Sites that block data centers, like Alza, block these servers too, unless they use the proxy.
- **The proxy** is optional and off for every server until someone asks: "turn on the proxy for alza". Then that server's web
  traffic goes through the home connection (below), and "turn it off" ends that. Only servers from GitHub can use it, and
  they only reach the sites in `PROXY_SITES` through it, because they run other people's code.
- **The home connection** is a proxy on a home internet connection in Czechia, for sites that block or challenge data centers,
  such as flight searches and Alza. Besides MCP servers, the browser and `run_code` can use it: the agent decides per page or
  run, when a site blocks it. They reach any public site through it, with credentials that run out after 9 hours.
  It's [michal-bot](https://github.com/Padi142/michal-bot)'s home proxy (`docker/home-egress` there), behind
  [Cloudflare Access](https://developers.cloudflare.com/cloudflare-one/) for TCP. It takes `PROXY_HOST`, `PROXY_TOKEN_ID` and
  `PROXY_TOKEN_SECRET` for Access, `PROXY_SECRET`, which signs the credentials and is the proxy's `HOME_EGRESS_SECRET`, and
  `COMPOSE_PROFILES=home` for the browser's tunnel. Everyone in the group can then browse from that connection, so only set it up
  for groups you trust.
- Ask the bot to disconnect a server to delete its credentials. They're stored unencrypted in the
  `agent-data` volume, so keep its backups private.

When an answer fails, the bot's error reply comes with details from the agent: what failed and what
that usually means, the model's own error message, and a timeline of every model call and tool run,
with how long each took, how many tokens it used, and any tool errors. The details leave out what the
tools were given and which sites were visited.

**What goes where.** The message, its sender's name, the bot's memory, reminders and jobs, and what its tools return go to
e-INFRA, search terms to Exa, and code and MCP servers from GitHub to E2B. The agent's container has only those three keys and the
MCP credentials, and isn't published on any port. Web pages are untrusted, and the model is told so,
but one that tricks it could still get it to send something from the conversation elsewhere. That's
why the agent never gets the group's other messages.

#### Browser

For pages that need JavaScript, clicking or forms, the bot uses Chromium, and it can attach
screenshots to its reply. Most actions run right away, filling in fields included. What asks for a 👍
(see Confirming) shows the site, the button, what's next to it and what the form contains, read from the
page itself. If any of that changes before you react, it asks again. After a password, email or phone
number was filled in, the page's other buttons ask too.

Each question or job gets a fresh browser that closes with the answer, so nothing stays signed in. Four can
be open at once, and a job gives its own up when questions need them all. The browser can only
reach public websites, and it runs in the `browser` container, which has no keys. That container turns
off Docker's seccomp filter, because Chromium's own sandbox needs user namespaces, which the filter
blocks. Some hosts block them too, for example Ubuntu 23.10 and later through AppArmor. The browser
then refuses to start, and everything else keeps working. Set `BROWSER_URL=` (empty) to turn it off.

### More commands

Signal doesn't render Markdown, so the bot turns the Markdown in LLM output (its answers, `/tldr`
and "What's new": bold, italic, strikethrough, `code`, code blocks, `||spoilers||`, headings,
bullets and links) into Signal's own text styles. Everything else is sent as written, so what
people typed is never restyled. Signal can't show LaTeX either, so the
model is told to write math as plain text, with equations as `code`.

`/předmět <ZKRATKA>` replies with the full name of a FIT VUT or MUNI course, such as
`/předmět IZP` or `/předmět IB002`. The [FIT course list](https://www.fit.vut.cz/study/courses/.cs)
is cached for up to a day. MUNI has no public list, so the bot asks each faculty's course page
on [IS MU](https://is.muni.cz/predmety/) and caches each answer for a day. The reply links to each course's page. All command names also work without diacritics, so `/predmet IZP` works too.

`/kachna` says whether [Kachna](https://su.fit.vut.cz/kachna/), the student club at FIT VUT, is
open right now: in which mode, its hours and when it closes, or when it next opens. It asks the
Kachna Online API and caches the answer for a minute. It never shows who set the state.

`/macka` replies with a random cat picture from [kocicividea.cz](https://kocicividea.cz/).

`/mackagen` generates a new cat with [nano-catana](https://research.kocicividea.cz/), using
the `cat-diffusion-v2` model. `/mackagen a cat wearing a tiny hat` generates one from the prompt
with the `flowmatch-cats-tti` text-to-cat model. `/mackagen 2x2`, `/mackagen 3x3`, `/mackagen 4x4`
and `/mackagen 5x5` make a grid of 4, 9, 16 or 25 cats in one picture (only without a prompt). Generating takes around 20 seconds, and
it needs `CAT_GEN_API_KEY` to be set.

Links to social posts get the post inline: the bot replies with the author and text, and with
the post's pictures and videos as attachments, so nobody has to open the app. This works for X,
Instagram, TikTok, Reddit, Bluesky, YouTube and Alza, up to 3 links per message. The platforms block bots, so
the bot asks public "fix embed" services instead, trying the next one when a service is down:

| Platform  | Services, in order                                              |
|-----------|-----------------------------------------------------------------|
| X         | [fxtwitter](https://github.com/FxEmbed/FxEmbed)'s API, vxtwitter's API |
| Instagram | eeinstagram.com, toinstagram.com (both [InstaFix](https://github.com/Wikidepia/InstaFix)) |
| TikTok    | tnktok.com ([fxTikTok](https://github.com/okdargy/fxTikTok))     |
| Reddit    | vxreddit.com, rxddit.com                                         |
| Bluesky   | Bluesky's public API, fxbsky.app                                 |
| YouTube   | YouTube's oEmbed API                                             |
| Alza      | fxalza.cz                                                        |

When none of them has the post, the bot stays silent rather than posting a link nobody asked
for, unless Instagram says why: age-restricted posts and limited accounts can't be seen without
logging in, and the bot replies with Instagram's reason, or says the post was deleted or is private. A service whose pictures or videos don't download is followed by the next one, for the media
only: the text comes from the first service that had it. That's how Bluesky videos get attached,
since Bluesky's API only has them as streams. Without fxbsky.app, they come as their thumbnail.
An Alza product comes as its name, price, price history, picture and fxalza.cz link. Other Alza pages get nothing.
A YouTube video comes as its channel, title and thumbnail, without the video itself: YouTube
blocks downloads from data-center servers like the bot's, and most videos are far over 50 MB.
That covers watch, youtu.be, Shorts, live and YouTube Music links, but not channels or playlists.
Threads isn't supported, because none of its fix-embed services currently work.

Pictures can be up to 8 MB and videos up to 50 MB, at most 4 per post and 60 MB together, and
bigger ones are left out. An embed that isn't ready 90 seconds after the link was posted is
dropped, and so are new links while 6 are already waiting. The bot only fetches from these
services and each platform's media hosts, over https, and only when the host resolves to public
addresses. It ignores messages from its own account, so on a linked personal account your own
links get no embed. Set `EMBED_POSTS=false` to turn this off. The services see which posts are
shared, but not who shared them.

`/feature <request>` saves a feature request as a GitHub issue labeled `feature-request`,
and replies with its link. Open requests get built in batches, see
[`.claude/skills/build-features`](.claude/skills/build-features/SKILL.md). The repo is public,
so the request and the sender's display name are public too. Phone numbers are masked and
GitHub mentions don't notify anyone. Each person can send one request every 5 minutes.
It needs `GITHUB_TOKEN`: a fine-grained token with only **Issues: read and write** on this repo,
from an account with write access to it, or GitHub drops the label.

After a deploy with new commits, the bot posts a short "What's new" summary to the groups in
`ALLOWED_GROUPS`, or the commit titles if the LLM is unavailable. It compares the deployed commit
with the one each group last heard about, so a restart posts nothing while that commit is the
same, and a group that missed a post gets it on the next start. The deployed commit is
`SOURCE_COMMIT` if it's set, and otherwise the newest commit on `master`. Our Coolify setup
doesn't pass `SOURCE_COMMIT` into the container, so there it's `master`: a restart of an older
image after new merges announces them early. With `ALLOWED_GROUPS` empty it announces nothing, so a linked personal
account never broadcasts to every group it's in. Set `ANNOUNCE_UPDATES=false` to turn these announcements off.

Every week the bot also tells the groups in `ALLOWED_GROUPS` when Shabbat begins, at Friday
candle lighting (18 minutes before sunset in Prague), and when it ends, at Saturday nightfall
(when the sun is 8.5° below the horizon). It only announces: everything keeps working during
Shabbat. Each announcement is posted once, and one that would be more than 30 minutes late,
for example after a deploy, is skipped. Set `ANNOUNCE_SHABBAT=false` to turn these off.

`/sticker` as a reply to an image adds it to the sticker pack all groups share, and the bot
replies with the new sticker. Tap it to install the pack. `/sticker 😺` gives the sticker an emoji;
without one, the vision model picks an emoji for the picture, falling back to 🙂 if it can't.
An image sent with `/sticker` as its caption works too. `/sticker` on its own shows the pack's link.

`/sticker list` sends a picture of the pack with each sticker's number. `/sticker remove 3 5`
removes stickers 3 and 5, and `/sticker emoji 3 😺` changes sticker 3's emoji. Both also work
without a number, as a reply to a sticker from the pack, from any version of it sent while the
bot was running.

Stickers are PNGs, because signal-cli sends a sticker with the type it sniffs from the file and
doesn't recognize WebP, and Signal Desktop squashes stickers without a type. Most are under
100 KiB, the size Desktop downloads without asking.

Signal sticker packs can't change, so each edit uploads the whole pack again as a new pack, and
it has to be installed again to get the new stickers. Signal allows about 20 uploads a day. The
REST API can't upload packs, so the bot does it itself, with the account credentials it reads
from signal-cli's data volume. It only knows images sent while it was running, and the ones it
sent itself since its last restart.

## How it works

Signal has no API for fetching chat history, so the bot **saves every group
message it receives** in a SQLite database (in the `bot-data` Docker volume) and
summarizes from there. As a result:

- it can only summarize messages sent **after** it joined the group,
- it has to keep running to keep collecting messages,
- pictures are described by the vision model (including text in screenshots), and those descriptions are saved with the messages and included in what gets summarized,
- deleted messages are removed from the database, and edited ones are updated,
- only the newest `HISTORY_LIMIT` messages per group are kept (default 5000).

It's a good idea to tell the group that a bot is storing their messages and
sending them to e-INFRA CZ: for summarization when someone asks, and each new
message as it arrives, photos included, to describe pictures and pick a reaction. See e-INFRA's
[data privacy notes](https://docs.cerit-sc.cz/en/docs/ai-as-a-service/ai-data-privacy).

```
Signal  <-->  signal-cli-rest-api (docker, json-rpc mode)  <-- websocket/HTTP -->  tldr_bot  -->  llm.ai.e-infra.cz
                                                                                      |
                                                                            SQLite, agent (its answers)  -->  e-INFRA, Exa, E2B, MCP servers, web pages
                                                                                      |
                                                                                   browser  -->  web pages
```

## Setup

You need Docker (or Podman with `podman compose`) and a phone number for the bot.

There are two ways to connect the bot to Signal:

- **A dedicated number (recommended).** The bot is its own group member and its replies come from "the bot".
- **Linking to your own account** as a secondary device. This is easier, but the bot's replies are sent as *you*. The bot also sees every group you're in, so set `ALLOWED_GROUPS`.

### 1. Configure

```sh
cp .env.example .env
$EDITOR .env          # set SIGNAL_NUMBER and LLM_API_KEY
```

To get an e-INFRA API key, open <https://chat.ai.e-infra.cz> and go to Settings → Account →
API keys. Generate an **API key** there, not the JWT token. You can check that the key and
model work:

```sh
curl https://llm.ai.e-infra.cz/v1/chat/completions \
  -H "Authorization: Bearer $LLM_API_KEY" -H 'Content-Type: application/json' \
  -d '{"model": "deepseek", "messages": [{"role": "user", "content": "Ahoj"}]}'
```

`LLM_MODEL` defaults to the `deepseek` alias. Other aliases include `kimi`, `glm` and `mini`
(see the [model list](https://docs.cerit-sc.cz/en/docs/ai-as-a-service/chat-ai)).
Use aliases rather than exact model names, because e-INFRA replaces the models behind them over time.

The bot can use any other OpenAI-compatible endpoint too: set `LLM_BASE_URL` to
the URL that `/chat/completions` gets appended to.

### 2. Start the Signal API container

```sh
docker compose up -d signal-api
```

The API has no authentication, so it isn't published on any host port. You reach it
on the container's IP instead, which only the host can see:

```sh
SIGNAL_API=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' \
  "$(docker compose ps -q signal-api)"):8080
curl "http://$SIGNAL_API/v1/about"
```

In the steps below, replace `localhost:8080` with that address. On a remote server, use an
SSH tunnel instead: `ssh -L 8080:<container-ip>:8080 you@server`. Then `localhost:8080`
works as written, on your own machine.

### 3a. Register a dedicated number

```sh
# Signal usually requires a captcha: solve https://signalcaptchas.org/registration/generate.html
# then copy the "signalcaptcha://..." link from "Open Signal".
curl -X POST -H 'Content-Type: application/json' \
  -d '{"captcha": "signalcaptcha://..."}' \
  'http://localhost:8080/v1/register/+420123456789'

# Enter the code you got by SMS:
curl -X POST 'http://localhost:8080/v1/register/+420123456789/verify/123456'
```

Then add that number to your group from a phone, the same way you'd add any member.

### 3b. Or link it to your existing account

Open <http://localhost:8080/v1/qrcodelink?device_name=tldr-bot> in a browser.
On your phone, go to Signal → Settings → Linked devices → **+** and scan the code.
The code expires after about a minute, so reload the page if scanning fails.

### 4. Start the bot

```sh
docker compose restart signal-api   # so it picks up the newly registered/linked account
docker compose up -d --build
docker compose logs -f bot
```

### Restricting the bot to certain groups

```sh
curl 'http://localhost:8080/v1/groups/+420123456789'
```

Copy the `id` values (`group.xxxx...`) into `ALLOWED_GROUPS`, separated by commas,
and run `docker compose up -d` again.

## Deploying on Coolify

1. Create the resource from this repo and set **Build Pack** to **Docker Compose**
   (Docker Compose location: `/docker-compose.yml`). Nixpacks won't work: it only
   builds the bot and leaves out the Signal API container.
2. Under **Environment Variables**, set `SIGNAL_NUMBER`, `LLM_API_KEY`, `DISCORD_TOKEN`,
   `CAT_GEN_API_KEY`, `GITHUB_TOKEN` and `EXA_API_KEY`. Optionally set `ASK_MODEL`. Optionally set `DISCORD_GUILD_ID` to register Discord commands in one server.
   Don't add a domain; these services use outbound connections.
   Don't add port mappings either. Coolify publishes them on all interfaces
   (it drops a `127.0.0.1:` prefix), which would expose the unauthenticated Signal API.
3. Deploy.
4. To link or register the account, find the Signal API container's IP on the server:

   ```sh
   docker ps --format '{{.Names}}' | grep signal-api
   docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}' <container-name>
   ```

   Coolify attaches the container to more than one network, so this can print several IPs.
   Any of them works.

   Then, from your own machine, run `ssh -L 8080:<container-ip>:8080 you@server` and follow
   step 3a or 3b above with `localhost:8080`.
5. Once the account is linked, use **Restart** in Coolify so the Signal API picks up the account.

All five services have healthchecks in `docker-compose.yml`, which Coolify shows as the app's status.
The Signal API is healthy when its `/v1/health` endpoint answers. The bot is healthy while it's
connected to the Signal API, so it shows as unhealthy until the account is linked.
The Discord bot becomes healthy once its gateway connection is ready, and the agent once it answers
on `/health`. The browser container is healthy when its API answers, which doesn't prove that Chromium can
start on that host, so ask the bot to open a website once after the first deploy.

For an existing Signal application, keep `/docker-compose.yml` as the Compose location,
load this updated definition, set `DISCORD_TOKEN` and `CAT_GEN_API_KEY`, and redeploy.
The existing Signal volumes keep the linked account and message history.

## Running without Docker

You still need `signal-cli-rest-api` running somewhere (step 1). Then:

```sh
uv sync
uv run --env-file .env python -m tldr_bot   # with SIGNAL_API_URL=http://localhost:8080 in .env
```

## Discord cat bot

The Discord bot runs in its own container alongside Signal and shares its cat API client. It has native slash commands:

- `/macka` — a random cat picture.
- `/mackagen` — generate a cat, with optional `prompt`, `model`, `layout` and `seed` fields.

Model choices are **Automatic**, **Cat diffusion v2**, **Cat diffusion (original)** and **Text-to-cat**.
Automatic picks text-to-cat when you enter a prompt, otherwise cat diffusion v2. Prompts can have
up to 500 characters. Layout choices are single, 2×2, 3×3, 4×4 and 5×5; grids require a
cat-diffusion model and no prompt. A seed from 0 to 4294967295 lets you repeat a generation;
leave it empty for a random seed. These are all the options exposed by the client API;
steps and guidance use its model defaults.

For example, `/mackagen layout:5x5 seed:42` generates 25 cats in one image, and
`/mackagen prompt:a ginger cat wearing a hat` uses text-to-cat.

1. Create an application in the [Discord Developer Portal](https://discord.com/developers/applications).
   On its **Bot** page, generate a token and set `DISCORD_TOKEN` in `.env`. Set `CAT_GEN_API_KEY` too.
2. Under **OAuth2 → URL Generator**, select the `bot` and `applications.commands` scopes and
   the **View Channels**, **Send Messages** and **Attach Files** permissions. Open the generated URL
   to invite the bot to your server. No privileged intents are needed.
3. Optionally set `DISCORD_GUILD_ID` to your server ID to register commands only there.
   Without it, commands register globally. To copy a server ID, enable **Developer Mode** in
   Discord's advanced settings, then right-click the server and choose **Copy Server ID**.
4. Start the bot:

   ```sh
   uv sync
   uv run --env-file .env python -m tldr_bot.discord_bot
   ```

   Or run both bots with Docker Compose, using the Signal configuration described above:

   ```sh
   docker compose up -d --build
   docker compose logs -f discord-bot
   ```

The bot registers slash commands on startup and uploads generated pictures as attachments.
The cat API must include the 4×4 and 5×5 layout update before those layouts work against it.

### Discord on Coolify

Use the existing Signal application with **Docker Compose** as its build pack,
**Base Directory** `/` and **Docker Compose Location** `/docker-compose.yml`.
Keep the Signal settings and add `DISCORD_TOKEN` and `CAT_GEN_API_KEY`; optionally set
`DISCORD_GUILD_ID` to register commands in one server. Leave domains and port mappings empty:
the bot connects to Discord over an outbound connection.

Deploy the application and check its logs for `Synced 2 Discord slash commands` and the Discord
gateway connection. The Compose healthcheck becomes healthy once Discord is ready, and detects
a lost connection or a stalled event loop. Invite the bot as described above before trying `/mackagen`.

## Tests

```sh
uv run pytest
cd agent && pnpm install && pnpm test && pnpm typecheck
```

To try the agent on its own, run `pnpm build && LLM_API_KEY=... node dist/server.js` in `agent/`
and `curl localhost:8787/ask -d '{"question": "..."}'`. For the browser, also run `node dist/browser/server.js`
and start the agent with `BROWSER_URL=http://localhost:8788`. The browser tests need Chromium, from
`pnpm exec playwright-core install --only-shell chromium`, and are skipped without it.

## Configuration

All options are environment variables. They're documented in [`.env.example`](.env.example).
