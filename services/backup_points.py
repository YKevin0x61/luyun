#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""备份点：统一清单、两层校验、保留清理、恢复编排与备份健康。

这是备份服务的对外结论层：管理后台、更新作业适配器与冷备入口都经由它读写、
判断备份点。所有结论都只读（除显式清理与恢复动作），且用外部可观察的行为表达：
给定一台有某些数据与照片的店面、给定某份备份点，这里回答「它能不能恢复」「这次
恢复会生效哪些部分」。
"""

from __future__ import annotations

import hashlib
import json
import logging
import shutil
import tarfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from services import backup_retention, backup_service
from services.backup_service import (
    CONTENT_APP_DB,
    CONTENT_APP_PG,
    CONTENT_CREDENTIALS,
    CONTENT_LABELS,
    CONTENT_OTHER_PHOTOS,
    CONTENT_RECIPES,
    CONTENT_RUNTIME,
    CONTENT_SCRAPER_STATE,
    CONTENT_STANDARD_PHOTOS,
    CONTENT_WASTAGE_PHOTOS,
    PHOTO_OTHER,
    PHOTO_STANDARD,
    PHOTO_WASTAGE,
    PROVENANCE_LABELS,
    PROVENANCE_MANUAL,
)
from services.credentials_store import CHINA_TZ

logger = logging.getLogger(__name__)

MEDIUM_SNAPSHOT = "local_snapshot"
MEDIUM_EXPORT = "export_backup"
MEDIUM_COLD = "cold_backup"

MEDIUM_LABELS = {
    MEDIUM_SNAPSHOT: "本机回滚快照",
    MEDIUM_EXPORT: "导出备份",
    MEDIUM_COLD: "冷备",
}
MEDIUM_PURPOSES = {
    MEDIUM_SNAPSHOT: "快速回滚",
    MEDIUM_EXPORT: "离机保存",
    MEDIUM_COLD: "宿主机定时产出",
}

# 明确不纳入备份的内容与理由（页面就近展示）
#
# 「采集状态文件」与「更新访问凭据」原先是列在这里的，后来都补进了备份：
# 库回滚而采集基线不回滚会让恢复后到当前的订单漏采；GitHub PAT 丢了要重新申请。
# 两者都是小文件，凭据本身是加密文件（与 POS 凭据同一把密钥，快照里本来就有 .cred_key）。
NOT_BACKED_UP = [
    {"name": "日志库", "reason": "写入量大且非业务数据，回滚它没有意义"},
    {"name": "更新作业状态", "reason": "数据回滚后不应与旧版本历史互相矛盾"},
    {"name": "原始单据存档", "reason": "settled_raw / reconcile 等过程产物，业务数据已在库里"},
]

PHOTO_CONTENT_BY_KIND = {
    PHOTO_STANDARD: CONTENT_STANDARD_PHOTOS,
    PHOTO_OTHER: CONTENT_OTHER_PHOTOS,
    PHOTO_WASTAGE: CONTENT_WASTAGE_PHOTOS,
}

_health_cache: Optional[dict] = None


# ==================== 备份点清单 ====================

def _now_iso() -> str:
    return datetime.now(CHINA_TZ).isoformat()


def _merge_in_backup_consistency(basic: dict, consistency: Optional[dict]) -> dict:
    """把备份点的照片完整度结论并进基础校验。

    只有 ``blocking`` 的结论才判负（那才是「这份备份自身坏了」）；照片在源磁盘上
    本来就缺失这类完整度问题降级成 ``warnings``，不拦下数据回滚。
    """
    if not consistency:
        return basic
    if consistency.get("blocking") and not consistency.get("ok", True):
        messages = list(basic.get("messages") or [])
        messages.extend(consistency.get("errors") or [])
        return {"ok": False, "messages": messages}
    if consistency.get("ok", True):
        return basic
    merged = dict(basic)
    merged["warnings"] = list(basic.get("warnings") or []) + list(
        consistency.get("errors") or []
    )
    return merged


def _snapshot_points() -> List[dict]:
    points: List[dict] = []
    for item in backup_service.list_snapshots():
        contents = list(item.get("contents") or [])
        consistency = item.get("consistency")
        point = {
            "id": f"snapshot:{item['ts']}",
            "medium": MEDIUM_SNAPSHOT,
            "medium_label": MEDIUM_LABELS[MEDIUM_SNAPSHOT],
            "purpose": MEDIUM_PURPOSES[MEDIUM_SNAPSHOT],
            "location": str(backup_service._snapshot_root() / item["ts"]),
            "created_at": item["created_at"],
            "provenance": item.get("provenance") or PROVENANCE_MANUAL,
            "provenance_label": PROVENANCE_LABELS.get(
                item.get("provenance") or PROVENANCE_MANUAL, "手动"
            ),
            "size_bytes": item["size_bytes"],
            "size_unknown": item.get("size_unknown", False),
            "meta_ok": item.get("meta_ok", True),
            "invalid": item.get("invalid", False),
            "contents": contents,
            "contents_labels": [CONTENT_LABELS.get(c, c) for c in contents],
            "photos": item.get("photos") or {},
            "consistency": consistency,
            "restorable": True,
            "detail": {
                "ts": item["ts"],
                "files": item.get("files") or [],
                "mtime_fallback": item.get("mtime_fallback", False),
                "contents_inferred": item.get("contents_inferred", False),
            },
        }
        point["missing"] = _missing_from_contents(contents)
        point["basic_check"] = _merge_in_backup_consistency(
            _snapshot_basic_check(item), consistency
        )
        warnings = list(point["basic_check"].get("warnings") or [])
        if item.get("mtime_fallback"):
            warnings.append("创建时间取自目录 mtime：快照元数据里没有可用时间")
        if item.get("contents_inferred"):
            warnings.append("快照元数据缺失覆盖内容清单，当前内容按文件名推断")
        if item.get("size_unknown"):
            warnings.append("体积读取失败，备份点体积未知")
        if warnings:
            merged_check = dict(point["basic_check"])
            merged_check["warnings"] = warnings
            point["basic_check"] = merged_check
        point["recoverable"] = bool(point["basic_check"]["ok"])
        points.append(point)
    return points


def _export_points() -> List[dict]:
    points: List[dict] = []
    for item in backup_service.list_export_archives():
        meta = item.get("meta") or {}
        includes = meta.get("includes") or {}
        contents = export_contents(includes)
        point = {
            "id": f"export:{item['name']}",
            "medium": MEDIUM_EXPORT,
            "medium_label": MEDIUM_LABELS[MEDIUM_EXPORT],
            "purpose": MEDIUM_PURPOSES[MEDIUM_EXPORT],
            "location": item["path"],
            "created_at": item["created_at"],
            "provenance": item.get("provenance") or PROVENANCE_MANUAL,
            "provenance_label": PROVENANCE_LABELS.get(
                item.get("provenance") or PROVENANCE_MANUAL, "手动"
            ),
            "size_bytes": item["size_bytes"],
            "contents": contents,
            "contents_labels": [CONTENT_LABELS.get(c, c) for c in contents],
            "photos": meta.get("photos") or {},
            "consistency": meta.get("consistency"),
            "restorable": True,
            "detail": {"name": item["name"], "has_sidecar": item.get("has_sidecar")},
        }
        point["missing"] = _missing_from_contents(contents)
        point["basic_check"] = _merge_in_backup_consistency(
            _export_basic_check(item), meta.get("consistency")
        )
        point["recoverable"] = bool(point["basic_check"]["ok"])
        points.append(point)
    return points


def _cold_scan_point(item: dict) -> dict:
    """从目录扫描得到的一条冷备备份点（状态文件缺失或该次运行未被报告）。"""
    contents = list(item.get("contents") or [CONTENT_APP_DB])
    point = {
        "id": f"cold:{item['ts']}",
        "medium": MEDIUM_COLD,
        "medium_label": MEDIUM_LABELS[MEDIUM_COLD],
        "purpose": MEDIUM_PURPOSES[MEDIUM_COLD],
        "location": item["archive"],
        "created_at": None,
        "provenance": PROVENANCE_MANUAL,
        "provenance_label": "冷备目录（任务未报告）",
        "size_bytes": item.get("size_bytes") or 0,
        "contents": contents,
        "contents_labels": [CONTENT_LABELS.get(c, c) for c in contents],
        "photos": {},
        "consistency": None,
        "restorable": False,
        "detail": {
            "cold_scan": item,
            "read_only": True,
            "reported": False,
        },
    }
    point["missing"] = _missing_from_contents(contents)
    point["basic_check"] = _cold_scan_basic_check(item)
    point["recoverable"] = bool(point["basic_check"]["ok"])
    return point


def _cold_points() -> List[dict]:
    """宿主机冷备：以冷备任务写出的状态文件为主，目录扫描兜底。

    状态文件如实表达「跑没跑」与「跑成了没」：失败运行也是一条备份点（不可恢复），
    不会因为归档不存在就退化成「任务未报告」。旧于本次运行的归档仍然一并列出。
    """
    status = backup_service.read_cold_backup_status()
    if not status:
        # 状态文件缺失（旧部署）→ 目录扫描兜底
        return [_cold_scan_point(item) for item in backup_service.scan_cold_backup_dirs()]

    points: List[dict] = []
    ts = status.get("ts") or "latest"
    archive = Path(status.get("archive") or "")
    contents = list(status.get("contents") or [])
    point = {
        "id": f"cold:{ts}",
        "medium": MEDIUM_COLD,
        "medium_label": MEDIUM_LABELS[MEDIUM_COLD],
        "purpose": MEDIUM_PURPOSES[MEDIUM_COLD],
        "location": str(archive) if status.get("archive") else None,
        "created_at": status.get("ran_at"),
        "provenance": PROVENANCE_MANUAL,
        "provenance_label": "冷备任务",
        "size_bytes": status.get("size_bytes") or 0,
        "contents": contents,
        "contents_labels": [CONTENT_LABELS.get(c, c) for c in contents],
        "photos": {},
        "consistency": status.get("consistency"),
        "restorable": False,
        "detail": {"cold_status": status, "read_only": True, "reported": True},
    }
    if status.get("ok") and archive.is_file():
        basic = _cold_status_basic_check(status)
    elif status.get("ok"):
        basic = {"ok": False, "messages": ["状态文件报告成功，但冷备归档已不存在"]}
    else:
        basic = {
            "ok": False,
            "messages": [
                f"最近一次冷备任务失败：{status.get('error') or '未知原因'}"
            ],
        }
    point["missing"] = _missing_from_contents(contents)
    point["basic_check"] = _merge_in_backup_consistency(basic, status.get("consistency"))
    point["recoverable"] = bool(point["basic_check"]["ok"])
    points.append(point)

    # 本次运行之外的旧归档仍然可见（含状态文件未覆盖的历史目录）
    for item in backup_service.scan_cold_backup_dirs():
        if item["ts"] == ts:
            continue
        points.append(_cold_scan_point(item))
    return points


def list_backup_points() -> List[dict]:
    """三种介质收拢成一份备份点列表（时间倒序）。"""
    points = _snapshot_points() + _export_points() + _cold_points()
    points.sort(key=lambda p: str(p.get("created_at") or ""), reverse=True)
    return points


def get_backup_point(point_id: str) -> Optional[dict]:
    for point in list_backup_points():
        if point["id"] == point_id:
            return point
    return None


def _contents_from_includes(includes: Dict[str, Any]) -> List[str]:
    mapping = (
        (CONTENT_RUNTIME, "runtime"),
        (CONTENT_APP_DB, "app_db"),
        (CONTENT_APP_PG, "app_pg"),
        (CONTENT_RECIPES, "recipes_db"),
        (CONTENT_STANDARD_PHOTOS, "standard_photos"),
        (CONTENT_OTHER_PHOTOS, "other_photos"),
        (CONTENT_WASTAGE_PHOTOS, "wastage_photos"),
        (CONTENT_SCRAPER_STATE, "scraper_state"),
    )
    contents = [content for content, key in mapping if includes.get(key)]
    # 运行配置（营业时段 / 轮询间隔等）落在 app_settings 表里，整库副本会带上它，
    # 因此只要带了业务数据，运行配置就随之一并恢复。
    if (
        CONTENT_APP_DB in contents or CONTENT_APP_PG in contents
    ) and CONTENT_RUNTIME not in contents:
        contents.append(CONTENT_RUNTIME)
    return contents


def export_contents(includes: Dict[str, Any]) -> List[str]:
    """导出包（``.luyunbak``）的内容清单。

    ``credentials.json`` 由构建端**无条件**打包，解析端也强制要求它存在
    （``parse_backup`` 读不到就直接判为无效包），但 ``meta.includes`` 里没有这一项。
    不在这里补上，每个导出备份点都会被误报「缺凭据」。
    """
    contents = _contents_from_includes(includes)
    if CONTENT_CREDENTIALS not in contents:
        contents.insert(0, CONTENT_CREDENTIALS)
    return contents


def missing_contents(contents: Sequence[str]) -> List[dict]:
    """缺项摘要：这份备份点缺了哪些内容类别（公开给 API 层复用）。

    走 ``contents_cover`` 而不是直接比较：PG 的整库 pg_dump（``app_pg``）同时
    覆盖业务数据与配方数据，直接比较会把一份完好的 PG 快照报成两项缺失。
    """
    missing = []
    for content in (
        CONTENT_CREDENTIALS,
        CONTENT_RUNTIME,
        CONTENT_APP_DB,
        CONTENT_RECIPES,
        CONTENT_STANDARD_PHOTOS,
        CONTENT_OTHER_PHOTOS,
    ):
        if not backup_service.contents_cover(contents, content):
            missing.append({"content": content, "label": CONTENT_LABELS[content]})
    return missing


# 兼容内部旧名
_missing_from_contents = missing_contents


# ==================== 基础校验（只读）====================

def _snapshot_basic_check(item: dict) -> dict:
    snap_dir = backup_service._snapshot_root() / item["ts"]
    size_bytes = item.get("size_bytes")
    if size_bytes is not None and size_bytes <= 0:
        return {"ok": False, "messages": ["备份点体积为零"]}
    # 业务数据只有整库 pg_dump 一种形态。不认 app.pgdump 会把它误判成「仅含凭据」，
    # 与「内容：业务数据 (PostgreSQL)」自相矛盾。
    pg_dump_path = snap_dir / "app.pgdump"
    if pg_dump_path.is_file():
        if pg_dump_path.stat().st_size <= 0:
            return {"ok": False, "messages": ["PostgreSQL 整库备份体积为零"]}
        return {
            "ok": True,
            "messages": [
                "业务数据是 PostgreSQL 整库备份（app.pgdump）：页面内「恢复整库数据」"
                "用 pg_restore --clean 重建数据库对象，恢复期间采集会中断一轮，"
                "完成后需要重新登录后台"
            ],
        }
    legacy = snap_dir / "app.db"
    if legacy.is_file():
        # SQLite 时代的快照：文件还在（回滚源），但灌不进 PostgreSQL。
        return {
            "ok": False,
            "messages": [
                "这份快照的业务数据是 SQLite 库（app.db），"
                "当前后端是 PostgreSQL，无法恢复；请改用 app.pgdump 的快照"
            ],
        }
    if (snap_dir / "credentials.enc").is_file():
        return {"ok": True, "messages": ["仅含凭据，不含业务数据库"]}
    return {"ok": False, "messages": ["备份点内没有任何可恢复内容"]}


def _export_basic_check(item: dict) -> dict:
    path = Path(item["path"])
    messages: List[str] = []
    if not path.is_file() or path.stat().st_size <= 0:
        return {"ok": False, "messages": ["归档文件不存在或体积为零"]}
    try:
        with open(path, "rb") as handle:
            head = handle.read(len(backup_service.BACKUP_MAGIC))
    except OSError as exc:
        return {"ok": False, "messages": [f"归档无法打开：{exc}"]}
    if head != backup_service.BACKUP_MAGIC:
        return {"ok": False, "messages": ["不是有效的备份文件"]}
    expected = item.get("archive_sha256")
    if not expected:
        messages.append("缺少校验清单，无法核对归档校验和")
        return {"ok": True, "messages": messages}
    actual = backup_service.sha256_file(path)
    if actual != expected:
        return {"ok": False, "messages": ["归档校验和不一致，文件可能被改动"]}
    return {"ok": True, "messages": messages}


def _cold_status_basic_check(status: dict) -> dict:
    archive = Path(status.get("archive") or "")
    if not status.get("ok"):
        return {
            "ok": False,
            "messages": [f"最近一次冷备任务失败：{status.get('error') or '未知原因'}"],
        }
    if not archive.is_file() or archive.stat().st_size <= 0:
        return {"ok": False, "messages": ["冷备归档不存在或体积为零"]}
    expected = status.get("sha256")
    if expected and backup_service.sha256_file(archive) != expected:
        return {"ok": False, "messages": ["冷备归档校验和不一致"]}
    return {"ok": True, "messages": []}


def _verify_cold_archive(archive_path: Path) -> dict:
    """只读校验冷备归档：tar 可打开、清单可读、校验和一致、库快照非空。"""
    messages: List[str] = []
    errors: List[str] = []
    try:
        tar = tarfile.open(archive_path, mode="r")
    except (tarfile.TarError, OSError) as exc:
        return {"ok": False, "messages": [f"冷备归档无法打开：{exc}"]}

    with tar:
        names = set(tar.getnames())
        manifest: dict = {}
        if backup_service.COLD_MANIFEST_NAME in names:
            try:
                manifest = json.loads(
                    tar.extractfile(backup_service.COLD_MANIFEST_NAME).read().decode("utf-8")
                )
            except Exception as exc:
                errors.append(f"清单无法解析：{exc}")
        else:
            messages.append("归档缺少清单，无法核对校验和")

        if backup_service.COLD_CHECKSUMS_NAME in names:
            try:
                sums_text = (
                    tar.extractfile(backup_service.COLD_CHECKSUMS_NAME)
                    .read()
                    .decode("utf-8")
                )
            except Exception as exc:
                errors.append(f"校验和清单无法读取：{exc}")
                sums_text = ""
            for line in sums_text.splitlines():
                line = line.strip()
                if not line:
                    continue
                parts = line.split(None, 1)
                if len(parts) != 2:
                    continue
                digest, member = parts[0], parts[1].strip()
                if member not in names:
                    errors.append(f"校验和清单引用了不存在的成员 {member}")
                    continue
                data = tar.extractfile(member).read()
                if hashlib.sha256(data).hexdigest() != digest:
                    errors.append(f"成员校验和不一致：{member}")
        else:
            errors.append("归档缺少校验和清单")

        # 库快照是整库 pg_dump（custom format）：没有 pg_restore 就跑不出一致性结论，
        # 这里只核对成员存在且非空——完整恢复验证发生在真恢复时。
        if "app.pgdump" in names:
            size = tar.getmember("app.pgdump").size
            if size <= 0:
                errors.append("冷备内的 PostgreSQL 整库备份体积为零")
        elif "app.db" in names:
            errors.append(
                "冷备内的业务数据是 SQLite 库（app.db），当前后端是 PostgreSQL，无法恢复"
            )
        else:
            errors.append("冷备内没有业务数据（app.pgdump）")

    if errors:
        return {"ok": False, "messages": messages + errors}
    return {"ok": True, "messages": messages}


def _cold_scan_basic_check(item: dict) -> dict:
    if item.get("legacy"):
        path = Path(item["archive"])
        dump = path / "app.pgdump"
        if dump.is_file():
            if dump.stat().st_size <= 0:
                return {"ok": False, "messages": ["PostgreSQL 整库备份体积为零"]}
            return {
                "ok": True,
                "messages": ["旧格式冷备目录（任务未报告结果），库快照为 app.pgdump"],
            }
        if (path / "app.db").is_file():
            return {
                "ok": False,
                "messages": [
                    "旧格式冷备目录里的业务数据是 SQLite 库（app.db），"
                    "当前后端是 PostgreSQL，无法恢复"
                ],
            }
        return {"ok": True, "messages": ["旧格式冷备目录（任务未报告结果）"]}
    path = Path(item["archive"])
    if not path.is_file() or path.stat().st_size <= 0:
        return {"ok": False, "messages": ["冷备归档不存在或体积为零"]}
    # 状态文件缺失也要真校验一次归档，不能只因为「有文件」就当作可恢复
    result = _verify_cold_archive(path)
    if result["ok"]:
        result["messages"] = list(result["messages"]) + ["冷备任务未报告校验结论"]
    return result


def validate_backup_point(point_id: str) -> dict:
    """对单个备份点只读执行基础校验，返回可读结论（不修改任何备份点）。"""
    point = get_backup_point(point_id)
    if point is None:
        raise FileNotFoundError(point_id)
    result = dict(point["basic_check"])
    result["id"] = point_id
    result["medium"] = point["medium"]
    result["checked_at"] = _now_iso()
    result["recoverable"] = bool(result.get("ok"))
    return result


# ==================== 跨备份点差异 ====================

async def current_photo_ids(db) -> Dict[str, List[str]]:
    """当前业务库里引用的照片（经业务库连接查询，不读任何本地库文件）。"""
    return await backup_service.classify_hygiene_capture_ids(db)


async def photo_difference(
    backup_ids: Dict[str, Sequence[str]],
    *,
    current: Optional[Dict[str, Sequence[str]]] = None,
    db=None,
) -> dict:
    """当前数据库引用的照片中，这一备份点里没有的部分（只提示，不阻止）。

    ``current`` 缺省时经 ``db`` 查当前业务库；两者都不给会抛 ValueError——SQLite
    时代这里退回 ``settings.APP_DB_PATH``，PG 门店上那个文件不存在，于是差异检查
    静默通过。
    """
    if current is None:
        if db is None:
            raise ValueError("photo_difference 需要 db 或 current 才能算出差异")
        current = await current_photo_ids(db)
    diff: Dict[str, List[str]] = {}
    for kind in (PHOTO_STANDARD, PHOTO_OTHER, PHOTO_WASTAGE):
        present = set(backup_ids.get(kind) or [])
        missing = sorted(set(current.get(kind) or []) - present)
        if missing:
            diff[kind] = missing
    return {
        "has_difference": bool(diff),
        "missing": diff,
        "standard_missing": len(diff.get(PHOTO_STANDARD, [])),
        "other_missing": len(diff.get(PHOTO_OTHER, [])),
        "wastage_missing": len(diff.get(PHOTO_WASTAGE, [])),
    }


def photo_ids_in_snapshot(ts: str) -> Dict[str, List[str]]:
    snap_dir = backup_service._snapshot_root() / ts
    result: Dict[str, List[str]] = {
        PHOTO_STANDARD: [],
        PHOTO_OTHER: [],
        PHOTO_WASTAGE: [],
    }
    for kind, member_dir in backup_service.PHOTO_MEMBER_DIRS.items():
        directory = snap_dir / member_dir
        if directory.is_dir():
            result[kind] = sorted(p.name for p in directory.iterdir() if p.is_file())
    return result


# ==================== 恢复（覆盖导入 / 回滚快照）====================

def restore_photos(
    standard: Dict[str, bytes],
    other: Dict[str, bytes],
    wastage: Optional[Dict[str, bytes]] = None,
    *,
    capture_root: Optional[Path] = None,
    wastage_capture_root: Optional[Path] = None,
) -> Dict[str, int]:
    """把三类照片写回运行实例；只补齐缺失文件，不删除现有照片。

    卫生两类回 ``hygiene-captures/``，损耗照片回 ``wastage-captures/``（两个
    FileCaptureStore，目录不同）。
    """
    roots = {
        PHOTO_STANDARD: capture_root or backup_service.get_hygiene_capture_root(),
        PHOTO_OTHER: capture_root or backup_service.get_hygiene_capture_root(),
        PHOTO_WASTAGE: wastage_capture_root
        or backup_service.get_wastage_capture_root(),
    }
    for root in set(roots.values()):
        Path(root).mkdir(parents=True, exist_ok=True)
    restored = {PHOTO_STANDARD: 0, PHOTO_OTHER: 0, PHOTO_WASTAGE: 0}
    for kind, blobs in (
        (PHOTO_STANDARD, standard),
        (PHOTO_OTHER, other),
        (PHOTO_WASTAGE, wastage or {}),
    ):
        root = Path(roots[kind])
        for capture_id, data in blobs.items():
            target = root / capture_id
            if target.name.startswith(".") or "/" in capture_id:
                continue
            try:
                if not target.exists():
                    target.write_bytes(data)
                restored[kind] += 1
            except OSError:
                logger.warning("恢复照片失败（%s）: %s", kind, capture_id)
    return restored


def create_pre_restore_snapshot(provenance: str) -> str:
    """恢复动作的前置快照；失败即抛异常，由调用方拒绝该次恢复。"""
    ts = backup_service.create_restore_snapshot(
        backup_service.get_credentials_file_path(),
        provenance=provenance,
    )
    return ts


# ==================== 保留与清理 ====================

def cleanup_preview(
    config: Optional[backup_retention.RetentionConfig] = None,
) -> dict:
    """「按这个配置会删掉哪些备份点」——逐项标出将被删除与受保护的备份点。

    删除集合来自 ``backup_service.plan_*_cleanup``，与实际清理共用同一份计划，
    因此预览说什么就会删什么。
    """
    config = config or backup_retention.cache_get()

    snapshot_plan = backup_service.plan_snapshot_cleanup(config.snapshot_keep)
    export_plan = backup_service.plan_export_cleanup(config.export_keep)
    cold_plan = backup_service.plan_cold_cleanup(config.cold_keep)

    def _snapshot_entry(entry: dict) -> dict:
        return {"id": f"snapshot:{entry['ts']}", **entry}

    def _export_entry(entry: dict) -> dict:
        return {"id": f"export:{entry['name']}", **entry}

    def _cold_entry(entry: dict) -> dict:
        return {"id": f"cold:{entry['ts']}", **entry}

    return {
        "config": config.to_dict(),
        "snapshot": {
            "keep": snapshot_plan["keep"],
            "protected": [_snapshot_entry(e) for e in snapshot_plan["protected"]],
            "delete": [_snapshot_entry(e) for e in snapshot_plan["delete"]],
            "kept": snapshot_plan["kept"],
        },
        "export": {
            "keep": export_plan["keep"],
            "protected": [_export_entry(e) for e in export_plan["protected"]],
            "delete": [_export_entry(e) for e in export_plan["delete"]],
            "kept": export_plan["kept"],
        },
        "cold": {
            "keep": cold_plan["keep"],
            "protected": [_cold_entry(e) for e in cold_plan["protected"]],
            "delete": [_cold_entry(e) for e in cold_plan["delete"]],
            "kept": cold_plan["kept"],
        },
    }


def cleanup_plan_token(preview: dict) -> str:
    """把「这次预览承诺删除的集合」压成一个令牌。

    预览与真删是两个请求：中间备份点可能被新增、被下载、被另一台机器的冷备
    同步改写，操作人确认过的那份名单已经过期。令牌由**配置 + 待删除 id 的排序
    集合**决定，删除前在服务端重算一次，不匹配就拒绝 —— 这是清理这一不可逆动作
    的第二次确认，不依赖前端把话说圆。
    """
    # 只哈希 id 不够：同名目录/文件可以在两次请求之间被替换成另一个体积的内容。
    # 把 path / size / created_at 一起钉进令牌，确认过的「这一个」变了就对不上。
    fingerprints = sorted(
        (
            entry["id"],
            entry.get("path"),
            entry.get("size_bytes"),
            entry.get("created_at"),
        )
        for section in ("snapshot", "export", "cold")
        for entry in (preview.get(section) or {}).get("delete") or []
    )
    payload = json.dumps(
        {"config": preview.get("config") or {}, "entries": fingerprints},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def _entry_still_matches(section: str, entry: dict) -> bool:
    """删除前复核：磁盘上这一项仍是预览时确认的那一个。

    只比 id 会被「同名替换」绕过；这里对目录/文件都要求路径归位，文件还要求
    体积未变。体积为 0 表示预览时没读到，跳过该维度（仍校验路径与名字）。
    """
    raw_path = entry.get("path")
    if not raw_path:
        return False
    path = Path(raw_path)
    if section == "snapshot":
        return path.name == entry.get("ts") and path.is_dir()
    if section == "export":
        if not path.is_file():
            return False
        expected = entry.get("size_bytes")
        return not expected or path.stat().st_size == expected
    if section == "cold":
        target = path if path.is_dir() else path.parent
        return target.name == entry.get("ts") and target.is_dir()
    return False


def _remove_cleanup_entry(section: str, entry: dict) -> bool:
    """逐项删除；单项失败不影响其它项，失败计数交回调用方汇报。"""
    path = Path(entry["path"])
    try:
        if section == "snapshot":
            shutil.rmtree(path)
        elif section == "export":
            path.unlink(missing_ok=True)
            backup_service.export_sidecar_path(path).unlink(missing_ok=True)
        elif section == "cold":
            target = path if path.is_dir() else path.parent
            shutil.rmtree(target)
        else:
            return False
    except OSError as exc:
        logger.warning("清理备份点失败（%s %s）: %s", section, entry.get("id"), exc)
        return False
    return True


def apply_cleanup(
    config: Optional[backup_retention.RetentionConfig] = None,
    *,
    preview: Optional[dict] = None,
    confirmed_ids: Optional[List[str]] = None,
) -> dict:
    """按**预览时确认的删除集合**执行清理，不再自己重算一遍。

    旧实现进入函数后重新 ``cleanup_preview``：预览与应用之间新增/删除的备份点
    会让实际删除范围偏离操作人确认的那份。现在由 API 把预览传进来（同一份
    令牌对应的快照），``confirmed_ids`` 再把范围钉死到确认过的 id。
    """
    config = config or backup_retention.cache_get()
    preview = preview or cleanup_preview(config)
    confirmed = set(confirmed_ids) if confirmed_ids is not None else None

    deleted: List[dict] = []
    failed: List[dict] = []
    stale: List[dict] = []
    for section in ("snapshot", "export", "cold"):
        for entry in (preview.get(section) or {}).get("delete") or []:
            if confirmed is not None and entry["id"] not in confirmed:
                continue
            if not _entry_still_matches(section, entry):
                stale.append({"id": entry["id"], "section": section})
                continue
            if _remove_cleanup_entry(section, entry):
                deleted.append(
                    {"id": entry["id"], "size_bytes": entry.get("size_bytes") or 0}
                )
            else:
                failed.append({"id": entry["id"], "section": section})
    return {
        "preview": preview,
        "deleted": deleted,
        "freed_bytes": sum(d.get("size_bytes") or 0 for d in deleted),
        "failed": failed,
        "stale": stale,
    }


# ==================== 备份健康 ====================

def compute_backup_health() -> dict:
    """对全部备份点是否仍可恢复给出当前结论（只读）。"""
    points = list_backup_points()
    total_bytes = sum(p.get("size_bytes") or 0 for p in points)
    usable = [p for p in points if p.get("recoverable")]
    unusable = [p for p in points if not p.get("recoverable")]

    coverage: List[str] = []
    for point in usable:
        for content in point.get("contents") or []:
            if content not in coverage:
                coverage.append(content)

    checks = [
        {
            "code": "has_backup",
            "ok": bool(points),
            "message": "存在备份点" if points else "还没有可用于恢复的备份",
        },
        {
            "code": "has_usable_backup",
            "ok": bool(usable),
            "message": (
                f"{len(usable)} 个备份点校验通过"
                if usable
                else "没有任何备份点通过基础校验"
            ),
        },
        {
            "code": "photos_covered",
            "ok": CONTENT_STANDARD_PHOTOS in coverage
            and CONTENT_OTHER_PHOTOS in coverage,
            "message": (
                "最近可用的备份点包含两类卫生照片"
                if CONTENT_STANDARD_PHOTOS in coverage
                and CONTENT_OTHER_PHOTOS in coverage
                else "可用备份点缺少卫生照片，恢复后检查将没有对照图"
            ),
        },
    ]

    if not points:
        status = "no_backup"
        summary = "还没有可用于恢复的备份"
        next_step = "先在下方生成一份导出备份，并把它复制到别处保存"
    elif not usable:
        status = "unusable"
        summary = "现有备份点都没有通过基础校验"
        next_step = "重新生成一份导出备份；旧的备份点不要作为唯一退路"
    elif not (CONTENT_STANDARD_PHOTOS in coverage and CONTENT_OTHER_PHOTOS in coverage):
        status = "legacy_only"
        summary = "可用备份点来自旧格式，不包含卫生照片"
        next_step = "生成一份新的导出备份，把两类卫生照片一并带走"
    elif unusable:
        status = "degraded"
        summary = f"最近有可用备份，另有 {len(unusable)} 个备份点校验未通过"
        next_step = "确认退路可用后，清理或重新生成校验未通过的备份点"
    else:
        status = "ok"
        summary = "最近备份点校验通过，可恢复"
        next_step = "保持定期导出并复制到别处；需要时可在本页恢复"

    latest = usable[0] if usable else (points[0] if points else None)
    return {
        "status": status,
        "summary": summary,
        "next_step": next_step,
        "last_success_at": latest.get("created_at") if latest else None,
        "last_success_medium": latest.get("medium") if latest else None,
        "last_success_medium_label": latest.get("medium_label") if latest else None,
        "coverage": coverage,
        "coverage_labels": [CONTENT_LABELS.get(c, c) for c in coverage],
        "checks": checks,
        "counts": {
            "total": len(points),
            "usable": len(usable),
            "unusable": len(unusable),
            "by_medium": {
                medium: len([p for p in points if p["medium"] == medium])
                for medium in (MEDIUM_SNAPSHOT, MEDIUM_EXPORT, MEDIUM_COLD)
            },
        },
        "total_bytes": total_bytes,
        "computed_at": _now_iso(),
    }


def set_health_cache(health: dict) -> None:
    global _health_cache
    _health_cache = health


def get_health_cache() -> Optional[dict]:
    return _health_cache


def invalidate_health_cache() -> None:
    """让下一次读取重算备份健康。

    导出、导入恢复与快照回滚都会新增/替换备份点，而 GET /points 与 /health 默认
    返回进程内缓存；不失效的话页面会拿着旧结论（例如「还没有可用于恢复的备份」）
    和刚刷出来的列表自相矛盾。只清缓存、不立刻重算，避免写请求里做一次全量扫描。
    """
    set_health_cache(None)


def refresh_backup_health() -> dict:
    health = compute_backup_health()
    set_health_cache(health)
    return health
