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
        self._users = {}

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def process_update(self, update, coroutine):
        # With the pinned PTB 21.5 dispatcher, take the per-user FIFO lock
        # before the superclass takes a global slot. A queued tap consumes no
        # slot while that user's previous action is still running.
        member = getattr(update, 'chat_member', None)
        user = member.new_chat_member.user if member else getattr(update, 'effective_user', None)
        key = int(user.id) if user else None
        entry = self._users.get(key)
        if entry is None:
            entry = [asyncio.Lock(), 0]
            self._users[key] = entry
        entry[1] += 1
        started = False
        queued_at = time.monotonic()
        async def run():
            nonlocal started
            started = True
            waited = time.monotonic() - queued_at
            action = shopping_action(update) if waited >= SHOP_SLOW_SECONDS else None
            if action or waited > 1:
                logger.warning("Bot update %s (%s) waited %.2fs for a processing slot.",
                               getattr(update, "update_id", None), action or 'other', waited)
            await coroutine
        wrapped = run()
        try:
            async with entry[0]:
                await super().process_update(update, wrapped)
        finally:
            entry[1] -= 1
            if not entry[1]:
                self._users.pop(key, None)
            if not started:
                wrapped.close()
                if inspect.iscoroutine(coroutine):
                    coroutine.close()

    async def do_process_update(self, update, coroutine):
        await coroutine
