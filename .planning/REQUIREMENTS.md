# Requirements: Multi-Tenant FinTech Escrow, Double-Entry Ledger & IAM Engine

**Defined:** 2026-10-28
**Core Value:** Mathematically provable financial integrity under high concurrency: every monetary movement is recorded as balanced, immutable double-entry ledger rows (`SUM(debits) == SUM(credits)`) inside deadlock-free ACID transactions with strict idempotency and tenant isolation.

## v1 Requirements

Requirements for initial release. Each maps to the locked 6-phase roadmap.

### Infrastructure & Core Setup

- [x] **INFRA-01**: Project initializes with clean modular layout (`app/api`, `app/core`, `app/models`, `app/schemas`, `app/services`, `tests/`) and `requirements.txt` for Python 3.11+
- [x] **INFRA-02**: `app/core/config.py` validates environment settings via `pydantic-settings` (PostgreSQL 16 DSN, Redis 7 URL, JWT secrets, rate-limit parameters)
- [x] **INFRA-03**: `app/core/database.py` configures SQLAlchemy 2.0 `asyncpg` engine, session factory (`READ COMMITTED` default), and Redis 7 async client
- [ ] **INFRA-04**: `Dockerfile` (running as non-root user) and `docker-compose.yml` orchestrate FastAPI, PostgreSQL 16, and Redis 7 (`noeviction` policy) *(files implemented and statically validated; pending live `docker compose up --build` smoke test on a Docker-enabled host)*
- [x] **INFRA-05**: `app/main.py` exposes `/health` liveness/readiness probe verifying active PostgreSQL and Redis connectivity
- [x] **INFRA-06**: Baseline async Pytest suite validates environment configuration constraints and `/health` probe behavior

### Multi-Tenant IAM, RBAC & Session Revocation

- [x] **IAM-01**: Alembic migrations initialize and manage `Organization`, `User`, `Membership`, and `AuditLog` schemas *(offline Postgres DDL verified; pending live Postgres run)*
- [x] **IAM-02**: User authentication hashes passwords using `Argon2id` (`argon2-cffi`) and issues `PyJWT` access and refresh tokens with unique `jti` claims
- [x] **IAM-03**: Token refresh endpoint rotates refresh tokens and revokes used/logged-out token `jti`s in a Redis 7 `noeviction` blocklist
- [x] **IAM-04**: Organizations can provision, revoke, and authenticate via SHA-256 hashed API keys carrying an explicit RBAC `role`, `key_prefix`, `expires_at`, and `revoked_at` scoped to their workspace
- [x] **IAM-05**: FastAPI dependencies strictly scope all queries by `organization_id` and enforce four RBAC roles (`OWNER`, `FINANCE_ADMIN`, `AUDITOR` read-only, `SUPPORT`)
- [x] **IAM-06**: Sensitive IAM and administrative mutations append immutable records to `audit_logs`, enforced at the database level by a PostgreSQL `BEFORE UPDATE OR DELETE` trigger *(trigger DDL verified offline; pending live Postgres run)*

### Append-Only Double-Entry Ledger & ACID Transfer Engine

- [x] **LEDGER-01**: `Wallet`, `Transaction`, and `LedgerEntry` models store monetary amounts in `BIGINT` minor units scoped by ISO 4217 `currency` (`NPR`, `INR`, `KRW`, `USD`, etc.), with `wallet_type` (`USER`, `ESCROW`, `SYSTEM_OMNIBUS`) and `CHECK (wallet_type = 'SYSTEM_OMNIBUS' OR cached_balance >= 0)` *(DDL verified offline; pending live Postgres run)*
- [x] **LEDGER-02**: `ledger_entries` enforces SQL `CHECK (amount > 0)` and database-level append-only immutability via a PostgreSQL `BEFORE UPDATE OR DELETE` trigger *(trigger DDL verified offline; pending live Postgres run)*
- [x] **LEDGER-03**: Every transfer writes matched `DEBIT` and `CREDIT` rows summing to `0` and updates `wallets.cached_balance` atomically in the same ACID transaction
- [x] **LEDGER-04**: Transfer engine acquires deterministic row-level locks (`SELECT ... FOR UPDATE` ordered by `wallet_id` ASC) under `READ COMMITTED` isolation to guarantee deadlock freedom *(compiled Postgres SQL verified; live contention test in Phase 5)*
- [x] **LEDGER-05**: `/deposits` and `/payouts` endpoints book balanced double-entry rows against per-currency `SYSTEM_OMNIBUS` contra accounts, and escrow hold/release/refund workflows move funds through dedicated `ESCROW` wallets

### Idempotency Middleware & Sliding-Window Rate Limiter

- [x] **IDEM-01**: Mutation endpoints (`/transfers`, `/deposits`, `/payouts`) require an `Idempotency-Key` header and reject missing keys with HTTP `400`/`422`
- [x] **IDEM-02**: Idempotency service acquires an atomic Redis `SET NX EX` lock for in-flight keys (returning `409 Conflict` on concurrent duplicates), stores a SHA-256 `request_hash` to reject payload mismatches (`409`/`422`), and commits `idempotency_records` in the same PostgreSQL ACID transaction as the ledger entries for exact deterministic replay *(DDL verified offline; live Postgres/Redis concurrency race in Phase 5)*
- [x] **RATE-01**: Redis 7 Lua-script sliding-window rate limiter enforces per-tenant/IP/user request quotas and returns HTTP `429 Too Many Requests` with `Retry-After` headers *(verified via simulated Lua eval; live Redis run pending Docker/Redis)*

### Automated Reconciliation & Concurrency Stress Tests

- [x] **RECON-01**: Background reconciliation worker/service verifies `SUM(debits) == SUM(credits)` globally and per currency, plus `wallets.cached_balance == net(ledger_entries)` across all wallets
- [x] **TEST-01**: Async Pytest concurrency suite fires 50 simultaneous transfers across overlapping wallets to prove zero deadlocks, zero race conditions, and exact balance integrity *(supports live Postgres 16 via `TEST_DATABASE_URL`)*
- [x] **TEST-02**: Async Pytest idempotency race suite fires concurrent requests with identical `Idempotency-Key` headers to verify single execution and deterministic replay

### Swagger Polish, Locust Benchmark & Architecture README

- [ ] **DOCS-01**: FastAPI OpenAPI/Swagger documentation includes rich request/response schemas, error models, authentication security schemes, and `Idempotency-Key` header specs
- [ ] **BENCH-01**: Locust load testing suite (`locustfile.py`) benchmarks high-throughput `/transfers`, `/deposits`, and `/payouts` under concurrent virtual users
- [ ] **DOCS-02**: Comprehensive `README.md` documents system architecture, the 5 engineering invariants, ERD/data flow diagrams, setup instructions, and benchmark metrics

## v2 Requirements

Deferred to future release. Tracked but not in current roadmap.

### Cross-Currency FX & Webhooks

- **FX-01**: Cross-currency liquidity pools and automated FX conversion between multi-currency wallets (e.g., `USD` to `NPR`)
- **HOOK-01**: Outbound HMAC-signed webhook delivery worker with exponential backoff for transaction settlement events

## Out of Scope

Explicitly excluded. Documented to prevent scope creep.

| Feature | Reason |
|---------|--------|
| Mutable balance-only columns without ledger entries | Violates Engineering Invariant 1 (Zero Mutable-Only Balance Columns) |
| Floating-point (`FLOAT` / `REAL`) currency columns | Causes IEEE 754 precision loss; `BIGINT` minor units enforced |
| Third-party live bank wire / card rail integrations | External rails simulated via omnibus contra accounts to keep core engine self-contained |
| Frontend web/mobile application | Backend API engine focused on ledger, concurrency, and IAM architecture |

## Traceability

Which phases cover which requirements. Updated during roadmap creation.

| Requirement | Phase | Status |
|-------------|-------|--------|
| INFRA-01 | Phase 1 | Complete |
| INFRA-02 | Phase 1 | Complete |
| INFRA-03 | Phase 1 | Complete |
| INFRA-04 | Phase 1 | Pending live Docker smoke test |
| INFRA-05 | Phase 1 | Complete |
| INFRA-06 | Phase 1 | Complete |
| IAM-01 | Phase 2 | Complete (DDL verified offline) |
| IAM-02 | Phase 2 | Complete |
| IAM-03 | Phase 2 | Complete |
| IAM-04 | Phase 2 | Complete |
| IAM-05 | Phase 2 | Complete |
| IAM-06 | Phase 2 | Complete (trigger DDL verified offline) |
| LEDGER-01 | Phase 3 | Complete (DDL verified offline) |
| LEDGER-02 | Phase 3 | Complete (trigger DDL verified offline) |
| LEDGER-03 | Phase 3 | Complete |
| LEDGER-04 | Phase 3 | Complete (SQL verified; live stress in Phase 5) |
| LEDGER-05 | Phase 3 | Complete |
| IDEM-01 | Phase 4 | Complete |
| IDEM-02 | Phase 4 | Complete (DDL verified offline) |
| RATE-01 | Phase 4 | Complete (live Redis check pending) |
| RECON-01 | Phase 5 | Complete |
| TEST-01 | Phase 5 | Complete |
| TEST-02 | Phase 5 | Complete |
| DOCS-01 | Phase 6 | Pending |
| BENCH-01 | Phase 6 | Pending |
| DOCS-02 | Phase 6 | Pending |

**Coverage:**
- v1 requirements: 26 total
- Mapped to phases: 26
- Unmapped: 0 ✓

---
*Requirements defined: 2026-10-28*
*Last updated: 2026-12-23 after architecture refinement*
