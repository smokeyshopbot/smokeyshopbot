"""Check current membership before interactive bot access; never cache a join forever."""

import asyncio
from types import SimpleNamespace
import logging
import time
import re

import database as db
from telegram import InlineKeyboardMarkup
from utils.button_styles import STYLE_PRIMARY, STYLE_SUCCESS, styled_button
from telegram.error import BadRequest, RetryAfter, TelegramError
from telegram.ext import ApplicationHandlerStop
from utils.channel_gate_settings import channel_gate_enabled, chat_member_is_joined, validate_channel_settings, required_chats
from utils.i18n import LANGUAGE_NAMES, normalize_lang, tr
from utils.update_context import timed

logger = logging.getLogger(__name__)
CALLBACK_PREFIX = "channel_gate:"


async def _require_private_chat(update):
    """Stop public-chat interactions before any private flow or database work.

    ChatMemberHandler processes membership events separately. Do not send or
    edit a group message, or DM a user merely because they joined a group.
    """
    if getattr(getattr(update, 'effective_chat', None), 'type', None) == 'private':
        return
    query = getattr(update, 'callback_query', None)
    if query:
        try:
            await query.answer()
        except TelegramError:
            pass  # An expired public button must still stop here.
    raise ApplicationHandlerStop


async def _language(update, saved_user, enabled):
    value = saved_user.get("language") or saved_user.get("language_code") or update.effective_user.language_code
    lang = normalize_lang(str(value or "en").replace("_", "-").split("-", 1)[0])
    return lang if lang in enabled else "en"


def _keyboard(settings, lang, enabled, unavailable=False):
    rows = []
    if not unavailable:
        for chat in settings.get('join_targets', []):
            label = (chat.get('button_text_es') if lang == 'es' else '') or chat.get('button_text')
            label = label or tr(lang, 'btn_join_channel' if chat.get('primary') else 'btn_join_chat')
            rows.append([styled_button(label, STYLE_SUCCESS, url=chat['join_url'])])
    rows.append([styled_button(tr(lang, "btn_retry_channel_check" if unavailable else "btn_check_channel_join"), STYLE_PRIMARY if unavailable else STYLE_SUCCESS, callback_data=CALLBACK_PREFIX + "check")])
    if len(enabled) > 1:
        rows.append([styled_button(LANGUAGE_NAMES[code], STYLE_PRIMARY, callback_data=CALLBACK_PREFIX + "language:" + code) for code in enabled])
    return InlineKeyboardMarkup(rows)


async def _show_prompt(update, context, text, markup=None):
    await _require_private_chat(update)
    query = update.callback_query
    if query and query.message:
        try:
            await query.edit_message_text(text, reply_markup=markup, parse_mode=None)
            return
        except BadRequest as error:
            if "message is not modified" in str(error).lower():
                return
            # Old/deleted messages may no longer be editable. Send a fresh prompt.
    if update.effective_message:
        await update.effective_message.reply_text(text, reply_markup=markup, parse_mode=None)
    else:
        await context.bot.send_message(update.effective_user.id, text, reply_markup=markup, parse_mode=None)


def _ttl(settings):
    try:
        return max(0, int(settings.get('required_channel_cache_seconds', 30)))
    except (TypeError, ValueError):
        return 30


def _cache_deadline(entry, ttl):
    # Shortening the setting must also shorten results already in memory.
    return min(entry[0], entry[2] + ttl) if len(entry) > 2 else entry[0]


def _cache_joined(cache, key, verified_at, ttl):
    if key not in cache and len(cache) >= 10000:
        cache.pop(next(iter(cache)), None)
    cache[key] = (verified_at + ttl, True, verified_at)


async def handle_membership_update(update, context):
    event = update.chat_member
    settings = await db.get_secret_settings()
    try:
        chats = required_chats(settings)
    except ValueError:
        return
    matches = [chat['chat_id'] for chat in chats if (
        chat['chat_id'] == str(event.chat.id) or
        chat['chat_id'].casefold() == '@' + str(event.chat.username or '').casefold())]
    if not matches:
        return
    cache = context.bot_data.setdefault('channel_membership_cache', {})
    uid = event.new_chat_member.user.id
    joined = chat_member_is_joined(event.new_chat_member)
    ttl = _ttl(settings) if channel_gate_enabled(settings.get('required_channel_enabled')) else 0
    verified_at = None
    if joined and ttl and not chat_member_is_joined(event.old_chat_member):
        age = time.time() - event.date.timestamp()
        if 0 <= age < min(ttl, 10):
            # A fresh Telegram join event is already positive verification.
            # Don't renew access from a replayed/queued event or reset its age.
            verified_at = time.monotonic() - age
    for channel in matches:
        key = (channel, uid)
        cache.pop(key, None)
        if verified_at is not None:
            _cache_joined(cache, key, verified_at, ttl)
        # A newer membership event must not be overwritten by an older RPC.
        task = context.bot_data.get('channel_membership_inflight', {}).get(key)
        if task and not task.done():
            context.bot_data.setdefault('channel_membership_revisions', {})[key] = (
                time.monotonic_ns(), joined)
    # A leave always clears access for that chat, even during a live lookup.


async def _check_membership(context, settings, user_id, force=False, refresh=False):
    cache = context.bot_data.setdefault('channel_membership_cache', {})
    key = (settings['required_channel_id'], user_id)
    cached = cache.get(key)
    ttl = _ttl(settings)
    current = time.monotonic()
    if not force and ttl and cached and _cache_deadline(cached, ttl) > current:
        return True
    if not refresh:
        cache.pop(key, None)
    if context.bot_data.get("channel_membership_retry_until", 0) > time.monotonic():
        return None
    inflight = context.bot_data.setdefault('channel_membership_inflight', {})
    task = inflight.get(key)
    if task is None:
        revisions = context.bot_data.setdefault('channel_membership_revisions', {})
        task = asyncio.create_task(_fetch_membership(context, settings, key, revisions.get(key)))
        inflight[key] = task

        def done(finished):
            if inflight.get(key) is finished:
                inflight.pop(key, None)
                revisions.pop(key, None)
            if not finished.cancelled():
                finished.exception()
        task.add_done_callback(done)
    # A tap can share the background refresh even if the old result just expired.
    # Cancelling one waiter must not cancel the shared Telegram request.
    return await asyncio.shield(task)


async def _fetch_membership(context, settings, key, revision):
    channel, user_id = key
    cache = context.bot_data['channel_membership_cache']
    revisions = context.bot_data['channel_membership_revisions']
    channel_id = channel
    if channel_id.startswith("-"):
        channel_id = int(channel_id)
    try:
        loop = asyncio.get_running_loop()
        guard = context.bot_data.get('channel_membership_semaphore')
        if guard is None or guard[0] is not loop:
            guard = (loop, asyncio.Semaphore(4))
            context.bot_data['channel_membership_semaphore'] = guard
        async with guard[1]:
            if context.bot_data.get('channel_membership_retry_until', 0) > time.monotonic():
                return None
            member = await context.bot.get_chat_member(
                chat_id=channel_id, user_id=user_id,
                read_timeout=3, connect_timeout=3, write_timeout=3, pool_timeout=3,
            )
        joined = chat_member_is_joined(member)
        if revisions.get(key) != revision:
            # Trust the newer signed membership event, not the old RPC result.
            return bool(revisions.get(key, (None, False))[1])
        if not joined:
            cache.pop(key, None)
        ttl = _ttl(settings)
        if joined and ttl:
            _cache_joined(cache, key, time.monotonic(), ttl)
        return joined
    except RetryAfter as error:
        delay = error.retry_after
        seconds = delay.total_seconds() if hasattr(delay, "total_seconds") else float(delay)
        context.bot_data["channel_membership_retry_until"] = time.monotonic() + seconds + 1
        logger.warning("Channel membership checks temporarily rate limited by Telegram.")
    except TelegramError as error:
        logger.warning("Channel membership check failed (%s). Check channel ID and bot admin access.", type(error).__name__)
    return None


async def refresh_recent_memberships(context):
    raw = await db.get_secret_settings()
    ttl = _ttl(raw)
    # Longer settings are on-demand: do not poll an idle user just to renew access.
    if not channel_gate_enabled(raw.get('required_channel_enabled')) or not 0 < ttl <= 60:
        return
    try:
        chats = required_chats(raw)
    except ValueError:
        return
    settings_by_id = {chat['chat_id']: {'required_channel_id': chat['chat_id'],
        'required_channel_cache_seconds': raw.get('required_channel_cache_seconds', 30)} for chat in chats}
    cache = context.bot_data.setdefault('channel_membership_cache', {})
    recent = context.bot_data.setdefault('channel_membership_recent', {})
    current = time.monotonic()
    for key, last_seen in list(recent.items()):
        if last_seen < current - 300 or key[0] not in settings_by_id:
            recent.pop(key, None)
            cache.pop(key, None)
    ahead = min(10, max(0.5, _ttl(raw) / 3))
    due = sorted([(key, value) for key, value in cache.items() if key in recent and _cache_deadline(value, ttl) <= current + ahead],
                 key=lambda row: _cache_deadline(row[1], ttl))[:4]
    # At most two background requests at once, leaving room for incoming taps
    # in the same four-slot Telegram membership pool.
    for start in range(0, len(due), 2):
        if context.bot_data.get('channel_membership_retry_until', 0) > time.monotonic():
            break
        await asyncio.gather(*(_check_membership(context, settings_by_id[key[0]], key[1], force=True, refresh=True)
                               for key, _ in due[start:start + 2]))


async def start_membership_cache_refresh(application):
    task = application.bot_data.get('channel_membership_refresh_task')
    if task is not None and not task.done():
        return
    context = SimpleNamespace(bot=application.bot, bot_data=application.bot_data)
    async def worker():
        while True:
            try:
                await refresh_recent_memberships(context)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                logger.warning('Background membership refresh failed (%s).', type(error).__name__)
            await asyncio.sleep(1)
    application.bot_data['channel_membership_refresh_task'] = asyncio.create_task(worker())


@timed('membership_checks')
async def _check_required_chats(context, raw_settings, user_id, force):
    chats = required_chats(raw_settings)
    checks = await asyncio.gather(*(_check_membership(context, {
        'required_channel_id': chat['chat_id'],
        'required_channel_cache_seconds': raw_settings.get('required_channel_cache_seconds', 30)},
        user_id, force=force) for chat in chats))
    return chats, checks


async def require_channel_membership(update, context):
    await _require_private_chat(update)
    user = update.effective_user
    if not user or user.is_bot:
        return
    # This informational command must work even before the user has joined.
    text = str(getattr(getattr(update, 'message', None), 'text', '') or '')
    if re.fullmatch(r'/group(?:@\w+)?(?:\s.*)?', text.strip(), flags=re.IGNORECASE):
        return
    raw_settings = await db.get_secret_settings()
    message = getattr(update, 'message', None)
    match = re.match(r'^/start(?:@\w+)?\s+product_([a-fA-F0-9]{24})\s*$', str(getattr(message, 'text', '') or ''))
    if match:
        context.user_data['pending_product_link'] = match.group(1).lower()
    poll_link = re.match(r'^/start(?:@\w+)?\s+poll_([A-F0-9]{12})\s*$', str(getattr(message, 'text', '') or ''))
    if poll_link:
        context.user_data['pending_poll_link'] = poll_link.group(1)
    if not channel_gate_enabled(raw_settings.get("required_channel_enabled")):
        return
    saved_user = await db.upsert_user(user.id, user.username or "")
    query = update.callback_query
    data = str(query.data or "") if query else ""
    language_choice = None
    if data.startswith(CALLBACK_PREFIX + "language:"):
        language_choice = data[len(CALLBACK_PREFIX + "language:"):]
    elif data.startswith("lang:"):
        language_choice = data[len("lang:"):]
    # Already joined shoppers do not need language settings just to pass the
    # gate. Load them here only for explicit language changes or a gate prompt.
    enabled = await db.get_enabled_languages() if language_choice is not None or saved_user.get("blocked") else None
    lang = await _language(update, saved_user, enabled) if enabled is not None else None
    if enabled is not None and language_choice in enabled:
        lang = await db.set_user_language(user.id, language_choice)
    if saved_user.get("blocked"):
        if query:
            await query.answer(tr(lang, "blocked"), show_alert=True)
        await _show_prompt(update, context, tr(lang, "blocked"))
        raise ApplicationHandlerStop
    try:
        chats, checks = await _check_required_chats(context, raw_settings, user.id, data == CALLBACK_PREFIX + 'check')
        settings = {'join_targets': [chat for chat, checked in zip(chats, checks) if checked is not True]}
        joined = True if all(checked is True for checked in checks) else None if None in checks else False
        recent = context.bot_data.setdefault('channel_membership_recent', {})
        for chat, checked in zip(chats, checks):
            if checked is True:
                key = (chat['chat_id'], user.id)
                if len(recent) >= 10000 and key not in recent:
                    recent.pop(next(iter(recent)), None)
                recent[key] = time.monotonic()
    except ValueError:
        logger.error("Required join settings are invalid. Correct them in WebAdmin Secret Settings.")
        settings = {}
        joined = None
    if joined is True:
        # No prompt or persistent exemption. Cached verification expires or is invalidated.
        return
    if enabled is None:
        enabled = await db.get_enabled_languages()
        lang = await _language(update, saved_user, enabled)
    if query:
        product_link = re.fullmatch(r'(?:product_id|favorite_buy_id|favorite_product_id):([a-fA-F0-9]{24})', data)
        if product_link:
            context.user_data['pending_product_link'] = product_link.group(1).lower()
    unavailable = joined is None
    multi = bool(raw_settings.get('required_join_chats'))
    key = ("join_chats_check_unavailable" if unavailable else "join_chats_required") if multi else (
        "channel_check_unavailable" if unavailable else "channel_join_required")
    if query:
        alert_key = key if unavailable else "join_chats_not_joined" if multi else "channel_not_joined"
        await query.answer(tr(lang, alert_key), show_alert=True)
    await _show_prompt(update, context, tr(lang, key), _keyboard(settings, lang, enabled, unavailable))
    raise ApplicationHandlerStop


async def handle_channel_gate_action(update, context):
    """Runs only after the membership and maintenance guards have allowed access."""
    await _require_private_chat(update)
    query = update.callback_query
    enabled = await db.get_enabled_languages()
    data = str(query.data or "")
    if data.startswith(CALLBACK_PREFIX + "language:"):
        code = data[len(CALLBACK_PREFIX + "language:"):]
        if code in enabled:
            await db.set_user_language(query.from_user.id, code)
    saved_user = await db.upsert_user(query.from_user.id, query.from_user.username or "")
    lang = await _language(update, saved_user, enabled)
    await query.answer(tr(lang, "channel_join_verified"))
    await _show_home(update, context)


async def _show_home(update, context):
    # Lazy import keeps the guard independent of the shop/payment modules.
    from handlers.user import show_start
    await show_start(update, context)
