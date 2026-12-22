"""Tags players give to maps. The list is ours; the votes are kept by bancho."""

from __future__ import annotations

import re
from typing import Any

from app.services import bancho_data
from app.services.bancho import BanchoUnavailable

# id: ruleset (None = every one), name, description. An id never changes its meaning.
_TAGS: dict[int, tuple[int | None, str, str]] = {
    1: (0, "aim/jumps", "Mostly jumps between circles."),
    2: (0, "aim/flow aim", "Notes are hit in one continuous movement."),
    3: (0, "aim/wide angles", "Jumps with wide angles between them."),
    4: (0, "aim/sharp angles", "Back and forth jumps with sharp angles."),
    5: (0, "aim/cross-screen jumps", "Jumps from one edge of the playfield to the other."),
    6: (0, "aim/spaced streams", "Streams with big distances between notes."),
    7: (0, "aim/precision", "Small circles, small movements."),
    8: (0, "tapping/bursts", "Short groups of fast notes."),
    9: (0, "tapping/streams", "Long groups of fast notes."),
    10: (0, "tapping/deathstreams", "Very long streams, a test of stamina."),
    11: (0, "tapping/finger control", "Changing rhythms and awkward groups of notes."),
    12: (0, "tapping/stacks", "Fast notes on top of each other."),
    13: (0, "sliders/slider tech", "Complicated sliders the difficulty is built on."),
    14: (0, "sliders/fast sliders", "Sliders with high velocity."),
    15: (0, "reading/low AR", "Many notes on the screen at once."),
    16: (0, "reading/high AR", "Notes appear very late."),
    17: (0, "reading/overlaps", "Notes covering other notes."),
    18: (0, "reading/visual tricks", "Placement that is meant to mislead."),
    19: (1, "taiko/mono streams", "Long streams of one colour."),
    20: (1, "taiko/colour changes", "Patterns with frequent changes of colour."),
    21: (1, "taiko/gimmick SV", "Scroll speed is a part of the difficulty."),
    22: (1, "taiko/dense patterns", "Hardly any breaks between patterns."),
    23: (2, "catch/hyperdashes", "Many hyperdashes."),
    24: (2, "catch/walking", "Mostly without dashing."),
    25: (2, "catch/precision", "Tight movements at the edge of the plate."),
    26: (2, "catch/antiflow", "Movement against the natural direction."),
    27: (3, "mania/jumpstream", "Streams with chords of two."),
    28: (3, "mania/handstream", "Streams with chords of three."),
    29: (3, "mania/chordjacks", "Repeated chords in the same columns."),
    30: (3, "mania/long notes", "Mostly long notes and their releases."),
    31: (3, "mania/tech", "Irregular, technical patterns."),
    32: (3, "mania/scroll changes", "Scroll speed is a part of the difficulty."),
    33: (None, "style/clean", "Simple and tidy, like most ranked maps."),
    34: (None, "style/old", "Mapped like in the first years of the game."),
    35: (None, "style/tech", "Built around technical patterns."),
    36: (None, "style/farm", "Gives a lot of pp for how hard it is."),
    37: (None, "style/gimmick", "Built around one unusual idea."),
    38: (None, "style/aesthetic", "Made to look good."),
    39: (None, "style/messy", "Irregular on purpose."),
    40: (None, "song/marathon", "Longer than about five minutes."),
    41: (None, "song/short", "Under a minute."),
    42: (None, "song/changing BPM", "The tempo of the song changes."),
    43: (None, "song/meme", "The song or the map is a joke."),
    44: (None, "difficulty/consistent", "The same difficulty from start to finish."),
    45: (None, "difficulty/spike", "One part is much harder than the rest."),
    46: (None, "difficulty/stamina", "Tiring because of its length or density."),
    47: (None, "difficulty/good for beginners", "A good map to start with."),
    48: (None, "extra/storyboard", "Worth watching with the storyboard or video on."),
    49: (None, "extra/custom hitsounds", "Hitsounds are a part of the fun."),
}


def everything() -> list[dict]:
    return [
        {"id": tag_id, "ruleset_id": ruleset, "name": name, "description": description}
        for tag_id, (ruleset, name, description) in _TAGS.items()
    ]


def exists(tag_id: int) -> bool:
    return tag_id in _TAGS


async def add_to(beatmaps: list[dict], user_id: int | None) -> tuple[list[dict], list[dict]]:
    """Difficulties with votes for their tags, and descriptions of the tags they have."""
    try:
        rows = await bancho_data.map_tags([entry["id"] for entry in beatmaps], user_id)
    except BanchoUnavailable:
        rows = []  # the map matters more
    votes: dict[int, list[dict]] = {}
    own: dict[int, list[int]] = {}
    for row in rows:
        if not exists(row["tag_id"]):
            continue
        votes.setdefault(row["map_id"], []).append({"tag_id": row["tag_id"], "count": row["votes"]})
        if row["own"]:
            own.setdefault(row["map_id"], []).append(row["tag_id"])
    used = {vote["tag_id"] for found in votes.values() for vote in found}
    described = [
        {
            **entry, "top_tag_ids": votes.get(entry["id"], []),
            "current_user_tag_ids": own.get(entry["id"], []),
        }
        for entry in beatmaps
    ]
    return described, [tag for tag in everything() if tag["id"] in used]


async def on_map(beatmap: dict, user_id: int | None) -> dict:
    (found,), related = await add_to([beatmap], user_id)
    return {**found, "beatmapset": {**found["beatmapset"], "related_tags": related}}


async def on_set(beatmapset: dict[str, Any], user_id: int | None) -> dict[str, Any]:
    beatmaps, related = await add_to(beatmapset["beatmaps"], user_id)
    return {**beatmapset, "beatmaps": beatmaps, "related_tags": related}


def searched(query: str | None) -> int | None:
    """The tag in a search the game makes after a click on it: tag=""aim/jumps""."""
    found = re.search(r'tag="+([^"]+)"+!?', query or "")
    if found is None:
        return None
    wanted = found[1].strip().lower()
    return next((i for i, (_, name, _) in _TAGS.items() if name.lower() == wanted), 0)
