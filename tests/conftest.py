import pytest

from app.core.config import Settings


@pytest.fixture
def test_settings() -> Settings:
    return Settings(
        _env_file=None,
        app_name="FinTech Ledger Engine Test",
        app_env="test",
        database_url="postgresql+asyncpg://ledger:ledger_test@localhost:5432/ledger_test",
        redis_url="redis://localhost:6379/1",
        jwt_secret_key="test-only-secret-key-at-least-32-characters-long",
    )
