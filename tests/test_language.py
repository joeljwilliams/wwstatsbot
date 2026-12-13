"""Language plumbing: which language an update resolves to, and /lang.

Nothing is translated yet — there is no `fa` catalog — so the load-bearing claim is that the
machinery is invisible: English renders byte-identically, and every other answer (an
unsupported tag, no tag, a missing catalog) is English too. `test_render_golden.py` passing
without an edit is the other half of that claim.
"""

import gettext
from types import SimpleNamespace

import pytest
from conftest import FakeBot, FakeChat, FakeContext, FakeEntity, FakeUpdate, FakeUser, message

from wwstatsbot import i18n
from wwstatsbot.data import db
from wwstatsbot.handlers import common, language
from wwstatsbot.render import templates as t


@pytest.fixture(autouse=True)
def english_after():
    yield
    i18n.set_current_lang("en")
    i18n.reset_cache()


@pytest.fixture(autouse=True)
def no_bot_admins(monkeypatch):
    async def not_an_admin(user_id):
        return False

    monkeypatch.setattr(db, "is_admin", not_an_admin)


def update_in(chat_type, language_code=None, inline_type=None):
    """The three attributes the resolver reads off an update."""
    chat = SimpleNamespace(type=chat_type) if chat_type else None
    inline = SimpleNamespace(chat_type=inline_type) if inline_type else None
    return SimpleNamespace(
        effective_chat=chat, effective_user=SimpleNamespace(language_code=language_code), inline_query=inline
    )


def fake_persian(monkeypatch):
    """Stand in for a compiled fa catalog, which does not exist yet."""

    class Fa(gettext.NullTranslations):
        def gettext(self, message):
            return {t._SOURCE["NO_MATCHES"]: "FA:NO_MATCHES"}.get(message, message)

    real = gettext.translation
    monkeypatch.setattr(gettext, "translation", lambda *a, **k: Fa() if k.get("languages") == ["fa"] else real(*a, **k))
    i18n.reset_cache()


# --- Resolution ---------------------------------------------------------------------


def test_a_private_chat_follows_the_telegram_language():
    assert common.update_language(update_in("private", "fa-IR"), {}) == "fa"


def test_a_group_ignores_a_members_telegram_language():
    assert common.update_language(update_in("supergroup", "fa"), {}) == "en"


def test_a_groups_stored_language_beats_the_member():
    assert common.update_language(update_in("supergroup", "en"), {common.LANG_KEY: "fa"}) == "fa"


def test_a_stored_language_beats_the_telegram_language_in_private_too():
    assert common.update_language(update_in("private", "fa"), {common.LANG_KEY: "en"}) == "en"


@pytest.mark.parametrize("tag", [None, "", "pt-BR", "zz", "!!"])
def test_an_unsupported_or_missing_language_is_english(tag):
    assert common.update_language(update_in("private", tag), {}) == "en"


def test_a_corrupt_stored_value_is_ignored():
    assert common.update_language(update_in("supergroup"), {common.LANG_KEY: 7}) == "en"


def test_an_inline_query_has_no_chat_data_and_follows_the_asker():
    assert common.update_language(update_in(None, "fa", inline_type="sender"), None) == "fa"


async def test_the_gate_sets_the_render_language():
    ctx = FakeContext(chat_data={common.LANG_KEY: "fa"})
    await common.set_update_language(update_in("supergroup"), ctx)
    assert i18n.current_lang() == "fa"


async def test_the_gate_resets_to_english_for_the_next_update():
    i18n.set_current_lang("fa")
    await common.set_update_language(update_in("supergroup"), FakeContext())
    assert i18n.current_lang() == "en"


async def test_the_gate_never_raises():
    await common.set_update_language(object(), FakeContext())
    assert i18n.current_lang() == "en"


# --- Rendering ----------------------------------------------------------------------


def test_english_is_the_source_text_byte_for_byte():
    i18n.set_current_lang("en")
    for name, source in t._SOURCE.items():
        assert getattr(t, name) == source


def test_persian_without_a_catalog_renders_english():
    i18n.set_current_lang("fa")
    for name, source in t._SOURCE.items():
        assert getattr(t, name) == source


def test_a_translated_template_is_used_in_its_language_only(monkeypatch):
    fake_persian(monkeypatch)
    i18n.set_current_lang("fa")
    assert t.NO_MATCHES == "FA:NO_MATCHES"
    i18n.set_current_lang("en")
    assert t.NO_MATCHES == t._SOURCE["NO_MATCHES"]


def test_an_untranslated_template_falls_back_per_message(monkeypatch):
    fake_persian(monkeypatch)
    i18n.set_current_lang("fa")
    assert t.SEARCH_USAGE == t._SOURCE["SEARCH_USAGE"]


def test_the_language_does_not_leak_between_contexts():
    import contextvars

    i18n.set_current_lang("fa")
    seen = contextvars.Context().run(i18n.current_lang)
    assert seen == "en"


def test_the_templates_are_still_listed_by_dir():
    assert "NO_MATCHES" in dir(t)
    assert not hasattr(t, "NOT_A_TEMPLATE")


# --- /lang --------------------------------------------------------------------------


def lang_message(text, chat_type, user_id=5):
    command = text.split()[0]
    return message(
        text,
        from_user=FakeUser(user_id, "Admin"),
        chat=FakeChat(chat_type=chat_type),
        entities=[FakeEntity("bot_command", offset=0, length=len(command))],
    )


async def run_lang(text, chat_type="supergroup", user_id=5, chat_data=None, admins=(5,)):
    ctx = FakeContext(args=text.split()[1:], bot=FakeBot(chat_admins=admins), chat_data=chat_data or {})
    msg = lang_message(text, chat_type, user_id)
    await language.lang_cmd(FakeUpdate(message=msg), ctx)
    return msg, ctx


async def test_a_group_admin_sets_the_language():
    msg, ctx = await run_lang("/lang@wwstatsbot fa")
    assert ctx.chat_data[common.LANG_KEY] == "fa"
    assert msg.replies


async def test_the_stored_value_is_json_safe():
    _, ctx = await run_lang("/lang@wwstatsbot fa")
    import json

    assert json.loads(json.dumps(ctx.chat_data)) == ctx.chat_data


async def test_a_member_cannot_set_a_groups_language():
    msg, ctx = await run_lang("/lang@wwstatsbot fa", user_id=6)
    assert common.LANG_KEY not in ctx.chat_data
    assert msg.last_reply == t.LANG_ADMINS_ONLY


async def test_a_bare_command_in_a_group_is_not_ours():
    msg, ctx = await run_lang("/lang fa")
    assert not msg.replies
    assert common.LANG_KEY not in ctx.chat_data


async def test_anyone_may_set_their_private_chat():
    msg, ctx = await run_lang("/lang fa", chat_type="private", user_id=6, admins=())
    assert ctx.chat_data[common.LANG_KEY] == "fa"


async def test_auto_clears_the_setting():
    msg, ctx = await run_lang("/lang auto", chat_type="private", chat_data={common.LANG_KEY: "fa"})
    assert common.LANG_KEY not in ctx.chat_data


async def test_an_unsupported_language_changes_nothing():
    msg, ctx = await run_lang("/lang@wwstatsbot klingon")
    assert common.LANG_KEY not in ctx.chat_data
    assert "/lang en|fa" in msg.last_reply


async def test_reading_the_state_needs_no_admin_and_no_api_call():
    bot = FakeBot(chat_admins=())
    ctx = FakeContext(bot=bot)
    msg = lang_message("/lang@wwstatsbot", "supergroup", user_id=6)
    await language.lang_cmd(FakeUpdate(message=msg), ctx)
    assert "English" in msg.last_reply


# --- Role names ---------------------------------------------------------------------


def test_a_role_is_named_in_the_chats_language():
    from wwstatsbot.game import roles

    i18n.set_current_lang("fa")
    assert roles.display("villager") == "روستایی 👱"
    i18n.set_current_lang("en")
    assert roles.display("villager") == "Villager 👱"


def test_every_translated_role_is_a_real_role_and_displays():
    from wwstatsbot.game import roles

    i18n.set_current_lang("fa")
    for role_id, name in roles.FA_NAMES.items():
        assert role_id in roles.ROLES
        assert roles.display(role_id).startswith(name)


def test_a_role_the_game_never_translated_stays_english():
    from wwstatsbot.game import roles

    missing = [r for r in roles.ROLES if r not in roles.FA_NAMES]
    assert missing, "expected the Spumpkin at least"
    i18n.set_current_lang("fa")
    for role_id in missing:
        assert roles.display(role_id) == "{} {}".format(roles.ROLES[role_id]["name"], roles.ROLES[role_id]["emoji"])


def test_english_role_names_are_unchanged_by_the_table():
    from wwstatsbot.game import roles

    i18n.set_current_lang("en")
    for role_id, role in roles.ROLES.items():
        assert roles.display(role_id) == "{} {}".format(role["name"], role["emoji"])


def test_a_persian_name_still_resolves_to_its_role():
    from wwstatsbot.game import roles

    i18n.set_current_lang("fa")
    assert roles.resolve(roles.display("barkeep")) == ("barkeep",)


def test_a_job_renders_in_its_chats_language():
    common.set_job_language(FakeContext(chat_data={common.LANG_KEY: "fa"}))
    assert i18n.current_lang() == "fa"
    common.set_job_language(FakeContext())
    assert i18n.current_lang() == "en"
