import re
import secrets
import uuid
from datetime import datetime, timezone

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.exceptions import AuthenticationError, ConflictError
from app.core.security import (
    create_access_token,
    create_refresh_token,
    decode_token,
    hash_password,
    is_jti_revoked,
    password_needs_rehash,
    revoke_jti,
    verify_password,
)
from app.models.iam import Membership, Organization, Role, User
from app.services.audit_service import record_audit_event


def normalize_email(email: str) -> str:
    return email.strip().lower()


def slugify(name: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    base = cleaned[:68] if cleaned else "org"
    return base


async def generate_unique_slug(db: AsyncSession, name: str) -> str:
    base = slugify(name)
    candidate = base
    for _ in range(5):
        exists = await db.scalar(select(Organization.id).where(Organization.slug == candidate))
        if exists is None:
            return candidate
        candidate = f"{base[:71]}-{secrets.token_hex(3)}"
    return f"{base[:67]}-{secrets.token_hex(5)}"


def _build_token_pair(user_id: uuid.UUID, settings: Settings) -> tuple[str, str, int]:
    access_token, _, _ = create_access_token(user_id, settings)
    refresh_token, _, _ = create_refresh_token(user_id, settings)
    expires_in = settings.jwt_access_token_expire_minutes * 60
    return access_token, refresh_token, expires_in


async def register_user(
    db: AsyncSession,
    *,
    email: str,
    password: str,
    full_name: str,
    organization_name: str | None = None,
    ip_address: str | None = None,
) -> tuple[User, Organization | None]:
    normalized_email = normalize_email(email)
    existing_user_id = await db.scalar(select(User.id).where(User.email == normalized_email))
    if existing_user_id is not None:
        raise ConflictError("An account with this email already exists.")

    user = User(
        email=normalized_email,
        full_name=full_name.strip(),
        password_hash=hash_password(password),
    )
    db.add(user)
    await db.flush()

    organization: Organization | None = None
    if organization_name is not None:
        slug = await generate_unique_slug(db, organization_name)
        organization = Organization(name=organization_name.strip(), slug=slug)
        db.add(organization)
        await db.flush()

        membership = Membership(
            organization_id=organization.id,
            user_id=user.id,
            role=Role.OWNER,
        )
        db.add(membership)

        await record_audit_event(
            db,
            organization_id=organization.id,
            actor_user_id=user.id,
            action="org.created",
            resource_type="organization",
            resource_id=str(organization.id),
            metadata={"name": organization.name, "slug": organization.slug},
            ip_address=ip_address,
        )

    await record_audit_event(
        db,
        organization_id=organization.id if organization else None,
        actor_user_id=user.id,
        action="auth.register",
        resource_type="user",
        resource_id=str(user.id),
        metadata={"email": user.email},
        ip_address=ip_address,
    )
    await db.commit()
    await db.refresh(user)
    if organization is not None:
        await db.refresh(organization)
    return user, organization


async def login_user(
    db: AsyncSession,
    settings: Settings,
    *,
    email: str,
    password: str,
    ip_address: str | None = None,
) -> tuple[str, str, int]:
    normalized_email = normalize_email(email)
    user = await db.scalar(select(User).where(User.email == normalized_email))
    if user is None or not user.is_active or not verify_password(user.password_hash, password):
        raise AuthenticationError("Invalid email or password.")

    if password_needs_rehash(user.password_hash):
        user.password_hash = hash_password(password)

    access_token, refresh_token, expires_in = _build_token_pair(user.id, settings)

    await record_audit_event(
        db,
        actor_user_id=user.id,
        action="auth.login",
        resource_type="user",
        resource_id=str(user.id),
        ip_address=ip_address,
    )
    await db.commit()
    return access_token, refresh_token, expires_in


async def refresh_session(
    db: AsyncSession,
    redis_client: Redis,
    settings: Settings,
    *,
    refresh_token: str,
    ip_address: str | None = None,
) -> tuple[str, str, int]:
    payload = decode_token(refresh_token, settings, expected_type="refresh")
    old_jti = payload["jti"]
    if await is_jti_revoked(redis_client, old_jti):
        raise AuthenticationError("Refresh token has been revoked.")

    user_id = uuid.UUID(payload["sub"])
    user = await db.scalar(select(User).where(User.id == user_id))
    if user is None or not user.is_active:
        raise AuthenticationError("Account is inactive or no longer exists.")

    old_exp = datetime.fromtimestamp(payload["exp"], tz=timezone.utc)
    await revoke_jti(redis_client, old_jti, old_exp)

    access_token, new_refresh_token, expires_in = _build_token_pair(user.id, settings)

    await record_audit_event(
        db,
        actor_user_id=user.id,
        action="auth.token_refresh",
        resource_type="user",
        resource_id=str(user.id),
        ip_address=ip_address,
    )
    await db.commit()
    return access_token, new_refresh_token, expires_in


async def logout_session(
    db: AsyncSession,
    redis_client: Redis,
    settings: Settings,
    *,
    user_id: uuid.UUID,
    access_jti: str,
    access_expires_at: datetime,
    refresh_token: str | None = None,
    ip_address: str | None = None,
) -> None:
    await revoke_jti(redis_client, access_jti, access_expires_at)

    if refresh_token:
        payload = decode_token(refresh_token, settings, expected_type="refresh")
        if uuid.UUID(payload["sub"]) != user_id:
            raise AuthenticationError("Refresh token does not belong to the authenticated user.")
        refresh_exp = datetime.fromtimestamp(payload["exp"], tz=timezone.utc)
        await revoke_jti(redis_client, payload["jti"], refresh_exp)

    await record_audit_event(
        db,
        actor_user_id=user_id,
        action="auth.logout",
        resource_type="user",
        resource_id=str(user_id),
        ip_address=ip_address,
    )
    await db.commit()
