"""Bounded parallel users, with ordered processing for each user's state."""
import asyncio
import inspect
import time
import logging

logger = logging.getLogger(__name__)
from telegram.ext import BaseUpdateProcessor

SHOP_SLOW_SECONDS = .75


def shopping_action(update):
    """Low-cardinality labels for diagnostics; never log callback contents."""
    data = getattr(getattr(update, 'callback_query', None), 'data', None)
    if isinstance(data, str):
        if data == 'nav:shop':
            return 'shop'
        if data.startswith(('product:', 'product_id:', 'favorite_buy:', 'favorite_buy_id:',
                            'favorite_product:', 'favorite_product_id:')):
            return 'product'
    message = getattr(getattr(update, 'message', None), 'text', None)
    command = (message or '').lstrip().split(maxsplit=1)
    if command and command[0].split('@', 1)[0].casefold() == '/shop':
        return 'shop'
    return None


class OrderedUserProcessor(BaseUpdateProcessor):
    def __init__(self, maximum=8):
        super().__init__(maximum)
        self.locks = [asyncio.Lock() for _ in range(1024)]

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def do_process_update(self, update, coroutine):
        member = getattr(update, 'chat_member', None)
        user = member.new_chat_member.user if member else getattr(update, 'effective_user', None)
        key = int(user.id) if user else 0
        started = False
        queued_at = time.monotonic()
        try:
            async with self.locks[key % len(self.locks)]:
                started = True
                waited = time.monotonic() - queued_at
                action = shopping_action(update) if waited >= SHOP_SLOW_SECONDS else None
                if action or waited > 1:
                    logger.warning("Bot update %s (%s) waited %.2fs for a previous action to finish.",
                                   getattr(update, "update_id", None), action or 'other', waited)
                await coroutine
        finally:
            if not started and inspect.iscoroutine(coroutine):
                coroutine.close()
