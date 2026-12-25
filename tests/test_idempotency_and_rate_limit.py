from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import Settings
from app.core.rate_limiter import SLIDING_WINDOW_LUA
from app.main import create_app
from app.models import Base
from app.services.idempotency_service import IDEMPOTENCY_LOCK_PREFIX
from tests.conftest import FakeRedis


async def _register_and_login(
    client: httpx.AsyncClient,
    *,
    email: str,
    full_name: str,
    organization_name: str,
) -> tuple[str, str]:
    reg = await client.post(
        "/api/v1/auth/register",
        json={
            "email": email,
            "password": "StrongPassword!123",
            "full_name": full_name,
            "organization_name": organization_name,
        },
    )
    assert reg.status_code == 201, reg.text
    org_id = reg.json()["organization"]["id"]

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


async def test_idempotency_header_required_on_mutations(
    async_client: tuple[httpx.AsyncClient, FakeRedis],
) -> None:
    client, _ = async_client
    token, org_id = await _register_and_login(
        client, email="idem@acme.io", full_name="Idem Owner", organization_name="Idem Org"
    )
    w1 = (
        await client.post(
            "/api/v1/wallets", headers=_hdrs(token, org_id), json={"name": "W1", "currency": "USD"}
        )
    ).json()
    w2 = (
        await client.post(
            "/api/v1/wallets", headers=_hdrs(token, org_id), json={"name": "W2", "currency": "USD"}
        )
    ).json()

    for path, body in (
        ("/api/v1/deposits", {"destination_wallet_id": w1["id"], "amount": 1000}),
        (
            "/api/v1/transfers",
            {"source_wallet_id": w1["id"], "destination_wallet_id": w2["id"], "amount": 500},
        ),
        ("/api/v1/payouts", {"source_wallet_id": w1["id"], "amount": 500}),
    ):
        missing = await client.post(path, headers=_hdrs(token, org_id), json=body)
        assert missing.status_code == 400, f"Expected 400 on {path}, got {missing.status_code}"

        blank = await client.post(path, headers=_hdrs(token, org_id, key="   "), json=body)
        assert blank.status_code == 400


async def test_idempotency_replay_payload_mismatch_lock_contention_and_failure_recovery(
    async_client: tuple[httpx.AsyncClient, FakeRedis],
) -> None:
    client, fake_redis = async_client
    token1, org1_id = await _register_and_login(
        client, email="org1@idem.io", full_name="Owner One", organization_name="Idem One"
    )
    token2, org2_id = await _register_and_login(
        client, email="org2@idem.io", full_name="Owner Two", organization_name="Idem Two"
    )

    w1 = (
        await client.post(
            "/api/v1/wallets",
            headers=_hdrs(token1, org1_id),
            json={"name": "Main", "currency": "NPR"},
        )
    ).json()
    w2 = (
        await client.post(
            "/api/v1/wallets",
            headers=_hdrs(token1, org1_id),
            json={"name": "Peer", "currency": "NPR"},
        )
    ).json()
    org2_w = (
        await client.post(
            "/api/v1/wallets",
            headers=_hdrs(token2, org2_id),
            json={"name": "Org2 Main", "currency": "NPR"},
        )
    ).json()

    # Deposit replay returns identical response and executes once.
    dep_payload = {"destination_wallet_id": w1["id"], "amount": 10_000, "reference": "DEP-IDEM"}
    dep_1 = await client.post(
        "/api/v1/deposits", headers=_hdrs(token1, org1_id, "dep-key-1"), json=dep_payload
    )
    assert dep_1.status_code == 201, dep_1.text
    assert dep_1.headers["Idempotency-Replayed"] == "false"

    dep_2 = await client.post(
        "/api/v1/deposits", headers=_hdrs(token1, org1_id, "dep-key-1"), json=dep_payload
    )
    assert dep_2.status_code == 201
    assert dep_2.headers["Idempotency-Replayed"] == "true"
    assert dep_2.json()["id"] == dep_1.json()["id"]

    # Balance reflects only a single deposit.
    assert (
        await client.get(f"/api/v1/wallets/{w1['id']}", headers=_hdrs(token1, org1_id))
    ).json()["cached_balance"] == 10_000

    # Reusing same key with a different payload returns 409 Conflict.
    mismatch = await client.post(
        "/api/v1/deposits",
        headers=_hdrs(token1, org1_id, "dep-key-1"),
        json={"destination_wallet_id": w1["id"], "amount": 99_999},
    )
    assert mismatch.status_code == 409

    # Cross-tenant isolation: Org 2 can reuse "dep-key-1" independently.
    org2_dep = await client.post(
        "/api/v1/deposits",
        headers=_hdrs(token2, org2_id, "dep-key-1"),
        json={"destination_wallet_id": org2_w["id"], "amount": 5_000},
    )
    assert org2_dep.status_code == 201
    assert org2_dep.headers["Idempotency-Replayed"] == "false"

    # In-flight Redis lock returns 409 Conflict.
    in_flight_key = f"{IDEMPOTENCY_LOCK_PREFIX}{org1_id}:xfer-busy"
    await fake_redis.set(in_flight_key, "other-worker-token", ex=30, nx=True)
    busy_resp = await client.post(
        "/api/v1/transfers",
        headers=_hdrs(token1, org1_id, "xfer-busy"),
        json={"source_wallet_id": w1["id"], "destination_wallet_id": w2["id"], "amount": 1_000},
    )
    assert busy_resp.status_code == 409
    await fake_redis.delete(in_flight_key)

    # Failed business validation (overdraft) does not poison the key or leak the lock.
    fail_resp = await client.post(
        "/api/v1/transfers",
        headers=_hdrs(token1, org1_id, "xfer-retry"),
        json={"source_wallet_id": w1["id"], "destination_wallet_id": w2["id"], "amount": 20_000},
    )
    assert fail_resp.status_code == 400
    assert await fake_redis.exists(f"{IDEMPOTENCY_LOCK_PREFIX}{org1_id}:xfer-retry") == 0

    # Fund w1 and retry the exact same key; now it succeeds.
    await client.post(
        "/api/v1/deposits",
        headers=_hdrs(token1, org1_id, "dep-topup"),
        json={"destination_wallet_id": w1["id"], "amount": 20_000},
    )
    retry_ok = await client.post(
        "/api/v1/transfers",
        headers=_hdrs(token1, org1_id, "xfer-retry"),
        json={"source_wallet_id": w1["id"], "destination_wallet_id": w2["id"], "amount": 20_000},
    )
    assert retry_ok.status_code == 201
    assert retry_ok.headers["Idempotency-Replayed"] == "false"

    # Replaying the payout key is also idempotent.
    payout_body = {"source_wallet_id": w2["id"], "amount": 5_000}
    p1 = await client.post(
        "/api/v1/payouts", headers=_hdrs(token1, org1_id, "pay-1"), json=payout_body
    )
    p2 = await client.post(
        "/api/v1/payouts", headers=_hdrs(token1, org1_id, "pay-1"), json=payout_body
    )
    assert p1.status_code == p2.status_code == 201
    assert p2.headers["Idempotency-Replayed"] == "true"
    assert p1.json()["id"] == p2.json()["id"]
    assert (
        await client.get(f"/api/v1/wallets/{w2['id']}", headers=_hdrs(token1, org1_id))
    ).json()["cached_balance"] == 15_000


def test_sliding_window_lua_script_contains_atomic_sorted_set_ops() -> None:
    for op in ("ZREMRANGEBYSCORE", "ZCARD", "ZRANGE", "ZADD", "PEXPIRE"):
        assert op in SLIDING_WINDOW_LUA


async def test_sliding_window_rate_limiter_enforces_quotas_and_exempts_health(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    limited_settings = Settings(
        _env_file=None,
        app_name="Rate Limited Ledger Test",
        app_env="test",
        database_url="postgresql+asyncpg://ledger:ledger_test@localhost:5432/ledger_test",
        redis_url="redis://localhost:6379/1",
        jwt_secret_key="test-only-secret-key-at-least-32-characters-long",
        rate_limit_enabled=True,
        rate_limit_requests=3,
        rate_limit_window_seconds=2,
    )
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(
        bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )
    fake_redis = FakeRedis()

    monkeypatch.setattr(
        "app.api.routes.health.check_database_health", AsyncMock(return_value=True)
    )
    monkeypatch.setattr("app.api.routes.health.check_redis_health", AsyncMock(return_value=True))

    app = create_app(limited_settings)
    app.state.settings = limited_settings
    app.state.db_engine = engine
    app.state.session_factory = session_factory
    app.state.redis_client = fake_redis

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # Requests 1..3 for tenant A succeed with decrementing remaining quota.
        tenant_a = {"X-Organization-Id": "org-a"}
        for expected_remaining in ("2", "1", "0"):
            resp = await client.get("/api/v1/auth/me", headers=tenant_a)
            assert resp.status_code == 401  # unauthenticated, still counted by middleware
            assert resp.headers["X-RateLimit-Limit"] == "3"
            assert resp.headers["X-RateLimit-Remaining"] == expected_remaining

        # Request 4 for tenant A is throttled with 429 and Retry-After.
        blocked = await client.get("/api/v1/auth/me", headers=tenant_a)
        assert blocked.status_code == 429
        assert blocked.headers["X-RateLimit-Limit"] == "3"
        assert blocked.headers["X-RateLimit-Remaining"] == "0"
        assert int(blocked.headers["Retry-After"]) >= 1

        # Tenant B maintains its own independent quota.
        tenant_b = {"X-Organization-Id": "org-b"}
        other_resp = await client.get("/api/v1/auth/me", headers=tenant_b)
        assert other_resp.status_code == 401
        assert other_resp.headers["X-RateLimit-Remaining"] == "2"

        # /health is exempt from rate limiting even after exhausting tenant A's quota.
        health_resp = await client.get("/health", headers=tenant_a)
        assert health_resp.status_code == 200

    await fake_redis.aclose()
    await engine.dispose()
