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

`/model` shows the current LLM model and the available ones with their live status.
`/model <slug>` changes the model for everyone and survives restarts; `/model default`
goes back to `LLM_MODEL`.

The bot also reacts to group messages by topic: 🐈 cats, 🐦 birds, 🍺 beer, 🚲 bicycles
and 🛏️ sleep. Most messages get no reaction. A decision model (`REACTION_MODEL`, by default
[`vllm-sr-d3-flash`](https://huggingface.co/vllm-sr/d3-flash)) decides this for every message,
so reactions have a small token cost.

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
message for `/tldr` summaries, and the decision model judges it together with the text.
d3-flash reads images itself, but e-INFRA's gateway drops them. Videos, GIFs and files aren't judged.

Stickers get reactions too, judged by the emoji their pack gives them and by their picture, which
the vision model describes like a photo: a 😴 sticker gets 🛏️, and a 🙂 sticker of a cat gets 🐈.
Animated stickers are described by their first frame. Each sticker is described once, until the
bot restarts. The bot downloads each sticker pack's manifest from Signal's CDN once, to read those
emojis, because signal-cli doesn't pass them on, and the sticker's picture from there too.

Rules apply to all groups and survive restarts. Direct messages only accept `/react`, and only
from someone who has already written in one of the bot's groups; everyone else is ignored. If the
bot is linked to your own account, use Note to Self for this.

`/prompt <prompt>` sends a prompt to the current chat model (the `/model` choice, or `LLM_MODEL`)
and replies with its answer. `/prompt glm-5.3 <prompt>` uses that model for one prompt. As with
`/ask`, the first word only counts as a model when `/model` lists one by that name. Each model works
on one request at a time, shared with `/tldr`.

Sent as a reply, `/prompt` and `/ask` also pass on the message they reply to: its text and, for a
picture, what the vision model read in it, up to 2000 characters together. The model is told it's context,
not instructions. Its sender's name isn't included. Mentions show a name, or `@someone`, never a
phone number.

`/ask <question>` researches a question on the web and replies with a short answer and its sources,
in the language of the question. `/ask glm-5.3 <question>` uses that model for one question. The
first word only counts as a model when `/model` lists one by that name, so `/ask python 3.15 changes?`
asks about Python with the default model, `ASK_MODEL` (by default the `agentic` alias). The model
has to support tool calling; one that doesn't gets a "can't use tools" reply. A small agent built on
the [AI SDK](https://ai-sdk.dev) answers it, in the `agent` container (see [`agent/`](agent/)), with
three tools: Exa web search (`EXA_API_KEY`), fetching a page's text, and running code in an
[E2B](https://e2b.dev) sandbox (`E2B_API_KEY`). Without `EXA_API_KEY` it can only read pages, and
the reply says so. Without `E2B_API_KEY` it can't run code.

Each question gets its own sandbox, started only when the model first runs code and killed when
the answer is ready. It runs Python, JavaScript or bash, has internet access so code can install
packages and download data, and has no keys. A run has 5 minutes, and the model sees at most 4000
characters of its output. The code goes to E2B.

When a question fails, the bot's error reply in the group comes with details from the agent: what
failed and what that usually means, the model's own error message, and a timeline of every model
call and tool run, with how long each took, how many tokens it used, and any tool errors. The
details leave out what the tools were given and which sites were fetched.

The agent gets only the question and the one message it replies to: no chat history, names or
other messages. Its container has only the LLM, Exa and E2B keys, and it isn't published on any
port. It only fetches URLs from the question, links written in the message it replies to (not
ones in a picture or a name), or its search results (and where they redirect), never links found
inside pages. The sandbox has the whole
internet, though, so a web page that tricks the model could get its code to send the question
elsewhere, and code from anyone in the group runs online from your E2B account. It only fetches http(s) pages on public addresses, checked at connect time and again on every redirect, and reads at most 2 MB of a page.
The bot researches one question at a time, questions can have up to 1000 characters, and an
answer has 10 minutes. It shares the per-model limit with `/tldr` and `/prompt`. The question goes
to e-INFRA, and its search terms to Exa.

Signal doesn't render Markdown, so the bot turns the Markdown in LLM output (`/tldr`, `/prompt`, `/ask`
and "What's new": bold, italic, strikethrough, `code`, code blocks, `||spoilers||`, headings,
bullets and links) into Signal's own text styles. Everything else is sent as written, so what
people typed is never restyled. Signal can't show LaTeX either, so `/prompt` and `/ask` tell the
model to write math as plain text, with equations as `code`.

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
Instagram, TikTok, Reddit, Bluesky and YouTube, up to 3 links per message. The platforms block bots, so
the bot asks public "fix embed" services instead, trying the next one when a service is down:

| Platform  | Services, in order                                              |
|-----------|-----------------------------------------------------------------|
| X         | [fxtwitter](https://github.com/FxEmbed/FxEmbed)'s API, vxtwitter's API |
| Instagram | eeinstagram.com, toinstagram.com (both [InstaFix](https://github.com/Wikidepia/InstaFix)) |
| TikTok    | tnktok.com ([fxTikTok](https://github.com/okdargy/fxTikTok))     |
| Reddit    | vxreddit.com, rxddit.com                                         |
| Bluesky   | Bluesky's public API, fxbsky.app                                 |
| YouTube   | YouTube's oEmbed API                                             |

When none of them has the post, the bot stays silent rather than posting a link nobody asked
for, unless Instagram says why: age-restricted posts and limited accounts can't be seen without
logging in, and the bot replies with Instagram's reason, or says the post was deleted or is private. A service whose pictures or videos don't download is followed by the next one, for the media
only: the text comes from the first service that had it. That's how Bluesky videos get attached,
since Bluesky's API only has them as streams. Without fxbsky.app, they come as their thumbnail.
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
                                                                            SQLite, agent (/ask)  -->  e-INFRA, Exa, E2B, web pages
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

All four services have healthchecks in `docker-compose.yml`, which Coolify shows as the app's status.
The Signal API is healthy when its `/v1/health` endpoint answers. The bot is healthy while it's
connected to the Signal API, so it shows as unhealthy until the account is linked.
The Discord bot becomes healthy once its gateway connection is ready, and the agent once it answers
on `/health`.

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
and `curl localhost:8787/ask -d '{"question": "..."}'`.

## Configuration

All options are environment variables. They're documented in [`.env.example`](.env.example).
