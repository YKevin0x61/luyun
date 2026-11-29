"""培训系统的共用底座：错误、文本清洗、连接小工具。

所有培训模块（课程 / 报名 / 考试 / 实操 / 报表）都从这一处取同类工具，避免每
个文件各写一份「去空白 + 截断」或各定义一种错误码。路由层只按 code 映射 HTTP。
"""

from __future__ import annotations

import json
from datetime import date, datetime
from typing import Any, Dict, Optional, Sequence

from db_core.utils import CHINA_TZ

DEFAULT_TENANT = 1


class TrainingError(Exception):
    """业务错误；code 由 api/training.py 映射成 HTTP 状态与中文文案。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def as_dict(row: Any) -> Dict[str, Any]:
    if row is None:
        return {}
    try:
        return dict(row)
    except (TypeError, ValueError):
        keys = getattr(row, "keys", lambda: [])()
        return {key: row[key] for key in keys}


def decode_json(value: Any, fallback):
    """PG 的 JSONB 可能以 str 回来，也可能已经是 list/dict；两种都吃。"""
    if value is None:
        return fallback
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", "replace")
    if isinstance(value, str):
        try:
            return json.loads(value or "null") if value else fallback
        except (TypeError, ValueError):
            return fallback
    return value


def clean_text(value: Any, *, limit: int) -> str:
    text = "" if value is None else str(value)
    return text.strip()[:limit]


def clean_html(value: Any, *, limit: int = 200000) -> str:
    """富文本原样存，只截断总长。真正的白名单在渲染侧（前端 v-html 之前清洗）。"""
    text = "" if value is None else str(value)
    return text[:limit]


def clean_list(value: Any, *, limit: int, item_limit: int) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    out: list[str] = []
    for item in value:
        text = clean_text(item, limit=item_limit)
        if text and text not in out:
            out.append(text)
        if len(out) >= limit:
            break
    return out


def parse_date(value: Any, *, field: str = "日期") -> date:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    text = str(value or "").strip()[:10]
    if not text:
        raise TrainingError("invalid", f"{field}不能为空")
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError as exc:
        raise TrainingError("invalid", f"{field}格式不对，应该是 YYYY-MM-DD") from exc


def today() -> date:
    return datetime.now(CHINA_TZ).date()


def now() -> datetime:
    return datetime.now(CHINA_TZ)


def stamp(value: Any) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    try:
        out = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return out if out.tzinfo else out.replace(tzinfo=CHINA_TZ)


class StoreBase:
    """读写口的共同部分：一条连接、参数化 SQL、commit 在写口统一做。"""

    def __init__(self, conn_or_db, *, now_fn=None):
        conn = getattr(conn_or_db, "_conn", conn_or_db)
        if conn is None:
            raise RuntimeError("培训服务需要已打开的数据库连接")
        self._conn = conn
        self._now = now_fn or now

    @property
    def conn(self):
        return self._conn

    async def _all(self, sql: str, params: Sequence[Any] = ()) -> list[Dict[str, Any]]:
        cur = await self._conn.execute(sql, tuple(params))
        return [as_dict(row) for row in await cur.fetchall()]

    async def _one(self, sql: str, params: Sequence[Any] = ()) -> Dict[str, Any]:
        cur = await self._conn.execute(sql, tuple(params))
        return as_dict(await cur.fetchone())

    async def _value(self, sql: str, params: Sequence[Any] = ()) -> Any:
        row = await self._one(sql, params)
        if not row:
            return None
        return next(iter(row.values()))

    async def _write(self, sql: str, params: Sequence[Any] = ()) -> None:
        await self._conn.execute(sql, tuple(params))
        await self._conn.commit()

    async def _execute(self, sql: str, params: Sequence[Any] = ()) -> None:
        """不 commit 的写：一次事务里做多步时用，最后由调用方 commit。"""
        await self._conn.execute(sql, tuple(params))

    async def _commit(self) -> None:
        await self._conn.commit()
