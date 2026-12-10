#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""App 站内通知（ADR 0173）：落库、去重、收件箱查询与已读标记。

**为什么落库**：实时通道是 nudge + pull（ADR 0090），nudge 不带内容，员工离线
期间的那条会丢。所以内容只能存在 `app_notifications` 里，nudge 只负责叫醒。

**去重**：唯一索引 `(tenant_id, employee_id, dedupe_key)`。业务接入点都给键
（如 `task_instance:12:assigned`），重试 / 常驻循环 / 用户连点只留第一条。
`dedupe_key=None` 时不参与去重 —— PG 认为 NULL 互不相等，正合语义。

**广播时机**：插入事务提交**之后**才发 nudge。不这么做的话，客户端被叫醒后
去拉列表，可能读不到那一条（事务还没提交），表现成「有提醒没内容」。

这里不 import FastAPI：HTTP 形状在 api/app_notifications.py。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional

from db_core.write_gate import write_unit
from services.realtime.workbench import nudge_notifications

logger = logging.getLogger(__name__)

#: 标题 / 正文的硬上限（票 03）：超长截断，不拒绝写入 —— 业务侧文案长短不该
#: 让一次任务分派失败。
TITLE_MAX = 60
BODY_MAX = 300

#: 保留天数：过期行由 purge_expired() 删（挂常驻清理循环时每天跑一次）。
RETENTION_DAYS = 90


class NotificationUnavailable(Exception):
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
    """业务库连接。表视图只是拿连接的方式，与通知表无关（同 app_auth）。"""
    db = _db()
    if db is None:
        raise NotificationUnavailable("db_unavailable")
    return db.table("hygiene_employees").conn


def _clip(value: Any, limit: int) -> str:
    text = "" if value is None else str(value)
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _iso(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _decode_json(value: Any) -> Dict[str, Any]:
    """JSONB 可能以 str 回来，也可能已经是 dict（同 training 的 decode_json）。"""
    if value is None:
        return {}
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", "replace")
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return value if isinstance(value, dict) else {}


async def notify(
    *,
    employee_ids: Iterable[Optional[int]],
    kind: str,
    title: str,
    body: str = "",
    payload: Optional[Dict[str, Any]] = None,
    dedupe_key: Optional[str] = None,
) -> List[int]:
    """给一批员工各插一条通知，提交后叫醒他们。返回真正插入的 employee_id。

    收件人列表里的 None / 重复 id 都被过滤；一个有效 id 都没有时什么都不做。
    员工不存在（花名册里没有）时那一条自然不插 —— INSERT ... SELECT 的语义。
    """
    ids = sorted({int(item) for item in employee_ids if item is not None})
    if not ids:
        return []
    title_text = _clip(title, TITLE_MAX)
    if not title_text:
        logger.warning("站内通知没有标题，已跳过: kind=%s", kind)
        return []
    body_text = _clip(body, BODY_MAX)
    payload_text = json.dumps(payload or {}, ensure_ascii=False)
    placeholders = ", ".join("?" for _ in ids)
    sql = (
        "INSERT INTO app_notifications"
        " (tenant_id, employee_id, kind, title, body, payload, dedupe_key, created_at)"
        " SELECT e.tenant_id, e.id, ?, ?, ?, ?::jsonb, ?, NOW()"
        " FROM hygiene_employees e"
        f" WHERE e.id IN ({placeholders})"
        " ON CONFLICT (tenant_id, employee_id, dedupe_key) DO NOTHING"
        " RETURNING id, employee_id"
    )
    params = [str(kind or ""), title_text, body_text, payload_text, dedupe_key, *ids]
    try:
        conn = _conn()
        async with write_unit(conn) as tx:
            cursor = await tx.execute(sql, params)
            rows = await cursor.fetchall()
    except NotificationUnavailable:
        raise
    except Exception as exc:
        # 通知是业务事件的**附带**结果：插不进去只记日志，绝不让分派 / 审批失败。
        logger.warning("站内通知写入失败（不影响业务）: kind=%s err=%s", kind, exc)
        return []
    inserted = [int(row["employee_id"]) for row in rows]
    if inserted:
        try:
            await nudge_notifications(*inserted)
        except Exception as exc:
            # nudge 失败只影响「立刻刷新」，下次打开 App 仍能补拉，因此不抛。
            logger.debug("站内通知 nudge 失败: %s", exc)
    return inserted


def _row_to_item(row: Any) -> Dict[str, Any]:
    return {
        "id": int(row["id"]),
        "kind": str(row["kind"] or ""),
        "title": str(row["title"] or ""),
        "body": str(row["body"] or ""),
        "payload": _decode_json(row["payload"]),
        "created_at": _iso(row["created_at"]),
        "read_at": _iso(row["read_at"]) if row["read_at"] is not None else None,
    }


async def list_notifications(
    employee_id: int,
    *,
    cursor: Optional[int] = None,
    limit: int = 30,
) -> Dict[str, Any]:
    """按时间倒序的一页；游标是上一页最后一条的 id（BIGSERIAL，单调）。"""
    size = max(1, min(int(limit or 30), 100))
    sql = [
        "SELECT id, kind, title, body, payload, created_at, read_at",
        " FROM app_notifications WHERE employee_id = ?",
    ]
    params: List[Any] = [int(employee_id)]
    if cursor is not None:
        sql.append(" AND id < ?")
        params.append(int(cursor))
    sql.append(" ORDER BY id DESC LIMIT ?")
    params.append(size + 1)
    conn = _conn()
    cursor_obj = await conn.execute("".join(sql), params)
    rows = await cursor_obj.fetchall()
    has_more = len(rows) > size
    page = rows[:size]
    return {
        "items": [_row_to_item(row) for row in page],
        "next_cursor": int(page[-1]["id"]) if has_more and page else None,
    }


async def unread_count(employee_id: int) -> int:
    conn = _conn()
    cursor = await conn.execute(
        "SELECT COUNT(*) AS total FROM app_notifications"
        " WHERE employee_id = ? AND read_at IS NULL",
        (int(employee_id),),
    )
    row = await cursor.fetchone()
    return int(row["total"] or 0) if row is not None else 0


async def mark_read(employee_id: int, notification_id: int) -> bool:
    """标记一条已读；不是自己的 / 不存在 → False（接口层翻 404，不泄露存在性）。"""
    conn = _conn()
    async with write_unit(conn) as tx:
        cursor = await tx.execute(
            "UPDATE app_notifications SET read_at = NOW()"
            " WHERE id = ? AND employee_id = ? AND read_at IS NULL",
            (int(notification_id), int(employee_id)),
        )
        changed = int(getattr(cursor, "rowcount", 0) or 0)
    if changed:
        return True
    # 已经是已读也算成功（客户端重试幂等）；别人的行才返回 False。
    cursor = await conn.execute(
        "SELECT 1 FROM app_notifications WHERE id = ? AND employee_id = ?",
        (int(notification_id), int(employee_id)),
    )
    return await cursor.fetchone() is not None


async def mark_all_read(employee_id: int) -> int:
    conn = _conn()
    async with write_unit(conn) as tx:
        cursor = await tx.execute(
            "UPDATE app_notifications SET read_at = NOW()"
            " WHERE employee_id = ? AND read_at IS NULL",
            (int(employee_id),),
        )
        return int(getattr(cursor, "rowcount", 0) or 0)


async def purge_expired(days: int = RETENTION_DAYS) -> int:
    """删掉早于 `days` 天的通知；返回删除条数。清理失败只记日志，不抛。"""
    try:
        conn = _conn()
        async with write_unit(conn) as tx:
            cursor = await tx.execute(
                "DELETE FROM app_notifications"
                " WHERE created_at < NOW() - (?::int * INTERVAL '1 day')",
                (int(days),),
            )
            return int(getattr(cursor, "rowcount", 0) or 0)
    except Exception as exc:
        logger.warning("站内通知过期清理失败: %s", exc)
        return 0
