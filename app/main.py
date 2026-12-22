from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.routes.health import router as health_router
from app.core.config import Settings, get_settings
from app.core.database import (
    create_db_engine,
    create_redis_client,
    create_session_factory,
)


def create_app(settings: Settings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
        resolved_settings = settings or get_settings()
        db_engine = create_db_engine(resolved_settings)
        session_factory = create_session_factory(db_engine)
        redis_client = create_redis_client(resolved_settings)

        app.state.settings = resolved_settings
        app.state.db_engine = db_engine
        app.state.session_factory = session_factory
        app.state.redis_client = redis_client

        try:
            yield
        finally:
            await redis_client.aclose()
            await db_engine.dispose()

    app = FastAPI(
        title=settings.app_name if settings else "FinTech Ledger Engine",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.include_router(health_router)
    return app


app = create_app()
