"""Unit tests for JWT auth middleware."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from tests.support.app import ensure_control_plane_bound, write_octop_config
from tests.support.auth import bearer, bootstrap_admin, login

from octop.api.app import build_app
from octop.api.deps import (
    ACCESS_TOKEN_RESPONSE_HEADER,
    decode_token,
    is_jwt_exempt_path,
    maybe_sliding_renew_token,
    sign_token,
)
from octop.infra.auth.tokens import PURPOSE_ACCESS, PURPOSE_AGENT
from octop.infra.server import OctopServer


def test_exempt_paths() -> None:
    assert is_jwt_exempt_path("/api/health")
    assert is_jwt_exempt_path("/api/health/")
    assert not is_jwt_exempt_path("/api/health/details")
    assert is_jwt_exempt_path("/api/setup/status")
    assert is_jwt_exempt_path("/api/auth/login")
    assert is_jwt_exempt_path("/api/auth/captcha")
    assert is_jwt_exempt_path("/api/auth/mfa/verify")
    assert is_jwt_exempt_path("/api/auth/mfa/passkey/options")
    assert is_jwt_exempt_path("/api/auth/passkey/status")
    assert is_jwt_exempt_path("/api/auth/passkey/login/options")
    assert is_jwt_exempt_path("/api/auth/passkey/login/verify")
    assert not is_jwt_exempt_path("/api/auth/mfa/status")
    assert is_jwt_exempt_path("/api/auth/oidc/status")
    assert is_jwt_exempt_path("/api/auth/oidc/start")
    assert is_jwt_exempt_path("/api/auth/oidc/callback")
    assert is_jwt_exempt_path("/api/auth/oidc/exchange")
    assert is_jwt_exempt_path("/api/auth/oauth/status")
    assert is_jwt_exempt_path("/api/auth/oauth/start")
    assert is_jwt_exempt_path("/api/auth/oauth/callback")
    assert is_jwt_exempt_path("/api/auth/oauth/exchange")
    assert is_jwt_exempt_path("/api/auth/external/exchange")
    assert not is_jwt_exempt_path("/api/auth/external")
    assert not is_jwt_exempt_path("/api/auth/external/exchange/extra")
    assert is_jwt_exempt_path("/api/auth/invite/validate")
    assert is_jwt_exempt_path("/api/auth/invite/redeem")
    assert is_jwt_exempt_path("/api/docs")
    assert is_jwt_exempt_path("/api/openapi.json")
    assert is_jwt_exempt_path("/api/downloads/link/abc")
    assert is_jwt_exempt_path("/api/shares/abc")
    assert not is_jwt_exempt_path("/api/agents/a/threads/t/share")
    assert not is_jwt_exempt_path("/api/auth/oidc/config")
    assert not is_jwt_exempt_path("/api/auth/oauth/providers/feishu")
    assert not is_jwt_exempt_path("/api/auth/oauth/providers/external")
    assert not is_jwt_exempt_path("/api/auth/oauth/providers/external/test")
    assert not is_jwt_exempt_path("/api/auth/oauth/bind/start")
    assert not is_jwt_exempt_path("/api/users/invites")
    assert not is_jwt_exempt_path("/api/auth/oidc/config/test")
    assert not is_jwt_exempt_path("/api/auth/me")
    assert not is_jwt_exempt_path("/api/agents")
    assert not is_jwt_exempt_path("/api/downloads/link")


@pytest.fixture
async def client(tmp_path: Path):
    srv = OctopServer(home=tmp_path)
    await srv.start()
    await ensure_control_plane_bound(srv)
    app = build_app(srv)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as c:
        yield c, srv, tmp_path
    await srv.stop()


async def test_middleware_blocks_unauthenticated_api(client) -> None:
    c, _srv, home = client
    await bootstrap_admin(c, home)
    r = await c.get("/api/agents")
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "MISSING_CREDENTIALS"


async def test_middleware_allows_login_without_token(client) -> None:
    c, _srv, home = client
    await bootstrap_admin(c, home)
    r = await c.post("/api/auth/login", json={"username": "admin", "password": "TestPass12"})
    assert r.status_code == 200


async def test_middleware_allows_api_docs_without_token(tmp_path: Path) -> None:
    write_octop_config(tmp_path, enable_api_docs=True)
    srv = OctopServer(home=tmp_path)
    await srv.start()
    await ensure_control_plane_bound(srv)
    app = build_app(srv)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as c:
            await bootstrap_admin(c, tmp_path)
            r = await c.get("/api/docs")
            assert r.status_code == 200
            spec = await c.get("/api/openapi.json")
            assert spec.status_code == 200
    finally:
        await srv.stop()


async def test_fresh_token_does_not_sliding_renew(client) -> None:
    c, _srv, home = client
    await bootstrap_admin(c, home)
    token = await login(c)
    r = await c.get("/api/auth/me", headers=bearer(token))
    assert r.status_code == 200
    assert ACCESS_TOKEN_RESPONSE_HEADER not in r.headers
    assert "cache-control" not in r.headers


async def test_near_expiry_token_gets_sliding_renew(client) -> None:
    c, srv, home = client
    await bootstrap_admin(c, home)
    assert srv.user_manager is not None
    assert srv.services is not None
    user = srv.user_manager.get("admin")
    assert user is not None
    secret = srv.services.secret_repo.get("jwt")
    assert secret is not None
    # Remaining life (~60s) is below two-thirds of the default TTL → renew.
    short = sign_token(
        secret,
        sub=user.id,
        uname=user.username,
        role=user.role,
        purpose=PURPOSE_ACCESS,
        ttl_seconds=60,
    )
    r = await c.get("/api/auth/me", headers=bearer(short))
    assert r.status_code == 200
    renewed = r.headers.get(ACCESS_TOKEN_RESPONSE_HEADER)
    assert renewed
    assert renewed != short
    assert r.headers["cache-control"] == "no-store"
    payload = decode_token(secret, renewed)
    assert int(payload["exp"]) - int(payload["iat"]) == srv.services.config.access_token_ttl_seconds


async def test_maybe_sliding_renew_helper_threshold(client) -> None:
    _c, srv, home = client
    await bootstrap_admin(_c, home)
    assert srv.user_manager is not None
    assert srv.services is not None
    user = srv.user_manager.get("admin")
    assert user is not None
    secret = srv.services.secret_repo.get("jwt")
    assert secret is not None
    ttl = srv.services.config.access_token_ttl_seconds
    fresh = sign_token(
        secret,
        sub=user.id,
        uname=user.username,
        role=user.role,
        purpose=PURPOSE_ACCESS,
        ttl_seconds=ttl,
    )
    assert maybe_sliding_renew_token(srv, fresh, user) is None
    short = sign_token(
        secret,
        sub=user.id,
        uname=user.username,
        role=user.role,
        purpose=PURPOSE_ACCESS,
        ttl_seconds=60,
    )
    renewed = maybe_sliding_renew_token(srv, short, user)
    assert renewed is not None
    assert renewed != short
    # Halfway through the TTL is inside the renew window (remaining < 2/3).
    # Four-fifths remaining is still outside it.
    halfway = sign_token(
        secret,
        sub=user.id,
        uname=user.username,
        role=user.role,
        purpose=PURPOSE_ACCESS,
        ttl_seconds=ttl // 2,
    )
    assert maybe_sliding_renew_token(srv, halfway, user) is not None
    mostly_fresh = sign_token(
        secret,
        sub=user.id,
        uname=user.username,
        role=user.role,
        purpose=PURPOSE_ACCESS,
        ttl_seconds=(ttl * 4) // 5,
    )
    assert maybe_sliding_renew_token(srv, mostly_fresh, user) is None


async def test_middleware_localizes_auth_errors_by_accept_language(client) -> None:
    c, _srv, home = client
    await bootstrap_admin(c, home)

    # Missing credentials: zh / en / no header fallback. Distinct from a bad password.
    r = await c.get("/api/agents", headers={"Accept-Language": "zh-CN,zh;q=0.9"})
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "MISSING_CREDENTIALS"
    assert r.json()["error"]["message"] == "需要登录。"

    r = await c.get("/api/agents", headers={"Accept-Language": "en-US,en;q=0.9"})
    assert r.status_code == 401
    assert r.json()["error"]["message"] == "Sign-in is required."

    r = await c.get("/api/agents")
    assert r.status_code == 401
    assert r.json()["error"]["message"] == "需要登录。"  # no header: DEFAULT_LOCALE (zh)

    wrong_login = await c.post(
        "/api/login",
        json={"username": "admin", "password": "TestPass12"},
        headers={"Accept-Language": "zh-CN"},
    )
    assert wrong_login.status_code == 401
    assert wrong_login.json()["error"]["code"] == "MISSING_CREDENTIALS"
    assert wrong_login.json()["error"]["message"] != "认证失败。"

    # Invalid token follows the same localization.
    r = await c.get(
        "/api/agents",
        headers={"Authorization": "Bearer not-a-token", "Accept-Language": "zh-CN"},
    )
    assert r.status_code == 401
    assert r.json()["error"]["message"] == "认证失败。"

    # Expired token follows the same localization.
    srv = _srv
    assert srv.user_manager is not None and srv.services is not None
    user = srv.user_manager.get("admin")
    assert user is not None
    secret = srv.services.secret_repo.get("jwt")
    assert secret is not None
    expired = sign_token(
        secret,
        sub=user.id,
        uname=user.username,
        role=user.role,
        purpose=PURPOSE_ACCESS,
        ttl_seconds=-3600,
    )
    r = await c.get(
        "/api/agents",
        headers={"Authorization": f"Bearer {expired}", "Accept-Language": "zh-CN"},
    )
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "TOKEN_EXPIRED"
    assert r.json()["error"]["message"] == "登录已过期，请重新登录。"


@pytest.fixture
async def cors_client(tmp_path: Path):
    """通过实际 build_app 构建带 CORS 的应用，保留完整中间件链。"""
    write_octop_config(tmp_path, cors_origins=["https://external.example"])
    srv = OctopServer(home=tmp_path)
    await srv.start()
    await ensure_control_plane_bound(srv)
    app = build_app(srv)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as c:
            yield c, srv, tmp_path
    finally:
        await srv.stop()


@pytest.mark.parametrize("initialized", [False, True])
async def test_cors_preflight_bypasses_jwt(cors_client, initialized: bool) -> None:
    """合法无 JWT 预检在初始化前后均由 CORS 直接处理。"""
    c, _srv, home = cors_client
    if initialized:
        await bootstrap_admin(c, home)
    r = await c.options(
        "/api/agents",
        headers={
            "Origin": "https://external.example",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "authorization",
        },
    )
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == "https://external.example"
    assert r.headers["access-control-allow-credentials"] == "true"
    assert r.headers["access-control-allow-headers"] == "authorization"
    assert "GET" in r.headers["access-control-allow-methods"]


@pytest.mark.parametrize("initialized", [False, True])
@pytest.mark.parametrize("carrier", ["bearer", "query"])
@pytest.mark.parametrize("path", ["/api/agents", "/api/auth/login", "/api/setup/status"])
async def test_cors_preflight_rejects_agent_token(
    cors_client, initialized: bool, carrier: str, path: str
) -> None:
    """CORS 短路不能绕过 agent 边界，包括公开路径与查询参数令牌。"""
    c, srv, home = cors_client
    if initialized:
        await bootstrap_admin(c, home)
    assert srv.services is not None
    secret = srv.services.secret_repo.get("jwt")
    assert secret is not None
    token = sign_token(
        secret, sub=1, uname="admin", role="admin", purpose=PURPOSE_AGENT, agent_id="test"
    )
    headers = {
        "Origin": "https://external.example",
        "Access-Control-Request-Method": "GET",
    }
    params = {}
    if carrier == "bearer":
        headers.update(bearer(token))
    else:
        params["access_token"] = token
    r = await c.options(path, headers=headers, params=params)
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "FORBIDDEN"
    assert "access-control-allow-methods" not in r.headers


@pytest.mark.parametrize(
    "headers",
    [{}, {"Origin": "https://external.example"}, {"Access-Control-Request-Method": "GET"}],
)
async def test_incomplete_cors_preflight_requires_jwt(cors_client, headers: dict[str, str]) -> None:
    """缺少任一预检头的 OPTIONS 不享受 JWT 豁免。"""
    c, _srv, home = cors_client
    await bootstrap_admin(c, home)
    r = await c.options("/api/agents", headers=headers)
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "MISSING_CREDENTIALS"
    assert "access-control-allow-methods" not in r.headers
    if "Origin" in headers:
        assert r.headers["access-control-allow-origin"] == "https://external.example"


async def test_cors_preserves_setup_and_auth_responses(cors_client) -> None:
    """保留 setup/JWT 拒绝响应及滑动续期响应头的跨域可读性。"""
    c, srv, home = cors_client
    headers = {"Origin": "https://external.example"}
    r = await c.get("/api/agents", headers=headers)
    assert r.status_code == 503
    assert r.json() == {"setup_required": True}
    assert r.headers["access-control-allow-origin"] == headers["Origin"]
    await bootstrap_admin(c, home)
    r = await c.get("/api/agents", headers=headers)
    assert r.status_code == 401
    assert r.headers["access-control-allow-origin"] == headers["Origin"]
    assert srv.services is not None and srv.user_manager is not None
    secret = srv.services.secret_repo.get("jwt")
    user = srv.user_manager.get("admin")
    assert secret is not None and user is not None
    token = sign_token(
        secret,
        sub=user.id,
        uname=user.username,
        role=user.role,
        purpose=PURPOSE_ACCESS,
        ttl_seconds=60,
    )
    r = await c.get("/api/auth/me", headers={**headers, **bearer(token)})
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == headers["Origin"]
    assert ACCESS_TOKEN_RESPONSE_HEADER in r.headers
    assert ACCESS_TOKEN_RESPONSE_HEADER in r.headers["access-control-expose-headers"]


async def test_cors_preflight_rejects_disallowed_origin(cors_client) -> None:
    """非法来源的无 JWT 预检仍由 CORS 按原策略拒绝。"""
    c, _srv, _home = cors_client
    r = await c.options(
        "/api/agents",
        headers={"Origin": "https://untrusted.example", "Access-Control-Request-Method": "GET"},
    )
    assert r.status_code == 400
    assert "access-control-allow-origin" not in r.headers
