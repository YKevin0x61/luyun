#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""会话身份：一次请求里「谁在说话」的定型值（ADR 0170）。

工作台五个模块与采购 / 培训 / 教学 / 员工餐 / 配方 / 任务共用这一个值类型。
它只回答身份，不回答权限：

* 五个字段 —— `kind`（`admin` / `staff`）、`employee_id`、`name`、`caps`、
  `session_id`。员工面只投影花名册的 id / 姓名 / 管理能力开关，**不带员工整行**
  （身份证号、基本工资、健康证日期不随每个请求扩散）；
* `has_cap(key)` 判能力键，`is_admin` / `is_staff` 判档位。

谁产：`api/security.py` 的三个身份依赖（唯一生产者）。谁消费：工作台边界
（`api/workbench_boundary.py` 以 `WorkbenchActor` 别名沿用旧名）与各域路由；
各域的领域 actor 用 `from_actor` 转换，域策略不搬到这里。

凭据怎么解析（cookie 优先级、显式声明、未装配兜底）**不在**这一层 —— 那是 HTTP
adapter 的事，本模块零 FastAPI、零 `main`、零 IO。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Optional

from services.identity.capabilities import has_cap

KIND_ADMIN = "admin"
KIND_STAFF = "staff"

#: 管理端共享账号在值里的显示名（沿用工作台边界旧行为）。
ADMIN_NAME = "管理端"

_KINDS = frozenset({KIND_ADMIN, KIND_STAFF})


@dataclass(frozen=True)
class SessionIdentity:
    """一次请求的身份值；frozen 保证下游拿到后不会改写。"""

    kind: str  # "admin" | "staff"
    employee_id: Optional[int] = None
    name: str = ""
    caps: frozenset[str] = frozenset()
    session_id: Optional[str] = None

    @property
    def is_admin(self) -> bool:
        return self.kind == KIND_ADMIN

    @property
    def is_staff(self) -> bool:
        return self.kind == KIND_STAFF

    def has_cap(self, key: str) -> bool:
        return has_cap(self.caps, key)

    @classmethod
    def admin(cls, session_id: Optional[str] = None) -> "SessionIdentity":
        """管理端共享账号：没有员工号，也没有能力键集合。"""
        return cls(kind=KIND_ADMIN, name=ADMIN_NAME, session_id=session_id)

    @classmethod
    def staff(
        cls,
        employee: Mapping[str, Any],
        session_id: Optional[str] = None,
    ) -> "SessionIdentity":
        """花名册行 → 身份值：只投影 id / 姓名 / 管理能力开关。"""
        raw_id = employee.get("id")
        return cls(
            kind=KIND_STAFF,
            employee_id=int(raw_id) if raw_id is not None else None,
            name=str(employee.get("name") or ""),
            caps=frozenset(employee.get("admin_caps") or ()),
            session_id=session_id,
        )


__all__ = [
    "ADMIN_NAME",
    "KIND_ADMIN",
    "KIND_STAFF",
    "SessionIdentity",
]
