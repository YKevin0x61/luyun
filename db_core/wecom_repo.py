#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
DatabaseManager 的企业微信推送职责：webhook / 推送任务 / 推送日志。
"""

import logging
from datetime import datetime
from typing import List, Dict, Optional, Any

from db_core.utils import CHINA_TZ

logger = logging.getLogger(__name__)


class _WecomRepoMixin:
    """企业微信 webhook、推送任务与推送日志的增删改查。"""

    async def wecom_webhooks_all(self, include_disabled: bool = True) -> List[Dict]:
        """列出 webhook。

        没有「卫生群」过滤：收件人只由推送订阅决定（``wecom_push_subscriptions``），
        渠道上的 `hygiene_feed` 列不再被读取（票 04 删掉了 ``hygiene_only`` 这条读取
        路径，回填见迁移 0016）。列本身还在，页面仍旧显示与编辑它。

        也没有「被几条推送任务引用」这一项了：任务不再绑定渠道（票 08），那个数在
        新模型里恒为 0，留着只会让人以为还有一层引用关系。
        """
        try:
            tdb = self._connection.table("wecom_push_webhooks")
            sql = """SELECT id, name, webhook_url_encrypted, webhook_url_masked,
                            enabled, hygiene_feed, notes, created_at, updated_at
                     FROM wecom_push_webhooks"""
            params: List[Any] = []
            conditions: List[str] = []
            if not include_disabled:
                conditions.append("enabled = ?")
                params.append(1)
            if conditions:
                sql += " WHERE " + " AND ".join(conditions)
            sql += " ORDER BY updated_at DESC, id DESC"
            async with tdb.conn.cursor() as cursor:
                await cursor.execute(sql, params)
                rows = await cursor.fetchall()
            return [dict(row) for row in rows]
        except Exception as e:
            logger.error(f"❌ 获取企微 webhook 失败: {e}")
            return []

    async def wecom_webhook_get(self, webhook_id: int) -> Optional[Dict]:
        try:
            tdb = self._connection.table("wecom_push_webhooks")
            async with tdb.conn.cursor() as cursor:
                await cursor.execute(
                    """SELECT id, name, webhook_url_encrypted, webhook_url_masked,
                              enabled, hygiene_feed, notes, created_at, updated_at
                       FROM wecom_push_webhooks WHERE id = ?""",
                    (webhook_id,),
                )
                row = await cursor.fetchone()
            return dict(row) if row else None
        except Exception as e:
            logger.error(f"❌ 获取企微 webhook 详情失败: {e}")
            return None

    async def wecom_webhook_create(self, item: Dict[str, Any]) -> int:
        try:
            now = datetime.now(CHINA_TZ).isoformat()
            tdb = self._connection.table("wecom_push_webhooks")
            async with tdb.conn.cursor() as cursor:
                await cursor.execute(
                    """INSERT INTO wecom_push_webhooks
                       (name, webhook_url_encrypted, webhook_url_masked, enabled,
                        hygiene_feed, notes, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        item["name"],
                        item["webhook_url_encrypted"],
                        item.get("webhook_url_masked", ""),
                        1 if item.get("enabled", True) else 0,
                        1 if item.get("hygiene_feed", False) else 0,
                        item.get("notes", ""),
                        now,
                        now,
                    ),
                )
                row_id = cursor.lastrowid
            await tdb.commit()
            return row_id or 0
        except Exception as e:
            logger.error(f"❌ 创建企微 webhook 失败: {e}")
            return 0

    async def wecom_webhook_update(self, webhook_id: int, item: Dict[str, Any]) -> bool:
        try:
            existing = await self.wecom_webhook_get(webhook_id)
            if not existing:
                return False
            name = item.get("name", existing["name"])
            encrypted_url = item.get("webhook_url_encrypted", existing["webhook_url_encrypted"])
            masked_url = item.get("webhook_url_masked", existing["webhook_url_masked"])
            enabled = item.get("enabled", bool(existing["enabled"]))
            # 三态由调用方把关：`item` 里**没有**这个键就保持原值 —— 列表上的「停用 / 启用」
            # 快捷开关与旧的前端 bundle（PWA 缓存）都不会带它，不能因此把标记清掉。
            hygiene_feed = item.get("hygiene_feed", existing.get("hygiene_feed", 0))
            notes = item.get("notes", existing.get("notes", ""))
            now = datetime.now(CHINA_TZ).isoformat()
            tdb = self._connection.table("wecom_push_webhooks")
            async with tdb.conn.cursor() as cursor:
                await cursor.execute(
                    """UPDATE wecom_push_webhooks
                       SET name = ?, webhook_url_encrypted = ?, webhook_url_masked = ?,
                           enabled = ?, hygiene_feed = ?, notes = ?, updated_at = ?
                       WHERE id = ?""",
                    (
                        name,
                        encrypted_url,
                        masked_url,
                        1 if enabled else 0,
                        1 if hygiene_feed else 0,
                        notes,
                        now,
                        webhook_id,
                    ),
                )
            await tdb.commit()
            return True
        except Exception as e:
            logger.error(f"❌ 更新企微 webhook 失败: {e}")
            return False

    async def wecom_webhook_delete(self, webhook_id: int) -> bool:
        try:
            tdb = self._connection.table("wecom_push_webhooks")
            async with tdb.conn.cursor() as cursor:
                await cursor.execute("DELETE FROM wecom_push_webhooks WHERE id = ?", (webhook_id,))
            await tdb.commit()
            return True
        except Exception as e:
            logger.error(f"❌ 删除企微 webhook 失败: {e}")
            return False

    async def wecom_jobs_all(self, include_disabled: bool = True) -> List[Dict]:
        """列出推送任务。

        任务只描述「内容类型 + 参数 + 时间」（票 08）：收件人由推送订阅决定，所以
        `webhook_id` / `push_type` / `date_range_mode` / `station` 这几列**不再被读**——
        它们连同旧值一起留在表里只读（回滚与排查的依据，见迁移 0018）。

        **排序按 `id`，不按 `schedule_time`**（UI 走查 U1）：按时间排的话，改完某条任务的
        推送时间并保存，这张卡会当场跳到列表别的位置 —— 店长会以为刚编辑的任务没了，按位置
        再点一次「编辑」就改到了另一条任务上（走查脚本真的这么把 21:30 写进了另一条任务）。
        推送时间照旧显示在卡片上，列表顺序只跟创建顺序走，保存前后不会动。
        """
        try:
            tdb = self._connection.table("wecom_push_jobs")
            sql = """SELECT id, name, topic_id, params_json, schedule_time,
                            slots_json, enabled, last_sent_date, last_sent_json,
                            notes, mention_all, created_at, updated_at
                     FROM wecom_push_jobs"""
            params: List[Any] = []
            if not include_disabled:
                sql += " WHERE enabled = ?"
                params.append(1)
            sql += " ORDER BY id ASC"
            async with tdb.conn.cursor() as cursor:
                await cursor.execute(sql, params)
                rows = await cursor.fetchall()
            return [dict(row) for row in rows]
        except Exception as e:
            logger.error(f"❌ 获取企微推送任务失败: {e}")
            return []

    async def wecom_job_get(self, job_id: int) -> Optional[Dict]:
        try:
            tdb = self._connection.table("wecom_push_jobs")
            async with tdb.conn.cursor() as cursor:
                await cursor.execute(
                    """SELECT id, name, topic_id, params_json, schedule_time,
                              slots_json, enabled, last_sent_date, last_sent_json,
                              notes, mention_all, created_at, updated_at
                       FROM wecom_push_jobs WHERE id = ?""",
                    (job_id,),
                )
                row = await cursor.fetchone()
            return dict(row) if row else None
        except Exception as e:
            logger.error(f"❌ 获取企微推送任务详情失败: {e}")
            return None

    async def wecom_job_create(self, item: Dict[str, Any]) -> int:
        """建一条推送任务。``params_json`` 是参数对象的 JSON 文本（由路由层序列化）。"""
        try:
            now = datetime.now(CHINA_TZ).isoformat()
            tdb = self._connection.table("wecom_push_jobs")
            async with tdb.conn.cursor() as cursor:
                await cursor.execute(
                    """INSERT INTO wecom_push_jobs
                       (name, topic_id, params_json, schedule_time, slots_json, enabled,
                        last_sent_date, last_sent_json, notes, mention_all,
                        created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        item["name"],
                        str(item["topic_id"]),
                        str(item.get("params_json") or "{}"),
                        item["schedule_time"],
                        str(item.get("slots_json") or "[]"),
                        1 if item.get("enabled", True) else 0,
                        item.get("last_sent_date", ""),
                        str(item.get("last_sent_json") or "{}"),
                        item.get("notes", ""),
                        1 if item.get("mention_all") else 0,
                        now,
                        now,
                    ),
                )
                row_id = cursor.lastrowid
            await tdb.commit()
            return row_id or 0
        except Exception as e:
            logger.error(f"❌ 创建企微推送任务失败: {e}")
            return 0

    async def wecom_job_update(self, job_id: int, item: Dict[str, Any]) -> bool:
        try:
            existing = await self.wecom_job_get(job_id)
            if not existing:
                return False
            now = datetime.now(CHINA_TZ).isoformat()
            tdb = self._connection.table("wecom_push_jobs")
            async with tdb.conn.cursor() as cursor:
                await cursor.execute(
                    """UPDATE wecom_push_jobs
                       SET name = ?, topic_id = ?, params_json = ?, schedule_time = ?,
                           slots_json = ?, enabled = ?, last_sent_date = ?,
                           last_sent_json = ?, notes = ?, mention_all = ?, updated_at = ?
                       WHERE id = ?""",
                    (
                        item.get("name", existing["name"]),
                        str(item.get("topic_id", existing["topic_id"])),
                        str(item.get("params_json", existing.get("params_json") or "{}")),
                        item.get("schedule_time", existing["schedule_time"]),
                        str(item.get("slots_json", existing.get("slots_json") or "[]")),
                        1 if item.get("enabled", bool(existing["enabled"])) else 0,
                        item.get("last_sent_date", existing.get("last_sent_date", "")),
                        str(item.get("last_sent_json", existing.get("last_sent_json") or "{}")),
                        item.get("notes", existing.get("notes", "")),
                        1 if item.get("mention_all", bool(existing.get("mention_all"))) else 0,
                        now,
                        job_id,
                    ),
                )
            await tdb.commit()
            return True
        except Exception as e:
            logger.error(f"❌ 更新企微推送任务失败: {e}")
            return False

    async def wecom_job_delete(self, job_id: int) -> bool:
        try:
            tdb = self._connection.table("wecom_push_jobs")
            async with tdb.conn.cursor() as cursor:
                await cursor.execute("DELETE FROM wecom_push_jobs WHERE id = ?", (job_id,))
            await tdb.commit()
            return True
        except Exception as e:
            logger.error(f"❌ 删除企微推送任务失败: {e}")
            return False

    async def wecom_job_mark_sent(self, job_id: int, sent_date: str) -> bool:
        return await self.wecom_job_update(job_id, {"last_sent_date": sent_date})

    async def wecom_log_add(self, item: Dict[str, Any]) -> int:
        try:
            tdb = self._connection.table("wecom_push_logs")
            async with tdb.conn.cursor() as cursor:
                await cursor.execute(
                    """INSERT INTO wecom_push_logs
                       (job_id, webhook_id, webhook_name, push_type, status,
                        message_bytes, error, response_text, sent_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        item.get("job_id"),
                        item.get("webhook_id"),
                        item.get("webhook_name", ""),
                        item.get("push_type", ""),
                        item["status"],
                        int(item.get("message_bytes", 0) or 0),
                        item.get("error", ""),
                        item.get("response_text", ""),
                        item.get("sent_at", datetime.now(CHINA_TZ).isoformat()),
                    ),
                )
                row_id = cursor.lastrowid
            await tdb.commit()
            return row_id or 0
        except Exception as e:
            logger.error(f"❌ 写入企微推送日志失败: {e}")
            return 0

    async def wecom_logs_recent(self, limit: int = 50) -> List[Dict]:
        try:
            safe_limit = max(1, min(int(limit), 200))
            tdb = self._connection.table("wecom_push_logs")
            async with tdb.conn.cursor() as cursor:
                await cursor.execute(
                    """SELECT id, job_id, webhook_id, webhook_name, push_type, status,
                              message_bytes, error, response_text, sent_at
                       FROM wecom_push_logs
                       ORDER BY sent_at DESC, id DESC LIMIT ?""",
                    (safe_limit,),
                )
                rows = await cursor.fetchall()
            return [dict(row) for row in rows]
        except Exception as e:
            logger.error(f"❌ 获取企微推送日志失败: {e}")
            return []
