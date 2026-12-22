from unittest.mock import AsyncMock

import httpx
import pytest

from app.core.config import Settings
from app.main import create_app


@pytest.mark.parametrize(
    ("db_ok", "redis_ok", "expected_code", "expected_status", "expected_checks"),
    [
        (True, True, 200, "ok", {"postgres": "ok", "redis": "ok"}),
        (False, True, 503, "degraded", {"postgres": "error", "redis": "ok"}),
        (True, False, 503, "degraded", {"postgres": "ok", "redis": "error"}),
        (False, False, 503, "degraded", {"postgres": "error", "redis": "error"}),
    ],
)
async def test_health_endpoint_reports_dependency_status(
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    db_ok: bool,
    redis_ok: bool,
    expected_code: int,
    expected_status: str,
    expected_checks: dict[str, str],
) -> None:
    monkeypatch.setattr(
        "app.api.routes.health.check_database_health",
        AsyncMock(return_value=db_ok),
    )
    monkeypatch.setattr(
        "app.api.routes.health.check_redis_health",
        AsyncMock(return_value=redis_ok),
    )

    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/health")

    assert response.status_code == expected_code
    assert response.json() == {
        "status": expected_status,
        "service": test_settings.app_name,
        "environment": test_settings.app_env,
        "checks": expected_checks,
    }
