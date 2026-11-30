#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""职级清单的读写口（工作台「员工 → 职级」页，ADR 0166）。

清单是**一条运行期配置**（`app_settings.employee_ranks`），只有一个形状：
有序的 `[{"id","label"}]`。GET 永远返回一份可用的清单（没配过 / 配坏了回退内置 8 档），
PUT 一次提交整份（增删 / 改名 / 上下移都是整份覆盖）。

写口的几条守恒（判定都在 `services/identity/ranks.py`，这里只把错误换成中文）：

* 至少 2 档；
* 改名在同一事务里级联到员工；
* 还在用的档位不许删 —— 报「还有 N 人在用」。

鉴权与花名册同一条：管理端会话（`require_session`）。员工端没有任何入口能改它。
"""

from __future__ import annotations

import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from api.security import require_session
from database import get_db
from services.identity.ranks import RanksError, load_ranks, save_ranks

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/employee-ranks", tags=["人事职级"])

#: 错误码 → 人话。`rank_in_use` 带人数与档位名（`str.format` 填）。
_ERROR_DETAILS = {
    "too_few_ranks": "职级至少要保留 2 档",
    "duplicate_rank": "职级名不能重复",
    "rank_in_use": "还有 {count} 人在用「{label}」，先去花名册把这些人改到别的职级",
}


class RankItem(BaseModel):
    """一档职级：`id` 只用于改名时认档（可省，服务端会补），`label` 是显示名与落库值。"""

    id: Optional[str] = Field(None, max_length=64)
    label: str = Field(..., max_length=20)


class RanksPayload(BaseModel):
    items: list[RankItem] = Field(default_factory=list)


@router.get("")
async def get_employee_ranks(db=Depends(get_db), _session: str = Depends(require_session)):
    """读整份清单（顺序即考勤表组内次序）。"""
    return {"items": await load_ranks(db)}


@router.put("")
async def put_employee_ranks(
    payload: RanksPayload,
    db=Depends(get_db),
    _session: str = Depends(require_session),
):
    """整份覆盖保存：校验 → 删档检查 → 改名级联 → 写配置（同一事务）。"""
    try:
        items = await save_ranks(db, [item.model_dump() for item in payload.items])
    except RanksError as exc:
        template = _ERROR_DETAILS.get(exc.code, exc.code)
        raise HTTPException(status_code=400, detail=template.format(**exc.params)) from exc
    logger.info("职级清单已更新：%s 档", len(items))
    return {"items": items}
