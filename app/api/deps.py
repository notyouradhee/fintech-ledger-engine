import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal

from fastapi import Depends, Header, Path, Request
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db_session, get_redis_client
from app.core.exceptions import AuthenticationError, AuthorizationError
from app.core.security import decode_token, hash_api_key, is_jti_revoked
from app.models.iam import ApiKey, Membership, Organization, Role, User, utcnow


@dataclass(frozen=True)
class AuthenticatedUser:
    user: User
    jti: str
    expires_at: datetime


@dataclass(frozen=True)
class TenantPrincipal:
    auth_method: Literal["jwt", "api_key"]
    organization_id: uuid.UUID
    role: Role
    user_id: uuid.UUID | None
    api_key_id: uuid.UUID | None
    token_jti: str | None


def _extract_bearer_token(authorization: str | None) -> str | None:
    if not authorization:
        return None
    parts = authorization.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
        raise AuthenticationError("Malformed Authorization header.")
    return parts[1].strip()


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


async def get_current_user(
    request: Request,
    authorization: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db_session),
    redis_client: Redis = Depends(get_redis_client),
) -> AuthenticatedUser:
    token = _extract_bearer_token(authorization)
    if token is None:
        raise AuthenticationError("Bearer token required.")

    payload = decode_token(token, request.app.state.settings, expected_type="access")
    jti = payload["jti"]
    if await is_jti_revoked(redis_client, jti):
        raise AuthenticationError("Token has been revoked.")

    user_id = uuid.UUID(payload["sub"])
    user = await db.scalar(select(User).where(User.id == user_id))
    if user is None or not user.is_active:
        raise AuthenticationError("Account is inactive or no longer exists.")

    expires_at = datetime.fromtimestamp(payload["exp"], tz=timezone.utc)
    return AuthenticatedUser(user=user, jti=jti, expires_at=expires_at)


async def _resolve_tenant_principal(
    organization_id: uuid.UUID,
    request: Request,
    authorization: str | None,
    x_api_key: str | None,
    db: AsyncSession,
    redis_client: Redis,
) -> TenantPrincipal:
    if x_api_key:
        key_hash = hash_api_key(x_api_key.strip())
        api_key = await db.scalar(
            select(ApiKey)
            .join(Organization, Organization.id == ApiKey.organization_id)
            .where(ApiKey.key_hash == key_hash, Organization.is_active.is_(True))
        )
        if api_key is None or api_key.revoked_at is not None:
            raise AuthenticationError("Invalid or revoked API key.")

        if api_key.expires_at is not None and _as_utc(api_key.expires_at) <= datetime.now(
            timezone.utc
        ):
            raise AuthenticationError("API key has expired.")

        if api_key.organization_id != organization_id:
            raise AuthorizationError("API key does not have access to this organization.")

        api_key.last_used_at = utcnow()
        await db.commit()

        return TenantPrincipal(
            auth_method="api_key",
            organization_id=api_key.organization_id,
            role=api_key.role,
            user_id=None,
            api_key_id=api_key.id,
            token_jti=None,
        )

    token = _extract_bearer_token(authorization)
    if token is None:
        raise AuthenticationError("Authentication credentials required.")

    payload = decode_token(token, request.app.state.settings, expected_type="access")
    jti = payload["jti"]
    if await is_jti_revoked(redis_client, jti):
        raise AuthenticationError("Token has been revoked.")

    user_id = uuid.UUID(payload["sub"])
    user = await db.scalar(select(User).where(User.id == user_id))
    if user is None or not user.is_active:
        raise AuthenticationError("Account is inactive or no longer exists.")

    membership = await db.scalar(
        select(Membership)
        .join(Organization, Organization.id == Membership.organization_id)
        .where(
            Membership.user_id == user_id,
            Membership.organization_id == organization_id,
            Organization.is_active.is_(True),
        )
    )
    if membership is None:
        raise AuthorizationError("You do not have access to this organization.")

    return TenantPrincipal(
        auth_method="jwt",
        organization_id=organization_id,
        role=membership.role,
        user_id=user.id,
        api_key_id=None,
        token_jti=jti,
    )


def require_roles(*allowed_roles: Role) -> Callable[..., Awaitable[TenantPrincipal]]:
    allowed = frozenset(allowed_roles)

    async def dependency(
        request: Request,
        organization_id: uuid.UUID = Path(...),
        authorization: str | None = Header(default=None),
        x_api_key: str | None = Header(default=None, alias="X-API-Key"),
        db: AsyncSession = Depends(get_db_session),
        redis_client: Redis = Depends(get_redis_client),
    ) -> TenantPrincipal:
        principal = await _resolve_tenant_principal(
            organization_id=organization_id,
            request=request,
            authorization=authorization,
            x_api_key=x_api_key,
            db=db,
            redis_client=redis_client,
        )
        if allowed and principal.role not in allowed:
            raise AuthorizationError("Insufficient role permissions for this action.")
        return principal

    return dependency


def require_header_roles(*allowed_roles: Role) -> Callable[..., Awaitable[TenantPrincipal]]:
    allowed = frozenset(allowed_roles)

    async def dependency(
        request: Request,
        x_organization_id: uuid.UUID = Header(..., alias="X-Organization-Id"),
        authorization: str | None = Header(default=None),
        x_api_key: str | None = Header(default=None, alias="X-API-Key"),
        db: AsyncSession = Depends(get_db_session),
        redis_client: Redis = Depends(get_redis_client),
    ) -> TenantPrincipal:
        principal = await _resolve_tenant_principal(
            organization_id=x_organization_id,
            request=request,
            authorization=authorization,
            x_api_key=x_api_key,
            db=db,
            redis_client=redis_client,
        )
        if allowed and principal.role not in allowed:
            raise AuthorizationError("Insufficient role permissions for this action.")
        return principal

    return dependency
