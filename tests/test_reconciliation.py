import uuid

import httpx
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.main import create_app
from app.models import Base, EntryType, LedgerEntry, Wallet
from app.workers.reconciliation_worker import run_reconciliation_cycle
from tests.conftest import FakeRedis
from sqlalchemy.ext.asyncio import create_async_engine


async def _register_and_login(
    client: httpx.AsyncClient,
    *,
    email: str,
    full_name: str,
    organization_name: str | None = None,
) -> tuple[str, str | None]:
    payload: dict = {
        "email": email,
        "password": "StrongPassword!123",
        "full_name": full_name,
    }
    if organization_name is not None:
        payload["organization_name"] = organization_name
    reg = await client.post("/api/v1/auth/register", json=payload)
    assert reg.status_code == 201, reg.text
    org_id = reg.json()["organization"]["id"] if organization_name else None

    login = await client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": "StrongPassword!123"},
    )
    assert login.status_code == 200, login.text
    return login.json()["access_token"], org_id


def _hdrs(token: str, org_id: str, key: str | None = None) -> dict[str, str]:
    headers = {
        "Authorization": f"Bearer {token}",
        "X-Organization-Id": org_id,
    }
    if key is not None:
        headers["Idempotency-Key"] = key
    return headers


async def test_reconciliation_balanced_and_discrepancy_detection(
    test_settings: Settings,
) -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(
        bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )
    fake_redis = FakeRedis()

    app = create_app(test_settings)
    app.state.settings = test_settings
    app.state.db_engine = engine
    app.state.session_factory = session_factory
    app.state.redis_client = fake_redis

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        owner1_token, org1_id = await _register_and_login(
            client, email="o1@recon.io", full_name="Owner One", organization_name="Recon One"
        )
        owner2_token, org2_id = await _register_and_login(
            client, email="o2@recon.io", full_name="Owner Two", organization_name="Recon Two"
        )
        auditor_token, _ = await _register_and_login(
            client, email="aud@recon.io", full_name="Auditor"
        )
        support_token, _ = await _register_and_login(
            client, email="sup@recon.io", full_name="Support"
        )
        assert org1_id is not None and org2_id is not None

        for email, role in (("aud@recon.io", "AUDITOR"), ("sup@recon.io", "SUPPORT")):
            r = await client.post(
                f"/api/v1/organizations/{org1_id}/members",
                headers={"Authorization": f"Bearer {owner1_token}"},
                json={"email": email, "role": role},
            )
            assert r.status_code == 200

        h1 = _hdrs(owner1_token, org1_id)
        h2 = _hdrs(owner2_token, org2_id)
        h_aud = _hdrs(auditor_token, org1_id)
        h_sup = _hdrs(support_token, org1_id)

        # Create multi-currency wallets and execute balanced activity.
        wallets: dict[str, tuple[dict, dict]] = {}
        for curr in ("NPR", "INR", "KRW", "USD"):
            wa = (
                await client.post(
                    "/api/v1/wallets", headers=h1, json={"name": f"{curr} A", "currency": curr}
                )
            ).json()
            wb = (
                await client.post(
                    "/api/v1/wallets", headers=h1, json={"name": f"{curr} B", "currency": curr}
                )
            ).json()
            wallets[curr] = (wa, wb)

            await client.post(
                "/api/v1/deposits",
                headers=_hdrs(owner1_token, org1_id, f"dep-{curr}"),
                json={"destination_wallet_id": wa["id"], "amount": 50_000},
            )
            await client.post(
                "/api/v1/transfers",
                headers=_hdrs(owner1_token, org1_id, f"xfer-{curr}"),
                json={
                    "source_wallet_id": wa["id"],
                    "destination_wallet_id": wb["id"],
                    "amount": 15_000,
                },
            )
            await client.post(
                "/api/v1/payouts",
                headers=_hdrs(owner1_token, org1_id, f"pay-{curr}"),
                json={"source_wallet_id": wb["id"], "amount": 5_000},
            )

        # Escrow hold + release on USD.
        usd_a, usd_b = wallets["USD"]
        hold = (
            await client.post(
                "/api/v1/escrows",
                headers=h1,
                json={
                    "source_wallet_id": usd_a["id"],
                    "destination_wallet_id": usd_b["id"],
                    "amount": 10_000,
                },
            )
        ).json()
        await client.post(f"/api/v1/escrows/{hold['id']}/release", headers=h1)

        # Org 2 balanced deposit.
        org2_w = (
            await client.post(
                "/api/v1/wallets", headers=h2, json={"name": "Org2 USD", "currency": "USD"}
            )
        ).json()
        await client.post(
            "/api/v1/deposits",
            headers=_hdrs(owner2_token, org2_id, "dep-org2"),
            json={"destination_wallet_id": org2_w["id"], "amount": 12_000},
        )

        # SUPPORT cannot trigger reconciliation.
        assert (await client.post("/api/v1/reconciliation/run", headers=h_sup)).status_code == 403

        # AUDITOR runs Org 1 reconciliation: balanced across all 4 currencies.
        org1_report = await client.post("/api/v1/reconciliation/run", headers=h_aud)
        assert org1_report.status_code == 200, org1_report.text
        data = org1_report.json()
        assert data["is_balanced"] is True
        assert data["global_total_debits"] == data["global_total_credits"] > 0
        assert data["wallet_discrepancies"] == []
        assert [c["currency"] for c in data["currency_summaries"]] == ["INR", "KRW", "NPR", "USD"]
        assert all(
            c["is_balanced"] and c["ledger_imbalance"] == 0 and c["wallet_cached_sum"] == 0
            for c in data["currency_summaries"]
        )

        # Global worker cycle also reports balanced.
        global_report = await run_reconciliation_cycle(session_factory)
        assert global_report.is_balanced is True

        # Corrupt Org 1 USD A cached_balance directly via SQL (+500).
        async with session_factory() as session:
            await session.execute(
                update(Wallet)
                .where(Wallet.id == uuid.UUID(usd_a["id"]))
                .values(cached_balance=Wallet.cached_balance + 500)
            )
            await session.commit()

        corrupt_report = (await client.post("/api/v1/reconciliation/run", headers=h_aud)).json()
        assert corrupt_report["is_balanced"] is False
        assert len(corrupt_report["wallet_discrepancies"]) == 1
        assert corrupt_report["wallet_discrepancies"][0]["wallet_id"] == usd_a["id"]
        assert corrupt_report["wallet_discrepancies"][0]["delta"] == 500

        # Audit log captured the discrepancy event.
        logs = (
            await client.get(
                f"/api/v1/organizations/{org1_id}/audit-logs",
                headers={"Authorization": f"Bearer {owner1_token}"},
            )
        ).json()
        assert "reconciliation.discrepancy_detected" in {entry["action"] for entry in logs}

        # Tenant isolation: Org 2 reconciliation remains balanced.
        org2_report = (await client.post("/api/v1/reconciliation/run", headers=h2)).json()
        assert org2_report["is_balanced"] is True
        assert org2_report["wallet_discrepancies"] == []

        # Restore cached balance, then inject an unbalanced lone CREDIT ledger entry (+777).
        async with session_factory() as session:
            await session.execute(
                update(Wallet)
                .where(Wallet.id == uuid.UUID(usd_a["id"]))
                .values(cached_balance=Wallet.cached_balance - 500)
            )
            session.add(
                LedgerEntry(
                    organization_id=uuid.UUID(org1_id),
                    transaction_id=uuid.UUID(hold["hold_transaction_id"]),
                    wallet_id=uuid.UUID(usd_a["id"]),
                    entry_type=EntryType.CREDIT,
                    amount=777,
                    currency="USD",
                    balance_after=0,
                )
            )
            await session.commit()

        unbalanced_report = await run_reconciliation_cycle(session_factory)
        assert unbalanced_report.is_balanced is False
        assert (
            unbalanced_report.global_total_credits - unbalanced_report.global_total_debits == 777
        )
        usd_summary = next(
            c for c in unbalanced_report.currency_summaries if c["currency"] == "USD"
        ) if isinstance(unbalanced_report.currency_summaries[0], dict) else next(
            c for c in unbalanced_report.currency_summaries if c.currency == "USD"
        )
        assert usd_summary.ledger_imbalance == 777

    await fake_redis.aclose()
    await engine.dispose()
