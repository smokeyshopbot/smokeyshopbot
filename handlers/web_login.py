"""Approve an expiring browser challenge using a verified private Telegram update."""
import hmac
import re
import secrets
from time import monotonic
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from pymongo import ReturnDocument
from telegram import InlineKeyboardMarkup
from utils.button_styles import STYLE_PRIMARY, styled_button
from telegram.ext import ApplicationHandlerStop

import database as db
from utils.web_login import CHALLENGE, TICKET, TOKEN, CODE, LIFETIME_MINUTES, MAX_ATTEMPTS, digest, proof

COMMAND = re.compile(r'(?i)^\s*/(?:weblogin(?:@[a-z0-9_]+)?(?:\s|$)|start(?:@[a-z0-9_]+)?\s+weblogin_[a-z0-9_-]{32}\s*$)')

NUMERIC_REPLY = re.compile(r'\A\s*[0-9]{1,20}\s*\Z')
WAITING_KEY = 'website_login_waiting'


async def handle(update, context):
    message, user, chat = update.message, update.effective_user, update.effective_chat
    if not message or not user or user.is_bot or not chat or chat.type != 'private':
        return
    text = (message.text or '').strip()
    state = context.user_data
    if NUMERIC_REPLY.fullmatch(text):
        waiting = state.get(WAITING_KEY)
        if not waiting or waiting['until'] <= monotonic():
            state.pop(WAITING_KEY, None)
            return
        await _process(message, user, context.bot.token, state, code=text)
        raise ApplicationHandlerStop
    if not COMMAND.match(text):
        return
    parts = text.split()
    command, _, addressed_to = parts[0].partition('@')
    if addressed_to and addressed_to.casefold() != context.bot.username.casefold():
        return
    state.pop(WAITING_KEY, None)
    await _process(message, user, context.bot.token, state, command=command.lower(), args=parts[1:])
    raise ApplicationHandlerStop


async def _process(message, user, bot_token, state, *, command=None, args=(), code=None):
    store = db.get_db()
    profile = await store.users.find_one({'user_id': user.id}, {'blocked': 1, 'language': 1}) or {}
    es = (profile.get('language') or (user.language_code or '').split('-')[0]) == 'es'

    async def reply(en, spanish, **kwargs):
        await message.reply_text(spanish if es else en, **kwargs)

    if profile.get('blocked'):
        state.pop(WAITING_KEY, None)
        await reply('Your account is blocked. Contact support.', 'Tu cuenta está bloqueada. Contacta con soporte.')
        return
    settings = await db.get_secret_settings()
    origin = str(settings.get('customer_site_url') or '').rstrip('/')
    parsed = urlsplit(origin)
    if settings.get('customer_site_enabled') != '1' or parsed.scheme != 'https' or not parsed.netloc:
        state.pop(WAITING_KEY, None)
        await reply('Website sign-in is unavailable.', 'El inicio de sesión web no está disponible.')
        return
    now = datetime.now(timezone.utc)
    records = store.customer_auth_challenges
    pending = {'kind': CHALLENGE, 'status': 'pending', 'expires_at': {'$gt': now},
               'attempts': {'$lt': MAX_ATTEMPTS}}
    expired = ('No active website sign-in. Open the shop and choose Connect with Telegram, or send /weblogin for a new link.',
               'No hay un inicio de sesión activo. Abre la tienda y elige Conectar con Telegram o envía /weblogin para obtener un enlace nuevo.')
    instructions = ('Enter the 4-digit code shown on the shop website. Reply with just the four digits. Never enter a code sent by someone else.',
                    'Escribe el código de 4 dígitos que ves en la tienda. Responde solo con los cuatro dígitos. No uses códigos enviados por otras personas.')

    def wait_for(query, minutes=LIFETIME_MINUTES):
        state[WAITING_KEY] = {'query': query, 'until': monotonic() + minutes * 60}

    if command == '/start':
        raw = args[0][len('weblogin_'):] if len(args) == 1 and args[0].startswith('weblogin_') else ''
        if not TOKEN.fullmatch(raw):
            await reply(*expired)
            return
        row = await records.find_one_and_update({**pending, '_id': digest(raw),
            '$or': [{'telegram_id': {'$exists': False}}, {'telegram_id': user.id}]},
            {'$set': {'telegram_id': user.id, 'paired_at': now}}, return_document=ReturnDocument.AFTER)
        if row:
            wait_for({'_id': row['_id']})
        await reply(*(instructions if row else expired))
        return
    if command == '/weblogin':
        active = await records.find_one({**pending, 'telegram_id': user.id}, {'_id': 1},
                                        sort=[('paired_at', -1), ('_id', -1)])
        if active:
            wait_for({'_id': active['_id']})
            await reply(*instructions)
            return
        # Keep repeated commands from writing unlimited tickets. The link itself
        # is single use and is never sufficient to sign in.
        interval = int(now.timestamp()) // 300
        limit = await store.customer_auth_limits.find_one_and_update(
            {'_id': f'web-login-ticket:{user.id}:{interval}'},
            {'$inc': {'count': 1}, '$setOnInsert': {'expires_at': now + timedelta(minutes=10)}},
            upsert=True, return_document=ReturnDocument.AFTER)
        if limit['count'] > 6:
            await reply('Too many requests. Please try again in a few minutes.', 'Demasiadas solicitudes. Inténtalo en unos minutos.')
            return
        ticket = secrets.token_urlsafe(24)
        ticket_id = digest(ticket)
        await records.insert_one({'_id': ticket_id, 'kind': TICKET, 'telegram_id': user.id,
            'expires_at': now + timedelta(minutes=LIFETIME_MINUTES)})
        # The user has five minutes to open the link and then five to use the
        # browser code. MongoDB still enforces the exact expiry on each record.
        wait_for({'telegram_ticket_id': ticket_id}, LIFETIME_MINUTES * 2)
        url = origin + '/shop/auth/telegram/from-bot?ticket=' + ticket
        button = 'Abrir la tienda' if es else 'Open shop'
        await reply('Enter the 4-digit code here. If you don’t have it yet, tap Open shop, then Show my code. Reply with just the four digits.',
                    'Escribe aquí el código de 4 dígitos. Si aún no lo tienes, pulsa Abrir la tienda y luego Mostrar mi código. Responde solo con los cuatro dígitos.',
                    reply_markup=InlineKeyboardMarkup([[styled_button(button, STYLE_PRIMARY, url=url)]]))
        return
    if not CODE.fullmatch(code or ''):
        await reply('Enter exactly four digits, as shown on the website.',
                    'Escribe exactamente los cuatro dígitos que ves en la web.')
        return
    query = state[WAITING_KEY]['query']
    condition = {**pending, 'telegram_id': user.id, **query}
    row = await records.find_one(condition)
    if not row:
        ticket_id = query.get('telegram_ticket_id')
        if ticket_id and await records.find_one(
                {'_id': ticket_id, 'kind': TICKET, 'telegram_id': user.id, 'expires_at': {'$gt': now}}, {'_id': 1}):
            await reply('Tap Open shop and Show my code first, then enter the four digits here.',
                        'Pulsa Abrir la tienda y Mostrar mi código primero y luego escribe aquí los cuatro dígitos.')
            return
        state.pop(WAITING_KEY, None)
        await reply(*expired)
        return
    condition['_id'] = row['_id']
    # The current Telegram account comes from the private update, never from user input.
    if hmac.compare_digest(proof(bot_token, row['_id'], code), row['code_hash']):
        state.pop(WAITING_KEY, None)
        result = await records.update_one(condition, {'$set': {'status': 'approved', 'approved_at': now, 'telegram_username': user.username or ''},
                                                       '$unset': {'code_hash': ''}})
        if result.modified_count:
            await reply('Approved. Return to your browser to finish signing in.',
                        'Inicio aprobado. Vuelve al navegador para terminar de iniciar sesión.')
        else:
            await reply(*expired)
    else:
        checked = await records.find_one_and_update(condition, {'$inc': {'attempts': 1}}, return_document=ReturnDocument.AFTER)
        if checked and checked['attempts'] < MAX_ATTEMPTS:
            await reply('Incorrect code. Check the code in your browser and try again.',
                        'Código incorrecto. Comprueba el código en tu navegador e inténtalo de nuevo.')
        else:
            state.pop(WAITING_KEY, None)
            await reply('Incorrect or expired code. Start a new sign-in on the website.',
                        'Código incorrecto o caducado. Inicia una nueva sesión en la web.')
