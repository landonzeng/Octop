"""受信外部系统 HMAC 免登与主线 SSO 换码流程回归测试。

覆盖配置、验签、时间窗、防重放、独立节流、审计、权限及主线开户行为。
浏览器从 hash 获取登录码后调用既有 OIDC 接口；external 不直接签发 JWT。
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import httpx
import pytest
from tests.support.app import ensure_control_plane_bound, seed_cached_general_assistant
from tests.support.auth import bearer, bootstrap_admin, create_user, login

from octop.api.app import build_app
from octop.api.deps import decode_token
from octop.infra.db.repos.user_roles import seeded_user_role_assignment
from octop.infra.server import OctopServer

APP_ID = "crm-system"
SECRET = "shared-hmac-secret-001"
EXCHANGE_URL = "/api/auth/external/exchange"
OIDC_EXCHANGE_URL = "/api/auth/oidc/exchange"
CONFIG_URL = "/api/auth/oauth/providers/external"


def _sign(app_id: str, username: str, timestamp: int, nonce: str) -> str:
    """使用换行分隔的约定明文计算 HMAC-SHA256，与外部系统算法保持一致。"""
    message = f"{app_id}\n{username}\n{timestamp}\n{nonce}"
    return hmac.new(SECRET.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).hexdigest()


def _payload(username: str, **overrides: object) -> dict[str, object]:
    """构造合法换票请求体，并允许覆盖字段以验证异常请求。"""
    timestamp = int(overrides.pop("timestamp", int(time.time())))  # type: ignore[arg-type]
    nonce = str(overrides.pop("nonce", secrets.token_urlsafe(16)))
    app_id = str(overrides.pop("app_id", APP_ID))
    body: dict[str, object] = {
        "app_id": app_id,
        "username": username,
        "timestamp": timestamp,
        "nonce": nonce,
        "signature": _sign(app_id, username, timestamp, nonce),
    }
    body.update(overrides)
    return body


@pytest.fixture
async def client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[httpx.AsyncClient, OctopServer, Path]]:
    """隔离 OCTOP_HOME，使用主线控制面初始化并确保服务器始终关闭。"""
    monkeypatch.setenv("OCTOP_HOME", str(tmp_path))
    seed_cached_general_assistant(tmp_path)
    srv = OctopServer(home=tmp_path)
    await srv.start()
    try:
        await ensure_control_plane_bound(srv)
        app = build_app(srv)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as c:
            yield c, srv, tmp_path
    finally:
        await srv.stop()


def _configure_external(srv: OctopServer, *, enabled: bool = True) -> None:
    """写入 external 配置，client_id 与 client_secret 分别对应 App ID 和共享密钥。"""
    srv.sso_service.put_config_for_kind(
        "external",
        {
            "enabled": enabled,
            "display_name": "External SSO",
            "client_id": APP_ID,
            "client_secret": SECRET,
        },
    )


async def _exchange_code(c: httpx.AsyncClient, login_code: str) -> httpx.Response:
    """通过 hash 交接页使用的既有接口，将一次性登录码兑换成 JWT。"""
    return await c.post(OIDC_EXCHANGE_URL, json={"code": login_code})


def _assert_login_code(data: dict[str, object]) -> str:
    """成功体只允许一次性登录码和 60 秒有效期，禁止直接返回 JWT。"""
    assert set(data) == {"login_code", "expires_in"}
    assert data["expires_in"] == 60
    login_code = data["login_code"]
    assert isinstance(login_code, str) and login_code
    return login_code


@pytest.fixture
def frozen_clock(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, int]]:
    """固定签名与仓储过期时钟，避免时间窗边界断言依赖执行速度。"""
    # 使用当前时间作起点，避免主线 PyJWT 的真实 UTC 时钟判定向导令牌已过期。
    clock = {"now": int(time.time())}
    monkeypatch.setattr(time, "time", lambda: float(clock["now"]))
    monkeypatch.setattr("octop.infra.db.repos.sso.now_ts", lambda: clock["now"])
    monkeypatch.setattr("octop.infra.db.repos.users.now_ts", lambda: clock["now"])
    yield clock


async def test_exchange_rejects_when_provider_not_configured(client) -> None:
    """未配置时统一返回 AUTH_FAILED，详细原因只进入审计。"""
    c, srv, home = client
    await bootstrap_admin(c, home)
    response = await c.post(EXCHANGE_URL, json=_payload("member01"))
    assert response.status_code == 401
    error = response.json()["error"]
    assert error["code"] == "AUTH_FAILED"
    assert "disabled" not in error["message"].lower()
    audits = srv.services.audit_repo.query(action="auth.external_failed")
    assert [(a.actor, a.payload) for a in audits] == [("member01", "disabled")]


async def test_exchange_rejects_when_provider_disabled(client) -> None:
    """已配置但停用时仍统一返回 AUTH_FAILED。"""
    c, srv, home = client
    await bootstrap_admin(c, home)
    _configure_external(srv, enabled=False)
    response = await c.post(EXCHANGE_URL, json=_payload("member01"))
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "AUTH_FAILED"


async def test_exchange_success_creates_user_and_writes_audit(client) -> None:
    """先按主线 SSO 规则开户，再经既有换码接口登录并更新登录时间。"""
    c, srv, home = client
    await bootstrap_admin(c, home)
    _configure_external(srv)
    response = await c.post(
        EXCHANGE_URL,
        json=_payload("member01", display_name="成员一号", email="member01@example.com"),
    )
    assert response.status_code == 200
    login_code = _assert_login_code(response.json())
    # 开户发生在 HMAC 验证后，浏览器换码前；保留无本地密码和 SSO 身份关联。
    row = srv.services.user_repo.get_by_username("member01")
    assert row is not None
    provider = srv.services.sso_repo.get_by_kind("external")
    assert provider is not None
    assert row.password_hash is None
    assert row.sso_provider_id == provider.id
    assert row.sso_subject == "member01"
    assert row.display_name == "成员一号"
    assert row.email == "member01@example.com"
    assert row.last_login_at is None
    identities = srv.services.user_repo.list_sso_identities(row.id)
    assert [(i.provider_id, i.subject) for i in identities] == [(provider.id, "member01")]
    # 主线开户继承默认角色模板的权限，而非另建 external 专属角色。
    assignment = seeded_user_role_assignment(srv.services.db)
    assert assignment is not None
    assert row.role == assignment[0] == "user"
    assert row.role_name == assignment[1]
    assert set(row.permissions) == set(assignment[2])
    before_exchange = int(time.time())
    exchanged = await _exchange_code(c, login_code)
    assert exchanged.status_code == 200
    data = exchanged.json()
    assert data["access_token"]
    assert data["token_type"] == "Bearer"
    assert data["user"]["username"] == "member01"
    assert data["user"]["role"] == "user"
    assert data["user"]["id"] == row.id
    updated = srv.services.user_repo.get(row.id)
    assert updated is not None and updated.last_login_at is not None
    assert before_exchange <= updated.last_login_at <= int(time.time())
    # JWT 仍走主线 MFA/密码版本校验，且可用于真正的认证请求。
    secret = srv.services.secret_repo.get("jwt")
    assert secret is not None
    claims = decode_token(secret, data["access_token"])
    assert claims["purpose"] == "access"
    assert claims["mfa_version"] == updated.mfa_version
    assert claims["password_version"] == updated.password_version
    me = await c.get("/api/auth/me", headers=bearer(data["access_token"]))
    assert me.status_code == 200
    assert me.json()["id"] == row.id
    audits = srv.services.audit_repo.query(action="auth.external_login")
    assert [(a.actor, a.target) for a in audits] == [("member01", "member01")]
    oidc_audits = srv.services.audit_repo.query(action="auth.oidc_login")
    assert [(a.actor, a.target) for a in oidc_audits] == [("member01", "member01")]
    replay = await _exchange_code(c, login_code)
    assert replay.status_code == 400
    assert replay.json()["error"]["code"] == "OIDC_BAD_REQUEST"


async def test_exchange_rejects_bad_signature_and_writes_failure_audit(client) -> None:
    """签名错误仅在审计记录稳定原因码，匿名响应不得泄漏原因。"""
    c, srv, home = client
    await bootstrap_admin(c, home)
    _configure_external(srv)
    response = await c.post(EXCHANGE_URL, json=_payload("member02", signature="0" * 64))
    assert response.status_code == 401
    error = response.json()["error"]
    assert error["code"] == "AUTH_FAILED"
    assert "signature" not in error["message"].lower()
    audits = srv.services.audit_repo.query(action="auth.external_failed")
    assert [(a.actor, a.target, a.payload) for a in audits] == [
        ("member02", "member02", "bad_signature")
    ]
    assert srv.services.user_repo.get_by_username("member02") is None


async def test_exchange_rejects_wrong_app_id(client) -> None:
    """App ID 与配置不一致时拒绝登录，并记录 bad_app_id。"""
    c, srv, home = client
    await bootstrap_admin(c, home)
    _configure_external(srv)
    response = await c.post(EXCHANGE_URL, json=_payload("member03", app_id="other-app"))
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "AUTH_FAILED"
    audits = srv.services.audit_repo.query(action="auth.external_failed")
    assert audits[0].payload == "bad_app_id"


@pytest.mark.parametrize("offset", [-301, 301])
async def test_exchange_rejects_stale_timestamp(client, frozen_clock, offset: int) -> None:
    """过去和未来超出 ±300 秒窗口均拒绝，并写入 stale_timestamp 审计。"""
    c, srv, home = client
    await bootstrap_admin(c, home)
    _configure_external(srv)
    response = await c.post(
        EXCHANGE_URL, json=_payload("member04", timestamp=frozen_clock["now"] + offset)
    )
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "AUTH_FAILED"
    audits = srv.services.audit_repo.query(action="auth.external_failed")
    assert audits[0].payload == "stale_timestamp"


@pytest.mark.parametrize("offset", [-300, 0, 300])
async def test_exchange_accepts_timestamp_boundary_with_independent_states(
    client, frozen_clock, offset: int
) -> None:
    """窗口边界允许首登，nonce 占位与 60 秒登录码必须分开保存。"""
    c, srv, home = client
    await bootstrap_admin(c, home)
    _configure_external(srv)
    now = frozen_clock["now"]
    timestamp = now + offset
    response = await c.post(
        EXCHANGE_URL,
        json=_payload("member-boundary", timestamp=timestamp, nonce="nonce-boundary-01"),
    )
    assert response.status_code == 200
    login_code = _assert_login_code(response.json())
    provider = srv.services.sso_repo.get_by_kind("external")
    assert provider is not None
    with srv.services.db.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM sso_login_states WHERE provider_id = ?", (provider.id,)
        ).fetchall()
    assert len(rows) == 2
    nonce_row = next(row for row in rows if row["state"] == "nonce-boundary-01")
    code_row = next(row for row in rows if row["login_code"] == login_code)
    assert nonce_row["login_code"] is None
    assert nonce_row["user_id"] is None
    assert nonce_row["expires_at"] == max(now, timestamp) + 301
    assert code_row["state"] != nonce_row["state"]
    assert code_row["expires_at"] == now + 60
    assert code_row["user_id"] is not None


async def test_exchange_rejects_nonce_replay(client) -> None:
    """相同 nonce 不能再次兑换，审计记录 nonce_replay。"""
    c, srv, home = client
    await bootstrap_admin(c, home)
    _configure_external(srv)
    body = _payload("member05", nonce="nonce-replay-01")
    first = await c.post(EXCHANGE_URL, json=body)
    assert first.status_code == 200
    replay = await c.post(EXCHANGE_URL, json=body)
    assert replay.status_code == 401
    assert replay.json()["error"]["code"] == "AUTH_FAILED"
    audits = srv.services.audit_repo.query(action="auth.external_failed")
    assert audits[0].payload == "nonce_replay"


async def test_exchange_rejects_replay_after_future_timestamp_window(
    client, frozen_clock: dict[str, int]
) -> None:
    """未来签名在 timestamp+300 仍有效时，nonce 必须保留至 timestamp+301。"""
    c, srv, home = client
    await bootstrap_admin(c, home)
    _configure_external(srv)
    timestamp = frozen_clock["now"] + 300
    body = _payload("member-future", timestamp=timestamp, nonce="nonce-future-01")
    first = await c.post(EXCHANGE_URL, json=body)
    assert first.status_code == 200
    _assert_login_code(first.json())
    with srv.services.db.connect() as conn:
        row = conn.execute(
            "SELECT expires_at FROM sso_login_states WHERE state = ?", ("nonce-future-01",)
        ).fetchone()
    assert row is not None
    assert int(row["expires_at"]) == timestamp + 301
    frozen_clock["now"] = timestamp + 300
    replay = await c.post(EXCHANGE_URL, json=body)
    assert replay.status_code == 401
    assert replay.json()["error"]["code"] == "AUTH_FAILED"
    assert "nonce" not in replay.json()["error"]["message"].lower()


async def test_login_code_expires_without_releasing_nonce(client, frozen_clock) -> None:
    """登录码在 60 秒边界失效，但其独立 nonce 仍然阻止重放。"""
    c, srv, home = client
    await bootstrap_admin(c, home)
    _configure_external(srv)
    body = _payload("member-expiry", nonce="nonce-expiry-01")
    first = await c.post(EXCHANGE_URL, json=body)
    assert first.status_code == 200
    login_code = _assert_login_code(first.json())
    frozen_clock["now"] += 60
    exchanged = await _exchange_code(c, login_code)
    assert exchanged.status_code == 400
    assert exchanged.json()["error"]["code"] == "OIDC_BAD_REQUEST"
    replay = await c.post(EXCHANGE_URL, json=body)
    assert replay.status_code == 401
    row = srv.services.user_repo.get_by_username("member-expiry")
    assert row is not None and row.last_login_at is None


@pytest.mark.parametrize("field", ["app_id", "username", "nonce"])
@pytest.mark.parametrize("control", ["\n", "\r", "\x00", "\x1f", "\x7f"])
async def test_exchange_rejects_control_characters(client, field: str, control: str) -> None:
    """签名字段拒绝 ASCII 控制字符与 DEL，不得开户或写登录码。"""
    c, srv, home = client
    await bootstrap_admin(c, home)
    _configure_external(srv)
    body = _payload("member-control")
    body[field] = f"member{control}control"
    response = await c.post(EXCHANGE_URL, json=body)
    assert response.status_code == 422
    assert srv.services.user_repo.get_by_username("member-control") is None
    assert srv.services.audit_repo.query(action="auth.external_login") == []


async def test_exchange_reuses_existing_user_for_same_username(client, frozen_clock) -> None:
    """同一外部身份复用账号，保留用户自改显示名，并在每次换码时刷新登录时间。"""
    c, srv, home = client
    await bootstrap_admin(c, home)
    _configure_external(srv)
    first = await c.post(EXCHANGE_URL, json=_payload("member06", display_name="首次名称"))
    assert first.status_code == 200
    first_exchange = await _exchange_code(c, _assert_login_code(first.json()))
    assert first_exchange.status_code == 200
    first_user = first_exchange.json()["user"]
    srv.services.user_repo.set_display_name(first_user["id"], "用户自改名称")
    frozen_clock["now"] += 1
    second = await c.post(
        EXCHANGE_URL,
        json=_payload("member06", display_name="外部新名称", email="updated@example.com"),
    )
    assert second.status_code == 200
    second_exchange = await _exchange_code(c, _assert_login_code(second.json()))
    assert second_exchange.status_code == 200
    assert first_user["id"] == second_exchange.json()["user"]["id"]
    row = srv.services.user_repo.get(first_user["id"])
    assert row is not None
    assert row.display_name == "用户自改名称"
    assert row.email == "updated@example.com"
    assert row.last_login_at == frozen_clock["now"]
    creates = srv.services.audit_repo.query(action="user.sso_create")
    assert [(a.actor, a.target) for a in creates] == [("member06", "member06")]


async def test_exchange_does_not_link_existing_local_username(client) -> None:
    """同名本地账号不自动合并，保留主线按 SSO 身份分配新用户名的规则。"""
    c, srv, home = client
    await bootstrap_admin(c, home)
    _configure_external(srv)
    assert srv.user_manager is not None
    local = await srv.user_manager.create(
        username="member-local", password="TestPass12", role="user"
    )
    response = await c.post(EXCHANGE_URL, json=_payload("member-local"))
    assert response.status_code == 200
    exchanged = await _exchange_code(c, _assert_login_code(response.json()))
    assert exchanged.status_code == 200
    assert exchanged.json()["user"]["id"] != local.id
    local_row = srv.services.user_repo.get(local.id)
    assert local_row is not None and local_row.password_hash is not None
    assert srv.services.user_repo.list_sso_identities(local.id) == []


async def test_exchange_rejects_when_secret_missing(client) -> None:
    """缺少共享密钥被视为未启用，对外隐藏配置细节。"""
    c, srv, home = client
    await bootstrap_admin(c, home)
    srv.services.sso_repo.upsert_by_kind(
        "external",
        enabled=True,
        display_name="External SSO",
        issuer="",
        client_id=APP_ID,
        client_secret_enc=None,
        scopes="",
        dashboard_origin=None,
    )
    response = await c.post(EXCHANGE_URL, json=_payload("member07"))
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "AUTH_FAILED"
    audits = srv.services.audit_repo.query(action="auth.external_failed")
    assert audits[0].payload == "disabled"


async def test_exchange_accepts_uppercase_hex_signature(client) -> None:
    """大写十六进制签名与小写签名等价。"""
    c, srv, home = client
    await bootstrap_admin(c, home)
    _configure_external(srv)
    body = _payload("member08")
    body["signature"] = str(body["signature"]).upper()
    response = await c.post(EXCHANGE_URL, json=body)
    assert response.status_code == 200
    exchanged = await _exchange_code(c, _assert_login_code(response.json()))
    assert exchanged.status_code == 200
    assert exchanged.json()["user"]["username"] == "member08"


async def test_exchange_rejects_disabled_user(client) -> None:
    """已禁用的 SSO 账号仍返回主线 USER_DISABLED，不重新开户。"""
    c, srv, home = client
    await bootstrap_admin(c, home)
    _configure_external(srv)
    first = await c.post(EXCHANGE_URL, json=_payload("member09"))
    assert first.status_code == 200
    opened = await _exchange_code(c, _assert_login_code(first.json()))
    assert opened.status_code == 200
    assert srv.user_manager is not None
    await srv.user_manager.disable("member09")
    response = await c.post(EXCHANGE_URL, json=_payload("member09"))
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "USER_DISABLED"


async def test_exchange_throttled_after_repeated_bad_signatures(client) -> None:
    """错误签名耗尽预算后返回 429，锁定请求不继续放大失败审计。"""
    c, srv, home = client
    await bootstrap_admin(c, home)
    _configure_external(srv)
    max_attempts = srv.services.config.login_max_attempts
    for _ in range(max_attempts):
        response = await c.post(EXCHANGE_URL, json=_payload("brute01", signature="0" * 64))
        assert response.status_code == 401
    response = await c.post(EXCHANGE_URL, json=_payload("brute01", signature="0" * 64))
    assert response.status_code == 429
    error = response.json()["error"]
    assert error["code"] == "LOGIN_LOCKED"
    assert error["details"]["retry_after_seconds"] > 0
    assert len(srv.services.audit_repo.query(action="auth.external_failed")) == max_attempts
    # external 的匿名预算不应锁住同名本地密码账号，也不应消耗 LDAP 预算。
    assert srv.external_login_throttle is not srv.ldap_bind_throttle
    assert srv.ldap_bind_throttle.retry_after("brute01", "127.0.0.1") == 0
    assert srv.user_manager is not None
    await srv.user_manager.create(username="brute01", password="TestPass12", role="user")
    password_login = await c.post(
        "/api/auth/login", json={"username": "brute01", "password": "TestPass12"}
    )
    assert password_login.status_code == 200


async def test_ldap_throttle_does_not_block_external_login(client) -> None:
    """LDAP 已锁定同一账号/IP 时，external 仍使用独立预算完成验签。"""
    c, srv, home = client
    await bootstrap_admin(c, home)
    _configure_external(srv)
    for _ in range(srv.services.config.login_max_attempts):
        srv.ldap_bind_throttle.record_failure("member-independent", "127.0.0.1")
    assert srv.ldap_bind_throttle.retry_after("member-independent", "127.0.0.1") > 0
    response = await c.post(EXCHANGE_URL, json=_payload("member-independent"))
    assert response.status_code == 200
    _assert_login_code(response.json())


async def test_configuration_failures_do_not_consume_throttle_budget(client) -> None:
    """未配置错误不消耗验签预算，修复配置后可立即成功。"""
    c, srv, home = client
    await bootstrap_admin(c, home)
    for _ in range(srv.services.config.login_max_attempts + 1):
        response = await c.post(EXCHANGE_URL, json=_payload("member-config"))
        assert response.status_code == 401
    _configure_external(srv)
    response = await c.post(EXCHANGE_URL, json=_payload("member-config"))
    assert response.status_code == 200
    _assert_login_code(response.json())


async def test_external_config_permission_and_secret_redaction(client) -> None:
    """external 配置使用专属权限，密钥只写、加密存储，app_config 不隐式授权。"""
    c, srv, home = client
    await bootstrap_admin(c, home)
    admin_auth = bearer(await login(c))
    app_auth = await create_user(c, admin_auth, username="app-operator", permissions=["app_config"])
    for method, path, body in [
        ("GET", CONFIG_URL, None),
        ("PUT", CONFIG_URL, {"enabled": True, "client_id": APP_ID, "client_secret": SECRET}),
        ("POST", f"{CONFIG_URL}/test", None),
    ]:
        response = await c.request(method, path, headers=app_auth, json=body)
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "FORBIDDEN"
    external_auth = await create_user(
        c, admin_auth, username="external-operator", permissions=["sso_external"]
    )
    saved = await c.put(
        CONFIG_URL,
        headers=external_auth,
        json={"enabled": True, "client_id": APP_ID, "client_secret": SECRET},
    )
    assert saved.status_code == 200
    assert saved.json()["has_client_secret"] is True
    assert "client_secret" not in saved.json()
    assert "redirect_uri" not in saved.json()
    fetched = await c.get(CONFIG_URL, headers=external_auth)
    assert fetched.status_code == 200
    assert SECRET not in fetched.text
    provider = srv.services.sso_repo.get_by_kind("external")
    assert provider is not None and provider.client_secret_enc is not None
    assert SECRET.encode() not in provider.client_secret_enc
    tested = await c.post(f"{CONFIG_URL}/test", headers=external_auth)
    assert tested.status_code == 200
    assert tested.json()["ok"] is True
    # external 管理权不隐式授予其他 SSO 提供商的配置权限。
    other_provider = await c.get("/api/auth/oauth/providers/wecom", headers=external_auth)
    assert other_provider.status_code == 403


async def test_external_config_rejects_short_secret_without_overwriting(client) -> None:
    """服务端拒绝短共享密钥，失败配置不得覆盖已保存的有效密钥。"""
    c, srv, home = client
    await bootstrap_admin(c, home)
    auth = bearer(await login(c))
    _configure_external(srv)
    response = await c.put(CONFIG_URL, headers=auth, json={"client_secret": "short"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "OIDC_BAD_REQUEST"
    issued = await c.post(EXCHANGE_URL, json=_payload("member-short-secret"))
    assert issued.status_code == 200
    _assert_login_code(issued.json())


async def test_login_code_is_not_issued_when_storage_update_fails(client, monkeypatch) -> None:
    """登录码未实际落库时关闭失败，不得向调用方返回无法消费的凭证。"""
    c, srv, home = client
    await bootstrap_admin(c, home)
    _configure_external(srv)
    monkeypatch.setattr(srv.services.sso_repo, "attach_login_code", lambda *args, **kwargs: False)
    with pytest.raises(RuntimeError, match="browser login code was not stored"):
        await c.post(EXCHANGE_URL, json=_payload("member-code-storage"))
    with srv.services.db.connect() as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM sso_login_states WHERE login_code IS NOT NULL"
        ).fetchone()[0]
    assert count == 0


async def test_external_openapi_documents_anonymous_typed_exchange(client) -> None:
    """OpenAPI 标明匿名换票、签名字段说明和仅包含登录码的响应。"""
    _, srv, _ = client
    spec = build_app(srv).openapi()
    route = spec["paths"][EXCHANGE_URL]["post"]
    assert route["summary"]
    assert "60" in route["description"]
    assert not route.get("security")
    schemas = spec["components"]["schemas"]
    body_ref = route["requestBody"]["content"]["application/json"]["schema"]["$ref"]
    properties = schemas[body_ref.rsplit("/", 1)[-1]]["properties"]
    assert all(properties[field]["description"] for field in properties)
    response_ref = route["responses"]["200"]["content"]["application/json"]["schema"]["$ref"]
    assert set(schemas[response_ref.rsplit("/", 1)[-1]]["properties"]) == {
        "login_code",
        "expires_in",
    }


async def test_external_config_preserves_and_rotates_secret(client) -> None:
    """省略密钥保留原值，显式轮换后旧签名立即失效。"""
    c, srv, home = client
    await bootstrap_admin(c, home)
    auth = bearer(await login(c))
    _configure_external(srv)
    updated = await c.put(CONFIG_URL, headers=auth, json={"display_name": "业务系统免登"})
    assert updated.status_code == 200
    assert updated.json()["has_client_secret"] is True
    old_valid = await c.post(EXCHANGE_URL, json=_payload("member-secret"))
    assert old_valid.status_code == 200
    rotated = await c.put(
        CONFIG_URL, headers=auth, json={"client_secret": "rotated-shared-secret-002"}
    )
    assert rotated.status_code == 200
    rejected = await c.post(EXCHANGE_URL, json=_payload("member-secret"))
    assert rejected.status_code == 401
    assert rejected.json()["error"]["code"] == "AUTH_FAILED"


async def test_login_code_preserves_current_mfa_and_password_versions(client) -> None:
    """换码使用最新 MFA/密码版本，不能被简化成缺失主线版本字段的 JWT。"""
    c, srv, home = client
    await bootstrap_admin(c, home)
    _configure_external(srv)
    issued = await c.post(EXCHANGE_URL, json=_payload("member-versions"))
    assert issued.status_code == 200
    row = srv.services.user_repo.get_by_username("member-versions")
    assert row is not None
    with srv.services.db.transaction() as conn:
        conn.execute(
            "UPDATE users SET mfa_version = 3, password_version = 2 WHERE id = ?", (row.id,)
        )
    exchanged = await _exchange_code(c, _assert_login_code(issued.json()))
    assert exchanged.status_code == 200
    secret = srv.services.secret_repo.get("jwt")
    assert secret is not None
    claims = decode_token(secret, exchanged.json()["access_token"])
    assert claims["mfa_version"] == 3
    assert claims["password_version"] == 2
    me = await c.get("/api/auth/me", headers=bearer(exchanged.json()["access_token"]))
    assert me.status_code == 200


async def test_oauth_start_rejects_external_kind(client) -> None:
    """external 不提供浏览器授权 URL，通用 oauth/start 返回 400。"""
    c, srv, home = client
    await bootstrap_admin(c, home)
    _configure_external(srv)
    response = await c.post("/api/auth/oauth/start", json={"kind": "external"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "OIDC_BAD_REQUEST"


async def test_oauth_status_excludes_external(client) -> None:
    """登录页仍只展示既有四种浏览器 SSO 提供商。"""
    c, srv, home = client
    await bootstrap_admin(c, home)
    _configure_external(srv)
    response = await c.get("/api/auth/oauth/status")
    assert response.status_code == 200
    assert {provider["kind"] for provider in response.json()["providers"]} == {
        "oidc",
        "feishu",
        "dingtalk",
        "wecom",
    }
