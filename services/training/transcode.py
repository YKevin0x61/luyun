"""实操视频的串行转码队列（spec §10）。

一次只转一个，队列状态直接记在 training_practical_submissions.video_status 上，
不另建队列表。进程重启时把残留的 transcoding 置 failed，并给管理端一个重试入口。
转码器复用教学视频那套 ffmpeg 参数（长边 1280 / H.264 / CRF23 / AAC128k）。
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from services.teaching.transcode import (
    _probe,
    _run_ffmpeg,
    _scale_filter,
    ffmpeg_available,
)

from . import paths
from .common import StoreBase

TRANSCODE_TIMEOUT_SECONDS = 60 * 60
IDLE_WAIT_SECONDS = 5 * 60
ORIGINAL_KEEP_DAYS = 7

logger = logging.getLogger(__name__)


class TrainingTranscodeQueue(StoreBase):
    def __init__(self, db_provider: Callable[[], Any]) -> None:
        self._db_provider = db_provider
        self._queue: "asyncio.Queue[int]" = asyncio.Queue()
        self._task: Optional[asyncio.Task] = None
        self._running = False
        self._current: Optional[int] = None
        self._wake = asyncio.Event()
        self.last_error = ""

    def _store(self) -> StoreBase:
        return StoreBase(self._db_provider())

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._running = True
        self._task = asyncio.create_task(self._worker(), name="training-transcode")

    async def stop(self) -> None:
        self._running = False
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    @property
    def task_handle(self) -> Optional[asyncio.Task]:
        return self._task

    @property
    def task(self) -> Optional[asyncio.Task]:
        return self._task

    def enqueue(self, submission_id: int) -> None:
        self._queue.put_nowait(int(submission_id))
        self._wake.set()

    def status(self) -> Dict[str, Any]:
        return {
            "running": self._running,
            "queued": self._queue.qsize(),
            "current": self._current,
            "ffmpeg": ffmpeg_available(),
            "last_error": self.last_error,
        }

    async def _worker(self) -> None:
        while self._running:
            try:
                submission_id = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                self._wake.clear()
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=IDLE_WAIT_SECONDS)
                except asyncio.TimeoutError:
                    pass
                continue
            self._current = int(submission_id)
            try:
                await self.process(int(submission_id))
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self.last_error = f"实操视频 {submission_id}: {exc}"
                logger.warning("培训实操视频转码失败（submission %s）: %s", submission_id, exc)
            finally:
                self._current = None
                self._queue.task_done()

    async def process(self, submission_id: int) -> None:
        store = self._store()
        row = await store._one(
            "SELECT * FROM training_practical_submissions WHERE id = ?",
            (int(submission_id),),
        )
        if not row:
            return
        if row.get("video_status") not in ("transcoding", "uploading"):
            return
        original = paths.resolve_rel(row.get("video_rel_path") or "")
        if original is None or not original.exists():
            await self._fail(store, submission_id, "原片不在服务器上，请重新上传")
            return

        directory = paths.practical_dir(submission_id)
        target = directory / paths.VIDEO_FILE_NAME
        partial = directory / (paths.VIDEO_FILE_NAME + ".part")
        poster = directory / paths.POSTER_FILE_NAME
        try:
            info = await _probe(original)

            async def progress(pct: int) -> None:
                await store._write(
                    "UPDATE training_practical_submissions "
                    "SET video_status = 'transcoding', updated_at = NOW() WHERE id = ?",
                    (int(submission_id),),
                )

            await _run_ffmpeg(
                [
                    "-y", "-hide_banner", "-nostats",
                    "-i", str(original),
                    "-vf", _scale_filter(int(info["width"]), int(info["height"])),
                    "-c:v", "libx264",
                    "-preset", "veryfast",
                    "-crf", "23",
                    "-profile:v", "high",
                    "-c:a", "aac",
                    "-b:a", "128k",
                    "-movflags", "+faststart",
                    "-progress", "pipe:1",
                    str(partial),
                ],
                duration_ms=int(info["duration_ms"]),
                on_progress=progress,
            )
            if not partial.exists() or partial.stat().st_size == 0:
                raise RuntimeError("转码没有产出文件")
            partial.replace(target)
            await self._poster(original, poster, int(info["duration_ms"]))
            await store._write(
                """
                UPDATE training_practical_submissions
                   SET video_rel_path = ?,
                       video_poster_rel_path = ?,
                       video_status = 'ready',
                       video_error = '',
                       updated_at = NOW()
                 WHERE id = ?
                """,
                (
                    paths.rel_path(target),
                    paths.rel_path(poster) if poster.exists() else "",
                    int(submission_id),
                ),
            )
        except Exception as exc:
            try:
                partial.unlink(missing_ok=True)
            except OSError:
                pass
            await self._fail(store, submission_id, str(exc))
            raise

    async def _poster(self, original: Path, poster: Path, duration_ms: int) -> None:
        try:
            seek_ms = max(0, int(duration_ms * 0.1) - 200)
            await _run_ffmpeg(
                [
                    "-y", "-hide_banner", "-loglevel", "error",
                    "-ss", f"{seek_ms / 1000:.3f}",
                    "-i", str(original),
                    "-frames:v", "1",
                    "-vf", "scale='min(1280,iw)':-2",
                    "-q:v", "3",
                    str(poster),
                ],
                duration_ms=duration_ms,
            )
        except Exception:
            pass

    async def _fail(self, store: StoreBase, submission_id: int, message: str) -> None:
        try:
            await store._write(
                "UPDATE training_practical_submissions "
                "SET video_status = 'failed', video_error = ?, updated_at = NOW() WHERE id = ?",
                (str(message)[:300], int(submission_id)),
            )
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"实操视频 {submission_id} 失败状态没写进去：{exc}"


async def recover_stale(store: StoreBase) -> int:
    result = await store._conn.execute(
        "UPDATE training_practical_submissions "
        "SET video_status = 'failed', video_error = '服务重启时转码中断，请重试', updated_at = NOW() "
        "WHERE video_status = 'transcoding' RETURNING id"
    )
    rows = await result.fetchall()
    await store._conn.commit()
    stale = await store._conn.execute(
        "UPDATE training_practical_submissions "
        "SET video_status = 'failed', video_error = '上传没有完成，请重试', updated_at = NOW() "
        "WHERE video_status = 'uploading' AND created_at < NOW() - INTERVAL '1 day' RETURNING id"
    )
    stale_rows = await stale.fetchall()
    await store._conn.commit()
    return len(rows or []) + len(stale_rows or [])


__all__ = ["TrainingTranscodeQueue", "recover_stale", "ffmpeg_available"]
