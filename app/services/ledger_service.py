import uuid
from collections.abc import Sequence
from typing import Any, Literal

from sqlalchemy import Select, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictError, DomainValidationError, NotFoundError
from app.models.iam import utcnow
from app.models.ledger import (
    EntryType,
    EscrowHold,
    EscrowStatus,
    LedgerEntry,
    Transaction,
    TransactionStatus,
    TransactionType,
    Wallet,
    WalletStatus,
    WalletType,
)
from app.services.audit_service import record_audit_event

SystemWalletType = Literal[WalletType.SYSTEM_OMNIBUS, WalletType.ESCROW]


def normalize_currency(currency: str) -> str:
    code = currency.strip().upper()
    if len(code) != 3 or not code.isalpha():
        raise DomainValidationError("Currency must be a valid 3-letter ISO 4217 code.")
    return code


def build_wallet_lock_query(
    organization_id: uuid.UUID,
    wallet_ids: Sequence[uuid.UUID],
) -> Select[tuple[Wallet]]:
    """Build a tenant-scoped SELECT ... FOR UPDATE query ordered by wallet_id ASC."""
    ordered_ids = sorted(set(wallet_ids))
    return (
        select(Wallet)
        .where(
            Wallet.organization_id == organization_id,
            Wallet.id.in_(ordered_ids),
        )
        .order_by(Wallet.id.asc())
        .with_for_update()
    )


async def _lock_wallets_in_order(
    db: AsyncSession,
    organization_id: uuid.UUID,
    wallet_ids: Sequence[uuid.UUID],
) -> dict[uuid.UUID, Wallet]:
    required_ids = set(wallet_ids)
    stmt = build_wallet_lock_query(organization_id, list(required_ids))
    wallets = list((await db.scalars(stmt)).all())
    wallet_map = {wallet.id: wallet for wallet in wallets}
    if len(wallet_map) != len(required_ids):
        raise NotFoundError("Wallet not found.")
    return wallet_map


async def _get_or_create_system_wallet(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    currency: str,
    wallet_type: SystemWalletType,
) -> Wallet:
    existing = await db.scalar(
        select(Wallet).where(
            Wallet.organization_id == organization_id,
            Wallet.currency == currency,
            Wallet.wallet_type == wallet_type,
        )
    )
    if existing is not None:
        return existing

    label = (
        f"System Omnibus ({currency})"
        if wallet_type == WalletType.SYSTEM_OMNIBUS
        else f"Escrow Clearing ({currency})"
    )
    wallet = Wallet(
        organization_id=organization_id,
        name=label,
        currency=currency,
        wallet_type=wallet_type,
        status=WalletStatus.ACTIVE,
        cached_balance=0,
    )
    try:
        async with db.begin_nested():
            db.add(wallet)
            await db.flush()
        return wallet
    except IntegrityError:
        refetched = await db.scalar(
            select(Wallet).where(
                Wallet.organization_id == organization_id,
                Wallet.currency == currency,
                Wallet.wallet_type == wallet_type,
            )
        )
        if refetched is None:
            raise
        return refetched


async def _post_double_entry(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    transaction_type: TransactionType,
    debit_wallet_id: uuid.UUID,
    credit_wallet_id: uuid.UUID,
    amount: int,
    reference: str | None = None,
    description: str | None = None,
    metadata: dict[str, Any] | None = None,
    actor_user_id: uuid.UUID | None = None,
    actor_api_key_id: uuid.UUID | None = None,
    ip_address: str | None = None,
    audit_action: str,
    allowed_debit_types: frozenset[WalletType] | None = None,
    allowed_credit_types: frozenset[WalletType] | None = None,
) -> tuple[Transaction, list[LedgerEntry]]:
    if amount <= 0:
        raise DomainValidationError("Amount must be a positive integer in minor units.")
    if debit_wallet_id == credit_wallet_id:
        raise DomainValidationError("Source and destination wallets must be different.")

    locked = await _lock_wallets_in_order(
        db, organization_id, [debit_wallet_id, credit_wallet_id]
    )
    debit_wallet = locked[debit_wallet_id]
    credit_wallet = locked[credit_wallet_id]

    if allowed_debit_types is not None and debit_wallet.wallet_type not in allowed_debit_types:
        raise DomainValidationError(
            f"Wallet type {debit_wallet.wallet_type.value} is not valid for this debit operation."
        )
    if allowed_credit_types is not None and credit_wallet.wallet_type not in allowed_credit_types:
        raise DomainValidationError(
            f"Wallet type {credit_wallet.wallet_type.value} is not valid for this credit operation."
        )

    if debit_wallet.currency != credit_wallet.currency:
        raise DomainValidationError("Cross-currency movements are not supported.")

    if debit_wallet.status != WalletStatus.ACTIVE or credit_wallet.status != WalletStatus.ACTIVE:
        raise DomainValidationError("Both wallets must be active.")

    if (
        debit_wallet.wallet_type != WalletType.SYSTEM_OMNIBUS
        and debit_wallet.cached_balance < amount
    ):
        raise DomainValidationError("Insufficient funds.")

    txn = Transaction(
        organization_id=organization_id,
        transaction_type=transaction_type,
        status=TransactionStatus.POSTED,
        currency=debit_wallet.currency,
        amount=amount,
        reference=reference.strip() if reference else None,
        description=description.strip() if description else None,
        metadata_json=metadata or {},
        created_by_user_id=actor_user_id,
        created_by_api_key_id=actor_api_key_id,
    )
    db.add(txn)
    await db.flush()

    debit_wallet.cached_balance -= amount
    credit_wallet.cached_balance += amount

    debit_entry = LedgerEntry(
        organization_id=organization_id,
        transaction_id=txn.id,
        wallet_id=debit_wallet.id,
        entry_type=EntryType.DEBIT,
        amount=amount,
        currency=debit_wallet.currency,
        balance_after=debit_wallet.cached_balance,
    )
    credit_entry = LedgerEntry(
        organization_id=organization_id,
        transaction_id=txn.id,
        wallet_id=credit_wallet.id,
        entry_type=EntryType.CREDIT,
        amount=amount,
        currency=credit_wallet.currency,
        balance_after=credit_wallet.cached_balance,
    )
    if debit_entry.amount != credit_entry.amount:
        raise DomainValidationError("Ledger entries must be balanced.")

    db.add_all([debit_entry, credit_entry])

    await record_audit_event(
        db,
        organization_id=organization_id,
        actor_user_id=actor_user_id,
        actor_api_key_id=actor_api_key_id,
        action=audit_action,
        resource_type="transaction",
        resource_id=str(txn.id),
        metadata={
            "transaction_type": transaction_type.value,
            "currency": txn.currency,
            "amount": amount,
            "debit_wallet_id": str(debit_wallet.id),
            "credit_wallet_id": str(credit_wallet.id),
        },
        ip_address=ip_address,
    )
    await db.flush()
    return txn, [debit_entry, credit_entry]


async def create_wallet(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    name: str,
    currency: str,
    wallet_type: WalletType = WalletType.USER,
    actor_user_id: uuid.UUID | None = None,
    actor_api_key_id: uuid.UUID | None = None,
    ip_address: str | None = None,
) -> Wallet:
    if wallet_type != WalletType.USER:
        raise DomainValidationError("Only USER wallets can be created manually.")

    normalized_currency = normalize_currency(currency)
    wallet = Wallet(
        organization_id=organization_id,
        name=name.strip(),
        currency=normalized_currency,
        wallet_type=WalletType.USER,
        status=WalletStatus.ACTIVE,
        cached_balance=0,
    )
    db.add(wallet)
    await db.flush()

    await record_audit_event(
        db,
        organization_id=organization_id,
        actor_user_id=actor_user_id,
        actor_api_key_id=actor_api_key_id,
        action="wallet.created",
        resource_type="wallet",
        resource_id=str(wallet.id),
        metadata={"currency": wallet.currency, "wallet_type": wallet.wallet_type.value},
        ip_address=ip_address,
    )
    await db.commit()
    await db.refresh(wallet)
    return wallet


async def list_wallets(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    currency: str | None = None,
    wallet_type: WalletType | None = None,
) -> list[Wallet]:
    stmt = select(Wallet).where(Wallet.organization_id == organization_id)
    if currency is not None:
        stmt = stmt.where(Wallet.currency == normalize_currency(currency))
    if wallet_type is not None:
        stmt = stmt.where(Wallet.wallet_type == wallet_type)
    stmt = stmt.order_by(Wallet.created_at.asc())
    return list((await db.scalars(stmt)).all())


async def get_wallet(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    wallet_id: uuid.UUID,
) -> Wallet:
    wallet = await db.scalar(
        select(Wallet).where(Wallet.id == wallet_id, Wallet.organization_id == organization_id)
    )
    if wallet is None:
        raise NotFoundError("Wallet not found.")
    return wallet


async def list_wallet_entries(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    wallet_id: uuid.UUID,
    limit: int = 50,
    offset: int = 0,
) -> list[LedgerEntry]:
    await get_wallet(db, organization_id=organization_id, wallet_id=wallet_id)
    stmt = (
        select(LedgerEntry)
        .where(
            LedgerEntry.organization_id == organization_id,
            LedgerEntry.wallet_id == wallet_id,
        )
        .order_by(LedgerEntry.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    return list((await db.scalars(stmt)).all())


async def execute_transfer(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    source_wallet_id: uuid.UUID,
    destination_wallet_id: uuid.UUID,
    amount: int,
    reference: str | None = None,
    description: str | None = None,
    metadata: dict[str, Any] | None = None,
    actor_user_id: uuid.UUID | None = None,
    actor_api_key_id: uuid.UUID | None = None,
    ip_address: str | None = None,
    commit: bool = True,
) -> tuple[Transaction, list[LedgerEntry]]:
    txn, entries = await _post_double_entry(
        db,
        organization_id=organization_id,
        transaction_type=TransactionType.TRANSFER,
        debit_wallet_id=source_wallet_id,
        credit_wallet_id=destination_wallet_id,
        amount=amount,
        reference=reference,
        description=description,
        metadata=metadata,
        actor_user_id=actor_user_id,
        actor_api_key_id=actor_api_key_id,
        ip_address=ip_address,
        audit_action="ledger.transfer",
        allowed_debit_types=frozenset({WalletType.USER}),
        allowed_credit_types=frozenset({WalletType.USER}),
    )
    if commit:
        await db.commit()
        await db.refresh(txn)
        for entry in entries:
            await db.refresh(entry)
    return txn, entries


async def execute_deposit(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    destination_wallet_id: uuid.UUID,
    amount: int,
    reference: str | None = None,
    description: str | None = None,
    metadata: dict[str, Any] | None = None,
    actor_user_id: uuid.UUID | None = None,
    actor_api_key_id: uuid.UUID | None = None,
    ip_address: str | None = None,
    commit: bool = True,
) -> tuple[Transaction, list[LedgerEntry]]:
    destination = await get_wallet(
        db, organization_id=organization_id, wallet_id=destination_wallet_id
    )
    if destination.wallet_type != WalletType.USER:
        raise DomainValidationError("Deposits can only target USER wallets.")

    omnibus = await _get_or_create_system_wallet(
        db,
        organization_id=organization_id,
        currency=destination.currency,
        wallet_type=WalletType.SYSTEM_OMNIBUS,
    )
    txn, entries = await _post_double_entry(
        db,
        organization_id=organization_id,
        transaction_type=TransactionType.DEPOSIT,
        debit_wallet_id=omnibus.id,
        credit_wallet_id=destination.id,
        amount=amount,
        reference=reference,
        description=description,
        metadata=metadata,
        actor_user_id=actor_user_id,
        actor_api_key_id=actor_api_key_id,
        ip_address=ip_address,
        audit_action="ledger.deposit",
        allowed_debit_types=frozenset({WalletType.SYSTEM_OMNIBUS}),
        allowed_credit_types=frozenset({WalletType.USER}),
    )
    if commit:
        await db.commit()
        await db.refresh(txn)
        for entry in entries:
            await db.refresh(entry)
    return txn, entries


async def execute_payout(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    source_wallet_id: uuid.UUID,
    amount: int,
    reference: str | None = None,
    description: str | None = None,
    metadata: dict[str, Any] | None = None,
    actor_user_id: uuid.UUID | None = None,
    actor_api_key_id: uuid.UUID | None = None,
    ip_address: str | None = None,
    commit: bool = True,
) -> tuple[Transaction, list[LedgerEntry]]:
    source = await get_wallet(db, organization_id=organization_id, wallet_id=source_wallet_id)
    if source.wallet_type != WalletType.USER:
        raise DomainValidationError("Payouts can only originate from USER wallets.")

    omnibus = await _get_or_create_system_wallet(
        db,
        organization_id=organization_id,
        currency=source.currency,
        wallet_type=WalletType.SYSTEM_OMNIBUS,
    )
    txn, entries = await _post_double_entry(
        db,
        organization_id=organization_id,
        transaction_type=TransactionType.PAYOUT,
        debit_wallet_id=source.id,
        credit_wallet_id=omnibus.id,
        amount=amount,
        reference=reference,
        description=description,
        metadata=metadata,
        actor_user_id=actor_user_id,
        actor_api_key_id=actor_api_key_id,
        ip_address=ip_address,
        audit_action="ledger.payout",
        allowed_debit_types=frozenset({WalletType.USER}),
        allowed_credit_types=frozenset({WalletType.SYSTEM_OMNIBUS}),
    )
    if commit:
        await db.commit()
        await db.refresh(txn)
        for entry in entries:
            await db.refresh(entry)
    return txn, entries


async def create_escrow_hold(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    source_wallet_id: uuid.UUID,
    destination_wallet_id: uuid.UUID,
    amount: int,
    reference: str | None = None,
    description: str | None = None,
    actor_user_id: uuid.UUID | None = None,
    actor_api_key_id: uuid.UUID | None = None,
    ip_address: str | None = None,
    commit: bool = True,
) -> tuple[EscrowHold, Transaction, list[LedgerEntry]]:
    if source_wallet_id == destination_wallet_id:
        raise DomainValidationError("Source and destination wallets must be different.")

    source = await get_wallet(db, organization_id=organization_id, wallet_id=source_wallet_id)
    destination = await get_wallet(
        db, organization_id=organization_id, wallet_id=destination_wallet_id
    )
    if source.wallet_type != WalletType.USER or destination.wallet_type != WalletType.USER:
        raise DomainValidationError("Escrow holds require USER source and destination wallets.")
    if source.currency != destination.currency:
        raise DomainValidationError("Cross-currency escrow holds are not supported.")

    escrow_wallet = await _get_or_create_system_wallet(
        db,
        organization_id=organization_id,
        currency=source.currency,
        wallet_type=WalletType.ESCROW,
    )
    txn, entries = await _post_double_entry(
        db,
        organization_id=organization_id,
        transaction_type=TransactionType.ESCROW_HOLD,
        debit_wallet_id=source.id,
        credit_wallet_id=escrow_wallet.id,
        amount=amount,
        reference=reference,
        description=description,
        metadata={"destination_wallet_id": str(destination.id)},
        actor_user_id=actor_user_id,
        actor_api_key_id=actor_api_key_id,
        ip_address=ip_address,
        audit_action="escrow.hold",
        allowed_debit_types=frozenset({WalletType.USER}),
        allowed_credit_types=frozenset({WalletType.ESCROW}),
    )

    hold = EscrowHold(
        organization_id=organization_id,
        source_wallet_id=source.id,
        destination_wallet_id=destination.id,
        escrow_wallet_id=escrow_wallet.id,
        currency=source.currency,
        amount=amount,
        status=EscrowStatus.HELD,
        hold_transaction_id=txn.id,
        reference=reference.strip() if reference else None,
    )
    db.add(hold)

    if commit:
        await db.commit()
        await db.refresh(hold)
        await db.refresh(txn)
        for entry in entries:
            await db.refresh(entry)
    return hold, txn, entries


async def _settle_escrow_hold(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    escrow_hold_id: uuid.UUID,
    target_status: Literal[EscrowStatus.RELEASED, EscrowStatus.REFUNDED],
    actor_user_id: uuid.UUID | None = None,
    actor_api_key_id: uuid.UUID | None = None,
    ip_address: str | None = None,
    commit: bool = True,
) -> tuple[EscrowHold, Transaction, list[LedgerEntry]]:
    hold = await db.scalar(
        select(EscrowHold)
        .where(
            EscrowHold.id == escrow_hold_id,
            EscrowHold.organization_id == organization_id,
        )
        .with_for_update()
    )
    if hold is None:
        raise NotFoundError("Escrow hold not found.")
    if hold.status != EscrowStatus.HELD:
        raise ConflictError(f"Escrow hold has already been {hold.status.value.lower()}.")

    is_release = target_status == EscrowStatus.RELEASED
    credit_wallet_id = hold.destination_wallet_id if is_release else hold.source_wallet_id
    txn_type = TransactionType.ESCROW_RELEASE if is_release else TransactionType.ESCROW_REFUND
    audit_action = "escrow.release" if is_release else "escrow.refund"

    txn, entries = await _post_double_entry(
        db,
        organization_id=organization_id,
        transaction_type=txn_type,
        debit_wallet_id=hold.escrow_wallet_id,
        credit_wallet_id=credit_wallet_id,
        amount=hold.amount,
        reference=hold.reference,
        metadata={"escrow_hold_id": str(hold.id)},
        actor_user_id=actor_user_id,
        actor_api_key_id=actor_api_key_id,
        ip_address=ip_address,
        audit_action=audit_action,
        allowed_debit_types=frozenset({WalletType.ESCROW}),
        allowed_credit_types=frozenset({WalletType.USER}),
    )

    hold.status = target_status
    hold.settlement_transaction_id = txn.id
    hold.settled_at = utcnow()

    if commit:
        await db.commit()
        await db.refresh(hold)
        await db.refresh(txn)
        for entry in entries:
            await db.refresh(entry)
    return hold, txn, entries


async def release_escrow_hold(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    escrow_hold_id: uuid.UUID,
    actor_user_id: uuid.UUID | None = None,
    actor_api_key_id: uuid.UUID | None = None,
    ip_address: str | None = None,
    commit: bool = True,
) -> tuple[EscrowHold, Transaction, list[LedgerEntry]]:
    return await _settle_escrow_hold(
        db,
        organization_id=organization_id,
        escrow_hold_id=escrow_hold_id,
        target_status=EscrowStatus.RELEASED,
        actor_user_id=actor_user_id,
        actor_api_key_id=actor_api_key_id,
        ip_address=ip_address,
        commit=commit,
    )


async def refund_escrow_hold(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    escrow_hold_id: uuid.UUID,
    actor_user_id: uuid.UUID | None = None,
    actor_api_key_id: uuid.UUID | None = None,
    ip_address: str | None = None,
    commit: bool = True,
) -> tuple[EscrowHold, Transaction, list[LedgerEntry]]:
    return await _settle_escrow_hold(
        db,
        organization_id=organization_id,
        escrow_hold_id=escrow_hold_id,
        target_status=EscrowStatus.REFUNDED,
        actor_user_id=actor_user_id,
        actor_api_key_id=actor_api_key_id,
        ip_address=ip_address,
        commit=commit,
    )


async def get_escrow_hold(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    escrow_hold_id: uuid.UUID,
) -> EscrowHold:
    hold = await db.scalar(
        select(EscrowHold).where(
            EscrowHold.id == escrow_hold_id,
            EscrowHold.organization_id == organization_id,
        )
    )
    if hold is None:
        raise NotFoundError("Escrow hold not found.")
    return hold


async def list_transactions(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    limit: int = 50,
    offset: int = 0,
) -> list[Transaction]:
    stmt = (
        select(Transaction)
        .where(Transaction.organization_id == organization_id)
        .order_by(Transaction.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    return list((await db.scalars(stmt)).all())


async def get_transaction(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    transaction_id: uuid.UUID,
) -> tuple[Transaction, list[LedgerEntry]]:
    txn = await db.scalar(
        select(Transaction).where(
            Transaction.id == transaction_id,
            Transaction.organization_id == organization_id,
        )
    )
    if txn is None:
        raise NotFoundError("Transaction not found.")
    entries = list(
        (
            await db.scalars(
                select(LedgerEntry)
                .where(
                    LedgerEntry.organization_id == organization_id,
                    LedgerEntry.transaction_id == txn.id,
                )
                .order_by(LedgerEntry.entry_type.asc())
            )
        ).all()
    )
    return txn, entries
