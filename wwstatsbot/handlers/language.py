"""/lang — read or set the language this chat is answered in.

The setting is `chat_data["lang"]` (see handlers/common.py), so it needs no table, is
per-chat, and rides along in Redis persistence. Resolution itself — private chats falling back
to the user's Telegram language, groups never doing so — is `i18n.resolve_lang`, and runs once
per update in `common.set_update_language`; this module only edits the stored choice.
"""

import html

import structlog
from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import ContextTypes
from unidecode import unidecode

from wwstatsbot import i18n
from wwstatsbot.handlers import common
from wwstatsbot.handlers.common import is_admin_user, is_chat_admin
from wwstatsbot.handlers.gamesession import _addressed_to_us
from wwstatsbot.render import templates as t

logger = structlog.get_logger(__name__)

_GROUP_CHATS = ("group", "supergroup")

# Each language in its own tongue: somebody who cannot read the current one must still be able
# to find theirs. These are names, not prose, so they are not templates.
_NAMES = {"en": "English", "fa": "فارسی"}

# Words that clear the setting rather than choose a language.
_CLEAR = ("auto", "reset", "default")


def _choices():
    return html.escape("|".join(i18n.SUPPORTED_LANGS))


async def lang_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """`/lang [<code>|auto]` — show, set or clear this chat's language.

    In a group it answers only when addressed (`/lang@wwstatsbot`): the word is short enough
    that another bot in the room may own it, and an admin typing it for that bot must not be
    changing ours. A private chat is the user's own, so anyone may set it there.
    """
    message = update.message
    chat = message.chat
    user = message.from_user
    if chat.type in _GROUP_CHATS and not _addressed_to_us(message, context.bot.username):
        return

    args = context.args
    logger.info("command", command="lang", user_id=user.id, user=unidecode(user.first_name), args=args)

    if not args:
        shown = _NAMES[i18n.current_lang()]
        await message.reply_text(t.LANG_STATE.format(language=shown, choices=_choices()), parse_mode=ParseMode.HTML)
        return

    wanted = args[0].lower()
    clearing = wanted in _CLEAR
    lang = None if clearing else i18n.normalise_lang(wanted)
    if not clearing and lang is None:
        await message.reply_text(t.LANG_UNKNOWN.format(choices=_choices()), parse_mode=ParseMode.HTML)
        return

    # Asked only once a real change is on the table, as /gm and /welcome do, so reading the
    # state costs nobody an API call.
    if chat.type in _GROUP_CHATS and not (
        await is_chat_admin(context, chat.id, user.id) or await is_admin_user(user.id)
    ):
        await message.reply_text(t.LANG_ADMINS_ONLY, parse_mode=ParseMode.HTML)
        return

    if clearing:
        context.chat_data.pop(common.LANG_KEY, None)
    else:
        context.chat_data[common.LANG_KEY] = lang
    logger.info("language_set", chat_id=chat.id, user_id=user.id, lang=lang)

    # Confirm in the language just chosen: the update was resolved before the change, and
    # answering a switch to Persian in English would read as though it had not taken.
    i18n.set_current_lang(
        i18n.resolve_lang(
            chat_type=chat.type,
            stored_lang=common.stored_lang(context.chat_data),
            telegram_lang=getattr(user, "language_code", None),
        )
    )
    template = t.LANG_CLEARED if clearing else t.LANG_SET
    await message.reply_text(template.format(language=_NAMES[i18n.current_lang()]), parse_mode=ParseMode.HTML)
