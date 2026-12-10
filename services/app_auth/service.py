#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""App 端会话令牌（ADR 0172）：登录、轮换、校验、撤销、会话列表。

两类主体共用一张 `app_sessions` 表：`staff`（hygiene_employees）与 `admin`
（admin_user，恒 id=1）。令牌本身是 `secrets.token_urlsafe(32)`，库里只存
sha256 —— 拿到库或备份也还原不出可用令牌。

**轮换**：每次 refresh 都换一对新令牌并覆盖同一行的哈希，旧 refresh 立刻作废。
因此 refresh 是单次有效的；客户端必须用返回值里的新 refresh 继续。

这里只做数据与服务层，不 import FastAPI：HTTP 形状在 api/app_auth.py，
四道门（cookie / 员工 / 任意身份 / 管理端）在 api/security.py。
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from database import CHINA_TZ
from db_core.write_gate import write_unit
from services import auth_service
from services.identity.accounts import EmployeeAccounts

logger = logging.getLogger(__name__)

SUBJECT_STAFF = "staff"
SUBJECT_ADMIN = "admin"

# access 统一 2 小时：短到泄漏也撑不了多久，长到一次班中不用反复刷新。
ACCESS_TTL = {"staff": timedelta(hours=2), "admin": timedelta(hours=2)}
# refresh：员工 60 天（BYOD 手机，不常用也不至于每周重登）；超管 14 天（高权限，
# 收紧一点）。两者都是滚动有效期 —— 每次 refresh 重新计时。
REFRESH_TTL = {"staff": timedelta(days=60), "admin": timedelta(days=14)}

# last_seen_at 的刷新节流：每个 Bearer 请求都写一次库没必要，5 分钟粒度足够
# 判断「这台设备最近还在用」。与员工 cookie 会话同一个值。
LAST_SEEN_REFRESH_SECONDS = 300


class AppAuthError(Exception):
    """服务层错误；`code` 由 API 层翻译成 HTTP 状态与中文文案。"""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class AppSession:
    """一次已解析的 access 令牌（不含任何哈希）。"""

    id: str
    subject_kind: str
    tenant_id: int
    employee_id: Optional[int]
    admin_user_id: Optional[int]
    access_expires_at: datetime
    refresh_expires_at: datetime
    device_name: str = ""
    platform: str = ""
    app_version: str = ""

    @property
    def subject_id(self) -> int:
        return int(self.employee_id if self.subject_kind == SUBJECT_STAFF else self.admin_user_id)


def _db():
    from services.app_runtime import get_runtime

    runtime = get_runtime()
    if runtime is None or runtime.db is None:
        raise AppAuthError("db_unavailable")
    return runtime.db


def _conn():
    # auth 是共享同一业务库连接的表名之一；这里只需要一个 DatabaseConnection。
    return _db().table("auth").conn


def _now() -> datetime:
    """单独成函数，测试用 monkeypatch 拨表（过期、轮换、闲置）。"""
    return datetime.now(CHINA_TZ)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _parse_stamp(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        stamp = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=CHINA_TZ)
    return stamp


def _iso(moment: datetime) -> str:
    return moment.isoformat()


def _new_token() -> str:
    return secrets.token_urlsafe(32)


def _session_from_row(row: Dict[str, Any]) -> AppSession:
    return AppSession(
        id=str(row["session_id"]),
        subject_kind=str(row["subject_kind"]),
        tenant_id=int(row.get("tenant_id") or 1),
        employee_id=int(row["employee_id"]) if row.get("employee_id") is not None else None,
        admin_user_id=int(row["admin_user_id"]) if row.get("admin_user_id") is not None else None,
        access_expires_at=_parse_stamp(row["access_expires_at"]) or _now(),
        refresh_expires_at=_parse_stamp(row["refresh_expires_at"]) or _now(),
        device_name=str(row.get("device_name") or ""),
        platform=str(row.get("platform") or ""),
        app_version=str(row.get("app_version") or ""),
    )


async def _fetch_by_access(token: str) -> Optional[Dict[str, Any]]:
    if not token:
        return None
    cur = await _conn().execute("SELECT * FROM app_sessions WHERE access_hash = ?", (_hash(token),))
    row = await cur.fetchone()
    return dict(row) if row is not None else None


async def _fetch_by_refresh(token: str) -> Optional[Dict[str, Any]]:
    if not token:
        return None
    cur = await _conn().execute("SELECT * FROM app_sessions WHERE refresh_hash = ?", (_hash(token),))
    row = await cur.fetchone()
    return dict(row) if row is not None else None


async def _tenant_of_employee(employee_id: int) -> int:
    cur = await _conn().execute("SELECT tenant_id FROM hygiene_employees WHERE id = ?", (employee_id,))
    row = await cur.fetchone()
    return int(row["tenant_id"]) if row is not None and row["tenant_id"] is not None else 1


async def _insert_session(
    *,
    session_id: str,
    tenant_id: int,
    subject_kind: str,
    subject_id: int,
    access_hash: str,
    refresh_hash: str,
    access_expires_at: datetime,
    refresh_expires_at: datetime,
    device_name: str,
    platform: str,
    app_version: str,
) -> None:
    now = _now()
    async with write_unit(_conn()) as conn:
        await conn.execute(
            """INSERT INTO app_sessions
               (session_id, tenant_id, subject_kind, employee_id, admin_user_id,
                access_hash, refresh_hash, access_expires_at, refresh_expires_at,
                last_seen_at, revoked_at, device_name, platform, app_version, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?)""",
            (
                session_id,
                tenant_id,
                subject_kind,
                subject_id if subject_kind == SUBJECT_STAFF else None,
                subject_id if subject_kind == SUBJECT_ADMIN else None,
                access_hash,
                refresh_hash,
                _iso(access_expires_at),
                _iso(refresh_expires_at),
                _iso(now),
                device_name or "",
                platform or "",
                app_version or "",
                _iso(now),
            ),
        )


def _token_payload(access: str, refresh: str, kind: str, identity: Dict[str, Any], session: AppSession) -> Dict[str, Any]:
    now = _now()
    return {
        "access_token": access,
        "refresh_token": refresh,
        "token_type": "bearer",
        "expires_in": max(0, int((session.access_expires_at - now).total_seconds())),
        "refresh_expires_in": max(0, int((session.refresh_expires_at - now).total_seconds())),
        "session": {
            "id": session.id,
            "device_name": session.device_name,
            "platform": session.platform,
            "app_version": session.app_version,
        },
        "identity": {"kind": kind, **identity},
    }


async def staff_employee(employee_id: int) -> Optional[Dict[str, Any]]:
    """员工当前投影；查不到 / 未批准 / 已离职 → None。

    鉴权层要的是投影本身（喂 `SessionIdentity.staff`），不要下面那个给 HTTP
    响应套壳的形状 —— 路由模块按 dict 键读身份是分层守卫禁止的（ADR 0170 §6）。

    用**卫生那份员工身份**（`HygieneEmployeeAccounts`）而不是基类：基类的
    `_session_extras` 是空实现，卫生子类才有「今天的班次 / 工作区」。令牌只证明
    「这个 employee_id 登过」，员工端要的身份跟 cookie 会话是同一份，换了实现就会
    出现「网页里能交卫生、App 里清单空着」这种只在一种客户端复现的洞。
    """
    from services.hygiene.accounts import (  # 延迟导入：app_auth 是通用鉴权，别在导入期拉进卫生
        HygieneEmployeeAccounts,
    )

    return await HygieneEmployeeAccounts(_db()).get_employee_identity(employee_id)


async def staff_identity(employee_id: int) -> Optional[Dict[str, Any]]:
    """登录 / me 响应里的 identity 段：{"employee": 投影}。"""
    employee = await staff_employee(employee_id)
    if employee is None:
        return None
    return {"employee": employee}


async def login(
    *,
    kind: str,
    identifier: str,
    password: str,
    device_name: str = "",
    platform: str = "",
    app_version: str = "",
) -> Dict[str, Any]:
    """手机号+密码（员工）或用户名+密码（超管）换一对令牌。"""
    kind = (kind or "").strip().lower()
    if kind not in (SUBJECT_STAFF, SUBJECT_ADMIN):
        raise AppAuthError("invalid_kind")
    identifier = (identifier or "").strip()
    if kind == SUBJECT_STAFF:
        employee = await EmployeeAccounts(_db()).authenticate(identifier, password)
        if employee is None:
            raise AppAuthError("invalid_credentials")
        subject_id = int(employee["id"])
        tenant_id = await _tenant_of_employee(subject_id)
        identity = {"employee": employee}
    else:
        admin = await auth_service.authenticate(identifier, password)
        if admin is None:
            raise AppAuthError("invalid_credentials")
        subject_id = 1
        tenant_id = 1
        identity = {"username": admin["username"]}
    now = _now()
    access, refresh = _new_token(), _new_token()
    session = AppSession(
        id=secrets.token_urlsafe(16),
        subject_kind=kind,
        tenant_id=tenant_id,
        employee_id=subject_id if kind == SUBJECT_STAFF else None,
        admin_user_id=subject_id if kind == SUBJECT_ADMIN else None,
        access_expires_at=now + ACCESS_TTL[kind],
        refresh_expires_at=now + REFRESH_TTL[kind],
        device_name=device_name or "",
        platform=platform or "",
        app_version=app_version or "",
    )
    await _insert_session(
        session_id=session.id,
        tenant_id=tenant_id,
        subject_kind=kind,
        subject_id=subject_id,
        access_hash=_hash(access),
        refresh_hash=_hash(refresh),
        access_expires_at=session.access_expires_at,
        refresh_expires_at=session.refresh_expires_at,
        device_name=session.device_name,
        platform=session.platform,
        app_version=session.app_version,
    )
    return _token_payload(access, refresh, kind, identity, session)


async def refresh(refresh_token: str) -> Dict[str, Any]:
    """用 refresh 换新的一对令牌；旧的立即作废（单次有效）。"""
    row = await _fetch_by_refresh(refresh_token)
    if row is None or row.get("revoked_at"):
        raise AppAuthError("invalid_refresh")
    now = _now()
    refresh_expires = _parse_stamp(row["refresh_expires_at"]) or now
    if now >= refresh_expires:
        await _revoke_by_id(str(row["session_id"]))
        raise AppAuthError("invalid_refresh")
    kind = str(row["subject_kind"])
    subject_id = int(row["employee_id"] if kind == SUBJECT_STAFF else row["admin_user_id"])
    identity = await staff_identity(subject_id) if kind == SUBJECT_STAFF else None
    if kind == SUBJECT_STAFF and identity is None:
        # 员工在令牌有效期内被撤批准 / 离职：refresh 也不能续命。
        await _revoke_by_id(str(row["session_id"]))
        raise AppAuthError("invalid_refresh")
    if kind == SUBJECT_ADMIN:
        username = await auth_service.get_admin_username()
        if not username:
            await _revoke_by_id(str(row["session_id"]))
            raise AppAuthError("invalid_refresh")
        identity = {"username": username}
    access, new_refresh = _new_token(), _new_token()
    access_expires = now + ACCESS_TTL[kind]
    new_refresh_expires = now + REFRESH_TTL[kind]
    async with write_unit(_conn()) as conn:
        await conn.execute(
            """UPDATE app_sessions
               SET access_hash = ?, refresh_hash = ?, access_expires_at = ?,
                   refresh_expires_at = ?, last_seen_at = ?
               WHERE session_id = ?""",
            (
                _hash(access),
                _hash(new_refresh),
                _iso(access_expires),
                _iso(new_refresh_expires),
                _iso(now),
                str(row["session_id"]),
            ),
        )
    session = AppSession(
        id=str(row["session_id"]),
        subject_kind=kind,
        tenant_id=int(row.get("tenant_id") or 1),
        employee_id=int(row["employee_id"]) if row.get("employee_id") is not None else None,
        admin_user_id=int(row["admin_user_id"]) if row.get("admin_user_id") is not None else None,
        access_expires_at=access_expires,
        refresh_expires_at=new_refresh_expires,
        device_name=str(row.get("device_name") or ""),
        platform=str(row.get("platform") or ""),
        app_version=str(row.get("app_version") or ""),
    )
    return _token_payload(access, new_refresh, kind, identity or {}, session)


async def resolve_access(access_token: str) -> Optional[AppSession]:
    """解析 Bearer access：不存在 / 已撤销 / 已过期 → None；命中则节流续 last_seen。"""
    row = await _fetch_by_access(access_token)
    if row is None or row.get("revoked_at"):
        return None
    now = _now()
    expires = _parse_stamp(row["access_expires_at"]) or now
    if now >= expires:
        return None
    session = _session_from_row(row)
    last_seen = _parse_stamp(row.get("last_seen_at")) or now
    if (now - last_seen).total_seconds() >= LAST_SEEN_REFRESH_SECONDS:
        async with write_unit(_conn()) as conn:
            await conn.execute(
                "UPDATE app_sessions SET last_seen_at = ? WHERE session_id = ?",
                (_iso(now), session.id),
            )
    return session


async def logout(access_token: str) -> None:
    row = await _fetch_by_access(access_token)
    if row is not None:
        await _revoke_by_id(str(row["session_id"]))


async def _revoke_by_id(session_id: str) -> None:
    now = _iso(_now())
    async with write_unit(_conn()) as conn:
        await conn.execute(
            "UPDATE app_sessions SET revoked_at = ? WHERE session_id = ? AND revoked_at IS NULL",
            (now, session_id),
        )


async def list_sessions(kind: str, subject_id: int, current_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """本人仍在有效期内的会话（不含任何哈希）。current 标记当前这一条。"""
    column = "employee_id" if kind == SUBJECT_STAFF else "admin_user_id"
    cur = await _conn().execute(
        f"""SELECT session_id, device_name, platform, app_version, created_at, last_seen_at,
                   access_expires_at, refresh_expires_at
            FROM app_sessions
            WHERE subject_kind = ? AND {column} = ? AND revoked_at IS NULL
              AND refresh_expires_at > ?
            ORDER BY created_at DESC""",
        (kind, subject_id, _iso(_now())),
    )
    rows = await cur.fetchall()
    return [
        {
            "id": str(row["session_id"]),
            "device_name": str(row.get("device_name") or ""),
            "platform": str(row.get("platform") or ""),
            "app_version": str(row.get("app_version") or ""),
            "created_at": row.get("created_at"),
            "last_seen_at": row.get("last_seen_at"),
            "current": str(row["session_id"]) == current_id,
        }
        for row in rows
    ]


async def revoke_session(kind: str, subject_id: int, session_id: str) -> bool:
    """撤销本人的一条会话；不是他的 / 不存在 → False（API 层翻 404，不泄露存在性）。"""
    column = "employee_id" if kind == SUBJECT_STAFF else "admin_user_id"
    async with write_unit(_conn()) as conn:
        cursor = await conn.execute(
            f"""UPDATE app_sessions SET revoked_at = ?
                WHERE session_id = ? AND subject_kind = ? AND {column} = ? AND revoked_at IS NULL""",
            (_iso(_now()), session_id, kind, subject_id),
        )
        return int(getattr(cursor, "rowcount", 0) or 0) > 0


async def revoke_all(kind: str, subject_id: int) -> int:
    """撤销某主体的全部会话（改密码 / 重置密码 / 离职 / 停用）。返回撤销条数。"""
    column = "employee_id" if kind == SUBJECT_STAFF else "admin_user_id"
    async with write_unit(_conn()) as conn:
        cursor = await conn.execute(
            f"""UPDATE app_sessions SET revoked_at = ?
                WHERE subject_kind = ? AND {column} = ? AND revoked_at IS NULL""",
            (_iso(_now()), kind, subject_id),
        )
        return int(getattr(cursor, "rowcount", 0) or 0)
