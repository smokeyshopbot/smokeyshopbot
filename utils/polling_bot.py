"""Track polling outages without changing python-telegram-bot's retry loop."""

import logging
import time

from telegram.error import NetworkError

from utils.premium_emoji_bot import PremiumEmojiBot

logger = logging.getLogger(__name__)
POLL_WARNING_INTERVAL = 60.0
_GATEWAY_MESSAGES = {"bad gateway", "service unavailable", "gateway timeout"}


class RetryingPollingError(NetworkError):
    """A getUpdates network failure already reported by the polling monitor."""


class PollingBot(PremiumEmojiBot):
    __slots__ = ("_first_poll_failure", "_last_poll_warning", "_poll_failure_count")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._first_poll_failure = None
        self._last_poll_warning = 0.0
        self._poll_failure_count = 0

    async def get_updates(self, *args, **kwargs):
        try:
            updates = await super().get_updates(*args, **kwargs)
        except NetworkError as error:
            if type(error) is not NetworkError:
                # BadRequest and TimedOut are NetworkError subclasses in PTB.
                # Let the SDK continue handling those separately.
                raise
            self._report_poll_failure(error)
            # Never return an empty batch on failure: the updater must keep
            # its own retry backoff and preserve the current update offset.
            raise RetryingPollingError("Telegram getUpdates network failure") from error
        if self._first_poll_failure is not None:
            logger.info("Telegram polling recovered after %.1fs (%d failed requests).",
                        time.monotonic() - self._first_poll_failure, self._poll_failure_count)
            self._first_poll_failure = None
            self._poll_failure_count = 0
        return updates

    def _report_poll_failure(self, error):
        now = time.monotonic()
        self._poll_failure_count += 1
        if self._first_poll_failure is None:
            self._first_poll_failure = self._last_poll_warning = now
            # Only log fixed labels. HTTP exception strings can contain URLs.
            message = str(error).strip().casefold()
            reason = message if message in _GATEWAY_MESSAGES else "network error"
            logger.warning("Telegram polling interrupted (%s); retrying automatically.", reason)
        elif now - self._last_poll_warning >= POLL_WARNING_INTERVAL:
            self._last_poll_warning = now
            logger.warning("Telegram polling still unavailable after %.1fs (%d failed requests); retrying.",
                           now - self._first_poll_failure, self._poll_failure_count)
