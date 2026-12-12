"""Translators' catalogs can break the bot, so every `.po` is checked as code.

A translation is a template that `.format()` is called on at render time. Drop a `{name}`
and the message silently loses the player's name; invent a `{nmae}` and the handler raises
`KeyError` in production, in a chat, for everyone who speaks that language. Change an HTML
tag and Telegram rejects the whole message with a parse error. None of those is visible to
a translator reading a `.po`, and none is caught by anything else, so they are caught here —
for every catalog that exists, with no list to keep in step.

With no `.po` committed yet, the parametrised tests are simply empty; the checker itself is
exercised against synthetic catalogs below so it is known to work before the first one lands.
"""

import io
import pathlib
import re
import string

import pytest
from babel.messages.catalog import Catalog
from babel.messages.mofile import write_mo
from babel.messages.pofile import read_po

PKG = pathlib.Path(__file__).resolve().parent.parent / "wwstatsbot"
PO_FILES = sorted((PKG / "locales").glob("*/LC_MESSAGES/*.po"))

_TAG = re.compile(r"</?([a-zA-Z][\w-]*)")


def fields_of(text):
    """The named `{fields}` of a template, ignoring literal text and `{{` escapes."""
    return sorted(field for _, field, _, _ in string.Formatter().parse(text) if field is not None)


def tags_of(text):
    """The multiset of HTML tag names, as a sorted list."""
    return sorted(_TAG.findall(text))


def problems(catalog):
    """Everything wrong with the translated entries of one catalog, as readable strings.

    Untranslated and fuzzy entries are skipped: `pybabel compile` leaves them out, so they
    never reach a user and a translator is entitled to leave them half-done.
    """
    found = []
    for message in catalog:
        if not message.id or message.fuzzy:
            continue
        sources = [message.id] if isinstance(message.id, str) else list(message.id)
        targets = [message.string] if isinstance(message.string, str) else list(message.string)
        for target in targets:
            if not target:
                continue
            try:
                got = fields_of(target)
            except ValueError as exc:
                found.append("{!r}: not a valid format string ({})".format(sources[0][:50], exc))
                continue
            want = fields_of(sources[0])
            # Plural forms may legitimately drop the count, so only the singular source is held to it.
            if got != want and not (len(sources) > 1 and set(got) <= set(want)):
                found.append("{!r}: fields {} should be {}".format(sources[0][:50], got, want))
            if tags_of(target) != tags_of(sources[0]):
                found.append(
                    "{!r}: HTML tags {} should be {}".format(sources[0][:50], tags_of(target), tags_of(sources[0]))
                )
    return found


def load(path):
    with path.open("rb") as handle:
        return read_po(handle)


@pytest.mark.parametrize("path", PO_FILES, ids=lambda p: p.parent.parent.name)
def test_no_translation_breaks_its_template(path):
    assert not problems(load(path))


@pytest.mark.parametrize("path", PO_FILES, ids=lambda p: p.parent.parent.name)
def test_every_msgid_is_still_a_template(path):
    """A msgid the bot no longer has is a translation nobody will ever see: the source
    changed and the catalog was not updated (`pybabel update`)."""
    with (PKG / "locales" / "messages.pot").open("rb") as handle:
        current = {m.id for m in read_po(handle) if m.id}
    stale = [m.id[:60] for m in load(path) if m.id and m.id not in current]
    assert not stale, "run pybabel update; these are no longer in the source: {}".format(stale)


@pytest.mark.parametrize("path", PO_FILES, ids=lambda p: p.parent.parent.name)
def test_the_catalog_compiles(path):
    write_mo(io.BytesIO(), load(path))


@pytest.mark.parametrize("path", PO_FILES, ids=lambda p: p.parent.parent.name)
def test_the_catalog_names_its_language(path):
    assert load(path).locale is not None, "the header needs a `Language:` line"
    assert str(load(path).locale).split("_")[0] == path.parent.parent.name


# --- The checker itself -----------------------------------------------------------


def catalog(source, target, fuzzy=False):
    cat = Catalog(locale="fa")
    cat.add(source, target, flags=["fuzzy"] if fuzzy else [])
    return cat


def test_a_faithful_translation_passes():
    assert not problems(catalog("<b>{name}</b> won {count}", "{count} <b>{name}</b>"))


def test_a_dropped_field_is_caught():
    assert problems(catalog("Hello {name}", "Hello"))


def test_a_misspelt_field_is_caught():
    assert problems(catalog("Hello {name}", "Hello {nmae}"))


def test_a_broken_format_string_is_caught():
    assert problems(catalog("Hello {name}", "Hello {name"))


def test_a_format_spec_difference_is_not_a_field_difference():
    assert not problems(catalog("<code>{count:<5}</code>", "<code>{count:<5}</code>"))


def test_a_changed_tag_is_caught():
    assert problems(catalog("<b>{name}</b>", "<i>{name}</i>"))


def test_an_unclosed_tag_is_caught():
    assert problems(catalog("<b>{name}</b>", "<b>{name}"))


def test_an_untranslated_entry_is_skipped():
    assert not problems(catalog("Hello {name}", ""))


def test_a_fuzzy_entry_is_skipped():
    assert not problems(catalog("Hello {name}", "Hello", fuzzy=True))


def test_escaped_braces_are_literal():
    assert not problems(catalog("{{literal}} {name}", "{name} {{literal}}"))
