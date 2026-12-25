from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import TenantPrincipal, require_header_roles
from app.core.database import get_db_session
from app.models.iam import Role
from app.schemas.reconciliation import ReconciliationReport
from app.services.reconciliation_service import run_reconciliation

router = APIRouter(prefix="/api/v1/reconciliation", tags=["Reconciliation"])


def _client_ip(request: Request) -> str | None:
    return request.client.host if request.client else None


@router.post(
    "/run",
    response_model=ReconciliationReport,
    summary="Run an organization-scoped double-entry reconciliation check",
)
async def trigger_reconciliation(
    request: Request,
    principal: TenantPrincipal = Depends(
        require_header_roles(Role.OWNER, Role.FINANCE_ADMIN, Role.AUDITOR)
    ),
    db: AsyncSession = Depends(get_db_session),
) -> ReconciliationReport:
    return await run_reconciliation(
        db,
        organization_id=principal.organization_id,
        actor_user_id=principal.user_id,
        actor_api_key_id=principal.api_key_id,
        ip_address=_client_ip(request),
        record_audit=True,
    )
