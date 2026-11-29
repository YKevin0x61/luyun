"""实操提交与签核（spec §9）。

实操章节要拍到「确实做了」的证据：1–6 张照片，或 1 个不超过 10 分钟的视频，
可以附说明。提交后是待签核，有培训权限的人审；不能审自己，驳回必须写理由。
视频转码期间不能审，转码失败可以单独重试。
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import UploadFile

from . import media, paths
from .common import (
    DEFAULT_TENANT,
    StoreBase,
    TrainingError,
    clean_text,
    decode_json,
    now,
    stamp,
)
from .courses import (
    ENROLL_ACTIVE,
    ENROLL_COMPLETED,
    PROGRESS_COMPLETED,
    PROGRESS_UNLOCKED,
    CourseStore,
)

SUBMISSION_PENDING = "pending"
SUBMISSION_APPROVED = "approved"
SUBMISSION_REJECTED = "rejected"


def _int(value: Any, fallback: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def _iso(value: Any) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value or "")


def _photo_urls(submission_id: int, photos: List[str]) -> List[str]:
    return [f"/api/training/practical/{submission_id}/photo/{i}" for i in range(1, len(photos or []) + 1)]


class PracticalStore(StoreBase):
    async def submit(
        self,
        employee_id: int,
        chapter_id: int,
        *,
        photos: Optional[List[UploadFile]] = None,
        video: Optional[UploadFile] = None,
        note: str = "",
    ) -> Dict[str, Any]:
        courses = CourseStore(self._conn)
        detail = await courses.chapter_detail(employee_id, int(chapter_id))
        chapter = detail["chapter"]
        if chapter["kind"] != "practical":
            raise TrainingError("invalid", "这一章不是实操")
        photos = photos or []
        if not photos and not video:
            raise TrainingError("invalid", "至少交一张照片或一段视频")
        if len(photos) > 6:
            raise TrainingError("invalid", "最多 6 张照片")
        enrollment_id = int(detail["enrollment_id"])
        attempt_no = _int(await self._value(
            "SELECT COALESCE(MAX(attempt_no), 0) + 1 FROM training_practical_submissions"
            " WHERE enrollment_id = ? AND chapter_id = ?",
            (enrollment_id, int(chapter_id)),
        ) or 1)
        await self._execute(
            "INSERT INTO training_practical_submissions"
            " (tenant_id, enrollment_id, chapter_id, employee_id, attempt_no, photos,"
            "  video_status, note, status, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, '[]'::jsonb, 'none', ?, 'pending', NOW(), NOW())",
            (
                DEFAULT_TENANT, enrollment_id, int(chapter_id), int(employee_id),
                attempt_no, clean_text(note, limit=500),
            ),
        )
        submission_id = int(await self._value("SELECT LASTVAL()"))
        await self._commit()
        try:
            saved_photos = await media.save_photos(photos, submission_id) if photos else []
            video_info = await media.save_practical_video(video, submission_id) if video else None
        except Exception:
            media.remove_submission_dir(submission_id)
            await self._execute(
                "DELETE FROM training_practical_submissions WHERE id = ?", (submission_id,)
            )
            await self._commit()
            raise
        fields = ["photos = ?::jsonb", "updated_at = NOW()"]
        params: List[Any] = [json.dumps(saved_photos, ensure_ascii=False)]
        if video_info:
            fields.extend([
                "video_rel_path = ?",
                "video_status = 'transcoding'",
                "video_error = ''",
            ])
            params.extend([video_info["rel_path"]])
        params.append(submission_id)
        await self._execute(
            "UPDATE training_practical_submissions SET " + ", ".join(fields) + " WHERE id = ?",
            params,
        )
        await self._commit()
        if video_info:
            from main import training_transcode_queue

            if training_transcode_queue is not None:
                training_transcode_queue.enqueue(submission_id)
        return await self.detail(submission_id)

    async def detail(self, submission_id: int) -> Dict[str, Any]:
        row = await self._one(
            "SELECT s.*, e.name AS employee_name, c.id AS course_id, v.title AS course_title,"
            " ch.title AS chapter_title, ch.version_id"
            " FROM training_practical_submissions s"
            " LEFT JOIN hygiene_employees e ON e.id = s.employee_id"
            " LEFT JOIN training_enrollments en ON en.id = s.enrollment_id"
            " LEFT JOIN training_courses c ON c.id = en.course_id"
            " LEFT JOIN training_course_versions v ON v.id = en.version_id"
            " LEFT JOIN training_chapters ch ON ch.id = s.chapter_id"
            " WHERE s.id = ?",
            (int(submission_id),),
        )
        if not row:
            raise TrainingError("not_found", "实操提交不存在")
        row["photos"] = decode_json(row.get("photos"), [])
        row["photo_urls"] = _photo_urls(int(submission_id), row["photos"])
        row["video_url"] = (
            f"/api/training/practical/{int(submission_id)}/video" if row.get("video_rel_path") else ""
        )
        row["poster_url"] = (
            f"/api/training/practical/{int(submission_id)}/poster" if row.get("video_poster_rel_path") else ""
        )
        return row

    async def list_pending(self, *, status: str = "pending", limit: int = 200) -> List[Dict[str, Any]]:
        where = "s.status = ?" if status else "1=1"
        params: List[Any] = ([status] if status else []) + [max(1, min(limit, 500))]
        rows = await self._all(
            "SELECT s.*, e.name AS employee_name, c.id AS course_id, v.title AS course_title,"
            " ch.title AS chapter_title"
            " FROM training_practical_submissions s"
            " LEFT JOIN hygiene_employees e ON e.id = s.employee_id"
            " LEFT JOIN training_enrollments en ON en.id = s.enrollment_id"
            " LEFT JOIN training_courses c ON c.id = en.course_id"
            " LEFT JOIN training_course_versions v ON v.id = en.version_id"
            " LEFT JOIN training_chapters ch ON ch.id = s.chapter_id"
            " WHERE " + where + " ORDER BY s.created_at ASC LIMIT ?",
            params,
        )
        for row in rows:
            row["photos"] = decode_json(row.get("photos"), [])
            row["photo_urls"] = _photo_urls(int(row["id"]), row["photos"])
            row["video_url"] = (
                f"/api/training/practical/{int(row['id'])}/video" if row.get("video_rel_path") else ""
            )
        return rows

    async def review(
        self,
        submission_id: int,
        *,
        reviewer_employee_id: Optional[int],
        approve: bool,
        reason: str = "",
    ) -> Dict[str, Any]:
        row = await self._one(
            "SELECT * FROM training_practical_submissions WHERE id = ?", (int(submission_id),)
        )
        if not row:
            raise TrainingError("not_found", "实操提交不存在")
        if row["status"] != SUBMISSION_PENDING:
            raise TrainingError("conflict", "这条提交已经处理过了")
        if row.get("video_status") == "transcoding":
            raise TrainingError("conflict", "视频还在转码，转完才能审")
        if row.get("video_status") == "failed":
            raise TrainingError("conflict", "视频转码失败，等员工重试后再审")
        if reviewer_employee_id and int(reviewer_employee_id) == int(row["employee_id"]):
            raise TrainingError("forbidden", "不能审自己的实操")
        if not approve and not clean_text(reason, limit=500):
            raise TrainingError("invalid", "驳回要写理由")
        await self._execute(
            "UPDATE training_practical_submissions SET status = ?, reviewer_id = ?,"
            " reviewed_at = NOW(), reject_reason = ?, updated_at = NOW() WHERE id = ?",
            (
                SUBMISSION_APPROVED if approve else SUBMISSION_REJECTED,
                reviewer_employee_id, clean_text(reason, limit=500) if not approve else "",
                int(submission_id),
            ),
        )
        await self._commit()
        if approve:
            courses = CourseStore(self._conn)
            await courses._complete_progress(
                int(row["enrollment_id"]), int(row["chapter_id"]), submission_id=int(submission_id)
            )
        return await self.detail(int(submission_id))

    async def retry_video(self, submission_id: int) -> Dict[str, Any]:
        row = await self._one(
            "SELECT * FROM training_practical_submissions WHERE id = ?", (int(submission_id),)
        )
        if not row:
            raise TrainingError("not_found", "实操提交不存在")
        if row.get("video_status") != "failed":
            raise TrainingError("invalid", "只有转码失败的视频才能重试")
        original = paths.resolve_rel(row.get("video_rel_path") or "")
        if original is None or not original.exists():
            raise TrainingError("invalid", "原片不在了，请员工重新上传")
        await self._execute(
            "UPDATE training_practical_submissions SET video_status = 'transcoding',"
            " video_error = '', updated_at = NOW() WHERE id = ?",
            (int(submission_id),),
        )
        await self._commit()
        from main import training_transcode_queue

        if training_transcode_queue is None:
            raise TrainingError("conflict", "转码队列还没启动")
        training_transcode_queue.enqueue(int(submission_id))
        return await self.detail(int(submission_id))

    async def chapter_submissions(self, employee_id: int, chapter_id: int) -> List[Dict[str, Any]]:
        rows = await self._all(
            "SELECT * FROM training_practical_submissions WHERE employee_id = ? AND chapter_id = ?"
            " ORDER BY attempt_no DESC",
            (int(employee_id), int(chapter_id)),
        )
        return [await self.detail(int(r["id"])) for r in rows]


__all__ = ["PracticalStore", "SUBMISSION_PENDING", "SUBMISSION_APPROVED", "SUBMISSION_REJECTED"]
