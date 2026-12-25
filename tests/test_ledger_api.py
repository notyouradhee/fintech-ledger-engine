import uuid

import httpx
from sqlalchemy.dialects import postgresql

from app.services.ledger_service import build_wallet_lock_query
from tests.conftest import FakeRedis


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


def _headers(token: str, org_id: str, idem_key: str | None = None) -> dict[str, str]:
    headers = {
        "Authorization": f"Bearer {token}",
        "X-Organization-Id": org_id,
    }
    if idem_key is not None:
        headers["Idempotency-Key"] = idem_key
    return headers


def _idem(base_headers: dict[str, str]) -> dict[str, str]:
    return {**base_headers, "Idempotency-Key": str(uuid.uuid4())}


def test_lock_query_uses_deterministic_asc_order_and_for_update() -> None:
    org_id = uuid.uuid4()
    w1 = uuid.UUID("ffffffff-ffff-4fff-8fff-ffffffffffff")
    w2 = uuid.UUID("00000000-0000-4000-8000-000000000001")

    stmt = build_wallet_lock_query(org_id, [w1, w2, w1])
    compiled = stmt.compile(dialect=postgresql.dialect())
    sql = str(compiled)

    assert "ORDER BY wallets.id ASC" in sql
    assert "FOR UPDATE" in sql
    # Bound IN-list preserves ascending UUID ordering regardless of input order.
    in_params = next(v for v in compiled.params.values() if isinstance(v, list))
    assert in_params == [w2, w1]


async def test_multi_currency_wallets_deposits_transfers_and_payouts(
    async_client: tuple[httpx.AsyncClient, FakeRedis],
) -> None:
    client, _ = async_client
    owner_token, org_id = await _register_and_login(
        client,
        email="treasury@acme.io",
        full_name="Treasury Owner",
        organization_name="Acme Global",
    )
    assert org_id is not None
    hdrs = _headers(owner_token, org_id)

    # Validation checks: invalid currency and non-positive amounts rejected.
    bad_currency = await client.post(
        "/api/v1/wallets",
        headers=hdrs,
        json={"name": "Bad", "currency": "US"},
    )
    assert bad_currency.status_code == 422

    # Create wallets across NPR, INR, KRW, and USD (lowercase normalized to uppercase).
    npr_a = (
        await client.post("/api/v1/wallets", headers=hdrs, json={"name": "NPR A", "currency": "npr"})
    ).json()
    npr_b = (
        await client.post("/api/v1/wallets", headers=hdrs, json={"name": "NPR B", "currency": "NPR"})
    ).json()
    usd_a = (
        await client.post("/api/v1/wallets", headers=hdrs, json={"name": "USD A", "currency": "USD"})
    ).json()
    krw_a = (
        await client.post("/api/v1/wallets", headers=hdrs, json={"name": "KRW A", "currency": "KRW"})
    ).json()
    inr_a = (
        await client.post("/api/v1/wallets", headers=hdrs, json={"name": "INR A", "currency": "INR"})
    ).json()
    assert npr_a["currency"] == "NPR"
    assert usd_a["currency"] == "USD"
    assert krw_a["currency"] == "KRW"
    assert inr_a["currency"] == "INR"

    bad_amount = await client.post(
        "/api/v1/deposits",
        headers=_idem(hdrs),
        json={"destination_wallet_id": npr_a["id"], "amount": 0},
    )
    assert bad_amount.status_code == 422

    # Deposit 100_000 minor units (NPR 1,000.00) into NPR A.
    deposit = await client.post(
        "/api/v1/deposits",
        headers=_idem(hdrs),
        json={"destination_wallet_id": npr_a["id"], "amount": 100_000, "reference": "DEP-1"},
    )
    assert deposit.status_code == 201, deposit.text
    dep_data = deposit.json()
    assert dep_data["transaction_type"] == "DEPOSIT"
    assert len(dep_data["entries"]) == 2
    entries_by_type = {e["entry_type"]: e for e in dep_data["entries"]}
    assert entries_by_type["DEBIT"]["amount"] == entries_by_type["CREDIT"]["amount"] == 100_000
    assert entries_by_type["DEBIT"]["balance_after"] == -100_000
    assert entries_by_type["CREDIT"]["balance_after"] == 100_000

    # Check omnibus wallet exists with negative net balance and global org sum is zero.
    all_wallets = (await client.get("/api/v1/wallets", headers=hdrs)).json()
    omnibus_npr = next(
        w for w in all_wallets if w["wallet_type"] == "SYSTEM_OMNIBUS" and w["currency"] == "NPR"
    )
    assert omnibus_npr["cached_balance"] == -100_000
    assert sum(w["cached_balance"] for w in all_wallets) == 0

    # Reject direct transfer out of SYSTEM_OMNIBUS.
    omnibus_xfer = await client.post(
        "/api/v1/transfers",
        headers=_idem(hdrs),
        json={
            "source_wallet_id": omnibus_npr["id"],
            "destination_wallet_id": npr_a["id"],
            "amount": 100,
        },
    )
    assert omnibus_xfer.status_code == 400

    # Transfer 35_000 from NPR A to NPR B.
    xfer = await client.post(
        "/api/v1/transfers",
        headers=_idem(hdrs),
        json={
            "source_wallet_id": npr_a["id"],
            "destination_wallet_id": npr_b["id"],
            "amount": 35_000,
            "reference": "XFER-1",
        },
    )
    assert xfer.status_code == 201, xfer.text
    assert (await client.get(f"/api/v1/wallets/{npr_a['id']}", headers=hdrs)).json()[
        "cached_balance"
    ] == 65_000
    assert (await client.get(f"/api/v1/wallets/{npr_b['id']}", headers=hdrs)).json()[
        "cached_balance"
    ] == 35_000

    # Reject overdraft, currency mismatch, and self-transfer.
    assert (
        await client.post(
            "/api/v1/transfers",
            headers=_idem(hdrs),
            json={
                "source_wallet_id": npr_a["id"],
                "destination_wallet_id": npr_b["id"],
                "amount": 999_999,
            },
        )
    ).status_code == 400
    assert (
        await client.post(
            "/api/v1/transfers",
            headers=_idem(hdrs),
            json={
                "source_wallet_id": npr_a["id"],
                "destination_wallet_id": usd_a["id"],
                "amount": 100,
            },
        )
    ).status_code == 400
    assert (
        await client.post(
            "/api/v1/transfers",
            headers=_idem(hdrs),
            json={
                "source_wallet_id": npr_a["id"],
                "destination_wallet_id": npr_a["id"],
                "amount": 100,
            },
        )
    ).status_code == 400

    # Payout 15_000 from NPR B back to omnibus.
    payout = await client.post(
        "/api/v1/payouts",
        headers=_idem(hdrs),
        json={"source_wallet_id": npr_b["id"], "amount": 15_000, "reference": "PAY-1"},
    )
    assert payout.status_code == 201, payout.text
    assert (
        await client.post(
            "/api/v1/payouts",
            headers=_idem(hdrs),
            json={"source_wallet_id": npr_b["id"], "amount": 50_000},
        )
    ).status_code == 400

    # Final global sum across all org wallets remains zero.
    all_wallets = (await client.get("/api/v1/wallets", headers=hdrs)).json()
    assert sum(w["cached_balance"] for w in all_wallets) == 0


async def test_escrow_hold_release_refund_rbac_and_tenant_isolation(
    async_client: tuple[httpx.AsyncClient, FakeRedis],
) -> None:
    client, _ = async_client
    owner1_token, org1_id = await _register_and_login(
        client,
        email="owner1@escrow.io",
        full_name="Owner One",
        organization_name="Escrow Org One",
    )
    owner2_token, org2_id = await _register_and_login(
        client,
        email="owner2@escrow.io",
        full_name="Owner Two",
        organization_name="Escrow Org Two",
    )
    support_token, _ = await _register_and_login(
        client,
        email="support@escrow.io",
        full_name="Support Agent",
    )
    auditor_token, _ = await _register_and_login(
        client,
        email="auditor@escrow.io",
        full_name="Audit User",
    )
    assert org1_id is not None and org2_id is not None

    # Add SUPPORT and AUDITOR to Org 1.
    for email, role in (("support@escrow.io", "SUPPORT"), ("auditor@escrow.io", "AUDITOR")):
        resp = await client.post(
            f"/api/v1/organizations/{org1_id}/members",
            headers={"Authorization": f"Bearer {owner1_token}"},
            json={"email": email, "role": role},
        )
        assert resp.status_code == 200

    h1 = _headers(owner1_token, org1_id)
    h2 = _headers(owner2_token, org2_id)
    h_support = _headers(support_token, org1_id)
    h_auditor = _headers(auditor_token, org1_id)

    buyer = (
        await client.post("/api/v1/wallets", headers=h1, json={"name": "Buyer", "currency": "USD"})
    ).json()
    seller = (
        await client.post("/api/v1/wallets", headers=h1, json={"name": "Seller", "currency": "USD"})
    ).json()
    org2_wallet = (
        await client.post(
            "/api/v1/wallets", headers=h2, json={"name": "Other Org", "currency": "USD"}
        )
    ).json()

    await client.post(
        "/api/v1/deposits",
        headers=_idem(h1),
        json={"destination_wallet_id": buyer["id"], "amount": 50_000},
    )

    # Cross-tenant isolation: Org 1 cannot view or transfer to Org 2 wallet.
    assert (await client.get(f"/api/v1/wallets/{org2_wallet['id']}", headers=h1)).status_code == 404
    assert (
        await client.post(
            "/api/v1/transfers",
            headers=_idem(h1),
            json={
                "source_wallet_id": buyer["id"],
                "destination_wallet_id": org2_wallet["id"],
                "amount": 100,
            },
        )
    ).status_code == 404

    # SUPPORT and AUDITOR cannot execute payouts.
    assert (
        await client.post(
            "/api/v1/payouts",
            headers=_idem(h_support),
            json={"source_wallet_id": buyer["id"], "amount": 100},
        )
    ).status_code == 403
    assert (
        await client.post(
            "/api/v1/payouts",
            headers=_idem(h_auditor),
            json={"source_wallet_id": buyer["id"], "amount": 100},
        )
    ).status_code == 403

    # Hold 20_000 in escrow and release to seller.
    hold1 = await client.post(
        "/api/v1/escrows",
        headers=h1,
        json={
            "source_wallet_id": buyer["id"],
            "destination_wallet_id": seller["id"],
            "amount": 20_000,
            "reference": "ESC-1",
        },
    )
    assert hold1.status_code == 201, hold1.text
    hold1_id = hold1.json()["id"]
    escrow_wallet_id = hold1.json()["escrow_wallet_id"]

    assert (await client.get(f"/api/v1/wallets/{escrow_wallet_id}", headers=h1)).json()[
        "cached_balance"
    ] == 20_000

    # SUPPORT cannot release an escrow hold.
    assert (
        await client.post(f"/api/v1/escrows/{hold1_id}/release", headers=h_support)
    ).status_code == 403

    rel = await client.post(f"/api/v1/escrows/{hold1_id}/release", headers=h1)
    assert rel.status_code == 200
    assert rel.json()["status"] == "RELEASED"

    # Second release or refund returns 409 Conflict.
    assert (
        await client.post(f"/api/v1/escrows/{hold1_id}/release", headers=h1)
    ).status_code == 409
    assert (
        await client.post(f"/api/v1/escrows/{hold1_id}/refund", headers=h_support)
    ).status_code == 409

    assert (await client.get(f"/api/v1/wallets/{seller['id']}", headers=h1)).json()[
        "cached_balance"
    ] == 20_000
    assert (await client.get(f"/api/v1/wallets/{escrow_wallet_id}", headers=h1)).json()[
        "cached_balance"
    ] == 0

    # Hold another 10_000 and let SUPPORT refund it back to buyer.
    hold2 = await client.post(
        "/api/v1/escrows",
        headers=h1,
        json={
            "source_wallet_id": buyer["id"],
            "destination_wallet_id": seller["id"],
            "amount": 10_000,
            "reference": "ESC-2",
        },
    )
    assert hold2.status_code == 201
    hold2_id = hold2.json()["id"]

    refund = await client.post(f"/api/v1/escrows/{hold2_id}/refund", headers=h_support)
    assert refund.status_code == 200
    assert refund.json()["status"] == "REFUNDED"
    assert (
        await client.post(f"/api/v1/escrows/{hold2_id}/refund", headers=h_support)
    ).status_code == 409

    assert (await client.get(f"/api/v1/wallets/{buyer['id']}", headers=h1)).json()[
        "cached_balance"
    ] == 30_000

    # Zero-sum invariant holds across all Org 1 wallets.
    org1_wallets = (await client.get("/api/v1/wallets", headers=h1)).json()
    assert sum(w["cached_balance"] for w in org1_wallets) == 0

    # Transaction listing and entry inspection work for AUDITOR.
    txns = (await client.get("/api/v1/transactions", headers=h_auditor)).json()
    assert len(txns) == 5  # 1 deposit + 2 holds + 1 release + 1 refund
    detail = (await client.get(f"/api/v1/transactions/{txns[0]['id']}", headers=h_auditor)).json()
    assert len(detail["entries"]) == 2
