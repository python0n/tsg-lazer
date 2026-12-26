"""API v2 module - osu! lazer compatible endpoints."""

from fastapi import APIRouter

from app.api.v2 import beatmaps
from app.api.v2 import blocks
from app.api.v2 import bss
from app.api.v2 import chat
from app.api.v2 import feedback
from app.api.v2 import friends
from app.api.v2 import look
from app.api.v2 import me
from app.api.v2 import notifications
from app.api.v2 import oauth
from app.api.v2 import rankings
from app.api.v2 import rooms
from app.api.v2 import scores
from app.api.v2 import server
from app.api.v2 import site
from app.api.v2 import tags
from app.api.v2 import tilt
from app.api.v2 import training
from app.api.v2 import users

router = APIRouter(prefix="/api/v2")

router.include_router(oauth.router, tags=["OAuth"])
# registration, password changes and the admin panel live on the website (Shiina),
# admin.py / password_reset.py / register.py are intentionally not mounted
router.include_router(me.router, tags=["Me"])
router.include_router(users.router, tags=["Users"])
router.include_router(beatmaps.router, tags=["Beatmaps"])
router.include_router(bss.router, tags=["BSS"])
router.include_router(scores.router, tags=["Scores"])
router.include_router(site.router, tags=["Site"])  # before rankings: /rankings/kudosu
router.include_router(rankings.router, tags=["Rankings"])
router.include_router(server.router, tags=["Server"])
router.include_router(rooms.router, tags=["Multiplayer"])
router.include_router(chat.router, tags=["Chat"])
router.include_router(notifications.router, tags=["Notifications"])
router.include_router(friends.router, tags=["Friends"])
router.include_router(blocks.router, tags=["Blocks"])
router.include_router(tags.router, tags=["Tags"])
router.include_router(feedback.router, tags=["Feedback"])
router.include_router(training.router, tags=["Training"])
router.include_router(look.router, tags=["Videos"])
router.include_router(tilt.router, tags=["Duels"])
