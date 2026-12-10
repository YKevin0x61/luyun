"""培训系统的 HTTP 面（spec §6–§15）。

两个 router：

* reader_router（/api/training）—— 员工端我的培训、课程、章节、考试、档案。
  门是任一身份，但写操作只认员工身份；管理端预览不计入学习进度。
* admin_router（/api/training/admin）—— 课程 / 题库 / 考试 / 实操审核 / 报表。
  门是「管理端会话或开了「培训管理」能力的员工」，设置项再收紧到超级管理员。

JSON 字段统一 snake_case。文件读取（封面、图文图片、实操照片/视频）都先由库里的
相对路径解析，客户端传不了任意路径。
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, Response, StreamingResponse

from api.security import require_any_identity_session
from database import get_db
from services.export_jobs import (
    KIND_TRAINING_REPORT,
    ExportJobBusy,
    ExportJobFailed,
    ExportJobNotFound,
    JobResult,
    export_jobs,
)
from services.app_notifications.service import notify as notify_app
from services.identity.capabilities import CAP_TRAINING
from services.identity.session import SessionIdentity
from services.training import media as training_media
from services.training import paths as training_paths
from services.training.common import StoreBase, TrainingError, decode_json, today
from services.training.courses import CourseStore
from services.training.exams import ExamStore
from services.training.practical import PracticalStore
from services.training.reports import ReportStore, rows_to_csv
from services.training.stations import StationStore

router = APIRouter(prefix="/api/training", tags=["training"])
admin_router = APIRouter(prefix="/api/training/admin", tags=["training-admin"])

STREAM_CHUNK_BYTES = 256 * 1024

_STATUS_BY_CODE = {
    "not_found": 404,
    "forbidden": 403,
    "locked": 409,
    "conflict": 409,
    "session_closed": 409,
    "invalid": 400,
    "disk_full": 507,
    "ffmpeg_missing": 503,
    "unknown_station": 400,
}


# ── 依赖与小工具 ────────────────────────────────────────────────

def _courses(db=Depends(get_db)) -> CourseStore:
    return CourseStore(db)


def _exams(db=Depends(get_db)) -> ExamStore:
    return ExamStore(db)


def _practical(db=Depends(get_db)) -> PracticalStore:
    return PracticalStore(db)


def _reports(db=Depends(get_db)) -> ReportStore:
    return ReportStore(db)


def _stations(db=Depends(get_db)) -> StationStore:
    return StationStore(db)


def _reader(db=Depends(get_db)) -> StoreBase:
    return StoreBase(db)


def _queue():
    from main import training_transcode_queue

    if training_transcode_queue is None:
        raise HTTPException(status_code=503, detail="转码队列未就绪（服务正在启动）")
    return training_transcode_queue


def _http_error(exc: TrainingError) -> HTTPException:
    return HTTPException(status_code=_STATUS_BY_CODE.get(exc.code, 400), detail=exc.message)


async def _notify_training(
    employee_ids, *, kind: str, title: str, body: str,
    payload: Optional[Dict[str, Any]] = None, dedupe_key: Optional[str] = None,
) -> int:
    """培训相关的站内通知（票 10）。

    `notify` 自己吞掉写库异常并返回空列表 —— 派课/派考试成功与否不该被
    「通知没写进去」拖垮，所以这里不再包 try。返回真正落库的条数。
    """
    ids = []
    for value in employee_ids or []:
        try:
            number = int(value)
        except (TypeError, ValueError):
            continue
        if number > 0:
            ids.append(number)
    if not ids:
        return 0
    created = await notify_app(
        employee_ids=ids,
        kind=kind,
        title=title,
        body=body,
        payload=payload,
        dedupe_key=dedupe_key,
    )
    return len(created)


def _employee_id(identity: SessionIdentity) -> int:
    return int(identity.employee_id or 0)


def _require_employee(identity: SessionIdentity) -> int:
    employee_id = _employee_id(identity)
    if not employee_id:
        raise HTTPException(status_code=403, detail="这个页面要用员工身份打开")
    return employee_id


def _is_admin(identity: SessionIdentity) -> bool:
    return identity.is_admin


def _can_manage(identity: SessionIdentity) -> bool:
    if _is_admin(identity):
        return True
    return identity.has_cap(CAP_TRAINING)


def _require_training_manager(
    identity: SessionIdentity = Depends(require_any_identity_session),
) -> SessionIdentity:
    if not _can_manage(identity):
        raise HTTPException(
            status_code=403,
            detail="只有开了「培训管理」权限的人能管理课程和考试：请找超级管理员在花名册里开通",
        )
    return identity


def _require_super_admin(
    identity: SessionIdentity = Depends(require_any_identity_session),
) -> SessionIdentity:
    if not _is_admin(identity):
        raise HTTPException(status_code=403, detail="只有超级管理员能改培训设置")
    return identity


def _actor_id(identity: SessionIdentity) -> int:
    return _employee_id(identity) or 0


def _actor_text(identity: SessionIdentity) -> str:
    return str(_actor_id(identity)) if _actor_id(identity) else "admin"


def _parse_range(start: str = "", end: str = "") -> tuple[date, date]:
    def parse(value: str, fallback: date) -> date:
        text = str(value or "").strip()
        if not text:
            return fallback
        try:
            return date.fromisoformat(text)
        except ValueError:
            raise HTTPException(status_code=400, detail="日期要写成 YYYY-MM-DD")

    today_value = today()
    start_date = parse(start, today_value - timedelta(days=6))
    end_date = parse(end, today_value)
    if end_date < start_date:
        start_date, end_date = end_date, start_date
    if (end_date - start_date).days > 366:
        raise HTTPException(status_code=400, detail="一次最多查一年")
    return start_date, end_date


def _split_list(raw: Any) -> List[str]:
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        parts = [str(item) for item in raw]
    else:
        parts = re.split(r"[,，、;；\s]+", str(raw))
    return [part.strip() for part in parts if part and part.strip()]


def _file_chunks(path: Path, start: int = 0, length: Optional[int] = None):
    with open(path, "rb") as handle:
        handle.seek(start)
        remaining = length
        while True:
            if remaining is not None and remaining <= 0:
                break
            chunk = handle.read(STREAM_CHUNK_BYTES if remaining is None else min(STREAM_CHUNK_BYTES, remaining))
            if not chunk:
                break
            if remaining is not None:
                remaining -= len(chunk)
            yield chunk


def _range_response(request: Request, path: Path, media_type: str, etag: str = "") -> Response:
    size = path.stat().st_size
    range_header = request.headers.get("range") or ""
    headers = {"Accept-Ranges": "bytes", "Cache-Control": "private, max-age=0"}
    if etag:
        headers["ETag"] = etag
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers=headers)
    if range_header.startswith("bytes="):
        raw = range_header[6:].split(",", 1)[0].strip()
        if "-" in raw:
            start_text, end_text = raw.split("-", 1)
            try:
                if start_text:
                    start = int(start_text)
                    end = int(end_text) if end_text else size - 1
                else:
                    length = int(end_text)
                    start = max(0, size - length)
                    end = size - 1
            except ValueError:
                start = -1
            if start < 0 or start >= size or end < start:
                return Response(status_code=416, headers={**headers, "Content-Range": f"bytes */{size}"})
            end = min(end, size - 1)
            length = end - start + 1
            return StreamingResponse(
                _file_chunks(path, start, length), status_code=206, media_type=media_type,
                headers={**headers, "Content-Range": f"bytes {start}-{end}/{size}", "Content-Length": str(length)},
            )
    return StreamingResponse(
        _file_chunks(path), media_type=media_type,
        headers={**headers, "Content-Length": str(size)},
    )


def _resolve_training_file(rel_path: str) -> Path:
    try:
        path = training_paths.resolve_rel(rel_path)
    except Exception:
        raise HTTPException(status_code=404, detail="文件不存在")
    if not path.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")
    return path


def _export_state(job_id: str) -> Dict[str, Any]:
    try:
        return export_jobs.state(job_id)
    except ExportJobNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ExportJobFailed as exc:
        raise HTTPException(status_code=409, detail=str(exc))


# ── 员工端：我的培训 ────────────────────────────────────────────

@router.get("/home")
async def training_home(
    identity: SessionIdentity = Depends(require_any_identity_session),
    store: CourseStore = Depends(_courses),
):
    return await store.home(_require_employee(identity))


@router.get("/courses")
async def training_courses(
    q: str = "",
    station: str = "",
    scope: str = "",
    identity: SessionIdentity = Depends(require_any_identity_session),
    store: CourseStore = Depends(_courses),
):
    _require_employee(identity)
    rows = await store.list_courses(q=q, station=station, scope=scope, admin=False)
    return {"items": rows, "total": len(rows)}


@router.get("/courses/{course_id}/cover")
async def training_course_cover(
    course_id: int,
    request: Request,
    v: Optional[int] = None,
    identity: SessionIdentity = Depends(require_any_identity_session),
    reader: StoreBase = Depends(_reader),
):
    if v:
        row = await reader._one(
            "SELECT v.id, v.cover_rel_path, c.status FROM training_course_versions v"
            " JOIN training_courses c ON c.id = v.course_id WHERE v.course_id = ? AND v.id = ?",
            (course_id, int(v)),
        )
    else:
        row = await reader._one(
            "SELECT v.id, v.cover_rel_path, c.status FROM training_course_versions v"
            " JOIN training_courses c ON c.id = v.course_id"
            " WHERE v.course_id = ? AND v.id = c.current_version_id",
            (course_id,),
        )
    if not row or not row.get("cover_rel_path"):
        raise HTTPException(status_code=404, detail="封面不存在")
    if row.get("status") != "published" and not _can_manage(identity):
        raise HTTPException(status_code=404, detail="课程未发布")
    return _range_response(request, _resolve_training_file(row["cover_rel_path"]), "image/jpeg", etag=str(row["id"]))


@router.get("/courses/{course_id}")
async def training_course_detail(
    course_id: int,
    identity: SessionIdentity = Depends(require_any_identity_session),
    store: CourseStore = Depends(_courses),
):
    employee_id = _require_employee(identity)
    try:
        return await store.staff_course_detail(employee_id, course_id)
    except TrainingError as exc:
        raise _http_error(exc)


@router.post("/courses/{course_id}/enroll")
async def training_course_enroll(
    course_id: int,
    identity: SessionIdentity = Depends(require_any_identity_session),
    store: CourseStore = Depends(_courses),
):
    employee_id = _require_employee(identity)
    try:
        return await store.enroll(employee_id, course_id)
    except TrainingError as exc:
        raise _http_error(exc)


@router.get("/richtext/{version_id}/{name}")
async def training_richtext_image(
    version_id: int,
    name: str,
    request: Request,
    identity: SessionIdentity = Depends(require_any_identity_session),
    reader: StoreBase = Depends(_reader),
):
    safe_name = Path(name).name
    if safe_name != name or not re.fullmatch(r"[A-Za-z0-9_.-]+", safe_name):
        raise HTTPException(status_code=404, detail="图片不存在")
    if not _can_manage(identity):
        employee_id = _require_employee(identity)
        enrolled = await reader._value(
            "SELECT 1 FROM training_enrollments WHERE employee_id = ? AND version_id = ?"
            " AND status IN ('active', 'completed') LIMIT 1",
            (employee_id, int(version_id)),
        )
        if not enrolled:
            raise HTTPException(status_code=403, detail="你还没有报名这门课")
    rel = str(Path("training") / "richtext" / str(version_id) / safe_name)
    return _range_response(request, _resolve_training_file(rel), "image/jpeg", etag=safe_name)


@router.get("/chapters/{chapter_id}")
async def training_chapter_detail(
    chapter_id: int,
    identity: SessionIdentity = Depends(require_any_identity_session),
    store: CourseStore = Depends(_courses),
):
    employee_id = _require_employee(identity)
    try:
        return await store.chapter_detail(employee_id, chapter_id)
    except TrainingError as exc:
        raise _http_error(exc)


@router.post("/chapters/{chapter_id}/read")
async def training_chapter_read(
    chapter_id: int,
    identity: SessionIdentity = Depends(require_any_identity_session),
    store: CourseStore = Depends(_courses),
):
    employee_id = _require_employee(identity)
    try:
        return await store.mark_read(employee_id, chapter_id)
    except TrainingError as exc:
        raise _http_error(exc)


@router.post("/chapters/{chapter_id}/quiz")
async def training_chapter_quiz(
    chapter_id: int,
    payload: Dict[str, Any] = Body(default_factory=dict),
    identity: SessionIdentity = Depends(require_any_identity_session),
    store: CourseStore = Depends(_courses),
):
    employee_id = _require_employee(identity)
    try:
        return await store.submit_chapter_quiz(employee_id, chapter_id, payload.get("answers") or {})
    except TrainingError as exc:
        raise _http_error(exc)


@router.post("/chapters/{chapter_id}/practical")
async def training_practical_submit(
    chapter_id: int,
    photos: List[UploadFile] = File(default=[]),
    video: Optional[UploadFile] = File(default=None),
    note: str = Form(""),
    identity: SessionIdentity = Depends(require_any_identity_session),
    store: PracticalStore = Depends(_practical),
):
    employee_id = _require_employee(identity)
    try:
        return await store.submit(employee_id, chapter_id, photos=photos, video=video, note=note)
    except TrainingError as exc:
        raise _http_error(exc)


@router.get("/practical/{submission_id}")
async def training_practical_detail(
    submission_id: int,
    identity: SessionIdentity = Depends(require_any_identity_session),
    store: PracticalStore = Depends(_practical),
):
    row = await store.detail(submission_id)
    if not _can_manage(identity) and int(row.get("employee_id") or 0) != _employee_id(identity):
        raise HTTPException(status_code=403, detail="看不到别人的实操")
    return row


@router.get("/practical/{submission_id}/photo/{index}")
async def training_practical_photo(
    submission_id: int,
    index: int,
    request: Request,
    identity: SessionIdentity = Depends(require_any_identity_session),
    store: PracticalStore = Depends(_practical),
):
    row = await store.detail(submission_id)
    if not _can_manage(identity) and int(row.get("employee_id") or 0) != _employee_id(identity):
        raise HTTPException(status_code=403, detail="看不到别人的实操")
    photos = decode_json(row.get("photos"), [])
    if index < 1 or index > len(photos):
        raise HTTPException(status_code=404, detail="照片不存在")
    return _range_response(request, _resolve_training_file(photos[index - 1]), "image/jpeg")


@router.get("/practical/{submission_id}/video")
async def training_practical_video(
    submission_id: int,
    request: Request,
    identity: SessionIdentity = Depends(require_any_identity_session),
    store: PracticalStore = Depends(_practical),
):
    row = await store.detail(submission_id)
    if not _can_manage(identity) and int(row.get("employee_id") or 0) != _employee_id(identity):
        raise HTTPException(status_code=403, detail="看不到别人的实操")
    if not row.get("video_rel_path"):
        raise HTTPException(status_code=404, detail="没有视频")
    return _range_response(request, _resolve_training_file(row["video_rel_path"]), "video/mp4")


@router.get("/practical/{submission_id}/poster")
async def training_practical_poster(
    submission_id: int,
    request: Request,
    identity: SessionIdentity = Depends(require_any_identity_session),
    store: PracticalStore = Depends(_practical),
):
    row = await store.detail(submission_id)
    if not _can_manage(identity) and int(row.get("employee_id") or 0) != _employee_id(identity):
        raise HTTPException(status_code=403, detail="看不到别人的实操")
    if not row.get("video_poster_rel_path"):
        raise HTTPException(status_code=404, detail="没有封面")
    return _range_response(request, _resolve_training_file(row["video_poster_rel_path"]), "image/jpeg")


# ── 员工端：考试 ────────────────────────────────────────────────

@router.get("/exams/tasks")
async def training_exam_tasks(
    identity: SessionIdentity = Depends(require_any_identity_session),
    store: ExamStore = Depends(_exams),
):
    return {"items": await store.list_tasks(_require_employee(identity))}


@router.get("/exams/tasks/{task_id}")
async def training_exam_task_detail(
    task_id: int,
    identity: SessionIdentity = Depends(require_any_identity_session),
    store: ExamStore = Depends(_exams),
):
    try:
        return await store.task_detail(_require_employee(identity), task_id)
    except TrainingError as exc:
        raise _http_error(exc)


@router.post("/exams/tasks/{task_id}/start")
async def training_exam_start(
    task_id: int,
    identity: SessionIdentity = Depends(require_any_identity_session),
    store: ExamStore = Depends(_exams),
):
    try:
        return await store.start(_require_employee(identity), task_id)
    except TrainingError as exc:
        raise _http_error(exc)


@router.get("/exams/attempts/{attempt_id}")
async def training_exam_attempt(
    attempt_id: int,
    identity: SessionIdentity = Depends(require_any_identity_session),
    store: ExamStore = Depends(_exams),
):
    try:
        return await store.attempt_detail(_require_employee(identity), attempt_id)
    except TrainingError as exc:
        raise _http_error(exc)


@router.patch("/exams/attempts/{attempt_id}/answers")
async def training_exam_save(
    attempt_id: int,
    payload: Dict[str, Any] = Body(default_factory=dict),
    identity: SessionIdentity = Depends(require_any_identity_session),
    store: ExamStore = Depends(_exams),
):
    try:
        return await store.save_answers(
            _require_employee(identity), attempt_id, payload.get("answers") or {},
            violation=bool(payload.get("violation")),
        )
    except TrainingError as exc:
        raise _http_error(exc)


@router.post("/exams/attempts/{attempt_id}/submit")
async def training_exam_submit(
    attempt_id: int,
    payload: Dict[str, Any] = Body(default_factory=dict),
    identity: SessionIdentity = Depends(require_any_identity_session),
    store: ExamStore = Depends(_exams),
):
    try:
        return await store.submit(
            _require_employee(identity), attempt_id, auto=bool(payload.get("auto"))
        )
    except TrainingError as exc:
        raise _http_error(exc)


@router.get("/exams/attempts/{attempt_id}/result")
async def training_exam_result(
    attempt_id: int,
    identity: SessionIdentity = Depends(require_any_identity_session),
    store: ExamStore = Depends(_exams),
):
    try:
        return await store.result(_require_employee(identity), attempt_id)
    except TrainingError as exc:
        raise _http_error(exc)


@router.get("/me/archive")
async def training_my_archive(
    identity: SessionIdentity = Depends(require_any_identity_session),
    store: CourseStore = Depends(_courses),
):
    return await store.my_archive(_require_employee(identity))


# ── 管理：总览 / 课程 / 版本 / 章节 ───────────────────────────

@admin_router.get("/overview")
async def admin_overview(
    identity: SessionIdentity = Depends(_require_training_manager),
    store: ReportStore = Depends(_reports),
):
    return await store.overview()


@admin_router.get("/courses")
async def admin_courses(
    q: str = "",
    station: str = "",
    scope: str = "",
    identity: SessionIdentity = Depends(_require_training_manager),
    store: CourseStore = Depends(_courses),
):
    rows = await store.list_courses(q=q, station=station, scope=scope, admin=True)
    return {"items": rows, "total": len(rows)}


@admin_router.post("/courses")
async def admin_course_create(
    payload: Dict[str, Any] = Body(default_factory=dict),
    identity: SessionIdentity = Depends(_require_training_manager),
    store: CourseStore = Depends(_courses),
):
    try:
        return await store.create_course(payload, actor=_actor_id(identity))
    except TrainingError as exc:
        raise _http_error(exc)


@admin_router.get("/courses/{course_id}")
async def admin_course_detail(
    course_id: int,
    identity: SessionIdentity = Depends(_require_training_manager),
    store: CourseStore = Depends(_courses),
):
    try:
        result = await store.course_detail(course_id, admin=True)
        versions = result.get("versions") or []
        draft = next((v for v in versions if v.get("status") == "draft"), None)
        version_id = (draft or versions[0]).get("id") if versions else result.get("version_id")
        result["editor"] = await store.version_detail(version_id) if version_id else None
        return result
    except TrainingError as exc:
        raise _http_error(exc)


@admin_router.patch("/courses/{course_id}")
async def admin_course_update(
    course_id: int,
    payload: Dict[str, Any] = Body(default_factory=dict),
    identity: SessionIdentity = Depends(_require_training_manager),
    store: CourseStore = Depends(_courses),
):
    try:
        await store.update_course(course_id, payload, actor=_actor_id(identity))
        result = await store.course_detail(course_id, admin=True)
        versions = result.get("versions") or []
        draft = next((v for v in versions if v.get("status") == "draft"), None)
        version_id = (draft or versions[0]).get("id") if versions else result.get("version_id")
        result["editor"] = await store.version_detail(version_id) if version_id else None
        return result
    except TrainingError as exc:
        raise _http_error(exc)


@admin_router.post("/courses/{course_id}/versions")
async def admin_course_new_version(
    course_id: int,
    payload: Dict[str, Any] = Body(default_factory=dict),
    identity: SessionIdentity = Depends(_require_training_manager),
    store: CourseStore = Depends(_courses),
):
    try:
        return await store.update_course(course_id, payload or {}, actor=_actor_id(identity))
    except TrainingError as exc:
        raise _http_error(exc)


@admin_router.post("/courses/{course_id}/cover")
async def admin_course_cover_upload(
    course_id: int,
    file: UploadFile = File(...),
    identity: SessionIdentity = Depends(_require_training_manager),
    store: CourseStore = Depends(_courses),
):
    try:
        course = await store.course_detail(course_id, admin=True)
        versions = course.get("versions") or []
        draft = next((v for v in versions if v.get("status") == "draft"), None)
        version_id = (draft or versions[0]).get("id") if versions else course.get("version_id")
        rel = await training_media.save_course_cover(file, course_id)
        await store._write(
            "UPDATE training_course_versions SET cover_rel_path = ?, updated_at = NOW() WHERE id = ?",
            (rel, int(version_id)),
        )
    except TrainingError as exc:
        raise _http_error(exc)
    return {"cover_rel_path": rel, "cover_url": f"/api/training/courses/{course_id}/cover?v={version_id}"}


@admin_router.post("/courses/{course_id}/archive")
async def admin_course_archive(
    course_id: int,
    identity: SessionIdentity = Depends(_require_training_manager),
    store: CourseStore = Depends(_courses),
):
    try:
        return await store.archive(course_id)
    except TrainingError as exc:
        raise _http_error(exc)


@admin_router.post("/courses/{course_id}/restore")
async def admin_course_restore(
    course_id: int,
    identity: SessionIdentity = Depends(_require_training_manager),
    store: CourseStore = Depends(_courses),
):
    try:
        return await store.restore(course_id)
    except TrainingError as exc:
        raise _http_error(exc)


@admin_router.get("/versions/{version_id}")
async def admin_version_detail(
    version_id: int,
    identity: SessionIdentity = Depends(_require_training_manager),
    store: CourseStore = Depends(_courses),
):
    try:
        return await store.version_detail(version_id)
    except TrainingError as exc:
        raise _http_error(exc)


@admin_router.put("/versions/{version_id}/chapters")
async def admin_version_chapters(
    version_id: int,
    payload: Dict[str, Any] = Body(default_factory=dict),
    identity: SessionIdentity = Depends(_require_training_manager),
    store: CourseStore = Depends(_courses),
):
    try:
        await store.save_chapters(version_id, payload.get("chapters") or [], actor=_actor_id(identity))
        return await store.version_detail(version_id)
    except TrainingError as exc:
        raise _http_error(exc)


@admin_router.post("/versions/{version_id}/publish")
async def admin_version_publish(
    version_id: int,
    payload: Dict[str, Any] = Body(default_factory=dict),
    identity: SessionIdentity = Depends(_require_training_manager),
    store: CourseStore = Depends(_courses),
):
    try:
        return await store.publish(
            version_id, require_relearn=bool(payload.get("require_relearn")), actor=_actor_id(identity)
        )
    except TrainingError as exc:
        raise _http_error(exc)


@admin_router.post("/versions/{version_id}/richtext")
async def admin_richtext_upload(
    version_id: int,
    file: UploadFile = File(...),
    identity: SessionIdentity = Depends(_require_training_manager),
):
    try:
        return await training_media.save_richtext_image(file, version_id)
    except TrainingError as exc:
        raise _http_error(exc)


@admin_router.get("/courses/{course_id}/stations")
async def admin_course_stations(
    course_id: int,
    identity: SessionIdentity = Depends(_require_training_manager),
    reader: StoreBase = Depends(_reader),
):
    rows = await reader._all(
        "SELECT station_slug, station_title, active FROM training_course_stations"
        " WHERE course_id = ? ORDER BY active DESC, id",
        (int(course_id),),
    )
    return {"items": rows}


@admin_router.post("/courses/{course_id}/stations")
async def admin_course_stations_set(
    course_id: int,
    payload: Dict[str, Any] = Body(default_factory=dict),
    identity: SessionIdentity = Depends(_require_training_manager),
    store: CourseStore = Depends(_courses),
):
    try:
        return {"items": await store.set_stations(
            course_id, _split_list(payload.get("station_slugs")), actor=_actor_id(identity)
        )}
    except TrainingError as exc:
        raise _http_error(exc)


@admin_router.post("/courses/{course_id}/assign")
async def admin_course_assign(
    course_id: int,
    payload: Dict[str, Any] = Body(default_factory=dict),
    identity: SessionIdentity = Depends(_require_training_manager),
    store: CourseStore = Depends(_courses),
):
    ids = payload.get("employee_ids") or []
    if not isinstance(ids, list):
        ids = _split_list(ids)
    try:
        result = await store.assign_employees(
            course_id, [int(x) for x in ids if str(x).strip()],
            due_days=payload.get("due_days"), actor=_actor_id(identity),
        )
    except TrainingError as exc:
        raise _http_error(exc)
    course = result.get("course") or {}
    await _notify_training(
        result.get("employee_ids"),
        kind="training_assigned",
        title=f"新培训：{course.get('title') or '课程'}",
        body="店长给你派了这门课，打开「我的学习」开始",
        payload={"route": "/workbench/staff/training"},
        dedupe_key=f"training:course:{int(course_id)}:assigned",
    )
    return result


# ── 管理：题库 / 考试 ─────────────────────────────────────────

@admin_router.get("/questions")
async def admin_questions(
    kind: str = "",
    tag: str = "",
    q: str = "",
    include_inactive: bool = False,
    identity: SessionIdentity = Depends(_require_training_manager),
    store: ExamStore = Depends(_exams),
):
    return {"items": await store.list_questions(kind=kind, tag=tag, q=q, include_inactive=include_inactive)}


@admin_router.post("/questions")
async def admin_question_create(
    payload: Dict[str, Any] = Body(default_factory=dict),
    identity: SessionIdentity = Depends(_require_training_manager),
    store: ExamStore = Depends(_exams),
):
    try:
        return await store.create_question(payload, actor=_actor_text(identity))
    except TrainingError as exc:
        raise _http_error(exc)


@admin_router.patch("/questions/{question_id}")
async def admin_question_update(
    question_id: int,
    payload: Dict[str, Any] = Body(default_factory=dict),
    identity: SessionIdentity = Depends(_require_training_manager),
    store: ExamStore = Depends(_exams),
):
    try:
        return await store.update_question(question_id, payload)
    except TrainingError as exc:
        raise _http_error(exc)


@admin_router.delete("/questions/{question_id}")
async def admin_question_delete(
    question_id: int,
    identity: SessionIdentity = Depends(_require_training_manager),
    store: ExamStore = Depends(_exams),
):
    try:
        await store.deactivate_question(question_id)
        return {"ok": True}
    except TrainingError as exc:
        raise _http_error(exc)


@admin_router.get("/exams")
async def admin_exams(
    identity: SessionIdentity = Depends(_require_training_manager),
    store: ExamStore = Depends(_exams),
):
    return {"items": await store.list_exams()}


@admin_router.post("/exams")
async def admin_exam_create(
    payload: Dict[str, Any] = Body(default_factory=dict),
    identity: SessionIdentity = Depends(_require_training_manager),
    store: ExamStore = Depends(_exams),
):
    try:
        return await store.create_exam(payload, actor=_actor_text(identity))
    except TrainingError as exc:
        raise _http_error(exc)


@admin_router.get("/exams/{exam_id}")
async def admin_exam_detail(
    exam_id: int,
    identity: SessionIdentity = Depends(_require_training_manager),
    store: ExamStore = Depends(_exams),
):
    try:
        return await store.exam_detail(exam_id)
    except TrainingError as exc:
        raise _http_error(exc)


@admin_router.patch("/exams/{exam_id}")
async def admin_exam_update(
    exam_id: int,
    payload: Dict[str, Any] = Body(default_factory=dict),
    identity: SessionIdentity = Depends(_require_training_manager),
    store: ExamStore = Depends(_exams),
):
    try:
        return await store.update_exam(exam_id, payload, actor=_actor_text(identity))
    except TrainingError as exc:
        raise _http_error(exc)


@admin_router.post("/exams/{exam_id}/preview")
async def admin_exam_preview(
    exam_id: int,
    identity: SessionIdentity = Depends(_require_training_manager),
    store: ExamStore = Depends(_exams),
):
    try:
        return await store.preview(exam_id)
    except TrainingError as exc:
        raise _http_error(exc)


@admin_router.post("/exams/{exam_id}/assignments")
async def admin_exam_assignment_create(
    exam_id: int,
    payload: Dict[str, Any] = Body(default_factory=dict),
    identity: SessionIdentity = Depends(_require_training_manager),
    store: ExamStore = Depends(_exams),
):
    try:
        result = await store.add_assignment(exam_id, payload, actor=_actor_text(identity))
    except TrainingError as exc:
        raise _http_error(exc)
    exam = result.get("exam") or {}
    await _notify_training(
        result.get("employee_ids"),
        kind="training_assigned",
        title=f"新考试：{exam.get('title') or '考试'}",
        body="店长给你派了一场考试，打开「我的学习」参加",
        payload={"route": "/workbench/staff/training"},
        dedupe_key=f"training:exam:{int(exam_id)}:assigned",
    )
    return result


@admin_router.delete("/exams/{exam_id}/assignments/{assignment_id}")
async def admin_exam_assignment_delete(
    exam_id: int,
    assignment_id: int,
    identity: SessionIdentity = Depends(_require_training_manager),
    store: ExamStore = Depends(_exams),
):
    try:
        await store.remove_assignment(exam_id, assignment_id)
        return {"ok": True}
    except TrainingError as exc:
        raise _http_error(exc)


@admin_router.post("/tasks/{task_id}/extra-attempts")
async def admin_task_extra_attempts(
    task_id: int,
    payload: Dict[str, Any] = Body(default_factory=dict),
    identity: SessionIdentity = Depends(_require_training_manager),
    store: ExamStore = Depends(_exams),
):
    try:
        return await store.extra_attempts(task_id, int(payload.get("extra") or 1))
    except TrainingError as exc:
        raise _http_error(exc)


# ── 管理：实操审核 ────────────────────────────────────────────

@admin_router.get("/practical")
async def admin_practical_list(
    status_value: str = "pending",
    identity: SessionIdentity = Depends(_require_training_manager),
    store: PracticalStore = Depends(_practical),
):
    return {"items": await store.list_pending(status=status_value)}


@admin_router.post("/practical/{submission_id}/approve")
async def admin_practical_approve(
    submission_id: int,
    identity: SessionIdentity = Depends(_require_training_manager),
    store: PracticalStore = Depends(_practical),
):
    try:
        return await store.review(
            submission_id, reviewer_employee_id=_employee_id(identity) or None, approve=True
        )
    except TrainingError as exc:
        raise _http_error(exc)


@admin_router.post("/practical/{submission_id}/reject")
async def admin_practical_reject(
    submission_id: int,
    payload: Dict[str, Any] = Body(default_factory=dict),
    identity: SessionIdentity = Depends(_require_training_manager),
    store: PracticalStore = Depends(_practical),
):
    try:
        return await store.review(
            submission_id, reviewer_employee_id=_employee_id(identity) or None,
            approve=False, reason=str(payload.get("reason") or ""),
        )
    except TrainingError as exc:
        raise _http_error(exc)


@admin_router.post("/practical/{submission_id}/retry")
async def admin_practical_retry(
    submission_id: int,
    identity: SessionIdentity = Depends(_require_training_manager),
    store: PracticalStore = Depends(_practical),
):
    try:
        return await store.retry_video(submission_id)
    except TrainingError as exc:
        raise _http_error(exc)


# ── 管理：档案 / 数据 / 导出 ─────────────────────────────────

@admin_router.get("/archive")
async def admin_archive(
    identity: SessionIdentity = Depends(_require_training_manager),
    store: ReportStore = Depends(_reports),
):
    return {"items": await store.archive_people()}


@admin_router.get("/archive/{employee_id}")
async def admin_archive_detail(
    employee_id: int,
    identity: SessionIdentity = Depends(_require_training_manager),
    store: ReportStore = Depends(_reports),
):
    try:
        return await store.archive_detail(employee_id)
    except TrainingError as exc:
        raise _http_error(exc)


@admin_router.get("/pending")
async def admin_pending(
    identity: SessionIdentity = Depends(_require_training_manager),
    store: ReportStore = Depends(_reports),
):
    """未学完名单（票 10）：店长在 App 里看到谁还没学完，再一键提醒。"""
    return {"items": await store.pending()}


@admin_router.post("/remind")
async def admin_remind(
    payload: Dict[str, Any] = Body(default_factory=dict),
    identity: SessionIdentity = Depends(_require_training_manager),
    store: CourseStore = Depends(_courses),
):
    """一键提醒未完成的人（票 10）。同一门课每人每天最多一条。"""
    ids = payload.get("employee_ids") or []
    if not isinstance(ids, list):
        ids = _split_list(ids)
    course_id = int(payload.get("course_id") or 0)
    message = str(payload.get("message") or "").strip()[:100]
    course_title = ""
    if course_id:
        try:
            course_title = str((await store.course_detail(course_id)).get("title") or "")
        except TrainingError:
            course_title = ""
    if message:
        body = message
    elif course_title:
        body = f"「{course_title}」还没学完，抽空打开「我的学习」"
    else:
        body = "还有培训没学完，抽空打开「我的学习」"
    sent = await _notify_training(
        ids,
        kind="training_reminder",
        title="店长提醒你完成培训",
        body=body,
        payload={"route": "/workbench/staff/training"},
        dedupe_key=f"training:remind:{course_id}:{today().isoformat()}",
    )
    return {"sent": sent}


@admin_router.get("/stats/summary")
async def admin_stats_summary(
    start: str = "",
    end: str = "",
    identity: SessionIdentity = Depends(_require_training_manager),
    store: ReportStore = Depends(_reports),
):
    start_date, end_date = _parse_range(start, end)
    return await store.summary(start_date, end_date)


@admin_router.get("/stats/courses")
async def admin_stats_courses(
    start: str = "",
    end: str = "",
    identity: SessionIdentity = Depends(_require_training_manager),
    store: ReportStore = Depends(_reports),
):
    start_date, end_date = _parse_range(start, end)
    return {"items": await store.courses(start_date, end_date)}


@admin_router.get("/stats/people")
async def admin_stats_people(
    start: str = "",
    end: str = "",
    identity: SessionIdentity = Depends(_require_training_manager),
    store: ReportStore = Depends(_reports),
):
    start_date, end_date = _parse_range(start, end)
    return {"items": await store.people(start_date, end_date)}


@admin_router.get("/stats/overdue")
async def admin_stats_overdue(
    identity: SessionIdentity = Depends(_require_training_manager),
    store: ReportStore = Depends(_reports),
):
    return {"items": await store.overdue()}


@admin_router.post("/export")
async def admin_export(
    payload: Dict[str, Any] = Body(default_factory=dict),
    identity: SessionIdentity = Depends(_require_training_manager),
    store: ReportStore = Depends(_reports),
):
    start_date, end_date = _parse_range(payload.get("start"), payload.get("end"))
    rows = await store.export_rows(start_date, end_date)

    async def build(handle):
        path = handle.workdir / "training-report.csv"
        path.write_bytes(rows_to_csv(rows))
        return JobResult(
            path, f"training-report-{start_date.isoformat()}-{end_date.isoformat()}.csv",
            extra={"start": start_date.isoformat(), "end": end_date.isoformat()},
        )

    try:
        job_id = export_jobs.start(KIND_TRAINING_REPORT, build, max_running=1)
    except ExportJobBusy as exc:
        raise HTTPException(status_code=429, detail=str(exc))
    return {"job_id": job_id}


@admin_router.get("/export/{job_id}")
async def admin_export_state(
    job_id: str,
    identity: SessionIdentity = Depends(_require_training_manager),
):
    return _export_state(job_id)


@admin_router.get("/export/{job_id}/download")
async def admin_export_download(
    job_id: str,
    identity: SessionIdentity = Depends(_require_training_manager),
):
    state = _export_state(job_id)
    if state.get("state") != "done":
        raise HTTPException(status_code=409, detail="还在打包，请稍候")
    path = Path(state.get("artifact") or "")
    if not path.is_file():
        raise HTTPException(status_code=410, detail="导出文件已被清理，请重新导出")
    return FileResponse(path, filename=state.get("filename") or "training-report.csv", media_type="text/csv")


# ── 管理：设置 / 岗位 / 选项 ─────────────────────────────────

@admin_router.get("/settings")
async def admin_settings(
    identity: SessionIdentity = Depends(_require_super_admin),
    store: ReportStore = Depends(_reports),
):
    return await store.settings()


@admin_router.patch("/settings")
async def admin_settings_update(
    payload: Dict[str, Any] = Body(default_factory=dict),
    identity: SessionIdentity = Depends(_require_super_admin),
    store: ReportStore = Depends(_reports),
):
    try:
        return await store.update_settings(payload)
    except TrainingError as exc:
        raise _http_error(exc)


@admin_router.get("/employees/{employee_id}/stations")
async def admin_employee_stations(
    employee_id: int,
    identity: SessionIdentity = Depends(_require_training_manager),
    store: StationStore = Depends(_stations),
    reader: StoreBase = Depends(_reader),
):
    employee = await reader._one(
        "SELECT id, name, job_title, job_rank FROM hygiene_employees WHERE id = ?",
        (int(employee_id),),
    )
    if not employee:
        raise HTTPException(status_code=404, detail="员工不存在")
    return {
        "employee": employee,
        "items": await store.employee_stations(employee_id),
        "options": await store.options(),
    }


@admin_router.put("/employees/{employee_id}/stations")
async def admin_employee_stations_set(
    employee_id: int,
    payload: Dict[str, Any] = Body(default_factory=dict),
    identity: SessionIdentity = Depends(_require_training_manager),
    store: StationStore = Depends(_stations),
):
    items = payload.get("station_slugs") or []
    primary = str(payload.get("primary") or "")
    if not isinstance(items, list):
        items = _split_list(items)
    normalized = [
        {"station_slug": str(slug), "is_primary": str(slug) == primary}
        for slug in items if str(slug).strip()
    ]
    try:
        return {"items": await store.set_employee_stations(
            employee_id, normalized, actor=_actor_text(identity)
        )}
    except TrainingError as exc:
        raise _http_error(exc)


@admin_router.get("/meta")
async def admin_meta(
    identity: SessionIdentity = Depends(_require_training_manager),
    reader: StoreBase = Depends(_reader),
    stations: StationStore = Depends(_stations),
):
    employees = await reader._all(
        "SELECT id, name, job_title, job_rank FROM hygiene_employees WHERE disabled = 0 ORDER BY name"
    )
    current = await stations.all_current()
    for employee in employees:
        employee["stations"] = current.get(int(employee["id"]), [])
    exams = await reader._all(
        "SELECT id, title FROM training_exams WHERE status = 'published' ORDER BY id DESC"
    )
    videos = await reader._all(
        "SELECT v.id AS video_id, v.title, v.dish_name, vv.id AS version_id,"
        " vv.version_no, vv.duration_ms"
        " FROM teaching_videos v JOIN teaching_video_versions vv ON vv.video_id = v.id"
        " WHERE vv.status = 'ready' AND v.status = 'active'"
        " ORDER BY v.updated_at DESC, vv.version_no DESC"
    )
    courses = await reader._all(
        "SELECT c.id, v.title, c.status, v.id AS version_id FROM training_courses c"
        " JOIN training_course_versions v ON v.id = c.current_version_id"
        " WHERE c.status = 'published' ORDER BY v.title"
    )
    return {
        "stations": await stations.options(),
        "employees": employees,
        "exams": exams,
        "videos": videos,
        "courses": courses,
    }
