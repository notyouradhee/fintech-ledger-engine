import math
import time
import uuid
from dataclasses import dataclass

from fastapi import Request
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import Response

from app.core.security import hash_api_key

RATE_LIMIT_PREFIX = "rl:"
EXEMPT_PATHS = frozenset({"/health", "/docs", "/redoc", "/openapi.json"})

# Atomic sliding-window log stored in a Redis sorted set (timestamp_ms scores).
SLIDING_WINDOW_LUA = """
local key = KEYS[1]
local now_ms = tonumber(ARGV[1])
local window_ms = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local member = ARGV[4]

redis.call("ZREMRANGEBYSCORE", key, "-inf", now_ms - window_ms)
local count = redis.call("ZCARD", key)

if count >= limit then
    local oldest = redis.call("ZRANGE", key, 0, 0, "WITHSCORES")
    local retry_after_ms = window_ms
    if #oldest >= 2 then
        local oldest_ms = tonumber(oldest[2])
        retry_after_ms = math.max(1, (oldest_ms + window_ms) - now_ms)
    end
    redis.call("PEXPIRE", key, window_ms)
    return {0, 0, retry_after_ms}
end

redis.call("ZADD", key, now_ms, member)
redis.call("PEXPIRE", key, window_ms)
local remaining = math.max(0, limit - (count + 1))
return {1, remaining, 0}
"""


@dataclass(frozen=True)
class RateLimitDecision:
    allowed: bool
    limit: int
    remaining: int
    retry_after_seconds: int


async def evaluate_sliding_window(
    redis_client: Redis,
    *,
    key: str,
    limit: int,
    window_seconds: int,
    now_ms: int | None = None,
) -> RateLimitDecision:
    current_ms = now_ms if now_ms is not None else int(time.time() * 1000)
    window_ms = window_seconds * 1000
    member = f"{current_ms}:{uuid.uuid4().hex}"

    allowed_raw, remaining_raw, retry_after_ms_raw = await redis_client.eval(
        SLIDING_WINDOW_LUA,
        1,
        key,
        current_ms,
        window_ms,
        limit,
        member,
    )
    allowed = bool(int(allowed_raw))
    remaining = max(0, int(remaining_raw))
    retry_after_seconds = (
        0 if allowed else max(1, math.ceil(int(retry_after_ms_raw) / 1000))
    )
    return RateLimitDecision(
        allowed=allowed,
        limit=limit,
        remaining=remaining,
        retry_after_seconds=retry_after_seconds,
    )


def build_rate_limit_key(request: Request) -> str:
    org_id = request.headers.get("X-Organization-Id")
    if org_id and org_id.strip():
        return f"{RATE_LIMIT_PREFIX}tenant:{org_id.strip().lower()}"

    api_key = request.headers.get("X-API-Key")
    if api_key and api_key.strip():
        key_digest = hash_api_key(api_key.strip())[:16]
        return f"{RATE_LIMIT_PREFIX}apikey:{key_digest}"

    host = request.client.host if request.client else "unknown"
    return f"{RATE_LIMIT_PREFIX}ip:{host}"


class SlidingWindowRateLimitMiddleware(BaseHTTPMiddleware):
    async def dispatch(
        self,
        request: Request,
        call_next: RequestResponseEndpoint,
    ) -> Response:
        if request.url.path in EXEMPT_PATHS:
            return await call_next(request)

        settings = getattr(request.app.state, "settings", None)
        redis_client: Redis | None = getattr(request.app.state, "redis_client", None)
        if settings is None or redis_client is None or not settings.rate_limit_enabled:
            return await call_next(request)

        key = build_rate_limit_key(request)
        decision = await evaluate_sliding_window(
            redis_client,
            key=key,
            limit=settings.rate_limit_requests,
            window_seconds=settings.rate_limit_window_seconds,
        )
        if not decision.allowed:
            return JSONResponse(
                status_code=429,
                content={"detail": "Rate limit exceeded. Please retry later."},
                headers={
                    "Retry-After": str(decision.retry_after_seconds),
                    "X-RateLimit-Limit": str(decision.limit),
                    "X-RateLimit-Remaining": "0",
                },
            )

        response = await call_next(request)
        response.headers["X-RateLimit-Limit"] = str(decision.limit)
        response.headers["X-RateLimit-Remaining"] = str(decision.remaining)
        return response
