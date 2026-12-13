"""The stand-in manager reading the game bot in Persian.

Every string here is the engine's own, taken from `Persian Normal.xml` in
`GreyWolfDev/Werewolf` (`Werewolf for Telegram/Languages/`) and assembled the way
`Werewolf.cs` assembles it — `{PlayersAlive}: n/m`, `{name}: {Dead} - {role}`, and so on —
because a pattern tested against a sentence its author wrote is only tested against the
author's idea of the language.

The English suites cover what is done with each of these once it is read; this file is
only about the reading, so it stays short.
"""

import pytest
from conftest import FakeContext, FakeEntity, FakeUpdate, FakeUser, bot_message, message
from test_standin_auto import (
    GAME_BOT_ID,
    ROSTER,
    auto,
    nudges,
    opened,
    seen,
)
from test_standin_early_roles import buffered

from wwstatsbot.game import roles, session
from wwstatsbot.handlers import gamesession

# --- The engine's strings, from Persian Normal.xml ---------------------------

PLAYERS_ALIVE = "بازیکن های زنده"
DEAD = "💀 مرده"
ALIVE = "🙂 زنده"
GAME_LENGTH = "مدت زمان بازی"
STARTING = "ایول بازی شروع شد 😃 یه کم صبر کنین نقشاتونو بهتون بگم"
DAY_TIME = "خب روز شد. شما 90 ثانیه وقت دارین بحث کنین"
NIGHT_TIME = (
    "شب شد و ستاره تو آسمون نشسته! بازیکنای نقش دار! شما 60 ثانیه وقت دارین هر کاری میخواین زودتر انجام بدین. شب بخیر"
)


def from_game_bot(text, message_id, entities=None):
    msg = bot_message(text, entities=entities, message_id=message_id)
    msg.from_user = FakeUser(user_id=GAME_BOT_ID, first_name="WerewolfBot", is_bot=True)
    return msg


def roster_fa(alive=ROSTER, dead_rows=(), message_id=1, spaced=False):
    """The player list in Persian. `spaced` is the end-of-game "n / m" form of the header."""
    total = len(alive) + len(dead_rows)
    count = "{} / {}" if spaced else "{}/{}"
    lines = ["{}: {}".format(PLAYERS_ALIVE, count.format(len(alive), total))]
    for name, role_text in dead_rows:
        lines.append("{}: {} - {}".format(name, DEAD, role_text))
    for _, name in alive:
        lines.append("{}: {}".format(name, ALIVE))
    entities = [FakeEntity("text_mention", user=FakeUser(uid, name)) for uid, name in alive]
    return from_game_bot("\n".join(lines), message_id, entities)


# --- The player list ---------------------------------------------------------


async def test_a_persian_roster_opens_a_session(context):
    auto(context)

    await seen(context, roster_fa())

    current = session.get(context.chat_data)
    assert current is not None
    assert [name for _, name in ROSTER] == [entry["name"] for _, entry in session.players_in_order(current)]


async def test_a_persian_roster_follows_a_death_and_learns_the_role(context):
    """The dead row's role is the engine's `GetDescription`, in Persian: the only way a
    player who never typed /role still counts towards everyone's achievements."""
    await opened(context)

    await seen(context, roster_fa(alive=ROSTER[:2], dead_rows=[("J J", "روستایی 👱")], message_id=2))

    current = session.get(context.chat_data)
    assert session.player(current, 3)["alive"] is False
    assert session.player(current, 3)["roles"] == ["villager"]


async def test_the_zwnj_in_the_header_does_not_hide_it(context):
    """Persian keyboards put a ZWNJ where the file has a space."""
    auto(context)
    msg = roster_fa()
    msg.text = msg.text.replace("بازیکن های", "بازیکن‌های")

    await seen(context, msg)

    assert session.get(context.chat_data) is not None


# --- A game starting, a day breaking, a night falling ------------------------


async def test_the_starting_line_opens_the_early_reveal_buffer(context):
    auto(context)

    await seen(context, from_game_bot(STARTING, 5))

    assert buffered(context) == {}
    assert session.early_open(context.chat_data, gamesession._now(), gamesession._EARLY_ROLE_SECONDS)


async def test_a_persian_day_names_whoever_has_no_role(context):
    """The line is "روز 1" on a line of its own, under the flavour and the timer."""
    await opened(context, revealed=[1])

    await seen(context, from_game_bot("{}\n\n{}\n\nروز 1".format("شب آرومی بود", DAY_TIME), 10))

    assert len(nudges(context)) == 1


async def test_the_day_timer_alone_is_not_a_day_breaking(context):
    """ "روز شد" is in the timer line and must not match: only the numbered line does."""
    await opened(context, revealed=[1])

    await seen(context, from_game_bot(DAY_TIME, 10))

    assert nudges(context) == []


async def test_night_falling_clears_a_typed_order(context):
    await opened(context)
    session.set_lynch_order(session.get(context.chat_data), "omu then Ren")

    await seen(context, from_game_bot(NIGHT_TIME, 20))

    assert session.lynch_order(session.get(context.chat_data)) is None


# --- The end -----------------------------------------------------------------


async def test_the_persian_closing_message_ends_the_session(context):
    """And is never read as a roster, though it carries a header and mentions the dead."""
    auto(context)
    await seen(context, roster_fa(message_id=1))
    body = roster_fa(spaced=True, message_id=50)
    body.text += "\n\n{}: 00:12:34".format(GAME_LENGTH)

    await seen(context, body)

    assert session.get(context.chat_data) is None


# --- The Arsonist's doused list ----------------------------------------------

DOUSED_FA = "\nشما موفق شدین خانه این افراد را با موفقیت آغشته به نفت کنید:{}"


async def forwarded(text, chat_data=None, entities=None):
    msg = message(text, from_user=FakeUser(1, "Arsonist"), entities=entities)
    ctx = FakeContext(chat_data=chat_data if chat_data is not None else {})
    await gamesession.doused_forward(FakeUpdate(message=msg), ctx)
    return msg


async def test_a_persian_doused_list_is_read_and_split_on_the_persian_and():
    msg = await forwarded(DOUSED_FA.format("Ren و omu و J J"))

    assert msg.last_reply.startswith("<b>Doused (3)</b>\n")
    for name in ("Ren", "omu", "J J"):
        assert name in msg.last_reply


async def test_the_english_and_is_not_a_separator_in_a_persian_list():
    """A name that really contains " and " stays one house: two, not three."""
    msg = await forwarded(DOUSED_FA.format("Sand and Ashes و omu"))
    assert "Sand and Ashes" in msg.last_reply

    assert msg.last_reply.startswith("<b>Doused (2)</b>\n")


# --- Roles -------------------------------------------------------------------


def test_every_persian_name_is_a_role_and_none_collide():
    assert set(roles.FA_NAMES) <= set(roles.ROLES)
    assert len(roles.FA_ALIASES) == len(roles.FA_NAMES), "two roles share a Persian name after folding"


@pytest.mark.parametrize(
    "typed, expected",
    [
        ("فرقه", "cultist"),
        ("جادو", "sorcerer"),
        ("فرشته", "guardian_angel"),
        ("قاتل", "serial_killer"),
        ("گور", "grave_digger"),
        ("صلح", "pacifist"),
        ("الهه", "cupid"),
        ("گرگ", "werewolf"),
        ("روس", "villager"),
        ("الفا", "alpha_wolf"),
        ("ریش", "wise_elder"),
        ("الکلی", "drunk"),
    ],
)
def test_the_first_word_of_a_compound_persian_name_resolves(typed, expected):
    """Typed in production on 2026-12-12 and refused: players abbreviate to the first word."""
    assert roles.resolve(typed) == (expected,)


def test_the_short_persian_forms_do_not_shadow_a_full_name():
    assert not set(roles.FA_SHORT_FORMS) & set(roles.FA_ALIASES)
    assert roles.resolve("گرگ آلفا") == ("alpha_wolf",)
    assert roles.resolve("قاتل زنجیره ای") == ("serial_killer",)


def test_app_is_the_apprentice_seer():
    assert roles.resolve("app") == ("apprentice_seer",)


def test_two_letter_forms_seen_in_production():
    """`se`, `sf`, `va`, `dr` and `ha` were typed on 2026-12-12; `sf` already meant the Seer/Fool pair."""
    assert roles.resolve("se") == ("seer",)
    assert roles.resolve("sf") == roles.SEER_FOOL
    assert roles.resolve("va") == ("serial_killer",)
    assert roles.resolve("dr") == ("drunk",)
    assert roles.resolve("ha") == ("harlot",)


@pytest.mark.parametrize(
    "printed, expected",
    [
        ("روستایی 👱", "villager"),
        ("🔪قاتل زنجیره ای", "serial_killer"),
        (" شیمیدان 👨‍🔬 ", "chemist"),
        ("صلح گرا☮️", "pacifist"),
        (" سرآَشپز 🍚", "chef"),
        ("ساقی 🍸", "barkeep"),
        ("گرگ آلفا ⚡️", "alpha_wolf"),
        ("پیشگو 👳", "seer"),
        ("پیشگوی رزرو 🙇", "apprentice_seer"),
    ],
)
def test_a_role_resolves_as_the_game_prints_it(printed, expected):
    assert roles.resolve(printed) == (expected,)


def test_the_seer_and_her_apprentice_stay_apart():
    assert roles.resolve("پیشگو") != roles.resolve("پیشگوی رزرو")


def test_the_arabic_letters_a_keyboard_may_send_fold_to_the_persian_ones():
    assert roles.resolve("نفرين شده") == ("cursed",)
    assert roles.resolve("نفرین‌شده") == ("cursed",)


def test_english_still_resolves_in_a_persian_group():
    """The Spumpkin has no Persian string, and `sf` is typed in any language."""
    assert roles.resolve("the Spumpkin") == ("spumpkin",)
    assert roles.resolve("sf") == roles.SEER_FOOL


def test_unknown_persian_resolves_to_nothing():
    assert roles.resolve("چیزی نیست") == ()
