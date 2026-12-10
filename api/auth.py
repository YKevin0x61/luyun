#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""门店共享账号登录、Session 与 API Token 管理。"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, field_validator, model_validator

from api.security import require_session, verify_admin_token
from config import settings
from services import app_auth, auth_service
from services.identity import login_limits
from services.identity.accounts import PERSISTENT_SESSION_COOKIE_SECONDS

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/auth", tags=["auth"])

# 超管登录限流与员工登录、App 令牌登录共用一套桶（services/identity/login_limits.py）。
# 桶对象由那边持有，这里只是别名；测试清桶、其它入口计数都落在同一张表上。
_fail_attempts: Dict[str, List[float]] = login_limits.admin_failures
_RATE_LIMIT_WINDOW = login_limits.ADMIN_WINDOW_SECONDS
_RATE_LIMIT_MAX = login_limits.ADMIN_MAX_PER_IP


def _password_error_detail(code: str) -> str:
    lowered = code.lower()
    if "72 bytes" in lowered or "truncate manually" in lowered:
        return "密码过长，请缩短后重试"
    if code == "password_too_short":
        return f"密码至少 {settings.AUTH_MIN_PASSWORD_LENGTH} 位"
    if code == "password_too_long":
        return f"密码过长（最多 {settings.AUTH_MAX_PASSWORD_BYTES} 字节）"
    if code == "passwords_do_not_match":
        return "两次输入的密码不一致"
    return code


class InitIn(BaseModel):
    username: str
    password: str
    confirm_password: str

    @model_validator(mode="after")
    def validate_passwords(self) -> "InitIn":
        if self.password != self.confirm_password:
            raise ValueError("passwords_do_not_match")
        try:
            auth_service.validate_password(self.password)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc
        return self


class LoginIn(BaseModel):
    username: str
    password: str
    remember: bool = False
    issue_api_token: bool = False


class ChangePasswordIn(BaseModel):
    old_password: str
    new_password: str

    @field_validator("new_password")
    @classmethod
    def validate_new_password(cls, value: str) -> str:
        try:
            auth_service.validate_password(value)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc
        return value


class TokenIn(BaseModel):
    label: str = ""


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _check_rate_limit(ip: str) -> None:
    if login_limits.check(
        _fail_attempts,
        [ip],
        [_RATE_LIMIT_MAX],
        window_seconds=_RATE_LIMIT_WINDOW,
    ):
        raise HTTPException(status_code=429, detail="请求过于频繁，请稍后再试")


def _record_failure(ip: str) -> None:
    login_limits.record(_fail_attempts, [ip])


def _clear_failures(ip: str) -> None:
    login_limits.clear(_fail_attempts, [ip])


def _set_session_cookie(response: Response, session_id: str, persistent: bool) -> None:
    """写管理端会话 cookie。

    persistent=True 是永久档：Max-Age 取浏览器上限（400 天），`/api/auth/status`
    探针每次访问再把它续回这个窗口，所以只要还在用就不会因为 cookie 到期掉线；
    False 沿用班次级 8 小时。闲置上限由会话校验负责，与 cookie 时长无关。
    """
    max_age = (
        PERSISTENT_SESSION_COOKIE_SECONDS
        if persistent
        else int(settings.SESSION_TTL_HOURS) * 3600
    )
    response.set_cookie(
        key=settings.SESSION_COOKIE_NAME,
        value=session_id,
        httponly=True,
        samesite="lax",
        path="/",
        max_age=max_age,
        secure=settings.session_cookie_secure,
    )


def _clear_session_cookie(response: Response) -> None:
    response.delete_cookie(settings.SESSION_COOKIE_NAME, path="/")


@router.get("/status")
async def auth_status(request: Request, response: Response) -> Dict[str, Any]:
    session_id = request.cookies.get(settings.SESSION_COOKIE_NAME)
    session_meta: Dict[str, Any] = {}
    logged_in = await auth_service.validate_session_id(
        session_id, session_meta=session_meta
    )
    # 永久档的 cookie 滑动续期：前端路由守卫每次导航都会打这个探针，续期发生在
    # 「用」的时候，所以不新增请求、也不需要在每个鉴权依赖里塞 Response。
    if logged_in and session_meta.get("refreshed") and session_meta.get("persistent"):
        _set_session_cookie(response, session_id, persistent=True)
    username = await auth_service.get_admin_username() if logged_in else None
    return {
        "initialized": await auth_service.is_initialized(),
        "logged_in": logged_in,
        "username": username,
    }


@router.post("/init")
async def auth_init(body: InitIn, request: Request, response: Response) -> Dict[str, bool]:
    ip = _client_ip(request)
    _check_rate_limit(ip)

    if await auth_service.is_initialized():
        _record_failure(ip)
        raise HTTPException(status_code=409, detail="系统已初始化")

    try:
        await auth_service.init_user(body.username, body.password)
    except ValueError as exc:
        _record_failure(ip)
        code = str(exc)
        if code == "already_initialized":
            raise HTTPException(status_code=409, detail="系统已初始化") from exc
        raise HTTPException(status_code=400, detail=_password_error_detail(code)) from exc
    except Exception as exc:
        _record_failure(ip)
        logger.exception("Auth init failed")
        raise HTTPException(
            status_code=400,
            detail=_password_error_detail(str(exc)),
        ) from exc

    session_id, _expires_at = await auth_service.create_session(remember=False)
    _set_session_cookie(response, session_id, persistent=False)
    _clear_failures(ip)
    logger.info("Auth initialized via API from ip=%s user=%s", ip, body.username.strip())
    return {"success": True}


@router.post("/login")
async def auth_login(body: LoginIn, request: Request, response: Response) -> Dict[str, Any]:
    ip = _client_ip(request)
    _check_rate_limit(ip)

    user = await auth_service.authenticate(body.username, body.password)
    if not user:
        _record_failure(ip)
        logger.warning("Login failed from ip=%s username=%s", ip, body.username.strip())
        raise HTTPException(status_code=401, detail="用户名或密码错误")

    session_id, _expires_at = await auth_service.create_session(remember=body.remember)
    _set_session_cookie(response, session_id, persistent=body.remember)
    _clear_failures(ip)
    logger.info("Login success from ip=%s user=%s", ip, user["username"])

    result: Dict[str, Any] = {"success": True}
    if body.issue_api_token:
        plain, _meta = await auth_service.issue_api_token(label="login")
        result["api_token"] = plain
    return result


@router.post("/logout")
async def auth_logout(
    response: Response,
    session_id: str = Depends(require_session),
) -> Dict[str, bool]:
    if session_id.startswith("app:"):
        # 这道门也放 App 超管令牌：logout 要撤的正是那条 app_sessions 行，
        # delete_session 只认浏览器 cookie 会话，拿 "app:<id>" 直接删是空操作。
        await app_auth.revoke_session(app_auth.SUBJECT_ADMIN, 1, session_id[4:])
    else:
        await auth_service.delete_session(session_id)
    _clear_session_cookie(response)
    return {"success": True}


@router.post("/change-password")
async def auth_change_password(
    body: ChangePasswordIn,
    _session_id: str = Depends(require_session),
) -> Dict[str, bool]:
    try:
        await auth_service.change_password(body.old_password, body.new_password)
    except ValueError as exc:
        code = str(exc)
        if code == "invalid_password":
            raise HTTPException(status_code=401, detail="旧密码错误") from exc
        raise HTTPException(status_code=400, detail=_password_error_detail(code)) from exc
    # 改密码 = 所有 App 设备重新登录：旧令牌在 refresh 前还有效，不撤就等于白改。
    # 当前浏览器 cookie 会话不受影响（它不走 app_sessions）。
    revoked = await app_auth.revoke_all(app_auth.SUBJECT_ADMIN, 1)
    logger.info("Password changed via API; revoked %s app session(s)", revoked)
    return {"success": True}


@router.post("/token")
async def auth_create_token(
    body: TokenIn,
    _session_id: str = Depends(require_session),
) -> Dict[str, Any]:
    plain, meta = await auth_service.issue_api_token(label=body.label)
    logger.info("API token issued label=%s", body.label or "")
    return {"success": True, "api_token": plain, **meta}


@router.get("/tokens")
async def auth_list_tokens(
    _session_id: str = Depends(require_session),
) -> Dict[str, List[Dict[str, Any]]]:
    tokens = await auth_service.list_api_tokens()
    safe_tokens = []
    for token in tokens:
        safe_tokens.append({
            "token_hash_prefix": token["token_hash"][:8],
            "label": token.get("label") or "",
            "expires_at": token.get("expires_at"),
            "created_at": token.get("created_at"),
            "revoked_at": token.get("revoked_at"),
        })
    return {"tokens": safe_tokens}


@router.delete("/token/{token_hash_prefix}")
async def auth_revoke_token(
    token_hash_prefix: str,
    _session_id: str = Depends(require_session),
) -> Dict[str, bool]:
    tokens = await auth_service.list_api_tokens()
    matches = [
        token
        for token in tokens
        if token["token_hash"].startswith(token_hash_prefix)
        and not token.get("revoked_at")
    ]
    if not matches:
        raise HTTPException(status_code=404, detail="Token 不存在")
    if len(matches) > 1:
        raise HTTPException(status_code=400, detail="前缀不唯一，请提供更长的 hash 前缀")
    revoked = await auth_service.revoke_api_token(matches[0]["token_hash"])
    if not revoked:
        raise HTTPException(status_code=404, detail="Token 不存在")
    logger.info("API token revoked prefix=%s", token_hash_prefix)
    return {"success": True}


@router.get("/verify", dependencies=[Depends(verify_admin_token)])
async def verify_token() -> Dict[str, bool]:
    return {"ok": True}
