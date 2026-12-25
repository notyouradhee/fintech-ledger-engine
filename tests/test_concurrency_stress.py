import asyncio
import os
import uuid
from collections.abc import AsyncGenerator
from pathlib import Path

import httpx
import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import Settings
from app.main import create_app
from app.models import Base
from app.workers.reconciliation_worker import run_reconciliation_cycle
from tests.conftest import FakeRedis


@pytest.fixture
async def stress_env(
    tmp_path: Path,
) -> AsyncGenerator[tuple[httpx.AsyncClient, async_sessionmaker[AsyncSession]], None]:
    test_db_url = os.getenv("TEST_DATABASE_URL")
    if test_db_url:
        engine = create_async_engine(
            test_db_url,
            isolation_level="READ COMMITTED",
            pool_size=20,
            max_overflow=40,
            pool_pre_ping=True,
        )
    else:
        db_file = tmp_path / "stress.db"
        engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}", future=True)

        @event.listens_for(engine.sync_engine, "connect")
        def _configure_sqlite(dbapi_conn, _connection_record) -> None:
            dbapi_conn.isolation_level = None
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA busy_timeout=30000")
            cursor.close()

        @event.listens_for(engine.sync_engine, "begin")
        def _emit_begin_immediate(conn) -> None:
            conn.exec_driver_sql("BEGIN IMMEDIATE")

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )
    fake_redis = FakeRedis()
    settings = Settings(
        _env_file=None,
        app_name="Concurrency Stress Test",
        app_env="test",
        database_url=test_db_url
        or "postgresql+asyncpg://ledger:ledger_test@localhost:5432/ledger_test",
        redis_url="redis://localhost:6379/1",
        jwt_secret_key="test-only-secret-key-at-least-32-characters-long",
        rate_limit_enabled=False,
    )

    app = create_app(settings)
    app.state.settings = settings
    app.state.db_engine = engine
    app.state.session_factory = session_factory
    app.state.redis_client = fake_redis

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client, session_factory

    await fake_redis.aclose()
    await engine.dispose()


async def _bootstrap_org_and_wallets(
    client: httpx.AsyncClient,
    *,
    email: str,
    org_name: str,
    names: tuple[str, ...],
) -> tuple[str, str, dict[str, str]]:
    reg = await client.post(
        "/api/v1/auth/register",
        json={
            "email": email,
            "password": "StrongPassword!123",
            "full_name": "Stress Tester",
            "organization_name": org_name,
        },
    )
    assert reg.status_code == 201, reg.text
    org_id = reg.json()["organization"]["id"]

    login = await client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": "StrongPassword!123"},
    )
    assert login.status_code == 200, login.text
    token = login.json()["access_token"]

    base_headers = {"Authorization": f"Bearer {token}", "X-Organization-Id": org_id}
    wallet_ids: dict[str, str] = {}
    for name in names:
        resp = await client.post(
            "/api/v1/wallets",
            headers=base_headers,
            json={"name": name, "currency": "USD"},
        )
        assert resp.status_code == 201, resp.text
        wallet_ids[name] = resp.json()["id"]

    return token, org_id, wallet_ids


def _hdrs(token: str, org_id: str, key: str | None = None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}", "X-Organization-Id": org_id}
    if key is not None:
        headers["Idempotency-Key"] = key
    return headers


async def test_50_simultaneous_overlapping_transfers_remain_consistent(
    stress_env: tuple[httpx.AsyncClient, async_sessionmaker[AsyncSession]],
) -> None:
    client, session_factory = stress_env
    token, org_id, wallets = await _bootstrap_org_and_wallets(
        client,
        email="stress50@ledger.io",
        org_name="Stress 50",
        names=("Wallet A", "Wallet B", "Wallet C"),
    )

    for target in ("Wallet A", "Wallet B"):
        dep = await client.post(
            "/api/v1/deposits",
            headers=_hdrs(token, org_id, f"seed-{target}"),
            json={"destination_wallet_id": wallets[target], "amount": 100_000},
        )
        assert dep.status_code == 201, dep.text

    # 20 x (A -> B), 15 x (B -> A), 15 x (A -> C) at 1_000 each.
    transfer_plan = (
        [("Wallet A", "Wallet B")] * 20
        + [("Wallet B", "Wallet A")] * 15
        + [("Wallet A", "Wallet C")] * 15
    )
    assert len(transfer_plan) == 50

    async def _send(idx: int, src: str, dst: str) -> httpx.Response:
        return await client.post(
            "/api/v1/transfers",
            headers=_hdrs(token, org_id, f"concurrent-{idx}"),
            json={
                "source_wallet_id": wallets[src],
                "destination_wallet_id": wallets[dst],
                "amount": 1_000,
            },
        )

    responses = await asyncio.gather(
        *[_send(i, src, dst) for i, (src, dst) in enumerate(transfer_plan)]
    )
    assert all(r.status_code == 201 for r in responses), [r.text for r in responses if r.status_code != 201]

    all_wallets = (await client.get("/api/v1/wallets", headers=_hdrs(token, org_id))).json()
    by_name = {w["name"]: w["cached_balance"] for w in all_wallets}

    assert by_name["Wallet A"] == 80_000   # 100k - 20k + 15k - 15k
    assert by_name["Wallet B"] == 105_000  # 100k + 20k - 15k
    assert by_name["Wallet C"] == 15_000   # 0 + 15k
    assert by_name["System Omnibus (USD)"] == -200_000
    assert sum(by_name.values()) == 0

    report = await run_reconciliation_cycle(session_factory)
    assert report.is_balanced is True
    assert report.wallet_discrepancies == []
    assert report.entries_checked == 104  # 2 deposits + 50 transfers => 52 * 2 entries


async def test_concurrent_overdraft_contention_allows_exact_balance_only(
    stress_env: tuple[httpx.AsyncClient, async_sessionmaker[AsyncSession]],
) -> None:
    client, session_factory = stress_env
    token, org_id, wallets = await _bootstrap_org_and_wallets(
        client,
        email="overdraft@ledger.io",
        org_name="Overdraft Stress",
        names=("Wallet A", "Wallet B"),
    )
    dep = await client.post(
        "/api/v1/deposits",
        headers=_hdrs(token, org_id, "seed-overdraft"),
        json={"destination_wallet_id": wallets["Wallet A"], "amount": 5_000},
    )
    assert dep.status_code == 201

    responses = await asyncio.gather(
        *[
            client.post(
                "/api/v1/transfers",
                headers=_hdrs(token, org_id, f"race-overdraft-{i}"),
                json={
                    "source_wallet_id": wallets["Wallet A"],
                    "destination_wallet_id": wallets["Wallet B"],
                    "amount": 1_000,
                },
            )
            for i in range(20)
        ]
    )
    status_codes = [r.status_code for r in responses]
    assert status_codes.count(201) == 5, status_codes
    assert status_codes.count(400) == 15, status_codes

    all_wallets = (await client.get("/api/v1/wallets", headers=_hdrs(token, org_id))).json()
    by_name = {w["name"]: w["cached_balance"] for w in all_wallets}
    assert by_name["Wallet A"] == 0
    assert by_name["Wallet B"] == 5_000

    report = await run_reconciliation_cycle(session_factory)
    assert report.is_balanced is True
    assert report.wallet_discrepancies == []


async def test_20_concurrent_duplicate_idempotency_keys_execute_once(
    stress_env: tuple[httpx.AsyncClient, async_sessionmaker[AsyncSession]],
) -> None:
    client, session_factory = stress_env
    token, org_id, wallets = await _bootstrap_org_and_wallets(
        client,
        email="idemrace@ledger.io",
        org_name="Idempotency Race",
        names=("Wallet A", "Wallet B"),
    )
    dep = await client.post(
        "/api/v1/deposits",
        headers=_hdrs(token, org_id, "seed-idem"),
        json={"destination_wallet_id": wallets["Wallet A"], "amount": 50_000},
    )
    assert dep.status_code == 201

    shared_key = f"shared-{uuid.uuid4()}"
    payload = {
        "source_wallet_id": wallets["Wallet A"],
        "destination_wallet_id": wallets["Wallet B"],
        "amount": 5_000,
    }
    responses = await asyncio.gather(
        *[
            client.post(
                "/api/v1/transfers",
                headers=_hdrs(token, org_id, shared_key),
                json=payload,
            )
            for _ in range(20)
        ]
    )

    assert all(r.status_code in (201, 409) for r in responses), [
        (r.status_code, r.text) for r in responses
    ]
    created_responses = [r for r in responses if r.status_code == 201]
    assert len(created_responses) >= 1
    assert any(r.headers.get("Idempotency-Replayed") == "false" for r in created_responses)

    txn_ids = {r.json()["id"] for r in created_responses}
    assert len(txn_ids) == 1
    committed_txn_id = next(iter(txn_ids))

    # Exactly one transfer executed.
    all_wallets = (await client.get("/api/v1/wallets", headers=_hdrs(token, org_id))).json()
    by_name = {w["name"]: w["cached_balance"] for w in all_wallets}
    assert by_name["Wallet A"] == 45_000
    assert by_name["Wallet B"] == 5_000

    # Follow-up retry deterministically replays the exact committed transaction.
    replay = await client.post(
        "/api/v1/transfers",
        headers=_hdrs(token, org_id, shared_key),
        json=payload,
    )
    assert replay.status_code == 201
    assert replay.headers["Idempotency-Replayed"] == "true"
    assert replay.json()["id"] == committed_txn_id

    report = await run_reconciliation_cycle(session_factory)
    assert report.is_balanced is True
    assert report.wallet_discrepancies == []
