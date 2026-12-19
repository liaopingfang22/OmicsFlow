from typing import Optional

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from omicsflow.services.database import get_db
from omicsflow.services.auth import decode_access_token
from omicsflow.models.database import User

security = HTTPBearer()
# auto_error=False so the optional dependency can distinguish
# "no credentials supplied" from "bad credentials".
optional_bearer = HTTPBearer(auto_error=False)


async def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(security),
    db: AsyncSession = Depends(get_db),
) -> User:
    token = credentials.credentials
    username = decode_access_token(token)
    
    if username is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )
    
    result = await db.execute(select(User).where(User.username == username))
    user = result.scalar_one_or_none()
    
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found",
        )
    
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Inactive user",
        )
    
    return user


async def get_current_active_user(
    current_user: User = Depends(get_current_user),
) -> User:
    if not current_user.is_active:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Inactive user")
    return current_user


async def get_current_superuser(
    current_user: User = Depends(get_current_active_user),
) -> User:
    if not current_user.is_superuser:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not enough permissions",
        )
    return current_user


# ---------------------------------------------------------------------------
# Mode-aware authentication
#
# ``local`` mode is a single-user install on a workstation: demanding a JWT
# there makes the first run fail for no security benefit.  ``server``/``hpc``
# are shared, so the same endpoints must be authenticated.  One dependency
# encodes that decision instead of every router re-deriving it.
# ---------------------------------------------------------------------------


async def _credentials_for_mode(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(optional_bearer),
) -> Optional[HTTPAuthorizationCredentials]:
    """Reject anonymous shared-mode requests before resolving the database."""
    from omicsflow.config import get_settings

    if credentials is None and get_settings().mode != "local":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return credentials


async def require_user_when_shared(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_credentials_for_mode),
    db: AsyncSession = Depends(get_db),
) -> Optional["User"]:
    """Authenticate when the deployment is shared; allow anonymous in local mode.

    Returning ``None`` in local mode is deliberate: it means "no identity in
    this install", which is different from "authentication failed".
    """
    if credentials is None:
        return None

    username = decode_access_token(credentials.credentials)
    if username is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )

    result = await db.execute(select(User).where(User.username == username))
    user = result.scalar_one_or_none()
    if user is None or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found or inactive"
        )
    return user
