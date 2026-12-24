"""Notifications of the website, as text for the game.

The website has the same texts in lang/*.properties (notif.*); those for the staff are
shorter here, because the details are looked at on the website anyway.
"""

import json
from datetime import UTC
from datetime import datetime
from typing import Any

from app.core.config import get_settings
from app.services import bancho_data

# type: text in English, text in Polish
_TEXTS = {
    "replay_accepted": (
        "Your replay on {map} was accepted ({pp}pp).",
        "Twój replay na {map} został zaakceptowany ({pp}pp).",
    ),
    "replay_rejected": (
        "Your replay on {map} was rejected. {reason}", "Twój replay na {map} został odrzucony. {reason}",
    ),
    "first_place_lost": ("{user} took your #1 on {map}.", "{user} zabrał ci #1 na {map}."),
    "map_status": ("Your map {map} is now {status}.", "Twoja mapa {map} ma teraz status: {status}."),
    "map_comment": ("{user} commented on your map {map}.", "{user} skomentował twoją mapę {map}."),
    "announcement": ("{text}", "{text}"),
    "deletion_rejected": (
        "Your account deletion request was rejected.", "Twoja prośba o usunięcie konta została odrzucona.",
    ),
    "password_changed": (
        "Your password was changed and other sessions were logged out. If it wasn't you, write to the admin.",
        "Twoje hasło zostało zmienione, a inne sesje wylogowane. Jeśli to nie ty, napisz do admina.",
    ),
    "ban_evasion": (
        "{user} uses the same osu! installation as {former}, a deleted account that had a restriction.",
        "{user} używa tej samej instalacji osu! co {former}, usunięte konto z restrykcją.",
    ),
    "ac_token": (
        "{user} sent something unusual with a score on {map}. Details are on the website.",
        "{user} wysłał coś nietypowego przy wyniku na {map}. Szczegóły są na stronie.",
    ),
    "lastfm_flags": (
        "The game client of {user} reported flags. Details are on the website.",
        "Klient gry gracza {user} zgłosił flagi. Szczegóły są na stronie.",
    ),
    "replay_ac": (
        "The replay of {user} on {map} looks suspicious. Details are on the website.",
        "Powtórka gracza {user} na {map} wygląda podejrzanie. Szczegóły są na stronie.",
    ),
}
_STATUSES = {
    "ranked": ("Ranked", "Ranked"), "approved": ("Approved", "Approved"),
    "qualified": ("Qualified", "Qualified"), "loved": ("Loved", "Loved"),
    "pending": ("Pending", "Pending"), "update_available": ("Update available", "Do aktualizacji"),
    "not_submitted": ("Not submitted", "Niewysłana"),
}


class _Values(dict):
    def __missing__(self, key: str) -> str:
        return ""


def text(kind: str, data: dict[str, Any], *, english: bool) -> str | None:
    """None for a type this server does not know yet."""
    if kind not in _TEXTS:
        return None
    language = 0 if english else 1
    values = _Values({key: str(value) for key, value in data.items() if value is not None})
    if "status" in values:
        values["status"] = _STATUSES.get(values["status"], (values["status"],) * 2)[language]
    if values["reason"].strip():
        values["reason"] = ("Reason: ", "Powód: ")[language] + values["reason"]
    return _TEXTS[kind][language].format_map(values).strip()


async def unread(user_id: int, *, english: bool) -> list[dict]:
    """Oldest first, so the newest one ends up on top in the game."""
    answer = await bancho_data._lazer("notifications", user_id=user_id)
    found = []
    for row in reversed(answer.get("notifications", [])):
        try:
            data = json.loads(row["data"])
        except ValueError:
            data = {}
        shown = text(row["type"], data if isinstance(data, dict) else {}, english=english)
        if shown is None:
            continue
        link = row["link"] or ""
        # only pages of the website, "//" would lead somewhere else
        inside = link.startswith("/") and not link.startswith("//")
        found.append({
            "id": row["id"], "type": row["type"], "text": shown,
            "url": get_settings().site_url.rstrip("/") + link if inside else None,
            "created_at": datetime.fromtimestamp(row["created_at"], UTC).isoformat(),
        })
    return found


async def newest(user_ids: list[int]) -> dict[int, int]:
    answer = await bancho_data._lazer("notifications_newest", user_ids=user_ids[:1000])
    return {row["user_id"]: row["id"] for row in answer.get("newest", [])}
