import uuid
from datetime import datetime

from pydantic import BaseModel

from app.models.ledger import WalletType


class CurrencyReconciliationSummary(BaseModel):
    currency: str
    total_debits: int
    total_credits: int
    ledger_imbalance: int
    wallet_cached_sum: int
    is_balanced: bool


class WalletBalanceDiscrepancy(BaseModel):
    wallet_id: uuid.UUID
    organization_id: uuid.UUID
    currency: str
    wallet_type: WalletType
    cached_balance: int
    ledger_balance: int
    delta: int


class ReconciliationReport(BaseModel):
    is_balanced: bool
    checked_at: datetime
    organization_id: uuid.UUID | None
    global_total_debits: int
    global_total_credits: int
    wallets_checked: int
    entries_checked: int
    currency_summaries: list[CurrencyReconciliationSummary]
    wallet_discrepancies: list[WalletBalanceDiscrepancy]
