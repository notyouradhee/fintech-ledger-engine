import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    AuthorizationError,
    ConflictError,
    DomainValidationError,
    NotFoundError,
)
from app.core.security import generate_api_key
from app.models.iam import ApiKey, AuditLog, Membership, Organization, Role, User, utcnow
from app.schemas.iam import MemberResponse
from app.services.audit_service import record_audit_event
from app.services.auth_service import generate_unique_slug, normalize_email


async def create_organization(
    db: AsyncSession,
    *,
    owner_user: User,
    name: str,
    slug: str | None = None,
    ip_address: str | None = None,
) -> Organization:
    if slug is not None:
        normalized_slug = slug.strip().lower()
        existing = await db.scalar(
            select(Organization.id).where(Organization.slug == normalized_slug)
        )
        if existing is not None:
            raise ConflictError("An organization with this slug already exists.")
    else:
        normalized_slug = await generate_unique_slug(db, name)

    organization = Organization(name=name.strip(), slug=normalized_slug)
    db.add(organization)
    await db.flush()

    membership = Membership(
        organization_id=organization.id,
        user_id=owner_user.id,
        role=Role.OWNER,
    )
    db.add(membership)

    await record_audit_event(
        db,
        organization_id=organization.id,
        actor_user_id=owner_user.id,
        action="org.created",
        resource_type="organization",
        resource_id=str(organization.id),
        metadata={"name": organization.name, "slug": organization.slug},
        ip_address=ip_address,
    )
    await db.commit()
    await db.refresh(organization)
    return organization


async def list_user_organizations(db: AsyncSession, user_id: uuid.UUID) -> list[Organization]:
    stmt = (
        select(Organization)
        .join(Membership, Membership.organization_id == Organization.id)
        .where(Membership.user_id == user_id, Organization.is_active.is_(True))
        .order_by(Organization.created_at.desc())
    )
    result = await db.scalars(stmt)
    return list(result.all())


async def get_organization(db: AsyncSession, organization_id: uuid.UUID) -> Organization:
    organization = await db.scalar(
        select(Organization).where(
            Organization.id == organization_id, Organization.is_active.is_(True)
        )
    )
    if organization is None:
        raise NotFoundError("Organization not found.")
    return organization


async def list_members(db: AsyncSession, organization_id: uuid.UUID) -> list[MemberResponse]:
    stmt = (
        select(Membership, User)
        .join(User, User.id == Membership.user_id)
        .where(Membership.organization_id == organization_id)
        .order_by(Membership.created_at.asc())
    )
    rows = (await db.execute(stmt)).all()
    return [
        MemberResponse(
            id=membership.id,
            organization_id=membership.organization_id,
            user_id=user.id,
            email=user.email,
            full_name=user.full_name,
            role=membership.role,
            created_at=membership.created_at,
        )
        for membership, user in rows
    ]


async def upsert_member(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor_user_id: uuid.UUID | None,
    actor_api_key_id: uuid.UUID | None,
    email: str,
    role: Role,
    ip_address: str | None = None,
) -> MemberResponse:
    target_email = normalize_email(email)
    target_user = await db.scalar(select(User).where(User.email == target_email))
    if target_user is None or not target_user.is_active:
        raise NotFoundError("User not found.")

    membership = await db.scalar(
        select(Membership).where(
            Membership.organization_id == organization_id,
            Membership.user_id == target_user.id,
        )
    )

    if membership is not None:
        previous_role = membership.role
        if previous_role == Role.OWNER and role != Role.OWNER:
            owner_count = await db.scalar(
                select(func.count(Membership.id)).where(
                    Membership.organization_id == organization_id,
                    Membership.role == Role.OWNER,
                )
            )
            if (owner_count or 0) <= 1:
                raise DomainValidationError("Cannot demote the last owner of an organization.")

        membership.role = role
        action = "member.role_updated"
        metadata = {
            "target_email": target_user.email,
            "previous_role": previous_role.value,
            "new_role": role.value,
        }
    else:
        membership = Membership(
            organization_id=organization_id,
            user_id=target_user.id,
            role=role,
        )
        db.add(membership)
        await db.flush()
        action = "member.added"
        metadata = {
            "target_email": target_user.email,
            "role": role.value,
        }

    await record_audit_event(
        db,
        organization_id=organization_id,
        actor_user_id=actor_user_id,
        actor_api_key_id=actor_api_key_id,
        action=action,
        resource_type="membership",
        resource_id=str(membership.id),
        metadata=metadata,
        ip_address=ip_address,
    )
    await db.commit()
    await db.refresh(membership)

    return MemberResponse(
        id=membership.id,
        organization_id=membership.organization_id,
        user_id=target_user.id,
        email=target_user.email,
        full_name=target_user.full_name,
        role=membership.role,
        created_at=membership.created_at,
    )


async def create_api_key(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor_role: Role,
    actor_user_id: uuid.UUID | None,
    actor_api_key_id: uuid.UUID | None,
    name: str,
    role: Role,
    expires_in_days: int | None = None,
    ip_address: str | None = None,
) -> tuple[ApiKey, str]:
    if actor_role != Role.OWNER and role == Role.OWNER:
        raise AuthorizationError("Only organization owners can provision OWNER API keys.")

    raw_key, key_prefix, key_hash = generate_api_key()
    expires_at: datetime | None = None
    if expires_in_days is not None:
        expires_at = datetime.now(timezone.utc) + timedelta(days=expires_in_days)

    record = ApiKey(
        organization_id=organization_id,
        created_by_user_id=actor_user_id,
        name=name.strip(),
        key_prefix=key_prefix,
        key_hash=key_hash,
        role=role,
        expires_at=expires_at,
    )
    db.add(record)
    await db.flush()

    await record_audit_event(
        db,
        organization_id=organization_id,
        actor_user_id=actor_user_id,
        actor_api_key_id=actor_api_key_id,
        action="api_key.created",
        resource_type="api_key",
        resource_id=str(record.id),
        metadata={
            "name": record.name,
            "key_prefix": record.key_prefix,
            "role": record.role.value,
        },
        ip_address=ip_address,
    )
    await db.commit()
    await db.refresh(record)
    return record, raw_key


async def list_api_keys(db: AsyncSession, organization_id: uuid.UUID) -> list[ApiKey]:
    stmt = (
        select(ApiKey)
        .where(ApiKey.organization_id == organization_id)
        .order_by(ApiKey.created_at.desc())
    )
    return list((await db.scalars(stmt)).all())


async def revoke_api_key(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    api_key_id: uuid.UUID,
    actor_role: Role,
    actor_user_id: uuid.UUID | None,
    actor_api_key_id: uuid.UUID | None,
    ip_address: str | None = None,
) -> ApiKey:
    record = await db.scalar(
        select(ApiKey).where(
            ApiKey.id == api_key_id,
            ApiKey.organization_id == organization_id,
        )
    )
    if record is None:
        raise NotFoundError("API key not found.")

    if actor_role != Role.OWNER and record.role == Role.OWNER:
        raise AuthorizationError("Only organization owners can revoke OWNER API keys.")

    if record.revoked_at is None:
        record.revoked_at = utcnow()
        await record_audit_event(
            db,
            organization_id=organization_id,
            actor_user_id=actor_user_id,
            actor_api_key_id=actor_api_key_id,
            action="api_key.revoked",
            resource_type="api_key",
            resource_id=str(record.id),
            metadata={"key_prefix": record.key_prefix, "role": record.role.value},
            ip_address=ip_address,
        )
        await db.commit()
        await db.refresh(record)

    return record


async def list_audit_logs(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    limit: int = 50,
    offset: int = 0,
) -> list[AuditLog]:
    stmt = (
        select(AuditLog)
        .where(AuditLog.organization_id == organization_id)
        .order_by(AuditLog.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    return list((await db.scalars(stmt)).all())
