"""The stand-in achievement manager: /gs, /role, /rm, /love, /gsend and the Stop button.

Runs a game's roster when the real achievement manager is offline — tracking who is
playing, what they have revealed, who is whose role model, who is in love — and keeps one
live message showing it, the way the manager does.

**Everything here is silent unless this chat has a session.** That is the single most
important property in the module, and the reason for the `_session_for` gate at the top of
every handler. `/role`, `/rm`, `/love` and `/gsend` are the *real manager's* commands, and
Telegram delivers every message beginning with a slash to every bot in the group. Without
the gate, @wwstatsbot would answer over the top of the incumbent in every game it is a
member of — dozens of duplicate replies a round, in chats where nothing is wrong.

`/gs` is gated differently, because it is the command that *creates* a session and so has
no session to check. It requires being addressed explicitly — `/gs@wwstatsbot` — since a
bare `/gs` is how the real manager is started, and PTB's CommandHandler matches a bare
command for every bot. Being addressed by name is the whole "the manager is offline"
signal: nobody types it by accident.

Writes are further gated on **roster membership**. Only players the game bot listed can
reveal, be targeted or stop the session; anyone else is not in the game, and a stand-in
that let a passer-by edit a live roster on the strength of a stray message would be worse
than one that ignored them.
"""

import asyncio
import hashlib
import html
import re
import time

import structlog
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity, ReplyParameters, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, RetryAfter
from telegram.ext import ApplicationHandlerStop, ContextTypes, filters
from unidecode import unidecode

from wwstatsbot.data import db, playerdata
from wwstatsbot.game import feasibility, roles, session
from wwstatsbot.handlers.common import (
    is_admin_user,
    is_chat_admin,
    mentioned_usernames,
    mentioned_users,
    remember_players,
    set_job_language,
    utf16_piece,
    utf16_units,
)
from wwstatsbot.render import badges
from wwstatsbot.render import templates as t

logger = structlog.get_logger(__name__)

STOP_CALLBACK = "standin:stop"

# The two answers to the idle warning, and the way back from an ending nobody wanted.
# Separate callbacks rather than one carrying an argument: each is registered against its
# own exact pattern in main.py, so a button can only ever reach the handler it names.
KEEP_CALLBACK = "standin:keep"
END_CALLBACK = "standin:end"
RESTART_CALLBACK = "standin:restart"

# The full-list pager. The chat id rides in the callback data because the *later* taps
# happen on a message in the tapper's PM, where context.chat_data is that private chat's
# and the game's session is somewhere else entirely — see full_list_callback.
FULL_LIST_CALLBACK = "standin:full"
_FULL_LIST_PREFIX = "standin:full:"

# The Stop button takes two presses. The real manager's stops on the first, and it sits
# under sixteen players' thumbs for the length of a game — a mis-tap there kills a live
# session that then has to be rebuilt by hand. Arming expires so that a press now and a
# stray press ten minutes later cannot add up to a stop.
_STOP_ARM_SECONDS = 15

# Only these two roles have a role model, so only they are valid /rm targets.
_ROLE_MODEL_ROLES = session.ROLE_MODEL_ROLES

# "I am the Beholder and there is no Seer." The Beholder is shown the real Seer at the
# start of the game, so this is the one claim that can settle the Seer/Fool question for
# everybody else — which is why it is a claim of its own rather than just /role beholder.
_NO_SEER_CLAIMS = frozenset(
    roles.normalise(spelling) for spelling in ("bhns", "beholder no seer", "beholdernoseer", "bh no seer", "no seer")
)
# "I am the Beholder and X is the Seer." The rest of the line names X.
_WITH_SEER_CLAIMS = frozenset(roles.normalise(spelling) for spelling in ("bhws", "bh", "beholder"))


def _now():
    """Wall clock, wrapped so tests can control the stop-button arming window."""
    return time.time()


# --- Gates -----------------------------------------------------------------


def _addressed_to_us(message, username):
    """True only when the command names this bot explicitly: `/gs@wwstatsbot`.

    PTB's CommandHandler already rejects `/gs@someotherbot`, but it accepts a bare `/gs` —
    which is exactly how players start the *real* manager. Answering that would mean two
    bots racing to run the same game.
    """
    entities = message.entities or ()
    if not entities or not message.text:
        return False
    first = entities[0]
    if first.type != MessageEntity.BOT_COMMAND or first.offset != 0:
        return False
    command = message.text[: first.length]
    _, _, addressed = command.partition("@")
    return bool(addressed) and addressed.casefold() == (username or "").casefold()


# Whether this chat has handed game management to this bot. Off by default, per chat, and
# kept in chat_data so RedisPersistence carries it across restarts — a group's standing
# choice about which bot runs their games must not quietly revert on a deploy.
_GM_KEY = "game_management"

# The third state, stored as a string in the same key rather than as a second flag: the
# three are exclusive, and two keys could disagree about whether a chat that is automatic
# is also managed. Old chat_data holds a plain bool, which still reads correctly as on/off.
_GM_AUTO = "auto"

# Which bot in this chat runs the games. Learned, never guessed — see _learn_game_bot.
_GAME_BOT_KEY = "game_bot_id"


def is_managing(context):
    """Whether this chat has switched game management on. Default off. Auto counts."""
    return bool(context.chat_data.get(_GM_KEY))


def is_auto(context):
    """Whether this chat also asked us to drive the session from the game bot's messages."""
    return context.chat_data.get(_GM_KEY) == _GM_AUTO


def _learn_game_bot(context, roster):
    """Remember which bot in this chat runs the games, from a list we just read.

    The one thing the automation below cannot work out for itself. A group has several bots
    in it, and a roster-shaped message is not proof of anything — so the answer is whichever
    bot a human ran /gs or /ad against, recorded the moment they do. One /gs per chat, ever,
    and `/gm auto` has something to follow.

    Recorded only from a list we could actually read, because a reply to the wrong message
    is how somebody would otherwise teach us that a quiz bot runs the games here.
    """
    sender = getattr(roster, "from_user", None)
    if sender is None or not sender.is_bot or sender.id == context.bot.id:
        return
    if context.chat_data.get(_GAME_BOT_KEY) == sender.id:
        return
    context.chat_data[_GAME_BOT_KEY] = sender.id
    logger.info("standin_game_bot_learned", chat_id=roster.chat.id, game_bot_id=sender.id)


async def _ours_to_answer(update, context):
    """Whether this game-manager command is ours, addressed or not.

    `/gs@wwstatsbot` always is. A **bare** command is not, by default: it belongs to the
    real manager, and answering it means two bots racing to run one game — the failure the
    addressing rule exists to prevent.

    `/gm on` is what changes that, and it is deliberately a switch rather than something
    inferred. Adminness was tried and is the wrong signal: the roster pin needs admin too,
    so a group that promoted this bot only to let it pin would have been opted into
    answering bare commands without ever asking for it.

    No API call either way now — the answer is in chat_data.
    """
    return _addressed_to_us(update.message, context.bot.username) or is_managing(context)


def _session_for(update, context):
    """This chat's session if the sender may write to it, else None.

    Returns None — meaning "say nothing at all" — in both the no-session and the
    not-a-player case. Neither deserves a reply: the first means the real manager is
    running the game, and the second means the sender is playing in it under the real
    manager while we happen to be in the room.
    """
    current = session.get(context.chat_data)
    if current is None:
        return None
    sender = update.message.from_user
    if not session.is_member(current, sender.id):
        return None
    # Free top-up: anyone issuing a command hands us their own handle, which covers players
    # the roster mentioned before they had set one.
    if getattr(sender, "username", None):
        session.set_username(current, sender.id, sender.username)
    return current


# --- Resolving players -----------------------------------------------------


def _handle_owner(session_data, handle):
    """The roster player who owns an @handle, or None."""
    if session_data is None:
        return None
    handle = handle.lstrip("@").lower()
    for uid, entry in session.players_in_order(session_data):
        if (entry.get("username") or "") == handle:
            return uid
    return None


def _roster_row_owner(session_data, name):
    """The roster player a *game bot* row names, or None. Exact display name only.

    The one place a name is still matched, and deliberately not a command: /ad reads the
    game bot's roster, whose dead rows are plain text because it stops linking a player
    once they are out. There is no id to be had, so the choice is match the name it printed
    or lose the role it told us.

    Exact only — no prefix, no fuzz. The game bot prints the display name it holds, so an
    exact match is what a correct row looks like, and anything else skips *the role* and
    nothing more. Aliveness never depends on this.
    """
    key = unidecode(name or "").casefold().strip()
    owners = [
        uid
        for uid, entry in session.players_in_order(session_data)
        if unidecode(entry["name"]).casefold().strip() == key
    ]
    return owners[0] if len(owners) == 1 else None


def _pointed_at(message, session_data):
    """Who a command points at, and what text is left over: (ordered ids, remainder).

    **Players are only ever identified by id.** A tapped mention carries one outright; an
    @handle is looked up in what the roster taught us; a bare number is one. A typed
    display name is deliberately not accepted, and that is the whole point of this
    function: names have spaces, emoji and near-duplicates in them, so every command that
    tried to read one had to guess where the name ended and the rest of the line began.
    Every argument bug this feature has had came from one of those guesses — `/rm J J`
    setting J J's own rolemodel, `/role incendies 🤖 vg` read as a role called "incendies
    🤖 vg". An id cannot be misread.

    The mentions are cut out of the text, so whatever remains is unambiguously the other
    argument — a role name, and nothing else.
    """
    text = message.text or ""
    units = utf16_units(text)
    ids = []
    spans = []

    for ent in message.entities or ():
        if ent.type == MessageEntity.TEXT_MENTION and ent.user is not None:
            spans.append((ent.offset, ent.length))
            if not ent.user.is_bot:
                ids.append(ent.user.id)
        elif ent.type == MessageEntity.MENTION:
            spans.append((ent.offset, ent.length))
            owner = _handle_owner(session_data, utf16_piece(units, ent.offset, ent.length))
            if owner is not None:
                ids.append(owner)

    # Cut the mentions out in the same units they were measured in, so whatever is left is
    # exactly the text nobody's name was written in.
    kept = bytearray()
    for unit in range(len(units) // 2):
        if not any(offset <= unit < offset + length for offset, length in spans):
            kept += units[unit * 2 : unit * 2 + 2]
    remainder = kept.decode("utf-16-le", "ignore")

    # Drop the command itself. Done by hand rather than from its BOT_COMMAND entity,
    # because the entity is one more thing that has to be present and correct for a command
    # to be read at all — and a message that arrives without one would otherwise have
    # "/role" parsed as part of the role name.
    remainder = remainder.strip()
    if remainder.startswith("/"):
        _, _, remainder = remainder.partition(" ")

    # A bare number is an id too — the one typed form that cannot be misread.
    kept = []
    for word in remainder.split():
        if word.isdigit() and session_data is not None and session.player(session_data, int(word)) is not None:
            ids.append(int(word))
        else:
            kept.append(word)

    # De-duplicate, first-seen order: mentioning somebody twice means them once.
    seen = set()
    ordered = [uid for uid in ids if not (uid in seen or seen.add(uid))]
    return ordered, " ".join(kept).strip()


def _replied_player(update, session_data):
    """The roster player whose message was replied to, or None."""
    replied = update.message.reply_to_message
    if replied is None or replied.from_user is None:
        return None
    uid = replied.from_user.id
    return uid if session.player(session_data, uid) is not None else None


# --- Rendering -------------------------------------------------------------


def _mention(user_id, name):
    """A player's name as a tappable mention.

    Every other message this bot sends links the people it names (see builders.py), and a
    roster of sixteen plain-text names is the one place that would stand out — you cannot
    tap through to anybody, and two players with similar display names are impossible to
    tell apart. Escaping happens here, once, on the way in.
    """
    return t.STANDIN_MENTION.format(user_id=user_id, name=html.escape(name or ""), badge=badges.of(user_id))


def _mention_player(session_data, user_id):
    """The tappable form of a roster player's name; their id alone if they are unknown."""
    name = session.name_of(session_data, user_id)
    return _mention(user_id, name) if name is not None else str(user_id)


def _role_label(entry):
    """A player's revealed role(s), rendered. Two of them for an unresolved Seer/Fool."""
    return " / ".join(roles.display(role_id) for role_id in entry["roles"])


def _player_row(session_data, user_id, entry):
    """One line of the roster: name, role, role model, lover heart."""
    name = _mention(user_id, entry["name"])
    if not entry["roles"]:
        return t.STANDIN_PLAYER_UNREVEALED.format(name=name)

    label = _role_label(entry)
    if entry["model"] is not None:
        # Resolved to a name here rather than stored as one, so a player renaming
        # mid-game cannot leave a stale label behind in the message.
        if session.name_of(session_data, entry["model"]) is not None:
            label += t.STANDIN_MODEL.format(name=_mention_player(session_data, entry["model"]))
    if entry["lover"]:
        label += t.STANDIN_LOVER
    if db.is_alt_account(user_id):
        label += t.STANDIN_ALT_MARK
    return t.STANDIN_PLAYER_ROW.format(name=name, role=label)


def render_state(session_data, ended=False, restartable=False):
    """The live roster message: (html, keyboard).

    Mirrors the achievement manager's own layout — header, `Players (alive / total)`, then
    a `Dead Players` section — because a replacement that reorganised the message would be
    the first thing anyone noticed at the moment they are looking for something familiar.
    Alive over total for the same reason: it is the count the header's own list is of, and
    the count the game bot's roster prints.
    """
    alive, total = session.alive_count(session_data)
    # The roster stays in the chat after the session ends, as the record of the game, so
    # it has to stop saying "GAME RUNNING" — and stop inviting reveals into a session that
    # no longer exists.
    msg = t.STANDIN_HEADER_ENDED if ended else t.STANDIN_HEADER + t.STANDIN_INTRO
    msg += t.STANDIN_PLAYERS_HEADER.format(alive=alive, total=total)

    dead = []
    for uid, entry in session.players_in_order(session_data):
        if entry["alive"]:
            msg += _player_row(session_data, uid, entry)
        else:
            dead.append((uid, entry))

    msg += t.STANDIN_DEAD_HEADER
    for uid, entry in dead:
        msg += _player_row(session_data, uid, entry)

    if session_data["unresolved"]:
        msg += t.STANDIN_UNRESOLVED.format(names=", ".join(html.escape(n) for n in session_data["unresolved"]))

    if ended:
        # Restart takes Stop's place rather than sitting beside it, and only while the
        # session can still be picked up (see _RESTART_SECONDS). The roster is the record
        # of the game afterwards, and a button on it that no longer does anything is worse
        # than no button: somebody taps it at the start of the *next* game.
        if not restartable:
            return msg, None
        return msg, InlineKeyboardMarkup(
            [[InlineKeyboardButton(t.STANDIN_RESTART_BUTTON, callback_data=RESTART_CALLBACK)]]
        )
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton(t.STANDIN_STOP_BUTTON, callback_data=STOP_CALLBACK)]])
    return msg, keyboard


# Telegram answers "Bad Request: message is not modified" when an edit would change
# nothing, and this bot asks for one on every publish whether or not anything changed —
# so that particular refusal is the ordinary case and is meant to be ignored.
#
# Everything else wearing the same exception is not. "Message is too long", "can't parse
# entities", "message to edit not found" all arrived here too, and `except BadRequest:
# pass` made them indistinguishable from a no-op: the live message simply stopped
# following the game, with nothing in the log and nothing on screen. Reported rather than
# raised, because a player who did successfully issue a command should not see it fail
# over a message they cannot see.
_UNMODIFIED = re.compile(r"message is not modified", re.IGNORECASE)


def _fingerprint(text, keyboard):
    """What a live message would look like, in sixteen characters.

    The keyboard counts: the list's button appears and disappears with the trimming, so a
    message whose text is unchanged but whose button has gone still has to be edited.
    """
    buttons = [
        button.callback_data or button.url or button.text
        for row in (keyboard.inline_keyboard if keyboard is not None else ())
        for button in row
    ]
    return hashlib.blake2s("\x00".join([text, *buttons]).encode(), digest_size=8).hexdigest()


async def _edit_live_message(context, event, session_data, key, chat_id, message_id, text, reply_markup=None):
    """Edit one of the session's live messages: best effort, never silently, never twice.

    Returns False only when flood control was hit, which means the rest of this publish
    would be refused the same way and has already been rescheduled.

    **An edit identical to the last one that landed is not sent at all.** Both live
    messages are re-rendered and re-sent on every publish whether or not either changed,
    and a publish follows every write — so a `/love` between two players who were already
    lovers, a re-sent roster that moved nothing, a second `/dead` for somebody already
    dead, all spent an API call asking Telegram to replace a message with itself. It
    answers "message is not modified", which the code below is careful to ignore, and the
    call still counted against a per-chat limit of roughly twenty a minute.

    This is the same rule `RedisPersistence._save` follows one layer down, including the
    half that matters: the fingerprint advances only on an edit that *landed*, so a failed
    one is retried rather than remembered as done. The exception is "not modified" itself,
    which is Telegram confirming the message already looks like this — that is worth
    recording, and it is what stops a second identical publish asking again.
    """
    fingerprint = _fingerprint(text, reply_markup)
    if session_data.get(key) == fingerprint:
        return True

    try:
        await context.bot.edit_message_text(
            chat_id=chat_id,
            message_id=message_id,
            text=text,
            reply_markup=reply_markup,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
    except RetryAfter as err:
        seconds = _retry_seconds(err)
        _postpone_publish(context, chat_id, seconds)
        logger.warning(event, chat_id=chat_id, retry_after=seconds)
        return False
    except BadRequest as err:
        if _UNMODIFIED.search(str(err)) is None:
            logger.warning(event, chat_id=chat_id, error=str(err))
            return True
    except Forbidden as err:
        # Kicked, or the chat is gone. The session will expire on its own.
        logger.warning(event, chat_id=chat_id, error=str(err))
        return True

    session_data[key] = fingerprint
    return True


async def _refresh_state(context, chat_id, session_data):
    """Re-render the live roster message in place.

    Best-effort by design: the message may have been deleted, or an edit may land on
    identical text when a reveal changed nothing visible. Neither is worth failing a
    command the player did successfully issue, so both are swallowed.
    """
    message_id = session_data.get("state_message_id")
    if message_id is None:
        return True
    msg, keyboard = render_state(session_data)
    return await _edit_live_message(
        context,
        "standin_roster_edit_failed",
        session_data,
        "state_fingerprint",
        chat_id=chat_id,
        message_id=message_id,
        text=msg,
        reply_markup=keyboard,
    )


# --- /gs -------------------------------------------------------------------


def _remember_table(context, session_data):
    """Hand this chat's table to the shared player list `/schall` reads with no reply.

    The **whole** table, dead included. Achievements do not die with the player, and a
    list that shrank every round would look exactly like a mention having gone missing —
    the failure /schall's "Couldn't check" line already exists to avoid. That is also why the session
    is the source rather than the roster message it came from: the game bot stops linking a
    player once they are out, so its later lists name only the living, while the session
    keeps everybody and their ids for the length of the game.

    Re-recorded on every list we follow, not only at the start, so the age /schall prints
    reads as "when this line-up was last confirmed" — seconds, during a live game, rather
    than however long ago the game began.
    """
    players = [(uid, entry["name"]) for uid, entry in session.players_in_order(session_data)]
    if not players:
        return
    remember_players(context.chat_data, players, session_data["unresolved"], _now())


async def _open_session(context, chat_id, starter_id, roster):
    """Start a session for this chat from a game bot's player list. Returns it, or None.

    None means the list mentioned nobody checkable, which is the one thing that makes a
    player list unusable: only a text_mention carries a user id, and a roster keyed by
    anything else could neither follow a rename nor be asked about at the stats API.
    """
    players, unresolved = mentioned_users(roster)
    if not players:
        return None

    # A previous game still inside its restart window loses it here — both ways in, since
    # `/gm auto` opens sessions off the game bot's own roster with nobody typing anything.
    # Its Restart button would otherwise sit on the old roster offering to drag a finished
    # game over this one, and a new roster is the clearest statement that the chat has
    # moved on. After the no-players guard: a list we could not read starts nothing, and
    # must therefore end nothing either.
    await _clear_restart(context, chat_id)

    session_data = session.start(context.chat_data, starter_id, players, unresolved, _now())
    # The roster's mentions carry whole User objects, so this is where every player's
    # @handle is learned — after which a plain "@someone" in a later command resolves.
    for handle, uid in mentioned_usernames(roster).items():
        session.set_username(session_data, uid, handle)
    early = _apply_early_roles(context, session_data)
    await _load_attained(session_data, players)
    _remember_table(context, session_data)
    msg, keyboard = render_state(session_data)
    posted = await context.bot.send_message(
        chat_id=chat_id,
        text=msg,
        reply_markup=keyboard,
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )
    # The id is what every later edit needs; without it the roster would be re-posted on
    # each reveal instead of updated. The fingerprint alongside it is what stops the very
    # first publish editing this message into exactly what was just posted.
    if posted is not None:
        session_data["state_message_id"] = posted.message_id
        session_data["state_fingerprint"] = _fingerprint(msg, keyboard)
        # The list goes up straight behind the roster rather than on the first publish, which
        # is a debounce away and lands after whatever the table said in the meantime. Before
        # the pin, because pinning leaves a service message in the chat and it would sit
        # between the two posts this keeps together.
        await _post_list(context, chat_id, session_data)
        await _pin_state(context, chat_id, session_data, posted.message_id)
    # A session nobody ever touches still has to expire, so the idle clock starts here
    # rather than on the first reveal.
    _schedule_idle(context, chat_id)
    logger.info("standin_started", chat_id=chat_id, players=len(players), unresolved=len(unresolved), early_roles=early)
    return session_data


def _apply_early_roles(context, session_data):
    """Fold in whatever was revealed before this roster arrived. Returns how many landed.

    Applied before the roster message is rendered, so a player who typed `/role` into the
    gap sees it on the list the moment the list appears — which is also the only
    confirmation they get, since a first reveal is answered with silence either way.

    Anybody the buffer holds who is not on this roster is dropped by `set_roles` returning
    None: they were watching rather than playing, or the game they typed into is not the
    one that opened.
    """
    applied = 0
    for user_id, role_ids in session.take_early(context.chat_data, _now(), _EARLY_ROLE_SECONDS).items():
        if session.set_roles(session_data, user_id, role_ids) is not None:
            applied += 1
    return applied


async def start_session_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """`/gs@wwstatsbot`, in reply to the game bot's player list, starts standing in."""
    message = update.message
    if not await _ours_to_answer(update, context):
        # A bare /gs belongs to the real manager, unless this bot is an admin here. Not an
        # error, not ours: say nothing.
        return

    user = message.from_user
    logger.info("command", command="gs", user_id=user.id, user=unidecode(user.first_name))

    if session.get(context.chat_data) is not None:
        await message.reply_text(t.STANDIN_ALREADY_RUNNING, parse_mode=ParseMode.HTML)
        return

    replied = message.reply_to_message
    if replied is None:
        await message.reply_text(
            t.STANDIN_NEEDS_ROSTER.format(username=html.escape(context.bot.username or "")),
            parse_mode=ParseMode.HTML,
        )
        return

    if await _open_session(context, message.chat.id, user.id, replied) is None:
        await message.reply_text(t.STANDIN_NO_PLAYERS, parse_mode=ParseMode.HTML)
        return
    _learn_game_bot(context, replied)


async def _load_attained(session_data, players):
    """Fetch what every player already holds, once, when the session opens.

    Nobody is hunting an achievement they finished months ago, so the post has to subtract
    them — and that is only affordable as one batch here rather than per render: a publish
    happens every few seconds during a busy round, and sixteen API calls each time would be
    both slow and rude to a stats API that owes us nothing.

    Failures degrade to "we don't know", which shows the player everything. The stats API
    is occasionally unavailable, and a game played during one of those minutes should still
    get a list — an achievement wrongly offered is a moment's confusion, one wrongly hidden
    is the thing this feature exists to prevent.
    """
    # Through playerdata, so the batch doubles as the thing that records a roster's worth of
    # players at once — and so the stats site being down degrades to a stale list rather than
    # to "we don't know" for everybody. Names are passed raw: the roster holds them unescaped
    # (escaping happens at render), which is exactly what the record wants.
    results = await asyncio.gather(
        *[playerdata.get_achievements(uid, uname) for uid, uname in players], return_exceptions=True
    )
    failed = 0
    for (uid, _), result in zip(players, results, strict=True):
        if isinstance(result, Exception):
            failed += 1
            continue
        session.set_attained(session_data, uid, [a["name"] for a in result.data])
    if failed:
        logger.warning("standin_attained_lookup_failed", players=failed)


# --- /role -----------------------------------------------------------------


async def role_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """`/role <role>` — reveal, or correct, a player's role.

    Targets the player replied to when sent as a reply, otherwise the sender. Revealing
    again overwrites: roles change all game, so a second /role is how someone says "I am
    something else now", not a mistake to reject.

    **A player revealing their own role for the first time is answered with silence**, and
    only an unrecognised role is ever refused. Thirty-five people open a game by typing
    /role at once; reading each one back buries the reveals under their own confirmations,
    and the roster message is already about to say the same thing to everybody. What is
    *news* still gets said — a role that **changed**, and a role set **for somebody else**
    — because both are claims about the game the rest of the table has to see.
    """
    session_data = _session_for(update, context)
    if session_data is None:
        # No session — which, in the seconds after a game starts, means the roster has not
        # arrived yet rather than that nothing is happening here.
        await _early_role(update, context)
        return

    message = update.message
    user = message.from_user
    logger.info("command", command="role", user_id=user.id, user=unidecode(user.first_name), args=context.args)

    if not context.args:
        await message.reply_text(t.STANDIN_ROLE_USAGE, parse_mode=ParseMode.HTML)
        return

    typed = " ".join(context.args)
    if await _beholder_claim(update, context, session_data, typed):
        return

    pointed, role_text = _pointed_at(message, session_data)
    resolved = roles.resolve(role_text)
    if not resolved:
        msg = t.STANDIN_ROLE_UNKNOWN.format(role=html.escape(role_text or typed))
        suggestions = roles.suggest(role_text)
        if suggestions:
            msg += t.STANDIN_ROLE_DID_YOU_MEAN.format(names=", ".join(suggestions))
        await message.reply_text(msg, parse_mode=ParseMode.HTML)
        return

    # Mentioning somebody is more deliberate than whatever you happened to reply to.
    target_id = pointed[0] if pointed else _replied_player(update, session_data)
    if target_id is None and message.reply_to_message is not None:
        # Replied to someone who is not in this game — better to say so than to silently
        # record the role against the sender instead.
        await message.reply_text(t.STANDIN_UNKNOWN_TARGET, parse_mode=ParseMode.HTML)
        return
    if target_id is None:
        target_id = user.id
    entry = session.player(session_data, target_id)
    if entry is None:
        await message.reply_text(t.STANDIN_UNKNOWN_TARGET, parse_mode=ParseMode.HTML)
        return

    # Read before the write, because the answer changes once it lands: whether this player
    # had already revealed is the whole difference between a confirmation worth sending and
    # the opening minute of a game.
    revealed_before = bool(entry["roles"])

    session.set_roles(session_data, target_id, resolved)
    await _changed(context, message.chat.id, session_data)

    # Three things are news; a player's own first reveal is not (see the docstring). A
    # re-typed identical role counts as a change deliberately — somebody who saw no answer
    # and typed it again is asking whether it landed, and that is the only way left to ask.
    # And a claim the Beholder has already settled is recorded as something *other than
    # what was typed*, so going quiet would leave a player believing they are the Seer.
    settled = list(entry["roles"]) != list(resolved)
    if revealed_before or target_id != user.id or settled:
        await _confirm_role(context, message, session_data, target_id)


async def _early_role(update, context):
    """A `/role` typed in the gap between the game starting and its roster arriving.

    The game bot deals roles, tells every player in PM, and posts its player list five to
    ten seconds later — and players answer their PM at once. Every one of those reveals
    used to go nowhere: there was no session yet, so the command returned in silence and
    the player had no way to know it had not landed.

    They are held instead, and folded into the roster the moment one arrives (see
    `_apply_early_roles`). Silent on success for the same reason a first reveal always is:
    the roster is seconds away and about to say it to the whole table.

    Only **self**-reveals, and only in a chat that has already asked this bot to manage its
    games: there is no roster here to resolve anybody else against, so a role aimed at
    another player could only be recorded against whoever typed it — which is worse than
    recording nothing at all.
    """
    message = update.message
    # A session the sender is not playing in. _session_for turned it down, and so does
    # this: the game they are not in is not one they may write into by being early.
    if session.get(context.chat_data) is not None:
        return
    # Asked again rather than trusted to the open buffer: a chat that switched management
    # off in the middle of one has said which bot runs its games, and it is not this one.
    if not is_managing(context):
        return
    if not session.early_open(context.chat_data, _now(), _EARLY_ROLE_SECONDS):
        return
    if not context.args:
        return

    typed = " ".join(context.args)
    user = message.from_user

    # The Beholder's two claim shapes settle the Seer/Fool question for the whole table,
    # and both need a roster — one to name the Seer against, and both to tell everyone. So
    # they are not held here, and they are not answered with "I don't know that role"
    # either, which would be a lie about a command that works perfectly well a few seconds
    # later. The Beholder is told to send it again instead.
    if _is_beholder_claim(typed):
        await message.reply_text(t.STANDIN_ROLE_TOO_EARLY, parse_mode=ParseMode.HTML)
        return

    if message.reply_to_message is not None or _named_somebody(message):
        return

    resolved = roles.resolve(typed)
    if not resolved:
        # Answered, unlike everything else on this path, because nothing was recorded and
        # there is no roster row to read instead — the same reason the ordinary /role
        # refuses a role it cannot place.
        msg = t.STANDIN_ROLE_UNKNOWN.format(role=html.escape(typed))
        suggestions = roles.suggest(typed)
        if suggestions:
            msg += t.STANDIN_ROLE_DID_YOU_MEAN.format(names=", ".join(suggestions))
        await message.reply_text(msg, parse_mode=ParseMode.HTML)
        return

    session.record_early(context.chat_data, user.id, resolved, _now(), _EARLY_ROLE_SECONDS)
    logger.info("standin_early_role", chat_id=message.chat.id, user_id=user.id, roles=list(resolved))


def _is_beholder_claim(typed):
    """Whether this is "I am the Beholder, and…" rather than a plain role.

    The shapes `_beholder_claim` reads, asked without a session — which is all that can be
    asked before one exists.
    """
    words = typed.split()
    if roles.normalise(typed) in _NO_SEER_CLAIMS:
        return True
    return len(words) > 1 and roles.normalise(words[0]) in _WITH_SEER_CLAIMS


async def _beholder_claim(update, context, session_data, typed):
    """Handle "I am the Beholder, and…". True when the claim was dealt with here.

    Two shapes, and the difference between them matters to everyone else in the game:

        /role bhns                  — there is no Seer
        /role bhws <player>         — <player> is the Seer

    Both are a role reveal *and* an answer to the Seer/Fool question, because the game
    shows the Beholder who the real Seer is. A plain `/role bh` with nothing after it is
    just the role, and is left to the ordinary path.
    """
    message = update.message
    user = message.from_user
    words = typed.split()
    head = roles.normalise(words[0]) if words else ""

    if roles.normalise(typed) in _NO_SEER_CLAIMS:
        session.set_roles(session_data, user.id, ("beholder",))
        settled = session.set_no_seer(session_data)
        await _changed(context, message.chat.id, session_data)
        reply = t.STANDIN_BEHOLDER_NO_SEER.format(name=_mention(user.id, user.first_name))
        await message.reply_text(reply + _settled_note(session_data, settled), parse_mode=ParseMode.HTML)
        return True

    if head not in _WITH_SEER_CLAIMS or len(words) < 2:
        return False

    pointed, _ = _pointed_at(message, session_data)
    seer_id = pointed[0] if pointed else None
    if seer_id is None:
        # "bhws" is unambiguous about intent, so a name we cannot place is worth reporting.
        # A bare "beholder <something>" is more likely a role name we failed to parse, so
        # it falls through to the ordinary "did you mean" path instead.
        if head != roles.normalise("bhws"):
            return False
        await message.reply_text(t.STANDIN_UNKNOWN_TARGET, parse_mode=ParseMode.HTML)
        return True

    session.set_roles(session_data, user.id, ("beholder",))
    result = session.set_seer(session_data, seer_id)
    settled = result[1] if result else []
    await _changed(context, message.chat.id, session_data)
    reply = t.STANDIN_BEHOLDER_SEER.format(
        name=_mention(user.id, user.first_name), seer=_mention_player(session_data, seer_id)
    )
    await message.reply_text(reply + _settled_note(session_data, settled), parse_mode=ParseMode.HTML)
    return True


def _settled_note(session_data, settled):
    """Name anyone whose unsure seer/fool claim this just resolved."""
    if not settled:
        return ""
    return t.STANDIN_BEHOLDER_SETTLED.format(names=", ".join(_mention_player(session_data, uid) for uid in settled))


# --- /rm -------------------------------------------------------------------


async def rolemodel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """`/rm <model>`, `/rm <model>` in reply, or `/rm <player> <model>`.

    A bare `/rm` in reply is a fourth form, and the one where the reply names the *model*
    rather than the target: nothing else was said, so it reads as "they are my rolemodel" —
    the shape bare `/love` already has, and how it gets typed at a table where the Wild
    Child answers the message of the player they are watching.

    All four forms check that the target actually has a role model. Only the Wild Child
    and the Doppelgänger do, and a role model stored against anyone else is the kind of
    mistake that hides: it never fires a transform, so the error surfaces much later as an
    achievement that failed to appear rather than as a wrong answer anyone can see.
    """
    session_data = _session_for(update, context)
    if session_data is None:
        return

    message = update.message
    user = message.from_user
    logger.info("command", command="rm", user_id=user.id, user=unidecode(user.first_name), args=context.args)

    args = context.args
    typed = " ".join(args)
    replied_id = _replied_player(update, session_data)
    pointed, _ = _pointed_at(message, session_data)

    if not args:
        if replied_id is None:
            # A reply to somebody outside the roster is a different mistake from no reply
            # at all: it did say who, and the answer is that we do not know them.
            await message.reply_text(
                t.STANDIN_UNKNOWN_TARGET if message.reply_to_message is not None else t.STANDIN_MODEL_USAGE,
                parse_mode=ParseMode.HTML,
            )
            return
        target_id, model_id = user.id, replied_id
    elif message.reply_to_message is not None:
        # A reply has already said whose rolemodel it is, so whoever is mentioned is the
        # model itself.
        if replied_id is None:
            await message.reply_text(t.STANDIN_UNKNOWN_TARGET, parse_mode=ParseMode.HTML)
            return
        target_id, model_id = replied_id, (pointed[0] if pointed else None)
    elif len(pointed) >= 2:
        target_id, model_id = pointed[0], pointed[1]
    else:
        # One mention and no reply reads as "my rolemodel is them".
        target_id, model_id = user.id, (pointed[0] if pointed else None)

    if model_id is None:
        await message.reply_text(t.STANDIN_NOT_IN_GAME.format(name=html.escape(typed)), parse_mode=ParseMode.HTML)
        return

    target = session.player(session_data, target_id)
    if target is None:
        # Two mentions of people outside the roster: `_pointed_at` roster-checks a bare id
        # but not a tapped mention, so `/rm @spectator @friend` arrived here with a target
        # this game has never heard of and read `target["roles"]` off None. Answered the
        # way /role answers the same mistake, rather than crashing in the one command that
        # is typed mid-game by people guessing at its arguments.
        await message.reply_text(t.STANDIN_UNKNOWN_TARGET, parse_mode=ParseMode.HTML)
        return
    if not target["roles"]:
        await message.reply_text(
            t.STANDIN_MODEL_NEEDS_ROLE.format(name=_mention(target_id, target["name"])),
            parse_mode=ParseMode.HTML,
        )
        return
    if not any(role_id in _ROLE_MODEL_ROLES for role_id in target["roles"]):
        await message.reply_text(
            t.STANDIN_MODEL_WRONG_ROLE.format(name=_mention(target_id, target["name"]), role=_role_label(target)),
            parse_mode=ParseMode.HTML,
        )
        return

    session.set_model(session_data, target_id, model_id)
    await _changed(context, message.chat.id, session_data)
    await message.reply_text(
        t.STANDIN_MODEL_SET.format(
            name=_mention(target_id, target["name"]),
            model=_mention_player(session_data, model_id),
        ),
        parse_mode=ParseMode.HTML,
    )


# --- /love -----------------------------------------------------------------


async def love_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """`/love` (the sender), `/love <player>`, `/love <a> <b>`, or in reply.

    Bare `/love` is the manager's own shape, and the reason lover is a per-player flag: its
    roster marks each partner with a heart rather than listing a couple, so a lover without
    a named partner is a complete, renderable state rather than a half-finished command.
    """
    session_data = _session_for(update, context)
    if session_data is None:
        return

    message = update.message
    user = message.from_user
    logger.info("command", command="love", user_id=user.id, user=unidecode(user.first_name), args=context.args)

    args = context.args
    replied_id = _replied_player(update, session_data)

    pointed, _ = _pointed_at(message, session_data)

    if args and not pointed and replied_id is None:
        # Something was typed that named nobody identifiable. Marking the sender instead
        # would be doing a different thing from the one asked for, silently.
        await message.reply_text(t.STANDIN_UNKNOWN_TARGET, parse_mode=ParseMode.HTML)
        return

    if not pointed:
        first_id, partner_id = (replied_id if replied_id is not None else user.id), None
    elif replied_id is not None:
        # A reply names one half of the couple; the mention is the other.
        first_id, partner_id = replied_id, pointed[0]
    elif len(pointed) >= 2:
        first_id, partner_id = pointed[0], pointed[1]
    else:
        first_id, partner_id = pointed[0], None

    if first_id is None or (args and partner_id is None and replied_id is not None):
        await message.reply_text(t.STANDIN_UNKNOWN_TARGET, parse_mode=ParseMode.HTML)
        return

    entry = session.set_lover(session_data, first_id, partner_id)
    if entry is None:
        await message.reply_text(t.STANDIN_UNKNOWN_TARGET, parse_mode=ParseMode.HTML)
        return

    await _changed(context, message.chat.id, session_data)

    if partner_id is None:
        await message.reply_text(
            t.STANDIN_LOVE_SET.format(name=_mention(first_id, entry["name"])), parse_mode=ParseMode.HTML
        )
    else:
        await message.reply_text(
            t.STANDIN_LOVE_PAIR_SET.format(
                name=_mention(first_id, entry["name"]),
                partner=_mention_player(session_data, partner_id),
            ),
            parse_mode=ParseMode.HTML,
        )


# --- Ending ----------------------------------------------------------------


async def _may_manage(context, chat_id, session_data, user_id):
    """Who can act on somebody else's behalf in a session: its players, and the admins.

    The roster check comes first because it costs nothing — a player acting on their own
    game is the common case, and only the unusual one is worth an API call for. A group
    admin is not necessarily playing, and is the person who notices something needs fixing
    from outside the roster.
    """
    if session.is_member(session_data, user_id):
        return True
    return await is_chat_admin(context, chat_id, user_id) or await is_admin_user(user_id)


async def _may_stop(context, chat_id, session_data, user_id):
    """Who can end a session. See _may_manage — ending it is one of the things it covers."""
    return await _may_manage(context, chat_id, session_data, user_id)


async def _announce_stopped(context, chat_id, user_id, name):
    """Say in the chat who stopped it, once the session is already gone."""
    await context.bot.send_message(
        chat_id=chat_id,
        text=t.STANDIN_STOPPED_BY.format(name=_mention(user_id, name)),
        parse_mode=ParseMode.HTML,
    )


async def _pin_state(context, chat_id, session_data, message_id):
    """Pin the roster message, when this bot is allowed to.

    Attempted rather than checked first. A getChatMember answer is a snapshot that can be
    stale by the time it is acted on, and the API's refusal is the authoritative answer
    anyway — so the permission is discovered by using it. A group that has not made this
    bot an admin gets no pin and no complaint: the pin is a convenience, and a game that
    refused to start over it would be worse than one with nothing at the top of the chat.

    Silent, because a pin notification pings every member of the group and an active game
    group starts a game every few minutes.

    Only when this chat has switched game management on: pinning is something a *manager*
    does, and a bot standing in for one game at a time has no business rearranging the top
    of a chat that has not asked it to.
    """
    if not is_managing(context):
        return
    try:
        await context.bot.pin_chat_message(chat_id=chat_id, message_id=message_id, disable_notification=True)
    except (BadRequest, Forbidden) as exc:
        logger.info("standin_pin_skipped", chat_id=chat_id, error=str(exc))
        return
    session_data["pinned_message_id"] = message_id
    logger.info("standin_pinned", chat_id=chat_id, message_id=message_id)


async def _unpin_state(context, chat_id, session_data):
    """Unpin the roster message, but only the one this session pinned.

    By id, never the bare call: unpin_chat_message with no message removes the *most
    recent* pin, which by the end of a game may well be somebody else's — a rules post, a
    tournament bracket — and clearing a group's pin because our game ended would be the
    kind of thing that gets a bot removed.

    Cleared from the session before the call, so a failure cannot leave a stale id behind
    for a later end to try again.
    """
    message_id = session_data.get("pinned_message_id")
    if message_id is None:
        return
    session_data["pinned_message_id"] = None
    try:
        await context.bot.unpin_chat_message(chat_id=chat_id, message_id=message_id)
    except (BadRequest, Forbidden) as exc:
        # Somebody unpinned it by hand, or the permission was taken away mid-game. Either
        # way the pin is not there to remove, which is the outcome wanted.
        logger.info("standin_unpin_skipped", chat_id=chat_id, error=str(exc))


async def _finish(context, chat_id, session_data):
    """Close the roster message out: ended header, no instructions, Restart in Stop's place.

    The single funnel every ending passes through — /gsend, the Stop button, the idle
    expiry and the game bot's own closing message — which is why the archive is written
    here rather than at each of them.

    The pin goes first, and outside the early return below: a pinned roster outliving its
    game is exactly what somebody scrolling to the top of the chat would be misled by. The
    pin is *not* kept across the restart window; a game that may be over must not go on
    holding the chat's pin on the chance that it is not.
    """
    await _unpin_state(context, chat_id, session_data)
    session.archive(context.chat_data, session_data, _now())
    _schedule_restart_expiry(context, chat_id)
    message_id = session_data.get("state_message_id")
    if message_id is None:
        return
    msg, keyboard = render_state(session_data, ended=True, restartable=True)
    await _edit_live_message(
        context,
        "standin_roster_close_failed",
        session_data,
        "state_fingerprint",
        chat_id=chat_id,
        message_id=message_id,
        text=msg,
        reply_markup=keyboard,
    )


async def end_session_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """`/gsend` — end the session. Roster-gated and silent otherwise, like the rest."""
    session_data = _session_for(update, context)
    if session_data is None:
        return

    message = update.message
    logger.info(
        "command",
        command="gsend",
        user_id=message.from_user.id,
        user=unidecode(message.from_user.first_name),
    )
    session.end(context.chat_data)
    await _finish(context, message.chat.id, session_data)
    await _announce_stopped(context, message.chat.id, message.from_user.id, message.from_user.first_name)


async def stop_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """The Stop button, which takes two presses from the same player.

    The first press only arms; the second within the window ends the session. The real
    manager stops on one press, and that button sits under a dozen thumbs for a whole game.
    Arming expires so a press now and a stray press later cannot combine.
    """
    query = update.callback_query
    user = query.from_user
    session_data = session.get(context.chat_data)

    if session_data is None:
        await query.answer(t.STANDIN_STOP_EXPIRED, show_alert=True)
        return
    if not await _may_stop(context, query.message.chat.id, session_data, user.id):
        await query.answer(t.STANDIN_STOP_NOT_YOURS, show_alert=True)
        return

    armed_by = session_data.get("stop_armed_by")
    armed_at = session_data.get("stop_armed_at") or 0
    fresh = (_now() - armed_at) <= _STOP_ARM_SECONDS

    logger.info("callback", command="standin_stop", user_id=user.id, armed=bool(armed_by and fresh))

    if armed_by == user.id and fresh:
        session.end(context.chat_data)
        await _finish(context, query.message.chat.id, session_data)
        await query.answer(t.STANDIN_ENDED)
        await _announce_stopped(context, query.message.chat.id, user.id, user.first_name)
        return

    session_data["stop_armed_by"] = user.id
    session_data["stop_armed_at"] = _now()
    await query.answer(t.STANDIN_STOP_ARM, show_alert=True)


async def keep_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """ "Keep playing" on the idle warning: push the whole countdown back.

    One press, unlike Stop. This button arrives on a message that has just asked whether
    the game is still going, it is answered within minutes, and the cost of a mis-tap is
    a session that lives ten minutes longer — where a mis-tapped Stop costs the game.
    """
    query = update.callback_query
    user = query.from_user
    session_data = session.get(context.chat_data)

    if session_data is None:
        await query.answer(t.STANDIN_STOP_EXPIRED, show_alert=True)
        return
    if not await _may_manage(context, query.message.chat.id, session_data, user.id):
        await query.answer(t.STANDIN_IDLE_KEEP_NOT_YOURS, show_alert=True)
        return

    logger.info("callback", command="standin_keep", user_id=user.id)
    session.touch(session_data, _now())
    # Somebody half-pressed End before this, and the table has now said the opposite. That
    # arming must not survive to combine with a stray tap after the game carries on.
    session_data["end_armed_by"] = None
    session_data["end_armed_at"] = None
    # Restarts the countdown from the top — warning first, grace after it — because
    # _schedule_idle removes whatever is pending under that name, which at this moment is
    # the grace timer that was about to end the session.
    _schedule_idle(context, query.message.chat.id)
    await query.answer(t.STANDIN_IDLE_KEPT_TOAST)
    # The warning is edited rather than left standing with its buttons: it says the session
    # is about to end, which is no longer true, and the next person to scroll past it would
    # otherwise answer a question that has been answered.
    await _replace_idle_warning(query, t.STANDIN_IDLE_KEPT.format(name=_mention(user.id, user.first_name)))


async def end_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """ "End it" on the idle warning. Two presses, like the roster's Stop.

    Ending is the destructive answer however it is reached, so it is gated the same way
    wherever it is offered — and these two buttons sit *side by side*, which is a better
    target for a mis-tap than the lone Stop on the roster ever was.

    Armed separately from Stop. Sharing the state would let a stray tap on one button and
    a stray tap on the other add up to an ending, which is the thing arming exists to stop.
    """
    query = update.callback_query
    user = query.from_user
    session_data = session.get(context.chat_data)

    if session_data is None:
        await query.answer(t.STANDIN_STOP_EXPIRED, show_alert=True)
        return
    if not await _may_stop(context, query.message.chat.id, session_data, user.id):
        await query.answer(t.STANDIN_STOP_NOT_YOURS, show_alert=True)
        return

    armed_by = session_data.get("end_armed_by")
    armed_at = session_data.get("end_armed_at") or 0
    fresh = (_now() - armed_at) <= _STOP_ARM_SECONDS

    logger.info("callback", command="standin_end", user_id=user.id, armed=bool(armed_by and fresh))

    if armed_by == user.id and fresh:
        session.end(context.chat_data)
        await _finish(context, query.message.chat.id, session_data)
        await query.answer(t.STANDIN_ENDED)
        await _replace_idle_warning(query, t.STANDIN_STOPPED_BY.format(name=_mention(user.id, user.first_name)))
        return

    # Deliberately not activity: somebody who armed the ending and then walked away has
    # said nothing about the game continuing, so the grace timer runs on underneath.
    session_data["end_armed_by"] = user.id
    session_data["end_armed_at"] = _now()
    await query.answer(t.STANDIN_IDLE_END_ARM, show_alert=True)


async def _replace_idle_warning(query, text):
    """Rewrite the idle warning as the answer it got, with its buttons gone.

    Best effort. The warning is a passing message and both callbacks have already done the
    thing that matters by the time this runs, so a failure to tidy it up is logged and
    swallowed rather than surfaced to whoever tapped.
    """
    try:
        await query.edit_message_text(text, parse_mode=ParseMode.HTML)
    except (BadRequest, Forbidden, RetryAfter) as err:
        logger.info("standin_idle_warning_edit_failed", error=str(err))


async def restart_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Restart on the ended roster: put the session back exactly as it was.

    The case this exists for is a game that ended while nobody was looking — the idle
    timer firing mid-round, or a Stop a round early — where the alternative is every
    player re-sending a `/role` the bot already had.
    """
    query = update.callback_query
    user = query.from_user
    chat_id = query.message.chat.id

    if session.get(context.chat_data) is not None:
        # A new /gs since. Restoring over it would replace a live roster with an older one.
        await query.answer(t.STANDIN_RESTART_RUNNING, show_alert=True)
        return

    ended = session.archived(context.chat_data, _now(), _RESTART_SECONDS)
    if ended is None:
        await query.answer(t.STANDIN_RESTART_EXPIRED, show_alert=True)
        return
    if not await _may_manage(context, chat_id, ended, user.id):
        await query.answer(t.STANDIN_STOP_NOT_YOURS, show_alert=True)
        return

    session_data = session.restore(context.chat_data, _now(), _RESTART_SECONDS)
    logger.info("callback", command="standin_restart", user_id=user.id, chat_id=chat_id)
    # The expiry job would otherwise fire inside a live game and edit the roster back to
    # GAME ENDED. It re-checks for a session as well, but cancelling is what stops the
    # clock, and this is the only place that knows the window has been used.
    _cancel_restart_expiry(context, chat_id)

    state_message_id = session_data.get("state_message_id")
    if state_message_id is not None:
        # Re-pinned rather than assumed: _finish unpinned it, and the game is running again.
        await _pin_state(context, chat_id, session_data, state_message_id)
    _schedule_idle(context, chat_id)
    # The roster is the message the button sits on, so it is brought back immediately
    # rather than on the debounce: whoever tapped is looking straight at it.
    await _refresh_state(context, chat_id, session_data)
    _schedule_publish(context, chat_id)
    await query.answer(t.STANDIN_RESTARTED)
    await context.bot.send_message(
        chat_id=chat_id,
        text=t.STANDIN_RESTARTED_BY.format(name=_mention(user.id, user.first_name)),
        parse_mode=ParseMode.HTML,
    )


async def alt_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """`/alt` — mark an account as somebody's second one, in or out of a game.

    Being an alt is a fact about the account, not about a round: the same person brings
    the same spare account every time, so the mark is stored in the database and outlives
    every session. That is also why this is the one command here that answers without a
    session — there is nothing about it that needs a game in progress.

    Alts keep their role and stay in the composition, because the role they are playing
    shapes what everyone else can earn. They are only left out of the *output*, since
    achievements landing on an account nobody collects for are noise in a list whose whole
    job is to be short enough to read.
    """
    message = update.message
    sender = message.from_user
    session_data = session.get(context.chat_data)

    logger.info("command", command="alt", user_id=sender.id, user=unidecode(sender.first_name), args=context.args)

    target_id, target_name = _alt_target(update, context, session_data)
    if target_id is None:
        await message.reply_text(t.STANDIN_ALT_NEEDS_TARGET, parse_mode=ParseMode.HTML)
        return

    # Deliberately ungated. The ordinary way to mark an alt is to reply to it from your
    # main account — two different Telegram users — so any "only yourself" rule would break
    # the one flow this exists for. What keeps that safe is that it toggles and anyone can
    # always unmark *themselves*: a wrong mark is undone by the person it was wrong about,
    # without needing to find whoever made it.
    marked = await db.toggle_alt_account(target_id, target_name, sender.id)
    if session_data is not None:
        await _changed(context, message.chat.id, session_data)

    template = t.STANDIN_ALT_SET if marked else t.STANDIN_ALT_CLEARED
    await message.reply_text(template.format(name=_mention(target_id, target_name)), parse_mode=ParseMode.HTML)


def _alt_target(update, context, session_data):
    """Who /alt is about: (user_id, name), or (None, None).

    A reply names anybody, game or no game. A typed name only works during one, since the
    roster is the only thing that can turn a name into an id — outside a game there is
    nothing to look it up in, which is why the fallback advice is to reply.
    """
    replied = update.message.reply_to_message
    if replied is not None and replied.from_user is not None and not replied.from_user.is_bot:
        return replied.from_user.id, replied.from_user.first_name

    pointed, _ = _pointed_at(update.message, session_data)
    if pointed:
        return pointed[0], session.name_of(session_data, pointed[0]) or ""
    if context.args:
        # Something was typed that named nobody we can identify.
        return None, None

    sender = update.message.from_user
    return sender.id, sender.first_name


# --- Deaths ----------------------------------------------------------------

# The game bot's roster states its own counts — "Players Alive: 11/16" — which is what
# makes /ad safe to apply as a full reset: the claim can be checked against what we parsed
# before anything is written.
#
# Persian is read as well (see the block of language notes above _GAME_OVER): the header is
# the game's `PlayersAlive` string, and the ZWNJ some Persian keyboards put in "بازیکن‌های"
# is allowed wherever the file has a plain space.
_ROSTER_COUNTS = re.compile(
    r"(?:Players\s+Alive|بازیکن[\s\u200c]*های[\s\u200c]+زنده):\s*(?P<alive>\d+)\s*/\s*(?P<total>\d+)",
    re.IGNORECASE,
)

# A dead row carries the role the player was: "omu: 💀 Dead - the Serial Killer 🔪". Worth
# reading, because a player who never got round to /role still contributes their role to
# everyone else's achievements from the moment they die.
_DEAD_ROW = re.compile(r"^(?P<name>.+?):\s*\S*\s*(?:Dead|مرده)\b\s*[-–—]\s*(?P<role>.+?)\s*$", re.IGNORECASE)


def _transform_lines(session_data, changes):
    """Render the role changes a set of deaths triggered."""
    if not changes:
        return ""
    reasons = {
        session.BY_MODEL_DEATH: t.STANDIN_REASON_MODEL_DIED,
        session.BY_SEER_DEATH: t.STANDIN_REASON_SEER_DIED,
        session.BY_LAST_WOLF_DEATH: t.STANDIN_REASON_WOLVES_DEAD,
    }
    out = t.STANDIN_TRANSFORM_HEADER
    for change in changes:
        name = _mention_player(session_data, change["user_id"])
        if change["reason"] == session.BY_SORROW:
            out += t.STANDIN_TRANSFORM_SORROW.format(name=name)
            continue
        out += t.STANDIN_TRANSFORM_ROW.format(
            name=name,
            role=" / ".join(roles.display(role_id) for role_id in change["roles"]),
            reason=reasons[change["reason"]],
        )
    return out


def _unrevealed(session_data):
    """Living players with no role recorded.

    The dead are left out on purpose: the game bot's own death rows name the role a player
    was, so _follow_roster has usually recorded it already — and asking somebody who is out
    of the game to type /role is noise aimed at the one person it cannot help.
    """
    return [uid for uid, entry in session.players_in_order(session_data) if entry["alive"] and not entry["roles"]]


def _without_model(session_data):
    """Living Wild Children and Doppelgängers nobody has named a role model for.

    The same gap one step further in, and a quieter one: the role *is* on the list, so
    nothing looks wrong, while the transform their entire game turns on can never fire. A
    Wild Child whose model dies becomes a wolf; one with no model recorded stays a Wild
    Child on the list for the rest of the game and is offered the wrong achievements the
    whole way — theirs, and never the pack's.
    """
    return [
        uid
        for uid, entry in session.players_in_order(session_data)
        if entry["alive"] and entry["model"] is None and any(r in _ROLE_MODEL_ROLES for r in entry["roles"])
    ]


async def _nudge_missing(context, chat_id, session_data):
    """Name whoever the list cannot answer for, once, when the first death lands.

    Two gaps, one message: a player with no role at all, and a Wild Child or Doppelgänger
    with no role model. The roster marks the first with a ❗ each, but a roster is a message
    people stop reading after the first few rounds, and it has nothing to say about the
    second at all.

    The end of the first night is the moment, because that is when everybody has had their
    role and nobody has an excuse left — and the game bot announces it in as many words.
    Before then a missing role means the game has not started; after it, it means somebody
    forgot. Said once: a second telling is nagging, and the ❗ is still there for anyone who
    looks.

    A death is emphatically *not* the signal, though it was at first. A night can end with
    nobody killed at all, and the first death that does happen may be a day-one lynch —
    hours of game later, or never.
    """
    if session_data.get("nudged"):
        return
    # Set before the send and whether or not anybody is missing: this is the *moment*
    # passing, not the message succeeding, and a game where everybody revealed must not
    # bank its turn for later.
    session_data["nudged"] = True

    def names(ids):
        return ", ".join(_mention_player(session_data, uid) for uid in ids)

    missing = _unrevealed(session_data)
    modelless = _without_model(session_data)
    if not missing and not modelless:
        return

    lines = []
    if missing:
        lines.append(t.STANDIN_NUDGE_NO_ROLE.format(names=names(missing)))
    if modelless:
        lines.append(t.STANDIN_NUDGE_NO_MODEL.format(names=names(modelless)))
    logger.info("standin_nudge", chat_id=chat_id, no_role=len(missing), no_model=len(modelless))
    await context.bot.send_message(
        chat_id=chat_id,
        text="\n".join(lines),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )


async def dead_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """`/dead <player>` or a reply — mark one player dead and run what that triggers."""
    session_data = _session_for(update, context)
    if session_data is None:
        return

    message = update.message
    logger.info(
        "command",
        command="dead",
        user_id=message.from_user.id,
        user=unidecode(message.from_user.first_name),
        args=context.args,
    )

    pointed, _ = _pointed_at(message, session_data)
    target_id = pointed[0] if pointed else _replied_player(update, session_data)
    if target_id is None and context.args:
        await message.reply_text(t.STANDIN_UNKNOWN_TARGET, parse_mode=ParseMode.HTML)
        return
    if target_id is None:
        # Bare /dead is the commonest case by far — you have just been killed and you are
        # the one holding the phone. Making that the one form that needs an argument was
        # backwards.
        target_id = message.from_user.id

    entry = session.player(session_data, target_id)
    if not entry["alive"]:
        await message.reply_text(
            t.STANDIN_ALREADY_DEAD.format(name=_mention(target_id, entry["name"])), parse_mode=ParseMode.HTML
        )
        return

    session.set_alive(session_data, target_id, False)
    changes = session.apply_transforms(session_data)
    await _changed(context, message.chat.id, session_data)

    reply = t.STANDIN_DEAD_MARKED.format(name=_mention(target_id, entry["name"]))
    await message.reply_text(reply + _transform_lines(session_data, changes), parse_mode=ParseMode.HTML)


def _dead_rows(text):
    """(name, role_text) for every "… : 💀 Dead - the X" line in a roster."""
    rows = []
    for line in (text or "").splitlines():
        found = _DEAD_ROW.match(line.strip())
        if found is not None:
            rows.append((found.group("name").strip(), found.group("role").strip()))
    return rows


# --- The Arsonist's doused list --------------------------------------------
#
# Lives here rather than in a module of its own because everything it is worth doing with
# the list needs the roster: matching a printed name to a player, and rendering them as a
# tappable mention. Both helpers above are that roster's, and exporting them to a new
# module would spread the session's internals for one message.

# The game bot tells the arsonist in private prose: "You have already doused the house of:
# A and B and C". Only that line is matched — the question above it changes with what the
# arsonist can still do, while this phrasing is what carries the names.
_DOUSED_LINE = re.compile(r"doused the house of:\s*(?P<names>.+)", re.IGNORECASE)

# The separator, and also two letters inside some players' names.
_DOUSED_JOIN = " and "

# The same line in Persian ends "…آغشته به نفت کنید:" before the names, and its separator is
# the game's own `And` string — " و " — which is why the join travels with the pattern: the
# engine joins with whatever the group's language says, so the splitter has to be told.
_DOUSED_LINE_FA = re.compile(r"آغشته\s+به\s+نفت\s+کنید\s*:\s*(?P<names>.+)")
_DOUSED_JOIN_FA = " و "
_DOUSED_FORMATS = ((_DOUSED_LINE, _DOUSED_JOIN), (_DOUSED_LINE_FA, _DOUSED_JOIN_FA))

# An HTML mention arrives as a text_link pointing here.
_TG_USER_URL = re.compile(r"^tg://user\?id=(?P<id>\d+)")


def _printed_mentions(message):
    """Printed name -> user id for every player the *game bot* linked in this message.

    A forward keeps its entities, so when the game bot links the names the ids arrive with
    them and no name matching is needed at all — which is also the only way this works in a
    chat with no session running.

    Both spellings are read: a text_mention carries a whole User, and an HTML mention
    (`<a href="tg://user?id=…">`) arrives as a text_link. Offsets are UTF-16 units, and
    these names are made of emoji and script letters that cost two apiece — "𝒷ℯ𝒾 𓍼",
    "KAI ✨", "Anoop Krishna 🥉" are all real — so the span is sliced with utf16_piece
    rather than by character.
    """
    text = message.text if message.text is not None else (message.caption or "")
    units = utf16_units(text)
    found = {}
    for ent in list(message.entities or ()) + list(message.caption_entities or ()):
        piece = utf16_piece(units, ent.offset, ent.length).strip()
        if not piece:
            continue
        if ent.type == MessageEntity.TEXT_MENTION and ent.user is not None:
            found[piece] = ent.user.id
        elif ent.type == MessageEntity.TEXT_LINK:
            linked = _TG_USER_URL.match(getattr(ent, "url", "") or "")
            if linked is not None:
                found[piece] = int(linked.group("id"))
    return found


def _doused_owner(name, mentions, session_data):
    """The user id behind a printed name, or None.

    The message's own mention wins: it is the game bot naming the player outright, and it
    is right even for somebody the roster has never heard of. The roster is the fallback
    for a list printed as plain text.
    """
    uid = mentions.get(name.strip())
    if uid is not None:
        return uid
    if session_data is None:
        return None
    return _roster_row_owner(session_data, name)


def _split_doused(blob, mentions, session_data, join=_DOUSED_JOIN):
    """The names in "A and B and C", in the order the game bot printed them.

    " and " is the separator *and* a substring of names people really use, so "Sand and
    Ashes" is one house or two depending on who is in the game. Resolution is the only
    evidence available: a piece that names nobody is re-joined with the ones after it while
    that makes somebody the message or the roster knows. With neither to check against, the
    plain split stands — a guess backed by nothing is worse than the obvious reading.
    """
    pieces = blob.split(join)
    if not mentions and session_data is None:
        return [piece.strip() for piece in pieces if piece.strip()]

    names = []
    start = 0
    while start < len(pieces):
        end = start
        candidate = pieces[start].strip()
        while _doused_owner(candidate, mentions, session_data) is None and end + 1 < len(pieces):
            end += 1
            candidate = join.join(pieces[start : end + 1]).strip()
        if _doused_owner(candidate, mentions, session_data) is None:
            # Nothing resolved at any length, so keep the plain reading: an unrecognised
            # name is still a doused house and still has to be listed.
            candidate = pieces[start].strip()
            end = start
        if candidate:
            names.append(candidate)
        start = end + 1
    return names


async def doused_forward(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """A forwarded Arsonist doused list: count the houses and link them to the roster.

    No command, because the message arrives as a forward and asking someone to then reply
    to it with a verb would be a worse trade than reading it on sight. The text pattern is
    the gate — this handler sees every forward in the chat, so it has to be certain and
    silent about everything else.
    """
    message = update.message
    body = message.text or message.caption or ""
    found = join = None
    for pattern, separator in _DOUSED_FORMATS:
        found = pattern.search(body)
        if found is not None:
            join = separator
            break
    if found is None:
        return

    session_data = session.get(context.chat_data)
    mentions = _printed_mentions(message)
    names = _split_doused(found.group("names").strip(), mentions, session_data, join)
    if not names:
        return

    # The denominator is the living roster, because the arsonist douses living houses. It
    # is only printed when it can actually contain the count: a session started from an
    # older player list, or one /dead was over-used on, has fewer names than the game does,
    # and "Doused (8/5)" is worse than no denominator at all.
    alive = None
    if session_data is not None:
        alive = sum(1 for _, entry in session.players_in_order(session_data) if entry["alive"])
    if alive is None or alive < len(names):
        msg = t.STANDIN_DOUSED_HEADER_LOOSE.format(count=len(names))
    else:
        msg = t.STANDIN_DOUSED_HEADER.format(count=len(names), alive=alive)

    linked = 0
    for name in names:
        uid = _doused_owner(name, mentions, session_data)
        if uid is None:
            # Escaped here for the same reason every other name is: players really are
            # called things like "ᐝѕнαяиαѕ <🌸>".
            msg += t.STANDIN_DOUSED_ROW.format(name=html.escape(name))
        else:
            linked += 1
            msg += t.STANDIN_DOUSED_ROW.format(name=_mention(uid, name))

    logger.info(
        "doused_parsed",
        chat_id=message.chat.id,
        user_id=message.from_user.id,
        houses=len(names),
        linked=linked,
        printed_mentions=len(mentions),
        session=session_data is not None,
    )
    await message.reply_text(msg, parse_mode=ParseMode.HTML, disable_web_page_preview=True)


def _read_roster(roster, session_data=None):
    """What a game bot's player list says about who is alive.

    Returns (alive_ids, found, claimed, total). Alive players are the mentions: the game
    bot links every living player's name and leaves the dead as plain text, so this needs
    no text parsing at all. With a session, the mentions are narrowed to players it already
    knows — somebody who joined the game after it started is not ours to mark alive, and a
    list naming them fails the count check rather than being half-applied.

    **`alive_ids` is None when the list disagrees with its own header**, which is the guard
    the whole reset rests on. `found`, `claimed` and `total` come back either way so a
    refusal can quote all three; `claimed` and `total` are the header's own strings, or "?"
    when there was no header to read.
    """
    mentioned, _ = mentioned_users(roster)
    alive_ids = [uid for uid, _ in mentioned]
    if session_data is not None:
        alive_ids = [uid for uid in alive_ids if session.player(session_data, uid) is not None]
    counts = _ROSTER_COUNTS.search(roster.text or roster.caption or "")
    claimed = counts.group("alive") if counts else "?"
    total = counts.group("total") if counts else "?"
    if counts is None or int(claimed) != len(alive_ids):
        return None, len(alive_ids), claimed, total
    return alive_ids, len(alive_ids), claimed, total


async def _follow_roster(context, chat_id, session_data, roster, alive_ids):
    """Apply a read player list to the session wholesale. Returns what it changed.

    (died, revived, learned, changes) — `learned` being the display names whose role a
    death notice taught us, and `changes` the transforms those deaths triggered.
    """
    died, revived = session.sync_alive(session_data, alive_ids)

    # Dead rows name the role the player was. They carry no user id — the game bot stops
    # linking a player once they are out — so they are matched by display name, and an
    # ambiguous or unknown one skips *the role* only. Aliveness came from the mentions
    # above and is never at risk from this.
    learned = []
    for name, role_text in _dead_rows(roster.text or roster.caption or ""):
        uid = _roster_row_owner(session_data, name)
        if uid is None:
            continue
        entry = session.player(session_data, uid)
        if entry["roles"]:
            continue
        resolved = roles.resolve(role_text)
        if resolved:
            session.set_roles(session_data, uid, resolved)
            learned.append(entry["name"])

    changes = session.apply_transforms(session_data)
    _remember_table(context, session_data)
    await _changed(context, chat_id, session_data)
    return died, revived, learned, changes


async def follow_roster_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """`/ad` in reply to the game bot's roster — follow it wholesale.

    A **full reset**, not a diff: the game bot's list is the authority, so anyone it shows
    as alive *is* alive, including a player a mistyped /dead killed off. Being able to undo
    that matters more than guarding against a misparse — and the roster's own header is a
    better guard anyway, so a list whose counts disagree with what we read changes nothing
    at all. Half-applying a roster would be worse than refusing one.
    """
    session_data = _session_for(update, context)
    if session_data is None:
        return

    message = update.message
    logger.info("command", command="ad", user_id=message.from_user.id, user=unidecode(message.from_user.first_name))

    replied = message.reply_to_message
    if replied is None:
        await message.reply_text(t.STANDIN_AD_USAGE, parse_mode=ParseMode.HTML)
        return

    alive_ids, found, claimed, total = _read_roster(replied, session_data)
    if alive_ids is None:
        await message.reply_text(
            t.STANDIN_AD_MISMATCH.format(
                claimed=claimed,
                total=total,
                found=found,
                plural="" if found == 1 else "s",
            ),
            parse_mode=ParseMode.HTML,
        )
        return

    _learn_game_bot(context, replied)
    died, revived, learned, changes = await _follow_roster(context, message.chat.id, session_data, replied, alive_ids)

    if not died and not revived and not learned and not changes:
        await message.reply_text(t.STANDIN_AD_NO_CHANGE, parse_mode=ParseMode.HTML)
        return

    def names(ids):
        return ", ".join(_mention_player(session_data, uid) for uid in ids)

    reply = t.STANDIN_AD_SUMMARY
    if died:
        reply += t.STANDIN_AD_DIED.format(names=names(died))
    if revived:
        reply += t.STANDIN_AD_REVIVED.format(names=names(revived))
    if learned:
        reply += t.STANDIN_AD_ROLES_LEARNED.format(names=", ".join(learned))
    reply += _transform_lines(session_data, changes)
    await message.reply_text(reply, parse_mode=ParseMode.HTML)


# --- /steal ----------------------------------------------------------------


async def steal_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """`/steal <player>` — the Thief's theft, as one command instead of two /roles.

    Swaps both roles, so the robbed player becomes the new Thief, and carries the role
    model across with the role it belongs to: a stolen Wild Child means nothing without
    whoever the Wild Child was watching.
    """
    session_data = _session_for(update, context)
    if session_data is None:
        return

    message = update.message
    user = message.from_user
    logger.info("command", command="steal", user_id=user.id, user=unidecode(user.first_name), args=context.args)

    thief = session.player(session_data, user.id)
    if "thief" not in thief["roles"]:
        await message.reply_text(t.STANDIN_STEAL_NOT_THIEF, parse_mode=ParseMode.HTML)
        return

    pointed, _ = _pointed_at(message, session_data)
    target_id = pointed[0] if pointed else _replied_player(update, session_data)
    if target_id is None:
        await message.reply_text(
            t.STANDIN_STEAL_USAGE if not context.args else t.STANDIN_UNKNOWN_TARGET, parse_mode=ParseMode.HTML
        )
        return

    target = session.player(session_data, target_id)
    if not target["roles"]:
        await message.reply_text(
            t.STANDIN_MODEL_NEEDS_ROLE.format(name=_mention(target_id, target["name"])),
            parse_mode=ParseMode.HTML,
        )
        return
    if any(roles.has_tag(role_id, roles.STEAL_IMMUNE) for role_id in target["roles"]):
        await message.reply_text(
            t.STANDIN_STEAL_IMMUNE.format(name=_mention(target_id, target["name"]), role=_role_label(target)),
            parse_mode=ParseMode.HTML,
        )
        return

    stolen = _role_label(target)
    session.swap_roles(session_data, user.id, target_id)
    await _changed(context, message.chat.id, session_data)
    await message.reply_text(
        t.STANDIN_STEAL_DONE.format(
            thief=_mention(user.id, thief["name"]), role=stolen, name=_mention(target_id, target["name"])
        ),
        parse_mode=ParseMode.HTML,
    )


# --- The Possible Achievements post ----------------------------------------

# Telegram caps a message at 4096 characters, and this list is the one thing here that can
# genuinely overrun it: sixteen players with twenty-odd reachable achievements each is well
# past it. So the renderer degrades in steps rather than truncating blindly — first fewer
# rows each, then only the certain ones — because dropping *players* would be the one
# outcome nobody could work around, while dropping the least certain rows still leaves
# everyone able to see where they stand.
_LIST_LIMIT = 3900

# One number per rung, and it caps both the rows under a player and the names under a
# group section. The two used to be separate in the worst way: rows were capped and the
# sections were not, so in a twenty-four player game the sections were a quarter of the
# message and could not be made to give any of it back.
#
# The rungs run down to one row each *before* the certain-only pass below, because that
# pass removes players — a player whose achievements are all uncertain vanishes from a
# list that is supposed to be about everyone. One row each says less about each player;
# the other says nothing at all about some of them. That ordering is why a twenty-four
# player game now shows every player instead of collapsing to a few hundred characters.
_ROW_LADDER = (None, 8, 5, 3, 2, 1)

# Telegram counts the message a client *displays*, not the markup that produced it, and
# here the two are nothing like the same length: every name in the post is a tg:// mention,
# so a sixteen-player game carries well over two thousand characters of <a href> nobody
# ever sees. Measuring the raw string would degrade the list to fit a limit it never came
# near. Entities are unescaped for the same reason — "&amp;" is one character on screen.
_TAG = re.compile(r"<[^>]+>")


def _visible_len(msg):
    """The length Telegram will hold the message to."""
    return len(html.unescape(_TAG.sub("", msg)))


def _entry_sort_key(entry):
    """The rows about who you are now, then the ones needing a role change.

    A stable sort, so within each half the catalogue's own order survives — which is
    /achievements order, and the order /roll and /info read back.
    """
    return 1 if entry["swing"] else 0


def list_contents(session_data):
    """Everything the post can say, before any trimming: (per_player, groups).

    The post is a *view* of this, and a trimmed one — so /info and /roll read this rather
    than the message they are replying to (see handlers/achievements.py). Parsing the
    rendered text was exact only while the whole list fitted in one message, and a roll
    drawn from three of a player's nine rows is a wrong answer nobody can see.

    `per_player` is [(user_id, name, [entry, ...])] in roster order, the rows a player can
    reach as they are first; `groups` is [(achievement, [(user_id, name), ...])] for the
    roleless ones.
    Both are already filtered — the dead, the alts, and anything a player has earned are
    gone — so a renderer decides only how much of this to show, never what is true.
    """
    revealed = session.revealed_roles(session_data)
    # The facts go in alongside the roles because several achievements stop being possible
    # the moment the game names a couple or a role model, and nothing about a composition
    # can see that -- see feasibility.Facts.
    feasible, shared = feasibility.feasible(revealed, db.get_rules(), session.player_facts(session_data))

    per_player = []
    for uid, player_entry in session.players_in_order(session_data):
        if not player_entry["alive"] or not player_entry["roles"] or db.is_alt_account(uid):
            continue
        # Nobody is hunting an achievement they already hold, so what a player has earned
        # is dropped before anything else. This is why the roster's attained lists are
        # fetched at /gs: without them the post is a list of things half the room finished
        # months ago.
        entries = [
            entry
            for entry in sorted(feasible.get(uid, []), key=_entry_sort_key)
            if not session.already_has(session_data, uid, entry["name"])
        ]
        if entries:
            per_player.append((uid, player_entry["name"], entries))

    # Every living player is a candidate for these, revealed or not — they depend on no
    # role, so a player who has not said what they are is as able to earn one as anybody.
    # An achievement nobody is missing is left out rather than named with an empty list.
    groups = []
    for entry in shared:
        eligible = [
            (uid, player_entry["name"])
            for uid, player_entry in session.players_in_order(session_data)
            if player_entry["alive"]
            and not db.is_alt_account(uid)
            and not session.already_has(session_data, uid, entry["name"])
        ]
        if eligible:
            groups.append((entry["name"], eligible))

    return per_player, groups


def reply_contents(chat_data, message):
    """What our own Possible Achievements post lists — or None if `message` is not it.

    Shaped exactly as handlers/achievements.py parses a post, (per_player, groups,
    mentions), because the whole point is that it stands in for the parsing. The message
    is a *trimmed* view of the session, so a /roll read off the text can draw from three
    of a player's nine rows with nothing on screen to say the other six existed.

    `mentions` names everybody at the table rather than only the players the post had room
    for, so a candidate trimmed out of the message is still tappable in the result.
    """
    if message is None:
        return None
    session_data = session.get(chat_data)
    if session_data is None or message.message_id != session_data.get("list_message_id"):
        return None

    per_player, groups = list_contents(session_data)
    return (
        [(name, [entry["name"] for entry in entries]) for _uid, name, entries in per_player],
        {name: [player for _uid, player in eligible] for name, eligible in groups},
        {entry["name"]: uid for uid, entry in session.players_in_order(session_data)},
    )


def _without_swing(entries):
    """Only what a player can reach as the role they are. The last-resort pass drops the rest.

    The rows behind a role change are what a post gives up first when even one row each
    will not fit: "you could get this if the wolves eat you" is the least of what anybody
    came to the post for.
    """
    return [entry for entry in entries if not entry["swing"]]


def _player_block(uid, name, entries, cap):
    """One player's part of the post: their name, then their rows."""
    out = t.STANDIN_LIST_PLAYER.format(name=_mention(uid, name))
    shown = entries if cap is None else entries[:cap]
    for entry in shown:
        template = t.STANDIN_LIST_ROW_SWING if entry["swing"] else t.STANDIN_LIST_ROW
        out += template.format(name=html.escape(entry["name"]))
    if len(entries) > len(shown):
        out += t.STANDIN_LIST_MORE.format(count=len(entries) - len(shown))
    return out + "\n\n"


def _group_block(name, eligible, cap):
    """One roleless achievement, and who can still get it.

    The count in the heading is of everyone eligible, never of the names that fitted — it
    is the answer to "how many are still in for this", and a capped one would be wrong.
    """
    shown = eligible if cap is None else eligible[:cap]
    names = ", ".join(_mention(uid, player_name) for uid, player_name in shown)
    if len(eligible) > len(shown):
        names += t.STANDIN_LIST_GROUP_MORE.format(count=len(eligible) - len(shown))
    return t.STANDIN_LIST_GROUP_HEADER.format(
        name=html.escape(name), count=len(eligible)
    ) + t.STANDIN_LIST_GROUP_NAMES.format(names=names)


def _build_list(session_data, contents, cap, include_swing):
    """One rendering attempt. See _LIST_LIMIT for why there is more than one."""
    per_player, groups = contents
    msg = t.STANDIN_LIST_HEADER
    listed = 0

    for uid, name, entries in per_player:
        if not include_swing:
            entries = _without_swing(entries)
        if not entries:
            continue
        listed += 1
        msg += _player_block(uid, name, entries, cap)

    # The sections are never dropped, only capped: they belong to no role, so nothing in
    # them can be reached "only by turning" and there is no half of them to give up.
    sections = ""
    for name, eligible in groups:
        sections += _group_block(name, eligible, cap)

    revealed, total = session.revealed_count(session_data)
    if not listed and not sections:
        msg += t.STANDIN_LIST_NOBODY if not revealed else t.STANDIN_LIST_NOTHING_POSSIBLE

    msg += sections
    msg += t.STANDIN_LIST_FOOTER.format(revealed=revealed, total=total)
    if not include_swing:
        msg += t.STANDIN_LIST_TRIMMED
    return msg


def render_list(session_data):
    """The Possible Achievements post: (html, keyboard), as render_state returns.

    Byte-compatible with the game's own manager — an unindented player name, then indented
    " - " rows — so replying to it with /info returns the cards, exactly as it does for the
    incumbent's post. The status markers sit *after* the dash for the same reason.

    The keyboard is a button to the full list in PM, and it is there only when this
    rendering had to leave something out. A pager offering exactly what is already on the
    screen is a button that does nothing.
    """
    contents = list_contents(session_data)

    for cap in _ROW_LADDER:
        msg = _build_list(session_data, contents, cap, include_swing=True)
        if _visible_len(msg) <= _LIST_LIMIT:
            return msg, _full_list_keyboard(cap is not None)
    # Still too long with one row each: drop everything behind a role change and say so,
    # rather than let Telegram reject the message and leave the list frozen at its last edit.
    msg = _build_list(session_data, contents, 3, include_swing=False)
    if _visible_len(msg) > _LIST_LIMIT:
        msg = _truncate(msg)
    return msg, _full_list_keyboard(True)


def _full_list_keyboard(trimmed):
    """The one button on the post, when there is more of it to see."""
    if not trimmed:
        return None
    return InlineKeyboardMarkup([[InlineKeyboardButton(t.STANDIN_FULL_BUTTON, callback_data=FULL_LIST_CALLBACK)]])


# --- The full list, paged privately ----------------------------------------


def full_list_pages(session_data):
    """The whole list, nothing capped and nothing dropped, split into messages.

    Split on block boundaries, so a player's rows are never divided across two pages and
    the section naming everyone who can get a roleless achievement stays with its heading.
    Every page carries the header and the footer: they are read one at a time rather than
    scrolled through as one message, so a page has to stand on its own.
    """
    per_player, groups = list_contents(session_data)
    blocks = [_player_block(uid, name, entries, None) for uid, name, entries in per_player]
    blocks += [_group_block(name, eligible, None) for name, eligible in groups]

    revealed, total = session.revealed_count(session_data)
    if not blocks:
        blocks = [t.STANDIN_LIST_NOBODY if not revealed else t.STANDIN_LIST_NOTHING_POSSIBLE]
    footer = t.STANDIN_LIST_FOOTER.format(revealed=revealed, total=total)
    # The page counter is not known until the pages are counted, so room is set aside for
    # it rather than measured. Thirty characters is "Page 100 of 100" twice over.
    room = _LIST_LIMIT - _visible_len(t.STANDIN_LIST_HEADER) - _visible_len(footer) - 30

    bodies, current, used = [], "", 0
    for block in blocks:
        length = _visible_len(block)
        if current and used + length > room:
            bodies.append(current)
            current, used = "", 0
        current += block
        used += length
    bodies.append(current)

    pages = []
    for index, body in enumerate(bodies):
        page = t.STANDIN_LIST_HEADER + body + footer
        page += t.STANDIN_FULL_PAGE_FOOTER.format(index=index + 1, total=len(bodies))
        # One block can be bigger than a whole message on its own — a group section naming
        # a table of sixty — and no amount of splitting between blocks helps.
        pages.append(page if _visible_len(page) <= _LIST_LIMIT else _truncate(page))
    return pages


def _full_list_page_keyboard(chat_id, index, total):
    """Prev/Next, wrapping, so the keyboard keeps its shape at both ends of the list.

    The chat id rides in the button because these taps land in the reader's *private*
    chat, where `context.chat_data` is that conversation's and the game's session is
    somewhere else entirely.
    """
    if total == 1:
        return None

    def page(target):
        return "{}{}:{}".format(_FULL_LIST_PREFIX, chat_id, target % total)

    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(t.STANDIN_FULL_PREV, callback_data=page(index - 1)),
                InlineKeyboardButton(t.STANDIN_FULL_NEXT, callback_data=page(index + 1)),
            ]
        ]
    )


async def full_list_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """The full-list button on the post, and the Prev/Next of the pager it opens.

    Two shapes reach here. A bare `standin:full` is the button in the group, where
    `context.chat_data` is the game's own; it opens page one in the tapper's PM rather
    than paging the post, because the post is one shared message that sixteen people are
    watching and a page number on it would belong to whoever pressed a button last.
    `standin:full:<chat_id>:<page>` comes from that private message, and is why the chat
    id has to be carried: PTB hands a handler the chat_data of the chat the *button* is
    in, which by then is a conversation with one person in it.

    Pages are rendered from the session on every tap rather than from a copy taken when
    the pager opened, so a page turned two minutes into a game shows the game as it is
    now — and the session having ended is the one thing a page cannot be turned to.
    """
    query = update.callback_query
    user = query.from_user
    opening = query.data == FULL_LIST_CALLBACK

    if opening:
        chat_id = query.message.chat.id
        session_data = session.get(context.chat_data)
        index = 0
    else:
        raw_chat, _, raw_index = query.data[len(_FULL_LIST_PREFIX) :].partition(":")
        chat_id = int(raw_chat)
        session_data = session.get(context.application.chat_data.get(chat_id) or {})
        index = int(raw_index) if raw_index.isdigit() else 0

    logger.info(
        "callback",
        command="standin_full",
        user_id=user.id,
        user=unidecode(user.first_name),
        chat_id=chat_id,
        page=index,
        ended=session_data is None,
    )

    if session_data is None:
        await query.answer(t.STANDIN_FULL_ENDED, show_alert=True)
        return

    pages = full_list_pages(session_data)
    # Modulo rather than a bounds check: a death or a reveal between taps can change how
    # many pages there are, and the index in the button was written before that happened.
    index %= len(pages)
    keyboard = _full_list_page_keyboard(chat_id, index, len(pages))

    if not opening:
        try:
            await query.edit_message_text(
                pages[index], reply_markup=keyboard, parse_mode=ParseMode.HTML, disable_web_page_preview=True
            )
        except BadRequest as err:
            # Two taps raced and the page is already the one being asked for.
            if _UNMODIFIED.search(str(err)) is None:
                logger.warning("standin_full_page_failed", chat_id=chat_id, error=str(err))
        await query.answer()
        return

    try:
        await context.bot.send_message(
            chat_id=user.id,
            text=pages[index],
            reply_markup=keyboard,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
    except Exception:
        # Almost always that they have never started the bot in PM, so there is no chat to
        # send to. A callback answer cannot carry a button, so the alert spells out the fix.
        await query.answer(t.STANDIN_FULL_NO_PM, show_alert=True)
        return
    await query.answer(t.STANDIN_FULL_SENT)


def _truncate(msg):
    """Cut a post that will not fit however it is rendered, on a line boundary.

    Only a table whose names are near the length Telegram allows gets here, and what is
    left is mostly headings. It is still the right answer: the alternative is a message
    Telegram refuses, and a refused edit leaves the list showing something older with
    nothing to say why. Cut between lines so the last thing standing is never half a name.
    """
    budget = _LIST_LIMIT - _visible_len(t.STANDIN_LIST_TOO_LONG)
    kept, used = [], 0
    for line in msg.splitlines(keepends=True):
        length = _visible_len(line)
        if used + length > budget:
            break
        kept.append(line)
        used += length
    return "".join(kept) + t.STANDIN_LIST_TOO_LONG


# --- Scheduling: one trailing debounce per chat ----------------------------

# Reveals arrive in a burst — sixteen players typing /role within a minute of each other —
# and every one of them changes both live messages. Editing on each would be sixteen edits
# a minute per message, which is how a bot meets Telegram's rate limiter.
#
# A *trailing* debounce is what the group asked for and is also the right shape: the first
# change schedules a publish five seconds out, and every change until then simply lands in
# the session and is picked up when it fires. Sixteen reveals in three seconds cost one
# edit, not sixteen, and nobody waits more than five seconds to see their reveal.
_DEBOUNCE_SECONDS = 5
_PUBLISH_JOB = "standin_publish:{}"

# A session that outlives its game keeps capturing /role in a chat where the real manager
# has come back online, which is worse than one that ended early — so it expires on
# silence, with a warning first so a quiet stretch mid-game is survivable.
_IDLE_WARNING_SECONDS = 10 * 60
# Five minutes rather than two. The warning lands in a chat that by definition has said
# nothing for ten minutes, so nobody is watching it: two minutes was short enough that a
# night phase, an argument or a slow lynch could use it all up, and the first anyone knew
# was a roster reading GAME ENDED. The buttons on the warning are the other half of this —
# a table that *is* still playing can now say so in one tap.
_IDLE_GRACE_SECONDS = 5 * 60
_IDLE_JOB = "standin_idle:{}"

# How long an ended session can still be picked up again. Long enough to cover the case
# this exists for — the game ended without anybody noticing, and somebody scrolls up a few
# minutes later — and short enough that the Restart button is gone before the *next* game
# starts, where tapping it would drag a finished roster over a live one.
_RESTART_SECONDS = 10 * 60
_RESTART_JOB = "standin_restart:{}"


def _job_queue(context):
    """The JobQueue, or None when the bot was built without one."""
    return getattr(context, "job_queue", None)


def _schedule_publish(context, chat_id):
    """Ask for a publish in five seconds, unless one is already pending."""
    queue = _job_queue(context)
    if queue is None:
        return
    name = _PUBLISH_JOB.format(chat_id)
    if queue.get_jobs_by_name(name):
        # Already pending. It will render whatever the session says when it fires, which
        # includes this change — re-scheduling would only push the whole burst later.
        return
    queue.run_once(_publish, _DEBOUNCE_SECONDS, chat_id=chat_id, name=name)


def _retry_seconds(error):
    """How long Telegram asked us to wait, as a number of seconds.

    PTB is mid-migration on this one: `retry_after` is a number today and warns that it
    becomes a `timedelta` in a future major version (opt in early with PTB_TIMEDELTA=1).
    Read both ways, because the alternative is finding out through a TypeError raised
    inside flood handling — the worst moment available for a new exception.
    """
    delay = error.retry_after
    return delay.total_seconds() if hasattr(delay, "total_seconds") else delay


def _postpone_publish(context, chat_id, seconds):
    """Flood control: push the next publish past the window Telegram named.

    Replaces whatever was pending rather than adding to it — a publish already scheduled
    five seconds out would land inside the same window and be refused the same way. The
    live messages are only *late*, and this is what makes them late rather than stuck at
    their last successful edit until somebody happens to reveal a role.

    A second past the window because the two clocks are not the same one, and being early
    costs another refusal and another wait.
    """
    queue = _job_queue(context)
    if queue is None:
        return
    name = _PUBLISH_JOB.format(chat_id)
    for job in queue.get_jobs_by_name(name):
        job.schedule_removal()
    queue.run_once(_publish, seconds + 1, chat_id=chat_id, name=name)


def _schedule_idle(context, chat_id):
    """Restart the idle countdown. Any activity pushes the end of the session back."""
    queue = _job_queue(context)
    if queue is None:
        return
    name = _IDLE_JOB.format(chat_id)
    for job in queue.get_jobs_by_name(name):
        job.schedule_removal()
    queue.run_once(_idle_warning, _IDLE_WARNING_SECONDS, chat_id=chat_id, name=name)


def _schedule_restart_expiry(context, chat_id):
    """Start the clock on the Restart button an ending has just put up."""
    queue = _job_queue(context)
    if queue is None:
        return
    name = _RESTART_JOB.format(chat_id)
    for job in queue.get_jobs_by_name(name):
        job.schedule_removal()
    queue.run_once(_restart_expired, _RESTART_SECONDS, chat_id=chat_id, name=name)


def _cancel_restart_expiry(context, chat_id):
    """Stop that clock, because the window was used or a new game took its place."""
    queue = _job_queue(context)
    if queue is None:
        return
    for job in queue.get_jobs_by_name(_RESTART_JOB.format(chat_id)):
        job.schedule_removal()


async def _restart_expired(context):
    """The restart window closed: forget the session and take the button away."""
    set_job_language(context)
    chat_id = context.job.chat_id
    if session.get(context.chat_data) is not None:
        # Restarted, or a new /gs opened one. Either way this job is about a session that
        # is no longer the chat's, and editing the roster now would say GAME ENDED over a
        # game in progress.
        return
    if await _clear_restart(context, chat_id):
        logger.info("standin_restart_expired", chat_id=chat_id)


async def _clear_restart(context, chat_id):
    """Drop the archived session and the Restart button. True if there was one.

    The roster goes back to what it was before this feature existed: the record of a game,
    with no button on it. Rendered from the archived session on the way out, because it is
    about to stop existing and nothing else holds the message id.
    """
    _cancel_restart_expiry(context, chat_id)
    ended = session.discard(context.chat_data)
    if ended is None:
        return False
    message_id = ended.get("state_message_id")
    if message_id is not None:
        msg, _ = render_state(ended, ended=True)
        await _edit_live_message(
            context,
            "standin_roster_close_failed",
            ended,
            "state_fingerprint",
            chat_id=chat_id,
            message_id=message_id,
            text=msg,
            reply_markup=None,
        )
    return True


async def _changed(context, chat_id, session_data):
    """Record activity and schedule the messages to catch up. Called after every write."""
    session.touch(session_data, _now())
    _schedule_publish(context, chat_id)
    _schedule_idle(context, chat_id)


async def _post_list(context, chat_id, session_data):
    """Post the Possible Achievements list for the first time. Returns True if it landed.

    The one failure that is not cosmetic: without an id every later publish posts the list
    again instead of editing it. Reported and left unrecorded, so the next reveal retries
    rather than editing a message that is not there.
    """
    msg, keyboard = render_list(session_data)
    try:
        posted = await context.bot.send_message(
            chat_id=chat_id,
            text=msg,
            reply_markup=keyboard,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
    except RetryAfter as err:
        seconds = _retry_seconds(err)
        _postpone_publish(context, chat_id, seconds)
        logger.warning("standin_list_post_failed", chat_id=chat_id, retry_after=seconds)
        return False
    except (BadRequest, Forbidden) as err:
        logger.warning("standin_list_post_failed", chat_id=chat_id, error=str(err))
        return False
    if posted is None:
        return False
    session_data["list_message_id"] = posted.message_id
    session_data["list_fingerprint"] = _fingerprint(msg, keyboard)
    return True


async def _publish(context):
    """Bring both live messages up to date. The debounce's callback."""
    set_job_language(context)
    chat_id = context.job.chat_id
    session_data = session.get(context.chat_data)
    if session_data is None:
        # Ended between the schedule and the fire. Nothing to say.
        return

    if not await _refresh_state(context, chat_id, session_data):
        # Flood control, and the list edit below would meet the same window. Already
        # rescheduled; both messages catch up together when it reopens.
        return

    message_id = session_data.get("list_message_id")
    if message_id is None:
        await _post_list(context, chat_id, session_data)
        return
    msg, keyboard = render_list(session_data)
    await _edit_live_message(
        context,
        "standin_list_edit_failed",
        session_data,
        "list_fingerprint",
        chat_id=chat_id,
        message_id=message_id,
        text=msg,
        reply_markup=keyboard,
    )


# What reaches here is only what was worth saying at all — role_cmd answers a player's own
# first reveal with silence, which is what the opening minute of a thirty-five player game
# is made of. Changes and roles set for other people still arrive in bursts, though: a
# night that turns the Wild Child and the Cursed at once, somebody recording the roles of
# three players who just died. So the first is answered at once, quoted on the message that
# made the claim, and anything arriving in its wake is collected into one notice. Nothing
# is dropped — a change nobody was told about is a change somebody types again.
#
# The window is the publish debounce's, so the notice and the live list it describes land
# in the same breath rather than a few seconds apart saying the same thing.
_ROLE_BURST_SECONDS = _DEBOUNCE_SECONDS
_ROLE_BURST_JOB = "standin_roles:{}"


async def _confirm_role(context, message, session_data, target_id):
    """Read a role back: now, or with whatever else the next few seconds bring."""
    now = _now()
    told_at = session_data.get("role_told_at", 0)
    if now - told_at >= _ROLE_BURST_SECONDS or _job_queue(context) is None:
        # No queue means nothing would ever flush a buffer, so an immediate reply is the
        # only one that would arrive at all — a bot built without the job-queue extra says
        # everything it always said.
        session_data["role_told_at"] = now
        await _say_role(message, session_data, target_id)
        return

    # Keyed by player rather than simply appended: somebody correcting themselves twice
    # inside one window is named once, with the role they ended on.
    pending = [uid for uid in session_data.get("role_pending", ()) if uid != str(target_id)]
    pending.append(str(target_id))
    session_data["role_pending"] = pending
    _schedule_role_notice(context, message.chat.id, told_at + _ROLE_BURST_SECONDS - now)


async def _say_role(message, session_data, target_id):
    """The single-reveal confirmation, quoting the /role that asked for it."""
    entry = session.player(session_data, target_id)
    if entry is None:
        return
    template = t.STANDIN_ROLE_SET_AMBIGUOUS if len(entry["roles"]) > 1 else t.STANDIN_ROLE_SET
    await message.reply_text(
        template.format(name=_mention(target_id, entry["name"]), role=_role_label(entry)),
        parse_mode=ParseMode.HTML,
    )


def _schedule_role_notice(context, chat_id, seconds):
    """Ask for the collected notice when the window closes, unless one is already due."""
    queue = _job_queue(context)
    if queue is None:
        return
    name = _ROLE_BURST_JOB.format(chat_id)
    if queue.get_jobs_by_name(name):
        # Already pending, and it reads the buffer when it fires — re-scheduling would only
        # push the whole burst later, which is the debounce's mistake to avoid as well.
        return
    queue.run_once(_role_notice, max(seconds, 0), chat_id=chat_id, name=name)


def _postpone_role_notice(context, chat_id, seconds):
    """Push the collected notice out past a flood-control window.

    Replaces rather than skips, the way _postpone_publish does: this is called from inside
    the notice job itself, and whether a job that is *running* still answers to its own name
    is the scheduler's business, not something worth betting a lost confirmation on.
    """
    queue = _job_queue(context)
    if queue is None:
        return
    name = _ROLE_BURST_JOB.format(chat_id)
    for job in queue.get_jobs_by_name(name):
        job.schedule_removal()
    queue.run_once(_role_notice, seconds, chat_id=chat_id, name=name)


async def _role_notice(context):
    """The window closed: name everybody who revealed inside it, in one message."""
    set_job_language(context)
    chat_id = context.job.chat_id
    session_data = session.get(context.chat_data)
    if session_data is None:
        # Ended between the schedule and the fire. Nothing to confirm to anybody.
        return

    pending = session_data.pop("role_pending", [])
    rows = []
    ambiguous = False
    for uid in pending:
        # Read now rather than at reveal time, so a role corrected inside the window is
        # read back as it stands and never as the thing it briefly was.
        entry = session.player(session_data, uid)
        if entry is None or not entry["roles"]:
            continue
        ambiguous = ambiguous or len(entry["roles"]) > 1
        rows.append(t.STANDIN_ROLE_SET_MANY_ROW.format(name=_mention(uid, entry["name"]), role=_role_label(entry)))
    if not rows:
        return

    msg = t.STANDIN_ROLE_SET_MANY + "".join(rows)
    if ambiguous:
        msg += t.STANDIN_ROLE_SET_MANY_AMBIGUOUS
    try:
        await context.bot.send_message(
            chat_id=chat_id, text=msg, parse_mode=ParseMode.HTML, disable_web_page_preview=True
        )
    except RetryAfter as err:
        # Put the burst back and try past the window. A confirmation is cosmetic, but one
        # silently swallowed by flood control would leave a player believing their /role
        # never landed — and retyping it is exactly what this is trying to stop.
        seconds = _retry_seconds(err)
        arrived = [uid for uid in session_data.get("role_pending", ()) if uid not in pending]
        session_data["role_pending"] = pending + arrived
        _postpone_role_notice(context, chat_id, seconds + 1)
        logger.warning("standin_role_notice_failed", chat_id=chat_id, retry_after=seconds)
        return
    except (BadRequest, Forbidden) as err:
        logger.warning("standin_role_notice_failed", chat_id=chat_id, error=str(err))
        return
    session_data["role_told_at"] = _now()


async def _idle_warning(context):
    """Ten minutes of silence: say the session is about to end, and set the grace timer.

    The two buttons are the point of the message. A table that has gone quiet mid-game has
    nobody typing commands — that is what put the warning here — so the only answer it was
    previously offered was to remember to type one within the grace period.
    """
    set_job_language(context)
    chat_id = context.job.chat_id
    if session.get(context.chat_data) is None:
        return
    await context.bot.send_message(
        chat_id=chat_id,
        text=t.STANDIN_IDLE_WARNING.format(minutes=_IDLE_WARNING_SECONDS // 60, grace=_IDLE_GRACE_SECONDS // 60),
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(t.STANDIN_IDLE_KEEP_BUTTON, callback_data=KEEP_CALLBACK),
                    InlineKeyboardButton(t.STANDIN_IDLE_END_BUTTON, callback_data=END_CALLBACK),
                ]
            ]
        ),
    )
    queue = _job_queue(context)
    if queue is not None:
        queue.run_once(_idle_end, _IDLE_GRACE_SECONDS, chat_id=chat_id, name=_IDLE_JOB.format(chat_id))


async def _idle_end(context):
    """The grace period ran out. End the session rather than leave it capturing /role."""
    set_job_language(context)
    chat_id = context.job.chat_id
    session_data = session.get(context.chat_data)
    if session_data is None:
        return
    session.end(context.chat_data)
    await _finish(context, chat_id, session_data)
    await context.bot.send_message(
        chat_id=chat_id,
        text=t.STANDIN_IDLE_ENDED.format(minutes=_RESTART_SECONDS // 60),
        parse_mode=ParseMode.HTML,
    )
    logger.info("standin_expired", chat_id=chat_id)


# --- /la -------------------------------------------------------------------


# --- /gm -------------------------------------------------------------------


async def _auto_confirmation(context, chat_id):
    """What to say when a chat switches to `/gm auto`, given what can actually happen.

    Two answers, because the automation depends on knowing which bot to follow, which this
    command cannot arrange. Silence would leave a group with the switch on, nothing
    happening, and no way to find out why.

    Adminness is deliberately not checked. It was, on the belief that Telegram delivers
    another bot's messages only to a group admin — but with Group Privacy Mode off this bot
    sees them without being one, and the check told groups where it already worked that it
    could not.
    """
    if context.chat_data.get(_GAME_BOT_KEY) is None:
        return t.STANDIN_GM_AUTO_UNLEARNED.format(username=html.escape(context.bot.username or ""))
    return t.STANDIN_GM_AUTO


async def game_management_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """`/gm [on|off|auto]` — hand this chat's game management to this bot, or take it back.

    Answered when addressed, and also bare once management is on, so `/gm off` can be typed
    the same way as everything else it governs. Turning it *on* needs the address, which is
    what stops a bare `/gm` in somebody else's room being ours to act on.

    `auto` is `on` plus running the session off the game bot's own messages — a third state
    rather than the meaning of `on`, so that a group already running games this way does not
    silently start having its rosters opened for it by a deploy.

    The group's own admins decide, not this bot's: it is a statement about their room.
    """
    message = update.message
    if not await _ours_to_answer(update, context):
        return

    user = message.from_user
    args = context.args
    logger.info("command", command="gm", user_id=user.id, user=unidecode(user.first_name), args=args)

    if message.chat.type not in ("group", "supergroup"):
        await message.reply_text(t.STANDIN_GM_GROUP_ONLY, parse_mode=ParseMode.HTML)
        return

    wanted = args[0].lower() if args else ""
    if wanted not in ("on", "off", _GM_AUTO):
        if is_auto(context):
            state = t.STANDIN_GM_STATE_AUTO
        elif is_managing(context):
            state = t.STANDIN_GM_STATE_ON
        else:
            state = t.STANDIN_GM_STATE_OFF
        await message.reply_text(t.STANDIN_GM_STATE.format(state=state), parse_mode=ParseMode.HTML)
        return

    # Asked only once a real change is on the table, so reading the state costs nobody an
    # API call. Bot admins are included for the same reason /gsend includes them.
    if not await is_chat_admin(context, message.chat.id, user.id) and not await is_admin_user(user.id):
        await message.reply_text(t.STANDIN_GM_ADMINS_ONLY, parse_mode=ParseMode.HTML)
        return

    context.chat_data[_GM_KEY] = _GM_AUTO if wanted == _GM_AUTO else wanted == "on"
    logger.info("standin_management", chat_id=message.chat.id, user_id=user.id, mode=wanted)
    if wanted == _GM_AUTO:
        await message.reply_text(await _auto_confirmation(context, message.chat.id), parse_mode=ParseMode.HTML)
        return
    if wanted == "on":
        await message.reply_text(t.STANDIN_GM_ON, parse_mode=ParseMode.HTML)
        return
    # Switching off mid-game leaves a pinned roster behind, which would be the one thing
    # nobody could undo without finding the message. Take it down with the permission.
    session_data = session.get(context.chat_data)
    if session_data is not None:
        await _unpin_state(context, message.chat.id, session_data)
    await message.reply_text(
        t.STANDIN_GM_OFF.format(username=html.escape(context.bot.username or "")), parse_mode=ParseMode.HTML
    )


# --- Driving the session from the game bot itself --------------------------
#
# Bot API 10.0 (May 2026) added bot-to-bot communication, and with it the manual half of
# this module became avoidable: /gs to open a roster, /ad to follow it and /gsend to close
# it were all somebody retyping what the game bot had just posted in the same chat.
#
# Telegram delivers another bot's *unaddressed* group messages only when all three of these
# hold, and tells us which one is missing by staying silent:
#
#   * Bot-to-Bot Communication Mode is on for this bot in @BotFather,
#   * this bot is an **admin** in the group,
#   * this bot's Group Privacy Mode is off.
#
# So nothing here can be assumed to arrive. A chat with /gm auto on and no delivery has to
# look like a chat with /gm off — silent — rather than broken, which is why all of this is
# additive: the three commands still work, and a human doing it by hand still wins.
#
# Loop prevention is a documented requirement of the feature, not a nicety, since two bots
# answering each other in a group has no natural end. Three things bound it: only the one
# learned game bot is ever read, a message id is acted on once, and the only path that
# costs API calls — opening a session, one stats lookup per player — has a floor under it.

# --- Languages ---------------------------------------------------------------
#
# Everything below that reads the game bot is matched against the game's own language
# files (`GreyWolfDev/Werewolf`, `Werewolf for Telegram/Languages/*.xml`), whose strings
# are the engine's `GetLocaleString` keys. English was the only one for a long time; Persian
# (`Persian Normal.xml`, code `fa`) is added beside it as an alternative in each pattern
# rather than as a second code path, because a message is told apart by its own words and a
# group's language is not something this bot is told. The two scripts cannot collide.
#
# The key each pattern is read from is named, so the next language is a matter of looking
# the same keys up in its file. A language file may also leave a key at its English default,
# which is why the English alternative is never removed.

# The game bot's closing message is the only one in the whole engine that carries this:
# "Game Length: 00:14:22", appended once, at game end. Matched instead of the win messages
# because those are GIF captions that differ in every one of the game's hundred-odd
# language variants, while this one is a single string in a single place. (`EndTime`; in
# Persian "مدت زمان بازی: 00:14:22".)
_GAME_OVER = re.compile(r"(?:Game\s+Length|مدت\s+زمان\s+بازی):\s*\d+:\d\d:\d\d")

# The end of a night, as the game bot announces it: a line that is nothing but "Day 3". The
# flavour above it is what a reader notices and is the wrong thing to match — it says
# whether anybody died, it is different again for a murderer, a harlot or a quiet night, and
# there is a translation of every variant. The day number is structural, printed once a day,
# and the same in every one of them. Like _ROSTER_COUNTS and _GAME_OVER, it is read in
# English and Persian only, and a group playing in another language never gets the nudge.
#
# Any day, not strictly Day 1: the nudge fires once per session anyway, so this reads as
# "the first night that ended while we were watching" — which is Day 1 in an ordinary game
# and still the right moment in a session that opened halfway through one.
#
# (`Day`; Persian "روز 3".)
_DAY_BREAKS = re.compile(r"^\s*(?:Day|روز)\s+\d+\s*$", re.MULTILINE)

# The other end of the same day. "Night has fallen." opens the message the game bot posts
# when the lynch phase is over — after a lynch, after a tie, and after a Pacifist talks the
# village out of one, which is three different messages with that one line in common.
#
# (`NightTime`; Persian "شب شد و ستاره تو آسمون نشسته!". Only the opening is matched, since
# the rest is the night's length and a sign-off.)
_NIGHT_FALLS = re.compile(r"Night has fallen|شب\s+شد\s+و\s+ستاره", re.IGNORECASE)

# A game bot posts a player list every phase it changed in, so the expensive path is worth
# a floor and the cheap ones are not: following a roster is local work plus an edit the
# publish debounce already coalesces, while opening a session is one stats API call per
# player. Sixty seconds is longer than a game takes to start twice.
_AUTO_OPEN_FLOOR_SECONDS = 60
_AUTO_OPEN_KEY = "game_bot_opened_at"
_AUTO_SEEN_KEY = "game_bot_seen_message_id"

# The engine says this as it starts dealing, and its player list follows five to ten
# seconds later — long enough for a table who have all just had their role in PM to type
# it into the group, at a bot that has no roster to record it against. So this line opens
# a buffer for those reveals rather than a session: there is nobody to open a session for
# yet, and the roster that arrives next is what says who was playing (see session.py's
# early-reveal section, and _early_role below).
#
# (`StartingGameWait`; Persian "ایول بازی شروع شد 😃 …".) A group playing in a language not
# listed above keeps what it has: reveals typed before the roster are lost, as they were for
# everybody until now.
_GAME_STARTING = re.compile(r"Game\s+is\s+starting|بازی\s+شروع\s+شد", re.IGNORECASE)

# How long a reveal is held for a roster that has not come. The gap this exists to cover is
# five to ten seconds, so a minute is generous rather than tight — and everything past it is
# risk with nothing to show for it: role claims go stale in a running game, and a buffer
# nobody ever opened a session for is the wreckage of a game that is long over. A chat that
# opens its sessions by hand and takes longer than this to type `/gs` loses nothing it had
# before: the reveals are dropped exactly as they always were.
_EARLY_ROLE_SECONDS = 60


class _SenderIsBot(filters.MessageFilter):
    """Messages another bot posted. PTB has no filter for this, because until Bot API 10.0
    there was no such update to filter: a bot never saw another bot speak."""

    __slots__ = ()

    def filter(self, message):
        return bool(message.from_user is not None and message.from_user.is_bot)


FROM_A_BOT = _SenderIsBot(name="wwstatsbot.FROM_A_BOT")


async def game_bot_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Everything another bot says in a group arrives here, and goes no further.

    Registered ahead of every command handler and always stopping the update, which is what
    makes enabling bot-to-bot communication safe rather than a new way to be driven. The
    command words this module answers belong to the *real* manager and several are answered
    bare once /gm is on, so a bot in the room posting `/gs` or `/gm off` — for its own
    reasons, or by echoing somebody — would otherwise be issuing them to us. Nothing else in
    this bot has ever seen a bot's message and nothing else should start.

    The stop is unconditional, and the work is wrapped, because PTB hands an update to the
    *next* handler group when an error handler does not claim it: an exception in here would
    otherwise leak the message into exactly the handlers this exists to shield.
    """
    try:
        await _drive_session(update, context)
    except Exception:
        # Nothing but the stop may follow this, so the log line reads nothing off the
        # update: raising while reporting a failure would skip the stop and leak the
        # message into the very handlers this shields.
        logger.exception("game_bot_message_failed")
    raise ApplicationHandlerStop


async def _drive_session(update, context):
    """Open, follow or close this chat's session from what the game bot just said.

    Also the one thing here that happens *before* a session exists: the announcement that
    roles are being dealt opens the buffer `_early_role` writes into.
    """
    message = update.message
    if message is None or message.chat.type not in ("group", "supergroup"):
        return
    # Cheapest first, and all of it is answered out of chat_data: a chat that has not asked
    # for this must cost nothing to skip, because with the switch off this handler still
    # sees every message every bot in the room posts.
    if not is_managing(context):
        return
    sender = message.from_user
    if sender is None or sender.id == context.bot.id:
        return
    if sender.id != context.chat_data.get(_GAME_BOT_KEY):
        # Another bot in the room, or one nobody has pointed us at yet. A roster-shaped
        # message is not proof of anything — see _learn_game_bot.
        return

    session_data = session.get(context.chat_data)
    body = message.text or message.caption or ""

    # Read under a plain `/gm on` as well as under auto, and ahead of the auto gate for
    # that reason: a chat that opens its sessions by hand has the *longer* gap to lose
    # reveals in, since /gs waits for somebody to notice. It costs one chat_data write per
    # game — the buffer opening — and nothing at all thereafter, which is why the seen-id
    # bookkeeping below stays on the auto side.
    if session_data is None and _GAME_STARTING.search(body):
        if session.open_early(context.chat_data, _now(), _EARLY_ROLE_SECONDS):
            logger.info("standin_early_opened", chat_id=message.chat.id)
        return

    if not is_auto(context):
        return
    if context.chat_data.get(_AUTO_SEEN_KEY) == message.message_id:
        return
    context.chat_data[_AUTO_SEEN_KEY] = message.message_id

    # The ending is checked first because the closing message carries a player list of its
    # own — a "Players Alive: 3 / 12" header over every player, the dead ones mentioned too
    # — and reading that as a roster would raise the dead in the last thing anybody sees.
    # The count guard in _read_roster refuses it as well; this is the reason it never gets
    # that far.
    if _GAME_OVER.search(body):
        if session_data is not None:
            session.end(context.chat_data)
            await _finish(context, message.chat.id, session_data)
            logger.info("standin_auto_ended", chat_id=message.chat.id)
        return

    if session_data is not None:
        # The game bot speaking is the game still running, whatever it said. The idle timer
        # counted only what the *table* typed and what changed the roster, so a quiet game
        # under auto — everybody revealed, nobody dying for a few phases — was warned and
        # then ended mid-round while the game bot announced every day and night of it. The
        # engine posts at least once a phase, so ten minutes without a word from it is a
        # game that has actually stopped, and the timer is still there for that.
        session.touch(session_data, _now())
        _schedule_idle(context, message.chat.id)

    if session_data is not None and _DAY_BREAKS.search(body):
        # Checked before the roster because it is cheaper and because this message is not
        # one: falling through would only reach the "could not read it" log.
        await _nudge_missing(context, message.chat.id, session_data)
        return

    if session_data is not None and _NIGHT_FALLS.search(body):
        await _night_fell(context, message.chat.id, session_data)
        return

    alive_ids, found, claimed, _ = _read_roster(message, session_data)
    if alive_ids is None:
        # Everything else the game bot says, which is most of what it says. Logged rather
        # than answered: an automatic path that complained about every message it could not
        # read would be a bot talking over a game.
        if claimed != "?":
            logger.info("standin_auto_roster_ignored", chat_id=message.chat.id, claimed=claimed, found=found)
        return

    if session_data is None:
        if _now() - (context.chat_data.get(_AUTO_OPEN_KEY) or 0) < _AUTO_OPEN_FLOOR_SECONDS:
            logger.info("standin_auto_open_throttled", chat_id=message.chat.id)
            return
        context.chat_data[_AUTO_OPEN_KEY] = _now()
        # started_by is this bot: nobody started this one, and the roster message it posts
        # is the only announcement it needs.
        await _open_session(context, message.chat.id, context.bot.id, message)
        return

    _, _, _, changes = await _follow_roster(context, message.chat.id, session_data, message, alive_ids)
    logger.info("standin_auto_followed", chat_id=message.chat.id, alive=len(alive_ids))
    # Deaths need no announcement — the roster message shows them a few seconds later. A
    # transform does: it is the one thing in a follow that nobody in the chat can see for
    # themselves, and it was only ever visible as part of /ad's reply.
    if changes:
        await context.bot.send_message(
            chat_id=message.chat.id,
            text=_transform_lines(session_data, changes).strip(),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )


# --- Lynch order -----------------------------------------------------------
#
# All three commands answer **only when addressed** — /lo@wwstatsbot, never a bare /lo.
# These are short words another bot in the room may well own, and the cost of guessing
# wrong is answering somebody else's command in a running game. Being addressed also
# changes what silence means: a chat with no session is *told* so, rather than ignored,
# because somebody who named this bot outright is owed an answer.

# A typed order is stored in the session and re-rendered on every /lo, so its length is
# capped here rather than discovered when Telegram refuses a 4096-character reply. Room
# for a long roster with notes against each name, and nothing like a pasted essay.
_LYNCH_ORDER_MAX = 1000


def _lynch_written(context, chat_id, session_data):
    """Record a lynch-order change as activity.

    Not _changed(): that also schedules a publish, and the lynch order appears in neither
    live message, so there would be nothing to publish. The idle timer does matter — a
    group setting the order is plainly still playing, and the session must not expire
    underneath them.

    Takes a chat id rather than the message, because night falling writes the order too and
    there is no message of ours in that.
    """
    session.touch(session_data, _now())
    _schedule_idle(context, chat_id)


def _named_somebody(message):
    """Whether the message tried to point at a player, however unsuccessfully.

    Only the *attempt* matters: it is what separates "you meant somebody I cannot find"
    from "you gave me nothing", which are answered very differently.
    """
    for ent in message.entities or ():
        if ent.type in (MessageEntity.TEXT_MENTION, MessageEntity.MENTION):
            return True
    return False


def _sender_mention(message):
    """Whoever issued the command, as a mention. The incumbent names them; so do we."""
    return _mention(message.from_user.id, message.from_user.first_name)


def _render_lynch_order(session_data):
    """The lynch order as it stands: (message_html, found_anything).

    A typed order is printed verbatim — whatever somebody wrote is the answer, and this is
    the one place in the module that renders text it did not compose, hence the escape. The
    rotating order is computed from the living roster instead, so it follows deaths with
    nobody re-typing anything.
    """
    stored = session.lynch_order(session_data)
    if isinstance(stored, list):
        # An order named player by player. Names and aliveness are resolved now, so it
        # follows renames and drops anybody who has died since it was set.
        players = session.close_lynch_cycle(session.lynch_order_players(session_data, stored))
        if not players:
            return t.STANDIN_LYNCH_NOBODY, False
        msg = t.STANDIN_LYNCH_HEADER
        msg += "".join(t.STANDIN_LYNCH_ROW.format(name=_mention(uid, name)) for uid, name in players)
        return msg, True
    if stored:
        # Free text nobody could resolve to players: printed verbatim, and the one place
        # this module renders text it did not compose.
        return t.STANDIN_LYNCH_HEADER + t.STANDIN_LYNCH_ROW.format(name=html.escape(stored)), True

    players = session.rotating_lynch_order(session_data)
    if not players:
        return t.STANDIN_LYNCH_NOBODY, False
    msg = t.STANDIN_LYNCH_HEADER
    msg += "".join(t.STANDIN_LYNCH_ROW.format(name=_mention(uid, name)) for uid, name in players)
    return msg, True


async def _lynch_session(update, context, command):
    """The session these commands act on, or None once a refusal has been sent.

    Shared by all three because the gate is identical: addressed to us, and a session to
    talk about. Unlike _session_for it answers rather than going quiet, for the reason
    above the module section.
    """
    message = update.message
    if not await _ours_to_answer(update, context):
        # A bare /lo is somebody else's command, or nobody's — unless this bot is an admin
        # here. Not ours to answer.
        return None

    user = message.from_user
    logger.info("command", command=command, user_id=user.id, user=unidecode(user.first_name))

    session_data = session.get(context.chat_data)
    if session_data is None:
        await message.reply_text(
            t.STANDIN_LYNCH_NO_SESSION.format(username=html.escape(context.bot.username or "")),
            parse_mode=ParseMode.HTML,
        )
        return None
    return session_data


# Thirty-five players means one lynch order and several people asking for it within a few
# seconds of each other — and at thirty-five lines, the third copy has scrolled the game
# itself out of the chat. An order already on screen, unchanged, is therefore not sent
# again: whoever asked is looking at it. Fingerprinted rather than timed alone, because a
# death or a /slo between the two asks makes the second answer a different one, and that
# one is worth the room.
_LYNCH_REPEAT_SECONDS = 5


async def _night_fell(context, chat_id, session_data):
    """The lynch phase is over, so the order somebody set for it is too.

    A typed order answers "who do we point at *today*" — it is the one thing in the session
    that is about a single day rather than about the game. Left standing it is read again
    the next morning as though it still meant something, naming players who have died
    overnight and a plan the village has already carried out. The rotating order it falls
    back to is computed from the living roster on demand, so it is right every morning with
    nobody retyping anything.

    Silent unless there was something to clear, which is almost always: most games never
    type an order at all, and a line announcing that nothing happened is the noise the rest
    of this module spends its time avoiding. The chats that did set one get one line, in the
    place where somebody would otherwise wonder where their order went.
    """
    if not session.lynch_order(session_data):
        return
    session.set_lynch_order(session_data, None)
    _lynch_written(context, chat_id, session_data)
    logger.info("standin_lynch_order_night_reset", chat_id=chat_id)
    await context.bot.send_message(chat_id=chat_id, text=t.STANDIN_LYNCH_RESET_NIGHT, parse_mode=ParseMode.HTML)


async def lynch_order_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """`/lo@bot` — show the lynch order in force, typed or rotating."""
    session_data = await _lynch_session(update, context, "lo")
    if session_data is None:
        return

    msg, _ = _render_lynch_order(session_data)
    fingerprint = _fingerprint(msg, None)
    shown, at = session_data.get("lynch_shown") or (None, 0)
    now = _now()
    if shown == fingerprint and now - at < _LYNCH_REPEAT_SECONDS:
        logger.info("standin_lynch_order_repeated", chat_id=update.message.chat.id)
        return

    # Recorded before the send rather than after, because the duplicates this is about
    # arrive while that send is still in flight — a record written afterwards would let
    # every one of them through.
    session_data["lynch_shown"] = [fingerprint, now]
    await update.message.reply_text(msg, parse_mode=ParseMode.HTML, disable_web_page_preview=True)


async def set_lynch_order_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """`/slo@bot <order>`, or in reply to a message carrying one.

    With neither, it is a reset: "set it to nothing" and "go back to the rotating order"
    are the same instruction, and refusing a bare /slo would only make somebody type /rslo
    to say what they already said.
    """
    session_data = await _lynch_session(update, context, "slo")
    if session_data is None:
        return

    message = update.message
    if not await _may_manage(context, message.chat.id, session_data, message.from_user.id):
        await message.reply_text(t.STANDIN_LYNCH_NOT_YOURS, parse_mode=ParseMode.HTML)
        return

    # Players first. @handle, a tapped mention and a bare id are all resolved against the
    # roster by _pointed_at, exactly as every other command in this module resolves who it
    # was pointed at — so a lynch order can be named player by player and rendered as
    # mentions, rather than being text that happens to contain names.
    ids, remainder = _pointed_at(message, session_data)
    if ids:
        living = session.lynch_order_players(session_data, ids)
        if not living:
            await message.reply_text(t.STANDIN_LYNCH_ALL_DEAD, parse_mode=ParseMode.HTML)
            return
        session.set_lynch_order(session_data, [uid for uid, _ in living])
        _lynch_written(context, message.chat.id, session_data)
        reply = t.STANDIN_LYNCH_SET.format(name=_sender_mention(message))
        # A dead player named at set time is dropped, and saying so is the one addition
        # kept: an order silently one name short of what somebody typed is a wrong answer,
        # not decoration. It appears only when it applies.
        dropped = [uid for uid in ids if uid not in {luid for luid, _ in living}]
        if dropped:
            reply += t.STANDIN_LYNCH_SKIPPED_DEAD.format(
                names=", ".join(_mention_player(session_data, uid) for uid in dropped)
            )
        await message.reply_text(reply, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
        return

    # A mention that resolved to nobody must not be read as "no arguments" — _pointed_at
    # cuts every mention out of the text whether or not it matched, so a mistyped @handle
    # would otherwise arrive here looking exactly like a bare /slo and *reset* the order.
    if _named_somebody(message) and not remainder:
        await message.reply_text(t.STANDIN_LYNCH_UNKNOWN, parse_mode=ParseMode.HTML)
        return

    # Otherwise it is free text. Arguments win over a reply: naming an order outright is
    # the more specific instruction, and a reply is what somebody uses when the order is
    # already written down somewhere. The replied-to message may be a caption, hence both.
    replied = message.reply_to_message
    wanted = remainder
    if not wanted and replied is not None:
        wanted = ((replied.text or replied.caption) or "").strip()

    if not wanted:
        session.set_lynch_order(session_data, None)
        _lynch_written(context, message.chat.id, session_data)
        await message.reply_text(t.STANDIN_LYNCH_RESET.format(name=_sender_mention(message)), parse_mode=ParseMode.HTML)
        return

    if len(wanted) > _LYNCH_ORDER_MAX:
        await message.reply_text(
            t.STANDIN_LYNCH_TOO_LONG.format(count=len(wanted), limit=_LYNCH_ORDER_MAX),
            parse_mode=ParseMode.HTML,
        )
        return

    session.set_lynch_order(session_data, wanted)
    _lynch_written(context, message.chat.id, session_data)
    await message.reply_text(
        t.STANDIN_LYNCH_SET.format(name=_sender_mention(message)),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )


async def reset_lynch_order_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """`/rslo@bot` — drop a typed order and go back to the rotating one."""
    session_data = await _lynch_session(update, context, "rslo")
    if session_data is None:
        return

    message = update.message
    if not await _may_manage(context, message.chat.id, session_data, message.from_user.id):
        await message.reply_text(t.STANDIN_LYNCH_NOT_YOURS, parse_mode=ParseMode.HTML)
        return

    session.set_lynch_order(session_data, None)
    _lynch_written(context, message.chat.id, session_data)
    await message.reply_text(t.STANDIN_LYNCH_RESET.format(name=_sender_mention(message)), parse_mode=ParseMode.HTML)


async def list_achievements_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """`/la` — point at the live list rather than posting a second copy of it.

    The list already exists and already updates itself, so re-posting it would leave two in
    the chat, one of them going stale. A reply pointing at the live one is both shorter and
    correct a minute later.
    """
    session_data = _session_for(update, context)
    if session_data is None:
        return

    message = update.message
    logger.info("command", command="la", user_id=message.from_user.id, user=unidecode(message.from_user.first_name))

    message_id = session_data.get("list_message_id")
    if message_id is None:
        await message.reply_text(t.STANDIN_LA_NOTHING_YET, parse_mode=ParseMode.HTML)
        return

    await context.bot.send_message(
        chat_id=message.chat.id,
        text=t.STANDIN_LA_POINTER,
        reply_parameters=ReplyParameters(message_id=message_id, allow_sending_without_reply=True),
        parse_mode=ParseMode.HTML,
    )
