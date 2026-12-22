"""Bounded parallel users, with ordered processing for each user's state."""
import asyncio
import inspect
import time
import logging
from functools import wraps

from telegram.error import TelegramError
from telegram.ext import BaseUpdateProcessor

logger = logging.getLogger(__name__)

SHOP_SLOW_SECONDS = .75
BROWSING_ACTIONS = {"shop", "product"}
NAVIGATION_ACTIONS = {
    "shop", "wallet", "loadwallet", "orders", "replacements", "favorites", "favorites_edit",
    "report", "api", "commands", "language", "support", "back", "search",
}
CALLBACK_ACTIONS = {
    "search": "search", "api_catalog": "api_catalog", "wallethistory": "wallet_history",
    "wallet_currency": "wallet_method", "lang": "language_choice", "channel_gate": "membership",
    "pay": "payment", "report": "report", "stock_watch": "stock_watch", "api": "api_action",
}


def interaction_action(update):
    """Low-cardinality labels for diagnostics; never log callback contents."""
    data = getattr(getattr(update, 'callback_query', None), 'data', None)
    if isinstance(data, str):
        prefix, _, value = data.partition(':')
        if prefix == 'nav':
            action = value.partition(':')[0]
            return action if action in NAVIGATION_ACTIONS else 'navigation'
        if data.startswith(('product:', 'product_id:', 'favorite_buy:', 'favorite_buy_id:',
                            'favorite_product:', 'favorite_product_id:')):
            return 'product'
        return CALLBACK_ACTIONS.get(prefix)
    message = getattr(getattr(update, 'message', None), 'text', None)
    command = (message or '').lstrip().split(maxsplit=1)
    if command and command[0].split('@', 1)[0].casefold() == '/shop':
        return 'shop'
    return None


async def _acknowledge_navigation(query):
    try:
        await asyncio.wait_for(query.answer(), timeout=2)
    except (TelegramError, TimeoutError) as error:
        # The spinner is cosmetic. A slow or expired acknowledgement must
        # never prevent the actual screen from being sent.
        logger.debug("Navigation acknowledgement failed (%s).", type(error).__name__)


def schedule_navigation_ack(update, context):
    context.application.create_task(_acknowledge_navigation(update.callback_query), update=update)


def with_navigation_ack(handler):
    """Clear the spinner alongside a screen render, after the access guards."""
    @wraps(handler)
    async def callback(update, context):
        schedule_navigation_ack(update, context)
        return await handler(update, context)
    return callback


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
            action = interaction_action(update) if waited >= SHOP_SLOW_SECONDS else None
            if action in BROWSING_ACTIONS or waited > 1:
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
