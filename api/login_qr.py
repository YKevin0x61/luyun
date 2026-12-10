#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""/api/login-qr —— 扫码登录的 HTTP 面（ADR 0173）。

两个角色、五类调用：

* **展示端**（电脑）：`/config` → `POST /tickets` → 反复 `POST /tickets/{id}/status`。
  最后那一步在票被确认时顺手把会话 cookie 写进**电脑自己**的响应里。
* **扫码端**（手机）：打开 `/qr-confirm?t=...&p=...`，前端调 `GET .../peek` 看票，
  然后 `POST .../scan` → `POST .../confirm`（或 `/reject`）。

票的推进全在 `services/login_qr.py`，这里只做三件事：开关、限流、身份解析。
**身份解析不新增规则**：管理端会话就是 `services/auth_service.validate_session_id`，
员工会话就是 `EmployeeAccounts.get_staff_session` —— 与既有入口同一把尺子，
所以「扫码登录发出来的会话」与「密码登录发出来的会话」在后续请求里完全等价。
"""

from __future__ import annotations

import logging
import math
import time
from collections import defaultdict
from typing import Any, Dict, List, Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel

from api.security import verify_admin_token
from config import settings
from database import DatabaseManager, get_db
from services import login_qr
from services.identity import login_limits

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/login-qr", tags=["login-qr"])

#: 建票限流。**按 IP 数，而门店整个网络就是一个 IP**：店长、员工、测试用的电脑
#: 共用同一只桶，所以阈值不能照着「一个人一分钟几次」定。60 次/10 分钟 ≈ 每分钟 6 次，
#: 正常登录远用不到（一张票 120 秒、面板还会复用 sessionStorage 里的旧票），
#: 但足够挡住刷接口造垃圾票。超限会带 Retry-After，面板据此倒计时而不是干等。
QR_CREATE_WINDOW_SECONDS = 600
QR_CREATE_MAX_PER_IP = 60
qr_create_events: Dict[str, List[float]] = defaultdict(list)

_PURPOSES = {"admin", "staff"}

_ERROR_STATUS = {
    "not_found": 404,
    "expired": 410,
    "closed": 409,
    "taken": 409,
    "identity_mismatch": 403,
    "identity_required": 401,
}
_ERROR_DETAIL = {
    "not_found": "二维码不存在或已失效，请在电脑上刷新后重试",
    "expired": "二维码已过期，请在电脑上点击刷新",
    "closed": "这张二维码已经不能再使用了",
    "taken": "这张二维码已经被另一个账号扫描了，请在电脑上刷新二维码后重新扫",
    "identity_mismatch": "登录身份与二维码不匹配，请换一个账号扫码",
    "identity_required": "请先登录后再确认",
}


# ── 基础设施 ────────────────────────────────────────────────────────────────


def _get_accounts():
    from main import employee_accounts

    if employee_accounts is None:
        raise HTTPException(status_code=500, detail="员工账号未初始化")
    return employee_accounts


def _client_ip(request: Request) -> str:
    """同 `api/auth.py` 的口径：反代给的 X-Forwarded-For 优先。"""
    forwarded = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    if forwarded:
        return forwarded
    return request.client.host if request.client else ""


async def _switch_state(db: DatabaseManager) -> Dict[str, Any]:
    """总开关的三层取值，一次读清（`/config` 与 `/settings` 共用）。

    * `deploy_enabled` —— 部署配置（`QR_LOGIN_ENABLED`），**硬闸**；
    * `runtime_enabled` —— 管理端在设置页拨过的那一档，没拨过是 None；
    * `enabled` —— 两者相与，也就是登录页该不该出现入口。
    """
    deploy_enabled = bool(settings.QR_LOGIN_ENABLED)
    runtime_enabled = await login_qr.stored_switch(db)
    enabled = deploy_enabled and (True if runtime_enabled is None else bool(runtime_enabled))
    return {
        "enabled": enabled,
        "deploy_enabled": deploy_enabled,
        "runtime_enabled": runtime_enabled,
    }


async def _ensure_enabled(db: DatabaseManager) -> None:
    if not (await _switch_state(db))["enabled"]:
        raise HTTPException(status_code=403, detail="扫码登录未开启")


def _normalize_purpose(value: str) -> str:
    purpose = (value or "").strip().lower()
    if purpose not in _PURPOSES:
        raise HTTPException(status_code=400, detail="purpose 只能是 admin 或 staff")
    return purpose


def _http_error(exc: login_qr.LoginQrError) -> HTTPException:
    status = _ERROR_STATUS.get(exc.code, 400)
    return HTTPException(status_code=status, detail=_ERROR_DETAIL.get(exc.code, exc.code))


def _limit_create(ip: str) -> None:
    now = time.time()
    login_limits.prune(
        qr_create_events,
        now,
        window_seconds=QR_CREATE_WINDOW_SECONDS,
        max_tracked=login_limits.STAFF_MAX_TRACKED_KEYS,
    )
    key = f"qr:{ip or 'unknown'}"
    hit = login_limits.check(
        qr_create_events, [key], [QR_CREATE_MAX_PER_IP], window_seconds=QR_CREATE_WINDOW_SECONDS, now=now
    )
    if hit:
        # 最早那次创建滚出窗口时才会空出名额 —— 把等待时间算准，前端就能倒计时，
        # 而不是让人对着「请稍后再试」反复点。Retry-After 同时给 HTTP 客户端。
        stamps = qr_create_events.get(hit) or []
        oldest = min(stamps) if stamps else now
        retry_after = max(1, int(math.ceil(QR_CREATE_WINDOW_SECONDS - (now - oldest))))
        raise HTTPException(
            status_code=429,
            detail=f"二维码创建太频繁，请 {retry_after} 秒后再试（同一网络共用额度）",
            headers={"Retry-After": str(retry_after)},
        )
    login_limits.record(qr_create_events, [key], now=now)


# ── 身份解析（复用既有会话判据，不新增规则）────────────────────────────────


async def _staff_actor(request: Request) -> Optional[Dict[str, Any]]:
    session_id = request.cookies.get(settings.STAFF_SESSION_COOKIE_NAME)
    if not session_id:
        return None
    try:
        employee = await _get_accounts().get_staff_session(session_id)
    except Exception:  # pragma: no cover - 库没连上时按「未登录」处理，不阻塞确认页
        logger.warning("扫码登录解析员工会话失败", exc_info=True)
        return None
    if not employee:
        return None
    return {
        "kind": "staff",
        "ref": str(employee.get("id") or ""),
        "name": str(employee.get("name") or ""),
        "session_id": session_id,
    }


async def _admin_actor(request: Request) -> Optional[Dict[str, Any]]:
    session_id = request.cookies.get(settings.SESSION_COOKIE_NAME)
    if not session_id:
        return None
    from services import auth_service

    try:
        valid = await auth_service.validate_session_id(session_id)
        if not valid:
            return None
        username = await auth_service.get_admin_username()
    except Exception:  # pragma: no cover - 同上
        logger.warning("扫码登录解析管理端会话失败", exc_info=True)
        return None
    return {
        "kind": "admin",
        "ref": "1",
        "name": str(username or "管理员"),
        "session_id": session_id,
    }


async def _resolve_actors(request: Request) -> Dict[str, Dict[str, Any]]:
    """这台浏览器上所有可用身份（kind → actor）。

    两套 cookie 同域同 path，同一个浏览器可能同时持有（超管也是员工），
    所以按票的 purpose 取对应的那一个，而不是「先试到哪个算哪个」。
    """
    actors: Dict[str, Dict[str, Any]] = {}
    staff = await _staff_actor(request)
    if staff:
        actors["staff"] = staff
    admin = await _admin_actor(request)
    if admin:
        actors["admin"] = admin
    return actors


async def _actor_for(request: Request, ticket_id: str, *, scanned: bool) -> Dict[str, Any]:
    """按票选身份：确认/拒绝要选**锁票的那个**，扫码要选**票的 purpose**。"""
    try:
        view = await login_qr.peek(ticket_id)
    except login_qr.LoginQrError as exc:
        raise _http_error(exc) from exc
    kind = (view.get("scanned_by") or {}).get("kind") if scanned else None
    kind = kind or view.get("purpose") or ""
    actor = (await _resolve_actors(request)).get(kind)
    if actor is None:
        raise HTTPException(status_code=401, detail=_ERROR_DETAIL["identity_required"])
    return actor


# ── 领会话 ──────────────────────────────────────────────────────────────────


async def _issue_session(kind: str, ref: str, remember: bool) -> Optional[Dict[str, Any]]:
    """按票上记的身份发一条会话 —— 与密码登录走的是同一个签发函数。"""
    if kind == "admin":
        from services import auth_service

        session_id, _expires_at = await auth_service.create_session(remember=remember)
        return {"kind": "admin", "session_id": session_id, "persistent": bool(remember)}
    if kind == "staff":
        try:
            employee_id = int(ref)
        except (TypeError, ValueError):
            return None
        data = await _get_accounts().issue_session(employee_id, remember=remember)
        if not data:
            return None
        return {"kind": "staff", "session_id": data["session_id"], "persistent": bool(remember)}
    return None


def _attach_cookie(response: Response, session: Dict[str, Any]) -> None:
    """把会话写进**展示端**这一次响应。

    形状与密码登录共用同一处函数（`api/auth.py` / `api/hygiene.py` 的
    `_set_session_cookie` / `_set_staff_cookie`）—— 自己再写一份就会漂成
    两套 Max-Age 与 SameSite 策略。
    """
    from api.auth import _set_session_cookie
    from api.hygiene import _set_staff_cookie

    if session.get("kind") == "staff":
        _set_staff_cookie(response, session["session_id"], bool(session.get("persistent")))
    else:
        _set_session_cookie(response, session["session_id"], bool(session.get("persistent")))


# ── 请求体 ──────────────────────────────────────────────────────────────────


class TicketCreateIn(BaseModel):
    purpose: str


class PollIn(BaseModel):
    claim_secret: str
    remember: bool = False


class AbortIn(BaseModel):
    claim_secret: str


class LoginQrSwitchIn(BaseModel):
    enabled: bool


# ── 端点 ────────────────────────────────────────────────────────────────────


@router.get("/config")
async def get_config(db: DatabaseManager = Depends(get_db)) -> Dict[str, Any]:
    """登录页用它决定要不要显示「扫码登录」入口。**关掉时也回 200**。"""
    state = await _switch_state(db)
    return {
        **state,
        "ttl_seconds": int(settings.QR_LOGIN_TTL_SECONDS),
        "claim_window_seconds": int(settings.QR_LOGIN_CLAIM_WINDOW_SECONDS),
        # 空串 = 前端用 window.location.origin（反代下比 request.base_url 可靠）
        "base_url": (settings.ADMIN_BASE_URL or "").rstrip("/"),
    }


@router.get("/settings")
async def get_login_qr_settings(
    db: DatabaseManager = Depends(get_db),
    _admin: str = Depends(verify_admin_token),
) -> Dict[str, Any]:
    """设置页读开关。**被关掉时照回 200** —— 不然就没人能把它拨回来。"""
    state = await _switch_state(db)
    return {
        **state,
        "ttl_seconds": int(settings.QR_LOGIN_TTL_SECONDS),
        "claim_window_seconds": int(settings.QR_LOGIN_CLAIM_WINDOW_SECONDS),
        "updated_at": await db.settings_updated_at(login_qr.SWITCH_KEY),
    }


@router.put("/settings")
async def update_login_qr_settings(
    payload: LoginQrSwitchIn,
    db: DatabaseManager = Depends(get_db),
    _admin: str = Depends(verify_admin_token),
) -> Dict[str, Any]:
    """拨开关。部署配置关着时拒绝写：写进去也不会生效，只会让人以为拨开了。"""
    if not bool(settings.QR_LOGIN_ENABLED):
        raise HTTPException(
            status_code=409,
            detail="扫码登录已在部署配置中关闭（QR_LOGIN_ENABLED=false），需要改环境变量并重启服务",
        )
    saved = await login_qr.set_enabled(db, payload.enabled)
    if not saved:
        raise HTTPException(status_code=500, detail="保存失败，请稍后重试")
    logger.info("扫码登录开关已%s", "开启" if payload.enabled else "关闭")
    state = await _switch_state(db)
    return {
        **state,
        "ttl_seconds": int(settings.QR_LOGIN_TTL_SECONDS),
        "claim_window_seconds": int(settings.QR_LOGIN_CLAIM_WINDOW_SECONDS),
        "updated_at": await db.settings_updated_at(login_qr.SWITCH_KEY),
    }


@router.post("/tickets", status_code=201)
async def create_ticket(
    payload: TicketCreateIn, request: Request, db: DatabaseManager = Depends(get_db)
) -> Dict[str, Any]:
    """展示端建票。匿名可调（还没有会话可带），按 IP 限流。"""
    await _ensure_enabled(db)
    purpose = _normalize_purpose(payload.purpose)
    ip = _client_ip(request)
    _limit_create(ip)
    try:
        data = await login_qr.new_ticket(
            purpose,
            client_ip=ip,
            client_ua=request.headers.get("user-agent") or "",
        )
    except login_qr.LoginQrUnavailable as exc:
        raise HTTPException(status_code=503, detail="数据库还没就绪") from exc
    data["confirm_path"] = f"/qr-confirm?t={quote(data['ticket_id'])}&p={purpose}"
    return data


@router.post("/tickets/{ticket_id}/status")
async def poll_ticket(
    ticket_id: str, payload: PollIn, response: Response, db: DatabaseManager = Depends(get_db)
) -> Dict[str, Any]:
    """展示端轮询。**确认后的第一次调用会顺带领会话并 Set-Cookie。**"""
    await _ensure_enabled(db)
    try:
        data = await login_qr.poll(
            ticket_id,
            payload.claim_secret,
            remember=bool(payload.remember),
            issue=_issue_session,
        )
    except login_qr.LoginQrError as exc:
        raise _http_error(exc) from exc
    except login_qr.LoginQrUnavailable as exc:
        raise HTTPException(status_code=503, detail="数据库还没就绪") from exc
    session = data.pop("session", None)
    if session:
        _attach_cookie(response, session)
    data["session_issued"] = bool(session)
    return data


@router.get("/tickets/{ticket_id}/peek")
async def peek_ticket(
    ticket_id: str, request: Request, db: DatabaseManager = Depends(get_db)
) -> Dict[str, Any]:
    """确认页读票。未登录也回 200：前端要据此决定「跳登录」还是「显示确认」。"""
    await _ensure_enabled(db)
    # 身份先解析、再读票：票要回答「是不是锁在我名下」（`by_me`），而这件事只有
    # 完整 actor（kind + ref）算得准 —— 两名员工都是 staff，按 kind 比会认错人。
    actors = await _resolve_actors(request)
    try:
        view = await login_qr.peek(ticket_id, actors)
    except login_qr.LoginQrError as exc:
        raise _http_error(exc) from exc
    except login_qr.LoginQrUnavailable as exc:
        raise HTTPException(status_code=503, detail="数据库还没就绪") from exc
    actor = actors.get(view.get("purpose") or "")
    if actor is not None:
        view["identity"] = {"kind": actor["kind"], "name": actor["name"]}
    else:
        view["identity"] = None
    # 错误身份的提示要用到它：前端据此说「这张码要用超管/员工身份扫」。
    view["signed_in_kinds"] = sorted(actors.keys())
    return view


@router.post("/tickets/{ticket_id}/scan")
async def scan_ticket(
    ticket_id: str, request: Request, db: DatabaseManager = Depends(get_db)
) -> Dict[str, Any]:
    """扫码端锁票。purpose 与身份不符时 403 且不改票。"""
    await _ensure_enabled(db)
    actor = await _actor_for(request, ticket_id, scanned=False)
    try:
        return await login_qr.claim(ticket_id, actor)
    except login_qr.LoginQrError as exc:
        raise _http_error(exc) from exc
    except login_qr.LoginQrUnavailable as exc:
        raise HTTPException(status_code=503, detail="数据库还没就绪") from exc


@router.post("/tickets/{ticket_id}/confirm")
async def confirm_ticket(
    ticket_id: str, request: Request, db: DatabaseManager = Depends(get_db)
) -> Dict[str, Any]:
    await _ensure_enabled(db)
    actor = await _actor_for(request, ticket_id, scanned=True)
    try:
        return await login_qr.confirm(ticket_id, actor)
    except login_qr.LoginQrError as exc:
        raise _http_error(exc) from exc
    except login_qr.LoginQrUnavailable as exc:
        raise HTTPException(status_code=503, detail="数据库还没就绪") from exc


@router.post("/tickets/{ticket_id}/reject")
async def reject_ticket(
    ticket_id: str, request: Request, db: DatabaseManager = Depends(get_db)
) -> Dict[str, Any]:
    await _ensure_enabled(db)
    actor = await _actor_for(request, ticket_id, scanned=True)
    try:
        return await login_qr.reject(ticket_id, actor)
    except login_qr.LoginQrError as exc:
        raise _http_error(exc) from exc
    except login_qr.LoginQrUnavailable as exc:
        raise HTTPException(status_code=503, detail="数据库还没就绪") from exc


@router.post("/tickets/{ticket_id}/abort")
async def abort_ticket(
    ticket_id: str, payload: AbortIn, db: DatabaseManager = Depends(get_db)
) -> Dict[str, Any]:
    """展示端取消。凭 claim_secret，不需要会话（电脑此刻通常还没登录）。"""
    await _ensure_enabled(db)
    try:
        return await login_qr.abort(ticket_id, payload.claim_secret)
    except login_qr.LoginQrError as exc:
        raise _http_error(exc) from exc
    except login_qr.LoginQrUnavailable as exc:
        raise HTTPException(status_code=503, detail="数据库还没就绪") from exc
