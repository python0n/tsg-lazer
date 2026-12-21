"""OAuth2 authentication endpoints. bancho decides who may log in."""

import secrets

from fastapi import APIRouter
from fastapi import Form
from fastapi import Request
from fastapi import status
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.api.deps import DbSession
from app.core.config import get_settings
from app.core.ratelimit import allow
from app.core.ratelimit import client_ip
from app.core.security import create_token_pair
from app.core.security import decode_token
from app.services import bancho

router = APIRouter()
settings = get_settings()


class TokenResponse(BaseModel):
    """OAuth2 token response."""

    access_token: str
    token_type: str = "Bearer"
    expires_in: int
    refresh_token: str | None = None


def _error(status_code: int, error: str, hint: str) -> JSONResponse:
    """The lazer client shows `hint` to the player."""
    return JSONResponse(
        status_code=status_code,
        content={"error": error, "hint": hint, "message": hint},
    )


def _known_client(client_id: str | None, client_secret: str | None) -> bool:
    return secrets.compare_digest(
        (client_id or "").encode(), settings.oauth_client_id.encode(),
    ) and secrets.compare_digest(
        (client_secret or "").encode(), settings.oauth_client_secret.encode(),
    )


def _tokens(account: bancho.BanchoAccount) -> TokenResponse:
    pair = create_token_pair(account.id, ["*"], account.key_version)
    return TokenResponse(
        access_token=pair.access_token,
        expires_in=pair.expires_in,
        refresh_token=pair.refresh_token,
    )


@router.post("/oauth/token", response_model=TokenResponse)
async def get_token(
    request: Request,
    db: DbSession,
    grant_type: str = Form(...),
    username: str | None = Form(None),
    password: str | None = Form(None),
    refresh_token: str | None = Form(None),
    client_id: str | None = Form(None),
    client_secret: str | None = Form(None),
) -> TokenResponse | JSONResponse:
    """Password and refresh_token grants, same nick and password as in stable."""
    if not _known_client(client_id, client_secret):
        return _error(status.HTTP_401_UNAUTHORIZED, "invalid_client", "Unknown client.")

    try:
        if grant_type == "password":
            if not username or not password:
                return _error(
                    status.HTTP_400_BAD_REQUEST,
                    "invalid_request",
                    "Enter your nick and password.",
                )

            ip = client_ip(request)
            # bancho has its own limits on wrong passwords, this one stops floods.
            if not allow(f"oauth:{ip}", limit=20, window=300):
                return _error(
                    status.HTTP_429_TOO_MANY_REQUESTS,
                    "too_many_requests",
                    "Too many login attempts, try again in a few minutes.",
                )

            account = await bancho.login(username, password, ip)
            if account is None:
                return _error(
                    status.HTTP_401_UNAUTHORIZED,
                    "invalid_grant",
                    "Wrong nick or password. Use the same ones as in osu!stable.",
                )
        elif grant_type == "refresh_token":
            data = decode_token(refresh_token or "", expected_type="refresh")
            account = await bancho.get_account(data.user_id) if data else None
            if data is None or account is None or data.token_version != account.key_version:
                return _error(
                    status.HTTP_401_UNAUTHORIZED, "invalid_grant", "Please log in again.",
                )
        else:
            return _error(
                status.HTTP_400_BAD_REQUEST,
                "unsupported_grant_type",
                "This login method is not supported.",
            )
    except bancho.BanchoUnavailable:
        return _error(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "temporarily_unavailable",
            "The account server is not responding, try again later.",
        )

    if account.is_restricted:
        return _error(
            status.HTTP_403_FORBIDDEN, "access_denied", "This account is restricted.",
        )

    await bancho.sync_user(db, account, visit=True)
    return _tokens(account)


@router.post("/oauth/tokens/current", status_code=status.HTTP_204_NO_CONTENT)
@router.delete("/oauth/tokens/current", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_current_token() -> None:
    """Logging out only drops the token on the client side."""
