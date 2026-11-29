"""培训媒体：课程封面、图文插图、实操照片/视频（spec §10）。

所有入口都先校验文件类型与大小，再落盘；数据库只存相对路径。图片统一转成
JPEG（长边压到目标尺寸），视频交给培训自己的串行转码队列。ffmpeg 缺失时上传
视频直接 503，而不是收下之后在队列里失败 —— 门店看到的是「先装 ffmpeg」。
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import uuid
from pathlib import Path
from typing import List, Optional

from fastapi import HTTPException, UploadFile
from PIL import Image, ImageOps

from services.teaching.transcode import ffmpeg_available

from . import paths
from .common import TrainingError, clean_text

MAX_IMAGE_BYTES = 25 * 1024 * 1024
MAX_VIDEO_BYTES = 2 * 1024 * 1024 * 1024
PRACTICAL_VIDEO_MAX_SECONDS = 10 * 60
COURSE_COVER_LONG_SIDE = 1600
RICHTEXT_LONG_SIDE = 1600
PRACTICAL_PHOTO_LONG_SIDE = 1920
ALLOWED_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".heic"}
ALLOWED_VIDEO_EXTENSIONS = {
    ".mp4", ".m4v", ".mov", ".webm", ".mkv", ".avi", ".mpg", ".mpeg", ".3gp",
}


def _suffix(name: str) -> str:
    return Path(name or "").suffix.lower()


def _check_image_name(name: str) -> None:
    if _suffix(name) not in ALLOWED_IMAGE_EXTENSIONS:
        raise HTTPException(status_code=400, detail="只收图片（jpg / png / webp）")


def _check_video_name(name: str) -> None:
    if _suffix(name) not in ALLOWED_VIDEO_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail="只收视频文件（mp4 / mov / m4v / webm / mkv / avi）",
        )


async def _read_upload(file: UploadFile, *, limit: int) -> bytes:
    data = await file.read()
    if not data:
        raise TrainingError("invalid", "上传的文件是空的")
    if len(data) > limit:
        raise TrainingError("invalid", "文件太大，请压缩后再上传")
    return data


def _encode_jpeg(data: bytes, target: Path, long_side: int) -> None:
    try:
        image = Image.open(io.BytesIO(data))
        image = ImageOps.exif_transpose(image)
    except Exception as exc:  # noqa: BLE001 —— Pillow 的异常类型很杂
        raise TrainingError("invalid", "这张图片读不出来，请换一张") from exc
    image = image.convert("RGB")
    image.thumbnail((long_side, long_side), Image.LANCZOS)
    target.parent.mkdir(parents=True, exist_ok=True)
    image.save(target, "JPEG", quality=85, optimize=True)


async def save_course_cover(file: UploadFile, course_id: int) -> str:
    _check_image_name(file.filename or "")
    data = await _read_upload(file, limit=MAX_IMAGE_BYTES)
    target = paths.cover_dir(course_id) / paths.COVER_FILE_NAME
    await asyncio.to_thread(_encode_jpeg, data, target, COURSE_COVER_LONG_SIDE)
    return paths.rel_path(target)


async def save_richtext_image(file: UploadFile, version_id: int) -> dict:
    _check_image_name(file.filename or "")
    data = await _read_upload(file, limit=MAX_IMAGE_BYTES)
    name = uuid.uuid4().hex + ".jpg"
    target = paths.richtext_dir(version_id) / name
    await asyncio.to_thread(_encode_jpeg, data, target, RICHTEXT_LONG_SIDE)
    return {"rel_path": paths.rel_path(target), "url": f"/api/training/richtext/{version_id}/{name}"}


async def save_photos(files: List[UploadFile], submission_id: int) -> List[str]:
    if not files:
        return []
    if len(files) > 6:
        raise TrainingError("invalid", "最多 6 张照片")
    out: List[str] = []
    directory = paths.practical_dir(submission_id)
    for index, file in enumerate(files, start=1):
        _check_image_name(file.filename or "")
        data = await _read_upload(file, limit=MAX_IMAGE_BYTES)
        target = directory / f"photo-{index}.jpg"
        await asyncio.to_thread(_encode_jpeg, data, target, PRACTICAL_PHOTO_LONG_SIDE)
        out.append(paths.rel_path(target))
    return out


async def save_practical_video(file: UploadFile, submission_id: int) -> dict:
    _check_video_name(file.filename or "")
    if not ffmpeg_available():
        raise TrainingError("ffmpeg_missing", "服务器没装 ffmpeg，暂时不能上传实操视频")
    declared = getattr(file, "size", None) or 0
    if declared and not paths.check_disk_room(int(declared)):
        raise TrainingError("disk_full", "磁盘剩余空间不足，请先清理再上传")
    target = paths.practical_dir(submission_id) / paths.ORIGINAL_FILE_NAME
    target.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    size = 0
    with open(target, "wb") as handle:
        while True:
            chunk = await file.read(4 * 1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            if size > MAX_VIDEO_BYTES:
                handle.close()
                target.unlink(missing_ok=True)
                raise TrainingError("invalid", "视频太大，请压缩后再上传")
            digest.update(chunk)
            handle.write(chunk)
    if not size:
        target.unlink(missing_ok=True)
        raise TrainingError("invalid", "上传的视频是空的")

    from services.teaching import transcode as teaching_transcode

    try:
        info = await teaching_transcode._probe(target)
    except Exception as exc:  # noqa: BLE001
        target.unlink(missing_ok=True)
        raise TrainingError("invalid", f"读不出视频时长：{exc}") from exc
    duration_ms = int(info.get("duration_ms") or 0)
    if duration_ms > PRACTICAL_VIDEO_MAX_SECONDS * 1000:
        target.unlink(missing_ok=True)
        raise TrainingError("invalid", "实操视频不能超过 10 分钟")
    return {
        "rel_path": paths.rel_path(target),
        "duration_ms": duration_ms,
        "size_bytes": size,
        "sha256": digest.hexdigest(),
    }


def photo_urls(rows: List[str], submission_id: int) -> List[str]:
    out = []
    for index in range(1, len(rows) + 1):
        out.append(f"/api/training/practical/{submission_id}/photo/{index}")
    return out


def remove_submission_dir(submission_id: int) -> None:
    paths.remove_tree(paths.practical_dir(submission_id))


def text_note(value: object, *, limit: int = 500) -> str:
    return clean_text(value, limit=limit)


__all__ = [
    "MAX_IMAGE_BYTES",
    "MAX_VIDEO_BYTES",
    "PRACTICAL_VIDEO_MAX_SECONDS",
    "save_course_cover",
    "save_richtext_image",
    "save_photos",
    "save_practical_video",
    "photo_urls",
    "remove_submission_dir",
    "text_note",
]
