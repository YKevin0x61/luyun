"""串行转码队列（ADR 0160）。

上传进来的原片（可能是 iPhone 的 .mov / HEVC）统一转成 **720p 级别的 H.264 mp4**：

    ffmpeg -i original.bin -vf scale=min(1280\,iw):-2,format=yuv420p \
           -c:v libx264 -preset veryfast -crf 23 -movflags +faststart \
           -c:a aac -b:a 128k video.mp4

封面从原片 10% 处抽一帧（片头通常是黑场或有字卡，太靠前不好认）。

**一次只转一个**：转码吃满一个核，后台还有抓单、卫生提醒、企微推送在跑，并发转码
会让工控机卡顿。队列状态不另建表，就记在 `teaching_video_versions` 上
（uploading → transcoding → ready / failed），进程重启时把残留的 transcoding 置
failed 并给重试入口 —— 比维护两个状态源可靠。

原片在转码成功后**保留 7 天**再删（`original_purge_at`），留着是为了「员工说这段看不清」
时能回原片重切，不是为了长期存 —— 冷备默认不收视频（ADR 0160）。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import shutil
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from . import paths as teaching_paths
from .store import (
    TeachingStore,
    V_FAILED,
    V_READY,
    V_TRANSCODING,
    V_UPLOADING,
)

MAX_LONG_SIDE = 1280
CRF = "23"
PRESET = "veryfast"
AUDIO_BITRATE = "128k"
COVER_AT_RATIO = 0.1
ORIGINAL_KEEP_DAYS = 7
TRANSCODE_TIMEOUT_SECONDS = 60 * 60
ERROR_MAX_LEN = 300
# 空闲多久醒一次去清过期原片；有活时由 enqueue 的 Event 立刻叫醒，不受它影响。
IDLE_WAIT_SECONDS = 5 * 60
PURGE_INTERVAL_SECONDS = 6 * 60 * 60

logger = logging.getLogger(__name__)

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")


def ffmpeg_available() -> bool:
    return bool(FFMPEG and FFPROBE)


def _tail(text: str, limit: int = ERROR_MAX_LEN) -> str:
    clean = " ".join((text or "").split())
    return clean[-limit:]


async def _probe(path: Path) -> Dict[str, Any]:
    """读时长与画面尺寸；失败抛 RuntimeError（带 ffprobe 的最后一句话）。"""
    assert FFPROBE, "ffprobe 不可用"
    proc = await asyncio.create_subprocess_exec(
        FFPROBE,
        "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=width,height:format=duration",
        "-of", "default=noprint_wrappers=1",
        str(path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate()
    text = (out or b"").decode("utf-8", "replace")
    if proc.returncode != 0:
        raise RuntimeError("ffprobe 读不了这个文件：" + _tail((err or b"").decode("utf-8", "replace")))
    info: Dict[str, Any] = {"duration_ms": 0, "width": 0, "height": 0}
    for line in text.splitlines():
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if key == "duration":
            try:
                info["duration_ms"] = int(float(value) * 1000)
            except ValueError:
                pass
        elif key in ("width", "height"):
            try:
                info[key] = int(value)
            except ValueError:
                pass
    if not info["duration_ms"]:
        raise RuntimeError("这个文件没有可读的时长，可能不是视频")
    return info


def _scale_filter(width: int, height: int) -> str:
    """长边压到 1280 以内，短边按比例（-2 保证是偶数，H.264 要求）。"""
    if width and height and max(width, height) > MAX_LONG_SIDE:
        if width >= height:
            return f"scale=min({MAX_LONG_SIDE}\\,iw):-2,format=yuv420p"
        return f"scale=-2:min({MAX_LONG_SIDE}\\,ih),format=yuv420p"
    return "scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p"


def build_video_args(
    original: Path,
    target: Path,
    width: int,
    height: int,
) -> List[str]:
    """教学视频与培训实操视频共用的转码参数。

    输出文件以 `.part` 结尾（转完再改名为 video.mp4），ffmpeg 无法从扩展名
    推断容器格式，所以必须显式 `-f mp4`，否则会报 “Unable to choose an
    output format”。
    """
    return [
        "-y", "-hide_banner", "-nostats",
        "-i", str(original),
        "-vf", _scale_filter(width, height),
        "-c:v", "libx264",
        "-preset", PRESET,
        "-crf", CRF,
        "-profile:v", "high",
        "-c:a", "aac",
        "-b:a", AUDIO_BITRATE,
        "-movflags", "+faststart",
        "-progress", "pipe:1",
        "-f", "mp4",
        str(target),
    ]


async def _run_ffmpeg(
    args: List[str],
    *,
    duration_ms: int,
    on_progress: Optional[Callable[[int], Any]] = None,
) -> None:
    assert FFMPEG, "ffmpeg 不可用"
    proc = await asyncio.create_subprocess_exec(
        FFMPEG,
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stderr_chunks: List[bytes] = []

    async def pump_stderr() -> None:
        assert proc.stderr is not None
        while True:
            chunk = await proc.stderr.read(4096)
            if not chunk:
                break
            stderr_chunks.append(chunk)
            if sum(len(item) for item in stderr_chunks) > 65536:
                stderr_chunks.pop(0)

    async def pump_progress() -> None:
        assert proc.stdout is not None
        last = -1
        while True:
            line = await proc.stdout.readline()
            if not line:
                break
            text = line.decode("utf-8", "replace").strip()
            if text.startswith("out_time_ms=") and duration_ms > 0 and on_progress:
                try:
                    out_ms = int(text.split("=", 1)[1]) // 1000
                except ValueError:
                    continue
                pct = max(0, min(99, int(out_ms * 100 / max(1, duration_ms))))
                if pct >= last + 5:
                    last = pct
                    result = on_progress(pct)
                    if inspect.isawaitable(result):
                        await result

    pumps = asyncio.gather(pump_stderr(), pump_progress(), return_exceptions=True)
    try:
        await asyncio.wait_for(proc.wait(), timeout=TRANSCODE_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        await pumps
        raise RuntimeError("转码超时（超过 1 小时），请重试或换个小一点的文件")
    await pumps
    if proc.returncode != 0:
        message = (b"".join(stderr_chunks)).decode("utf-8", "replace")
        raise RuntimeError("ffmpeg 转码失败：" + _tail(message))


class TranscodeQueue:
    """单消费者队列。`db_provider()` 每次取当前运行时的 DatabaseManager。"""

    def __init__(self, db_provider: Callable[[], Any]) -> None:
        self._db_provider = db_provider
        self._queue: "asyncio.Queue[int]" = asyncio.Queue()
        self._task: Optional[asyncio.Task] = None
        self._running = False
        self._current: Optional[int] = None
        self._wake = asyncio.Event()
        self._last_purge = 0.0
        self.last_error = ""

    # ── 生命周期 ─────────────────────────────────────────────────
    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._running = True
        self._task = asyncio.create_task(self._worker(), name="teaching-transcode")

    async def stop(self) -> None:
        self._running = False
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    @property
    def task(self) -> Optional[asyncio.Task]:
        """worker task 的只读句柄（main.py 拿它记账常驻 task）。"""
        return self._task

    def enqueue(self, version_id: int) -> None:
        self._queue.put_nowait(int(version_id))
        self._wake.set()

    def status(self) -> Dict[str, Any]:
        return {
            "running": self._running,
            "queued": self._queue.qsize(),
            "current": self._current,
            "ffmpeg": ffmpeg_available(),
            "last_error": self.last_error,
        }

    # ── 主循环 ───────────────────────────────────────────────────
    async def _worker(self) -> None:
        while self._running:
            await self._purge_if_due()
            try:
                version_id = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                # 不用 wait_for(queue.get())：3.11 及以前的 wait_for 超时和入队撞上时
                # 会把刚取到的元素丢掉。Event 只当门铃，丢了也没事。
                self._wake.clear()
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=IDLE_WAIT_SECONDS)
                except asyncio.TimeoutError:
                    pass
                continue
            self._current = int(version_id)
            try:
                await self.process(int(version_id))
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # 队列不能因为一条坏视频停掉
                self.last_error = f"版本 {version_id}: {exc}"
                logger.warning("教学视频转码失败（版本 %s）: %s", version_id, exc)
            finally:
                self._current = None
                self._queue.task_done()

    async def _purge_if_due(self) -> None:
        """顺手清过期的原片（6 小时一次）；失败只记日志，不影响转码。"""
        now = asyncio.get_running_loop().time()
        if now - self._last_purge < PURGE_INTERVAL_SECONDS:
            return
        self._last_purge = now
        try:
            removed = await purge_expired_originals(self._store())
            if removed:
                logger.info("🧹 教学视频：清掉 %d 份过期原片", removed)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 —— 清理失败不该让转码队列停下
            logger.warning("清理教学视频过期原片失败: %s", exc)

    def _store(self) -> TeachingStore:
        return TeachingStore(self._db_provider())

    async def process(self, version_id: int) -> None:
        store = self._store()
        version = await store.get_version(version_id)
        if version.get("status") in (V_READY, "file_removed"):
            return
        original = teaching_paths.resolve_rel(version.get("original_rel_path") or "")
        if original is None or not original.exists():
            await self._fail(store, version_id, "原片不在服务器上，请重新上传")
            return

        await store.update_version(version_id, status=V_TRANSCODING, progress=1, error="")
        directory = teaching_paths.version_dir(
            int(version["video_id"]), int(version_id)
        )
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / teaching_paths.VIDEO_FILE_NAME
        partial = directory / (teaching_paths.VIDEO_FILE_NAME + ".part")

        try:
            info = await _probe(original)
            duration_ms = int(info["duration_ms"])

            async def progress(pct: int) -> None:
                await store.update_version(version_id, progress=pct)

            await _run_ffmpeg(
                build_video_args(
                    original, partial, int(info["width"]), int(info["height"])
                ),
                duration_ms=duration_ms,
                on_progress=progress,
            )
            if not partial.exists() or partial.stat().st_size == 0:
                raise RuntimeError("转码没有产出文件")
            partial.replace(target)

            cover = directory / teaching_paths.COVER_FILE_NAME
            await self._make_cover(original, cover, duration_ms)
            cover_rel = teaching_paths.rel_path(cover) if cover.exists() else ""

            out_info = await _probe(target)
            await store.update_version(
                version_id,
                status=V_READY,
                progress=100,
                file_rel_path=teaching_paths.rel_path(target),
                cover_rel_path=cover_rel,
                duration_ms=int(out_info["duration_ms"] or duration_ms),
                size_bytes=int(target.stat().st_size),
                ready_at=None,
                error="",
                original_purge_at=None,
            )
            # ready_at / original_purge_at 用库里的 NOW()，避免本机时钟与库时钟不一致
            await store._write(
                """
                UPDATE teaching_video_versions
                   SET ready_at = NOW(),
                       original_purge_at = NOW() + INTERVAL '7 days'
                 WHERE id = ?
                """,
                (int(version_id),),
            )
            await self._promote_if_newest(store, version_id)
        except Exception as exc:
            try:
                partial.unlink(missing_ok=True)
            except OSError:
                pass
            await self._fail(store, version_id, str(exc))
            raise

    async def _make_cover(self, original: Path, cover: Path, duration_ms: int) -> None:
        """抽封面失败不致命：列表会用占位图，别为一张图把整条视频打成失败。"""
        try:
            seek_ms = max(0, int(duration_ms * COVER_AT_RATIO) - 200)
            await _run_ffmpeg(
                [
                    "-y", "-hide_banner", "-loglevel", "error",
                    "-ss", f"{seek_ms / 1000:.3f}",
                    "-i", str(original),
                    "-frames:v", "1",
                    "-vf", f"scale='min({MAX_LONG_SIDE},iw)':-2",
                    "-q:v", "3",
                    str(cover),
                ],
                duration_ms=duration_ms,
            )
        except Exception:
            pass

    async def _promote_if_newest(self, store: TeachingStore, version_id: int) -> None:
        """新版本转好了就自动上位；老版本补传的不动当前版本。"""
        version = await store.get_version(version_id)
        latest = await store._one(
            "SELECT MAX(version_no) AS n FROM teaching_video_versions WHERE video_id = ?",
            (int(version["video_id"]),),
        )
        if int(latest.get("n") or 0) == int(version["version_no"]):
            await store.set_current_version(int(version["video_id"]), version_id)

    async def _fail(self, store: TeachingStore, version_id: int, message: str) -> None:
        try:
            await store.update_version(
                version_id, status=V_FAILED, error=_tail(message), progress=0
            )
        except Exception as exc:
            self.last_error = f"版本 {version_id} 失败状态也没写进去：{exc}"


# ── 启动自愈与清理 ───────────────────────────────────────────────

async def recover_stale(store: TeachingStore) -> int:
    """进程重启时把卡在中间态的版本置失败，避免页面一直「转码中」。"""
    interrupted = await store._conn.execute(
        """
        UPDATE teaching_video_versions
           SET status = ?, error = ?, progress = 0
         WHERE status = ?
        RETURNING id
        """,
        (V_FAILED, "服务重启时转码中断，请重试", V_TRANSCODING),
    )
    interrupted_rows = await interrupted.fetchall()
    await store._conn.commit()
    stale_uploads = await store._conn.execute(
        """
        UPDATE teaching_video_versions
           SET status = ?, error = ?, progress = 0
         WHERE status = ?
           AND created_at < NOW() - INTERVAL '1 day'
        RETURNING id
        """,
        (V_FAILED, "上传没有完成，请重新上传", V_UPLOADING),
    )
    stale_rows = await stale_uploads.fetchall()
    await store._conn.commit()
    return len(interrupted_rows or []) + len(stale_rows or [])


async def purge_expired_originals(store: TeachingStore) -> int:
    """删掉过了 7 天的原片；行里只清路径，版本本身留着。"""
    rows = await store._all(
        """
        SELECT id, original_rel_path FROM teaching_video_versions
         WHERE original_rel_path <> ''
           AND original_purge_at IS NOT NULL
           AND original_purge_at <= NOW()
        """
    )
    removed = 0
    for row in rows:
        path = teaching_paths.resolve_rel(row.get("original_rel_path") or "")
        if path is not None:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                continue
        await store._write(
            "UPDATE teaching_video_versions SET original_rel_path = '' WHERE id = ?",
            (int(row["id"]),),
        )
        removed += 1
    return removed


__all__ = [
    "TranscodeQueue",
    "build_video_args",
    "ffmpeg_available",
    "purge_expired_originals",
    "recover_stale",
    "MAX_LONG_SIDE",
    "ORIGINAL_KEEP_DAYS",
]
