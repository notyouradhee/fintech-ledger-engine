import hashlib
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

import jwt
from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from redis.asyncio import Redis

from app.core.config import Settings
from app.core.exceptions import AuthenticationError

TokenType = Literal["access", "refresh"]

REVOKED_JTI_PREFIX = "auth:revoked_jti:"
API_KEY_PREFIX = "flk_live_"

_password_hasher = PasswordHasher(
    time_cost=3,
    memory_cost=65536,
    parallelism=4,
    hash_len=32,
    salt_len=16,
    type=Type.ID,
)


def hash_password(plain_password: str) -> str:
    return _password_hasher.hash(plain_password)


def verify_password(password_hash: str, plain_password: str) -> bool:
    try:
        return _password_hasher.verify(password_hash, plain_password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def password_needs_rehash(password_hash: str) -> bool:
    return _password_hasher.check_needs_rehash(password_hash)


def create_token(
    user_id: uuid.UUID,
    token_type: TokenType,
    settings: Settings,
) -> tuple[str, str, datetime]:
    now = datetime.now(timezone.utc)
    if token_type == "access":
        expires_at = now + timedelta(minutes=settings.jwt_access_token_expire_minutes)
    else:
        expires_at = now + timedelta(days=settings.jwt_refresh_token_expire_days)

    jti = str(uuid.uuid4())
    payload = {
        "sub": str(user_id),
        "jti": jti,
        "type": token_type,
        "iat": int(now.timestamp()),
        "exp": int(expires_at.timestamp()),
    }
    token = jwt.encode(
        payload,
        settings.jwt_secret_key.get_secret_value(),
        algorithm=settings.jwt_algorithm,
    )
    return token, jti, expires_at


def create_access_token(user_id: uuid.UUID, settings: Settings) -> tuple[str, str, datetime]:
    return create_token(user_id, "access", settings)


def create_refresh_token(user_id: uuid.UUID, settings: Settings) -> tuple[str, str, datetime]:
    return create_token(user_id, "refresh", settings)


def decode_token(token: str, settings: Settings, expected_type: TokenType) -> dict[str, Any]:
    try:
        payload = jwt.decode(
            token,
            settings.jwt_secret_key.get_secret_value(),
            algorithms=[settings.jwt_algorithm],
            options={"require": ["sub", "jti", "type", "iat", "exp"]},
        )
    except jwt.PyJWTError as exc:
        raise AuthenticationError("Invalid or expired token.") from exc

    if payload.get("type") != expected_type:
        raise AuthenticationError("Invalid token type.")

    try:
        uuid.UUID(payload["sub"])
    except (ValueError, TypeError) as exc:
        raise AuthenticationError("Invalid token subject.") from exc

    return payload


async def revoke_jti(redis_client: Redis, jti: str, expires_at: datetime) -> None:
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    ttl_seconds = max(1, int((expires_at - datetime.now(timezone.utc)).total_seconds()))
    await redis_client.set(f"{REVOKED_JTI_PREFIX}{jti}", "1", ex=ttl_seconds)


async def is_jti_revoked(redis_client: Redis, jti: str) -> bool:
    return bool(await redis_client.exists(f"{REVOKED_JTI_PREFIX}{jti}"))


def hash_api_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def generate_api_key() -> tuple[str, str, str]:
    raw_key = f"{API_KEY_PREFIX}{secrets.token_urlsafe(32)}"
    key_prefix = raw_key[:16]
    return raw_key, key_prefix, hash_api_key(raw_key)
