#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""职级清单（「职级 / 岗位」两列里的职级那一半，2026-11-30）。

花名册原来只有 `job_title` 一个自由文本，管理层写「主管 / 领班」、员工写「明档 / 帮熟笼」，
同一个字段混着**管理阶梯**和**岗位**两件事。现在分开（`migrations/pg/0068`）：

* `hygiene_employees.job_rank` —— 职级，受控、必填，值就是本模块清单里的 `label`
  （考勤表按它的先后排组内次序，所以**存标签文本、不存 id**：改名时这里级联把人的值一起改，
  读的地方永远不用再做一次 id→label 的翻译）。
* `hygiene_employees.job_title` —— 岗位，自由文本，可以空。

清单本身是一条运行期配置：`app_settings` 的 `employee_ranks` 键，值是有序的
`[{"id": "...", "label": "..."}]`（工作台「员工 → 职级」页可增删 / 改名 / 上下移）。
`id` 只是改名时认「还是不是同一档」用的稳定标识，界面与排序都只认 `label`。

三条守恒（都是用户裁定，见 ADR 0166）：

1. **至少 2 档**：只剩一档等于没有阶梯，保存时拒。
2. **改名级联**：`A级领班` 改成 `领班（A）`，在用的员工同一次事务里一起改 —— 否则他们的值
   会变成清单外的孤儿（显示成组尾、下拉框里选不中）。
3. **在用的档位不许删**：删之前先数人数，有人就拦住并报「还有 N 人在用」，让人先去花名册改。
   （改名是安全的、删除不是 —— 差别在于改名保留了「这一档还在」的因果关系。）

配置读坏（不是 JSON / 少于 2 档 / 全是空标签）时回退代码内置的 :data:`DEFAULT_RANKS`：
职级是**排序列**，读不到清单时宁可退回一个已知的顺序，也别让考勤表变成随机顺序。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any, Iterable, Optional

from db_core.utils import CHINA_TZ
from db_core.write_gate import write_unit

logger = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_RANK_LABEL",
    "DEFAULT_RANKS",
    "RANKS_SETTING_KEY",
    "RanksError",
    "default_rank_label",
    "default_ranks",
    "display_title",
    "load_ranks",
    "normalize_ranks",
    "rank_index",
    "save_ranks",
]

# `app_settings` 里的键名。读取方只有本模块，写入方是工作台「员工 → 职级」页的编辑器。
RANKS_SETTING_KEY = "employee_ranks"

# 新员工的默认职级（也用作列默认值与「清单里找不到这一档」时的兜底标签）。
DEFAULT_RANK_LABEL = "员工"

#: 内置 8 档，**顺序即排序次序**（管理层在上、员工在底）。id 是稳定 slug，
#: 只用于改名时认档；界面从不显示它。
DEFAULT_RANKS: tuple[tuple[str, str], ...] = (
    ("a-supervisor", "A级主管"),
    ("supervisor", "主管"),
    ("a-vice-supervisor", "A级副主管"),
    ("vice-supervisor", "副主管"),
    ("vanguard", "先锋队"),
    ("a-lead", "A级领班"),
    ("lead", "领班"),
    ("staff", "员工"),
)

_MAX_LABEL_LEN = 20


class RanksError(Exception):
    """职级清单的校验 / 保存失败。`code` 给接口层换中文文案，`params` 填数字。"""

    def __init__(self, code: str, message: str = "", **params: Any):
        self.code = code
        self.params = params
        super().__init__(message or code)


def default_ranks() -> list[dict]:
    """内置 8 档的一份**新**列表（调用方随便改，不动模块级常量）。"""
    return [{"id": rank_id, "label": label} for rank_id, label in DEFAULT_RANKS]


def _clean_label(value: Any) -> str:
    return str(value or "").strip()


def _clean_id(value: Any) -> str:
    return str(value or "").strip()


def normalize_ranks(raw: Any) -> list[dict]:
    """把任意输入收敛成 `[{"id","label"}]`：丢空标签、按标签去重、补齐 / 去重 id。

    只做**形状**收敛，不判「至少 2 档」—— 读取路径要能容忍一份只剩一档的坏配置
    （它会被 :func:`load_ranks` 整个换成默认值），保存路径才严格要求。
    """
    items: list[dict] = []
    seen_labels: set[str] = set()
    seen_ids: set[str] = set()
    for entry in raw or ():
        if isinstance(entry, dict):
            label = _clean_label(entry.get("label"))
            raw_id = _clean_id(entry.get("id"))
        elif isinstance(entry, (list, tuple)) and len(entry) == 2:
            label = _clean_label(entry[1])
            raw_id = _clean_id(entry[0])
        else:
            label = _clean_label(entry)
            raw_id = ""
        if not label or len(label) > _MAX_LABEL_LEN:
            continue
        if label in seen_labels:
            continue
        rank_id = raw_id or f"rank-{len(items) + 1}"
        candidate = rank_id
        suffix = 2
        while candidate in seen_ids:
            candidate = f"{rank_id}-{suffix}"
            suffix += 1
        seen_labels.add(label)
        seen_ids.add(candidate)
        items.append({"id": candidate, "label": label})
    return items


def default_rank_label(ranks: Optional[Iterable[dict]] = None) -> str:
    """新员工的默认职级：清单里的「员工」那一档，没有就取最后一档（最底那一档）。"""
    items = list(ranks or []) or default_ranks()
    for item in items:
        if item.get("label") == DEFAULT_RANK_LABEL:
            return DEFAULT_RANK_LABEL
    return str(items[-1].get("label") or DEFAULT_RANK_LABEL)


def rank_index(label: Any, ranks: Iterable[dict]) -> int:
    """档位在清单里的位置；清单外 / 空值一律沉到组尾（返回清单长度）。"""
    text = _clean_label(label)
    for index, item in enumerate(ranks or ()):
        if item.get("label") == text:
            return index
    return len(list(ranks or ()))


def display_title(job_title: Any, job_rank: Any) -> str:
    """「职位」那一格的字：**岗位空了显示职级**（导出件、卡片、花名册 CSV 同一条口径）。"""
    return _clean_label(job_title) or _clean_label(job_rank)


async def _read_setting(conn) -> Any:
    cur = await conn.execute(
        "SELECT value FROM app_settings WHERE key = ?", (RANKS_SETTING_KEY,)
    )
    row = await cur.fetchone()
    if not row or row[0] is None:
        return None
    try:
        return json.loads(row[0])
    except (TypeError, ValueError) as exc:
        logger.error("❌ 职级清单 JSON 解析失败，回退内置 8 档: %s", exc)
        return None


async def load_ranks(conn) -> list[dict]:
    """读职级清单；没配过 / 配坏了（少于 2 档）回退内置 8 档。

    `conn` 可以是 `DatabaseConnection`，也可以是带 `_conn` 的持有者（`DatabaseManager`、
    各 store）—— 与 :func:`write_unit` 同一个认法。
    """
    connection = getattr(conn, "_conn", conn)
    try:
        raw = await _read_setting(connection)
    except Exception as exc:  # 表还没建（迁移没应用）时不要让整页 500
        logger.error("❌ 读取职级清单失败，回退内置 8 档: %s", exc)
        return default_ranks()
    items = normalize_ranks(raw)
    if len(items) < 2:
        return default_ranks()
    return items


async def _count_rank(conn, label: str) -> int:
    cur = await conn.execute(
        "SELECT COUNT(*) FROM hygiene_employees WHERE job_rank = ?", (label,)
    )
    row = await cur.fetchone()
    return int(row[0]) if row else 0


async def save_ranks(conn, items: Any) -> list[dict]:
    """保存整份清单（职级页一次提交全部行）：校验 → 删档检查 → 改名级联 → 写配置。

    整段在一个写单元里（同成同败）：改名级联的 UPDATE 与 `app_settings` 的 upsert 必须一起落，
    否则半路失败会留下一份「员工值改了、清单没改」的错位。

    删档前按**旧标签**数人数 —— 删除时人的值仍是旧标签（改名级联还没跑）。
    改名用「先搬到临时值、再落到新值」两段：A→B、B→A 这种对调一轮就能正确落地，
    不会把两拨人并到一起。
    """
    connection = getattr(conn, "_conn", conn)
    new_items = normalize_ranks(items)
    if len(new_items) < 2:
        raise RanksError("too_few_ranks")
    labels = [item["label"] for item in new_items]
    if len(set(labels)) != len(labels):  # normalize 已去重，留一道断言式兜底
        raise RanksError("duplicate_rank")

    async with write_unit(connection):
        current = await load_ranks(connection)
        old_by_id = {item["id"]: item["label"] for item in current}
        new_by_id = {item["id"]: item["label"] for item in new_items}

        # 1) 删档：还在用就拦住（改名不算删，走下一步）。
        #    标签仍在清单里的旧 id（页面上把这一行删掉又加回来、或换了 id）不算删档 ——
        #    人的值本来就落在标签上，标签没消失就没有孤儿。
        for rank_id, label in old_by_id.items():
            if rank_id in new_by_id or label in set(labels):
                continue
            used = await _count_rank(connection, label)
            if used:
                raise RanksError("rank_in_use", label=label, count=used)

        # 2) 改名级联（两段式，支持对调）。
        renames = [
            (old_by_id[rank_id], label)
            for rank_id, label in new_by_id.items()
            if rank_id in old_by_id and old_by_id[rank_id] != label
        ]
        for index, (old_label, _new_label) in enumerate(renames):
            await connection.execute(
                "UPDATE hygiene_employees SET job_rank = ? WHERE job_rank = ?",
                (f"__rank_rename_{index}", old_label),
            )
        for index, (_old_label, new_label) in enumerate(renames):
            await connection.execute(
                "UPDATE hygiene_employees SET job_rank = ? WHERE job_rank = ?",
                (new_label, f"__rank_rename_{index}"),
            )

        # 3) 写清单。
        payload = json.dumps(new_items, ensure_ascii=False)
        now = datetime.now(CHINA_TZ).isoformat()
        await connection.execute(
            """
            INSERT INTO app_settings (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at = excluded.updated_at
            """,
            (RANKS_SETTING_KEY, payload, now),
        )
        await connection.commit()
    return new_items
