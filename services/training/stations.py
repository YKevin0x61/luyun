"""员工岗位归属（ADR 0165）。

员工与配方岗位是多对多，但同一个人最多一个主岗。换岗不覆盖老行：关掉旧的
（ended_on=当天）、开一条新的，历史因此可查。课程按「当前任一岗位」匹配，
所以这里只维护事实，不替培训判断谁该学什么。

岗位词表复用配方岗位（sop_stations.slug）。这里刻意不对它建外键：RESTRICT 会
让删岗位被历史行挡住，CASCADE 又会把历史一起删掉；改成应用层校验，岗位改名
不影响已登记的历史（station_title 存登记时的名字快照）。
"""

from __future__ import annotations

from datetime import date
from typing import Any, Dict, Iterable, Optional

from .common import DEFAULT_TENANT, TrainingError, clean_text, today
from .common import StoreBase

MAX_STATIONS_PER_EMPLOYEE = 8


def _today_text() -> str:
    return today().isoformat()


class StationStore(StoreBase):
    """员工岗位的读与写。构造收已打开的连接或 DatabaseManager。"""

    async def options(self) -> list[Dict[str, Any]]:
        return await self._all(
            """
            SELECT s.slug, s.title,
                   (SELECT COUNT(*) FROM employee_stations es
                     WHERE es.station_slug = s.slug AND es.ended_on IS NULL) AS employees
              FROM sop_stations s
             ORDER BY s.title ASC, s.slug ASC
            """
        )

    async def employee_stations(
        self, employee_id: int, *, include_history: bool = False
    ) -> list[Dict[str, Any]]:
        sql = """
            SELECT id, employee_id, station_slug, station_title, is_primary,
                   started_on, ended_on, created_at, updated_at
              FROM employee_stations
             WHERE employee_id = ? AND tenant_id = ?
        """
        params: list[Any] = [int(employee_id), DEFAULT_TENANT]
        if not include_history:
            sql += " AND ended_on IS NULL"
        sql += " ORDER BY is_primary DESC, started_on ASC, id ASC"
        rows = await self._all(sql, params)
        for row in rows:
            row["is_primary"] = bool(row.get("is_primary"))
            for key in ("started_on", "ended_on"):
                value = row.get(key)
                row[key] = value.isoformat() if isinstance(value, date) else (value or None)
        return rows

    async def all_current(self) -> Dict[int, list[Dict[str, Any]]]:
        rows = await self._all(
            """
            SELECT id, employee_id, station_slug, station_title, is_primary, started_on
              FROM employee_stations
             WHERE tenant_id = ? AND ended_on IS NULL
             ORDER BY employee_id ASC, is_primary DESC, station_slug ASC
            """,
            (DEFAULT_TENANT,),
        )
        out: Dict[int, list[Dict[str, Any]]] = {}
        for row in rows:
            employee_id = int(row["employee_id"])
            row["is_primary"] = bool(row.get("is_primary"))
            row["started_on"] = (
                row["started_on"].isoformat()
                if isinstance(row.get("started_on"), date)
                else row.get("started_on")
            )
            out.setdefault(employee_id, []).append(row)
        return out

    async def employee_ids_for_station(self, station_slug: str) -> list[int]:
        rows = await self._all(
            "SELECT employee_id FROM employee_stations "
            "WHERE tenant_id = ? AND station_slug = ? AND ended_on IS NULL",
            (DEFAULT_TENANT, station_slug),
        )
        return [int(row["employee_id"]) for row in rows]

    async def slugs_for_employee(self, employee_id: int) -> list[str]:
        rows = await self._all(
            "SELECT station_slug FROM employee_stations "
            "WHERE tenant_id = ? AND employee_id = ? AND ended_on IS NULL",
            (DEFAULT_TENANT, int(employee_id)),
        )
        return [str(row["station_slug"]) for row in rows]

    async def _require_station(self, slug: str) -> Dict[str, Any]:
        row = await self._one(
            "SELECT slug, title FROM sop_stations WHERE slug = ?", (slug,)
        )
        if not row:
            raise TrainingError("unknown_station", f"岗位「{slug}」不在配方岗位表里")
        return row

    async def set_employee_stations(
        self,
        employee_id: int,
        items: Iterable[Dict[str, Any]],
        *,
        actor: str = "",
        effective_on: Optional[date] = None,
    ) -> list[Dict[str, Any]]:
        """把一个人的当前岗位换成 items（全量替换）。

        只关掉「不在新名单里」的旧行，保留没动的行，避免每次保存都把 started_on
        刷新成今天（那样新人计划会反复重置）。主岗最多一个；没指定时第一个当主岗。
        """
        employee = await self._one(
            "SELECT id FROM hygiene_employees WHERE id = ? AND tenant_id = ?",
            (int(employee_id), DEFAULT_TENANT),
        )
        if not employee:
            raise TrainingError("not_found", "这名员工不在这家店的花名册里")

        seen: dict[str, bool] = {}
        for item in items:
            slug = clean_text(item.get("station_slug") or item.get("slug"), limit=64)
            if not slug:
                continue
            if slug in seen:
                raise TrainingError("invalid", "同一个岗位不能选两次")
            await self._require_station(slug)
            seen[slug] = bool(item.get("is_primary"))
        if len(seen) > MAX_STATIONS_PER_EMPLOYEE:
            raise TrainingError(
                "invalid", f"一个人最多登记 {MAX_STATIONS_PER_EMPLOYEE} 个岗位"
            )
        if sum(1 for value in seen.values() if value) > 1:
            raise TrainingError("invalid", "主岗只能有一个")
        if seen and not any(seen.values()):
            first = next(iter(seen))
            seen[first] = True

        day = effective_on or today()
        day_text = day.isoformat()
        current = await self._all(
            "SELECT id, station_slug FROM employee_stations "
            "WHERE tenant_id = ? AND employee_id = ? AND ended_on IS NULL",
            (DEFAULT_TENANT, int(employee_id)),
        )
        current_by_slug = {str(row["station_slug"]): int(row["id"]) for row in current}

        for slug, row_id in current_by_slug.items():
            if slug not in seen:
                await self._execute(
                    "UPDATE employee_stations SET ended_on = ?, updated_at = NOW() "
                    "WHERE id = ?",
                    (day, row_id),
                )

        for slug, is_primary in seen.items():
            title = (await self._require_station(slug)).get("title") or slug
            if slug in current_by_slug:
                await self._execute(
                    "UPDATE employee_stations SET is_primary = ?, station_title = ?, "
                    "updated_at = NOW() WHERE id = ?",
                    (1 if is_primary else 0, title, current_by_slug[slug]),
                )
            else:
                await self._execute(
                    "INSERT INTO employee_stations "
                    "(tenant_id, employee_id, station_slug, station_title, is_primary, "
                    " started_on, created_by) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        DEFAULT_TENANT,
                        int(employee_id),
                        slug,
                        title,
                        1 if is_primary else 0,
                        day,
                        clean_text(actor, limit=80),
                    ),
                )
        await self._commit()
        return await self.employee_stations(employee_id)

    async def copy_missing_from_station(
        self,
        employee_id: int,
        station_slug: str,
        *,
        actor: str = "",
    ) -> bool:
        """补登一个岗位（用于课程按岗位指派时的显式兜底，不自动猜）。"""
        existing = await self.slugs_for_employee(employee_id)
        if station_slug in existing:
            return False
        if len(existing) >= MAX_STATIONS_PER_EMPLOYEE:
            raise TrainingError(
                "invalid", f"一个人最多登记 {MAX_STATIONS_PER_EMPLOYEE} 个岗位"
            )
        station = await self._require_station(station_slug)
        await self._write(
            "INSERT INTO employee_stations "
            "(tenant_id, employee_id, station_slug, station_title, is_primary, "
            " started_on, created_by) VALUES (?, ?, ?, ?, 0, ?, ?)",
            (
                DEFAULT_TENANT,
                int(employee_id),
                station_slug,
                station.get("title") or station_slug,
                _today_text(),
                clean_text(actor, limit=80),
            ),
        )
        return True
