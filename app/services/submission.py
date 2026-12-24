"""From a play in lazer to a score in bancho."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
from datetime import UTC
from datetime import datetime
from pathlib import Path

import httpx

from app.api.v2.schemas import ScoreSubmissionRequest
from app.core.config import get_settings
from app.models.score import PlayToken
from app.models.user import User
from app.services import bancho_data
from app.services import replays

logger = logging.getLogger(__name__)

# how much shorter than the replay a play may look, for delays of the network
TIME_TOLERANCE = 5.0
RATES = {"DT": 1.5, "NC": 1.5, "HT": 0.75, "DC": 0.75}


class Refused(Exception):
    """The score is not saved; the message is shown to the player."""


async def _convert(payload: dict) -> dict:
    """Score v1, counts of stable and the .osr file of a play (see rules/)."""
    try:
        async with httpx.AsyncClient(base_url=get_settings().rules_url, timeout=20.0) as client:
            response = await client.post("/replay", json=payload)
    except httpx.HTTPError as e:
        logger.error("rules service unreachable: %r", e)
        raise Refused("TSG could not process this score, try again later") from e
    if response.status_code != 200:
        logger.error("rules service answered %s", response.status_code)
        raise Refused("TSG could not process this score")
    return response.json()


def cheat_speed(mods: list) -> float | None:
    """The speed set with Timewarp, None without it. Only for how long a play took, pp ignores it."""
    timewarp = next((mod for mod in mods if mod.acronym == "TW"), None)
    if timewarp is None:
        return None
    try:
        speed = float((timewarp.settings or {}).get("speed_change", 1.0))
    except (TypeError, ValueError):
        speed = 0.0
    if not 0.5 <= speed <= 2.0:
        raise Refused("Timewarp works only from 0.5x to 2x")
    return speed


def play_speed(mods: list) -> float | None:
    """How fast the play went when the mods have a speed of their own."""
    timewarp = cheat_speed(mods)
    if timewarp is not None:
        return timewarp
    for mod in mods:
        if mod.acronym in ("WU", "WD", "AS"):
            return 2.0  # changes during the play, so the fastest one possible
        if mod.acronym in RATES and "speed_change" in (mod.settings or {}):
            try:
                return min(max(float(mod.settings["speed_change"]), 0.5), 2.0)
            except (TypeError, ValueError):
                return None
    return None


def played_seconds(
    frames: list[list[float | None]], mods: set[str], speed: float | None = None,
) -> float:
    """Real time of the play. A longer gap is a skipped intro or break, not playing."""
    times = [frame[0] or 0.0 for frame in frames]
    steps = (after - before for before, after in zip(times, times[1:], strict=False))
    rate = speed or next((value for name, value in RATES.items() if name in mods), 1.0)
    return sum(step for step in steps if 0 < step < 500) / 1000 / rate


# packets come about five times a second, so this is five seconds of a play
PACE_WINDOW = 25


def pace(arrivals: list[list[float]], rate: float | None) -> float | None:
    """How fast the song went by the clock of the server, 1.0 when as fast as the mods say.

    A program that slows the whole game down slows every clock the client has, so nothing in
    the replay shows it; only here the play takes longer than its song. A pause, a skipped
    intro or a bad connection spoils just the windows it is in, so the middle one is taken.
    """
    if not rate:
        return None
    windows = []
    for start in range(0, len(arrivals) - PACE_WINDOW, 5):
        (wall, song), (wall_end, song_end) = arrivals[start], arrivals[start + PACE_WINDOW]
        if wall_end - wall > 1 and song_end > song:
            windows.append((song_end - song) / 1000 / (wall_end - wall) / rate)
    if len(windows) < 10:
        return None
    return round(sorted(windows)[len(windows) // 2], 3)


def steady_rate(mods: list) -> float | None:
    """The speed of the whole play, None when a mod changes it on the way."""
    if any(mod.acronym in ("WU", "WD", "AS") for mod in mods):
        return None
    usual = next((RATES[mod.acronym] for mod in mods if mod.acronym in RATES), 1.0)
    return play_speed(mods) or usual


def lost_parts(recording: replays.Recording) -> int:
    """How many times the connection was lost during the play, with hits missing in the replay."""
    def hits(packet: dict) -> int:
        return sum(packet["statistics"].get(name, 0) for name in replays.MAIN_RESULTS)

    packets = recording.packets
    return sum(
        after["time"] - before["time"] > 1500 and hits(after) > hits(before) + 1
        for before, after in zip(packets, packets[1:], strict=False)
    )


def _check_play(
    token: PlayToken, sent: ScoreSubmissionRequest, recording: replays.Recording, now: datetime,
) -> float:
    if recording.too_long:
        raise Refused("this play is too long to be saved")
    if recording.beatmap_id != token.beatmap_id or recording.ruleset_id != token.ruleset_id:
        raise Refused("the replay is from another map")
    # touch device is turned on by the client during the play
    mods = {mod.acronym for mod in sent.mods} - {"TD"}
    if mods != set(recording.mods) - {"TD"}:
        raise Refused("the replay has other mods")

    created = token.created_at.replace(tzinfo=token.created_at.tzinfo or UTC)
    took = (now - created).total_seconds()
    played = played_seconds(recording.frames, mods, play_speed(sent.mods))
    if played > took + TIME_TOLERANCE:
        logger.warning(
            "play %s of user %s: %.0f s of replay in %.0f s", token.id, token.user_id, played, took,
        )
        raise Refused("the play was shorter than its replay")
    return played


async def save(user: User, token: PlayToken, sent: ScoreSubmissionRequest) -> dict:
    """The saved score in the shape of the lazer api."""
    now = datetime.now(UTC)
    recording = await replays.wait_for(user.id, token.id, sent.statistics)
    if recording is None or len(recording.frames) < 2:
        raise Refused("no replay was received, the score is not saved")
    played = _check_play(token, sent, recording, now)

    map_file = await bancho_data.map_file(token.beatmap_md5)
    if map_file is None:
        raise Refused("TSG does not have this version of the map")

    mods = [mod.model_dump(exclude_defaults=True) for mod in sent.mods]
    play = {
        "osu": map_file["osu"],
        "md5": token.beatmap_md5,
        "beatmap_id": token.beatmap_id,
        "ruleset_id": token.ruleset_id,
        "user_id": user.id,
        "username": user.username,
        "ended_at": now.isoformat(),
        "mods": mods,
        "statistics": sent.statistics,
        "maximum_statistics": sent.maximum_statistics,
        "total_score": sent.total_score,
        "total_score_without_mods": sent.total_score_without_mods or None,
        "max_combo": sent.max_combo,
        "accuracy": sent.accuracy,
        "passed": sent.passed,
        "pauses": sent.pauses,
        "frames": recording.frames,
        "packets": recording.packets,
    }
    converted = await _convert(play)
    if converted["refused"]:
        logger.info("play %s of user %s refused: %s", token.id, user.id, converted["refused"])
        raise Refused(converted["refused"])

    if not get_settings().scores_enabled:
        converted["lost_parts"] = lost_parts(recording)
        _keep_test(token.id, play, converted)
        raise Refused(
            f"TEST, nothing was saved. Score as in stable: {converted['score']:,}, "
            f"{converted['n300']}/{converted['n100']}/{converted['n50']}/{converted['nmiss']}, "
            f"{converted['max_combo']}x, {converted['grade']}",
        )

    frames = base64.b64decode(converted["frames"])
    saved = await bancho_data.submit(
        {
            "user_id": user.id,
            "map_md5": token.beatmap_md5,
            "mode": token.ruleset_id,
            "ranked": converted["ranked"],
            "speed": converted["speed"],
            "cheat": any(mod.acronym in bancho_data.CHEAT_MODS for mod in sent.mods),
            "passed": sent.passed,
            "grade": converted["grade"] if sent.passed else "F",
            "time_elapsed": int(played * 1000),
            # of the frames, so the same replay is one score whatever the token
            "checksum": hashlib.md5(f"lazer:{user.id}:".encode() + frames).hexdigest(),
            "replay": converted["frames"] if sent.passed else None,
            **{
                name: converted[name]
                for name in (
                    "score", "mods", "n300", "n100", "n50", "ngeki", "nkatu", "nmiss",
                    "max_combo", "perfect",
                )
            },
            "lazer": {
                "total_score": sent.total_score,
                "accuracy": sent.accuracy,
                "rank": sent.rank,
                "mods": mods,
                "statistics": sent.statistics,
                "maximum_statistics": sent.maximum_statistics,
                "guessed": converted["guessed"],
                "lost_parts": lost_parts(recording),
                "pace": pace(recording.arrivals, steady_rate(sent.mods)),
                "client": recording.client,
            },
        },
    )
    if sent.passed:
        _keep_osr(saved["id"], base64.b64decode(converted["osr"]))
    replays.discard(user.id, token.id)
    return saved


def _keep_osr(score_id: int, content: bytes) -> None:
    """The full file, with the numbers of lazer; bancho keeps only the frames."""
    folder = Path(get_settings().replays_path)
    try:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{score_id}.osr").write_bytes(content)
    except OSError as e:
        logger.error("replay of score %s not written: %r", score_id, e)


def _keep_test(token_id: int, play: dict, converted: dict) -> None:
    """Everything about a test play, to look into it later."""
    folder = Path(get_settings().replays_path) / "test"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{token_id}.osr").write_bytes(base64.b64decode(converted["osr"]))
        numbers = {k: v for k, v in converted.items() if k not in ("osr", "frames")}
        (folder / f"{token_id}.json").write_text(json.dumps({"play": play, "result": numbers}))
    except OSError as e:
        logger.error("test play %s not written: %r", token_id, e)
