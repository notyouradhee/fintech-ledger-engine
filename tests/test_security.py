import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.core.config import Settings
from app.core.exceptions import AuthenticationError
from app.core.security import (
    API_KEY_PREFIX,
    REVOKED_JTI_PREFIX,
    create_access_token,
    create_refresh_token,
    decode_token,
    generate_api_key,
    hash_api_key,
    hash_password,
    is_jti_revoked,
    revoke_jti,
    verify_password,
)
from tests.conftest import FakeRedis


def test_argon2id_hash_and_verify() -> None:
    password_hash = hash_password("super-secure-password-123")
    assert password_hash.startswith("$argon2id$")
    assert verify_password(password_hash, "super-secure-password-123") is True
    assert verify_password(password_hash, "wrong-password") is False


def test_jwt_access_and_refresh_claims(test_settings: Settings) -> None:
    user_id = uuid.uuid4()
    access_token, access_jti, access_exp = create_access_token(user_id, test_settings)
    refresh_token, refresh_jti, refresh_exp = create_refresh_token(user_id, test_settings)

    assert access_jti != refresh_jti
    assert refresh_exp > access_exp

    access_payload = decode_token(access_token, test_settings, expected_type="access")
    assert access_payload["sub"] == str(user_id)
    assert access_payload["jti"] == access_jti
    assert access_payload["type"] == "access"
    assert "iat" in access_payload and "exp" in access_payload

    with pytest.raises(AuthenticationError, match="Invalid token type"):
        decode_token(access_token, test_settings, expected_type="refresh")

    refresh_payload = decode_token(refresh_token, test_settings, expected_type="refresh")
    assert refresh_payload["type"] == "refresh"
    assert refresh_payload["jti"] == refresh_jti


async def test_redis_jti_blocklist_revocation() -> None:
    redis_client = FakeRedis()
    jti = str(uuid.uuid4())
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=5)

    assert await is_jti_revoked(redis_client, jti) is False
    await revoke_jti(redis_client, jti, expires_at)
    assert await is_jti_revoked(redis_client, jti) is True
    assert await redis_client.ttl(f"{REVOKED_JTI_PREFIX}{jti}") > 0


def test_api_key_generation_and_hashing() -> None:
    raw_key, key_prefix, key_hash = generate_api_key()
    assert raw_key.startswith(API_KEY_PREFIX)
    assert key_prefix == raw_key[:16]
    assert len(key_hash) == 64
    assert hash_api_key(raw_key) == key_hash
    assert raw_key not in key_hash
