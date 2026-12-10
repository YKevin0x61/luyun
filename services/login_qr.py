#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""扫码登录票据（ADR 0173）。

一张票 = 一次「电脑展示二维码 → 手机扫码确认 → 电脑领会话」的完整往返。

三条硬约束决定了这里的形状：

1. **会话只能落在展示端。** 手机那一下确认只改票据状态，绝不发会话 cookie；
   会话由电脑自己那次轮询的响应 `Set-Cookie`。所以这里的 `poll` 是唯一
   产生会话的地方，而它靠 `claim_secret` 认人。
2. **票一次性。** `claim_secret` 只在创建响应里出现，库里只存 sha256；
   `confirmed → consumed` 是一次带条件的 UPDATE，重放拿不到第二条会话。
3. **服务层不 import FastAPI，也不 import `main`。** 发会话的活由调用方以
   `issue` 回调传进来 —— 这一层只管票据状态机，HTTP 形状在 `api/login_qr.py`。

过期是**惰性**判定的：读的时候比对 `expires_at`，判出来顺手写回 `expired`，
不靠定时任务扫表。清理走 `purge_expired`。
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, Optional

from db_core.write_gate import write_unit

logger = logging.getLogger(__name__)

# ── 票据状态 ────────────────────────────────────────────────────────────────
#: 已出码，还没人扫。
STATUS_PENDING = "pending"
#: 已被某个身份扫到、锁在这张票上，等确认。
STATUS_SCANNED = "scanned"
#: 已确认。此刻展示端可以领会话（领取窗口见 QR_LOGIN_CLAIM_WINDOW_SECONDS）。
STATUS_CONFIRMED = "confirmed"
#: 会话已发给展示端，票作废 —— 重放只能看到这个值，拿不到会话。
STATUS_CONSUMED = "consumed"
#: 被电脑主动取消，或被手机拒绝。
STATUS_CANCELLED = "cancelled"
#: 超过有效期没人完成。惰性判定，判定时写回。
STATUS_EXPIRED = "expired"

#: 还能被推进的状态（过期判定只作用于这两个）。
_OPEN_STATUSES = frozenset({STATUS_PENDING, STATUS_SCANNED})
#: 已经收尾、不可再推进的状态。
_CLOSED_STATUSES = frozenset({STATUS_CONSUMED, STATUS_CANCELLED, STATUS_EXPIRED})

#: 清理时保留的宽限期：过期后再留 1 天，方便排查「刚才那张为什么失效」。
PURGE_GRACE_SECONDS = 24 * 3600


# ── 总开关 ─────────────────────────────────────────────────────────────────
#: `app_settings` 里的键（ADR 0173）。没有这一行 = 跟随部署配置（默认开）。
SWITCH_KEY = "login_qr"


async def stored_switch(db) -> Optional[bool]:
    """运行期开关的**显式**取值：管理端拨过就是 True/False，没拨过是 None。

    与 :func:`is_enabled` 分开：生效值要再叠上部署配置，而管理端界面要能
    分别说清「谁关的」（部署方还是这台机器上的管理员）。
    """
    stored = await db.settings_get_json(SWITCH_KEY, None)
    if isinstance(stored, dict) and isinstance(stored.get("enabled"), bool):
        return bool(stored["enabled"])
    return None


async def is_enabled(db) -> bool:
    """扫码登录当前是否可用。两层，缺一不可：

    * `QR_LOGIN_ENABLED`（部署配置）是**硬闸**：关掉后管理端开关也拨不开；
    * 部署配置开着时，`app_settings` 里的运行期开关说了算（没设过 = 开）。

    读库失败（`settings_get_json` 自己兜底返回 None）按「跟随部署配置」处理：
    宁可让登录页照常出现，也不要因为一次读书失败把入口藏掉。
    """
    from config import settings

    if not bool(settings.QR_LOGIN_ENABLED):
        return False
    explicit = await stored_switch(db)
    return True if explicit is None else explicit


async def set_enabled(db, enabled: bool) -> bool:
    """写运行期开关（upsert）。调用方负责先判部署配置那道硬闸。"""
    return await db.settings_set_json(SWITCH_KEY, {"enabled": bool(enabled)})


class LoginQrUnavailable(Exception):
    """服务还没连上库；接口层翻 503。"""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class LoginQrError(Exception):
    """状态机拒绝：接口层按 :attr:`code` 翻 HTTP。

    * `not_found` —— 票不存在，或 `claim_secret` 对不上（两者故意同码：
      不让人用穷举分辨「没这张票」和「有票但钥匙错」）。
    * `expired` / `closed` / `taken` / `identity_mismatch` / `identity_required`。

    其中 `taken` 专门表示**同一个 kind 里的另一个人先扫到了**（同事的账号比你
    先一步打开这张码）：票还活着、只是锁在别人名下，报 `closed` 会让人以为
    二维码坏了。
    """

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _db():
    from services.app_runtime import get_runtime

    runtime = get_runtime()
    if runtime is None or runtime.db is None:
        return None
    return runtime.db


def _conn():
    """业务库连接。

    表视图只是拿连接的方式（与 `services/app_media.py` 同一写法）：票据表
    和业务表在同一个库里，这层不关心拿的是哪张表的视图。
    """
    db = _db()
    if db is None:
        raise LoginQrUnavailable("db_unavailable")
    return db.table("auth").conn


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    try:
        return value.isoformat()
    except AttributeError:  # pragma: no cover - 驱动给的形状已经变了
        return str(value)


def _as_dt(value: Any) -> Optional[datetime]:
    """把驱动读回来的时间列统一成带时区的 datetime。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


def ticket_hash(secret: str) -> str:
    """`claim_secret` → 入库的 sha256。密钥类值一律不落明文。"""
    return hashlib.sha256((secret or "").encode("utf-8")).hexdigest()


def _secret_matches(secret: str, stored_hash: str) -> bool:
    if not secret or not stored_hash:
        return False
    return hmac.compare_digest(ticket_hash(secret), str(stored_hash))


def _effective_status(row: Dict[str, Any], now: datetime) -> str:
    status = str(row.get("status") or "")
    if status in _OPEN_STATUSES:
        expires_at = _as_dt(row.get("expires_at"))
        if expires_at is not None and now >= expires_at:
            return STATUS_EXPIRED
    return status


def _public(row: Dict[str, Any], status: str) -> Dict[str, Any]:
    """给前端的投影：**绝不带 claim_hash / scanned_by_ref**。

    `scanned_by_ref` 是 employee_id，确认页只需要知道「有人扫了、是谁的名字」，
    不需要别人的工号。
    """
    kind = row.get("scanned_by_kind")
    return {
        "ticket_id": row.get("ticket_id"),
        "purpose": row.get("purpose"),
        "status": status,
        "expires_at": _iso(row.get("expires_at")),
        "scanned_at": _iso(row.get("scanned_at")),
        "scanned_by": {"kind": kind, "name": row.get("scanned_by_name")} if kind else None,
        "login_device": {
            "ip": row.get("client_ip") or "",
            "ua": row.get("client_ua") or "",
        },
    }


def _is_owner(row: Dict[str, Any], actor: Dict[str, Any]) -> bool:
    """这张票锁在不在这个身份上（kind + ref 都要对）。"""
    return (
        str(row.get("scanned_by_kind") or "") == str(actor.get("kind") or "")
        and str(row.get("scanned_by_ref") or "") == str(actor.get("ref") or "")
    )


def _lock_conflict(row: Dict[str, Any], actor: Dict[str, Any]) -> str:
    """票锁在别人名下时报哪个码。

    身份类型不对（员工碰了超管的码）→ `identity_mismatch`，前端要引导换账号；
    同类型但不是本人（同事先扫到了）→ `taken`，前端要引导回电脑刷新。两者
    混成一个 `closed` 的话，人就只能看到一句「不能再使用了」，不知道该动哪边。
    """
    if str(row.get("purpose") or "") != str(actor.get("kind") or ""):
        return "identity_mismatch"
    return "taken"


async def _load(conn, ticket_id: str, *, for_update: bool = False) -> Optional[Dict[str, Any]]:
    sql = "SELECT * FROM login_qr_tickets WHERE ticket_id = ?"
    if for_update:
        sql += " FOR UPDATE"
    cursor = await conn.execute(sql, (ticket_id,))
    row = await cursor.fetchone()
    return dict(row) if row is not None else None


async def _mark_expired(conn, ticket_id: str, now: datetime) -> None:
    await conn.execute(
        "UPDATE login_qr_tickets SET status = 'expired', closed_at = ?, close_reason = 'expired' "
        "WHERE ticket_id = ? AND status IN ('pending', 'scanned')",
        (now, ticket_id),
    )


async def new_ticket(
    purpose: str,
    *,
    client_ip: str = "",
    client_ua: str = "",
    ttl_seconds: Optional[int] = None,
) -> Dict[str, Any]:
    """发一张票，返回 {ticket_id, claim_secret, ...}。

    `claim_secret` 只在这一刻以明文出现，之后库里只有 sha256。
    """
    from config import settings

    ttl = int(ttl_seconds if ttl_seconds is not None else settings.QR_LOGIN_TTL_SECONDS)
    ttl = max(30, min(ttl, 600))
    ticket_id = secrets.token_urlsafe(16)
    claim_secret = secrets.token_urlsafe(32)
    now = _now()
    expires_at = now + timedelta(seconds=ttl)
    async with write_unit(_conn()) as conn:
        await conn.execute(
            "INSERT INTO login_qr_tickets "
            "(ticket_id, claim_hash, purpose, status, expires_at, created_at, client_ip, client_ua) "
            "VALUES (?, ?, ?, 'pending', ?, ?, ?, ?)",
            (ticket_id, ticket_hash(claim_secret), purpose, expires_at, now, client_ip or "", client_ua or ""),
        )
    logger.info("扫码登录票据已创建 purpose=%s ip=%s", purpose, client_ip or "-")
    return {
        "ticket_id": ticket_id,
        "claim_secret": claim_secret,
        "purpose": purpose,
        "ttl_seconds": ttl,
        "expires_at": _iso(expires_at),
    }


async def peek(
    ticket_id: str,
    actors: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """确认页读票据（**不需要 claim_secret**，二维码里本来就有 ticket_id）。

    不锁行、不推进状态：确认页刷新、返回再进都只是看。

    `actors` 是 `{kind: actor}` 映射（调用方一次解析出两边身份）。确认页要回答
    「这张票是不是锁在**我**名下」—— 只有 kind 不够：另一名员工也是 staff，
    拿 kind 比会把别人的票认成自己的，页面就会给出「确认登录」按钮。
    """
    conn = _conn()
    row = await _load(conn, ticket_id)
    if row is None:
        raise LoginQrError("not_found")
    now = _now()
    status = _effective_status(row, now)
    if status == STATUS_EXPIRED and row.get("status") != STATUS_EXPIRED:
        async with write_unit(conn) as tx:
            await _mark_expired(tx, ticket_id, now)
    view = _public(row, status)
    owner = (actors or {}).get(str(row.get("purpose") or ""))
    view["by_me"] = bool(owner) and _is_owner(row, owner)
    return view


async def claim(ticket_id: str, actor: Dict[str, Any]) -> Dict[str, Any]:
    """扫码端锁票（pending → scanned）。

    **先判身份再动票**：purpose 与扫码身份不符时 403 且一个字节都不写 ——
    员工扫了超管的码，票必须原样留在 pending，让真正的那个人还能扫。
    """
    conn = _conn()
    async with write_unit(conn) as tx:
        row = await _load(tx, ticket_id, for_update=True)
        if row is None:
            raise LoginQrError("not_found")
        now = _now()
        status = _effective_status(row, now)
        if status == STATUS_EXPIRED:
            await _mark_expired(tx, ticket_id, now)
            raise LoginQrError("expired")
        if status in _CLOSED_STATUSES:
            raise LoginQrError("closed")
        if status in (STATUS_SCANNED, STATUS_CONFIRMED):
            # 已经锁在某个身份上：只有锁票者本人可以继续（确认页刷新）。
            if not _is_owner(row, actor):
                raise LoginQrError(_lock_conflict(row, actor))
            return _public(row, status)
        if str(row.get("purpose") or "") != str(actor.get("kind") or ""):
            raise LoginQrError("identity_mismatch")
        await tx.execute(
            "UPDATE login_qr_tickets SET status = 'scanned', scanned_at = ?, "
            "scanned_by_kind = ?, scanned_by_ref = ?, scanned_by_name = ? "
            "WHERE ticket_id = ? AND status = 'pending'",
            (now, actor.get("kind"), str(actor.get("ref") or ""), actor.get("name") or "", ticket_id),
        )
        row.update(
            {
                "status": STATUS_SCANNED,
                "scanned_at": now,
                "scanned_by_kind": actor.get("kind"),
                "scanned_by_ref": str(actor.get("ref") or ""),
                "scanned_by_name": actor.get("name") or "",
            }
        )
        logger.info(
            "扫码登录已锁定 ticket=%s kind=%s ref=%s",
            ticket_id,
            actor.get("kind"),
            actor.get("ref"),
        )
        return _public(row, STATUS_SCANNED)


async def confirm(ticket_id: str, actor: Dict[str, Any]) -> Dict[str, Any]:
    """扫码端确认（scanned → confirmed），并把领取窗口延后。"""
    from config import settings

    conn = _conn()
    window = max(10, int(settings.QR_LOGIN_CLAIM_WINDOW_SECONDS))
    async with write_unit(conn) as tx:
        row = await _load(tx, ticket_id, for_update=True)
        if row is None:
            raise LoginQrError("not_found")
        now = _now()
        status = _effective_status(row, now)
        if status == STATUS_EXPIRED:
            await _mark_expired(tx, ticket_id, now)
            raise LoginQrError("expired")
        if status != STATUS_SCANNED:
            raise LoginQrError("closed")
        if not _is_owner(row, actor):
            raise LoginQrError(_lock_conflict(row, actor))
        # 确认之后不再受「扫码时限」约束：手机可能刚好在有效期末尾确认，电脑的
        # 标签页也可能被浏览器节流。给一个独立的领取窗口，取两者较晚的那个。
        expires_at = _as_dt(row.get("expires_at")) or now
        claim_deadline = now + timedelta(seconds=window)
        if claim_deadline > expires_at:
            expires_at = claim_deadline
        await tx.execute(
            "UPDATE login_qr_tickets SET status = 'confirmed', confirmed_at = ?, expires_at = ? "
            "WHERE ticket_id = ? AND status = 'scanned'",
            (now, expires_at, ticket_id),
        )
        row.update({"status": STATUS_CONFIRMED, "confirmed_at": now, "expires_at": expires_at})
        logger.info("扫码登录已确认 ticket=%s kind=%s", ticket_id, actor.get("kind"))
        return _public(row, STATUS_CONFIRMED)


async def reject(ticket_id: str, actor: Dict[str, Any]) -> Dict[str, Any]:
    """扫码端拒绝（scanned → cancelled）：等同电脑端取消。"""
    conn = _conn()
    async with write_unit(conn) as tx:
        row = await _load(tx, ticket_id, for_update=True)
        if row is None:
            raise LoginQrError("not_found")
        now = _now()
        status = _effective_status(row, now)
        if status in _CLOSED_STATUSES:
            raise LoginQrError("closed")
        # 还没人扫就「拒绝」= 拿二维码的人替别人取消，不给；已锁在别人名下同理。
        if not _is_owner(row, actor):
            raise LoginQrError(_lock_conflict(row, actor) if row.get("scanned_by_kind") else "closed")
        await tx.execute(
            "UPDATE login_qr_tickets SET status = 'cancelled', closed_at = ?, close_reason = 'rejected' "
            "WHERE ticket_id = ? AND status IN ('pending', 'scanned')",
            (now, ticket_id),
        )
        row.update({"status": STATUS_CANCELLED, "closed_at": now, "close_reason": "rejected"})
        logger.info("扫码登录被手机拒绝 ticket=%s", ticket_id)
        return _public(row, STATUS_CANCELLED)


async def abort(ticket_id: str, claim_secret: str) -> Dict[str, Any]:
    """展示端取消（pending / scanned → cancelled）。本人才能撤自己的票。"""
    conn = _conn()
    async with write_unit(conn) as tx:
        row = await _load(tx, ticket_id, for_update=True)
        if row is None or not _secret_matches(claim_secret, row.get("claim_hash") or ""):
            raise LoginQrError("not_found")
        now = _now()
        status = _effective_status(row, now)
        if status == STATUS_EXPIRED:
            await _mark_expired(tx, ticket_id, now)
            raise LoginQrError("expired")
        if status in _CLOSED_STATUSES:
            raise LoginQrError("closed")
        await tx.execute(
            "UPDATE login_qr_tickets SET status = 'cancelled', closed_at = ?, close_reason = 'aborted' "
            "WHERE ticket_id = ? AND status IN ('pending', 'scanned')",
            (now, ticket_id),
        )
        row.update({"status": STATUS_CANCELLED, "closed_at": now, "close_reason": "aborted"})
        logger.info("扫码登录被展示端取消 ticket=%s", ticket_id)
        return _public(row, STATUS_CANCELLED)


IssueSession = Callable[[str, str, bool], Awaitable[Optional[Dict[str, Any]]]]


async def poll(
    ticket_id: str,
    claim_secret: str,
    *,
    remember: bool = False,
    issue: Optional[IssueSession] = None,
) -> Dict[str, Any]:
    """展示端轮询。**确认之后的那一次调用会顺带领会话。**

    返回体里 `session` 非空 = 这一次调用刚发出会话（调用方负责把它写进响应
    的 cookie）。重复轮询只会拿到 `status=consumed` + `session=None`。
    """
    conn = _conn()
    async with write_unit(conn) as tx:
        row = await _load(tx, ticket_id, for_update=True)
        if row is None or not _secret_matches(claim_secret, row.get("claim_hash") or ""):
            raise LoginQrError("not_found")
        now = _now()
        status = _effective_status(row, now)
        if status == STATUS_EXPIRED:
            if row.get("status") != STATUS_EXPIRED:
                await _mark_expired(tx, ticket_id, now)
            view = _public(row, STATUS_EXPIRED)
            view["session"] = None
            return view

        if status != STATUS_CONFIRMED:
            view = _public(row, status)
            view["session"] = None
            return view

        if issue is None:
            raise LoginQrError("identity_required")
        session = await issue(
            str(row.get("scanned_by_kind") or ""),
            str(row.get("scanned_by_ref") or ""),
            bool(remember),
        )
        if session is None:
            raise LoginQrError("identity_required")
        await tx.execute(
            "UPDATE login_qr_tickets SET status = 'consumed', consumed_at = ?, session_id = ? "
            "WHERE ticket_id = ? AND status = 'confirmed'",
            (now, session.get("session_id") or "", ticket_id),
        )
        row.update({"status": STATUS_CONSUMED, "consumed_at": now, "session_id": session.get("session_id")})
        view = _public(row, STATUS_CONSUMED)
        view["session"] = session
        logger.info(
            "扫码登录会话已下发 ticket=%s kind=%s",
            ticket_id,
            row.get("scanned_by_kind"),
        )
        return view


async def purge_expired(*, grace_seconds: int = PURGE_GRACE_SECONDS) -> int:
    """删掉过期超过宽限期的票；返回删除行数。"""
    cutoff = _now() - timedelta(seconds=int(grace_seconds))
    async with write_unit(_conn()) as conn:
        cursor = await conn.execute(
            "DELETE FROM login_qr_tickets WHERE expires_at < ?",
            (cutoff,),
        )
        return int(getattr(cursor, "rowcount", 0) or 0)


__all__ = [
    "LoginQrError",
    "LoginQrUnavailable",
    "STATUS_CANCELLED",
    "STATUS_CONFIRMED",
    "STATUS_CONSUMED",
    "STATUS_EXPIRED",
    "STATUS_PENDING",
    "STATUS_SCANNED",
    "abort",
    "claim",
    "confirm",
    "new_ticket",
    "peek",
    "poll",
    "purge_expired",
    "reject",
    "ticket_hash",
]
