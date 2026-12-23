import uuid

from fastapi import APIRouter, Depends, Query, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import AuthenticatedUser, TenantPrincipal, get_current_user, require_roles
from app.core.database import get_db_session
from app.models.iam import Role
from app.schemas.iam import (
    ApiKeyCreatedResponse,
    ApiKeyCreateRequest,
    ApiKeyResponse,
    AuditLogResponse,
    MemberResponse,
    MemberUpsertRequest,
    OrganizationCreateRequest,
    OrganizationResponse,
)
from app.services.iam_service import (
    create_api_key,
    create_organization,
    get_organization,
    list_api_keys,
    list_audit_logs,
    list_members,
    list_user_organizations,
    revoke_api_key,
    upsert_member,
)

router = APIRouter(prefix="/api/v1/organizations", tags=["Organizations & IAM"])


def _client_ip(request: Request) -> str | None:
    return request.client.host if request.client else None


@router.post(
    "",
    response_model=OrganizationResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new tenant organization",
)
async def create_org(
    payload: OrganizationCreateRequest,
    request: Request,
    current: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
) -> OrganizationResponse:
    organization = await create_organization(
        db,
        owner_user=current.user,
        name=payload.name,
        slug=payload.slug,
        ip_address=_client_ip(request),
    )
    return OrganizationResponse.model_validate(organization)


@router.get(
    "",
    response_model=list[OrganizationResponse],
    summary="List organizations the authenticated user belongs to",
)
async def list_orgs(
    current: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
) -> list[OrganizationResponse]:
    orgs = await list_user_organizations(db, current.user.id)
    return [OrganizationResponse.model_validate(org) for org in orgs]


@router.get(
    "/{organization_id}",
    response_model=OrganizationResponse,
    summary="Get organization details",
)
async def get_org(
    organization_id: uuid.UUID,
    principal: TenantPrincipal = Depends(
        require_roles(Role.OWNER, Role.FINANCE_ADMIN, Role.AUDITOR, Role.SUPPORT)
    ),
    db: AsyncSession = Depends(get_db_session),
) -> OrganizationResponse:
    organization = await get_organization(db, principal.organization_id)
    return OrganizationResponse.model_validate(organization)


@router.get(
    "/{organization_id}/members",
    response_model=list[MemberResponse],
    summary="List organization members",
)
async def get_members(
    organization_id: uuid.UUID,
    principal: TenantPrincipal = Depends(
        require_roles(Role.OWNER, Role.FINANCE_ADMIN, Role.AUDITOR, Role.SUPPORT)
    ),
    db: AsyncSession = Depends(get_db_session),
) -> list[MemberResponse]:
    return await list_members(db, principal.organization_id)


@router.post(
    "/{organization_id}/members",
    response_model=MemberResponse,
    status_code=status.HTTP_200_OK,
    summary="Add a member or update their role",
)
async def add_or_update_member(
    organization_id: uuid.UUID,
    payload: MemberUpsertRequest,
    request: Request,
    principal: TenantPrincipal = Depends(require_roles(Role.OWNER)),
    db: AsyncSession = Depends(get_db_session),
) -> MemberResponse:
    return await upsert_member(
        db,
        organization_id=principal.organization_id,
        actor_user_id=principal.user_id,
        actor_api_key_id=principal.api_key_id,
        email=payload.email,
        role=payload.role,
        ip_address=_client_ip(request),
    )


@router.post(
    "/{organization_id}/api-keys",
    response_model=ApiKeyCreatedResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a workspace-scoped API key",
)
async def create_org_api_key(
    organization_id: uuid.UUID,
    payload: ApiKeyCreateRequest,
    request: Request,
    principal: TenantPrincipal = Depends(require_roles(Role.OWNER, Role.FINANCE_ADMIN)),
    db: AsyncSession = Depends(get_db_session),
) -> ApiKeyCreatedResponse:
    record, raw_key = await create_api_key(
        db,
        organization_id=principal.organization_id,
        actor_role=principal.role,
        actor_user_id=principal.user_id,
        actor_api_key_id=principal.api_key_id,
        name=payload.name,
        role=payload.role,
        expires_in_days=payload.expires_in_days,
        ip_address=_client_ip(request),
    )
    base = ApiKeyResponse.model_validate(record)
    return ApiKeyCreatedResponse(**base.model_dump(), raw_key=raw_key)


@router.get(
    "/{organization_id}/api-keys",
    response_model=list[ApiKeyResponse],
    summary="List organization API keys",
)
async def get_org_api_keys(
    organization_id: uuid.UUID,
    principal: TenantPrincipal = Depends(
        require_roles(Role.OWNER, Role.FINANCE_ADMIN, Role.AUDITOR)
    ),
    db: AsyncSession = Depends(get_db_session),
) -> list[ApiKeyResponse]:
    keys = await list_api_keys(db, principal.organization_id)
    return [ApiKeyResponse.model_validate(key) for key in keys]


@router.delete(
    "/{organization_id}/api-keys/{api_key_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Revoke an organization API key",
)
async def delete_org_api_key(
    organization_id: uuid.UUID,
    api_key_id: uuid.UUID,
    request: Request,
    principal: TenantPrincipal = Depends(require_roles(Role.OWNER, Role.FINANCE_ADMIN)),
    db: AsyncSession = Depends(get_db_session),
) -> Response:
    await revoke_api_key(
        db,
        organization_id=principal.organization_id,
        api_key_id=api_key_id,
        actor_role=principal.role,
        actor_user_id=principal.user_id,
        actor_api_key_id=principal.api_key_id,
        ip_address=_client_ip(request),
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/{organization_id}/audit-logs",
    response_model=list[AuditLogResponse],
    summary="List append-only organization audit logs",
)
async def get_org_audit_logs(
    organization_id: uuid.UUID,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    principal: TenantPrincipal = Depends(
        require_roles(Role.OWNER, Role.FINANCE_ADMIN, Role.AUDITOR)
    ),
    db: AsyncSession = Depends(get_db_session),
) -> list[AuditLogResponse]:
    logs = await list_audit_logs(
        db,
        organization_id=principal.organization_id,
        limit=limit,
        offset=offset,
    )
    return [AuditLogResponse.model_validate(entry) for entry in logs]
