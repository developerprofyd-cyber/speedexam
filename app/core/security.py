from datetime import datetime, timedelta, timezone

from fastapi import Depends, HTTPException, Query, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
import jwt
from jwt import PyJWTError as JWTError
from passlib.context import CryptContext

from app.core.config import settings

pwd_context = CryptContext(
    schemes=["bcrypt"],
    deprecated="auto"
)

bearer_scheme = HTTPBearer()
bearer_optional = HTTPBearer(auto_error=False)


def hash_password(password: str):
    return pwd_context.hash(password)


def verify_password(
    plain_password: str,
    hashed_password: str
):
    return pwd_context.verify(
        plain_password,
        hashed_password
    )


# Session tokens live this long unless a caller passes its own expires_delta.
# Deliberately long so people aren't kicked out mid-session; the app is a
# low-risk kids' quiz portal, not a bank.
SESSION_TOKEN_DAYS = 30


def create_access_token(
    data: dict,
    expires_delta: timedelta | None = None
):
    to_encode = data.copy()

    if expires_delta is None:
        configured = settings.ACCESS_TOKEN_EXPIRE_MINUTES or 0
        # Never shorter than the session default, even if the env is misconfigured.
        minutes = max(configured, SESSION_TOKEN_DAYS * 24 * 60)
        expires_delta = timedelta(minutes=minutes)

    expire = datetime.now(timezone.utc) + expires_delta

    to_encode.update({"exp": expire})

    return jwt.encode(
        to_encode,
        settings.JWT_SECRET_KEY,
        algorithm=settings.JWT_ALGORITHM
    )


def decode_session_token(raw: str) -> dict | None:
    """Decode a login/session JWT, or return None.

    Signup and unsubscribe links are signed with the same key but carry a
    `purpose` claim; they are never accepted as a login.
    """
    try:
        payload = jwt.decode(raw, settings.JWT_SECRET_KEY, algorithms=[settings.JWT_ALGORITHM])
    except JWTError:
        return None
    if payload.get("purpose"):
        return None
    return payload


def _decode_token(credentials: HTTPAuthorizationCredentials) -> dict:
    payload = decode_session_token(credentials.credentials)
    if payload is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token"
        )
    return payload


def get_current_org(
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme)
) -> dict:
    """
    JWT dependency for organization routes.
    Returns the full token payload which includes organization_id and role.
    """
    payload = _decode_token(credentials)
    if payload.get("role") != "organization":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied: organization account required"
        )
    return payload


def get_current_student(
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme)
) -> dict:
    """
    JWT dependency for student routes.
    Returns the full token payload which includes user_id and role.
    """
    payload = _decode_token(credentials)
    if payload.get("role") != "student":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied: student account required"
        )
    return payload


def get_current_admin(
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme)
) -> dict:
    """
    JWT dependency for admin routes.
    Returns the full token payload which includes user_id and role.
    """
    payload = _decode_token(credentials)
    if payload.get("role") != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied: admin account required"
        )
    return payload


async def try_get_admin(token: str | None) -> bool:
    if not token:
        return False

    payload = decode_session_token(token)
    return bool(payload) and payload.get("role") == "admin"


def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme)
) -> dict:
    """
    Generic JWT dependency — accepts any valid token regardless of role.
    Use when an endpoint is accessible to multiple roles.
    """
    return _decode_token(credentials)


def get_token_from_header_or_query(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_optional),
    token: str | None = Query(
        None,
        description="JWT, only as a fallback for links a browser navigates to "
        "directly (certificates, exports) that can't carry an Authorization header.",
    ),
) -> dict:
    """
    Same identity check as get_current_user, but also accepts the JWT via a
    `token` query param — needed for endpoints reached by a plain <a href> or
    <iframe src> (downloads/certificates), which can't attach a header.
    """
    raw = credentials.credentials if credentials else token
    if not raw:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")
    payload = decode_session_token(raw)
    if payload is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired token")
    return payload


def viewer_is_admin(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_optional)
) -> bool:
    """
    Non-enforcing dependency: True only when a valid admin token is present.
    Used by student/org-facing endpoints that must reveal full data to an
    admin while redacting it for everyone else. Never raises.
    """
    if not credentials:
        return False
    payload = decode_session_token(credentials.credentials)
    return bool(payload) and payload.get("role") == "admin"
