import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.ledger import (
    EntryType,
    EscrowStatus,
    TransactionStatus,
    TransactionType,
    WalletStatus,
    WalletType,
)


class WalletCreateRequest(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    currency: str = Field(min_length=3, max_length=3, pattern=r"^[A-Za-z]{3}$")

    @field_validator("currency")
    @classmethod
    def uppercase_currency(cls, value: str) -> str:
        return value.upper()


class WalletResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    name: str
    currency: str
    wallet_type: WalletType
    status: WalletStatus
    cached_balance: int
    created_at: datetime
    updated_at: datetime


class LedgerEntryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    transaction_id: uuid.UUID
    wallet_id: uuid.UUID
    entry_type: EntryType
    amount: int
    currency: str
    balance_after: int
    created_at: datetime


class TransactionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    transaction_type: TransactionType
    status: TransactionStatus
    currency: str
    amount: int
    reference: str | None
    description: str | None
    metadata_json: dict[str, Any]
    created_at: datetime
    entries: list[LedgerEntryResponse] = []


class TransferRequest(BaseModel):
    source_wallet_id: uuid.UUID
    destination_wallet_id: uuid.UUID
    amount: int = Field(gt=0)
    reference: str | None = Field(default=None, max_length=120)
    description: str | None = Field(default=None, max_length=255)
    metadata: dict[str, Any] | None = None


class DepositRequest(BaseModel):
    destination_wallet_id: uuid.UUID
    amount: int = Field(gt=0)
    reference: str | None = Field(default=None, max_length=120)
    description: str | None = Field(default=None, max_length=255)
    metadata: dict[str, Any] | None = None


class PayoutRequest(BaseModel):
    source_wallet_id: uuid.UUID
    amount: int = Field(gt=0)
    reference: str | None = Field(default=None, max_length=120)
    description: str | None = Field(default=None, max_length=255)
    metadata: dict[str, Any] | None = None


class EscrowHoldCreateRequest(BaseModel):
    source_wallet_id: uuid.UUID
    destination_wallet_id: uuid.UUID
    amount: int = Field(gt=0)
    reference: str | None = Field(default=None, max_length=120)
    description: str | None = Field(default=None, max_length=255)


class EscrowHoldResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    source_wallet_id: uuid.UUID
    destination_wallet_id: uuid.UUID
    escrow_wallet_id: uuid.UUID
    currency: str
    amount: int
    status: EscrowStatus
    hold_transaction_id: uuid.UUID
    settlement_transaction_id: uuid.UUID | None
    reference: str | None
    created_at: datetime
    settled_at: datetime | None
    transaction: TransactionResponse | None = None
