#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""表清单常量。

SQLite DDL 已随 ADR 0089 退场：结构定义现在只有一处——PostgreSQL 的
``migrations/pg/*.sql``（``0001_initial_schema.sql`` 是 bootstrap-only 且被 Admin
迁移面板永久排除，之后一律走 ``000N`` 加成性增量）。启动期不再建表、不再补列。

这里保留的只是「有哪些表」：admin 数据浏览、备份口径与契约测试要按类别遍历。
"""

# 所有业务表名（admin CRUD 与备份口径用；auth 三张物理表也在其中）
ALL_TABLES = [
    "orders",
    "tables",
    "stations",
    "dish_stations",
    "semi_finished_rules",
    "report_dishes",
    "prep_items",
    "prep_plan_days",
    "prep_plan_entries",
    "prep_plan_snapshots",
    "prep_plan_actuals",
    "prep_staff_station_picks",
    "prep_plan_context",
    "prep_plan_events",
    # 客流/翻台按小时汇总（迁移 0050，票 10）：桌台快照的派生指标，给备货复盘当
    # 「为什么备多/备少」的解释信号。
    "dining_traffic",
    # 退菜明细（迁移 0056）：商龙云「异常汇总 → 退单」的菜品级数据，由
    # scraper/refund_tracker.py 同步。订单表里的软取消行仍按实时口径服务 KDS 与
    # 备货，这张表只给销售报表的退菜明细用，两边互不写回。
    "refund_records",
    "wecom_push_webhooks",
    "wecom_push_jobs",
    "wecom_push_logs",
    "app_settings",
    "auth",
]

# Recipe tables live in the same database but stay out of ALL_TABLES: generic Admin
# writes and business-table overwrite/merge must not treat them as business tables.
# The Admin data browser lists them read-only through its separate catalog.
RECIPE_TABLES = ("sop_stations", "sop_recipes", "sop_recipes_history")

# Hygiene tables: the identity rows (hygiene_employees / hygiene_staff_sessions) are
# written by the public-layer services/identity/accounts.py; the rest by
# services/hygiene/accounts.py (HygieneEmployeeAccounts) / HygieneWork, which are the
# only write paths. The Admin data browser lists them read-only through its separate
# catalog.
HYGIENE_TABLES = (
    "hygiene_employees",
    "hygiene_staff_sessions",
    "hygiene_shift_picks",
    "hygiene_zones",
    "hygiene_daily_items",
    "hygiene_standards",
    "hygiene_daily_instances",
    "hygiene_daily_submissions",
    "hygiene_settings",
    "hygiene_overdue_notices",
    "hygiene_board_events",
    "hygiene_deep_clean_items",
    "hygiene_deep_clean_instances",
    "hygiene_deep_clean_submissions",
    "hygiene_deep_clean_overdue_notices",
    "hygiene_fix_tickets",
    "hygiene_fix_reshoots",
    "hygiene_fix_overdue_notices",
    "hygiene_teaching_examples",
    "hygiene_capture_variants",
    "hygiene_wecom_shares",
    # 仪容仪表（迁移 0011）：按人的自拍与合格参照图。当初只加了建表脚本、漏了这一处
    # 登记，于是 Admin 数据浏览器看不到它们、备份「包里装了什么」也列不出来。
    "hygiene_attire_standard",
    "hygiene_attire_shots",
)

# Scheduling tables: `staff_shifts` / `staff_assignments` are the shared vocabulary
# (what shifts exist; who works which day) that the public layer and every downstream
# reader agree on, `scheduling_rules` and `scheduling_overrides` are the scheduling
# system's own two inputs (where the rotation says someone works; the single days the
# manager changed by hand), `scheduling_requests` is what employees ask for (leave
# requests waiting on the manager; approving one writes `scheduling_overrides` rows),
# and `scheduling_zone_defaults` is "who × which shift →
# which zone" (the zone names themselves stay in `hygiene_zones`, read through the
# public layer). `scheduling_demand_defaults` / `scheduling_demand_days`
# (migration 0061) hold "business day × shift → how many people the day needs": the
# weekday / weekend defaults, plus the per-day override a holiday or an event writes.
# A day nobody configured is *not* stored — the store computes it from the last four
# same-weekday medians and marks it `source='fallback'`, so an empty table means
# "nothing configured yet", not "zero people needed". All of them are written only
# through `services/scheduling/store.py`; the Admin data browser lists them read-only
# through its separate catalog, and the generic business-table write paths must not
# touch them.
SCHEDULING_TABLES = (
    "staff_shifts",
    "staff_assignments",
    "scheduling_rules",
    "scheduling_overrides",
    "scheduling_requests",
    "scheduling_zone_defaults",
    "scheduling_demand_defaults",
    "scheduling_demand_days",
)

AUTH_PHYSICAL_TABLES = ("admin_user", "sessions", "api_tokens")

# 企微推送的新模型表（迁移 0016）：订阅 / 渠道群组 / 群组成员 / 出站记录；
# 外加迁移 0019 的配置变更历史 `wecom_push_audit`（只追加、无通用写入口）。
# 与 SCHEDULING_TABLES 同一个理由不进 ALL_TABLES —— 它们由订阅 / 出站 / 审计的 repo
# 方法（db_core/wecom_subscriptions_repo.py、db_core/wecom_audit_repo.py）写入，
# 不该出现在 Admin 的通用业务表写入口。
# 但连接建立时**必须**给它们绑 TableView：``db.table(name)`` 只认已绑定的表，漏了
# 就是运行期「未知表」。
WECOM_SUBSCRIPTION_TABLES = (
    "wecom_push_subscriptions",
    "wecom_channel_groups",
    "wecom_channel_group_members",
    "wecom_push_outbox",
    "wecom_push_audit",
)

# 整个企微推送域（webhook 配置 / 任务 / 日志 + 订阅出站表）在 Admin 数据浏览器里
# **一律只读**：推送内容、订阅关系和发送记录都有专用页面与校验，通用表格编辑
# 不得绕过（2026-12-13 口径：整个推送域只读）。
WECOM_PUSH_TABLES = (
    "wecom_push_webhooks",
    "wecom_push_jobs",
    "wecom_push_logs",
) + WECOM_SUBSCRIPTION_TABLES

# 加班与补钟台账（迁移 0021 起，`.scratch/overtime-and-reminders/`）：员工申报的
# 一笔加班 / 补钟；每个月的计费底薪快照（迁移 0022，票 03）；以及工龄奖的变更留痕
# （迁移 0023，票 05）—— 最后一张是钱的台账，刻意不写进会被保留期清掉的 `logs` 表。
# 与 SCHEDULING_TABLES 同一个理由不进 ALL_TABLES —— 它们由
# `services/overtime/ledger.py`（OvertimeLedger）与 `services/identity/accounts.py`
# （工龄奖那一栏）写入，不该出现在 Admin 的通用业务表写入口；数据浏览器里只读列出
# （分组「人事」）。
OVERTIME_TABLES = (
    "overtime_entries",
    "overtime_salary_snapshots",
    "seniority_bonus_changes",
    # 补钟用存假抵扣（迁移 0042，ADR 0124）：员工 × 归月 × 抵扣天数一行，只记月度
    # 汇总、不追溯到具体补钟单。`OvertimeLedger` 写它，`services/attendance/store.py`
    # 与读者（净时长、存假扣减）读它。
    "overtime_leave_deductions",
)

# 考勤面的表（迁移 0026 起，`.scratch/考勤表导出/`）：
#
# * **法定节假日日历** `statutory_holidays` —— 超级管理员逐日标记「这天是法定节假日」
#   （日期唯一 + 名称），它是「法定节假日补休」（ADR 0113）的唯一依据，代码里没有写死的
#   年度表。写入只有 `services/holiday_calendar.py` 一个口（管理端「节假日日历」页）。
# * **月度考勤台账** `attendance_ledger`（迁移 0027，票 03）—— 员工 × 自然月一行：假期
#   期初余额、封账后的本月结余（存假）与四个手填列。封账写它的是票 04、手填列写它的是
#   票 05；票 03 只**读**上一月已封账的结余来算「上月存假」，当月只算不落库。
#
# 与 SCHEDULING_TABLES 同一个理由不进 ALL_TABLES —— 它们不该出现在 Admin 的通用业务表
# 写入口；数据浏览器里只读列出（分组「考勤」）。
ATTENDANCE_TABLES = ("statutory_holidays", "attendance_ledger")

# 日常损耗登记（迁移 0029，从 worktool2 那个小程序搬过来）：登记台账、现场照片的
# 元数据、每人的常用模板；外加迁移 0046 的更正留痕 `wastage_record_revisions`
# （每次改字段 / 撤回一条整行快照，只追加、没有单独的写入口）。与 SCHEDULING_TABLES
# 同一个理由不进 ALL_TABLES —— 四张表只有 `services/wastage/store.py`
# （WastageStore）一个写入口，不该出现在 Admin 的通用业务表写入口；数据浏览器里
# 只读列出（分组「损耗」），于是「这笔昨天怎么变了」在页面上查得到。
WASTAGE_TABLES = (
    "wastage_records",
    "wastage_images",
    "wastage_templates",
    "wastage_record_revisions",
)

# 员工餐采购（迁移 0053，ADR 0135，`.scratch/staff-meal/`）：当月每日菜单、一天一张的
# 采购单、单内菜品快照与采购条目。四张表只有 `services/staff_meal/store.py`
# （StaffMealStore）一个写入口，与 WASTAGE_TABLES 同一个理由不进 ALL_TABLES ——
# 不该出现在 Admin 的通用业务表写入口；数据浏览器里只读列出（分组「员工餐」）。
STAFF_MEAL_TABLES = (
    "staff_meal_menu_days",
    "staff_meal_orders",
    "staff_meal_order_dishes",
    "staff_meal_order_items",
)

# 厨房采购（迁移 0062，spec `.scratch/worktool2-import/spec.md`，ADR 0156/0157）：
# 供应商 / 分类 / 商品 / 岗位 / 盘点快照 / 日期标签 / 采购单与行 / 事件 / 改码审计。
# 与 STAFF_MEAL_TABLES 同一个理由不进 ALL_TABLES —— 业务写口只有
# `services/purchase/store.py`（历史导入脚本一次性直写），Admin 数据浏览器只读列出
# （分组「厨房采购」）。
PURCHASE_TABLES = (
    "purchase_suppliers",
    "purchase_categories",
    "purchase_products",
    "purchase_positions",
    "purchase_product_positions",
    "purchase_orders",
    "purchase_order_items",
    "purchase_stock_counts",
    "purchase_date_tags",
    "purchase_weekday_defaults",
    "purchase_order_events",
    "purchase_product_code_changes",
)

# 备货品分类（迁移 0076）：用户可见的「半成品 / 原料」与自定义分类。唯一写口是
# api/semi_rules.py 的 /prep-item-categories（内置分类不能改名/停用/删除），所以
# 不进 ALL_TABLES，避免 Admin 通用业务表写入绕过这些保护；数据浏览器只读列出。
PREP_CATEGORY_TABLES = ("prep_item_categories",)

# 菜品教学视频（迁移 0065，`.scratch/teaching-videos/`，ADR 0160 / 0161）：视频条目、
# 版本、观看会话。三张表只有 `services/teaching/` 一个写入口，与 RECIPE_TABLES 同一个
# 理由不进 ALL_TABLES —— 不该出现在 Admin 的通用业务表写入口；数据浏览器里只读列出
# （分组「教学视频」）。
TEACHING_TABLES = (
    "teaching_videos",
    "teaching_video_versions",
    "teaching_watch_sessions",
)

# 培训系统（迁移 0066，.scratch/training-system/，ADR 0162–0165）：员工岗位、课程
# 版本、章节、报名、进度、题库与考试、实操签核、设置。与 TEACHING_TABLES 同一个理由
# 不进 ALL_TABLES —— 唯一写口是 services/training/，Admin 数据浏览器只读列出
# （分组「培训」）。
TRAINING_TABLES = (
    "employee_stations",
    "training_courses",
    "training_course_versions",
    "training_course_stations",
    "training_chapters",
    "training_questions",
    "training_exams",
    "training_enrollments",
    "training_chapter_progress",
    "training_exam_assignments",
    "training_exam_tasks",
    "training_exam_attempts",
    "training_practical_submissions",
    "training_settings",
)

# Admin DataTable exposes these tables read-only; their owning feature pages
# remain the only supported write paths.
ADMIN_READ_ONLY_TABLES = (
    "dish_stations",
    # 客流小时行是采集侧派生的遥测数据（票 10）：没有人工修正的场景，后台只读。
    "dining_traffic",
    # 配置键由各专用页面校验后写入；通用表格编辑不得绕过（保留份数等会被改坏）。
    "app_settings",
    *AUTH_PHYSICAL_TABLES,
    *RECIPE_TABLES,
    *HYGIENE_TABLES,
    *SCHEDULING_TABLES,
    *WECOM_PUSH_TABLES,
    *OVERTIME_TABLES,
    *ATTENDANCE_TABLES,
    *WASTAGE_TABLES,
    *STAFF_MEAL_TABLES,
    *PURCHASE_TABLES,
    *TEACHING_TABLES,
    *TRAINING_TABLES,
    *PREP_CATEGORY_TABLES,
)

# 表按域分组的口径：Admin 数据浏览器与「备份 → 这个包里装了什么」共用同一份，
# 免得两处各列一遍然后漂移。
#
# 2026-10-26 重排：原来的「业务数据」一格装了三件不相干的事 —— 点餐数据、备货计划、
# 企微推送的历史表，还夹着 `app_settings`。16 张表挤在一个标题下，侧边栏滚两屏才
# 找到「企微推送」，而企微推送自己另有一格。现在按**业务域**拆开。
#
# `auth` 是逻辑表名（物理表是 AUTH_PHYSICAL_TABLES 那三张），不属于任何业务域；
# 「系统设置」收的是配置、登录凭据与运行日志入口 —— 它们都是「改这台机器」的事，
# 不是「看这天的生意」。`logs` 仍单独只读、不参与业务写入口。
TABLE_GROUPS = (
    ("dining", "点餐数据", (
        "orders",
        "tables",
        "stations",
        "dish_stations",
        "semi_finished_rules",
        "report_dishes",
    )),
    ("prep", "备货计划", (
        "prep_items",
        "prep_plan_days",
        "prep_plan_entries",
        "prep_plan_snapshots",
        "prep_plan_actuals",
        "prep_staff_station_picks",
        "prep_plan_context",
        "prep_plan_events",
        # 备货品分类（迁移 0076）：分类表与备货品同域，管理面只读列出，写入走
        # 备货品页的「分类管理」专用接口。
        *PREP_CATEGORY_TABLES,
        # 客流/翻台（迁移 0050，票 10）归这里而不是「点餐数据」：它是**派生的复盘
        # 解释信号**（在座人数 / 开台数 / 总桌数，一小时一行），唯一消费方是备货
        # 复盘页；点餐那一格放的是 POS 报上来的原始业务表（订单、桌台、档口）。
        "dining_traffic",
    )),
    ("recipe", "配方库", RECIPE_TABLES),
    ("teaching", "教学视频", TEACHING_TABLES),
    ("training", "培训", TRAINING_TABLES),
    ("hygiene", "卫生管理", HYGIENE_TABLES),
    ("scheduling", "排班", SCHEDULING_TABLES),
    ("wecom", "企微推送", WECOM_PUSH_TABLES),
    ("hr", "人事考勤", OVERTIME_TABLES + ATTENDANCE_TABLES),
    ("wastage", "损耗", WASTAGE_TABLES),
    ("staff_meal", "员工餐", STAFF_MEAL_TABLES),
    ("purchase", "厨房采购", PURCHASE_TABLES),
    ("config", "系统设置", ("app_settings",) + AUTH_PHYSICAL_TABLES + ("logs",)),
)

# 整库 pg_dump 里有、但不在任何业务分组里的系统表（备份清单要如实列出它们）。
SYSTEM_TABLES = ("tenants", "schema_migrations")
