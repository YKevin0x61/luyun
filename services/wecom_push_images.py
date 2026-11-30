#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Store and prepare the picture attached to a "custom message" push job.

Two jobs, both deliberately small:

* :class:`PushImageStore` — drop an uploaded picture on disk under
  ``DATABASE_DIR/wecom-push-images/``, keyed by a uuid4 hex id. The job only
  ever stores that id, never bytes: ``params_json`` lands in the job row and in
  every outbox row, and a 2 MB base64 blob has no business in either.
* :func:`fit_push_image` — decode, orient, flatten and re-encode to a JPEG that
  fits WeCom's 2 MB image limit, shrinking the long edge and stepping quality
  down before giving up. Same ladder idea as the hygiene before/after collage.

Filenames are always ``<32 hex>.jpg`` and ids are validated before they touch
the filesystem, so a crafted id cannot walk out of the store root.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import time
import uuid
from pathlib import Path
from typing import Any, Iterable, Optional

from PIL import Image, ImageOps, UnidentifiedImageError

from services.hygiene.images import MAX_DECODE_PIXELS
from services.wecom_outbox import RenderedDelivery

#: 单张图上传上限（压缩前）。手机原图一般 2–8MB，给到 10MB 足够；再大就别走群消息。
MAX_UPLOAD_BYTES = 10 * 1024 * 1024

#: 企微图片消息上限（base64 之前的原始字节），与 ``wecom_push_service`` 同源。
MAX_PUSH_IMAGE_BYTES = 2 * 1024 * 1024

#: 压缩时依次尝试的长边。先缩尺寸再降质量：同样的字节预算下，缩图比糊图体面。
_MAX_EDGES = (1600, 1200, 900, 640)

#: 每一档长边依次尝试的 JPEG 质量。
_QUALITY_LADDER = (85, 70, 55)

#: 上传了却没被任何任务引用的图（换图、选完没保存）由调度循环回收。
#: 一周远长于「选了图还在编辑」的窗口，也长于一次性任务发完后的排查期。
PUSH_IMAGE_ORPHAN_MIN_AGE_SECONDS = 7 * 24 * 60 * 60

_IMAGE_ID_LENGTH = 32
_IMAGE_SUFFIX = ".jpg"


class PushImageError(ValueError):
    """The uploaded bytes cannot be turned into a sendable JPEG."""


def _looks_like_image_id(value: str) -> bool:
    return len(value) == _IMAGE_ID_LENGTH and all(
        char in "0123456789abcdef" for char in value
    )


def _flatten_to_rgb(image: Image.Image) -> Image.Image:
    """把带透明度的图贴到白底上 —— 直接 convert("RGB") 会让透明区域变黑。"""
    if image.mode == "RGBA" or (image.mode == "P" and "transparency" in image.info):
        rgba = image.convert("RGBA")
        canvas = Image.new("RGB", rgba.size, "white")
        canvas.paste(rgba, mask=rgba.getchannel("A"))
        return canvas
    if image.mode == "LA":
        rgba = image.convert("RGBA")
        canvas = Image.new("RGB", rgba.size, "white")
        canvas.paste(rgba, mask=rgba.getchannel("A"))
        return canvas
    if image.mode != "RGB":
        return image.convert("RGB")
    return image


def _shrink(image: Image.Image, max_edge: int) -> Image.Image:
    longest = max(image.width, image.height)
    if longest <= max_edge:
        return image
    scale = max_edge / float(longest)
    size = (max(1, round(image.width * scale)), max(1, round(image.height * scale)))
    return image.resize(size, Image.LANCZOS)


def fit_push_image(data: bytes, *, max_bytes: int = MAX_PUSH_IMAGE_BYTES) -> bytes:
    """Return JPEG bytes no larger than ``max_bytes``, or raise ``PushImageError``."""
    if not data:
        raise PushImageError("图片是空的")
    try:
        with Image.open(io.BytesIO(data)) as source:
            if source.width * source.height > MAX_DECODE_PIXELS:
                raise PushImageError("这张图的像素太多，换一张小一点的")
            source.load()
            oriented = ImageOps.exif_transpose(source)
            frame = _flatten_to_rgb(oriented)
    except PushImageError:
        raise
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise PushImageError("这张图打不开，换一张试试") from exc

    for edge in _MAX_EDGES:
        candidate = _shrink(frame, edge)
        for quality in _QUALITY_LADDER:
            buffer = io.BytesIO()
            candidate.save(buffer, format="JPEG", quality=quality, optimize=True)
            encoded = buffer.getvalue()
            if len(encoded) <= max_bytes:
                return encoded
    raise PushImageError("这张图压到 2MB 以内还是发不出去，换一张小一点的")


class PushImageStore:
    """Bounded on-disk store for the pictures attached to push jobs."""

    def __init__(self, root: Path | str):
        self._root = Path(root)

    @property
    def root(self) -> Path:
        return self._root

    def path_for(self, image_id: str) -> Path:
        if not _looks_like_image_id(image_id):
            raise PushImageError("图片引用不合法")
        return self._root / f"{image_id}{_IMAGE_SUFFIX}"

    def put(self, data: bytes) -> str:
        """Persist ``data`` (already fitted by :func:`fit_push_image`) and return its id."""
        image_id = uuid.uuid4().hex
        target = self.path_for(image_id)
        self._root.mkdir(parents=True, exist_ok=True)
        temp = target.with_suffix(target.suffix + ".tmp")
        with open(temp, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, target)
        return image_id

    def get(self, image_id: str) -> bytes:
        return self.path_for(image_id).read_bytes()

    def exists(self, image_id: str) -> bool:
        try:
            return self.path_for(image_id).is_file()
        except PushImageError:
            return False

    def delete(self, image_id: str) -> bool:
        try:
            target = self.path_for(image_id)
        except PushImageError:
            return False
        try:
            target.unlink()
        except FileNotFoundError:
            return False
        return True

    def list_ids(self) -> list[str]:
        """Ids present on disk; anything that is not ours is ignored."""
        if not self._root.is_dir():
            return []
        found = []
        for path in self._root.iterdir():
            if path.suffix == _IMAGE_SUFFIX and _looks_like_image_id(path.stem):
                found.append(path.stem)
        return sorted(found)

    def delete_unreferenced(
        self, referenced: Iterable[str], *, min_age_seconds: int
    ) -> int:
        """Delete files outside the referenced set that are older than the cutoff.

        Age is measured on mtime and the cutoff is mandatory: a job is saved
        after its picture is uploaded, so a freshly uploaded file is briefly
        unreferenced. Sweeping only old files leaves that window alone.
        """
        keep = set(referenced)
        if not self._root.is_dir():
            return 0
        cutoff = time.time() - max(0, int(min_age_seconds))
        removed = 0
        for image_id in self.list_ids():
            if image_id in keep:
                continue
            try:
                target = self.path_for(image_id)
                if target.stat().st_mtime > cutoff:
                    continue
                target.unlink()
            except (OSError, PushImageError):
                continue
            removed += 1
        return removed


_store: Optional[PushImageStore] = None


def push_image_store() -> PushImageStore:
    """Process-wide store under ``DATABASE_DIR``; built lazily so tests can move it."""
    global _store
    if _store is None:
        from config import settings

        _store = PushImageStore(Path(settings.DATABASE_DIR) / "wecom-push-images")
    return _store


def reset_push_image_store() -> None:
    """Drop the cached store (tests only)."""
    global _store
    _store = None


def referenced_image_ids(jobs: Iterable[Any]) -> set[str]:
    """Image ids still referenced by a saved job (enabled or not)."""
    referenced: set[str] = set()
    for job in jobs:
        raw = job.get("params_json") if isinstance(job, dict) else None
        if not raw:
            continue
        try:
            params = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if not isinstance(params, dict):
            continue
        image_id = str(params.get("image_id") or "").strip()
        if image_id:
            referenced.add(image_id)
    return referenced


async def sweep_push_image_orphans(
    db: Any, *, min_age_seconds: int = PUSH_IMAGE_ORPHAN_MIN_AGE_SECONDS
) -> int:
    """回收没有被任何任务引用的图片，返回删掉的张数。

    任务被删 / 换了图之后，旧图就没有任何行指向它了；不回收的话每传一次图就多
    一张 2MB 的文件，磁盘只涨不减。wecom_jobs_all 含停用任务 —— 停用只是不发，
    任务还在，它的图不能删。
    """
    jobs = await db.wecom_jobs_all(include_disabled=True)
    referenced = referenced_image_ids(jobs or [])
    return await asyncio.to_thread(
        push_image_store().delete_unreferenced,
        referenced,
        min_age_seconds=min_age_seconds,
    )


async def render_custom_message(row, params) -> RenderedDelivery:
    """Renderer for :data:`services.wecom_push_topics.TOPIC_CUSTOM_MESSAGE`.

    Reads the picture bytes at send time, so re-uploading under a new id is the
    only way to change a job's picture (ids are never edited). A missing file is
    a hard render error: retrying will not bring it back, and the outbox already
    fails such rows fast instead of burning the retry budget.
    """
    text = str(params.get("text") or "").strip()
    image_id = str(params.get("image_id") or "").strip()
    image_bytes: Optional[bytes] = None
    if image_id:
        try:
            image_bytes = push_image_store().get(image_id)
        except PushImageError as exc:
            raise ValueError(str(exc)) from exc
        except FileNotFoundError as exc:
            raise ValueError("这张图已经不在了，请重新上传") from exc
    if not text and image_bytes is None:
        raise ValueError("文字和图片至少填一样")
    return RenderedDelivery(text=text, image_bytes=image_bytes)
