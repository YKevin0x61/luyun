#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""员工的管理权限开关（2026-10-05 用户裁定：由超级管理员逐项放权）。

## 为什么有这一层

原来只有一个档位：`hygiene_employees.permission`（`普通员工` / `管理员`），勾上「管理员」
就一次拿到三项能力（日常验收、专项验收、整改单），而且只在员工端手机页里生效。用户要的是
**每项能力一个开关**，由超级管理员在花名册里逐项放 —— 有的人只该判日常、不该开整改单，
有的人只该发榜、不该碰别人交的照片，这些以前表达不出来。

## 契约

**能力键名是前后端契约**：这里十八项，前端 `admin-web/src/utils/adminCaps.js` 一份，
两边键名与顺序必须逐字相同；`tests/test_hygiene_admin_caps.py` 会读前端那份文件比对。
**线上只走键名**（英文下划线风格），中文标签只用于界面显示。

## 与 `permission` 那一列的关系

`permission` 保留（花名册与员工页拿它显示"管理员 / 普通员工"这一个人话标签），但**判据一律
以开关为准**：迁移 `0015` 把升级前的「管理员」回填成下面那三项，所以升级当场行为不变；
之后在花名册里动的每一个勾都直接决定他能不能做那件事。

2026-10-06 起更彻底：**读取时那一个标签由这一组派生**（`services/identity/accounts.py`
的 `_employee_from_row`：有任一项管理能力即「管理员」，一项都没有即「普通员工」），库列留着
但不再是真相来源 —— 两者不一致是合法状态，一律以开关为准。所以"标签给了、开关没给"连显示
上都维持不住（见 `docs/adr/0093`）。
"""

from __future__ import annotations

import json
from typing import Iterable, Optional

# ── 十八项能力（键名 = 契约，顺序 = 花名册里的显示顺序）──────────────────────────
# 2026-10-07 曾加过第 11 项 `overtime`（加班与补钟审批），但它与「人事管理」是同一批
# 店长在员工端做的同一类事，两项并排只会让人勾错一项（用户 2026-11-03 裁定：并入
# `schedule`）。**键删除、判据改看 `schedule`、迁移 `0045` 把库里的 `overtime` 换成
# `schedule`** —— 旧 ADR 0103 记的是当时的选择，现状以这里为准。
# 2026-10-14 用户裁定再加两项（同样在员工端真有执行点，所以同进「可勾」）：
#   `schedule` 人事管理（员工端开放人事组的四页：月历 / 待办 / 班次表 / 考勤表）；
#   `wastage`  损耗分析（后勤组那页：全店统计 + 含「谁记的」的明细）。
# 2026-10-31 用户裁定：考勤表页也归 `schedule` 这一项，且它的显示名从「排班管理」
# 改成「人事管理」—— 这一项现在管人事组四页，叫「排班管理」已经名不副实。**键名保持
# `schedule`**（库值是契约，改键要迁移回填；中文标签只用于界面显示）。
# 原来的 `roster`（花名册与排班）随之**收窄成只管花名册**：排班从那一个键里拆了出来，
# 于是「能改排班」不再连带拿到身份证号与底薪 —— 那两样按 `docs/adr/0098` 不下发员工端。
CAP_DAILY_REVIEW = "daily_review"  # 日常验收：判别人交的日常检查、看原图与标准图
CAP_DEEP_REVIEW = "deep_review"  # 专项验收：判专项卫生的前后对照
CAP_FIX = "fix"  # 整改单：开单 + 验收 + 驳回
CAP_SCHEDULE = "schedule"  # 人事管理：排班 / 班次表 / 考勤表，外加加班与补钟审批
CAP_WASTAGE = "wastage"  # 损耗分析：看全店损耗统计与明细（含谁记的）
CAP_PURCHASE = "purchase"  # 厨房采购：下单、看全店采购单与汇总（2026-11-21 新增）
CAP_PREP_REVIEW = "prep_review"  # 备货复盘：只读看偏差、分组对比与多备代价
# 2026-12-12 用户裁定：备货计划「状态」页把移动银台的菜品沽清 / 限量收进工作台，
# 员工端有执行点（判据见 `api/pos_menu.py` 的 `_require_menu_operator`），所以同进「可勾」组。
CAP_SELLOUT = "sellout"  # 菜品状态：员工可在备货计划「状态」页沽清 / 限量菜品与做法
CAP_RECIPE_QR = "recipe_qr"  # 岗位二维码：只读查看 / 打印岗位码
CAP_TASK = "task"  # 任务管理：发布 / 验收 / 改派工作任务
CAP_TRAINING = "training"  # 培训管理：建课 / 指派 / 看档案 / 签核实操 / 看培训数据
CAP_ATTIRE = "attire"  # 仪容仪表：看/判仪容打卡、换标准
CAP_STANDARD = "standard"  # 标准图管理：换标准图、改标注、导出
CAP_ZONE = "zone"  # 工作区与检查项：加/改/删工作区与检查项
CAP_ROSTER = "roster"  # 花名册：审批入职、停用、改权限（排班已拆到 `schedule`）
CAP_BOARDS = "boards"  # 红黑榜与教材：标记合格对照、发榜
CAP_CLOCK = "clock"  # 时限设置：日常 / 专项的时限
CAP_DATA = "data"  # 数据与归档：看记录、导出、清理

CAPABILITIES: tuple[str, ...] = (
    CAP_DAILY_REVIEW,
    CAP_DEEP_REVIEW,
    CAP_FIX,
    CAP_SCHEDULE,
    CAP_WASTAGE,
    CAP_PURCHASE,
    CAP_PREP_REVIEW,
    CAP_SELLOUT,
    CAP_RECIPE_QR,
    CAP_TASK,
    CAP_TRAINING,
    CAP_ATTIRE,
    CAP_STANDARD,
    CAP_ZONE,
    CAP_ROSTER,
    CAP_BOARDS,
    CAP_CLOCK,
    CAP_DATA,
)

CAPABILITY_LABELS: dict[str, str] = {
    CAP_DAILY_REVIEW: "日常验收",
    CAP_DEEP_REVIEW: "专项验收",
    CAP_FIX: "整改单",
    CAP_SCHEDULE: "人事管理",
    CAP_WASTAGE: "损耗分析",
    CAP_PURCHASE: "厨房采购",
    CAP_PREP_REVIEW: "备货复盘",
    CAP_SELLOUT: "菜品状态",
    CAP_RECIPE_QR: "岗位二维码",
    CAP_TASK: "任务管理",
    CAP_TRAINING: "培训管理",
    CAP_ATTIRE: "仪容仪表",
    CAP_STANDARD: "标准图管理",
    CAP_ZONE: "工作区与检查项",
    CAP_ROSTER: "花名册",
    CAP_BOARDS: "红黑榜与教材",
    CAP_CLOCK: "时限设置",
    CAP_DATA: "数据与归档",
}

CAPABILITY_NOTES: dict[str, str] = {
    CAP_DAILY_REVIEW: "判别人交的日常检查，看原图与标准图对照",
    CAP_DEEP_REVIEW: "判专项卫生的前后对照",
    CAP_FIX: "开整改单、验收或驳回整改单",
    CAP_SCHEDULE: "改全店排班、批请假与换班、管班次表，看与改考勤表；批 / 驳加班与补钟登记",
    CAP_WASTAGE: "看全店损耗统计与明细，含「谁记的」",
    CAP_PURCHASE: "按岗位下单、看全店采购单与今日汇总；管理页与改单仍只认管理端",
    CAP_PREP_REVIEW: "只读看备货复盘：偏差口径、分组对比与多备代价",
    CAP_SELLOUT: "菜品状态：员工可在备货计划「状态」页沽清 / 限量菜品与做法",
    CAP_RECIPE_QR: "只读查看并打印各岗位二维码",
    CAP_TASK: "发布、验收与改派工作任务",
    CAP_TRAINING: "建课、指派学习、看培训档案、签核实操、看培训数据",
    CAP_ATTIRE: "看与判仪容打卡，维护仪容标准",
    CAP_STANDARD: "换标准图、改标注、导出整套标准",
    CAP_ZONE: "加/改/删工作区与检查项",
    CAP_ROSTER: "审批入职、停用、改权限",
    CAP_BOARDS: "标记合格对照、发红黑榜、编教材",
    CAP_CLOCK: "设日常与专项的时限",
    CAP_DATA: "看历史记录、导出归档、清理数据",
}

#: 升级前那个「管理员」档位等于这三项 —— 迁移 `0015` 的回填值就是它，改这里要同步改迁移。
LEGACY_ADMIN_CAPABILITIES: tuple[str, ...] = (CAP_DAILY_REVIEW, CAP_DEEP_REVIEW, CAP_FIX)

#: **员工端有执行点的**能力：这十一项在员工端（手机或电脑上的员工会话）真正生效 —— 日常验收 / 专项验收 /
#: 整改单在「卫生」页（判据见 `services/hygiene/work.py` 的 `_require_reviewer` /
#: `_require_fix_*`），**人事管理**在人事组四页与「加班与补钟」页（判据见
#: `api/scheduling.py` / `api/attendance.py` 的 `_require_scheduler`，以及
#: `api/overtime.py` 的 `_require_reviewer` —— 加班审批 2026-11-03 并进了这一项），
#: 损耗分析在后勤组那一页（判据见 `api/wastage.py` 的 `_require_wastage_reader` 与
#: `WastageActor.sees_all`）；**备货复盘**与**岗位二维码** 2026-11-10 用户裁定放开给
#: 勾了对应能力的管理员只读使用（判据见 `api/prep_plan.py` 的 `_require_review_reader`
#: 与 `api/recipes.py` 的 `list_qr_stations`）；**任务管理** 2026-11-11 用户裁定新开，
#: 发布 / 验收 / 改派任务都看这一项（判据见 `api/tasks.py` 的 `_require_task_manager`）；
#: **培训管理** 2026-11-29 新增：员工端能签核实操、看培训档案（判据见
#: `services/training/` 的 `require_training_manager`），管理端建课与设置仍只认超级管理员；
#: **厨房采购** 2026-11-21 新增，员工端下单页与全店采购单看这一项（判据见
#: `services/purchase/service.py` 的 `_require_reader`），管理页 / 改单 / 分析仍只认管理端。
#: 它是**员工岗位能力**：只有这一项时不派生「管理员」（ADR 0158）。
#: 花名册里**可勾**的就是这一组 —— 勾了就能用，不存在"勾了不生效"。
STAFF_SIDE_CAPABILITIES: tuple[str, ...] = (
    CAP_DAILY_REVIEW,
    CAP_DEEP_REVIEW,
    CAP_FIX,
    CAP_SCHEDULE,
    CAP_WASTAGE,
    CAP_PURCHASE,
    CAP_PREP_REVIEW,
    CAP_SELLOUT,
    CAP_RECIPE_QR,
    CAP_TASK,
    CAP_TRAINING,
)

#: 其余七项：**键保留、判据暂时没有**。
#:
#: 2026-10-06 实测裁定（工作台三视角真机走查）：这七项对应的功能全部是超级管理员在电脑端
#: 的活（卫生八页），员工端没有任何入口，勾了也不会有任何变化 —— 而花名册却把它们
#: 和前三项画在一起，超管勾完以为放权了，被放权的人那边什么都不会发生（静默无效，实测
#: 复现：勾「数据与归档」→ 保存成功 → 员工端零变化）。
#:
#: 处理方式：**不删键** —— 真理由是**把「这七项归超级管理员」显式编码进契约**，并保留扩展
#: 路径：将来真给员工端开出这些入口，把键从本组挪进 `STAFF_SIDE_CAPABILITIES` 即可，契约与
#: 数据面都不用动。同时把这一组从"可勾"降级成花名册上的**只读说明**，界面不再提供会骗人的勾。
#:
#: 2026-10-14 排班就是这么挪出去的（`schedule` 是那一组新开出来的键，`roster` 留在本组
#: 只管花名册）。留在这里的七项里，`roster` 是唯一还会在超管自己那些页上生效的一项
#: （花名册页）；其余七项今天在员工端与超管页都还没有判据。
#:
#: 记一笔：旧注释把这句理由写成"删了 `parse_caps` 会静默丢弃库里已有的值、不可逆"，而
#: 2026-10-06 实测的生产库是干净的（`admin_caps` 分布只有 `[]` × 15 与三项 × 5，含这七项的
#: **0 行**）—— 那句理由与数据不符，别照抄。
SUPERVISOR_ONLY_CAPABILITIES: tuple[str, ...] = (
    CAP_ATTIRE,
    CAP_STANDARD,
    CAP_ZONE,
    CAP_ROSTER,
    CAP_BOARDS,
    CAP_CLOCK,
    CAP_DATA,
)

#: 两组必须刚好把十八项分完，且顺序与 `CAPABILITIES` 一致 —— 由 `tests/test_hygiene_admin_caps.py` 钉住。
assert set(STAFF_SIDE_CAPABILITIES) | set(SUPERVISOR_ONLY_CAPABILITIES) == set(CAPABILITIES)
assert tuple(k for k in CAPABILITIES if k in set(STAFF_SIDE_CAPABILITIES)) == STAFF_SIDE_CAPABILITIES

_CAP_SET = frozenset(CAPABILITIES)


def parse_caps(raw: Optional[str]) -> tuple[str, ...]:
    """把库里那一列（JSON 数组文本）解析成能力键元组。

    **认不出的键一律丢掉、坏数据当空**（fail-closed）：这一列是权限，宁可少给一项，
    也不能因为格式坏了就默认放行。顺序按 `CAPABILITIES` 归一，方便比对与显示。
    """
    if not raw:
        return ()
    try:
        loaded = json.loads(raw)
    except (TypeError, ValueError):
        return ()
    if not isinstance(loaded, (list, tuple)):
        return ()
    picked = []
    for item in loaded:
        key = str(item).strip() if item is not None else ""
        if key in _CAP_SET and key not in picked:
            picked.append(key)
    return tuple(key for key in CAPABILITIES if key in picked)


def dump_caps(caps: Iterable[str] | None) -> str:
    """写回库里的形状：JSON 数组文本，只留认识的键、去重、按声明顺序（比对稳定）。"""
    if not caps:
        return "[]"
    picked = []
    for item in caps:
        key = str(item).strip() if item is not None else ""
        if key in _CAP_SET and key not in picked:
            picked.append(key)
    ordered = [key for key in CAPABILITIES if key in picked]
    return json.dumps(ordered, ensure_ascii=False)


def has_cap(caps: Iterable[str] | None, cap: str) -> bool:
    """这个人有没有这一项。`caps` 可以是已解析的元组，也可以是任意可迭代。"""
    if not caps or not cap:
        return False
    return cap in set(caps)


def is_manager(caps: Iterable[str] | None) -> bool:
    """这个人算不算管理层：有**任一项非「厨房采购」**的管理能力（ADR 0093 + ADR 0158）。

    `purchase` 是员工岗位能力（2026-11-21 新增）：只有它的人仍是「普通员工」，不派生
    管理员。**这是全店唯一的判据** —— 花名册的「管理员 / 普通员工」标签、排班周表的
    「同片管理层置顶」都调这里，别再各写各的 `bool(admin_caps)`：那一列几乎人人非空
    （有个 `purchase` 就非空），2026-11-29 的周表行序就是这么写坏的 —— "管理层"整列
    都成立，置顶等于没开，整周回到注册先后。
    """
    return any(cap != CAP_PURCHASE for cap in caps or ())
