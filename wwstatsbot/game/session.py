"""Stand-in game session state: the roster, what everyone revealed, and who is alive.

Pure state. Nothing here touches Telegram, renders a message or decides what a player can
earn — that keeps the rules of the session testable without a bot, and means the handler
module is only about turning updates into these calls.

**The session lives in `chat_data`**, which buys two properties for free: it is per-chat,
so one group's game can never leak into another's, and `RedisPersistence` keeps it across
restarts when `REDIS_URL` is set. The price is that every value must survive a JSON
round-trip — dict keys come back as strings, tuples come back as lists — so player ids are
stored as **string keys** throughout and normalised on the way in. A session that silently
stopped matching its own players after a redeploy would be worse than one that was lost.

**The roster is closed.** It is taken from the game bot's player list when `/gs` runs, and
only those players exist for the rest of the session: they are the ones who may reveal, be
targeted, or die. Anyone else is not in the game, and a stand-in that let a passer-by write
into a live roster would be worse than one that ignored them.
"""

from wwstatsbot.game import roles

KEY = "standin"

# Where a session goes when it ends, for as long as it can still be restarted. A separate
# key rather than a flag on the session itself: every command in the module gates on
# `get()`, and a dict that was still there under the live key — however it was marked —
# is one missed check away from a dead game accepting reveals again.
ARCHIVE_KEY = "standin_ended"


# What a player's entry looks like before they have revealed anything. `roles` is a list
# rather than a single id because /role sf records a Seer/Fool pair the player themselves
# cannot yet distinguish (see roles.SEER_FOOL).
def _blank_player(name):
    return {
        "name": name,
        # Telegram @handle, lowercased, when we have seen one. Display names change and
        # collide; a handle is the stable thing players type at each other.
        "username": None,
        "roles": [],
        # Wild Child / Doppelgänger only. Stored as the model's id, resolved to a name at
        # render time so a rename cannot leave a stale label in the message.
        "model": None,
        # Lover status is a flag with an optional partner, not a pair: the real manager
        # accepts a bare /love and marks each partner with a heart rather than listing a
        # couple, and some achievements only need "this player is a lover".
        "lover": False,
        "partner": None,
        "alive": True,
        # Achievements this player already holds, from the stats API. None means "not
        # fetched" and is treated as "we don't know", which shows everything: over-offering
        # is recoverable by the player, and hiding an achievement they could still earn is
        # the failure this whole list exists to prevent.
        "attained": None,
    }


def start(chat_data, user_id, players, unresolved, now):
    """Open a session for this chat and return it. Overwrites any existing one.

    `players` is the (id, name) list read out of the game bot's roster. Names are stored
    **unescaped**; escaping happens once at render time, so a persistence round-trip cannot
    double-escape a player called "Al & Sons".
    """
    session = {
        "started_by": user_id,
        "started_at": now,
        "order": [uid for uid, _ in players],
        "players": {str(uid): _blank_player(name) for uid, name in players},
        # @username mentions carry no id, so those players cannot be tracked at all. Kept
        # so the reply can say so rather than pretending the roster is complete.
        "unresolved": list(unresolved),
        "state_message_id": None,
        "list_message_id": None,
        # The roster message, once pinned. Stored rather than assumed from
        # state_message_id, because it is the record of *us having pinned it*: without it
        # a session that could not pin (no permission) would still try to unpin at the end
        # and clear whatever pin the group actually has.
        "pinned_message_id": None,
        "stop_armed_by": None,
        "stop_armed_at": None,
        # The idle warning's End button arms separately from the roster's Stop. Shared
        # state would let a stray tap on one and a stray tap on the other add up to an
        # ending, which is the exact thing arming exists to prevent.
        "end_armed_by": None,
        "end_armed_at": None,
        # What the Beholder told us. The Beholder is *shown* the real Seer at the start of
        # the game, which makes them the one player whose claim settles the Seer/Fool
        # question for everybody else — see set_no_seer/set_seer.
        "no_seer": False,
        "seer_id": None,
        # A lynch order somebody typed, overriding the rotating one derived from the
        # roster. None means "use the rotating order", which is the default and what
        # /rslo goes back to. Session-scoped on purpose: the rotating order is a fact
        # about *this* roster, so an override of it has no meaning in the next game.
        "lynch_order": None,
        "last_activity": now,
    }
    chat_data[KEY] = session
    return session


def get(chat_data):
    """This chat's session, or None. The gate every command starts with."""
    return chat_data.get(KEY)


def end(chat_data):
    """Close the session. Returns the session that was ended, or None."""
    return chat_data.pop(KEY, None)


def touch(session, now):
    """Record activity, which is what the idle timer measures."""
    session["last_activity"] = now


def archive(chat_data, session, now):
    """Keep an ended session aside so it can be picked up again.

    A game ends while the chat is looking somewhere else — the idle timer fires, or
    somebody taps Stop a round early — and rebuilding a roster by hand costs every player
    a `/role` they already sent. The session is therefore not thrown away at the end, it
    is set aside with the time it ended at, and the handler decides how long that is worth
    offering for (see `_RESTART_SECONDS`).

    Stored under its own key rather than left in place, so every `get()` in the module
    still reads "there is no session here" the moment one ends. Nothing about an archived
    session is live: no command writes to it and no timer touches it.
    """
    chat_data[ARCHIVE_KEY] = {"session": session, "ended_at": now}


def archived(chat_data, now, within):
    """The ended session, if one ended within `within` seconds. Otherwise None.

    The age is checked here rather than trusted to the expiry job, because the job is the
    half that does not survive a restart: `chat_data` is persisted to Redis and PTB's
    JobQueue is not, so a redeploy during the window would otherwise leave an archive that
    nothing was ever going to clear and a Restart button that worked days later.
    """
    entry = chat_data.get(ARCHIVE_KEY)
    if entry is None:
        return None
    if now - entry.get("ended_at", 0) > within:
        return None
    return entry["session"]


def restore(chat_data, now, within):
    """Make the archived session live again and return it, or None if it is too old.

    The restored session keeps its message ids, so the roster and the list it was already
    editing carry on being the ones it edits — a restart that posted a second roster would
    leave the chat with two, one of them lying.
    """
    session = archived(chat_data, now, within)
    if session is None:
        return None
    chat_data.pop(ARCHIVE_KEY, None)
    session["last_activity"] = now
    chat_data[KEY] = session
    return session


def discard(chat_data):
    """Forget an ended session for good. Returns it, or None if there was none."""
    entry = chat_data.pop(ARCHIVE_KEY, None)
    return entry["session"] if entry else None


# --- Reveals typed before there is a session -------------------------------
#
# The game bot announces that it is assigning roles, and its player list arrives five to
# ten seconds later — a gap in which every player has already been told their role in PM
# and several of them have typed it into the group. Those reveals had nowhere to go: the
# roster they belong to did not exist yet, so `get()` answered None and the command went
# silently nowhere, and the player was left believing it had landed.
#
# So the announcement opens a buffer instead, and the reveals typed into the gap are held
# here until a roster does arrive and can say who was playing. Kept out of the session
# dict entirely, under its own chat_data key: this is not a session, nothing may be read
# off it, and the one thing it must never do is look like one to a command that gates on
# `get()`.
EARLY_KEY = "standin_early"


def open_early(chat_data, now, within):
    """Start holding reveals for a game whose roster has not arrived. True if it opened.

    Idempotent while a buffer is still fresh, because the game bot editing the message
    this is read from would otherwise throw away everything typed since — the reveals this
    exists to keep.
    """
    if early_open(chat_data, now, within):
        return False
    chat_data[EARLY_KEY] = {"opened_at": now, "roles": {}}
    return True


def early_open(chat_data, now, within):
    """Whether a reveal typed right now would be held."""
    entry = chat_data.get(EARLY_KEY)
    return entry is not None and now - entry.get("opened_at", 0) <= within


def record_early(chat_data, user_id, role_ids, now, within):
    """Hold one player's reveal until a roster exists. True when it was kept.

    Last one wins, exactly as `set_roles` does: somebody correcting what they typed in the
    gap is saying the same thing as somebody correcting it a minute later.
    """
    if not early_open(chat_data, now, within):
        return False
    chat_data[EARLY_KEY]["roles"][str(user_id)] = list(role_ids)
    return True


def take_early(chat_data, now, within):
    """Everything held for the coming roster, as {user_id: role_ids}, and forget it.

    Always forgotten, even when it was too old to use: a session opening is the moment the
    chat moved on, and a buffer left behind would be applied to the game after this one.
    """
    entry = chat_data.pop(EARLY_KEY, None)
    if entry is None or now - entry.get("opened_at", 0) > within:
        return {}
    return {int(uid): list(role_ids) for uid, role_ids in entry["roles"].items()}


def is_member(session, user_id):
    """Whether this user is in the roster.

    The only authorisation this feature has. Everything that writes to a session is gated
    on it, because a stand-in that accepted commands from outside the game would be
    corrupting a live roster on the strength of a stray message.
    """
    return str(user_id) in session["players"]


def player(session, user_id):
    """One player's entry, or None if they are not in the roster."""
    return session["players"].get(str(user_id))


def players_in_order(session):
    """(user_id, entry) pairs in the game bot's own roster order.

    Roster order, not reveal order: the state message is read against the game bot's list,
    and a message whose rows moved between edits is hard to read at a glance.
    """
    for uid in session["order"]:
        entry = session["players"].get(str(uid))
        if entry is not None:
            yield int(uid), entry


def name_of(session, user_id):
    """A player's display name, or None. Unescaped — callers escape at render time."""
    entry = player(session, user_id)
    return None if entry is None else entry["name"]


# --- Writes ----------------------------------------------------------------


# Only these two roles have a role model, so only they are valid /rm targets.
ROLE_MODEL_ROLES = ("wild_child", "doppelganger")


def set_roles(session, user_id, role_ids):
    """Record what a player revealed. Returns the entry, or None if not in the roster.

    Overwrites rather than merges, deliberately: roles change all game — the Thief steals,
    the Cursed turns, the Wild Child's model dies — so a second /role is the normal way to
    say "I am something else now", not a mistake to be rejected.

    The role model goes with the role it was chosen for. A Wild Child who reveals as a
    Werewolf has no role model any more, and leaving the id behind printed
    "Werewolf (role model: X)" beside their name for the rest of the game. It is kept when
    the same model role is revealed again — re-typing `/role wc` is how somebody asks
    whether their reveal landed, and must not undo the `/rm` they already made — and
    dropped when the player moves to a different role, including from one model role to the
    other, since a Wild Child's pick says nothing about whom a Doppelgänger copies.

    Dropped from the *player*, not lost: `_carry_role_models` hands it to whoever next holds
    that role, so a theft done with two `/role`s does not make the new holder choose again.
    """
    entry = player(session, user_id)
    if entry is None:
        return None
    before = list(entry["roles"])
    entry["roles"] = _settle_seer_fool(session, user_id, role_ids)
    _carry_role_models(session, user_id, before)
    if not set(entry["roles"]) & set(ROLE_MODEL_ROLES):
        entry["model"] = None
    return entry


def _carry_role_models(session, user_id, before):
    """Keep a role model with its role when the role changes hands through /role.

    The Thief swaps identities and the built-in /steal moves the model along with them
    (`swap_roles`). But players mostly do not use it: the thief and the victim each type
    their own `/role`, and with the model stored against the *player* the old Doppelgänger
    kept a choice that is no longer theirs while the new one started from nothing and had to
    name it all over again. The choice is made once and cannot be changed for the rest of the
    game, so it is remembered here and handed to whoever next holds the role.

    Order-independent, because the two `/role`s arrive in either order: a model taken off
    somebody who dropped the role goes straight to anyone already holding it without one,
    and is otherwise held in `role_models` for whoever claims it next.
    """
    entry = player(session, user_id)
    remembered = session.setdefault("role_models", {})
    for role in ROLE_MODEL_ROLES:
        had, has = role in before, role in entry["roles"]
        if had and not has and entry["model"] is not None:
            heir = next(
                (e for uid, e in players_in_order(session) if uid != user_id and _has(e, role) and e["model"] is None),
                None,
            )
            if heir is not None:
                heir["model"] = entry["model"]
            else:
                remembered[role] = entry["model"]
            entry["model"] = None
        elif has and not had and entry["model"] is None and role in remembered:
            entry["model"] = remembered.pop(role)


def _settle_seer_fool(session, user_id, role_ids):
    """Resolve an unsure "seer or fool" claim when the Beholder has already answered it.

    A player told they are the Seer cannot know they are not the Fool — but the Beholder
    can, because the game shows them the real Seer. So once the Beholder has said there is
    no Seer, or named someone else as it, a later `/role sf` is not ambiguous at all: that
    player is the Fool, and recording them as possibly-Seer would hand them achievements
    they cannot earn while withholding the Fool's.

    Applied here rather than at the call site so no command can bypass it.
    """
    role_ids = list(role_ids)
    if set(role_ids) != set(roles.SEER_FOOL):
        return role_ids
    named_someone_else = session.get("seer_id") not in (None, user_id)
    if session.get("no_seer") or named_someone_else:
        return ["fool"]
    return role_ids


def set_no_seer(session):
    """Record the Beholder's "there is no Seer". Returns the players it settled.

    Retroactive as well as forward-looking: anyone already recorded as unsure is the Fool
    from this moment, and leaving them ambiguous would keep offering the Seer's
    achievements to somebody who provably cannot earn one.
    """
    session["no_seer"] = True
    settled = []
    for uid, entry in players_in_order(session):
        if set(entry["roles"]) == set(roles.SEER_FOOL):
            entry["roles"] = ["fool"]
            settled.append(uid)
    return settled


def set_seer(session, seer_id):
    """Record the Beholder's named Seer. Returns (seer_entry, settled_ids), or None.

    Names one player as the Seer *and* settles everyone else's unsure claim, because both
    follow from the same fact: the Beholder saw who it was.
    """
    entry = player(session, seer_id)
    if entry is None:
        return None
    session["seer_id"] = seer_id
    session["no_seer"] = False
    entry["roles"] = ["seer"]
    settled = []
    for uid, other in players_in_order(session):
        if uid != seer_id and set(other["roles"]) == set(roles.SEER_FOOL):
            other["roles"] = ["fool"]
            settled.append(uid)
    return entry, settled


def set_model(session, user_id, model_id):
    """Record a role model. Returns the entry, or None if either player is unknown."""
    entry = player(session, user_id)
    if entry is None or player(session, model_id) is None:
        return None
    entry["model"] = model_id
    return entry


def set_lover(session, user_id, partner_id=None):
    """Mark a player as in love, and their partner too when one is named.

    Symmetric on purpose. Love is mutual in this game, and a one-sided record would show a
    heart against one of the couple and not the other — which reads as a bug in the list
    rather than as a half-finished command.
    """
    entry = player(session, user_id)
    if entry is None:
        return None
    entry["lover"] = True
    if partner_id is not None:
        partner = player(session, partner_id)
        if partner is None:
            return None
        entry["partner"] = partner_id
        partner["lover"] = True
        partner["partner"] = user_id
    return entry


def swap_roles(session, a_id, b_id):
    """Exchange two players' roles and role models — the Thief's theft, in one step.

    The model travels with the role because it belongs to it: a stolen Wild Child is only
    meaningful alongside whoever the Wild Child was watching.
    """
    a, b = player(session, a_id), player(session, b_id)
    if a is None or b is None:
        return None
    a["roles"], b["roles"] = b["roles"], a["roles"]
    a["model"], b["model"] = b["model"], a["model"]
    return a, b


def set_alive(session, user_id, alive):
    """Mark one player alive or dead. Returns the entry, or None if unknown."""
    entry = player(session, user_id)
    if entry is None:
        return None
    entry["alive"] = alive
    return entry


def sync_alive(session, alive_ids):
    """Reconcile the whole roster against the game bot's list. Returns (died, revived).

    A **full reset, not a diff**: the game bot's roster is the authority, so anyone it
    lists is alive — including a player a mistyped /dead killed off — and anyone it does
    not is dead. Being able to undo a bad /dead matters more than guarding against a bad
    parse, and the caller checks the roster's own count before calling this, which is the
    better guard.
    """
    alive_ids = {str(uid) for uid in alive_ids}
    died, revived = [], []
    for uid, entry in list(players_in_order(session)):
        should_be_alive = str(uid) in alive_ids
        if entry["alive"] and not should_be_alive:
            died.append(uid)
        elif not entry["alive"] and should_be_alive:
            revived.append(uid)
        entry["alive"] = should_be_alive
    return died, revived


def set_username(session, user_id, username):
    """Remember a player's @handle so a plain @mention of them can be resolved later."""
    entry = player(session, user_id)
    if entry is None or not username:
        return None
    entry["username"] = username.lower().lstrip("@")
    return entry


def set_attained(session, user_id, names):
    """Record what a player has already earned. Returns the entry, or None if unknown."""
    entry = player(session, user_id)
    if entry is None:
        return None
    entry["attained"] = sorted(names)
    return entry


def already_has(session, user_id, achievement):
    """Whether a player already holds an achievement.

    False when their list was never fetched: an unknown answer must not hide a row. The
    stats API is the sort of thing that is briefly unavailable, and a game played during
    one of those minutes should still get a list.
    """
    entry = player(session, user_id)
    if entry is None or entry["attained"] is None:
        return False
    return achievement in entry["attained"]


# --- Reads for the feasibility layer ---------------------------------------


def revealed_roles(session, alive_only=True):
    """user_id -> tuple of role ids, for players who have revealed.

    Dead players are left out by default, and that is a judgement call worth stating: the
    list answers "what is still possible", and an achievement needing a harlot to visit is
    not still possible once the harlot is dead. Unrevealed players are absent too — we know
    nothing about them, and guessing would be worse than a shorter list.
    """
    revealed = {}
    for uid, entry in players_in_order(session):
        if alive_only and not entry["alive"]:
            continue
        if entry["roles"]:
            revealed[uid] = tuple(entry["roles"])
    return revealed


def player_facts(session):
    """user_id -> the facts about a player that no role composition can see.

    Cupid's couple and a Wild Child's role model are choices made *inside* a game, and once
    one has been made it closes achievements that the roles alone still say are open. A
    third player is not going to be in love with the Tanner when the couple is already
    somebody else, and "your role model being yourself" is unreachable for everybody the
    recorded model does not name. `feasibility.Facts` is what turns these into an answer;
    this is only the reading.

    **Every player, alive or not**, unlike `revealed_roles`. A couple stays a couple after
    one of them dies, so counting only the living would reopen the question for the whole
    table the moment a lover was lynched — which is the opposite of what the death told us.
    """
    facts = {}
    for uid, entry in players_in_order(session):
        facts[uid] = {
            "lover": bool(entry["lover"]),
            "partner": entry["partner"],
            "model": entry["model"],
        }
    return facts


# --- Lynch order -----------------------------------------------------------
#
# Two orders exist and only one is stored. The rotating order is computed from the living
# roster on demand, so it follows deaths without anybody re-typing it; a typed order is
# stored verbatim and wins until it is cleared.


def set_lynch_order(session, value):
    """Store a lynch order, or clear it with None. Returns what is now in force.

    Two shapes go in this one field, and which one it is says how to render it:

    * a **list of user ids** — an order somebody named player by player, so names and
      aliveness are resolved at render time and a rename cannot leave a stale label;
    * a **string** — free text nobody could resolve to players, printed verbatim.

    One field rather than two because they are alternatives, never both, and because
    `isinstance` tells them apart with no tag to keep in sync. Both survive JSON: a list of
    ints comes back as a list of ints.
    """
    session["lynch_order"] = value if value else None
    return session["lynch_order"]


def lynch_order(session):
    """The stored lynch order — ids, text, or None when the rotating one is in force.

    `.get()` rather than `[]`: sessions started before this field existed are still in
    Redis, and one of them must not take a command down.
    """
    return session.get("lynch_order")


def lynch_order_players(session, ids):
    """The living players among `ids`, in the order given, as (user_id, name) pairs.

    Resolved on every render rather than stored, so the order follows a rename, and a
    player who dies after it was set drops out instead of being an instruction pointing at
    a corpse. Unknown ids are skipped: the roster can only shrink under us.
    """
    found = []
    for uid in ids:
        entry = player(session, uid)
        if entry is not None and entry["alive"]:
            found.append((uid, entry["name"]))
    return found


def close_lynch_cycle(players):
    """Repeat the first player at the end, which is what makes an order a lynch order.

    Everybody lynches the player below them, so the repeat closes the cycle and hands every
    player exactly one vote. A single survivor is left alone: there is nobody below them,
    and the closed form would tell them to lynch themselves.
    """
    if len(players) < 2:
        return list(players)
    return list(players) + [players[0]]


def rotating_lynch_order(session):
    """The living roster as (user_id, name) pairs, with the first repeated at the end.

    Everybody lynches the player below them, so repeating the first player closes the cycle
    and every player receives exactly one vote — which is the whole point, and is why the
    list is one longer than the roster.

    The *living* roster: a dead player can neither vote nor be voted for, so leaving them
    in would hand two players an instruction pointing at a corpse.

    Ids as well as names, because the rendered list mentions each player, and a mention
    needs the id. Names are unescaped here as everywhere in this module; escaping happens
    once at render time.
    """
    players = [(uid, entry["name"]) for uid, entry in players_in_order(session) if entry["alive"]]
    return close_lynch_cycle(players)


def revealed_count(session):
    """(revealed, total) — the counter the Possible Achievements post carries.

    The roster used to carry it too, and it was the wrong count there: see `alive_count`.
    """
    total = len(session["order"])
    revealed = sum(1 for _, entry in players_in_order(session) if entry["roles"])
    return revealed, total


def alive_count(session):
    """(alive, total) — the counter the roster carries.

    The roster's header sits over the living, with a Dead Players section beneath it, so a
    count of who had *revealed* described neither of the two lists under it: a full table
    of sixteen read "16 / 16" with half of them dead. The game bot's own roster says
    "Players Alive: 3 / 12", which is what this mirrors — the revealed count is still the
    right one for the achievements post, where every player is listed either way.
    """
    total = len(session["order"])
    alive = sum(1 for _, entry in players_in_order(session) if entry["alive"])
    return alive, total


# --- Transforms ------------------------------------------------------------
#
# Roles change when people die, and the manager is expected to keep up: a Wild Child whose
# role model was eaten is a wolf from that moment, and listing them as a Wild Child for the
# rest of the game would give them the wrong achievements twice over — theirs, and not the
# pack's.
#
# Each rule below is stated in the game's own terms and applied to a fixed point, because
# transforms cascade: a lover dying of sorrow can be the death that promotes an Apprentice
# Seer, whose promotion changes nothing else but might have. The iteration cap is a
# backstop against a cycle nobody anticipated (two Doppelgängers shadowing each other),
# because a stand-in that hangs is worse than one that stops transforming.

_TRANSFORM_PASSES = 10

# Why a role changed, for the reply. Kept as plain identifiers rather than prose so the
# handler owns the wording and this module stays free of user-visible strings.
BY_MODEL_DEATH = "model_died"
BY_SEER_DEATH = "seer_died"
BY_LAST_WOLF_DEATH = "wolves_dead"
BY_SORROW = "sorrow"


def _has(entry, *role_ids):
    return any(role_id in entry["roles"] for role_id in role_ids)


def _any_alive_with_tag(session, tag):
    return any(
        entry["alive"] and any(roles.has_tag(role_id, tag) for role_id in entry["roles"])
        for _, entry in players_in_order(session)
    )


def _any_dead_with_tag(session, tag):
    return any(
        not entry["alive"] and any(roles.has_tag(role_id, tag) for role_id in entry["roles"])
        for _, entry in players_in_order(session)
    )


def _dead(session, user_id):
    entry = player(session, user_id)
    return entry is not None and not entry["alive"]


def apply_transforms(session):
    """Run every death-triggered role change until nothing more fires.

    Returns a list of {user_id, roles, reason} describing what changed, so the caller can
    report it. An empty list means the deaths that just landed changed nobody's role.
    """
    changes = []
    for _ in range(_TRANSFORM_PASSES):
        changed = False

        for uid, entry in list(players_in_order(session)):
            # A lover dies of sorrow. First, because the death it causes can trigger any
            # of the others below.
            if entry["alive"] and entry["partner"] is not None and _dead(session, entry["partner"]):
                entry["alive"] = False
                changes.append({"user_id": uid, "roles": list(entry["roles"]), "reason": BY_SORROW})
                changed = True
                continue

            if not entry["alive"] or entry["model"] is None or not _dead(session, entry["model"]):
                continue

            # The Wild Child turns when their role model dies — a plain Werewolf, never an
            # Alpha; the pack gains a member, not a leader.
            if _has(entry, "wild_child"):
                entry["roles"] = ["werewolf"]
                # The model belonged to the Wild Child they no longer are, exactly as the
                # Doppelgänger's is cleared below once it has been copied.
                entry["model"] = None
                changes.append({"user_id": uid, "roles": ["werewolf"], "reason": BY_MODEL_DEATH})
                changed = True
            # The Doppelgänger becomes whatever their model was. Their *current* roles, so
            # a model who had already transformed is copied as they ended up.
            elif _has(entry, "doppelganger"):
                model = player(session, entry["model"])
                if model is not None and model["roles"]:
                    entry["roles"] = list(model["roles"])
                    entry["model"] = None
                    session.get("role_models", {}).pop("doppelganger", None)
                    changes.append({"user_id": uid, "roles": list(entry["roles"]), "reason": BY_MODEL_DEATH})
                    changed = True

        # The Apprentice Seer is promoted once no Seer is left alive. Written as "no living
        # seer, but there was one" rather than "the seer died" so it cannot fire in a game
        # that never had a Seer to lose.
        if not _any_alive_with_role(session, "seer") and _any_dead_with_role(session, "seer"):
            for uid, entry in players_in_order(session):
                if entry["alive"] and _has(entry, "apprentice_seer"):
                    entry["roles"] = ["seer"]
                    changes.append({"user_id": uid, "roles": ["seer"], "reason": BY_SEER_DEATH})
                    changed = True
                    break

        # The Traitor becomes a wolf once the pack is gone. Same shape: a game with no
        # wolves at all must not promote them on the first death.
        if not _any_alive_with_tag(session, roles.PACK) and _any_dead_with_tag(session, roles.PACK):
            for uid, entry in players_in_order(session):
                if entry["alive"] and _has(entry, "traitor"):
                    entry["roles"] = ["werewolf"]
                    changes.append({"user_id": uid, "roles": ["werewolf"], "reason": BY_LAST_WOLF_DEATH})
                    changed = True
                    break

        if not changed:
            break

    return changes


def _any_alive_with_role(session, role_id):
    return any(entry["alive"] and role_id in entry["roles"] for _, entry in players_in_order(session))


def _any_dead_with_role(session, role_id):
    return any(not entry["alive"] and role_id in entry["roles"] for _, entry in players_in_order(session))
