import asyncio
import logging
from typing import Optional

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.types import BotCommand

from config import settings

log = logging.getLogger("persona.bot")

bot: Optional[Bot] = None
dp = Dispatcher()
_locks: dict = {}  # playlist_id -> asyncio.Lock, prevents double playback
main_loop = None  # the app's event loop, captured in setup_bot()


def get_bot() -> Bot:
    if bot is None:
        raise RuntimeError("Bot is not initialised yet")
    return bot


def playlist_lock(playlist_id: int) -> asyncio.Lock:
    if playlist_id not in _locks:
        _locks[playlist_id] = asyncio.Lock()
    return _locks[playlist_id]


def build_bot() -> Bot:
    global bot
    kwargs = {
        "token": settings.bot_token,
        "default": DefaultBotProperties(parse_mode=ParseMode.HTML),
    }
    if settings.proxy:
        log.info("Using proxy: %s", settings.proxy.split("@")[-1])
        kwargs["session"] = AiohttpSession(proxy=settings.proxy)
    _bot = Bot(**kwargs)
    bot = _bot
    return _bot


async def setup_bot() -> None:
    import asyncio

    from bot.group_commands import log_startup_status, router as group_commands_router
    from bot.group_commands.topic_edit_router import router as topic_edit_router
    from bot.handlers import router

    global main_loop
    main_loop = asyncio.get_running_loop()

    _bot = build_bot()

    # Observe every Telegram update to archive messages and pin events without
    # consuming the update, so existing handlers continue to work unchanged.
    try:
        from bot.message_archive import MessageArchiveMiddleware

        dp.update.outer_middleware(MessageArchiveMiddleware())
    except Exception as exc:  # pragma: no cover
        log.warning("message archive middleware registration failed: %s", exc)

    # Reply-to-topic edits must run before the general assistant so "change the
    # topic" updates the replied message instead of creating a new topic.
    dp.include_router(topic_edit_router)
    # Group commands must be matched before the legacy handlers so a triggered
    # reply to a song is treated as a command, not as a rating/hashtag message.
    dp.include_router(group_commands_router)
    dp.include_router(router)
    log_startup_status()
    try:
        me = await _bot.get_me()  # cache bot identity (username is used for deep links)
        if me is not None and getattr(me, "username", None) and not settings.bot_username:
            settings.bot_username = me.username
        await _bot.set_my_commands(
            [
                BotCommand(command="start", description="Start PersonaBot"),
                BotCommand(command="chart", description="Open the music chart"),
            ]
        )
    except Exception as exc:  # non fatal
        log.warning("set_my_commands failed: %s", exc)
