"""API dependencies for authentication and database access."""

from typing import TYPE_CHECKING
from typing import Annotated

from fastapi import Depends
from fastapi import HTTPException
from fastapi import Request
from fastapi import status
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import decode_token
from app.models.user import User

if TYPE_CHECKING:
    from app.hubs.spectator import SpectatorHub

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/oauth/token", auto_error=False)


async def get_current_user(
    db: Annotated[AsyncSession, Depends(get_db)],
    token: Annotated[str | None, Depends(oauth2_scheme)],
) -> User | None:
    """Get the current authenticated user (optional)."""
    if not token:
        return None

    token_data = decode_token(token)
    if token_data is None:
        return None

    result = await db.execute(select(User).where(User.id == token_data.user_id))
    user = result.scalar_one_or_none()

    if user is None or user.is_restricted:
        return None

    # Token issued before the last password change/reset -> invalid.
    if token_data.token_version != user.token_version:
        return None

    return user


async def get_current_user_required(
    user: Annotated[User | None, Depends(get_current_user)],
) -> User:
    """Get the current authenticated user (required)."""
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


async def get_current_active_user(
    user: Annotated[User, Depends(get_current_user_required)],
) -> User:
    """Get the current active (non-restricted) user."""
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Inactive user",
        )
    return user


def get_spectator_hub(request: Request) -> "SpectatorHub":
    """Get the spectator hub from app state."""
    return request.app.state.spectator_hub


async def get_current_admin(
    user: Annotated[User, Depends(get_current_user_required)],
) -> User:
    """Require the current user to hold the ADMINISTRATOR privilege."""
    from app.core.privileges import is_admin

    if not is_admin(user.privileges):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Administrator privileges required",
        )
    return user


# Type aliases for cleaner dependency injection
DbSession = Annotated[AsyncSession, Depends(get_db)]
OptionalUser = Annotated[User | None, Depends(get_current_user)]
CurrentUser = Annotated[User, Depends(get_current_user_required)]
ActiveUser = Annotated[User, Depends(get_current_active_user)]
AdminUser = Annotated[User, Depends(get_current_admin)]
SpectatorHubDep = Annotated["SpectatorHub", Depends(get_spectator_hub)]
