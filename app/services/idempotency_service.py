import hashlib
import json
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import Header
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.exceptions import ConflictError, DomainValidationError
from app.models.idempotency import IdempotencyRecord

IDEMPOTENCY_LOCK_PREFIX = "idem:lock:"

# Release the lock only if our request still owns it, preventing a slow worker
# from deleting a newer caller's lock after TTL expiry.
IDEMPOTENCY_UNLOCK_LUA = """
if redis.call("GET", KEYS[1]) == ARGV[1] then
    return redis.call("DEL", KEYS[1])
else
    return 0
end
"""


def require_idempotency_key(
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> str:
    if idempotency_key is None or not idempotency_key.strip():
        raise DomainValidationError("Idempotency-Key header is required.")
    normalized = idempotency_key.strip()
    if len(normalized) > 128:
        raise DomainValidationError("Idempotency-Key must be at most 128 characters.")
    return normalized


def compute_request_hash(method: str, path: str, payload: dict[str, Any]) -> str:
    canonical = json.dumps(
        {"method": method.upper(), "path": path, "body": payload},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def _find_existing_record(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    idempotency_key: str,
    request_hash: str,
) -> JSONResponse | None:
    record = await db.scalar(
        select(IdempotencyRecord).where(
            IdempotencyRecord.organization_id == organization_id,
            IdempotencyRecord.idempotency_key == idempotency_key,
        )
    )
    if record is None:
        return None
    if record.request_hash != request_hash:
        raise ConflictError(
            "Idempotency-Key was already used with a different request payload."
        )
    return JSONResponse(
        status_code=record.response_status_code,
        content=record.response_body,
        headers={"Idempotency-Replayed": "true"},
    )


async def execute_idempotent(
    *,
    db: AsyncSession,
    redis_client: Redis,
    settings: Settings,
    organization_id: uuid.UUID,
    idempotency_key: str,
    method: str,
    path: str,
    payload: dict[str, Any],
    status_code: int,
    operation: Callable[[], Awaitable[BaseModel]],
) -> JSONResponse:
    request_hash = compute_request_hash(method, path, payload)

    replay = await _find_existing_record(
        db,
        organization_id=organization_id,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
    )
    if replay is not None:
        return replay

    lock_key = f"{IDEMPOTENCY_LOCK_PREFIX}{organization_id}:{idempotency_key}"
    lock_token = str(uuid.uuid4())
    acquired = await redis_client.set(
        lock_key,
        lock_token,
        ex=settings.idempotency_lock_ttl_seconds,
        nx=True,
    )
    if not acquired:
        # Handle the window where the previous holder committed just before our lock check.
        replay = await _find_existing_record(
            db,
            organization_id=organization_id,
            idempotency_key=idempotency_key,
            request_hash=request_hash,
        )
        if replay is not None:
            return replay
        raise ConflictError("A request with this Idempotency-Key is currently in progress.")

    try:
        replay = await _find_existing_record(
            db,
            organization_id=organization_id,
            idempotency_key=idempotency_key,
            request_hash=request_hash,
        )
        if replay is not None:
            return replay

        try:
            result_model = await operation()
            response_body = result_model.model_dump(mode="json")

            record = IdempotencyRecord(
                organization_id=organization_id,
                idempotency_key=idempotency_key,
                method=method.upper(),
                path=path,
                request_hash=request_hash,
                response_status_code=status_code,
                response_body=response_body,
                expires_at=datetime.now(timezone.utc)
                + timedelta(hours=settings.idempotency_record_ttl_hours),
            )
            db.add(record)
            await db.commit()
        except IntegrityError:
            await db.rollback()
            replay = await _find_existing_record(
                db,
                organization_id=organization_id,
                idempotency_key=idempotency_key,
                request_hash=request_hash,
            )
            if replay is not None:
                return replay
            raise
        except Exception:
            await db.rollback()
            raise

        return JSONResponse(
            status_code=status_code,
            content=response_body,
            headers={"Idempotency-Replayed": "false"},
        )
    finally:
        await redis_client.eval(IDEMPOTENCY_UNLOCK_LUA, 1, lock_key, lock_token)
