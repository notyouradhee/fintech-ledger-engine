import uuid

from fastapi import APIRouter, Depends, Query, Request, status
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import TenantPrincipal, require_header_roles
from app.core.database import get_db_session, get_redis_client
from app.models.iam import Role
from app.models.ledger import LedgerEntry, Transaction, WalletType
from app.schemas.ledger import (
    DepositRequest,
    EscrowHoldCreateRequest,
    EscrowHoldResponse,
    LedgerEntryResponse,
    PayoutRequest,
    TransactionResponse,
    TransferRequest,
    WalletCreateRequest,
    WalletResponse,
)
from app.services.idempotency_service import execute_idempotent, require_idempotency_key
from app.services.ledger_service import (
    create_escrow_hold,
    create_wallet,
    execute_deposit,
    execute_payout,
    execute_transfer,
    get_escrow_hold,
    get_transaction,
    get_wallet,
    list_transactions,
    list_wallet_entries,
    list_wallets,
    refund_escrow_hold,
    release_escrow_hold,
)

router = APIRouter(prefix="/api/v1", tags=["Ledger & Wallets"])


def _client_ip(request: Request) -> str | None:
    return request.client.host if request.client else None


def _build_transaction_response(
    txn: Transaction,
    entries: list[LedgerEntry],
) -> TransactionResponse:
    return TransactionResponse(
        id=txn.id,
        organization_id=txn.organization_id,
        transaction_type=txn.transaction_type,
        status=txn.status,
        currency=txn.currency,
        amount=txn.amount,
        reference=txn.reference,
        description=txn.description,
        metadata_json=txn.metadata_json,
        created_at=txn.created_at,
        entries=[LedgerEntryResponse.model_validate(e) for e in entries],
    )


@router.post(
    "/wallets",
    response_model=WalletResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a multi-currency wallet for an organization",
)
async def create_org_wallet(
    payload: WalletCreateRequest,
    request: Request,
    principal: TenantPrincipal = Depends(require_header_roles(Role.OWNER, Role.FINANCE_ADMIN)),
    db: AsyncSession = Depends(get_db_session),
) -> WalletResponse:
    wallet = await create_wallet(
        db,
        organization_id=principal.organization_id,
        name=payload.name,
        currency=payload.currency,
        wallet_type=WalletType.USER,
        actor_user_id=principal.user_id,
        actor_api_key_id=principal.api_key_id,
        ip_address=_client_ip(request),
    )
    return WalletResponse.model_validate(wallet)


@router.get(
    "/wallets",
    response_model=list[WalletResponse],
    summary="List organization wallets",
)
async def get_org_wallets(
    currency: str | None = Query(default=None, min_length=3, max_length=3),
    wallet_type: WalletType | None = Query(default=None),
    principal: TenantPrincipal = Depends(
        require_header_roles(Role.OWNER, Role.FINANCE_ADMIN, Role.AUDITOR, Role.SUPPORT)
    ),
    db: AsyncSession = Depends(get_db_session),
) -> list[WalletResponse]:
    wallets = await list_wallets(
        db,
        organization_id=principal.organization_id,
        currency=currency,
        wallet_type=wallet_type,
    )
    return [WalletResponse.model_validate(w) for w in wallets]


@router.get(
    "/wallets/{wallet_id}",
    response_model=WalletResponse,
    summary="Get wallet details",
)
async def get_org_wallet(
    wallet_id: uuid.UUID,
    principal: TenantPrincipal = Depends(
        require_header_roles(Role.OWNER, Role.FINANCE_ADMIN, Role.AUDITOR, Role.SUPPORT)
    ),
    db: AsyncSession = Depends(get_db_session),
) -> WalletResponse:
    wallet = await get_wallet(
        db,
        organization_id=principal.organization_id,
        wallet_id=wallet_id,
    )
    return WalletResponse.model_validate(wallet)


@router.get(
    "/wallets/{wallet_id}/entries",
    response_model=list[LedgerEntryResponse],
    summary="List append-only ledger entries for a wallet",
)
async def get_org_wallet_entries(
    wallet_id: uuid.UUID,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    principal: TenantPrincipal = Depends(
        require_header_roles(Role.OWNER, Role.FINANCE_ADMIN, Role.AUDITOR, Role.SUPPORT)
    ),
    db: AsyncSession = Depends(get_db_session),
) -> list[LedgerEntryResponse]:
    entries = await list_wallet_entries(
        db,
        organization_id=principal.organization_id,
        wallet_id=wallet_id,
        limit=limit,
        offset=offset,
    )
    return [LedgerEntryResponse.model_validate(e) for e in entries]


@router.post(
    "/deposits",
    response_model=TransactionResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Book a balanced deposit from the currency omnibus account",
)
async def post_deposit(
    payload: DepositRequest,
    request: Request,
    idempotency_key: str = Depends(require_idempotency_key),
    principal: TenantPrincipal = Depends(require_header_roles(Role.OWNER, Role.FINANCE_ADMIN)),
    db: AsyncSession = Depends(get_db_session),
    redis_client: Redis = Depends(get_redis_client),
) -> JSONResponse:
    async def _run() -> TransactionResponse:
        txn, entries = await execute_deposit(
            db,
            organization_id=principal.organization_id,
            destination_wallet_id=payload.destination_wallet_id,
            amount=payload.amount,
            reference=payload.reference,
            description=payload.description,
            metadata=payload.metadata,
            actor_user_id=principal.user_id,
            actor_api_key_id=principal.api_key_id,
            ip_address=_client_ip(request),
            commit=False,
        )
        return _build_transaction_response(txn, entries)

    return await execute_idempotent(
        db=db,
        redis_client=redis_client,
        settings=request.app.state.settings,
        organization_id=principal.organization_id,
        idempotency_key=idempotency_key,
        method=request.method,
        path=request.url.path,
        payload=payload.model_dump(mode="json"),
        status_code=status.HTTP_201_CREATED,
        operation=_run,
    )


@router.post(
    "/transfers",
    response_model=TransactionResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Execute an atomic double-entry transfer between wallets",
)
async def post_transfer(
    payload: TransferRequest,
    request: Request,
    idempotency_key: str = Depends(require_idempotency_key),
    principal: TenantPrincipal = Depends(require_header_roles(Role.OWNER, Role.FINANCE_ADMIN)),
    db: AsyncSession = Depends(get_db_session),
    redis_client: Redis = Depends(get_redis_client),
) -> JSONResponse:
    async def _run() -> TransactionResponse:
        txn, entries = await execute_transfer(
            db,
            organization_id=principal.organization_id,
            source_wallet_id=payload.source_wallet_id,
            destination_wallet_id=payload.destination_wallet_id,
            amount=payload.amount,
            reference=payload.reference,
            description=payload.description,
            metadata=payload.metadata,
            actor_user_id=principal.user_id,
            actor_api_key_id=principal.api_key_id,
            ip_address=_client_ip(request),
            commit=False,
        )
        return _build_transaction_response(txn, entries)

    return await execute_idempotent(
        db=db,
        redis_client=redis_client,
        settings=request.app.state.settings,
        organization_id=principal.organization_id,
        idempotency_key=idempotency_key,
        method=request.method,
        path=request.url.path,
        payload=payload.model_dump(mode="json"),
        status_code=status.HTTP_201_CREATED,
        operation=_run,
    )


@router.post(
    "/payouts",
    response_model=TransactionResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Book a balanced payout to the currency omnibus account",
)
async def post_payout(
    payload: PayoutRequest,
    request: Request,
    idempotency_key: str = Depends(require_idempotency_key),
    principal: TenantPrincipal = Depends(require_header_roles(Role.OWNER, Role.FINANCE_ADMIN)),
    db: AsyncSession = Depends(get_db_session),
    redis_client: Redis = Depends(get_redis_client),
) -> JSONResponse:
    async def _run() -> TransactionResponse:
        txn, entries = await execute_payout(
            db,
            organization_id=principal.organization_id,
            source_wallet_id=payload.source_wallet_id,
            amount=payload.amount,
            reference=payload.reference,
            description=payload.description,
            metadata=payload.metadata,
            actor_user_id=principal.user_id,
            actor_api_key_id=principal.api_key_id,
            ip_address=_client_ip(request),
            commit=False,
        )
        return _build_transaction_response(txn, entries)

    return await execute_idempotent(
        db=db,
        redis_client=redis_client,
        settings=request.app.state.settings,
        organization_id=principal.organization_id,
        idempotency_key=idempotency_key,
        method=request.method,
        path=request.url.path,
        payload=payload.model_dump(mode="json"),
        status_code=status.HTTP_201_CREATED,
        operation=_run,
    )


@router.post(
    "/escrows",
    response_model=EscrowHoldResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Hold funds in a dedicated double-entry escrow wallet",
)
async def post_escrow_hold(
    payload: EscrowHoldCreateRequest,
    request: Request,
    principal: TenantPrincipal = Depends(require_header_roles(Role.OWNER, Role.FINANCE_ADMIN)),
    db: AsyncSession = Depends(get_db_session),
) -> EscrowHoldResponse:
    hold, txn, entries = await create_escrow_hold(
        db,
        organization_id=principal.organization_id,
        source_wallet_id=payload.source_wallet_id,
        destination_wallet_id=payload.destination_wallet_id,
        amount=payload.amount,
        reference=payload.reference,
        description=payload.description,
        actor_user_id=principal.user_id,
        actor_api_key_id=principal.api_key_id,
        ip_address=_client_ip(request),
    )
    base = EscrowHoldResponse.model_validate(hold)
    return base.model_copy(update={"transaction": _build_transaction_response(txn, entries)})


@router.get(
    "/escrows/{escrow_id}",
    response_model=EscrowHoldResponse,
    summary="Get escrow hold details",
)
async def get_escrow(
    escrow_id: uuid.UUID,
    principal: TenantPrincipal = Depends(
        require_header_roles(Role.OWNER, Role.FINANCE_ADMIN, Role.AUDITOR, Role.SUPPORT)
    ),
    db: AsyncSession = Depends(get_db_session),
) -> EscrowHoldResponse:
    hold = await get_escrow_hold(
        db,
        organization_id=principal.organization_id,
        escrow_hold_id=escrow_id,
    )
    return EscrowHoldResponse.model_validate(hold)


@router.post(
    "/escrows/{escrow_id}/release",
    response_model=EscrowHoldResponse,
    summary="Release an escrow hold to the destination wallet",
)
async def post_escrow_release(
    escrow_id: uuid.UUID,
    request: Request,
    principal: TenantPrincipal = Depends(require_header_roles(Role.OWNER, Role.FINANCE_ADMIN)),
    db: AsyncSession = Depends(get_db_session),
) -> EscrowHoldResponse:
    hold, txn, entries = await release_escrow_hold(
        db,
        organization_id=principal.organization_id,
        escrow_hold_id=escrow_id,
        actor_user_id=principal.user_id,
        actor_api_key_id=principal.api_key_id,
        ip_address=_client_ip(request),
    )
    base = EscrowHoldResponse.model_validate(hold)
    return base.model_copy(update={"transaction": _build_transaction_response(txn, entries)})


@router.post(
    "/escrows/{escrow_id}/refund",
    response_model=EscrowHoldResponse,
    summary="Refund an escrow hold back to the source wallet",
)
async def post_escrow_refund(
    escrow_id: uuid.UUID,
    request: Request,
    principal: TenantPrincipal = Depends(
        require_header_roles(Role.OWNER, Role.FINANCE_ADMIN, Role.SUPPORT)
    ),
    db: AsyncSession = Depends(get_db_session),
) -> EscrowHoldResponse:
    hold, txn, entries = await refund_escrow_hold(
        db,
        organization_id=principal.organization_id,
        escrow_hold_id=escrow_id,
        actor_user_id=principal.user_id,
        actor_api_key_id=principal.api_key_id,
        ip_address=_client_ip(request),
    )
    base = EscrowHoldResponse.model_validate(hold)
    return base.model_copy(update={"transaction": _build_transaction_response(txn, entries)})


@router.get(
    "/transactions",
    response_model=list[TransactionResponse],
    summary="List organization ledger transactions",
)
async def get_org_transactions(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    principal: TenantPrincipal = Depends(
        require_header_roles(Role.OWNER, Role.FINANCE_ADMIN, Role.AUDITOR, Role.SUPPORT)
    ),
    db: AsyncSession = Depends(get_db_session),
) -> list[TransactionResponse]:
    txns = await list_transactions(
        db,
        organization_id=principal.organization_id,
        limit=limit,
        offset=offset,
    )
    return [
        TransactionResponse(
            id=t.id,
            organization_id=t.organization_id,
            transaction_type=t.transaction_type,
            status=t.status,
            currency=t.currency,
            amount=t.amount,
            reference=t.reference,
            description=t.description,
            metadata_json=t.metadata_json,
            created_at=t.created_at,
            entries=[],
        )
        for t in txns
    ]


@router.get(
    "/transactions/{transaction_id}",
    response_model=TransactionResponse,
    summary="Get a transaction with its balanced ledger entries",
)
async def get_org_transaction(
    transaction_id: uuid.UUID,
    principal: TenantPrincipal = Depends(
        require_header_roles(Role.OWNER, Role.FINANCE_ADMIN, Role.AUDITOR, Role.SUPPORT)
    ),
    db: AsyncSession = Depends(get_db_session),
) -> TransactionResponse:
    txn, entries = await get_transaction(
        db,
        organization_id=principal.organization_id,
        transaction_id=transaction_id,
    )
    return _build_transaction_response(txn, entries)
