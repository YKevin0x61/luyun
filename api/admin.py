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
import csv
import io
import tempfile
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from fastapi import APIRouter, HTTPException, Query, Depends, Request, UploadFile, Header
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel
from starlette.background import BackgroundTask

from config import settings
from database import ALL_TABLES, get_db
from db_core.business_day import business_day_window
from db_core.schema import (
    ADMIN_READ_ONLY_TABLES,
    ATTENDANCE_TABLES,
    AUTH_PHYSICAL_TABLES,
    HYGIENE_TABLES,
    OVERTIME_TABLES,
    PREP_CATEGORY_TABLES,
    PURCHASE_TABLES,
    RECIPE_TABLES,
    SCHEDULING_TABLES,
    STAFF_MEAL_TABLES,
    TABLE_GROUPS,
    TEACHING_TABLES,
    TRAINING_TABLES,
    WASTAGE_TABLES,
    WECOM_PUSH_TABLES,
)
from api.security import verify_admin_token
from services.dish_catalog import get_dish_catalog

logger = logging.getLogger(__name__)
audit_logger = logging.getLogger("admin_audit")

CHINA_TZ = timezone(timedelta(hours=8))

# 只读口径的唯一来源是 db_core/schema.py：catalog、/schema、写门禁都读这一份，
# 不再在路由里维护第二份（2026-12-13 漂移事故：31 张只读表在页面上显示可写）。
_ADMIN_READ_ONLY_TABLES = frozenset(ADMIN_READ_ONLY_TABLES)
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
    if table_name == "app_settings":
        raise HTTPException(
            status_code=403,
            detail="配置表为只读表，请在「系统设置」对应页面维护",
        )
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
    if table_name in WECOM_PUSH_TABLES:
        raise HTTPException(
            status_code=403, detail="企微推送相关表为只读表，请通过企微推送页面维护"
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
    if table_name in STAFF_MEAL_TABLES:
        raise HTTPException(
            status_code=403, detail="员工餐表为只读表，请通过员工餐页面维护"
        )
    if table_name in PURCHASE_TABLES:
        raise HTTPException(
            status_code=403, detail="厨房采购表为只读表，请通过厨房采购页面维护"
        )
    if table_name in TRAINING_TABLES:
        raise HTTPException(
            status_code=403, detail="培训表为只读表，请通过培训页面维护"
        )
    if table_name in PREP_CATEGORY_TABLES:
        raise HTTPException(
            status_code=403, detail="备货分类表为只读表，请通过备货品的分类管理维护"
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
                # 认证表与企微推送域整表不可单表导出：前端据此隐藏入口，
                # 后端 export_table_csv 仍会再挡一次（不能只靠界面）。
                "exportable": table != "logs" and table.lower() not in _CSV_DENIED_TABLES,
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
            elif table in WECOM_PUSH_TABLES:
                meta["read_only_reason"] = "请通过企微推送页面维护"
            elif table in OVERTIME_TABLES:
                meta["read_only_reason"] = "请通过加班与补钟页面维护"
            elif table in ATTENDANCE_TABLES:
                meta["read_only_reason"] = "请通过节假日日历页面维护"
            elif table in TEACHING_TABLES:
                meta["read_only_reason"] = "请通过教学视频页面维护"
            elif table == "app_settings":
                meta["read_only_reason"] = "请通过系统设置页维护"
            elif table in STAFF_MEAL_TABLES:
                meta["read_only_reason"] = "请通过员工餐页面维护"
            elif table in PURCHASE_TABLES:
                meta["read_only_reason"] = "请通过厨房采购页面维护"
            elif table in TRAINING_TABLES:
                meta["read_only_reason"] = "请通过培训页面维护"
            elif table in PREP_CATEGORY_TABLES:
                meta["read_only_reason"] = "请通过备货品的分类管理维护"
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
    # 主键可能是 BIGINT（orders.id）或 TEXT（app_settings.key）；不能写死 int。
    row_ids: List[Union[int, str]]


class RowBatchUpdate(BaseModel):
    row_ids: List[Union[int, str]]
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


_BOOLEAN_COLUMN_TYPES = frozenset({"boolean", "bool"})
_TEMPORAL_COLUMN_TYPES = frozenset({
    "date",
    "time without time zone",
    "time with time zone",
    "timestamp without time zone",
    "timestamp with time zone",
})

_TRUTHY_SEARCH = frozenset({"true", "1", "是", "yes", "y"})
_FALSY_SEARCH = frozenset({"false", "0", "否", "no", "n"})
_LIKE_ESCAPE = "!"


def _quote_ident(name: str) -> str:
    """标识符统一加双引号；调用方必须先过表名/列名的白名单正则。"""
    return '"' + name.replace('"', '""') + '"'


def _escape_like(value: str) -> str:
    """转义 LIKE 的通配符；配合 `ESCAPE '!'` 使用。"""
    return (
        value.replace(_LIKE_ESCAPE, _LIKE_ESCAPE * 2)
        .replace("%", _LIKE_ESCAPE + "%")
        .replace("_", _LIKE_ESCAPE + "_")
    )


def _is_boolean_column_type(data_type: Any) -> bool:
    return str(data_type or "").strip().lower() in _BOOLEAN_COLUMN_TYPES


def _is_temporal_column_type(data_type: Any) -> bool:
    return str(data_type or "").strip().lower() in _TEMPORAL_COLUMN_TYPES


def _parse_boolean_search(search_field: str, raw: str) -> bool:
    text = str(raw or "").strip().lower()
    if text in _TRUTHY_SEARCH:
        return True
    if text in _FALSY_SEARCH:
        return False
    raise HTTPException(
        status_code=400,
        detail=f"「{search_field}」是布尔列，只能填 true/false（或 1/0、是/否）",
    )


def _pk_columns(columns: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [c for c in columns if c.get("pk")]


def _coerce_row_id(columns: List[Dict[str, Any]], raw) -> Any:
    """把 URL/JSON 里的 rowid 还原成主键列的真实类型。

    `app_settings.key` 是 TEXT 主键、`orders.id` 是 BIGINT；同一条通用 CRUD
    路由必须两者都能走，不能把 row_id 写死成 int（那会让 TEXT 主键表 422）。
    """
    pks = _pk_columns(columns)
    if len(pks) != 1:
        raise HTTPException(
            status_code=400,
            detail="这张表不是单列主键，暂不支持通用行编辑/删除",
        )
    column = pks[0]
    text = str(raw).strip()
    if not text:
        raise HTTPException(status_code=400, detail="记录 ID 不能为空")
    if _is_numeric_column_type(column["type"]):
        try:
            value = int(text)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="记录 ID 必须是整数") from exc
        if value <= 0:
            raise HTTPException(status_code=400, detail="记录 ID 必须为正整数")
        return value
    return text


def _admin_error(exc: Exception, table_name: str, action: str) -> HTTPException:
    """把 asyncpg 异常翻成店长能照做的中文，而不是把 PG 原文渲染到表格区。"""
    name = exc.__class__.__name__
    if _is_missing_table_error(exc):
        return HTTPException(status_code=400, detail=_missing_table_detail(table_name))
    if name == "UniqueViolationError":
        return HTTPException(
            status_code=409, detail="该记录与现有数据冲突（唯一键重复），请修改后重试"
        )
    if name == "ForeignKeyViolationError":
        return HTTPException(
            status_code=409, detail="该记录被其他数据引用，或引用了不存在的记录"
        )
    if name == "NotNullViolationError":
        return HTTPException(status_code=400, detail="必填字段不能为空")
    if name in {
        "InvalidTextRepresentationError",
        "InvalidDatetimeFormatError",
        "DatatypeMismatchError",
        "DataError",
    }:
        return HTTPException(
            status_code=400,
            detail="字段值格式不正确，请检查数字/日期/布尔值的写法",
        )
    if name == "UndefinedColumnError":
        return HTTPException(status_code=400, detail="字段不存在")
    if name == "DuplicateColumnError":
        return HTTPException(status_code=400, detail="字段已存在")
    if name == "DuplicateTableError":
        return HTTPException(status_code=409, detail="同名备份表已存在，请稍后重试")
    if name in {"DependentObjectsStillExistError", "InvalidTableDefinitionError"}:
        return HTTPException(
            status_code=409, detail="该字段被索引/约束依赖，请先处理依赖再删除"
        )
    logger.error("%s失败（%s）: %s", action, table_name, exc)
    return HTTPException(status_code=500, detail="数据库操作失败，请查看运行日志")


def _raise_admin_error(exc: Exception, table_name: str, action: str) -> None:
    """抛出中文映射后的 HTTPException；保留原异常便于日志追溯。"""
    raise _admin_error(exc, table_name, action) from exc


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
        _raise_admin_error(e, table_name, "读取表结构")


CSV_EXPORT_MAX_ROWS = 10_000

# 单表导出在服务端剔除的敏感列：不依赖前端隐藏，导出包离开机器后也看不到。
_CSV_EXCLUDED_COLUMNS = frozenset({
    "password_hash", "session_id", "token_hash", "phone", "phone_number",
    "mobile", "id_card_no", "base_salary", "submitter_phone",
    "photographer_phone", "opener_phone",
})

# 推送域整表不可导：正文与收件人会绕开推送页面的可见范围；认证表同理。
_CSV_DENIED_TABLES = frozenset(AUTH_PHYSICAL_TABLES) | frozenset(WECOM_PUSH_TABLES)

_CSV_FORMULA_PREFIXES = ("=", "+", "@", "\t", "\r")


def _csv_cell(value: Any) -> str:
    """单元格转义：NULL 记空、布尔用小写、日期用 ISO；公式开头加 ' 防 CSV 注入。"""
    if value is None:
        return ""
    if isinstance(value, bool):
        text = "true" if value else "false"
    elif isinstance(value, datetime):
        text = value.isoformat(sep=" ")
    else:
        text = str(value)
    if text[:1] in _CSV_FORMULA_PREFIXES:
        return "'" + text
    if text[:1] == "-" and not text[1:2].isdigit():
        return "'" + text
    return text


async def _build_rows_query(
    conn,
    table_name: str,
    table_columns: List[Dict[str, Any]],
    search_field: Optional[str],
    search_value: Optional[str],
    sort_field: Optional[str],
    sort_dir: str,
) -> tuple[str, List[Any], str]:
    """构造读表 / 单表导出共用的 WHERE 与 ORDER BY：页面筛出来的行，CSV 必须一致。"""
    col_by_lower = {c["name"].lower(): c for c in table_columns}
    conditions: List[str] = []
    params: List[Any] = []
    if search_field and search_value:
        if not re.match(r'^[a-zA-Z_][a-zA-Z0-9_]*$', search_field):
            raise HTTPException(status_code=400, detail="无效的搜索字段")
        _ensure_not_redacted(table_name, search_field)
        column = col_by_lower.get(search_field.lower())
        if column is None:
            raise HTTPException(status_code=400, detail=f"字段 {search_field} 不存在")
        real_name = column["name"]
        quoted = _quote_ident(real_name)
        raw = str(search_value).strip()
        # 按列类型选操作符：数值等值、布尔等值、日期/文本先转文本再子串匹配。
        # 全走 LIKE 会让数值/布尔/日期列抛 PG 原文错误（bool = text 没有隐式转换）。
        if _is_numeric_column_type(column["type"]):
            if not re.fullmatch(r'-?\d+(?:\.\d+)?', raw):
                raise HTTPException(
                    status_code=400,
                    detail=f"「{real_name}」是数值列，只能填数字",
                )
            conditions.append(f"{quoted} = ?")
            params.append(float(raw) if "." in raw else int(raw))
        elif _is_boolean_column_type(column["type"]):
            conditions.append(f"{quoted} = ?")
            params.append(_parse_boolean_search(real_name, raw))
        else:
            conditions.append(
                f"CAST({quoted} AS TEXT) LIKE ? ESCAPE '{_LIKE_ESCAPE}'"
            )
            params.append(f"%{_escape_like(raw)}%")

    where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
    if sort_field:
        if not re.match(r'^[a-zA-Z_][a-zA-Z0-9_]*$', sort_field):
            raise HTTPException(status_code=400, detail="无效的排序字段")
        _ensure_not_redacted(table_name, sort_field)
        sort_column = col_by_lower.get(sort_field.lower())
        if sort_column is None:
            raise HTTPException(status_code=400, detail=f"字段 {sort_field} 不存在")
        order = f"ORDER BY {_quote_ident(sort_column['name'])} {sort_dir.upper()}"
    else:
        # 没有排序键时 PG 不保证分页顺序，LIMIT/OFFSET 会重复或漏行；用行标识兜底。
        row_key = await conn.row_key_column(table_name)
        order = f"ORDER BY {_quote_ident(row_key)} ASC"
    return where, params, order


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
        table_columns = await _load_table_columns(conn, table_name)
        where, params, order = await _build_rows_query(
            conn, table_name, table_columns,
            search_field, search_value, sort_field, sort_dir,
        )

        async with conn.cursor() as cursor:
            await cursor.execute(
                f"SELECT COUNT(*) FROM {_quote_ident(table_name)} {where}", params
            )
            total = (await cursor.fetchone())[0]

            offset = (page - 1) * page_size
            await cursor.execute(
                f"SELECT rowid AS rowid, * FROM {_quote_ident(table_name)} "
                f"{where} {order} LIMIT ? OFFSET ?",
                params + [page_size, offset]
            )
            rows = await cursor.fetchall()
            result_columns = [d[0] for d in cursor.description] if cursor.description else []

        results = []
        redacted_columns = _ADMIN_REDACTED_COLUMNS.get(table_name, ())
        for row in rows:
            d = {}
            for i, col in enumerate(result_columns):
                val = row[i]
                if col in redacted_columns and val not in (None, ""):
                    val = "已隐藏"
                # 不再把「看起来像日期的字符串」猜成 datetime：那会把 TEXT 日期列
                #（如 '2026-01-01'）改成 'T00:00:00' 并在编辑回写时污染数据。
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
        _raise_admin_error(e, table_name, "读取表数据")


@router.get("/tables/{table_name}/export.csv")
async def export_table_csv(
    table_name: str,
    request: Request,
    search_field: Optional[str] = None,
    search_value: Optional[str] = None,
    sort_field: Optional[str] = None,
    sort_dir: str = Query("asc", pattern="^(asc|desc)$"),
    db=Depends(get_db),
):
    """按当前筛选/排序导出单表 CSV：最多 1 万行，服务端剔除敏感列。

    页面上筛出来什么，CSV 就导出什么；超限时引导去「备份 / 迁移」导整库包，
    而不是静默截断。认证表与推送域整表不可导（它们的可见范围只在各自页面）。
    """
    if not re.match(r'^[a-zA-Z_][a-zA-Z0-9_]*$', table_name):
        raise HTTPException(status_code=400, detail="无效的表名")
    _ensure_admin_readable(table_name)
    if table_name in _CSV_DENIED_TABLES:
        raise HTTPException(
            status_code=403,
            detail="认证表与企微推送表不支持单表导出，请使用整库备份",
        )

    try:
        conn = _table_conn(db, table_name)
        table_columns = await _load_table_columns(conn, table_name)
        where, params, order = await _build_rows_query(
            conn, table_name, table_columns,
            search_field, search_value, sort_field, sort_dir,
        )
        async with conn.cursor() as cursor:
            await cursor.execute(
                f"SELECT COUNT(*) FROM {_quote_ident(table_name)} {where}", params
            )
            total = (await cursor.fetchone())[0]
            if total > CSV_EXPORT_MAX_ROWS:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"当前筛选结果 {total} 行，超过单表导出上限 "
                        f"{CSV_EXPORT_MAX_ROWS} 行；请缩小筛选范围，"
                        "或在「备份 / 迁移」里导出整库备份"
                    ),
                )
            await cursor.execute(
                f"SELECT * FROM {_quote_ident(table_name)} {where} {order} LIMIT ?",
                params + [CSV_EXPORT_MAX_ROWS],
            )
            rows = await cursor.fetchall()
            result_columns = [d[0] for d in cursor.description] if cursor.description else []

        export_columns = [
            name for name in result_columns
            if name.lower() not in _CSV_EXCLUDED_COLUMNS
        ]
        if not export_columns:
            raise HTTPException(status_code=400, detail="这张表的字段都不可导出")
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(export_columns)
        for row in rows:
            values = {name: row[i] for i, name in enumerate(result_columns)}
            writer.writerow([_csv_cell(values[name]) for name in export_columns])
        # BOM 让 Excel 直接按 UTF-8 打开中文，不再乱码。
        content = ("\ufeff" + buf.getvalue()).encode("utf-8")
        client = request.client.host if getattr(request, "client", None) else "-"
        _audit(
            "export_csv",
            table_name,
            (
                f"rows={len(rows)} total={total} "
                f"search={search_field or '-'}:{search_value or '-'} "
                f"sort={sort_field or '-'} {sort_dir} actor={client}"
            ),
        )
        ts = datetime.now(CHINA_TZ).strftime("%Y%m%d-%H%M%S")
        return Response(
            content=content,
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{table_name}-{ts}.csv"'
            },
        )
    except HTTPException:
        raise
    except Exception as e:
        _raise_admin_error(e, table_name, "导出表数据")


@router.post("/tables/{table_name}/rows")
async def insert_row(table_name: str, row: RowCreate, db=Depends(get_db)):
    """插入一行数据。"""
    if not re.match(r'^[a-zA-Z_][a-zA-Z0-9_]*$', table_name):
        raise HTTPException(status_code=400, detail="无效的表名")
    _reject_read_only_table_write(table_name)

    try:
        conn = _table_conn(db, table_name)
        table_columns = await _load_table_columns(conn, table_name)
        if not table_columns:
            raise HTTPException(status_code=400, detail="这张表没有字段，无法新增")
        col_by_lower = {c["name"].lower(): c for c in table_columns}

        # 只允许写真实存在的列：不再用 set 拼「全表列 + 两个时间戳」。
        values_by_name: Dict[str, Any] = {}
        for key, val in row.values.items():
            column = col_by_lower.get(str(key).lower())
            if column is None:
                raise HTTPException(status_code=400, detail=f"字段 {key} 不存在")
            real_name = column["name"]
            _ensure_not_redacted(table_name, real_name)
            values_by_name[real_name] = val

        # 只给**表里真实存在**的时间戳列补 now；其余列的 None/'' 原样保留，
        # 让 PG 的 NOT NULL / 类型约束给出明确错误，而不是把文本列写成 ISO 串。
        now = datetime.now(CHINA_TZ).isoformat()
        for ts_name in ("created_at", "updated_at"):
            column = col_by_lower.get(ts_name)
            if column is None:
                continue
            real_name = column["name"]
            if values_by_name.get(real_name) not in (None, ""):
                continue
            values_by_name[real_name] = now

        if not values_by_name:
            raise HTTPException(status_code=400, detail="没有有效字段可插入")

        insert_columns = list(values_by_name.keys())
        insert_values = [values_by_name[c] for c in insert_columns]
        pks = _pk_columns(table_columns)
        returning_column = pks[0]["name"] if len(pks) == 1 else None
        sql = (
            f"INSERT INTO {_quote_ident(table_name)} "
            f"({', '.join(_quote_ident(c) for c in insert_columns)}) "
            f"VALUES ({', '.join(['?'] * len(insert_columns))})"
        )
        if returning_column:
            # 用 RETURNING 拿刚插入的主键；不再 SELECT ... ORDER BY rowid DESC
            #（并发插入会拿到别人的行，SELECT 失败还会把已成功的插入报成 500）。
            sql += f" RETURNING {_quote_ident(returning_column)}"

        async with conn.cursor() as cursor:
            await cursor.execute(sql, insert_values)
            if returning_column:
                inserted = await cursor.fetchone()
                new_id = inserted[0] if inserted else None
            else:
                new_id = cursor.lastrowid
        await db.table(table_name).commit()

        logger.info(f"✅ 插入 {table_name} 行成功: {new_id}")
        _audit("insert_row", table_name, f"rowid={new_id}, columns={','.join(insert_columns)}")
        await _broadcast_admin_event("insert_row", table_name, rowid=new_id)
        message = f"插入成功 (ID: {new_id})" if new_id is not None else "插入成功"
        return {"success": True, "rowid": new_id, "message": message}
    except HTTPException:
        raise
    except Exception as e:
        _raise_admin_error(e, table_name, "插入行")


@router.put("/tables/{table_name}/rows/{row_id}")
async def update_row(table_name: str, row_id: str, row: RowUpdate, db=Depends(get_db)):
    """更新一行数据。主键类型由表结构决定（BIGINT 或 TEXT）。"""
    if not re.match(r'^[a-zA-Z_][a-zA-Z0-9_]*$', table_name):
        raise HTTPException(status_code=400, detail="无效的表名")
    _reject_read_only_table_write(table_name)

    try:
        conn = _table_conn(db, table_name)
        table_columns = await _load_table_columns(conn, table_name)
        col_by_lower = {c["name"].lower(): c for c in table_columns}

        values_by_name: Dict[str, Any] = {}
        for key, val in row.values.items():
            column = col_by_lower.get(str(key).lower())
            if column is None:
                raise HTTPException(status_code=400, detail=f"字段 {key} 不存在")
            real_name = column["name"]
            if column["pk"]:
                raise HTTPException(status_code=403, detail=f"主键字段不能修改: {real_name}")
            if real_name.lower() == "tenant_id":
                # tenant_id 是租户隔离边界：单行编辑放行等于把一行挪进别的租户，
                # 与 drop_column 的 403 语义保持一致。
                raise HTTPException(status_code=403, detail=f"租户隔离字段不能修改: {real_name}")
            _ensure_not_redacted(table_name, real_name)
            values_by_name[real_name] = val

        if not values_by_name:
            raise HTTPException(status_code=400, detail="没有有效字段可更新")

        # 单行编辑也统一 bump updated_at（批量更新原本就 bump），否则两条路径的
        # 「最后修改时间」语义不一致。
        now = datetime.now(CHINA_TZ).isoformat()
        updated_column = col_by_lower.get("updated_at")
        if updated_column:
            real_name = updated_column["name"]
            if values_by_name.get(real_name) in (None, ""):
                values_by_name[real_name] = now

        for real_name, val in values_by_name.items():
            column = col_by_lower[real_name.lower()]
            if val is None and column["notnull"]:
                raise HTTPException(status_code=400, detail=f"字段 {real_name} 不能为空")

        pks = _pk_columns(table_columns)
        if len(pks) != 1:
            raise HTTPException(
                status_code=400, detail="这张表不是单列主键，暂不支持通用行编辑"
            )
        pk_name = pks[0]["name"]
        real_row_id = _coerce_row_id(table_columns, row_id)

        cols = list(values_by_name.keys())
        set_clause = ", ".join([f"{_quote_ident(c)} = ?" for c in cols])
        params = [values_by_name[c] for c in cols] + [real_row_id]
        # 只记**脱敏后**的值：与读路径共用 `_ADMIN_REDACTED_COLUMNS`（SEC-06）。
        logger.warning(_update_log_line(table_name, real_row_id, values_by_name))

        async with conn.cursor() as cursor:
            await cursor.execute(
                f"UPDATE {_quote_ident(table_name)} SET {set_clause} "
                f"WHERE {_quote_ident(pk_name)} = ?",
                params
            )
            affected = cursor.rowcount
        await db.table(table_name).commit()

        logger.info(f"✅ 更新 {table_name} rowid={real_row_id}, 影响行数: {affected}")
        _audit("update_row", table_name, f"rowid={real_row_id}, affected={affected}, columns={','.join(cols)}")
        await _broadcast_admin_event("update_row", table_name, rowid=real_row_id, affected=affected)
        return {"success": True, "affected": affected, "message": f"更新成功 (影响: {affected} 行)"}
    except HTTPException:
        raise
    except Exception as e:
        _raise_admin_error(e, table_name, "更新行")


@router.delete("/tables/{table_name}/rows/{row_id}")
async def delete_row(table_name: str, row_id: str, db=Depends(get_db)):
    """删除一行数据。主键类型由表结构决定（BIGINT 或 TEXT）。"""
    if not re.match(r'^[a-zA-Z_][a-zA-Z0-9_]*$', table_name):
        raise HTTPException(status_code=400, detail="无效的表名")
    _reject_read_only_table_write(table_name)
    if table_name not in _ADMIN_WRITABLE_TABLES:
        raise HTTPException(status_code=403, detail="系统表禁止修改")

    try:
        conn = _table_conn(db, table_name)
        table_columns = await _load_table_columns(conn, table_name)
        pks = _pk_columns(table_columns)
        if len(pks) != 1:
            raise HTTPException(
                status_code=400, detail="这张表不是单列主键，暂不支持通用行删除"
            )
        pk_name = pks[0]["name"]
        real_row_id = _coerce_row_id(table_columns, row_id)

        async with conn.cursor() as cursor:
            await cursor.execute(
                f"DELETE FROM {_quote_ident(table_name)} "
                f"WHERE {_quote_ident(pk_name)} = ?",
                (real_row_id,),
            )
            affected = cursor.rowcount
        await db.table(table_name).commit()

        logger.info(f"✅ 删除 {table_name} rowid={real_row_id}, 影响行数: {affected}")
        _audit("delete_row", table_name, f"rowid={real_row_id}, affected={affected}")
        await _broadcast_admin_event("delete_row", table_name, rowid=real_row_id, affected=affected)
        return {"success": True, "affected": affected, "message": f"删除成功 (影响: {affected} 行)"}
    except HTTPException:
        raise
    except Exception as e:
        _raise_admin_error(e, table_name, "删除行")


@router.post("/tables/{table_name}/rows/batch-delete")
async def batch_delete_rows(table_name: str, body: RowBatchDelete, db=Depends(get_db)):
    """批量删除多行数据（按 rowid）。"""
    if not re.match(r'^[a-zA-Z_][a-zA-Z0-9_]*$', table_name):
        raise HTTPException(status_code=400, detail="无效的表名")
    _reject_read_only_table_write(table_name)
    if table_name not in _ADMIN_WRITABLE_TABLES:
        raise HTTPException(status_code=403, detail="系统表禁止修改")

    raw_ids = list(dict.fromkeys(str(rid) for rid in body.row_ids))
    if not raw_ids:
        raise HTTPException(status_code=400, detail="row_ids 不能为空")
    if len(raw_ids) > BATCH_DELETE_MAX:
        raise HTTPException(status_code=400, detail=f"单次最多删除 {BATCH_DELETE_MAX} 条")

    try:
        conn = _table_conn(db, table_name)
        table_columns = await _load_table_columns(conn, table_name)
        pks = _pk_columns(table_columns)
        if len(pks) != 1:
            raise HTTPException(
                status_code=400, detail="这张表不是单列主键，暂不支持批量删除"
            )
        pk_name = pks[0]["name"]
        row_ids = [_coerce_row_id(table_columns, rid) for rid in raw_ids]

        placeholders = ",".join("?" for _ in row_ids)
        async with conn.cursor() as cursor:
            await cursor.execute(
                f"DELETE FROM {_quote_ident(table_name)} "
                f"WHERE {_quote_ident(pk_name)} IN ({placeholders})",
                row_ids,
            )
            affected = cursor.rowcount
        await db.table(table_name).commit()

        logger.info(f"✅ 批量删除 {table_name} {len(row_ids)} 个 rowid, 影响行数: {affected}")
        _audit(
            "batch_delete_rows",
            table_name,
            f"requested={len(row_ids)}, affected={affected}, rowids={row_ids}",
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
        _raise_admin_error(e, table_name, "批量删除行")


@router.post("/tables/{table_name}/rows/batch-update")
async def batch_update_rows(table_name: str, body: RowBatchUpdate, db=Depends(get_db)):
    """批量将选中行的同一字段更新为同一值。"""
    if not re.match(r'^[a-zA-Z_][a-zA-Z0-9_]*$', table_name):
        raise HTTPException(status_code=400, detail="无效的表名")
    _reject_read_only_table_write(table_name)
    if table_name not in _ADMIN_WRITABLE_TABLES:
        raise HTTPException(status_code=403, detail="系统表禁止修改")

    raw_ids = list(dict.fromkeys(str(rid) for rid in body.row_ids))
    if not raw_ids:
        raise HTTPException(status_code=400, detail="row_ids 不能为空")
    if len(raw_ids) > BATCH_UPDATE_MAX:
        raise HTTPException(status_code=400, detail=f"单次最多更新 {BATCH_UPDATE_MAX} 条")

    try:
        conn = _table_conn(db, table_name)
        table_columns = await _load_table_columns(conn, table_name)
        col_meta = _validate_batch_update_column(body.column, table_columns)
        column = col_meta["name"]
        _ensure_not_redacted(table_name, column)
        if column.lower() == "tenant_id":
            raise HTTPException(status_code=403, detail=f"租户隔离字段不能修改: {column}")
        if body.value is None and col_meta["notnull"]:
            raise HTTPException(status_code=400, detail=f"字段 {column} 不能为空")

        pks = _pk_columns(table_columns)
        if len(pks) != 1:
            raise HTTPException(
                status_code=400, detail="这张表不是单列主键，暂不支持批量更新"
            )
        pk_name = pks[0]["name"]
        row_ids = [_coerce_row_id(table_columns, rid) for rid in raw_ids]

        now = datetime.now(CHINA_TZ).isoformat()
        set_parts = [f"{_quote_ident(column)} = ?"]
        params: List[Any] = [body.value]
        updated_column = next(
            (c for c in table_columns if c["name"].lower() == "updated_at"), None
        )
        if updated_column and column.lower() != "updated_at":
            set_parts.append(f"{_quote_ident(updated_column['name'])} = ?")
            params.append(now)

        placeholders = ",".join("?" for _ in row_ids)
        params.extend(row_ids)
        sql = (
            f"UPDATE {_quote_ident(table_name)} SET {', '.join(set_parts)} "
            f"WHERE {_quote_ident(pk_name)} IN ({placeholders})"
        )

        async with conn.cursor() as cursor:
            await cursor.execute(sql, params)
            affected = cursor.rowcount
        await db.table(table_name).commit()

        logger.info(
            f"✅ 批量更新 {table_name}.{column} rowids={len(row_ids)}, 影响行数: {affected}"
        )
        logged_value = _redacted_values_for_log(table_name, {column: body.value}).get(column)
        _audit(
            "batch_update_rows",
            table_name,
            f"column={column}, value={logged_value!r}, requested={len(row_ids)}, "
            f"affected={affected}, rowids={row_ids}",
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
        _raise_admin_error(e, table_name, "批量更新行")


@router.post("/tables/{table_name}/columns")
async def add_column(table_name: str, col: ColumnAdd, db=Depends(get_db)):
    """添加字段（PG 的 ALTER TABLE ADD COLUMN）。"""
    if not re.match(r'^[a-zA-Z_][a-zA-Z0-9_]*$', table_name):
        raise HTTPException(status_code=400, detail="无效的表名")
    _reject_read_only_table_write(table_name)
    if not re.match(r'^[a-zA-Z_][a-zA-Z0-9_]*$', col.column_name):
        raise HTTPException(status_code=400, detail="无效的字段名")
    if col.column_name.lower() == "rowid":
        raise HTTPException(
            status_code=403, detail="rowid 是行定位别名，不能作为字段名"
        )
    col_type = col.column_type.upper()
    pg_type = _PG_COLUMN_TYPES.get(col_type)
    if pg_type is None:
        raise HTTPException(status_code=400, detail="不支持的字段类型")

    try:
        conn = _table_conn(db, table_name)
        existing = {c["name"].lower() for c in await _load_table_columns(conn, table_name)}
        if col.column_name.lower() in existing:
            raise HTTPException(status_code=400, detail=f"字段 {col.column_name} 已存在")

        # 表名/字段名已过白名单正则，再加引号只是防保留字（orders 有 status/source）。
        sql = (
            f'ALTER TABLE {_quote_ident(table_name)} '
            f'ADD COLUMN {_quote_ident(col.column_name)} {pg_type}'
        )
        # DDL 里不能放绑定参数（PG 只允许表达式位置用参数），默认值只能内联，
        # 因此按类型严格校验后再落成字面量。
        if col.default_value is not None:
            sql += f" DEFAULT {_sql_literal(col.default_value, col_type)}"
        if not col.nullable:
            sql += " NOT NULL"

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
        _raise_admin_error(e, table_name, "添加字段")


@router.delete("/tables/{table_name}/columns/{column_name}")
async def drop_column(table_name: str, column_name: str, db=Depends(get_db)):
    """删除字段（PG 的 ALTER TABLE DROP COLUMN），删前必须留一份整表快照。"""
    if not re.match(r'^[a-zA-Z_][a-zA-Z0-9_]*$', table_name):
        raise HTTPException(status_code=400, detail="无效的表名")
    _reject_read_only_table_write(table_name)
    if not re.match(r'^[a-zA-Z_][a-zA-Z0-9_]*$', column_name):
        raise HTTPException(status_code=400, detail="无效的字段名")
    if column_name.lower() == "rowid":
        raise HTTPException(status_code=403, detail="rowid 是行定位别名，不能删除")

    try:
        conn = _table_conn(db, table_name)
        columns = await _load_table_columns(conn, table_name)
        column = next(
            (c for c in columns if c["name"].lower() == column_name.lower()), None
        )
        if column is None:
            raise HTTPException(status_code=404, detail=f"字段 {column_name} 不存在")
        real_name = column["name"]
        if column["pk"]:
            raise HTTPException(status_code=403, detail=f"禁止删除主键字段: {real_name}")
        if real_name.lower() == "tenant_id":
            raise HTTPException(status_code=403, detail="禁止删除租户隔离字段: tenant_id")
        if real_name.lower() in {"created_at", "updated_at", "id"}:
            raise HTTPException(status_code=403, detail=f"禁止删除系统字段: {real_name}")

        # DDL 会自动提交、没有迁移文件可回滚；删列前用同库快照兜底，
        # 出事时能 CREATE TABLE ... AS SELECT 把整表数据找回来。
        stamp = datetime.now(CHINA_TZ).strftime("%Y%m%d_%H%M%S")
        backup_table = (
            f"bak_{stamp}_{os.urandom(2).hex()}_"
            f"{table_name[:16]}_{real_name[:12]}"
        )
        cursor = await conn.execute(
            f"CREATE TABLE {_quote_ident(backup_table)} "
            f"AS SELECT * FROM {_quote_ident(table_name)}"
        )
        await cursor.close()

        cursor = await conn.execute(
            f"ALTER TABLE {_quote_ident(table_name)} "
            f"DROP COLUMN {_quote_ident(real_name)}"
        )
        await cursor.close()
        await db.table(table_name).commit()

        logger.info(f"✅ 删除字段 {table_name}.{real_name} 成功（备份表 {backup_table}）")
        _audit(
            "drop_column",
            table_name,
            f"column={real_name}, backup_table={backup_table}",
        )
        await _broadcast_admin_event("drop_column", table_name, column=real_name)
        return {
            "success": True,
            "message": f"字段 {real_name} 已删除（备份表 {backup_table}）",
            "backup_table": backup_table,
        }
    except HTTPException:
        raise
    except Exception as e:
        _raise_admin_error(e, table_name, "删除字段")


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
        _raise_admin_error(e, table_name, "读取表统计")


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
async def export_db(
    request: Request,
    acknowledge_auth_columns: bool = Query(
        False, description="确认整库包含管理员密码哈希与会话标识"
    ),
    db=Depends(get_db),
):
    """导出整库 pg_dump（成员名与备份/冷备一致：app.pgdump）。

    整库会把 admin_user / sessions / api_tokens 一起带走，恢复后管理员密码回到
    导出时的状态；必须显式确认，不能静默导出。
    """
    if not acknowledge_auth_columns:
        raise HTTPException(
            status_code=400,
            detail="整库导出包含管理员密码哈希与会话标识，请确认后再导出",
        )
    ts = datetime.now(CHINA_TZ).strftime("%Y%m%d-%H%M%S")
    filename = f"luyun-export-{ts}.pgdump"
    fd, tmp_path = tempfile.mkstemp(suffix=".pgdump", prefix="luyun-export-")
    os.close(fd)
    try:
        await export_pg_dump_to_file(tmp_path)
        client = request.client.host if getattr(request, "client", None) else "-"
        _audit(
            "export_db",
            "pgdump",
            f"path={filename} auth_columns=acknowledged actor={client}",
        )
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
