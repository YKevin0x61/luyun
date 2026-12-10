#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""App 端登录与令牌会话（ADR 0172）。

与浏览器那两套 cookie 并行：这里只发 Bearer 令牌，**不写任何 cookie**。
四道门（管理端 / 员工 / 任意身份 / WebSocket）在 api/security.py，按令牌的
`subject_kind` 各自只认自己那一类主体：员工令牌打管理端、超管令牌打员工端
都必须是 401。

限流不能按入口另起一套桶：App 上试 5 次、网页上再试 5 次等于把上限翻倍，
所以 staff 与 api/hygiene.py 的 `/staff/login` 共用 `login_limits.staff_failures`
（同一组 ip:/phone: 键），admin 与 api/auth.py 共用 `login_limits.admin_failures`。
"""

from __future__ import annotations

import time
from typing import Any, Dict, List

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from api.security import require_app_session
from services import app_auth, auth_service
from services.app_auth import AppAuthError, AppSession
from services.identity import login_limits
from services.identity.accounts import normalize_phone

router = APIRouter(prefix="/api/app/auth", tags=["app-auth"])

# 服务层只抛 code，中文文案与状态码在这里统一翻译；未知 code 不往客户端
# 泄露内部细节，按 400 处理（400 意味着客户端传了服务层不认识的东西）。
_ERRORS = {
    "invalid_kind": (400, "登录类型不正确"),
    "invalid_credentials": (401, "账号或密码错误"),
    "invalid_refresh": (401, "登录已失效，请重新登录"),
    "db_unavailable": (503, "服务正在启动，请稍后重试"),
}


class LoginIn(BaseModel):
    kind: str
    identifier: str
    password: str
    device_name: str = ""
    platform: str = ""
    app_version: str = ""


class RefreshIn(BaseModel):
    refresh_token: str


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _normalize_kind(kind: str) -> str:
    value = (kind or "").strip().lower()
    if value not in (app_auth.SUBJECT_STAFF, app_auth.SUBJECT_ADMIN):
        raise HTTPException(status_code=400, detail="登录类型不正确")
    return value


def _login_keys(request: Request, kind: str, identifier: str) -> List[str]:
    """与网页入口完全相同的键：员工 ip+归一化手机号，超管只看 ip。"""
    ip = _client_ip(request)
    if kind != app_auth.SUBJECT_STAFF:
        return [ip]
    keys = [f"ip:{ip}"]
    normalized = normalize_phone(identifier)
    if normalized:
        keys.append(f"phone:{normalized}")
    return keys


def _check_login_limit(kind: str, keys: List[str]) -> None:
    now = time.time()
    if kind == app_auth.SUBJECT_STAFF:
        login_limits.prune(
            login_limits.staff_failures,
            now,
            window_seconds=login_limits.STAFF_WINDOW_SECONDS,
            max_tracked=login_limits.STAFF_MAX_TRACKED_KEYS,
        )
        limits = [
            login_limits.STAFF_MAX_PER_PHONE
            if key.startswith("phone:")
            else login_limits.STAFF_MAX_PER_IP
            for key in keys
        ]
        if login_limits.check(
            login_limits.staff_failures,
            keys,
            limits,
            window_seconds=login_limits.STAFF_WINDOW_SECONDS,
            now=now,
        ):
            raise HTTPException(status_code=429, detail="尝试次数过多，请稍后再试")
        return
    login_limits.prune(
        login_limits.admin_failures,
        now,
        window_seconds=login_limits.ADMIN_WINDOW_SECONDS,
        max_tracked=login_limits.STAFF_MAX_TRACKED_KEYS,
    )
    if login_limits.check(
        login_limits.admin_failures,
        keys,
        [login_limits.ADMIN_MAX_PER_IP],
        window_seconds=login_limits.ADMIN_WINDOW_SECONDS,
        now=now,
    ):
        raise HTTPException(status_code=429, detail="请求过于频繁，请稍后再试")


def _record_failure(kind: str, keys: List[str]) -> None:
    buckets = (
        login_limits.staff_failures
        if kind == app_auth.SUBJECT_STAFF
        else login_limits.admin_failures
    )
    login_limits.record(buckets, keys)


def _clear_failures(kind: str, keys: List[str]) -> None:
    buckets = (
        login_limits.staff_failures
        if kind == app_auth.SUBJECT_STAFF
        else login_limits.admin_failures
    )
    login_limits.clear(buckets, keys)


def _http_error(exc: AppAuthError) -> HTTPException:
    status, detail = _ERRORS.get(exc.code, (400, "请求无法处理"))
    return HTTPException(status_code=status, detail=detail)


def _session_view(session: AppSession) -> Dict[str, Any]:
    return {
        "id": session.id,
        "device_name": session.device_name,
        "platform": session.platform,
        "app_version": session.app_version,
        "access_expires_at": session.access_expires_at.isoformat(),
        "refresh_expires_at": session.refresh_expires_at.isoformat(),
    }


async def _identity_of(session: AppSession) -> Dict[str, Any]:
    if session.subject_kind == app_auth.SUBJECT_STAFF:
        if session.employee_id is None:
            raise HTTPException(status_code=401, detail="登录已失效，请重新登录")
        identity = await app_auth.staff_identity(session.employee_id)
        if identity is None:
            raise HTTPException(status_code=401, detail="登录已失效，请重新登录")
        return {"kind": app_auth.SUBJECT_STAFF, **identity}
    username = await auth_service.get_admin_username()
    if not username:
        raise HTTPException(status_code=401, detail="登录已失效，请重新登录")
    return {"kind": app_auth.SUBJECT_ADMIN, "username": username}


@router.post("/login")
async def app_login(body: LoginIn, request: Request) -> Dict[str, Any]:
    """手机号+密码（员工）或用户名+密码（超管）换一对令牌。"""
    kind = _normalize_kind(body.kind)
    keys = _login_keys(request, kind, body.identifier)
    _check_login_limit(kind, keys)
    try:
        payload = await app_auth.login(
            kind=kind,
            identifier=body.identifier,
            password=body.password,
            device_name=body.device_name,
            platform=body.platform,
            app_version=body.app_version,
        )
    except AppAuthError as exc:
        # 库没就绪不是密码错，不计入失败桶：否则启动那几秒的请求会把正常用户锁住。
        if exc.code != "db_unavailable":
            _record_failure(kind, keys)
        raise _http_error(exc) from exc
    _clear_failures(kind, keys)
    return payload


@router.post("/refresh")
async def app_refresh(body: RefreshIn) -> Dict[str, Any]:
    """refresh 换新令牌；旧 refresh 用一次就作废（轮换）。"""
    try:
        return await app_auth.refresh(body.refresh_token)
    except AppAuthError as exc:
        raise _http_error(exc) from exc


@router.post("/logout")
async def app_logout(session: AppSession = Depends(require_app_session)) -> Dict[str, bool]:
    """撤销当前会话（幂等：重复退出仍返回成功）。"""
    await app_auth.revoke_session(session.subject_kind, session.subject_id, session.id)
    return {"success": True}


@router.get("/me")
async def app_me(session: AppSession = Depends(require_app_session)) -> Dict[str, Any]:
    """当前令牌对应的身份 + 设备会话信息。"""
    return {"identity": await _identity_of(session), "session": _session_view(session)}


@router.get("/sessions")
async def app_sessions(session: AppSession = Depends(require_app_session)) -> Dict[str, Any]:
    """本人在用的设备列表（不含令牌哈希）。"""
    items = await app_auth.list_sessions(
        session.subject_kind, session.subject_id, current_id=session.id
    )
    return {"sessions": items}


@router.delete("/sessions/{session_id}")
async def app_revoke_session(
    session_id: str,
    session: AppSession = Depends(require_app_session),
) -> Dict[str, bool]:
    """撤销本人的另一台设备。不是他的会话 → 404，不泄露是否存在。"""
    revoked = await app_auth.revoke_session(
        session.subject_kind, session.subject_id, session_id
    )
    if not revoked:
        raise HTTPException(status_code=404, detail="会话不存在")
    return {"success": True}
