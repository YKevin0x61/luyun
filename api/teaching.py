"""菜品教学视频的 HTTP 面（ADR 0160 / 0161）。

两个 router：

* `reader_router`（`/api/teaching`）—— 员工端列表 / 播放页 + 管理端预览。
  门是「任一身份」：管理端会话或员工会话（`require_any_identity_session`）。
* `admin_router`（`/api/teaching/admin`）—— 上传、换版本、下架、数据页。
  main.py 在注册处统一挂 `verify_admin_token`（只有超管能进）。

视频本体不走 FileResponse：Starlette 0.27 的 FileResponse **不认 Range**，视频拖动会
失效。这里自己解析 `Range` 发 206 / 416 —— 手机浏览器拖动进度条全靠它。
下发路径一律由库里的相对路径解析，客户端传不了路径（`paths.resolve_rel` 再校验一次）。
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import re
import tarfile
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Request,
    UploadFile,
)
from fastapi.responses import FileResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from api.security import require_any_identity_session, verify_admin_token
from database import get_db
from services.identity.session import SessionIdentity
from services.export_jobs import (
    KIND_TEACHING_VIDEOS,
    ExportJobBusy,
    ExportJobError,
    ExportJobFailed,
    ExportJobGone,
    ExportJobNotReady,
    ExportJobNotFound,
    JobHandle,
    JobResult,
    export_jobs,
)
from services import app_media
from services.teaching import paths as teaching_paths
from services.teaching import transcode as teaching_transcode
from services.teaching import watch as teaching_watch
from services.teaching.store import (
    ACTIVE,
    TeachingError,
    TeachingStore,
    V_READY,
)

router = APIRouter(prefix="/api/teaching", tags=["teaching"])
reader_router = APIRouter(prefix="/api/teaching", tags=["teaching"])
admin_router = APIRouter(prefix="/api/teaching/admin", tags=["teaching-admin"])

UPLOAD_CHUNK_BYTES = 4 * 1024 * 1024
STREAM_CHUNK_BYTES = 256 * 1024
MAX_INTERVALS_PER_REPORT = 512
ALLOWED_VIDEO_EXTENSIONS = {
    ".mp4", ".m4v", ".mov", ".webm", ".mkv", ".avi", ".mpg", ".mpeg", ".3gp",
}

_STATUS_BY_CODE = {
    "not_found": 404,
    "no_video": 409,
    "not_ready": 409,
    "session_closed": 409,
    "conflict": 409,
    "invalid": 400,
    "disk_full": 507,
    "ffmpeg_missing": 503,
}


# ── 依赖与小工具 ────────────────────────────────────────────────

def _store(db=Depends(get_db)) -> TeachingStore:
    return TeachingStore(db)


def _queue():
    from main import teaching_queue

    if teaching_queue is None:
        raise HTTPException(status_code=503, detail="转码队列未就绪（服务正在启动）")
    return teaching_queue


def _http_error(exc: TeachingError) -> HTTPException:
    return HTTPException(
        status_code=_STATUS_BY_CODE.get(exc.code, 400), detail=exc.message
    )


def _employee_id(identity: SessionIdentity) -> int:
    return int(identity.employee_id or 0)


def _is_admin(identity: SessionIdentity) -> bool:
    return identity.is_admin


def _split_list(raw: Any) -> List[str]:
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        parts = [str(item) for item in raw]
    else:
        parts = re.split(r"[,，、;；\n]", str(raw))
    return [part.strip() for part in parts if part and part.strip()]


def _today_range(start: Any = "", end: Any = "") -> tuple:
    if not str(start or "").strip():
        start = (date.today() - timedelta(days=6)).isoformat()
    if not str(end or "").strip():
        end = date.today().isoformat()
    return teaching_watch.resolve_range(start, end)


async def _attach_states(
    store: TeachingStore, items: List[Dict[str, Any]], employee_id: int
) -> List[Dict[str, Any]]:
    version_ids = [
        int(item["version"]["id"])
        for item in items
        if item.get("version") and item["version"].get("id")
    ]
    states = await store.my_states(employee_id, version_ids)
    for item in items:
        version = item.get("version") or {}
        state = states.get(int(version["id"])) if version.get("id") else None
        duration_ms = int(version.get("duration_ms") or 0)
        covered_ms = int((state or {}).get("covered_ms") or 0)
        item["my"] = {
            "covered_ms": covered_ms,
            "position_ms": int((state or {}).get("position_ms") or 0),
            "completed": bool((state or {}).get("completed")),
            "last_at": (state or {}).get("last_at"),
            "state": (
                "learned"
                if (state or {}).get("completed")
                else ("partial" if covered_ms > 0 else "untouched")
            ),
            "coverage": round(covered_ms / duration_ms, 4) if duration_ms else 0.0,
        }
    return items


# ── 请求体 ──────────────────────────────────────────────────────

class WatchStartIn(BaseModel):
    video_id: int
    # 培训章节冻结在旧版本时要按章节版本记观看；不传仍是视频当前版本。
    version_id: Optional[int] = None


class WatchProgressIn(BaseModel):
    session_id: int
    intervals: List[List[int]] = Field(default_factory=list)
    position_ms: Optional[int] = None


class WatchEndIn(BaseModel):
    session_id: int
    intervals: List[List[int]] = Field(default_factory=list)
    position_ms: Optional[int] = None


class VideoCreateIn(BaseModel):
    dish_name: str = ""
    title: str
    summary: str = ""
    station_slugs: List[str] = Field(default_factory=list)
    tags: List[str] = Field(default_factory=list)


class VideoUpdateIn(BaseModel):
    dish_name: Optional[str] = None
    title: Optional[str] = None
    summary: Optional[str] = None
    station_slugs: Optional[List[str]] = None
    tags: Optional[List[str]] = None
    sort_weight: Optional[int] = None


class PromoteIn(BaseModel):
    version_id: int


# ── 阅读面 ──────────────────────────────────────────────────────

@reader_router.get("/videos")
async def list_videos(
    q: str = "",
    station: str = "",
    tag: str = "",
    unlearned: bool = False,
    include_archived: bool = False,
    identity: SessionIdentity = Depends(require_any_identity_session),
    store: TeachingStore = Depends(_store),
):
    employee_id = _employee_id(identity)
    include = bool(include_archived) and _is_admin(identity)
    items = await store.list_videos(
        q=q,
        stations=[station] if station else [],
        tags=[tag] if tag else [],
        include_archived=include,
    )
    if employee_id:
        items = await _attach_states(store, items, employee_id)
    else:
        for item in items:
            item["my"] = None
    if unlearned and employee_id:
        items = [item for item in items if (item.get("my") or {}).get("state") != "learned"]

    dishes: Dict[str, List[Dict[str, Any]]] = {}
    for item in items:
        dishes.setdefault(item.get("dish_name") or "", []).append(item)
    return {
        "items": items,
        "groups": [
            {"dish_name": name, "items": group}
            for name, group in dishes.items()
        ],
        "total": len(items),
        "viewer": {
            "kind": identity.kind,
            "employee_id": employee_id or None,
        },
        "can_manage": _is_admin(identity),
    }


@reader_router.get("/options")
async def filter_options(
    identity: SessionIdentity = Depends(require_any_identity_session),
    store: TeachingStore = Depends(_store),
):
    meta = await store.meta_options()
    return {
        "stations": meta.get("stations") or [],
        "tags": meta.get("tags") or [],
        "dishes": meta.get("dishes") or [],
    }


@reader_router.get("/videos/{video_id}")
async def video_detail(
    video_id: int,
    identity: SessionIdentity = Depends(require_any_identity_session),
    store: TeachingStore = Depends(_store),
):
    try:
        video = await store.get_video(video_id, with_versions=True)
    except TeachingError as exc:
        raise _http_error(exc) from exc
    if video.get("status") != ACTIVE and not _is_admin(identity):
        raise HTTPException(status_code=404, detail="这条视频已下架")

    employee_id = _employee_id(identity)
    my = None
    if employee_id and video.get("current_version_id"):
        states = await store.my_states(employee_id, [int(video["current_version_id"])])
        state = states.get(int(video["current_version_id"]))
        current = next(
            (v for v in video.get("versions") or [] if v["id"] == video["current_version_id"]),
            {},
        )
        duration_ms = int(current.get("duration_ms") or 0)
        covered_ms = int((state or {}).get("covered_ms") or 0)
        my = {
            "covered_ms": covered_ms,
            "position_ms": int((state or {}).get("position_ms") or 0),
            "completed": bool((state or {}).get("completed")),
            "state": (
                "learned"
                if (state or {}).get("completed")
                else ("partial" if covered_ms > 0 else "untouched")
            ),
            "coverage": round(covered_ms / duration_ms, 4) if duration_ms else 0.0,
        }
    return {
        "video": video,
        "my": my,
        "can_manage": _is_admin(identity),
    }


def _parse_range(header: Optional[str], size: int):
    """只认单段 Range；返回 (start, end) / None（无头）/ 'invalid'（416）。"""
    text = (header or "").strip()
    if not text.startswith("bytes="):
        return None
    spec = text[6:].split(",")[0].strip()
    if "-" not in spec:
        return "invalid"
    start_text, _, end_text = spec.partition("-")
    try:
        if not start_text:
            length = int(end_text)
            if length <= 0:
                return "invalid"
            return max(0, size - length), size - 1
        start = int(start_text)
        end = int(end_text) if end_text else size - 1
    except ValueError:
        return "invalid"
    if start < 0 or start >= size or start > end:
        return "invalid"
    return start, min(end, size - 1)


def _file_chunks(path: Path, start: int, length: int, chunk: int = STREAM_CHUNK_BYTES):
    with open(path, "rb") as handle:
        handle.seek(start)
        remaining = length
        while remaining > 0:
            data = handle.read(min(chunk, remaining))
            if not data:
                break
            remaining -= len(data)
            yield data


async def _version_row(store: TeachingStore, video_id: int, version_id: int) -> Dict[str, Any]:
    try:
        version = await store.get_version(version_id)
    except TeachingError as exc:
        raise _http_error(exc) from exc
    if int(version.get("video_id") or 0) != int(video_id):
        raise HTTPException(status_code=404, detail="这个版本不属于这条视频")
    return version


def _version_path(version: Dict[str, Any], field: str) -> Path:
    path = teaching_paths.resolve_rel(version.get(field) or "")
    if path is None or not path.exists():
        raise HTTPException(status_code=404, detail="文件不存在")
    return path


async def _optional_identity(request: Request):
    """身份可选：视频流允许「没登录但带着有效媒体票据」的请求（票 10）。

    票据只用于播放，不产出业务身份；校验在 stream_video 里按 video_id 做，
    因为依赖层拿不到路径参数时不该猜资源。
    """
    try:
        return await require_any_identity_session(request)
    except HTTPException:
        return None


async def _version_file(
    store: TeachingStore, video_id: int, version_id: int, field: str
) -> tuple:
    version = await _version_row(store, video_id, version_id)
    return version, _version_path(version, field)


@reader_router.post("/videos/{video_id}/media-ticket")
async def video_media_ticket(
    video_id: int,
    v: int = 0,
    identity: SessionIdentity = Depends(require_any_identity_session),
    store: TeachingStore = Depends(_store),
):
    """发一张短期播放票据（票 10）。管理端不需要：它带得上 cookie。"""
    if not identity.is_staff or not identity.employee_id:
        raise HTTPException(status_code=403, detail="只有员工账号需要播放票据")
    version_id = int(v)
    if not version_id:
        video = await store.get_video(video_id)
        version_id = int(video.get("current_version_id") or 0)
    if not version_id:
        raise HTTPException(status_code=404, detail="这条视频还没有可看的版本")
    version = await _version_row(store, video_id, version_id)
    if version.get("status") != V_READY:
        raise HTTPException(status_code=409, detail="这个版本还在处理中")
    try:
        token = await app_media.mint_ticket(int(identity.employee_id), video_id)
    except app_media.MediaTicketUnavailable as exc:
        raise HTTPException(status_code=503, detail="服务正在启动，请稍后重试") from exc
    return {
        "url": (
            f"/api/teaching/videos/{int(video_id)}/stream?v={version_id}"
            f"&mt={token}"
        ),
        "expires_in": app_media.TICKET_TTL_SECONDS,
    }


async def require_stream_access(
    video_id: int,
    request: Request,
    identity: SessionIdentity | None = Depends(_optional_identity),
) -> None:
    """视频流的两条进门方式：带身份抬头，或拿一张短期票据（票 10）。

    原生播放器发不出 Authorization 头，只能靠 ?mt=。守在这里而不是写在
    路由体里，是为了让「每条 /api 路由都有守卫」的契约认得出它。
    """
    if identity is not None:
        return
    ticket = (request.query_params.get("mt") or "").strip()
    try:
        allowed = bool(ticket) and await app_media.resolve_ticket(ticket, video_id)
    except app_media.MediaTicketUnavailable as exc:
        raise HTTPException(status_code=503, detail="服务正在启动，请稍后重试") from exc
    if not allowed:
        raise HTTPException(status_code=401, detail="未授权")


@reader_router.get("/videos/{video_id}/stream")
async def stream_video(
    video_id: int,
    request: Request,
    v: int = 0,
    _access: None = Depends(require_stream_access),
    store: TeachingStore = Depends(_store),
):
    version_id = int(v)
    if not version_id:
        video = await store.get_video(video_id)
        version_id = int(video.get("current_version_id") or 0)
    if not version_id:
        raise HTTPException(status_code=404, detail="这条视频还没有可看的版本")
    # 先判状态再找文件：转码中的版本还没有落成品文件，若先找文件会给出
    # 「文件不存在」这种误导性的 404，而真实原因只是「还在处理中」（ADR 0160）。
    version = await _version_row(store, video_id, version_id)
    if version.get("status") != V_READY:
        raise HTTPException(status_code=409, detail="这个版本还在处理中")
    path = _version_path(version, "file_rel_path")

    size = path.stat().st_size
    headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "private, max-age=0, must-revalidate",
        "X-Content-Type-Options": "nosniff",
    }
    if version.get("file_sha256"):
        headers["ETag"] = f'"{version["file_sha256"]}"'

    chosen = _parse_range(request.headers.get("range"), size)
    if chosen == "invalid":
        return Response(
            status_code=416,
            headers={"Content-Range": f"bytes */{size}", "Accept-Ranges": "bytes"},
        )
    if chosen is None:
        headers["Content-Length"] = str(size)
        headers["Content-Disposition"] = 'inline; filename="video.mp4"'
        return StreamingResponse(
            _file_chunks(path, 0, size), media_type="video/mp4", headers=headers
        )

    start, end = chosen
    length = end - start + 1
    headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    headers["Content-Length"] = str(length)
    headers["Content-Disposition"] = 'inline; filename="video.mp4"'
    return StreamingResponse(
        _file_chunks(path, start, length),
        status_code=206,
        media_type="video/mp4",
        headers=headers,
    )


@reader_router.get("/videos/{video_id}/cover")
async def video_cover(
    video_id: int,
    request: Request,
    v: int = 0,
    identity: SessionIdentity = Depends(require_any_identity_session),
    store: TeachingStore = Depends(_store),
):
    version_id = int(v)
    if not version_id:
        video = await store.get_video(video_id)
        version_id = int(video.get("current_version_id") or 0)
    if not version_id:
        raise HTTPException(status_code=404, detail="这条视频还没有封面")
    version, path = await _version_file(store, video_id, version_id, "cover_rel_path")
    etag = f'"cover-{version_id}"'
    if _etag_matches(request, etag):
        return Response(status_code=304, headers={"ETag": etag})
    return FileResponse(
        path=path,
        media_type="image/jpeg",
        headers={
            "ETag": etag,
            "Cache-Control": "private, max-age=86400",
            "X-Content-Type-Options": "nosniff",
        },
    )


def _etag_matches(request: Request, etag: Optional[str]) -> bool:
    if not etag:
        return False
    raw = request.headers.get("if-none-match") or ""
    return etag in {part.strip() for part in raw.split(",")}


@reader_router.get("/me/overview")
async def my_overview(
    identity: SessionIdentity = Depends(require_any_identity_session),
    store: TeachingStore = Depends(_store),
):
    employee_id = _employee_id(identity)
    if not employee_id:
        return {"employee": False, "month_videos": 0, "pending": 0, "learned": 0, "total": 0, "recent": []}
    today = date.today()
    start = today.replace(day=1).isoformat()
    end = today.isoformat()
    data = await teaching_watch.learning_overview(
        store, employee_id=employee_id, start=start, end=end
    )
    data["employee"] = True
    return data


@reader_router.post("/watch/start")
async def watch_start(
    payload: WatchStartIn,
    identity: SessionIdentity = Depends(require_any_identity_session),
    store: TeachingStore = Depends(_store),
):
    employee_id = _employee_id(identity)
    if not employee_id:
        raise HTTPException(status_code=403, detail="管理端预览不计入观看数据")
    try:
        return await teaching_watch.start_watch(
            store,
            video_id=payload.video_id,
            employee_id=employee_id,
            version_id=payload.version_id,
        )
    except TeachingError as exc:
        raise _http_error(exc) from exc


def _clean_intervals(raw: List[List[int]]) -> List[List[int]]:
    if len(raw) > MAX_INTERVALS_PER_REPORT:
        raise HTTPException(status_code=400, detail="上报的区间过多")
    out: List[List[int]] = []
    for item in raw:
        if not isinstance(item, (list, tuple)) or len(item) < 2:
            continue
        try:
            start, end = int(item[0]), int(item[1])
        except (TypeError, ValueError):
            continue
        if end > start >= 0:
            out.append([start, end])
    return out


@reader_router.post("/watch/progress")
async def watch_progress(
    payload: WatchProgressIn,
    identity: SessionIdentity = Depends(require_any_identity_session),
    store: TeachingStore = Depends(_store),
):
    employee_id = _employee_id(identity)
    if not employee_id:
        raise HTTPException(status_code=403, detail="管理端预览不计入观看数据")
    try:
        return await teaching_watch.report_watch(
            store,
            session_id=payload.session_id,
            employee_id=employee_id,
            covered=_clean_intervals(payload.intervals),
            position_ms=payload.position_ms,
        )
    except TeachingError as exc:
        raise _http_error(exc) from exc


@reader_router.post("/watch/end")
async def watch_end(
    payload: WatchEndIn,
    identity: SessionIdentity = Depends(require_any_identity_session),
    store: TeachingStore = Depends(_store),
):
    employee_id = _employee_id(identity)
    if not employee_id:
        raise HTTPException(status_code=403, detail="管理端预览不计入观看数据")
    try:
        return await teaching_watch.end_watch(
            store,
            session_id=payload.session_id,
            employee_id=employee_id,
            covered=_clean_intervals(payload.intervals),
            position_ms=payload.position_ms,
        )
    except TeachingError as exc:
        raise _http_error(exc) from exc


# ── 管理面：条目 ────────────────────────────────────────────────

@admin_router.get("/videos")
async def admin_list_videos(
    include_archived: bool = True,
    store: TeachingStore = Depends(_store),
):
    items = await store.list_videos(include_archived=include_archived)
    detailed = []
    for item in items:
        versions = await store.versions_of(int(item["id"]))
        item["versions"] = versions
        item["my"] = None
        detailed.append(item)
    return {"items": detailed, "total": len(detailed)}


@admin_router.post("/videos")
async def admin_create_video(
    payload: VideoCreateIn,
    store: TeachingStore = Depends(_store),
):
    try:
        return await store.create_video(
            dish_name=payload.dish_name,
            title=payload.title,
            summary=payload.summary,
            station_slugs=payload.station_slugs,
            tags=payload.tags,
            created_by="admin",
        )
    except TeachingError as exc:
        raise _http_error(exc) from exc


@admin_router.patch("/videos/{video_id}")
async def admin_update_video(
    video_id: int,
    payload: VideoUpdateIn,
    store: TeachingStore = Depends(_store),
):
    try:
        return await store.update_video(
            video_id,
            dish_name=payload.dish_name,
            title=payload.title,
            summary=payload.summary,
            station_slugs=payload.station_slugs,
            tags=payload.tags,
            sort_weight=payload.sort_weight,
        )
    except TeachingError as exc:
        raise _http_error(exc) from exc


@admin_router.post("/videos/{video_id}/archive")
async def admin_archive_video(video_id: int, store: TeachingStore = Depends(_store)):
    try:
        return await store.set_archived(video_id, True)
    except TeachingError as exc:
        raise _http_error(exc) from exc


@admin_router.post("/videos/{video_id}/restore")
async def admin_restore_video(video_id: int, store: TeachingStore = Depends(_store)):
    try:
        return await store.set_archived(video_id, False)
    except TeachingError as exc:
        raise _http_error(exc) from exc


# ── 管理面：上传与版本 ──────────────────────────────────────────

def _safe_suffix(filename: str) -> str:
    suffix = Path(filename or "").suffix.lower()
    if suffix not in ALLOWED_VIDEO_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail="只收视频文件（mp4 / mov / m4v / webm / mkv / avi / mpg / 3gp）",
        )
    return suffix


def _precheck_disk(declared_bytes: int) -> None:
    if not teaching_transcode.ffmpeg_available():
        raise HTTPException(
            status_code=503,
            detail="服务器没装 ffmpeg，暂时不能上传视频（请运维安装 ffmpeg 后重启）",
        )
    if not teaching_paths.check_disk_room(declared_bytes):
        free = teaching_paths.disk_free_bytes()
        raise HTTPException(
            status_code=507,
            detail=f"磁盘剩余空间不足（当前 {free // (1024 * 1024)} MB），请先清理或扩容",
        )


async def _save_upload(
    store: TeachingStore, video_id: int, file: UploadFile, version: Dict[str, Any]
) -> Dict[str, Any]:
    """把上传流写进版本目录，返回更新后的版本行；失败把版本置 failed。"""
    version_id = int(version["id"])
    directory = teaching_paths.ensure_version_dir(video_id, version_id)
    target = directory / teaching_paths.ORIGINAL_FILE_NAME
    digest = hashlib.sha256()
    size = 0
    try:
        with open(target, "wb") as handle:
            while True:
                chunk = await file.read(UPLOAD_CHUNK_BYTES)
                if not chunk:
                    break
                digest.update(chunk)
                handle.write(chunk)
                size += len(chunk)
        if size <= 0:
            raise TeachingError("invalid", "上传的文件是空的")
        rel = teaching_paths.rel_path(target)
        await store.update_version(
            version_id,
            original_rel_path=rel,
            file_sha256=digest.hexdigest(),
            size_bytes=size,
            status="transcoding",
            progress=0,
            error="",
        )
        return await store.get_version(version_id)
    except Exception as exc:
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass
        await store.update_version(
            version_id, status="failed", error=str(exc)[:300], progress=0
        )
        if isinstance(exc, TeachingError):
            raise
        raise HTTPException(status_code=400, detail=f"上传失败：{exc}") from exc


async def _create_video_with_file(
    store: TeachingStore,
    file: UploadFile,
    *,
    dish_name: str,
    title: str,
    summary: str,
    station_slugs: List[str],
    tags: List[str],
    request: Request,
) -> Dict[str, Any]:
    _safe_suffix(file.filename or "")
    declared = getattr(file, "size", None)
    if declared is None:
        declared = int(request.headers.get("content-length") or 0)
    _precheck_disk(int(declared or 0))

    video = await store.create_video(
        dish_name=dish_name,
        title=title,
        summary=summary,
        station_slugs=station_slugs,
        tags=tags,
        created_by="admin",
    )
    version = await store.add_version(int(video["id"]))
    version = await _save_upload(store, int(video["id"]), file, version)
    _queue().enqueue(int(version["id"]))
    return {"video": await store.get_video(int(video["id"]), with_versions=True)}


@admin_router.post("/videos/upload")
async def admin_upload_video(
    request: Request,
    file: UploadFile = File(...),
    dish_name: str = Form(""),
    title: str = Form(""),
    summary: str = Form(""),
    station_slugs: str = Form(""),
    tags: str = Form(""),
    store: TeachingStore = Depends(_store),
):
    name = (title or "").strip() or Path(file.filename or "教学视频").stem
    try:
        return await _create_video_with_file(
            store,
            file,
            dish_name=dish_name,
            title=name,
            summary=summary,
            station_slugs=_split_list(station_slugs),
            tags=_split_list(tags),
            request=request,
        )
    except TeachingError as exc:
        raise _http_error(exc) from exc


@admin_router.post("/videos/batch")
async def admin_upload_batch(
    request: Request,
    files: List[UploadFile] = File(...),
    dish_name: str = Form(""),
    summary: str = Form(""),
    station_slugs: str = Form(""),
    tags: str = Form(""),
    store: TeachingStore = Depends(_store),
):
    """多选批量上传：一个文件 = 一条视频，标题取文件名；转码串行排队。"""
    if not files:
        raise HTTPException(status_code=400, detail="没有选择文件")
    if len(files) > 40:
        raise HTTPException(status_code=400, detail="一次最多上传 40 个文件")
    created = []
    for file in files:
        name = Path(file.filename or "教学视频").stem
        try:
            result = await _create_video_with_file(
                store,
                file,
                dish_name=dish_name,
                title=name,
                summary=summary,
                station_slugs=_split_list(station_slugs),
                tags=_split_list(tags),
                request=request,
            )
        except HTTPException as exc:
            created.append({"title": name, "error": exc.detail})
            continue
        created.append(
            {
                "title": name,
                "video_id": result["video"]["id"],
                "version_id": (result["video"].get("versions") or [{}])[0].get("id"),
            }
        )
    return {"created": created}


@admin_router.post("/videos/{video_id}/versions")
async def admin_add_version(
    video_id: int,
    request: Request,
    file: UploadFile = File(...),
    store: TeachingStore = Depends(_store),
):
    try:
        video = await store.get_video(video_id)
    except TeachingError as exc:
        raise _http_error(exc) from exc
    _safe_suffix(file.filename or "")
    declared = getattr(file, "size", None)
    if declared is None:
        declared = int(request.headers.get("content-length") or 0)
    _precheck_disk(int(declared or 0))
    version = await store.add_version(int(video["id"]))
    version = await _save_upload(store, int(video["id"]), file, version)
    _queue().enqueue(int(version["id"]))
    return {"version": version}


@admin_router.post("/versions/{version_id}/retry")
async def admin_retry_version(version_id: int, store: TeachingStore = Depends(_store)):
    try:
        version = await store.get_version(version_id)
    except TeachingError as exc:
        raise _http_error(exc) from exc
    if not version.get("original_rel_path"):
        raise HTTPException(status_code=409, detail="原片已经清理，只能重新上传")
    path = teaching_paths.resolve_rel(version["original_rel_path"])
    if path is None or not path.exists():
        raise HTTPException(status_code=409, detail="原片不在服务器上，请重新上传")
    if not teaching_transcode.ffmpeg_available():
        raise HTTPException(status_code=503, detail="服务器没装 ffmpeg，暂时不能转码")
    await store.update_version(version_id, status="transcoding", progress=0, error="")
    _queue().enqueue(int(version_id))
    return {"version": await store.get_version(version_id)}


@admin_router.post("/versions/{version_id}/promote")
async def admin_promote_version(version_id: int, store: TeachingStore = Depends(_store)):
    try:
        version = await store.get_version(version_id)
    except TeachingError as exc:
        raise _http_error(exc) from exc
    if version.get("status") != V_READY:
        raise HTTPException(status_code=409, detail="这个版本还没转好，不能切过去")
    await store.set_current_version(int(version["video_id"]), int(version_id))
    return {"video": await store.get_video(int(version["video_id"]), with_versions=True)}


@admin_router.delete("/versions/{version_id}/file")
async def admin_remove_version_file(version_id: int, store: TeachingStore = Depends(_store)):
    try:
        version = await store.get_version(version_id)
    except TeachingError as exc:
        raise _http_error(exc) from exc
    video = await store.get_video(int(version["video_id"]))
    if int(video.get("current_version_id") or 0) == int(version_id):
        raise HTTPException(status_code=409, detail="当前正在用的版本不能删文件，请先切到别的版本")
    directory = teaching_paths.version_dir(int(version["video_id"]), int(version_id))
    teaching_paths.remove_tree(directory)
    await store.update_version(
        version_id,
        status="file_removed",
        file_rel_path="",
        original_rel_path="",
        cover_rel_path="",
        size_bytes=0,
        progress=0,
    )
    return {"version": await store.get_version(version_id)}


@admin_router.get("/library")
async def admin_library(store: TeachingStore = Depends(_store)):
    data = await store.library_stats()
    data["root"] = str(teaching_paths.teaching_root())
    data["queue"] = _queue().status() if _queue_safe() else {"running": False}
    data["ffmpeg"] = teaching_transcode.ffmpeg_available()
    return data


def _queue_safe() -> bool:
    try:
        from main import teaching_queue

        return teaching_queue is not None
    except Exception:
        return False


@admin_router.get("/meta")
async def admin_meta(store: TeachingStore = Depends(_store)):
    return await store.meta_options()


# ── 管理面：导出视频库（spec §9）────────────────────────────────
# 冷备默认**不带**视频（ADR 0160：几十 GB 的媒体塞进 pg_dump 那份包里只会把冷备
# 撑爆），所以视频要另存到外置盘时走这里：tar 里只有 ready 版本成品 + 一份
# metadata.json（菜名 / 标题 / 岗位 / 标签 / 时长 / 原视频 id 与版本号），不含原片。
# 打包走 export_jobs（状态、TTL、并发、临时目录都在那里管），tar 是**边读边写**磁盘
# 文件，不把整库视频读进内存 —— 内存里放几十 GB 会直接把服务打挂。

def _export_job_http_error(exc: ExportJobError) -> HTTPException:
    if isinstance(exc, ExportJobBusy):
        return HTTPException(status_code=429, detail=str(exc))
    if isinstance(exc, ExportJobNotFound):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, ExportJobGone):
        return HTTPException(status_code=410, detail=str(exc))
    if isinstance(exc, (ExportJobNotReady, ExportJobFailed)):
        return HTTPException(status_code=409, detail=str(exc))
    return HTTPException(status_code=409, detail=str(exc) or "导出失败")


async def _build_library_export(handle: JobHandle, store: TeachingStore) -> JobResult:
    rows = await store.ready_versions_for_export()
    if not rows:
        raise ExportJobFailed("视频库里还没有可以导出的成品视频")
    root = teaching_paths.teaching_root().resolve()
    archive_path = Path(handle.workdir) / "teaching-videos.tar"
    total = len(rows)

    def _pack() -> Dict[str, Any]:
        # 每一次 src 解析都再校一次「仍在 teaching-videos 根内」：库里的相对路径
        # 理论上都是自己写的，但导出这种批量读盘的动作不该只有一层假设。
        entries: List[Dict[str, Any]] = []
        missing = 0
        with tarfile.open(archive_path, mode="w") as tar:
            for index, row in enumerate(rows, start=1):
                source = (
                    teaching_paths.resolve_rel(row["file_rel_path"])
                    if row["file_rel_path"]
                    else None
                )
                if source is not None:
                    try:
                        source.resolve().relative_to(root)
                    except (OSError, ValueError):
                        source = None
                if source is None or not source.is_file():
                    missing += 1
                else:
                    member = f"{row['video_id']}/{row['version_id']}/video.mp4"
                    tar.add(str(source), arcname=member, recursive=False)
                    entries.append(
                        {
                            "member": member,
                            "video_id": row["video_id"],
                            "version_id": row["version_id"],
                            "version_no": row["version_no"],
                            "dish_name": row["dish_name"],
                            "title": row["title"],
                            "summary": row["summary"],
                            "station_slugs": row["station_slugs"],
                            "tags": row["tags"],
                            "duration_ms": row["duration_ms"],
                            "size_bytes": row["size_bytes"],
                            "ready_at": str(row["ready_at"] or ""),
                        }
                    )
                handle.progress(done=index, total=total, stage="packing", unit="files")
            metadata = {
                "kind": "teaching_videos",
                "exported_at": str(date.today()),
                "count": len(entries),
                "missing": missing,
                "videos": entries,
            }
            payload = json.dumps(metadata, ensure_ascii=False, indent=2).encode("utf-8")
            info = tarfile.TarInfo("metadata.json")
            info.size = len(payload)
            tar.addfile(info, io.BytesIO(payload))
        return {"count": len(entries), "missing": missing}

    summary = await asyncio.to_thread(_pack)
    if not summary["count"]:
        raise ExportJobFailed("成品文件都不在服务器上（可能被清理过），请重新上传视频")
    stamp = date.today().strftime("%Y%m%d")
    return JobResult(
        artifact=archive_path,
        filename=f"教学视频-{stamp}.tar",
        extra={"count": summary["count"], "skipped": summary["missing"]},
    )


@admin_router.post("/export")
async def admin_start_export(store: TeachingStore = Depends(_store)):
    async def build(handle: JobHandle) -> JobResult:
        return await _build_library_export(handle, store)

    try:
        # max_running=1：同时只让一份视频库 tar 在写，多份并发只会抢磁盘。
        job_id = export_jobs.start(KIND_TEACHING_VIDEOS, build, max_running=1)
    except ExportJobError as exc:
        raise _export_job_http_error(exc) from exc
    return {"job_id": job_id, "state": "running"}


@admin_router.get("/export/{job_id}")
async def admin_read_export(job_id: str):
    try:
        snapshot = export_jobs.state(job_id)
    except ExportJobError as exc:
        raise _export_job_http_error(exc) from exc
    return {
        "state": snapshot["state"],
        "done": snapshot["done"],
        "total": snapshot["total"],
        "error": snapshot["error"],
        "count": snapshot.get("count"),
        "skipped": snapshot.get("skipped"),
        "bytes": snapshot.get("bytes"),
    }


@admin_router.get("/export/{job_id}/download")
async def admin_download_export(job_id: str):
    try:
        snapshot = export_jobs.state(job_id)
        path = export_jobs.path(job_id)
    except ExportJobError as exc:
        raise _export_job_http_error(exc) from exc
    filename = snapshot.get("filename") or "teaching-videos.tar"
    return FileResponse(
        path,
        media_type="application/x-tar",
        headers={
            # ASCII 名兜底老浏览器；filename* 让前端拿到中文文件名。
            "Content-Disposition": (
                'attachment; filename="teaching-videos.tar"; '
                f"filename*=UTF-8''{quote(filename)}"
            ),
        },
    )


# ── 管理面：数据记录 ────────────────────────────────────────────

@admin_router.get("/stats/summary")
async def stats_summary(
    start: str = "",
    end: str = "",
    store: TeachingStore = Depends(_store),
):
    start_day, end_day = _today_range(start, end)
    return await teaching_watch.summary(store, start=start_day, end=end_day)


@admin_router.get("/stats/videos")
async def stats_videos(
    start: str = "",
    end: str = "",
    store: TeachingStore = Depends(_store),
):
    start_day, end_day = _today_range(start, end)
    return {
        "items": await teaching_watch.by_video(store, start=start_day, end=end_day),
        "start": start_day.isoformat(),
        "end": end_day.isoformat(),
    }


@admin_router.get("/stats/people")
async def stats_people(
    start: str = "",
    end: str = "",
    store: TeachingStore = Depends(_store),
):
    start_day, end_day = _today_range(start, end)
    return {
        "items": await teaching_watch.by_people(store, start=start_day, end=end_day),
        "start": start_day.isoformat(),
        "end": end_day.isoformat(),
    }


@admin_router.get("/stats/video/{video_id}/heat")
async def stats_video_heat(
    video_id: int,
    start: str = "",
    end: str = "",
    store: TeachingStore = Depends(_store),
):
    start_day, end_day = _today_range(start, end)
    try:
        return await teaching_watch.video_heat(
            store, video_id=video_id, start=start_day, end=end_day
        )
    except TeachingError as exc:
        raise _http_error(exc) from exc


@admin_router.get("/stats/video/{video_id}/sessions")
async def stats_video_sessions(
    video_id: int,
    start: str = "",
    end: str = "",
    store: TeachingStore = Depends(_store),
):
    start_day, end_day = _today_range(start, end)
    return {
        "items": await teaching_watch.video_sessions(
            store, video_id=video_id, start=start_day, end=end_day
        ),
        "start": start_day.isoformat(),
        "end": end_day.isoformat(),
    }


@admin_router.get("/stats/person/{employee_id}")
async def stats_person(
    employee_id: int,
    start: str = "",
    end: str = "",
    store: TeachingStore = Depends(_store),
):
    start_day, end_day = _today_range(start, end)
    try:
        return await teaching_watch.person_detail(
            store, employee_id=employee_id, start=start_day, end=end_day
        )
    except TeachingError as exc:
        raise _http_error(exc) from exc


__all__ = ["router", "reader_router", "admin_router", "verify_admin_token"]
