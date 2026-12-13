#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
系统完整备份：口令加密 tar 归档、快照回滚、卫生照片、冷备归档。

归档格式向后兼容：magic 保持 ``LUYUNBK2``，``meta.json`` 的 ``version`` 递增。
新增成员（两类卫生照片）都是可选成员，v2 备份仍可解析。

业务数据只有整库 ``pg_dump`` 一种形态（成员 ``app.pgdump``）：SQLite 时代的
``app.db`` / ``recipes.db`` 成员随 ADR 0089 退场，解析端仍能识别旧成员，但恢复端
会明确拒绝（SQLite 库灌不进 PostgreSQL）。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import logging
import os
import re
import shutil
import struct
import subprocess
import tarfile
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

import asyncpg
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives import padding as sym_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.hmac import HMAC

from config import settings
from services import backup_retention, credentials_store
from services.credentials_store import CHINA_TZ, _derive_backup_key

logger = logging.getLogger(__name__)

# 快照保留份数的默认值单一来源在 backup_retention；这里保留旧名以兼容调用方
SNAPSHOT_KEEP = backup_retention.SNAPSHOT_KEEP_DEFAULT

# —— 备份格式 ——
BACKUP_MAGIC = b"LUYUNBK2"
BACKUP_VERSION = 3
# 归档解压后的声明总字节上限（防 tar 炸弹：256MB 的包可以声明解出几十 GB）。
# upload 侧最多 256MB（api/backup.py 的 MAX_BACKUP_UPLOAD_BYTES），加密不压缩，
# 所以解压后 512MB 已留足余量；再大直接拒绝，不先把成员读进内存。
MAX_BACKUP_EXTRACTED_BYTES = 512 * 1024 * 1024
EXPORT_DIRNAME = "backup_exports"
SNAPSHOT_DIRNAME = "restore_snapshots"

# —— 照片归档内目录 ——
# 卫生那批照片在 `hygiene-captures/`，损耗登记的现场照片在 `wastage-captures/`
# （api/wastage.py 用的是另一个 FileCaptureStore，目录刻意分开）。两个目录的
# capture_id 各自生成，恢复时必须各回各的家，所以「损耗照片」是独立类别，
# 不并进「其它照片」—— 合并会让恢复把损耗照片写进卫生目录。
PHOTO_STANDARD = "standard"
PHOTO_OTHER = "other"
PHOTO_WASTAGE = "wastage"
PHOTO_MEMBER_DIRS = {
    PHOTO_STANDARD: "photos/standard",
    PHOTO_OTHER: "photos/other",
    PHOTO_WASTAGE: "photos/wastage",
}

# —— 快照来由 ——
PROVENANCE_MANUAL = "manual"
PROVENANCE_PRE_IMPORT = "pre_import"
PROVENANCE_PRE_UPDATE = "pre_update"
PROVENANCE_PRE_ROLLBACK = "pre_rollback"
PROVENANCE_LABELS = {
    PROVENANCE_MANUAL: "手动",
    PROVENANCE_PRE_IMPORT: "覆盖导入前",
    PROVENANCE_PRE_UPDATE: "更新作业前",
    PROVENANCE_PRE_ROLLBACK: "回滚前",
}

# 备份归档覆盖的内容类别（页面与恢复结果共用同一组领域词）
CONTENT_CREDENTIALS = "credentials"
CONTENT_RUNTIME = "runtime"
CONTENT_APP_DB = "app_db"
# PostgreSQL 后端下业务数据是整库 pg_dump 出来的，不是可挂载的 app.db 文件。
# 单独一个类别，避免恢复流程把 .pgdump 当成 SQLite 文件去 copy。
CONTENT_APP_PG = "app_pg"
CONTENT_RECIPES = "recipes_db"
CONTENT_STANDARD_PHOTOS = "standard_photos"
CONTENT_OTHER_PHOTOS = "other_photos"
CONTENT_WASTAGE_PHOTOS = "wastage_photos"
# 采集器的运行期状态（差分基线 / 外卖去重清单）。不是业务数据，但恢复时若只回滚
# 库、不回滚它，采集器会以为今天的单都已采过 —— 恢复后到当前的订单会漏采。
CONTENT_SCRAPER_STATE = "scraper_state"
# 菜品教学视频（ADR 0160）。冷备包**默认不带**：归档成员是先读进内存再写 tar 的，
# 几十 GB 的媒体走那条路会直接把进程打挂。视频另存到外置盘走管理页的「导出视频库」
# （api/teaching.py 的 /admin/export → export_jobs，边读边写）。这个类别保留下来是
# 为了让清单与页面说得出「视频有多少、这次带没带」，缺项判定不把它当必备内容。
CONTENT_TEACHING_VIDEOS = "teaching_videos"
CONTENT_LABELS = {
    CONTENT_CREDENTIALS: "凭据",
    CONTENT_RUNTIME: "运行配置",
    CONTENT_APP_DB: "业务数据",
    CONTENT_APP_PG: "业务数据 (PostgreSQL)",
    CONTENT_RECIPES: "配方数据",
    CONTENT_STANDARD_PHOTOS: "标准图",
    CONTENT_OTHER_PHOTOS: "其它照片",
    CONTENT_WASTAGE_PHOTOS: "损耗照片",
    CONTENT_SCRAPER_STATE: "采集状态",
    CONTENT_TEACHING_VIDEOS: "教学视频",
}

# 内容类别的等价覆盖关系：PG 后端的整库 pg_dump 同时含业务数据与配方数据
# （recipe 表就在同一个库里），因此它满足 app_db 与 recipes_db 两类。
# 缺项判定与展示都必须走这里，否则 PG 快照会一边列出「业务数据 (PostgreSQL)」，
# 一边报「缺少业务数据 / 配方数据」。
CONTENT_SATISFIED_BY: Dict[str, Tuple[str, ...]] = {
    CONTENT_APP_DB: (CONTENT_APP_DB, CONTENT_APP_PG),
    CONTENT_RECIPES: (CONTENT_RECIPES, CONTENT_APP_PG),
}


def contents_cover(contents: Sequence[str], content: str) -> bool:
    """contents 是否覆盖某个内容类别（考虑 PG 整库备份这类等价形式）。"""
    options = CONTENT_SATISFIED_BY.get(content, (content,))
    return any(option in contents for option in options)

# 基础校验读取的关键表；缺失任一即视为不可恢复
KEY_TABLES = ("orders", "tables", "dish_stations")

# 冷备状态文件（固定位置，冷备任务每次运行覆盖写入）
COLD_STATUS_FILENAME = "cold_backup_status.json"
COLD_ARCHIVE_NAME = "luyun_cold_backup.tar"
COLD_MANIFEST_NAME = "manifest.json"
COLD_CHECKSUMS_NAME = "SHA256SUMS"

# 快照目录名固定为 `YYYYMMDD_HHMMSS`（见 create_restore_snapshot / 冷备入口）。
# 列表接口只认这个形态：放错目录、手搓名字或时间戳变体一律跳过，避免把无关目录
# 当成可恢复的备份点展示出来。
SNAPSHOT_DIR_NAME_RE = re.compile(r"^\d{8}_\d{6}$")


def _snapshot_root() -> Path:
    return Path(settings.DATABASE_DIR) / SNAPSHOT_DIRNAME


def _export_root() -> Path:
    return Path(settings.DATABASE_DIR) / EXPORT_DIRNAME


def get_hygiene_capture_root() -> Path:
    """卫生照片文件目录（与启动时 FileCaptureStore 使用同一路径）。"""
    return Path(settings.DATABASE_DIR) / "hygiene-captures"


def get_wastage_capture_root() -> Path:
    """损耗登记照片目录（``api/wastage.py`` 的 FileCaptureStore 根）。

    与卫生照片分开放，是**两个** FileCaptureStore；备份/恢复必须各回各的家，
    不能借用同一个目录（借用会把损耗照片恢复成卫生目录里的孤儿文件）。
    """
    return Path(settings.DATABASE_DIR) / "wastage-captures"


def photo_capture_root(kind: str) -> Path:
    """某类照片在运行实例上的目录（导出收集与恢复共用）。"""
    if kind == PHOTO_WASTAGE:
        return get_wastage_capture_root()
    return get_hygiene_capture_root()


def get_credentials_file_path() -> str:
    return os.path.join(settings.DATABASE_DIR, "credentials.enc")


def get_github_release_credential_path() -> Path:
    """更新用的 GitHub Release 凭据（加密文件，与 POS 凭据同一把密钥）。"""
    return Path(settings.DATABASE_DIR) / "github_release.enc"


# 采集器的运行期状态文件（`scraper/state_store.py` 读写；文件名固定）。
# 它们与库里的订单是**同一份事实的两种形态**：库回滚了状态没回滚，采集器会以为
# 今天的单都采过了，恢复后到当前的订单从此漏采。所以备份要带上、恢复要一起回写。
RUN_STATE_FILES = {
    "table_state": "table_state.json",
    "delivery_bills": "delivery_bills.json",
}


def run_state_path(name: str, base: Optional[Path] = None) -> Path:
    return (Path(base) if base is not None else Path(settings.DATABASE_DIR)) / RUN_STATE_FILES[name]


def collect_run_state(base: Optional[Path] = None) -> Dict[str, Any]:
    """读出采集状态（文件不存在按 ``None`` 记，不报错）。"""
    payload: Dict[str, Any] = {}
    for name in RUN_STATE_FILES:
        path = run_state_path(name, base)
        try:
            if not path.is_file():
                payload[name] = None
                continue
            payload[name] = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning("读取采集状态失败（%s）：%s", path, exc)
            payload[name] = None
    return payload


def restore_run_state(
    payload: Optional[Dict[str, Any]],
    base: Optional[Path] = None,
) -> Dict[str, bool]:
    """把采集状态写回运行实例（原子写，与 state_store 的写法一致）。"""
    restored: Dict[str, bool] = {}
    for name in RUN_STATE_FILES:
        data = (payload or {}).get(name)
        if data is None:
            continue
        path = run_state_path(name, base)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = Path(str(path) + ".tmp")
            tmp.write_text(
                json.dumps(data, ensure_ascii=False, default=str), encoding="utf-8"
            )
            os.replace(tmp, path)
            restored[name] = True
        except (OSError, TypeError) as exc:
            logger.warning("恢复采集状态失败（%s）：%s", path, exc)
    return restored


def get_cold_backup_dir() -> Path:
    """冷备输出根目录；部署脚本可用 BACKUP_DIR 覆盖。"""
    override = os.environ.get("BACKUP_DIR")
    if override:
        return Path(override)
    return Path(settings.COLD_BACKUP_DIR)


def cold_status_path(backup_dir: Optional[Path] = None) -> Path:
    return (backup_dir or get_cold_backup_dir()) / COLD_STATUS_FILENAME


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read_tar_member(tar: tarfile.TarFile, name: str) -> bytes:
    member = tar.getmember(name)
    extracted = tar.extractfile(member)
    if extracted is None:
        raise ValueError("备份校验失败（文件可能被篡改）")
    return extracted.read()


# ==================== 卫生照片分类 ====================

# 标准图：日常检查项的合格参照，含全部历史版本（hygiene_standards 每一行一个版本）
# 仪容仪表的合格参照（`hygiene_attire_standard`，迁移 0011）同样落在
# `hygiene-captures/` 目录里，只是当初漏登记 —— 不补的话这类照片不进备份包，
# 恢复后「库里有引用、磁盘上没有」也查不出来（分类漏 = 一致性检查看不见它）。
_STANDARD_PHOTO_QUERIES: Tuple[str, ...] = (
    "SELECT capture_id FROM hygiene_standards",
    "SELECT capture_id FROM hygiene_attire_standard",
)

# 其它照片：日常实拍、专项（深度清洁）、整改与回拍、教材、仪容仪表实拍
_OTHER_PHOTO_QUERIES: Tuple[str, ...] = (
    "SELECT capture_id FROM hygiene_daily_submissions",
    "SELECT before_capture_id AS capture_id FROM hygiene_deep_clean_submissions",
    "SELECT after_capture_id AS capture_id FROM hygiene_deep_clean_submissions",
    "SELECT capture_id FROM hygiene_fix_tickets",
    "SELECT capture_id FROM hygiene_fix_reshoots",
    "SELECT left_capture_id AS capture_id FROM hygiene_teaching_examples",
    "SELECT right_capture_id AS capture_id FROM hygiene_teaching_examples",
    "SELECT capture_id FROM hygiene_attire_shots",
)

# 损耗照片：日常损耗登记时拍的现场照（迁移 0029）。**独立目录**，见
# ``get_wastage_capture_root``；不并进「其它照片」是因为恢复要写回不同目录。
_WASTAGE_PHOTO_QUERIES: Tuple[str, ...] = (
    "SELECT capture_id FROM wastage_images",
)

# 派生图（缩略图/预览图）由源照片派生，随源照片一起归类
_VARIANT_QUERY = "SELECT source_capture_id, capture_id FROM hygiene_capture_variants"


def _business_conn(db):
    """取业务库共享连接。

    ``db`` 通常是 ``DatabaseManager``（全部表共用一条连接）；也接受直接传入
    ``PgConnection`` / ``TableView``，谁的 ``execute`` 可用就用谁。
    """
    conn = getattr(db, "_conn", None)
    if conn is not None and hasattr(conn, "execute"):
        return conn
    return db


async def _query_capture_ids(conn, sql: str) -> List[str]:
    try:
        cursor = await conn.execute(sql)
        rows = await cursor.fetchall()
    except asyncpg.UndefinedTableError:
        # 表不存在（旧库/未启用卫生模块）不算错误，按「没有这类照片」处理
        return []
    return [row[0] for row in rows if row and row[0]]


async def _variant_rows(conn) -> List[Tuple[Any, Any]]:
    try:
        cursor = await conn.execute(_VARIANT_QUERY)
        rows = await cursor.fetchall()
    except asyncpg.UndefinedTableError:
        return []
    return [(row[0], row[1]) for row in rows]


async def classify_hygiene_capture_ids(
    db,
    *,
    include_variants: bool = True,
) -> Dict[str, List[str]]:
    """按业务身份把库里引用的照片分成标准图与其它照片两类。

    **查询走业务库连接**（``db`` 是 ``DatabaseManager`` 或它下面的连接）。SQLite
    时代这里按文件路径打开 ``data/app.db``：PG 门店上那个文件并不存在，分类于是
    静默返回空，照片差异 / 恢复后缺图两类检查全部「通过」。分类必须落在真正的
    业务库上，缺表（未启用卫生模块）才按「没有这类照片」处理。

    分类在备份创建时确定并写入清单，不在读取时猜测。返回 ``capture_id``
    列表（保持稳定顺序，便于测试与清单比对）。

    ``include_variants=False`` 只返回业务表的原始照片，不含派生图；恢复后
    一致性检查只关心原始照片（派生图缺失时接口会回退到原图）。
    """
    conn = _business_conn(db)
    result: Dict[str, List[str]] = {
        PHOTO_STANDARD: [],
        PHOTO_OTHER: [],
        PHOTO_WASTAGE: [],
    }

    standard: set = set()
    for sql in _STANDARD_PHOTO_QUERIES:
        standard.update(await _query_capture_ids(conn, sql))

    other: set = set()
    for sql in _OTHER_PHOTO_QUERIES:
        other.update(await _query_capture_ids(conn, sql))

    wastage: set = set()
    for sql in _WASTAGE_PHOTO_QUERIES:
        wastage.update(await _query_capture_ids(conn, sql))

    # 一张照片同时被两类引用时，标准图优先（标准图更严格）；损耗照片与卫生
    # 照片分属两个目录，正常情况下不会重叠，这里只是保证分类结果互斥。
    other -= standard
    wastage -= standard
    wastage -= other

    # 派生图跟随源照片归类
    if include_variants:
        for source_id, variant_id in await _variant_rows(conn):
            if not variant_id:
                continue
            if source_id in standard:
                standard.add(variant_id)
            elif source_id in other:
                other.add(variant_id)
            elif source_id in wastage:
                wastage.add(variant_id)

    result[PHOTO_STANDARD] = sorted(standard)
    result[PHOTO_OTHER] = sorted(other)
    result[PHOTO_WASTAGE] = sorted(wastage)
    return result


def collect_photo_blobs(
    capture_root: Path,
    capture_ids: Sequence[str],
) -> Tuple[Dict[str, bytes], List[str]]:
    """读取照片字节，返回 ``(存在的照片, 缺失的 capture_id)``。"""
    blobs: Dict[str, bytes] = {}
    missing: List[str] = []
    for capture_id in capture_ids:
        path = Path(capture_root) / capture_id
        try:
            if not path.is_file():
                missing.append(capture_id)
                continue
            blobs[capture_id] = path.read_bytes()
        except OSError:
            missing.append(capture_id)
    return blobs, missing


async def missing_hygiene_capture_ids(
    db,
    capture_root: Optional[Path] = None,
    wastage_capture_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """核对「库里引用的照片」是否真的在磁盘上（只做存在性检查，不读字节）。

    恢复/回滚之后调用：库可以被单独换掉，照片文件却不会跟着来，于是库指向
    不存在的图片，前端清单里这些标准图静默缺失。这里把缺口显式报出来。

    三类照片各查自己的目录：卫生两类在 ``hygiene-captures/``、损耗在
    ``wastage-captures/``。分类漏一类，这里就查不出来（那正是仪容仪表当初的缺口）。
    """
    roots = {
        PHOTO_STANDARD: Path(capture_root)
        if capture_root is not None
        else get_hygiene_capture_root(),
        PHOTO_OTHER: Path(capture_root)
        if capture_root is not None
        else get_hygiene_capture_root(),
        PHOTO_WASTAGE: Path(wastage_capture_root)
        if wastage_capture_root is not None
        else get_wastage_capture_root(),
    }
    classified = await classify_hygiene_capture_ids(db, include_variants=False)
    missing: Dict[str, List[str]] = {}
    for kind in (PHOTO_STANDARD, PHOTO_OTHER, PHOTO_WASTAGE):
        root = roots[kind]
        gone = []
        for capture_id in classified[kind]:
            try:
                if not (root / capture_id).is_file():
                    gone.append(capture_id)
            except OSError:
                gone.append(capture_id)
        if gone:
            missing[kind] = gone
    return {
        "ok": not missing,
        "missing": missing,
        "standard_missing": len(missing.get(PHOTO_STANDARD, [])),
        "other_missing": len(missing.get(PHOTO_OTHER, [])),
        "wastage_missing": len(missing.get(PHOTO_WASTAGE, [])),
        "checked_at": datetime.now(CHINA_TZ).isoformat(),
    }


async def collect_hygiene_photo_paths(
    db,
    capture_root: Optional[Path] = None,
    wastage_capture_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """收集三类照片的**路径**（不读字节）。

    照片动辄几十上百 MB，导出时没必要先全读进内存再写进 tar：tarfile 可以直接从
    文件流式读（``addfile`` 分块），校验和边读边算。返回
    ``members = [(归档内路径, 磁盘路径)]``，顺序稳定（类别内按 capture_id 排序），
    与 ``manifest`` 的口径一致。卫生两类共用 ``capture_root``，损耗照片走
    ``wastage_capture_root``（两个目录）。
    """
    roots = {
        PHOTO_STANDARD: Path(capture_root)
        if capture_root is not None
        else get_hygiene_capture_root(),
        PHOTO_OTHER: Path(capture_root)
        if capture_root is not None
        else get_hygiene_capture_root(),
        PHOTO_WASTAGE: Path(wastage_capture_root)
        if wastage_capture_root is not None
        else get_wastage_capture_root(),
    }
    classified = await classify_hygiene_capture_ids(db)

    members: List[Tuple[str, Path]] = []
    manifest: Dict[str, Any] = {}
    missing: Dict[str, List[str]] = {
        PHOTO_STANDARD: [],
        PHOTO_OTHER: [],
        PHOTO_WASTAGE: [],
    }

    for kind in (PHOTO_STANDARD, PHOTO_OTHER, PHOTO_WASTAGE):
        member_dir = PHOTO_MEMBER_DIRS[kind]
        root = roots[kind]
        # 先探一遍可用性：摘要一旦开始喂数据就没法回退，读不了的照片必须在这一步
        # 就排除掉，否则 manifest.sha256 会与归档内容对不上。
        available: List[Tuple[str, Path, int]] = []
        for capture_id in sorted(classified[kind]):
            path = root / capture_id
            try:
                if not path.is_file():
                    raise OSError("照片文件不存在")
                with open(path, "rb") as probe:
                    probe.read(1)
                size = path.stat().st_size
            except OSError:
                missing[kind].append(capture_id)
                continue
            available.append((capture_id, path, size))

        digest = hashlib.sha256()
        total_bytes = 0
        for capture_id, path, size in available:
            digest.update(capture_id.encode("utf-8"))
            digest.update(b"\0")
            # 这里不再吞 OSError：探测之后文件消失属于异常，宁可让导出失败，
            # 也不要产出一份 sha256 与内容不符的备份。
            with open(path, "rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
            members.append((f"{member_dir}/{capture_id}", path))
            total_bytes += size
        manifest[kind] = {
            "count": len(available),
            "bytes": total_bytes,
            "sha256": digest.hexdigest(),
            "referenced": len(classified[kind]),
            "missing": len(missing[kind]),
        }

    return {"members": members, "manifest": manifest, "missing": missing}


def photo_included_kinds(manifest: Optional[dict]) -> List[str]:
    """清单里实际包含照片的类别（count > 0）。"""
    if not manifest:
        return []
    return [
        kind
        for kind in (PHOTO_STANDARD, PHOTO_OTHER, PHOTO_WASTAGE)
        if int((manifest.get(kind) or {}).get("count") or 0) > 0
    ]


def photo_included_kinds(manifest: Optional[dict]) -> List[str]:
    """清单里实际包含照片的类别（count > 0）。"""
    if not manifest:
        return []
    return [
        kind
        for kind in (PHOTO_STANDARD, PHOTO_OTHER)
        if int((manifest.get(kind) or {}).get("count") or 0) > 0
    ]



# ==================== 口令加密归档 ====================

# 导出成员来源：小成员直接给 bytes，大成员给磁盘路径（流式读，不驻留内存）
MemberSource = Union[bytes, str, Path]

# —— 分块 Fernet ——
#
# 导出包可能上百 MB，而 ``Fernet.encrypt()`` 要求整包 bytes：它内部会同时持有密文、
# base64 串与最终 token（base64 还让体积涨三分之一），实测 200MB 成品要 ~1.1GB 峰值。
# 下面按 Fernet 规范分块产出**同样的字节流**：
#
#   token = base64url(0x80 || timestamp(8) || iv(16) || AES128-CBC(PKCS7(data)) || HMAC-SHA256)
#
# 同一 key/iv/timestamp 下输出与 ``Fernet.encrypt`` 逐字节相同，所以旧版本照样能解开
# 新包（回滚安全），解析路径也完全不用改。
_FERNET_VERSION = b"\x80"
_EXPORT_CHUNK_SIZE = 4 * 1024 * 1024


class _Base64ChunkWriter:
    """按 3 字节对齐分块做 urlsafe base64，输出与一次性编码逐字节相同。"""

    def __init__(self, out) -> None:
        self._out = out
        self._pending = b""

    def write(self, data: bytes) -> None:
        if not data:
            return
        self._pending += data
        usable = len(self._pending) - (len(self._pending) % 3)
        if usable:
            self._out.write(base64.urlsafe_b64encode(self._pending[:usable]))
            self._pending = self._pending[usable:]

    def close(self) -> None:
        if self._pending:
            self._out.write(base64.urlsafe_b64encode(self._pending))
            self._pending = b""


def _fernet_encrypt_stream(
    src_path: str,
    out_handle,
    key: bytes,
    *,
    iv: Optional[bytes] = None,
    timestamp: Optional[int] = None,
    chunk_size: int = _EXPORT_CHUNK_SIZE,
    progress: Optional[Callable[[int], None]] = None,
) -> None:
    """把 ``src_path`` 的内容加密成 Fernet token 写进 ``out_handle``。

    分块读、分块加密、增量 HMAC、分块 base64：内存占用只与 ``chunk_size`` 有关，
    与包大小无关。``iv`` / ``timestamp`` / ``chunk_size`` 只为测试注入——生产路径用
    随机 IV 与当前时间，输出与分块大小无关。``progress(已读字节)`` 用于上报进度。
    """
    raw_key = base64.urlsafe_b64decode(key)
    signing_key, encryption_key = raw_key[:16], raw_key[16:]
    iv = iv if iv is not None else os.urandom(16)
    stamp = int(time.time()) if timestamp is None else int(timestamp)

    hasher = HMAC(signing_key, hashes.SHA256())
    encryptor = Cipher(algorithms.AES(encryption_key), modes.CBC(iv)).encryptor()
    padder = sym_padding.PKCS7(algorithms.AES.block_size).padder()

    writer = _Base64ChunkWriter(out_handle)
    head = _FERNET_VERSION + struct.pack(">Q", stamp) + iv
    hasher.update(head)
    writer.write(head)

    read_bytes = 0
    with open(src_path, "rb") as src:
        while True:
            chunk = src.read(chunk_size)
            if not chunk:
                break
            read_bytes += len(chunk)
            piece = encryptor.update(padder.update(chunk))
            if piece:
                hasher.update(piece)
                writer.write(piece)
            if progress is not None:
                progress(read_bytes)

    tail = encryptor.update(padder.finalize()) + encryptor.finalize()
    if tail:
        hasher.update(tail)
        writer.write(tail)
    writer.write(hasher.finalize())
    writer.close()
    if progress is not None:
        progress(read_bytes)


class _HashingReader:
    """给 tarfile 用的分块读取器：边喂数据边算 sha256，不把整个成员读进内存。"""

    def __init__(self, path: Path, on_bytes: Optional[Callable[[int], None]] = None):
        self._handle = open(path, "rb")
        self._on_bytes = on_bytes
        self.digest = hashlib.sha256()

    def read(self, size: int = -1) -> bytes:
        chunk = self._handle.read(size if size and size > 0 else 1024 * 1024)
        if chunk:
            self.digest.update(chunk)
            if self._on_bytes is not None:
                self._on_bytes(len(chunk))
        return chunk

    def close(self) -> None:
        self._handle.close()


def _tar_member_size(source: MemberSource) -> int:
    """成员的字节数（打包前算总量用，不读内容）。"""
    if isinstance(source, (str, Path)):
        try:
            return Path(source).stat().st_size
        except OSError:
            return 0
    return len(source) if isinstance(source, bytes) else 0


def _add_member(
    tar: tarfile.TarFile,
    name: str,
    source: MemberSource,
    on_bytes: Optional[Callable[[int], None]] = None,
) -> Tuple[str, int]:
    """把一个成员写进 tar，返回 ``(sha256, 字节数)``。

    bytes 直接写；路径走 :class:`_HashingReader` 分块流式写——``app.db`` /
    ``app.pgdump`` / 几十上百 MB 的照片因此不需要先读进内存。
    """
    if isinstance(source, (str, Path)):
        path = Path(source)
        size = path.stat().st_size
        reader = _HashingReader(path, on_bytes)
        try:
            info = tarfile.TarInfo(name=name)
            info.size = size
            tar.addfile(info, reader)
        finally:
            reader.close()
        return reader.digest.hexdigest(), size

    data = source if isinstance(source, bytes) else b""
    info = tarfile.TarInfo(name=name)
    info.size = len(data)
    tar.addfile(info, io.BytesIO(data))
    if on_bytes is not None and data:
        on_bytes(len(data))
    return _sha256_hex(data), len(data)


def build_export_backup_to_file(
    dst_path: str,
    passphrase: str,
    *,
    include_runtime: bool,
    runtime_data: Optional[dict],
    include_app_db: bool,
    app_version: str,
    app_pg_source: Optional[MemberSource] = None,
    include_standard_photos: bool = False,
    include_other_photos: bool = False,
    include_wastage_photos: bool = False,
    include_scraper_state: bool = False,
    photo_members: Optional[Sequence[Tuple[str, MemberSource]]] = None,
    photo_manifest: Optional[dict] = None,
    photo_missing: Optional[dict] = None,
    consistency: Optional[dict] = None,
    provenance: str = PROVENANCE_MANUAL,
    progress: Optional[Callable[[str, int, int], None]] = None,
) -> dict:
    """构建口令加密的导出包并**直接写到 dst_path**，返回 meta。

    与一次性堆内存的老实现相比只有"边算边写"这一点不同：

    - 成员逐个写进临时 tar（大成员流式，见 :func:`_add_member`），不再先把所有
      成员塞进一个 dict、再整体 tar 进内存；
    - 加密时只把 tar 读一份进内存（``Fernet`` 要求严格 bytes，喂不了 mmap），
      输出直接落盘；
    - ``archive_sha256`` 对最终文件分块计算，不再为算哈希多留一份整包。

    ``progress(stage, done, total, unit)`` 上报进度。``unit`` 是 ``"count"``（张数）
    或 ``"bytes"``（字节）——归档与加密都给真实字节数，界面因此能显示真实百分比，
    而不是一直转圈。回调异常只记日志，不影响导出本身。
    """

    def _report(
        stage: str,
        done: int = 0,
        total: int = 0,
        unit: str = "count",
    ) -> None:
        if progress is None:
            return
        try:
            progress(stage, done, total, unit)
        except Exception:  # noqa: BLE001 —— 进度上报不该把导出搞挂
            logger.debug("导出进度回调失败 stage=%s", stage, exc_info=True)

    passphrase = (passphrase or "").strip()
    if len(passphrase) < credentials_store.BACKUP_PASSPHRASE_MIN_LENGTH:
        raise ValueError(
            f"导出口令至少 {credentials_store.BACKUP_PASSPHRASE_MIN_LENGTH} 位"
        )

    bundle = credentials_store.get_credentials()
    if bundle is None:
        raise ValueError("当前未配置凭据")
    credentials_bytes = json.dumps(
        bundle.to_storage(), ensure_ascii=False
    ).encode("utf-8")

    want_photo_kinds: set = set()
    if include_standard_photos:
        want_photo_kinds.add(PHOTO_STANDARD)
    if include_other_photos:
        want_photo_kinds.add(PHOTO_OTHER)
    if include_wastage_photos:
        want_photo_kinds.add(PHOTO_WASTAGE)

    includes = {
        "runtime": False,
        "app_pg": False,
        CONTENT_STANDARD_PHOTOS: False,
        CONTENT_OTHER_PHOTOS: False,
        CONTENT_WASTAGE_PHOTOS: False,
        CONTENT_SCRAPER_STATE: False,
    }

    _report("collecting")
    members: List[Tuple[str, MemberSource]] = [("credentials.json", credentials_bytes)]
    if include_runtime and runtime_data is not None:
        members.append(
            ("runtime.json", json.dumps(runtime_data, ensure_ascii=False).encode("utf-8"))
        )
        includes["runtime"] = True
    # 业务数据只有一种形态：整库 pg_dump（成员名与冷备一致，恢复端走 pg_restore）。
    # SQLite 时代的 app.db / recipes.db 成员已随 ADR 0089 退场：配方表就在同一个库里，
    # 随 app.pgdump 一起走。
    if include_app_db and app_pg_source is not None:
        members.append(("app.pgdump", app_pg_source))
        includes["app_pg"] = True
        # 配方表（sop_*）就在同一个库里：整库 dump 确实含配方，清单如实标出来，
        # 页面才不会一边打包了配方、一边显示「含配方：否」。
        includes["recipes_db"] = True
    if include_scraper_state:
        run_state = collect_run_state()
        if any(value is not None for value in run_state.values()):
            members.append(
                ("run_state.json", json.dumps(run_state, ensure_ascii=False).encode("utf-8"))
            )
            includes[CONTENT_SCRAPER_STATE] = True
    # 更新用的 GitHub 凭据与 POS 凭据同属「凭据」：丢了要重新申请 PAT 才能检查更新，
    # 所以跟 credentials.enc 一起打包（它本身是加密文件，原样带走）。
    github_cred = get_github_release_credential_path()
    if github_cred.is_file():
        members.append(("github_release.enc", github_cred))

    prefix_ok = {kind: PHOTO_MEMBER_DIRS[kind] + "/" for kind in want_photo_kinds}
    photo_list: List[Tuple[str, MemberSource]] = [
        (name, source)
        for name, source in (photo_members or [])
        if any(name.startswith(prefix) for prefix in prefix_ok.values())
    ]

    photos_meta: Dict[str, Any] = {}
    member_manifest = photo_manifest or {}
    content_by_kind = {
        PHOTO_STANDARD: CONTENT_STANDARD_PHOTOS,
        PHOTO_OTHER: CONTENT_OTHER_PHOTOS,
        PHOTO_WASTAGE: CONTENT_WASTAGE_PHOTOS,
    }
    for kind in (PHOTO_STANDARD, PHOTO_OTHER, PHOTO_WASTAGE):
        entry = dict(member_manifest.get(kind) or {})
        entry.setdefault("count", 0)
        entry.setdefault("bytes", 0)
        entry.setdefault("sha256", None)
        entry.setdefault("missing", 0)
        entry["included"] = kind in want_photo_kinds
        if kind in want_photo_kinds:
            includes[content_by_kind[kind]] = True
        photos_meta[kind] = entry

    fd, tar_path = tempfile.mkstemp(suffix=".tar", prefix="luyun-export-")
    os.close(fd)
    try:
        digests: Dict[str, str] = {}
        # 归档进度按**字节**上报：总量在打包前就能算出来（成员大小之和），
        # 所以界面显示的是真实百分比，而不是一直转圈。
        total_bytes = sum(_tar_member_size(source) for _n, source in members) + sum(
            _tar_member_size(source) for _n, source in photo_list
        )
        written = {"bytes": 0}

        def _on_member_bytes(count: int) -> None:
            written["bytes"] += count
            _report("archiving", written["bytes"], total_bytes, "bytes")

        with tarfile.open(tar_path, mode="w") as tar:
            _report("archiving", 0, total_bytes, "bytes")
            for name, source in members:
                digests[name] = _add_member(tar, name, source, _on_member_bytes)[0]

            total_photos = len(photo_list)
            for index, (name, source) in enumerate(photo_list, start=1):
                digests[name] = _add_member(tar, name, source, _on_member_bytes)[0]
                _report("photos", index, total_photos)

            meta: Dict[str, Any] = {
                "version": BACKUP_VERSION,
                "exported_at": datetime.now(CHINA_TZ).isoformat(),
                "app_version": app_version,
                "provenance": provenance,
                "includes": includes,
                "photos": photos_meta,
                "sha256": {
                    name: digest
                    for name, digest in digests.items()
                    if not name.startswith("photos/")
                },
            }
            if photo_missing:
                meta["photos_missing"] = {
                    kind: list(ids) for kind, ids in photo_missing.items() if ids
                }
            if consistency is not None:
                meta["consistency"] = consistency

            meta_bytes = json.dumps(meta, ensure_ascii=False).encode("utf-8")
            info = tarfile.TarInfo(name="meta.json")
            info.size = len(meta_bytes)
            tar.addfile(info, io.BytesIO(meta_bytes))

        salt = os.urandom(credentials_store.BACKUP_SALT_BYTES)
        iterations = credentials_store.BACKUP_KDF_ITERATIONS
        key = _derive_backup_key(passphrase, salt, iterations)

        header_obj = {
            "salt": base64.b64encode(salt).decode("ascii"),
            "iterations": iterations,
            "created_at": datetime.now(CHINA_TZ).isoformat(),
        }
        header_bytes = json.dumps(header_obj, ensure_ascii=False).encode("utf-8")

        # 加密进度同样按字节：tar 大小已知，读多少就是多少
        tar_size = os.path.getsize(tar_path)
        _report("encrypting", 0, tar_size, "bytes")

        def _on_encrypt_bytes(read_bytes: int) -> None:
            _report("encrypting", read_bytes, tar_size, "bytes")

        with open(dst_path, "wb") as out:
            out.write(BACKUP_MAGIC)
            out.write(struct.pack(">I", len(header_bytes)))
            out.write(header_bytes)
            # 分块加密直接写进目标文件的 token 段：tar 不会整包留在内存里
            _fernet_encrypt_stream(tar_path, out, key, progress=_on_encrypt_bytes)

        meta["archive_bytes"] = os.path.getsize(dst_path)
        meta["archive_sha256"] = sha256_file(Path(dst_path))
        return meta
    finally:
        try:
            os.unlink(tar_path)
        except OSError:
            pass


def build_export_backup(
    passphrase: str,
    *,
    include_runtime: bool,
    runtime_data: Optional[dict],
    include_app_db: bool,
    app_pg_bytes: Optional[bytes] = None,
    include_standard_photos: bool = False,
    include_other_photos: bool = False,
    include_wastage_photos: bool = False,
    include_scraper_state: bool = False,
    photo_members: Optional[Dict[str, bytes]] = None,
    photo_manifest: Optional[dict] = None,
    photo_missing: Optional[dict] = None,
    consistency: Optional[dict] = None,
    provenance: str = PROVENANCE_MANUAL,
    app_version: str,
) -> Tuple[bytes, dict]:
    """构建口令加密备份包与它的 ``meta``（调用方据此写导出侧车清单）。

    内存版：把成员字节落成临时文件后调用流式实现，再把成品读回来。导出端点用的是
    :func:`build_export_backup_to_file`；这个入口留给测试与小包调用方，签名不变。
    """
    passphrase = (passphrase or "").strip()
    if len(passphrase) < credentials_store.BACKUP_PASSPHRASE_MIN_LENGTH:
        raise ValueError(f"导出口令至少 {credentials_store.BACKUP_PASSPHRASE_MIN_LENGTH} 位")

    fd, tmp_path = tempfile.mkstemp(suffix=".luyunbak", prefix="luyun-export-")
    os.close(fd)
    try:
        meta = build_export_backup_to_file(
            tmp_path,
            passphrase,
            include_runtime=include_runtime,
            runtime_data=runtime_data,
            include_app_db=include_app_db,
            app_pg_source=app_pg_bytes,
            include_standard_photos=include_standard_photos,
            include_other_photos=include_other_photos,
            include_wastage_photos=include_wastage_photos,
            include_scraper_state=include_scraper_state,
            photo_members=[(name, data) for name, data in (photo_members or {}).items()],
            photo_manifest=photo_manifest,
            photo_missing=photo_missing,
            consistency=consistency,
            provenance=provenance,
            app_version=app_version,
        )
        with open(tmp_path, "rb") as handle:
            blob = handle.read()
        return blob, meta
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def build_backup(
    passphrase: str,
    *,
    include_runtime: bool,
    runtime_data: Optional[dict],
    include_app_db: bool,
    app_pg_bytes: Optional[bytes] = None,
    include_standard_photos: bool = False,
    include_other_photos: bool = False,
    include_wastage_photos: bool = False,
    include_scraper_state: bool = False,
    photo_members: Optional[Dict[str, bytes]] = None,
    photo_manifest: Optional[dict] = None,
    photo_missing: Optional[dict] = None,
    consistency: Optional[dict] = None,
    provenance: str = PROVENANCE_MANUAL,
    app_version: str,
) -> bytes:
    """构建口令加密备份二进制包（向后兼容入口，只返回字节）。"""
    blob, _meta = build_export_backup(
        passphrase,
        include_runtime=include_runtime,
        runtime_data=runtime_data,
        include_app_db=include_app_db,
        app_pg_bytes=app_pg_bytes,
        include_standard_photos=include_standard_photos,
        include_other_photos=include_other_photos,
        include_wastage_photos=include_wastage_photos,
        include_scraper_state=include_scraper_state,
        photo_members=photo_members,
        photo_manifest=photo_manifest,
        photo_missing=photo_missing,
        consistency=consistency,
        provenance=provenance,
        app_version=app_version,
    )
    return blob


def _read_photo_members(tar: tarfile.TarFile) -> Dict[str, bytes]:
    photos: Dict[str, bytes] = {}
    for name in tar.getnames():
        for kind, member_dir in PHOTO_MEMBER_DIRS.items():
            prefix = member_dir + "/"
            if name.startswith(prefix) and name != prefix:
                photos[name] = _read_tar_member(tar, name)
                break
    return photos


def archive_integrity_errors(
    meta: dict,
    photo_counts: Dict[str, int],
) -> List[str]:
    """归档内一致性：清单声明的照片数量必须与归档内容一致。"""
    labels = {
        PHOTO_STANDARD: CONTENT_LABELS[CONTENT_STANDARD_PHOTOS],
        PHOTO_OTHER: CONTENT_LABELS[CONTENT_OTHER_PHOTOS],
        PHOTO_WASTAGE: CONTENT_LABELS[CONTENT_WASTAGE_PHOTOS],
    }
    errors: List[str] = []
    declared = meta.get("photos") or {}
    for kind in (PHOTO_STANDARD, PHOTO_OTHER, PHOTO_WASTAGE):
        entry = declared.get(kind) or {}
        if not entry or not entry.get("included"):
            continue
        expected = int(entry.get("count") or 0)
        actual = int(photo_counts.get(kind) or 0)
        if expected != actual:
            errors.append(
                f"{labels[kind]}数量与清单不符（清单 {expected}，归档 {actual}）"
            )
    return errors


def parse_backup(blob: bytes, passphrase: str) -> dict:
    """解密并校验备份包，返回各成员内容（照片按类别分开）。

    成员形态只剩一种业务数据：``app.pgdump``（整库，配方表在其中）。旧包里的
    ``app.db`` / ``recipes.db`` 成员会被读出来但不参与恢复——SQLite 库灌不进
    PostgreSQL，导入侧据此明确报错并给指引。
    """
    passphrase = (passphrase or "").strip()
    if not passphrase:
        raise ValueError("请输入解密口令")

    if not blob.startswith(BACKUP_MAGIC):
        raise ValueError("不是有效的备份文件")

    offset = len(BACKUP_MAGIC)
    if len(blob) < offset + 4:
        raise ValueError("不是有效的备份文件")

    header_len = struct.unpack(">I", blob[offset : offset + 4])[0]
    offset += 4
    header_end = offset + header_len
    if len(blob) < header_end:
        raise ValueError("不是有效的备份文件")

    try:
        header = json.loads(blob[offset:header_end].decode("utf-8"))
        salt = base64.b64decode(header["salt"], validate=True)
        iterations = int(header["iterations"])
    except Exception:
        raise ValueError("不是有效的备份文件")

    # 包内 header 是攻击者可控输入：salt 长度与迭代数都必须落在约定范围，
    # 否则一个坏包就能把 PBKDF2 降到无保护或升到卡死单 worker。
    if len(salt) != credentials_store.BACKUP_SALT_BYTES:
        raise ValueError("备份文件头损坏（salt 长度不正确）")
    if not (
        credentials_store.BACKUP_KDF_ITERATIONS_MIN
        <= iterations
        <= credentials_store.BACKUP_KDF_ITERATIONS_MAX
    ):
        raise ValueError(
            "备份文件头损坏（密钥迭代数超出允许范围 "
            f"{credentials_store.BACKUP_KDF_ITERATIONS_MIN}–"
            f"{credentials_store.BACKUP_KDF_ITERATIONS_MAX}）"
        )

    token = blob[header_end:]
    key = _derive_backup_key(passphrase, salt, iterations)
    try:
        tar_bytes = Fernet(key).decrypt(token)
    except InvalidToken:
        raise ValueError("口令错误或文件损坏")

    tar_buffer = io.BytesIO(tar_bytes)
    with tarfile.open(fileobj=tar_buffer, mode="r") as tar:
        # 先按成员声明大小做总量判定，再读任何成员：否则 tar 炸弹会先被读进 bytes
        declared_bytes = sum(member.size for member in tar.getmembers())
        if declared_bytes > MAX_BACKUP_EXTRACTED_BYTES:
            raise ValueError("备份包解压后体积过大，拒绝处理")
        meta_bytes = _read_tar_member(tar, "meta.json")
        meta = json.loads(meta_bytes.decode("utf-8"))
        expected_sha = meta.get("sha256") or {}
        names = tar.getnames()

        credentials_bytes = _read_tar_member(tar, "credentials.json")
        if expected_sha.get("credentials.json") != _sha256_hex(credentials_bytes):
            raise ValueError("备份校验失败（文件可能被篡改）")

        runtime_data = None
        if "runtime.json" in names:
            runtime_bytes = _read_tar_member(tar, "runtime.json")
            if expected_sha.get("runtime.json") != _sha256_hex(runtime_bytes):
                raise ValueError("备份校验失败（文件可能被篡改）")
            runtime_data = json.loads(runtime_bytes.decode("utf-8"))

        run_state = None
        if "run_state.json" in names:
            run_state_bytes = _read_tar_member(tar, "run_state.json")
            if expected_sha.get("run_state.json") != _sha256_hex(run_state_bytes):
                raise ValueError("备份校验失败（文件可能被篡改）")
            run_state = json.loads(run_state_bytes.decode("utf-8"))

        github_release_enc = None
        if "github_release.enc" in names:
            github_release_enc = _read_tar_member(tar, "github_release.enc")
            if expected_sha.get("github_release.enc") != _sha256_hex(github_release_enc):
                raise ValueError("备份校验失败（文件可能被篡改）")

        app_db_bytes = None
        if "app.db" in names:
            app_db_bytes = _read_tar_member(tar, "app.db")
            if expected_sha.get("app.db") != _sha256_hex(app_db_bytes):
                raise ValueError("备份校验失败（文件可能被篡改）")

        app_pg_bytes = None
        if "app.pgdump" in names:
            app_pg_bytes = _read_tar_member(tar, "app.pgdump")
            if expected_sha.get("app.pgdump") != _sha256_hex(app_pg_bytes):
                raise ValueError("备份校验失败（文件可能被篡改）")

        raw_photos = _read_photo_members(tar)

    # 归档内一致性：清单声明与归档内容必须对得上（不一致 = 这份备份坏了）
    photos: Dict[str, Dict[str, bytes]] = {
        PHOTO_STANDARD: {},
        PHOTO_OTHER: {},
        PHOTO_WASTAGE: {},
    }
    for kind, member_dir in PHOTO_MEMBER_DIRS.items():
        prefix = member_dir + "/"
        photos[kind] = {
            name[len(prefix):]: data
            for name, data in raw_photos.items()
            if name.startswith(prefix)
        }

    integrity_errors = archive_integrity_errors(
        meta, {kind: len(blobs) for kind, blobs in photos.items()}
    )

    credentials = json.loads(credentials_bytes.decode("utf-8"))
    return {
        "meta": meta,
        "credentials": credentials,
        "runtime": runtime_data,
        "run_state": run_state,
        "github_release_enc": github_release_enc,
        # SQLite 时代的 app.db 成员只用于识别与明确拒绝（灌不进 PostgreSQL），
        # 新备份里不会再有它。
        "app_db_bytes": app_db_bytes,
        "app_pg_bytes": app_pg_bytes,
        "standard_photos": photos[PHOTO_STANDARD],
        "other_photos": photos[PHOTO_OTHER],
        "wastage_photos": photos[PHOTO_WASTAGE],
        "archive_integrity_errors": integrity_errors,
    }


# ==================== 快照（明文回滚点）====================


def _redact_dsn_password(text: str, dsn: str) -> str:
    """抹掉文本里可能出现的 DSN 密码。

    pg_dump 偶尔会把连接串回显进 stderr；错误信息会进更新作业日志、后台页面和
    运维报告，密码不能跟着走。
    """
    if not text or not dsn:
        return text
    match = re.search(r"://[^:/@]+:([^@]*)@", dsn)
    if match and match.group(1):
        text = text.replace(match.group(1), "***")
    return text


def _pg_dump_failure_hint(stderr: str) -> str:
    """把 pg_dump 的常见失败翻译成可执行的下一步。"""
    low = (stderr or "").lower()
    if "version mismatch" in low:
        return (
            "（pg_dump 版本低于服务端：镜像里的 postgresql-client 需与服务端同大版本，"
            "重建镜像后重试）"
        )
    if "password authentication failed" in low or "authentication" in low:
        return "（认证失败：核对 POSTGRES_DSN 的用户名/密码，以及 pg_hba.conf 是否已 reload）"
    if "could not connect" in low or "connection refused" in low or "could not translate host" in low:
        return "（连不上服务端：核对 DSN 的主机/端口与 postgres 容器状态）"
    if "permission denied" in low:
        return "（权限不足：确认该角色能读取全部表）"
    return ""


def _pg_dump_sync(dst_path: str) -> None:
    """用 pg_dump 导出整库（custom format）。

    选 custom format 而不是 plain SQL：它能配合 ``pg_restore`` 做单表/选择性恢复，
    也自带压缩。``--no-owner --no-acl`` 让备份在换用户/换机器的恢复场景下不报权限错。
    """
    dsn = os.environ.get("LUYUN_POSTGRES_DSN") or getattr(settings, "POSTGRES_DSN", "")
    if not dsn:
        raise RuntimeError("POSTGRES_DSN 未配置，无法备份 PostgreSQL")
    os.makedirs(os.path.dirname(dst_path), exist_ok=True)
    if os.path.exists(dst_path):
        os.unlink(dst_path)
    cmd = [
        "pg_dump",
        "--format=custom",
        "--no-owner",
        "--no-acl",
        "--file",
        dst_path,
        dsn,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    except FileNotFoundError as exc:
        raise RuntimeError(
            "未找到 pg_dump —— PostgreSQL 后端需要安装 postgresql-client"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("pg_dump 超时（1800s）") from exc
    if proc.returncode != 0:
        # 只脱敏密码，stderr 原文要带出来：否则现场只剩「退出码 1」，根因全靠猜。
        detail = _redact_dsn_password((proc.stderr or "").strip(), dsn)
        hint = _pg_dump_failure_hint(detail)
        message = f"pg_dump 失败（退出码 {proc.returncode}）"
        if detail:
            message = f"{message}：{detail}"
        if hint:
            message = f"{message} {hint}"
        raise RuntimeError(message)


# 整库恢复后重置 identity 序列：pg_restore 只灌数据，不动序列当前值，
# 不重置会让下一条 INSERT 撞主键（deploy/README.md 10.4 手工流程的最后一步）。
PG_SEQUENCE_RESET_SQL = """
DO $$
DECLARE r RECORD; seq TEXT;
BEGIN
  FOR r IN
    SELECT c.relname FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.relkind = 'r' AND n.nspname = 'public'
      AND EXISTS (SELECT 1 FROM pg_attribute a
                  WHERE a.attrelid = c.oid AND a.attname = 'id' AND a.attnum > 0)
  LOOP
    seq := pg_get_serial_sequence('public.' || quote_ident(r.relname), 'id');
    IF seq IS NOT NULL THEN
      EXECUTE format(
        'SELECT setval(%L, COALESCE((SELECT MAX(id) FROM public.%I), 1))',
        seq, r.relname);
    END IF;
  END LOOP;
END $$;
"""


def restore_pg_dump_sync(dump_path: str) -> None:
    """用 pg_restore 把整库 dump 灌回 PostgreSQL（覆盖当前库内容）。

    ``--clean --if-exists`` 会先 drop 再重建对象，因此调用方必须保证：
    恢复期间不再有人写库，恢复完成后重建数据库连接（drop/重建会让既有连接上的
    prepared statement 失效），并让当前后台会话失效（auth 表被一起替换）。

    失败时把 stderr 脱敏后原样带出；密码不落日志、也不进异常消息。
    """
    if not os.path.isfile(dump_path):
        raise RuntimeError("快照里没有 PostgreSQL 整库备份（app.pgdump）")
    dsn = os.environ.get("LUYUN_POSTGRES_DSN") or getattr(settings, "POSTGRES_DSN", "")
    if not dsn:
        raise RuntimeError("POSTGRES_DSN 未配置，无法恢复 PostgreSQL")
    if shutil.which("pg_restore") is None:
        raise RuntimeError(
            "未找到 pg_restore —— PostgreSQL 后端需要安装 postgresql-client"
        )
    cmd = [
        "pg_restore",
        "--clean",
        "--if-exists",
        "--no-owner",
        "--no-acl",
        "-d",
        dsn,
        dump_path,
    ]
    logger.warning("⏮ [审计] 开始 PostgreSQL 整库恢复（会 drop 并重建对象）: %s", dump_path)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("pg_restore 超时（3600s）") from exc
    if proc.returncode != 0:
        detail = _redact_dsn_password((proc.stderr or "").strip(), dsn)
        message = f"pg_restore 失败（退出码 {proc.returncode}）"
        if detail:
            message = f"{message}：{detail}"
        message = (
            f"{message}。当前库可能处于部分恢复状态，"
            "请用恢复前自动生成的那份本机回滚快照重试，或按 deploy/README.md 手工恢复"
        )
        raise RuntimeError(message)

    # 序列跟上数据：失败只告警，不回滚已经完成的整库恢复
    if _pg_psql_rows(PG_SEQUENCE_RESET_SQL) is None:
        logger.warning("⚠️ 整库恢复完成，但 identity 序列重置失败（新写入可能撞主键）")
    logger.warning("✅ [审计] PostgreSQL 整库恢复完成")


def _pg_dump_with_progress(
    dst_path: str,
    on_bytes: Callable[[int], None],
    interval: float = 0.3,
) -> None:
    """跑 pg_dump，边跑边报"已写入多少字节"。

    pg_dump 没有进度输出，custom format 的总量事先也不知道——所以这里不给百分比，
    只盯输出文件大小：界面显示「正在导出业务数据… 12.3 MB」，比一直转圈诚实。
    """
    dsn = os.environ.get("LUYUN_POSTGRES_DSN") or getattr(settings, "POSTGRES_DSN", "")
    if not dsn:
        raise RuntimeError("POSTGRES_DSN 未配置，无法备份 PostgreSQL")
    os.makedirs(os.path.dirname(dst_path) or ".", exist_ok=True)
    if os.path.exists(dst_path):
        os.unlink(dst_path)
    cmd = [
        "pg_dump",
        "--format=custom",
        "--no-owner",
        "--no-acl",
        "--file",
        dst_path,
        dsn,
    ]
    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True
        )
    except FileNotFoundError as exc:
        raise RuntimeError(
            "未找到 pg_dump —— PostgreSQL 后端需要安装 postgresql-client"
        ) from exc

    deadline = time.time() + 1800
    stderr_text = ""
    try:
        while proc.poll() is None:
            try:
                on_bytes(os.path.getsize(dst_path))
            except OSError:
                pass
            if time.time() > deadline:
                proc.kill()
                raise RuntimeError("pg_dump 超时（1800s）")
            time.sleep(interval)
        stderr_text = proc.communicate()[1] or ""
    finally:
        if proc.poll() is None:
            proc.kill()

    try:
        on_bytes(os.path.getsize(dst_path))
    except OSError:
        pass

    if proc.returncode != 0:
        # 只脱敏密码，stderr 原文要带出来：否则现场只剩「退出码 1」，根因全靠猜。
        detail = _redact_dsn_password(stderr_text.strip(), dsn)
        hint = _pg_dump_failure_hint(detail)
        message = f"pg_dump 失败（退出码 {proc.returncode}）"
        if detail:
            message = f"{message}：{detail}"
        if hint:
            message = f"{message} {hint}"
        raise RuntimeError(message)


async def export_pg_dump_to_file(
    dst_path: str,
    progress: Optional[Callable[[int], None]] = None,
) -> None:
    """把整个 PostgreSQL 库打成 custom-format dump **直接写进 dst_path**。

    导出任务走这条：pg_dump 只能写文件，落到磁盘后由 tar 流式读走，中间不经过内存。
    ``progress(已写字节)`` 可选，用来让界面显示"导出了多少"。
    """
    if progress is None:
        await asyncio.to_thread(_pg_dump_sync, dst_path)
        return
    await asyncio.to_thread(_pg_dump_with_progress, dst_path, progress)


async def export_pg_dump_bytes() -> Optional[bytes]:
    """把整个 PostgreSQL 库打成 custom-format dump 的字节串。

    这是导出包里的「业务数据」成员（``app.pgdump``）。dump 走临时文件：
    pg_dump 只能写文件，不产出 stdout 流。
    """
    fd, tmp_path = tempfile.mkstemp(suffix=".pgdump", prefix="luyun-export-")
    os.close(fd)
    try:
        await asyncio.to_thread(_pg_dump_sync, tmp_path)
        with open(tmp_path, "rb") as handle:
            return handle.read()
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


async def notify_log_storage_reconnect() -> None:
    """整库恢复时通知日志存储换一条连接。

    ``services/log_storage.py`` 自己建了**第二条** ``PgConnection``（理由见它的
    ``_connect``：日志是高频后台写入，不想和业务查询互相排队）。两条恢复路径都
    只关自己注入的那个 ``db``，碰不到这条连接；而 ``pg_restore --clean`` 会 drop
    并重建 ``logs`` 表，于是恢复期间它的写入只能走「丢当批 + 置降级」，恢复完成后
    第一批日志白丢。恢复流程在 ``db.close()`` 之后、``pg_restore`` 之前叫一次这里，
    两个连接的断开窗口就对齐了。

    **不抛**：日志是尽力而为的旁路，通知失败只置它的降级标记，不能挡住恢复。

    抽成具名函数是为了让编排可测：真实现里的 ``pg_restore`` 在测试进程里被
    ``tests/conftest.py`` 换成替身（共享测试库不能被整库覆盖），所以「有没有通知」
    这件事只能在单独的函数上钉住——见 ``tests/test_backup_restore_flow.py``。
    """
    from services.log_storage import log_storage

    await log_storage.reconnect()


class RestoreReconnectError(RuntimeError):
    """整库恢复已经落到库里，但业务连接没能接回来（DATA-01）。

    这是一种**必须被说出来**的终态：库被 ``pg_restore --clean`` 换过了，进程手里的
    连接却是断的——接口会持续失败，而「请稍后重试」永远不会自己好。调用方据此把
    响应/作业结果标成「已恢复但连接未接回」，并给出可执行的出路（重启应用）。
    """


class RestoreNotAppliedError(RuntimeError):
    """整库恢复**没有成功**（``pg_restore`` 退出码非 0），且连接也没能接回来（T2-V1）。

    两种终态的出路完全相反，绝不能共用一句话：:class:`RestoreReconnectError` 说的是
    「数据已经回来了，重启应用接着用、不需要再恢复」；这一类说的是「数据没回来，
    重启后必须**重新恢复一次**」。把后者说成前者，运维会照提示跳过重新恢复。
    """


# 恢复/导出的临时 dump 前缀（SEC-08）：进程被 kill 时 finally 跑不到，dump 会留在
# 系统临时目录里。恢复入口与冷备入口都会先扫一遍，按前缀 + mtime 清掉过期的那些。
RESTORE_TMP_PREFIX = "luyun-restore-"
RESTORE_TMP_PREFIXES = (RESTORE_TMP_PREFIX, "luyun-export-")
# 正在进行的恢复可能写着一份大 dump：只有超过这个年龄的才当作残留。
RESTORE_TMP_MAX_AGE_SECONDS = 6 * 3600


def sweep_stale_restore_dumps(
    *,
    max_age_seconds: float = RESTORE_TMP_MAX_AGE_SECONDS,
    now: Optional[float] = None,
    tmp_dir: Optional[str] = None,
) -> List[str]:
    """清理进程被杀后残留的临时 dump，返回被删掉的路径（SEC-08）。

    判据只有「前缀 + mtime 够老」两条：前缀认得出是我们写的，年龄保证不会误删另一
    个进程正在写入的 dump。清理本身尽力而为——删不掉只记 warning，绝不打断恢复或
    冷备。调用时机（都在进程内、都发生在真正需要临时目录之前）：

    - 整库恢复开始前（见 :func:`restore_app_pg_from_bytes`）；
    - 冷备脚本启动时（``scripts/cold_backup.py``，宿主机定时任务）；
    - 应用启动期由 ``main.py`` 的 lifespan 调一次（业务循环起来之前，T2-V2）：
      上一次进程被强杀留下的 dump 由此在下一次启动时清掉。
    """
    import time as _time

    root = Path(tmp_dir) if tmp_dir else Path(tempfile.gettempdir())
    reference = _time.time() if now is None else now
    removed: List[str] = []
    if not root.is_dir():
        return removed
    for entry in sorted(root.iterdir()):
        name = entry.name or ""
        if not name.startswith(RESTORE_TMP_PREFIXES):
            continue
        try:
            age = reference - entry.stat().st_mtime
        except OSError:
            continue
        if age < max_age_seconds:
            continue
        try:
            entry.unlink()
        except OSError as exc:  # 尽力而为：删不掉不影响本次恢复
            logger.warning("⚠️ 残留临时 dump 清理失败（%s）: %s", entry, exc)
            continue
        removed.append(str(entry))
    if removed:
        logger.warning(
            "🧹 清理了 %d 份残留的临时 dump（多半是上次恢复/导出被强杀留下的）: %s",
            len(removed),
            "、".join(removed),
        )
    return removed


async def snapshot_auth_rows(db) -> Dict[str, List[dict]]:
    """读出当前管理员账号/会话/token，供整库恢复后写回。"""
    from db_core.schema import AUTH_PHYSICAL_TABLES

    conn = getattr(db, "_conn", None)
    if conn is None:
        return {}
    snapshot: Dict[str, List[dict]] = {}
    for table in AUTH_PHYSICAL_TABLES:
        try:
            cursor = await conn.cursor()
            await cursor.execute(f'SELECT * FROM "{table}"')
            rows = await cursor.fetchall()
            snapshot[table] = [dict(row) for row in rows]
            await cursor.close()
        except Exception as exc:  # noqa: BLE001 - 缺表/权限问题不该阻断恢复
            logger.warning("恢复前读取 %s 失败，恢复后当前登录凭据可能回退: %s", table, exc)
    return snapshot


async def restore_auth_rows(db, snapshot: Dict[str, List[dict]]) -> bool:
    """把恢复前留存的管理员登录数据写回（先清后插，保持外键顺序）。"""
    if not snapshot:
        return False
    from db_core.schema import AUTH_PHYSICAL_TABLES

    conn = getattr(db, "_conn", None)
    if conn is None:
        return False
    try:
        for table in reversed(AUTH_PHYSICAL_TABLES):
            if table not in snapshot:
                continue
            cursor = await conn.cursor()
            await cursor.execute(f'DELETE FROM "{table}"')
            await cursor.close()
        for table in AUTH_PHYSICAL_TABLES:
            rows = snapshot.get(table) or []
            if not rows:
                continue
            columns = list(rows[0].keys())
            column_sql = ", ".join(f'"{name}"' for name in columns)
            placeholders = ", ".join("?" for _ in columns)
            cursor = await conn.cursor()
            for row in rows:
                await cursor.execute(
                    f'INSERT INTO "{table}" ({column_sql}) VALUES ({placeholders})',
                    tuple(row.get(name) for name in columns),
                )
            await cursor.close()
        await conn.commit()
        logger.warning("✅ 整库恢复后已写回当前管理员登录数据")
        return True
    except Exception as exc:  # noqa: BLE001 - 写回失败不应把数据恢复判成失败
        logger.error("整库恢复后写回管理员登录数据失败（管理员需重新登录）: %s", exc)
        try:
            await conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        return False


async def restore_app_pg_from_bytes(db, dump_bytes: bytes) -> bool:
    """用整库 dump 覆盖当前 PostgreSQL（``pg_restore --clean``）。

    调用方负责前置快照与恢复后的会话失效。这里只管两件必须有的事：

    - **先断开我们自己的连接**：``--clean`` 要 drop 并重建对象，我方的未提交事务
      会持表锁让 drop 卡住；
    - **再把连接接回来**：恢复失败时后台还要能报错、能重试（连接留着的话其上的
      prepared statement 也已失效）。

    接回来这件事**有返回值，且必须检查**（DATA-01）：``db.connect()`` 失败时进程会
    停在「连接是断的」，以前那个返回值被丢掉，响应只说「恢复失败」，人看不到
    「重试也不会好」。失败时按恢复本身成没成分两种终态（T2-V1）：

    - 恢复成功、只是连接接不回来 → :class:`RestoreReconnectError`（数据已经在库里，
      重启应用即可，不需要再恢复一次）；
    - ``pg_restore`` 自己失败（退出码非 0）、连接也没接回来 →
      :class:`RestoreNotAppliedError`（数据没回来，重启后必须**重新恢复一次**）。

    两种终态的出路相反，绝不能让响应或日志把后者说成前者。

    整库替换，没有「合并导入」这种粒度：``pg_restore --clean`` 是库级操作。
    """
    # 整库恢复会连管理员账号/会话/token 一起换掉：恢复包可能是几天前的，
    # 直接灌回去会让当前操作人被自己的旧密码锁在门外。先留一份当前 auth 数据，
    # 恢复成功后写回（失败只降级为「需要重新登录」，不阻断数据恢复）。
    auth_snapshot = await snapshot_auth_rows(db)
    # SEC-08：先把上次被强杀留下的残留 dump 扫掉，再写自己这一份。
    sweep_stale_restore_dumps()
    fd, tmp_path = tempfile.mkstemp(suffix=".pgdump", prefix=RESTORE_TMP_PREFIX)
    os.close(fd)
    try:
        with open(tmp_path, "wb") as handle:
            handle.write(dump_bytes)
        await db.close()
        await notify_log_storage_reconnect()
        restore_error: Optional[BaseException] = None
        try:
            await asyncio.to_thread(restore_pg_dump_sync, tmp_path)
        except BaseException as exc:  # noqa: BLE001 - 含取消：先记下，重连完再抛
            restore_error = exc
        # 无论恢复成败都要把连接接回来；接不回来时要分清「库已经换好了」和
        # 「pg_restore 根本没成功」——两者的出路相反（T2-V1）。
        reconnected = await db.connect()
        if not reconnected:
            if restore_error is not None:
                raise RestoreNotAppliedError(
                    "整库恢复未成功（pg_restore 失败），且数据库连接未能接回："
                    "本次恢复未生效、备份里的数据没有恢复到位，"
                    "重启应用后请重新执行一次恢复"
                ) from restore_error
            raise RestoreReconnectError(
                "整库恢复已执行，但数据库连接未能接回：应用此刻连不上库，重试也不会自愈"
            ) from restore_error
        if restore_error is not None:
            raise restore_error
        return await restore_auth_rows(db, auth_snapshot)
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def _scan_capture_members(
    root: Optional[Path] = None,
    wastage_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """照片收集兜底：直接扫目录，不查库。

    ``_write_snapshot_photos_pg`` 在分类不可用（psql 缺失 / 查询失败）时退到这里：
    照片全部落在目录里，恢复也是整目录写回。多带上几个孤儿文件（库里已删、
    磁盘未清）比漏带业务照片安全得多——但清单会标 ``unclassified``，不假装分成了
    标准 / 其它两类。

    扫**两个**目录：卫生照片在 ``hygiene-captures/``（兜底时全部计入其它照片），
    损耗照片在 ``wastage-captures/``（计入损耗照片——它们的恢复目录不同，混进
    「其它照片」会被写到卫生目录里去）。
    """
    layout = (
        (PHOTO_OTHER, Path(root) if root is not None else get_hygiene_capture_root()),
        (
            PHOTO_WASTAGE,
            Path(wastage_root) if wastage_root is not None else get_wastage_capture_root(),
        ),
    )
    members: Dict[str, bytes] = {}
    sources: Dict[str, Path] = {}
    per_kind: Dict[str, Dict[str, Any]] = {}
    for kind, base in layout:
        kind_dir = PHOTO_MEMBER_DIRS[kind]
        count = 0
        total_bytes = 0
        digest = hashlib.sha256()
        if base.is_dir():
            for entry in sorted(base.iterdir()):
                if not entry.is_file():
                    continue
                try:
                    data = entry.read_bytes()
                except OSError:
                    continue
                name = f"{kind_dir}/{entry.name}"
                members[name] = data
                sources[name] = entry
                digest.update(name.encode("utf-8"))
                digest.update(b"\0")
                digest.update(data)
                count += 1
                total_bytes += len(data)
        per_kind[kind] = {
            "count": count,
            "bytes": total_bytes,
            "sha256": digest.hexdigest(),
        }
    return {
        "members": members,
        "sources": sources,
        "manifest": {
            PHOTO_STANDARD: {"count": 0, "bytes": 0},
            PHOTO_OTHER: per_kind[PHOTO_OTHER],
            PHOTO_WASTAGE: per_kind[PHOTO_WASTAGE],
        },
        "missing": {PHOTO_STANDARD: [], PHOTO_OTHER: [], PHOTO_WASTAGE: []},
    }


def _link_or_copy(src: Path, dst: Path) -> None:
    """照片文件内容不可变，优先硬链接复用；失败时退回复制。"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        return
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def _pg_psql_rows(sql: str) -> Optional[List[List[str]]]:
    """用 psql 同步查询 PG（DSN 与 pg_dump 同一来源）。

    返回每行的列列表；psql 缺失或查询失败返回 ``None``（调用方退化为目录扫描）；
    表不存在按「没有这类照片」返回空列表（旧库 / 未启用卫生模块属正常情况）。
    """
    dsn = os.environ.get("LUYUN_POSTGRES_DSN") or getattr(settings, "POSTGRES_DSN", "")
    if not dsn or shutil.which("psql") is None:
        return None
    cmd = ["psql", dsn, "-At", "-F", "\t", "-c", sql]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("照片分类查询执行失败，退化为目录扫描: %s", exc)
        return None
    if proc.returncode != 0:
        detail = (proc.stderr or "").strip()
        if "does not exist" in detail or "不存在" in detail:
            return []
        logger.warning(
            "照片分类查询失败，退化为目录扫描: %s",
            _redact_dsn_password(detail[:200], dsn),
        )
        return None
    return [line.split("\t") for line in (proc.stdout or "").splitlines() if line.strip()]


def _classify_capture_ids_pg() -> Optional[Dict[str, List[str]]]:
    """同步版分类：psql 查业务库，按库引用把 capture_id 分成标准图 / 其它照片 / 损耗照片。

    快照创建是同步路径（更新作业在独立进程里跑，没有事件循环可用），所以这里用
    ``psql`` 而不是 ``DatabaseManager``；SQL 与 :func:`classify_hygiene_capture_ids`
    共用同一批常量，口径一致（标准图优先、派生图跟随源图）。
    恢复端按类别写回各自的目录，因此分类同时决定清单与覆盖结论。
    """
    standard: set = set()
    other: set = set()
    wastage: set = set()
    for sql in _STANDARD_PHOTO_QUERIES:
        rows = _pg_psql_rows(sql)
        if rows is None:
            return None
        standard.update(row[0] for row in rows if row and row[0])
    for sql in _OTHER_PHOTO_QUERIES:
        rows = _pg_psql_rows(sql)
        if rows is None:
            return None
        other.update(row[0] for row in rows if row and row[0])
    for sql in _WASTAGE_PHOTO_QUERIES:
        rows = _pg_psql_rows(sql)
        if rows is None:
            return None
        wastage.update(row[0] for row in rows if row and row[0])
    # 一张照片同时被两类引用时标准图优先（与异步分类口径一致）
    other -= standard
    wastage -= standard
    wastage -= other

    variants = _pg_psql_rows(_VARIANT_QUERY)
    if variants is None:
        return None
    for row in variants:
        if len(row) < 2 or not row[1]:
            continue
        source_id, variant_id = row[0], row[1]
        if source_id in standard:
            standard.add(variant_id)
        elif source_id in other:
            other.add(variant_id)
        elif source_id in wastage:
            wastage.add(variant_id)

    return {
        PHOTO_STANDARD: sorted(standard),
        PHOTO_OTHER: sorted(other),
        PHOTO_WASTAGE: sorted(wastage),
    }


def _write_snapshot_photos_pg(snap_dir: Path) -> Dict[str, Any]:
    """照片入快照：按库引用分类，文件以硬链接（或复制）落盘。

    psql 不可用 / 查询失败时退化为「目录扫描 + 全部计入其它照片」，并把
    ``unclassified`` 标出来：标准图恒为 0 是「没分类」，不是「本来就没有」。
    """
    classified = _classify_capture_ids_pg()
    if classified is None:
        logger.warning(
            "PG 照片分类不可用（psql 缺失或查询失败），退化为目录扫描：照片全部计入其它照片"
        )
        return _write_snapshot_photos_scan(snap_dir)

    manifest: Dict[str, Any] = {}
    missing: Dict[str, List[str]] = {}
    for kind in (PHOTO_STANDARD, PHOTO_OTHER, PHOTO_WASTAGE):
        root = photo_capture_root(kind)
        blobs, gone = collect_photo_blobs(root, classified[kind])
        if gone:
            missing[kind] = gone
        for capture_id, data in blobs.items():
            target = snap_dir / PHOTO_MEMBER_DIRS[kind] / capture_id
            target.parent.mkdir(parents=True, exist_ok=True)
            _link_or_copy(root / capture_id, target)
        digest = hashlib.sha256()
        for capture_id in sorted(blobs):
            digest.update(capture_id.encode("utf-8"))
            digest.update(b"\0")
            digest.update(blobs[capture_id])
        manifest[kind] = {
            "count": len(blobs),
            "bytes": sum(len(blob) for blob in blobs.values()),
            "sha256": digest.hexdigest(),
            "referenced": len(classified[kind]),
            "missing": len(gone),
            "written": len(blobs),
            "unclassified": False,
        }
    return {"manifest": manifest, "missing": missing}


def _write_snapshot_photos_scan(snap_dir: Path) -> Dict[str, Any]:
    """目录扫描兜底：两个 capture 目录里的文件平铺存放，按目录归类别。"""
    collected = _scan_capture_members()
    manifest: Dict[str, Any] = {}
    for kind in (PHOTO_STANDARD, PHOTO_OTHER, PHOTO_WASTAGE):
        prefix = PHOTO_MEMBER_DIRS[kind] + "/"
        written = 0
        for name, source in collected["sources"].items():
            if not name.startswith(prefix):
                continue
            _link_or_copy(source, snap_dir / name)
            written += 1
        entry = dict(collected["manifest"].get(kind) or {})
        entry["count"] = written
        entry["written"] = written
        entry["unclassified"] = True
        manifest[kind] = entry
    return {
        "manifest": manifest,
        "missing": {k: v for k, v in collected["missing"].items() if v},
    }


def photo_consistency(
    manifest: Dict[str, Any],
    missing: Dict[str, List[str]],
) -> Dict[str, Any]:
    """照片完整度：库引用了、但**备份创建时源磁盘上就已经没有**的文件。

    这**不是**「这份备份坏了」：照片是逐个 ``_link_or_copy`` 落盘的，拷贝失败会
    直接抛错、快照根本建不出来。能走到这里的缺失说明源文件本来就不在，因此
    ``blocking=False`` —— 恢复数据不该被它拦下（页面上只作警告展示）。
    """
    labels = {
        PHOTO_STANDARD: CONTENT_LABELS[CONTENT_STANDARD_PHOTOS],
        PHOTO_OTHER: CONTENT_LABELS[CONTENT_OTHER_PHOTOS],
        PHOTO_WASTAGE: CONTENT_LABELS[CONTENT_WASTAGE_PHOTOS],
    }
    messages: List[str] = []
    missing_total = 0
    for kind in (PHOTO_STANDARD, PHOTO_OTHER, PHOTO_WASTAGE):
        gone = missing.get(kind) or []
        missing_total += len(gone)
        if gone:
            messages.append(
                f"{labels[kind]}有 {len(gone)} 个文件在源磁盘上已缺失（备份里没有，恢复后仍缺）"
            )
    return {
        "ok": not messages,
        "blocking": False,
        "missing_total": missing_total,
        "errors": messages,
        "standard": manifest.get(PHOTO_STANDARD, {}),
        "other": manifest.get(PHOTO_OTHER, {}),
        "wastage": manifest.get(PHOTO_WASTAGE, {}),
    }


def create_restore_snapshot(
    cred_file_path: str,
    *,
    provenance: str = PROVENANCE_MANUAL,
    include_photos: bool = True,
    keep: Optional[int] = None,
) -> str:
    """创建本机回滚快照（整库 dump + 凭据 + 采集状态 + 三类照片），按保留配置清理旧快照。

    ``provenance`` 标注这次快照是谁在什么场景下建的，供清理保护与页面展示识别。
    ``keep`` 为 ``None`` 时使用保留配置中的本机回滚快照份数。

    业务数据只有一条路径：整库 ``pg_dump``（成员 ``app.pgdump``）；配方表在同一个
    库里，因此不再单独导出 ``recipes.db``。这里保持**同步**：更新作业是独立进程
    （无事件循环、不持有 DatabaseManager），升级前必须能建出这份快照。
    """
    ts = datetime.now(CHINA_TZ).strftime("%Y%m%d_%H%M%S")
    snap_dir = _snapshot_root() / ts
    snap_dir.mkdir(parents=True, exist_ok=True)

    contents: List[str] = []
    _pg_dump_sync(str(snap_dir / "app.pgdump"))
    contents.append(CONTENT_APP_PG)
    # 运行配置存在同一个库的 app_settings 表里，随整库 dump 一并带走
    contents.append(CONTENT_RUNTIME)

    if os.path.isfile(cred_file_path):
        dest = snap_dir / "credentials.enc"
        shutil.copy2(cred_file_path, dest)
        try:
            os.chmod(dest, 0o600)
        except OSError:
            pass
        contents.append(CONTENT_CREDENTIALS)

    key_file_path = Path(cred_file_path).parent / ".cred_key"
    if os.path.isfile(key_file_path):
        dest_key = snap_dir / ".cred_key"
        shutil.copy2(key_file_path, dest_key)
        try:
            os.chmod(dest_key, 0o600)
        except OSError:
            pass

    # 更新用的 GitHub 凭据：与 POS 凭据同属「凭据」类别，回滚时一起换回去，
    # 否则换机/回滚后「系统更新」页要重新申请 PAT。
    github_cred = get_github_release_credential_path()
    if github_cred.is_file():
        dest_gh = snap_dir / github_cred.name
        shutil.copy2(github_cred, dest_gh)
        try:
            os.chmod(dest_gh, 0o600)
        except OSError:
            pass
        if CONTENT_CREDENTIALS not in contents:
            contents.append(CONTENT_CREDENTIALS)

    # 采集状态：库回滚时这两份文件必须一起回滚，否则采集器的差分基线比库新，
    # 恢复后到当前的订单会漏采。
    run_state = collect_run_state()
    if any(value is not None for value in run_state.values()):
        (snap_dir / "run_state.json").write_text(
            json.dumps(run_state, ensure_ascii=False, default=str), encoding="utf-8"
        )
        contents.append(CONTENT_SCRAPER_STATE)

    photo_info: Dict[str, Any] = {
        "manifest": {},
        "missing": {},
    }
    consistency: Optional[dict] = None
    if include_photos:
        photo_info = _write_snapshot_photos_pg(snap_dir)
        manifest = photo_info["manifest"]
        for kind, content_key in (
            (PHOTO_STANDARD, CONTENT_STANDARD_PHOTOS),
            (PHOTO_OTHER, CONTENT_OTHER_PHOTOS),
            (PHOTO_WASTAGE, CONTENT_WASTAGE_PHOTOS),
        ):
            if int(manifest.get(kind, {}).get("written") or 0) > 0:
                contents.append(content_key)
        consistency = photo_consistency(manifest, photo_info["missing"])

    meta = {
        "ts": ts,
        "created_at": datetime.now(CHINA_TZ).isoformat(),
        "provenance": provenance,
        "contents": contents,
        "photos": photo_info["manifest"],
        "files": sorted(
            str(p.relative_to(snap_dir))
            for p in snap_dir.rglob("*")
            if p.is_file()
        ),
    }
    if consistency is not None:
        meta["consistency"] = consistency
    if photo_info["missing"]:
        meta["photos_missing"] = photo_info["missing"]
    (snap_dir / "snapshot_meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    _prune_old_snapshots(keep=keep)
    logger.info("📸 [审计] 已创建回滚快照 ts=%s 来由=%s", ts, provenance)
    return ts


def _snapshot_keep_default() -> int:
    """快照保留份数的默认值；运行配置不可读时退回同一个常量。"""
    try:
        from services import backup_retention

        return backup_retention.cache_get().snapshot_keep
    except Exception:
        return backup_retention.SNAPSHOT_KEEP_DEFAULT


def _prune_old_snapshots(keep: Optional[int] = None) -> None:
    """按清理计划删除超出保留份数的本机回滚快照（受保护项不动）。"""
    plan = plan_snapshot_cleanup(keep)
    for entry in plan["delete"]:
        shutil.rmtree(_snapshot_root() / entry["ts"], ignore_errors=True)


def _protected_snapshot_names(dirs: List[Path]) -> set:
    """永不自动清理：更新作业前快照 + 最近一份。"""
    protected: set = set()
    if not dirs:
        return protected
    protected.add(dirs[0].name)
    for snap_dir in dirs:
        meta = _read_snapshot_meta(snap_dir)
        if meta.get("provenance") == PROVENANCE_PRE_UPDATE:
            protected.add(snap_dir.name)
    return protected


def _split_by_retention(
    dirs: List[Path],
    limit: int,
    protected_names: set,
) -> tuple:
    """按保留份数把「最新在前」的备份点目录切成 ``(kept, delete)``。

    唯一规则，预览与实际清理共用：从最新往旧遍历，受保护项永远保留；
    非受保护项在总保留数未达 ``keep`` 前保留，其余进入删除集合。受保护项多于
    ``keep`` 时总数会超过 ``keep``——这是「永不自动删」的必然结果，预览会如实列出。
    """
    kept: List[Path] = []
    delete: List[Path] = []
    for entry in dirs:
        if entry.name in protected_names or len(kept) < max(0, limit):
            kept.append(entry)
        else:
            delete.append(entry)
    return kept, delete


def plan_snapshot_cleanup(keep: Optional[int] = None) -> Dict[str, Any]:
    """本机回滚快照的清理计划（预览与实际删除的唯一来源）。"""
    limit = _snapshot_keep_default() if keep is None else int(keep)
    root = _snapshot_root()
    dirs = (
        sorted(
            [
                d
                for d in root.iterdir()
                if d.is_dir() and SNAPSHOT_DIR_NAME_RE.match(d.name)
            ],
            key=lambda p: p.name,
            reverse=True,
        )
        if root.is_dir()
        else []
    )
    protected_names = _protected_snapshot_names(dirs)
    kept, delete = _split_by_retention(dirs, limit, protected_names)

    def _entry(snap_dir: Path, protected: bool) -> Dict[str, Any]:
        meta = _read_snapshot_meta(snap_dir)
        provenance = meta.get("provenance") or PROVENANCE_MANUAL
        entry: Dict[str, Any] = {
            "ts": snap_dir.name,
            # 清理时用来复核「要删的还是预览时那一个」；不含用户输入。
            "path": str(snap_dir),
            "created_at": meta.get("created_at"),
            "size_bytes": _dir_size(snap_dir),
            "provenance": provenance,
            "provenance_label": PROVENANCE_LABELS.get(provenance, "手动"),
            "protected": protected,
        }
        if protected:
            entry["reason"] = (
                "更新前快照，永不自动清理"
                if provenance == PROVENANCE_PRE_UPDATE
                else "最近一份备份点，永不自动清理"
            )
        return entry

    return {
        "keep": max(0, limit),
        "kept": [d.name for d in kept],
        "protected": [_entry(d, True) for d in dirs if d.name in protected_names],
        "delete": [_entry(d, False) for d in delete],
    }


def _read_snapshot_meta(snap_dir: Path) -> dict:
    meta_path = snap_dir / "snapshot_meta.json"
    if not meta_path.is_file():
        return {}
    try:
        parsed = json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _dir_size(path: Path) -> Optional[int]:
    """统计目录内文件总字节数；有一项读不到就返回 None。

    以前这里吞掉 OSError、返回「已知文件的部分和」，页面会把一份不完整的体积
    当成真实体积汇报（还会让清理预览少报）——读不全就如实说不知道。
    """
    total = 0
    failed = False
    try:
        for entry in path.rglob("*"):
            try:
                if entry.is_file():
                    total += entry.stat().st_size
            except OSError:
                failed = True
    except OSError:
        return None
    return None if failed else total


def list_snapshots() -> List[dict]:
    """列出本地快照（时间倒序），带上介质、来由、体积与覆盖内容。"""
    root = _snapshot_root()
    if not root.is_dir():
        return []

    items: List[dict] = []
    for snap_dir in root.iterdir():
        if not snap_dir.is_dir():
            continue
        if not SNAPSHOT_DIR_NAME_RE.match(snap_dir.name):
            # 不是快照命名：人工放进去的目录、旧版遗留、误建目录都不该出现在可恢复清单里
            logger.warning("跳过不是快照的目录：%s", snap_dir)
            continue
        meta = _read_snapshot_meta(snap_dir)
        meta_ok = bool(meta)
        if not meta_ok:
            logger.warning("快照元数据缺失或无法解析：%s", snap_dir / "snapshot_meta.json")
        try:
            files = sorted(
                str(p.relative_to(snap_dir))
                for p in snap_dir.rglob("*")
                if p.is_file()
            )
        except OSError as exc:
            logger.warning("快照文件清单读取失败：%s（%s）", snap_dir, exc)
            files = []
        size_bytes = _dir_size(snap_dir)
        mtime_fallback = False
        created_at = meta.get("created_at")
        if not isinstance(created_at, str) or not created_at:
            try:
                created_at = datetime.fromtimestamp(
                    snap_dir.stat().st_mtime, tz=CHINA_TZ
                ).isoformat()
            except OSError:
                created_at = ""
            mtime_fallback = True
        contents = meta.get("contents")
        contents_inferred = not isinstance(contents, list)
        if contents_inferred:
            # 旧快照没有覆盖内容清单：按文件推断，缺项留给备份点层标注
            contents = _infer_snapshot_contents(files)
        items.append({
            "ts": snap_dir.name,
            "created_at": created_at,
            "size_bytes": size_bytes,
            "size_unknown": size_bytes is None,
            "meta_ok": meta_ok,
            "invalid": not meta_ok,
            "mtime_fallback": mtime_fallback,
            "contents_inferred": contents_inferred,
            "files": files,
            "provenance": meta.get("provenance"),
            "contents": contents,
            "photos": meta.get("photos") or {},
            "photos_missing": meta.get("photos_missing") or {},
            "row_counts": meta.get("row_counts") or {},
            "consistency": meta.get("consistency"),
        })

    items.sort(key=lambda x: x["ts"], reverse=True)
    return items


def list_unknown_snapshot_dirs() -> List[dict]:
    """列出快照根目录下**无法识别**的子目录，只展示、不删除。

    名字不是 ``YYYYMMDD_HHMMSS`` 的目录可能是人工放的资料、旧版遗留或误建目录：
    它们不能出现在可恢复清单里（否则会被当成备份点），但也不该悄悄消失——店长
    需要知道这份磁盘占用是谁。体积读不到时 ``size_bytes=None``，由页面显示「体积未知」。
    """
    root = _snapshot_root()
    if not root.is_dir():
        return []
    try:
        entries = list(root.iterdir())
    except OSError as exc:
        logger.warning("读取快照根目录失败：%s（%s）", root, exc)
        return []
    items: List[dict] = []
    for snap_dir in entries:
        try:
            if not snap_dir.is_dir() or SNAPSHOT_DIR_NAME_RE.match(snap_dir.name):
                continue
        except OSError:
            continue
        size_bytes = _dir_size(snap_dir)
        items.append({
            "name": snap_dir.name,
            "path": str(snap_dir),
            "size_bytes": size_bytes,
            "size_unknown": size_bytes is None,
            "reason": "目录名不符合快照格式（应为 YYYYMMDD_HHMMSS）",
        })
    items.sort(key=lambda x: x["name"], reverse=True)
    return items


def _infer_snapshot_contents(files: Sequence[str]) -> List[str]:
    contents: List[str] = []
    names = set(files)
    if "app.db" in names:
        contents.append(CONTENT_APP_DB)
        contents.append(CONTENT_RUNTIME)
    if "app.pgdump" in names:
        contents.append(CONTENT_APP_PG)
        contents.append(CONTENT_RUNTIME)
    if "recipes.db" in names:
        contents.append(CONTENT_RECIPES)
    if "credentials.enc" in names or "github_release.enc" in names:
        contents.append(CONTENT_CREDENTIALS)
    if "run_state.json" in names:
        contents.append(CONTENT_SCRAPER_STATE)
    if any(f.startswith(PHOTO_MEMBER_DIRS[PHOTO_STANDARD] + "/") for f in files):
        contents.append(CONTENT_STANDARD_PHOTOS)
    if any(f.startswith(PHOTO_MEMBER_DIRS[PHOTO_OTHER] + "/") for f in files):
        contents.append(CONTENT_OTHER_PHOTOS)
    if any(f.startswith(PHOTO_MEMBER_DIRS[PHOTO_WASTAGE] + "/") for f in files):
        contents.append(CONTENT_WASTAGE_PHOTOS)
    return contents


def restore_snapshot_photos(ts: str, kinds: Sequence[str]) -> Dict[str, int]:
    """把快照里的指定照片类别复制回运行实例，返回各类恢复数量。

    三类照片各回各的目录：卫生两类回 ``hygiene-captures/``，损耗回
    ``wastage-captures/``（见 :func:`photo_capture_root`）。
    """
    snap_dir = _snapshot_root() / ts
    restored: Dict[str, int] = {}
    for kind in kinds:
        member_dir = PHOTO_MEMBER_DIRS.get(kind)
        if member_dir is None:
            continue
        root = photo_capture_root(kind)
        root.mkdir(parents=True, exist_ok=True)
        src_dir = snap_dir / member_dir
        count = 0
        if src_dir.is_dir():
            for src in src_dir.iterdir():
                if not src.is_file():
                    continue
                dst = root / src.name
                try:
                    if not dst.exists():
                        shutil.copy2(src, dst)
                    count += 1
                except OSError:
                    logger.warning("恢复照片失败（%s）: %s", kind, src)
        restored[kind] = count
    return restored


# ==================== 导出备份侧车清单 ====================

def export_sidecar_path(archive_path: Path) -> Path:
    return archive_path.with_suffix(archive_path.suffix + ".json")


def write_export_sidecar(archive_path: Path, meta: dict) -> None:
    payload = {
        "name": archive_path.name,
        "size_bytes": archive_path.stat().st_size,
        "archive_sha256": meta.get("archive_sha256"),
        "created_at": meta.get("exported_at"),
        "provenance": meta.get("provenance") or PROVENANCE_MANUAL,
        "meta": meta,
    }
    export_sidecar_path(archive_path).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def read_export_sidecar(archive_path: Path) -> Optional[dict]:
    path = export_sidecar_path(archive_path)
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def list_export_archives() -> List[dict]:
    """列出本机保留的导出备份（时间倒序）。"""
    root = _export_root()
    if not root.is_dir():
        return []
    items: List[dict] = []
    for archive in root.glob("*.luyunbak"):
        sidecar = read_export_sidecar(archive)
        meta = (sidecar or {}).get("meta") or {}
        created_at = (sidecar or {}).get("created_at") or datetime.fromtimestamp(
            archive.stat().st_mtime, tz=CHINA_TZ
        ).isoformat()
        items.append({
            "path": str(archive),
            "name": archive.name,
            "created_at": created_at,
            "size_bytes": archive.stat().st_size,
            "provenance": (sidecar or {}).get("provenance") or PROVENANCE_MANUAL,
            "archive_sha256": (sidecar or {}).get("archive_sha256"),
            "meta": meta,
            "has_sidecar": sidecar is not None,
        })
    items.sort(key=lambda x: x["created_at"], reverse=True)
    return items


# ==================== 冷备归档与状态 ====================

def teaching_video_volume() -> Dict[str, Any]:
    """教学视频的体积快照：只报数，**不进包**（ADR 0160）。

    冷备的成员是先读进内存再写 tar 的（build_cold_backup_archive 的 members 字典），
    几十 GB 的媒体走那条路会直接把进程打挂。所以这里只走一遍目录数成品文件，让
    页面与清单说得出「有多少、多大、这次没带」；真要搬走用管理页的「导出视频库」
    （边读边写磁盘文件）。
    """
    from services.teaching.paths import teaching_root

    root = teaching_root()
    versions = 0
    total = 0
    if root.is_dir():
        for path in root.rglob("video.mp4"):
            try:
                size = path.stat().st_size
            except OSError:
                continue
            versions += 1
            total += size
    return {
        "versions": versions,
        "bytes": total,
        "included": False,
        "note": "视频不进冷备包，用管理页的「导出视频库」另存到外置盘",
    }


def build_cold_backup_archive(
    *,
    cred_file_path: Optional[str] = None,
    capture_root: Optional[Path] = None,
    app_version: str = "",
    include_standard_photos: bool = True,
    include_other_photos: bool = True,
    runtime_data: Optional[dict] = None,
) -> Tuple[Path, dict]:
    """生成冷备单一归档（库快照 + 凭据 + 密钥 + 卫生照片 + 清单 + 校验和）。

    归档是明文 tar：凭据以 ``credentials.enc`` 形式随附，密钥文件 ``.cred_key``
    也一并归档，因此备份目录权限必须受控。库快照走 ``pg_dump``（成员
    ``app.pgdump``）：它是事务一致的快照，不需要停写窗口；配方表在同一个库里，
    随整库 dump 一起带走。
    """
    cred_file_path = cred_file_path or get_credentials_file_path()
    backup_dir = get_cold_backup_dir()
    ts = datetime.now(CHINA_TZ).strftime("%Y%m%d_%H%M%S")
    out_dir = backup_dir / ts
    out_dir.mkdir(parents=True, exist_ok=True)
    archive_path = out_dir / COLD_ARCHIVE_NAME

    fd, tmp_db = tempfile.mkstemp(suffix=".pgdump", prefix="luyun-cold-")
    os.close(fd)
    try:
        _pg_dump_sync(tmp_db)
        with open(tmp_db, "rb") as handle:
            app_db_bytes: Optional[bytes] = handle.read()
    finally:
        try:
            os.unlink(tmp_db)
        except OSError:
            pass

    # 照片按目录全量带走：整库 dump 里虽然有引用关系，但冷备跑在独立进程里，
    # 分类要另开数据库连接，收益不抵复杂度（多带几个孤儿文件比漏带安全）。
    # 两个目录都要扫：损耗照片在 wastage-captures，漏掉这个目录它们就不在冷备里。
    photo_info = _scan_capture_members(
        capture_root or get_hygiene_capture_root(),
        get_wastage_capture_root(),
    )
    members: Dict[str, bytes] = {}
    if app_db_bytes is not None:
        members["app.pgdump"] = app_db_bytes
    if os.path.isfile(cred_file_path):
        with open(cred_file_path, "rb") as handle:
            members["credentials.enc"] = handle.read()
    key_file = Path(cred_file_path).parent / ".cred_key"
    if key_file.is_file():
        with open(key_file, "rb") as handle:
            members[".cred_key"] = handle.read()
    if runtime_data is not None:
        members["runtime.json"] = json.dumps(
            runtime_data, ensure_ascii=False
        ).encode("utf-8")
    run_state = collect_run_state()
    if any(value is not None for value in run_state.values()):
        members["run_state.json"] = json.dumps(
            run_state, ensure_ascii=False, default=str
        ).encode("utf-8")
    github_cred = get_github_release_credential_path()
    if github_cred.is_file():
        with open(github_cred, "rb") as handle:
            members["github_release.enc"] = handle.read()
    for name, data in photo_info["members"].items():
        members[name] = data

    # 一致性核对要从库里查照片引用，这里不做（整库 pg_dump + 全量照片目录，
    # 不存在「库引用了但没备份」的情况）。
    consistency = None
    raw_contents = [
        content
        for content, present in (
            (CONTENT_APP_PG, app_db_bytes is not None),
            # 运行配置存在同一个库的 app_settings 表里，随整库 dump 一并带走
            (CONTENT_RUNTIME, app_db_bytes is not None or runtime_data is not None),
            (
                CONTENT_CREDENTIALS,
                "credentials.enc" in members or "github_release.enc" in members,
            ),
            (CONTENT_SCRAPER_STATE, "run_state.json" in members),
            (
                CONTENT_STANDARD_PHOTOS,
                bool(photo_info["manifest"].get(PHOTO_STANDARD, {}).get("count")),
            ),
            (
                CONTENT_OTHER_PHOTOS,
                bool(photo_info["manifest"].get(PHOTO_OTHER, {}).get("count")),
            ),
            (
                CONTENT_WASTAGE_PHOTOS,
                bool(photo_info["manifest"].get(PHOTO_WASTAGE, {}).get("count")),
            ),
        )
        if present
    ]
    manifest = {
        "version": BACKUP_VERSION,
        "created_at": datetime.now(CHINA_TZ).isoformat(),
        "app_version": app_version,
        "provenance": PROVENANCE_MANUAL,
        "kind": "cold_backup",
        "contents": raw_contents,
        "contents_labels": [CONTENT_LABELS[c] for c in raw_contents],
        "photos": photo_info["manifest"],
        "photos_missing": {
            k: v for k, v in photo_info["missing"].items() if v
        },
        # 教学视频**不在包里**（体积决定）：这段只为让清单与页面说实话。
        "teaching_videos": teaching_video_volume(),
        "consistency": consistency,
    }

    checksums = {
        name: _sha256_hex(data)
        for name, data in members.items()
    }
    members[COLD_MANIFEST_NAME] = json.dumps(
        manifest, ensure_ascii=False, indent=2
    ).encode("utf-8")
    checksum_lines = [
        f"{digest}  {name}" for name, digest in sorted(checksums.items())
    ]
    members[COLD_CHECKSUMS_NAME] = ("\n".join(checksum_lines) + "\n").encode("utf-8")

    tmp_archive = out_dir / f".{COLD_ARCHIVE_NAME}.tmp"
    with tarfile.open(tmp_archive, mode="w") as tar:
        for name, data in members.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    os.replace(tmp_archive, archive_path)

    manifest["archive"] = str(archive_path)
    manifest["archive_bytes"] = archive_path.stat().st_size
    manifest["archive_sha256"] = sha256_file(archive_path)
    return archive_path, manifest


def sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def write_cold_backup_status(
    *,
    ok: bool,
    archive: Optional[Path],
    error: Optional[str] = None,
    manifest: Optional[dict] = None,
    backup_dir: Optional[Path] = None,
    cold_keep: Optional[int] = None,
    retention_source: Optional[str] = None,
) -> dict:
    """冷备任务每次运行写出的状态文件（时间、结果、归档名、体积、校验结论）。

    ``cold_keep`` / ``retention_source`` 记录**本次**用的是哪个保留份数、这个数字
    从哪来（``backup_retention.RETENTION_SOURCE_*``）：读取失败退默认值时跳过剪除，
    状态文件里必须能看出「这次没删，因为值没读到」（PERF-10）。
    """
    target_dir = backup_dir or get_cold_backup_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    manifest = manifest or {}
    status = {
        "ran_at": datetime.now(CHINA_TZ).isoformat(),
        "ok": bool(ok),
        "archive": str(archive) if archive else None,
        "archive_name": Path(archive).name if archive else None,
        "ts": Path(archive).parent.name if archive else None,
        "size_bytes": manifest.get("archive_bytes"),
        "sha256": manifest.get("archive_sha256"),
        "checksum_ok": bool(ok and archive and manifest.get("archive_sha256")),
        "contents": manifest.get("contents") or [],
        "consistency": manifest.get("consistency"),
        "error": error,
        "cold_keep": cold_keep,
        "retention_source": retention_source,
    }
    cold_status_path(target_dir).write_text(
        json.dumps(status, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return status


def read_cold_backup_status(backup_dir: Optional[Path] = None) -> Optional[dict]:
    path = cold_status_path(backup_dir)
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _cold_run_dirs(backup_dir: Optional[Path] = None) -> List[Path]:
    root = backup_dir or get_cold_backup_dir()
    if not root.is_dir():
        return []
    return sorted(
        [
            d
            for d in root.iterdir()
            if d.is_dir() and re.fullmatch(r"\d{8}_\d{6}", d.name or "")
        ],
        key=lambda p: p.name,
        reverse=True,
    )


def plan_cold_cleanup(
    keep: int,
    backup_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """冷备的清理计划（预览与实际删除的唯一来源）；最近一份永不自动删。"""
    limit = max(1, int(keep))
    dirs = _cold_run_dirs(backup_dir)
    protected_names = {dirs[0].name} if dirs else set()
    kept, delete = _split_by_retention(dirs, limit, protected_names)

    def _entry(run_dir: Path, is_protected: bool) -> Dict[str, Any]:
        archive = run_dir / COLD_ARCHIVE_NAME
        entry: Dict[str, Any] = {
            "ts": run_dir.name,
            "created_at": None,
            "size_bytes": archive.stat().st_size if archive.is_file() else _dir_size(run_dir),
            "path": str(archive) if archive.is_file() else str(run_dir),
            "protected": is_protected,
        }
        if is_protected:
            entry["reason"] = "最近一份备份点，永不自动清理"
        return entry

    return {
        "keep": limit,
        "kept": [d.name for d in kept],
        "protected": [_entry(d, True) for d in dirs if d.name in protected_names],
        "delete": [_entry(d, False) for d in delete],
    }


def plan_export_cleanup(
    keep: int,
    backup_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """导出备份（本机保留的副本）的清理计划；最近一份永不自动删。"""
    limit = max(1, int(keep))
    items = list_export_archives()
    protected = items[:1]
    delete = items[limit:]

    def _entry(item: dict, is_protected: bool) -> Dict[str, Any]:
        entry: Dict[str, Any] = {
            "name": item["name"],
            "created_at": item.get("created_at"),
            "size_bytes": item.get("size_bytes") or 0,
            "path": item["path"],
            "protected": is_protected,
        }
        if is_protected:
            entry["reason"] = "最近一份备份点，永不自动清理"
        return entry

    delete_names = {entry["name"] for entry in delete}
    return {
        "keep": limit,
        "kept": [item["name"] for item in items if item["name"] not in delete_names],
        "protected": [_entry(item, True) for item in protected],
        "delete": [_entry(item, False) for item in delete],
    }


def prune_export_backups(keep: int) -> List[str]:
    """删除超出保留份数的本机导出备份副本（连同侧车清单）。"""
    deleted: List[str] = []
    for entry in plan_export_cleanup(keep)["delete"]:
        path = Path(entry["path"])
        path.unlink(missing_ok=True)
        export_sidecar_path(path).unlink(missing_ok=True)
        deleted.append(entry["name"])
    return deleted


def prune_cold_backups(
    keep: int,
    backup_dir: Optional[Path] = None,
) -> List[str]:
    """按清理计划删除超出保留份数的冷备，返回被删除的时间戳。"""
    plan = plan_cold_cleanup(keep, backup_dir)
    root = backup_dir or get_cold_backup_dir()
    for entry in plan["delete"]:
        shutil.rmtree(root / entry["ts"], ignore_errors=True)
    return [entry["ts"] for entry in plan["delete"]]


def scan_cold_backup_dirs(backup_dir: Optional[Path] = None) -> List[dict]:
    """状态文件缺失时退回目录扫描，让旧部署也有可见状态。"""
    root = backup_dir or get_cold_backup_dir()
    if not root.is_dir():
        return []
    items: List[dict] = []
    for entry in root.iterdir():
        if not entry.is_dir():
            continue
        archive = entry / COLD_ARCHIVE_NAME
        legacy_files = sorted(
            p.name for p in entry.iterdir() if p.is_file()
        )
        if archive.is_file():
            items.append({
                "ts": entry.name,
                "archive": str(archive),
                "size_bytes": archive.stat().st_size,
                "legacy": False,
                "contents": [CONTENT_APP_PG],
            })
        elif legacy_files:
            items.append({
                "ts": entry.name,
                "archive": str(entry),
                "size_bytes": _dir_size(entry),
                "legacy": True,
                "files": legacy_files,
                # contents 是内容代码（其它分支都填 CONTENT_APP_PG）；填中文标签会让
                # 「缺项」与健康覆盖结论判定失真。
                "contents": [CONTENT_APP_PG],
            })
    items.sort(key=lambda x: x["ts"], reverse=True)
    return items
