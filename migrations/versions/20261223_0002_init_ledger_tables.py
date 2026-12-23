"""Initialize double-entry ledger, wallet, and escrow tables with immutability trigger.

Revision ID: 20261223_0002
Revises: 20261223_0001
Create Date: 2026-12-23 17:00:00+00:00
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "20261223_0002"
down_revision: str | None = "20261223_0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

WALLET_TYPE_VALUES = ("USER", "ESCROW", "SYSTEM_OMNIBUS")
WALLET_STATUS_VALUES = ("ACTIVE", "FROZEN")
TRANSACTION_TYPE_VALUES = (
    "TRANSFER",
    "DEPOSIT",
    "PAYOUT",
    "ESCROW_HOLD",
    "ESCROW_RELEASE",
    "ESCROW_REFUND",
)
TRANSACTION_STATUS_VALUES = ("POSTED",)
ENTRY_TYPE_VALUES = ("DEBIT", "CREDIT")
ESCROW_STATUS_VALUES = ("HELD", "RELEASED", "REFUNDED")


def upgrade() -> None:
    bind = op.get_bind()

    postgresql.ENUM(*WALLET_TYPE_VALUES, name="wallet_type_enum", create_type=True).create(
        bind, checkfirst=True
    )
    postgresql.ENUM(*WALLET_STATUS_VALUES, name="wallet_status_enum", create_type=True).create(
        bind, checkfirst=True
    )
    postgresql.ENUM(
        *TRANSACTION_TYPE_VALUES, name="transaction_type_enum", create_type=True
    ).create(bind, checkfirst=True)
    postgresql.ENUM(
        *TRANSACTION_STATUS_VALUES, name="transaction_status_enum", create_type=True
    ).create(bind, checkfirst=True)
    postgresql.ENUM(*ENTRY_TYPE_VALUES, name="entry_type_enum", create_type=True).create(
        bind, checkfirst=True
    )
    postgresql.ENUM(*ESCROW_STATUS_VALUES, name="escrow_status_enum", create_type=True).create(
        bind, checkfirst=True
    )

    wallet_type_col = postgresql.ENUM(
        *WALLET_TYPE_VALUES, name="wallet_type_enum", create_type=False
    )
    wallet_status_col = postgresql.ENUM(
        *WALLET_STATUS_VALUES, name="wallet_status_enum", create_type=False
    )
    transaction_type_col = postgresql.ENUM(
        *TRANSACTION_TYPE_VALUES, name="transaction_type_enum", create_type=False
    )
    transaction_status_col = postgresql.ENUM(
        *TRANSACTION_STATUS_VALUES, name="transaction_status_enum", create_type=False
    )
    entry_type_col = postgresql.ENUM(*ENTRY_TYPE_VALUES, name="entry_type_enum", create_type=False)
    escrow_status_col = postgresql.ENUM(
        *ESCROW_STATUS_VALUES, name="escrow_status_enum", create_type=False
    )

    op.create_table(
        "wallets",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("wallet_type", wallet_type_col, nullable=False),
        sa.Column("status", wallet_status_col, nullable=False),
        sa.Column("cached_balance", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "wallet_type = 'SYSTEM_OMNIBUS' OR cached_balance >= 0",
            name=op.f("ck_wallets_non_negative_balance"),
        ),
        sa.CheckConstraint(
            "length(currency) = 3 AND currency = upper(currency)",
            name=op.f("ck_wallets_currency_iso4217"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_wallets_organization_id_organizations"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_wallets")),
    )
    op.create_index(op.f("ix_wallets_currency"), "wallets", ["currency"], unique=False)
    op.create_index(
        op.f("ix_wallets_org_currency_type"),
        "wallets",
        ["organization_id", "currency", "wallet_type"],
        unique=False,
    )
    op.create_index(
        op.f("ix_wallets_organization_id"), "wallets", ["organization_id"], unique=False
    )
    op.create_index(
        "uq_wallets_org_currency_omnibus",
        "wallets",
        ["organization_id", "currency"],
        unique=True,
        postgresql_where=sa.text("wallet_type = 'SYSTEM_OMNIBUS'"),
    )
    op.create_index(
        "uq_wallets_org_currency_escrow",
        "wallets",
        ["organization_id", "currency"],
        unique=True,
        postgresql_where=sa.text("wallet_type = 'ESCROW'"),
    )

    op.create_table(
        "transactions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("transaction_type", transaction_type_col, nullable=False),
        sa.Column("status", transaction_status_col, nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("amount", sa.BigInteger(), nullable=False),
        sa.Column("reference", sa.String(length=120), nullable=True),
        sa.Column("description", sa.String(length=255), nullable=True),
        sa.Column(
            "metadata_json",
            sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"),
            nullable=False,
        ),
        sa.Column("created_by_user_id", sa.Uuid(), nullable=True),
        sa.Column("created_by_api_key_id", sa.Uuid(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("amount > 0", name=op.f("ck_transactions_positive_amount")),
        sa.CheckConstraint(
            "length(currency) = 3 AND currency = upper(currency)",
            name=op.f("ck_transactions_currency_iso4217"),
        ),
        sa.ForeignKeyConstraint(
            ["created_by_api_key_id"],
            ["api_keys.id"],
            name=op.f("fk_transactions_created_by_api_key_id_api_keys"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["created_by_user_id"],
            ["users.id"],
            name=op.f("fk_transactions_created_by_user_id_users"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_transactions_organization_id_organizations"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_transactions")),
    )
    op.create_index(
        op.f("ix_transactions_created_at"), "transactions", ["created_at"], unique=False
    )
    op.create_index(
        "ix_transactions_org_created_at",
        "transactions",
        ["organization_id", "created_at"],
        unique=False,
    )
    op.create_index(
        op.f("ix_transactions_organization_id"),
        "transactions",
        ["organization_id"],
        unique=False,
    )
    op.create_index(op.f("ix_transactions_reference"), "transactions", ["reference"], unique=False)
    op.create_index(
        op.f("ix_transactions_transaction_type"),
        "transactions",
        ["transaction_type"],
        unique=False,
    )

    op.create_table(
        "ledger_entries",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("transaction_id", sa.Uuid(), nullable=False),
        sa.Column("wallet_id", sa.Uuid(), nullable=False),
        sa.Column("entry_type", entry_type_col, nullable=False),
        sa.Column("amount", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("balance_after", sa.BigInteger(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("amount > 0", name=op.f("ck_ledger_entries_positive_amount")),
        sa.CheckConstraint(
            "length(currency) = 3 AND currency = upper(currency)",
            name=op.f("ck_ledger_entries_currency_iso4217"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_ledger_entries_organization_id_organizations"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["transaction_id"],
            ["transactions.id"],
            name=op.f("fk_ledger_entries_transaction_id_transactions"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["wallet_id"],
            ["wallets.id"],
            name=op.f("fk_ledger_entries_wallet_id_wallets"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ledger_entries")),
    )
    op.create_index(
        op.f("ix_ledger_entries_created_at"), "ledger_entries", ["created_at"], unique=False
    )
    op.create_index(
        "ix_ledger_entries_org_currency",
        "ledger_entries",
        ["organization_id", "currency"],
        unique=False,
    )
    op.create_index(
        op.f("ix_ledger_entries_organization_id"),
        "ledger_entries",
        ["organization_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_ledger_entries_transaction_id"),
        "ledger_entries",
        ["transaction_id"],
        unique=False,
    )
    op.create_index(
        "ix_ledger_entries_wallet_created_at",
        "ledger_entries",
        ["wallet_id", "created_at"],
        unique=False,
    )
    op.create_index(
        op.f("ix_ledger_entries_wallet_id"), "ledger_entries", ["wallet_id"], unique=False
    )

    op.create_table(
        "escrow_holds",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("source_wallet_id", sa.Uuid(), nullable=False),
        sa.Column("destination_wallet_id", sa.Uuid(), nullable=False),
        sa.Column("escrow_wallet_id", sa.Uuid(), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("amount", sa.BigInteger(), nullable=False),
        sa.Column("status", escrow_status_col, nullable=False),
        sa.Column("hold_transaction_id", sa.Uuid(), nullable=False),
        sa.Column("settlement_transaction_id", sa.Uuid(), nullable=True),
        sa.Column("reference", sa.String(length=120), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("amount > 0", name=op.f("ck_escrow_holds_positive_amount")),
        sa.CheckConstraint(
            "source_wallet_id <> destination_wallet_id",
            name=op.f("ck_escrow_holds_distinct_parties"),
        ),
        sa.ForeignKeyConstraint(
            ["destination_wallet_id"],
            ["wallets.id"],
            name=op.f("fk_escrow_holds_destination_wallet_id_wallets"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["escrow_wallet_id"],
            ["wallets.id"],
            name=op.f("fk_escrow_holds_escrow_wallet_id_wallets"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["hold_transaction_id"],
            ["transactions.id"],
            name=op.f("fk_escrow_holds_hold_transaction_id_transactions"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_escrow_holds_organization_id_organizations"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["settlement_transaction_id"],
            ["transactions.id"],
            name=op.f("fk_escrow_holds_settlement_transaction_id_transactions"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["source_wallet_id"],
            ["wallets.id"],
            name=op.f("fk_escrow_holds_source_wallet_id_wallets"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_escrow_holds")),
        sa.UniqueConstraint("hold_transaction_id", name=op.f("uq_escrow_holds_hold_transaction_id")),
        sa.UniqueConstraint(
            "settlement_transaction_id", name=op.f("uq_escrow_holds_settlement_transaction_id")
        ),
    )
    op.create_index(
        op.f("ix_escrow_holds_organization_id"),
        "escrow_holds",
        ["organization_id"],
        unique=False,
    )
    op.create_index(op.f("ix_escrow_holds_status"), "escrow_holds", ["status"], unique=False)

    op.execute(
        """
        CREATE TRIGGER trg_ledger_entries_immutable
        BEFORE UPDATE OR DELETE ON ledger_entries
        FOR EACH ROW
        EXECUTE FUNCTION prevent_append_only_mutation()
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_ledger_entries_immutable ON ledger_entries")

    op.drop_index(op.f("ix_escrow_holds_status"), table_name="escrow_holds")
    op.drop_index(op.f("ix_escrow_holds_organization_id"), table_name="escrow_holds")
    op.drop_table("escrow_holds")

    op.drop_index(op.f("ix_ledger_entries_wallet_id"), table_name="ledger_entries")
    op.drop_index("ix_ledger_entries_wallet_created_at", table_name="ledger_entries")
    op.drop_index(op.f("ix_ledger_entries_transaction_id"), table_name="ledger_entries")
    op.drop_index(op.f("ix_ledger_entries_organization_id"), table_name="ledger_entries")
    op.drop_index("ix_ledger_entries_org_currency", table_name="ledger_entries")
    op.drop_index(op.f("ix_ledger_entries_created_at"), table_name="ledger_entries")
    op.drop_table("ledger_entries")

    op.drop_index(op.f("ix_transactions_transaction_type"), table_name="transactions")
    op.drop_index(op.f("ix_transactions_reference"), table_name="transactions")
    op.drop_index(op.f("ix_transactions_organization_id"), table_name="transactions")
    op.drop_index("ix_transactions_org_created_at", table_name="transactions")
    op.drop_index(op.f("ix_transactions_created_at"), table_name="transactions")
    op.drop_table("transactions")

    op.drop_index("uq_wallets_org_currency_escrow", table_name="wallets")
    op.drop_index("uq_wallets_org_currency_omnibus", table_name="wallets")
    op.drop_index(op.f("ix_wallets_organization_id"), table_name="wallets")
    op.drop_index(op.f("ix_wallets_org_currency_type"), table_name="wallets")
    op.drop_index(op.f("ix_wallets_currency"), table_name="wallets")
    op.drop_table("wallets")

    bind = op.get_bind()
    for name in (
        "escrow_status_enum",
        "entry_type_enum",
        "transaction_status_enum",
        "transaction_type_enum",
        "wallet_status_enum",
        "wallet_type_enum",
    ):
        postgresql.ENUM(name=name).drop(bind, checkfirst=True)
