#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""排班服务层（票 02）：配固定班次 → 展开 90 天 → 月历数得出来。

主缝 = 服务层 + 真库 + 注入时钟（见 `.scratch/scheduling/spec.md` 的「测试缝」）：
排班的窗口、相位、可补记窗口（票 14）都由**工作台日**（自然日 00:00 切，ADR 0125）决定，
所以时钟必须能拨。
"""

import ast
import asyncio
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from config import settings
from database import CHINA_TZ, DatabaseManager
from db_core.schema import ADMIN_READ_ONLY_TABLES, SCHEDULING_TABLES
from services.business_day import current_workbench_date
from services.hygiene.accounts import EmployeeAccounts
from services.identity.zones import ZoneDirectory
from services.scheduling.store import (
    EXPANSION_DAYS,
    HALF_REST_NEEDS_SHIFT,
    MAX_REQUEST_NOTE,
    SOURCE_RULE,
    SchedulingError,
    SchedulingStore,
)

PASSWORD = "password123"
REPO_ROOT = Path(__file__).resolve().parents[1]

# 2026-09-24 是周四；工作台日按自然日 00:00 切，10:00 当然就是 9/24。
TODAY = "2026-09-24"
LAST_DAY = "2026-12-22"  # 今天 + 89 天


class AdvancingClock:
    """一个会推进的假时钟：前 `early_reads` 次读数是切日**之前**的时刻，之后是之后的。

    00:00 是工作台日的切日点（`services/business_day.py`，ADR 0125）：同一个写请求里前几次
    读钟算出来的日子是 9/23、后面的变成 9/24 —— 正好复现「删的时候还是 9/23、铺的时候
    已经是 9/24」那个竞态（见 `test_a_write_request_reads_the_clock_once_across_the_cut`）。
    """

    def __init__(self, early: datetime, late: datetime, early_reads: int = 3):
        self.early = early
        self.late = late
        self.early_reads = early_reads
        self.reads = 0

    def __call__(self) -> datetime:
        self.reads += 1
        return self.early if self.reads <= self.early_reads else self.late


class SchedulingStoreTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._old_database_dir = settings.DATABASE_DIR
        self._tmpdir = tempfile.TemporaryDirectory()
        settings.DATABASE_DIR = self._tmpdir.name
        self.db = DatabaseManager()
        await self.db.connect()
        self.fixed_now = datetime(2026, 9, 24, 10, 0, tzinfo=CHINA_TZ)
        self.accounts = EmployeeAccounts(self.db, now=lambda: self.fixed_now)
        self.store = SchedulingStore(self.db, now=lambda: self.fixed_now)
        # 迁移里那两条默认班次在每个用例前被 TRUNCATE 掉了（见 conftest），
        # 所以这里走一次启动期的那段维护。
        await self.store.prepare()

    async def asyncTearDown(self):
        await self.db.close()
        settings.DATABASE_DIR = self._old_database_dir
        self._tmpdir.cleanup()

    async def _employee(self, phone="13800138000", name="张三"):
        employee = await self.accounts.register(phone, PASSWORD, name)
        await self.accounts.approve(employee["id"])
        return employee

    async def _shift_id(self, name):
        for shift in await self.store.list_shifts():
            if shift["name"] == name:
                return shift["id"]
        raise AssertionError(f"没有班次 {name}")

    async def _raw_rule(self, employee_id, cycle, anchor_date=TODAY):
        """手工 SQL 写一条规则（票面的「人工 SQL 写坏 cycle / anchor_date」就是这个来源）。

        不走 `set_rule`：那一道闸会把脏数据挡在外面，而缺陷 1 说的正是绕过闸之后写进去的
        那一行 —— 以前它能让全店的月历、当天、待办和名单一起 400。
        """
        stamp = self.fixed_now.isoformat()
        await self.db._conn.execute(
            """INSERT INTO scheduling_rules (employee_id, cycle, anchor_date, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?)""",
            (employee_id, cycle, anchor_date, stamp, stamp),
        )
        await self.db._conn.commit()

    async def _rows(self, employee_id):
        cur = await self.db._conn.execute(
            """SELECT business_date, shift_id, source FROM staff_assignments
               WHERE employee_id = ? ORDER BY business_date ASC""",
            (employee_id,),
        )
        return [dict(row) for row in await cur.fetchall()]

    async def _zone(self, name="案板", *, day_shift=1, night_shift=1):
        """建一个工作区。表是卫生那条线建的（`hygiene_zones`），这里只当数据用 ——
        排班读它要走公共层的 `ZoneDirectory`，测试里也不假装是排班自己的表。

        `day_shift` / `night_shift` 是这个区跑不跑白班 / 夜班档（卫生建区时勾的两个开关），
        排班做「要顶的档」要读它们（见 `ZoneDirectory.list_zones`）。
        """
        now = self.fixed_now.isoformat()
        cur = await self.db._conn.execute(
            """INSERT INTO hygiene_zones (name, day_shift, night_shift, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?)""",
            (name, day_shift, night_shift, now, now),
        )
        await self.db._conn.commit()
        return int(cur.lastrowid)

    async def _zone_ids(self, employee_id):
        cur = await self.db._conn.execute(
            "SELECT business_date, zone_id FROM staff_assignments WHERE employee_id = ?",
            (employee_id,),
        )
        return {dict(row)["business_date"]: dict(row)["zone_id"] for row in await cur.fetchall()}

    async def _full_rows(self, employee_id):
        """整行快照（`business_date → 全字段`）：用来证明「过去一个字都没动」。

        `id` 也在里面：删掉再插一行、字段看着一样时，换过行这件事只有它记得
        （时钟是注入的固定值，`created_at`/`updated_at` 分不出来）。
        """
        cur = await self.db._conn.execute(
            """SELECT id, business_date, shift_id, zone_id, source, created_at, updated_at
               FROM staff_assignments WHERE employee_id = ?""",
            (employee_id,),
        )
        return {dict(row)["business_date"]: dict(row) for row in await cur.fetchall()}

    async def _half_rest(self, employee_id):
        """某人每天的「休半天」标志（`{营业日: 0/1}`）—— 票 07 只读它、不解释它。"""
        cur = await self.db._conn.execute(
            """SELECT business_date, half_rest FROM staff_assignments
               WHERE employee_id = ?""",
            (employee_id,),
        )
        return {dict(row)["business_date"]: dict(row)["half_rest"] for row in await cur.fetchall()}

    async def _requests(self):
        """申请表的整表快照：排序固定，方便整体比对（新用例大多只落一条）。"""
        cur = await self.db._conn.execute(
            """SELECT id, employee_id, kind, start_date, end_date, status, note, decided_at
               FROM scheduling_requests ORDER BY id ASC""",
        )
        return [dict(row) for row in await cur.fetchall()]

    async def _overrides(self):
        """覆盖表的整表快照：`kind` 是「手改 / 请假」的判据（票 08 用它分辨不是「休」）。"""
        cur = await self.db._conn.execute(
            """SELECT employee_id, business_date, shift_id, zone_id, kind
               FROM scheduling_overrides ORDER BY employee_id ASC, business_date ASC""",
        )
        return [dict(row) for row in await cur.fetchall()]

    async def _overrides_with_voided(self):
        """覆盖表连 `voided`（0040）一起的快照。

        单独一条而不是往 `_overrides()` 里加列：那份快照是票 07/08 定下的形状，票 08 的
        用例整字典比对，加一列会让那些断言跟着变红。
        """
        cur = await self.db._conn.execute(
            """SELECT employee_id, business_date, shift_id, zone_id, kind, voided
               FROM scheduling_overrides ORDER BY employee_id ASC, business_date ASC""",
        )
        return [dict(row) for row in await cur.fetchall()]

    async def _peer_of(self, request_id):
        """某条申请「想跟谁换」（0009 加的那一列）。

        单独一条查询而不是塞进 `_requests()`：那份快照是票 08 定下的形状，两边一起改会
        让票 08 的用例跟着变红（它们整字典比对）。
        """
        cur = await self.db._conn.execute(
            "SELECT peer_employee_id FROM scheduling_requests WHERE id = ?", (request_id,)
        )
        row = await cur.fetchone()
        return None if row is None else dict(row)["peer_employee_id"]

    async def _day_shift(self, employee_id, business_date=TODAY):
        """某人某天那一行的班次：没有那一行就是 `None`（那天还没排到他）。"""
        cur = await self.db._conn.execute(
            """SELECT shift_id FROM staff_assignments
               WHERE employee_id = ? AND business_date = ?""",
            (int(employee_id), business_date),
        )
        row = await cur.fetchone()
        return None if row is None else dict(row)["shift_id"]

    # ── 验收 1：配「固定白班」，从今天起每天都算进白班 ──────────────────

    async def test_fixed_day_shift_covers_every_day_from_today(self):
        employee = await self._employee()
        day = await self._shift_id("白班")

        await self.store.set_rule(employee["id"], [day])

        rows = await self._rows(employee["id"])
        self.assertEqual(len(rows), EXPANSION_DAYS)
        self.assertEqual(rows[0]["business_date"], TODAY)
        self.assertEqual(rows[-1]["business_date"], LAST_DAY)
        self.assertEqual({row["shift_id"] for row in rows}, {day})
        self.assertEqual({row["source"] for row in rows}, {"rule"})

    async def test_cycle_phase_follows_anchor_date(self):
        """周期的相位由起点算：「白夜」两天一轮、起点是昨天 → 今天上夜班。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        night = await self._shift_id("夜班")

        await self.store.set_rule(employee["id"], [day, night], anchor_date="2026-09-23")

        rows = await self._rows(employee["id"])
        self.assertEqual(rows[0]["shift_id"], night)  # 9/24
        self.assertEqual(rows[1]["shift_id"], day)  # 9/25

    async def test_rest_day_is_written_as_no_shift(self):
        """周期里的「休」就是那天不排班：行还在（那天这个人归排班管），班次为空。"""
        employee = await self._employee()
        day = await self._shift_id("白班")

        await self.store.set_rule(employee["id"], [day, None])

        rows = await self._rows(employee["id"])
        self.assertEqual(rows[0]["shift_id"], day)
        self.assertIsNone(rows[1]["shift_id"])

        detail = await self.store.day_detail("2026-09-25")
        self.assertEqual(detail["total"], 0)
        self.assertEqual(detail["off_count"], 1)

    # ── 票 04：轮转周期「白白白夜夜休休」────────────────────────────────

    async def test_seven_day_cycle_wraps_on_the_eighth_day(self):
        """第 8 天回到周期第 1 格；再往后每一轮都对得齐（错位最容易在这儿露出来）。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        night = await self._shift_id("夜班")
        cycle = [day, day, day, night, night, None, None]

        await self.store.set_rule(employee["id"], cycle)

        rows = await self._rows(employee["id"])
        self.assertEqual([row["shift_id"] for row in rows[:7]], cycle)
        self.assertEqual(rows[7]["shift_id"], day)  # 第 8 天 = 周期第 1 格
        self.assertEqual([row["shift_id"] for row in rows[7:14]], cycle)

    async def test_rest_day_disappears_from_every_shift_count(self):
        """周期里的「休」：那天不进任何班次的人数，只进 `off_count`。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        night = await self._shift_id("夜班")

        await self.store.set_rule(employee["id"], [day, None, night])

        calendar = await self.store.month_calendar("2026-09")
        days = {item["business_date"]: item for item in calendar["days"]}
        self.assertEqual(days["2026-09-25"]["counts"].get(str(day), 0), 0)
        self.assertEqual(days["2026-09-25"]["counts"].get(str(night), 0), 0)
        self.assertEqual(days["2026-09-26"]["counts"][str(night)], 1)

        detail = await self.store.day_detail("2026-09-25")
        self.assertEqual(detail["total"], 0)
        self.assertEqual(detail["off_count"], 1)
        self.assertEqual([group for group in detail["groups"] if group["count"]], [])

    async def test_cycle_of_one_is_the_same_rule_as_the_fixed_shift(self):
        """长度 1 的周期就是「固定某个班」：老写法（`cycle: [shift]`）不用改数据。"""
        employee = await self._employee()
        day = await self._shift_id("白班")

        await self.store.set_rule(employee["id"], [day])

        rows = await self._rows(employee["id"])
        self.assertEqual(len(rows), EXPANSION_DAYS)
        self.assertEqual({row["shift_id"] for row in rows}, {day})
        rules = await self.store.list_rules()
        self.assertEqual(rules[employee["id"]]["cycle"], [day])
        self.assertEqual(rules[employee["id"]]["anchor_date"], TODAY)  # 不传起点 = 今天

    async def test_dirty_anchor_date_skips_that_person_instead_of_the_whole_store(self):
        """人工 SQL 把起点写成垃圾：那个人被跳过，名单里标成「读不出来」。

        起点是**算相位时**才算的（`_rule_anchor`），所以 `list_rules()` 照旧把它原样带
        出来、不在这里抛；会被全店读到的两条路 —— `expand()`（`/calendar`、`/day` 的
        第一步）与 `roster_with_rules()`（`/roster`，唯一能重配周期的入口）—— 都不许
        跟着 400。
        """
        employee = await self._employee()
        day = await self._shift_id("白班")
        await self.store.set_rule(employee["id"], [day])
        await self.db._conn.execute(
            "UPDATE scheduling_rules SET anchor_date = ? WHERE employee_id = ?",
            ("昨天", employee["id"]),
        )
        await self.db._conn.commit()

        # 内部读拿得到那一行（`cycle` 是好的、`anchor_date` 原样带出来）—— 它一被算就报错。
        self.assertEqual(
            (await self.store.list_rules())[employee["id"]]["anchor_date"], "昨天"
        )

        # 展开跳过这个人：把已经铺好的行清掉再展开，一行都不写（不是照脏起点硬铺）。
        await self.db._conn.execute("DELETE FROM staff_assignments")
        await self.db._conn.commit()
        self.assertEqual(await self.store.expand(), 0)
        self.assertEqual(await self._rows(employee["id"]), [])

        roster = await self.store.roster_with_rules()
        rule = {item["id"]: item for item in roster["employees"]}[employee["id"]]["rule"]
        self.assertEqual(rule, {"cycle": None, "anchor_date": None, "invalid": True})

    # ── 缺陷 1：一条脏规则不该打死全店（人工 SQL 会碰 `scheduling_rules`）────

    async def test_a_broken_cycle_does_not_stop_the_rest_of_the_store(self):
        """某人的 `cycle` 是非法 JSON：别人照常铺，月历与名单都出得来。

        `/calendar` 与 `/day` 都是 `expand()` + 读，`/inbox` 也先 `expand()`；名单面板
        （`roster_with_rules()`）是唯一能重配周期的入口，它跟着 400 就等于店长自锁 ——
        只能进库改。所以坏规则要**显示出来**，不是抛错。
        """
        broken = await self._employee("13800138000", "张三")
        healthy = await self._employee("13800138001", "李四")
        day = await self._shift_id("白班")
        await self.store.set_rule(healthy["id"], [day])
        await self._raw_rule(broken["id"], "白班/夜班")  # 人工 SQL：cycle 根本不是 JSON

        # 清掉李四已经铺好的行：接下来这次展开该把他的 90 天补齐，而张三那条坏规则
        # 一行都不写（跳过）—— 于是「写了几行」这个数就说明了别人没被连坐。
        await self.db._conn.execute("DELETE FROM staff_assignments")
        await self.db._conn.commit()
        written = await self.store.expand()  # `/calendar`、`/day`、`/inbox` 的第一步
        calendar = await self.store.month_calendar("2026-09")

        # 别人那天照常排出来：只铺了李四那 90 天，张三一行都没有（被跳过）。
        self.assertEqual(written, EXPANSION_DAYS)
        self.assertEqual(len(await self._rows(healthy["id"])), EXPANSION_DAYS)
        self.assertEqual(await self._rows(broken["id"]), [])
        cells = {item["business_date"]: item for item in calendar["days"]}
        self.assertEqual(cells[TODAY]["counts"][str(day)], 1)
        self.assertEqual(cells[TODAY]["total"], 1)

        # 名单：坏规则显示出来，好规则一个字没变（前端 `ruleLabel` 照这个形状渲染）。
        roster = await self.store.roster_with_rules()
        by_id = {item["id"]: item for item in roster["employees"]}
        self.assertEqual(
            by_id[broken["id"]]["rule"],
            {"cycle": None, "anchor_date": None, "invalid": True},
        )
        self.assertEqual(by_id[healthy["id"]]["rule"], {"cycle": [day], "anchor_date": TODAY})

        # 内部读的口径一个字没改：`list_rules()` 遇到读不出来的 `cycle` 照旧抛
        # （要降级的是调用方，见那个 docstring）。
        with self.assertRaises(SchedulingError) as caught:
            await self.store.list_rules()
        self.assertEqual(caught.exception.code, "invalid_cycle")

        # `/inbox` 那条路也走得通：坏规则的人算「配过规则」，不进「还没配规则」名单。
        inbox = await self.store.inbox()
        self.assertEqual(inbox["requests"], [])
        self.assertEqual([item["id"] for item in inbox["without_rule"]], [])

    async def test_a_cycle_pointing_at_a_missing_shift_writes_no_ghost_rows(self):
        """周期里引用一个不存在的班次：跳过这个人，也不铺 90 行指向幽灵班次的行。

        `unknown_shift_in_cycle` 本来只在 `set_rule` 那道闸上（票 04），手工 SQL 绕得过去；
        照那种规则展开，结果行的 `shift_id` 指向一个查不到的班次 —— 月历会多出一列
        没有名字的计数，清理还得进库。
        """
        broken = await self._employee("13800138000", "张三")
        healthy = await self._employee("13800138001", "李四")
        day = await self._shift_id("白班")
        await self.store.set_rule(healthy["id"], [day])
        await self._raw_rule(broken["id"], "[9999]")

        # 同上：清掉李四的行，让这次展开真的写一遍。
        await self.db._conn.execute("DELETE FROM staff_assignments")
        await self.db._conn.commit()
        written = await self.store.expand()

        self.assertEqual(written, EXPANSION_DAYS)
        self.assertEqual(len(await self._rows(healthy["id"])), EXPANSION_DAYS)
        self.assertEqual(await self._rows(broken["id"]), [])
        cells = {
            item["business_date"]: item
            for item in (await self.store.month_calendar("2026-09"))["days"]
        }
        self.assertEqual(cells[TODAY]["counts"][str(day)], 1)
        self.assertNotIn("9999", cells[TODAY]["counts"])  # 没有那一列幽灵班次
        self.assertEqual(cells[TODAY]["total"], 1)

        roster = await self.store.roster_with_rules()
        by_id = {item["id"]: item for item in roster["employees"]}
        self.assertEqual(
            by_id[broken["id"]]["rule"],
            {"cycle": None, "anchor_date": None, "invalid": True},
        )

    async def test_unknown_shift_in_a_cycle_says_which_slot(self):
        """周期里引用了不存在的班次：错误要说清是第几格（规则页照着这句话报错）。"""
        employee = await self._employee()
        day = await self._shift_id("白班")

        with self.assertRaises(SchedulingError) as caught:
            await self.store.set_rule(employee["id"], [day, 999999, day])

        self.assertEqual(caught.exception.code, "unknown_shift_in_cycle")
        self.assertEqual(caught.exception.args[0], "2")
        self.assertEqual(await self._rows(employee["id"]), [])  # 半个周期都不落库

    # ── 验收 2：月历每格显示当天白班、夜班各几人 ────────────────────────

    async def test_month_calendar_counts_per_shift(self):
        first = await self._employee("13800138000", "张三")
        second = await self._employee("13800138001", "李四")
        day = await self._shift_id("白班")
        night = await self._shift_id("夜班")
        await self.store.set_rule(first["id"], [day])
        await self.store.set_rule(second["id"], [night])

        calendar = await self.store.month_calendar("2026-09")

        self.assertEqual(calendar["month"], "2026-09")
        self.assertEqual(calendar["first_date"], "2026-09-01")
        self.assertEqual(calendar["lead"], 1)  # 2026-09-01 是周二，表头周一开头 → 空 1 格
        self.assertEqual(len(calendar["days"]), 30)
        self.assertEqual(calendar["today"], TODAY)
        self.assertEqual(calendar["window_end"], LAST_DAY)
        by_date = {day_["business_date"]: day_ for day_ in calendar["days"]}
        today_cell = by_date[TODAY]
        self.assertTrue(today_cell["is_today"])
        self.assertEqual(today_cell["counts"][str(day)], 1)
        self.assertEqual(today_cell["counts"][str(night)], 1)
        self.assertEqual(today_cell["total"], 2)
        # 排班从今天开始，昨天那格没人。
        self.assertEqual(by_date["2026-09-23"]["total"], 0)

    async def test_day_detail_lists_names_per_shift(self):
        first = await self._employee("13800138000", "张三")
        day = await self._shift_id("白班")
        await self.store.set_rule(first["id"], [day])

        detail = await self.store.day_detail(TODAY)

        self.assertEqual(detail["total"], 1)
        group = [item for item in detail["groups"] if item["shift"]["name"] == "白班"][0]
        self.assertEqual([person["name"] for person in group["people"]], ["张三"])
        # 没配区的人照样出现在名单里，只是区是空的（票 03 的验收项）。
        self.assertIsNone(group["people"][0]["zone"])

    # ── 票 05：员工自己的「今天」 ────────────────────────────────────────

    async def test_my_days_carries_today_shift_and_zone(self):
        """验收 2/3/5：员工看到的那一行跟店长配的是同一件事，日期是营业日。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        zone = await self._zone("案板")
        await self.store.set_zone_default(employee["id"], day, zone)
        await self.store.set_rule(employee["id"], [day])

        mine = await self.store.my_days(employee["id"])

        self.assertEqual(mine["today"], TODAY)
        self.assertEqual(
            [item["business_date"] for item in mine["days"]],
            ["2026-09-24", "2026-09-25", "2026-09-26", "2026-09-27"],
        )
        self.assertEqual(
            [
                (item["is_today"], item["scheduled"], item["shift_name"], item["zone_name"])
                for item in mine["days"]
            ],
            [(True, True, "白班", "案板")] + [(False, True, "白班", "案板")] * 3,
        )

    async def test_my_days_distinguishes_a_rest_day_from_no_roster(self):
        """休和「还没排」不是一回事：休那天有行（`scheduled`）但没有班次。"""
        employee = await self._employee()
        idle = await self._employee("13800138001", "李四")
        day = await self._shift_id("白班")
        await self.store.set_rule(employee["id"], [day, None])

        days = (await self.store.my_days(employee["id"]))["days"]
        self.assertEqual([item["scheduled"] for item in days], [True] * 4)
        self.assertEqual(
            [item["shift_name"] for item in days], ["白班", None, "白班", None]
        )

        # 一条规则都没配的人：四天都在，只是都还没排 —— 不是报错，也不是空列表。
        empty = (await self.store.my_days(idle["id"]))["days"]
        self.assertEqual([item["scheduled"] for item in empty], [False] * 4)
        self.assertEqual([item["shift_name"] for item in empty], [None] * 4)
        self.assertEqual([item["business_date"] for item in empty], [
            "2026-09-24", "2026-09-25", "2026-09-26", "2026-09-27",
        ])

    async def test_my_days_fills_the_window_for_this_person_only(self):
        """员工页自己会补齐：店长配完规则、月历还没人打开过，这一眼也得是对的。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        await self.store.set_rule(employee["id"], [day])
        await self.db._conn.execute(
            "DELETE FROM staff_assignments WHERE employee_id = ?", (employee["id"],)
        )
        await self.db._conn.commit()
        self.assertEqual(await self._rows(employee["id"]), [])

        days = (await self.store.my_days(employee["id"]))["days"]

        self.assertEqual(days[0]["shift_name"], "白班")
        # 只铺这一人：窗口 90 天，不是「今天 + 4 天」那几行。
        self.assertEqual(len(await self._rows(employee["id"])), EXPANSION_DAYS)

    async def test_my_days_reads_back_a_changed_zone_default(self):
        """验收 2 的另一半：店长换了默认工作区，员工这一眼跟着变（不是只在月历里变）。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        board = await self._zone("案板")
        steamer = await self._zone("蒸柜")
        await self.store.set_zone_default(employee["id"], day, board)
        await self.store.set_rule(employee["id"], [day])
        self.assertEqual(
            (await self.store.my_days(employee["id"]))["days"][0]["zone_name"], "案板"
        )

        await self.store.set_zone_default(employee["id"], day, steamer)

        self.assertEqual(
            (await self.store.my_days(employee["id"]))["days"][0]["zone_name"], "蒸柜"
        )

    async def test_my_days_gives_no_name_when_the_shift_row_is_gone(self):
        """班次/工作区被硬删（票 11 与卫生那边管这两张表）不该冒 500：
        行还在、名字取不到就给 None，页面自己翻成「班次已调整」——不许假装那天是休。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        zone = await self._zone("案板")
        await self.store.set_zone_default(employee["id"], day, zone)
        await self.store.set_rule(employee["id"], [day])
        await self.store.my_days(employee["id"])  # 先把行铺出来

        await self.db._conn.execute("DELETE FROM hygiene_zones WHERE id = ?", (zone,))
        await self.db._conn.commit()
        no_zone = (await self.store.my_days(employee["id"]))["days"][0]
        self.assertTrue(no_zone["scheduled"])
        self.assertEqual(no_zone["shift_name"], "白班")
        self.assertIsNone(no_zone["zone_name"])

        await self.db._conn.execute("DELETE FROM staff_shifts WHERE id = ?", (day,))
        await self.db._conn.commit()
        no_shift = (await self.store.my_days(employee["id"]))["days"][0]
        self.assertTrue(no_shift["scheduled"])
        self.assertIsNone(no_shift["shift_name"])

    # ── 票 06：员工自己的整月 ──────────────────────────────────────────

    async def test_my_month_covers_every_day_of_that_month(self):
        """验收 1/2/5：一个月一天一格，休的那天一眼能分辨（`scheduled` 真、班名空）。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        night = await self._shift_id("夜班")
        await self.store.set_rule(employee["id"], [day, night, None])

        month = await self.store.my_month(employee["id"], "2026-09")

        self.assertEqual(month["month"], "2026-09")
        self.assertEqual(month["today"], TODAY)
        self.assertEqual([item["day"] for item in month["days"]], list(range(1, 31)))
        self.assertEqual(month["days"][0]["business_date"], "2026-09-01")
        # 9/1 是周二：表头周一开头，第一格前空一格。
        self.assertEqual(month["lead"], 1)
        # 相位：配规则那天（营业日 9/24）是 cycle[0]（白班），9/25 夜班，9/26 休……
        today_index = [item["day"] for item in month["days"]].index(24)
        self.assertEqual(
            [(item["scheduled"], item["shift_name"]) for item in month["days"][today_index : today_index + 4]],
            [(True, "白班"), (True, "夜班"), (True, None), (True, "白班")],
        )
        today_row = [item for item in month["days"] if item["is_today"]]
        self.assertEqual(len(today_row), 1)
        self.assertEqual(today_row[0]["business_date"], TODAY)
        # 本月已经过去的日子：这一台是新装机（规则刚配），过去那些天没有结果行 ——
        # 展开只往今天以后铺，不回头补（见 `test_my_month_past_days_show_what_was_written`）。
        self.assertEqual(
            [item["scheduled"] for item in month["days"][:today_index]], [False] * today_index
        )

    async def test_my_month_defaults_to_this_workbench_month(self):
        """不填月份就是本工作台月（自然日所在那个月，和店长看到的是同一个月）。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        await self.store.set_rule(employee["id"], [day])

        month = await self.store.my_month(employee["id"])

        self.assertEqual(month["month"], TODAY[:7])
        self.assertEqual([item["day"] for item in month["days"]], list(range(1, 31)))

    async def test_my_month_shows_no_shift_not_an_error_for_a_ruleless_person(self):
        """一条规则都没配的人：整月都在，全是「还没排」（`scheduled` 假），不报错。"""
        idle = await self._employee("13800138001", "李四")

        month = await self.store.my_month(idle["id"], "2026-09")

        self.assertEqual(len(month["days"]), 30)
        self.assertEqual([item["scheduled"] for item in month["days"]], [False] * 30)
        self.assertEqual([item["shift_name"] for item in month["days"]], [None] * 30)

    async def test_my_month_is_this_person_only(self):
        """验收 4：同一段日子，两个人的格子各是各的。"""
        first = await self._employee()
        second = await self._employee("13800138001", "李四")
        day = await self._shift_id("白班")
        night = await self._shift_id("夜班")
        await self.store.set_rule(first["id"], [day])
        await self.store.set_rule(second["id"], [night])

        mine = await self.store.my_month(first["id"], "2026-09")
        theirs = await self.store.my_month(second["id"], "2026-09")

        # 只看有结果行的那几天（本月过去的日子是空的，见上一个用例的说明）。
        self.assertEqual(
            {item["shift_name"] for item in mine["days"] if item["scheduled"]}, {"白班"}
        )
        self.assertEqual(
            {item["shift_name"] for item in theirs["days"] if item["scheduled"]}, {"夜班"}
        )

    async def test_my_month_past_days_show_what_was_written(self):
        """翻到过去的月份：只显示已经铺过的日子（展开不回头补），不报错。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        await self.store.set_rule(employee["id"], [day])

        past = await self.store.my_month(employee["id"], "2026-08")

        self.assertEqual(past["month"], "2026-08")
        self.assertEqual(len(past["days"]), 31)
        self.assertEqual([item["scheduled"] for item in past["days"]], [False] * 31)

    async def test_my_month_rejects_a_bad_month(self):
        """月份写错是输入错误（`invalid_month`），不是 500。"""
        employee = await self._employee()
        for bad in ("2026-9", "2026-13", "九月", "", "2026/09"):
            with self.subTest(month=bad):
                with self.assertRaises(SchedulingError) as ctx:
                    await self.store.my_month(employee["id"], bad)
                self.assertEqual(ctx.exception.code, "invalid_month")

    async def test_my_month_after_the_window_is_all_unscheduled(self):
        """窗口（今天 + 90 天）之外的月份整月都是「还没排」，不是「休」。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        await self.store.set_rule(employee["id"], [day])

        window_end = (await self.store.my_month(employee["id"], "2026-09"))["window_end"]
        self.assertEqual(window_end, LAST_DAY)  # 今天 + 89 天
        far = await self.store.my_month(employee["id"], "2027-01")
        self.assertEqual([item["scheduled"] for item in far["days"]], [False] * 31)

    async def test_my_month_gives_no_name_when_the_shift_row_is_gone(self):
        """班次被硬删（票 11 管那张表）：行还在、名字给 None，不 500。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        await self.store.set_rule(employee["id"], [day])
        await self.store.my_month(employee["id"], "2026-09")  # 先把行铺出来

        await self.db._conn.execute("DELETE FROM staff_shifts WHERE id = ?", (day,))
        await self.db._conn.commit()
        row = (await self.store.my_month(employee["id"], "2026-09"))["days"][23]

        self.assertEqual(row["business_date"], TODAY)
        self.assertTrue(row["scheduled"])
        self.assertIsNone(row["shift_name"])

    # ── 票 13：员工月历上的全店视角（谁在班 / 在哪个区 / 谁休假） ────────

    async def test_my_month_counts_the_whole_store_but_still_shows_only_my_shift(self):
        """验收 1：格子多一个「那天全店几个人上班」，我的班别一个字不变。

        人数与「我的班」是两个字段、两条查询（票 13 的口径）：别人上什么班不进这条响应，
        员工在月历上看到的是「今天店里 3 个人」而不是同事的班次名。
        """
        first = await self._employee()
        second = await self._employee("13800138001", "李四")
        rester = await self._employee("13800138002", "王五")
        day = await self._shift_id("白班")
        night = await self._shift_id("夜班")
        await self.store.set_rule(first["id"], [day])
        await self.store.set_rule(second["id"], [night])
        # 王五：9/24 上班、9/25 休 —— 「休的人不算上班人数」靠他这一行说话。
        await self.store.set_rule(rester["id"], [day, None])

        month = await self.store.my_month(first["id"], "2026-09")
        by_date = {item["business_date"]: item for item in month["days"]}

        self.assertEqual(by_date["2026-09-24"]["staff_count"], 3)
        self.assertEqual(by_date["2026-09-25"]["staff_count"], 2)
        # 三人的班次名里只有一个「白班」是我自己的；「夜班」（李四的）一个字都不进来。
        self.assertEqual(by_date["2026-09-24"]["shift_name"], "白班")
        self.assertNotIn("夜班", {item["shift_name"] for item in month["days"]})
        # 本月过去的日子没有结果行（新装机）：人数 0 是「还没有行」，不是「那天没人上班」。
        self.assertEqual(by_date["2026-09-23"]["staff_count"], 0)

    async def test_my_month_carries_my_zone_even_though_the_grid_does_not_write_it(self):
        """验收 2 的另一半：我那天的工作区随月历下来（格子不写，点开的名单里写）。"""
        first = await self._employee()
        second = await self._employee("13800138001", "李四")
        day = await self._shift_id("白班")
        night = await self._shift_id("夜班")
        await self.store.set_zone_default(first["id"], day, await self._zone("案板"))
        await self.store.set_zone_default(second["id"], night, await self._zone("蒸柜"))
        await self.store.set_rule(first["id"], [day])
        await self.store.set_rule(second["id"], [night])

        mine = await self.store.my_month(first["id"], "2026-09")
        by_date = {item["business_date"]: item for item in mine["days"]}

        self.assertEqual(by_date[TODAY]["zone_name"], "案板")
        # 别人的区不混进来：我这一份里只有我那一个区名。
        self.assertEqual(
            {item["zone_name"] for item in mine["days"] if item["scheduled"]}, {"案板"}
        )

    async def test_my_day_lists_the_whole_store_with_zones_and_leave(self):
        """验收 2/3：点开某一天，各班是谁、在哪个区，谁休、谁请假（假与休分开）。"""
        first = await self._employee()
        second = await self._employee("13800138001", "李四")
        rester = await self._employee("13800138002", "王五")
        leaver = await self._employee("13800138003", "赵六")
        day = await self._shift_id("白班")
        night = await self._shift_id("夜班")
        await self.store.set_zone_default(first["id"], day, await self._zone("案板"))
        await self.store.set_zone_default(second["id"], night, await self._zone("蒸柜"))
        for person in (first, second, rester, leaver):
            await self.store.set_rule(person["id"], [day])
        # 李四 9/25 上夜班（换一条规则把相位挪开），王五 9/25 休。
        await self.store.set_rule(second["id"], [night, night])
        await self.store.set_rule(rester["id"], [day, None])
        # 赵六 9/25 请了假：申请 → 店长批 → 那天写成覆盖（票 08 的老链路）。
        request = await self.store.submit_leave(leaver["id"], "2026-09-25")
        await self.store.approve_request(request["id"])

        detail = await self.store.my_day("2026-09-25")

        self.assertEqual(detail["business_date"], "2026-09-25")
        self.assertEqual(detail["today"], TODAY)
        # 上班的两个人：张三在案板、李四在蒸柜 —— 名字与区名都从结果行读。
        self.assertEqual(
            [
                (group["shift_name"], group["count"], [p["name"] for p in group["people"]])
                for group in detail["groups"]
            ],
            [("白班", 1, ["张三"]), ("夜班", 1, ["李四"])],
        )
        self.assertEqual(detail["groups"][0]["people"][0]["zone"], "案板")
        self.assertEqual(detail["groups"][1]["people"][0]["zone"], "蒸柜")
        self.assertEqual(detail["total"], 2)
        # 不上班的两个：王五是排班给的休（leave 假），赵六是批过的假（leave 真）。
        self.assertEqual(detail["off_count"], 2)
        self.assertEqual(
            {p["name"]: p["leave"] for p in detail["off_people"]},
            {"王五": False, "赵六": True},
        )

    async def test_my_day_leaves_out_the_manager_only_fields(self):
        """员工面只留姓名 / 班次 / 工作区 / 假或不假：店长那几个字段不出去。

        `zone_id`（拿 id 去改配置）、`overridden`（这天谁被临时调走 —— 管理信息）、
        `undoable`（能不能撤覆盖 —— 店长的动作）都在 `day_detail` 里，员工这一条不给。
        逐键比对，不是「看一眼觉得没给」。
        """
        employee = await self._employee()
        day = await self._shift_id("白班")
        await self.store.set_zone_default(employee["id"], day, await self._zone("案板"))
        await self.store.set_rule(employee["id"], [day])
        await self.store.day_detail(TODAY)  # 店长那版照旧有那些字段（对照组）

        detail = await self.store.my_day(TODAY)

        # `next_day_locked` / `leave_lead_days` 是 2026-10-29 的申请规矩（22:00 之后次日
        # 提不了、2 天以上的假提前 7 天）：它们是「现在几点」这种状态，不是店长的管理字段。
        self.assertEqual(
            set(detail),
            {
                "business_date", "today", "groups", "total", "off_count", "off_people",
                "next_day_locked", "leave_lead_days",
            },
        )
        for group in detail["groups"]:
            self.assertEqual(set(group), {"shift_id", "shift_name", "count", "people"})
            for person in group["people"]:
                self.assertEqual(set(person), {"id", "name", "zone"})
        for person in detail["off_people"]:
            self.assertEqual(set(person), {"id", "name", "leave"})

    async def test_my_day_skips_empty_shifts_and_rejects_a_bad_date(self):
        """那天没人上的班次不占一行（员工看的是名单，不是「这个班今天没人」）；坏日期 400。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        await self.store.set_rule(employee["id"], [day])

        detail = await self.store.my_day(TODAY)

        self.assertEqual([group["shift_name"] for group in detail["groups"]], ["白班"])
        # 窗口外/没铺过的日子：也是空名单，不报错（跟月历同一个说法）。
        far = await self.store.my_day("2026-09-23")
        self.assertEqual((far["groups"], far["total"], far["off_count"]), ([], 0, 0))

        for bad in ("2026-9-24", "九月", "", "2026/09/24"):
            with self.subTest(date=bad):
                with self.assertRaises(SchedulingError) as ctx:
                    await self.store.my_day(bad)
                self.assertEqual(ctx.exception.code, "invalid_business_date")

    # ── 票 A：「员工 × 周」矩阵 ────────────────────────────────────────

    async def test_week_grid_normalizes_to_monday_and_covers_seven_days(self):
        """验收 1：传周中哪天都归一到周一，恰好 7 天、`weekday` 依次 0..6。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        await self.store.set_rule(employee["id"], [day])

        grid = await self.store.week_grid("2026-09-24")  # 周四

        self.assertEqual((grid["start"], grid["end"]), ("2026-09-21", "2026-09-27"))
        self.assertEqual(
            [item["business_date"] for item in grid["days"]],
            [
                "2026-09-21", "2026-09-22", "2026-09-23", "2026-09-24",
                "2026-09-25", "2026-09-26", "2026-09-27",
            ],
        )
        self.assertEqual([item["weekday"] for item in grid["days"]], list(range(7)))
        self.assertEqual([item["is_weekend"] for item in grid["days"]], [False] * 5 + [True] * 2)
        self.assertEqual(
            [item["is_today"] for item in grid["days"]],
            [False, False, False, True, False, False, False],
        )
        self.assertEqual((grid["today"], grid["window_end"]), (TODAY, LAST_DAY))
        self.assertFalse(grid["spans_months"])
        # 启用的班次一个不少（抽屉要拿这份当班次选择列表），没人排的也出。
        self.assertEqual([shift["name"] for shift in grid["shifts"]], ["白班", "夜班"])
        # `start` 不给就是今天那一周 —— 同一个周一。
        self.assertEqual((await self.store.week_grid())["start"], "2026-09-21")

    async def test_week_grid_spans_months_without_splitting_the_table(self):
        """验收 2：跨月周照常 7 天，月份各归各的，七个日期键一个不少。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        await self.store.set_rule(employee["id"], [day])

        grid = await self.store.week_grid("2026-09-30")  # 周三

        self.assertEqual((grid["start"], grid["end"]), ("2026-09-28", "2026-10-04"))
        self.assertEqual([item["month"] for item in grid["days"]], [9, 9, 9, 10, 10, 10, 10])
        self.assertEqual([item["day"] for item in grid["days"]], [28, 29, 30, 1, 2, 3, 4])
        self.assertTrue(grid["spans_months"])
        # 前端按日期取格子，缺键就得自己补 —— 所以七个键都得在，连过去的那几天也一样。
        self.assertEqual(
            set(grid["employees"][0]["cells"]),
            {item["business_date"] for item in grid["days"]},
        )
        self.assertEqual(grid["employees"][0]["cells"]["2026-10-01"]["shift_name"], "白班")

    async def test_week_grid_carries_the_zone_list_with_both_shift_switches(self):
        """验收：周表自己的回应带区名单（四项、按 id）—— 算「要顶的档」不用再读 `/roster`。

        两个开关是「这个区跑不跑白班 / 夜班」：前端靠它跳过「馅档 × 早班」这种不存在的档。
        """
        employee = await self._employee()
        day = await self._shift_id("白班")
        await self.store.set_rule(employee["id"], [day])
        night_only = await self._zone("馅档", day_shift=0, night_shift=1)
        both = await self._zone("案板")

        grid = await self.store.week_grid(TODAY)

        self.assertEqual(
            grid["zones"],
            [
                {"id": night_only, "name": "馅档", "day_shift": 0, "night_shift": 1},
                {"id": both, "name": "案板", "day_shift": 1, "night_shift": 1},
            ],
        )

    async def test_week_grid_carries_each_persons_fixed_zone_per_shift(self):
        """验收：每个员工带 `zone_defaults`（`shift_id` / `zone_id` / `zone_name` 三项）。

        没配过的人是 `[]`（键在、不是缺字段）—— 前端不用去猜「没有」和「没给」的区别。
        """
        employee = await self._employee("13800138001", "李四")
        ruleless = await self._employee("13800138002", "王五")
        day = await self._shift_id("白班")
        zone = await self._zone("案板")
        await self.store.set_rule(employee["id"], [day])
        await self.store.set_zone_default(employee["id"], day, zone)

        rows = {
            row["name"]: row
            for row in (await self.store.week_grid(TODAY))["employees"]
        }

        self.assertEqual(
            rows["李四"]["zone_defaults"],
            [{"shift_id": day, "zone_id": zone, "zone_name": "案板"}],
        )
        self.assertEqual(rows["王五"]["zone_defaults"], [])

    async def test_week_grid_keeps_a_zone_default_whose_zone_was_deleted(self):
        """验收：区被删了（配置行没有外键）→ `zone_name` 是 None、整行照留。

        不是 500、不是悄悄丢行：弹层要照列这一行并标「工作区已删」（spec 的已知状态）。
        """
        employee = await self._employee()
        day = await self._shift_id("白班")
        zone = await self._zone("案板")
        await self.store.set_rule(employee["id"], [day])
        await self.store.set_zone_default(employee["id"], day, zone)

        await self.db._conn.execute("DELETE FROM hygiene_zones WHERE id = ?", (zone,))
        await self.db._conn.commit()

        row = (await self.store.week_grid(TODAY))["employees"][0]
        self.assertEqual(
            row["zone_defaults"],
            [{"shift_id": day, "zone_id": zone, "zone_name": None}],
        )

    async def test_week_grid_orders_zone_defaults_by_shift_id(self):
        """验收：`zone_defaults` 的先后是 `shift_id` 升序，不靠 SQL 的偶然顺序。

        故意按「夜班（后建、id 大）→ 白班（先建、id 小）」的逆序写入，回应里仍要升序。
        """
        employee = await self._employee()
        day = await self._shift_id("白班")
        night = await self._shift_id("夜班")
        zone = await self._zone("案板")
        await self.store.set_rule(employee["id"], [day])
        await self.store.set_zone_default(employee["id"], night, zone)
        await self.store.set_zone_default(employee["id"], day, zone)

        row = (await self.store.week_grid(TODAY))["employees"][0]

        self.assertEqual(
            [item["shift_id"] for item in row["zone_defaults"]],
            sorted([day, night]),
        )

    async def test_week_grid_shifts_still_carry_the_duty_slot(self):
        """验收：`shifts[]` 每项带 `duty_slot`（白班 `day` / 夜班 `night`），停用的也照带。

        前端算「要顶的档」靠 `duty_slot` 把区和档对上；这一列从 `_SHIFT_COLUMNS` 掉了，
        它就只能去猜班次名。停用但这一周有行的班次同样在（`_shifts_for_display` 老口径）。
        """
        employee = await self._employee()
        day = await self._shift_id("白班")
        night = await self._shift_id("夜班")
        await self.store.set_rule(employee["id"], [night])
        # 让停用的白班这一周真有一行，才进得了 `_shifts_for_display`。
        await self.store.set_override(employee["id"], "2026-09-25", shift_id=day)
        await self.store.update_shift(day, is_active=False)

        shifts = {
            shift["name"]: shift
            for shift in (await self.store.week_grid(TODAY))["shifts"]
        }

        self.assertEqual(
            {
                name: (shift["duty_slot"], shift["is_active"])
                for name, shift in shifts.items()
            },
            {"白班": ("day", False), "夜班": ("night", True)},
        )

    async def test_week_grid_lists_an_inactive_shift_a_fixed_zone_points_to(self):
        """固定区指向的停用班次，即使这一周一行都没有，也要进 `shifts[]`。

        前端 `weekCoverSlots` 靠 `shiftById` 认班次：查不到只能当成「班次被硬删」，
        那条「停用 → 照列、`can_pen=false`、原因 `shift_inactive`」的行就整行静默消失。
        所以 `/week` 的 `shifts[]` 不能只看「这一周真有行」。
        """
        employee = await self._employee()
        day = await self._shift_id("白班")
        zone = await self._zone("案板")
        # 顺序反了配不上：`set_zone_default` 只认还在用的班次。配完再停用 ——
        # 这条路径正是 spec 要覆盖的状态（固定区还指着、班次已经停用、本周没有行）。
        await self.store.set_zone_default(employee["id"], day, zone)
        await self.store.update_shift(day, is_active=False)

        grid = await self.store.week_grid(TODAY)

        self.assertEqual(
            [
                (shift["name"], shift["is_active"], shift["duty_slot"])
                for shift in grid["shifts"]
                if shift["id"] == day
            ],
            [("白班", False, "day")],
        )
        # 固定区那一行照旧带着它（前端 `weekCoverSlots` 要用它算出那一行）。
        self.assertEqual(
            grid["employees"][0]["zone_defaults"],
            [{"shift_id": day, "zone_id": zone, "zone_name": "案板"}],
        )
        # 这一周确实一行都没有 —— 否则这条用例只是重复「有行所以出」。
        self.assertFalse(any(
            cell["shift_id"] == day
            for row in grid["employees"]
            for cell in row["cells"].values()
        ))

    async def test_week_grid_carries_shift_zone_and_the_override_flag(self):
        """验收 3 + 契约：格子里是班次、工作区与「这天跟规则不一样」；撤掉覆盖回规则。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        night = await self._shift_id("夜班")
        zone = await self._zone("案板")
        await self.store.set_zone_default(employee["id"], night, zone)
        await self.store.set_rule(employee["id"], [day])

        await self.store.set_override(employee["id"], "2026-09-25", shift_id=night)
        cells = (await self.store.week_grid("2026-09-24"))["employees"][0]["cells"]

        self.assertEqual(
            cells["2026-09-25"],
            {
                "scheduled": True,
                "shift_id": night,
                "shift_name": "夜班",
                # 不给区就跟这个班次的固定区（跟 `day_detail` 同一条口径）。
                "zone_id": zone,
                "zone_name": "案板",
                "overridden": True,
                # 票 07：那天不是「休半天」（这个字段只在考勤表页设得上）。
                "half_rest": False,
                "leave": False,
            },
        )
        # 规则铺的那天：字段同形，只是没有覆盖标记。
        self.assertEqual(
            (cells["2026-09-26"]["scheduled"], cells["2026-09-26"]["overridden"]),
            (True, False),
        )
        # 没行的格子也占一个键、字段一个不少：`scheduled=False` 是「还没有你的班」。
        self.assertEqual(
            cells["2026-09-21"],
            {
                "scheduled": False,
                "shift_id": None,
                "shift_name": None,
                "zone_id": None,
                "zone_name": None,
                "overridden": False,
                # 票 07：没有排班行的那天也没有「休半天」（键在、值是 False）。
                "half_rest": False,
                "leave": False,
            },
        )

        await self.store.clear_override(employee["id"], "2026-09-25")
        back = (await self.store.week_grid("2026-09-24"))["employees"][0]["cells"]["2026-09-25"]

        self.assertEqual(
            (back["overridden"], back["shift_id"], back["shift_name"]), (False, day, "白班")
        )

    async def test_week_grid_tells_leave_apart_from_rest(self):
        """验收 4：批过的假 `leave=True`，规则铺出来的休 `leave=False`（票 08 的口径）。"""
        leaver = await self._employee("13800138001", "李四")
        rester = await self._employee("13800138002", "王五")
        day = await self._shift_id("白班")
        await self.store.set_rule(leaver["id"], [day])
        # 第一天本来就休（周期 [白班, 休] 从今天起算，10/1 那天正好轮休）。
        await self.store.set_rule(rester["id"], [day, None])
        request = await self.store.submit_leave(leaver["id"], "2026-09-25")

        await self.store.approve_request(request["id"])

        grid = await self.store.week_grid("2026-09-24")
        cells = {row["name"]: row["cells"]["2026-09-25"] for row in grid["employees"]}
        self.assertEqual(
            {name: (cell["scheduled"], cell["shift_id"], cell["leave"]) for name, cell in cells.items()},
            {"李四": (True, None, True), "王五": (True, None, False)},
        )
        # 两个人都占着那天的行 —— 请假不是「没有行」。
        days = {item["business_date"]: item for item in grid["days"]}
        self.assertEqual(days["2026-09-25"]["row_count"], 2)

    async def test_week_grid_after_the_window_is_empty_but_not_an_error(self):
        """验收 5：窗口末日之后那一周 `in_window=False`、谁都没有班，不 400 也不 500。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        await self.store.set_rule(employee["id"], [day])

        grid = await self.store.week_grid("2026-12-28")  # 窗口末日（12/22）之后那一周的周一

        self.assertEqual((grid["start"], grid["end"]), ("2026-12-28", "2027-01-03"))
        self.assertEqual([item["in_window"] for item in grid["days"]], [False] * 7)
        self.assertEqual([item["row_count"] for item in grid["days"]], [0] * 7)
        self.assertFalse(grid["employees"][0]["cells"]["2026-12-28"]["scheduled"])

    async def test_week_grid_still_names_a_stopped_shift(self):
        """验收 6：停用班次的历史格仍给班次名（`_shifts_for_display` 的老口径）。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        night = await self._shift_id("夜班")
        await self.store.set_rule(employee["id"], [night])
        # 把这天改成白班：白班于是有了一行，但没人的**轮转**里排着它，所以停得掉。
        await self.store.set_override(employee["id"], "2026-09-25", shift_id=day)

        await self.store.update_shift(day, is_active=False)

        grid = await self.store.week_grid("2026-09-24")
        # 启用的排前面，停用但这一周真有行的跟在后面。
        self.assertEqual([shift["name"] for shift in grid["shifts"]], ["夜班", "白班"])
        cell = grid["employees"][0]["cells"]["2026-09-25"]
        self.assertEqual(
            (cell["shift_id"], cell["shift_name"], cell["overridden"]), (day, "白班", True)
        )
        # 一个从来没排过班的停用班次不白占一列。
        middle = await self.store.create_shift("中班")
        await self.store.update_shift(middle["id"], is_active=False)
        self.assertEqual(
            [shift["name"] for shift in (await self.store.week_grid("2026-09-24"))["shifts"]],
            ["夜班", "白班"],
        )

    async def test_week_grid_says_when_a_day_has_no_rows_at_all(self):
        """验收 7：那天一行都没有 → `row_count=0`，谁都不是 `scheduled`（不能读成「全员休」）。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        await self.store.set_rule(employee["id"], [day])

        grid = await self.store.week_grid("2026-09-02")  # 展开只往今天以后铺，这一周整周在过去

        self.assertEqual((grid["start"], grid["end"]), ("2026-08-31", "2026-09-06"))
        self.assertEqual([item["row_count"] for item in grid["days"]], [0] * 7)
        # 过去那一头的 `in_window` 仍是 True（窗口只管往后那一头）：区分「没排」靠 `row_count`。
        self.assertEqual([item["in_window"] for item in grid["days"]], [True] * 7)
        every_cell = [
            cell for row in grid["employees"] for cell in row["cells"].values()
        ]
        self.assertEqual([cell["scheduled"] for cell in every_cell], [False] * len(every_cell))
        # 同一双眼睛看本周：那天有行，0 不是常量。
        self.assertGreater((await self.store.week_grid("2026-09-24"))["days"][3]["row_count"], 0)

    async def test_week_grid_lists_a_ruleless_person_and_counts_who_is_out(self):
        """验收 8：没配规则的人仍在表里（`has_rule=False`）；停用/未批准的不出现但计数对得上。

        **行序按票 14 的规则，不是注册先后**：先注册的这位没配规则，于是整块沉到底，
        后注册的那位有规则、排在片上 —— 这两行的顺序与 `list_roster()`（id 升序）
        刚好相反（票面的反向用例）。
        """
        ruleless = await self._employee("13800138001", "李四")
        configured = await self._employee("13800138002", "王五")
        gone = await self._employee("13800138003", "赵六")
        pending = await self.accounts.register("13800138004", PASSWORD, "钱七")
        day = await self._shift_id("白班")
        await self.store.set_rule(configured["id"], [day])
        await self.accounts.resign(gone["id"], "2026-09-10")

        grid = await self.store.week_grid(TODAY)

        # 有规则的（王五，id 大、后注册）在片上，没规则的（李四）沉底 —— 注册先后说了不算。
        self.assertEqual(
            [(row["name"], row["has_rule"]) for row in grid["employees"]],
            [("王五", True), ("李四", False)],
        )
        self.assertEqual(
            {row["id"] for row in grid["employees"]},
            {configured["id"], ruleless["id"]},
        )
        self.assertEqual(grid["excluded"], {"resigned": 1, "pending": 1})
        self.assertEqual(pending["id"] not in {row["id"] for row in grid["employees"]}, True)
        # 没配规则的人整周都是「还没有你的班」，不是「休」。
        self.assertEqual(
            {cell["scheduled"] for cell in grid["employees"][1]["cells"].values()}, {False}
        )

    async def test_week_grid_puts_managers_on_top_of_their_shift(self):
        """行序（票 14）：同一个片里管理层排在最上面，其余按注册先后。

        管理层 = `admin_caps` 里有**任一项不是 `purchase`**（`is_manager`）—— 与花名册
        那个「管理员」派生标签同一判据（这次连一个班次 id 都没多给，判据只在那一组
        开关上）。
        """
        worker = await self._employee("13800138001", "李四")
        manager = await self._employee("13800138002", "王五")
        day = await self._shift_id("白班")
        await self.store.set_rule(worker["id"], [day])
        await self.store.set_rule(manager["id"], [day])
        await self.accounts.set_admin_caps(manager["id"], ["roster"])

        grid = await self.store.week_grid(TODAY)

        # 两个人同在白班那片：后注册的管理层排在先注册的员工前面。
        self.assertEqual([row["name"] for row in grid["employees"]], ["王五", "李四"])
        self.assertEqual(
            [row["has_rule"] for row in grid["employees"]], [True, True]
        )

    async def test_week_grid_does_not_treat_purchase_only_as_manager(self):
        """行序（2026-11-29）：只有 `purchase` 的人不算管理层，排不进置顶那一拨。

        厨房采购是员工岗位能力（ADR 0158），真机上几乎人人勾着它 —— 判据若写成
        `bool(admin_caps)`，"管理层"整列都成立、整周回到注册先后，用户看到的就是
        彭灼洪、张织纷、马有华、梁如汉这种穿插顺序。
        """
        shopper = await self._employee("13800138001", "李四")
        manager = await self._employee("13800138002", "王五")
        day = await self._shift_id("白班")
        await self.store.set_rule(shopper["id"], [day])
        await self.store.set_rule(manager["id"], [day])
        await self.accounts.set_admin_caps(shopper["id"], ["purchase"])
        await self.accounts.set_admin_caps(manager["id"], ["fix"])

        grid = await self.store.week_grid(TODAY)

        # 先注册的那位只有采购权，不该因为"开关非空"就排到真正的管理层前面。
        self.assertEqual([row["name"] for row in grid["employees"]], ["王五", "李四"])

    async def test_week_grid_puts_ruleless_managers_on_top_of_the_tail_block(self):
        """没配轮转的那一块沉底，但块内管理层仍排最上面（2026-11-29 修订）。

        店里不配轮转、整周的班靠周表的笔一格一格刷 —— 这时**全员**都没规则，早先
        沉底那一块按注册先后排死，花名册勾了管理能力也不上来，于是「同班次的、管理员
        排在上面」在真机上周永远是注册顺序（用户 2026-11-29 报的现象）。沉底块仍然是
        整块沉底：有规则的人排在它前面这一条不变。
        """
        worker = await self._employee("13800138001", "李四")
        manager = await self._employee("13800138002", "王五")
        scheduled = await self._employee("13800138003", "赵六")
        day = await self._shift_id("白班")
        await self.store.set_rule(scheduled["id"], [day])
        await self.accounts.set_admin_caps(manager["id"], ["roster"])

        grid = await self.store.week_grid(TODAY)

        # 有规则的人（赵六）整体在前；剩下两个没规则的里面，后注册的管理层（王五）
        # 排在先注册的员工（李四）前面，而不是按 id 排。
        self.assertEqual(
            [row["name"] for row in grid["employees"]], ["赵六", "王五", "李四"]
        )
        self.assertEqual(
            [row["has_rule"] for row in grid["employees"]], [True, False, False]
        )

    async def test_a_resigned_employee_leaves_every_read_side_at_once(self):
        """离职的人不该再算「上班」：月历人数、当日名单、员工看到的全店人数同一口径。

        停用只改花名册（`EmployeeAccounts.disable` 不删 `staff_assignments` 的行），
        90 天窗口里李四的行照旧躺着；`week_grid` 一直按名单筛人，月历 / 当日名单 /
        `my_month.staff_count` 以前直接数行 —— 于是同一天店长在月历上看到 2 人在上班，
        而实际在职只有张三，员工手机上也能看到「已离职的同事明天上班」。
        """
        stay = await self._employee()
        gone = await self._employee("13800138001", "李四")
        day = await self._shift_id("白班")
        await self.store.set_rule(stay["id"], [day])
        await self.store.set_rule(gone["id"], [day])
        await self.store.expand()

        await self.accounts.resign(gone["id"], "2026-09-10")

        calendar = await self.store.month_calendar("2026-09")
        cell = [item for item in calendar["days"] if item["business_date"] == TODAY][0]
        self.assertEqual((cell["total"], cell["counts"][str(day)]), (1, 1))

        detail = await self.store.day_detail(TODAY)
        self.assertEqual(detail["total"], 1)
        self.assertEqual(
            [person["id"] for group in detail["groups"] for person in group["people"]],
            [stay["id"]],
        )
        # 员工端那份名单（`my_day` 直读 `day_detail`）里也没有离职的人。
        mine = await self.store.my_day(TODAY)
        self.assertEqual(
            [person["id"] for group in mine["groups"] for person in group["people"]],
            [stay["id"]],
        )
        # 员工月历格子上的「全店上班人数」跟店长月历是同一个数。
        self.assertEqual(
            [
                item["staff_count"]
                for item in (await self.store.my_month(stay["id"]))["days"]
                if item["business_date"] == TODAY
            ],
            [1],
        )
        # 停用不清行：重新启用之后他立刻回到名单与人数里（历史行一直还在）。
        await self.accounts.cancel_resignation(gone["id"])
        self.assertEqual((await self.store.day_detail(TODAY))["total"], 2)
        after_cells = {
            item["business_date"]: item
            for item in (await self.store.month_calendar("2026-09"))["days"]
        }
        self.assertEqual(after_cells[TODAY]["total"], 2)

    # ── 票 03：每人每班次一个固定工作区 ────────────────────────────────

    async def test_zone_default_is_written_into_new_rows(self):
        employee = await self._employee()
        day = await self._shift_id("白班")
        zone = await self._zone("案板")

        await self.store.set_zone_default(employee["id"], day, zone)
        await self.store.set_rule(employee["id"], [day])

        self.assertEqual(set((await self._zone_ids(employee["id"])).values()), {zone})

    async def test_setting_a_zone_updates_today_and_later_only(self):
        employee = await self._employee()
        day = await self._shift_id("白班")
        first = await self._zone("案板")
        second = await self._zone("熟笼")
        await self.store.set_zone_default(employee["id"], day, first)
        await self.store.set_rule(employee["id"], [day])

        # 两天后再改区：已经写下来的那两个营业日不动，今天及以后跟着走。
        self.store._now = lambda: self.fixed_now + timedelta(days=2)
        await self.store.set_zone_default(employee["id"], day, second)

        zones = await self._zone_ids(employee["id"])
        self.assertEqual(zones["2026-09-24"], first)
        self.assertEqual(zones["2026-09-25"], first)
        self.assertEqual(zones["2026-09-26"], second)
        self.assertEqual(zones[LAST_DAY], second)

    async def test_past_days_keep_the_zone_they_were_written_with(self):
        """读的那一侧不回头改写：那天写下来是什么区，点开就是什么区（改固定区只管今天以后）。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        first = await self._zone("案板")
        second = await self._zone("熟笼")
        await self.store.set_zone_default(employee["id"], day, first)
        await self.store.set_rule(employee["id"], [day])

        self.store._now = lambda: self.fixed_now + timedelta(days=2)
        await self.store.set_zone_default(employee["id"], day, second)

        def zone_of(detail):
            return [
                item for item in detail["groups"] if item["shift"]["name"] == "白班"
            ][0]["people"][0]["zone"]

        self.assertEqual(zone_of(await self.store.day_detail("2026-09-24")), "案板")
        self.assertEqual(zone_of(await self.store.day_detail("2026-09-26")), "熟笼")

    async def test_zone_follows_the_shift_when_the_rule_changes(self):
        """白班换夜班：区跟着新班次走 —— 区是挂在「班次」上的，不是挂在人身上。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        night = await self._shift_id("夜班")
        day_zone = await self._zone("案板")
        night_zone = await self._zone("熟笼")
        await self.store.set_zone_default(employee["id"], day, day_zone)
        await self.store.set_zone_default(employee["id"], night, night_zone)
        await self.store.set_rule(employee["id"], [day])
        self.assertEqual(set((await self._zone_ids(employee["id"])).values()), {day_zone})

        await self.store.set_rule(employee["id"], [night])

        self.assertEqual(set((await self._zone_ids(employee["id"])).values()), {night_zone})

    async def test_zone_default_can_be_cleared(self):
        employee = await self._employee()
        day = await self._shift_id("白班")
        zone = await self._zone()
        await self.store.set_zone_default(employee["id"], day, zone)
        await self.store.set_rule(employee["id"], [day])

        await self.store.set_zone_default(employee["id"], day, None)

        self.assertEqual(await self.store.zone_defaults(), {})
        self.assertEqual(set((await self._zone_ids(employee["id"])).values()), {None})

    async def test_unknown_zone_is_rejected(self):
        employee = await self._employee()
        day = await self._shift_id("白班")

        with self.assertRaises(SchedulingError) as ctx:
            await self.store.set_zone_default(employee["id"], day, 987654)

        self.assertEqual(ctx.exception.code, "unknown_zone")

    async def test_zone_default_rejects_unknown_shift_and_employee(self):
        employee = await self._employee()
        zone = await self._zone()
        day = await self._shift_id("白班")

        with self.assertRaises(SchedulingError) as ctx:
            await self.store.set_zone_default(employee["id"], 987654, zone)
        self.assertEqual(ctx.exception.code, "unknown_shift")

        with self.assertRaises(SchedulingError) as ctx:
            await self.store.set_zone_default(987654, day, zone)
        self.assertEqual(ctx.exception.code, "unknown_employee")

    async def test_zone_directory_carries_the_two_shift_switches(self):
        """公共层的区名单多给「跑不跑白班 / 夜班」两个开关（票 01）。

        排班做「要顶的档」要知道这个区跑不跑那一档（馅档只跑夜市），所以 `list_zones`
        不再裁掉 `day_shift` / `night_shift`；仍然只读、仍然不 import 卫生。
        """
        night_only = await self._zone("馅档", day_shift=0, night_shift=1)
        both = await self._zone("案板")

        self.assertEqual(
            await ZoneDirectory(self.db).list_zones(),
            [
                {"id": night_only, "name": "馅档", "day_shift": 0, "night_shift": 1},
                {"id": both, "name": "案板", "day_shift": 1, "night_shift": 1},
            ],
        )

    async def test_roster_carries_zones_and_each_persons_default(self):
        employee = await self._employee()
        day = await self._shift_id("白班")
        zone = await self._zone("熟笼")
        await self.store.set_zone_default(employee["id"], day, zone)

        roster = await self.store.roster_with_rules()

        # 区名单是同一份（`ZoneDirectory` 原样透传）：`/roster` 也带上两个班次开关。
        self.assertEqual(
            roster["zones"],
            [{"id": zone, "name": "熟笼", "day_shift": 1, "night_shift": 1}],
        )
        self.assertEqual(roster["employees"][0]["zone_defaults"], {day: zone})

    async def test_zone_created_in_hygiene_is_pickable_at_once(self):
        """名单只有一份（卫生建的那张表），排班经公共层读它 —— 新建完不用重启。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        before = await self.store.roster_with_rules()

        zone = await self._zone("肠粉")

        after = await self.store.roster_with_rules()
        self.assertNotIn(zone, [item["id"] for item in before["zones"]])
        self.assertIn(
            {"id": zone, "name": "肠粉", "day_shift": 1, "night_shift": 1}, after["zones"]
        )
        await self.store.set_zone_default(employee["id"], day, zone)
        self.assertEqual((await self.store.zone_defaults())[employee["id"]], {day: zone})

    # ── 验收 3：只铺 90 天，已写下的行不重算 ────────────────────────────

    async def test_expansion_stops_at_ninety_days(self):
        employee = await self._employee()
        day = await self._shift_id("白班")
        await self.store.set_rule(employee["id"], [day])

        cur = await self.db._conn.execute(
            """SELECT COUNT(*) AS n FROM staff_assignments
               WHERE employee_id = ? AND business_date > ?""",
            (employee["id"], LAST_DAY),
        )
        row = await cur.fetchone()
        self.assertEqual(int(dict(row)["n"]), 0)

    async def test_prepare_survives_a_missing_table(self):
        """0005 还没应用时，启动期这一段不许把应用拦死。

        应用起不来就进不了 Admin「系统更新 → 数据库迁移」面板，而那是补 0005 的唯一
        入口 —— 会绕成死循环。所以缺表只记日志、返回 False（口径同 `services/log_storage.py`
        对 0004 的处理）。
        """
        await self.store._conn.execute("ALTER TABLE staff_shifts RENAME TO staff_shifts_tmp")
        await self.store._conn.commit()
        try:
            missing = SchedulingStore(self.db, now=lambda: self.fixed_now)
            self.assertFalse(await missing.prepare())
            # 真用到排班时也不给 500 traceback：翻成一个有话说、能照做的 code。
            with self.assertRaises(SchedulingError) as caught:
                await missing.list_shifts()
            self.assertEqual(caught.exception.code, "not_migrated")
            # 失败的事务已经回滚，这条连接后面的查询照常能跑。
            self.assertEqual(await missing.list_rules(), {})
        finally:
            await self.store._conn.execute("ALTER TABLE staff_shifts_tmp RENAME TO staff_shifts")
            await self.store._conn.commit()

    async def test_window_follows_the_workbench_day_cut(self):
        """自然日零点才切日：前一天 23:30 还算前一天，窗口也跟着往前一天。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        before_midnight = SchedulingStore(
            self.db, now=lambda: datetime(2026, 9, 23, 23, 30, tzinfo=CHINA_TZ)
        )

        await before_midnight.set_rule(employee["id"], [day])

        self.assertEqual(before_midnight.today(), "2026-09-23")
        rows = await self._rows(employee["id"])
        self.assertEqual(rows[0]["business_date"], "2026-09-23")
        self.assertEqual(rows[-1]["business_date"], "2026-12-21")  # 9/23 + 89

    async def test_today_flips_at_midnight_not_at_six(self):
        """「今天」在**零点**翻，不在 06:00 —— ADR 0125 的回归锁。

        症状：11/1 00:19 打开员工端整月页，页面写「今天 10/31」、手机写 11/1，同屏两个
        「今天」指两天，用户只能当它坏了。现在 23:59 还是 10/31、00:01 就是 11/1，
        「本营业月」也跟着从 10 月翻到 11 月。
        """
        employee = await self._employee()
        day = await self._shift_id("白班")
        late = SchedulingStore(
            self.db, now=lambda: datetime(2026, 10, 31, 23, 59, tzinfo=CHINA_TZ)
        )
        early = SchedulingStore(
            self.db, now=lambda: datetime(2026, 11, 1, 0, 1, tzinfo=CHINA_TZ)
        )

        self.assertEqual(late.today(), "2026-10-31")
        self.assertEqual(early.today(), "2026-11-01")

        await late.set_rule(employee["id"], [day])
        self.assertEqual((await late.my_month(employee["id"]))["month"], "2026-10")
        self.assertEqual((await early.my_month(employee["id"]))["month"], "2026-11")

    async def test_a_write_request_reads_the_clock_once_across_the_cut(self):
        """写请求正好跨过零点：删与铺必须是**同一个工作台日**。

        钟在同一个请求里从 9/23 23:59:59.999（还是 9/23）推进到 9/24 00:00:00.001
        （已经是 9/24）。修之前 `_delete_future_rule_rows` 与 `_expand_rows` 各读
        一次钟 —— 删的是 ≥ 9/23 的行、铺的是 [9/24, …]，刚结束的那一天（9/23）被删掉
        而且**没人补**：月历和员工页上那天从「有班」变成「还没排到」。修之后 `set_rule`
        在开头取一次 today 往下传。

        `early_reads=3` 是按修之前那条链取的：起点、规则行的 stamp、删除各读一次钟，
        第 4 次（重铺）已经在切日之后 —— 于是缺口在那一次请求里真的成立。
        """
        employee = await self._employee()
        day = await self._shift_id("白班")
        night = await self._shift_id("夜班")
        # 先在 9/23 把规则配好（23:30 还没过零点，工作台日仍是 9/23）：
        # 那一天本来就有一行（窗口从 9/23 起）。
        before_cut = SchedulingStore(
            self.db, now=lambda: datetime(2026, 9, 23, 23, 30, tzinfo=CHINA_TZ)
        )
        await before_cut.set_rule(employee["id"], [day])
        self.assertEqual(before_cut.today(), "2026-09-23")
        self.assertEqual((await self._rows(employee["id"]))[0]["business_date"], "2026-09-23")

        clock = AdvancingClock(
            datetime(2026, 9, 23, 23, 59, 59, 999000, tzinfo=CHINA_TZ),
            datetime(2026, 9, 24, 0, 0, 0, 1000, tzinfo=CHINA_TZ),
        )
        # 前提：这两个读数算出来的工作台日不一样（23:59 还是 9/23、零点已是 9/24）。
        self.assertEqual(current_workbench_date(clock.early), "2026-09-23")
        self.assertEqual(current_workbench_date(clock.late), "2026-09-24")

        await SchedulingStore(self.db, now=clock).set_rule(employee["id"], [night])
        self.assertGreater(clock.reads, 1)  # 假钟真的被读了不止一次

        rows = {row["business_date"]: row for row in await self._rows(employee["id"])}
        # 删与铺用的是同一个营业日（9/23）：那一行是新规则重铺出来的，不是缺口。
        self.assertIn("2026-09-23", rows)
        self.assertEqual(rows["2026-09-23"]["shift_id"], night)
        self.assertEqual(rows["2026-09-23"]["source"], SOURCE_RULE)
        # 整段窗口一起挪：末日跟着起点走（12/22 是「按 9/24 算」那一版才有的行）。
        self.assertEqual((min(rows), max(rows)), ("2026-09-23", "2026-12-21"))
        self.assertEqual(len(rows), EXPANSION_DAYS)

    async def test_month_past_the_window_says_where_it_ends(self):
        """翻到窗口尽头那个月：12/22 之前有人，之后是空的 —— 接口得说出边界在哪，
        否则前端只能把「还没铺到」画成「那天没人上班」。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        await self.store.set_rule(employee["id"], [day])

        calendar = await self.store.month_calendar("2026-12")

        self.assertEqual(calendar["window_end"], LAST_DAY)
        cells = {day_["business_date"]: day_ for day_ in calendar["days"]}
        self.assertEqual(len(calendar["days"]), 31)
        self.assertEqual(cells[LAST_DAY]["total"], 1)
        self.assertEqual(cells["2026-12-23"]["total"], 0)

    async def test_existing_rows_are_not_recomputed(self):
        """展开是「补齐缺的天」，不是「重铺窗口」：已经写下的行原样留着。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        night = await self._shift_id("夜班")
        await self.store.set_rule(employee["id"], [day])

        # 模拟别处改过这一行（票 07 的单日覆盖就是这么写的）。
        await self.db._conn.execute(
            """UPDATE staff_assignments SET shift_id = ?
               WHERE employee_id = ? AND business_date = ?""",
            (night, employee["id"], "2026-09-28"),
        )
        await self.db._conn.commit()
        cur = await self.db._conn.execute(
            """SELECT created_at FROM staff_assignments
               WHERE employee_id = ? AND business_date = ?""",
            (employee["id"], "2026-09-28"),
        )
        stamp_before = dict(await cur.fetchone())["created_at"]

        written = await self.store.expand(employee["id"])

        self.assertEqual(written, 0)
        rows = {row["business_date"]: row for row in await self._rows(employee["id"])}
        self.assertEqual(rows["2026-09-28"]["shift_id"], night)
        cur = await self.db._conn.execute(
            """SELECT created_at FROM staff_assignments
               WHERE employee_id = ? AND business_date = ?""",
            (employee["id"], "2026-09-28"),
        )
        self.assertEqual(dict(await cur.fetchone())["created_at"], stamp_before)

    async def test_rule_change_rewrites_only_today_and_later(self):
        """改规则只影响今天以后：之前写下的行**整行**不动（「过去不改」是做法本身）。

        比的是整行（含 `created_at` / `updated_at`），不只是 `shift_id` —— 否则哪天有人
        把铺行改成 upsert、或把删除条件的 `>=` 写成 `>`，这条例题照样绿。
        """
        employee = await self._employee()
        day = await self._shift_id("白班")
        night = await self._shift_id("夜班")
        await self.store.set_rule(employee["id"], [day])
        before = await self._full_rows(employee["id"])

        later = SchedulingStore(
            self.db, now=lambda: self.fixed_now + timedelta(days=10)
        )  # 2026-10-04
        await later.set_rule(employee["id"], [night])

        rows = await self._rows(employee["id"])
        past = [row for row in rows if row["business_date"] < "2026-10-04"]
        future = [row for row in rows if row["business_date"] >= "2026-10-04"]
        self.assertEqual(past[0]["business_date"], TODAY)
        self.assertEqual(past[-1]["business_date"], "2026-10-03")
        self.assertEqual({row["shift_id"] for row in past}, {day})
        self.assertEqual({row["shift_id"] for row in future}, {night})

        after = await self._full_rows(employee["id"])
        untouched = {date: row for date, row in before.items() if date < "2026-10-04"}
        self.assertEqual(
            {date: after[date] for date in untouched},
            untouched,
            "今天以前的行被改写了",
        )
        # 今天以后的每一行都换过了（说明上面那份快照不是「什么都没发生」）
        self.assertTrue(
            any(after[date] != row for date, row in before.items() if date >= "2026-10-04")
        )

    # ── 验收 5：没配规则的人不出现，也不报错 ────────────────────────────

    async def test_employee_without_rule_has_no_assignments(self):
        configured = await self._employee("13800138000", "张三")
        idle = await self._employee("13800138001", "李四")
        day = await self._shift_id("白班")
        await self.store.set_rule(configured["id"], [day])

        self.assertEqual(await self._rows(idle["id"]), [])
        calendar = await self.store.month_calendar("2026-09")
        by_date = {day_["business_date"]: day_ for day_ in calendar["days"]}
        self.assertEqual(by_date[TODAY]["total"], 1)

    async def test_roster_lists_everyone_with_rule_state(self):
        configured = await self._employee("13800138000", "张三")
        pending = await self.accounts.register("13800138001", PASSWORD, "李四")
        day = await self._shift_id("白班")
        await self.store.set_rule(configured["id"], [day])

        roster = await self.store.roster_with_rules()

        by_id = {employee["id"]: employee for employee in roster["employees"]}
        self.assertEqual(set(by_id), {configured["id"], pending["id"]})
        self.assertEqual(by_id[configured["id"]]["rule"]["cycle"], [day])
        self.assertIsNone(by_id[pending["id"]]["rule"])
        self.assertEqual([shift["name"] for shift in roster["shifts"]], ["白班", "夜班"])

    # ── 规则的增删改 ────────────────────────────────────────────────────

    async def test_clear_rule_removes_today_and_later(self):
        employee = await self._employee()
        day = await self._shift_id("白班")
        await self.store.set_rule(employee["id"], [day])

        await self.store.clear_rule(employee["id"])

        self.assertEqual(await self._rows(employee["id"]), [])
        self.assertEqual(await self.store.list_rules(), {})

    async def test_rule_change_replaces_previous_cycle(self):
        employee = await self._employee()
        day = await self._shift_id("白班")
        night = await self._shift_id("夜班")
        await self.store.set_rule(employee["id"], [day])
        await self.store.set_rule(employee["id"], [night])

        rules = await self.store.list_rules()
        self.assertEqual(rules[employee["id"]]["cycle"], [night])
        rows = await self._rows(employee["id"])
        self.assertEqual(len(rows), EXPANSION_DAYS)
        self.assertEqual({row["shift_id"] for row in rows}, {night})

    async def test_unknown_shift_is_rejected(self):
        """整条周期都是不存在的班次：第 1 格就报错（`unknown_shift` 现在只留给
        工作区那边——「配区时选了个不存在的班次」）。"""
        employee = await self._employee()
        with self.assertRaises(SchedulingError) as caught:
            await self.store.set_rule(employee["id"], [999])
        self.assertEqual(caught.exception.code, "unknown_shift_in_cycle")
        self.assertEqual(caught.exception.args[0], "1")
        self.assertEqual(await self._rows(employee["id"]), [])

    async def test_unknown_employee_is_rejected(self):
        day = await self._shift_id("白班")
        with self.assertRaises(SchedulingError) as caught:
            await self.store.set_rule(9999, [day])
        self.assertEqual(caught.exception.code, "unknown_employee")

    async def test_empty_cycle_is_rejected(self):
        employee = await self._employee()
        with self.assertRaises(SchedulingError) as caught:
            await self.store.set_rule(employee["id"], [])
        self.assertEqual(caught.exception.code, "invalid_cycle")

    async def test_bad_month_is_rejected(self):
        with self.assertRaises(SchedulingError) as caught:
            await self.store.month_calendar("2026-9")
        self.assertEqual(caught.exception.code, "invalid_month")

    # ── 验收：单日覆盖（票 07）──────────────────────────────────────────
    #
    # 覆盖是「整天的快照」：这一天的班次与工作区由那次改动定下来，规则以后怎么变都不再
    # 动它（想回去就撤掉覆盖）。所以下面既要断言「改的那天变了」，也要断言
    # 「别的时候没变」。

    async def test_override_changes_only_that_one_day(self):
        """验收 1：改某天的某人，只影响那一天。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        night = await self._shift_id("夜班")
        await self.store.set_rule(employee["id"], [day])

        await self.store.set_override(employee["id"], "2026-09-25", shift_id=night)

        rows = {row["business_date"]: row for row in await self._rows(employee["id"])}
        self.assertEqual(len(rows), EXPANSION_DAYS)  # 不多不少，还是这个窗口
        self.assertEqual(
            (rows["2026-09-24"]["shift_id"], rows["2026-09-24"]["source"]), (day, "rule")
        )
        self.assertEqual(
            (rows["2026-09-25"]["shift_id"], rows["2026-09-25"]["source"]), (night, "override")
        )
        self.assertEqual(
            (rows["2026-09-26"]["shift_id"], rows["2026-09-26"]["source"]), (day, "rule")
        )
        # 今天也能改：只有**过去**不行。把 `day < self.today()` 写成 `<=` 就会红在这里。
        saved = await self.store.set_override(employee["id"], TODAY, shift_id=night)
        self.assertEqual(saved["business_date"], TODAY)
        rows = {row["business_date"]: row for row in await self._rows(employee["id"])}
        self.assertEqual((rows[TODAY]["shift_id"], rows[TODAY]["source"]), (night, "override"))
        # 票 06 验收 7 的另一半：**下个月也是规则的样子**。规则从今天起铺 90 天，
        # 9/25 改的那一天不该把 10 月的任何一格写成 `override` — 覆盖是整天的快照，
        # 但它只落在点下去的那一天上。
        october = [
            row
            for row in await self._rows(employee["id"])
            if row["business_date"].startswith("2026-10")
        ]
        self.assertTrue(october, "规则该铺到 10 月：窗口有 90 天")
        self.assertEqual({row["source"] for row in october}, {"rule"})

    async def test_override_to_rest_takes_the_person_out_of_the_count(self):
        """验收 2：改成休 —— 那天少一个人、多一个「休」，别的时候不受影响。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        await self.store.set_rule(employee["id"], [day])
        before = await self.store.day_detail("2026-09-25")
        self.assertEqual((before["total"], before["off_count"]), (1, 0))

        saved = await self.store.set_override(employee["id"], "2026-09-25", is_rest=True)

        self.assertEqual((saved["shift_id"], saved["is_rest"]), (None, True))
        after = await self.store.day_detail("2026-09-25")
        self.assertEqual((after["total"], after["off_count"]), (0, 1))
        tomorrow = await self.store.day_detail("2026-09-26")
        self.assertEqual((tomorrow["total"], tomorrow["off_count"]), (1, 0))
        # 休的那天人是「那天休」，不是「没排到」：行还在，班次为空。
        self.assertEqual(
            (await self._rows(employee["id"]))[1]["shift_id"],
            None,
        )

    async def test_override_can_move_only_the_zone(self):
        """验收 3：只换工作区 —— 班次还是白班，那天换到别的区，固定区配置不动。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        zone = await self._zone("案板")
        other = await self._zone("凉菜")
        await self.store.set_rule(employee["id"], [day])
        await self.store.set_zone_default(employee["id"], day, zone)

        await self.store.set_override(employee["id"], "2026-09-25", shift_id=day, zone_id=other)

        detail = await self.store.day_detail("2026-09-25")
        self.assertEqual(detail["groups"][0]["shift"]["name"], "白班")
        self.assertEqual(
            detail["groups"][0]["people"],
            [
                {
                    "id": employee["id"],
                    "name": "张三",
                    "zone": "凉菜",
                    # 区也按 id 给一份：编辑器要按 id 预填下拉（名字没有唯一约束）。
                    "zone_id": other,
                    "overridden": True,
                    # 票 07：那天没标「休半天」（这一票只改区，不动那个标志）。
                    "half_rest": False,
                    # 票 08：那天在上班，`leave` 是「批了请假的没班」那个标记。
                    "leave": False,
                    # 销假（2026-11-29）：没请假就没有可销的申请。
                    "leave_request": None,
                }
            ],
        )
        # 「固定区」是配置，覆盖只是那一天：第二天照旧回到案板。
        self.assertEqual(
            (await self.store.day_detail("2026-09-26"))["groups"][0]["people"][0]["zone"],
            "案板",
        )

    async def test_override_without_a_zone_follows_the_shifts_fixed_zone(self):
        """不给区 = 「跟这个班次的固定区」—— 跟展开时是同一条口径。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        zone = await self._zone("案板")
        await self.store.set_rule(employee["id"], [day])
        await self.store.set_zone_default(employee["id"], day, zone)

        saved = await self.store.set_override(employee["id"], "2026-09-25", shift_id=day)

        self.assertEqual(saved["zone_id"], zone)
        self.assertEqual((await self._zone_ids(employee["id"]))["2026-09-25"], zone)

    async def test_month_calendar_marks_the_overridden_day(self):
        """验收 4：被覆盖过的天在月历上有标记（`overridden`），别人别的天没有。"""
        employee = await self._employee()
        other = await self._employee(phone="13800138001", name="李四")
        day = await self._shift_id("白班")
        await self.store.set_rule(employee["id"], [day])
        await self.store.set_rule(other["id"], [day])

        await self.store.set_override(employee["id"], "2026-09-25", is_rest=True)

        days = (await self.store.month_calendar("2026-09"))["days"]
        marked = {item["business_date"]: item for item in days}
        self.assertEqual(marked["2026-09-25"]["overridden"], 1)
        self.assertEqual(marked["2026-09-24"]["overridden"], 0)
        self.assertEqual(marked["2026-09-26"]["overridden"], 0)
        # 「被改成休」在人数里看不出来（那天他本来就不占白班的名额），标记里看得出来。
        self.assertEqual(marked["2026-09-25"]["total"], 1)  # 只剩李四
        # 标记读的是**结果行的 `source`**，所以被改成休的人也带着它 —— 而且休的人
        # 不能只给一个数：他还得能被点开改回来（`off_people`）。
        detail = await self.store.day_detail("2026-09-25")
        self.assertEqual(
            [(item["name"], item["overridden"]) for item in detail["groups"][0]["people"]],
            [("李四", False)],
        )
        self.assertEqual(
            [(item["name"], item["zone_id"], item["overridden"]) for item in detail["off_people"]],
            [("张三", None, True)],
        )
        self.assertEqual((detail["total"], detail["off_count"]), (1, 1))

    async def test_a_half_rest_flag_hangs_on_the_row_and_a_rest_day_clears_it(self):
        """票 07（ADR 0114）：半天休是**结果行上一个标志** —— 一行、一个班次、来源不变。

        写它的是排班域唯一的那扇写口（`SchedulingStore.set_half_rest`，ADR 0143；HTTP
        面在考勤表页，见 `tests/test_attendance_api.py`）；这里验的是它落在排班结果行上
        的形状：

        * 标志落在 `staff_assignments` 那一行上，**班次与 `source` 一个字都不动**；
        * 那天**改成休** → 标志跟着清掉（`休 + 休半天` 是自相矛盾的，留着的话哪天再
          改回班次，那一格会**自己**变成「休半天」——没人点过它）；
        * 只是换个班次 → 标志留着：店长改的是「上哪个班」，不是「上不上这半天」。
        """
        employee = await self._employee()
        day = await self._shift_id("白班")
        night = await self._shift_id("夜班")
        await self.store.set_rule(employee["id"], [day])

        self.assertIsNone(await self.store.set_half_rest(employee["id"], TODAY, True))

        row = (await self._full_rows(employee["id"]))[TODAY]
        self.assertEqual((row["shift_id"], row["source"]), (day, SOURCE_RULE))
        self.assertEqual((await self._half_rest(employee["id"]))[TODAY], 1)

        # 换个班次（不是改成休）：半天休留着。
        await self.store.set_override(employee["id"], TODAY, shift_id=night)
        self.assertEqual((await self._half_rest(employee["id"]))[TODAY], 1)
        self.assertEqual((await self._rows(employee["id"]))[0]["shift_id"], night)

        # 改成休：那天没有班次可言，标志必须下来。
        await self.store.set_override(employee["id"], TODAY, is_rest=True)
        self.assertEqual((await self._half_rest(employee["id"]))[TODAY], 0)

        # 再改回班次：不会自己变回「休半天」。
        await self.store.set_override(employee["id"], TODAY, shift_id=day)
        self.assertEqual((await self._half_rest(employee["id"]))[TODAY], 0)

        # 取消（回到「上班」）：写口把它清成 0，班次仍在。
        self.assertIsNone(await self.store.set_half_rest(employee["id"], TODAY, True))
        self.assertEqual((await self._half_rest(employee["id"]))[TODAY], 1)
        self.assertIsNone(await self.store.set_half_rest(employee["id"], TODAY, False))
        self.assertEqual((await self._half_rest(employee["id"]))[TODAY], 0)
        self.assertEqual((await self._rows(employee["id"]))[0]["shift_id"], day)

    async def test_set_half_rest_needs_a_shift_on_that_day(self):
        """单日写口（ADR 0143）：那天没有班次就返回原因，一个字节都不写。

        两种「没有班次」：还没排到的天**没有结果行**；改成休的那天**行在但 `shift_id`
        为空**。返回的是稳定 reason（不是异常）—— 考勤表页拿它翻成拒绝，周表批量口拿它
        逐格跳过，传输语义各留各的，判据只做这一次。
        """
        employee = await self._employee()
        day = await self._shift_id("白班")

        # 还没排到：没有结果行。
        self.assertEqual(
            await self.store.set_half_rest(employee["id"], TODAY, True),
            HALF_REST_NEEDS_SHIFT,
        )
        self.assertEqual(await self._rows(employee["id"]), [])

        # 改成休：结果行在，但班次为空。
        await self.store.set_override(employee["id"], TODAY, is_rest=True)
        self.assertEqual(
            await self.store.set_half_rest(employee["id"], TODAY, True),
            HALF_REST_NEEDS_SHIFT,
        )
        self.assertEqual((await self._half_rest(employee["id"]))[TODAY], 0)

        # 有班次才写得进去，且返回 None。
        await self.store.set_override(employee["id"], TODAY, shift_id=day)
        self.assertIsNone(await self.store.set_half_rest(employee["id"], TODAY, True))
        self.assertEqual((await self._half_rest(employee["id"]))[TODAY], 1)

    async def test_half_rest_shows_up_on_every_read_side(self):
        """票 07：那一个标志在**四个只读口**上都看得见，而且口径一致。

        员工今天（`my_days`，员工端「今天上什么班」）/ 员工整月（`my_month`，四态里的
        「休半天」）/ 周表（`week_grid`，店长那一版）/ 月历 + 当天（`month_calendar`
        的计数与 `day_detail` 的名单）。**一处都不写**就等于「员工以为要上整天」
        （ADR 0114 的 Consequences），所以四处一起钉。
        """
        employee = await self._employee()
        day = await self._shift_id("白班")
        await self.store.set_rule(employee["id"], [day])
        await self.store.set_half_rest(employee["id"], TODAY, True)

        today_row = (await self.store.my_days(employee["id"]))["days"][0]
        self.assertEqual(
            (today_row["business_date"], today_row["scheduled"], today_row["half_rest"]),
            (TODAY, True, True),
        )
        month_row = {
            item["business_date"]: item
            for item in (await self.store.my_month(employee["id"]))["days"]
        }[TODAY]
        self.assertEqual((month_row["shift_id"], month_row["half_rest"]), (day, True))
        week_cell = (await self.store.week_grid(TODAY))["employees"][0]["cells"][TODAY]
        self.assertEqual((week_cell["shift_id"], week_cell["half_rest"]), (day, True))
        # 月历那一天：人数照旧把他算进去（那天确实上班），另有一个「几个人休半天」的计数。
        calendar_day = {
            item["business_date"]: item
            for item in (await self.store.month_calendar("2026-09"))["days"]
        }[TODAY]
        self.assertEqual((calendar_day["total"], calendar_day["half_rest"]), (1, 1))
        detail = await self.store.day_detail(TODAY)
        self.assertEqual(
            [(item["name"], item["half_rest"]) for item in detail["groups"][0]["people"]],
            [("张三", True)],
        )
        # 没标的那天：四处都还是普通的「上班」。
        next_day = (await self.store.my_days(employee["id"]))["days"][1]
        self.assertFalse(next_day["half_rest"])
        self.assertEqual(
            (await self.store.week_grid(TODAY))["employees"][0]["cells"]["2026-09-26"]["half_rest"],
            False,
        )

    async def test_a_rest_row_with_the_flag_set_is_not_half_rest(self):
        """手工 SQL 造出的「休 + 休半天」不该在页面上变成「休半天」（读口再挡一次）。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        await self.store.set_rule(employee["id"], [day])
        await self.db._conn.execute(
            """UPDATE staff_assignments SET shift_id = NULL, half_rest = 1
               WHERE employee_id = ? AND business_date = ?""",
            (employee["id"], "2026-09-25"),
        )
        await self.db._conn.commit()

        week_cell = (await self.store.week_grid(TODAY))["employees"][0]["cells"]["2026-09-25"]
        self.assertEqual((week_cell["scheduled"], week_cell["half_rest"]), (True, False))
        self.assertFalse(
            (await self.store.my_month(employee["id"]))["days"][24]["half_rest"]
        )
        self.assertEqual(
            (await self.store.month_calendar("2026-09"))["days"][24]["half_rest"], 0
        )
        detail = await self.store.day_detail("2026-09-25")
        self.assertEqual(
            [item["half_rest"] for item in detail["off_people"]], [False]
        )

    async def test_clearing_an_override_puts_the_rule_back(self):
        """验收 5（票 06 验收 7 的那条断言也落在这里）：撤掉覆盖 → 回到规则（连工作区一起）。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        zone = await self._zone("案板")
        await self.store.set_rule(employee["id"], [day])
        await self.store.set_zone_default(employee["id"], day, zone)
        await self.store.set_override(employee["id"], "2026-09-25", is_rest=True)

        await self.store.clear_override(employee["id"], "2026-09-25")

        row = (await self._full_rows(employee["id"]))["2026-09-25"]
        self.assertEqual((row["shift_id"], row["zone_id"], row["source"]), (day, zone, "rule"))
        # 撤掉之后覆盖记录也没了：那一天回到**规则**的样子，不是「还有一个空覆盖」。
        self.assertEqual(await self._overrides(), [])
        # 别的日子一模一样（撤一天不该顺手重铺别的天）。
        untouched = (await self._full_rows(employee["id"]))["2026-09-26"]
        self.assertEqual((untouched["shift_id"], untouched["source"]), (day, "rule"))
        detail = await self.store.day_detail("2026-09-25")
        self.assertEqual(detail["total"], 1)
        self.assertEqual(detail["groups"][0]["people"][0]["overridden"], False)
        days = (await self.store.month_calendar("2026-09"))["days"]
        self.assertEqual([d["overridden"] for d in days if d["business_date"] == "2026-09-25"], [0])

    async def test_clearing_a_past_override_is_allowed(self):
        """2026-10-18 用户裁定：过去的日子也能「清除班次」（放开 ADR 0108 决策 6）。

        下界仍是可补记窗口：窗口内（过去 30 天）与今天一样，清掉覆盖后按**现在的规则**
        重算那天；更早的日子才是 `past_day`。`day_detail.undoable` 跟着放开 —— 前端
        据此在过去的日子上照样显示「撤销覆盖」。
        """
        employee = await self._employee()
        day = await self._shift_id("白班")
        night = await self._shift_id("夜班")
        await self.store.set_rule(employee["id"], [day])
        await self.store.set_override(employee["id"], "2026-09-25", shift_id=night)
        stamp = (await self._full_rows(employee["id"]))["2026-09-25"]
        self.assertEqual(stamp["source"], "override")
        self.assertEqual((await self.store.day_detail("2026-09-25"))["undoable"], True)

        # 时钟推到那天之后：9/25 成了过去，但还在可补记窗口里 —— 照样能清。
        self.fixed_now = datetime(2026, 9, 28, 10, 0, tzinfo=CHINA_TZ)
        self.assertEqual((await self.store.day_detail("2026-09-25"))["undoable"], True)

        await self.store.clear_override(employee["id"], "2026-09-25")
        # 覆盖记录摘掉了，那天按现在的规则重算回白班（不是原样不动、也不是「还没铺到」）。
        self.assertEqual(await self._overrides(), [])
        row = (await self._full_rows(employee["id"]))["2026-09-25"]
        self.assertEqual((row["shift_id"], row["source"]), (day, "rule"))

        # 更早（超出可补记窗口）的日子仍是 `past_day`：窗口是数据保留口径，不随这次放开。
        with self.assertRaises(SchedulingError) as past:
            await self.store.clear_override(employee["id"], "2026-08-01")
        self.assertEqual(past.exception.code, "past_day")

    async def test_clearing_a_day_that_was_never_scheduled_writes_nothing(self):
        """「清除班次」不是补记：既没覆盖、也没结果行的过去日子上必须 no-op。

        过去的日子只在它当年是「今天」时才被铺过，所以 9/1 本来没有行。旧实现是
        「摘覆盖 + 按现在的规则重算」，对那种日子会**补写一行上班** —— 考勤表把那一天
        从「待补」算成「上班」，月历格子凭空冒出一个人，`source='rule'` 还看不出这是
        被一次「清除」造出来的。单格与批量两条路都要守住（批量回执也不能把这种格子
        算成「已清 N 格」）。
        """
        employee = await self._employee()
        day = await self._shift_id("白班")
        await self.store.set_rule(employee["id"], [day])
        await self.store.expand()
        self.assertEqual(
            [
                row["business_date"]
                for row in await self._rows(employee["id"])
                if row["business_date"] < TODAY
            ],
            [],
        )

        batch = await self.store.set_overrides_batch(
            "clear", items=[{"employee_id": employee["id"], "business_date": "2026-09-01"}]
        )
        self.assertEqual(
            (batch["applied"], batch["skipped"], batch["employee_ids"]), (0, [], [])
        )

        # 单格那条路一样：什么都不写。
        await self.store.clear_override(employee["id"], "2026-09-02")

        detail = await self.store.day_detail("2026-09-01")
        self.assertEqual((detail["total"], detail["off_count"]), (0, 0))
        self.assertEqual(
            [
                row["business_date"]
                for row in await self._rows(employee["id"])
                if row["business_date"] < TODAY
            ],
            [],
        )
        self.assertEqual(await self._overrides(), [])

        # 对照：真补记走明示的那条路（`set_override`）—— 过去的日子照样能改。
        await self.store.set_override(employee["id"], "2026-09-01", shift_id=day)
        self.assertEqual((await self.store.day_detail("2026-09-01"))["total"], 1)

    # ── 周表「休半天」+「清」真正清空（2026-10-29 契约）──────────────────

    async def test_void_writes_a_voided_override_and_deletes_the_result_row(self):
        """`void` = 清空这一天：写 `voided=1` 的覆盖行、删掉那天结果行，且**展开不重铺**。

        旧「清」删的是覆盖行，规则随即把那天重新铺回来 —— 用户看到的还是原班次。
        空白要持久，所以判据是 `voided=1` 的覆盖行 + 不存在结果行。
        """
        employee = await self._employee()
        day = await self._shift_id("白班")
        zone = await self._zone("案板")
        await self.store.set_rule(employee["id"], [day])
        await self.store.set_zone_default(employee["id"], day, zone)
        self.assertEqual((await self._full_rows(employee["id"]))[TODAY]["shift_id"], day)

        cleared = await self.store.set_overrides_batch(
            "void", items=[{"employee_id": employee["id"], "business_date": TODAY}]
        )

        self.assertEqual(
            (cleared["applied"], cleared["skipped"], cleared["employee_ids"]),
            (1, [], [employee["id"]]),
        )
        # 那天没有结果行了：周表 / 月历 / 考勤表各自天然读成空白 / 0 人 / 待补。
        self.assertNotIn(TODAY, await self._full_rows(employee["id"]))
        self.assertEqual((await self.store.day_detail(TODAY))["total"], 0)
        # 证据是那条 void 覆盖行：班次 / 工作区都空，kind 仍是 manual（不是「休」）。
        self.assertEqual(
            await self._overrides_with_voided(),
            [
                {
                    "employee_id": employee["id"],
                    "business_date": TODAY,
                    "shift_id": None,
                    "zone_id": None,
                    "kind": "manual",
                    "voided": 1,
                }
            ],
        )

        # 再展开一次：清空过的那天**不重铺**（这正是旧缺陷）。
        written = await self.store.expand()
        self.assertEqual(written, 0)
        self.assertNotIn(TODAY, await self._full_rows(employee["id"]))
        # 别日子照旧：明天还是规则的白班（清空只动这一天）。
        self.assertEqual((await self._full_rows(employee["id"]))["2026-09-25"]["shift_id"], day)

    async def test_a_voided_day_can_be_scheduled_again(self):
        """清空过的天再排班：覆盖行的 `voided` 被清回 0，展开不会再把它当空白跳过。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        night = await self._shift_id("夜班")
        await self.store.set_rule(employee["id"], [day])
        await self.store.set_overrides_batch(
            "void", items=[{"employee_id": employee["id"], "business_date": TODAY}]
        )

        await self.store.set_override(employee["id"], TODAY, shift_id=night)

        row = (await self._full_rows(employee["id"]))[TODAY]
        self.assertEqual((row["shift_id"], row["source"]), (night, "override"))
        overrides = await self._overrides_with_voided()
        self.assertEqual(
            [(item["shift_id"], item["kind"], item["voided"]) for item in overrides],
            [(night, "manual", 0)],
        )
        # 展开既没有把结果行写坏，也没有把那天当成「还空着」再铺一遍。
        self.assertEqual(await self.store.expand(), 0)
        self.assertEqual(
            (await self._full_rows(employee["id"]))[TODAY]["shift_id"], night
        )

    async def test_restoring_a_voided_day_puts_the_rule_back(self):
        """`restore` 撤销清空：删掉 void 覆盖行，并按现在的规则重铺那一天。

        `void` 删掉了结果行，`_restore_day` 原本遇到「没有结果行」就 no-op —— 那会让
        「退回规则」在清空过的天上永远是个空白（前端撤销清空也走这条）。哪天被清空过
        的证据就在覆盖行上，所以删它之前先记下 `voided`，再强制按规则重算。
        """
        employee = await self._employee()
        day = await self._shift_id("白班")
        zone = await self._zone("案板")
        await self.store.set_rule(employee["id"], [day])
        await self.store.set_zone_default(employee["id"], day, zone)
        await self.store.set_overrides_batch(
            "void", items=[{"employee_id": employee["id"], "business_date": TODAY}]
        )

        restored = await self.store.set_overrides_batch(
            "restore", items=[{"employee_id": employee["id"], "business_date": TODAY}]
        )

        self.assertEqual(
            (restored["applied"], restored["skipped"], restored["employee_ids"]),
            (1, [], [employee["id"]]),
        )
        row = (await self._full_rows(employee["id"]))[TODAY]
        self.assertEqual((row["shift_id"], row["zone_id"], row["source"]), (day, zone, "rule"))
        self.assertEqual(await self._overrides(), [])

    async def test_restore_and_clear_are_the_same_action(self):
        """`clear` 是 `restore` 的兼容别名：两个词落到同一段逻辑、写出同一个终态。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        night = await self._shift_id("夜班")
        await self.store.set_rule(employee["id"], [day])
        await self.store.set_override(employee["id"], TODAY, shift_id=night)

        restored = await self.store.set_overrides_batch(
            "restore", items=[{"employee_id": employee["id"], "business_date": TODAY}]
        )
        restored_row = (await self._full_rows(employee["id"]))[TODAY]

        await self.store.set_override(employee["id"], TODAY, shift_id=night)
        cleared = await self.store.set_overrides_batch(
            "clear", items=[{"employee_id": employee["id"], "business_date": TODAY}]
        )

        self.assertEqual(cleared, restored)
        self.assertEqual((await self._full_rows(employee["id"]))[TODAY], restored_row)
        self.assertEqual((restored["applied"], restored["skipped"]), (1, []))
        self.assertEqual(await self._overrides(), [])
        self.assertEqual(
            (restored_row["shift_id"], restored_row["source"]), (day, "rule")
        )

    async def test_batch_half_rest_only_touches_the_flag(self):
        """`half_rest` 只改标志与 `updated_at`：班次 / 工作区 / 来源一个字都不动。

        与单日写口 `set_half_rest` 同一口径（半天休不是第二个班次，也不是一次「跟规则
        不一样」的改写），只是这里从周表那支笔进来。
        """
        employee = await self._employee()
        day = await self._shift_id("白班")
        zone = await self._zone("案板")
        await self.store.set_rule(employee["id"], [day])
        await self.store.set_zone_default(employee["id"], day, zone)
        before = (await self._full_rows(employee["id"]))[TODAY]

        marked = await self.store.set_overrides_batch(
            "half_rest",
            items=[{"employee_id": employee["id"], "business_date": TODAY}],
            half_rest=True,
        )

        self.assertEqual(
            (marked["applied"], marked["skipped"], marked["employee_ids"]),
            (1, [], [employee["id"]]),
        )
        self.assertEqual((await self._half_rest(employee["id"]))[TODAY], 1)
        after = (await self._full_rows(employee["id"]))[TODAY]
        self.assertEqual(
            (after["shift_id"], after["zone_id"], after["source"], after["id"]),
            (before["shift_id"], before["zone_id"], before["source"], before["id"]),
        )
        # 不是一次覆盖：覆盖表仍是空的，周表那格「跟规则一样」。
        self.assertEqual(await self._overrides(), [])

        unmarked = await self.store.set_overrides_batch(
            "half_rest",
            items=[{"employee_id": employee["id"], "business_date": TODAY}],
            half_rest=False,
        )

        self.assertEqual(unmarked["applied"], 1)
        self.assertEqual((await self._half_rest(employee["id"]))[TODAY], 0)

    async def test_batch_half_rest_skips_days_without_a_shift(self):
        """没班次的天标不上半天休：休的那天、清空了的那天都逐格跳过并点名。

        与考勤表页 `half_rest_needs_shift` 同一句判据（那天得有结果行、且班次非空）；
        批量是逐格跳过，不是整笔拒绝。窗口那两道闸在它之前照旧生效。
        """
        employee = await self._employee()
        day = await self._shift_id("白班")
        await self.store.set_rule(employee["id"], [day])
        # 9/25 改成休（有结果行、班次空）；9/26 清空（连结果行都没有）。
        await self.store.set_override(employee["id"], "2026-09-25", is_rest=True)
        await self.store.set_overrides_batch(
            "void", items=[{"employee_id": employee["id"], "business_date": "2026-09-26"}]
        )

        result = await self.store.set_overrides_batch(
            "half_rest",
            items=[
                {"employee_id": employee["id"], "business_date": "2026-09-25"},
                {"employee_id": employee["id"], "business_date": "2026-09-26"},
                {"employee_id": employee["id"], "business_date": "2026-12-23"},  # 窗口外
                {"employee_id": employee["id"], "business_date": "2026-08-01"},  # 补记窗口外
                {"employee_id": employee["id"], "business_date": "2026-09-27"},
            ],
            half_rest=True,
        )

        self.assertEqual(result["applied"], 1)
        self.assertEqual(
            [(item["business_date"], item["reason"]) for item in result["skipped"]],
            [
                ("2026-09-25", "half_rest_needs_shift"),
                ("2026-09-26", "half_rest_needs_shift"),
                ("2026-12-23", "beyond_window"),
                ("2026-08-01", "past_day"),
            ],
        )
        flags = await self._half_rest(employee["id"])
        self.assertEqual((flags["2026-09-24"], flags["2026-09-27"]), (0, 1))

    async def test_restoring_a_day_clears_the_half_rest_flag(self):
        """回到规则 = 规则里没有半天休：`_restore_day` 写回规则行时把标志清 0。

        名单面板上「这天跟规则一样」的格子同时挂着「休半天」，是上一次手改留下的标志 ——
        退回规则之后不该还在。
        """
        employee = await self._employee()
        day = await self._shift_id("白班")
        night = await self._shift_id("夜班")
        await self.store.set_rule(employee["id"], [day])
        await self.store.set_override(employee["id"], TODAY, shift_id=night)
        await self.store.set_overrides_batch(
            "half_rest",
            items=[{"employee_id": employee["id"], "business_date": TODAY}],
            half_rest=True,
        )
        self.assertEqual((await self._half_rest(employee["id"]))[TODAY], 1)

        await self.store.set_overrides_batch(
            "restore", items=[{"employee_id": employee["id"], "business_date": TODAY}]
        )

        row = (await self._full_rows(employee["id"]))[TODAY]
        self.assertEqual((row["shift_id"], row["source"]), (day, "rule"))
        self.assertEqual((await self._half_rest(employee["id"]))[TODAY], 0)

    async def test_rule_change_does_not_wipe_an_overridden_day(self):
        """验收 6：改规则时已被覆盖的那天不被冲掉（一个字都不动，含 `updated_at`）。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        night = await self._shift_id("夜班")
        await self.store.set_rule(employee["id"], [day])
        await self.store.set_override(employee["id"], "2026-09-25", is_rest=True)
        stamp = (await self._full_rows(employee["id"]))["2026-09-25"]

        await self.store.set_rule(employee["id"], [night])  # 新规则：那天本该上夜班

        self.assertEqual((await self._full_rows(employee["id"]))["2026-09-25"], stamp)
        rows = {row["business_date"]: row for row in await self._rows(employee["id"])}
        self.assertEqual(rows["2026-09-24"]["shift_id"], night)
        self.assertEqual(rows["2026-09-25"]["shift_id"], None)
        self.assertEqual(rows["2026-09-26"]["shift_id"], night)

    async def test_clearing_the_rule_does_not_wipe_an_overridden_day(self):
        """验收 6（第二种规则变动）：删掉规则时，手改过的那天照样留着。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        night = await self._shift_id("夜班")
        await self.store.set_rule(employee["id"], [day])
        await self.store.set_override(employee["id"], "2026-09-25", shift_id=night)
        stamp = (await self._full_rows(employee["id"]))["2026-09-25"]

        await self.store.clear_rule(employee["id"])

        rows = await self._full_rows(employee["id"])
        # 规则铺的全撤了（今天及以后），只剩手改的那天。
        self.assertEqual(sorted(rows), ["2026-09-25"])
        self.assertEqual(rows["2026-09-25"], stamp)
        detail = await self.store.day_detail("2026-09-25")
        # 挂在夜班那组：`day_detail` 把所有在用的班次都列出来，`groups[0]` 可能是空组。
        people = {
            item["name"]: item
            for group in detail["groups"]
            for item in group["people"]
        }
        self.assertEqual(people["张三"]["overridden"], True)

    async def test_changing_the_fixed_zone_does_not_wipe_an_overridden_day(self):
        """验收 6（第三种规则变动）：改固定区时，手改过的那天也不动。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        zone = await self._zone("案板")
        other = await self._zone("凉菜")
        third = await self._zone("面点")
        await self.store.set_rule(employee["id"], [day])
        await self.store.set_zone_default(employee["id"], day, zone)
        await self.store.set_override(employee["id"], "2026-09-25", shift_id=day, zone_id=other)
        stamp = (await self._full_rows(employee["id"]))["2026-09-25"]

        await self.store.set_zone_default(employee["id"], day, third)

        # 手改那天照旧是「凉菜」（改的那一刻定下的），别的日子跟新的固定区走。
        self.assertEqual((await self._full_rows(employee["id"]))["2026-09-25"], stamp)
        zone_ids = await self._zone_ids(employee["id"])
        self.assertEqual((zone_ids["2026-09-25"], zone_ids["2026-09-24"]), (other, third))

    async def test_override_allows_the_backfill_window_and_refuses_older_days(self):
        """票 14：过去**30 天内**能补记（第 30 天可改），第 31 天拒（`past_day`）；
        未来那一头没动，仍是展开窗口（`beyond_window`）。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        night = await self._shift_id("夜班")
        await self.store.set_rule(employee["id"], [day])
        before = await self._full_rows(employee["id"])

        # 第 31 天（8/24，今天 9/24）：超出可补记窗口，写不了 —— 结果行一个字没动。
        with self.assertRaises(SchedulingError) as past:
            await self.store.set_override(employee["id"], "2026-08-24", shift_id=day)
        self.assertEqual(past.exception.code, "past_day")
        with self.assertRaises(SchedulingError) as beyond:
            await self.store.set_override(employee["id"], "2026-12-23", shift_id=day)
        self.assertEqual(beyond.exception.code, "beyond_window")
        with self.assertRaises(SchedulingError) as bad_date:
            await self.store.set_override(employee["id"], "9/25", shift_id=day)
        self.assertEqual(bad_date.exception.code, "invalid_business_date")
        self.assertEqual(await self._full_rows(employee["id"]), before)

        # 窗口的**边界是含的**：第 30 天（8/25）能补记 —— 那里于是多了一行 override。
        saved = await self.store.set_override(employee["id"], "2026-08-25", shift_id=night)
        self.assertEqual(saved["business_date"], "2026-08-25")
        self.assertEqual(
            (await self._full_rows(employee["id"]))["2026-08-25"]["source"], "override"
        )
        # 未来那一头的最后一天照样能改（边界含，跟展开的窗口同一口径）。
        self.assertEqual(
            (await self.store.set_override(employee["id"], LAST_DAY, is_rest=True))[
                "business_date"
            ],
            LAST_DAY,
        )

    async def test_set_override_refuses_a_day_with_an_approved_leave(self):
        """那天有已批的假就不许改班 / 改成休：与批量端点的 `leave_approved` 同一判据。

        请假批下来就是一条 `kind=leave` 的覆盖记录，覆盖记录本身就是那条假；再写一次
        会把 `kind` 换成 `manual`，审批记录与排班事实就对不上了。
        """
        employee = await self._employee()
        day = await self._shift_id("白班")
        night = await self._shift_id("夜班")
        await self.store.set_rule(employee["id"], [day])
        request = await self.store.submit_leave(employee["id"], "2026-09-25")
        await self.store.approve_request(request["id"])
        before = (await self.store.week_grid("2026-09-24"))["employees"][0]["cells"][
            "2026-09-25"
        ]
        self.assertEqual((before["scheduled"], before["shift_id"], before["leave"]), (True, None, True))

        for payload in ({"shift_id": night}, {"is_rest": True}):
            with self.subTest(payload=payload):
                with self.assertRaises(SchedulingError) as caught:
                    await self.store.set_override(employee["id"], "2026-09-25", **payload)
                self.assertEqual(caught.exception.code, "leave_approved")

        # 一个字节都没写：那天仍是批过的假，覆盖记录没被换成 manual / 班次。
        after = (await self.store.week_grid("2026-09-24"))["employees"][0]["cells"][
            "2026-09-25"
        ]
        self.assertEqual(after, before)
        rows = [
            row for row in await self._rows(employee["id"]) if row["business_date"] == "2026-09-25"
        ]
        self.assertEqual([(row["shift_id"], row["source"]) for row in rows], [(None, "override")])

        # 闸只挡那一天：别的日子照常能改。
        saved = await self.store.set_override(employee["id"], "2026-09-26", shift_id=night)
        self.assertEqual(saved["shift_id"], night)

    async def test_clearing_a_single_cell_refuses_an_approved_leave(self):
        """单格「撤销覆盖」不许抹掉已批的假：与批量清除 `leave_approved` 同一处判据。

        覆盖记录 `kind=leave` 就是那条被批准的假，删了它那天会按规则重写成上班，而
        `scheduling_requests` 里那条申请仍是 `approved` —— 审批记录与排班事实互相矛盾。
        批量清除一直返回 `skipped: leave_approved`，单格这条以前没有这道闸。
        """
        employee = await self._employee()
        day = await self._shift_id("白班")
        night = await self._shift_id("夜班")
        await self.store.set_rule(employee["id"], [day])
        request = await self.store.submit_leave(employee["id"], "2026-09-25")
        await self.store.approve_request(request["id"])
        before_detail = await self.store.day_detail("2026-09-25")
        before_overrides = await self._overrides()

        with self.assertRaises(SchedulingError) as caught:
            await self.store.clear_override(employee["id"], "2026-09-25")
        self.assertEqual(caught.exception.code, "leave_approved")

        # 一个字节都没写：还是请假那天，覆盖记录还是 kind=leave。
        self.assertEqual(await self.store.day_detail("2026-09-25"), before_detail)
        self.assertEqual(await self._overrides(), before_overrides)
        self.assertEqual([row["status"] for row in await self._requests()], ["approved"])

        # 批量清除对同一格一直就是这个口径（对照：两条路同一个词）。
        batch = await self.store.set_overrides_batch(
            "clear", items=[{"employee_id": employee["id"], "business_date": "2026-09-25"}]
        )
        self.assertEqual(
            [(item["reason"]) for item in batch["skipped"]], ["leave_approved"]
        )

    async def test_override_validates_its_own_payload(self):
        """「改成休」不能顺带带班次或区；改班次必须给班次；人、班次、区都得存在。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        zone = await self._zone("案板")
        await self.store.set_rule(employee["id"], [day])

        cases = [
            ({"is_rest": True, "shift_id": day}, "rest_with_details"),
            ({"is_rest": True, "zone_id": zone}, "rest_with_details"),
            ({}, "missing_shift"),
            ({"shift_id": 999}, "unknown_shift"),
            ({"shift_id": day, "zone_id": 999}, "unknown_zone"),
        ]
        for payload, code in cases:
            with self.subTest(code=code):
                with self.assertRaises(SchedulingError) as caught:
                    await self.store.set_override(employee["id"], "2026-09-25", **payload)
                self.assertEqual(caught.exception.code, code)
        with self.assertRaises(SchedulingError) as caught:
            await self.store.set_override(9999, "2026-09-25", shift_id=day)
        self.assertEqual(caught.exception.code, "unknown_employee")

        # 一次都没落盘：那天还是规则铺的，覆盖记录一条都没有。
        detail = await self.store.day_detail("2026-09-25")
        self.assertEqual(detail["groups"][0]["people"][0]["overridden"], False)
        days = (await self.store.month_calendar("2026-09"))["days"]
        self.assertEqual([d["overridden"] for d in days if d["business_date"] == "2026-09-25"], [0])

    async def test_a_ruleless_person_can_be_given_a_day_off_and_undo_leaves_nothing(self):
        """没有规则的人也能单改一天；撤掉之后那天回到「还没铺到」，不留空行。"""
        employee = await self._employee()
        self.assertEqual(await self._rows(employee["id"]), [])

        await self.store.set_override(employee["id"], "2026-09-25", is_rest=True)

        self.assertEqual(
            [
                (row["business_date"], row["shift_id"], row["source"])
                for row in await self._rows(employee["id"])
            ],
            [("2026-09-25", None, "override")],
        )
        await self.store.clear_override(employee["id"], "2026-09-25")
        self.assertEqual(await self._rows(employee["id"]), [])

    async def test_expand_brings_a_lost_override_row_back_from_the_record(self):
        """结果行丢了也照覆盖记录补回来 —— 记录才是「那天被改成什么」的真源。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        night = await self._shift_id("夜班")
        await self.store.set_rule(employee["id"], [day])
        await self.store.set_override(employee["id"], "2026-09-25", shift_id=night)
        await self.db._conn.execute(
            "DELETE FROM staff_assignments WHERE employee_id = ? AND business_date = ?",
            (employee["id"], "2026-09-25"),
        )
        await self.db._conn.commit()

        await self.store.expand(employee["id"])

        rows = {row["business_date"]: row for row in await self._rows(employee["id"])}
        self.assertEqual(
            (rows["2026-09-25"]["shift_id"], rows["2026-09-25"]["source"]), (night, "override")
        )
        self.assertEqual(rows["2026-09-26"]["shift_id"], day)  # 别的天照旧按规则

    # ── 启动期：班次表只在空的时候放默认值 ──────────────────────────────

    # ── 验收 5：请假申请（票 08） ────────────────────────────────────────

    async def test_a_pending_leave_request_touches_no_roster(self):
        """验收 1：员工能提一天或一段日期 —— 提的时候排班一个字不动。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        await self.store.set_rule(employee["id"], [day])
        before = await self._full_rows(employee["id"])

        # 2 天以上的假要提前 7 天（2026-10-29 用户裁定）：从 10/1 起请，离 9/24 正好 7 天。
        request = await self.store.submit_leave(
            employee["id"], "2026-10-01", "2026-10-02", "家里有事"
        )

        self.assertEqual(request["kind"], "leave")
        self.assertEqual(request["status"], "pending_manager")
        self.assertEqual(
            (
                request["start_date"],
                request["end_date"],
                request["note"],
                request["decided_at"],
            ),
            ("2026-10-01", "2026-10-02", "家里有事", None),
        )
        self.assertGreater(request["id"], 0)
        # 待批的申请不写排班：结果行快照（含 id）逐字节不变，也没有覆盖记录。
        self.assertEqual(await self._full_rows(employee["id"]), before)
        self.assertEqual(await self._overrides(), [])
        self.assertEqual(
            [row["status"] for row in await self._requests()], ["pending_manager"]
        )

    async def test_a_single_day_request_is_one_day_long(self):
        """验收 1 的前半句：「一天」就是 start = end，不是「从这天起一直请」。"""
        employee = await self._employee()

        request = await self.store.submit_leave(employee["id"], "2026-09-28")

        self.assertEqual(
            (request["start_date"], request["end_date"]),
            ("2026-09-28", "2026-09-28"),
        )

    async def test_after_ten_pm_tomorrow_cannot_be_asked(self):
        """22:00 之后不能再提次日的假或换班（2026-10-29 用户裁定）；当天的假照旧提得了。

        截止是「那一天的前一晚 22:00」：21:59 仍能提明天，22:00 整就关闸；后天起不受影响。
        同一天的假永远能提 —— 生病没法提前请，这条口子要留着。
        """
        employee = await self._employee()
        peer = await self._employee("13800138001", "李四")
        day = await self._shift_id("白班")
        await self.store.set_rule(employee["id"], [day])
        await self.store.set_rule(peer["id"], [day])

        # 21:59：明天的假、明天的换班都还提得了。
        self.fixed_now = datetime(2026, 9, 24, 21, 59, tzinfo=CHINA_TZ)
        self.assertEqual(
            (await self.store.submit_leave(employee["id"], "2026-09-25"))["start_date"],
            "2026-09-25",
        )
        self.assertEqual(
            (await self.store.submit_swap(employee["id"], peer["id"], "2026-09-25"))["status"],
            "pending_peer",
        )

        # 22:00：次日的两件事一起关闸，报「现在最早能提的那一天」（后天）。
        self.fixed_now = datetime(2026, 9, 24, 22, 0, tzinfo=CHINA_TZ)
        with self.assertRaises(SchedulingError) as leave:
            await self.store.submit_leave(employee["id"], "2026-09-25")
        self.assertEqual(leave.exception.code, "next_day_locked")
        self.assertEqual(leave.exception.args[0], "2026-09-26")
        with self.assertRaises(SchedulingError) as swap:
            await self.store.submit_swap(employee["id"], peer["id"], "2026-09-25")
        self.assertEqual(swap.exception.code, "next_day_locked")

        # 后天起照常；当天（临时生病）也照常。
        self.assertEqual(
            (await self.store.submit_leave(employee["id"], "2026-09-26"))["start_date"],
            "2026-09-26",
        )
        self.assertEqual(
            (await self.store.submit_leave(employee["id"], "2026-09-24"))["start_date"],
            "2026-09-24",
        )

    async def test_a_multi_day_leave_must_be_asked_seven_days_ahead(self):
        """2 天以上的假要提前 7 天（2026-10-29 用户裁定）：卡在边界上试一次。

        单日的假不受这一条管（它只被 22:00 那条截止管）；正好提前 7 天是收的。
        """
        employee = await self._employee()

        # 2 天，从 +6 天起请：拒，并报最早能起请的那一天（+7）。
        with self.assertRaises(SchedulingError) as too_soon:
            await self.store.submit_leave(employee["id"], "2026-09-30", "2026-10-01")
        self.assertEqual(too_soon.exception.code, "leave_too_soon")
        self.assertEqual(too_soon.exception.args[0], "2026-10-01")

        # 正好 +7 的 2 天：收。
        self.assertEqual(
            (await self.store.submit_leave(employee["id"], "2026-10-01", "2026-10-02"))["end_date"],
            "2026-10-02",
        )
        # 单日 +1：这条规矩不管它（22:00 之前照常提）。
        self.assertEqual(
            (await self.store.submit_leave(employee["id"], "2026-09-25"))["start_date"],
            "2026-09-25",
        )

    async def test_a_leave_request_validates_its_dates_and_note(self):
        """四道闸（格式 / 顺序 / 过去 / 窗口外）+ 事由长度；被拒的申请不留半行。"""
        employee = await self._employee()
        cases = [
            (("",), "missing_day"),
            (("2026-9-28",), "invalid_business_date"),
            (("2026-09-29", "2026-09-28"), "bad_range"),
            (("2026-09-23",), "past_leave"),
            ((LAST_DAY, "2026-12-23"), "beyond_leave"),
        ]
        for args, code in cases:
            with self.subTest(code=code):
                with self.assertRaises(SchedulingError) as caught:
                    await self.store.submit_leave(employee["id"], *args)
                self.assertEqual(caught.exception.code, code)
        # 窗口外那句话报**真实的窗口末日**（票 07 复核 P4 的口径），不写死 90 天。
        with self.assertRaises(SchedulingError) as beyond:
            await self.store.submit_leave(employee["id"], "2026-12-23")
        self.assertEqual(beyond.exception.args[0], LAST_DAY)
        with self.assertRaises(SchedulingError) as long_note:
            await self.store.submit_leave(employee["id"], "2026-09-28", note="家" * 51)
        self.assertEqual(long_note.exception.code, "note_too_long")
        with self.assertRaises(SchedulingError) as stranger:
            await self.store.submit_leave(987654, "2026-09-28")
        self.assertEqual(stranger.exception.code, "unknown_employee")
        self.assertEqual(await self._requests(), [])

        # 事由正好 50 字是收的；空白事由当没写（不给一句「 」的备注）。
        full = await self.store.submit_leave(employee["id"], "2026-09-28", note="家" * 50)
        self.assertEqual(len(full["note"]), 50)
        blank = await self.store.submit_leave(employee["id"], "2026-09-29", note="   ")
        self.assertIsNone(blank["note"])

    async def test_a_range_that_starts_in_the_past_is_now_blocked_by_the_lead_time(self):
        """从昨天跨到今天的一段：以前提得了（只按末日判），现在先被「2 天以上提前 7 天」挡住。

        2026-10-29 用户的裁定把这条路走死了：2 天以上的假必须从现在往后 7 天起，过去
        的日子再也掺不进来。**「过去请不了假」的基准没有变**（仍是末日 `last < today`）
        —— 这里用「单日今天」把那条边从另一侧钉住：first == last == today 照样提得了，
        更早的单日仍然是 `past_leave`。
        """
        employee = await self._employee()
        await self.store.set_rule(employee["id"], [await self._shift_id("白班")])

        with self.assertRaises(SchedulingError) as too_soon:
            await self.store.submit_leave(employee["id"], "2026-09-23", "2026-09-25")
        self.assertEqual(too_soon.exception.code, "leave_too_soon")
        self.assertEqual(too_soon.exception.args[0], "2026-10-01")

        # 今天那一天仍然提得了（当天的假是「临时生病」那条口子）。
        today_leave = await self.store.submit_leave(employee["id"], TODAY)
        self.assertEqual(today_leave["start_date"], TODAY)
        # 更早的单日：还是 past_leave（基准是末日，不是「整段都在过去」）。
        with self.assertRaises(SchedulingError) as past:
            await self.store.submit_leave(employee["id"], "2026-09-23")
        self.assertEqual(past.exception.code, "past_leave")

    async def test_the_owner_can_take_back_a_request_that_is_not_decided(self):
        """验收 1 的后半句：撤回自己还没被批的申请；别人的、批过的都撤不动。"""
        owner = await self._employee("13800138001", "李四")
        other = await self._employee("13800138002", "王五")
        request = await self.store.submit_leave(owner["id"], "2026-09-28")

        # 别人的申请一律当作「不存在」：不告诉调用方「这条在，但不是你的」。
        with self.assertRaises(SchedulingError) as stranger:
            await self.store.cancel_request(other["id"], request["id"])
        self.assertEqual(stranger.exception.code, "unknown_request")

        cancelled = await self.store.cancel_request(owner["id"], request["id"])

        self.assertEqual(cancelled["status"], "cancelled")
        self.assertIsNotNone(cancelled["decided_at"])
        self.assertEqual([row["status"] for row in await self._requests()], ["cancelled"])
        # 状态机只往前走：撤回过的撤不了、也批不了。
        with self.assertRaises(SchedulingError) as again:
            await self.store.cancel_request(owner["id"], request["id"])
        self.assertEqual(again.exception.code, "request_not_pending")
        with self.assertRaises(SchedulingError) as late:
            await self.store.approve_request(request["id"])
        self.assertEqual(late.exception.code, "request_not_pending")
        with self.assertRaises(SchedulingError) as unknown:
            await self.store.approve_request(987654)
        self.assertEqual(unknown.exception.code, "unknown_request")

    async def test_the_inbox_previews_who_is_left_on_each_shift(self):
        """验收 2/3：待办列着等他批的请假，并摊开「批了以后每个班次还剩几个人」。"""
        leaver = await self._employee("13800138001", "李四")
        stayer = await self._employee("13800138002", "王五")
        await self._employee("13800138003", "赵六")  # 没配规则 → 待办里的新人
        day = await self._shift_id("白班")
        night = await self._shift_id("夜班")
        await self.store.set_rule(leaver["id"], [day])
        await self.store.set_rule(stayer["id"], [day])
        # 2 天以上的假要提前 7 天（2026-10-29 用户裁定）：从 10/1 起请。
        await self.store.submit_leave(leaver["id"], "2026-10-01", "2026-10-02", "家里有事")

        inbox = await self.store.inbox()

        self.assertEqual(inbox["today"], TODAY)
        self.assertEqual([person["name"] for person in inbox["without_rule"]], ["赵六"])
        self.assertEqual(len(inbox["requests"]), 1)
        card = inbox["requests"][0]
        self.assertEqual(
            (card["employee_name"], card["note"], card["start_date"], card["end_date"]),
            ("李四", "家里有事", "2026-10-01", "2026-10-02"),
        )
        self.assertEqual(
            [item["business_date"] for item in card["days"]],
            ["2026-10-01", "2026-10-02"],
        )
        for item in card["days"]:
            with self.subTest(day=item["business_date"]):
                self.assertEqual(
                    (item["scheduled"], item["past"], item["current_shift_name"]),
                    (True, False, "白班"),
                )
                # 那天本来只有白班有人：批了李四之后白班只剩王五；
                # 夜班那天一个人都没有，就不往卡上堆一行「0 人」。
                self.assertEqual(
                    item["after"],
                    [{"shift_id": day, "shift_name": "白班", "count": 1}],
                )
                self.assertNotIn(
                    night, [shift["shift_id"] for shift in item["after"]]
                )

    async def test_a_ruleless_person_can_ask_for_leave(self):
        """没配规则的人也能请假：那天本来就「还没排到」，批了照样记成请假。"""
        newcomer = await self._employee()
        request = await self.store.submit_leave(newcomer["id"], "2026-09-28")

        card = (await self.store.inbox())["requests"][0]
        self.assertEqual((card["days"][0]["scheduled"], card["days"][0]["after"]), (False, []))

        await self.store.approve_request(request["id"])

        detail = await self.store.day_detail("2026-09-28")
        self.assertEqual(
            [(person["name"], person["leave"]) for person in detail["off_people"]],
            [("张三", True)],
        )

    async def test_approving_a_leave_turns_those_days_into_leave(self):
        """验收 5：批了以后那几天变成请假，和本来就休「看得出区别」。"""
        leaver = await self._employee("13800138001", "李四")
        rester = await self._employee("13800138002", "王五")
        stayer = await self._employee("13800138003", "赵六")
        day = await self._shift_id("白班")
        await self.store.set_rule(leaver["id"], [day])
        await self.store.set_rule(rester["id"], [day, None])  # 9/25 本来就休
        await self.store.set_rule(stayer["id"], [day])
        request = await self.store.submit_leave(
            leaver["id"], "2026-10-01", "2026-10-02", "家里有事"
        )
        rester_before = await self._full_rows(rester["id"])

        approved = await self.store.approve_request(request["id"])

        self.assertEqual(
            (approved["status"], approved["applied_days"], approved["skipped_days"]),
            ("approved", ["2026-10-01", "2026-10-02"], []),
        )
        self.assertIsNotNone(approved["decided_at"])
        # 覆盖记录是「这天为什么没有班」的唯一判据：kind=leave、班次与区都是空。
        self.assertEqual(
            await self._overrides(),
            [
                {
                    "employee_id": leaver["id"],
                    "business_date": day_key,
                    "shift_id": None,
                    "zone_id": None,
                    "kind": "leave",
                }
                for day_key in ("2026-10-01", "2026-10-02")
            ],
        )
        # 结果行照旧走票 07 那条路：没有班次，来源是覆盖。
        self.assertEqual(
            [
                (row["shift_id"], row["source"])
                for row in await self._rows(leaver["id"])
                if row["business_date"] in ("2026-10-01", "2026-10-02")
            ],
            [(None, "override"), (None, "override")],
        )
        first = await self.store.day_detail("2026-10-01")
        self.assertEqual([person["name"] for person in first["groups"][0]["people"]], ["赵六"])
        self.assertEqual((first["total"], first["off_count"]), (1, 2))
        # 两位「这天没有班」的人：请假的 leave=True，本来就休的 leave=False。
        self.assertEqual(
            {person["name"]: (person["leave"], person["overridden"]) for person in first["off_people"]},
            {"李四": (True, True), "王五": (False, False)},
        )
        # 第二天王五本来就上班：请假只盖住申请的那几天，不碰别人、也不碰别的日子。
        second = await self.store.day_detail("2026-10-02")
        self.assertEqual(
            [person["name"] for person in second["groups"][0]["people"]], ["王五", "赵六"]
        )
        self.assertEqual(await self._full_rows(rester["id"]), rester_before)
        # 批过的不能再批。
        with self.assertRaises(SchedulingError) as again:
            await self.store.approve_request(request["id"])
        self.assertEqual(again.exception.code, "request_not_pending")
        # 员工页与员工月历上，那天是「请假」而不是「休」。`my_days` 是从**今天**起往后
        # 看的那几格：把钟挪到那一天，10/1 才在窗口里（批的时候还是 9/24）。
        self.fixed_now = datetime(2026, 10, 1, 10, 0, tzinfo=CHINA_TZ)
        mine = await self.store.my_days(leaver["id"])
        by_date = {item["business_date"]: item for item in mine["days"]}
        self.assertEqual(
            (
                by_date["2026-10-01"]["leave"],
                by_date["2026-10-01"]["shift_id"],
                by_date["2026-10-01"]["scheduled"],
            ),
            (True, None, True),
        )
        month = await self.store.my_month(leaver["id"], "2026-10")
        cell = {item["business_date"]: item for item in month["days"]}["2026-10-01"]
        self.assertTrue(cell["leave"])

    async def test_rejecting_a_leave_leaves_every_row_untouched(self):
        """验收 6：驳回后排班一个字不变。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        await self.store.set_rule(employee["id"], [day])
        before = await self._full_rows(employee["id"])
        # 2 天以上的假要提前 7 天（2026-10-29 用户裁定）：从 10/1 起请。
        request = await self.store.submit_leave(employee["id"], "2026-10-01", "2026-10-02")

        rejected = await self.store.reject_request(request["id"])

        self.assertEqual(rejected["status"], "rejected")
        self.assertIsNotNone(rejected["decided_at"])
        self.assertEqual(await self._full_rows(employee["id"]), before)
        self.assertEqual(await self._overrides(), [])
        self.assertEqual([row["status"] for row in await self._requests()], ["rejected"])
        with self.assertRaises(SchedulingError) as late:
            await self.store.approve_request(request["id"])
        self.assertEqual(late.exception.code, "request_not_pending")

    async def test_the_owner_sees_where_each_request_stands(self):
        """验收 8：员工看得到自己每条申请到哪一步 —— 而且只看得到自己的。"""
        owner = await self._employee("13800138001", "李四")
        other = await self._employee("13800138002", "王五")
        first = await self.store.submit_leave(owner["id"], "2026-09-28")
        # 2 天的那条：要提前 7 天（2026-10-29 用户裁定），所以从 10/1 起。
        second = await self.store.submit_leave(owner["id"], "2026-10-01", "2026-10-02")
        await self.store.reject_request(second["id"])
        self.fixed_now = datetime(2026, 9, 25, 10, 0, tzinfo=CHINA_TZ)
        await self.store.approve_request(first["id"])

        mine = await self.store.my_requests(owner["id"])

        self.assertEqual(mine["today"], "2026-09-25")
        # 新的在前：后提的那条（已驳回）排在上面；时间戳是同一条时钟，靠 id 定序。
        self.assertEqual(
            [(row["id"], row["status"]) for row in mine["requests"]],
            [(second["id"], "rejected"), (first["id"], "approved")],
        )
        self.assertTrue(all(row["decided_at"] for row in mine["requests"]))
        self.assertEqual((await self.store.my_requests(other["id"]))["requests"], [])

        pending = await self.store.submit_leave(other["id"], "2026-10-01")

        self.assertEqual(pending["status"], "pending_manager")
        self.assertEqual(
            [
                (row["status"], row["decided_at"])
                for row in (await self.store.my_requests(other["id"]))["requests"]
            ],
            [("pending_manager", None)],
        )

    async def test_a_late_approval_does_not_rewrite_past_days(self):
        """批得晚了：过去那几天不补写（批准只写今天与以后），申请照样记成已批准。

        这跟店长手改的 30 天回溯窗口（票 14）是两条路：批准一条**申请**晚了就是晚了，
        申请里的过去那几天留在原地。
        """
        employee = await self._employee()
        day = await self._shift_id("白班")
        await self.store.set_rule(employee["id"], [day])
        # 2 天以上的假要提前 7 天（2026-10-29 用户裁定）：从 10/1 起请，之后再让日子过去。
        request = await self.store.submit_leave(employee["id"], "2026-10-01", "2026-10-02")
        before = await self._full_rows(employee["id"])

        self.fixed_now = datetime(2026, 10, 3, 10, 0, tzinfo=CHINA_TZ)
        approved = await self.store.approve_request(request["id"])

        self.assertEqual(
            (approved["status"], approved["applied_days"], approved["skipped_days"]),
            ("approved", [], ["2026-10-01", "2026-10-02"]),
        )
        self.assertEqual(await self._full_rows(employee["id"]), before)
        self.assertEqual(await self._overrides(), [])
        # 那两天他是上班的：「批了」只记在申请上，不假装改过历史。
        detail = await self.store.day_detail("2026-10-02")
        self.assertEqual(
            [person["name"] for person in detail["groups"][0]["people"]], ["张三"]
        )

    async def test_leave_marks_fall_back_to_rest_when_overrides_are_missing(self):
        """0007 没应用时：请假的标记读不出来，当日分工与员工页照常（那天按「休」显示）。"""
        employee = await self._employee()
        request = await self.store.submit_leave(employee["id"], "2026-09-28")
        await self.store.approve_request(request["id"])

        await self.db._conn.execute(
            "ALTER TABLE scheduling_overrides RENAME TO scheduling_overrides_tmp"
        )
        await self.db._conn.commit()
        try:
            detail = await self.store.day_detail("2026-09-28")
            self.assertEqual(
                [(person["name"], person["leave"]) for person in detail["off_people"]],
                [("张三", False)],
            )
            mine = await self.store.my_days(employee["id"])
            self.assertFalse(any(item["leave"] for item in mine["days"]))
        finally:
            await self.db._conn.execute(
                "ALTER TABLE scheduling_overrides_tmp RENAME TO scheduling_overrides"
            )
            await self.db._conn.commit()

    # ── 验收 5：换班申请（票 09）────────────────────────────────────────
    #
    # 换班比请假多一道门：**先过对方**。所以下面既断言状态机（等对方 → 等店长 → 批），
    # 也断言「对方还没点的时候店长看不到这条」，还要断言批了以后两个人的班对调、
    # 工作区跟着各自的新班次走。

    async def _two_people(self):
        """两个人：张三白班、李四夜班（都从今天起每天）。"""
        first = await self._employee()
        second = await self._employee(phone="13800138001", name="李四")
        day = await self._shift_id("白班")
        night = await self._shift_id("夜班")
        await self.store.set_rule(first["id"], [day])
        await self.store.set_rule(second["id"], [night])
        return first, second, day, night

    async def test_a_swap_request_waits_for_the_other_side(self):
        """验收 1/3：提一条换班先落在「等对方」；对方没点之前店长待办里看不到。"""
        first, second, day, night = await self._two_people()
        before_first = await self._full_rows(first["id"])
        before_second = await self._full_rows(second["id"])

        request = await self.store.submit_swap(first["id"], second["id"], "2026-09-25")

        self.assertEqual(
            (request["kind"], request["status"], request["start_date"], request["end_date"]),
            ("swap", "pending_peer", "2026-09-25", "2026-09-25"),
        )
        self.assertIsNone(request["decided_at"])
        self.assertEqual(await self._peer_of(request["id"]), second["id"])
        # 申请本身不碰排班：两个人的结果行一个字不变，覆盖表还是空的。
        self.assertEqual(await self._full_rows(first["id"]), before_first)
        self.assertEqual(await self._full_rows(second["id"]), before_second)
        self.assertEqual(await self._overrides(), [])
        # 验收 3：对方还没点，店长的待办里没有这条。
        self.assertEqual((await self.store.inbox())["requests"], [])

    async def test_the_other_side_agrees_and_then_the_manager_sees_it(self):
        """验收 4 的前半步：对方同意 → 进店长待办，卡上摊开两个人那天的班。"""
        first, second, day, night = await self._two_people()
        request = await self.store.submit_swap(first["id"], second["id"], "2026-09-25")

        answered = await self.store.answer_swap(second["id"], request["id"], True)

        self.assertEqual(answered["status"], "pending_manager")
        cards = (await self.store.inbox())["requests"]
        self.assertEqual(len(cards), 1)
        card = cards[0]
        self.assertEqual(
            (card["kind"], card["employee_name"], card["peer_name"]),
            ("swap", "张三", "李四"),
        )
        self.assertEqual(
            [
                (
                    day_card["business_date"],
                    day_card["scheduled"],
                    day_card["current_shift_name"],
                    day_card["peer_scheduled"],
                    day_card["peer_shift_name"],
                )
                for day_card in card["days"]
            ],
            [("2026-09-25", True, "白班", True, "夜班")],
        )
        # 验收 7：申请人自己看得到这条卡在谁那里（对方点头之后就轮到店长）。
        mine = (await self.store.my_requests(first["id"]))["requests"][0]
        self.assertEqual((mine["status"], mine["peer_name"]), ("pending_manager", "李四"))

    async def test_the_other_side_sees_the_request_with_both_shifts(self):
        """验收 2/7：对方在手机上看到「谁、哪天、他那天什么班、我那天什么班」。"""
        first, second, day, night = await self._two_people()
        request = await self.store.submit_swap(first["id"], second["id"], "2026-09-25")

        card = (await self.store.my_requests(second["id"]))["incoming"][0]

        self.assertEqual(
            (
                card["id"],
                card["employee_name"],
                card["their_scheduled"],
                card["their_shift_name"],
                card["my_scheduled"],
                card["my_shift_name"],
            ),
            (request["id"], "张三", True, "白班", True, "夜班"),
        )
        # 申请人自己那边没有「等我回应」；对方回过之后，那条也从「等我回应」里出去。
        self.assertEqual((await self.store.my_requests(first["id"]))["incoming"], [])
        await self.store.answer_swap(second["id"], request["id"], True)
        self.assertEqual((await self.store.my_requests(second["id"]))["incoming"], [])

    async def test_a_refusal_ends_it_without_the_manager(self):
        """验收 2：对方拒绝 → 这件事到此为止，店长看不到、排班一个字不改。"""
        first, second, day, night = await self._two_people()
        request = await self.store.submit_swap(first["id"], second["id"], "2026-09-25")
        before_first = await self._full_rows(first["id"])
        before_second = await self._full_rows(second["id"])

        refused = await self.store.answer_swap(second["id"], request["id"], False)

        self.assertEqual(refused["status"], "rejected")
        self.assertIsNotNone(refused["decided_at"])
        self.assertEqual((await self.store.inbox())["requests"], [])
        self.assertEqual(await self._full_rows(first["id"]), before_first)
        self.assertEqual(await self._full_rows(second["id"]), before_second)
        self.assertEqual(await self._overrides(), [])
        # 回过的不能再回；不是问我的当作不存在（申请人自己去「同意」也不行）。
        with self.assertRaises(SchedulingError) as again:
            await self.store.answer_swap(second["id"], request["id"], True)
        self.assertEqual(again.exception.code, "request_not_pending")
        with self.assertRaises(SchedulingError) as stranger:
            await self.store.answer_swap(first["id"], request["id"], True)
        self.assertEqual(stranger.exception.code, "unknown_request")
        # 店长也批不动它：它从来没进过待批那一档。
        with self.assertRaises(SchedulingError) as denied:
            await self.store.approve_request(request["id"])
        self.assertEqual(denied.exception.code, "request_not_pending")

    async def test_approval_swaps_the_two_shifts_and_the_zones_follow(self):
        """验收 4/5：批了两个人那天的班对调，工作区跟着各自的**新**班次走。"""
        first, second, day, night = await self._two_people()
        board = await self._zone("案板")
        cold = await self._zone("凉菜")
        pastry = await self._zone("面点")
        # 每人两个班次各配一个区：换完之后取的是新班次那个区，不是原来那个。
        await self.store.set_zone_default(first["id"], day, board)
        await self.store.set_zone_default(first["id"], night, cold)
        await self.store.set_zone_default(second["id"], day, pastry)
        await self.store.set_zone_default(second["id"], night, board)
        await self.store.set_rule(first["id"], [day])
        await self.store.set_rule(second["id"], [night])

        request = await self.store.submit_swap(first["id"], second["id"], "2026-09-25")
        await self.store.answer_swap(second["id"], request["id"], True)
        approved = await self.store.approve_request(request["id"])

        self.assertEqual(
            (approved["status"], approved["applied_days"], approved["skipped_days"]),
            ("approved", ["2026-09-25"], []),
        )
        mine = {row["business_date"]: row for row in await self._rows(first["id"])}
        theirs = {row["business_date"]: row for row in await self._rows(second["id"])}
        self.assertEqual(
            (mine["2026-09-25"]["shift_id"], mine["2026-09-25"]["source"]), (night, "override")
        )
        self.assertEqual(
            (theirs["2026-09-25"]["shift_id"], theirs["2026-09-25"]["source"]),
            (day, "override"),
        )
        # 换的是那一天：前后两天照旧。
        self.assertEqual((mine["2026-09-24"]["shift_id"], mine["2026-09-26"]["shift_id"]), (day, day))
        self.assertEqual(
            (theirs["2026-09-24"]["shift_id"], theirs["2026-09-26"]["shift_id"]), (night, night)
        )
        # 覆盖记的是 `swap`：跟店长手改（`manual`）、请假（`leave`）在同一张表里分得开。
        self.assertEqual(
            await self._overrides(),
            [
                {
                    "employee_id": first["id"],
                    "business_date": "2026-09-25",
                    "shift_id": night,
                    "zone_id": cold,
                    "kind": "swap",
                },
                {
                    "employee_id": second["id"],
                    "business_date": "2026-09-25",
                    "shift_id": day,
                    "zone_id": pastry,
                    "kind": "swap",
                },
            ],
        )
        zones_mine = await self._zone_ids(first["id"])
        zones_theirs = await self._zone_ids(second["id"])
        self.assertEqual((zones_mine["2026-09-25"], zones_mine["2026-09-24"]), (cold, board))
        self.assertEqual(
            (zones_theirs["2026-09-25"], zones_theirs["2026-09-24"]), (pastry, board)
        )
        # 当日分工也跟着换：那天白班上的是李四（在他白班那个区里）。
        self.assertEqual(
            [
                (person["name"], person["zone"])
                for person in (await self.store.day_detail("2026-09-25"))["groups"][0]["people"]
            ],
            [("李四", "面点")],
        )

    async def test_a_swap_with_someone_who_is_off_that_day(self):
        """对方那天本来就休：批了他接走这个班，提的人那天空出来（这也是一种换班）。"""
        first = await self._employee()
        second = await self._employee(phone="13800138001", name="李四")
        day = await self._shift_id("白班")
        await self.store.set_rule(first["id"], [day])
        await self.store.set_rule(second["id"], [None])  # 李四天天休
        pastry = await self._zone("面点")
        await self.store.set_zone_default(second["id"], day, pastry)

        request = await self.store.submit_swap(first["id"], second["id"], "2026-09-25")
        await self.store.answer_swap(second["id"], request["id"], True)
        await self.store.approve_request(request["id"])

        mine = {row["business_date"]: row for row in await self._rows(first["id"])}
        theirs = {row["business_date"]: row for row in await self._rows(second["id"])}
        self.assertEqual(
            (mine["2026-09-25"]["shift_id"], mine["2026-09-25"]["source"]), (None, "override")
        )
        self.assertEqual(
            (theirs["2026-09-25"]["shift_id"], theirs["2026-09-25"]["source"]),
            (day, "override"),
        )
        # 李四接的是白班 → 区按他白班的固定区（他接过来的班次），不是「休」那个空值。
        self.assertEqual((await self._zone_ids(second["id"]))["2026-09-25"], pastry)
        detail = await self.store.day_detail("2026-09-25")
        self.assertEqual([person["name"] for person in detail["groups"][0]["people"]], ["李四"])

    async def test_a_swap_never_touches_an_approved_leave(self):
        """换班不许碰已批的假：提的人那天得真有班次，批准时两边都查一次 `_leave_ids`。

        两条缺口各守一处 ——
        ① 申请人那天是请假（有行、`shift_id` 空）：`submit_swap` 只能判「有没有行」时
           会把这一天也放进来，现在拒绝（`nothing_to_swap`）；
        ② 对方那天批过假：批准时写下去会用 `kind=swap` 把 `kind=leave` 盖掉，对方从
           「请假」变成来上申请人的班，而申请表里那条假仍是 `approved` —— 现在整笔拒绝
           （`leave_approved`，与批量清除 / 单格撤销同一个词）。
        """
        first, second, day, night = await self._two_people()

        # ① 申请人自己那天是请假：手上没有班可换。
        own_leave = await self.store.submit_leave(first["id"], "2026-09-25")
        await self.store.approve_request(own_leave["id"])
        with self.assertRaises(SchedulingError) as nothing:
            await self.store.submit_swap(first["id"], second["id"], "2026-09-25")
        self.assertEqual(nothing.exception.code, "nothing_to_swap")

        # ② 对方那天是请假：对方可以点头（那一步还不动排班），店长批准时被拦下。
        peer_leave = await self.store.submit_leave(second["id"], "2026-09-28")
        await self.store.approve_request(peer_leave["id"])
        swap = await self.store.submit_swap(first["id"], second["id"], "2026-09-28")
        await self.store.answer_swap(second["id"], swap["id"], True)
        with self.assertRaises(SchedulingError) as caught:
            await self.store.approve_request(swap["id"])
        self.assertEqual(caught.exception.code, "leave_approved")

        # 一个字节都没写：李四还是请假，张三还是白班，那条换班还等在店长待办里。
        detail = await self.store.day_detail("2026-09-28")
        self.assertEqual(
            [person["id"] for person in detail["off_people"] if person["leave"]],
            [second["id"]],
        )
        self.assertEqual(await self._day_shift(first["id"], "2026-09-28"), day)
        self.assertEqual(
            [(row["kind"], row["status"]) for row in await self._requests()],
            [("leave", "approved"), ("leave", "approved"), ("swap", "pending_manager")],
        )

    async def test_a_swap_validates_its_people_and_its_day(self):
        """每道闸各说各的：跟自己换、缺人、人不在了、没选日期、过去、太远、那天没班。"""
        first, second, day, night = await self._two_people()
        stranger = await self._employee(phone="13800138009", name="赵六")
        pending = await self.accounts.register("13800138008", PASSWORD, "钱七")

        cases = [
            ((first["id"], first["id"], "2026-09-25"), "swap_with_self"),
            ((first["id"], None, "2026-09-25"), "missing_peer"),
            ((first["id"], 987654, "2026-09-25"), "unknown_peer"),
            ((first["id"], pending["id"], "2026-09-25"), "peer_unavailable"),
            ((first["id"], second["id"], ""), "missing_swap_day"),
            ((first["id"], second["id"], "2026-9-25"), "invalid_business_date"),
            ((first["id"], second["id"], "2026-09-23"), "past_swap"),
            ((stranger["id"], first["id"], "2026-09-25"), "nothing_to_swap"),
        ]
        for args, code in cases:
            with self.subTest(code=code):
                with self.assertRaises(SchedulingError) as caught:
                    await self.store.submit_swap(*args)
                self.assertEqual(caught.exception.code, code)
        # 窗口末日之后：报的是真实的末日（不把 90 天写死进文案）。
        with self.assertRaises(SchedulingError) as far:
            await self.store.submit_swap(first["id"], second["id"], "2026-12-23")
        self.assertEqual((far.exception.code, far.exception.args[0]), ("beyond_swap", LAST_DAY))
        # 事由跟请假共用一条上限。
        with self.assertRaises(SchedulingError) as long_note:
            await self.store.submit_swap(
                first["id"], second["id"], "2026-09-26", "长" * (MAX_REQUEST_NOTE + 1)
            )
        self.assertEqual(long_note.exception.code, "note_too_long")
        # 被挡下来的都没落库。
        self.assertEqual(await self._requests(), [])

    async def test_asking_the_same_thing_twice_is_refused(self):
        """同一天同一个人只挂一条：对方手机上不该出现两条一样的请求。"""
        first, second, day, night = await self._two_people()
        other = await self._employee(phone="13800138002", name="王五")
        await self.store.set_rule(other["id"], [night])
        request = await self.store.submit_swap(first["id"], second["id"], "2026-09-25")

        with self.assertRaises(SchedulingError) as caught:
            await self.store.submit_swap(first["id"], second["id"], "2026-09-25")
        self.assertEqual(caught.exception.code, "already_asked")
        # 换一天、换个人都还能提（挡的是「同时挂着两条一样的」）。
        self.assertEqual(
            (await self.store.submit_swap(first["id"], other["id"], "2026-09-25"))["status"],
            "pending_peer",
        )
        self.assertEqual(
            (await self.store.submit_swap(first["id"], second["id"], "2026-09-26"))["status"],
            "pending_peer",
        )
        # 撤掉之后可以再提同一条：挡的是「同时挂着」，不是「这辈子只能提一次」。
        await self.store.cancel_request(first["id"], request["id"])
        self.assertEqual(
            (await self.store.submit_swap(first["id"], second["id"], "2026-09-25"))["status"],
            "pending_peer",
        )

    async def test_a_third_person_cannot_cut_in_on_a_pending_swap(self):
        """A 与 B 那天还挂着一条换班（没批）时，C 来找 A 或 B 都不成立（2026-10-29 用户裁定）。

        要挡住的是「一个人一天被卷进两件换班的事」：批下来 A 那天要同时对上两边的班，
        店长那边也会收到两张交叉的卡。拒绝时还得说清「谁 和 谁、到哪一步了」——
        前端拿这句话弹窗，光说一句「不行」等于没说。
        """
        first, second, day, _night = await self._two_people()
        third = await self._employee(phone="13800138006", name="王五")
        await self.store.set_rule(third["id"], [day])
        request = await self.store.submit_swap(first["id"], second["id"], "2026-09-25")

        for peer in (first, second):
            with self.subTest(peer=peer["name"]):
                with self.assertRaises(SchedulingError) as caught:
                    await self.store.submit_swap(third["id"], peer["id"], "2026-09-25")
                self.assertEqual(caught.exception.code, "peer_in_swap")
                detail = caught.exception.args[0]
                self.assertIn(first["name"], detail)
                self.assertIn(second["name"], detail)
                self.assertIn("还在等对方同意", detail)

        # 对方点了同意、那条还挂在店长待办时，一样挡住；只是那句话换成「还在等店长批」。
        await self.store.answer_swap(second["id"], request["id"], True)
        with self.assertRaises(SchedulingError) as queued:
            await self.store.submit_swap(third["id"], first["id"], "2026-09-25")
        self.assertEqual(queued.exception.code, "peer_in_swap")
        self.assertIn("还在等管理员批", queued.exception.args[0])

        # 换一天不受影响：挡的是「那天这个人」，不是「这个人」。
        self.assertEqual(
            (await self.store.submit_swap(third["id"], first["id"], "2026-09-26"))["status"],
            "pending_peer",
        )

    async def test_a_pending_swap_stops_blocking_once_it_is_settled(self):
        """拒绝了就放行：挡的是「还挂着」，不是「这天他们换过」。"""
        first, second, day, _night = await self._two_people()
        third = await self._employee(phone="13800138006", name="王五")
        await self.store.set_rule(third["id"], [day])
        request = await self.store.submit_swap(first["id"], second["id"], "2026-09-25")
        await self.store.answer_swap(second["id"], request["id"], False)

        self.assertEqual(
            (await self.store.submit_swap(third["id"], first["id"], "2026-09-25"))["status"],
            "pending_peer",
        )

    async def test_asking_again_is_refused_while_the_first_one_is_still_queued(self):
        """对方点头之后那条还挂在店长那儿：再提一条同人同日，店长会看到两张同一天的卡。"""
        first, second, day, night = await self._two_people()
        request = await self.store.submit_swap(first["id"], second["id"], "2026-09-25")
        await self.store.answer_swap(second["id"], request["id"], True)

        with self.assertRaises(SchedulingError) as caught:
            await self.store.submit_swap(first["id"], second["id"], "2026-09-25")
        self.assertEqual(caught.exception.code, "already_asked")
        # 撤掉之后同一对同一天可以再提：挡的是「还挂着」，不是「提过」。
        await self.store.cancel_request(first["id"], request["id"])
        self.assertEqual(
            (await self.store.submit_swap(first["id"], second["id"], "2026-09-25"))["status"],
            "pending_peer",
        )

    async def test_the_database_is_the_last_gate_against_a_double_submit(self):
        """那次扫描在写锁外（`submit_swap` 只有 `@_needs_migration`）：把它挡掉，
        同一瞬间挤进来的第二条必须被 0009 的局部唯一索引拦下，而且报同一句人话。"""
        first, second, day, night = await self._two_people()
        await self.store.submit_swap(first["id"], second["id"], "2026-09-25")

        async def nothing(self, **_kwargs):
            return []

        with mock.patch.object(SchedulingStore, "_request_rows", nothing):
            with self.assertRaises(SchedulingError) as caught:
                await self.store.submit_swap(first["id"], second["id"], "2026-09-25")
        self.assertEqual(caught.exception.code, "already_asked")

    async def test_the_scan_stands_on_its_own_when_the_index_is_missing(self):
        """0009 只应用了一半（列在、索引没建）：落库那道闸不在时，服务层那次扫描
        就是唯一的闸 —— 得自己站得住，不能全靠索引兜。"""
        first, second, _day, _night = await self._two_people()
        await self.db._conn.execute("DROP INDEX IF EXISTS idx_scheduling_requests_swap_once")
        await self.db._conn.commit()
        try:
            await self.store.submit_swap(first["id"], second["id"], "2026-09-25")
            with self.assertRaises(SchedulingError) as caught:
                await self.store.submit_swap(first["id"], second["id"], "2026-09-25")
            self.assertEqual(caught.exception.code, "already_asked")

            # 对方点头之后那条还挂在店长那儿：索引不在时这一条只能靠扫描挡。
            request = (await self.store.my_requests(first["id"]))["requests"][0]
            await self.store.answer_swap(second["id"], request["id"], True)
            with self.assertRaises(SchedulingError) as caught:
                await self.store.submit_swap(first["id"], second["id"], "2026-09-25")
            self.assertEqual(caught.exception.code, "already_asked")
        finally:
            # 补回来的定义要与 0009 逐字相同：后面的用例还靠这条索引当最后一道闸。
            await self.db._conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_scheduling_requests_swap_once "
                "ON scheduling_requests (employee_id, peer_employee_id, start_date) "
                "WHERE kind = 'swap' AND status IN ('pending_peer', 'pending_manager')"
            )
            await self.db._conn.commit()

    async def test_the_owner_can_take_back_a_swap_at_either_step(self):
        """验收 6：申请人撤回 —— 对方点头前后都能撤，撤回后别人排班一个字不变。"""
        first, second, day, night = await self._two_people()
        before_first = await self._full_rows(first["id"])
        before_second = await self._full_rows(second["id"])

        early = await self.store.submit_swap(first["id"], second["id"], "2026-09-25")
        self.assertEqual(
            (await self.store.cancel_request(first["id"], early["id"]))["status"], "cancelled"
        )
        # 撤了之后对方那边看不到、也回不了。
        self.assertEqual((await self.store.my_requests(second["id"]))["incoming"], [])
        with self.assertRaises(SchedulingError) as late:
            await self.store.answer_swap(second["id"], early["id"], True)
        self.assertEqual(late.exception.code, "request_not_pending")

        # 对方已经点头、还在等店长的时候也能撤：撤回只动申请这一行。
        later = await self.store.submit_swap(first["id"], second["id"], "2026-09-25")
        await self.store.answer_swap(second["id"], later["id"], True)
        self.assertEqual(
            (await self.store.cancel_request(first["id"], later["id"]))["status"], "cancelled"
        )
        self.assertEqual((await self.store.inbox())["requests"], [])
        self.assertEqual(await self._full_rows(first["id"]), before_first)
        self.assertEqual(await self._full_rows(second["id"]), before_second)
        self.assertEqual(await self._overrides(), [])

    async def test_a_late_swap_approval_does_not_rewrite_the_past(self):
        """批得晚了：那天已经过去，两个人的班都不动，申请照样记成已批准。"""
        first, second, day, night = await self._two_people()
        request = await self.store.submit_swap(first["id"], second["id"], "2026-09-25")
        await self.store.answer_swap(second["id"], request["id"], True)
        before_first = await self._full_rows(first["id"])
        before_second = await self._full_rows(second["id"])

        self.fixed_now = datetime(2026, 9, 26, 10, 0, tzinfo=CHINA_TZ)
        approved = await self.store.approve_request(request["id"])

        self.assertEqual(
            (approved["status"], approved["applied_days"], approved["skipped_days"]),
            ("approved", [], ["2026-09-25"]),
        )
        self.assertEqual(await self._full_rows(first["id"]), before_first)
        self.assertEqual(await self._full_rows(second["id"]), before_second)
        self.assertEqual(await self._overrides(), [])
        # 那天他还是白班（过去怎么排就怎么留着）。
        self.assertEqual(
            [row["shift_id"] for row in await self._rows(first["id"]) if row["business_date"] == "2026-09-25"],
            [day],
        )

    async def test_colleagues_lists_only_the_people_at_work(self):
        """换班名单：不给自己、不给停用的、不给还没批准的，也不给手机号。"""
        first, second, day, night = await self._two_people()
        resigned = await self._employee(phone="13800138003", name="王五")
        await self.accounts.resign(resigned["id"], "2026-09-10")
        await self.accounts.register("13800138004", PASSWORD, "钱七")

        people = await self.store.colleagues(first["id"])

        self.assertEqual([person["name"] for person in people], ["李四"])
        # 2026-11-30 起多带 job_rank：考勤表拆了「岗位 / 职级」两列，排班这些下游
        # 载荷也一起带上，页面才能做「岗位空了显示职级」的回退（ADR 0166）。
        self.assertEqual(set(people[0]), {"id", "name", "job_title", "job_rank"})

    async def test_swap_reads_fall_back_when_the_peer_column_is_missing(self):
        """0009 没应用：请假那几条照常读（「等我回应」当作空），再提换班明说去应用它。"""
        first, second, day, night = await self._two_people()
        request = await self.store.submit_swap(first["id"], second["id"], "2026-09-25")
        await self.store.answer_swap(second["id"], request["id"], True)

        await self.db._conn.execute(
            "ALTER TABLE scheduling_requests DROP COLUMN peer_employee_id"
        )
        await self.db._conn.commit()
        try:
            mine = await self.store.my_requests(first["id"])
            self.assertEqual([row["status"] for row in mine["requests"]], ["pending_manager"])
            self.assertIsNone(mine["requests"][0]["peer_employee_id"])
            self.assertEqual(mine["incoming"], [])
            # 请假不靠这一列：0009 缺着也能照常提、照常读（换班才非得有它）。
            leave = await self.store.submit_leave(first["id"], "2026-09-26", note="家里有事")
            self.assertEqual((leave["kind"], leave["status"]), ("leave", "pending_manager"))
            self.assertEqual(
                [row["id"] for row in (await self.store.my_requests(first["id"]))["requests"]],
                [leave["id"], request["id"]],
            )
            # 写的那条路仍然要明说缺哪一支迁移（不是 500，也不是悄悄成功）。
            with self.assertRaises(SchedulingError) as caught:
                await self.store.submit_swap(first["id"], second["id"], "2026-09-26")
            self.assertEqual(caught.exception.code, "not_migrated")
            # 已经排上队（对方已同意）的那条：渲染不出来，也不能批 —— 报缺哪一支迁移。
            # 不许印出一句「对方那天休」的假话，更不许在 `int(None)` 上抛成清不掉的 500。
            with self.assertRaises(SchedulingError) as caught:
                await self.store.inbox()
            self.assertEqual(caught.exception.code, "not_migrated")
            with self.assertRaises(SchedulingError) as caught:
                await self.store.approve_request(request["id"])
            self.assertEqual(caught.exception.code, "not_migrated")
            # 批准没落地：两条都还挂在「等店长」，迁移补回来就能照常批。
            self.assertEqual(
                {
                    row["id"]: row["status"]
                    for row in (await self.store.my_requests(first["id"]))["requests"]
                },
                {leave["id"]: "pending_manager", request["id"]: "pending_manager"},
            )
        finally:
            # 索引也要补回来：`DROP COLUMN` 把它们一起带走了（补列不补索引 = 少一道闸）。
            for statement in (
                "ALTER TABLE scheduling_requests ADD COLUMN IF NOT EXISTS peer_employee_id BIGINT",
                "CREATE INDEX IF NOT EXISTS idx_scheduling_requests_peer "
                "ON scheduling_requests (peer_employee_id, status)",
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_scheduling_requests_swap_once "
                "ON scheduling_requests (employee_id, peer_employee_id, start_date) "
                "WHERE kind = 'swap' AND status IN ('pending_peer', 'pending_manager')",
            ):
                await self.db._conn.execute(statement)
            await self.db._conn.commit()

    async def test_a_swap_that_lost_its_peer_is_skipped_not_fatal(self):
        """列在、这一行的对方却是空的（0009 被撤掉又补回来，`DROP COLUMN` 把值带走了）：
        那一行摆不出来、也批不了 —— 跳过它，别让一张残骸把整页待办拖成 503
        （同一队列里别人的请假还等着批）。"""
        first, second, _day, _night = await self._two_people()
        request = await self.store.submit_swap(first["id"], second["id"], "2026-09-25")
        await self.store.answer_swap(second["id"], request["id"], True)
        leave = await self.store.submit_leave(second["id"], "2026-09-26", note="家里有事")
        await self.db._conn.execute(
            "UPDATE scheduling_requests SET peer_employee_id = NULL WHERE id = ?",
            (request["id"],),
        )
        await self.db._conn.commit()

        cards = (await self.store.inbox())["requests"]
        self.assertEqual([card["id"] for card in cards], [leave["id"]])

        # 直接批那一行仍旧明说是哪一支迁移的事：绝不拿 NULL 当「对方」写进排班。
        with self.assertRaises(SchedulingError) as caught:
            await self.store.approve_request(request["id"])
        self.assertEqual(caught.exception.code, "not_migrated")
        self.assertEqual(
            {
                row["id"]: row["status"]
                for row in await self._requests()
                if row["kind"] == "swap"
            },
            {request["id"]: "pending_manager"},
        )

    async def test_prepare_keeps_renamed_shifts(self):
        await self.db._conn.execute("UPDATE staff_shifts SET name = '早班' WHERE name = '白班'")
        await self.db._conn.commit()

        await self.store.prepare()

        names = [shift["name"] for shift in await self.store.list_shifts()]
        self.assertEqual(names, ["早班", "夜班"])

    # ── 班次表的编辑（票 11）────────────────────────────────────────────

    async def _past_row(self, employee_id, day, shift_id):
        """手写一行「历史」：展开窗口从今天起，跑不出过去的日子。

        停用/改名那几条验收说的是「**已经写下的**行照旧显示」，所以这里直接落一行 ——
        它跟三个月前展开出来的那行在数据上长得一样（`source='rule'`）。
        """
        stamp = self.fixed_now.isoformat()
        await self.db._conn.execute(
            """INSERT INTO staff_assignments
                   (employee_id, business_date, shift_id, zone_id, source, created_at, updated_at)
               VALUES (?, ?, ?, NULL, 'rule', ?, ?)""",
            (employee_id, day, shift_id, stamp, stamp),
        )
        await self.db._conn.commit()

    async def test_renaming_a_shift_does_not_touch_a_single_row(self):
        """验收 1：改名字安全 —— 别处引用的都是 id（`staff_assignments.shift_id` 没有外键）。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        await self.store.set_rule(employee["id"], [day])
        before = await self._full_rows(employee["id"])

        renamed = await self.store.update_shift(day, name="早班")

        self.assertEqual(
            (renamed["id"], renamed["name"], renamed["sort_order"], renamed["is_active"]),
            (day, "早班", 10, True),
        )
        self.assertEqual(await self._full_rows(employee["id"]), before)
        self.assertEqual((await self.store.my_days(employee["id"]))["days"][0]["shift_name"], "早班")
        # 月历与当天名单按 id 翻译名字：历史行跟着新名字显示，不用回填一行数据。
        calendar = await self.store.month_calendar("2026-09")
        self.assertEqual([shift["name"] for shift in calendar["shifts"]], ["早班", "夜班"])

    async def test_shift_names_are_validated_with_readable_reasons(self):
        await self._employee()
        day = await self._shift_id("白班")
        middle = await self.store.create_shift("中班")
        self.assertEqual((middle["name"], middle["sort_order"], middle["is_active"]), ("中班", 30, True))
        # 显式给排序位也认（新班次插在两条中间）。
        self.assertEqual((await self.store.create_shift("打烊班", sort_order=25))["sort_order"], 25)

        for payload in ("", "   ", None):
            with self.assertRaises(SchedulingError) as caught:
                await self.store.create_shift(payload)
            self.assertEqual(caught.exception.code, "missing_shift_name")
        with self.assertRaises(SchedulingError) as caught:
            await self.store.create_shift("早班早班早班早班早班早班早")
        self.assertEqual((caught.exception.code, caught.exception.args[0]), ("shift_name_too_long", "12"))
        # 两头的空白不算名字的一部分：`" 中班 "` 跟已有的「中班」是同一条。
        with self.assertRaises(SchedulingError) as caught:
            await self.store.create_shift(" 中班 ")
        self.assertEqual(caught.exception.code, "shift_name_taken")
        with self.assertRaises(SchedulingError) as caught:
            await self.store.update_shift(day, name="中班")
        self.assertEqual(caught.exception.code, "shift_name_taken")
        # 改成自己原来的名字不算重名（否则「只调顺序」也会被自己拦下来）。
        self.assertEqual((await self.store.update_shift(day, name="白班"))["name"], "白班")
        with self.assertRaises(SchedulingError) as caught:
            await self.store.update_shift(day, sort_order="靠前一点")
        self.assertEqual(caught.exception.code, "invalid_shift_order")
        for call in (lambda: self.store.update_shift(987654, name="没有这个班次"),
                     lambda: self.store.delete_shift(987654)):
            with self.assertRaises(SchedulingError) as caught:
                await call()
            self.assertEqual(caught.exception.code, "unknown_shift_id")
        # 停用的班次照样能改（改名、重新启用）—— 「不存在」与「已停用」是两件事。
        await self.store.update_shift(middle["id"], is_active=False)
        self.assertEqual((await self.store.update_shift(middle["id"], name="晚班"))["name"], "晚班")

    async def test_reordering_is_the_whole_table_at_once(self):
        """验收 1：调显示顺序 —— 一次给全，落成 10、20、30…（不留半个状态）。"""
        day = await self._shift_id("白班")
        night = await self._shift_id("夜班")
        middle = await self.store.create_shift("中班")

        ordered = await self.store.reorder_shifts([middle["id"], night, day])

        self.assertEqual(
            [(shift["name"], shift["sort_order"]) for shift in ordered],
            [("中班", 10), ("夜班", 20), ("白班", 30)],
        )
        self.assertEqual(
            [shift["name"] for shift in await self.store.list_shifts()],
            ["中班", "夜班", "白班"],
        )
        # 少给、多给、给重、给个不存在的：一律「刷新一下再调」，不猜剩下的排哪儿。
        for payload in ([day, night], [day, night, middle["id"], 999], [day, day, night],
                        ["白班"], "白班", ["白班", "夜班", "中班"]):
            with self.assertRaises(SchedulingError) as caught:
                await self.store.reorder_shifts(payload)
            self.assertEqual(caught.exception.code, "shift_order_mismatch")
        # 顺序没被那几次失败的调用改掉。
        self.assertEqual(
            [shift["name"] for shift in await self.store.list_shifts()],
            ["中班", "夜班", "白班"],
        )

    async def test_disabling_a_shift_needs_nobody_on_it(self):
        """验收 2 + 3：还有人排着它就不给停用（并说清人数）；停用后配规则挑不到它。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        night = await self._shift_id("夜班")
        await self.store.set_rule(employee["id"], [day])

        with self.assertRaises(SchedulingError) as caught:
            await self.store.update_shift(day, is_active=False)
        self.assertEqual((caught.exception.code, caught.exception.args[0]), ("shift_in_use", "1"))
        self.assertTrue((await self.store.list_shifts(include_inactive=True))[0]["is_active"])

        # 把规则换掉（新排班的来源）之后白班没人上了 —— 这时才给停用。
        await self.store.set_rule(employee["id"], [night])
        stopped = await self.store.update_shift(day, is_active=False)
        self.assertFalse(stopped["is_active"])
        self.assertEqual([shift["name"] for shift in await self.store.list_shifts()], ["夜班"])
        # 编辑页要能看见它（给它改名、重新启用），配规则却挑不到它。
        self.assertEqual(
            [shift["name"] for shift in await self.store.list_shifts(include_inactive=True)],
            ["白班", "夜班"],
        )
        with self.assertRaises(SchedulingError) as caught:
            await self.store.set_rule(employee["id"], [day])
        self.assertEqual(caught.exception.code, "unknown_shift_in_cycle")

    async def test_a_stopped_shift_still_shows_the_rows_already_written(self):
        """验收 2：停用**不等于**把历史抹掉 —— 已经写下的行照旧显示那个班次。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        night = await self._shift_id("夜班")
        await self.store.set_rule(employee["id"], [night])
        await self._past_row(employee["id"], "2026-09-23", day)

        await self.store.update_shift(day, is_active=False)

        calendar = await self.store.month_calendar("2026-09")
        # 启用的排前面，停用但这段里有行的跟在后面（`_shifts_for_display` 的老口径）。
        self.assertEqual([shift["name"] for shift in calendar["shifts"]], ["夜班", "白班"])
        cells = {item["business_date"]: item for item in calendar["days"]}
        self.assertEqual(cells["2026-09-23"]["counts"][str(day)], 1)
        # 今天往后白班一个人都没有：停用后新排班不再用它（规则一展开也不再写回来）；
        # 唯一一行白班还是 9/23 那行历史，没被谁拿掉。
        self.assertEqual(cells[TODAY]["counts"][str(day)], 0)
        rows = await self._rows(employee["id"])
        self.assertEqual(
            [
                row["shift_id"] for row in rows
                if row["business_date"] >= TODAY and row["shift_id"] == day
            ],
            [],
        )
        self.assertEqual(
            [(row["business_date"], row["shift_id"]) for row in rows if row["shift_id"] == day],
            [("2026-09-23", day)],
        )
        groups = {
            group["shift"]["name"]: group
            for group in (await self.store.day_detail("2026-09-23"))["groups"]
        }
        self.assertEqual([person["name"] for person in groups["白班"]["people"]], ["张三"])
        # 一个从来没排过班的停用班次不白占一列（「带上它」的条件是那个范围里真有行）。
        middle = await self.store.create_shift("中班")
        await self.store.update_shift(middle["id"], is_active=False)
        self.assertEqual(
            [shift["name"] for shift in (await self.store.month_calendar("2026-09"))["shifts"]],
            ["夜班", "白班"],
        )

    async def test_reactivating_a_shift_keeps_the_rows_it_already_had(self):
        """验收 6：停用再启用，之前的排班不受影响（一行都没被谁动过）。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        night = await self._shift_id("夜班")
        await self.store.set_rule(employee["id"], [night])
        # 这天他本来上夜班，店长把**那一天**改成白班（单日覆盖）：白班于是有了一行，
        # 但没有谁的**轮转**里排着它，所以停得掉 —— 停用看的是「还有人在上」。
        await self.store.set_override(employee["id"], "2026-09-25", shift_id=day)
        before = await self._full_rows(employee["id"])

        await self.store.update_shift(day, is_active=False)
        # 停用期间：那天的覆盖照旧显示（它是已经写下的行），但月历图例里不出白班 ——
        # 白班在 9 月确实还有一行（9/25 的覆盖），所以它照样带上。
        during = await self.store.day_detail("2026-09-25")
        self.assertEqual(
            [group["shift"]["name"] for group in during["groups"] if group["count"]],
            ["白班"],
        )

        back = await self.store.update_shift(day, is_active=True)

        self.assertTrue(back["is_active"])
        self.assertEqual(await self._full_rows(employee["id"]), before)
        self.assertEqual(
            [shift["name"] for shift in await self.store.list_shifts()], ["白班", "夜班"]
        )

    async def test_used_shifts_cannot_be_deleted(self):
        """验收 5：排过班的删不掉（那句错话里说清为什么）；刚建错的才删得掉。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        night = await self._shift_id("夜班")
        mistake = await self.store.create_shift("中班")

        gone = await self.store.delete_shift(mistake["id"])
        self.assertEqual(gone["name"], "中班")
        self.assertEqual(
            [shift["name"] for shift in await self.store.list_shifts()], ["白班", "夜班"]
        )

        await self.store.set_rule(employee["id"], [day])
        with self.assertRaises(SchedulingError) as caught:
            await self.store.delete_shift(day)
        self.assertEqual(caught.exception.code, "shift_used")
        self.assertIn(f"已经排过 {EXPANSION_DAYS} 天班", caught.exception.args[0])
        # 那条规则还在（拒绝 = 什么都没做）。
        self.assertEqual(
            [row["shift_id"] for row in await self._rows(employee["id"])][:1], [day]
        )
        # 只在别人的轮转里、一天班都还没排的，也是「用过」：理由说的是人不是天数。
        idle = await self._employee("13800138001", "李四")
        stamp = self.fixed_now.isoformat()
        await self.db._conn.execute(
            """INSERT INTO scheduling_rules (employee_id, cycle, anchor_date, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?)""",
            (idle["id"], f"[{night}]", TODAY, stamp, stamp),
        )
        await self.db._conn.commit()
        with self.assertRaises(SchedulingError) as caught:
            await self.store.delete_shift(night)
        self.assertEqual(caught.exception.code, "shift_used")
        self.assertIn("还有 1 个人的轮转里排着它", caught.exception.args[0])

    async def test_the_last_usable_shift_cannot_be_removed(self):
        """停用或删掉最后一个**在用**的班次都拦下来：不然谁都没班可排。"""
        day = await self._shift_id("白班")
        night = await self._shift_id("夜班")
        await self.store.update_shift(day, is_active=False)
        await self.store.delete_shift(day)

        with self.assertRaises(SchedulingError) as caught:
            await self.store.update_shift(night, is_active=False)
        self.assertEqual(caught.exception.code, "last_active_shift")
        with self.assertRaises(SchedulingError) as caught:
            await self.store.delete_shift(night)
        self.assertEqual(caught.exception.code, "last_active_shift")
        # 那次拒绝什么都没删掉。
        self.assertEqual(
            [shift["name"] for shift in await self.store.list_shifts()], ["夜班"]
        )

    async def test_deleting_the_only_active_shift_is_refused_even_if_others_are_stopped(self):
        """两道闸得同一个口径：先停一条、再删掉唯一在用的那条，也拦得住。

        删的那条自己「没人用过」，但删完就一条在用的都不剩了 —— 数「一共还剩几条」
        会放它过去（真出现过：删完 `/shifts` 是空的，配规则直接报没有可用班次）。
        """
        day = await self._shift_id("白班")
        night = await self._shift_id("夜班")
        await self.store.update_shift(night, is_active=False)  # 白班是唯一在用的

        with self.assertRaises(SchedulingError) as caught:
            await self.store.delete_shift(day)
        self.assertEqual(caught.exception.code, "last_active_shift")
        self.assertEqual(
            [(shift["name"], shift["is_active"]) for shift in await self.store.list_shifts(include_inactive=True)],
            [("白班", True), ("夜班", False)],
        )
        # 停用的那条删得掉（删它不影响「还有没有人能排班」）。
        self.assertEqual((await self.store.delete_shift(night))["name"], "夜班")
        self.assertEqual([shift["name"] for shift in await self.store.list_shifts()], ["白班"])

    async def test_a_shift_cannot_be_stopped_while_a_rule_is_being_written(self):
        """配规则与停用赛跑：不许出现「班次已停用、轮转里还排着它」。

        交错点要卡准：**对方已经在写锁里、规则还没写下去**的那一刻，锁外读到的用量还是
        0 —— 停用闸如果不在锁里就会放行，接着规则也写成，坏状态成立。所以这里把
        `_write_rule_row` 按住（Event），等停用那边把「读用量 - 判」跑完再放它继续。

        同时起飞（`asyncio.gather`）测不出这件事：`update_shift` 常常先抢到锁、把班次
        停掉，`set_rule` 随即在锁里复验拒绝，规则根本没写下去 —— 坏状态没机会成形
        （复核实测：把停用闸整段搬出写锁，gather 那版用例照样全绿）。
        """
        employee = await self._employee()
        await self.store.create_shift("中班")
        middle = [shift for shift in await self.store.list_shifts() if shift["name"] == "中班"][0]

        hold = asyncio.Event()
        real_write_rule = SchedulingStore._write_rule_row

        async def held_write_rule(self, employee_id, cycle, anchor_date):
            # 停在「锁已经拿到、规则还没写」这一刻。
            await hold.wait()
            return await real_write_rule(self, employee_id, cycle, anchor_date)

        with mock.patch.object(SchedulingStore, "_write_rule_row", held_write_rule):
            rule_task = asyncio.create_task(self.store.set_rule(employee["id"], [middle["id"]]))
            await asyncio.sleep(0.05)  # set_rule 已经拿着写锁、停在写规则那一步
            stop_task = asyncio.create_task(
                self.store.update_shift(middle["id"], is_active=False)
            )
            await asyncio.sleep(0.05)  # 让停用那边把它的「读用量 - 判」跑完
            hold.set()
            results = await asyncio.gather(rule_task, stop_task, return_exceptions=True)

        # 两种交错都合法，但**只能成一件**：要么规则写不进去（班次先被停用），
        # 要么停用被拦住（规则已经排着它）。两件都成就是坏状态。
        done = [result for result in results if not isinstance(result, Exception)]
        refused = [result for result in results if isinstance(result, Exception)]
        self.assertEqual(len(done), 1, f"两件都成了：{results}")
        self.assertEqual(len(refused), 1, f"两件都被拒：{results}")
        self.assertIn(refused[0].code, {"unknown_shift_in_cycle", "shift_in_use"})

        stopped = [
            shift for shift in await self.store.list_shifts(include_inactive=True)
            if shift["id"] == middle["id"]
        ][0]
        rules = await self.store.list_rules()
        in_rule = middle["id"] in rules.get(employee["id"], {}).get("cycle", [])
        self.assertFalse(
            not stopped["is_active"] and in_rule,
            f"坏状态：中班已停用，规则里还排着它（结果 {results}）",
        )

    async def test_shift_names_cover_the_boundary_and_the_reserved_words(self):
        """恰好到上限的名字要收（前端 `maxlength` 就让它敲得出来），保留词一律不收。"""
        day = await self._shift_id("白班")

        # 12 个字：收（上限就是 12）；13 个字：不收。
        self.assertEqual((await self.store.create_shift("一二三四五六七八九十一二"))["name"], "一二三四五六七八九十一二")
        with self.assertRaises(SchedulingError) as caught:
            await self.store.create_shift("一二三四五六七八九十一二三")
        self.assertEqual((caught.exception.code, caught.exception.args[0]), ("shift_name_too_long", "12"))
        # 改名同一道闸：恰好 12 个字也收。
        renamed = await self.store.update_shift(day, name="早班早班早班早班早班早班")
        self.assertEqual(len(renamed["name"]), 12)

        # 「休」这一族留给「那天休息」（月历的周期编辑先认班次名、认不出才当休息）：
        # 建与改都不许用，且把那两个词回给接口层，好让文案点名。
        for word in ("休", "休息", "空", "x", "-"):
            with self.assertRaises(SchedulingError) as caught:
                await self.store.create_shift(word)
            self.assertEqual((caught.exception.code, caught.exception.args[0]), ("shift_name_reserved", word))
        with self.assertRaises(SchedulingError) as caught:
            await self.store.update_shift(day, name="休")
        self.assertEqual((caught.exception.code, caught.exception.args[0]), ("shift_name_reserved", "休"))
        # 带空白的「 休 」也是同一个词（先去两头空白再判）。
        with self.assertRaises(SchedulingError) as caught:
            await self.store.create_shift(" 休 ")
        self.assertEqual(caught.exception.code, "shift_name_reserved")
        # 名字里含「休」不算（「周末休班」是名字，不是那个保留词）。
        self.assertEqual((await self.store.create_shift("周末休班"))["name"], "周末休班")

    async def test_shift_names_cannot_contain_cycle_separators(self):
        """班次名里不许有空白与 `, ， 、 · /`：周期编辑器按这些字符切词。

        `SchedulingCalendarView.vue` 的 `parseCycle` 用 `/[\\s,，、·/]+/` 切词，所以名字里
        带了它们，这条班次在界面上**永远写不进周期**；而「白班/夜班」正好切出两个合法
        班次名，编辑器还会把「固定上这个班」静默读成两班轮转。建与改名同一道闸。
        """
        day = await self._shift_id("白班")
        night = await self._shift_id("夜班")

        for name, offending in (
            ("白班/夜班", "/"),
            ("早 班", "空格"),
            ("早\u3000班", "空格"),  # 全角空格也是空白（JS 的 `\s` 认它）
            ("A,B", ","),
            ("甲，乙", "，"),
            ("甲、乙", "、"),
            ("甲·乙", "·"),
        ):
            with self.assertRaises(SchedulingError) as caught:
                await self.store.create_shift(name)
            self.assertEqual(
                (caught.exception.code, caught.exception.args[0]),
                ("shift_name_charset", offending),
            )

        # 改名同一道闸：改成一个带分隔符的名字也要被拒。
        for name in ("白班/夜班", "早 班", "A,B"):
            with self.assertRaises(SchedulingError) as caught:
                await self.store.update_shift(day, name=name)
            self.assertEqual(caught.exception.code, "shift_name_charset")
        # 拒绝 = 一个字都没改：两条班次还在原名上。
        self.assertEqual(
            [(shift["name"], shift["id"]) for shift in await self.store.list_shifts()],
            [("白班", day), ("夜班", night)],
        )

        # 正常名字照常收：中文、数字、字母、连字符、下划线、括号都不在禁用集里。
        for name in ("早班", "中班2", "A班", "早-班", "早_班", "早(补)"):
            self.assertEqual((await self.store.create_shift(name))["name"], name)

    async def test_shift_name_charset_error_says_which_characters_are_not_allowed(self):
        """错误码翻成中文：那句话要说全不能用的字符，并点名这次撞上的那个。

        这条特意穿到 HTTP 适配层 —— 错误码是服务层的，店长读到的那句话是接口层的，
        两边都对才算数（`_SCHEDULING_ERRORS` 就是所有排班路由共用的那个出口）。
        """
        from api.scheduling import _SCHEDULING_ERRORS

        exc = _SCHEDULING_ERRORS.http(SchedulingError("shift_name_charset", "/"))
        self.assertEqual(exc.status_code, 400)
        self.assertIn("空格", exc.detail)
        for char in (",", "，", "、", "·", "/"):
            self.assertIn(char, exc.detail)
        # 点名撞上的那个字符；空白那一种不给店长看一个看不见的东西。
        self.assertIn("「/」", exc.detail)
        self.assertIn(
            "「空格」",
            _SCHEDULING_ERRORS.http(SchedulingError("shift_name_charset", "空格")).detail,
        )
        self.assertNotIn("{}", exc.detail)

    async def test_usage_counts_people_in_the_rotation_and_days_written(self):
        """编辑页要看到的两个数：几个人的轮转里排着它、已经排过多少天班。"""
        first = await self._employee("13800138000", "张三")
        second = await self._employee("13800138001", "李四")
        day = await self._shift_id("白班")
        night = await self._shift_id("夜班")
        await self.store.set_rule(first["id"], [day])
        await self.store.set_rule(second["id"], [day, day, night])

        usage = await self.store.shift_usage()

        # 李四的周期是「白白夜」：90 天里白班 60 天、夜班 30 天。
        self.assertEqual(usage[day], {"people": 2, "days": EXPANSION_DAYS + 60})
        self.assertEqual(usage[night], {"people": 1, "days": 30})
        # 每个班次都有一项（页面照着自己的班次列表取值，不用补默认值）。
        middle = await self.store.create_shift("中班")
        self.assertEqual((await self.store.shift_usage())[middle["id"]], {"people": 0, "days": 0})

    async def test_a_third_shift_flows_through_calendar_and_staff_card(self):
        """验收 4：加第三个班次之后，月历与员工端卡片自动多出一种班别（不改代码）。"""
        employee = await self._employee()
        day = await self._shift_id("白班")
        middle = await self.store.create_shift("中班")
        await self.store.set_rule(employee["id"], [middle["id"]])

        calendar = await self.store.month_calendar("2026-09")
        # 月历图例按班次列表渲染：新班次自己就多出一列（前端是 `v-for`，没有写死两个）。
        self.assertEqual(
            [shift["name"] for shift in calendar["shifts"]], ["白班", "夜班", "中班"]
        )
        cells = {item["business_date"]: item for item in calendar["days"]}
        self.assertEqual(cells[TODAY]["counts"][str(middle["id"])], 1)
        self.assertEqual(cells[TODAY]["counts"][str(day)], 0)
        # 员工端那张卡：班次名由结果行的 id 翻译出来，一个新班次不需要谁认识它。
        self.assertEqual((await self.store.my_days(employee["id"]))["days"][0]["shift_name"], "中班")
        groups = {
            group["shift"]["name"]: group
            for group in (await self.store.day_detail(TODAY))["groups"]
        }
        self.assertEqual([person["name"] for person in groups["中班"]["people"]], ["张三"])

    async def test_connection_knows_the_new_tables(self):
        """新表也要进连接的 TableView 清单，否则 `db.table("staff_shifts")` 抛「未知表」。"""
        for table in SCHEDULING_TABLES:
            self.assertIsNotNone(self.db.table(table))

    # ── 交错：读在锁外、写在锁里的两处（并发用例） ──────────────────────
    #
    # 两处的形状一样 —— 先在锁外读一次（拿到「有哪些人 / 这条是什么状态」），再拿写锁
    # 去写。两个请求在这中间交错时，锁外那次读的结论已经过期了。下面两个用例把交错点
    # 钉死在「读完、还没拿锁」的那一刻，断言的是**结果**：已删的规则不许被铺回来，
    # 同一条换班不许被换两遍。

    async def test_clearing_a_rule_mid_expand_does_not_resurrect_it(self):
        """展开读到规则之后、拿到写锁之前规则被清掉：不许照旧快照把他铺回来。

        `expand()` 是读接口顺手做的（票 02 的落地口径）：先读全店规则，再逐人拿锁写。
        `clear_rule` 会删规则行、连今天以后的规则行一起删；展开要是还拿着旧快照写，
        这个人就成了「名单上没配规则、月历上却有 90 天班」—— 而且不会自愈
        （`expand()` 只补缺的天，被铺回来的行再没别的路径去删）。

        交错点钉在展开**读名单**那一刻：名单走的是 `_rule_rows()`（原样行、不解码），
        这样一个人一条脏规则不会把别人一起带走（缺陷 1）。
        """
        employee = await self._employee()
        day = await self._shift_id("白班")
        await self.store.set_rule(employee["id"], [day])
        # 清掉结果行：让接下来这次展开必须真的写（否则它只是「一天都不缺」）
        await self.db._conn.execute("DELETE FROM staff_assignments")
        await self.db._conn.commit()

        original = SchedulingStore._rule_rows
        snapshot_taken = asyncio.Event()
        resume = asyncio.Event()

        async def gated(self, *args, **kwargs):
            rules = await original(self, *args, **kwargs)
            snapshot_taken.set()
            await resume.wait()
            return rules

        SchedulingStore._rule_rows = gated
        try:
            task = asyncio.create_task(self.store.expand())
            await asyncio.wait_for(snapshot_taken.wait(), timeout=5)
            # 就在「读完规则」与「拿写锁」之间：店长清掉了他的规则。
            await self.store.clear_rule(employee["id"])
            resume.set()
            await asyncio.wait_for(task, timeout=5)
        finally:
            SchedulingStore._rule_rows = original

        cur = await self.db._conn.execute("SELECT COUNT(*) AS n FROM scheduling_rules")
        self.assertEqual(int(dict(await cur.fetchone())["n"]), 0)
        self.assertEqual(await self._rows(employee["id"]), [])

    async def test_a_swap_cannot_be_approved_twice(self):
        """同一条换班被「批准」两次：第二次不许再换一遍。

        两个标签页、双击、网关重试都会走到这儿。「读出来是待批」那道判断在锁外，
        所以只有把状态谓词放进锁里那条 UPDATE 才挡得住 —— 第二次要是照样执行
        `_approve_swap`，它会重读两个人当天的班（已经是换完的样子）再换一次：
        两次都回「批了」，班却回到原样。
        """
        first = await self._employee("13800138001", "甲")
        second = await self._employee("13800138002", "乙")
        day = await self._shift_id("白班")
        night = await self._shift_id("夜班")
        await self.store.set_rule(first["id"], [day])
        await self.store.set_rule(second["id"], [night])

        request = await self.store.submit_swap(first["id"], second["id"], TODAY, None)
        await self.store.answer_swap(second["id"], request["id"], True)

        original = SchedulingStore._request_by_id
        gate = asyncio.Event()
        readers = []

        async def gated(self, request_id):
            row = await original(self, request_id)
            readers.append(1)
            if len(readers) >= 2:
                gate.set()
            await asyncio.wait_for(gate.wait(), timeout=5)
            return row

        SchedulingStore._request_by_id = gated
        try:
            results = await asyncio.gather(
                SchedulingStore(self.db, now=lambda: self.fixed_now).approve_request(request["id"]),
                SchedulingStore(self.db, now=lambda: self.fixed_now).approve_request(request["id"]),
                return_exceptions=True,
            )
        finally:
            SchedulingStore._request_by_id = original

        succeeded = [result for result in results if not isinstance(result, Exception)]
        refused = [result for result in results if isinstance(result, SchedulingError)]
        self.assertEqual(len(succeeded), 1, results)
        self.assertEqual(len(refused), 1, results)
        self.assertEqual(refused[0].code, "request_not_pending")
        # 换了一次就停：甲那天是夜班、乙那天是白班（不是又换回去）。
        self.assertEqual(await self._day_shift(first["id"]), night)
        self.assertEqual(await self._day_shift(second["id"]), day)


class SchedulingLayeringTest(unittest.TestCase):
    """验收 6/7：排班是独立系统 —— 不 import 卫生，也不动员工端。"""

    def test_scheduling_never_imports_hygiene(self):
        # 服务层和它的 HTTP 面都扫：票 03 起公共层多了 `services/identity/zones.py`，
        # 排班侧真正碰工作区的调用点在 `store.py` 与 `api/scheduling.py` 两处。
        paths = sorted((REPO_ROOT / "services" / "scheduling").glob("*.py"))
        paths.append(REPO_ROOT / "api" / "scheduling.py")
        for path in paths:
            tree = ast.parse(path.read_text(encoding="utf-8"))
            imported = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imported.update(alias.name for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    imported.add(node.module)
            offenders = sorted(name for name in imported if name.startswith("services.hygiene"))
            self.assertEqual(offenders, [], f"{path.name} 不该 import 卫生")

    def test_scheduling_http_doors_are_separate(self):
        """票 05：排班的 HTTP 面有两扇门，员工那扇只读自己。

        票 02 时这里断言「一条员工路由都没有」；票 05 开了 `/me`、票 06 又开了
        `/me/month` 之后，边界从「零条」变成「两扇门互不通用」—— 店长那几条只认
        管理端会话，员工那几条只认手机端 cookie。票 08 在两边各加了请假申请的路由
        （员工提/撤回、店长批/驳），票 09 又加了换班那几条（找谁换、提、对方同意/拒绝），
        票 11 再给店长那扇门加了班次表的编辑（增、改、删、调顺序），本次「员工 × 周」
        视图又加了只读的 `/week`，票 14 给店长那扇门加了**批量落笔**（`/overrides/batch`），
        员工那扇门仍然全挂在 `/me` 底下。

        断言路由表本身，不是源码文本 —— 文本比对会被注释或文档字符串误伤
        （写一句「这里不用 staff_actor」就红了）。
        """
        from api.scheduling import _schedule_edit, router, staff_actor

        staff_paths = {
            "/api/scheduling/me",
            "/api/scheduling/me/month",
            # 票 13：点开某一天看**全店**名单（谁在班、在哪个区、谁休 / 谁请假）。
            # 它仍然挂在员工这扇门底下：路径上没有 `/day`，也没有 `employee_id` ——
            # 店长那条按天读的是 `/api/scheduling/day`，两条互不通用。
            "/api/scheduling/me/day",
            # 票 08：我的请假申请（提、看、撤回）。
            "/api/scheduling/me/requests",
            "/api/scheduling/me/requests/{request_id}",
            # 票 09：换班 —— 能找谁换、提一条、对方同意 / 拒绝。
            "/api/scheduling/me/colleagues",
            "/api/scheduling/me/swaps",
            "/api/scheduling/me/swaps/{request_id}/accept",
            "/api/scheduling/me/swaps/{request_id}/reject",
        }
        manager_paths = {
            "/api/scheduling/shifts",
            # 票 11：班次表的编辑（看含停用的全表 + 用量、增、改、删、整表调顺序）。
            "/api/scheduling/shifts/manage",
            "/api/scheduling/shifts/order",
            "/api/scheduling/shifts/{shift_id}",
            "/api/scheduling/calendar",
            "/api/scheduling/day",
            # 票 A：「员工 × 周」矩阵（只读）。
            "/api/scheduling/week",
            "/api/scheduling/roster",
            "/api/scheduling/rules/{employee_id}",
            "/api/scheduling/zone-defaults/{employee_id}",
            # 票 07：单日覆盖的改与撤。
            "/api/scheduling/overrides/{employee_id}/{business_date}",
            # 票 14：选区批量落笔（一次校验、一次写锁、一次提交）。
            "/api/scheduling/overrides/batch",
            # 票 08：待办（申请进来，批或驳出去）；票 09 的换班批完在对调两个人那天的班。
            "/api/scheduling/inbox",
            "/api/scheduling/inbox/{request_id}/approve",
            "/api/scheduling/inbox/{request_id}/reject",
            # 2026-11-29：按天销掉已批的假（「批了假，后来又说好那天来上班」）。
            # 请假的批 / 驳在店长这扇门，销假也归这里 —— 员工没有单方面撤假的入口。
            "/api/scheduling/requests/{request_id}/revoke",
            # 0061：目标人数（平时 / 周末两套默认 + 按天覆盖）。GET 与 PUT 同路径，
            # 这里是路径集合，所以每个路径只列一次。配目标是店长的事，员工只被提示。
            "/api/scheduling/demand/defaults",
            "/api/scheduling/demand/day",
            # 2026-11-22：周表手动推送到企微。三个都挂在店长这扇门（schedule_edit）上 ——
            # 有「人事管理」能力的员工也用员工会话点得到，所以不是员工那扇 /me。
            "/api/scheduling/weekly-schedule/push-preview",
            "/api/scheduling/weekly-schedule/push",
            "/api/scheduling/weekly-schedule/last-push",
            # 票 14（App 店长周表）：发布这一周的班，只发站内通知；
            # 与企业微信群推送（上面三条）不同，挂在店长这扇门。
            "/api/scheduling/week/publish",
        }
        self.assertEqual(
            {route.path for route in router.routes}, staff_paths | manager_paths
        )

        def dependency_calls(dependant) -> list:
            calls = []
            for sub in dependant.dependencies:
                calls.append(sub.call)
                calls.extend(dependency_calls(sub))
            return calls

        for route in router.routes:
            calls = dependency_calls(route.dependant)
            names = {getattr(call, "__name__", "") for call in calls}
            if route.path in staff_paths:
                # 员工那扇门是边界预设 `staff_actor`（`require_action("staff_identity")`）：
                # 解析员工 cookie，读的永远是自己；不能误挂到店长那扇门上。
                self.assertIn(staff_actor, calls, route.path)
                self.assertNotIn(_schedule_edit, calls, route.path)
                self.assertNotIn("require_session", names, route.path)
            else:
                # 2026-10-14 用户裁定：店长那一面（`schedule_edit`）不再只认管理端会话
                # —— 花名册上勾了「人事管理」（`schedule`）的员工用**员工会话**也进得来。
                self.assertIn(_schedule_edit, calls, route.path)
                self.assertNotIn(staff_actor, calls, route.path)

        # 员工那扇门全挂在 `/me` 底下：读谁、动谁的申请都由会话决定，路径里不许出现
        # 员工号（票 08 的撤回带的是申请号 —— 申请号不是身份，拿别人的号也改不动）。
        for route in router.routes:
            if route.path in staff_paths:
                self.assertTrue(route.path.startswith("/api/scheduling/me"), route.path)
                self.assertNotIn("employee_id", route.path)

    def test_new_tables_are_registered_read_only(self):
        """验收 4：新表进表名清单，Admin 的数据浏览器只读能看到。"""
        self.assertEqual(
            set(SCHEDULING_TABLES),
            {
                "staff_shifts",
                "staff_assignments",
                "scheduling_rules",
                "scheduling_zone_defaults",
                # 票 07：单日覆盖记在这张表里（`source='override'` 的结果行由它解释）。
                "scheduling_overrides",
                # 票 08：请假申请（批准时才写上面那张覆盖表）。
                "scheduling_requests",
                # 0061：目标人数 —— 平时 / 周末两套默认 + 按天覆盖。
                "scheduling_demand_defaults",
                "scheduling_demand_days",
            },
        )
        for table in SCHEDULING_TABLES:
            self.assertIn(table, ADMIN_READ_ONLY_TABLES)
        from api.admin import _admin_catalog

        catalog = _admin_catalog()
        for table in SCHEDULING_TABLES:
            self.assertIn(table, catalog["tables"])
            self.assertEqual(catalog["table_meta"][table]["group"], "scheduling")
            self.assertTrue(catalog["table_meta"][table]["read_only"])
        groups = {group["key"]: group for group in catalog["groups"]}
        self.assertEqual(set(groups["scheduling"]["tables"]), set(SCHEDULING_TABLES))

