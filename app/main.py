"""Main application entry point."""

import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from pathlib import Path as FsPath

from fastapi import FastAPI
from fastapi import Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from app.api.hubs.metadata import get_online_count
from app.api.hubs.metadata import keep_in_sync
from app.api.hubs.metadata import router as metadata_router
from app.api.hubs.multiplayer import router as multiplayer_router
from app.api.hubs.spectator import router as spectator_router
from app.api.internal import router as internal_router
from app.api.v2 import router as api_v2_router
from app.api.v2.oauth import router as oauth_router
from app.api.v2.notifications import notifications_websocket
from app.api.v2.notifications import send_to
from app.api.v2.notifications import watch_notices
from app.core.config import get_settings
from app.core.database import close_db
from app.core.database import init_db
from app.services import bancho
from app.services import chat
from app.services import maps
from app.services import match_history
from app.services import replays
from app.services import site
from app.services import spectating
from app.services.tilt import live as duels
from app.services.hub_state import close_hub_state_service
from app.services.hub_state import get_hub_state_service

settings = get_settings()

# Configure logging
logging.basicConfig(
    level=logging.getLevelName(settings.log_level),
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Application lifespan handler."""
    # Startup
    logger.info("Starting py-lazer-server...")
    await init_db()
    logger.info("Database initialized")

    # Initialize Redis hub state service
    hub_state = await get_hub_state_service()
    app.state.hub_state = hub_state
    logger.info("Redis hub state service initialized")
    if kept := replays.load_after_restart():
        logger.info("Plays in progress from before the restart: %s", kept)
    online = asyncio.create_task(keep_in_sync())
    notices = asyncio.create_task(watch_notices())
    messages = asyncio.create_task(chat.listen(send_to))
    frames = asyncio.create_task(spectating.pass_on_frames())
    old_matches = asyncio.create_task(match_history.close_old())
    if kept := duels.load_after_restart():
        logger.info("Duels from before the restart: %s", kept)
    duel_clock = asyncio.create_task(duels.run())

    yield

    # Shutdown; the plays first, there may be little time
    if kept := replays.save_for_restart():
        logger.info("Plays in progress kept for after the restart: %s", kept)
    duel_clock.cancel()
    if kept := duels.save_for_restart():
        logger.info("Duels kept for after the restart: %s", kept)
    online.cancel()
    notices.cancel()
    messages.cancel()
    frames.cancel()
    old_matches.cancel()
    logger.info("Shutting down py-lazer-server...")
    await close_hub_state_service()
    logger.info("Redis hub state service closed")
    await bancho.close()
    await maps.close()
    await site.close()
    await close_db()
    logger.info("Database connections closed")


# Create FastAPI application
app = FastAPI(
    title="py-lazer-server",
    description="Python implementation of osu! lazer server",
    version="0.1.0",
    lifespan=lifespan,
    docs_url="/api/docs" if settings.debug else None,
    redoc_url="/api/redoc" if settings.debug else None,
    redirect_slashes=False,  # Don't redirect /me/ to /me - loses auth headers
)

# Add CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # Configure appropriately for production
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Include API routes
app.include_router(api_v2_router)
app.include_router(internal_router)

# Serve uploaded avatars/covers (operator may instead point an asset host /
# reverse proxy at these folders and set ASSETS_BASE_URL accordingly).
for _kind, _path in (("avatars", settings.avatars_path), ("covers", settings.covers_path)):
    FsPath(_path).mkdir(parents=True, exist_ok=True)
    app.mount(f"/{_kind}", StaticFiles(directory=_path), name=_kind)

# Also include OAuth at root level (osu! client expects /oauth/token, not /api/v2/oauth/token)
app.include_router(oauth_router, tags=["OAuth"])

# Include SignalR hub endpoints at root level
app.include_router(spectator_router, tags=["SignalR"])
app.include_router(metadata_router, tags=["SignalR"])
app.include_router(multiplayer_router, tags=["SignalR"])

# Notifications WebSocket mounted directly (nested-router prefix bug -> 404)
app.add_api_websocket_route(
    "/api/v2/notifications/websocket", notifications_websocket,
)


@app.get("/")
async def root() -> dict:
    """Root endpoint."""
    return {
        "name": "py-lazer-server",
        "version": "0.1.0",
        "status": "running",
    }


@app.get("/health")
async def health() -> dict:
    """Health check endpoint."""
    return {
        "status": "healthy",
        "online_users": get_online_count(),
    }


@app.get("/api/v2/changelog/builds")
async def get_builds() -> dict:
    """Get available client builds (required for client startup)."""
    return {
        "builds": [
            {
                "id": 1,
                "version": "2024.101.0",
                "display_version": "2024.101.0",
                "users": 0,
                "created_at": "2024-01-01T00:00:00Z",
                "update_stream": {
                    "id": 1,
                    "name": "lazer",
                    "display_name": "lazer",
                    "is_featured": True,
                },
            },
        ],
        "search": {"stream": "lazer", "limit": 1},
    }


@app.get("/api/v2/seasonal-backgrounds")
async def get_seasonal_backgrounds() -> dict:
    """Get seasonal backgrounds."""
    # ends_at must be a valid ISO 8601 datetime - C# DateTimeOffset can't be null
    return {"backgrounds": [], "ends_at": "2099-12-31T23:59:59+00:00"}


@app.exception_handler(bancho.BanchoUnavailable)
async def bancho_unavailable(request: Request, exc: bancho.BanchoUnavailable) -> JSONResponse:
    return JSONResponse(status_code=503, content={"error": "TSG is not responding, try again later"})


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Global exception handler."""
    logger.exception(f"Unhandled exception: {exc}")
    return JSONResponse(
        status_code=500,
        content={
            "error": "internal_server_error",
            "message": (
                str(exc) if settings.debug else "An internal server error occurred"
            ),
        },
    )


# Main entry point
def create_app() -> FastAPI:
    """Create the ASGI application."""
    return app


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "app.main:app",
        host=settings.host,
        port=settings.port,
        reload=settings.debug,
        log_level=settings.log_level.lower(),
    )
