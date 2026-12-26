"""Moves for a player who is too slow, and for one who is a program."""

from __future__ import annotations

from app.services.tilt.rules import BREATHER
from app.services.tilt.rules import CARDS
from app.services.tilt.rules import CHALLENGER
from app.services.tilt.rules import Table

# rules the boss likes less
MILD = ("breather", "sulk", "tax")


def known(table: Table, seat: int) -> dict[int, int]:
    """Powers of the covered maps the player has seen or can work out."""
    duel, left = table.duel, table.left()
    powers = {i: duel["table"][i]["power"] for i in left if seat in duel["table"][i]["seen"]}
    unknown = [i for i in left if i not in powers]
    if len(unknown) == 1:
        powers[unknown[0]] = duel["table"][unknown[0]]["power"]
    return powers


def average(table: Table) -> float:
    left = table.left()
    return sum(table.duel["table"][i]["power"] for i in left) / max(1, len(left))


def best_map(table: Table, seat: int) -> int:
    """The weakest one it knows, or a covered one when all it knows is worse than that."""
    powers, left = known(table, seat), table.left()
    if powers:
        weakest = min(powers, key=lambda i: powers[i])
        rest = [i for i in left if i not in powers]
        if not rest or powers[weakest] <= average(table):
            return weakest
        return table.rng.choice(rest)
    return table.rng.choice(left)


def card_to_use(table: Table, seat: int) -> tuple[int, int | None] | None:
    """(place in the hand, the map) or None when it would rather keep them."""
    duel, rng = table.duel, table.rng
    me, other = duel["players"][seat], duel["players"][1 - seat]
    left, powers = table.left(), known(table, seat)
    room = me["limit"] - me["tilt"]
    for index, card in enumerate(me["cards"]):
        if not table.playable(seat, card) or duel.get("extra") and card in ("double", "smash", "encore"):
            continue
        hidden = [i for i in left if i not in powers]
        if card == "peek" and hidden:
            return index, rng.choice(hidden)
        if card == "breathe" and me["tilt"] >= 8 and room > 6:
            return index, None
        if card == "passon" and not me["pass_on"]:
            return index, None
        if card == "warmup" or card in ("hidden", "smallcircles") and not other["mods"]:
            return index, None
        if card == "hype" and seat == CHALLENGER and len(powers) >= 1:
            strongest = max(powers, key=lambda i: powers[i])
            if powers[strongest] >= average(table):
                return index, strongest
        if card == "smash" and room < 14 and powers:
            return index, min(powers, key=lambda i: powers[i]) if seat == CHALLENGER else rng.choice(left)
        if card == "encore" and other["limit"] - other["tilt"] < 22:
            return index, None
        if card == "coin" and powers and min(powers.values()) > 5 and room > 20:
            return index, min(powers, key=lambda i: powers[i])
        if card == "reshuffle" and len(me["cards"]) >= 3:
            return index, None
    return None


def move(table: Table, seat: int, *, slow: bool = False) -> None:
    """The next move of this seat. `slow`: only what has to be done, for a player who ran out of time."""
    duel = table.duel
    phase = duel["phase"]
    if phase == "announce":
        choice = [r for r in duel["offered"] if r not in MILD] or duel["offered"]
        table.announce(seat, table.rng.choice(choice))
    elif phase == "accept":
        nasty = duel["rules"][-1] in ("double", "fog", "stronger", "lastcall", "decree")
        rich = duel["players"][seat]["tokens"] >= table.change_rule_cost() + 1
        table.accept(seat, change=nasty and rich and not slow)
    elif phase == "offer":
        powers = [slot["power"] for slot in duel["table"]]
        if not slow and table.change_cost() == 0 and sum(powers) > 13 and BREATHER not in powers:
            table.change_maps(seat)
        else:
            table.lock_in(seat)
    elif phase == "pick":
        used = None if slow else card_to_use(table, seat)
        if used:
            table.use_card(seat, used[0], used[1] if CARDS[duel["players"][seat]["cards"][used[0]]]["needs"] else None)
        else:
            table.pick(seat, table.rng.choice(table.left()) if slow else best_map(table, seat))
