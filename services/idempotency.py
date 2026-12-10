#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""幂等键（ADR 0174 / 票 04）：让 App 的写请求能安全重试。

App 断网时把写请求放进 outbox，联网后按退避重发。重发必须只执行一次：否则
一张完成照会变成两条提交、一次请假会变成两条申请。做法是客户端给每个写请求
生成一个 `Idempotency-Key`，服务端第一次执行完把响应体存下来，之后同一个键
只回放、不再执行业务、不再发通知。

**为什么用装饰器而不是 FastAPI 依赖**：依赖没法短路响应（它只能往请求里塞值），
要「命中就回放」只能包在端点外层；但真正短路又会绕过鉴权，所以装饰器要求端点
本身已挂在 `require_staff_session` 之类的门上，并且从已解析的身份参数里取
employee_id —— 本模块不自己解析令牌。

**没有 `Idempotency-Key` 头时行为与从前逐字一致**：直接执行原函数，不查库、
不写库。这个头是可选的，H5 与 KDS 都不带。

**缓存策略**：只缓存 2xx 的响应体（原样字节，回放时不再序列化一次，避免数字
精度或键序变化）。4xx / 5xx 都把占位行删掉 —— 4xx 是请求本身不对，重试还会
得到同一个 4xx（不缓存可以省掉一次「为什么我的 400 被缓存了」的排查）；5xx 是
临时故障，删掉才能让重试真的重新执行。

**并发**：占位行先插（唯一索引挡第二次），插到了才是首次；插不到且响应还没
写好，说明同键的另一个请求正在跑，回 409 让客户端稍后重试。这一点票里没要求，
但缺了它，两个并发的重试会双写。
"""

from __future__ import annotations

import functools
import inspect
import json
import logging
import typing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from fastapi import HTTPException, Response
from fastapi.encoders import jsonable_encoder

from db_core.write_gate import write_unit

logger = logging.getLogger(__name__)

#: 键长下限 / 上限：太短容易撞（也用不了 UUID），太长会撑爆唯一索引。
MIN_KEY_LENGTH = 8
MAX_KEY_LENGTH = 128

#: 保留天数：重试窗口远短于这个数，过期行由 purge_expired() 删。
RETENTION_DAYS = 7


class IdempotencyUnavailable(Exception):
    """库没连上：调用方按「不做幂等」降级，交给业务自己报 503。"""


class IdempotencyBusy(Exception):
    """同键的第一次请求还在跑（占位行在、响应还没写）。"""


@dataclass(frozen=True)
class Replay:
    """命中缓存：原样回放首次的响应。"""

    status_code: int
    body: bytes


def _db():
    from services.app_runtime import get_runtime

    runtime = get_runtime()
    if runtime is None or runtime.db is None:
        return None
    return runtime.db


def _conn():
    """业务库连接。表视图只是拿连接的方式（同 app_notifications / app_auth）。"""
    db = _db()
    if db is None:
        raise IdempotencyUnavailable("db_unavailable")
    return db.table("hygiene_employees").conn


_INSERT_SQL = (
    "INSERT INTO idempotency_keys (tenant_id, employee_id, key) "
    "SELECT e.tenant_id, e.id, ? FROM hygiene_employees e WHERE e.id = ? "
    "ON CONFLICT (tenant_id, employee_id, key) DO NOTHING "
    "RETURNING entry_id"
)


async def begin(employee_id: int, key: str) -> Optional[Replay]:
    """登记一次「我要执行」，或返回上次的响应。

    返回 None 表示这次是首次，调用方执行完要调 [complete]；返回 [Replay] 表示
    命中缓存，直接回放；两个都没有时抛 [IdempotencyBusy]（同键在跑）。
    """
    conn = _conn()
    try:
        async with write_unit(conn) as wconn:
            cursor = await wconn.execute(_INSERT_SQL, (key, int(employee_id)))
            inserted = await cursor.fetchall()
    except IdempotencyUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001 - 记录型旁路，业务不该因此失败
        raise IdempotencyUnavailable(str(exc)) from exc
    if inserted:
        return None
    stored = await _load(employee_id, key)
    if stored is None:
        # 占位行刚被另一个失败的请求删掉了：重插一次，当作首次。
        try:
            async with write_unit(conn) as wconn:
                cursor = await wconn.execute(_INSERT_SQL, (key, int(employee_id)))
                inserted = await cursor.fetchall()
        except Exception as exc:  # noqa: BLE001
            raise IdempotencyUnavailable(str(exc)) from exc
        if inserted:
            return None
        stored = await _load(employee_id, key)
        if stored is None:
            raise IdempotencyBusy()
    status_code, body = stored
    if body is None:
        raise IdempotencyBusy()
    return Replay(status_code=status_code or 200, body=body.encode("utf-8"))


_LOAD_SQL = (
    "SELECT k.status_code, k.response_json FROM idempotency_keys k "
    "JOIN hygiene_employees e ON e.id = k.employee_id AND e.tenant_id = k.tenant_id "
    "WHERE k.employee_id = ? AND k.key = ? LIMIT 1"
)


async def _load(employee_id: int, key: str):
    cursor = await _conn().execute(_LOAD_SQL, (int(employee_id), key))
    row = await cursor.fetchone()
    if row is None:
        return None
    return row["status_code"], row["response_json"]


_COMPLETE_SQL = (
    "UPDATE idempotency_keys SET status_code = ?, response_json = ? "
    "WHERE employee_id = ? AND key = ? "
    "AND tenant_id = (SELECT tenant_id FROM hygiene_employees WHERE id = ?)"
)


async def complete(employee_id: int, key: str, status_code: int, body: str) -> None:
    """把首次的响应写进占位行。写失败只记日志：业务已经成功，不能因为缓存写不进
    去就回滚或报错（客户端下次重试会重新执行一次 —— 这是唯一可接受的退化）。"""
    try:
        async with write_unit(_conn()) as wconn:
            await wconn.execute(
                _COMPLETE_SQL, (int(status_code), body, int(employee_id), key, int(employee_id))
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("幂等键响应写入失败（业务已成功）: key=%s err=%s", key, exc)


_DISCARD_SQL = (
    "DELETE FROM idempotency_keys WHERE employee_id = ? AND key = ? "
    "AND tenant_id = (SELECT tenant_id FROM hygiene_employees WHERE id = ?)"
)


async def discard(employee_id: int, key: str) -> None:
    """删占位行：首次执行抛了（4xx / 5xx），让重试可以重新执行。"""
    try:
        async with write_unit(_conn()) as wconn:
            await wconn.execute(_DISCARD_SQL, (int(employee_id), key, int(employee_id)))
    except Exception as exc:  # noqa: BLE001
        logger.warning("幂等键占位清理失败: key=%s err=%s", key, exc)


async def purge_expired(days: int = RETENTION_DAYS) -> int:
    """删过期键，返回删除行数。挂后台维护节拍（见 main.py 的 log_storage 钩子）。"""
    cutoff = datetime.now(timezone.utc) - timedelta(days=int(days))
    try:
        async with write_unit(_conn()) as wconn:
            cursor = await wconn.execute(
                "DELETE FROM idempotency_keys WHERE created_at < ?", (cutoff,)
            )
            return int(getattr(cursor, "rowcount", 0) or 0)
    except Exception as exc:  # noqa: BLE001
        logger.warning("幂等键清理失败: %s", exc)
        return 0


def employee_id_of(actor: Any) -> Optional[int]:
    """从各域的身份参数里取员工 id（SessionIdentity / 卫生的 staff dict / 裸 int）。"""
    if actor is None:
        return None
    if isinstance(actor, bool):
        return None
    if isinstance(actor, int):
        return actor
    direct = getattr(actor, "employee_id", None)
    if isinstance(direct, int) and not isinstance(direct, bool):
        return direct
    if isinstance(actor, dict):
        employee = actor.get("employee")
        if isinstance(employee, dict):
            value = employee.get("id")
            if isinstance(value, int) and not isinstance(value, bool):
                return value
        value = actor.get("employee_id")
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


def _resolved_signature(func):
    """把 `from __future__ import annotations` 造成的字符串注解解成真实类型。

    FastAPI 解析端点参数时用 `call.__globals__` 去 eval 字符串注解；本模块的
    wrapper 的 globals 里没有 `EntryRequest`、`LeaveRequest` 这些名字，会把
    「模型字段」当成未定义名报错。直接把解析好的签名挂到 wrapper 上，FastAPI
    的 `inspect.signature()` 就会用这份（见 fastapi/dependencies/utils.py 的
    `get_typed_signature`）。
    """
    signature = inspect.signature(func)
    try:
        hints = typing.get_type_hints(func)
    except Exception:  # noqa: BLE001 - 解析不出来就退回原样，交给 FastAPI 报错
        return signature
    parameters = [
        param.replace(annotation=hints.get(param.name, param.annotation))
        for param in signature.parameters.values()
    ]
    return signature.replace(
        parameters=parameters,
        return_annotation=hints.get("return", signature.return_annotation),
    )


def idempotent_write(*, identity: str = "employee", request_arg: str = "request"):
    """给写端点加幂等：端点签名里要有 `request: Request` 与身份参数。

    用法：

        @router.post("/me/requests")
        @idempotent_write(identity="actor")
        async def submit_leave(payload, request: Request, actor=Depends(...)): ...

    没有 `Idempotency-Key` 头时完全走原路径（不查库、不写库）。
    """

    def decorate(func):
        @functools.wraps(func)
        async def wrapper(*args, **kwargs):
            request = kwargs.get(request_arg)
            raw_key = ""
            if request is not None:
                raw_key = (request.headers.get("Idempotency-Key") or "").strip()
            if not raw_key:
                return await func(*args, **kwargs)
            if not (MIN_KEY_LENGTH <= len(raw_key) <= MAX_KEY_LENGTH):
                raise HTTPException(status_code=400, detail="幂等键长度须在 8–128 个字符之间")
            employee_id = employee_id_of(kwargs.get(identity))
            if employee_id is None:
                # 不是员工身份（或还没解析出来）：交给端点自己的门去拒。
                return await func(*args, **kwargs)
            try:
                replay = await begin(employee_id, raw_key)
            except IdempotencyBusy as exc:
                raise HTTPException(status_code=409, detail="同一个请求正在处理，请稍后重试") from exc
            except IdempotencyUnavailable:
                # 库没连上：不做幂等，让业务自己报 503（比在这里报更像原来的行为）。
                return await func(*args, **kwargs)
            if replay is not None:
                return Response(
                    content=replay.body,
                    media_type="application/json",
                    status_code=replay.status_code,
                )
            try:
                result = await func(*args, **kwargs)
            except BaseException:
                # 4xx / 5xx / 取消：删占位行，重试可以重新执行。
                await discard(employee_id, raw_key)
                raise
            body = json.dumps(
                jsonable_encoder(result),
                ensure_ascii=False,
                separators=(",", ":"),
            )
            await complete(employee_id, raw_key, 200, body)
            return Response(
                content=body.encode("utf-8"),
                media_type="application/json",
                status_code=200,
            )

        # 必须在 functools.wraps 之后：它会把 __wrapped__ 指回原函数，而 FastAPI
        # 走的是 `inspect.signature(wrapper)`，这里显式给一份解析好的签名。
        wrapper.__signature__ = _resolved_signature(func)
        return wrapper

    return decorate
