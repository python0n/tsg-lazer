"""Pydantic schemas for API responses."""

from datetime import UTC
from datetime import datetime as _datetime
from typing import Annotated
from typing import Any

from pydantic import AfterValidator
from pydantic import BaseModel
from pydantic import ConfigDict
from pydantic import computed_field
from pydantic import Field

# The database returns dates without a zone; they are UTC and must say so,
# otherwise the client reads them as its local time.
datetime = Annotated[
    _datetime, AfterValidator(lambda d: d if d.tzinfo else d.replace(tzinfo=UTC)),
]

# All profile sections in their default order (osu-web SECTIONS style).
PROFILE_SECTIONS = ["me", "top_ranks", "historical"]


# User schemas
class UserCompact(BaseModel):
    """Minimal user information."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    username: str
    avatar_url: str | None = None
    country_code: str = "XX"
    is_active: bool = True
    is_bot: bool = False
    is_supporter: bool = False

    @computed_field
    @property
    def country(self) -> dict:
        return {"code": self.country_code, "name": self.country_code}


class RankHistoryResponse(BaseModel):
    """Rank history for displaying the rank graph."""

    mode: str = "osu"
    data: list[int] = Field(default_factory=list)


class UserStatisticsResponse(BaseModel):
    """User statistics for a game mode."""

    model_config = ConfigDict(from_attributes=True)

    ranked_score: int = 0
    total_score: int = 0
    pp: float = 0.0
    global_rank: int | None = None
    global_rank_percent: float | None = None  # Percentile ranking
    country_rank: int | None = None
    is_ranked: bool = False  # Whether user has any ranked plays

    @computed_field
    @property
    def rank(self) -> dict:
        return {"global": self.global_rank, "country": self.country_rank}
    rank_history: RankHistoryResponse | None = None  # For the rank graph
    accuracy: float = Field(alias="hit_accuracy", default=100.0)
    play_count: int = 0
    play_time: int = 0
    total_hits: int = 0
    maximum_combo: int = 0
    replays_watched_by_others: int = Field(alias="replays_watched", default=0)
    grade_counts: dict[str, int] = Field(default_factory=dict)
    level: dict[str, int] = Field(default_factory=dict)


class UserResponse(UserCompact):
    """Full user profile response."""

    cover_url: str | None = None
    title: str | None = None
    playmode: str = "osu"
    playstyle: list[str] | None = None
    is_restricted: bool = False
    created_at: datetime | None = Field(alias="join_date", default=None)
    last_visit: datetime | None = None
    statistics: UserStatisticsResponse | None = None
    statistics_rulesets: dict[str, UserStatisticsResponse] | None = None
    follower_count: int = 0
    # osu-web style user page: {"raw": bbcode, "html": rendered}
    page: dict | None = None
    # Profile section order (osu-web extras_order style).
    profile_order: list[str] = Field(default_factory=lambda: ["me", "top_ranks", "historical"])
    is_admin: bool = False
    is_staff: bool = False

    @computed_field
    @property
    def cover(self) -> dict:
        return {"url": self.cover_url or "", "custom_url": self.cover_url, "id": None}


class UserRelationResponse(BaseModel):
    """User relation response (friend or block)."""

    model_config = ConfigDict(from_attributes=True)

    target_id: int
    relation_type: str  # "friend" or "block"
    mutual: bool = False
    target: UserCompact | None = None


# Beatmap schemas
class BeatmapCompact(BaseModel):
    """Minimal beatmap information."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    beatmapset_id: int
    version: str = Field(validation_alias="difficulty_name", default="")
    mode: str = "osu"
    status: str = "pending"
    difficulty_rating: float = 0.0
    total_length: int = 0
    cs: float = 5.0
    ar: float = 5.0
    accuracy: float = Field(validation_alias="od", default=5.0)
    drain: float = Field(validation_alias="hp", default=5.0)
    bpm: float = 0.0
    max_combo: int | None = None
    checksum: str | None = None


class BeatmapsetCompact(BaseModel):
    """Minimal beatmapset information."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    artist: str
    artist_unicode: str | None = None
    title: str
    title_unicode: str | None = None
    creator: str
    user_id: int | None = None
    status: str = "pending"
    play_count: int = 0
    favourite_count: int = 0


class BeatmapResponse(BeatmapCompact):
    """Full beatmap response."""

    beatmapset: BeatmapsetCompact | None = None


class BeatmapsetResponse(BeatmapsetCompact):
    """Full beatmapset response with beatmaps."""

    source: str | None = None
    tags: str | None = None
    ranked_date: datetime | None = None
    submitted_date: datetime | None = None
    last_updated: datetime | None = None
    bpm: float = 0.0
    preview_url: str | None = None
    has_video: bool = False
    has_storyboard: bool = False
    nsfw: bool = False
    beatmaps: list[BeatmapCompact] = Field(default_factory=list)


# Score schemas
class ModResponse(BaseModel):
    """Mod information."""

    acronym: str
    settings: dict[str, Any] = Field(default_factory=dict)


class ScoreResponse(BaseModel):
    """Score response (matches MultiplayerScore format)."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    user_id: int
    beatmap_id: int
    ruleset_id: int
    total_score: int
    accuracy: float
    pp: float | None = None
    max_combo: int
    rank: str
    passed: bool
    ranked: bool = True
    mods: list[ModResponse] = Field(default_factory=list)
    statistics: dict[str, int] = Field(default_factory=dict)
    maximum_statistics: dict[str, int] = Field(default_factory=dict)
    ended_at: datetime | None = None
    has_replay: bool = False
    rank_global: int | None = None  # Position on beatmap leaderboard
    rank_country: int | None = None  # Position on country leaderboard
    user: UserCompact | None = None
    beatmap: BeatmapCompact | None = None


class ScoreSubmissionRequest(BaseModel):
    """Score submission request body."""

    accuracy: float
    max_combo: int
    mods: list[ModResponse] = Field(default_factory=list)
    passed: bool
    rank: str
    statistics: dict[str, int]
    maximum_statistics: dict[str, int] = Field(default_factory=dict)
    total_score: int
    total_score_without_mods: int = 0
    ruleset_id: int | None = None  # Client sends this, we use token's value
    pp: float | None = None
    pauses: list[int] = Field(default_factory=list)
    started_at: datetime | None = None
    ended_at: datetime | None = None  # Client doesn't send this in ForSubmission


class ScoreTokenResponse(BaseModel):
    """Score token response."""

    id: int
    created_at: datetime


# Multiplayer schemas
class MultiplayerPlaylistItemResponse(BaseModel):
    """Multiplayer playlist item response."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    room_id: int
    beatmap_id: int
    ruleset_id: int
    required_mods: list[ModResponse] = Field(default_factory=list)
    allowed_mods: list[ModResponse] = Field(default_factory=list)
    playlist_order: int = 0
    played_at: datetime | None = None
    expired: bool = False
    beatmap: BeatmapCompact | None = None


class MultiplayerRoomResponse(BaseModel):
    """Multiplayer room response."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    host: UserCompact | None = None
    type: str = "head_to_head"
    status: str = "idle"
    queue_mode: str = "host_only"
    max_participants: int = 16
    participant_count: int = 0
    auto_start_duration: int = 0
    auto_skip: bool = False
    category: str | None = None
    has_password: bool = False
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    playlist: list[MultiplayerPlaylistItemResponse] = Field(default_factory=list)
    current_playlist_item: MultiplayerPlaylistItemResponse | None = None
    channel_id: int | None = None


class MultiplayerRoomCreateRequest(BaseModel):
    """Request to create a multiplayer room."""

    name: str
    password: str | None = None
    type: str = "head_to_head"
    queue_mode: str = "host_only"
    max_participants: int = 16
    auto_start_duration: int = 0
    auto_skip: bool = False
    category: str | None = None
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    playlist: list[dict[str, Any]] = Field(default_factory=list)
