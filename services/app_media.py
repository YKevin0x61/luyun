#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""App 媒体票据（票 10）：短期、只读、绑定单个视频的播放凭据。

**为什么不把 access token 放进 URL**：原生播放器（video_player / ExoPlayer）与
HTML `<video>` 都发不出自定义 Authorization 头，只能靠 URL 带凭据。而 access
token 有 2 小时寿命，放进 URL 就进了反向代理 access log、浏览器历史与复制分享的
链路。票据只存 sha256、10 分钟过期、绑定 video_id —— 泄漏面比 access token 小
一个量级，且只读一个视频。

**为什么不用 HMAC 签名**：签名密钥要么新增一个配置项（要多一处部署约定），要么
借用会话 cookie 的随机串（既不合适也不稳定）。票据落库一张小表最直白，顺带能按
过期时间清理（purge_expired 由常驻维护钩子调用）。

这里不 import FastAPI：HTTP 形状在 api/teaching.py。
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from db_core.write_gate import write_unit

logger = logging.getLogger(__name__)

#: 票据寿命（秒）。足够播放器建立连接与拖动，又短到不值得泄漏。
TICKET_TTL_SECONDS = 600

#: 清理时保留的宽限期：过期后再留 1 天，方便排查「刚才那个链接为什么失效」。
PURGE_GRACE_SECONDS = 24 * 3600


class MediaTicketUnavailable(Exception):
    """服务还没连上库；接口层翻 503。"""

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
    """业务库连接。表视图只是拿连接的方式，与票据表无关（同 app_auth）。"""
    db = _db()
    if db is None:
        raise MediaTicketUnavailable("db_unavailable")
    return db.table("hygiene_employees").conn


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


async def mint_ticket(employee_id: int, video_id: int, *, ttl_seconds: int = TICKET_TTL_SECONDS) -> str:
    """发一张票据，返回明文 token（库里只存 sha256）。"""
    token = secrets.token_urlsafe(32)
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=int(ttl_seconds))
    async with write_unit(_conn()) as conn:
        await conn.execute(
            "INSERT INTO app_media_tickets (token_hash, employee_id, video_id, expires_at) "
            "VALUES (?, ?, ?, ?)",
            (_hash(token), int(employee_id), int(video_id), expires_at),
        )
    return token


async def resolve_ticket(token: str, video_id: int) -> bool:
    """票据是否仍然有效、且是发给这个视频的。"""
    if not token:
        return False
    conn = _conn()
    cursor = await conn.execute(
        "SELECT video_id, expires_at FROM app_media_tickets WHERE token_hash = ?",
        (_hash(token),),
    )
    row = await cursor.fetchone()
    if row is None:
        return False
    data: Dict[str, Any] = dict(row)
    if int(data.get("video_id") or 0) != int(video_id):
        return False
    expires_at = data.get("expires_at")
    if expires_at is None:
        return False
    if isinstance(expires_at, str):
        try:
            expires_at = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
        except ValueError:
            return False
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    return expires_at > datetime.now(timezone.utc)


async def purge_expired(*, grace_seconds: int = PURGE_GRACE_SECONDS) -> int:
    """删掉过期超过宽限期的票据；返回删除行数。维护钩子每几小时调一次。"""
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=int(grace_seconds))
    async with write_unit(_conn()) as conn:
        cursor = await conn.execute(
            "DELETE FROM app_media_tickets WHERE expires_at < ?",
            (cutoff,),
        )
        return int(getattr(cursor, "rowcount", 0) or 0)


__all__ = [
    "MediaTicketUnavailable",
    "TICKET_TTL_SECONDS",
    "mint_ticket",
    "purge_expired",
    "resolve_ticket",
]
