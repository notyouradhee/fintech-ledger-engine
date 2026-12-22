from typing import Literal

from pydantic import BaseModel

DependencyStatus = Literal["ok", "error"]


class HealthChecks(BaseModel):
    postgres: DependencyStatus
    redis: DependencyStatus


class HealthResponse(BaseModel):
    status: Literal["ok", "degraded"]
    service: str
    environment: str
    checks: HealthChecks
