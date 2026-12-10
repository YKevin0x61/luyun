"""题库、考试、指派与作答（spec §7、§9）。

考试卷不是固定题单：每次开考按 rules 从题库抽题并快照，选项洗牌，交卷按快照判
分。快照保证改题库不影响已交的卷子。严格模式（rules.strict）下第一次切屏就自动
交卷；普通模式只记违规次数，不强制交。
"""

from __future__ import annotations

import json
import random
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence

from .common import (
    DEFAULT_TENANT,
    StoreBase,
    TrainingError,
    clean_list,
    clean_text,
    decode_json,
    now,
    stamp,
)
from .courses import PROGRESS_COMPLETED

QUESTION_KINDS = ("single", "multiple", "truefalse")
MAX_OPTIONS = 8
MAX_QUESTIONS_PER_EXAM = 200
RESULT_GRACE_SECONDS = 300


def _int(value: Any, fallback: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def _iso(value: Any) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value or "")


def _option_text(item: Any) -> str:
    if isinstance(item, dict):
        return str(item.get("text") or item.get("label") or "").strip()
    return str(item or "").strip()


def normalize_rules(value: Any) -> Dict[str, Any]:
    if isinstance(value, dict):
        items = value.get("items") or []
        tags = value.get("tags") or []
        strict = bool(value.get("strict"))
    else:
        items = value or []
        tags = []
        strict = False
    clean_items = []
    for raw in items:
        kind = str((raw or {}).get("kind") or "")
        count = _int((raw or {}).get("count"), 0)
        points = _int((raw or {}).get("points"), 0)
        if kind not in QUESTION_KINDS:
            raise TrainingError("invalid", "组卷规则里有不认识的题型")
        if count <= 0 or points <= 0:
            raise TrainingError("invalid", "组卷规则的题数和分值必须大于 0")
        clean_items.append({"kind": kind, "count": count, "points": points})
    if not clean_items:
        raise TrainingError("invalid", "至少要有一条组卷规则")
    if sum(i["count"] for i in clean_items) > MAX_QUESTIONS_PER_EXAM:
        raise TrainingError("invalid", "一张卷子不能超过 200 题")
    return {"items": clean_items, "strict": strict, "tags": clean_list(tags, limit=20, item_limit=30)}


def _rules(exam: Dict[str, Any]) -> Dict[str, Any]:
    try:
        return normalize_rules(decode_json(exam.get("rules"), []))
    except TrainingError:
        return {"items": [], "strict": False, "tags": []}


def _question_view(row: Dict[str, Any], *, with_correct: bool = False) -> Dict[str, Any]:
    options = decode_json(row.get("options"), [])
    clean = [_option_text(o) for o in options if _option_text(o)]
    view = {
        "id": row["id"],
        "kind": row["kind"],
        "stem": row["stem"],
        "options": clean,
        "tags": decode_json(row.get("tags"), []),
        "active": bool(row.get("active", 1)),
        "updated_at": _iso(row.get("updated_at")),
    }
    if with_correct:
        view["correct"] = [_int(x) for x in decode_json(row.get("correct"), [])]
        view["explanation"] = row.get("explanation") or ""
    return view


def _normalize_question(payload: Dict[str, Any]) -> Dict[str, Any]:
    kind = str(payload.get("kind") or "")
    if kind not in QUESTION_KINDS:
        raise TrainingError("invalid", "题型不对")
    stem = clean_text(payload.get("stem"), limit=2000)
    if not stem:
        raise TrainingError("invalid", "题干不能为空")
    if kind == "truefalse":
        options = ["正确", "错误"]
    else:
        options = [_option_text(x) for x in (payload.get("options") or [])]
        options = [o for o in options if o]
        if len(options) < 2 or len(options) > MAX_OPTIONS:
            raise TrainingError("invalid", "选项要有 2–8 个")
    correct = payload.get("correct") or []
    if not isinstance(correct, list):
        correct = [correct]
    correct_set = sorted({_int(x) for x in correct if 0 <= _int(x) < len(options)})
    if not correct_set:
        raise TrainingError("invalid", "至少要有 1 个正确答案")
    if kind in ("single", "truefalse") and len(correct_set) != 1:
        raise TrainingError("invalid", "单选题只能有 1 个正确答案")
    if kind == "multiple" and len(correct_set) < 2:
        raise TrainingError("invalid", "多选题至少要有 2 个正确答案")
    tags = clean_list(payload.get("tags"), limit=12, item_limit=20)
    explanation = clean_text(payload.get("explanation"), limit=2000)
    return {
        "kind": kind,
        "stem": stem,
        "options": options,
        "correct": correct_set,
        "explanation": explanation,
        "tags": tags,
    }


async def check_quota(store: StoreBase, exam: Dict[str, Any]) -> Dict[str, int]:
    rules = _rules(exam)
    counts: Dict[str, int] = {}
    tags = rules.get("tags") or []
    for item in rules["items"]:
        kind = item["kind"]
        if kind in counts:
            continue
        params: List[Any] = [kind]
        clause = " AND active = 1 AND kind = ?"
        if tags:
            clause += " AND tags && ?"
            params.append(tags)
        value = await store._value(
            "SELECT COUNT(*) FROM training_questions WHERE 1=1" + clause, params
        )
        counts[kind] = _int(value)
    for item in rules["items"]:
        if counts.get(item["kind"], 0) < item["count"]:
            labels = {"single": "单选", "multiple": "多选", "truefalse": "判断"}
            raise TrainingError(
                "invalid",
                f"题库里可用的{labels[item['kind']]}题只有 {counts.get(item['kind'], 0)} 道，"
                f"不够抽 {item['count']} 道",
            )
    return counts


class ExamStore(StoreBase):
    # ------------------------------------------------------------------ 题库
    async def list_questions(self, *, kind: str = "", tag: str = "", q: str = "", include_inactive: bool = False) -> List[Dict[str, Any]]:
        where = ["tenant_id = ?"]
        params: List[Any] = [DEFAULT_TENANT]
        if not include_inactive:
            where.append("active = 1")
        if kind:
            where.append("kind = ?")
            params.append(kind)
        if tag:
            where.append("tags && ?")
            params.append([tag])
        text = clean_text(q, limit=100)
        if text:
            where.append("stem ILIKE ?")
            params.append("%" + text.replace("%", "\\%").replace("_", "\\_") + "%")
        rows = await self._all(
            "SELECT * FROM training_questions WHERE " + " AND ".join(where) +
            " ORDER BY id DESC",
            params,
        )
        return [_question_view(r, with_correct=True) for r in rows]

    async def create_question(self, payload: Dict[str, Any], *, actor: str = "") -> Dict[str, Any]:
        data = _normalize_question(payload)
        await self._execute(
            "INSERT INTO training_questions"
            " (tenant_id, kind, stem, options, correct, explanation, tags, active, created_at, updated_at)"
            " VALUES (?, ?, ?, ?::jsonb, ?::jsonb, ?, ?, 1, NOW(), NOW())",
            (
                DEFAULT_TENANT,
                data["kind"],
                data["stem"],
                json.dumps(data["options"], ensure_ascii=False),
                json.dumps(data["correct"]),
                data["explanation"],
                data["tags"],
            ),
        )
        question_id = int(await self._value("SELECT LASTVAL()"))
        await self._commit()
        row = await self._one("SELECT * FROM training_questions WHERE id = ?", (question_id,))
        return _question_view(row, with_correct=True)

    async def update_question(self, question_id: int, payload: Dict[str, Any]) -> Dict[str, Any]:
        existing = await self._one(
            "SELECT * FROM training_questions WHERE id = ?", (int(question_id),)
        )
        if not existing:
            raise TrainingError("not_found", "题目不存在")
        merged = {
            "kind": payload.get("kind", existing["kind"]),
            "stem": payload.get("stem", existing["stem"]),
            "options": payload.get("options", decode_json(existing.get("options"), [])),
            "correct": payload.get("correct", decode_json(existing.get("correct"), [])),
            "explanation": payload.get("explanation", existing.get("explanation") or ""),
            "tags": payload.get("tags", decode_json(existing.get("tags"), [])),
        }
        data = _normalize_question(merged)
        await self._execute(
            "UPDATE training_questions SET kind = ?, stem = ?, options = ?::jsonb,"
            " correct = ?::jsonb, explanation = ?, tags = ?, active = ?, updated_at = NOW()"
            " WHERE id = ?",
            (
                data["kind"], data["stem"],
                json.dumps(data["options"], ensure_ascii=False),
                json.dumps(data["correct"]),
                data["explanation"], data["tags"],
                1 if payload.get("active", existing.get("active", 1)) else 0,
                int(question_id),
            ),
        )
        await self._commit()
        row = await self._one("SELECT * FROM training_questions WHERE id = ?", (int(question_id),))
        return _question_view(row, with_correct=True)

    async def deactivate_question(self, question_id: int) -> None:
        await self._execute(
            "UPDATE training_questions SET active = 0, updated_at = NOW() WHERE id = ?",
            (int(question_id),),
        )
        await self._commit()

    # ------------------------------------------------------------------ 考试
    async def list_exams(self) -> List[Dict[str, Any]]:
        rows = await self._all(
            "SELECT * FROM training_exams WHERE tenant_id = ? AND status <> 'archived'"
            " ORDER BY id DESC",
            (DEFAULT_TENANT,),
        )
        for row in rows:
            row["rules"] = _rules(row)
            row["question_count"] = sum(i["count"] for i in row["rules"]["items"])
            row["total_points"] = sum(i["count"] * i["points"] for i in row["rules"]["items"])
        return rows

    async def exam_detail(self, exam_id: int) -> Dict[str, Any]:
        exam = await self._one(
            "SELECT * FROM training_exams WHERE id = ?", (int(exam_id),)
        )
        if not exam:
            raise TrainingError("not_found", "考试不存在")
        exam["rules"] = _rules(exam)
        exam["assignments"] = await self._all(
            "SELECT * FROM training_exam_assignments WHERE exam_id = ? ORDER BY id DESC",
            (int(exam_id),),
        )
        counts: Dict[str, int] = {}
        for kind in QUESTION_KINDS:
            counts[kind] = _int(await self._value(
                "SELECT COUNT(*) FROM training_questions WHERE tenant_id = ? AND kind = ? AND active = 1",
                (DEFAULT_TENANT, kind),
            ))
        exam["bank_counts"] = counts
        exam["question_count"] = sum(i["count"] for i in exam["rules"]["items"])
        exam["total_points"] = sum(i["count"] * i["points"] for i in exam["rules"]["items"])
        return exam

    async def create_exam(self, payload: Dict[str, Any], *, actor: str = "") -> Dict[str, Any]:
        title = clean_text(payload.get("title"), limit=120)
        if not title:
            raise TrainingError("invalid", "考试名称不能为空")
        rules = normalize_rules(payload.get("rules"))
        pass_score = _int(payload.get("pass_score"), 80)
        duration = _int(payload.get("duration_minutes"), 30)
        max_attempts = _int(payload.get("max_attempts"), 3)
        gap = _int(payload.get("retry_gap_minutes"), 10)
        if not 0 <= pass_score <= 1000:
            raise TrainingError("invalid", "及格分不对")
        if duration <= 0 or duration > 240:
            raise TrainingError("invalid", "考试时长要在 1–240 分钟")
        if max_attempts <= 0:
            raise TrainingError("invalid", "考试次数至少 1 次")
        await self._execute(
            "INSERT INTO training_exams"
            " (tenant_id, title, description, status, rules, pass_score, duration_minutes,"
            "  max_attempts, retry_gap_minutes, created_by, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?::jsonb, ?, ?, ?, ?, ?, NOW(), NOW())",
            (
                DEFAULT_TENANT, title, clean_text(payload.get("description"), limit=2000),
                str(payload.get("status") or "draft"), json.dumps(rules, ensure_ascii=False),
                pass_score, duration, max_attempts, gap, actor,
            ),
        )
        exam_id = int(await self._value("SELECT LASTVAL()"))
        await self._commit()
        return await self.exam_detail(exam_id)

    async def update_exam(self, exam_id: int, payload: Dict[str, Any], *, actor: str = "") -> Dict[str, Any]:
        existing = await self._one("SELECT * FROM training_exams WHERE id = ?", (int(exam_id),))
        if not existing:
            raise TrainingError("not_found", "考试不存在")
        rules = normalize_rules(payload.get("rules", decode_json(existing.get("rules"), [])))
        title = clean_text(payload.get("title", existing["title"]), limit=120)
        if not title:
            raise TrainingError("invalid", "考试名称不能为空")
        status = str(payload.get("status", existing["status"]))
        if status not in ("draft", "published", "archived"):
            raise TrainingError("invalid", "考试状态不对")
        await self._execute(
            "UPDATE training_exams SET title = ?, description = ?, status = ?,"
            " rules = ?::jsonb, pass_score = ?, duration_minutes = ?, max_attempts = ?,"
            " retry_gap_minutes = ?, updated_at = NOW() WHERE id = ?",
            (
                title,
                clean_text(payload.get("description", existing.get("description") or ""), limit=2000),
                status,
                json.dumps(rules, ensure_ascii=False),
                _int(payload.get("pass_score", existing["pass_score"]), 80),
                _int(payload.get("duration_minutes", existing["duration_minutes"]), 30),
                _int(payload.get("max_attempts", existing["max_attempts"]), 3),
                _int(payload.get("retry_gap_minutes", existing["retry_gap_minutes"]), 10),
                int(exam_id),
            ),
        )
        await self._commit()
        return await self.exam_detail(int(exam_id))

    async def preview(self, exam_id: int) -> Dict[str, Any]:
        exam = await self.exam_detail(exam_id)
        snapshot = await self._draw(exam)
        return {"exam": {k: v for k, v in exam.items() if k != "assignments"}, "questions": snapshot}

    async def _draw(self, exam: Dict[str, Any]) -> List[Dict[str, Any]]:
        rules = _rules(exam)
        snapshot: List[Dict[str, Any]] = []
        rng = random.SystemRandom()
        for item in rules["items"]:
            params: List[Any] = [DEFAULT_TENANT, item["kind"]]
            clause = " WHERE tenant_id = ? AND active = 1 AND kind = ?"
            if rules.get("tags"):
                clause += " AND tags && ?"
                params.append(rules["tags"])
            rows = await self._all(
                "SELECT * FROM training_questions" + clause + " ORDER BY RANDOM() LIMIT ?",
                params + [item["count"]],
            )
            if len(rows) < item["count"]:
                raise TrainingError("conflict", "题库里可用的题不够，请先补题或改组卷规则")
            for row in rows:
                options = decode_json(row.get("options"), [])
                texts = [_option_text(o) for o in options if _option_text(o)]
                correct = [_int(x) for x in decode_json(row.get("correct"), [])]
                indexes = list(range(len(texts)))
                if row["kind"] != "truefalse":
                    rng.shuffle(indexes)
                shuffled = [texts[i] for i in indexes]
                correct_shuffled = [indexes.index(c) for c in correct if c in indexes]
                snapshot.append({
                    "question_id": int(row["id"]),
                    "kind": row["kind"],
                    "stem": row["stem"],
                    "options": shuffled,
                    "correct": sorted(correct_shuffled),
                    "points": item["points"],
                })
        return snapshot

    def _public_snapshot(self, snapshot: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
        out = []
        for item in snapshot:
            out.append({
                "question_id": item["question_id"],
                "kind": item["kind"],
                "stem": item["stem"],
                "options": item["options"],
                "points": item["points"],
            })
        return out

    # ------------------------------------------------------------------ 指派
    async def add_assignment(self, exam_id: int, payload: Dict[str, Any], *, actor: str = "") -> Dict[str, Any]:
        exam = await self.exam_detail(exam_id)
        target_kind = str(payload.get("target_kind") or "")
        target_value = clean_text(payload.get("target_value"), limit=120)
        if target_kind not in ("station", "employee") or not target_value:
            raise TrainingError("invalid", "指派对象不对")
        due_days = max(0, _int(payload.get("due_days"), 0))
        await self._execute(
            "INSERT INTO training_exam_assignments"
            " (tenant_id, exam_id, target_kind, target_value, due_days, active, created_by, created_at)"
            " VALUES (?, ?, ?, ?, ?, 1, ?, NOW())",
            (DEFAULT_TENANT, int(exam_id), target_kind, target_value, due_days, actor),
        )
        assignment_id = int(await self._value("SELECT LASTVAL()"))
        employees = []
        if target_kind == "employee":
            row = await self._one(
                "SELECT id, name FROM hygiene_employees WHERE id = ?", (_int(target_value),)
            )
            if row:
                employees = [row]
        else:
            employees = await self._all(
                "SELECT DISTINCT e.id, e.name FROM hygiene_employees e"
                " JOIN employee_stations es ON es.employee_id = e.id AND es.ended_on IS NULL"
                " WHERE es.station_slug = ?",
                (target_value,),
            )
        due_at = now() + timedelta(days=due_days) if due_days else None
        for employee in employees:
            existed = await self._one(
                "SELECT id FROM training_exam_tasks WHERE employee_id = ? AND exam_id = ?"
                " AND enrollment_id IS NULL AND status = 'assigned'",
                (employee["id"], int(exam_id)),
            )
            if existed:
                continue
            await self._execute(
                "INSERT INTO training_exam_tasks"
                " (tenant_id, employee_id, exam_id, enrollment_id, source, status, due_at,"
                "  best_score, attempts_used, created_at, updated_at)"
                " VALUES (?, ?, ?, NULL, 'station' IF ? = 'station' ELSE 'assigned', 'assigned', ?, 0, 0, NOW(), NOW())"
                .replace("'station' IF ? = 'station' ELSE 'assigned'", "?")
                .replace("VALUES (?, ?, ?, NULL, ?", "VALUES (?, ?, ?, NULL, ?"),
                (
                    DEFAULT_TENANT, employee["id"], int(exam_id),
                    "station" if target_kind == "station" else "assigned",
                    due_at,
                ),
            )
        await self._commit()
        return {
            "assignment_id": assignment_id,
            "employees": len(employees),
            "employee_ids": [int(row["id"]) for row in employees],
            "exam": exam,
        }

    async def remove_assignment(self, exam_id: int, assignment_id: int) -> None:
        await self._execute(
            "UPDATE training_exam_assignments SET active = 0, ended_at = NOW()"
            " WHERE id = ? AND exam_id = ?",
            (int(assignment_id), int(exam_id)),
        )
        await self._commit()

    async def extra_attempts(self, task_id: int, extra: int) -> Dict[str, Any]:
        await self._execute(
            "UPDATE training_exam_tasks SET extra_attempts = extra_attempts + ?,"
            " status = CASE WHEN status = 'failed' THEN 'assigned' ELSE status END,"
            " updated_at = NOW() WHERE id = ?",
            (max(1, int(extra)), int(task_id)),
        )
        await self._commit()
        return await self._one("SELECT * FROM training_exam_tasks WHERE id = ?", (int(task_id),))

    # ------------------------------------------------------------------ 员工任务
    async def list_tasks(self, employee_id: int) -> List[Dict[str, Any]]:
        rows = await self._all(
            "SELECT t.*, e.title AS exam_title, e.pass_score, e.duration_minutes,"
            " e.max_attempts, e.rules, c.id AS course_id, v.title AS course_title"
            " FROM training_exam_tasks t"
            " JOIN training_exams e ON e.id = t.exam_id"
            " LEFT JOIN training_enrollments en ON en.id = t.enrollment_id"
            " LEFT JOIN training_courses c ON c.id = en.course_id"
            " LEFT JOIN training_course_versions v ON v.id = en.version_id"
            " WHERE t.employee_id = ? ORDER BY CASE t.status WHEN 'assigned' THEN 0 ELSE 1 END,"
            " t.due_at ASC NULLS LAST, t.id DESC",
            (int(employee_id),),
        )
        for row in rows:
            row["rules"] = _rules(row)
            row["max_attempts_total"] = _int(row.get("max_attempts"), 3) + _int(row.get("extra_attempts"), 0)
            row["attempts_left"] = max(0, row["max_attempts_total"] - _int(row.get("attempts_used")))
        return rows

    async def task_detail(self, employee_id: int, task_id: int) -> Dict[str, Any]:
        task = await self._one(
            "SELECT t.*, e.title AS exam_title, e.description, e.pass_score, e.duration_minutes,"
            " e.max_attempts, e.rules, e.retry_gap_minutes, e.status AS exam_status"
            " FROM training_exam_tasks t JOIN training_exams e ON e.id = t.exam_id"
            " WHERE t.id = ? AND t.employee_id = ?",
            (int(task_id), int(employee_id)),
        )
        if not task:
            raise TrainingError("not_found", "考试任务不存在")
        task["rules"] = _rules(task)
        task["max_attempts_total"] = _int(task.get("max_attempts"), 3) + _int(task.get("extra_attempts"), 0)
        task["attempts_left"] = max(0, task["max_attempts_total"] - _int(task.get("attempts_used")))
        attempt = await self._one(
            "SELECT * FROM training_exam_attempts WHERE task_id = ? AND status = 'in_progress'"
            " ORDER BY id DESC LIMIT 1",
            (int(task_id),),
        )
        if attempt:
            task["attempt"] = await self.attempt_detail(int(employee_id), int(attempt["id"]))
        last = await self._one(
            "SELECT * FROM training_exam_attempts WHERE task_id = ? AND status <> 'in_progress'"
            " ORDER BY id DESC LIMIT 1",
            (int(task_id),),
        )
        task["last_attempt"] = self._attempt_summary(last) if last else None
        return task

    def _attempt_summary(self, row: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "id": row["id"],
            "attempt_no": row["attempt_no"],
            "status": row["status"],
            "score": row["score"],
            "passed": bool(row["passed"]),
            "started_at": _iso(row.get("started_at")),
            "submitted_at": _iso(row.get("submitted_at")),
            "duration_seconds": row.get("duration_seconds"),
        }

    async def start(self, employee_id: int, task_id: int) -> Dict[str, Any]:
        task = await self.task_detail(employee_id, task_id)
        if task["status"] == "passed":
            raise TrainingError("conflict", "这场考试已经通过了")
        if task.get("exam_status") != "published":
            raise TrainingError("conflict", "这场考试还没有发布")
        if task.get("enrollment_id"):
            await self._check_course_ready(int(task["enrollment_id"]))
        attempt = await self._one(
            "SELECT * FROM training_exam_attempts WHERE task_id = ? AND status = 'in_progress'"
            " ORDER BY id DESC LIMIT 1",
            (int(task_id),),
        )
        if attempt:
            return await self.attempt_detail(employee_id, int(attempt["id"]))
        used = _int(task.get("attempts_used"))
        if used >= _int(task.get("max_attempts_total"), 3):
            raise TrainingError("conflict", "考试次数用完了，请联系店长加派次数")
        last = await self._one(
            "SELECT * FROM training_exam_attempts WHERE task_id = ? AND status <> 'in_progress'"
            " ORDER BY id DESC LIMIT 1",
            (int(task_id),),
        )
        gap = _int(task.get("retry_gap_minutes"), 10)
        submitted = stamp((last or {}).get("submitted_at"))
        if last and gap > 0 and submitted and now() < submitted + timedelta(minutes=gap):
            wait = int((submitted + timedelta(minutes=gap) - now()).total_seconds() // 60) + 1
            raise TrainingError("conflict", f"再等 {wait} 分钟才能补考")
        exam = await self._one("SELECT * FROM training_exams WHERE id = ?", (task["exam_id"],))
        snapshot = await self._draw(exam)
        next_no = _int(await self._value(
            "SELECT COALESCE(MAX(attempt_no), 0) + 1 FROM training_exam_attempts WHERE task_id = ?",
            (int(task_id),),
        ) or 1)
        await self._execute(
            "INSERT INTO training_exam_attempts"
            " (tenant_id, task_id, employee_id, exam_id, attempt_no, status, started_at,"
            "  question_snapshot, answers, violation_count, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, 'in_progress', NOW(), ?::jsonb, '{}'::jsonb, 0, NOW(), NOW())",
            (
                DEFAULT_TENANT, int(task_id), int(employee_id), int(task["exam_id"]),
                next_no, json.dumps(snapshot, ensure_ascii=False),
            ),
        )
        attempt_id = int(await self._value("SELECT LASTVAL()"))
        await self._execute("UPDATE training_exam_tasks SET updated_at = NOW() WHERE id = ?", (int(task_id),))
        await self._commit()
        return await self.attempt_detail(employee_id, attempt_id)

    async def _check_course_ready(self, enrollment_id: int) -> None:
        rows = await self._all(
            "SELECT status FROM training_chapter_progress WHERE enrollment_id = ?", (int(enrollment_id),)
        )
        if rows and not all(r["status"] == PROGRESS_COMPLETED for r in rows):
            raise TrainingError("locked", "先把课程章节学完，才能参加结业考试")

    async def attempt_detail(self, employee_id: int, attempt_id: int) -> Dict[str, Any]:
        attempt = await self._one(
            "SELECT * FROM training_exam_attempts WHERE id = ? AND employee_id = ?",
            (int(attempt_id), int(employee_id)),
        )
        if not attempt:
            raise TrainingError("not_found", "答卷不存在")
        exam = await self._one("SELECT * FROM training_exams WHERE id = ?", (attempt["exam_id"],))
        snapshot = decode_json(attempt.get("question_snapshot"), [])
        deadline = stamp(attempt.get("started_at"))
        if deadline:
            deadline = deadline + timedelta(minutes=_int(exam.get("duration_minutes"), 30))
        base = {
            "attempt_id": attempt["id"],
            "task_id": attempt["task_id"],
            "status": attempt["status"],
            "attempt_no": attempt["attempt_no"],
            "started_at": _iso(attempt.get("started_at")),
            "deadline_at": _iso(deadline),
            "duration_minutes": _int(exam.get("duration_minutes"), 30),
            "pass_score": _int(exam.get("pass_score"), 80),
            "strict": _rules(exam).get("strict", False),
            "violation_count": _int(attempt.get("violation_count")),
            "answers": decode_json(attempt.get("answers"), {}),
        }
        if attempt["status"] == "in_progress":
            base["questions"] = self._public_snapshot(snapshot)
        else:
            base["result"] = self._result(attempt, snapshot)
        return base

    async def save_answers(
        self, employee_id: int, attempt_id: int, answers: Dict[str, Any],
        *, violation: bool = False,
    ) -> Dict[str, Any]:
        attempt = await self._one(
            "SELECT * FROM training_exam_attempts WHERE id = ? AND employee_id = ?",
            (int(attempt_id), int(employee_id)),
        )
        if not attempt:
            raise TrainingError("not_found", "答卷不存在")
        if attempt["status"] != "in_progress":
            return await self.attempt_detail(employee_id, attempt_id)
        exam = await self._one("SELECT * FROM training_exams WHERE id = ?", (attempt["exam_id"],))
        strict = _rules(exam).get("strict", False)
        violations = _int(attempt.get("violation_count")) + (1 if violation else 0)
        await self._execute(
            "UPDATE training_exam_attempts SET answers = ?::jsonb, violation_count = ?,"
            " updated_at = NOW() WHERE id = ?",
            (json.dumps(answers or {}, ensure_ascii=False), violations, int(attempt_id)),
        )
        await self._commit()
        if strict and violations > 0:
            return await self.submit(employee_id, attempt_id, auto=True)
        return await self.attempt_detail(employee_id, attempt_id)

    async def submit(
        self, employee_id: int, attempt_id: int, *, answers: Optional[Dict[str, Any]] = None,
        auto: bool = False,
    ) -> Dict[str, Any]:
        attempt = await self._one(
            "SELECT * FROM training_exam_attempts WHERE id = ? AND employee_id = ?",
            (int(attempt_id), int(employee_id)),
        )
        if not attempt:
            raise TrainingError("not_found", "答卷不存在")
        if attempt["status"] != "in_progress":
            return await self.attempt_detail(employee_id, attempt_id)
        exam = await self._one("SELECT * FROM training_exams WHERE id = ?", (attempt["exam_id"],))
        snapshot = decode_json(attempt.get("question_snapshot"), [])
        final_answers = answers if answers is not None else decode_json(attempt.get("answers"), {})
        score = 0
        total = 0
        items = []
        for item in snapshot:
            correct = set(_int(x) for x in item.get("correct") or [])
            raw = (final_answers or {}).get(str(item["question_id"]), (final_answers or {}).get(item["question_id"], []))
            given = set(_int(x) for x in (raw if isinstance(raw, list) else [raw]))
            total += _int(item.get("points"), 0)
            ok = bool(given) and given == correct
            if ok:
                score += _int(item.get("points"), 0)
            items.append({
                "question_id": item["question_id"],
                "stem": item["stem"],
                "options": item["options"],
                "your_answers": sorted(given),
                "correct": sorted(correct),
                "passed": ok,
                "points": _int(item.get("points"), 0),
                "earned": _int(item.get("points"), 0) if ok else 0,
            })
        percent = int(round(score * 100 / total)) if total else 0
        passed = percent >= _int(exam.get("pass_score"), 80)
        started = stamp(attempt.get("started_at")) or now()
        deadline = started + timedelta(minutes=_int(exam.get("duration_minutes"), 30))
        late = now() > deadline + timedelta(seconds=RESULT_GRACE_SECONDS)
        status = "auto_submitted" if (auto or late or _int(attempt.get("violation_count")) > 0 and _rules(exam).get("strict")) else "submitted"
        duration = max(0, int((now() - started).total_seconds()))
        await self._execute(
            "UPDATE training_exam_attempts SET status = ?, submitted_at = NOW(),"
            " duration_seconds = ?, score = ?, passed = ?, answers = ?::jsonb, updated_at = NOW()"
            " WHERE id = ?",
            (
                status, duration, score, 1 if passed else 0,
                json.dumps(final_answers or {}, ensure_ascii=False), int(attempt_id),
            ),
        )
        task = await self._one(
            "SELECT * FROM training_exam_tasks WHERE id = ?", (attempt["task_id"],)
        )
        max_attempts = _int(exam.get("max_attempts"), 3) + _int(task.get("extra_attempts"), 0)
        used = max(_int(task.get("attempts_used")), _int(attempt["attempt_no"]))
        if passed:
            task_status = "passed"
        elif used >= max_attempts:
            task_status = "failed"
        else:
            task_status = "assigned"
        await self._execute(
            "UPDATE training_exam_tasks SET attempts_used = ?, status = ?,"
            " best_score = GREATEST(best_score, ?), updated_at = NOW() WHERE id = ?",
            (used, task_status, score, int(attempt["task_id"])),
        )
        await self._commit()
        # 站内通知（票 10）：结果只推给考生本人。去重键带 attempt_id —— 同一场
        # 考试可以补考，第二次的结果也值得再说一声。通知是旁路，失败不影响交卷。
        try:
            from services.app_notifications.service import notify as notify_app

            passed_label = "通过" if passed else "没通过"
            await notify_app(
                employee_ids=[int(employee_id)],
                kind="exam_result",
                title=f"《{exam.get('title') or '考试'}》{passed_label}",
                body=(
                    f"得分 {percent} 分，及格线 {_int(exam.get('pass_score'), 80)} 分"
                ),
                payload={
                    "route": "/workbench/staff/training/exam",
                    "params": {"attempt_id": int(attempt_id)},
                },
                dedupe_key=(
                    f"training:exam:{int(exam['id'])}:attempt:{int(attempt_id)}"
                ),
            )
        except Exception:  # 通知写不进去不该让交卷失败
            pass
        if task.get("enrollment_id"):
            from .courses import CourseStore

            await CourseStore(self._conn)._refresh_enrollment(int(task["enrollment_id"]))
        return await self.attempt_detail(employee_id, attempt_id)

    async def result(self, employee_id: int, attempt_id: int) -> Dict[str, Any]:
        return await self.attempt_detail(employee_id, attempt_id)

    def _result(self, attempt: Dict[str, Any], snapshot: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
        answers = decode_json(attempt.get("answers"), {})
        items = []
        for item in snapshot:
            correct = set(_int(x) for x in item.get("correct") or [])
            raw = (answers or {}).get(str(item["question_id"]), [])
            given = set(_int(x) for x in (raw if isinstance(raw, list) else [raw]))
            ok = given == correct and bool(given)
            items.append({
                "question_id": item["question_id"],
                "stem": item["stem"],
                "options": item["options"],
                "your_answers": sorted(given),
                "correct": sorted(correct),
                "passed": ok,
                "points": _int(item.get("points"), 0),
                "earned": _int(item.get("points"), 0) if ok else 0,
            })
        return {
            "score": attempt["score"],
            "passed": bool(attempt["passed"]),
            "status": attempt["status"],
            "submitted_at": _iso(attempt.get("submitted_at")),
            "duration_seconds": attempt.get("duration_seconds"),
            "items": items,
        }


__all__ = ["ExamStore", "check_quota", "normalize_rules", "_rules"]
