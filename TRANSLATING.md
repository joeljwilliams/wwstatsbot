# Translating @wwstatsbot

Thank you for helping. You don't need to write code: a translation is a text file of
"English sentence → your sentence" pairs. Everything the bot says in a chat lives in one
catalog per language.

- Persian is `wwstatsbot/locales/fa/LC_MESSAGES/messages.po`.
- The master list of English sentences is `wwstatsbot/locales/messages.pot`. Never edit it by hand.

## What is *not* translated

- **Achievement names and descriptions.** They come from the game bot, which only has them in
  English, so the stats bot shows them as the game does.
- **Command words** like `/stats` or `/gm`. Telegram matches those exactly. Translate the
  *explanations* around them, never the commands.
- **Player names and mentions.** They are filled in by the bot.

- **Role names.** The bot already shows the game's own Persian name for each role (taken from
  the game's language file), so they are not in the catalog. Where a sentence mentions a role
  generally, use the same word the game uses.

## How to translate

Open the `.po` file in [Poedit](https://poedit.net/) (free, Windows/Mac/Linux) or any text
editor. Each entry looks like this:

```
msgid "<b>{name}</b> has not played any games."
msgstr ""
```

Put your translation between the quotes after `msgstr`. Leave `msgid` alone.

### The rules that keep the bot from breaking

The bot fills in each message with real values, and Telegram reads its formatting. Three
things must come through **exactly as written**:

1. **`{curly_words}` are blanks the bot fills in** (`{name}`, `{count}`, `{role}`). Keep every
   one, spelled identically, and don't translate what's inside the braces. You may move them
   anywhere in the sentence to suit Persian word order. Details such as `{count:<5}` are
   layout instructions: copy them whole.
2. **`<b>…</b>`, `<i>…</i>`, `<code>…</code>`, `<a href='…'>…</a>` are formatting.** Keep the
   same tags, each opened and closed. Translate the words *between* the tags, and don't touch
   anything inside `<a href='…'>`.
3. **`\n` is a line break.** Keep the same number of them.

A literal `{{` or `}}` in the English means a single brace should appear; keep them doubled.

Anything else (emoji, `—`, the order of lines) is yours to adapt, but keep the tone: the bot
is playful in English, so a natural phrase beats a word-for-word one.

### Right-to-left

Write Persian normally. If a line mixes Persian with an English name or a number and it
displays out of order on your phone, tell us which message and we'll fix it in code rather
than you adding invisible characters.

### Unsure about a sentence?

In Poedit tick **Needs work**; in a text editor put `#, fuzzy` on the line above `msgid`. A
"fuzzy" entry is not shown to users (the bot says it in English instead) and a reviewer will
look at it. A half-translated catalog is fine and expected.

## Sending your work

1. Fork the repository on GitHub, or ask for write access.
2. Add or edit the `.po` file on a branch whose name starts `feat/` (for example
   `feat/persian-batch-1`) and open a pull request **into `devel`**, never `main`.
3. Automated checks will run. They fail with a plain message if a `{field}` or tag was dropped
   or misspelt. Fix what it names and push again.
4. A second Persian speaker reviews before anything merges.

## Trying it on the bot

Merged translations go to a test deployment first. In a private chat send `/lang fa`; in a
group an admin sends `/lang@wwstatsbot fa`. `/lang auto` goes back to the default. Tell us
anything that reads oddly or looks broken.

---

## For maintainers

Changing an English string in `render/templates.py` means refreshing the catalogs:

```bash
uv run pybabel extract -F babel.cfg -o wwstatsbot/locales/messages.pot .
uv run pybabel update -i wwstatsbot/locales/messages.pot -d wwstatsbot/locales
```

Commit the `.pot` and every `.po` it touched. `pybabel update` carries over existing
translations, marks changed ones fuzzy and adds new ones empty, so nobody loses work.

- `tests/test_templates.py` fails if the `.pot` is stale.
- `tests/test_catalogs.py` checks every committed `.po`: same fields and HTML tags as the
  English, still-existing msgids, compiles, names its language.
- `.mo` files are build output. The Dockerfile's `catalogs` stage compiles them, and CI
  fails the image if a `.po` has no `.mo` beside it. To compile locally:
  `uv run pybabel compile -d wwstatsbot/locales`.
- A new language also needs adding to `i18n.SUPPORTED_LANGS` and to `handlers/language.py`'s
  `_NAMES`, and `/lang` should join `PUBLIC_COMMANDS` once there are two to choose between.
