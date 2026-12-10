"""课程、版本、章节、报名与学习进度（spec §5–§8）。

一条课程有多个版本：编辑已发布课程时复制出新草稿，发布时把草稿钉成当前版本。
报名按岗位/新人规则生成，章节按顺序解锁，视频章节的完成由教学视频的观看会话
桥接过来。这里只管课程与学习，考试和实操分别在同目录的 exams.py / practical.py。
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence

from .common import (
    DEFAULT_TENANT,
    StoreBase,
    TrainingError,
    as_dict,
    clean_html,
    clean_list,
    clean_text,
    decode_json,
    now,
    stamp,
    today,
)

COURSE_DRAFT = "draft"
COURSE_PUBLISHED = "published"
COURSE_ARCHIVED = "archived"
VERSION_DRAFT = "draft"
VERSION_PUBLISHED = "published"
ENROLL_ACTIVE = "active"
ENROLL_COMPLETED = "completed"
ENROLL_EXPIRED = "expired"
ENROLL_CANCELLED = "cancelled"
PROGRESS_LOCKED = "locked"
PROGRESS_UNLOCKED = "unlocked"
PROGRESS_COMPLETED = "completed"
CHAPTER_KINDS = {"video", "richtext", "quiz", "practical"}
SOURCE_STATION = "station"
SOURCE_NEWCOMER = "newcomer"
SOURCE_ASSIGNED = "assigned"
SOURCE_ELECTIVE = "elective"
MAX_CHAPTERS = 60
MAX_TITLE = 120
MAX_SUMMARY = 2000
DUE_SOON_DAYS = 3


def _int(value: Any, fallback: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def _bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def _strip_html(value: str) -> str:
    """去掉标签后按可见文字算学时；不追求完整 HTML 解析。"""
    import re

    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", str(value or ""), flags=re.I | re.S)
    text = re.sub(r"<[^>]+>", " ", text)
    text = text.replace("&nbsp;", " ").replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
    return re.sub(r"\s+", " ", text).strip()


def _iso(value: Any) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value or "")


def _cover_url(course_id: int, version_id: Optional[int]) -> str:
    if not version_id:
        return ""
    return f"/api/training/courses/{int(course_id)}/cover?v={int(version_id)}"


def _content_hash(
    kind: str,
    title: str,
    body_html: str,
    video_version_id: Optional[int],
    question_ids: Sequence[int],
    pass_ratio: float,
    instructions: str,
) -> str:
    payload = {
        "kind": kind,
        "title": title,
        "body": body_html,
        "video_version_id": int(video_version_id or 0),
        "questions": [int(x) for x in question_ids],
        "ratio": round(float(pass_ratio or 0), 3),
        "instructions": instructions,
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _due_at(days: int, base: Optional[datetime] = None) -> Optional[datetime]:
    if days <= 0:
        return None
    start = base or now()
    return start + timedelta(days=days)


def _completion_ratio(completed: int, total: int) -> int:
    if total <= 0:
        return 0
    return int(round(completed * 100 / total))


class CourseStore(StoreBase):
    # ------------------------------------------------------------------ 基础读取
    async def _course_row(self, course_id: int, *, admin: bool = False) -> Dict[str, Any]:
        if admin:
            version_join = (
                "LEFT JOIN LATERAL ("
                " SELECT cv.* FROM training_course_versions cv"
                " WHERE cv.course_id = c.id ORDER BY cv.version_no DESC LIMIT 1"
                ") v ON TRUE"
            )
            condition = ""
        else:
            version_join = "JOIN training_course_versions v ON v.id = c.current_version_id"
            condition = " AND c.status = 'published'"
        row = await self._one(
            "SELECT c.*, v.id AS version_id, v.version_no, v.title, v.summary,"
            " v.cover_rel_path, v.allow_free_order, v.exam_id, v.due_days,"
            " v.newcomer_due_days, v.validity_months, v.status AS version_status,"
            " v.published_at, v.updated_at AS version_updated_at,"
            " (SELECT COUNT(*) FROM training_chapters ch WHERE ch.version_id = v.id) AS chapter_count,"
            " (SELECT COALESCE(SUM(CASE WHEN ch.kind = 'video' THEN 0 ELSE 1 END), 0)"
            "    FROM training_chapters ch WHERE ch.version_id = v.id) AS text_chapter_count"
            " FROM training_courses c " + version_join +
            " WHERE c.id = ? AND c.tenant_id = ?" + condition,
            (int(course_id), DEFAULT_TENANT),
        )
        if not row:
            raise TrainingError("not_found", "课程不存在")
        stations = await self._all(
            "SELECT station_slug, station_title FROM training_course_stations"
            " WHERE course_id = ? AND active = 1 ORDER BY id",
            (int(course_id),),
        )
        row["stations"] = stations
        row["station_slugs"] = [s["station_slug"] for s in stations]
        row["station_titles"] = [s["station_title"] for s in stations]
        row["cover_url"] = _cover_url(course_id, row.get("version_id"))
        row["allow_free_order"] = _bool(row.get("allow_free_order"))
        row["duration_minutes"] = await self._duration_minutes(row.get("version_id"))
        row["exam_title"] = ""
        if row.get("exam_id"):
            row["exam_title"] = await self._value(
                "SELECT title FROM training_exams WHERE id = ?", (row["exam_id"],)
            ) or ""
        return row

    async def _duration_minutes(self, version_id: Optional[int]) -> int:
        if not version_id:
            return 0
        rows = await self._all(
            "SELECT ch.kind, ch.body_html, ch.video_id, ch.video_version_id, tv.duration_ms"
            " FROM training_chapters ch"
            " LEFT JOIN teaching_video_versions tv ON tv.id = ch.video_version_id"
            " WHERE ch.version_id = ? ORDER BY ch.order_no",
            (int(version_id),),
        )
        minutes = 0.0
        for row in rows:
            if row["kind"] == "video":
                minutes += _int(row.get("duration_ms") or 0) / 60000
            elif row["kind"] == "richtext":
                minutes += len(_strip_html(row.get("body_html") or "")) / 1000 * 3
            else:
                minutes += 5
        return int(round(minutes))

    async def _latest_version(self, course_id: int) -> Dict[str, Any]:
        row = await self._one(
            "SELECT * FROM training_course_versions WHERE course_id = ?"
            " ORDER BY version_no DESC LIMIT 1",
            (int(course_id),),
        )
        if not row:
            raise TrainingError("not_found", "课程还没有版本")
        return row

    async def _version(self, version_id: int) -> Dict[str, Any]:
        row = await self._one(
            "SELECT * FROM training_course_versions WHERE id = ?", (int(version_id),)
        )
        if not row:
            raise TrainingError("not_found", "课程版本不存在")
        return row

    async def _chapters(self, version_id: int) -> List[Dict[str, Any]]:
        rows = await self._all(
            "SELECT ch.*, tv.duration_ms AS video_duration_ms,"
            " tv.status AS video_status, tv.version_no AS video_version_no,"
            " t.title AS video_title, t.dish_name AS video_dish_name,"
            " t.status AS video_library_status"
            " FROM training_chapters ch"
            " LEFT JOIN teaching_video_versions tv ON tv.id = ch.video_version_id"
            " LEFT JOIN teaching_videos t ON t.id = ch.video_id"
            " WHERE ch.version_id = ? ORDER BY ch.order_no, ch.id",
            (int(version_id),),
        )
        for row in rows:
            row["quiz_question_ids"] = [_int(x) for x in decode_json(row.get("quiz_question_ids"), [])]
            row["quiz_pass_ratio"] = float(row.get("quiz_pass_ratio") or 0.8)
            row["video_duration_ms"] = _int(row.get("video_duration_ms") or 0)
        return rows

    async def _question_rows(self, ids: Sequence[int]) -> List[Dict[str, Any]]:
        clean = [_int(x) for x in ids if _int(x) > 0]
        if not clean:
            return []
        rows = await self._all(
            "SELECT * FROM training_questions WHERE id = ANY(?) AND active = 1",
            (clean,),
        )
        by_id = {int(r["id"]): r for r in rows}
        return [by_id[i] for i in clean if i in by_id]

    # ------------------------------------------------------------------ 列表 / 详情
    async def list_courses(
        self,
        *,
        q: str = "",
        station: str = "",
        scope: str = "",
        admin: bool = False,
    ) -> List[Dict[str, Any]]:
        if admin:
            join = (
                "LEFT JOIN LATERAL ("
                " SELECT cv.* FROM training_course_versions cv"
                " WHERE cv.course_id = c.id ORDER BY cv.version_no DESC LIMIT 1"
                ") v ON TRUE"
            )
            where = ["c.tenant_id = ?", "c.status <> 'archived'"]
        else:
            join = "JOIN training_course_versions v ON v.id = c.current_version_id"
            where = ["c.tenant_id = ?", "c.status = 'published'"]
        params: List[Any] = [DEFAULT_TENANT]
        text = clean_text(q, limit=100)
        if text:
            where.append("(v.title ILIKE ? OR COALESCE(v.summary, '') ILIKE ?)")
            like = "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            params.extend([like, like])
        if station:
            where.append(
                "EXISTS (SELECT 1 FROM training_course_stations cs"
                " WHERE cs.course_id = c.id AND cs.active = 1 AND cs.station_slug = ?)"
            )
            params.append(clean_text(station, limit=60))
        sql = (
            "SELECT c.*, v.id AS version_id, v.version_no, v.title, v.summary,"
            " v.cover_rel_path, v.allow_free_order, v.exam_id, v.due_days,"
            " v.newcomer_due_days, v.validity_months, v.status AS version_status,"
            " v.updated_at AS version_updated_at,"
            " (SELECT COUNT(*) FROM training_chapters ch WHERE ch.version_id = v.id) AS chapter_count,"
            " (SELECT COUNT(*) FROM training_enrollments e"
            "   WHERE e.course_id = c.id AND e.status = 'active') AS active_enrollments,"
            " (SELECT COUNT(*) FROM training_enrollments e"
            "   WHERE e.course_id = c.id AND e.status = 'completed') AS completed_enrollments"
            " FROM training_courses c " + join +
            " WHERE " + " AND ".join(where) +
            " ORDER BY c.sort_weight ASC, COALESCE(v.updated_at, c.updated_at) DESC, c.id DESC"
        )
        rows = await self._all(sql, params)
        for row in rows:
            row["cover_url"] = _cover_url(row["id"], row.get("version_id"))
            row["allow_free_order"] = _bool(row.get("allow_free_order"))
            row["duration_minutes"] = await self._duration_minutes(row.get("version_id"))
        return rows

    async def course_detail(self, course_id: int, *, admin: bool = False) -> Dict[str, Any]:
        row = await self._course_row(course_id, admin=admin)
        version_id = row.get("version_id")
        chapters = await self._chapters(version_id) if version_id else []
        row["chapters"] = chapters
        row["versions"] = await self._all(
            "SELECT id, version_no, status, title, published_at, created_at, updated_at"
            " FROM training_course_versions WHERE course_id = ? ORDER BY version_no DESC",
            (int(course_id),),
        ) if admin else []
        return row

    async def version_detail(self, version_id: int) -> Dict[str, Any]:
        version = await self._version(version_id)
        course = await self._one(
            "SELECT * FROM training_courses WHERE id = ?", (version["course_id"],)
        )
        version["course"] = course
        version["chapters"] = await self._chapters(version_id)
        version["stations"] = await self._all(
            "SELECT station_slug, station_title FROM training_course_stations"
            " WHERE course_id = ? AND active = 1 ORDER BY id",
            (version["course_id"],),
        )
        return version

    # ------------------------------------------------------------------ 管理：课程
    async def create_course(self, payload: Dict[str, Any], *, actor: int = 0) -> Dict[str, Any]:
        title = clean_text(payload.get("title"), limit=MAX_TITLE)
        if not title:
            raise TrainingError("invalid", "课程名称不能为空")
        summary = clean_text(payload.get("summary"), limit=MAX_SUMMARY)
        due_days = max(0, _int(payload.get("due_days"), 0))
        newcomer_days = max(0, _int(payload.get("newcomer_due_days"), 0))
        validity = max(0, _int(payload.get("validity_months"), 0))
        free_order = 1 if _bool(payload.get("allow_free_order")) else 0
        await self._execute(
            "INSERT INTO training_courses (tenant_id, status, sort_weight, created_by, created_at, updated_at)"
            " VALUES (?, 'draft', ?, ?, NOW(), NOW())",
            (DEFAULT_TENANT, _int(payload.get("sort_weight"), 0), str(actor or "")),
        )
        course_id = int(await self._value("SELECT LASTVAL()"))
        await self._execute(
            "INSERT INTO training_course_versions"
            " (tenant_id, course_id, version_no, status, title, summary, allow_free_order,"
            "  due_days, newcomer_due_days, validity_months, created_at, updated_at)"
            " VALUES (?, ?, 1, 'draft', ?, ?, ?, ?, ?, ?, NOW(), NOW())",
            (DEFAULT_TENANT, course_id, title, summary, free_order, due_days, newcomer_days, validity),
        )
        version_id = int(await self._value("SELECT LASTVAL()"))
        await self._execute(
            "UPDATE training_courses SET updated_at = NOW() WHERE id = ?", (course_id,)
        )
        await self._commit()
        slugs = clean_list(payload.get("station_slugs"), limit=12, item_limit=60)
        if slugs:
            await self.set_stations(course_id, slugs)
        return await self.version_detail(version_id)

    async def update_course(self, course_id: int, payload: Dict[str, Any], *, actor: int = 0) -> Dict[str, Any]:
        course = await self._one(
            "SELECT * FROM training_courses WHERE id = ?", (int(course_id),)
        )
        if not course:
            raise TrainingError("not_found", "课程不存在")
        if course["status"] == COURSE_ARCHIVED:
            raise TrainingError("invalid", "已归档的课程不能编辑")
        version = await self._latest_version(course_id)
        if version["status"] == VERSION_PUBLISHED:
            version = await self._clone_draft(version, actor=actor)

        fields: List[str] = []
        params: List[Any] = []
        if "title" in payload:
            title = clean_text(payload.get("title"), limit=MAX_TITLE)
            if not title:
                raise TrainingError("invalid", "课程名称不能为空")
            fields.append("title = ?")
            params.append(title)
        if "summary" in payload:
            fields.append("summary = ?")
            params.append(clean_text(payload.get("summary"), limit=MAX_SUMMARY))
        if "due_days" in payload:
            fields.append("due_days = ?")
            params.append(max(0, _int(payload.get("due_days"), 0)))
        if "newcomer_due_days" in payload:
            fields.append("newcomer_due_days = ?")
            params.append(max(0, _int(payload.get("newcomer_due_days"), 0)))
        if "validity_months" in payload:
            fields.append("validity_months = ?")
            params.append(max(0, _int(payload.get("validity_months"), 0)))
        if "allow_free_order" in payload:
            fields.append("allow_free_order = ?")
            params.append(1 if _bool(payload.get("allow_free_order")) else 0)
        if "exam_id" in payload:
            exam_id = _int(payload.get("exam_id"), 0)
            if exam_id:
                exam = await self._one("SELECT * FROM training_exams WHERE id = ?", (exam_id,))
                if not exam:
                    raise TrainingError("invalid", "结业考试不存在")
            fields.append("exam_id = ?")
            params.append(exam_id or None)
        if fields:
            params.extend([int(version["id"]), DEFAULT_TENANT])
            await self._execute(
                "UPDATE training_course_versions SET " + ", ".join(fields) +
                ", updated_at = NOW() WHERE id = ? AND tenant_id = ?",
                params,
            )
        await self._execute("UPDATE training_courses SET updated_at = NOW() WHERE id = ?", (int(course_id),))
        await self._commit()
        if "station_slugs" in payload:
            await self.set_stations(course_id, clean_list(payload.get("station_slugs"), limit=12, item_limit=60))
        return await self.version_detail(int(version["id"]))

    async def _clone_draft(self, version: Dict[str, Any], *, actor: int = 0) -> Dict[str, Any]:
        latest_no = int(await self._value(
            "SELECT COALESCE(MAX(version_no), 0) FROM training_course_versions WHERE course_id = ?",
            (version["course_id"],),
        ) or 0)
        await self._execute(
            "INSERT INTO training_course_versions"
            " (tenant_id, course_id, version_no, status, title, summary, cover_rel_path,"
            "  allow_free_order, exam_id, due_days, newcomer_due_days, validity_months,"
            "  created_at, updated_at)"
            " VALUES (?, ?, ?, 'draft', ?, ?, ?, ?, ?, ?, ?, ?, NOW(), NOW())",
            (
                DEFAULT_TENANT,
                version["course_id"],
                latest_no + 1,
                version.get("title") or "",
                version.get("summary") or "",
                version.get("cover_rel_path") or "",
                version.get("allow_free_order") or 0,
                version.get("exam_id"),
                version.get("due_days") or 0,
                version.get("newcomer_due_days") or 0,
                version.get("validity_months") or 0,
            ),
        )
        new_id = int(await self._value("SELECT LASTVAL()"))
        chapters = await self._chapters(version["id"])
        for chapter in chapters:
            await self._execute(
                "INSERT INTO training_chapters"
                " (tenant_id, version_id, chapter_key, order_no, kind, title, body_html,"
                "  video_id, video_version_id, quiz_question_ids, quiz_pass_ratio,"
                "  practical_instructions, content_hash, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NOW(), NOW())",
                (
                    DEFAULT_TENANT,
                    new_id,
                    chapter["chapter_key"],
                    chapter["order_no"],
                    chapter["kind"],
                    chapter["title"],
                    chapter.get("body_html") or "",
                    chapter.get("video_id"),
                    chapter.get("video_version_id"),
                    chapter.get("quiz_question_ids") or [],
                    chapter.get("quiz_pass_ratio") or 0.8,
                    chapter.get("practical_instructions") or "",
                    chapter.get("content_hash") or "",
                ),
            )
        await self._execute("UPDATE training_courses SET updated_at = NOW() WHERE id = ?", (version["course_id"],))
        await self._commit()
        return await self._version(new_id)

    async def set_stations(self, course_id: int, slugs: Sequence[str], *, actor: int = 0) -> List[Dict[str, Any]]:
        cleaned = []
        for slug in slugs:
            text = clean_text(slug, limit=60)
            if text and text not in cleaned:
                cleaned.append(text)
        if cleaned:
            rows = await self._all(
                "SELECT slug, title FROM sop_stations WHERE slug = ANY(?)",
                (cleaned,),
            )
            known = {r["slug"]: r["title"] for r in rows}
            missing = [s for s in cleaned if s not in known]
            if missing:
                raise TrainingError("invalid", "岗位不存在：" + "、".join(missing))
        else:
            known = {}
        if not known:
            await self._execute(
                "UPDATE training_course_stations SET active = 0, ended_at = NOW()"
                " WHERE course_id = ? AND active = 1",
                (int(course_id),),
            )
        else:
            await self._execute(
                "UPDATE training_course_stations SET active = 0, ended_at = NOW()"
                " WHERE course_id = ? AND active = 1 AND NOT (station_slug = ANY(?))",
                (int(course_id), list(known.keys())),
            )
        for slug, title in known.items():
            await self._execute(
                "INSERT INTO training_course_stations"
                " (tenant_id, course_id, station_slug, station_title, active, created_by, created_at)"
                " VALUES (?, ?, ?, ?, 1, ?, NOW())"
                " ON CONFLICT DO NOTHING",
                (DEFAULT_TENANT, int(course_id), slug, title, str(actor or "")),
            )
        await self._execute("UPDATE training_courses SET updated_at = NOW() WHERE id = ?", (int(course_id),))
        await self._commit()
        return [{"station_slug": s, "station_title": t} for s, t in known.items()]

    async def save_chapters(self, version_id: int, chapters: Sequence[Dict[str, Any]], *, actor: int = 0) -> List[Dict[str, Any]]:
        version = await self._version(version_id)
        if version["status"] != VERSION_DRAFT:
            raise TrainingError("invalid", "已发布的版本不能再改章节，请先复制草稿")
        if not isinstance(chapters, list) or not chapters:
            raise TrainingError("invalid", "至少要有 1 个章节")
        if len(chapters) > MAX_CHAPTERS:
            raise TrainingError("invalid", f"章节不能超过 {MAX_CHAPTERS} 个")
        existing = {c["chapter_key"]: c for c in await self._chapters(version_id)}
        await self._execute("DELETE FROM training_chapters WHERE version_id = ?", (int(version_id),))
        for index, raw in enumerate(chapters, start=1):
            chapter = await self._prepare_chapter(raw, index, existing)
            await self._execute(
                "INSERT INTO training_chapters"
                " (tenant_id, version_id, chapter_key, order_no, kind, title, body_html,"
                "  video_id, video_version_id, quiz_question_ids, quiz_pass_ratio,"
                "  practical_instructions, content_hash, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NOW(), NOW())",
                (
                    DEFAULT_TENANT,
                    int(version_id),
                    chapter["chapter_key"],
                    index,
                    chapter["kind"],
                    chapter["title"],
                    chapter["body_html"],
                    chapter["video_id"],
                    chapter["video_version_id"],
                    chapter["quiz_question_ids"],
                    chapter["quiz_pass_ratio"],
                    chapter["practical_instructions"],
                    chapter["content_hash"],
                ),
            )
        await self._execute(
            "UPDATE training_course_versions SET updated_at = NOW() WHERE id = ?", (int(version_id),)
        )
        await self._commit()
        return await self._chapters(version_id)

    async def _prepare_chapter(self, raw: Dict[str, Any], index: int, existing: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
        kind = str(raw.get("kind") or "").strip()
        if kind not in CHAPTER_KINDS:
            raise TrainingError("invalid", f"第 {index} 章的章节类型不对")
        title = clean_text(raw.get("title"), limit=MAX_TITLE)
        if not title:
            raise TrainingError("invalid", f"第 {index} 章还没有标题")
        key = clean_text(raw.get("chapter_key"), limit=60)
        if not key or key not in existing:
            key = uuid.uuid4().hex[:12]
        body = ""
        video_id = None
        video_version_id = None
        question_ids: List[int] = []
        ratio = 0.8
        instructions = ""
        if kind == "richtext":
            body = clean_html(raw.get("body_html"))
            if not _strip_html(body):
                raise TrainingError("invalid", f"第 {index} 章的图文内容不能为空")
        elif kind == "video":
            video_id = _int(raw.get("video_id"), 0)
            video_version_id = _int(raw.get("video_version_id"), 0)
            if not video_id:
                raise TrainingError("invalid", f"第 {index} 章还没有选视频")
            if not video_version_id:
                video_version_id = _int(await self._value(
                    "SELECT current_version_id FROM teaching_videos WHERE id = ?", (video_id,)
                ), 0)
            ready = await self._one(
                "SELECT id, status FROM teaching_video_versions WHERE id = ? AND video_id = ?",
                (video_version_id, video_id),
            )
            if not ready:
                raise TrainingError("invalid", f"第 {index} 章引用的视频版本不存在")
            if ready["status"] != "ready":
                raise TrainingError("invalid", f"第 {index} 章的视频还没转码完成")
        elif kind == "quiz":
            raw_ids = raw.get("quiz_question_ids") or []
            question_ids = [_int(x) for x in raw_ids if _int(x) > 0]
            if not question_ids:
                raise TrainingError("invalid", f"第 {index} 章还没有选题")
            rows = await self._question_rows(question_ids)
            if len(rows) != len(question_ids):
                raise TrainingError("invalid", f"第 {index} 章有题目被停用或删除，请重新选题")
            ratio = float(raw.get("quiz_pass_ratio", 0.8))
            if not 0 < ratio <= 1:
                raise TrainingError("invalid", f"第 {index} 章的及格比例不对")
        elif kind == "practical":
            instructions = clean_text(raw.get("practical_instructions"), limit=2000)
            if not instructions:
                raise TrainingError("invalid", f"第 {index} 章还没有写实操说明")
        content_hash = _content_hash(kind, title, body, video_version_id, question_ids, ratio, instructions)
        return {
            "chapter_key": key,
            "kind": kind,
            "title": title,
            "body_html": body,
            "video_id": video_id,
            "video_version_id": video_version_id,
            "quiz_question_ids": question_ids,
            "quiz_pass_ratio": round(ratio, 3),
            "practical_instructions": instructions,
            "content_hash": content_hash,
        }

    # ------------------------------------------------------------------ 发布
    async def publish(self, version_id: int, *, require_relearn: bool = False, actor: int = 0) -> Dict[str, Any]:
        version = await self._version(version_id)
        course = await self._one(
            "SELECT * FROM training_courses WHERE id = ?", (version["course_id"],)
        )
        if not course:
            raise TrainingError("not_found", "课程不存在")
        if course["status"] == COURSE_ARCHIVED:
            raise TrainingError("invalid", "已归档的课程不能发布")
        if version["status"] == VERSION_PUBLISHED and course.get("current_version_id") == version["id"]:
            raise TrainingError("conflict", "这个版本已经发布了")
        chapters = await self._chapters(version_id)
        if not chapters:
            raise TrainingError("invalid", "至少要有 1 个章节才能发布")
        for chapter in chapters:
            if chapter["kind"] == "video":
                if not chapter.get("video_version_id"):
                    raise TrainingError("invalid", "有视频章节还没选视频")
                ready = await self._one(
                    "SELECT status FROM teaching_video_versions WHERE id = ?",
                    (chapter["video_version_id"],),
                )
                if not ready or ready["status"] != "ready":
                    raise TrainingError("invalid", f"「{chapter['title']}」的视频还没转码完成")
            if chapter["kind"] == "quiz":
                rows = await self._question_rows(chapter["quiz_question_ids"])
                if len(rows) != len(chapter["quiz_question_ids"]):
                    raise TrainingError("invalid", f"「{chapter['title']}」有题目被停用，请重新选题")
        if version.get("exam_id"):
            exam = await self._one("SELECT * FROM training_exams WHERE id = ?", (version["exam_id"],))
            if not exam or exam["status"] != "published":
                raise TrainingError("invalid", "结业考试还没有发布")
            from .exams import check_quota

            await check_quota(self, exam)
        await self._execute(
            "UPDATE training_course_versions SET status = 'published', published_at = NOW(),"
            " published_by = ?, updated_at = NOW() WHERE id = ?",
            (str(actor or ""), int(version_id)),
        )
        await self._execute(
            "UPDATE training_courses SET status = 'published', current_version_id = ?,"
            " archived_at = NULL, updated_at = NOW() WHERE id = ?",
            (int(version_id), int(course["id"])),
        )
        await self._commit()
        await self._migrate_enrollments(course["id"], version, require_relearn=require_relearn)
        await self._sync_station_enrollments(course["id"], version)
        return await self.version_detail(version_id)

    async def archive(self, course_id: int) -> Dict[str, Any]:
        await self._execute(
            "UPDATE training_courses SET status = 'archived', archived_at = NOW(),"
            " updated_at = NOW() WHERE id = ?",
            (int(course_id),),
        )
        await self._execute(
            "UPDATE training_course_stations SET active = 0, ended_at = NOW()"
            " WHERE course_id = ? AND active = 1",
            (int(course_id),),
        )
        await self._commit()
        return await self._course_row(course_id, admin=True)

    async def restore(self, course_id: int) -> Dict[str, Any]:
        course = await self._one(
            "SELECT * FROM training_courses WHERE id = ?", (int(course_id),)
        )
        if not course:
            raise TrainingError("not_found", "课程不存在")
        status = COURSE_PUBLISHED if course.get("current_version_id") else COURSE_DRAFT
        await self._execute(
            "UPDATE training_courses SET status = ?, archived_at = NULL, updated_at = NOW() WHERE id = ?",
            (status, int(course_id)),
        )
        await self._commit()
        return await self._course_row(course_id, admin=True)

    async def _migrate_enrollments(
        self, course_id: int, new_version: Dict[str, Any], *, require_relearn: bool
    ) -> None:
        enrollments = await self._all(
            "SELECT * FROM training_enrollments WHERE course_id = ? AND status = 'active'"
            " AND version_id <> ?",
            (int(course_id), int(new_version["id"])),
        )
        if not enrollments:
            return
        new_chapters = await self._chapters(new_version["id"])
        new_by_key = {c["chapter_key"]: c for c in new_chapters}
        for enrollment in enrollments:
            old_progress = await self._all(
                "SELECT p.*, ch.content_hash AS chapter_content_hash"
                " FROM training_chapter_progress p"
                " LEFT JOIN training_chapters ch ON ch.id = p.chapter_id"
                " WHERE p.enrollment_id = ?",
                (enrollment["id"],),
            )
            old_completed = {
                p["chapter_key"]: p for p in old_progress if p["status"] == PROGRESS_COMPLETED
            }
            await self._execute(
                "DELETE FROM training_chapter_progress WHERE enrollment_id = ?",
                (enrollment["id"],),
            )
            await self._execute(
                "UPDATE training_enrollments SET version_id = ?, updated_at = NOW(),"
                " completed_at = NULL, status = 'active' WHERE id = ?",
                (int(new_version["id"]), enrollment["id"]),
            )
            previous_done = True
            for index, chapter in enumerate(new_chapters):
                carried = (
                    not require_relearn
                    and chapter["chapter_key"] in old_completed
                    and old_completed[chapter["chapter_key"]].get("chapter_content_hash") == chapter.get("content_hash")
                )
                if carried:
                    status = PROGRESS_COMPLETED
                elif _bool(new_version.get("allow_free_order")) or index == 0 or previous_done:
                    status = PROGRESS_UNLOCKED
                else:
                    status = PROGRESS_LOCKED
                if status == PROGRESS_COMPLETED:
                    await self._execute(
                        "INSERT INTO training_chapter_progress"
                        " (tenant_id, enrollment_id, chapter_id, chapter_key, status,"
                        "  video_covered_ms, completed_at, created_at, updated_at)"
                        " VALUES (?, ?, ?, ?, 'completed', 0, NOW(), NOW(), NOW())",
                        (DEFAULT_TENANT, enrollment["id"], chapter["id"], chapter["chapter_key"]),
                    )
                else:
                    await self._execute(
                        "INSERT INTO training_chapter_progress"
                        " (tenant_id, enrollment_id, chapter_id, chapter_key, status, created_at, updated_at)"
                        " VALUES (?, ?, ?, ?, ?, NOW(), NOW())",
                        (DEFAULT_TENANT, enrollment["id"], chapter["id"], chapter["chapter_key"], status),
                    )
                previous_done = status == PROGRESS_COMPLETED
            await self._execute(
                "UPDATE training_chapter_progress p SET chapter_id = ch.id,"
                " chapter_key = ch.chapter_key FROM training_chapters ch"
                " WHERE p.chapter_key = ch.chapter_key AND p.enrollment_id = ?"
                " AND ch.version_id = ?",
                (enrollment["id"], new_version["id"]),
            )
        await self._commit()
        for enrollment in enrollments:
            await self._refresh_enrollment(int(enrollment["id"]))

    async def _sync_station_enrollments(self, course_id: int, version: Dict[str, Any]) -> None:
        stations = await self._all(
            "SELECT station_slug FROM training_course_stations WHERE course_id = ? AND active = 1",
            (int(course_id),),
        )
        slugs = [s["station_slug"] for s in stations]
        if not slugs:
            return
        employees = await self._all(
            "SELECT DISTINCT e.id, e.created_at, e.hire_date FROM hygiene_employees e"
            " JOIN employee_stations es ON es.employee_id = e.id AND es.ended_on IS NULL"
            " WHERE es.station_slug = ANY(?)",
            (slugs,),
        )
        for employee in employees:
            active = await self._one(
                "SELECT id FROM training_enrollments WHERE employee_id = ? AND course_id = ?"
                " AND status = 'active'",
                (employee["id"], int(course_id)),
            )
            if active:
                continue
            source = SOURCE_NEWCOMER if self._is_newcomer(employee) and _int(version.get("newcomer_due_days")) > 0 else SOURCE_STATION
            await self._create_enrollment(
                int(employee["id"]), int(course_id), version, source=source, actor=0
            )

    # ------------------------------------------------------------------ 报名/学习
    def _is_newcomer(self, employee: Dict[str, Any]) -> bool:
        created = stamp(employee.get("created_at")) or stamp(employee.get("hire_date"))
        if not created:
            return False
        days = (now() - created).days
        return 0 <= days <= 30

    async def _create_enrollment(
        self, employee_id: int, course_id: int, version: Dict[str, Any], *, source: str,
        actor: int = 0, due_at: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        if due_at is None:
            days = _int(version.get("newcomer_due_days") if source == SOURCE_NEWCOMER else version.get("due_days"))
            due_at = _due_at(days)
        cycle_no = int(await self._value(
            "SELECT COALESCE(MAX(cycle_no), 0) + 1 FROM training_enrollments"
            " WHERE employee_id = ? AND course_id = ?",
            (int(employee_id), int(course_id)),
        ) or 1)
        await self._execute(
            "INSERT INTO training_enrollments"
            " (tenant_id, employee_id, course_id, version_id, source, status, cycle_no,"
            "  assigned_at, due_at, created_at, updated_at, assigned_by)"
            " VALUES (?, ?, ?, ?, ?, 'active', ?, NOW(), ?, NOW(), NOW(), ?)",
            (
                DEFAULT_TENANT, int(employee_id), int(course_id), int(version["id"]),
                source, cycle_no, due_at, str(actor or ""),
            ),
        )
        enrollment_id = int(await self._value("SELECT LASTVAL()"))
        chapters = await self._chapters(version["id"])
        for index, chapter in enumerate(chapters):
            status = PROGRESS_UNLOCKED if (_bool(version.get("allow_free_order")) or index == 0) else PROGRESS_LOCKED
            await self._execute(
                "INSERT INTO training_chapter_progress"
                " (tenant_id, enrollment_id, chapter_id, chapter_key, status, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, NOW(), NOW())",
                (DEFAULT_TENANT, enrollment_id, chapter["id"], chapter["chapter_key"], status),
            )
        await self._ensure_exam_task(enrollment_id, employee_id, version)
        await self._commit()
        return await self._one("SELECT * FROM training_enrollments WHERE id = ?", (enrollment_id,))

    async def _ensure_exam_task(self, enrollment_id: int, employee_id: int, version: Dict[str, Any]) -> None:
        exam_id = _int(version.get("exam_id"), 0)
        if not exam_id:
            return
        existed = await self._one(
            "SELECT id FROM training_exam_tasks WHERE enrollment_id = ?", (int(enrollment_id),)
        )
        if existed:
            return
        await self._execute(
            "INSERT INTO training_exam_tasks"
            " (tenant_id, employee_id, exam_id, enrollment_id, source, status, due_at,"
            "  best_score, attempts_used, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, 'course', 'assigned', ?, NULL, 0, NOW(), NOW())",
            (DEFAULT_TENANT, int(employee_id), exam_id, int(enrollment_id), None),
        )

    async def enroll(self, employee_id: int, course_id: int) -> Dict[str, Any]:
        course = await self._course_row(course_id, admin=False)
        version = await self._version(course["version_id"])
        active = await self._one(
            "SELECT * FROM training_enrollments WHERE employee_id = ? AND course_id = ?"
            " AND status = 'active'",
            (int(employee_id), int(course_id)),
        )
        if active:
            return await self.staff_course_detail(employee_id, course_id)
        completed = await self._one(
            "SELECT id FROM training_enrollments WHERE employee_id = ? AND course_id = ?"
            " AND status = 'completed'",
            (int(employee_id), int(course_id)),
        )
        if completed:
            raise TrainingError("conflict", "这门课已经学完，可以在档案里回看")
        await self._create_enrollment(
            int(employee_id), int(course_id), version, source=SOURCE_ELECTIVE, actor=employee_id
        )
        return await self.staff_course_detail(employee_id, course_id)

    async def staff_course_detail(self, employee_id: int, course_id: int) -> Dict[str, Any]:
        course = await self.course_detail(course_id, admin=False)
        enrollment = await self._one(
            "SELECT * FROM training_enrollments WHERE employee_id = ? AND course_id = ?"
            " ORDER BY cycle_no DESC LIMIT 1",
            (int(employee_id), int(course_id)),
        )
        if enrollment:
            await self.refresh_video_progress(int(enrollment["id"]))
            await self._refresh_enrollment(int(enrollment["id"]))
            enrollment = await self._one(
                "SELECT * FROM training_enrollments WHERE id = ?", (enrollment["id"],)
            )
        progress = {}
        if enrollment:
            rows = await self._all(
                "SELECT * FROM training_chapter_progress WHERE enrollment_id = ?",
                (enrollment["id"],),
            )
            progress = {int(r["chapter_id"]): r for r in rows}
        chapters = []
        for chapter in course["chapters"]:
            item = dict(chapter)
            p = progress.get(int(chapter["id"]))
            item["progress"] = {
                "status": (p or {}).get("status") or PROGRESS_LOCKED,
                "video_covered_ms": _int((p or {}).get("video_covered_ms")),
                "quiz_score": (p or {}).get("quiz_score"),
                "submission_id": (p or {}).get("submission_id") or (p or {}).get("practical_submission_id"),
                "completed_at": _iso((p or {}).get("completed_at")),
            }
            item["locked"] = item["progress"]["status"] == PROGRESS_LOCKED
            chapters.append(item)
        course["chapters"] = chapters
        exam_task = None
        if enrollment and course.get("exam_id"):
            exam_task = await self._one(
                "SELECT * FROM training_exam_tasks WHERE enrollment_id = ?",
                (enrollment["id"],),
            )
        course["my"] = self._enrollment_view(enrollment, chapters) if enrollment else None
        course["exam_task"] = exam_task
        return course

    def _enrollment_view(self, enrollment: Dict[str, Any], chapters: List[Dict[str, Any]]) -> Dict[str, Any]:
        total = len(chapters)
        done = sum(1 for c in chapters if c["progress"]["status"] == PROGRESS_COMPLETED)
        return {
            "enrollment_id": enrollment["id"],
            "status": enrollment["status"],
            "source": enrollment["source"],
            "cycle_no": enrollment["cycle_no"],
            "assigned_at": _iso(enrollment.get("assigned_at")),
            "due_at": _iso(enrollment.get("due_at")),
            "completed_at": _iso(enrollment.get("completed_at")),
            "expires_at": _iso(enrollment.get("expires_at")),
            "completed_chapters": done,
            "total_chapters": total,
            "progress": _completion_ratio(done, total),
        }

    async def chapter_detail(self, employee_id: int, chapter_id: int) -> Dict[str, Any]:
        chapter = await self._one(
            "SELECT ch.*, tv.duration_ms AS video_duration_ms, tv.status AS video_status,"
            " t.title AS video_title, t.dish_name AS video_dish_name"
            " FROM training_chapters ch"
            " LEFT JOIN teaching_video_versions tv ON tv.id = ch.video_version_id"
            " LEFT JOIN teaching_videos t ON t.id = ch.video_id"
            " WHERE ch.id = ?",
            (int(chapter_id),),
        )
        if not chapter:
            raise TrainingError("not_found", "章节不存在")
        version = await self._version(chapter["version_id"])
        enrollment = await self._one(
            "SELECT * FROM training_enrollments WHERE employee_id = ? AND course_id = ?"
            " AND version_id = ? AND status IN ('active', 'completed')"
            " ORDER BY cycle_no DESC LIMIT 1",
            (int(employee_id), version["course_id"], version["id"]),
        )
        if not enrollment:
            raise TrainingError("forbidden", "你还没有报名这门课")
        if enrollment["status"] == ENROLL_COMPLETED:
            # 完成后允许回看，但不再写进度
            pass
        progress = await self._one(
            "SELECT * FROM training_chapter_progress WHERE enrollment_id = ? AND chapter_id = ?",
            (enrollment["id"], int(chapter_id)),
        )
        if not progress:
            raise TrainingError("not_found", "章节进度不存在")
        if progress["status"] == PROGRESS_LOCKED:
            raise TrainingError("locked", "先完成上一章才能看这一章")
        result = {
            "chapter": chapter,
            "course": {"id": version["course_id"], "version_id": version["id"], "title": version["title"]},
            "enrollment_id": enrollment["id"],
            "progress": progress,
        }
        if chapter["kind"] == "video":
            result["video"] = {
                "video_id": chapter["video_id"],
                "version_id": chapter["video_version_id"],
                "title": chapter.get("video_title") or chapter["title"],
                "duration_ms": _int(chapter.get("video_duration_ms")),
                "stream_url": f"/api/teaching/videos/{chapter['video_id']}/stream?v={chapter['video_version_id']}",
                "cover_url": f"/api/teaching/videos/{chapter['video_id']}/cover?v={chapter['video_version_id']}",
            }
        elif chapter["kind"] == "quiz":
            rows = await self._question_rows(chapter["quiz_question_ids"])
            result["questions"] = [self.public_question(q) for q in rows]
        elif chapter["kind"] == "practical":
            result["submissions"] = await self._all(
                "SELECT * FROM training_practical_submissions WHERE enrollment_id = ?"
                " AND chapter_id = ? ORDER BY attempt_no DESC",
                (enrollment["id"], int(chapter_id)),
            )
        return result

    def public_question(self, row: Dict[str, Any]) -> Dict[str, Any]:
        options = decode_json(row.get("options"), [])
        return {
            "id": row["id"],
            "kind": row["kind"],
            "stem": row["stem"],
            "options": options,
            "tags": decode_json(row.get("tags"), []),
        }

    async def mark_read(self, employee_id: int, chapter_id: int) -> Dict[str, Any]:
        detail = await self.chapter_detail(employee_id, chapter_id)
        chapter = detail["chapter"]
        if chapter["kind"] != "richtext":
            raise TrainingError("invalid", "这一章不是图文")
        await self._complete_progress(int(detail["enrollment_id"]), int(chapter_id))
        return await self.chapter_detail(employee_id, chapter_id)

    async def submit_chapter_quiz(self, employee_id: int, chapter_id: int, answers: Dict[str, Any]) -> Dict[str, Any]:
        detail = await self.chapter_detail(employee_id, chapter_id)
        chapter = detail["chapter"]
        if chapter["kind"] != "quiz":
            raise TrainingError("invalid", "这一章不是章节测验")
        rows = await self._question_rows(chapter["quiz_question_ids"])
        score, total, items = self._grade(rows, answers)
        ratio = score / total if total else 0
        passed = ratio >= float(chapter["quiz_pass_ratio"] or 0.8)
        if passed:
            await self._complete_progress(int(detail["enrollment_id"]), int(chapter_id), quiz_score=score)
        return {
            "score": score,
            "total": total,
            "pass_ratio": float(chapter["quiz_pass_ratio"] or 0.8),
            "passed": passed,
            "items": items,
        }

    def _grade(self, rows: Sequence[Dict[str, Any]], answers: Dict[str, Any]) -> tuple[int, int, List[Dict[str, Any]]]:
        score = 0
        total = 0
        items = []
        for row in rows:
            correct = decode_json(row.get("correct"), [])
            correct_set = {_int(x) for x in correct}
            raw = (answers or {}).get(str(row["id"]), (answers or {}).get(row["id"], []))
            given = {_int(x) for x in (raw if isinstance(raw, list) else [raw])}
            points = 1
            total += points
            ok = bool(given) and given == correct_set
            if ok:
                score += points
            items.append({
                "question_id": row["id"],
                "stem": row["stem"],
                "options": decode_json(row.get("options"), []),
                "your_answers": sorted(given),
                "correct": sorted(correct_set),
                "passed": ok,
            })
        return score, total, items

    async def _complete_progress(
        self, enrollment_id: int, chapter_id: int, *, quiz_score: Optional[int] = None,
        submission_id: Optional[int] = None,
    ) -> None:
        await self._execute(
            "UPDATE training_chapter_progress SET status = 'completed', completed_at = NOW(),"
            " completed_by = COALESCE(completed_by, NULL),"
            " quiz_score = COALESCE(?, quiz_score),"
            " practical_submission_id = COALESCE(?, practical_submission_id),"
            " updated_at = NOW() WHERE enrollment_id = ? AND chapter_id = ?",
            (quiz_score, submission_id, int(enrollment_id), int(chapter_id)),
        )
        await self._commit()
        await self._refresh_enrollment(int(enrollment_id))

    async def _refresh_enrollment(self, enrollment_id: int) -> None:
        enrollment = await self._one(
            "SELECT * FROM training_enrollments WHERE id = ?", (int(enrollment_id),)
        )
        if not enrollment:
            return
        version = await self._version(enrollment["version_id"])
        chapters = await self._chapters(version["id"])
        progress_rows = await self._all(
            "SELECT * FROM training_chapter_progress WHERE enrollment_id = ?",
            (int(enrollment_id),),
        )
        by_chapter = {int(r["chapter_id"]): r for r in progress_rows}
        previous_done = True
        for index, chapter in enumerate(chapters):
            row = by_chapter.get(int(chapter["id"]))
            if not row:
                status = PROGRESS_UNLOCKED if (_bool(version.get("allow_free_order")) or index == 0) else PROGRESS_LOCKED
                await self._execute(
                    "INSERT INTO training_chapter_progress"
                    " (tenant_id, enrollment_id, chapter_id, chapter_key, status, created_at, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, NOW(), NOW())",
                    (DEFAULT_TENANT, int(enrollment_id), chapter["id"], chapter["chapter_key"], status),
                )
                previous_done = status == PROGRESS_COMPLETED
                continue
            if row["status"] == PROGRESS_COMPLETED:
                previous_done = True
                continue
            should_unlock = _bool(version.get("allow_free_order")) or index == 0 or previous_done
            desired = PROGRESS_UNLOCKED if should_unlock else PROGRESS_LOCKED
            if row["status"] != desired:
                await self._execute(
                    "UPDATE training_chapter_progress SET status = ?, updated_at = NOW()"
                    " WHERE id = ?",
                    (desired, row["id"]),
                )
            previous_done = False
        await self._commit()
        if enrollment["status"] in (ENROLL_EXPIRED, ENROLL_CANCELLED):
            return
        rows = await self._all(
            "SELECT status FROM training_chapter_progress WHERE enrollment_id = ?",
            (int(enrollment_id),),
        )
        all_done = bool(rows) and all(row["status"] == PROGRESS_COMPLETED for row in rows)
        exam_ok = True
        if version.get("exam_id"):
            task = await self._one(
                "SELECT status FROM training_exam_tasks WHERE enrollment_id = ?",
                (int(enrollment_id),),
            )
            exam_ok = bool(task and task.get("status") == "passed")
        if all_done and exam_ok and enrollment["status"] == ENROLL_ACTIVE:
            months = _int(version.get("validity_months"))
            expires = now() + timedelta(days=30 * months) if months > 0 else None
            await self._execute(
                "UPDATE training_enrollments SET status = 'completed', completed_at = COALESCE(completed_at, NOW()),"
                " expires_at = ?, updated_at = NOW() WHERE id = ?",
                (expires, int(enrollment_id)),
            )
            await self._commit()

    # ------------------------------------------------------------------ 管理：指派
    async def assign_employees(
        self, course_id: int, employee_ids: Sequence[int], *, due_days: Optional[int] = None,
        actor: int = 0,
    ) -> Dict[str, Any]:
        course = await self._course_row(course_id, admin=False)
        version = await self._version(course["version_id"])
        if version.get("status") != VERSION_PUBLISHED:
            raise TrainingError("invalid", "课程还没发布，不能指派")
        created = 0
        skipped = 0
        created_ids: List[int] = []
        for employee_id in employee_ids:
            employee_id = _int(employee_id)
            if not employee_id:
                continue
            active = await self._one(
                "SELECT id FROM training_enrollments WHERE employee_id = ? AND course_id = ?"
                " AND status = 'active'",
                (employee_id, int(course_id)),
            )
            if active:
                skipped += 1
                continue
            due_at = (
                now() + timedelta(days=max(0, _int(due_days)))
                if due_days is not None and _int(due_days) > 0 else None
            )
            await self._create_enrollment(
                employee_id, int(course_id), version, source=SOURCE_ASSIGNED,
                actor=actor, due_at=due_at,
            )
            created += 1
            created_ids.append(employee_id)
        # employee_ids 给通知层用（票 10）：店长一端只说「派了」，谁真的新报名
        # 只有服务层知道；返回给路由层发站内通知，不让通知层再猜一遍。
        return {
            "created": created,
            "skipped": skipped,
            "employee_ids": created_ids,
            "course": {"id": int(course_id), "title": course.get("title") or ""},
        }

    async def refresh_video_progress(self, enrollment_id: int) -> None:
        """把教学视频的「看完了」桥接成培训章节完成。

        视频进度真源是 teaching_watch_sessions（ADR 0161），培训这边不复制观看区间，
        只在会话 completed 时把对应章节标完成。只处理当前报名版本里的视频章节，
        换版本后旧的观看记录不会误算到新版本。
        """
        enrollment = await self._one(
            "SELECT * FROM training_enrollments WHERE id = ?", (int(enrollment_id),)
        )
        if not enrollment:
            return
        chapters = await self._all(
            "SELECT id, video_version_id FROM training_chapters"
            " WHERE version_id = ? AND kind = 'video' AND video_version_id IS NOT NULL",
            (int(enrollment["version_id"]),),
        )
        touched = False
        for chapter in chapters:
            watched = await self._one(
                "SELECT COALESCE(MAX(covered_ms), 0) AS covered_ms,"
                " COALESCE(BOOL_OR(completed), FALSE) AS done"
                " FROM teaching_watch_sessions"
                " WHERE employee_id = ? AND version_id = ? AND completed = TRUE",
                (int(enrollment["employee_id"]), int(chapter["video_version_id"])),
            )
            if not watched or not watched.get("done"):
                continue
            row = await self._one(
                "SELECT status FROM training_chapter_progress"
                " WHERE enrollment_id = ? AND chapter_id = ?",
                (int(enrollment_id), int(chapter["id"])),
            )
            if not row or row["status"] == PROGRESS_COMPLETED:
                continue
            await self._execute(
                "UPDATE training_chapter_progress SET status = 'completed',"
                " completed_at = COALESCE(completed_at, NOW()),"
                " video_covered_ms = GREATEST(video_covered_ms, ?), updated_at = NOW()"
                " WHERE enrollment_id = ? AND chapter_id = ?",
                (_int(watched.get("covered_ms")), int(enrollment_id), int(chapter["id"])),
            )
            touched = True
        if touched:
            await self._commit()
            await self._refresh_enrollment(int(enrollment_id))

    # ------------------------------------------------------------------ 员工：首页 / 档案
    async def home(self, employee_id: int) -> Dict[str, Any]:
        rows = await self._all(
            "SELECT e.*, c.id AS course_id, v.title, v.cover_rel_path, v.exam_id,"
            " v.allow_free_order"
            " FROM training_enrollments e"
            " JOIN training_courses c ON c.id = e.course_id"
            " JOIN training_course_versions v ON v.id = e.version_id"
            " WHERE e.employee_id = ? AND c.status = 'published'"
            " ORDER BY CASE e.status WHEN 'active' THEN 0 ELSE 1 END,"
            " COALESCE(e.due_at, e.assigned_at) ASC, e.id DESC",
            (int(employee_id),),
        )
        stats = {"assigned": 0, "active": 0, "not_started": 0, "completed": 0, "overdue": 0, "due_soon": 0}
        items: List[Dict[str, Any]] = []
        for row in rows:
            chapters = await self._chapters(row["version_id"])
            progress_rows = await self._all(
                "SELECT * FROM training_chapter_progress WHERE enrollment_id = ?",
                (row["id"],),
            )
            by_chapter = {int(p["chapter_id"]): p for p in progress_rows}
            done = sum(1 for p in progress_rows if p["status"] == PROGRESS_COMPLETED)
            next_chapter = None
            for chapter in chapters:
                state = by_chapter.get(int(chapter["id"]), {})
                if state.get("status") == PROGRESS_UNLOCKED:
                    next_chapter = chapter
                    break
            exam_task = None
            if row.get("exam_id"):
                exam_task = await self._one(
                    "SELECT id, status, best_score, attempts_used FROM training_exam_tasks"
                    " WHERE enrollment_id = ?",
                    (row["id"],),
                )
            due = row.get("due_at")
            days_left = None
            overdue = False
            if due is not None:
                days_left = (stamp(due).date() - today()).days if stamp(due) else None
                overdue = row["status"] == ENROLL_ACTIVE and days_left is not None and days_left < 0
            if row["status"] == ENROLL_ACTIVE:
                stats["active"] += 1
                stats["assigned"] += 1
                if done == 0:
                    stats["not_started"] += 1
                if overdue:
                    stats["overdue"] += 1
                if days_left is not None and 0 <= days_left <= DUE_SOON_DAYS:
                    stats["due_soon"] += 1
            elif row["status"] == ENROLL_COMPLETED:
                stats["completed"] += 1
            items.append({
                "enrollment_id": row["id"],
                "course_id": row["course_id"],
                "version_id": row["version_id"],
                "title": row["title"],
                "cover_url": _cover_url(row["course_id"], row["version_id"]),
                "status": row["status"],
                "source": row["source"],
                "assigned_at": _iso(row.get("assigned_at")),
                "due_at": _iso(due),
                "completed_at": _iso(row.get("completed_at")),
                "days_left": days_left,
                "overdue": overdue,
                "completed_chapters": done,
                "total_chapters": len(chapters),
                "progress": _completion_ratio(done, len(chapters)),
                "next_chapter_id": next_chapter["id"] if next_chapter else None,
                "next_chapter_title": next_chapter["title"] if next_chapter else None,
                "exam_task": exam_task,
            })
        stats["minutes"] = await self._learning_minutes(int(employee_id))
        stats["completion_rate"] = _completion_ratio(stats["completed"], stats["assigned"])
        return {"stats": stats, "items": items}

    async def my_archive(self, employee_id: int) -> Dict[str, Any]:
        home = await self.home(employee_id)
        stats = dict(home["stats"])
        stats["completed_courses"] = stats["completed"]
        return {"stats": stats, "items": home["items"]}

    async def _learning_minutes(self, employee_id: int) -> int:
        watched = _int(await self._value(
            "SELECT COALESCE(SUM(w.covered_ms), 0) FROM teaching_watch_sessions w"
            " WHERE w.employee_id = ? AND EXISTS ("
            "   SELECT 1 FROM training_enrollments e"
            "   JOIN training_chapters ch ON ch.version_id = e.version_id"
            "   WHERE e.employee_id = w.employee_id AND ch.video_version_id = w.version_id)",
            (int(employee_id),),
        ))
        chars = _int(await self._value(
            "SELECT COALESCE(SUM(LENGTH(REGEXP_REPLACE(ch.body_html, '<[^>]+>', '', 'g'))), 0)"
            " FROM training_chapter_progress p"
            " JOIN training_chapters ch ON ch.id = p.chapter_id"
            " JOIN training_enrollments e ON e.id = p.enrollment_id"
            " WHERE e.employee_id = ? AND p.status = 'completed' AND ch.kind = 'richtext'",
            (int(employee_id),),
        ))
        exam_seconds = _int(await self._value(
            "SELECT COALESCE(SUM(duration_seconds), 0) FROM training_exam_attempts"
            " WHERE employee_id = ? AND status <> 'in_progress'",
            (int(employee_id),),
        ))
        return int(watched / 60000 + chars / 1000 * 3 + exam_seconds / 60)