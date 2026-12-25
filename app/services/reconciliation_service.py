import logging
import uuid

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.iam import utcnow
from app.models.ledger import EntryType, LedgerEntry, Wallet
from app.schemas.reconciliation import (
    CurrencyReconciliationSummary,
    ReconciliationReport,
    WalletBalanceDiscrepancy,
)
from app.services.audit_service import record_audit_event

logger = logging.getLogger(__name__)


async def run_reconciliation(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID | None = None,
    actor_user_id: uuid.UUID | None = None,
    actor_api_key_id: uuid.UUID | None = None,
    ip_address: str | None = None,
    record_audit: bool = True,
) -> ReconciliationReport:
    """Verify SUM(debits) == SUM(credits) and cached_balance == net(ledger_entries)."""
    debit_expr = case((LedgerEntry.entry_type == EntryType.DEBIT, LedgerEntry.amount), else_=0)
    credit_expr = case((LedgerEntry.entry_type == EntryType.CREDIT, LedgerEntry.amount), else_=0)
    net_expr = case(
        (LedgerEntry.entry_type == EntryType.CREDIT, LedgerEntry.amount),
        else_=-LedgerEntry.amount,
    )

    currency_stmt = select(
        LedgerEntry.currency,
        func.coalesce(func.sum(debit_expr), 0).label("total_debits"),
        func.coalesce(func.sum(credit_expr), 0).label("total_credits"),
        func.count(LedgerEntry.id).label("entry_count"),
    ).group_by(LedgerEntry.currency)
    if organization_id is not None:
        currency_stmt = currency_stmt.where(LedgerEntry.organization_id == organization_id)

    currency_rows = (await db.execute(currency_stmt)).all()
    ledger_by_currency: dict[str, tuple[int, int]] = {}
    entries_checked = 0
    global_total_debits = 0
    global_total_credits = 0
    for currency, debits_raw, credits_raw, count_raw in currency_rows:
        debits = int(debits_raw)
        credits = int(credits_raw)
        ledger_by_currency[currency] = (debits, credits)
        global_total_debits += debits
        global_total_credits += credits
        entries_checked += int(count_raw)

    wallet_ledger_stmt = select(
        LedgerEntry.wallet_id,
        func.coalesce(func.sum(net_expr), 0).label("derived_balance"),
    ).group_by(LedgerEntry.wallet_id)
    if organization_id is not None:
        wallet_ledger_stmt = wallet_ledger_stmt.where(
            LedgerEntry.organization_id == organization_id
        )

    wallet_ledger_rows = (await db.execute(wallet_ledger_stmt)).all()
    derived_by_wallet: dict[uuid.UUID, int] = {
        wallet_id: int(derived_raw) for wallet_id, derived_raw in wallet_ledger_rows
    }

    wallet_stmt = select(Wallet)
    if organization_id is not None:
        wallet_stmt = wallet_stmt.where(Wallet.organization_id == organization_id)
    wallets = list((await db.scalars(wallet_stmt)).all())

    cached_sum_by_currency: dict[str, int] = {}
    wallet_discrepancies: list[WalletBalanceDiscrepancy] = []
    for wallet in wallets:
        cached_sum_by_currency[wallet.currency] = (
            cached_sum_by_currency.get(wallet.currency, 0) + int(wallet.cached_balance)
        )
        ledger_balance = derived_by_wallet.get(wallet.id, 0)
        if int(wallet.cached_balance) != ledger_balance:
            wallet_discrepancies.append(
                WalletBalanceDiscrepancy(
                    wallet_id=wallet.id,
                    organization_id=wallet.organization_id,
                    currency=wallet.currency,
                    wallet_type=wallet.wallet_type,
                    cached_balance=int(wallet.cached_balance),
                    ledger_balance=ledger_balance,
                    delta=int(wallet.cached_balance) - ledger_balance,
                )
            )

    all_currencies = sorted(set(ledger_by_currency) | set(cached_sum_by_currency))
    currency_summaries: list[CurrencyReconciliationSummary] = []
    for currency in all_currencies:
        debits, credits = ledger_by_currency.get(currency, (0, 0))
        ledger_imbalance = credits - debits
        wallet_cached_sum = cached_sum_by_currency.get(currency, 0)
        currency_summaries.append(
            CurrencyReconciliationSummary(
                currency=currency,
                total_debits=debits,
                total_credits=credits,
                ledger_imbalance=ledger_imbalance,
                wallet_cached_sum=wallet_cached_sum,
                is_balanced=(ledger_imbalance == 0 and wallet_cached_sum == 0),
            )
        )

    is_balanced = (
        global_total_debits == global_total_credits
        and all(summary.is_balanced for summary in currency_summaries)
        and len(wallet_discrepancies) == 0
    )

    if is_balanced:
        logger.info(
            "Reconciliation balanced (scope=%s, wallets=%d, entries=%d, debits=%d, credits=%d)",
            organization_id or "global",
            len(wallets),
            entries_checked,
            global_total_debits,
            global_total_credits,
        )
    else:
        logger.error(
            "Reconciliation discrepancy detected "
            "(scope=%s, debits=%d, credits=%d, wallet_discrepancies=%d)",
            organization_id or "global",
            global_total_debits,
            global_total_credits,
            len(wallet_discrepancies),
        )

    if record_audit:
        await record_audit_event(
            db,
            organization_id=organization_id,
            actor_user_id=actor_user_id,
            actor_api_key_id=actor_api_key_id,
            action="reconciliation.completed"
            if is_balanced
            else "reconciliation.discrepancy_detected",
            resource_type="reconciliation",
            resource_id=str(organization_id) if organization_id else "global",
            metadata={
                "is_balanced": is_balanced,
                "wallets_checked": len(wallets),
                "entries_checked": entries_checked,
                "global_total_debits": global_total_debits,
                "global_total_credits": global_total_credits,
                "wallet_discrepancy_count": len(wallet_discrepancies),
            },
            ip_address=ip_address,
        )
        await db.commit()

    return ReconciliationReport(
        is_balanced=is_balanced,
        checked_at=utcnow(),
        organization_id=organization_id,
        global_total_debits=global_total_debits,
        global_total_credits=global_total_credits,
        wallets_checked=len(wallets),
        entries_checked=entries_checked,
        currency_summaries=currency_summaries,
        wallet_discrepancies=wallet_discrepancies,
    )
