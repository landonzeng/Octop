"""受信外部系统服务器间免登接口（HMAC-SHA256 签名换一次性登录码）。

外部系统以共享密钥对 ``app_id\nusername\ntimestamp\nnonce`` 计算 HMAC-SHA256，
调用本接口换取短时一次性登录码。共享密钥由管理员通过
``GET/PUT /api/auth/oauth/providers/external`` 管理并加密存放在服务端。
浏览器跳转到 ``/login/external#code=<login_code>&redirect=<站内路径>``，
交接页再调用 ``POST /api/auth/oidc/exchange`` 换取会话；JWT 不进入 URL。
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from octop.api.common.client_ip import resolve_client_ip
from octop.api.deps import get_server
from octop.api.routers.auth import _raise_if_throttled
from octop.infra.auth.sso.service import LOGIN_CODE_TTL_SECONDS
from octop.infra.errors import ErrorCode, OctopError

router = APIRouter()
logger = logging.getLogger(__name__)

# 拒绝控制字符，避免改写 HMAC 明文的字段边界。
_NO_CONTROL = r"^[^\x00-\x1f\x7f]+$"

# 内部固定标记映射为审计原因码，不回传给匿名调用方。
_FAILURE_REASONS = {
    "invalid app_id": "bad_app_id",
    "invalid signature": "bad_signature",
    "timestamp out of window": "stale_timestamp",
    "nonce replay": "nonce_replay",
    "control characters": "bad_request",
}


class ExternalExchangeBody(BaseModel):
    """外部系统免登换票请求体。"""

    app_id: str = Field(
        min_length=1, max_length=128, pattern=_NO_CONTROL, description="外部系统应用标识"
    )
    username: str = Field(
        min_length=1, max_length=128, pattern=_NO_CONTROL, description="外部系统已认证的用户名"
    )
    timestamp: int = Field(description="Unix 秒时间戳，须在服务器时间 ±300 秒内")
    nonce: str = Field(
        min_length=8, max_length=128, pattern=_NO_CONTROL, description="一次性随机串，防重放"
    )
    signature: str = Field(min_length=64, max_length=64, description="HMAC-SHA256 hex 签名")
    display_name: str | None = Field(
        default=None, max_length=128, description="显示名（开户时写入）"
    )
    email: str | None = Field(default=None, max_length=254, description="邮箱（开户/更新时写入）")


class ExternalExchangeResponse(BaseModel):
    """服务器间换票成功响应，仅包含短时登录码和有效期。"""

    login_code: str = Field(description="一次性浏览器登录码")
    expires_in: int = Field(description="登录码有效期，单位为秒")


def _failure_reason(exc: PermissionError) -> str:
    """把固定异常标记映射为稳定审计原因码，不回传用户输入。"""
    return _FAILURE_REASONS.get(str(exc), "bad_request")


@router.post(
    "/external/exchange",
    response_model=ExternalExchangeResponse,
    summary="External trusted SSO exchange",
    description=(
        "受信外部系统免登换票：无需鉴权，以共享密钥的 HMAC-SHA256 签名换取 "
        "60 秒有效的一次性登录码，不直接返回 JWT。共享密钥加密存放在服务端，"
        "可在管理 → 用户中更新 external 提供商密钥轮换（旧签名立即失效）。"
        "时间戳须在 ±300 秒窗口内，nonce 一次性有效；用户不存在时按默认角色自动开户。"
        "外部系统应将浏览器重定向到 /login/external#code=<login_code>&redirect=<站内路径>，"
        "交接页再调用 POST /api/auth/oidc/exchange 换取会话。不要把 access_token 放进 URL。"
    ),
)
async def external_exchange(
    body: ExternalExchangeBody, request: Request, server: Any = Depends(get_server)
) -> ExternalExchangeResponse:
    """校验 HMAC 后返回登录码；失败原因只写日志与审计。"""
    # 使用独立失败预算，按用户名和可信客户端 IP 节流。
    throttle = server.external_login_throttle
    client_ip = resolve_client_ip(request)
    _raise_if_throttled(throttle.retry_after(body.username, client_ip))
    try:
        login_code = await server.sso_service.external_login(
            app_id=body.app_id,
            username=body.username,
            timestamp=body.timestamp,
            nonce=body.nonce,
            signature=body.signature,
            display_name=body.display_name,
            email=body.email,
        )
    except ValueError as exc:
        # 配置问题不消耗爆破预算，对外仍使用统一认证失败响应。
        logger.info("external login rejected: %s", exc)
        reason = "misconfigured" if "misconfigured" in str(exc) else "disabled"
        server.services.audit_repo.write(
            actor=body.username,
            action="auth.external_failed",
            target=body.username,
            payload=reason,
        )
        raise OctopError.localized(ErrorCode.AUTH_FAILED) from exc
    except PermissionError as exc:
        logger.info("external login rejected: %s", exc)
        throttle.record_failure(body.username, client_ip)
        server.services.audit_repo.write(
            actor=body.username,
            action="auth.external_failed",
            target=body.username,
            payload=_failure_reason(exc),
        )
        raise OctopError.localized(ErrorCode.AUTH_FAILED) from exc
    # 清除当前账号计数，保留 IP 维度的喷洒攻击预算。
    throttle.clear(body.username, client_ip)
    return ExternalExchangeResponse(login_code=login_code, expires_in=LOGIN_CODE_TTL_SECONDS)
