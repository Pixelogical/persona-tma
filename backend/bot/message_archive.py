"""Non-consuming middleware that archives Telegram updates into Persona DB."""
from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable, Dict

from aiogram import BaseMiddleware
from aiogram.types import Update

from assistant_tools.history import handle_archive_update

log = logging.getLogger("persona.archive")


class MessageArchiveMiddleware(BaseMiddleware):
    async def __call__(
        self,
        handler: Callable[[Update, Dict[str, Any]], Awaitable[Any]],
        event: Update,
        data: Dict[str, Any],
    ) -> Any:
        try:
            handle_archive_update(event)
        except Exception:  # never block normal message processing
            log.exception("message archiving failed for update %s", getattr(event, "update_id", "?"))
        return await handler(event, data)
