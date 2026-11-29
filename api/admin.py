#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
数据库管理 API 路由
支持增删改查、字段管理
"""

import logging
import os
import re
import asyncio
import tempfile
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query, Depends, UploadFile, Header
from fastapi.responses import FileResponse
from pydantic import BaseModel
from starlette.background import BackgroundTask

from config import settings
from database import ALL_TABLES, get_db
from db_core.business_day import business_day_window
from db_core.schema import (
    ATTENDANCE_TABLES,
    AUTH_PHYSICAL_TABLES,
    HYGIENE_TABLES,
    OVERTIME_TABLES,
    RECIPE_TABLES,
    SCHEDULING_TABLES,
    TABLE_GROUPS,
    TEACHING_TABLES,
    WASTAGE_TABLES,
    WECOM_SUBSCRIPTION_TABLES,
)
from api.security import verify_admin_token
from services.dish_catalog import get_dish_catalog

logger = logging.getLogger(__name__)
audit_logger = logging.getLogger("admin_audit")

CHINA_TZ = timezone(timedelta(hours=8))

_ADMIN_READ_ONLY_TABLES = frozenset({
    "dish_stations",
    # 客流小时行是采集侧派生的遥测数据（票 10）：没有人工修正的场景，后台只读。
    "dining_traffic",
    *AUTH_PHYSICAL_TABLES,
    *RECIPE_TABLES,
    *HYGIENE_TABLES,
    *SCHEDULING_TABLES,
    *WECOM_SUBSCRIPTION_TABLES,
    *OVERTIME_TABLES,
    *ATTENDANCE_TABLES,
    *WASTAGE_TABLES,
    *TEACHING_TABLES,
})
_ADMIN_WRITABLE_TABLES = frozenset(
    table for table in ALL_TABLES
    if table != "auth" and table not in _ADMIN_READ_ONLY_TABLES
)
# 分组口径在 db_core/schema.py 的 TABLE_GROUPS（备份页的「包里装了什么」共用同一份）
_ADMIN_TABLE_GROUPS = TABLE_GROUPS
# `logs` 只读、且点了会跳到 /logs：它现在归「系统设置」组，但仍然不是可查询的表。
_ADMIN_DB_TABLES = frozenset(
    table
    for _key, _label, tables in _ADMIN_TABLE_GROUPS
    for table in tables
    if table != "logs"
)
_ADMIN_REDACTED_COLUMNS = {
    "admin_user": frozenset({"password_hash"}),
    "sessions": frozenset({"session_id"}),
    "api_tokens": frozenset({"token_hash"}),
}

router = APIRouter(
    prefix="/api/admin",
    tags=["admin"],
    dependencies=[Depends(verify_admin_token)]
)


def _reject_read_only_table_write(table_name: str) -> None:
    if table_name == "dish_stations":
        raise HTTPException(
            status_code=403,
            detail="dish_stations 为只读表，请通过 /api/dish-stations 维护映射",
        )
    if table_name in AUTH_PHYSICAL_TABLES:
        raise HTTPException(status_code=403, detail="认证表为只读表，仅在数据管理中查看")
    if table_name in RECIPE_TABLES:
        raise HTTPException(status_code=403, detail="配方表为只读表，请通过配方管理页面维护")
    if table_name in HYGIENE_TABLES:
        raise HTTPException(status_code=403, detail="卫生表为只读表，请通过卫生管理页面维护")
    if table_name in SCHEDULING_TABLES:
        raise HTTPException(status_code=403, detail="排班表为只读表，请通过排班页面维护")
    if table_name in WECOM_SUBSCRIPTION_TABLES:
        raise HTTPException(
            status_code=403, detail="订阅与出站表为只读表，请通过企微推送页面维护"
        )
    if table_name in OVERTIME_TABLES:
        raise HTTPException(status_code=403, detail="人事表为只读表，请通过加班与补钟页面维护")
    if table_name in ATTENDANCE_TABLES:
        raise HTTPException(
            status_code=403, detail="考勤表为只读表，请通过节假日日历页面维护"
        )
    if table_name in TEACHING_TABLES:
        raise HTTPException(
            status_code=403, detail="教学视频表为只读表，请通过教学视频页面维护"
        )
    if table_name not in _ADMIN_WRITABLE_TABLES:
        raise HTTPException(status_code=403, detail="系统表禁止修改")


def _admin_catalog() -> Dict[str, Any]:
    groups = []
    tables: List[str] = []
    table_meta: Dict[str, Dict[str, Any]] = {}

    for key, label, group_tables in _ADMIN_TABLE_GROUPS:
        names = list(group_tables)
        groups.append({"key": key, "label": label, "tables": names})
        tables.extend(names)
        for table in names:
            read_only = table == "logs" or table in _ADMIN_READ_ONLY_TABLES
            meta: Dict[str, Any] = {
                "group": key,
                "source": "postgresql",
                "read_only": read_only,
            }
            if table == "logs":
                meta["route"] = "/logs"
                meta["read_only_reason"] = "请在运行日志页面查看"
            elif table == "dish_stations":
                meta["read_only_reason"] = "请用「快捷添加 / 批量分类」维护映射"
            elif table in AUTH_PHYSICAL_TABLES:
                meta["read_only_reason"] = "敏感系统表，仅供查看"
            elif table in RECIPE_TABLES:
                meta["read_only_reason"] = "请通过配方管理页面维护"
            elif table in HYGIENE_TABLES:
                meta["read_only_reason"] = "请通过卫生管理页面维护"
            elif table in SCHEDULING_TABLES:
                meta["read_only_reason"] = "请通过排班页面维护"
            elif table in WECOM_SUBSCRIPTION_TABLES:
                meta["read_only_reason"] = "请通过企微推送页面维护"
            elif table in OVERTIME_TABLES:
                meta["read_only_reason"] = "请通过加班与补钟页面维护"
            elif table in ATTENDANCE_TABLES:
                meta["read_only_reason"] = "请通过节假日日历页面维护"
            elif table in TEACHING_TABLES:
                meta["read_only_reason"] = "请通过教学视频页面维护"
            redacted = sorted(_ADMIN_REDACTED_COLUMNS.get(table, ()))
            if redacted:
                meta["redacted_columns"] = redacted
            table_meta[table] = meta

    return {
        "tables": tables,
        "groups": groups,
        "table_meta": table_meta,
    }


def _ensure_admin_readable(table_name: str) -> None:
    if table_name == "logs":
        raise HTTPException(status_code=400, detail="运行日志请前往 /logs 页面查看")
    if table_name not in _ADMIN_DB_TABLES:
        raise HTTPException(status_code=403, detail="系统表禁止访问")


def _ensure_not_redacted(table_name: str, column: str) -> None:
    if column.lower() in _ADMIN_REDACTED_COLUMNS.get(table_name, ()):
        raise HTTPException(status_code=403, detail=f"字段 {column} 已隐藏")


# ==================== 写路径日志的脱敏 ====================
# 读路径按 `_ADMIN_REDACTED_COLUMNS` 把值换成"已隐藏"，写路径原来把**全部原值**打进
# WARNING（SEC-06）。两个入口对同一份数据的可见性必须一致：日志落 `logs` 表，可经
# `/api/logs/*` 读、并随备份/导出离开机器。三张含脱敏列的表当前都被
# `_reject_read_only_table_write` 挡在写路径外（所以没有真的漏出去过），但这条日志
# 不该依赖那个巧合。
_REDACTED_PLACEHOLDER = "已隐藏"


def _redacted_values_for_log(table_name: str, values: dict) -> dict:
    """按读路径同一份清单替换脱敏列的值；其余字段原样保留。"""
    redacted = _ADMIN_REDACTED_COLUMNS.get(table_name, frozenset())
    if not redacted:
        return dict(values)
    return {
        column: (_REDACTED_PLACEHOLDER if column.lower() in redacted else value)
        for column, value in values.items()
    }


def _update_log_line(table_name: str, row_id, values: dict) -> str:
    """`[UPDATE]` 那条 WARNING 的正文（抽出来是为了能被单测直接断言）。"""
    logged = _redacted_values_for_log(table_name, values)
    return (
        f"[UPDATE] {table_name} rowid={row_id} "
        f"cols={list(values.keys())} values={list(logged.values())}"
    )


# ==================== Pydantic 模型 ====================

class ColumnAdd(BaseModel):
    column_name: str
    column_type: str
    default_value: Optional[str] = None
    nullable: bool = True


class RowCreate(BaseModel):
    values: Dict[str, Any]


class RowUpdate(BaseModel):
    values: Dict[str, Any]


class RowBatchDelete(BaseModel):
    row_ids: List[int]


class RowBatchUpdate(BaseModel):
    row_ids: List[int]
    column: str
    value: Any

BATCH_DELETE_MAX = 500
BATCH_UPDATE_MAX = 500

_BATCH_FORBIDDEN_COLUMNS = frozenset({"rowid", "id", "created_at"})


class ReconcileRequest(BaseModel):
    date: Optional[str] = None
    fix: bool = False
    notify: bool = True


# ─── 辅助：获取某表的共享连接 ───

def _table_conn(db, table_name: str):
    """经 DatabaseManager.table() 取得连接，避免调用方直碰内部字典。"""
    view = db.table_or_none(table_name)
    if view is not None:
        return view.conn
    if table_name in _ADMIN_READ_ONLY_TABLES:
        conn = getattr(db, "_conn", None)
        if conn is not None:
            return conn
    raise HTTPException(status_code=400, detail=f"未知表: {table_name}")


# 表结构走 information_schema（ADR 0089 后不再有 PRAGMA/SQLite 方言）。列序即
# ordinal_position；主键判定与 db_core 的方言层同源（pg_index + pg_attribute）。
_TABLE_COLUMNS_SQL = (
    "SELECT c.ordinal_position, c.column_name, c.data_type, c.is_nullable,"
    " c.column_default,"
    " CASE WHEN pk.attname IS NOT NULL THEN 1 ELSE 0 END AS pk"
    " FROM information_schema.columns c"
    " LEFT JOIN (SELECT a.attname, t.relname FROM pg_index i"
    "   JOIN pg_class t ON t.oid = i.indrelid"
    "   JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = ANY (i.indkey)"
    "   WHERE i.indisprimary) pk"
    "  ON pk.attname = c.column_name AND pk.relname = c.table_name"
    " WHERE c.table_schema = ANY (current_schemas(false)) AND c.table_name = ?"
    " ORDER BY c.ordinal_position"
)


# 页面上给的是 SQLite 时代的类型名（TEXT/INTEGER/REAL/BLOB/NUMERIC）；落到 PG
# 时按下面的映射折算——INTEGER 走 BIGINT，与本库 id/外键的既有约定一致。
_PG_COLUMN_TYPES = {
    "TEXT": "TEXT",
    "INTEGER": "BIGINT",
    "REAL": "DOUBLE PRECISION",
    "NUMERIC": "NUMERIC",
    "BLOB": "BYTEA",
}

# DDL 的 DEFAULT 不能走绑定参数，只能内联；数字字面量必须先过这一关。
_NUMERIC_LITERAL_RE = re.compile(r"^[+-]?(\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")


def _sql_literal(value: str, col_type: str) -> str:
    """把页面给的默认值渲染成 SQL 字面量（DDL 里没有绑定参数可用）。"""
    text = str(value)
    if col_type == "TEXT":
        return "'" + text.replace("'", "''") + "'"
    if col_type in ("INTEGER", "REAL", "NUMERIC"):
        if not _NUMERIC_LITERAL_RE.match(text.strip()):
            raise HTTPException(status_code=400, detail="默认值必须是数字")
        return text.strip()
    raise HTTPException(status_code=400, detail=f"{col_type} 字段不支持默认值")


def _column_entry(row) -> Dict[str, Any]:
    """information_schema 一行 → 与旧 PRAGMA 口径一致的列描述。"""
    return {
        "cid": int(row[0]) - 1,
        "name": row[1],
        "type": row[2],
        "notnull": row[3] == "NO",
        "dflt_value": row[4],
        "pk": bool(row[5]),
    }


async def _load_table_columns(conn, table_name: str) -> List[Dict[str, Any]]:
    cursor = await conn.execute(_TABLE_COLUMNS_SQL, (table_name,))
    return [_column_entry(row) for row in await cursor.fetchall()]


# PostgreSQL 的数值列类型。这些列**不能**用 LIKE 搜：`bigint LIKE '%1%'` 会被 PG 直接
# 拒绝（`operator does not exist: bigint ~~ unknown`），而那条英文原文会被渲染到
# 表格区给店长看（数据管理页 26 个可选搜索字段里有 9 个是数值列）。
_NUMERIC_COLUMN_TYPES = frozenset(
    {"smallint", "integer", "bigint", "numeric", "decimal", "real", "double precision"}
)


def _is_numeric_column_type(data_type: Any) -> bool:
    return str(data_type or "").strip().lower() in _NUMERIC_COLUMN_TYPES


def _is_missing_table_error(exc: Exception) -> bool:
    """「这张表库里还没建」—— 迁移没应用，不是服务端缺陷。

    数据浏览的表清单来自代码常量（`db_core/schema.py`），**不查库**，所以新迁移没应用
    时列表里照样有这张表；点开就是 asyncpg 的 `relation "x" does not exist` 原文。
    那句话与数值列 LIKE 一样，会被直接渲染到表格区给店长看 —— 它该是一句能照做的话。
    """
    return exc.__class__.__name__ == "UndefinedTableError" or (
        "does not exist" in str(exc) and "relation" in str(exc)
    )


def _missing_table_detail(table_name: str) -> str:
    return (
        f"这张表还没建（{table_name}）：请在「系统更新 → 数据库迁移」应用待应用的迁移，"
        "然后刷新本页"
    )


def _validate_batch_update_column(column: str, table_columns: List[Dict[str, Any]]) -> Dict[str, Any]:
    if not re.match(r'^[a-zA-Z_][a-zA-Z0-9_]*$', column):
        raise HTTPException(status_code=400, detail="无效的字段名")
    col_lower = column.lower()
    if col_lower in _BATCH_FORBIDDEN_COLUMNS:
        raise HTTPException(status_code=403, detail=f"禁止批量修改字段: {column}")

    col_meta = next((c for c in table_columns if c["name"].lower() == col_lower), None)
    if not col_meta:
        raise HTTPException(status_code=400, detail=f"字段 {column} 不存在")
    if col_meta["pk"]:
        raise HTTPException(status_code=403, detail=f"禁止批量修改主键字段: {column}")
    return col_meta


def _audit(action: str, table_name: str = "-", detail: str = ""):
    audit_logger.info(
        "action=%s table=%s detail=%s time=%s",
        action,
        table_name,
        detail,
        datetime.now(CHINA_TZ).isoformat()
    )


async def _broadcast_admin_event(action: str, table_name: str = "-", **payload):
    try:
        from main import broadcast_realtime_event
        await broadcast_realtime_event(
            "admin_data_changed",
            action=action,
            table=table_name,
            **payload
        )
    except Exception as exc:
        logger.debug(f"广播管理事件失败: {exc}")


# ==================== 路由实现 ====================

@router.get("/tables")
async def list_tables(db=Depends(get_db)):
    """列出数据管理可见的全部表（业务、配方、卫生、认证与日志入口）。"""
    return {"success": True, **_admin_catalog()}


@router.get("/tables/{table_name}/schema")
async def get_table_schema(table_name: str, db=Depends(get_db)):
    """获取表结构"""
    if not re.match(r'^[a-zA-Z_][a-zA-Z0-9_]*$', table_name):
        raise HTTPException(status_code=400, detail="无效的表名")
    _ensure_admin_readable(table_name)

    try:
        conn = _table_conn(db, table_name)
        columns = await _load_table_columns(conn, table_name)
        return {
            "success": True,
            "table": table_name,
            "columns": columns,
            "read_only": table_name in _ADMIN_READ_ONLY_TABLES,
            "redacted_columns": sorted(_ADMIN_REDACTED_COLUMNS.get(table_name, ())),
        }
    except HTTPException:
        raise
    except Exception as e:
        if _is_missing_table_error(e):
            logger.warning("表结构读取失败（表未建）: %s %s", table_name, e)
            raise HTTPException(status_code=400, detail=_missing_table_detail(table_name))
        logger.error(f"获取表结构失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/tables/{table_name}/rows")
async def get_table_rows(
    table_name: str,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=500),
    search_field: Optional[str] = None,
    search_value: Optional[str] = None,
    sort_field: Optional[str] = None,
    sort_dir: str = Query("asc", pattern="^(asc|desc)$"),
    db=Depends(get_db),
):
    """分页获取表数据"""
    if not re.match(r'^[a-zA-Z_][a-zA-Z0-9_]*$', table_name):
        raise HTTPException(status_code=400, detail="无效的表名")
    _ensure_admin_readable(table_name)

    try:
        conn = _table_conn(db, table_name)
        async with conn.cursor() as cursor:
            conditions, params = [], []
            if search_field and search_value:
                if not re.match(r'^[a-zA-Z_][a-zA-Z0-9_]*$', search_field):
                    raise HTTPException(status_code=400, detail="无效的搜索字段")
                _ensure_not_redacted(table_name, search_field)
                # 按列类型选操作符：数值列走等值、文本列走 LIKE。全都 LIKE 的话，
                # 数值列必然抛 PG 原文错误（见 _NUMERIC_COLUMN_TYPES 的注释）。
                columns = await _load_table_columns(conn, table_name)
                column = next(
                    (c for c in columns if c["name"].lower() == search_field.lower()), None
                )
                if column is None:
                    raise HTTPException(status_code=400, detail=f"字段 {search_field} 不存在")
                if _is_numeric_column_type(column["type"]):
                    raw = search_value.strip()
                    if not re.fullmatch(r'-?\d+(?:\.\d+)?', raw):
                        raise HTTPException(
                            status_code=400,
                            detail=f"「{search_field}」是数值列，只能填数字",
                        )
                    conditions.append(f"{search_field} = ?")
                    params.append(float(raw) if "." in raw else int(raw))
                else:
                    conditions.append(f"{search_field} LIKE ?")
                    params.append(f"%{search_value}%")

            where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
            order = ""
            if sort_field:
                if not re.match(r'^[a-zA-Z_][a-zA-Z0-9_]*$', sort_field):
                    raise HTTPException(status_code=400, detail="无效的排序字段")
                _ensure_not_redacted(table_name, sort_field)
                order = f"ORDER BY {sort_field} {sort_dir.upper()}"

            await cursor.execute(f"SELECT COUNT(*) FROM {table_name} {where}", params)
            total = (await cursor.fetchone())[0]

            offset = (page - 1) * page_size
            await cursor.execute(
                f"SELECT rowid AS rowid, * FROM {table_name} {where} {order} LIMIT ? OFFSET ?",
                params + [page_size, offset]
            )
            rows = await cursor.fetchall()
            columns = [d[0] for d in cursor.description] if cursor.description else []

        results = []
        redacted_columns = _ADMIN_REDACTED_COLUMNS.get(table_name, ())
        for row in rows:
            d = {}
            for i, col in enumerate(columns):
                val = row[i]
                if col in redacted_columns and val not in (None, ""):
                    val = "已隐藏"
                    d[col] = val
                    continue
                if isinstance(val, str) and val:
                    try:
                        val = datetime.fromisoformat(val)
                    except Exception:
                        pass
                d[col] = val
            results.append(d)

        return {
            "success": True, "table": table_name, "rows": results,
            "total": total, "page": page, "page_size": page_size,
            "pages": (total + page_size - 1) // page_size if total > 0 else 1,
            "read_only": table_name in _ADMIN_READ_ONLY_TABLES,
            "redacted_columns": sorted(redacted_columns),
        }
    except HTTPException:
        raise
    except Exception as e:
        if _is_missing_table_error(e):
            logger.warning("表数据读取失败（表未建）: %s %s", table_name, e)
            raise HTTPException(status_code=400, detail=_missing_table_detail(table_name))
        logger.error(f"获取表数据失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/tables/{table_name}/rows")
async def insert_row(table_name: str, row: RowCreate, db=Depends(get_db)):
    """插入一行数据"""
    if not re.match(r'^[a-zA-Z_][a-zA-Z0-9_]*$', table_name):
        raise HTTPException(status_code=400, detail="无效的表名")
    _reject_read_only_table_write(table_name)

    try:
        user_cols = [c for c in row.values.keys()
                     if re.match(r'^[a-zA-Z_][a-zA-Z0-9_]*$', c)]
        all_cols = list(set(user_cols + ["created_at", "updated_at"]))
        if not all_cols:
            raise HTTPException(status_code=400, detail="没有有效字段可插入")

        now = datetime.now(CHINA_TZ).isoformat()
        values = []
        for c in all_cols:
            val = row.values.get(c)
            if val == "" or val is None:
                val = now
            values.append(val)

        conn = _table_conn(db, table_name)
        async with conn.cursor() as cursor:
            await cursor.execute(
                f"INSERT INTO {table_name} ({', '.join(all_cols)}) VALUES ({', '.join(['?'] * len(all_cols))})",
                values
            )
        await db.table(table_name).commit()

        async with conn.cursor() as cursor:
            await cursor.execute(f"SELECT rowid FROM {table_name} ORDER BY rowid DESC LIMIT 1")
            r = await cursor.fetchone()
        new_id = r[0] if r else None

        logger.info(f"✅ 插入 {table_name} 行成功: {new_id}")
        _audit("insert_row", table_name, f"rowid={new_id}, columns={','.join(all_cols)}")
        await _broadcast_admin_event("insert_row", table_name, rowid=new_id)
        return {"success": True, "rowid": new_id, "message": f"插入成功 (ID: {new_id})"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"插入行失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.put("/tables/{table_name}/rows/{row_id}")
async def update_row(table_name: str, row_id: int, row: RowUpdate, db=Depends(get_db)):
    """更新一行数据"""
    if not re.match(r'^[a-zA-Z_][a-zA-Z0-9_]*$', table_name):
        raise HTTPException(status_code=400, detail="无效的表名")
    _reject_read_only_table_write(table_name)

    try:
        cols = [c for c in row.values.keys()
                if re.match(r'^[a-zA-Z_][a-zA-Z0-9_]*$', c) and c.lower() not in ("rowid", "id")]
        if not cols:
            raise HTTPException(status_code=400, detail="没有有效字段可更新")

        now = datetime.now(CHINA_TZ).isoformat()
        for c in cols:
            if c.lower() == "updated_at" and (row.values[c] == "" or row.values[c] is None):
                row.values[c] = now

        set_clause = ", ".join([f"{c} = ?" for c in cols])
        values = [row.values[c] for c in cols] + [row_id]
        # 只记**脱敏后**的值：与读路径共用 `_ADMIN_REDACTED_COLUMNS`（SEC-06）。
        logger.warning(_update_log_line(table_name, row_id, {c: row.values[c] for c in cols}))

        conn = _table_conn(db, table_name)
        async with conn.cursor() as cursor:
            await cursor.execute(
                f"UPDATE {table_name} SET {set_clause} WHERE rowid = ?",
                values
            )
            affected = cursor.rowcount
            await conn.commit()

        logger.info(f"✅ 更新 {table_name} rowid={row_id}, 影响行数: {affected}")
        _audit("update_row", table_name, f"rowid={row_id}, affected={affected}, columns={','.join(cols)}")
        await _broadcast_admin_event("update_row", table_name, rowid=row_id, affected=affected)
        return {"success": True, "affected": affected, "message": f"更新成功 (影响: {affected} 行)"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"更新行失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/tables/{table_name}/rows/{row_id}")
async def delete_row(table_name: str, row_id: int, db=Depends(get_db)):
    """删除一行数据"""
    if not re.match(r'^[a-zA-Z_][a-zA-Z0-9_]*$', table_name):
        raise HTTPException(status_code=400, detail="无效的表名")
    if table_name not in ALL_TABLES:
        raise HTTPException(status_code=403, detail="系统表禁止修改")
    _reject_read_only_table_write(table_name)

    try:
        conn = _table_conn(db, table_name)
        async with conn.cursor() as cursor:
            await cursor.execute(f"DELETE FROM {table_name} WHERE rowid = ?", (row_id,))
        await db.table(table_name).commit()
        affected = cursor.rowcount

        logger.info(f"✅ 删除 {table_name} rowid={row_id}, 影响行数: {affected}")
        _audit("delete_row", table_name, f"rowid={row_id}, affected={affected}")
        await _broadcast_admin_event("delete_row", table_name, rowid=row_id, affected=affected)
        return {"success": True, "affected": affected, "message": f"删除成功 (影响: {affected} 行)"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"删除行失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/tables/{table_name}/rows/batch-delete")
async def batch_delete_rows(table_name: str, body: RowBatchDelete, db=Depends(get_db)):
    """批量删除多行数据（按 rowid）。"""
    if not re.match(r'^[a-zA-Z_][a-zA-Z0-9_]*$', table_name):
        raise HTTPException(status_code=400, detail="无效的表名")
    if table_name not in ALL_TABLES:
        raise HTTPException(status_code=403, detail="系统表禁止修改")
    _reject_read_only_table_write(table_name)

    row_ids = list(dict.fromkeys(body.row_ids))
    if not row_ids:
        raise HTTPException(status_code=400, detail="row_ids 不能为空")
    if len(row_ids) > BATCH_DELETE_MAX:
        raise HTTPException(status_code=400, detail=f"单次最多删除 {BATCH_DELETE_MAX} 条")
    if any(rid <= 0 for rid in row_ids):
        raise HTTPException(status_code=400, detail="row_id 必须为正整数")

    try:
        conn = _table_conn(db, table_name)
        placeholders = ",".join("?" for _ in row_ids)
        async with conn.cursor() as cursor:
            await cursor.execute(
                f"DELETE FROM {table_name} WHERE rowid IN ({placeholders})",
                row_ids,
            )
            affected = cursor.rowcount
        await db.table(table_name).commit()

        logger.info(f"✅ 批量删除 {table_name} {len(row_ids)} 个 rowid, 影响行数: {affected}")
        _audit(
            "batch_delete_rows",
            table_name,
            f"requested={len(row_ids)}, affected={affected}, rowids={row_ids[:20]}",
        )
        await _broadcast_admin_event(
            "batch_delete_rows",
            table_name,
            affected=affected,
            count=len(row_ids),
        )
        return {
            "success": True,
            "affected": affected,
            "message": f"批量删除成功 (影响: {affected} 行)",
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"批量删除行失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/tables/{table_name}/rows/batch-update")
async def batch_update_rows(table_name: str, body: RowBatchUpdate, db=Depends(get_db)):
    """批量将选中行的同一字段更新为同一值。"""
    if not re.match(r'^[a-zA-Z_][a-zA-Z0-9_]*$', table_name):
        raise HTTPException(status_code=400, detail="无效的表名")
    if table_name not in ALL_TABLES:
        raise HTTPException(status_code=403, detail="系统表禁止修改")
    _reject_read_only_table_write(table_name)

    row_ids = list(dict.fromkeys(body.row_ids))
    if not row_ids:
        raise HTTPException(status_code=400, detail="row_ids 不能为空")
    if len(row_ids) > BATCH_UPDATE_MAX:
        raise HTTPException(status_code=400, detail=f"单次最多更新 {BATCH_UPDATE_MAX} 条")
    if any(rid <= 0 for rid in row_ids):
        raise HTTPException(status_code=400, detail="row_id 必须为正整数")

    try:
        conn = _table_conn(db, table_name)
        table_columns = await _load_table_columns(conn, table_name)
        col_meta = _validate_batch_update_column(body.column, table_columns)
        column = col_meta["name"]

        now = datetime.now(CHINA_TZ).isoformat()
        set_parts = [f"{column} = ?"]
        params: List[Any] = [body.value]
        has_updated_at = any(c["name"].lower() == "updated_at" for c in table_columns)
        if has_updated_at and column.lower() != "updated_at":
            set_parts.append("updated_at = ?")
            params.append(now)

        placeholders = ",".join("?" for _ in row_ids)
        params.extend(row_ids)
        sql = f"UPDATE {table_name} SET {', '.join(set_parts)} WHERE rowid IN ({placeholders})"

        async with conn.cursor() as cursor:
            await cursor.execute(sql, params)
            affected = cursor.rowcount
        await db.table(table_name).commit()

        logger.info(
            f"✅ 批量更新 {table_name}.{column} rowids={len(row_ids)}, 影响行数: {affected}"
        )
        _audit(
            "batch_update_rows",
            table_name,
            f"column={column}, requested={len(row_ids)}, affected={affected}, rowids={row_ids[:20]}",
        )
        await _broadcast_admin_event(
            "batch_update_rows",
            table_name,
            column=column,
            affected=affected,
            count=len(row_ids),
        )
        return {
            "success": True,
            "affected": affected,
            "message": f"批量更新成功 (影响: {affected} 行)",
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"批量更新行失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/tables/{table_name}/columns")
async def add_column(table_name: str, col: ColumnAdd, db=Depends(get_db)):
    """添加字段（PG 的 ALTER TABLE ADD COLUMN）。"""
    if not re.match(r'^[a-zA-Z_][a-zA-Z0-9_]*$', table_name):
        raise HTTPException(status_code=400, detail="无效的表名")
    _reject_read_only_table_write(table_name)
    if not re.match(r'^[a-zA-Z_][a-zA-Z0-9_]*$', col.column_name):
        raise HTTPException(status_code=400, detail="无效的字段名")
    col_type = col.column_type.upper()
    pg_type = _PG_COLUMN_TYPES.get(col_type)
    if pg_type is None:
        raise HTTPException(status_code=400, detail="不支持的字段类型")

    try:
        # 表名/字段名已过白名单正则，再加引号只是防保留字（orders 有 status/source）。
        sql = (
            f'ALTER TABLE "{table_name}" ADD COLUMN "{col.column_name}" {pg_type}'
        )
        # DDL 里不能放绑定参数（PG 只允许表达式位置用参数），默认值只能内联，
        # 因此按类型严格校验后再落成字面量。
        if col.default_value is not None:
            sql += f" DEFAULT {_sql_literal(col.default_value, col_type)}"
        if not col.nullable:
            sql += " NOT NULL"

        conn = _table_conn(db, table_name)
        cursor = await conn.execute(sql)
        await cursor.close()
        await db.table(table_name).commit()

        logger.info(f"✅ 添加字段 {table_name}.{col.column_name} ({pg_type}) 成功")
        _audit("add_column", table_name, f"column={col.column_name}, type={pg_type}")
        await _broadcast_admin_event("add_column", table_name, column=col.column_name)
        return {"success": True, "message": f"字段 {col.column_name} ({pg_type}) 添加成功"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"添加字段失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/tables/{table_name}/columns/{column_name}")
async def drop_column(table_name: str, column_name: str, db=Depends(get_db)):
    """删除字段（PG 的 ALTER TABLE DROP COLUMN，不再重建表）。"""
    if not re.match(r'^[a-zA-Z_][a-zA-Z0-9_]*$', table_name):
        raise HTTPException(status_code=400, detail="无效的表名")
    _reject_read_only_table_write(table_name)
    if not re.match(r'^[a-zA-Z_][a-zA-Z0-9_]*$', column_name):
        raise HTTPException(status_code=400, detail="无效的字段名")
    forbidden = {"id", "rowid", "created_at", "updated_at"}
    if column_name.lower() in forbidden:
        raise HTTPException(status_code=403, detail=f"禁止删除字段: {column_name}")

    try:
        conn = _table_conn(db, table_name)
        columns = await _load_table_columns(conn, table_name)
        old_cols = [c["name"] for c in columns]
        if column_name not in old_cols:
            raise HTTPException(status_code=404, detail=f"字段 {column_name} 不存在")

        cursor = await conn.execute(
            f'ALTER TABLE "{table_name}" DROP COLUMN "{column_name}"'
        )
        await cursor.close()
        await db.table(table_name).commit()

        logger.info(f"✅ 删除字段 {table_name}.{column_name} 成功")
        _audit("drop_column", table_name, f"column={column_name}")
        await _broadcast_admin_event("drop_column", table_name, column=column_name)
        return {"success": True, "message": f"字段 {column_name} 已删除"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"删除字段失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/tables/{table_name}/stats")
async def get_table_stats(table_name: str, db=Depends(get_db)):
    """获取表统计信息"""
    if not re.match(r'^[a-zA-Z_][a-zA-Z0-9_]*$', table_name):
        raise HTTPException(status_code=400, detail="无效的表名")
    _ensure_admin_readable(table_name)

    try:
        conn = _table_conn(db, table_name)
        cursor = await conn.execute(f"SELECT COUNT(*) FROM {table_name}")
        count = (await cursor.fetchone())[0]
        columns = [
            {"name": c["name"], "type": c["type"], "pk": c["pk"]}
            for c in await _load_table_columns(conn, table_name)
        ]
        return {"success": True, "table": table_name, "row_count": count, "columns": columns}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/sync-stations")
async def sync_orders_stations(dish_catalog=Depends(get_dish_catalog)):
    """
    从 dish_stations 映射表同步 orders 表档口字段（当前营业日订单，06:00 切）
    """
    try:
        # 票 25：自然日的 [今日 00:00) 会在 00:00–06:00 漏掉前一营业日 06:00 之后的订单，
        # 凌晨改档口映射时那批订单不会再同步；这里改为当前营业日起点。
        business_day_start = business_day_window(datetime.now(CHINA_TZ))[0]
        return await dish_catalog.sync_orders_since(business_day_start)
    except Exception as e:
        logger.error(f"同步档口失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/unmapped-dishes")
async def get_unmapped_dishes(dish_catalog=Depends(get_dish_catalog)):
    """获取订单中未分类的菜品列表"""
    try:
        return await dish_catalog.unmapped_dishes()
    except Exception as e:
        logger.error(f"获取未分类菜品失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ─── DB 备份导出 / 导入 ───────────────────────────────────
#
# SQLite 退场（ADR 0089）后不再有可互操作的 .db 文件：
#   * 「导出 DB」直接给整库 pg_dump（app.pgdump），与冷备/备份中心的业务数据成员同源；
#   * 上传导入统一走「备份中心 → 导入备份」（``.luyunbak``，口令加密 + 逐项校验），
#     这里只负责把旧的 .db 请求明确挡回去并给指引，不再静默失败。

from services.backup_service import export_pg_dump_to_file

_DB_IMPORT_GUIDANCE = (
    "SQLite 的 .db 导入已随 ADR 0089 退场（业务库是 PostgreSQL）。"
    "请在「备份中心 → 导入备份」上传 .luyunbak 备份包（口令加密，"
    "恢复前会做两层校验并自动建本机回滚快照）"
)


def _unlink_export_temp(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


@router.get("/export/db")
async def export_db(db=Depends(get_db)):
    """导出整库 pg_dump（成员名与备份/冷备一致：app.pgdump）。"""
    ts = datetime.now(CHINA_TZ).strftime("%Y%m%d-%H%M%S")
    filename = f"luyun-export-{ts}.pgdump"
    fd, tmp_path = tempfile.mkstemp(suffix=".pgdump", prefix="luyun-export-")
    os.close(fd)
    try:
        await export_pg_dump_to_file(tmp_path)
        _audit("export_db", "pgdump", f"path={filename}")
        await _broadcast_admin_event("export_db", "pgdump")
        return FileResponse(
            tmp_path,
            filename=filename,
            media_type="application/octet-stream",
            background=BackgroundTask(_unlink_export_temp, tmp_path),
        )
    except Exception as e:
        _unlink_export_temp(tmp_path)
        logger.error(f"导出 DB 失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/import/preview")
async def import_db_preview(file: UploadFile, db=Depends(get_db)):
    """已退场：.db 合并导入没有对应物，统一给指引。"""
    raise HTTPException(status_code=400, detail=_DB_IMPORT_GUIDANCE)


@router.post("/import/execute")
async def import_db_execute(file: UploadFile, db=Depends(get_db)):
    """已退场：.db 合并导入没有对应物，统一给指引。"""
    raise HTTPException(status_code=400, detail=_DB_IMPORT_GUIDANCE)


@router.get("/scraper-health")
async def get_scraper_health():
    """采集与对账健康状态（data/scraper_health.json）。"""
    from services.scraper_health import read_health
    from services.reconcile_job import is_reconcile_running

    health = read_health()
    health["reconcile_running"] = is_reconcile_running()
    return {"success": True, "health": health}


@router.get("/reconcile-status")
async def get_reconcile_status():
    """对账运行中的实时进度（进程内存态，配合 admin topic 的 nudge 轮询）。"""
    from services.reconcile_job import get_reconcile_progress

    return {"success": True, "progress": get_reconcile_progress()}


@router.get("/reconcile-result")
async def get_reconcile_result(date: str = Query(..., description="营业日 YYYY-MM-DD")):
    """读取某营业日已落盘的对账结果（含完整差异明细）。"""
    import json

    report_path = Path(settings.DATABASE_DIR) / "reconcile" / f"reconcile_{date}.json"
    if not report_path.exists():
        return {"success": False, "error": "该日期尚无对账报告"}
    try:
        data = json.loads(report_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        raise HTTPException(status_code=500, detail=f"报告读取失败: {exc}")
    return {"success": True, "result": data}


@router.post("/reconcile")
async def trigger_reconcile(body: ReconcileRequest, db=Depends(get_db)):
    """后台触发已结账单对账。"""
    from main import restaurant_scraper
    from services.reconcile_job import execute_reconcile, is_reconcile_running

    if is_reconcile_running():
        raise HTTPException(status_code=409, detail="对账任务正在运行中")
    if restaurant_scraper is None:
        raise HTTPException(status_code=503, detail="爬虫未就绪")

    async def _run():
        try:
            await execute_reconcile(
                db,
                restaurant_scraper,
                body.date,
                fix=body.fix,
                notify=body.notify,
            )
        except Exception as exc:
            logger.error("后台对账失败: %s", exc)

    asyncio.create_task(_run())
    _audit("reconcile", "-", f"date={body.date or 'auto'} fix={body.fix} notify={body.notify}")
    return {
        "success": True,
        "message": "对账任务已启动",
        "date": body.date,
        "fix": body.fix,
        "notify": body.notify,
    }
