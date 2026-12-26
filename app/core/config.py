"""Application configuration using pydantic-settings."""

from functools import lru_cache
from typing import Literal

from pydantic_settings import BaseSettings
from pydantic_settings import SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
    )

    # Server
    app_name: str = "tsg-lazer"
    debug: bool = False
    log_level: str = "INFO"
    host: str = "0.0.0.0"
    port: int = 8001  # 8000 is bancho-py-ex

    # Database — MySQL (asyncmy driver)
    # Format: mysql+asyncmy://user:pass@host:port/dbname
    database_url: str = "mysql+asyncmy://tsg:changeme@localhost:3306/tsg_lazer"

    # Redis (shared with bancho-py-ex)
    redis_url: str = "redis://localhost:6379/1"  # DB 1, bancho uses 0

    # OAuth2 / JWT
    secret_key: str = "change-me-in-production-use-openssl-rand-hex-32"
    algorithm: str = "HS256"
    access_token_expire_minutes: int = 60 * 24 * 7  # 7 days
    refresh_token_expire_days: int = 30

    # OAuth2 Client (musi być zgodny z patche w kliencie lazer)
    oauth_client_id: str = "5"
    oauth_client_secret: str = "change-me"

    # bancho: owner of all accounts (and, later, scores)
    bancho_url: str = "http://bancho:10000"
    bancho_api_host: str = "api.example.com"
    bancho_lazer_key: str = ""  # the same value as LAZER_API_KEY in bancho
    avatar_base_url: str = "https://a.example.com"

    # Saving scores: bancho has to allow it too (LAZER_SCORES in its .env)
    scores_enabled: bool = False
    # Counting everything and keeping the replay, but sending nothing to bancho:
    # the player gets the result as a message. Has no effect with scores_enabled.
    scores_test: bool = False
    # counts score v1 and builds .osr files with the code of the client (rules/)
    rules_url: str = "http://tsg-lazer-rules:8080"

    # account of a program which plays duels of TSG!tilt with those who wait, 0 without one
    duel_program_id: int = 0

    # maps, the same address stable downloads from (mirrors, cache and BSS sets)
    map_download_url: str = "https://c.example.com/d"
    bss_cover_url: str = "https://c.example.com/api/v1/bss/bg"

    # the website: banners, badges, pages shown as the wiki, changelog
    site_url: str = "https://osu.example.com"
    changelog_url: str = "https://example.com/changelog/"
    docs_path: str = "./docs"
    # where players reach this server, for images made here
    public_url: str = "https://lazer.example.com"

    # External URLs
    api_base_url: str = "https://taksiegra.ovh"
    website_url: str = "https://taksiegra.ovh"

    # File storage
    beatmaps_path: str = "./data/beatmaps"
    replays_path: str = "./data/replays"
    avatars_path: str = "./data/avatars"
    covers_path: str = "./data/covers"
    # skins and settings from the game, for videos of replays
    looks_path: str = "./data/render"
    avatar_max_mb: int = 5
    cover_max_mb: int = 10
    assets_base_url: str = "https://taksiegra.ovh"

    # Rate limiting
    rate_limit_requests: int = 1200
    rate_limit_window_seconds: int = 600  # 10 minutes

    # Server mode
    server_mode: Literal["development", "production"] = "development"

    # Beatmap mirror — nerinyan (ten sam co bancho-py-ex)
    beatmap_mirror_url: str = "https://api.nerinyan.moe"

    # True = mirror (nerinyan). False = oficjalne osu! API (wymagane do lookupu po checksum).
    use_beatmap_mirror: bool = True

    # Official osu! API v2 credentials (dla wyszukiwania beatmap)
    osu_api_client_id: str = ""
    osu_api_client_secret: str = ""


@lru_cache
def get_settings() -> Settings:
    """Get cached settings instance."""
    return Settings()

# singleton alias
settings = get_settings()
