#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""推送内容类型注册表：可订阅的推送内容在**一处**声明（ADR 0097）。

每一类声明：稳定 id、显示名、触发方式（定时 / 事件，**同一个内容类型可以两者都支持**）、
参数 pydantic 模型（JSON Schema 由它生成）、uischema（控件与标签）、定时侧的默认推送
时间。``/meta`` 把这份注册表原样输出，前端据此渲染表单与选项——**加一类内容类型只改
这个文件**，前端零改动。

参数模型按**触发方式**分开：定时侧是页面填的表单参数（严格校验，未知字段报错），事件侧
是触发点产出的参数（已声明字段照 schema 校验、未声明的原样保留）。对账差异告警两种触发
方式都有——它既承载现有的「数据质量日报」定时任务（22:10 / 当天），也是日终对账差异的
事件告警；两者合成一个模型就会把定时侧的默认时间写进事件参数里（事件那次投递根本没有
推送时间），所以宁可分开声明。

id 必须与迁移 ``0016_wecom_push_subscriptions.sql`` 里的字面量完全一致（订阅与出站行
按 ``topic_id`` 关联，改名而不同步迁移就是订阅与内容类型对不上）。这条约束由
``tests/test_wecom_push_topics.py`` 的漂移断言钉住，别在别处复制这些字面量。

uischema 也由后端给（「时间用 time 控件、档口用下拉」属于后端知识）：控件类型写在
参数模型的字段上（``x-ui-control``），uischema 由 schema 推导，所以 schema 与
uischema 不可能各说各话。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Mapping, Optional, Type

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from config import KITCHEN_STATIONS

# 日报的模块清单与默认勾选：日报的取数与排版在 services/wecom_daily_ops.py，
# 但「有哪些模块可选」是注册表要输出的 schema 知识，所以从那边取，不在两处各写一份。
from services.wecom_daily_ops import DEFAULT_MODULES, MODULE_LABELS

# ── 控件类型（uischema 里 options.control 的取值）──────────────────────────────
CONTROL_TIME = "time"
CONTROL_SELECT = "select"
CONTROL_TEXT = "text"
# 多选一小撮固定选项（运营日报的模块）。前端为它专门写了一个控件，其余三类控件
# 是 JSON Forms 自带渲染器就能画的形状。
CONTROL_CHECKBOX_GROUP = "checkbox-group"
# 选一张图上传（自定义消息）：值是一张已上传图片的引用 id，前端自己写上传控件。
CONTROL_IMAGE = "image"
# 多行文本（自定义消息的正文）：门店写的常常是几条要点，单行输入会把换行压成空格。
CONTROL_TEXTAREA = "textarea"

# 档口下拉排除楼面：销售报表不带楼面（既有口径，见 db_core/reports.py 的
# KDS_EXCLUDED_STATION 与页面上原先写死的 jobStations）。
_FLOOR_STATION_ID = "loumian"

# 与 services/wecom_push_service.validate_schedule_time 同一条规则（HH:MM，
# 00:00–23:59）。两个实现由 tests/test_wecom_push_topics.py 的一致性用例钉住。
_SCHEDULE_TIME_PATTERN = r"^([01]\d|2[0-3]):[0-5]\d$"

DATE_RANGE_LABELS = {"today": "当天", "yesterday": "昨天"}

# 自动日期口径的切换点：12:00。之前触发按上一个营业日（早上补发昨天的日报），
# 之后按当前营业日（22:15 发当天）。挑 12 点是因为它落在午市与晚市之间——
# 店里这个时刻既不在早上补数、也不在打烊后出数，改时间到这一侧才有意义。
AUTO_DATE_SWITCH_HOUR = 12


def auto_business_date_mode(now: "datetime") -> str:
    """定时类内容按触发点的时刻选日期口径（ADR 0144，多触发点见 ADR 0159）。

    返回 ``"today"`` / ``"yesterday"``，直接交给 ``resolve_report_dates``：
    「最近一个已结束的营业日」在 22:15 就是当天，在早上 8 点就是昨天。
    """
    return "today" if now.hour >= AUTO_DATE_SWITCH_HOUR else "yesterday"

# 每周触发的日子：值是 `date.weekday()`（周一 = 0 … 周日 = 6），与排班 / 月历同一套
# 编号（`services/scheduling/store.py` 的 `days[].weekday`）。中文名只有这一处声明，
# 页面下拉、任务卡片的「每周日 13:00」、消息标题都从它取。
WEEKDAY_LABELS = {
    0: "周一",
    1: "周二",
    2: "周三",
    3: "周四",
    4: "周五",
    5: "周六",
    6: "周日",
}
# 短名（消息正文按人一行时用：「一 白班 · 二 夜班」）。
WEEKDAY_SHORT_LABELS = {value: label.replace("周", "") for value, label in WEEKDAY_LABELS.items()}

# 接口版本：页面加载时拿它和本地构建里的版本比对，对不上就显示顶部提示条
# （不阻断操作，spec「页面」一节）。**任何改变 `/meta`、`/webhooks`、
# `/subscriptions` 等接口形状的改动都要把它 +1** —— 提示条的意义只在于「页面
# 与服务端说的不是同一套话」，值不跟着改，提示条就永远不会亮。
#
# v2（票 08）：推送任务的写请求换成「内容类型 + 参数 + 时间」，`/jobs` 的返回里没有
# 收件人字段了（改成了 `topic_id` / `params` / `target_count`），旧的写请求会被拒。
# v3（下周排班表）：`/meta` 的每一类多了 `weekly`（每周触发），`/jobs` 的每一行多了
# `schedule_text`（「每周日 13:00」，页面那枚时间徽章读它）；`weekly_schedule` 这一类
# 的定时侧参数多了 `weekday`。纯加法，但页面的时间徽章要换字段才显示得出「每周」，所以
# 版本照规矩 +1。
# v4（发送记录补「哪条任务」）：`/logs` 的每一行多了 `schedule_id` / `job_name` /
# `trigger`，`/logs` 多了 `job_id` 筛选。加法，但页面要加一列才回答得出「这是哪条任务
# 发的」，所以 +1。
# v5（群组整体订阅）：`/subscriptions` 多了 `groups`（群组与成员），`topics[]` 每行多了
# `groups`（整组订了这一行的群组），`topics[].channels[]` 每项多了 `via_group`。加法，
# 但页面要靠它们才画得出「群组」那一行、并把「经群组订阅」的格子画成只读，所以 +1。
#
# **加内容类型不改版本号**（「请假申请」「加班/补钟申请」就是纯加行）：矩阵的行、横幅里
# 点名的那几类、任务的「内容类型」下拉都是遍历注册表渲染的，页面一个字都不用改也显示得
# 出来。版本的判据是「前端不改就显示不对」，不是「数据多了一行」。
#
# 前端那一半在 `admin-web/src/composables/useWecomPush.js`（`WECOM_PUSH_API_VERSION`），
# 两处由 `admin-web/src/composables/__tests__/useWecomPushSubscriptions.test.js` 钉住。
# v6（多触发点）：一条任务可以有多个「哪天 + 几点」（slots_json），定时任务的
# 参数里不再有 schedule_time / weekday / date_range_mode；/jobs 每一行多了 slots
# （完整列表）与 schedule_text（前三个 + 「等 N 个」），/meta 每一类多了
# default_schedule_time（新建任务第一条时间的默认值）。页面要换表单与徽章才显示得对，
# 所以 +1。
# v7（自定义消息 + 指定日期一次性）：slots 每条多了 date（YYYY-MM-DD，与 weekday
# 互斥），/jobs 每一行多了 one_off / one_off_finished，/meta 多了「自定义消息」这一类
# （参数里有 image 控件），并新增 /images 上传与读取两个端点；预览同时回文字与图片。
# 旧页面保存时会把 date 丢掉、把一次性任务存成「每天」，按判据（前端不改就显示不对）
# 所以 +1。
# v8（发送时 @所有人）：/jobs 每一行与写请求多了 mention_all，预览多了 mention_all /
# mention_text（只发图时会补一条「见上图」再 @）。旧页面保存时不认识这个字段，会把勾选
# 丢掉；确认框也不会提「会 @所有人」，所以 +1。
WECOM_PUSH_API_VERSION = "v8"



def _select_extras(choices: Mapping[str, str]) -> Dict[str, Any]:
    """下拉控件的选项：JSON Forms 的枚举控件认 ``oneOf`` 里的 const / title。"""
    return {
        "x-ui-control": CONTROL_SELECT,
        "oneOf": [{"const": value, "title": label} for value, label in choices.items()],
    }


def _station_choices() -> Dict[str, str]:
    choices = {"": "全部（排除楼面）"}
    for station_id, info in KITCHEN_STATIONS.items():
        if station_id == _FLOOR_STATION_ID:
            continue
        choices[station_id] = str(info.get("name") or station_id)
    return choices


_STATION_CHOICES = _station_choices()



class PushTrigger(str, Enum):
    """触发方式：定时（由推送任务按时间触发）/ 事件（由触发点即时触发）。

    声明顺序也是输出顺序：``/meta`` 里每一类的 ``triggers`` 按这个顺序排，
    两种都支持时固定是「定时、事件」。
    """

    SCHEDULED = "scheduled"
    EVENT = "event"

    @property
    def label(self) -> str:
        return "定时" if self is PushTrigger.SCHEDULED else "事件"


# ── 参数模型 ────────────────────────────────────────────────────────────────


class _FormParams(BaseModel):
    """表单参数（定时类，来自页面）：多一个字段就报错。

    静默丢弃未知字段会让店长以为改了、其实没改（spec「页面」一节的同一条理由），
    所以这里严格拒绝，schema 也是 ``additionalProperties: false``。
    """

    model_config = ConfigDict(extra="forbid")


class _EventParams(BaseModel):
    """事件参数（事件类，由触发点产出）。

    已声明的字段照 schema 校验，未声明的**原样保留**：参数的形状由触发点决定，
    注册表只声明其中对渲染有意义的部分，不该把触发点给的参数吃掉。
    """

    model_config = ConfigDict(extra="allow")


class SalesReportParams(_FormParams):
    """销售报表：只选档口。

    推送时间与日期口径都不在参数里（v6 多触发点）：时间属于**触发点**（一条任务可以
    有多个「哪天 + 几点」，见 ``services/wecom_push_slots.py``），营业日由触发时刻推断
    （12:00 之前推上一个营业日，之后推当天）——同一份内容参数在 11:30 与 21:30 两个
    点各推一次，也不该让店长去改两次口径。
    """

    station: str = Field(
        "",
        title="档口",
        description="只推某个档口；空 = 全部（排除楼面）。",
        json_schema_extra=_select_extras(_STATION_CHOICES),
    )

    @field_validator("station")
    @classmethod
    def _check_station(cls, value: str) -> str:
        if value not in _STATION_CHOICES:
            raise ValueError(f"档口不存在: {value}")
        return value


class ReconcileDiffScheduleParams(_FormParams):
    """对账差异告警的定时侧（原「数据质量日报」）：没有内容参数。

    默认 22:10 在注册表的 ``default_schedule_time`` 上，与 ``/meta`` 旧字段
    ``job_templates`` 里的 ``data_quality_daily`` 逐字一致（日终对账 22:05 之后）。
    """


class DailyOpsReportParams(_FormParams):
    """运营日报：只勾模块（ADR 0144）。

    **没有时间、也没有日期口径**：营业日由每一个触发时刻自己推断（12:00 之前推上一个
    营业日，之后推当天），所以一条任务挂「11:30 + 21:30」两个点，早上那次推的是昨天、
    晚上那次推的是今天，一份内容参数就够。多一个下拉只会多一个「忘了改」的坑，
    而店长真正要选的是「这张日报里放哪几块」。

    ``modules`` 的值就是 ``services/wecom_daily_ops.py`` 的模块 id；默认全勾（九个模块
    全放进图里约 2600px 高，群里点开滚三屏）。缺数据的模块不会消失，折叠成一行小字，
    所以「勾了但今天没数据」与「没勾」在图上分得清。
    """

    # 用 `default=` 而不是 `default_factory=`：参数表单的默认值取自 JSON Schema 的
    # `default`（`defaultJobParams` 只认它），而 pydantic 的 `default_factory` 不会
    # 出现在 schema 里 —— 用 factory 的话新建任务时九个模块一个都不勾。pydantic 校验
    # 时会深拷贝可变默认值，两个实例不会共用同一个 list（有测试钉这条）。
    modules: List[str] = Field(
        default=list(DEFAULT_MODULES),
        title="日报模块",
        description="勾选要出现在日报里的模块；没有数据的模块会折叠成一行小字。",
        json_schema_extra={
            "x-ui-control": CONTROL_CHECKBOX_GROUP,
            "items": {"oneOf": [{"const": key, "title": label} for key, label in MODULE_LABELS.items()]},
        },
    )

    @field_validator("modules")
    @classmethod
    def _check_modules(cls, value: List[str]) -> List[str]:
        unknown = [item for item in value if item not in MODULE_LABELS]
        if unknown:
            raise ValueError(f"未知的日报模块: {', '.join(unknown)}")
        if not value:
            raise ValueError("至少勾选一个日报模块")
        return value


class WeeklyScheduleParams(_FormParams):
    """下一周排班表：没有内容参数。

    「下一周」固定是下一个周一那一周，不给参数：周日推「明天开始的那一周」，周三推
    「下周一开始」，都是同一句话。「周几几点触发」是**触发点**的事（slots 里的
    weekday），默认周日 13:00 见注册表的 ``default_schedule_time`` 与
    ``default_weekday``。
    """


class WeeklyScheduleManualParams(BaseModel):
    """手动推送那一发的参数（周表页的「推送到企微」按钮）。

    与定时侧分开声明，不是偷懒：`WeeklyScheduleParams` 问的是「周几几点自动推」，
    这里问的是「这次点的是哪一周、谁点的」。合进一个模型，定时任务的表单上就会冒出
    `week_start` 这种自动推送没有意义的字段；分开之后手动参数也不参与 `/meta`
    的触发矩阵（见 `PushTopic.manual_params_model`）。

    `extra="forbid"` 与表单侧同一条理由：参数由服务端构造，多出字段是接线错误，
    该在入队前炸掉，而不是随出站行一起存下来。
    """

    model_config = ConfigDict(extra="forbid")

    week_start: str = Field(
        ...,
        pattern=r"^\d{4}-\d{2}-\d{2}$",
        description="这一周的周一（YYYY-MM-DD）。",
    )
    title: str = Field("", description="图标题（本周排班 / 下周排班 / 10/13 – 10/19 排班）。")
    operator_name: str = Field("", description="点按钮的人，进页脚与发送记录。")
    operator_kind: str = Field("", description="admin / staff。")
    operator_employee_id: Optional[int] = Field(
        None, description="员工会话的身份 id（店长会话为空）。"
    )
    manual: bool = Field(True, description="标记这是手动推送（不是定时任务那一发）。")


#: 图片引用 id 的形状（上传时生成的 uuid4 hex），见 `services/wecom_push_images.py`。
_IMAGE_ID_RE = re.compile(r"[0-9a-f]{32}")


class CustomMessageParams(_FormParams):
    """自定义消息：店长自己写的一句话 + 可选的一张图。

    两类字段而不是两个内容类型：企微的图片消息带不了说明文字，所以「图 + 一段话」必须
    发成两条（先图后文，见 `services/wecom_outbox.py` 的派发），但它们在**任务**这一层
    是同一件事 —— 同一个时间点、同一批收件群，拆成两条任务只会让店长改两次时间。

    图存的是**上传后的引用**（`image_id`），不是 base64：任务参数要进 `params_json`
    与出站行，塞一张 2MB 的图进数据库既撑大每一行，也没法在发送时替换。
    """

    text: str = Field(
        "",
        max_length=2000,
        title="文字内容",
        description="要发到群里的话；最多 2000 字，超长会自动拆成几条。只发图片就留空。",
        json_schema_extra={"x-ui-control": CONTROL_TEXTAREA},
    )
    image_id: str = Field(
        "",
        title="图片",
        description="选一张图（最大 2MB，超出会自动压缩后发送）；只发文字就留空。",
        json_schema_extra={"x-ui-control": CONTROL_IMAGE},
    )

    @model_validator(mode="after")
    def check_content(self) -> "CustomMessageParams":
        text = (self.text or "").strip()
        image_id = (self.image_id or "").strip()
        if not text and not image_id:
            raise ValueError("文字和图片至少填一样")
        if image_id and not _IMAGE_ID_RE.fullmatch(image_id):
            raise ValueError("图片引用不合法，请重新上传")
        return self


class ReconcileDiffParams(_EventParams):
    """对账差异告警的事件侧：日终对账发现差异时即时投递。"""


class UnmappedDishParams(_EventParams):
    """未映射菜品提醒：巡检发现没有档口映射的菜品时即时投递。"""


class ScraperFailureParams(_EventParams):
    """采集失败告警：连续采集失败达到阈值时即时投递。"""


class HygieneReminderParams(_EventParams):
    """卫生提醒：漏拍 / 专项 / 整改开单 / 整改超时合并为一类的汇总。"""


class HygienePhotoParams(_EventParams):
    """验收照片：验收通过后投递（含员工实拍图与专项前后对比图）。

    参数形状已被迁移 0016 里那批出站行的 ``params_json`` 定死：照片存**采集图引用**
    而不是 base64，所以这里三个字段都是引用。
    """

    ref_key: str = Field(
        ..., min_length=1, title="验收单引用", json_schema_extra={"x-ui-control": CONTROL_TEXT}
    )
    capture_id: str = Field(
        ..., min_length=1, title="采集图", json_schema_extra={"x-ui-control": CONTROL_TEXT}
    )
    extra_capture_id: Optional[str] = Field(
        None, title="对比图", json_schema_extra={"x-ui-control": CONTROL_TEXT}
    )


class UpdateBackupParams(_EventParams):
    """系统更新与备份结果：更新作业 / 冷备结束后投递一次。"""


class ResourceWatermarkParams(_EventParams):
    """磁盘与内存水位：等级变化时即时投递（同一等级有静默期）。"""


class LeaveRequestParams(_EventParams):
    """请假申请：员工提交后推给店长，正文在 ``text``。

    正文整段由触发点拼好（与卫生提醒同一条路：参数即正文）。这里只钉住「必须有正文」，
    不把中文句子搬进 schema —— 改文案时不该动注册表。
    """

    text: str = Field(
        ...,
        min_length=1,
        title="正文",
        json_schema_extra={"x-ui-control": CONTROL_TEXT},
    )


class OvertimeRequestParams(_EventParams):
    """加班 / 补钟申请：员工提交后推给店长。形状同 ``LeaveRequestParams``。"""

    text: str = Field(
        ...,
        min_length=1,
        title="正文",
        json_schema_extra={"x-ui-control": CONTROL_TEXT},
    )


class StaffMealPurchaseParams(_EventParams):
    """员工餐采购计划：提交 / 改后重推时推给核心群，清单正文在 ``text``。

    正文由 `services/staff_meal/push.py` 渲染（标题 + 每行「食材 数量单位」），
    与 OpenClaw 时代群里看到的那条格式一致 —— 店长和厨师认的是那个形状。
    """

    text: str = Field(
        ...,
        min_length=1,
        title="正文",
        json_schema_extra={"x-ui-control": CONTROL_TEXT},
    )


class WorkTaskParams(_EventParams):
    """工作任务：发布 / 每期生成时推给群里，标题、截止与指派摘要都在 ``text``。

    正文由 `services/tasks/notify.py` 渲染。只支持事件触发：任务没有固定时间表，
    由发布或物化当期实例时入队；勾选「同时发企业微信群」才有这一条。
    """

    text: str = Field(
        ...,
        min_length=1,
        title="正文",
        json_schema_extra={"x-ui-control": CONTROL_TEXT},
    )


class PurchaseAnomalyParams(_EventParams):
    """厨房采购超量 / 低量预警：员工提交采购单后推给店长。

    正文由 `services/purchase/notify.py` 渲染（订单头 + 超量 / 低量分组），只支持
    事件触发：预警跟着提交发生，没有「每天定时发一次」的时间表。
    """

    text: str = Field(
        ...,
        min_length=1,
        title="正文",
        json_schema_extra={"x-ui-control": CONTROL_TEXT},
    )


# ── 注册表 ──────────────────────────────────────────────────────────────────

TOPIC_SALES_REPORT = "sales_report"
TOPIC_RECONCILE_DIFF = "reconcile_diff"
TOPIC_UNMAPPED_DISH = "unmapped_dish"
TOPIC_SCRAPER_FAILURE = "scraper_failure"
TOPIC_HYGIENE_REMINDER = "hygiene_reminder"
TOPIC_HYGIENE_PHOTO = "hygiene_photo"
TOPIC_UPDATE_BACKUP = "update_backup"
TOPIC_RESOURCE_WATERMARK = "resource_watermark"
TOPIC_WEEKLY_SCHEDULE = "weekly_schedule"
TOPIC_LEAVE_REQUEST = "leave_request"
TOPIC_OVERTIME_REQUEST = "overtime_request"
TOPIC_STAFF_MEAL_PURCHASE = "staff_meal_purchase"
TOPIC_WORK_TASK = "work_task"
TOPIC_DAILY_OPS_REPORT = "daily_ops_report"
TOPIC_PURCHASE_ANOMALY = "purchase_anomaly"
TOPIC_CUSTOM_MESSAGE = "custom_message"


def _format_errors(exc: ValidationError) -> str:
    return "；".join(
        f"{'.'.join(str(part) for part in error['loc']) or '参数'}: {error['msg']}"
        for error in exc.errors()
    )


@dataclass(frozen=True)
class PushTopic:
    """一类推送内容。

    参数模型按触发方式分开：``schedule_params_model``（定时侧，页面填的表单）与
    ``event_params_model``（事件侧，触发点产出）。声明了哪种触发方式就必须有对应的
    模型——注册一行时自证，而不是等某个入口去取模型才发现是 None。
    """

    id: str
    name: str
    triggers: FrozenSet[PushTrigger]
    schedule_params_model: Optional[Type[BaseModel]] = None
    event_params_model: Optional[Type[BaseModel]] = None
    # 手动推送（页面上点一次发一发）的参数模型。**不是第三种触发方式**：手动那一发
    # 走的仍是这个内容类型既有的触发方式，triggers 与 /meta 的订阅矩阵不受影响；
    # 它只给「入队时按它校验参数」用 —— 手动参数与自动参数形状不同，混成一个模型
    # 会让两边的字段互相污染（定时侧的表单会冒出 week_start 这种没意义的字段）。
    manual_params_model: Optional[Type[BaseModel]] = None
    # 含员工实拍照片：订阅视图上要标注「含员工实拍照片」（用户故事 11）。
    # 判断依据是**这一类内容的性质**，不是渲染器怎么实现 —— 放在注册表里，页面零硬编码。
    contains_employee_photos: bool = False
    # 每周触发一次（不是每天）：新建任务时第一条触发点默认带上 ``default_weekday``
    # （下周排班表 = 周日），省得店长每次都去点那一下。是否「今天该推」由每个触发点
    # 自己的 weekday 决定，与这个标记无关。
    weekly: bool = False
    # 新建任务时第一条触发点的时间 / 星期。同一个内容类型的默认时间只有这一处声明，
    # 参数模型里不再有 schedule_time（v6 多触发点）。
    default_schedule_time: Optional[str] = None
    default_weekday: Optional[int] = None

    def __post_init__(self) -> None:
        if not self.id:
            raise ValueError("内容类型必须有 id")
        # 收下 set / tuple 也归一成 frozenset：这个 dataclass 是 frozen 的，别留一个
        # 能被外部改掉的字段。
        object.__setattr__(self, "triggers", frozenset(self.triggers))
        if not self.triggers:
            raise ValueError(f"内容类型 {self.id} 至少要声明一种触发方式")
        for trigger, model in (
            (PushTrigger.SCHEDULED, self.schedule_params_model),
            (PushTrigger.EVENT, self.event_params_model),
        ):
            if (trigger in self.triggers) != (model is not None):
                raise ValueError(
                    f"内容类型 {self.id} 的{trigger.label}触发与参数模型对不上"
                )

    @property
    def triggers_in_order(self) -> "tuple[PushTrigger, ...]":
        """声明的触发方式，按 ``PushTrigger`` 的声明顺序（输出顺序必须稳定）。"""
        return tuple(trigger for trigger in PushTrigger if trigger in self.triggers)

    @property
    def params_schema(self) -> Dict[str, Any]:
        """参数 JSON Schema——由 pydantic 模型生成，不手写。

        取**定时侧**模型：页面只在定时任务表单里渲染参数（事件侧的参数由触发点产出，
        没有表单）。只有事件触发的内容类型就用它的事件模型（照片的采集图引用这么来的）。
        """
        model = self.schedule_params_model or self.event_params_model
        if model is None:  # __post_init__ 已保证，这里只是不写 assert
            raise ValueError(f"内容类型 {self.id} 没有参数模型")
        return model.model_json_schema()

    @property
    def uischema(self) -> Dict[str, Any]:
        """JSON Forms 的 UI Schema：每个参数一个控件，标签取参数标题。"""
        properties = self.params_schema.get("properties", {})
        return {
            "type": "VerticalLayout",
            "elements": [
                {
                    "type": "Control",
                    "scope": f"#/properties/{field}",
                    "label": str(prop.get("title") or field),
                    "options": {"control": prop.get("x-ui-control", CONTROL_TEXT)},
                }
                for field, prop in properties.items()
            ],
        }


    def payload(self) -> Dict[str, Any]:
        """`/meta` 里这一类内容类型的形状（前端只认它）。

        ``triggers`` 是**数组**：一个内容类型可以同时支持定时与事件（对账差异告警既有
        22:10 的数据质量日报任务，也有日终对账差异告警）。
        """
        return {
            "id": self.id,
            "name": self.name,
            "triggers": [trigger.value for trigger in self.triggers_in_order],
            "params_schema": self.params_schema,
            "uischema": self.uischema,
            "default_schedule_time": self.default_schedule_time,
            # 新建任务时第一条触发点带不带星期（下周排班表 = 周日）。表单照它生成
            # 第一行，不用在页面里再写一遍「哪些内容类型是每周的」。
            "default_weekday": self.default_weekday,
            "contains_employee_photos": self.contains_employee_photos,
            "weekly": self.weekly,
        }

    def _resolve_trigger(self, trigger: Optional[PushTrigger]) -> PushTrigger:
        """定下这次校验用哪种触发方式。

        省略只对**单一触发方式**的内容类型成立；两种都支持的（对账差异告警）必须
        指明——定时侧与事件侧的参数形状不同，靠猜就会把定时侧的默认时间写进事件参数。
        """
        if trigger is not None:
            if trigger not in self.triggers:
                raise ValueError(f"「{self.name}」不支持{trigger.label}触发")
            return trigger
        if len(self.triggers) == 1:
            return next(iter(self.triggers))
        labels = "、".join(item.label for item in self.triggers_in_order)
        raise ValueError(
            f"「{self.name}」同时支持{labels}触发，校验参数时要指明触发方式"
        )

    def params_model_for(
        self, trigger: PushTrigger, *, manual: bool = False
    ) -> Type[BaseModel]:
        """这种触发方式用哪个参数模型（没声明过这种触发方式就报错）。

        manual=True 取手动推送那一发专用的模型；触发方式仍按 trigger 归一 ——
        手动推送只是同一类内容的另一种入队来源，不是第三种触发方式。
        """
        resolved = self._resolve_trigger(trigger)
        if manual:
            if self.manual_params_model is None:
                raise ValueError(f"「{self.name}」不支持手动推送")
            return self.manual_params_model
        model = (
            self.schedule_params_model
            if resolved is PushTrigger.SCHEDULED
            else self.event_params_model
        )
        if model is None:  # __post_init__ 已保证，这里只是不写 assert
            raise ValueError(f"内容类型 {self.id} 没有{resolved.label}侧的参数模型")
        return model

    def validate_params(
        self,
        params: Optional[Mapping[str, Any]] = None,
        *,
        trigger: Optional[PushTrigger] = None,
        manual: bool = False,
    ) -> Dict[str, Any]:
        """按这个类**这一种触发方式**的参数模型校验，返回规范化后的参数字典。

        定时侧（表单）会补上默认值；事件侧不补——事件那次投递没有推送时间，参数形状
        由触发点决定。不合 schema / 缺必填项一律抛 ``ValueError`` 并带上字段名——出站行
        的正文由参数渲染，参数错了要在这里就看得见，而不是发出去一条内容不对的消息。
        """
        resolved = self._resolve_trigger(trigger)
        try:
            model = self.params_model_for(resolved, manual=manual).model_validate(
                dict(params or {})
            )
        except ValidationError as exc:
            raise ValueError(f"{self.name}的参数不合法：{_format_errors(exc)}") from exc
        return model.model_dump(mode="json")


_TOPICS: Dict[str, PushTopic] = {}


def register_topic(topic: PushTopic) -> None:
    """登记一类内容类型（同 id 覆盖）。

    新增一类内容类型 = 写好它的参数模型 + 在这里登记的**一行**，前端零改动；
    测试夹具也用它来证明这一点。
    """
    _TOPICS[topic.id] = topic


def unregister_topic(topic_id: str) -> bool:
    """注销一类内容类型，返回是否原本存在（测试夹具的清理入口）。"""
    return _TOPICS.pop(str(topic_id), None) is not None


def all_topics() -> "tuple[PushTopic, ...]":
    """全部内容类型，按声明顺序（页面上订阅矩阵的行序）。"""
    return tuple(_TOPICS.values())


def get_topic(topic_id: str) -> Optional[PushTopic]:
    return _TOPICS.get(str(topic_id or ""))


# ── 内部（不可订阅）内容类型 ────────────────────────────────────────────────
#
# 「测试发送」与「手工发送」也走统一出站（ADR 0095：发送记录就是出站表），否则这两
# 个入口的结果在页面上看不到。但它们**不是**可订阅的内容类型：收件人由点击的那一次
# 调用直接给出（选了哪个群就发哪个群），与订阅无关，给它们一行订阅矩阵只会误导店长
# ——所以不进注册表（不进 `/meta` 的 topics、不进订阅矩阵、没有参数 schema）。
#
# 这里只声明 id 与显示名：发送记录页那一行要写得看得懂（不然显示 `test_message`）。
# 发送的内容由调用方直接放进参数的 `text` 里，走默认的文本渲染器。
TOPIC_TEST_MESSAGE = "test_message"
TOPIC_MANUAL_SEND = "manual_send"

_INTERNAL_TOPIC_NAMES: Dict[str, str] = {
    TOPIC_TEST_MESSAGE: "测试消息",
    TOPIC_MANUAL_SEND: "手工发送",
}


def topic_display_name(topic_id: str) -> str:
    """内容类型的显示名：注册表 → 内部类型 → 退回 id 本身。

    退回 id 而不是丢掉这一行：库里可能留着某个已下线内容类型的出站行（注册表删了一类
    内容，历史行还在），页面要看得见这一行才谈得上排查。
    """
    normalized = str(topic_id or "")
    topic = get_topic(normalized)
    if topic is not None:
        return topic.name
    return _INTERNAL_TOPIC_NAMES.get(normalized, normalized)


def validate_params(
    topic_id: str,
    params: Optional[Mapping[str, Any]] = None,
    *,
    trigger: Optional[PushTrigger] = None,
    manual: bool = False,
) -> Dict[str, Any]:
    """按 ``topic_id`` 那一类内容类型的参数模型校验参数（入队前唯一的校验入口）。

    ``trigger`` 见 ``PushTopic.validate_params``：单一触发方式的内容类型可省略。
    """
    topic = get_topic(topic_id)
    if topic is None:
        raise ValueError(f"未知的推送内容类型: {topic_id}")
    return topic.validate_params(params, trigger=trigger, manual=manual)


# ── 内容类型（声明顺序 = 页面上订阅矩阵的行序）───────────────────────────
register_topic(PushTopic(
    id=TOPIC_SALES_REPORT,
    name="销售报表",
    triggers=frozenset({PushTrigger.SCHEDULED}),
    schedule_params_model=SalesReportParams,
    # 与 /meta 旧字段 job_templates 的 sales_report_daily 逐字一致（日终 21:30）。
    default_schedule_time="21:30",
))
# 每周一次的下周排班表：周日 13:00 把「下周一那一周」所有人的班次推到群里。
# 默认带上周日（`default_weekday`），新建任务时店长不用再点那一下；改天就改触发点。
# 运营日报：一天结束把「营收外的九块」拼成一张图（ADR 0144）。与销售报表分开成两类，
# 因为受众不同（店长看经营面：订单、排班、加班补钟、卫生、数据质量），而且销售报表里
# 有金额、日报明确不要金额——同一个内容类型做两个开关只会让参数含义随勾选变化。
# 日期口径由触发点的时刻推断（ADR 0159），所以这里没有 date_range_mode。
register_topic(PushTopic(
    id=TOPIC_DAILY_OPS_REPORT,
    name="运营日报",
    triggers=frozenset({PushTrigger.SCHEDULED}),
    schedule_params_model=DailyOpsReportParams,
    default_schedule_time="22:15",
))
register_topic(PushTopic(
    id=TOPIC_WEEKLY_SCHEDULE,
    name="下周排班表",
    triggers=frozenset({PushTrigger.SCHEDULED}),
    schedule_params_model=WeeklyScheduleParams,
    # 周表页的「推送到企微」：同一张图、同一批订阅，只是由人指定周次并发一次。
    manual_params_model=WeeklyScheduleManualParams,
    weekly=True,
    default_schedule_time="13:00",
    default_weekday=6,
))
# 唯一一个两种触发方式都有的内容类型：定时侧承载原「数据质量日报」（22:10 / 当天），
# 事件侧是日终对账差异告警（迁移 0016 把旧 push_type `data_quality_alert` 映射到它）。
register_topic(PushTopic(
    id=TOPIC_RECONCILE_DIFF,
    name="对账差异告警",
    triggers=frozenset({PushTrigger.SCHEDULED, PushTrigger.EVENT}),
    schedule_params_model=ReconcileDiffScheduleParams,
    event_params_model=ReconcileDiffParams,
    # 与 /meta 旧字段 job_templates 的 data_quality_daily 逐字一致（日终对账 22:05 后）。
    default_schedule_time="22:10",
))
# 店长自己填内容的一类：临时通知、团购接龙、贴在墙上的水牌照片。正文不现算 ——
# 文字在参数里，图片是上传后的引用（发送时才读成字节）。单列为一类而不是塞进报表里，
# 是因为它没有取数口径可言；新建任务时默认 09:00。
register_topic(PushTopic(
    id=TOPIC_CUSTOM_MESSAGE,
    name="自定义消息",
    triggers=frozenset({PushTrigger.SCHEDULED}),
    schedule_params_model=CustomMessageParams,
    default_schedule_time="09:00",
))
register_topic(PushTopic(
    id=TOPIC_UNMAPPED_DISH,
    name="未映射菜品提醒",
    triggers=frozenset({PushTrigger.EVENT}),
    event_params_model=UnmappedDishParams,
))
register_topic(PushTopic(
    id=TOPIC_SCRAPER_FAILURE,
    name="采集失败告警",
    triggers=frozenset({PushTrigger.EVENT}),
    event_params_model=ScraperFailureParams,
))
register_topic(PushTopic(
    id=TOPIC_HYGIENE_REMINDER,
    name="卫生提醒",
    triggers=frozenset({PushTrigger.EVENT}),
    event_params_model=HygieneReminderParams,
))
register_topic(PushTopic(
    id=TOPIC_HYGIENE_PHOTO,
    name="验收照片",
    triggers=frozenset({PushTrigger.EVENT}),
    event_params_model=HygienePhotoParams,
    contains_employee_photos=True,
))
register_topic(PushTopic(
    id=TOPIC_UPDATE_BACKUP,
    name="系统更新与备份结果",
    triggers=frozenset({PushTrigger.EVENT}),
    event_params_model=UpdateBackupParams,
))
register_topic(PushTopic(
    id=TOPIC_RESOURCE_WATERMARK,
    name="磁盘与内存水位",
    triggers=frozenset({PushTrigger.EVENT}),
    event_params_model=ResourceWatermarkParams,
))
# 员工提了申请 → 群里知会店长一声。这两类只支持事件触发：没有「每天定时发一次申请」
# 这种东西，进订阅矩阵是为了让店长决定「这几类通知发到哪几个群」。
register_topic(PushTopic(
    id=TOPIC_LEAVE_REQUEST,
    name="请假申请",
    triggers=frozenset({PushTrigger.EVENT}),
    event_params_model=LeaveRequestParams,
))
register_topic(PushTopic(
    id=TOPIC_OVERTIME_REQUEST,
    name="加班/补钟申请",
    triggers=frozenset({PushTrigger.EVENT}),
    event_params_model=OvertimeRequestParams,
))
register_topic(PushTopic(
    id=TOPIC_STAFF_MEAL_PURCHASE,
    name="员工餐采购计划",
    triggers=frozenset({PushTrigger.EVENT}),
    event_params_model=StaffMealPurchaseParams,
))
register_topic(PushTopic(
    id=TOPIC_WORK_TASK,
    name="工作任务",
    triggers=frozenset({PushTrigger.EVENT}),
    event_params_model=WorkTaskParams,
))
# 厨房采购提交后按「当天累计」比对参考值，只把这一单新跨过阈值（超量 >1.5 倍 /
# 低量 <0.5 倍）的商品推给店长。口径与采购分析的「异常预警」一致，见
# `services/purchase/notify.py`。
register_topic(PushTopic(
    id=TOPIC_PURCHASE_ANOMALY,
    name="厨房采购超量/低量预警",
    triggers=frozenset({PushTrigger.EVENT}),
    event_params_model=PurchaseAnomalyParams,
))
