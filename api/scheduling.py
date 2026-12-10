#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""排班的 HTTP 适配层。规则在 `services/scheduling/store.py`，这里只管翻译。"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Any, List, Optional
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from api.workbench_boundary import (
    WorkbenchActor,
    WorkbenchErrors,
    require_action,
    staff_actor,
)
from database import CHINA_TZ, get_db
from services.app_notifications.service import notify as notify_app
from services.idempotency import idempotent_write
from services.auth_service import get_admin_username
from services.business_day import current_workbench_date
from services.realtime.hub import realtime_hub
from services.realtime.workbench import nudge_scheduling as _scheduling_nudge
from services.scheduling import MAX_CYCLE_DAYS, MAX_REQUEST_NOTE, MAX_SHIFT_NAME
from services.scheduling.store import (
    BACKFILL_DAYS,
    HALF_REST_NEEDS_SHIFT,
    HALF_REST_NEEDS_SHIFT_MESSAGE,
    KIND_LEAVE,
    KIND_SWAP,
    MAX_BATCH_CELLS,
    SchedulingError,
    SchedulingStore,
)
from services.wecom_outbox import parse_params, resolve_targets, wecom_outbox
from services.wecom_push_service import week_start_of, weekly_schedule_title, wecom_push_service
from services.wecom_push_topics import TOPIC_WEEKLY_SCHEDULE, PushTrigger
from services.wecom_request_notice import (
    notify_leave_decision,
    notify_leave_request,
    notify_leave_revoked,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/scheduling", tags=["排班"])

# 服务层的 `SchedulingError.code` 是稳定标识，不是给店长看的文案。这里把每个 code
# 翻成一句能照着改的话 —— 「排班参数不合法」那种一句话会把「周期太长」和「这天日期
# 打错了」说成同一件事（票 04 的规则编辑页要能说清哪里错）。
_ERROR_DETAILS = {
    "invalid_cycle": f"轮转周期不合法：1 到 {MAX_CYCLE_DAYS} 天，每格是班次或休",
    "invalid_anchor": "轮转规则的起点日不合法（应该是 YYYY-MM-DD）：请重新配一遍这条规则",
    "invalid_month": "月份格式应该是 YYYY-MM",
    "invalid_business_date": "日期格式应该是 YYYY-MM-DD",
    "unknown_shift": "班次不存在或已停用",
    # 带一个 `{}`：服务层会把出错的那一格序号放在 `SchedulingError.args[0]`（票 04 要求
    # 「说清哪里错」——「排班参数不合法」说不出是第 3 格写错了）。同一个事实只在下面
    # `_SCHEDULING_ERRORS` 那里解释一次（填充规则是公共层的）。
    "unknown_shift_in_cycle": "轮转周期第 {} 格引用的班次不存在或已停用：请重新选那一天的班次",
    "unknown_employee": "员工不存在",
    # 离职（2026-10-29 取代「停用」）：离职日之后的日子不能再排班，也不再配轮转规则。
    "resigned_employee": "这个人已经离职：离职日之后不再排班（当天仍是他最后一天）",
    "unknown_zone": "工作区不存在：请先在卫生的工作区页面新建，或刷新本页",
    # 单日覆盖「这天改不了」的原因，各说各的。票 14 起**过去 30 天内是可以补记的**
    # （ADR 0108）：这句话说的不再是「历史不重写」，而是「太旧了，超出可补记窗口」。
    # 带一个 `{}`：服务层把可补记窗口的第一天放在 `args[0]`（同 `beyond_window`，
    # 不把「30 天」这个数写死在文案里 —— 那个数是 `BACKFILL_DAYS` 的事）。
    "past_day": "超出可补记窗口：{} 之前的日子不再改写",
    # 过去的日子只能改成某个班，不能退回规则 —— 以前那种「摘掉覆盖记录、结果行不动」
    # 是没人看得出发生了什么的半个动作（ADR 0108 决策 6）。
    # 2026-10-18 起不再产生（过去的日子也能清除）；词条留着兼容老客户端的错误码。
    "past_clear": "过去的日子只能改成某个班（旧口径，现已放开）",
    # 带一个 `{}`：服务层把展开窗口的末日放在 `args[0]`。**不写死「90 天」** ——
    # 窗口长度是 `EXPANSION_DAYS` 的事，改那个数不该让文案说谎。
    "beyond_window": "这天还没排到：排班只铺到 {}，等它进窗口再改",
    "missing_shift": "要改班次就得给一个班次；班次留空表示那天休，请用「改成休」",
    "rest_with_details": "「改成休」的那天不能再带班次或工作区：请把这两项留空",
    # 单日覆盖撞上**已批的假**（2026-10-18）：与批量端点 `skipped: leave_approved` 同一条
    # 判据、同一个词，这里整笔拒绝 —— 改成班 / 改成休都会把那条批过的假换掉。
    "leave_approved": "这天有已批准的假：先销掉这天的假再改班",
    # 批量落笔（票 14）：只有这四种是**整批拒绝**的（其余「这一格刷不了」一律跳过并点名 ——
    # 部分成功是那张票的预期语义）。带 `{}` 的那条由服务层填 `MAX_BATCH_CELLS`。
    "batch_too_large": "一次最多刷 {} 格：请缩小选区再试",
    # 2026-10-29 起动作词表多了 restore（clear 的兼容别名）/ void / half_rest —— 文案把
    # 能做的都说全，别让店长对着「清除班次」猜「清空」是哪一个。
    "invalid_batch_action": (
        "这条批量动作不认识：只能是选一个班次、改成休、清空这一天、退回规则，或标休半天"
    ),
    "invalid_batch_items": "这一批格子没看懂：请刷新页面重新选一次",
    "invalid_employee_id": "格子里的员工编号不合法：请刷新页面重新选一次",
    # 「休半天」（2026-10-29 周表「休半天」笔）：文案跟考勤表页那条同一个常量 —— 同一个
    # 事实（那天没有班次）不该在两张页面上说成两句不同的话（ADR 0143）。
    HALF_REST_NEEDS_SHIFT: HALF_REST_NEEDS_SHIFT_MESSAGE,
    # `action=half_rest` 却没带 `half_rest`（或带了个不是布尔的值）：这一格要「标上」还是
    # 「取消」，客户端得说清楚，服务端不猜。
    "missing_half_rest": "「休半天」得说清是标上还是取消：请刷新页面重新点一次",
    "invalid_half_rest": "「休半天」只能开或关：请刷新页面重新点一次",
    # 请假申请（票 08）：日期没给、区间反了、事由太长、申请不存在 / 已经处理过，各说各的。
    # 字段整个没给（`{}`）也走这条：模型里 `start_date` 有默认值，缺字段不会变成
    # pydantic 的 422 —— 那个 `detail` 是一串英文的字段错误，员工看不懂。
    "missing_day": "请先选一个开始日期：请假从哪天开始",
    "bad_range": "结束日期不能早于开始日期：请重新选一遍这几天",
    # 请假只能从今天起 —— 跟店长手改排班那条 30 天回溯窗口**不是一条**：员工不是在改
    # 排班，是在提申请，过去的日子补提没有意义（话得对员工说）。
    "past_leave": "已经过去的日子请不了假：请从今天起选",
    # 带一个 `{}`：服务层把展开窗口的末日放在 `args[0]`（跟 `beyond_window` 同一条口径）。
    "beyond_leave": "排班还没铺到那么远：最多请到 {}",
    # 申请的下班点（2026-10-29 用户裁定）。带一个 `{}`：服务层把**现在最早能提的那一天**
    # 放在 `args[0]`（22:00 之后就是后天）；请假与换班共用这一句 —— 同一条规矩两处生效。
    "next_day_locked": "晚上 10 点之后不能再提次日的请假或换班：最早只能提 {}",
    # 2 天以上的假要提前 7 天（`MULTI_DAY_LEAVE_LEAD_DAYS`）。带一个 `{}`：最早能起请的
    # 那一天。文案里那个「7」与常量是同一件事，改数字时两处一起改（模板只装得下一个值）。
    "leave_too_soon": "请 2 天以上的假要提前 7 天：最早只能从 {} 起请",
    # 带一个 `{}`：服务层把上限（`MAX_REQUEST_NOTE`）放在 `args[0]`。
    "note_too_long": "事由最多 {} 个字：请缩短一点再提交",
    # 同一天不重复提（2026-11-02 用户要求）。带一个 `{}`：服务层把**已经占着的那几天**
    # 放在 `args[0]`（`2026-11-09、2026-11-10` 这种），让员工知道是哪天重了。
    # 只说「重复了」等于让他自己对日历；驳回 / 撤回的不算占着，那两条不挡。
    "leave_already_requested": "{} 已经有你的请假在办了（等批或已批）：同一天不用重复提",
    # 「不存在」也用在「这条是别人的」上：不告诉员工「它在，但不是你的」。
    "unknown_request": "这条申请不存在：可能已经被撤回，刷新看看",
    "request_not_pending": "这条申请已经处理过了：刷新看看它现在到哪一步",
    # 自己的假自己批不了（2026-11-02 审查的发现 1）：这句话要能照做 —— 员工会话里
    # 除了自己没别人能批，所以两个出口都点出来（另一位「人事管理」/ 管理后台）。
    "cannot_decide_own_request": (
        "这是你自己的申请：请另一位开了「人事管理」的人批，或到电脑上的管理后台批"
    ),
    # 驳回理由跟事由同一个上限（员工端要原样显示，长到刷屏就读不下去了）。
    "decision_note_too_long": "驳回理由最多 {} 个字：请缩短一点",
    # 销假（2026-11-29）：批过的假又跟员工说好了那天来上班。**按天**销 —— 只把那一天
    # 的假拿掉，区间里其余天照旧；每条都说清是哪一步不对，别让人对着「参数不合法」猜。
    "not_leave_request": "这条申请不是请假：只有请假能销掉某一天",
    "request_not_approved": "这条申请还没批下来（或已经撤过）：只有已批准的假才需要销假",
    "day_not_in_request": "这一天不在这条请假里：请挑请假区间内的一天",
    # 跟销假这扇门的窗口一致：过去的日子不改写（ADR 0108 的老口径），别让店长
    # 以为点了就能改历史。
    "past_leave_day": "已经过去的日子不能销假：今天和以后才改得动",
    "leave_day_revoked": "这一天已经销过假了：刷新看看现在的排班",
    "not_on_leave": "这天已经不是请假了：可能刚被改过，刷新看看",
    # 跟驳回理由同一个上限（都写进申请的 decision_note 给人看）。
    "revoke_reason_too_long": "销假原因最多 {} 个字：请缩短一点",
    # 换班（票 09）：找谁换、哪天换、那天有没有班换，各说各的。跟请假一样，字段整个没给
    # （`{}`）也落到服务层那道闸上，不变成 pydantic 的英文 422。
    "swap_with_self": "换班得找别人：不能跟自己换",
    "missing_peer": "请先选一位同事：换班得跟人说好",
    "unknown_peer": "找不到这位同事：刷新一下名单再选",
    "peer_unavailable": "这位同事现在不在排班名单里（已停用或还没批准）：换个人吧",
    "missing_swap_day": "请先选换哪一天",
    # 跟请假同一条（`past_leave`）：不能给过去的日子提换班，话是对员工说的。
    "past_swap": "已经过去的日子换不了班：请从今天起选",
    # 带一个 `{}`：服务层把展开窗口的末日放在 `args[0]`（跟 `beyond_leave` 同一条口径）。
    "beyond_swap": "排班还没铺到那么远：最多换到 {}",
    "nothing_to_swap": "那天你手上没有班可换：先让管理员给你配上轮转规则",
    "already_asked": "你刚跟这位同事提过这一天的换班：等对方回应，或先撤回那条",
    # 换班撞车（2026-10-29 用户裁定）：对方那天已经跟别人挂着一条还没批的换班。
    # 带一个 `{}`：服务层把「谁 和 谁（还在等对方同意 / 还在等店长批）」放在 `args[0]`
    # —— 员工要知道的是「那天谁跟谁已经在换了」，光说「不行」等于没说。
    "peer_in_swap": "那天{}已经在换班了，这次换不了：换个日子，或者等他们那边落定",
    # 班次表的编辑（票 11）：改名、调顺序、停用、删除各自的拦法，各说各的。
    "missing_shift_name": "请先给班次起个名字",
    # 带一个 `{}`：服务层把上限（`MAX_SHIFT_NAME`）放在 `args[0]`（同 `note_too_long`）。
    "shift_name_too_long": "班次名最多 {} 个字：它要出现在月历和当天名单上，短一点",
    "shift_name_taken": "已经有一个同名的班次了：换个名字，或者把那一条改掉",
    # 带一个 `{}`：服务层把那个保留词放在 `args[0]`（点名的两句能照做）。
    "shift_name_reserved": "「{}」这个词留给「那天休息」：周期里写它表示不上班，换个名字",
    # 班次名的字符集（票 11 的收口）：周期编辑器把店长写的字**按空白与这几个符号切词**
    # （`SchedulingCalendarView.vue` 的 `parseCycle`），名字里带了它们，这条班次在界面上
    # 永远写不进周期；名字恰好切出两个合法班次名时（「白班/夜班」），还会把「固定上这个
    # 班」静默读成两班轮转。文案把不能用的字符**列全**，别让店长一个个试。
    # 带一个 `{}`：服务层把撞上的那个字符放在 `args[0]`（空白回的是「空格」两个字）。
    "shift_name_charset": (
        "班次名里不能有空格、, ， 、 · / 这些字符：轮转周期按它们切词，"
        "名字里带了就永远写不进周期。请去掉「{}」再试"
    ),
    "invalid_shift_order": "显示顺序得是个整数",
    # 每日需求人数（0061）：0..999 的整数。带一个 {}，服务层把上限放 args[0]。
    "invalid_headcount": "需求人数得是 0 到 {} 之间的整数：请重新填一次",
    # 卫生档位（票 10）：只能是不出日常 / 白班档 / 夜班档 三种。
    "invalid_duty_slot": "卫生档位只能选白班档、夜班档，或者不出日常：请重新选一次",
    # 班次颜色（0043）：只能从 8 个色键里挑，或者选中性。
    "invalid_shift_color": "颜色只能从这 8 档里选（苔绿、薄荷、潮青、天蓝、松墨、玫、草绿、藕荷），或者选中性",
    # 带一个 `{}`：服务层把占着这档色的班次名放在 `args[0]`（能照做的那种说法）。
    "shift_color_taken": "这个颜色已经给「{}」用了：换一个，或者先把那个班次改成别的颜色",
    # 编辑班次表用的「没有这一行」：跟 `unknown_shift`（只能挑在用的班次）分开 ——
    # 停用的班次照样要能改名、能重新启用。
    "unknown_shift_id": "找不到这个班次：可能已经被删了，刷新看看",
    # 带一个 `{}`：服务层把「还有几个人」放在 `args[0]`（票 11 验收项：说清还有多少人在用）。
    "shift_in_use": "还有 {} 个人的轮转规则里排着这个班次：先改掉他们的规则，再停用",
    # 带一个 `{}`：服务层说清为什么算「用过」（排过多少天班、多少人的轮转里排着它）。
    "shift_used": "这个班次已经用过了（{}），删不掉：停用它就行，历史排班照旧显示",
    "shift_order_mismatch": "班次顺序对不上（可能刚有人加过或删过班次）：刷新一下再调",
    "last_active_shift": "至少得留一个能用的班次：不然谁都没班可排",
    # **逐条点名**是票 02 起的验收（503 要说清该跑哪个脚本，测试也按文件名断言），
    # 所以每加一条排班迁移都要回来补一句 —— 0010 / 0040 就是收尾时补的。这条注释就是那个提醒。
    "not_migrated": (
        "排班表还没建好：请在 Admin「系统更新 → 数据库迁移」应用 "
        "migrations/pg/0005_scheduling.sql、0006_scheduling_zone_defaults.sql、"
        "0007_scheduling_overrides.sql、0008_scheduling_requests.sql、"
        "0009_scheduling_swap.sql、0010_shift_duty_slot.sql、"
        "0028_staff_assignments_half_rest.sql、"
        "0040_scheduling_overrides_voided.sql、"
        "0043_shift_color.sql、0044_scheduling_request_decisions.sql 与 "
        "0061_scheduling_demand.sql，然后刷新本页"
    ),
}

_ERROR_STATUS = {
    # 找不到的那一行：人、申请、班次。撤别人的申请也走这里（接口不区分「不存在」与「不是你的」）。
    "unknown_employee": 404,
    "unknown_request": 404,
    "unknown_shift_id": 404,
    # 其余一律 400（`request_not_pending` 就是这一类：那一行在，只是不再是「等你批」）；
    # `not_migrated`（503）由共享例外表提供，本域不再复写。
}

# 共享的状态表把 `unknown_*` 通配成 404。排班里有四个老 code 描述的不是「那一行
# 不存在」，而是「请求里引用的东西选错了」—— 规则周期里的某一格、换班对象、工作区；
# 它们从 2026-09 上线起一直是 **400**，状态码是前端契约，这次只接线不改判。
_UNKNOWN_BUT_BAD_REQUEST = {
    "unknown_shift": 400,
    "unknown_shift_in_cycle": 400,
    "unknown_zone": 400,
    "unknown_peer": 400,
}

# 错误翻译域（ADR-0134）：两张数据表原样留在这里，翻译、状态码与
# `X-Error-Code` 头由公共层统一做。表里的 code 是服务层的稳定标识、也是前端认的码，
# 一条都不能少（59 条）；文案里的 `{}` 由 `SchedulingError.args[0]` 填。
_SCHEDULING_ERRORS = WorkbenchErrors(
    domain="排班请求",
    texts=_ERROR_DETAILS,
    status_overrides={**_ERROR_STATUS, **_UNKNOWN_BUT_BAD_REQUEST},
    default_text="排班参数不合法",
)


class RejectRequest(BaseModel):
    """驳一条申请时带的那句原因（0044 的 `decision_note`，选填）。

    选填是有意的：**没写就不显示**（员工端只看到「已驳回」），店长想省这一步不会被拦；
    写了就给员工看到 —— 驳回是唯一不可回退的动作，一句原因能省一次重提。
    """

    reason: Optional[str] = None


class RevokeLeaveDayRequest(BaseModel):
    """销掉已批请假里的**某一天**（2026-11-29）。

    `business_date` 必填：销假是按天的（整条撤回不是这个动作）。`shift_id` 选填 ——
    给了就直接把那天改回这个班，省得销完再去月历点一次；不给就按轮转规则回填，
    跟「撤销覆盖，回到规则」一个口径。`reason` 选填，写进申请的 `decision_note`。
    """

    business_date: str
    shift_id: Optional[int] = None
    reason: Optional[str] = None


class SetRuleRequest(BaseModel):
    # 一格 = 一个营业日：班次 id 或 null（休）。周期天数 = 数组长度。
    cycle: list[Optional[int]] = Field(..., min_length=1, max_length=MAX_CYCLE_DAYS)
    anchor_date: Optional[str] = None


class CreateShiftRequest(BaseModel):
    """加一个班次（票 11）。`sort_order` 不给就排在最后。

    `duty_slot` 是卫生的档位（票 10）：`'day'` / `'night'` / 不给或空 = 这条班次不出
    日常检查。新加的班次默认不出 —— 加一个「中班」时还没有对应的日常检查项，等店长
    想清楚它是白班档还是夜班档再标。

    `name` 不是必填（同 `LeaveRequest.start_date` 的理由）：缺字段、空串、显式 `null`
    都落到服务层那道闸上，回一句中文的 400，而不是 pydantic 那串英文的 422 字段错误。
    """

    name: Optional[str] = None
    sort_order: Optional[int] = None
    # 班次颜色（0043）：不给 = 服务层自动挑一个空闲主色；`neutral` = 中性。
    color_key: Optional[str] = None
    duty_slot: Optional[str] = None


class UpdateShiftRequest(BaseModel):
    """改一个班次（票 11、票 10）：名字 / 显示顺序 / 启用停用 / 卫生档位。

    **`None` = 这一项不动**（不是「清空」）：`is_active` 显式给 `false` 才是停用，
    名字本来也不允许为空，所以「不给」与「给空」在这里是同一件事 —— 不动它。

    `duty_slot` 是唯一的例外：「不动」和「清空成不出日常」得分开说，所以
    **`null` = 不动、空串 `""` = 清空**、`'day'` / `'night'` = 设成那一档。
    """

    name: Optional[str] = None
    sort_order: Optional[int] = None
    is_active: Optional[bool] = None
    # 卫生档位（票 10）：见上面的例外说明 —— `None` 不动、空串清空、day/night 是设置。
    duty_slot: Optional[str] = None
    # 班次颜色（0043）：`null` = 不动，空串 / `neutral` = 回中性，其余按白名单校验。
    color_key: Optional[str] = None


class ShiftOrderRequest(BaseModel):
    """整表重排（票 11）：所有班次 id 的新顺序（含停用的），一次说完。"""

    ids: list[int] = Field(default_factory=list)


class SetZoneDefaultRequest(BaseModel):
    # 哪个班次配哪个区；`zone_id=None` = 清掉这个配置（这个人这个班次「还没定在哪」）。
    shift_id: int
    zone_id: Optional[int] = None


class SetOverrideRequest(BaseModel):
    # 某人某一天改成什么。`is_rest=True` 时班次与工作区都得留空（那天就是休）；
    # 否则 `shift_id` 必给、`zone_id=None` 表示「跟这个班次的固定区」。
    is_rest: bool = False
    shift_id: Optional[int] = None
    zone_id: Optional[int] = None


class BatchOverrideItem(BaseModel):
    """批量刷的一格（票 14）：谁、哪天。

    两个字段都不是必填（同 `LeaveRequest.start_date` 的理由）：缺字段、空串、显式 `null`
    都落到服务层那道闸上，回一句中文的 400，而不是 pydantic 那串英文的 422 字段错误。
    """

    employee_id: Optional[int] = None
    business_date: Optional[str] = None


class BatchOverrideRequest(BaseModel):
    """一次刷一片（票 14；ADR 0107 决策 5/6）：`action` 整批同一个，`items` 最多 200 格。

    `action` = `shift`（`shift_id` 必给）/ `rest` / `restore`（退回规则）/ `void`（清空
    这一天）/ `half_rest`（`half_rest` 必给）；`clear` 是 `restore` 的兼容别名。
    `zone_id` 只对 `shift` 有意义，不给（或 `null`）= 每格跟**这个人这个班次**的固定区。
    `action` 特意不是必填：缺字段、写个不认识的值都由服务层报一句中文的 400（同
    `CreateShiftRequest.name`）。

    `half_rest` 只对 `action=half_rest` 有意义：`true` 标上、`false` 取消。跟 `shift` /
    `rest` 一起发不报错，只是没意义（同 `shift_id` / `zone_id` 在别的动作里的待遇）。
    没给时服务层整批拒绝（`missing_half_rest`）—— 「标上」还是「取消」不能猜。

    `items` 的形状是**固定**的（谁、哪天）；格数上限不在这里判 —— 上限是服务层的数
    （`MAX_BATCH_CELLS`），超了要给一句中文话，而不是 pydantic 的 422。
    """

    action: Optional[str] = None
    shift_id: Optional[int] = None
    zone_id: Optional[int] = None
    half_rest: Optional[bool] = None
    items: list[BatchOverrideItem] = Field(default_factory=list)


class LeaveRequest(BaseModel):
    """员工请假：一天（不填 `end_date`）或一段日期（**两端都算**）。

    `note` 是可选的事由，长度上限在服务层（`MAX_REQUEST_NOTE`）—— 那边超了报
    `note_too_long`，这里不重复一遍数字，免得两处漂移。

    `start_date` 特意不是必填（默认 `None`）：缺字段、空串、显式 `null` 都落到服务层那道闸上，
    回一句中文的 400，而不是 pydantic 那串英文的 422 字段错误。
    """

    start_date: Optional[str] = None
    end_date: Optional[str] = None
    note: Optional[str] = None


class SwapRequest(BaseModel):
    """换班（票 09）：跟哪位同事换哪一天。

    只这一天（不是区间）：换班是「你对我的这一天、我对你的这一天」，跨天换班没有对应的
    现实场景。`note` 与请假共用一条上限（`MAX_REQUEST_NOTE`），超了报 `note_too_long`。

    `peer_employee_id` / `business_date` 都不是必填（同 `LeaveRequest.start_date` 的
    理由）：缺字段、空串落到服务层，回一句中文 400，而不是英文的 422 字段错误。
    """

    peer_employee_id: Optional[int] = None
    business_date: Optional[str] = None
    note: Optional[str] = None


class DemandDefaultsRequest(BaseModel):
    """平时 / 周末两套默认人数（0061）。

    两组都是「班次 id → 人数」；缺字段 = 这一组不配（回落「近 4 周同星期几」参考值）。
    人数不在这里限定范围 —— 服务层那道闸会说清「0 到多少」，pydantic 的英文 422
    不是给店长看的（同本文件其他模型的取舍）。
    """

    weekday: Optional[dict[str, int]] = None
    weekend: Optional[dict[str, int]] = None


class DemandDayRequest(BaseModel):
    """按天覆盖（0061）：headcounts 为 null / 空 = 删掉这一天的覆盖。

    business_date 不是必填：缺字段、空串落到服务层，回中文 400，而不是 422。
    """

    business_date: Optional[str] = None
    headcounts: Optional[dict[str, int]] = None


# 管理面（19 条）共用的一道门：管理端会话，**或**员工会话加「人事管理」（`schedule`）
# 能力。2026-10-14 用户裁定：排班不再只给超级管理员 —— 花名册上勾了这项能力的店长用
# 员工会话也能改全店排班；2026-10-31 考勤表并入同一项（显示名从「排班管理」改成
# 「人事管理」，键名仍是 `schedule`）。判据、403 的文案与 `capability_required` 头都在
# `api/workbench_boundary.py` 的 `schedule_edit` 里，这里只接线。
#
# 必须在模块级定义一次并复用：`require_action("schedule_edit")` 每次都返回一个新的
# 闭包，逐条路由各调一次就会变成 19 个互不相识的门（测试也按这个对象认门）。
_schedule_edit = require_action("schedule_edit")


async def _notify_staff_schedule(
    employee_id: Optional[int],
    *,
    kind: str,
    title: str,
    body: str,
    dedupe_key: str,
) -> None:
    """给一个员工落一条站内通知（ADR 0173）。

    排班这边的 nudge 已经是一人一条了，但 nudge 只在**当时在线**才收得到；员工下班
    手机放桌上、第二天才打开是常态，所以「跟我有关的决定」还得落一行。收件人是申请人
    或换班对方，永远不是管理端账号（employee_id 为空时什么都不做）。
    """
    if not employee_id:
        return
    await notify_app(
        employee_ids=[int(employee_id)],
        kind=kind,
        title=title,
        body=body,
        payload={"route": "/workbench/staff/today"},
        dedupe_key=dedupe_key,
    )


@router.get("/me")
async def my_days(
    db=Depends(get_db),
    actor: WorkbenchActor = Depends(staff_actor),
) -> dict:
    """员工自己这几天的班（「今天」页读的就是这一条）。

    跟店长那扇门不是一回事：那边是 `schedule_edit`（管理端会话，或带「人事管理」
    能力的员工会话 —— 2026-10-14 起），这边要员工自己的手机端 cookie
    （`staff_actor`），读的永远是自己。**接口上故意没有 `employee_id` 参数** ——
    员工会话能读到的只有自己，想读别人的班也没地方填。
    """
    store = SchedulingStore(db)
    try:
        data = await store.my_days(actor.employee_id)
    except SchedulingError as exc:
        raise _SCHEDULING_ERRORS.http(exc) from exc
    return {
        "employee": {"id": actor.employee_id, "name": actor.name},
        "today": data["today"],
        "days": data["days"],
    }


@router.get("/me/month")
async def my_month(
    month: Optional[str] = Query(None, description="YYYY-MM；不填就是本营业月"),
    db=Depends(get_db),
    actor: WorkbenchActor = Depends(staff_actor),
) -> dict:
    """员工自己那一个月的班（「今天」页点「整月」进来）。

    跟 `/me` 同一扇门、同一套口径（`scheduled` / `shift_id` / `shift_name`），只是
    窗口一个月；`month` 只决定看哪个月，决定不了看谁 —— **接口上同样没有
    `employee_id`**。月份写错是 400（`invalid_month`），不是 500。

    票 13 起每天多两个字段：`staff_count` 是那天**全店**上班几个人（月历格子上
    那个数），`zone_name` 是我那天的工作区（格子不写，点开那天的名单里写）。
    """
    store = SchedulingStore(db)
    try:
        data = await store.my_month(actor.employee_id, month)
    except SchedulingError as exc:
        raise _SCHEDULING_ERRORS.http(exc) from exc
    return {
        "employee": {"id": actor.employee_id, "name": actor.name},
        "month": data["month"],
        "first_date": data["first_date"],
        "today": data["today"],
        "lead": data["lead"],
        "window_end": data["window_end"],
        "days": data["days"],
        # 22:00 之后「次日」提不了假 / 换班、2 天以上的假要提前几天：前端拿这两项把控件
        # 先挡上（2026-10-29 用户裁定）。判据仍在服务层，这里只是把口径端给界面。
        "next_day_locked": data["next_day_locked"],
        "leave_lead_days": data["leave_lead_days"],
    }


@router.get("/me/day")
async def my_day(
    date: str = Query(..., alias="date", description="YYYY-MM-DD"),
    db=Depends(get_db),
    actor: WorkbenchActor = Depends(staff_actor),
) -> dict:
    """员工点开某一天看到的**全店**名单（票 13）：各班是谁、在哪个区，以及谁不上班。

    跟店长那版 `/day` 是同一份数据（同一个 `day_detail`），但**只出员工该看的那几项**：
    没有 `zone_id`、没有 `overridden`（这天谁跟规则不一样）、没有 `undoable`（能不能
    撤销覆盖）。放出去的是姓名、班次、工作区名，以及休 / 请假两种「没有班」的区分。

    **不是「谁都能读某一天」的通用口**：它仍然只认员工自己的 cookie，路径上也没有
    任何 `employee_id` —— 这一天全店都有谁，本来就是贴在墙上那张排班表上的东西；
    手机号、职位、申请记录这些不在其中（`services/scheduling/store.py` 的 `my_day`）。

    进门先补未来 90 天（幂等，跟店长那几条读路径一样）：不补的话，别人还没被铺到的
    那几天在名单里会凭空少人。
    """
    store = SchedulingStore(db)
    try:
        await store.expand()
        data = await store.my_day(date)
    except SchedulingError as exc:
        raise _SCHEDULING_ERRORS.http(exc) from exc
    return {"employee": {"id": actor.employee_id, "name": actor.name}, **data}


@router.get("/me/requests")
async def my_requests(
    db=Depends(get_db),
    actor: WorkbenchActor = Depends(staff_actor),
) -> dict:
    """我的申请，新的在前（「今天」页的「我的申请」看的就是这条）。

    跟 `/me`、`/me/month` 同一扇门，**接口上同样没有 `employee_id`**：员工会话读得到
    的只有自己的申请。每条带 `status`（等对方 / 等店长批 / 批了 / 驳了 / 撤回了）与
    `decided_at`；换班那条还带 `peer_name`（「等王五同意」要说得出是谁）。

    `incoming` 是**别人问我换班的**（票 09）：还没回应的那几条，带两个人那天的班 ——
    对方在手机上直接点同意 / 拒绝，不用去别处找。
    """
    store = SchedulingStore(db)
    try:
        data = await store.my_requests(actor.employee_id)
    except SchedulingError as exc:
        raise _SCHEDULING_ERRORS.http(exc) from exc
    return {
        "employee": {"id": actor.employee_id, "name": actor.name},
        "today": data["today"],
        "requests": data["requests"],
        "incoming": data["incoming"],
        # 事由的长度上限随这一条下去（同 `/roster` 的 `max_cycle_days`、`/shifts/manage`
        # 的 `max_name`）：前端拿它设 `maxlength` 与文案，不再写死第二份 50。
        "max_request_note": MAX_REQUEST_NOTE,
    }


@router.post("/me/requests")
@idempotent_write(identity="actor")
async def submit_leave(
    payload: LeaveRequest,
    request: Request,
    db=Depends(get_db),
    actor: WorkbenchActor = Depends(staff_actor),
) -> dict:
    """提一条请假：一天，或一段日期（两端都算）。

    落「等店长批」——**申请本身不改排班**：批了才写覆盖行（那几天变成请假），
    驳回与撤回一个字都不写。
    """
    store = SchedulingStore(db)
    try:
        request = await store.submit_leave(
            actor.employee_id, payload.start_date, payload.end_date, payload.note
        )
    except SchedulingError as exc:
        raise _SCHEDULING_ERRORS.http(exc) from exc
    # 店长那边等着批：叫他自己来拉一次（nudge 不带数据，只说「有你的事」）。
    await _scheduling_nudge("leave_submitted", actor.employee_id)
    # 群里也知会一声（只有订阅了「请假申请」的群会发；文案里的审批链接见 ADMIN_BASE_URL）。
    # 放在 nudge 之后：推送是附带的一步，它失败不该让员工看到「提交失败」。
    await notify_leave_request(db, request, employee_name=actor.name)
    return {
        "employee": {"id": actor.employee_id, "name": actor.name},
        "request": request,
    }


@router.delete("/me/requests/{request_id}")
async def cancel_request(
    request_id: int,
    db=Depends(get_db),
    actor: WorkbenchActor = Depends(staff_actor),
) -> dict:
    """撤回自己**还没被批**的申请。排班一个字不改。

    别人的申请一律 404（`unknown_request`）：接口不区分「不存在」与「不是你的」。
    """
    store = SchedulingStore(db)
    try:
        result = await store.cancel_request(actor.employee_id, request_id)
    except SchedulingError as exc:
        raise _SCHEDULING_ERRORS.http(exc) from exc
    # 撤回也要说一声：店长待办里那条该消失（他可能正开着那一页）。
    await _scheduling_nudge("request_cancelled", actor.employee_id)
    return result


@router.get("/me/colleagues")
async def my_colleagues(
    db=Depends(get_db),
    actor: WorkbenchActor = Depends(staff_actor),
) -> dict:
    """换班能找谁（票 09）：名单里在上班的其他人，只给 id / 姓名 / 职位。

    **不给手机号，也不给别人的排班**：员工端要的是「选一个人」，不是一份花名册。
    """
    store = SchedulingStore(db)
    try:
        people = await store.colleagues(actor.employee_id)
    except SchedulingError as exc:
        raise _SCHEDULING_ERRORS.http(exc) from exc
    return {"employee": {"id": actor.employee_id, "name": actor.name}, "colleagues": people}


@router.post("/me/swaps")
@idempotent_write(identity="actor")
async def submit_swap(
    payload: SwapRequest,
    request: Request,
    db=Depends(get_db),
    actor: WorkbenchActor = Depends(staff_actor),
) -> dict:
    """提一条换班：跟哪位同事、换哪一天（票 09 的第一步）。

    落「等对方同意」（`pending_peer`）——**申请本身不改排班**：对方点了同意才轮到店长，
    店长批了两人那天的班才对调；对方拒绝或自己撤回，排班一个字都不写。
    """
    store = SchedulingStore(db)
    try:
        request = await store.submit_swap(
            actor.employee_id, payload.peer_employee_id, payload.business_date, payload.note
        )
    except SchedulingError as exc:
        raise _SCHEDULING_ERRORS.http(exc) from exc
    # **对方**要马上知道有人找他换班 —— 这条最需要实时：他不开页面就永远不知道，
    # 申请人也就一直等（票 09 的整条链路卡在这儿）。一人一条，各收各的。
    await _scheduling_nudge("swap_submitted", actor.employee_id, payload.peer_employee_id)
    await _notify_staff_schedule(
        payload.peer_employee_id,
        kind="swap_requested",
        title="有人找你换班",
        body=f"{actor.name} 想跟你换 {payload.business_date} 那天的班，打开「今天」页回应",
        dedupe_key=f"swap:{request['id']}:requested",
    )
    return {
        "employee": {"id": actor.employee_id, "name": actor.name},
        "request": request,
    }


@router.post("/me/swaps/{request_id}/accept")
async def accept_swap(
    request_id: int,
    db=Depends(get_db),
    actor: WorkbenchActor = Depends(staff_actor),
) -> dict:
    """同意跟我换班：这条申请这才进店长待办（票 09 的验收项）。

    两条没有 body 的路由（同意 / 拒绝）而不是一条带布尔值的：没有 body 就没有
    pydantic 校验，手机端点一下就完事，少一处能报 422 的地方。
    """
    store = SchedulingStore(db)
    try:
        result = await store.answer_swap(actor.employee_id, request_id, True)
    except SchedulingError as exc:
        raise _SCHEDULING_ERRORS.http(exc) from exc
    # 申请人要知道对方回话了（他那边没有别的途径看到）；同意之后这条接着进店长待办。
    await _scheduling_nudge("swap_answered", result.get("employee_id"), actor.employee_id)
    await _notify_staff_schedule(
        result.get("employee_id"),
        kind="swap_answered",
        title="换班对方同意了",
        body=f"{actor.name} 同意跟你换班，接下来等店长批",
        dedupe_key=f"swap:{request_id}:peer_agreed",
    )
    return result


@router.post("/me/swaps/{request_id}/reject")
async def reject_swap(
    request_id: int,
    db=Depends(get_db),
    actor: WorkbenchActor = Depends(staff_actor),
) -> dict:
    """拒绝跟我换班：这件事到此为止 —— 店长那边从头到尾看不到它，排班一个字不改。"""
    store = SchedulingStore(db)
    try:
        result = await store.answer_swap(actor.employee_id, request_id, False)
    except SchedulingError as exc:
        raise _SCHEDULING_ERRORS.http(exc) from exc
    # 同上：拒绝了也要让申请人知道（这件事到此为止，别让他一直等）。
    await _scheduling_nudge("swap_answered", result.get("employee_id"), actor.employee_id)
    await _notify_staff_schedule(
        result.get("employee_id"),
        kind="swap_answered",
        title="换班对方拒绝了",
        body=f"{actor.name} 拒绝跟你换班，这件事到此为止",
        dedupe_key=f"swap:{request_id}:peer_declined",
    )
    return result


@router.get("/shifts")
async def list_shifts(
    db=Depends(get_db), _actor: WorkbenchActor = Depends(_schedule_edit)
) -> dict:
    """班次表（白班、夜班……）。UI 按 N 个班次渲染，不写死两个。"""
    store = SchedulingStore(db)
    try:
        return {"shifts": await store.list_shifts()}
    except SchedulingError as exc:
        raise _SCHEDULING_ERRORS.http(exc) from exc


@router.get("/shifts/manage")
async def manage_shifts(
    db=Depends(get_db), _actor: WorkbenchActor = Depends(_schedule_edit)
) -> dict:
    """班次表**连停用的一起**，每条带上「有多少人在用」：票 11 的编辑页读这一条。

    编辑页要看到停用的那几条（给它们改名、重新启用、看还有没有历史行），所以不能
    复用只出启用班次的 `/shifts`。`max_name` 随响应下去（同 `/roster` 的
    `max_cycle_days`）：班次名的上限是服务层的数，前端不再写死一份。
    `active_count` 是**还在用**的班次条数：删掉最后一条在用的就没人能排班了，
    页面照它把「删除」按钮灰掉（服务端还会再判一次，那份才是权威）。
    """
    store = SchedulingStore(db)
    try:
        usage = await store.shift_usage()
        shifts = [
            dict(shift, people=int(usage.get(shift["id"], {}).get("people", 0) or 0),
                 days=int(usage.get(shift["id"], {}).get("days", 0) or 0))
            for shift in await store.list_shifts(include_inactive=True)
        ]
    except SchedulingError as exc:
        raise _SCHEDULING_ERRORS.http(exc) from exc
    return {
        "shifts": shifts,
        "max_name": MAX_SHIFT_NAME,
        "active_count": len([shift for shift in shifts if shift["is_active"]]),
    }


@router.post("/shifts")
async def create_shift(
    payload: CreateShiftRequest,
    db=Depends(get_db),
    _actor: WorkbenchActor = Depends(_schedule_edit),
) -> dict:
    """加一个班次（票 11）。加完就是一条普通的班次：月历图例、配规则的下拉、员工端
    的卡片都按 N 个班次渲染，不需要改代码（验收项）。"""
    store = SchedulingStore(db)
    try:
        return {
            "shift": await store.create_shift(
                payload.name, payload.sort_order, payload.duty_slot, payload.color_key
            )
        }
    except SchedulingError as exc:
        raise _SCHEDULING_ERRORS.http(exc) from exc


# 声明在 `/shifts/{shift_id}` **之前**：两条都是 PUT，先声明的先匹配，否则
# `/shifts/order` 会被当成 `shift_id="order"` 去解析，回一个 422（英文的字段错误）。
@router.put("/shifts/order")
async def reorder_shifts(
    payload: ShiftOrderRequest,
    db=Depends(get_db),
    _actor: WorkbenchActor = Depends(_schedule_edit),
) -> dict:
    """按给定的顺序重铺显示顺序（票 11 的「上移 / 下移」）。要**给全**所有班次 id。"""
    store = SchedulingStore(db)
    try:
        return {"shifts": await store.reorder_shifts(payload.ids)}
    except SchedulingError as exc:
        raise _SCHEDULING_ERRORS.http(exc) from exc


@router.put("/shifts/{shift_id}")
async def update_shift(
    shift_id: int,
    payload: UpdateShiftRequest,
    db=Depends(get_db),
    _actor: WorkbenchActor = Depends(_schedule_edit),
) -> dict:
    """改名 / 调顺序 / 启用停用（票 11）。停用还有人在上的班次会被拦下来说清人数。"""
    store = SchedulingStore(db)
    try:
        return {
            "shift": await store.update_shift(
                shift_id,
                payload.name,
                payload.sort_order,
                payload.is_active,
                payload.duty_slot,
                payload.color_key,
            )
        }
    except SchedulingError as exc:
        raise _SCHEDULING_ERRORS.http(exc) from exc


@router.delete("/shifts/{shift_id}")
async def delete_shift(
    shift_id: int,
    db=Depends(get_db),
    _actor: WorkbenchActor = Depends(_schedule_edit),
) -> dict:
    """删掉刚建错、还没人用过的班次（票 11）。排过班的删不掉，那句话里说清为什么。"""
    store = SchedulingStore(db)
    try:
        return {"shift": await store.delete_shift(shift_id)}
    except SchedulingError as exc:
        raise _SCHEDULING_ERRORS.http(exc) from exc


# ── 每日需求人数（0061）──────────────────────────────────────────────────
#
# 目标按「营业日 × 班次」配：默认值分平时 / 周末两套，特殊日子按天覆盖。没配过的
# 日子由服务层回落「近 4 周同星期几的中位数」，响应里 source = fallback —— 前端
# 据此显示「参考」（灰字），不是硬数字。四条路由都走管理面那道门：员工只被提示，
# 不配目标。


@router.get("/demand/defaults")
async def demand_defaults(
    db=Depends(get_db), _actor: WorkbenchActor = Depends(_schedule_edit)
) -> dict:
    """平时 / 周末两套默认人数 + 现有班次（「目标人数」弹窗读这一条）。"""
    store = SchedulingStore(db)
    try:
        return await store.demand_defaults()
    except SchedulingError as exc:
        raise _SCHEDULING_ERRORS.http(exc) from exc


@router.put("/demand/defaults")
async def set_demand_defaults(
    payload: DemandDefaultsRequest,
    db=Depends(get_db),
    _actor: WorkbenchActor = Depends(_schedule_edit),
) -> dict:
    """整组替换默认值：请求里没出现的班次 = 这一组不配，回落参考值。

    改的是全店配置、不是某个人某天的班，所以**广播全店**（scope 不带 employee_id，
    见 services/realtime/hub.py）：订了排班的页面收到后各自重拉。
    """
    store = SchedulingStore(db)
    try:
        result = await store.set_demand_defaults(payload.weekday, payload.weekend)
    except SchedulingError as exc:
        raise _SCHEDULING_ERRORS.http(exc) from exc
    await realtime_hub.broadcast_nudge("scheduling", {"reason": "demand_updated"})
    return result


@router.get("/demand/day")
async def demand_day(
    date: Optional[str] = Query(None, alias="date", description="YYYY-MM-DD，缺省今天"),
    db=Depends(get_db),
    _actor: WorkbenchActor = Depends(_schedule_edit),
) -> dict:
    """某一天每班「实到 / 目标 / 缺口」（班次表的「今日实到/目标」读这一条）。

    缺省 date = 今天。目标里 source = fallback 的那些是参考值（近 4 周同星期几），
    前端要标「参考」，不能当硬指标去卡人。
    """
    store = SchedulingStore(db)
    try:
        return await store.demand_day(date)
    except SchedulingError as exc:
        raise _SCHEDULING_ERRORS.http(exc) from exc


@router.put("/demand/day")
async def set_demand_day(
    payload: DemandDayRequest,
    db=Depends(get_db),
    _actor: WorkbenchActor = Depends(_schedule_edit),
) -> dict:
    """按天覆盖某天各班的目人数；headcounts 为 null / 空 = 删掉这一天的覆盖。

    跟默认值一样是全店配置，写完广播一次全店 nudge（同 set_demand_defaults）。
    """
    store = SchedulingStore(db)
    try:
        result = await store.set_demand_day(payload.business_date, payload.headcounts)
    except SchedulingError as exc:
        raise _SCHEDULING_ERRORS.http(exc) from exc
    await realtime_hub.broadcast_nudge("scheduling", {"reason": "demand_updated"})
    return result


@router.get("/calendar")
async def month_calendar(
    month: str = Query(..., description="YYYY-MM"),
    db=Depends(get_db),
    _actor: WorkbenchActor = Depends(_schedule_edit),
) -> dict:
    """一个月的月历：每天各班几个人。打开就先补齐未来 90 天（幂等）。"""
    store = SchedulingStore(db)
    try:
        await store.expand()
        return await store.month_calendar(month)
    except SchedulingError as exc:
        raise _SCHEDULING_ERRORS.http(exc) from exc


@router.get("/day")
async def day_detail(
    date: str = Query(..., alias="date", description="YYYY-MM-DD"),
    db=Depends(get_db),
    _actor: WorkbenchActor = Depends(_schedule_edit),
) -> dict:
    """某一天各班是谁（月历点开那天看的就是这个）。"""
    store = SchedulingStore(db)
    try:
        await store.expand()
        return await store.day_detail(date)
    except SchedulingError as exc:
        raise _SCHEDULING_ERRORS.http(exc) from exc


@router.get("/week")
async def week(
    start: Optional[str] = Query(None, description="YYYY-MM-DD"),
    db=Depends(get_db),
    _actor: WorkbenchActor = Depends(_schedule_edit),
) -> dict:
    """「员工 × 周」矩阵：这一周每人每天上什么班、在哪个区（票 A，只读）。

    跟 `/calendar`、`/day` 一样进门先补未来 90 天（幂等）：不补的话，翻到还没铺的
    那一周看到的是一片没有行的空格，而不是规则铺出来的结果。

    `start` 归一化到那一周的周一，缺省 = 今天所在那周；日期格式坏是 400。
    **读路径不广播 nudge**（见 `services/realtime/workbench.py` 的 `nudge_scheduling`）。

    顶层多给一份 `limits`（`max_cells` / `past_days`）：一次能刷几格、能倒着改几天由
    `paint_gate` 的常量说了算，前端照这个数先挡，别在浏览器里再写死一份（同
    `/roster` 的 `max_cycle_days`）。真正的判据仍在服务端的落笔闸里。
    """
    store = SchedulingStore(db)
    try:
        await store.expand()
        data = await store.week_grid(start)
    except SchedulingError as exc:
        raise _SCHEDULING_ERRORS.http(exc) from exc
    data["limits"] = {
        "max_cells": MAX_BATCH_CELLS,
        "past_days": BACKFILL_DAYS,
    }
    return data


# ── 手动推送周表（周表页的「推送到企微」）───────────────────────────────────
# 三个端点共用同一套口径：week_start 归一到周一。手动推送走的是「下周排班表」这一类
# 内容的**同一条出站**（同一批订阅、同一个渲染器），只是由人指定周次、并发一次 ——
# 不另开内容类型：否则订阅要配两遍，发送记录也会分成两处。
class WeeklySchedulePushRequest(BaseModel):
    week_start: Optional[str] = Field(
        None, description="这一周里的任意一天（YYYY-MM-DD）：按所在周的周一归一"
    )


class WeekPublishRequest(BaseModel):
    """App 店长「发布排班」：把这一周的班落成站内通知，不推企业微信。"""

    week_start: Optional[str] = Field(
        None, description="这一周里的任意一天（YYYY-MM-DD）：按所在周的周一归一"
    )


def _manual_week_start(value: Optional[str]) -> str:
    """请求里的日期 → 那一周的周一；格式坏是 400（不静默当本周）。"""
    raw = str(value or "").strip()
    if not raw:
        raw = datetime.now(CHINA_TZ).date().isoformat()
    try:
        return week_start_of(raw)
    except ValueError as exc:
        raise HTTPException(400, "周起始日应该是 YYYY-MM-DD") from exc


def _week_end(week_start: str) -> str:
    return (date.fromisoformat(week_start) + timedelta(days=6)).isoformat()


def _week_short(day: str) -> str:
    value = date.fromisoformat(day)
    return f"{value.month}/{value.day}"


@router.post("/week/publish")
async def publish_week(
    payload: Optional[WeekPublishRequest] = None,
    db=Depends(get_db),
    _actor: WorkbenchActor = Depends(_schedule_edit),
) -> dict:
    """发布这一周的排班（票 14，App 店长周表页）。

    跟 `/weekly-schedule/push` 是两件事：那条是企业微信群推送，这条只发**站内通知**，
    给这一周至少上一天班的人。重复发布同一周靠 `dedupe_key` 不重复打扰；返回里的
    `notified` 是这次真正新增的条数，`recipients` 是本周有班的人（确认框按它报数）。
    """
    week_start = _manual_week_start(payload.week_start if payload else None)
    store = SchedulingStore(db)
    try:
        await store.expand()
        grid = await store.week_grid(week_start)
    except SchedulingError as exc:
        raise _SCHEDULING_ERRORS.http(exc) from exc

    recipients = []
    for employee in grid.get("employees") or []:
        cells = employee.get("cells") or {}
        if any(cell.get("shift_id") for cell in cells.values()):
            recipients.append({"id": int(employee["id"]), "name": employee.get("name") or ""})

    start = grid.get("start") or week_start
    end = grid.get("end") or _week_end(week_start)
    title = "排班发布了"
    body = f"{_week_short(start)}–{_week_short(end)} 的班已经排好，打开「今天」看哪天上班。"
    notified: List[int] = []
    for person in recipients:
        inserted = await notify_app(
            employee_ids=[person["id"]],
            kind="schedule_published",
            title=title,
            body=body,
            payload={"route": "/workbench/staff/today", "week_start": start},
            dedupe_key=f"schedule:publish:{start}:{person['id']}",
        )
        if inserted:
            notified.append(person["id"])
    if notified:
        await _scheduling_nudge("week_published", *notified)
    return {
        "week_start": start,
        "week_end": end,
        "notified": len(notified),
        "recipients": recipients,
    }


async def _push_operator(actor: WorkbenchActor) -> dict:
    """这次手动推送记在谁名下：店长用登录名，员工用花名册姓名。

    发送记录里「谁推的」比「哪个账号推的」有用；员工会话的 name 就是花名册姓名，
    店长会话没有姓名（_actor 给的是「管理端」），所以回查 admin_user 的用户名。
    """
    if actor.kind == "admin":
        name = (await get_admin_username()) or "管理员"
        return {"name": name, "kind": "admin", "employee_id": None}
    return {"name": actor.name or "员工", "kind": "staff", "employee_id": actor.employee_id}


def _manual_outbox_reference(row) -> tuple:
    """出站行的（业务引用, 参数）；不是手动推送的行返回空串与空字典。

    业务引用从幂等键里取（topic:reference:channel）—— 出站行没有单独的列存它，
    而手动推送的每一次点击都是一个新 uuid，按它分组才是「这一次推送的 N 个群」。
    """
    try:
        params = parse_params(row)
    except ValueError:
        return "", {}
    if not params.get("manual"):
        return "", {}
    key = str(row.get("idempotency_key") or "")
    parts = key.split(":")
    return (parts[1] if len(parts) >= 3 else key), params


def _manual_push_status(statuses: List[str]) -> str:
    """一组出站行的整体状态（前端照着说一句话）。"""
    pending = sum(1 for item in statuses if item in ("pending", "sending"))
    sent = statuses.count("sent")
    failed = statuses.count("failed")
    skipped = statuses.count("skipped")
    if pending:
        return "pending"
    if failed and sent:
        return "partial"
    if failed:
        return "failed"
    if skipped and not sent:
        return "skipped"
    return "sent"


def _targets_payload(targets) -> list:
    return [
        {"channel_id": target.channel_id, "name": target.channel_name, "enabled": target.enabled}
        for target in targets
    ]


@router.get("/weekly-schedule/push-preview")
async def weekly_schedule_push_preview(
    start: Optional[str] = Query(None, alias="week_start", description="YYYY-MM-DD"),
    db=Depends(get_db),
    actor: WorkbenchActor = Depends(_schedule_edit),
) -> dict:
    """手动推送前的确认信息：周范围、图标题、会发到哪几个群。

    只读、不 expand：确认框不该为了显示群名而写库（补排是点下去那一刻的事）。
    零订阅照常返回空的 targets —— 由前端当场说清「去企微推送页配」，而不是点下去才炸。
    """
    week_start = _manual_week_start(start)
    targets = await resolve_targets(db, TOPIC_WEEKLY_SCHEDULE)
    return {
        "week_start": week_start,
        "week_end": _week_end(week_start),
        "title": weekly_schedule_title(week_start),
        "operator": await _push_operator(actor),
        "targets": _targets_payload(targets),
    }


@router.post("/weekly-schedule/push")
async def weekly_schedule_push(
    payload: WeeklySchedulePushRequest,
    db=Depends(get_db),
    actor: WorkbenchActor = Depends(_schedule_edit),
) -> dict:
    """把这一周的排班表图片推到「下周排班表」的所有订阅群。

    先真画一遍再入队：缺中文字体 / 图超限在这一步就回给点按钮的人（503 / 400），
    而不是让每个群各落一行「正文渲染失败」。画出来的字节不传下去 —— 出站行里本来
    就没有正文，发送时由渲染器按参数现算（与定时任务同一条路）。

    零订阅是 400 而不是成功：点按钮的人要的是「发出去了」，没发出去就得说没发。
    """
    week_start = _manual_week_start(payload.week_start)
    operator = await _push_operator(actor)
    title = weekly_schedule_title(week_start)
    # 先确认有人要：零订阅就不必画（画一张没人收的图，还得为缺字体去解释 503）。
    targets = await resolve_targets(db, TOPIC_WEEKLY_SCHEDULE)
    if not targets:
        raise HTTPException(400, "没有任何群订阅「下周排班表」：请店长先在企微推送页配置订阅")
    image = await wecom_push_service.build_weekly_schedule_image(
        db, week_start=week_start, title=title, pushed_by=operator["name"]
    )
    if not image:
        raise HTTPException(503, "服务器缺中文字体，无法生成排班图，请联系管理员")
    week_end = _week_end(week_start)
    outbox_ids = await wecom_outbox.enqueue_topic(
        db,
        TOPIC_WEEKLY_SCHEDULE,
        params={
            "week_start": week_start,
            "title": title,
            "operator_name": operator["name"],
            "operator_kind": operator["kind"],
            "operator_employee_id": operator["employee_id"],
            "manual": True,
        },
        trigger=PushTrigger.SCHEDULED,
        manual=True,
        business_reference=uuid4().hex,
        targets=targets,
        summary=f"手动推送 · {_week_short(week_start)}–{_week_short(week_end)} · {operator['name']}",
    )
    logger.info(
        "手动推送周表：week=%s operator=%s 入队 %d 个群",
        week_start,
        operator["name"],
        len(outbox_ids),
    )
    return {
        "queued": len(outbox_ids),
        "week_start": week_start,
        "week_end": week_end,
        "title": title,
        "targets": _targets_payload(targets),
    }


@router.get("/weekly-schedule/last-push")
async def weekly_schedule_last_push(
    db=Depends(get_db),
    actor: WorkbenchActor = Depends(_schedule_edit),
) -> dict:
    """最近一次**手动**推送的状态（周表页按钮旁那行小字读它）。

    员工只看自己推的，店长看全部：这行字是「我刚点的那一发到哪一步了」，把同事的
    动作混进来既没用、又多暴露一层（谁在什么时候推了排班）。
    """
    rows = await db.wecom_outbox_recent(limit=200, topic_id=TOPIC_WEEKLY_SCHEDULE)
    head_reference = ""
    head_params: dict = {}
    head_at = ""
    for row in rows:
        reference, params = _manual_outbox_reference(row)
        if not reference:
            continue
        if actor.kind != "admin" and params.get("operator_employee_id") != actor.employee_id:
            continue
        head_reference, head_params = reference, params
        head_at = str(row.get("created_at") or "")
        break
    if not head_reference:
        return {"last": None}
    statuses: List[str] = []
    for row in rows:
        reference, _ = _manual_outbox_reference(row)
        if reference == head_reference:
            statuses.append(str(row.get("status") or ""))
    week_start = str(head_params.get("week_start") or "")
    return {
        "last": {
            "at": head_at,
            "status": _manual_push_status(statuses),
            "total": len(statuses),
            "sent": statuses.count("sent"),
            "failed": statuses.count("failed"),
            "skipped": statuses.count("skipped"),
            "pending": sum(1 for item in statuses if item in ("pending", "sending")),
            "week_start": week_start,
            "week_end": _week_end(week_start) if week_start else "",
            "operator_name": str(head_params.get("operator_name") or ""),
        }
    }


@router.get("/roster")
async def roster(
    db=Depends(get_db),
    actor: WorkbenchActor = Depends(_schedule_edit),
) -> dict:
    """全体花名册 + 每人当前那条规则 + 每人每班次的固定工作区（没配就是 `{}`）。

    名单面板会一起读固定工作区（票 03），所以缺 0006 时这里也要出 503 那句话 ——
    不然「已更新代码、还没应用迁移」这段窗口里，店长看到的是 500。

    **手机号按调用方身份投影**：这条路由在 `schedule_edit` 后面，员工会话 + `schedule`
    能力也进得来，而手机号是同事的私人联系方式、不是排班需要的字段 —— 只有管理端会话
    才拿到（员工端看自己的手机号走 `/me`，看同事的花名册走管理端 `/api/hygiene/admin/roster`，
    见 `docs/adr/0098`）。投影在服务层（`roster_with_rules(include_phone=…)`），
    fail-closed 默认不给。
    """
    store = SchedulingStore(db)
    try:
        data = await store.roster_with_rules(include_phone=actor.kind == "admin")
    except SchedulingError as exc:
        raise _SCHEDULING_ERRORS.http(exc) from exc
    # 周期能写多少天由服务层的常量说了算：规则编辑页照这个数校验，别在前端再写死一份。
    data["max_cycle_days"] = MAX_CYCLE_DAYS
    return data


@router.put("/zone-defaults/{employee_id}")
async def set_zone_default(
    employee_id: int,
    payload: SetZoneDefaultRequest,
    db=Depends(get_db),
    _actor: WorkbenchActor = Depends(_schedule_edit),
) -> dict:
    """给「某人 × 某班次」定一个固定工作区；今天以后已经铺好的行一起改。

    工作区名单是卫生建的那份（公共层读出来），所以这边新建完区不用重启就能选到。
    """
    store = SchedulingStore(db)
    try:
        return await store.set_zone_default(employee_id, payload.shift_id, payload.zone_id)
    except SchedulingError as exc:
        raise _SCHEDULING_ERRORS.http(exc) from exc


@router.put("/rules/{employee_id}")
async def set_rule(
    employee_id: int,
    payload: SetRuleRequest,
    db=Depends(get_db),
    _actor: WorkbenchActor = Depends(_schedule_edit),
) -> dict:
    """给一个人配轮转规则；今天以后的规则行立刻重铺，月历随即可见。"""
    store = SchedulingStore(db)
    try:
        result = await store.set_rule(employee_id, payload.cycle, payload.anchor_date)
    except SchedulingError as exc:
        raise _SCHEDULING_ERRORS.http(exc) from exc
    # 店长改了排班：当事人手机上的「今天」页该跟着变 —— 票 10 验收 4 在人机两侧都成立。
    await _scheduling_nudge("rule_changed", employee_id)
    await _notify_staff_schedule(
        employee_id,
        kind="schedule_changed",
        title="排班规则更新了",
        body="店长给你重新配了轮转规则，打开「今天」页看未来几天的安排",
        dedupe_key=f"schedule:rule:{current_workbench_date()}",
    )
    return result


@router.delete("/rules/{employee_id}")
async def clear_rule(
    employee_id: int,
    db=Depends(get_db),
    _actor: WorkbenchActor = Depends(_schedule_edit),
) -> dict:
    """拿掉一个人的规则（连今天以后的规则行）。过去写过的不动。"""
    store = SchedulingStore(db)
    try:
        await store.clear_rule(employee_id)
    except SchedulingError as exc:  # pragma: no cover - 现在不会抛，留个一致的出口
        raise _SCHEDULING_ERRORS.http(exc) from exc
    await _scheduling_nudge("rule_cleared", employee_id)
    await _notify_staff_schedule(
        employee_id,
        kind="schedule_changed",
        title="排班规则取消了",
        body="店长拿掉了你的轮转规则，之后的班以周表为准",
        dedupe_key=f"schedule:rule-cleared:{current_workbench_date()}",
    )
    return {"employee_id": employee_id, "rule": None}


@router.post("/overrides/batch")
async def batch_overrides(
    payload: BatchOverrideRequest,
    db=Depends(get_db),
    _actor: WorkbenchActor = Depends(_schedule_edit),
) -> dict:
    """先选一片、再一次刷完（票 14；ADR 0107 决策 5/6）。

    `action` 决定这一批做什么（词表见服务层 `BATCH_ACTIONS`）：`shift` 换班、`rest`
    改成休、`restore` 退回轮转规则（`clear` 是兼容别名）、`void` 清空这一天（写
    `voided=1` 的覆盖行并删结果行 —— 空白能持久，展开不会重铺）、`half_rest` 设 / 清
    那天的「休半天」标志。

    **一次校验、一次写锁、一次提交**，写完只播一次 nudge（前端照它整批只重拉一次周表）。
    能写的写、不能写的逐格进 `skipped`（`reason` 是定死的词表）—— 部分成功是预期语义，
    不是整批拒绝。`reminders` 是「这一格的人那天有申请等着批」：照刷，只提醒。

    整批拒绝只有三种：格数超上限、动作不认识、输入本身写错（日期 / 人员编号 / 班次 /
    工作区 / `half_rest` 的取值）—— 那些不是「某一格刷不了」，是这次请求不成立。

    让位给批量：`POST /overrides/batch` 与单格的 `PUT /overrides/{employee_id}/{business_date}`
    路径段数不同，不会互相遮住；声明顺序仍是批量在前，跟 `/shifts/order` 那条一个道理。
    """
    store = SchedulingStore(db)
    try:
        result = await store.set_overrides_batch(
            payload.action,
            payload.shift_id,
            payload.zone_id,
            [
                {"employee_id": item.employee_id, "business_date": item.business_date}
                for item in payload.items
            ],
            payload.half_rest,
        )
    except SchedulingError as exc:
        raise _SCHEDULING_ERRORS.http(exc) from exc
    # 真写下去的那些人一人一条（`_scheduling_nudge` 自己去重）：nudge 不带数据，员工
    # 自己重拉那几天。`employee_ids` 只给这一行用，响应里不带出去 —— 契约就三个键。
    await _scheduling_nudge("overrides_batched", *result.pop("employee_ids", ()))
    return result


@router.put("/overrides/{employee_id}/{business_date}")
async def set_override(
    employee_id: int,
    business_date: str,
    payload: SetOverrideRequest,
    db=Depends(get_db),
    _actor: WorkbenchActor = Depends(_schedule_edit),
) -> dict:
    """改某人某一天：换班次、改成休、或只换工作区 —— **只动这一天**（票 07）。

    改过的那天在月历上有标记，改规则不会把它冲掉；撤掉覆盖（`DELETE` 同一条路径）
    那天就回到规则铺出来的样子。**过去 30 天内的日子照样能改**（票 14；ADR 0108）：
    漏排、补记发生在上周，这是店长唯一能补上的地方；只有超出可补记窗口的日子给 400
    `past_day`，未来那一头仍是展开窗口（`beyond_window`）。
    """
    store = SchedulingStore(db)
    try:
        result = await store.set_override(
            employee_id,
            business_date,
            is_rest=payload.is_rest,
            shift_id=payload.shift_id,
            zone_id=payload.zone_id,
        )
    except SchedulingError as exc:
        raise _SCHEDULING_ERRORS.http(exc) from exc
    # 被临时调走（或被改成休）的人手机上的「今天」页要跟着变 —— 票 10 验收 6 的同一件事。
    await _scheduling_nudge("override_set", employee_id)
    await _notify_staff_schedule(
        employee_id,
        kind="schedule_changed",
        title="排班有变动",
        body=f"{business_date} 那天的安排调过了，打开「今天」页看最新班次",
        dedupe_key=f"schedule:{business_date}",
    )
    return result


@router.delete("/overrides/{employee_id}/{business_date}")
async def clear_override(
    employee_id: int,
    business_date: str,
    db=Depends(get_db),
    _actor: WorkbenchActor = Depends(_schedule_edit),
) -> dict:
    """撤掉某人某天的覆盖，那天回到规则铺出来的样子（票 07）。

    **过去的日子也能撤**（2026-10-18 用户裁定，放开 ADR 0108 决策 6）：可补记窗口内
    （过去 30 天）与今天以后一样按现在的规则重算；更早的日子仍是 `past_day`。
    界面靠 `day_detail.undoable` 决定按钮显不显示。
    """
    store = SchedulingStore(db)
    try:
        result = await store.clear_override(employee_id, business_date)
    except SchedulingError as exc:
        # 日期格式不对、管理员没应用 0007 都会走到这里 —— 跟 PUT 那条一样的出口。
        raise _SCHEDULING_ERRORS.http(exc) from exc
    await _scheduling_nudge("override_cleared", employee_id)
    await _notify_staff_schedule(
        employee_id,
        kind="schedule_changed",
        title="排班有变动",
        body=f"{business_date} 那天撤掉了临时调整，回到原来的班次",
        dedupe_key=f"schedule:{business_date}:cleared",
    )
    return result


async def _inbox_payload(db, actor: WorkbenchActor) -> dict:
    """待办 + 「这条是不是我自己的申请」标记（2026-11-02 审查的发现 1）。

    服务层不认人（它只知道申请是谁提的），「我」是会话的事，所以这一笔在这里标：
    员工会话那一档才有 `is_own`（管理后台不是某个员工，它的待办里没有「自己的申请」）。
    前端照它**不给**自己那条放假批按钮 —— 光靠接口 400 拦，店长点下去才发现点不动。
    """
    store = SchedulingStore(db)
    try:
        data = await store.inbox()
    except SchedulingError as exc:
        raise _SCHEDULING_ERRORS.http(exc) from exc
    # 管理后台不是某个员工：它的待办里没有「自己的申请」（`None` 不会命中任何一行）。
    decider = None if actor.kind == "admin" else actor.employee_id
    if decider is not None:
        for row in data.get("requests") or []:
            row["is_own"] = int(row.get("employee_id") or 0) == decider
    return data


@router.get("/inbox")
async def inbox(
    db=Depends(get_db), actor: WorkbenchActor = Depends(_schedule_edit)
) -> dict:
    """店长待办：等他批的申请 + 还没配规则的人（票 08 的待办页，票 09 起也收换班）。

    每条请假带一份预览（`days[*].after`：批了之后那天每个班次还剩几个人）。人手够不够
    **只摊开数字、不拦** —— 服务层没有「最少几个人」这个配置，批准是店长的事。

    换班那张卡摊开两个人那天的班（`peer_*`），批了就是对调 —— 对调走两个人、来两个人，
    哪个班次的人数都不变，所以没有「剩几个人」这一项。**对方还没点头的换班不在这里**。
    """
    data = await _inbox_payload(db, actor)
    return data


@router.post("/inbox/{request_id}/approve")
async def approve_request(
    request_id: int,
    db=Depends(get_db),
    actor: WorkbenchActor = Depends(_schedule_edit),
) -> dict:
    """批一条申请：请假那几天变成请假，换班两个人那天对调。

    换班批的是「两个人都点过头」的那条：对方那一步（`answer_swap`）是它进这扇门的条件。
    批准**只补写今天与以后的天**（跟店长手改的 30 天回溯窗口不是同一条：批得晚了就是
    晚了）：响应里的 `applied_days` / `skipped_days` 说清到底写了哪几天，界面照实说，
    不假装。
    """
    store = SchedulingStore(db)
    try:
        result = await store.approve_request(
            request_id,
            decided_by=None if actor.kind == "admin" else actor.employee_id,
        )
    except SchedulingError as exc:
        raise _SCHEDULING_ERRORS.http(exc) from exc
    # 批完两个人都要知道：申请人（他那几天变了）、换班的对方（两个人的班对调了）。
    await _scheduling_nudge(
        "request_approved", result.get("employee_id"), result.get("peer_employee_id")
    )
    # 站内通知：员工离线时也要看得到「批了 / 对调了」（ADR 0173）。
    if result.get("kind") == KIND_SWAP:
        swap_day = str(result.get("start_date") or "")
        for recipient in (result.get("employee_id"), result.get("peer_employee_id")):
            await _notify_staff_schedule(
                recipient,
                kind="swap_decided",
                title="换班批了",
                body=f"{swap_day} 那天两个人的班已经对调",
                dedupe_key=f"swap:{request_id}:approved:{recipient}",
            )
    else:
        first_day = str(result.get("start_date") or "")
        last_day = str(result.get("end_date") or first_day)
        span = first_day if first_day == last_day else f"{first_day} 至 {last_day}"
        await _notify_staff_schedule(
            result.get("employee_id"),
            kind="leave_decided",
            title="请假批了",
            body=f"{span} 的请假已批准",
            dedupe_key=f"leave:{request_id}:approved",
        )
    # 群里也知会一声「批了」。换班走同一条路但换班不是「请假被批」，只推请假那一条
    # （2026-11-02 的审批结果通知）。
    if result.get("kind") == KIND_LEAVE:
        await notify_leave_decision(db, result, approved=True)
    return result


@router.post("/inbox/{request_id}/reject")
async def reject_request(
    request_id: int,
    payload: Optional[RejectRequest] = None,
    db=Depends(get_db),
    actor: WorkbenchActor = Depends(_schedule_edit),
) -> dict:
    """驳回一条申请：排班一个字不改，只把申请记为驳回（票 08 的验收项；换班同理）。

    `reason`（选填，0044）：写给申请人看的那句原因，跟审批人一起记在申请行上。超长按
    400 拦（跟「事由太长」同一句口径），不悄悄截断 —— 截断会让员工看到半句话。
    """
    reason = (payload.reason if payload else None) or None
    if reason is not None:
        reason = reason.strip() or None
    if reason is not None and len(reason) > MAX_REQUEST_NOTE:
        raise HTTPException(
            status_code=400,
            detail=_ERROR_DETAILS["decision_note_too_long"].format(MAX_REQUEST_NOTE),
        )
    store = SchedulingStore(db)
    try:
        result = await store.reject_request(
            request_id,
            decided_by=None if actor.kind == "admin" else actor.employee_id,
            reason=reason,
        )
    except SchedulingError as exc:
        raise _SCHEDULING_ERRORS.http(exc) from exc
    # 驳回也要让申请人知道（他提的那条有结果了）。
    await _scheduling_nudge("request_rejected", result.get("employee_id"))
    # 站内通知：驳回不可逆，员工更该在手机上看到结果与原因。
    reject_title = "换班被驳回" if result.get("kind") == KIND_SWAP else "请假被驳回"
    await _notify_staff_schedule(
        result.get("employee_id"),
        kind="swap_decided" if result.get("kind") == KIND_SWAP else "leave_decided",
        title=reject_title,
        body=f"原因：{reason}" if reason else "打开「今天」页看这条申请的记录",
        dedupe_key=f"request:{request_id}:rejected",
    )
    # 群里也说一声，把店长写的那句原因带上 —— 员工看到「没批」却不知道为什么，
    # 只会来问人，下一笔还会照原样提上来。
    if result.get("kind") == KIND_LEAVE:
        await notify_leave_decision(db, result, approved=False, note=reason or "")
    return result


@router.post("/requests/{request_id}/revoke")
async def revoke_leave_day(
    request_id: int,
    payload: RevokeLeaveDayRequest,
    db=Depends(get_db),
    actor: WorkbenchActor = Depends(_schedule_edit),
) -> dict:
    """销掉已批请假里的某一天：请假批了，人又说好那天来上班（2026-11-29）。

    走的不是排班写口：批假那天在 `paint_gate` 里是硬闸（`leave_approved`），五个写口
    一律拒 —— 审批记录与排班事实不能各说各话。这扇门是审批侧的反向动作：先撤掉那天的
    假，再按店长选的方式落笔（给了 `shift_id` 就直接改成那个班，不给就回轮转规则）。

    **只动这一天**：区间里其余天照旧请假；只有「今天与以后的天都销掉了」时那条申请
    才走到 `cancelled`（响应里的 `status` 说清是哪种，界面对外说法别装成整条撤回）。
    `reason` 超长按 400 拦（跟驳回理由同一句口径），不悄悄截断。
    """
    reason = (payload.reason or "").strip() or None
    if reason is not None and len(reason) > MAX_REQUEST_NOTE:
        raise HTTPException(
            status_code=400,
            detail=_ERROR_DETAILS["revoke_reason_too_long"].format(MAX_REQUEST_NOTE),
        )
    store = SchedulingStore(db)
    try:
        result = await store.revoke_leave_day(
            request_id,
            payload.business_date,
            decided_by=None if actor.kind == "admin" else actor.employee_id,
            reason=reason,
            shift_id=payload.shift_id,
        )
    except SchedulingError as exc:
        raise _SCHEDULING_ERRORS.http(exc) from exc
    # 申请人要知道那天变了（他可能已经照「请假」安排了别的事）。
    await _scheduling_nudge("leave_revoked", result.get("employee_id"))
    # 群里也知会一声：撤销是「假没了、那天要上班」，跟被驳不是一件事，得单独一句。
    if result.get("kind") == KIND_LEAVE:
        await notify_leave_revoked(db, result, note=reason or "")
    return result
