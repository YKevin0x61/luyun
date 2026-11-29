"""菜品教学视频的文件落盘位置与磁盘预检。

文件**不进库**：一条视频的每个版本一个目录（ADR 0160）：

    <DATABASE_DIR>/teaching-videos/<video_id>/<version_id>/
        original.bin   上传的原片（转码成功后保留 7 天，到期由清理循环删掉）
        video.mp4      转码成品（Range 下发的就是它）
        cover.jpg      封面（ffmpeg 抽的那一帧）

表里只存**相对 <DATABASE_DIR> 的路径**，所以改库位置、搬机器、从备份恢复都不会把
绝对路径写死进数据里；读取时一律 resolve 之后再校验仍在 teaching-videos 根内
（路由不接受客户端传路径，这一层是第二道闸）。
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Optional

TEACHING_DIR_NAME = "teaching-videos"
ORIGINAL_FILE_NAME = "original.bin"
VIDEO_FILE_NAME = "video.mp4"
COVER_FILE_NAME = "cover.jpg"

# 上传前的磁盘预检（ADR 0160）：转码要同时放原片 + 成品 + 封面，按 3 倍原片 + 1GB
# 余量估。不够就 507 —— 与其传到一半 ENOSPC，不如开头就说清楚。
DISK_FACTOR = 3
DISK_MIN_FREE_BYTES = 1024 * 1024 * 1024


def database_dir() -> Path:
    # 懒读配置：import 期碰 settings 会让测试换目录失效（本仓库的既有约定）。
    from config import settings

    return Path(settings.DATABASE_DIR)


def teaching_root(base_dir: Optional[Path] = None) -> Path:
    return Path(base_dir) if base_dir is not None else database_dir() / TEACHING_DIR_NAME


def video_dir(video_id: int, base_dir: Optional[Path] = None) -> Path:
    return teaching_root(base_dir) / str(int(video_id))


def version_dir(video_id: int, version_id: int, base_dir: Optional[Path] = None) -> Path:
    return video_dir(video_id, base_dir) / str(int(version_id))


def rel_path(path: Path, base_dir: Optional[Path] = None) -> str:
    """绝对路径 → 相对 <DATABASE_DIR> 的字符串（与库里存的形状一致）。"""
    root = database_dir() if base_dir is None else Path(base_dir)
    return str(Path(path).resolve().relative_to(root.resolve())).replace(os.sep, "/")


def resolve_rel(rel: str, base_dir: Optional[Path] = None) -> Optional[Path]:
    """相对路径 → 绝对路径；为空、越界、不存在都返回 None（路由据此 404）。"""
    text = (rel or "").strip()
    if not text:
        return None
    root = (database_dir() if base_dir is None else Path(base_dir)).resolve()
    candidate = (root / text).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        return None
    return candidate


def disk_free_bytes(path: Optional[Path] = None) -> int:
    target = Path(path) if path is not None else database_dir()
    target.mkdir(parents=True, exist_ok=True)
    return shutil.disk_usage(str(target)).free


def check_disk_room(planned_bytes: int, path: Optional[Path] = None) -> bool:
    """够放这一次上传（原片 + 成品 + 封面 + 1GB 余量）就返回 True。"""
    planned = max(0, int(planned_bytes))
    need = planned * DISK_FACTOR + DISK_MIN_FREE_BYTES
    return disk_free_bytes(path) >= need


def remove_tree(path: Optional[Path]) -> None:
    if path is None:
        return
    shutil.rmtree(path, ignore_errors=True)


def ensure_version_dir(video_id: int, version_id: int, base_dir: Optional[Path] = None) -> Path:
    directory = version_dir(video_id, version_id, base_dir)
    directory.mkdir(parents=True, exist_ok=True)
    return directory
