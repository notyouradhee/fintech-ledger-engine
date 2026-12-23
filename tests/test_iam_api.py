import httpx

from tests.conftest import FakeRedis


async def _register(
    client: httpx.AsyncClient,
    *,
    email: str,
    full_name: str,
    password: str = "StrongPassword!123",
    organization_name: str | None = None,
) -> dict:
    payload: dict = {
        "email": email,
        "password": password,
        "full_name": full_name,
    }
    if organization_name is not None:
        payload["organization_name"] = organization_name
    resp = await client.post("/api/v1/auth/register", json=payload)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _login(
    client: httpx.AsyncClient,
    *,
    email: str,
    password: str = "StrongPassword!123",
) -> dict:
    resp = await client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": password},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def test_auth_register_login_refresh_and_logout(
    async_client: tuple[httpx.AsyncClient, FakeRedis],
) -> None:
    client, _ = async_client

    reg = await _register(
        client,
        email="owner@acme.io",
        full_name="Alice Owner",
        organization_name="Acme Treasury",
    )
    assert reg["user"]["email"] == "owner@acme.io"
    assert reg["organization"]["slug"] == "acme-treasury"

    # Duplicate email returns 409.
    dup = await client.post(
        "/api/v1/auth/register",
        json={
            "email": "OWNER@acme.io",
            "password": "StrongPassword!123",
            "full_name": "Duplicate Alice",
        },
    )
    assert dup.status_code == 409

    # Wrong password returns 401.
    bad_login = await client.post(
        "/api/v1/auth/login",
        json={"email": "owner@acme.io", "password": "wrong-password"},
    )
    assert bad_login.status_code == 401

    tokens = await _login(client, email="owner@acme.io")
    me = await client.get("/api/v1/auth/me", headers=_bearer(tokens["access_token"]))
    assert me.status_code == 200
    assert me.json()["email"] == "owner@acme.io"

    # Refresh rotates token and revokes the previous refresh jti.
    rotated = await client.post(
        "/api/v1/auth/refresh",
        json={"refresh_token": tokens["refresh_token"]},
    )
    assert rotated.status_code == 200
    new_tokens = rotated.json()
    assert new_tokens["refresh_token"] != tokens["refresh_token"]

    replay = await client.post(
        "/api/v1/auth/refresh",
        json={"refresh_token": tokens["refresh_token"]},
    )
    assert replay.status_code == 401

    # Logout immediately revokes both access and refresh tokens.
    logout_resp = await client.post(
        "/api/v1/auth/logout",
        headers=_bearer(new_tokens["access_token"]),
        json={"refresh_token": new_tokens["refresh_token"]},
    )
    assert logout_resp.status_code == 204

    me_after_logout = await client.get(
        "/api/v1/auth/me",
        headers=_bearer(new_tokens["access_token"]),
    )
    assert me_after_logout.status_code == 401

    refresh_after_logout = await client.post(
        "/api/v1/auth/refresh",
        json={"refresh_token": new_tokens["refresh_token"]},
    )
    assert refresh_after_logout.status_code == 401


async def test_multi_tenant_isolation_and_rbac_matrix(
    async_client: tuple[httpx.AsyncClient, FakeRedis],
) -> None:
    client, _ = async_client

    org1_reg = await _register(
        client, email="owner1@org1.io", full_name="Owner One", organization_name="Org One"
    )
    org2_reg = await _register(
        client, email="owner2@org2.io", full_name="Owner Two", organization_name="Org Two"
    )
    org1_id = org1_reg["organization"]["id"]
    org2_id = org2_reg["organization"]["id"]

    await _register(client, email="finance@org1.io", full_name="Finance Admin")
    await _register(client, email="auditor@org1.io", full_name="Read Only Auditor")
    await _register(client, email="support@org1.io", full_name="Support Specialist")

    owner1_token = (await _login(client, email="owner1@org1.io"))["access_token"]
    finance_token = (await _login(client, email="finance@org1.io"))["access_token"]
    auditor_token = (await _login(client, email="auditor@org1.io"))["access_token"]
    support_token = (await _login(client, email="support@org1.io"))["access_token"]

    # Cross-tenant access from Org 1 owner to Org 2 is denied.
    for path in (
        f"/api/v1/organizations/{org2_id}",
        f"/api/v1/organizations/{org2_id}/members",
        f"/api/v1/organizations/{org2_id}/api-keys",
        f"/api/v1/organizations/{org2_id}/audit-logs",
    ):
        resp = await client.get(path, headers=_bearer(owner1_token))
        assert resp.status_code == 403, f"Expected 403 on {path}, got {resp.status_code}"

    # Owner assigns Finance Admin, Auditor, and Support roles.
    for email, role in (
        ("finance@org1.io", "FINANCE_ADMIN"),
        ("auditor@org1.io", "AUDITOR"),
        ("support@org1.io", "SUPPORT"),
    ):
        resp = await client.post(
            f"/api/v1/organizations/{org1_id}/members",
            headers=_bearer(owner1_token),
            json={"email": email, "role": role},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["role"] == role

    # Cannot demote the sole owner.
    demote_last_owner = await client.post(
        f"/api/v1/organizations/{org1_id}/members",
        headers=_bearer(owner1_token),
        json={"email": "owner1@org1.io", "role": "AUDITOR"},
    )
    assert demote_last_owner.status_code == 400

    # AUDITOR is read-only across org, members, API keys, and audit logs.
    assert (
        await client.get(f"/api/v1/organizations/{org1_id}", headers=_bearer(auditor_token))
    ).status_code == 200
    assert (
        await client.get(
            f"/api/v1/organizations/{org1_id}/members", headers=_bearer(auditor_token)
        )
    ).status_code == 200
    assert (
        await client.get(
            f"/api/v1/organizations/{org1_id}/api-keys", headers=_bearer(auditor_token)
        )
    ).status_code == 200
    assert (
        await client.get(
            f"/api/v1/organizations/{org1_id}/audit-logs", headers=_bearer(auditor_token)
        )
    ).status_code == 200
    assert (
        await client.post(
            f"/api/v1/organizations/{org1_id}/api-keys",
            headers=_bearer(auditor_token),
            json={"name": "Nope", "role": "AUDITOR"},
        )
    ).status_code == 403
    assert (
        await client.post(
            f"/api/v1/organizations/{org1_id}/members",
            headers=_bearer(auditor_token),
            json={"email": "support@org1.io", "role": "OWNER"},
        )
    ).status_code == 403

    # SUPPORT can view org and members, not audit logs or IAM mutations.
    assert (
        await client.get(f"/api/v1/organizations/{org1_id}", headers=_bearer(support_token))
    ).status_code == 200
    assert (
        await client.get(
            f"/api/v1/organizations/{org1_id}/members", headers=_bearer(support_token)
        )
    ).status_code == 200
    assert (
        await client.get(
            f"/api/v1/organizations/{org1_id}/audit-logs", headers=_bearer(support_token)
        )
    ).status_code == 403
    assert (
        await client.get(
            f"/api/v1/organizations/{org1_id}/api-keys", headers=_bearer(support_token)
        )
    ).status_code == 403

    # FINANCE_ADMIN cannot manage members or mint OWNER API keys.
    assert (
        await client.post(
            f"/api/v1/organizations/{org1_id}/members",
            headers=_bearer(finance_token),
            json={"email": "support@org1.io", "role": "FINANCE_ADMIN"},
        )
    ).status_code == 403
    assert (
        await client.post(
            f"/api/v1/organizations/{org1_id}/api-keys",
            headers=_bearer(finance_token),
            json={"name": "Escalation", "role": "OWNER"},
        )
    ).status_code == 403

    # FINANCE_ADMIN can create and revoke non-OWNER API keys.
    created_key = await client.post(
        f"/api/v1/organizations/{org1_id}/api-keys",
        headers=_bearer(finance_token),
        json={"name": "Audit Integration", "role": "AUDITOR", "expires_in_days": 30},
    )
    assert created_key.status_code == 201, created_key.text
    key_data = created_key.json()
    raw_key = key_data["raw_key"]
    key_id = key_data["id"]

    # API key authenticates with its scoped role and organization.
    key_headers = {"X-API-Key": raw_key}
    audit_resp = await client.get(
        f"/api/v1/organizations/{org1_id}/audit-logs", headers=key_headers
    )
    assert audit_resp.status_code == 200
    actions = {row["action"] for row in audit_resp.json()}
    assert {"org.created", "member.added", "api_key.created"}.issubset(actions)

    # AUDITOR API key cannot mutate API keys.
    assert (
        await client.post(
            f"/api/v1/organizations/{org1_id}/api-keys",
            headers=key_headers,
            json={"name": "Blocked", "role": "AUDITOR"},
        )
    ).status_code == 403

    # Org 1 API key cannot access Org 2.
    assert (
        await client.get(f"/api/v1/organizations/{org2_id}", headers=key_headers)
    ).status_code == 403

    # Revoking the API key immediately blocks access and logs api_key.revoked.
    revoke_resp = await client.delete(
        f"/api/v1/organizations/{org1_id}/api-keys/{key_id}",
        headers=_bearer(finance_token),
    )
    assert revoke_resp.status_code == 204
    assert (
        await client.get(f"/api/v1/organizations/{org1_id}", headers=key_headers)
    ).status_code == 401

    final_logs = await client.get(
        f"/api/v1/organizations/{org1_id}/audit-logs",
        headers=_bearer(owner1_token),
    )
    assert final_logs.status_code == 200
    assert "api_key.revoked" in {row["action"] for row in final_logs.json()}
    assert all(row["organization_id"] == org1_id for row in final_logs.json())
