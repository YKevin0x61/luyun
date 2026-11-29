"""培训媒体的落盘位置与磁盘预检（spec §10）。

文件按用途分开，表里只存相对 DATABASE_DIR 的路径：

    training/covers/<course_id>/cover.jpg
    training/richtext/<version_id>/<uuid>.jpg
    training/practical/<submission_id>/photo-<n>.jpg
    training/practical/<submission_id>/original.bin
    training/practical/<submission_id>/video.mp4
    training/practical/<submission_id>/poster.jpg

与教学视频不同，培训媒体默认进冷备（included true），所以路径全部收在
training/ 一个根下，备份服务只需收这一个目录。
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Optional

TRAINING_DIR_NAME = "training"
COVER_DIR_NAME = "covers"
RICHTEXT_DIR_NAME = "richtext"
PRACTICAL_DIR_NAME = "practical"

COVER_FILE_NAME = "cover.jpg"
ORIGINAL_FILE_NAME = "original.bin"
VIDEO_FILE_NAME = "video.mp4"
POSTER_FILE_NAME = "poster.jpg"

DISK_FACTOR = 3
DISK_MIN_FREE_BYTES = 1024 * 1024 * 1024


def database_dir() -> Path:
    from config import settings

    return Path(settings.DATABASE_DIR)


def training_root(base_dir: Optional[Path] = None) -> Path:
    return Path(base_dir) if base_dir is not None else database_dir() / TRAINING_DIR_NAME


def cover_dir(course_id: int, base_dir: Optional[Path] = None) -> Path:
    return training_root(base_dir) / COVER_DIR_NAME / str(int(course_id))


def richtext_dir(version_id: int, base_dir: Optional[Path] = None) -> Path:
    return training_root(base_dir) / RICHTEXT_DIR_NAME / str(int(version_id))


def practical_dir(submission_id: int, base_dir: Optional[Path] = None) -> Path:
    return training_root(base_dir) / PRACTICAL_DIR_NAME / str(int(submission_id))


def rel_path(path: Path, base_dir: Optional[Path] = None) -> str:
    root = database_dir() if base_dir is None else Path(base_dir)
    return str(Path(path).resolve().relative_to(root.resolve())).replace(os.sep, "/")


def resolve_rel(rel: str, base_dir: Optional[Path] = None) -> Optional[Path]:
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
    planned = max(0, int(planned_bytes))
    return disk_free_bytes(path) >= planned * DISK_FACTOR + DISK_MIN_FREE_BYTES


def remove_tree(path: Optional[Path]) -> None:
    if path is None:
        return
    shutil.rmtree(path, ignore_errors=True)


def ensure_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path
