"""培训总览、数据、档案与设置（spec §11–§14）。

所有统计都基于同一批事实表：报名、章节进度、考试答卷、实操提交。报表不写快照，
查询时按区间算；区间默认近 7 天（含今天），由路由层传入。学时口径与课程模块保持
一致：视频有效覆盖 + 图文按字数折算 + 考试实际用时。
"""

from __future__ import annotations

import csv
import io
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional

from .common import (
    DEFAULT_TENANT,
    StoreBase,
    TrainingError,
    clean_text,
    decode_json,
    now,
    stamp,
    today,
)
from .courses import CourseStore, PROGRESS_COMPLETED, _strip_html
from services.identity.ranks import display_title

DUE_SOON_DAYS = 3


def _int(value: Any, fallback: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def _iso(value: Any) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value or "")


def _pct(part: int, total: int) -> int:
    return int(round(part * 100 / total)) if total else 0


class ReportStore(StoreBase):
    async def overview(self) -> Dict[str, Any]:
        active = _int(await self._value(
            "SELECT COUNT(*) FROM training_enrollments WHERE status = 'active'"
        ))
        completed = _int(await self._value(
            "SELECT COUNT(*) FROM training_enrollments WHERE status = 'completed'"
        ))
        overdue = _int(await self._value(
            "SELECT COUNT(*) FROM training_enrollments WHERE status = 'active'"
            " AND due_at IS NOT NULL AND due_at < NOW()"
        ))
        due_soon = _int(await self._value(
            "SELECT COUNT(*) FROM training_enrollments WHERE status = 'active'"
            " AND due_at IS NOT NULL AND due_at >= NOW() AND due_at < NOW() + INTERVAL '3 days'"
        ))
        pending = _int(await self._value(
            "SELECT COUNT(*) FROM training_practical_submissions WHERE status = 'pending'"
        ))
        pending_old = _int(await self._value(
            "SELECT COUNT(*) FROM training_practical_submissions WHERE status = 'pending'"
            " AND created_at < NOW() - INTERVAL '48 hours'"
        ))
        exam_pass = _int(await self._value(
            "SELECT COUNT(*) FROM training_exam_attempts WHERE status <> 'in_progress' AND passed = 1"
        ))
        exam_total = _int(await self._value(
            "SELECT COUNT(*) FROM training_exam_attempts WHERE status <> 'in_progress'"
        ))
        courses = await self._all(
            "SELECT c.id, c.current_version_id, v.title, v.cover_rel_path,"
            " (SELECT COUNT(*) FROM training_enrollments e WHERE e.course_id = c.id AND e.status = 'active') AS active_count,"
            " (SELECT COUNT(*) FROM training_enrollments e WHERE e.course_id = c.id AND e.status = 'completed') AS completed_count"
            " FROM training_courses c JOIN training_course_versions v ON v.id = c.current_version_id"
            " WHERE c.status = 'published' ORDER BY c.sort_weight, c.id DESC LIMIT 8"
        )
        for course in courses:
            total = course["active_count"] + course["completed_count"]
            course["progress"] = _pct(course["completed_count"], total)
        queue = await self._all(
            "SELECT s.id, s.created_at, e.name AS employee_name, c.id AS course_id,"
            " v.title AS course_title, ch.title AS chapter_title"
            " FROM training_practical_submissions s"
            " LEFT JOIN hygiene_employees e ON e.id = s.employee_id"
            " LEFT JOIN training_enrollments en ON en.id = s.enrollment_id"
            " LEFT JOIN training_courses c ON c.id = en.course_id"
            " LEFT JOIN training_course_versions v ON v.id = en.version_id"
            " LEFT JOIN training_chapters ch ON ch.id = s.chapter_id"
            " WHERE s.status = 'pending' ORDER BY s.created_at ASC LIMIT 10"
        )
        return {
            "stats": {
                "active": active,
                "completed": completed,
                "overdue": overdue,
                "due_soon": due_soon,
                "pending_practical": pending,
                "pending_practical_old": pending_old,
                "completion_rate": _pct(completed, active + completed),
                "exam_pass_rate": _pct(exam_pass, exam_total),
            },
            "courses": courses,
            "queue": queue,
            "exam": {"passed": exam_pass, "total": exam_total},
        }

    async def summary(self, start: date, end: date) -> Dict[str, Any]:
        start_ts = datetime.combine(start, datetime.min.time())
        end_ts = datetime.combine(end + timedelta(days=1), datetime.min.time())
        required = _int(await self._value(
            "SELECT COUNT(*) FROM training_enrollments WHERE assigned_at >= ? AND assigned_at < ?",
            (start_ts, end_ts),
        ))
        completed = _int(await self._value(
            "SELECT COUNT(*) FROM training_enrollments WHERE assigned_at >= ? AND assigned_at < ?"
            " AND status = 'completed'",
            (start_ts, end_ts),
        ))
        overdue = _int(await self._value(
            "SELECT COUNT(*) FROM training_enrollments WHERE status = 'active' AND due_at < NOW()"
            " AND assigned_at >= ? AND assigned_at < ?",
            (start_ts, end_ts),
        ))
        people = _int(await self._value(
            "SELECT COUNT(DISTINCT employee_id) FROM training_enrollments"
            " WHERE assigned_at >= ? AND assigned_at < ?",
            (start_ts, end_ts),
        ))
        attempts = _int(await self._value(
            "SELECT COUNT(*) FROM training_exam_attempts WHERE submitted_at >= ? AND submitted_at < ?",
            (start_ts, end_ts),
        ))
        passed = _int(await self._value(
            "SELECT COUNT(*) FROM training_exam_attempts WHERE submitted_at >= ? AND submitted_at < ?"
            " AND passed = 1",
            (start_ts, end_ts),
        ))
        durations = _int(await self._value(
            "SELECT COALESCE(SUM(duration_seconds), 0) FROM training_exam_attempts"
            " WHERE submitted_at >= ? AND submitted_at < ?",
            (start_ts, end_ts),
        ))
        watched = _int(await self._value(
            "SELECT COALESCE(SUM(covered_ms), 0) FROM teaching_watch_sessions"
            " WHERE last_event_at >= ? AND last_event_at < ?",
            (start_ts, end_ts),
        ))
        read_chars = _int(await self._value(
            "SELECT COALESCE(SUM(LENGTH(REGEXP_REPLACE(ch.body_html, '<[^>]+>', '', 'g'))), 0)"
            " FROM training_chapter_progress p JOIN training_chapters ch ON ch.id = p.chapter_id"
            " JOIN training_enrollments e ON e.id = p.enrollment_id"
            " WHERE p.status = 'completed' AND p.completed_at >= ? AND p.completed_at < ?"
            " AND ch.kind = 'richtext'",
            (start_ts, end_ts),
        ))
        minutes = _int(watched / 60000 + read_chars / 1000 * 3 + durations / 60)
        return {
            "start": _iso(start),
            "end": _iso(end),
            "required": required,
            "completed": completed,
            "completion_rate": _pct(completed, required),
            "overdue": overdue,
            "people": people,
            "exam_passed": passed,
            "exam_total": attempts,
            "exam_pass_rate": _pct(passed, attempts),
            "hours": round(minutes / 60, 1),
            "minutes": minutes,
        }

    async def courses(self, start: date, end: date) -> List[Dict[str, Any]]:
        start_ts = datetime.combine(start, datetime.min.time())
        end_ts = datetime.combine(end + timedelta(days=1), datetime.min.time())
        rows = await self._all(
            "SELECT c.id, c.current_version_id, v.title,"
            " COUNT(e.id) AS assigned,"
            " COUNT(e.id) FILTER (WHERE e.status = 'completed') AS completed,"
            " COUNT(e.id) FILTER (WHERE e.status = 'active' AND e.due_at < NOW()) AS overdue,"
            " COALESCE(AVG(CASE WHEN e.status = 'completed' THEN 1.0 ELSE 0.0 END), 0) AS rate"
            " FROM training_courses c"
            " JOIN training_course_versions v ON v.id = c.current_version_id"
            " LEFT JOIN training_enrollments e ON e.course_id = c.id"
            "   AND e.assigned_at >= ? AND e.assigned_at < ?"
            " WHERE c.status = 'published'"
            " GROUP BY c.id, c.current_version_id, v.title ORDER BY assigned DESC, c.id",
            (start_ts, end_ts),
        )
        for row in rows:
            row["rate"] = _pct(_int(row["completed"]), _int(row["assigned"]))
        return rows

    async def people(self, start: date, end: date) -> List[Dict[str, Any]]:
        start_ts = datetime.combine(start, datetime.min.time())
        end_ts = datetime.combine(end + timedelta(days=1), datetime.min.time())
        rows = await self._all(
            "SELECT e.id, e.name, e.job_title, e.job_rank,"
            " COUNT(en.id) AS assigned,"
            " COUNT(en.id) FILTER (WHERE en.status = 'completed') AS completed,"
            " COUNT(en.id) FILTER (WHERE en.status = 'active' AND en.due_at < NOW()) AS overdue,"
            " COALESCE(SUM(CASE WHEN en.status = 'completed' THEN 1 ELSE 0 END), 0) AS done"
            " FROM hygiene_employees e"
            " LEFT JOIN training_enrollments en ON en.employee_id = e.id"
            "   AND en.assigned_at >= ? AND en.assigned_at < ?"
            " WHERE e.disabled = 0 GROUP BY e.id, e.name, e.job_title, e.job_rank"
            " ORDER BY overdue DESC, assigned DESC, e.name",
            (start_ts, end_ts),
        )
        for row in rows:
            row["rate"] = _pct(_int(row["completed"]), _int(row["assigned"]))
        return rows

    async def overdue(self) -> List[Dict[str, Any]]:
        rows = await self._all(
            "SELECT en.*, e.name AS employee_name, c.id AS course_id,"
            " v.title AS course_title,"
            " (SELECT COUNT(*) FROM training_chapter_progress p"
            "   WHERE p.enrollment_id = en.id AND p.status = 'completed') AS done_chapters,"
            " (SELECT COUNT(*) FROM training_chapters ch WHERE ch.version_id = en.version_id) AS total_chapters"
            " FROM training_enrollments en"
            " JOIN hygiene_employees e ON e.id = en.employee_id"
            " JOIN training_courses c ON c.id = en.course_id"
            " JOIN training_course_versions v ON v.id = en.version_id"
            " WHERE en.status = 'active' AND en.due_at < NOW()"
            " ORDER BY en.due_at ASC"
        )
        for row in rows:
            due = stamp(row.get("due_at"))
            row["days_overdue"] = max(0, (today() - due.date()).days) if due else 0
            row["progress"] = _pct(_int(row["done_chapters"]), _int(row["total_chapters"]))
        return rows

    async def pending(self) -> List[Dict[str, Any]]:
        """未学完的报名（店长「未完成名单」与一键提醒的数据源）。

        与 overdue() 的差别：这里不限「已过期」，只要 status=\'active\' 就算没学完；
        按到期时间排（没设到期的排最后），同到期按姓名。
        """
        rows = await self._all(
            "SELECT en.id AS enrollment_id, en.employee_id, e.name AS employee_name,"
            " en.course_id, v.title AS course_title, en.assigned_at, en.due_at,"
            " (SELECT COUNT(*) FROM training_chapter_progress p"
            "   WHERE p.enrollment_id = en.id AND p.status = 'completed') AS done_chapters,"
            " (SELECT COUNT(*) FROM training_chapters ch WHERE ch.version_id = en.version_id) AS total_chapters"
            " FROM training_enrollments en"
            " JOIN hygiene_employees e ON e.id = en.employee_id"
            " JOIN training_courses c ON c.id = en.course_id"
            " JOIN training_course_versions v ON v.id = en.version_id"
            " WHERE en.status = 'active' AND e.disabled = 0"
            " ORDER BY en.due_at ASC NULLS LAST, e.name"
        )
        moment = now()
        for row in rows:
            due = stamp(row.get("due_at"))
            row["progress"] = _pct(
                _int(row["done_chapters"]), _int(row["total_chapters"])
            )
            row["days_left"] = (due.date() - today()).days if due else None
            row["overdue"] = bool(due and due < moment)
        return rows

    async def archive_people(self) -> List[Dict[str, Any]]:
        rows = await self._all(
            "SELECT e.id, e.name, e.job_title, e.job_rank, e.created_at, e.hire_date,"
            " COUNT(en.id) AS assigned,"
            " COUNT(en.id) FILTER (WHERE en.status = 'completed') AS completed,"
            " COUNT(en.id) FILTER (WHERE en.status = 'active' AND en.due_at < NOW()) AS overdue,"
            " MAX(en.assigned_at) AS last_at"
            " FROM hygiene_employees e"
            " LEFT JOIN training_enrollments en ON en.employee_id = e.id"
            " WHERE e.disabled = 0 GROUP BY e.id, e.name, e.job_title, e.job_rank, e.created_at, e.hire_date"
            " ORDER BY overdue DESC, completed DESC, e.name"
        )
        return rows

    async def archive_detail(self, employee_id: int) -> Dict[str, Any]:
        employee = await self._one(
            "SELECT id, name, job_title, job_rank, created_at, hire_date FROM hygiene_employees WHERE id = ?",
            (int(employee_id),),
        )
        if not employee:
            raise TrainingError("not_found", "员工不存在")
        enrollments = await self._all(
            "SELECT en.*, c.id AS course_id, v.title AS course_title, v.version_no, v.cover_rel_path,"
            " (SELECT COUNT(*) FROM training_chapter_progress p"
            "   WHERE p.enrollment_id = en.id AND p.status = 'completed') AS done_chapters,"
            " (SELECT COUNT(*) FROM training_chapters ch WHERE ch.version_id = en.version_id) AS total_chapters"
            " FROM training_enrollments en"
            " JOIN training_courses c ON c.id = en.course_id"
            " JOIN training_course_versions v ON v.id = en.version_id"
            " WHERE en.employee_id = ? ORDER BY en.id DESC",
            (int(employee_id),),
        )
        for row in enrollments:
            row["progress"] = _pct(_int(row["done_chapters"]), _int(row["total_chapters"]))
            row["cover_url"] = f"/api/training/courses/{row['course_id']}/cover?v={row['version_id']}"
        attempts = await self._all(
            "SELECT a.*, e.title AS exam_title FROM training_exam_attempts a"
            " JOIN training_exams e ON e.id = a.exam_id"
            " WHERE a.employee_id = ? ORDER BY a.id DESC LIMIT 50",
            (int(employee_id),),
        )
        practicals = await self._all(
            "SELECT s.*, ch.title AS chapter_title FROM training_practical_submissions s"
            " LEFT JOIN training_chapters ch ON ch.id = s.chapter_id"
            " WHERE s.employee_id = ? ORDER BY s.id DESC LIMIT 50",
            (int(employee_id),),
        )
        courses = CourseStore(self._conn)
        minutes = await courses._learning_minutes(int(employee_id))
        return {
            "employee": employee,
            "enrollments": enrollments,
            "attempts": attempts,
            "practicals": practicals,
            "minutes": minutes,
        }

    async def settings(self) -> Dict[str, Any]:
        row = await self._one(
            "SELECT * FROM training_settings WHERE id = 1"
        )
        if not row:
            row = {
                "id": 1, "webhook_id": None, "weekly_enabled": 1, "weekly_dow": 1,
                "weekly_time": "09:00", "minutes_per_1000_chars": 3.0,
            }
        webhooks = []
        try:
            webhooks = await self._all(
                "SELECT id, name FROM wecom_push_webhooks ORDER BY id"
            )
        except Exception:
            webhooks = []
        return {"settings": row, "webhooks": webhooks}

    async def update_settings(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        current = (await self.settings())["settings"]
        webhook_id = payload.get("webhook_id", current.get("webhook_id"))
        if webhook_id in ("", 0):
            webhook_id = None
        weekly_enabled = 1 if payload.get("weekly_enabled", current.get("weekly_enabled")) else 0
        weekly_dow = max(0, min(6, _int(payload.get("weekly_dow", current.get("weekly_dow")), 1)))
        weekly_time = clean_text(payload.get("weekly_time", current.get("weekly_time")), limit=5) or "09:00"
        if len(weekly_time) != 5 or ":" not in weekly_time:
            raise TrainingError("invalid", "发送时间要写成 HH:MM")
        minutes = float(payload.get("minutes_per_1000_chars", current.get("minutes_per_1000_chars")) or 3.0)
        if minutes <= 0 or minutes > 60:
            raise TrainingError("invalid", "每 1000 字折算分钟数不对")
        await self._execute(
            "UPDATE training_settings SET webhook_id = ?, weekly_enabled = ?, weekly_dow = ?,"
            " weekly_time = ?, minutes_per_1000_chars = ?, updated_at = NOW() WHERE id = 1",
            (webhook_id, weekly_enabled, weekly_dow, weekly_time, minutes),
        )
        await self._commit()
        return await self.settings()

    async def export_rows(self, start: date, end: date) -> List[List[Any]]:
        summary = await self.summary(start, end)
        people = await self.people(start, end)
        rows: List[List[Any]] = [["员工", "岗位", "报名", "完成", "逾期", "完成率"]]
        for person in people:
            rows.append([
                person.get("name") or "",
                display_title(person.get("job_title"), person.get("job_rank")),
                person.get("assigned") or 0, person.get("completed") or 0,
                person.get("overdue") or 0, f"{person.get('rate') or 0}%",
            ])
        rows.append([])
        rows.append(["区间", f"{summary['start']} ~ {summary['end']}"])
        rows.append(["应完成", summary["required"], "完成", summary["completed"],
                     "完成率", f"{summary['completion_rate']}%", "逾期", summary["overdue"]])
        rows.append(["考试通过率", f"{summary['exam_pass_rate']}%", "学时", f"{summary['hours']} 小时"])
        return rows


def rows_to_csv(rows: List[List[Any]]) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    for row in rows:
        writer.writerow(row)
    return ("\ufeff" + buffer.getvalue()).encode("utf-8")


__all__ = ["ReportStore", "rows_to_csv"]
