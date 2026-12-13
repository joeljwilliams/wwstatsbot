"""The game's role registry: teams, tags, and every name a player might type.

Nothing in this repo knew what a role *was* before this module. Roles only ever appeared
as free text out of the stats API (``stats["mostCommonRole"]``), which is fine for printing
and useless for reasoning. Achievement feasibility needs both — "is there a wolf that can
eat someone tonight", "can the cult convert this player" — so the taxonomy lives here, in
one place, and every consumer reads it through the helpers below rather than hardcoding
role ids.

Two distinctions are load-bearing and easy to collapse by accident:

* **team is not capability.** The Sorcerer and (until they turn) the Traitor are wolf-team
  but cannot perform the night kill, so ``team`` answers "who wins together" and the
  ``PACK`` tag answers "who can eat you". Using team membership as a proxy for the second
  advertises achievements that are impossible — a game whose only wolf-team member is a
  Sorcerer has no night kill at all.
* **starting roles understate the game.** Roles convert: the Alpha bites, the cult recruits,
  the Cursed turns, the Thief steals. The tags that describe those transitions
  (``POTENTIAL_WOLF``, ``CULT_IMMUNE``, ``STEAL_IMMUNE``, ``ROLE_SWING``) are what let a
  caller compute a reachable ceiling instead of a starting count.

Role display names are **data, not prose** — they are the game's own vocabulary, and a
player typing ``/role bk`` expects "Barkeep 🍸" back. They deliberately do not live in
templates.py or the gettext catalogs: a translator would be inventing names the game already
has. Where the game bot has an official name in the chat's language (``FA_NAMES``, lifted from
its own language file) ``display`` uses that one, and everything else is English.
"""

import difflib
import re

from unidecode import unidecode

from wwstatsbot import i18n

# --- Teams -----------------------------------------------------------------

VILLAGE = "village"
WOLF = "wolf"
CULT = "cult"
SOLO = "solo"

TEAMS = (VILLAGE, WOLF, CULT, SOLO)

# --- Tags ------------------------------------------------------------------

# Eats with the pack at night. Strictly narrower than team WOLF: the Sorcerer wins with
# the wolves but never kills, so "is a wolf attack possible" is a PACK question.
PACK = "pack"
# Can cause a death by their own action, whatever the mechanism (eat, shoot, poison, burn).
KILLER = "killer"
# Strictly narrower: chooses a target and kills it during the *night*. The Gunner and the
# Hunter carry KILLER and only ever fire by day, so "can anybody die tonight" and "is there
# a killer here" are different questions — asking the second offered "Sunday Bloody Sunday"
# and "Definitely Dead" in games where nothing could die after dark. The Hunter's return
# fire does land at night and is still not tagged, because it is a reaction: it cannot be
# aimed, which is the whole of "kill your lover on the first night".
NIGHT_KILLER = "night_killer"
# Leaves their house at night, so can be caught out by the Grave Digger's pits, the
# Arsonist's fire, or counted by the Chef's rice. Per the game's own list of visiting roles.
VISITOR = "visitor"
# The opposite: others come to *them* (the Barkeep's bar, the Grave Digger's graves).
VISITED = "visited"
# Village team today, wolf later: the Traitor when the wolves die, the Wild Child when
# their role model dies, the Cursed when bitten.
POTENTIAL_WOLF = "potential_wolf"
# The role identity itself can change, so this player may end up earning achievements
# belonging to a role they did not start as.
ROLE_SWING = "role_swing"
# Recruits others into their own team (cult conversion, the Alpha's bite).
CONVERTER = "converter"
# The cult cannot convert these, which caps how large the cult can ever get.
CULT_IMMUNE = "cult_immune"
# The Thief cannot steal these.
STEAL_IMMUNE = "steal_immune"
# "A bad role" in the game's own sense, as used by achievements like Double Shot.
BAD = "bad"
# Wins alone. Kept separate from BAD because the Tanner is solo without being a killer.
LONER = "loner"


def _tags(*names):
    """Small constructor so the table below reads as data rather than punctuation."""
    return frozenset(names)


# --- The registry ----------------------------------------------------------
#
# One entry per role the game bot can deal, keyed by a stable id of our own. The id is
# what rules and stored session state reference, so it must never change; display names
# and emoji are cosmetic and may.
#
# `aliases` holds only what normalise() cannot derive. The full display name is always
# accepted, so "Alpha Wolf", "alpha wolf" and "ALPHAWOLF" need no listing — what does is
# the /about command suffix (the codes players actually use, e.g. AppS, GA, BH) and any
# shorthand seen in play. The alias table is deliberately a *superset* of the game's own:
# accepting a spelling the real manager rejects costs nothing, while rejecting one it
# accepts is a player mid-game discovering the stand-in is worse.
ROLES = {
    # --- Village ---
    "villager": {"name": "Villager", "emoji": "👱", "team": VILLAGE, "tags": _tags(), "aliases": ("vg", "lvg")},
    "drunk": {"name": "Drunk", "emoji": "🍻", "team": VILLAGE, "tags": _tags(), "aliases": ("dr",)},
    "seer": {"name": "Seer", "emoji": "👳", "team": VILLAGE, "tags": _tags(), "aliases": ("se",)},
    "cursed": {
        "name": "Cursed",
        "emoji": "😾",
        "team": VILLAGE,
        "tags": _tags(POTENTIAL_WOLF, ROLE_SWING),
        "aliases": (),
    },
    "harlot": {
        "name": "Harlot",
        "emoji": "💋",
        "team": VILLAGE,
        "tags": _tags(VISITOR),
        "aliases": ("slut", "hoe", "ha"),
    },
    "beholder": {"name": "Beholder", "emoji": "👁", "team": VILLAGE, "tags": _tags(), "aliases": ("bh",)},
    "gunner": {"name": "Gunner", "emoji": "🔫", "team": VILLAGE, "tags": _tags(KILLER), "aliases": ()},
    # Wolf-team by win condition, but a villager in every mechanical sense until the last
    # wolf dies — they cannot eat, and the cult can convert them. Counting them as a wolf
    # is how "is an attack possible tonight" gets the wrong answer.
    "traitor": {
        "name": "Traitor",
        "emoji": "🖕",
        "team": VILLAGE,
        "tags": _tags(POTENTIAL_WOLF, ROLE_SWING),
        "aliases": ("tr",),
    },
    "guardian_angel": {
        "name": "Guardian Angel",
        "emoji": "👼",
        "team": VILLAGE,
        "tags": _tags(VISITOR),
        "aliases": ("ga", "angel"),
    },
    "detective": {"name": "Detective", "emoji": "🕵", "team": VILLAGE, "tags": _tags(), "aliases": ("det", "dete")},
    "apprentice_seer": {
        "name": "Apprentice Seer",
        "emoji": "🙇",
        "team": VILLAGE,
        "tags": _tags(),
        "aliases": ("app", "apps", "appseer", "apprentice"),
    },
    "cultist_hunter": {
        "name": "Cultist Hunter",
        "emoji": "💂",
        "team": VILLAGE,
        "tags": _tags(KILLER, NIGHT_KILLER, VISITOR, CULT_IMMUNE),
        "aliases": ("ch", "culthunter"),
    },
    "wild_child": {
        "name": "Wild Child",
        "emoji": "👶",
        "team": VILLAGE,
        "tags": _tags(POTENTIAL_WOLF, ROLE_SWING),
        "aliases": ("wc",),
    },
    # A villager with broken visions, not a bad role: the Fool believes they are the Seer.
    "fool": {"name": "Fool", "emoji": "🃏", "team": VILLAGE, "tags": _tags(), "aliases": ()},
    "mason": {"name": "Mason", "emoji": "👷", "team": VILLAGE, "tags": _tags(), "aliases": ()},
    "cupid": {"name": "Cupid", "emoji": "🏹", "team": VILLAGE, "tags": _tags(), "aliases": ()},
    "hunter": {
        "name": "Hunter",
        "emoji": "🎯",
        "team": VILLAGE,
        "tags": _tags(KILLER),
        # "town hunter" is one alias, not two: normalise() folds the space away, so it
        # resolves typed either as one word or as two.
        "aliases": ("th", "town hunter"),
    },
    "mayor": {"name": "Mayor", "emoji": "🎖", "team": VILLAGE, "tags": _tags(), "aliases": ("my",)},
    "prince": {"name": "Prince", "emoji": "👑", "team": VILLAGE, "tags": _tags(), "aliases": ()},
    "clumsy": {
        "name": "Clumsy Guy",
        "emoji": "🤕",
        "team": VILLAGE,
        "tags": _tags(),
        "aliases": ("clumsy", "cg"),
    },
    "blacksmith": {
        "name": "Blacksmith",
        "emoji": "⚒",
        "team": VILLAGE,
        "tags": _tags(),
        "aliases": ("bs", "smith"),
    },
    "sandman": {"name": "Sandman", "emoji": "💤", "team": VILLAGE, "tags": _tags(), "aliases": ("sm",)},
    "oracle": {"name": "Oracle", "emoji": "🌀", "team": VILLAGE, "tags": _tags(), "aliases": ("ora",)},
    # A lowly villager the Seer misreads as a wolf. Village team, no transformation of its
    # own — being bitten by the Alpha is something that can happen to anyone.
    # Spelled with a space because that is how the achievement manager renders it in play
    # ("Wolf Man 👱🌚"); /rolelist's own "WolfMan" is kept as an alias. Both normalise to the
    # same key, so this changes display only.
    "wolfman": {"name": "Wolf Man", "emoji": "👱🌚", "team": VILLAGE, "tags": _tags(), "aliases": ("wm",)},
    "pacifist": {"name": "Pacifist", "emoji": "☮️", "team": VILLAGE, "tags": _tags(), "aliases": ("peace", "paci")},
    "wise_elder": {
        "name": "Wise Elder",
        "emoji": "📚",
        "team": VILLAGE,
        "tags": _tags(),
        "aliases": ("we", "elder", "wise"),
    },
    "troublemaker": {"name": "Troublemaker", "emoji": "🤯", "team": VILLAGE, "tags": _tags(), "aliases": ("tm",)},
    "chemist": {
        "name": "Chemist",
        "emoji": "👨‍🔬",
        "team": VILLAGE,
        "tags": _tags(VISITOR, KILLER, NIGHT_KILLER),
        "aliases": ("chem",),
    },
    "grave_digger": {
        "name": "Grave Digger",
        "emoji": "☠️",
        "team": VILLAGE,
        "tags": _tags(VISITED),
        "aliases": ("gd", "digger"),
    },
    "augur": {"name": "Augur", "emoji": "🦅", "team": VILLAGE, "tags": _tags(), "aliases": ("au", "aug")},
    "chef": {"name": "Chef", "emoji": "🍚", "team": VILLAGE, "tags": _tags(), "aliases": ()},
    # Visited, never visiting: the villagers come to the bar. Tagging the Barkeep as a
    # visitor inflates "It Was a Busy Night!", which counts roles that visit *you*.
    "barkeep": {
        "name": "Barkeep",
        "emoji": "🍸",
        "team": VILLAGE,
        "tags": _tags(VISITED),
        "aliases": ("bk", "bar"),
    },
    # Halloween-only, so absent from /rolelist. Its pumpkin explodes and it may run to
    # somebody first, killing both — aimed like the Gunner's shot and, like it, by day, so
    # KILLER without NIGHT_KILLER. Running to a player is not a night visit either.
    "spumpkin": {
        "name": "Spumpkin",
        "emoji": "🎃",
        "team": VILLAGE,
        "tags": _tags(KILLER),
        "aliases": ("pumpkin", "spump"),
    },
    # --- Wolf ---
    "werewolf": {
        "name": "Werewolf",
        "emoji": "🐺",
        "team": WOLF,
        "tags": _tags(PACK, KILLER, NIGHT_KILLER, VISITOR, BAD, CULT_IMMUNE, STEAL_IMMUNE),
        "aliases": ("ww", "wolf"),
    },
    "alpha_wolf": {
        "name": "Alpha Wolf",
        "emoji": "⚡️",
        "team": WOLF,
        "tags": _tags(PACK, KILLER, NIGHT_KILLER, VISITOR, BAD, CONVERTER, CULT_IMMUNE, STEAL_IMMUNE),
        "aliases": ("aw", "alpha"),
    },
    # Pack member, but kills nothing itself — its death grants the pack a second victim.
    "wolf_cub": {
        "name": "Wolf Cub",
        "emoji": "🐶",
        "team": WOLF,
        "tags": _tags(PACK, VISITOR, BAD, CULT_IMMUNE, STEAL_IMMUNE),
        "aliases": ("cub",),
    },
    # Freezes rather than eats, so PACK without KILLER.
    "snow_wolf": {
        "name": "Snow Wolf",
        "emoji": "🐺☃️",
        "team": WOLF,
        "tags": _tags(PACK, VISITOR, BAD, CULT_IMMUNE, STEAL_IMMUNE),
        "aliases": ("sw",),
    },
    # The mirror of the WolfMan: a real wolf the Seer reads as a villager.
    "lycan": {
        "name": "Lycan",
        "emoji": "🐺🌝",
        "team": WOLF,
        "tags": _tags(PACK, KILLER, NIGHT_KILLER, VISITOR, BAD, CULT_IMMUNE, STEAL_IMMUNE),
        "aliases": (),
    },
    # Wolf team, wolf-aligned seer, no kill of its own — and notably neither cult- nor
    # steal-immune, since only actual wolves are protected.
    "sorcerer": {"name": "Sorcerer", "emoji": "🔮", "team": WOLF, "tags": _tags(BAD), "aliases": ("sorc",)},
    # --- Cult ---
    "cultist": {
        "name": "Cultist",
        "emoji": "👤",
        "team": CULT,
        "tags": _tags(BAD, CONVERTER, VISITOR, STEAL_IMMUNE),
        "aliases": ("cult",),
    },
    # --- Solo ---
    "serial_killer": {
        "name": "Serial Killer",
        "emoji": "🔪",
        "team": SOLO,
        "tags": _tags(KILLER, NIGHT_KILLER, VISITOR, BAD, LONER, CULT_IMMUNE, STEAL_IMMUNE),
        "aliases": ("sk", "va"),
    },
    "arsonist": {
        "name": "Arsonist",
        "emoji": "🔥",
        "team": SOLO,
        "tags": _tags(KILLER, NIGHT_KILLER, VISITOR, BAD, LONER, CULT_IMMUNE),
        "aliases": ("arso",),
    },
    # Solo but not a killer, which is why LONER and BAD are separate tags.
    "tanner": {"name": "Tanner", "emoji": "👺", "team": SOLO, "tags": _tags(LONER), "aliases": ()},
    "doppelganger": {
        "name": "Doppelgänger",
        "emoji": "🎭",
        "team": SOLO,
        "tags": _tags(ROLE_SWING, LONER, CULT_IMMUNE),
        "aliases": ("dg", "dopp"),
    },
    "thief": {
        "name": "Thief",
        "emoji": "😈",
        "team": SOLO,
        "tags": _tags(ROLE_SWING, VISITOR, CULT_IMMUNE),
        "aliases": (),
    },
}


# A player told they are the Seer cannot know they are not the Fool — the game tells both
# the same thing. `/role sf` records that honestly rather than forcing a guess, and the
# player is treated as eligible for either role's achievements until they find out.
SEER_FOOL = ("seer", "fool")
_SEER_FOOL_ALIASES = ("sf", "s/f", "seerfool", "seer/fool", "foolseer")


_NON_ALNUM = re.compile(r"[^a-z0-9]")

# The game names roles with an article — /rolelist says "the Seer", "a Villager", and a
# death line reads "Dead - the Serial Killer". Stripped before punctuation is removed,
# since by then "the seer" has become "theseer" and the article is unrecoverable. No role
# name begins with a word that is only an article, so this can never eat part of one.
_ARTICLE = re.compile(r"^(?:the|a|an)\s+")


def normalise(text):
    """Fold a typed role name to its lookup key.

    Case, spacing and punctuation all vary in play ("Alpha Wolf", "alpha-wolf", "ALPHAWOLF"),
    and the game's own names carry accents and emoji the keyboard makes awkward — hence
    unidecode, which is already a dependency: it maps "Doppelgänger" to "doppelganger" so
    the obvious ASCII spelling resolves, and drops the trailing emoji from "Serial Killer 🔪"
    so a role copied out of a game message resolves too. Returns "" for input with nothing
    to match on.
    """
    if not text:
        return ""
    folded = _ARTICLE.sub("", unidecode(text).lower().strip())
    return _NON_ALNUM.sub("", folded)


def _build_alias_index():
    """name/alias key -> tuple of role ids.

    Built once at import. A tuple rather than a single id because of the Seer/Fool pair;
    every other entry has exactly one. Collisions are a programming error, not a runtime
    condition — two roles claiming one alias means a player's `/role` silently resolves to
    whichever was defined last — so tests/test_roles.py asserts the index is injective.
    """
    index = {}
    for role_id, role in ROLES.items():
        for spelling in (role_id, role["name"]) + tuple(role["aliases"]):
            key = normalise(spelling)
            if key:
                index[key] = (role_id,)
    for spelling in _SEER_FOOL_ALIASES:
        index[normalise(spelling)] = SEER_FOOL
    return index


ALIASES = _build_alias_index()


# --- Persian ---------------------------------------------------------------
#
# The game bot prints roles in the group's language, so a dead row in a Persian game says
# "💀 مرده - روستایی 👱" and nothing in the English registry can place it. These are the
# names from the game's own `Persian Normal.xml`, one per role the file translates. The
# Spumpkin has no string in the engine at all, in any language, so it only ever arrives in
# English. Each is the role's own key (`Pacifist`, not the `Peace!` message beside it).
#
# A table of its own rather than more aliases on ROLES, because `normalise` runs everything
# through unidecode: Persian letters come out as lossy Latin, so two distinct names could
# collide, and `test_no_alias_claims_two_roles` would be asserting about a guess.
FA_NAMES = {
    "villager": "روستایی",
    "drunk": "مست",
    "seer": "پیشگو",
    "cursed": "نفرین شده",
    "harlot": "فاحشه",
    "beholder": "ناظر",
    "gunner": "تفنگدار",
    "traitor": "خائن",
    "guardian_angel": "فرشته نگهبان",
    "detective": "کاراگاه",
    "apprentice_seer": "پیشگوی رزرو",
    "cultist_hunter": "شکارچی",
    "wild_child": "بچه وحشی",
    "fool": "احمق",
    "mason": "فراماسون",
    "cupid": "الهه عشق",
    "hunter": "کلانتر",
    "mayor": "کدخدا",
    "prince": "شاهزاده",
    "clumsy": "پسر گیج",
    "blacksmith": "آهنگر",
    "sandman": "خواب گذار",
    "oracle": "پیشگوی نگاتیوی",
    "wolfman": "گرگ نما",
    "pacifist": "صلح گرا",
    "wise_elder": "ریش سفید",
    "troublemaker": "دردسرساز",
    "chemist": "شیمیدان",
    "grave_digger": "گورکن",
    "augur": "رمال",
    "chef": "سرآشپز",
    "barkeep": "ساقی",
    "werewolf": "گرگینه",
    "alpha_wolf": "گرگ آلفا",
    "wolf_cub": "توله گرگ",
    "snow_wolf": "گرگ برفی",
    "lycan": "گرگ ایکس",
    "sorcerer": "جادوگر",
    "cultist": "فرقه گرا",
    "serial_killer": "قاتل زنجیره ای",
    "arsonist": "آتش زن",
    "tanner": "منافق",
    "doppelganger": "همزاد",
    "thief": "دزد",
}

# Persian script, Arabic Supplement and the presentation forms: enough to say "this text is
# Persian" without caring which letters. The harakat and tatweel are carved out of the
# range — they are marks on a letter, and the file does write one into a name ("سرآَشپز").
_PERSIAN_LETTER = re.compile(r"(?![\u064B-\u065F\u0670\u0640])[\u0600-\u06FF\u0750-\u077F\uFB50-\uFDFF\uFE70-\uFEFF]")

# Keyboards disagree about two letters: the Arabic yeh and kaf look like the Persian ones
# and are different code points, so a name typed on an Arabic layout would otherwise miss.
_FA_FOLD = str.maketrans({"ي": "ی", "ك": "ک", "ة": "ه", "ۀ": "ه"})


def normalise_fa(text):
    """Fold a Persian role name to its lookup key: letters only, no spacing or emoji.

    The ZWNJ that Persian uses inside compounds is not a letter and goes with the spaces,
    which is what lets "نفرین‌شده" and "نفرین شده" be the same role.
    """
    if not text:
        return ""
    return "".join(ch for ch in text.translate(_FA_FOLD) if _PERSIAN_LETTER.match(ch))


# Display tables by language. English is the registry itself and needs no entry.
NAMES_BY_LANG = {"fa": FA_NAMES}

FA_ALIASES = {normalise_fa(name): role_id for role_id, name in FA_NAMES.items()}

# What a Persian group actually types: the first word of a compound name ("فرقه" for
# "فرقه گرا"), the way an English table types "alpha" for the Alpha Wolf. Seen in production
# on 2026-12-12, when each of these was refused. Kept apart from `FA_NAMES` because that table
# is also what the bot *prints* — adding these there would change what the roster says — and
# apart from `FA_ALIASES` so the one-name-per-role invariant over the official names still
# holds. "گرگ" alone is the plain werewolf; the other wolves are spelt out ("گرگ آلفا").
FA_SHORT_FORMS = {
    normalise_fa(typed): role_id
    for typed, role_id in {
        "فرقه": "cultist",
        "جادو": "sorcerer",
        "فرشته": "guardian_angel",
        "قاتل": "serial_killer",
        "گور": "grave_digger",
        "صلح": "pacifist",
        "الهه": "cupid",
        "گرگ": "werewolf",
        "روس": "villager",
        "الفا": "alpha_wolf",
        "ریش": "wise_elder",
        "الکلی": "drunk",
    }.items()
}


def resolve(text):
    """Role ids for a typed name: one id, two for the Seer/Fool pair, or () if unknown.

    Always a tuple, so callers cannot forget the ambiguous case and end up storing a bare
    string that means "seer" when the player only knows they were told they were one.

    Text in Persian script is looked up by its own table first. English is the fallback for
    it as well, since a Persian group still types "sf" and a role the file does not
    translate arrives in English.
    """
    if text and _PERSIAN_LETTER.search(text):
        key = normalise_fa(text)
        role_id = FA_ALIASES.get(key) or FA_SHORT_FORMS.get(key)
        if role_id is not None:
            return (role_id,)
    return ALIASES.get(normalise(text), ())


def suggest(text, limit=3):
    """Display names closest to unrecognised input, for a "did you mean" reply.

    Matching happens on the normalised keys — the alias table's own vocabulary — so a
    near-miss on a short code ("bl" for the Blacksmith) is as findable as one on a full
    name. Returns display names in best-first order, de-duplicated: several keys map to
    one role, and offering "Blacksmith, Blacksmith, Blacksmith" reads as a bug.
    """
    key = normalise(text)
    if not key:
        return []
    names = []
    for match in difflib.get_close_matches(key, ALIASES.keys(), n=limit * 3, cutoff=0.6):
        for role_id in ALIASES[match]:
            name = ROLES[role_id]["name"]
            if name not in names:
                names.append(name)
        if len(names) >= limit:
            break
    return names[:limit]


def display(role_id):
    """A role as players see it: "Alpha Wolf ⚡️". Falls back to the raw id if unknown.

    Never raises. Session state is persisted and reloaded, so a payload written before a
    role id was renamed must still render something rather than take the message down.
    """
    role = ROLES.get(role_id)
    if role is None:
        return role_id
    # The name in the language of the update being handled, when the game has one. English is
    # the fallback for every role the game never translated (the Spumpkin) and for every
    # language without a table, so nothing renders differently until somebody asks for `fa`.
    name = NAMES_BY_LANG.get(i18n.current_lang(), {}).get(role_id) or role["name"]
    return "{} {}".format(name, role["emoji"])


def team_of(role_id):
    """The role's team, or None if the id is unknown."""
    role = ROLES.get(role_id)
    return None if role is None else role["team"]


def has_tag(role_id, tag):
    """Whether a role carries a tag. False for unknown ids rather than raising."""
    role = ROLES.get(role_id)
    return role is not None and tag in role["tags"]


def with_tag(tag):
    """Every role id carrying `tag`, in registry order."""
    return tuple(role_id for role_id, role in ROLES.items() if tag in role["tags"])


def in_team(team):
    """Every role id on `team`, in registry order."""
    return tuple(role_id for role_id, role in ROLES.items() if role["team"] == team)
