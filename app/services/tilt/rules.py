"""The rules of TSG!tilt, without the network and without a clock.

Two players sit at a table with three maps. Their powers are known, but the maps lie face
down and shuffled. The challenger takes one, the boss takes one of the rest, and both play at the
same time. A map adds its power and a point for each percent of missed notes to the tilt of the
player, and whoever reaches their limit loses. Cards bend this, and the boss brings silly house
rules, each for one round.

A duel is a plain dict, so it can be kept in a file and shown to the players.
"""

from __future__ import annotations

import random
from typing import Any

Duel = dict[str, Any]

CHALLENGER, BOSS = 0, 1
LIMIT = 40
# what the boss of tsgsama can take, by how far the player got with her
STORY_LIMITS = (32, 37, 42, 47)
WINS_FOR_LEVEL = 3

POWERS = (1, 2, 3, 4, 5, 6, 7)
WALL, BREATHER = 9, -3
MOST_FOR_MISSES = 10
HAND = 4
TOTAL_TILT = 10  # this far over the limit

# Seconds of all maps of a round and how often they come. A longer map is harder to play cleanly, so they are close.
LENGTHS = {(30, 60): 2, (61, 120): 3, (121, 180): 3, (181, 240): 1, (241, 300): 1}

# from this much tilt the cards work on the second and on the third level
CARD_LEVELS = (0, 14, 27)
FOG = 10

# "needs": what a card is pointed at
CARDS: dict[str, dict[str, Any]] = {
    "peek": {"needs": "map", "weight": 5},
    "double": {"needs": None, "weight": 2},
    "breathe": {"needs": None, "weight": 4},
    "hype": {"needs": "map", "weight": 3, "from": 8},
    "encore": {"needs": None, "weight": 2, "from": 8},
    "smash": {"needs": "map", "weight": 2},
    "warmup": {"needs": None, "weight": 2},
    "coin": {"needs": "map", "weight": 3},  # only who played it knows
    "passon": {"needs": None, "weight": 2},
    "reshuffle": {"needs": None, "weight": 1},
    "hidden": {"needs": None, "weight": 2},
    "smallcircles": {"needs": None, "weight": 2, "from": 14},
}

# In duels with tsgsama the player starts with these, and ghosts bring the others.
BASIC = ("peek", "double", "breathe", "hidden", "smallcircles")
# Ghosts of wasted notes: which card each of them teaches, on the first to the third level.
GHOSTS = {
    "fullcombo": "coin",
    "retry": "smash",
    "afk": "encore",
    "farm": "hype",
    "energy": "warmup",
    "sniper": "reshuffle",
    "choke": "passon",
}
# This one makes the basic cards stronger, and this one adds to the limit.
TEACHER, SLEEP = "teacher", "sleep"
SLEEP_LIMIT, MOST_SLEEP = 2, 5
GHOST_LEVELS = 3

HOUSE_RULES = (
    "double",  # powers and tokens count twice
    "fast",  # everything a bit faster
    "breather",  # one of the maps is easy and takes tilt away
    "merciless",  # nothing weaker than 5
    "tax",  # each card costs a token
    "chaos",  # the cards of the challenger turn into random ones
    "sulk",  # the boss takes the weakest map off the table
    "lastcall",  # the boss loses only when well over the limit
    "fog",  # cards need more tilt
    "shakes",  # a card turns into shaky hands
    "decree",  # the power of a map calms the boss down
    "stronger",  # the limit falls unless the challenger takes the stronger map
    "armageddon",  # only breathers and walls
)
LAST_CALL_OVER = 5
FAST = 1.2  # speed of the maps
RULE_EVERY = 2  # rounds, and it lasts for one
CHANGE_RULE_COST = 2


class NotAllowed(Exception):
    """The move cannot be made now; the message is a key for the client."""


def cards_of(ghosts: dict[str, int]) -> dict[str, int]:
    """Cards which can be drawn and the highest level of each."""
    known = dict.fromkeys(BASIC, 1 + ghosts.get(TEACHER, 0))
    return known | {card: ghosts[ghost] for ghost, card in GHOSTS.items() if ghosts.get(ghost)}


def ghosts_to_choose(ghosts: dict[str, int], rng: random.Random) -> list[str]:
    """Three to choose from after a win, those which can still grow."""
    free = [ghost for ghost in GHOSTS if ghosts.get(ghost, 0) < GHOST_LEVELS]
    if ghosts.get(TEACHER, 0) < GHOST_LEVELS - 1:
        free.append(TEACHER)
    if ghosts.get(SLEEP, 0) < MOST_SLEEP:
        free.append(SLEEP)
    return rng.sample(free, min(3, len(free)))


def new_duel(players: list[dict[str, Any]], *, boss_limit: int = LIMIT) -> Duel:
    """`players`: the challenger and the boss, each with an id and a name.

    `known`: the cards a player can draw with their highest levels, everything when left out.
    A player who knows none does not use cards. `rates`: False when their game cannot change the speed.
    """
    return {
        "round": 0,
        "phase": "start",
        "turn": CHALLENGER,
        "players": [
            {
                "known": dict.fromkeys(CARDS, 3),
                **player,
                "tilt": 0,
                "limit": player.get("limit", LIMIT if seat == CHALLENGER else boss_limit),
                "tokens": 2,
                "cards": [],
                "calm": [],  # taken off the tilt of each map
                "shaky": 0,  # rounds left with shaky hands
                "mods": [],  # for the next map, from the cards of the other player
                "pass_on": False,
                "gained": None,
            }
            for seat, player in enumerate(players)
        ],
        "table": [],
        "rules": [],
        "offered": [],
        "changes": 0,
        "length": None,
        "plays": [],
        "log": [],
        "winner": None,
        "total": False,
    }


class Table:
    """Moves in a duel."""

    def __init__(self, duel: Duel, rng: random.Random) -> None:
        self.duel = duel
        self.rng = rng

    # --- small things -------------------------------------------------------

    def rule(self, name: str) -> bool:
        return name in self.duel["rules"]

    def player(self, seat: int) -> dict[str, Any]:
        return self.duel["players"][seat]

    def house_rules(self) -> list[str]:
        """Those both games can play."""
        fast = all(player.get("rates", True) for player in self.duel["players"])
        return [name for name in HOUSE_RULES if fast or name != "fast"]

    def note(self, event: str, seat: int | None = None, **more: Any) -> None:
        self.duel["log"].append({"round": self.duel["round"], "event": event, "seat": seat, **more})

    def _phase(self, phase: str, turn: int) -> None:
        self.duel["phase"] = phase
        self.duel["turn"] = turn

    def _expect(self, phase: str, seat: int) -> None:
        if self.duel["phase"] != phase or self.duel["turn"] != seat:
            raise NotAllowed("not_now")

    def current(self, seat: int) -> dict[str, Any] | None:
        """What this player has to play now."""
        if self.duel["phase"] != "play":
            return None
        return next((play for play in self.duel["plays"] if play["seat"] == seat and play["result"] is None), None)

    def left(self) -> list[int]:
        return [i for i, slot in enumerate(self.duel["table"]) if slot["state"] == "covered"]

    def card_level(self, seat: int, card: str) -> int:
        """1 to 3: the more tilted, the stronger the cards."""
        tilt = self.player(seat)["tilt"] - (FOG if self.rule("fog") and seat == CHALLENGER else 0)
        most = self.player(seat)["known"].get(card, 1)
        return min(most, max(1, sum(tilt >= needed for needed in CARD_LEVELS)))

    def playable(self, seat: int, card: str) -> bool:
        player = self.player(seat)
        fog = FOG if self.rule("fog") and seat == CHALLENGER else 0
        if self.rule("tax") and player["tokens"] < 1:
            return False
        if card == "passon":
            return player["limit"] - player["tilt"] <= 10 - 2 * (3 - self.card_level(seat, card))
        if card in ("smash", "double") and len(self.left()) < 2:
            return False
        if card == "encore" and (seat != CHALLENGER or len(self.left()) < 3):
            return False
        if card == "warmup" and not player.get("played"):
            return False
        return player["tilt"] >= CARDS[card].get("from", 0) + fog

    # --- a round --------------------------------------------------------------

    def next_round(self) -> None:
        duel = self.duel
        duel["round"] += 1
        duel["changes"] = 0
        duel["rules"] = []
        self._choose_length()
        for player in duel["players"]:
            player["gained"] = None
            player["shaky"] = max(0, player["shaky"] - 1)
        if duel["round"] >= 2 and duel["round"] % RULE_EVERY == 0:
            duel["offered"] = self.rng.sample(self.house_rules(), 2)
            self._phase("announce", BOSS)
        else:
            self._pour()

    def _choose_length(self) -> None:
        lengths = [length for length in LENGTHS if list(length) != self.duel["length"]]
        self.duel["length"] = list(self.rng.choices(lengths, [LENGTHS[length] for length in lengths])[0])

    def announce(self, seat: int, name: str) -> None:
        """The boss chooses one of two rules."""
        self._expect("announce", seat)
        if name not in self.duel["offered"]:
            raise NotAllowed("not_offered")
        self.duel["rules"] = [name]
        self.duel["offered"] = []
        self.note("rule", BOSS, rule=name)
        self._phase("accept", CHALLENGER)

    def change_rule_cost(self) -> int:
        return CHANGE_RULE_COST * (2 if self.rule("double") else 1)

    def accept(self, seat: int, *, change: bool = False) -> None:
        """The challenger agrees to the new rule or pays for another one."""
        self._expect("accept", seat)
        if not change:
            self._start_rule(self.duel["rules"][-1])
            self._pour()
            return
        player = self.player(seat)
        if player["tokens"] < self.change_rule_cost():
            raise NotAllowed("no_tokens")
        player["tokens"] -= self.change_rule_cost()
        old = self.duel["rules"].pop()
        name = self.rng.choice([r for r in self.house_rules() if r != old])
        self.duel["rules"].append(name)
        self.note("rule_changed", seat, rule=name)

    def _start_rule(self, name: str) -> None:
        player = self.player(CHALLENGER)
        if name == "chaos":
            player["cards"] = [self._draw(CHALLENGER, None) for _ in player["cards"]]
        elif name == "shakes":
            if player["cards"]:
                player["cards"].pop(self.rng.randrange(len(player["cards"])))
            player["shaky"] = 1

    def _pour(self) -> None:
        """Three new maps, still face up."""
        rng = self.rng
        if self.rule("armageddon"):
            powers = [WALL, BREATHER, rng.choice((WALL, BREATHER))]
        elif self.rule("merciless"):
            powers = [rng.choice((5, 6, 7, 8)) for _ in range(3)]
        else:
            powers = rng.sample(POWERS, 3)
        if self.rule("breather") and BREATHER not in powers:
            powers[powers.index(max(powers))] = BREATHER
        rng.shuffle(powers)
        self.duel["table"] = [
            {"power": power, "state": "open", "by": None, "seen": [], "hyped": 1, "maps": [None, None]} for power in powers
        ]
        self._phase("offer", CHALLENGER)

    def change_cost(self) -> int:
        return self.duel["changes"]  # the first one is free

    def change_maps(self, seat: int) -> None:
        self._expect("offer", seat)
        player = self.player(seat)
        if player["tokens"] < self.change_cost():
            raise NotAllowed("no_tokens")
        player["tokens"] -= self.change_cost()
        self.duel["changes"] += 1
        self._pour()

    def lock_in(self, seat: int) -> None:
        self._expect("offer", seat)
        table = self.duel["table"]
        self.duel["on_table"] = sorted(slot["power"] for slot in table)
        self.rng.shuffle(table)
        for slot in table:
            slot["state"] = "covered"
        if self.rule("sulk"):
            weakest = min(table, key=lambda slot: slot["power"])
            weakest["state"] = "gone"
            self.note("sulk", BOSS, power=weakest["power"])
        self._phase("pick", CHALLENGER)

    # --- cards ----------------------------------------------------------------

    def _draw(self, seat: int, power: int | None) -> str:
        """Hard maps give the better cards."""
        names = list(self.player(seat)["known"])
        weights = [
            CARDS[name]["weight"] * (2 if power is not None and power >= 5 and CARDS[name]["weight"] <= 2 else 1)
            for name in names
        ]
        return self.rng.choices(names, weights)[0]

    def give_card(self, seat: int, power: int | None = None) -> None:
        player = self.player(seat)
        if not player["known"]:
            return
        if len(player["cards"]) >= HAND:
            player["tokens"] += 1
            return
        card = self._draw(seat, power)
        player["cards"].append(card)
        player["new_card"] = card

    def use_card(self, seat: int, index: int, target: int | None = None) -> None:
        self._expect("pick", seat)
        player, other = self.player(seat), self.player(1 - seat)
        if not 0 <= index < len(player["cards"]):
            raise NotAllowed("no_card")
        card = player["cards"][index]
        if not self.playable(seat, card):
            raise NotAllowed("card_locked")
        if CARDS[card]["needs"] == "map" and target not in self.left():
            raise NotAllowed("no_target")
        if self.duel.get("extra") and card in ("double", "smash", "encore"):
            raise NotAllowed("not_now")
        level, rng, table = self.card_level(seat, card), self.rng, self.duel["table"]
        if self.rule("tax"):
            player["tokens"] -= 1
        player["cards"].pop(index)
        result: dict[str, Any] = {}

        if card == "peek":
            table[target]["seen"].append(seat)
            others = [i for i in self.left() if seat not in table[i]["seen"]]
            if others and rng.random() < (0, 0.4, 0.8)[level - 1]:
                table[rng.choice(others)]["seen"].append(seat)
        elif card == "double":
            self.duel["extra"] = "double"
            result["halved"] = rng.random() < (0.1, 0.25, 0.5)[level - 1]
            player["halved"] = result["halved"]
        elif card == "breathe":
            player["tilt"] = max(0, player["tilt"] - (6, 8, 10)[level - 1])
            player["limit"] -= 3
        elif card == "hype":
            table[target]["hyped"] = (2, 2.5, 3)[level - 1]
            result["map"] = target
        elif card == "encore":
            result["worked"] = rng.random() < (0.5, 0.65, 0.8)[level - 1]
            if result["worked"]:
                self.duel["extra"] = "encore"
        elif card == "smash":
            table[target]["state"] = "gone"
            result["map"], result["power"] = target, table[target]["power"]
            self.duel["extra"] = "skip"
        elif card == "warmup":
            player["calm"].append(level)
        elif card == "coin":
            table[target]["power"] = rng.choice((BREATHER, WALL))
            table[target]["seen"] = [seat]
            result["map"] = target
        elif card == "passon":
            player["pass_on"] = True
        elif card == "reshuffle":
            player["cards"] = [self._draw(seat, None) for _ in player["cards"]]
        elif card == "hidden":
            other["mods"] = sorted({*other["mods"], "HD"})
        elif card == "smallcircles":
            other["mods"] = sorted({*other["mods"], "HR"})
        self.note("card", seat, card=card, level=level, **result)

        if card == "smash":  # no map for this player
            self._after_pick()

    # --- playing ----------------------------------------------------------------

    def pick(self, seat: int, index: int) -> None:
        self._expect("pick", seat)
        if index not in self.left():
            raise NotAllowed("no_target")
        extra = self.duel.pop("extra", None)
        self._take(index, seat)
        if extra == "double" and self.left():
            self._take(self.rng.choice(self.left()), seat)
        elif extra == "encore":
            for rest in self.left():
                self._take(rest, 1 - seat)
        self._after_pick()

    def _take(self, index: int, seat: int) -> None:
        slot = self.duel["table"][index]
        slot["state"], slot["by"] = "taken", seat
        self.note("took", seat, map=index)
        self.duel["plays"].append({"map": index, "seat": seat, "power": slot["power"], "mods": [], "result": None})

    def _after_pick(self) -> None:
        self.duel.pop("extra", None)
        if self.duel["turn"] == CHALLENGER and self.left():
            self._phase("pick", BOSS)
        elif self.duel["plays"]:
            self._start_plays()
        else:
            self._end_round()

    def _start_plays(self) -> None:
        """Both turn their maps over and play."""
        for play in self.duel["plays"]:
            player = self.player(play["seat"])
            self.duel["table"][play["map"]]["state"] = "revealed"
            play["mods"] = sorted({*player["mods"], *(["DT"] if self.rule("fast") else [])})
            play["rate"] = FAST if self.rule("fast") else 1
            player["mods"] = []
        self._phase("play", CHALLENGER)

    def pour_again(self) -> None:
        """There is no map to play for somebody, so new ones come and nobody gets any tilt."""
        self.duel["plays"] = []
        self._choose_length()
        self.note("again")
        self._pour()

    def power_of(self, index: int) -> int:
        """What the map adds before misses."""
        slot = self.duel["table"][index]
        power = slot["power"]
        if power > 0:
            power = int(power * slot["hyped"] * (2 if self.rule("double") else 1) + 0.5)
        return power

    def gain(self, seat: int, index: int, *, misses: int, missed: float, passed: bool) -> int:
        """`missed`: the part of the notes of the map which were not hit, 0 to 1."""
        player, power = self.player(seat), self.power_of(index)
        for_misses = min(MOST_FOR_MISSES, int(missed * 100 + 0.5))
        if misses == 0 and passed and power > 0:
            power = power // 2  # a full combo is calming
        total = power + for_misses
        if player.pop("halved", False):
            total = (total + 1) // 2 if total > 0 else total
        if player["shaky"]:
            total += 2
        total -= sum(player["calm"])
        if self.rule("decree") and seat == BOSS:
            total -= 2 * abs(power)
        return max(total, BREATHER if power < 0 or self.rule("decree") else 0)

    def played(self, seat: int, *, misses: int, missed: float, passed: bool) -> list[dict[str, Any]]:
        """A map is over. The last one of the round brings the tilt of all of them, and they are returned then."""
        play = self.current(seat)
        if play is None:
            raise NotAllowed("not_now")
        play["result"] = {"misses": misses, "missed": missed, "passed": passed}
        if any(other["result"] is None for other in self.duel["plays"]):
            return []
        plays, self.duel["plays"] = sorted(self.duel["plays"], key=lambda play: play["seat"]), []
        for play in plays:
            self._settle(play)
        for seat in {play["seat"] for play in plays}:
            self.player(seat)["pass_on"] = False
        self._end_round()
        return plays

    def _settle(self, play: dict[str, Any]) -> None:
        seat, index, power, result = play["seat"], play["map"], play["power"], play["result"]
        player = self.player(seat)
        gained = self.gain(seat, index, **result)
        hit = 1 - seat if player["pass_on"] and gained > 0 else seat
        target = self.player(hit)
        target["tilt"] = max(0, target["tilt"] + gained)
        play["gained"], play["hit"] = gained, hit
        player["gained"] = (player["gained"] or 0) + (gained if hit == seat else 0)
        player["played"] = player.get("played", 0) + 1
        player["strongest"] = max(power, player.get("strongest", BREATHER)) if player.get("round") == self.duel["round"] else power
        player["round"] = self.duel["round"]
        tokens = 1 + (power >= 6) + (result["misses"] == 0 and result["passed"])
        player["tokens"] += tokens * (2 if self.rule("double") else 1)
        self.give_card(seat, power)
        self.note(
            "played", seat, map=index, power=power, misses=result["misses"], missed=round(result["missed"], 3),
            passed=result["passed"], gained=gained, hit=hit,
        )

    def _fall_at(self, seat: int) -> int:
        over = LAST_CALL_OVER if seat == BOSS and self.rule("lastcall") else 0
        return self.player(seat)["limit"] + over

    def _over(self, seat: int) -> bool:
        return self.player(seat)["tilt"] >= self._fall_at(seat)

    def _end_round(self) -> None:
        duel = self.duel
        challenger, boss = duel["players"]
        if (
            self.rule("stronger")
            and challenger.get("round") == boss.get("round") == duel["round"]
            and challenger["strongest"] <= boss["strongest"]
        ):
            challenger["limit"] -= 4
            self.note("weaker", CHALLENGER)
        lost = [self._over(CHALLENGER), self._over(BOSS)]
        if all(lost):
            self.note("draw")
            for player in duel["players"]:
                player["tilt"] = player["limit"] * 3 // 5
        elif any(lost):
            loser = lost.index(True)
            self.finish(1 - loser)
            duel["total"] = self.player(loser)["tilt"] >= self.player(loser)["limit"] + TOTAL_TILT
            return
        elif self.rule("lastcall") and boss["tilt"] >= boss["limit"]:
            boss["tilt"] = boss["limit"] - 4
            self.note("lastcall", BOSS)
        self.next_round()

    def finish(self, winner: int, reason: str = "tilt") -> None:
        self.duel["winner"] = winner
        self.duel["reason"] = reason
        self.duel["plays"] = []
        self.note("over", winner, reason=reason)
        self._phase("over", winner)


def stars_for(power: int, level: float) -> float:
    """How many stars a map of this power has for a player of this level."""
    # Everybody plays them once, without the retries and the choice the level comes from. That is why strong maps
    # are only a little above it: +0.2 stars for 7 and +0.5 for 9, and the usual ones a little below.
    above = (power - 4) * 0.2 if power <= 1 else -0.6 + (power - 1) * 0.8 / 6
    # half a star is a lot at two stars and little at seven
    return max(0.8, level + above * min(1.2, max(0.35, level / 5)))
