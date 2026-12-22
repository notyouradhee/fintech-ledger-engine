import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.core.database import create_db_engine

VALID_DB_URL = "postgresql+asyncpg://ledger:ledger_test@localhost:5432/ledger_test"
VALID_REDIS_URL = "redis://localhost:6379/0"
VALID_JWT_SECRET = "a-very-strong-jwt-secret-key-with-32-plus-chars"


def test_valid_settings_load_and_mask_secret(test_settings: Settings) -> None:
    assert test_settings.app_env == "test"
    assert test_settings.database_url.scheme == "postgresql+asyncpg"
    assert "test-only-secret-key" not in str(test_settings.jwt_secret_key)


def test_missing_required_fields_fail_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("DATABASE_URL", "REDIS_URL", "JWT_SECRET_KEY"):
        monkeypatch.delenv(var, raising=False)

    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_sync_postgres_dsn_is_rejected() -> None:
    with pytest.raises(ValidationError, match="postgresql\\+asyncpg"):
        Settings(
            _env_file=None,
            database_url="postgresql://ledger:ledger_test@localhost:5432/ledger_test",
            redis_url=VALID_REDIS_URL,
            jwt_secret_key=VALID_JWT_SECRET,
        )


def test_short_jwt_secret_is_rejected() -> None:
    with pytest.raises(ValidationError, match="at least 32 characters"):
        Settings(
            _env_file=None,
            database_url=VALID_DB_URL,
            redis_url=VALID_REDIS_URL,
            jwt_secret_key="too-short",
        )


async def test_db_engine_defaults_to_read_committed(test_settings: Settings) -> None:
    engine = create_db_engine(test_settings)
    try:
        options = engine.sync_engine.get_execution_options()
        assert options.get("isolation_level") == "READ COMMITTED"
    finally:
        await engine.dispose()
