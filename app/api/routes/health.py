import asyncio

from fastapi import APIRouter, Request, status
from fastapi.responses import JSONResponse

from app.core.database import check_database_health, check_redis_health
from app.schemas.health import HealthChecks, HealthResponse

router = APIRouter(tags=["Health"])


@router.get(
    "/health",
    response_model=HealthResponse,
    responses={
        status.HTTP_503_SERVICE_UNAVAILABLE: {
            "model": HealthResponse,
            "description": "One or more backing dependencies are unavailable.",
        }
    },
    summary="Liveness and readiness probe",
)
async def health_check(request: Request) -> JSONResponse:
    db_ok, redis_ok = await asyncio.gather(
        check_database_health(request.app.state.db_engine),
        check_redis_health(request.app.state.redis_client),
    )

    overall_status = "ok" if (db_ok and redis_ok) else "degraded"
    http_status = status.HTTP_200_OK if overall_status == "ok" else status.HTTP_503_SERVICE_UNAVAILABLE

    payload = HealthResponse(
        status=overall_status,
        service=request.app.state.settings.app_name,
        environment=request.app.state.settings.app_env,
        checks=HealthChecks(
            postgres="ok" if db_ok else "error",
            redis="ok" if redis_ok else "error",
        ),
    )
    return JSONResponse(status_code=http_status, content=payload.model_dump())
