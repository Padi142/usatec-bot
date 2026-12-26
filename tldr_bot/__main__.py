import asyncio
import logging
import os
from pathlib import Path

from .ask import AgentClient
from .bot import TldrBot
from .cats import CatClient, CatGenClient
from .config import Config
from .courses import CourseClient, MuniCourseClient
from .embeds import EmbedClient
from .features import GitHubClient
from .health import heartbeat
from .kachna import KachnaClient
from .llm import LLMClient
from .signal_api import SignalClient
from .sticker_pack import StickerPackUploader, account_uuid
from .stickers import Stickers
from .store import MessageStore


async def main() -> None:
    cfg = Config.from_env()
    store = MessageStore(cfg.db_path, cfg.history_limit)
    signal = SignalClient(cfg.signal_api_url, cfg.signal_number)
    agent = AgentClient(cfg.agent_url) if cfg.agent_url else None
    llm = LLMClient(cfg.llm_base_url, cfg.llm_api_key, cfg.llm_timeout, on_use=agent.count if agent else None)
    cats = CatClient()
    cat_gen = CatGenClient(cfg.cat_gen_api_key) if cfg.cat_gen_api_key else None
    stickers = Stickers(signal)
    github = GitHubClient(cfg.github_token, cfg.github_repo)
    packs = StickerPackUploader(cfg.signal_cli_dir, cfg.signal_number) if cfg.signal_cli_dir else None
    embeds = EmbedClient() if cfg.embed_posts else None
    courses = CourseClient()
    muni_courses = MuniCourseClient()
    kachna = KachnaClient()
    own_uuid = account_uuid(Path(cfg.signal_cli_dir), cfg.signal_number) if cfg.signal_cli_dir else None
    if own_uuid is None and agent is not None:
        logging.getLogger(__name__).warning("The bot's account UUID is unknown, so it may not notice mentions")
    health = asyncio.create_task(heartbeat(signal))
    try:
        await TldrBot(
            cfg, store, signal, llm, cats, cat_gen, stickers, github, packs, embeds=embeds, courses=courses,
            muni_courses=muni_courses, agent=agent, kachna=kachna, own_uuid=own_uuid,
        ).run()
    finally:
        health.cancel()
        await signal.close()
        await llm.close()
        await cats.close()
        await stickers.close()
        if cat_gen:
            await cat_gen.close()
        await github.close()
        await courses.close()
        await muni_courses.close()
        await kachna.close()
        if packs:
            await packs.close()
        if embeds:
            await embeds.close()
        if agent:
            await agent.close()
        store.close()


if __name__ == "__main__":
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
