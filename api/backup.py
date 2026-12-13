#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""系统备份点 API：统一清单、两层校验、恢复、保留清理与备份健康。"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import tempfile
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

from config import settings
from database import DatabaseManager, get_db
from db_core.schema import SYSTEM_TABLES, TABLE_GROUPS
from services import (
    backup_import_staging,
    backup_points,
    backup_retention,
    backup_service,
    credentials_store,
    runtime_settings,
)
from services.backup_service import (
    CONTENT_APP_PG,
    CONTENT_APP_DB,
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
    PROVENANCE_PRE_IMPORT,
    PROVENANCE_PRE_ROLLBACK,
)
from services.credentials_store import _mask_phone
from services.export_jobs import (
    ExportJobBusy,
    ExportJobError,
    ExportJobFailed,
    ExportJobGone,
    ExportJobNotFound,
    ExportJobNotReady,
    JobHandle,
    JobResult,
    KIND_BACKUP,
    STATE_RUNNING,
    export_jobs,
)
from api.credentials import _notify_scraper_reload, _notify_scraper_reload_runtime
from api.security import require_session, verify_admin_token

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/backup",
    tags=["backup"],
    dependencies=[Depends(verify_admin_token)],
)

_SNAPSHOT_TS_RE = re.compile(r"^\d{8}_\d{6}$")

# 备份导入是唯一「整包进内存」的上传：反代（deploy/Caddyfile 的 @backup_import、
# deploy/nginx.conf 的 client_max_body_size 512m）只限制传输体积，包读完还要解密 +
# 解析，所以应用侧再低一档，超限在读取前就 413，避免几百 MB 的载荷先把进程内存
# 吃满（SEC-07）。
MAX_BACKUP_UPLOAD_BYTES = 256 * 1024 * 1024
UPLOAD_CHUNK_BYTES = 1024 * 1024
# 单次备份包解析（解密 + 解 tar + 校验）的墙钟上限。正常 256MB 包远低于它，
# 设上限只为了不完整的/恶意构造的包不把请求和线程一直挂住。
BACKUP_PARSE_TIMEOUT_SECONDS = 120


class _RestoreGuard:
    """恢复/导入互斥：同一时刻只允许一条恢复链路在跑（CORR-07）。

    两条入口（快照回滚、备份导入）都会走 `notify_log_storage_reconnect()` +
    `pg_restore --clean`，并发跑会互相踩：一条的 DROP 可能落在另一条刚恢复好的库上，
    而且两边各自持有一份「恢复前快照」。这里用进程内标志把第二个请求挡在 409，
    不执行任何 pg_restore（多 worker 部署需要外部锁，见工单 CORR-07）。
    """

    def __init__(self) -> None:
        self._entry: Optional[str] = None

    @property
    def in_progress(self) -> bool:
        return self._entry is not None

    @property
    def holder(self) -> Optional[str]:
        return self._entry

    @contextmanager
    def hold(self, entry: str) -> Iterator[None]:
        current = self._entry
        if current is not None:
            logger.warning(
                "⚠️ [审计] 拒绝并发恢复请求（%s）：已有 %s 在执行", entry, current
            )
            raise HTTPException(
                status_code=409,
                detail=f"已有恢复任务在执行（{current}），本次请求未执行；请等它结束后再试",
            )
        self._entry = entry
        try:
            yield
        finally:
            self._entry = None


_restore_guard = _RestoreGuard()


@contextmanager
def _restore_exclusive(entry: str) -> Iterator[None]:
    # 恢复期间员工端/店长可能还开着页面：先挂维护标记（公开探针 /api/system/maintenance
    # 会读到），结束无论成败都撤掉。标记写失败不影响恢复本身。
    from services import system_maintenance

    with _restore_guard.hold(entry):
        system_maintenance.begin_restore(entry)
        try:
            yield
        finally:
            system_maintenance.end_restore()

PHOTO_KINDS = (
    (PHOTO_STANDARD, "standard_photos", "标准图"),
    (PHOTO_OTHER, "other_photos", "其它照片"),
    (PHOTO_WASTAGE, "wastage_photos", "损耗照片"),
)


class BackupExportIn(BaseModel):
    passphrase: str = Field(..., description="导出加密口令")
    include_runtime: bool = Field(False, description="是否打包运行配置")
    # 业务数据只有整库 pg_dump 一种形态（成员 app.pgdump）；配方表在同一个库里，
    # 随它一起走，因此没有单独的「配方库」开关。
    include_app_db: bool = Field(True, description="是否打包业务数据（整库 pg_dump）")
    include_standard_photos: bool = Field(True, description="是否打包标准图（含历史版本）")
    include_other_photos: bool = Field(True, description="是否打包其它卫生照片")
    include_wastage_photos: bool = Field(True, description="是否打包损耗登记照片")
    include_scraper_state: bool = Field(
        True, description="是否打包采集状态（差分基线 / 外卖去重清单）"
    )
    # 整库快照会把 admin_user / sessions / api_tokens 一起搬走；恢复后管理员密码
    # 回到导出时的状态。必须显式勾选，不能只靠界面默认值。
    acknowledge_auth_columns: bool = Field(
        False, description="确认整库包含管理员密码哈希与会话标识"
    )


def _require_auth_columns_ack(payload: BackupExportIn) -> None:
    """整库导出必须显式确认认证列；未确认一律 400，避免静默带走密码哈希。"""
    if payload.include_app_db and not payload.acknowledge_auth_columns:
        raise HTTPException(
            status_code=400,
            detail="业务数据库整库包含管理员密码哈希与会话标识，请勾选确认后再导出",
        )


def _log_export_actor(session_id: str, request: Request, payload: BackupExportIn) -> None:
    """把「谁导出了什么」写进运行日志（logs 表）；只记会话标识前缀，不记 cookie 原值。"""
    client = request.client.host if getattr(request, "client", None) else "-"
    logger.info(
        "备份导出：操作者=%s 客户端=%s 业务库=%s 认证列确认=%s",
        (session_id or "-")[:16],
        client,
        payload.include_app_db,
        payload.acknowledge_auth_columns,
    )


class RetentionIn(BaseModel):
    snapshot_keep: int = Field(..., description="本机回滚快照保留份数")
    cold_keep: int = Field(..., description="冷备保留份数")
    export_keep: int = Field(
        backup_retention.EXPORT_KEEP_DEFAULT,
        description="本机保留的导出备份副本份数",
    )


def _credentials_preview(credentials: dict) -> dict:
    phone = str(credentials.get("phone") or "")
    return {
        "phone_masked": _mask_phone(phone),
        "shop_id": credentials.get("shop_id"),
        "company_id": credentials.get("company_id"),
        "shop_name": credentials.get("shop_name"),
    }


async def _read_upload(file: UploadFile) -> bytes:
    """读取备份包：先按上限判定，再分块累计，超限 413（SEC-07）。

    绝不 `await file.read()` 整份读——300 MB 的载荷会在「不是有效的备份文件」之前
    先把内存吃满。
    """
    limit = MAX_BACKUP_UPLOAD_BYTES
    limit_mb = limit // (1024 * 1024)
    declared = getattr(file, "size", None)
    if isinstance(declared, int) and declared > limit:
        raise HTTPException(
            status_code=413,
            detail=f"备份文件不能超过 {limit_mb} MB（本次 {declared} 字节）",
        )
    # 分块落进 SpooledTemporaryFile（>8MB 自动转磁盘）：既不在内存里攒 chunks
    # （256MB 包会同时存在 chunks 与 join 结果两份），也不会让大载荷先吃满内存。
    with tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024, mode="w+b") as buf:
        total = 0
        while True:
            chunk = await file.read(UPLOAD_CHUNK_BYTES)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise HTTPException(
                    status_code=413,
                    detail=f"备份文件不能超过 {limit_mb} MB",
                )
            buf.write(chunk)
        if total == 0:
            raise HTTPException(status_code=400, detail="文件为空")
        buf.seek(0)
        return buf.read()


def _photo_counts(parsed: dict) -> Dict[str, int]:
    return {
        kind: len(parsed.get(key) or {})
        for kind, key, _label in PHOTO_KINDS
    }


def _photo_summary(parsed: dict) -> Dict[str, dict]:
    meta = parsed.get("meta") or {}
    declared = meta.get("photos") or {}
    summary: Dict[str, dict] = {}
    for kind, key, label in PHOTO_KINDS:
        blobs = parsed.get(key) or {}
        entry = declared.get(kind) or {}
        summary[kind] = {
            "label": label,
            "included": bool(entry.get("included")),
            "count": len(blobs),
            "bytes": sum(len(b) for b in blobs.values()),
            "declared_count": int(entry.get("count") or 0),
            "missing_references": int(entry.get("missing") or 0),
        }
    return summary


def _missing_contents(parsed: dict) -> List[dict]:
    includes = (parsed.get("meta") or {}).get("includes") or {}
    # 与备份点列表共用同一份口径：导出包必然含凭据（构建端无条件打包）
    return backup_points.missing_contents(backup_points.export_contents(includes))


def _default_apply(parsed: dict, diff: dict) -> Dict[str, bool]:
    includes = (parsed.get("meta") or {}).get("includes") or {}
    missing = diff.get("missing") or {}
    return {
        CONTENT_CREDENTIALS: True,
        CONTENT_RUNTIME: bool(includes.get("runtime")),
        CONTENT_APP_DB: bool(includes.get("app_db")),
        CONTENT_APP_PG: bool(includes.get("app_pg")),
        CONTENT_RECIPES: bool(includes.get("recipes_db")),
        CONTENT_STANDARD_PHOTOS: bool(includes.get("standard_photos"))
        and not missing.get(PHOTO_STANDARD),
        CONTENT_OTHER_PHOTOS: bool(includes.get("other_photos"))
        and not missing.get(PHOTO_OTHER),
        CONTENT_WASTAGE_PHOTOS: bool(includes.get("wastage_photos"))
        and not missing.get(PHOTO_WASTAGE),
        CONTENT_SCRAPER_STATE: bool(includes.get("scraper_state")),
    }


async def _validation(parsed: dict, db: DatabaseManager) -> dict:
    """两层校验：备份点内不一致阻止恢复；跨备份点差异只提示。"""
    meta = parsed.get("meta") or {}
    counts = _photo_counts(parsed)
    errors = list(parsed.get("archive_integrity_errors") or [])
    errors.extend(backup_service.archive_integrity_errors(meta, counts))

    backup_ids = {
        PHOTO_STANDARD: sorted((parsed.get("standard_photos") or {}).keys()),
        PHOTO_OTHER: sorted((parsed.get("other_photos") or {}).keys()),
        PHOTO_WASTAGE: sorted((parsed.get("wastage_photos") or {}).keys()),
    }
    diff = await backup_points.photo_difference(backup_ids, db=db)
    declared_consistency = meta.get("consistency") or {}
    # 只有「备份自身坏了」（blocking）才算 in_backup 失败；照片在源磁盘上缺失
    # 这类完整度问题不阻断恢复（跨备份点差异另走 cross_point + 强制继续那条路）。
    if (
        declared_consistency
        and declared_consistency.get("blocking")
        and not declared_consistency.get("ok", True)
    ):
        errors.extend(declared_consistency.get("errors") or [])

    return {
        "in_backup": {"ok": not errors, "errors": errors},
        "cross_point": diff,
    }


def _cleanup_temp_files(paths: Sequence[str]) -> None:
    """删除导出过程中落下的临时成员文件（成品包不在其中）。"""
    for path in paths:
        try:
            os.unlink(path)
        except OSError:
            pass


def _read_temp_bytes(path: Optional[str]) -> Optional[bytes]:
    if not path:
        return None
    with open(path, "rb") as handle:
        return handle.read()


def _report_progress(
    progress: Optional[Callable[[str, int, int, str], None]],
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


async def _collect_export_payload(
    payload: BackupExportIn,
    db: DatabaseManager,
    progress: Optional[Callable[[str, int, int], None]] = None,
) -> dict:
    """收集导出成员。

    大成员（``app.pgdump`` / 照片）只给**磁盘路径**：打包时 tar 直接流式读走，
    不再先把它们读成 bytes 堆在内存里。调用方负责用返回的 ``temp_paths``
    清理临时文件。
    """
    _report_progress(progress, "collecting")
    runtime_data = None
    if payload.include_runtime:
        runtime_data = await runtime_settings.load_runtime_settings(db)

    temp_paths: List[str] = []
    app_pg_path: Optional[str] = None
    photo_info: dict = {"members": [], "manifest": {}, "missing": {}}
    try:
        if payload.include_app_db:
            _report_progress(progress, "app_data")
            # 业务数据 = 整库 pg_dump（成员 app.pgdump），恢复端走 pg_restore 覆盖。
            # 配方表在同一个库里，随这份 dump 一起走。
            fd, app_pg_path = tempfile.mkstemp(
                suffix=".pgdump", prefix="luyun-export-"
            )
            os.close(fd)
            temp_paths.append(app_pg_path)
            await backup_service.export_pg_dump_to_file(
                app_pg_path,
                lambda written: _report_progress(
                    progress, "app_data", written, 0, "bytes"
                ),
            )

        if (
            payload.include_standard_photos
            or payload.include_other_photos
            or payload.include_wastage_photos
        ):
            _report_progress(progress, "photos_scan")
            photo_info = await backup_service.collect_hygiene_photo_paths(db)
    except Exception:
        _cleanup_temp_files(temp_paths)
        raise

    return {
        "runtime_data": runtime_data,
        "app_pg_path": app_pg_path,
        "photo_info": photo_info,
        "temp_paths": temp_paths,
    }


# ==================== 任务式导出（进度可见）====================

def _export_job_http_error(exc: ExportJobError) -> HTTPException:
    """把注册表的类型化错误映射成既有的 HTTP 语义。"""
    if isinstance(exc, ExportJobBusy):
        return HTTPException(status_code=429, detail=str(exc))
    if isinstance(exc, ExportJobNotFound):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, ExportJobGone):
        return HTTPException(status_code=410, detail=str(exc))
    if isinstance(exc, ExportJobNotReady):
        return HTTPException(status_code=409, detail=str(exc))
    return HTTPException(status_code=409, detail=str(exc) or "导出失败")


async def _register_export_archive(
    archive_path: Path,
    meta: dict,
    db: DatabaseManager,
) -> None:
    """写侧车清单 + 按保留配置收敛本机副本（同步端点与任务共用）。"""
    try:
        backup_service.write_export_sidecar(archive_path, meta)
        # 本机副本按保留配置收敛，避免导出备份无限占用磁盘
        config = await backup_retention.load_retention(db)
        backup_service.prune_export_backups(config.export_keep)
    except OSError as exc:
        # 没有侧车清单的归档无法核对校验和，会以「缺少校验清单」出现在列表里；
        # 宁可删掉本机副本，也不留一条看起来可信却无法校验的备份点。下载不受影响。
        logger.error("登记导出备份失败，已删除本机副本: %s", exc)
        try:
            archive_path.unlink(missing_ok=True)
            backup_service.export_sidecar_path(archive_path).unlink(missing_ok=True)
        except OSError:
            pass


async def _build_backup_export(
    handle: JobHandle,
    payload: BackupExportIn,
    db: DatabaseManager,
) -> JobResult:
    """把加密包写进 backup_exports；状态、TTL 与失败清理交给注册表。"""
    collected: dict = {}
    archive_path: Optional[Path] = None
    last_progress = {"done": 0, "total": 0}

    def _progress(
        stage: str,
        done: int = 0,
        total: int = 0,
        unit: str = "count",
    ) -> None:
        last_progress["done"] = int(done or 0)
        last_progress["total"] = int(total or 0)
        handle.progress(done=done, total=total, stage=stage, unit=unit)

    try:
        collected = await _collect_export_payload(payload, db, _progress)
        photo_info = collected["photo_info"]
        consistency = backup_service.photo_consistency(
            photo_info.get("manifest") or {},
            photo_info.get("missing") or {},
        )

        ts = datetime.now(credentials_store.CHINA_TZ).strftime("%Y%m%d_%H%M%S")
        filename = f"luyun_backup_{ts}.luyunbak"
        export_dir = backup_service._export_root()
        export_dir.mkdir(parents=True, exist_ok=True)
        archive_path = export_dir / filename

        # tar + 加密是同步重活：扔进线程跑，别把事件循环（KDS、爬虫）堵住
        meta = await asyncio.to_thread(
            backup_service.build_export_backup_to_file,
            str(archive_path),
            payload.passphrase,
            include_runtime=payload.include_runtime,
            runtime_data=collected["runtime_data"],
            include_app_db=payload.include_app_db,
            app_pg_source=collected["app_pg_path"],
            include_standard_photos=payload.include_standard_photos,
            include_other_photos=payload.include_other_photos,
            include_wastage_photos=payload.include_wastage_photos,
            include_scraper_state=payload.include_scraper_state,
            photo_members=photo_info.get("members"),
            photo_manifest=photo_info.get("manifest"),
            photo_missing=photo_info.get("missing"),
            consistency=consistency,
            provenance=PROVENANCE_MANUAL,
            app_version=settings.APP_VERSION,
            progress=_progress,
        )
        await _register_export_archive(archive_path, meta, db)
        if not archive_path.is_file():
            # 登记失败（侧车清单写不进去）时 _register_export_archive 会删掉本机副本，
            # 别把一条指向空路径的「完成」交给前端。
            raise ExportJobFailed("导出包登记失败，本机副本已删除")

        total = last_progress["total"]
        handle.progress(done=total, total=total, stage="done")
        logger.info(
            "📦 [审计] 导出系统备份（runtime=%s app_db=%s 整库 dump=%s "
            "标准图=%s 其它照片=%s，%.1f MB）",
            payload.include_runtime,
            payload.include_app_db,
            bool(collected.get("app_pg_path")),
            payload.include_standard_photos,
            payload.include_other_photos,
            (meta.get("archive_bytes") or 0) / 1024 / 1024,
        )
        # 本机新增了一个导出备份点：让健康结论下次读取时重算，别和列表打架。
        backup_points.invalidate_health_cache()
        return JobResult(
            artifact=archive_path,
            filename=filename,
            # 成品在 backup_exports，是备份点，归保留配置管；注册表只清任务记录。
            retain=True,
        )
    except ValueError as exc:
        if archive_path is not None:
            archive_path.unlink(missing_ok=True)
        raise ExportJobFailed(str(exc)) from exc
    except asyncio.CancelledError:
        # 超时/关停取消：临时成员由 finally 清，半成品包必须在这里删。
        if archive_path is not None:
            archive_path.unlink(missing_ok=True)
        raise
    except Exception:
        if archive_path is not None:
            archive_path.unlink(missing_ok=True)
        raise
    finally:
        _cleanup_temp_files(collected.get("temp_paths") or [])

@router.post("/export/jobs")
async def start_export_backup(
    payload: BackupExportIn,
    request: Request,
    db: DatabaseManager = Depends(get_db),
    session_id: str = Depends(require_session),
) -> Dict[str, Any]:
    """起一个导出任务，立刻返回 job_id；打包进度由状态接口轮询。

    同步返回会让浏览器干等（100 MB 级的库，实测 4 秒起步，大库更久），期间界面上
    没有任何反馈。这里改成任务：POST 立刻返回，前端按 stage/done/total 显示进度，
    完成后再去下载。
    """

    _require_auth_columns_ack(payload)
    _log_export_actor(session_id, request, payload)

    async def build(handle: JobHandle) -> JobResult:
        return await _build_backup_export(handle, payload, db)

    try:
        job_id = export_jobs.start(KIND_BACKUP, build, max_running=1)
    except ExportJobError as exc:
        raise _export_job_http_error(exc) from exc
    return {"job_id": job_id, "state": STATE_RUNNING}


@router.get("/export/jobs/{job_id}")
async def read_export_backup(job_id: str) -> Dict[str, Any]:
    """导出任务进度：state + stage + done/total。"""
    try:
        snapshot = export_jobs.state(job_id)
    except ExportJobError as exc:
        raise _export_job_http_error(exc) from exc
    return {
        "state": snapshot["state"],
        "stage": snapshot["stage"],
        "done": snapshot["done"],
        "total": snapshot["total"],
        # unit 决定前端怎么读 done/total："count" 是张数（照片），"bytes" 是字节
        "unit": snapshot.get("unit") or "count",
        "error": snapshot["error"],
        "bytes": snapshot.get("bytes") or 0,
        "name": snapshot.get("filename") or "",
    }


@router.get("/export/jobs/{job_id}/download")
async def download_export_backup(job_id: str) -> FileResponse:
    """下载已完成的导出包。包同时留在 backup_exports 里作为本机备份点。"""
    try:
        snapshot = export_jobs.state(job_id)
        path = export_jobs.path(job_id)
    except ExportJobError as exc:
        raise _export_job_http_error(exc) from exc
    filename = snapshot.get("filename") or "luyun_backup.luyunbak"
    return FileResponse(
        path,
        media_type="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )

@router.post("/export/jobs/{job_id}/cancel")
async def cancel_export_backup(
    job_id: str,
    session_id: str = Depends(require_session),
) -> Dict[str, Any]:
    """取消运行中的导出任务；已结束的任务原样返回（幂等）。"""
    try:
        snapshot = export_jobs.cancel(job_id)
    except ExportJobError as exc:
        raise _export_job_http_error(exc) from exc
    return {
        "job_id": job_id,
        "state": snapshot["state"],
        "error": snapshot["error"],
    }

@router.post("/export")
async def export_backup(
    payload: BackupExportIn,
    request: Request,
    db: DatabaseManager = Depends(get_db),
    session_id: str = Depends(require_session),
):
    """同步导出口令加密备份包，并在本机登记为一条导出备份点。

    兼容入口：管理后台走 ``/export/jobs`` 任务式（能看到进度、内存更省）。这条路径
    要把成品整包读回内存当响应体，只适合小包或脚本调用。
    """
    _require_auth_columns_ack(payload)
    _log_export_actor(session_id, request, payload)

    collected: dict = {}
    try:
        collected = await _collect_export_payload(payload, db)
        photo_info = collected["photo_info"]
        consistency = backup_service.photo_consistency(
            photo_info.get("manifest") or {},
            photo_info.get("missing") or {},
        )
        blob, meta = backup_service.build_export_backup(
            payload.passphrase,
            include_runtime=payload.include_runtime,
            runtime_data=collected["runtime_data"],
            include_app_db=payload.include_app_db,
            app_pg_bytes=_read_temp_bytes(collected["app_pg_path"]),
            include_standard_photos=payload.include_standard_photos,
            include_other_photos=payload.include_other_photos,
            include_wastage_photos=payload.include_wastage_photos,
            include_scraper_state=payload.include_scraper_state,
            photo_members={
                name: path.read_bytes()
                for name, path in (photo_info.get("members") or [])
            },
            photo_manifest=photo_info.get("manifest"),
            photo_missing=photo_info.get("missing"),
            consistency=consistency,
            provenance=PROVENANCE_MANUAL,
            app_version=settings.APP_VERSION,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        logger.error("导出系统备份失败: %s", exc)
        raise HTTPException(status_code=500, detail="导出系统备份失败")
    finally:
        _cleanup_temp_files(collected.get("temp_paths") or [])

    ts = datetime.now(credentials_store.CHINA_TZ).strftime("%Y%m%d_%H%M%S")
    filename = f"luyun_backup_{ts}.luyunbak"
    export_dir = backup_service._export_root()
    export_dir.mkdir(parents=True, exist_ok=True)
    archive_path = export_dir / filename
    try:
        archive_path.write_bytes(blob)
    except OSError as exc:
        logger.error("写本机导出副本失败: %s", exc)
    else:
        await _register_export_archive(archive_path, meta, db)

    logger.info(
        "📦 [审计] 导出系统备份（runtime=%s app_db=%s 整库 dump=%s 标准图=%s 其它照片=%s）",
        payload.include_runtime,
        payload.include_app_db,
        bool(collected.get("app_pg_path")),
        payload.include_standard_photos,
        payload.include_other_photos,
    )
    # 本机新增了一个导出备份点：让健康结论下次读取时重算，别和列表打架。
    backup_points.invalidate_health_cache()

    return StreamingResponse(
        iter([blob]),
        media_type="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _staging_http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, PermissionError):
        return HTTPException(status_code=403, detail=str(exc) or "导入暂存与当前会话不匹配")
    if isinstance(exc, TimeoutError):
        return HTTPException(status_code=410, detail=str(exc) or "预览已过期，请重新上传备份文件")
    if isinstance(exc, FileNotFoundError):
        return HTTPException(status_code=404, detail=str(exc) or "导入暂存不存在")
    return HTTPException(status_code=400, detail=str(exc))


async def _notify_scraper_state_reload() -> Optional[str]:
    """让运行中的 scraper 立即重读采集状态文件。

    整库恢复后库里是旧数据，采集器内存里的差分基线却还是恢复前的：不重读，
    它会认为恢复后到当前的订单都已采集过，于是永久漏采。

    失败不抛异常（此时库已经换完了，抛出去只会让调用方以为「恢复没生效」），
    但**不能只写日志**：返回失败原因，由响应体把「必须重启」告诉操作人。
    """
    try:
        from main import restaurant_scraper

        state = getattr(restaurant_scraper, "state", None)
        if state is None:
            return "采集器状态对象不存在"
        state.load_table_state()
        state.collected_delivery_bills = state.load_delivery_bills()
        return None
    except Exception as exc:  # noqa: BLE001 —— 进程内通知失败不该让恢复失败
        logger.warning("通知 scraper 重读采集状态失败: %s", exc)
        return str(exc) or type(exc).__name__


async def _after_restore_photo_consistency(
    touched: bool, db: DatabaseManager
) -> Optional[dict]:
    """恢复后核对「库引用的照片」是否真的在磁盘上。

    库和照片是两份数据，恢复时可以只换其中一份（旧归档不带照片、只勾选恢复
    业务数据、跨机搬运整库 dump 都会如此）。这里把恢复结果落成结论，缺图不再
    静默成功。``touched`` 为假（本次没有写库也没写照片）时不做检查。
    """
    if not touched:
        return None
    result = await backup_service.missing_hygiene_capture_ids(db)
    if not result["ok"]:
        logger.warning(
            "⚠️ [审计] 恢复后照片不一致：标准图缺 %s 张、其它照片缺 %s 张、损耗照片缺 %s 张"
            "（库已引用但磁盘上找不到，标准图清单会缺这些项，"
            "请重新上传标准图或从冷备归档补齐）",
            result["standard_missing"],
            result["other_missing"],
            result.get("wastage_missing", 0),
        )
    return result


async def _apply_parsed_backup(
    parsed: dict,
    *,
    mode: str,
    apply_credentials: bool,
    apply_runtime: bool,
    apply_app_db: bool,
    apply_recipes: bool,
    apply_standard_photos: bool,
    apply_other_photos: bool,
    apply_wastage_photos: bool,
    apply_scraper_state: bool,
    force: bool,
    db: DatabaseManager,
) -> dict:
    """将已解密的备份内容写入系统（merge 或 overwrite）。"""
    validation = await _validation(parsed, db)
    if not validation["in_backup"]["ok"]:
        raise HTTPException(
            status_code=409,
            detail={
                "reason": "backup_corrupt",
                "message": "这份备份自身不一致，已阻止恢复："
                + "；".join(validation["in_backup"]["errors"]),
                "errors": validation["in_backup"]["errors"],
            },
        )

    diff = validation["cross_point"]
    missing = diff.get("missing") or {}
    blocked: List[str] = []
    if apply_standard_photos and missing.get(PHOTO_STANDARD):
        blocked.append(CONTENT_LABELS[CONTENT_STANDARD_PHOTOS])
    if apply_other_photos and missing.get(PHOTO_OTHER):
        blocked.append(CONTENT_LABELS[CONTENT_OTHER_PHOTOS])
    if apply_wastage_photos and missing.get(PHOTO_WASTAGE):
        blocked.append(CONTENT_LABELS[CONTENT_WASTAGE_PHOTOS])
    if blocked and not force:
        raise HTTPException(
            status_code=409,
            detail={
                "reason": "photo_mismatch",
                "message": "当前数据引用的照片不在这份备份里："
                + "、".join(blocked)
                + "；请确认后强制继续，或取消勾选这类照片",
                # 应用时才发现差异，前端手里可能还是「没有差异」的旧预览。
                # 把最新结论带回去，界面才能立刻出现强制继续选项并允许同 token 重试。
                "requires_force": True,
                "cross_point": diff,
                "missing": {
                    PHOTO_STANDARD: len(missing.get(PHOTO_STANDARD) or []),
                    PHOTO_OTHER: len(missing.get(PHOTO_OTHER) or []),
                    PHOTO_WASTAGE: len(missing.get(PHOTO_WASTAGE) or []),
                },
            },
        )

    # 不兼容 / 不可恢复的组合必须在**建前置快照之前**判掉：留到应用阶段才发现，
    # 会白建一份快照，而那时快照里已经含了刚写进去的凭据/运行配置。
    app_db_bytes = parsed["app_db_bytes"]
    app_pg_bytes = parsed.get("app_pg_bytes")

    if apply_app_db and app_db_bytes is not None and app_pg_bytes is None:
        # 不静默跳过：SQLite 时代的包（业务数据成员是 app.db）灌不进 PostgreSQL。
        raise HTTPException(
            status_code=400,
            detail=(
                "这份备份里的业务数据是 SQLite 库（app.db），不能直接灌进 PostgreSQL。"
                "请改用业务数据成员是 app.pgdump 的备份（当前后端导出的包即是），"
                "或在「备份中心 → 备份点 → 本机回滚快照」用「恢复整库数据」"
            ),
        )
    if apply_app_db and app_pg_bytes is not None and mode != "overwrite":
        # pg_restore --clean 是库级操作，没有逐表合并的粒度
        raise HTTPException(
            status_code=400,
            detail=(
                "PostgreSQL 的业务数据只能整库覆盖恢复（pg_restore --clean），"
                "不支持合并导入。请把恢复模式改成「覆盖」后重试"
            ),
        )
    if apply_recipes and not (apply_app_db and app_pg_bytes is not None):
        # 配方表在业务库里，没有独立的恢复路径：只勾配方、不恢复业务数据什么也不会发生，
        # 静默跳过等于骗调用方。
        raise HTTPException(
            status_code=400,
            detail=(
                "配方数据随业务数据（整库 app.pgdump）一起恢复，没有单独的配方成员。"
                "请改为勾选「业务数据」"
            ),
        )

    will_touch_db = apply_app_db and app_pg_bytes is not None
    will_touch_photos = (
        (apply_standard_photos and bool(parsed.get("standard_photos")))
        or (apply_other_photos and bool(parsed.get("other_photos")))
        or (apply_wastage_photos and bool(parsed.get("wastage_photos")))
    )
    # 任何一类内容被写回都算一次恢复：凭据 / 运行配置 / 采集状态同样要能退回去
    will_restore = bool(
        (apply_credentials and parsed.get("credentials"))
        or (apply_runtime and parsed["runtime"] is not None)
        or (apply_scraper_state and parsed.get("run_state"))
        or will_touch_db
        or will_touch_photos
    )

    snapshot_ts: Optional[str] = None
    if will_restore:
        try:
            snapshot_ts = backup_points.create_pre_restore_snapshot(
                PROVENANCE_PRE_IMPORT
            )
        except Exception as exc:
            logger.error("前置快照创建失败，拒绝执行恢复: %s", exc)
            raise HTTPException(
                status_code=500,
                detail="前置快照创建失败，已拒绝执行本次恢复（当前数据保持不变）",
            )

    applied: Dict[str, bool] = {content: False for content in CONTENT_LABELS}
    # 「恢复成功了，但运行期还差一步」的地方都记在这里，随响应回给操作人。
    # 只写服务端日志等于没说：页面显示成功，漏采却要几天后才被发现。
    restore_warnings: List[str] = []

    # 逐表合并报告只属于 SQLite 的逐表合并路径；整库恢复没有「部分成功」，
    # 保留空 dict 是为了不改动响应结构。
    merge_reports: Dict[str, dict] = {}

    auth_restored = False
    if apply_app_db and app_pg_bytes is not None:
        # 与「本机回滚快照 → 恢复整库数据」同一条路径：断连 → pg_restore --clean
        # → 连回来（含 identity 序列重置）。
        try:
            # 返回值直接进响应：只接受布尔，别把替身/未来实现的对象漏给 JSON 序列化。
            auth_restored = bool(
                await backup_service.restore_app_pg_from_bytes(db, app_pg_bytes)
            )
            applied[CONTENT_APP_PG] = True
        except backup_service.RestoreNotAppliedError as exc:
            # T2-V1：``pg_restore`` 自己就失败了（退出码非 0，什么都没改写），重连
            # 也没成功。这与「已恢复但接不回」的出路正好相反：库还是恢复前的样子
            # （或只被部分改写），运维必须重新恢复一次，绝不能按「已恢复」跳过。
            logger.error("应用 PostgreSQL 整库备份恢复失败，且数据库连接未能接回: %s", exc)
            raise HTTPException(
                status_code=500,
                detail=(
                    "整库恢复未成功（pg_restore 失败），且数据库连接未能接回（应用此刻不可用）。"
                    "本次恢复未生效、备份里的数据没有恢复到位（库可能仍是恢复前的样子，"
                    "也可能已被部分改写）；请重启应用后重新执行一次恢复，不要跳过重新恢复。"
                ),
            ) from exc
        except backup_service.RestoreReconnectError as exc:
            # DATA-01：库已经恢复，但业务连接没接回来。这条终态不会自愈，
            # 不能按「请稍后重试」打发——重试也连不上，只能重启应用。
            logger.error("应用 PostgreSQL 整库备份已恢复，但重连失败: %s", exc)
            raise HTTPException(
                status_code=500,
                detail=(
                    "整库数据已恢复，但数据库连接未能接回（应用此刻不可用）。"
                    "请重启应用后重试；重试前不需要再恢复一次。"
                ),
            ) from exc
        except Exception as exc:
            logger.error("应用 PostgreSQL 整库备份失败: %s", exc)
            raise HTTPException(
                status_code=500,
                detail=(
                    "应用 PostgreSQL 整库备份失败。当前库可能处于部分恢复状态，"
                    "请用恢复前自动生成的那份本机回滚快照重试"
                ),
            )

    # 整库恢复同时覆盖业务数据与配方数据：配方表与业务表在同一个库里，
    # 没有「只恢复配方」的粒度。
    if apply_recipes and applied[CONTENT_APP_PG]:
        applied[CONTENT_RECIPES] = True

    # 顺序原则：唯一不可逆的整库恢复先做。它的失败会直接把请求打断，
    # 不会留下「凭据已换、库没恢复」的半套状态。文件类（凭据/采集状态）
    # 与 DB 内的运行配置放在它之后：运行配置本来就会被整库结构覆盖，
    # 必须先恢复库再写它。此时若后置步骤失败，响应会明确「库已恢复、
    # 这一项没写回」，操作人可以用前置快照回滚，而不是以为整体没生效。
    if apply_credentials:
        try:
            credentials_store.save_credentials(parsed["credentials"])
            applied[CONTENT_CREDENTIALS] = True
        except ValueError as exc:
            if applied[CONTENT_APP_PG]:
                restore_warnings.append(
                    f"整库已恢复，但备份里的 POS 凭据无效，未写回：{exc}"
                )
            else:
                raise HTTPException(status_code=400, detail=f"备份中的凭据无效：{exc}")
        # 更新用的 GitHub 凭据与 POS 凭据同一把密钥：跟着「凭据」一起回滚，
        # 否则换机/还原后「系统更新」要重新申请 PAT。
        github_bytes = parsed.get("github_release_enc")
        if github_bytes:
            try:
                github_path = backup_service.get_github_release_credential_path()
                github_path.parent.mkdir(parents=True, exist_ok=True)
                github_path.write_bytes(github_bytes)
                try:
                    os.chmod(github_path, 0o600)
                except OSError:
                    pass
            except OSError as exc:
                logger.warning("恢复 GitHub 更新凭据失败: %s", exc)
                restore_warnings.append(f"GitHub 更新凭据未写回：{exc}")

    if apply_scraper_state and parsed.get("run_state"):
        restored_state = backup_service.restore_run_state(parsed["run_state"])
        applied[CONTENT_SCRAPER_STATE] = bool(restored_state)
        if not restored_state:
            logger.warning("采集状态写回失败：备份里没有可用的运行期状态")
            restore_warnings.append(
                "采集状态没有可用的内容，本次未写回；采集器仍按当前基线工作"
            )

    if apply_runtime and parsed["runtime"] is not None:
        try:
            await runtime_settings.save_runtime_settings(db, parsed["runtime"])
            applied[CONTENT_RUNTIME] = True
        except ValueError as exc:
            if applied[CONTENT_APP_PG]:
                restore_warnings.append(
                    f"整库已恢复，但备份里的运行配置无效，未写回：{exc}"
                )
            else:
                raise HTTPException(status_code=400, detail=f"备份中的运行配置无效：{exc}")

    restored_photos = {PHOTO_STANDARD: 0, PHOTO_OTHER: 0, PHOTO_WASTAGE: 0}
    if apply_standard_photos or apply_other_photos or apply_wastage_photos:
        restored_photos = backup_points.restore_photos(
            parsed.get("standard_photos") if apply_standard_photos else {},
            parsed.get("other_photos") if apply_other_photos else {},
            parsed.get("wastage_photos") if apply_wastage_photos else {},
        )
        # 勾了不等于恢复成功：包内该类照片可能是空的，或者逐张写盘失败（权限/磁盘满）。
        # 只有真的落盘了才把这类标成 applied，否则响应会谎报「已恢复」。
        for content, label, requested in (
            (CONTENT_STANDARD_PHOTOS, "标准照片", apply_standard_photos),
            (CONTENT_OTHER_PHOTOS, "其它照片", apply_other_photos),
            (CONTENT_WASTAGE_PHOTOS, "损耗照片", apply_wastage_photos),
        ):
            if not requested:
                continue
            key = {
                CONTENT_STANDARD_PHOTOS: PHOTO_STANDARD,
                CONTENT_OTHER_PHOTOS: PHOTO_OTHER,
                CONTENT_WASTAGE_PHOTOS: PHOTO_WASTAGE,
            }[content]
            count = int(restored_photos.get(key, 0) or 0)
            applied[content] = count > 0
            if count <= 0:
                restore_warnings.append(
                    f"{label}没有恢复：备份包里没有这类照片，或写入照片目录失败，请查看运行日志"
                )

    photo_consistency = await _after_restore_photo_consistency(
        bool(
            applied[CONTENT_APP_PG]
            or applied[CONTENT_STANDARD_PHOTOS]
            or applied[CONTENT_OTHER_PHOTOS]
            or applied[CONTENT_WASTAGE_PHOTOS]
        ),
        db,
    )

    logger.info(
        "📥 [审计] 已导入系统备份 mode=%s applied=%s snapshot=%s",
        mode,
        applied,
        snapshot_ts,
    )

    if applied[CONTENT_CREDENTIALS]:
        await _notify_scraper_reload()
    if applied[CONTENT_RUNTIME]:
        await _notify_scraper_reload_runtime(db)
    if applied[CONTENT_SCRAPER_STATE]:
        reload_error = await _notify_scraper_state_reload()
        if reload_error:
            restore_warnings.append(
                "采集状态已写回，但运行中的采集器没有重读成功"
                f"（{reload_error}）：请重启应用，否则恢复后到重启前的订单可能漏采"
            )

    if applied[CONTENT_APP_PG] and not auth_restored:
        restore_warnings.append(
            "整库已恢复，但当前管理员登录数据未能写回：备份里的旧账号/会话已生效，"
            "请用备份时的管理员密码登录；如果已不记得，需要按部署文档重置管理员。"
        )
    session_invalidated = (
        (applied[CONTENT_APP_PG] and not auth_restored) or applied[CONTENT_CREDENTIALS]
    )
    merge_failed_rows = sum(
        int(report.get("total_failed") or 0) for report in merge_reports.values()
    )
    return {
        "success": True,
        "mode": mode,
        "applied": applied,
        "applied_labels": [
            CONTENT_LABELS[c] for c, done in applied.items() if done
        ],
        "photos_restored": restored_photos,
        "photo_consistency": photo_consistency,
        "snapshot_ts": snapshot_ts,
        "session_invalidated": session_invalidated,
        "auth_restored": auth_restored,
        "warnings": restore_warnings,
        "merge_failed_rows": merge_failed_rows,
        "merge_reports": merge_reports,
    }


@router.post("/import/preview")
async def import_backup_preview(
    file: UploadFile = File(...),
    passphrase: str = Form(...),
    session_id: str = Depends(require_session),
    db: DatabaseManager = Depends(get_db),
):
    """解密备份、写入导入暂存并返回解析结果与两层校验结论。"""
    backup_import_staging.cleanup_expired_staging()
    content = await _read_upload(file)
    try:
        # PBKDF2 + 解密 + tar 解包 + 逐成员 SHA-256 都是纯 CPU 的同步活，
        # 直接在 async 端点里跑会把单 worker 的事件循环整个堵住（其他请求/WS 心跳
        # 全停）。丢到线程池，并给一个上限：卡住的包不该让请求无限挂着。
        parsed = await asyncio.wait_for(
            asyncio.to_thread(backup_service.parse_backup, content, passphrase),
            timeout=BACKUP_PARSE_TIMEOUT_SECONDS,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except asyncio.TimeoutError:
        raise HTTPException(status_code=504, detail="备份包解析超时，请确认文件是否完整")

    import_token = backup_import_staging.create_staging(session_id, parsed)
    meta = parsed["meta"]
    includes = meta.get("includes") or {}
    validation = await _validation(parsed, db)
    diff = validation["cross_point"]
    will_touch = bool(
        parsed.get("app_pg_bytes")
        or parsed.get("standard_photos")
        or parsed.get("other_photos")
    )
    return {
        "success": True,
        "import_token": import_token,
        "meta": meta,
        "includes": includes,
        "credentials_preview": _credentials_preview(parsed["credentials"]),
        "has_runtime": parsed["runtime"] is not None,
        "has_sqlite_app_db": parsed["app_db_bytes"] is not None,
        "has_app_pg": parsed.get("app_pg_bytes") is not None,
        "photos": _photo_summary(parsed),
        "missing": _missing_contents(parsed),
        "validation": validation,
        "restore_allowed": validation["in_backup"]["ok"],
        "requires_force": diff["has_difference"],
        "default_apply": _default_apply(parsed, diff),
        "pre_snapshot": {
            "will_create": will_touch,
            "provenance": PROVENANCE_PRE_IMPORT,
            "provenance_label": PROVENANCE_LABELS[PROVENANCE_PRE_IMPORT],
        },
        "pre_snapshot_provenance": PROVENANCE_PRE_IMPORT,
    }


@router.post("/import/apply")
async def import_backup_apply(
    import_token: str = Form(...),
    mode: str = Form(...),
    apply_credentials: bool = Form(True),
    apply_runtime: bool = Form(False),
    apply_app_db: bool = Form(True),
    apply_recipes: bool = Form(True),
    apply_standard_photos: bool = Form(True),
    apply_other_photos: bool = Form(True),
    apply_wastage_photos: bool = Form(True),
    apply_scraper_state: bool = Form(True),
    force: bool = Form(False),
    session_id: str = Depends(require_session),
    db: DatabaseManager = Depends(get_db),
):
    """从导入暂存应用备份内容（merge 或 overwrite）。"""
    if mode not in ("merge", "overwrite"):
        raise HTTPException(status_code=400, detail="mode 必须是 merge 或 overwrite")

    backup_import_staging.cleanup_expired_staging()
    # 先读取、成功后再丢弃：photo_mismatch 409 时前端会带着 force 重试同一个
    # import_token，提前删暂存会让那次重试必然 404，强制继续这条安全阀就走不通。
    try:
        parsed = backup_import_staging.load_parsed_from_staging(import_token, session_id)
    except (FileNotFoundError, PermissionError, TimeoutError) as exc:
        raise _staging_http_error(exc) from exc

    # CORR-07：与「本机回滚快照」互斥——两条链路的 pg_restore --clean 会互相踩。
    with _restore_exclusive("备份导入"):
        result = await _apply_parsed_backup(
            parsed,
            mode=mode,
            apply_credentials=apply_credentials,
            apply_runtime=apply_runtime,
            apply_app_db=apply_app_db,
            apply_recipes=apply_recipes,
            apply_standard_photos=apply_standard_photos,
            apply_other_photos=apply_other_photos,
            apply_wastage_photos=apply_wastage_photos,
            apply_scraper_state=apply_scraper_state,
            force=force,
            db=db,
        )
    backup_import_staging.discard_staging(import_token)
    # 恢复会写出一份前置快照备份点：健康结论需要重算。
    backup_points.invalidate_health_cache()
    return result


@router.get("/snapshots")
async def list_backup_snapshots():
    """列出本地回滚快照（兼容入口）。"""
    return {"success": True, "snapshots": backup_service.list_snapshots()}


@router.post("/snapshots/{ts}/rollback")
async def rollback_snapshot(
    ts: str,
    apply_standard_photos: bool = True,
    apply_other_photos: bool = True,
    apply_wastage_photos: bool = True,
    db: DatabaseManager = Depends(get_db),
    session_id: str = Depends(require_session),
):
    """回滚到指定本机回滚快照；写入前先给当前状态建一份前置快照。"""
    if not _SNAPSHOT_TS_RE.fullmatch(ts):
        raise HTTPException(status_code=404, detail="快照不存在")

    snap_dir = backup_service._snapshot_root() / ts
    if not snap_dir.is_dir():
        raise HTTPException(status_code=404, detail="快照不存在")

    basic = backup_points.validate_backup_point(f"snapshot:{ts}")
    if not basic.get("ok"):
        raise HTTPException(
            status_code=409,
            detail={
                "reason": "backup_corrupt",
                "message": "这份快照没有通过基础校验，已阻止恢复："
                + "；".join(basic.get("messages") or []),
            },
        )

    # CORR-07：与「备份导入」互斥，第二个请求 409 且不执行任何 pg_restore。
    with _restore_exclusive("快照回滚"):
        return await _rollback_snapshot_locked(
            ts,
            snap_dir,
            apply_standard_photos=apply_standard_photos,
            apply_other_photos=apply_other_photos,
            apply_wastage_photos=apply_wastage_photos,
            db=db,
        )


async def _rollback_snapshot_locked(
    ts: str,
    snap_dir: Path,
    *,
    apply_standard_photos: bool,
    apply_other_photos: bool,
    apply_wastage_photos: bool,
    db: DatabaseManager,
) -> dict:
    """真正执行回滚（调用方已持恢复互斥、已完成快照校验）。"""
    try:
        pre_ts = backup_points.create_pre_restore_snapshot(PROVENANCE_PRE_ROLLBACK)
    except Exception as exc:
        logger.error("前置快照创建失败，拒绝执行回滚: %s", exc)
        raise HTTPException(
            status_code=500,
            detail="前置快照创建失败，已拒绝执行本次回滚（当前数据保持不变）",
        )

    applied: Dict[str, bool] = {content: False for content in CONTENT_LABELS}
    snap_pg = snap_dir / "app.pgdump"
    if snap_pg.is_file():
        # 先断开自己的连接：pg_restore --clean 要 drop 并重建对象，我方连接上的
        # 未提交事务会持有表锁、让 drop 卡住。断开后采集侧的写入会直接失败一轮
        # （各自的错误处理会记失败计数），这是整库恢复的固有代价。
        await db.close()
        # 日志存储是独立的第二条连接（services/log_storage.py 的 _connect 讲了为什么），
        # 恢复流程碰不到它；这里显式通知，让两个连接的断开窗口对齐。见那个函数的
        # docstring。不抛异常，也不阻塞恢复。
        await backup_service.notify_log_storage_reconnect()
        try:
            await asyncio.to_thread(backup_service.restore_pg_dump_sync, str(snap_pg))
        except Exception as exc:
            logger.error("PostgreSQL 整库恢复失败: %s", exc)
            # 尽力把连接恢复回来，让服务还能提供只读状态与再次尝试的入口；
            # 但接不回来时必须说出来（DATA-01）：这条终态不会自愈。
            if not await db.connect():
                raise HTTPException(
                    status_code=500,
                    detail=(
                        "PostgreSQL 整库恢复失败，且数据库连接未能接回（应用此刻不可用）。"
                        "请重启应用后重试；库可能已被部分改写，重启后请先用回滚快照恢复。"
                    ),
                ) from exc
            raise HTTPException(
                status_code=500,
                detail=f"PostgreSQL 整库恢复失败：{exc}",
            ) from exc
        if not await db.connect():
            raise HTTPException(
                status_code=500,
                detail=(
                    "整库已恢复，但数据库连接未能接回（应用此刻不可用）；"
                    "请重启应用后重试，不需要再恢复一次。"
                ),
            )
        applied[CONTENT_APP_PG] = True
        # 配方表在同一个库里：整库恢复即覆盖了配方数据。
        applied[CONTENT_RECIPES] = True

    snap_cred = snap_dir / "credentials.enc"
    if snap_cred.is_file():
        cred_path = backup_service.get_credentials_file_path()
        os.makedirs(os.path.dirname(cred_path), exist_ok=True)
        import shutil

        shutil.copy2(str(snap_cred), cred_path)
        try:
            os.chmod(cred_path, 0o600)
        except OSError:
            pass
        # 密钥文件与凭据成对恢复，否则凭据无法解密
        snap_key = snap_dir / ".cred_key"
        if snap_key.is_file():
            key_path = os.path.join(os.path.dirname(cred_path), ".cred_key")
            shutil.copy2(str(snap_key), key_path)
            try:
                os.chmod(key_path, 0o600)
            except OSError:
                pass
        credentials_store.reload()
        applied[CONTENT_CREDENTIALS] = True

    # 采集状态与更新凭据：与库一起回滚，否则恢复后采集器按旧基线漏单、
    # 「系统更新」页还要重新申请 PAT。
    restore_warnings: List[str] = []
    snap_run_state = snap_dir / "run_state.json"
    if snap_run_state.is_file():
        try:
            payload = json.loads(snap_run_state.read_text(encoding="utf-8"))
            applied[CONTENT_SCRAPER_STATE] = bool(
                backup_service.restore_run_state(payload)
            )
            if not applied[CONTENT_SCRAPER_STATE]:
                restore_warnings.append(
                    "快照里的采集状态没有可用内容，本次未回滚；"
                    "采集器仍按回滚前的基线工作，可能漏采"
                )
        except Exception as exc:  # noqa: BLE001 —— 已换完库，不能半路抛错
            logger.warning("回滚采集状态失败: %s", exc)
            restore_warnings.append(
                f"采集状态未能回滚（{exc}）：采集器仍按回滚前的基线工作，"
                "请重启应用，否则可能漏采"
            )

    snap_github = snap_dir / "github_release.enc"
    if snap_github.is_file():
        try:
            import shutil as _shutil

            github_path = backup_service.get_github_release_credential_path()
            github_path.parent.mkdir(parents=True, exist_ok=True)
            _shutil.copy2(str(snap_github), github_path)
            try:
                os.chmod(github_path, 0o600)
            except OSError:
                pass
        except OSError as exc:
            logger.warning("回滚 GitHub 更新凭据失败: %s", exc)

    restored_photos = {PHOTO_STANDARD: 0, PHOTO_OTHER: 0, PHOTO_WASTAGE: 0}
    kinds = []
    if apply_standard_photos:
        kinds.append(PHOTO_STANDARD)
    if apply_other_photos:
        kinds.append(PHOTO_OTHER)
    if apply_wastage_photos:
        kinds.append(PHOTO_WASTAGE)
    if kinds:
        restored_photos = backup_service.restore_snapshot_photos(ts, kinds)
        applied[CONTENT_STANDARD_PHOTOS] = bool(apply_standard_photos)
        applied[CONTENT_OTHER_PHOTOS] = bool(apply_other_photos)
        applied[CONTENT_WASTAGE_PHOTOS] = bool(apply_wastage_photos)

    photo_consistency = await _after_restore_photo_consistency(
        bool(
            applied[CONTENT_APP_PG]
            or applied[CONTENT_STANDARD_PHOTOS]
            or applied[CONTENT_OTHER_PHOTOS]
            or applied[CONTENT_WASTAGE_PHOTOS]
        ),
        db,
    )

    logger.info(
        "⏪ [审计] 快照回滚完成 ts=%s applied=%s pre_snapshot=%s",
        ts,
        applied,
        pre_ts,
    )
    await _notify_scraper_reload()
    await _notify_scraper_reload_runtime(db)
    if applied[CONTENT_SCRAPER_STATE]:
        reload_error = await _notify_scraper_state_reload()
        if reload_error:
            restore_warnings.append(
                "采集状态已回滚，但运行中的采集器没有重读成功"
                f"（{reload_error}）：请重启应用，否则回滚后到重启前的订单可能漏采"
            )
    # 回滚本身会新建一份前置快照备份点：健康结论需要重算。
    backup_points.invalidate_health_cache()

    return {
        "success": True,
        "ts": ts,
        "applied": applied,
        "applied_labels": [CONTENT_LABELS[c] for c, done in applied.items() if done],
        "photos_restored": restored_photos,
        "photo_consistency": photo_consistency,
        "snapshot_ts": pre_ts,
        "session_invalidated": (
            applied[CONTENT_APP_PG] or applied[CONTENT_CREDENTIALS]
        ),
        "warnings": restore_warnings,
    }


# ==================== 备份点清单 / 校验 / 健康 ====================

@router.get("/points")
async def list_points(db: DatabaseManager = Depends(get_db)):
    """统一备份点列表 + 备份健康结论 + 不备份清单。"""
    points = backup_points.list_backup_points()
    health = backup_points.get_health_cache()
    if health is None:
        health = backup_points.refresh_backup_health()
    return {
        "success": True,
        "points": points,
        "health": health,
        "not_backed_up": backup_points.NOT_BACKED_UP,
        "medium_labels": backup_points.MEDIUM_LABELS,
        "medium_purposes": backup_points.MEDIUM_PURPOSES,
        # 导出面板据此渲染。后端只剩 PostgreSQL（ADR 0089）：业务数据成员固定是
        # app.pgdump，只能整库覆盖恢复。
        "backend": "postgres",
        "export_app_db_supported": True,
        "app_db_export_format": "pgdump",
        "app_db_restore_mode": "overwrite_only",
        # 快照根目录下名字不合规的目录：只展示（谁占了磁盘），不可恢复、不提供删除。
        "unknown_dirs": backup_service.list_unknown_snapshot_dirs(),
    }


async def _existing_public_tables(db: DatabaseManager) -> set:
    """库里真实存在的表名（判断清单里哪些表还没应用迁移）。"""
    conn = getattr(db, "_conn", db)
    try:
        cursor = await conn.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
        )
        rows = await cursor.fetchall()
    except Exception as exc:  # noqa: BLE001 —— 清单接口不因探测失败而 500
        logger.warning("读取库表清单失败，按全部未应用展示: %s", exc)
        return set()
    return {row[0] for row in rows if row and row[0]}


@router.get("/tables")
async def backup_table_inventory(db: DatabaseManager = Depends(get_db)):
    """「这个包里装了什么」的表清单：整库 pg_dump 覆盖的每一张表。

    分组的唯一出处是 ``db_core/schema.py`` 的 ``TABLE_GROUPS``（Admin 数据浏览器
    共用同一份），再补上不在业务分组里的系统表。``present=false`` 表示结构已声明
    但迁移还没应用（例如 ``0034`` 的两张复盘表）——页面据此标注，不假装备份里有。
    """
    existing = await _existing_public_tables(db)
    groups = []
    pending: List[str] = []
    for key, label, tables in TABLE_GROUPS + (("system", "系统表", SYSTEM_TABLES),):
        rows = []
        for name in tables:
            present = name in existing
            rows.append({"name": name, "present": present})
            if not present:
                pending.append(name)
        groups.append({"key": key, "label": label, "tables": rows})
    return {
        "groups": groups,
        "total": sum(len(group["tables"]) for group in groups),
        "present_count": sum(
            1 for group in groups for table in group["tables"] if table["present"]
        ),
        "pending": pending,
    }


@router.get("/points/{point_id}/download")
async def download_point(
    point_id: str,
    _session_id: str = Depends(require_session),
) -> FileResponse:
    """按备份点下载导出备份包（不依赖 30 分钟的导出任务内存记录）。"""
    point = backup_points.get_backup_point(point_id)
    if point is None:
        raise HTTPException(status_code=404, detail="备份点不存在")
    if point.get("medium") != backup_points.MEDIUM_EXPORT:
        raise HTTPException(status_code=404, detail="该备份点不支持下载")
    location = point.get("location")
    if not location:
        raise HTTPException(status_code=410, detail="备份文件已被清理，请重新导出")
    path = Path(location).resolve()
    # 备份点清单是唯一入口，这里仍再收一次根目录：即使清单被写坏也不许越界读文件。
    if not path.is_relative_to(backup_service._export_root().resolve()):
        raise HTTPException(status_code=404, detail="备份文件路径无效")
    if not path.is_file():
        raise HTTPException(status_code=410, detail="备份文件已被清理，请重新导出")
    filename = (point.get("detail") or {}).get("name") or path.name
    return FileResponse(
        path,
        media_type="application/octet-stream",
        filename=filename,
    )


@router.post("/points/{point_id}/validate")
async def validate_point(point_id: str):
    """对单个备份点只读执行基础校验。"""
    try:
        return {"success": True, "result": backup_points.validate_backup_point(point_id)}
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="备份点不存在")


@router.get("/health")
async def backup_health():
    """备份健康结论（启动时算一次，可手动重跑）。"""
    health = backup_points.get_health_cache()
    if health is None:
        health = backup_points.refresh_backup_health()
    return {"success": True, "health": health}


@router.post("/health/refresh")
async def refresh_backup_health():
    """手动重跑备份健康。"""
    return {"success": True, "health": backup_points.refresh_backup_health()}


# ==================== 保留配置与清理 ====================

@router.get("/retention")
async def get_retention(db: DatabaseManager = Depends(get_db)):
    """当前保留配置、默认值与上限，以及按当前配置的删除预览。"""
    config = await backup_retention.load_retention(db)
    return {
        "success": True,
        "config": config.to_dict(),
        "limits": backup_retention.limits(),
        "preview": backup_points.cleanup_preview(config),
    }


class CleanupIn(BaseModel):
    """清理的二次确认令牌（来自预览响应，见 services/backup_points.cleanup_plan_token）。"""

    plan_token: Optional[str] = None


@router.put("/retention")
async def put_retention(
    payload: RetentionIn,
    db: DatabaseManager = Depends(get_db),
    session_id: str = Depends(require_session),
):
    """保存保留配置——**不删除任何备份点**。

    旧实现把「保存配置」和「立即清理」塞进同一个请求：点一次保存就不可逆地
    删掉超出份数的备份点，而操作人在弹窗里看到的是「保存保留配置」。配置是
    配置，删除是删除。保存只写配置并返回按新配置算出的清理预览与令牌；真要
    删，走 POST /cleanup 并带上这个令牌。
    """
    try:
        config = backup_retention.validate_retention(payload.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    try:
        saved = await backup_retention.save_retention_config(db, config)
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    preview = backup_points.cleanup_preview(saved)
    backup_points.refresh_backup_health()
    return {
        "success": True,
        "config": saved.to_dict(),
        "limits": backup_retention.limits(),
        "preview": preview,
        "plan_token": backup_points.cleanup_plan_token(preview),
    }


@router.post("/cleanup/preview")
async def cleanup_preview(
    payload: Optional[RetentionIn] = None,
    session_id: str = Depends(require_session),
):
    """预览「将删除哪些备份点」，不修改任何内容。

    预览会告诉操作人「将删掉哪几个」，所以它本身也不能是匿名可调的：拿得到
    清单就等于确认了删除范围（P1-1）。
    """
    config = None
    if payload is not None:
        try:
            config = backup_retention.validate_retention(payload.model_dump())
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
    preview = backup_points.cleanup_preview(config)
    return {
        "success": True,
        "preview": preview,
        "plan_token": backup_points.cleanup_plan_token(preview),
    }


@router.post("/cleanup")
async def run_cleanup(
    payload: Optional[CleanupIn] = None,
    db: DatabaseManager = Depends(get_db),
    session_id: str = Depends(require_session),
):
    """按当前保留配置执行清理；删除集合必须与预览确认过的一致。

    只给「有东西要删」的情况加令牌门槛：没东西可删时不存在误删对象，让脚本与
    「立即清理」在空计划下照样返回成功。计划一变（预览之后多了/少了备份点），
    令牌就对不上，请求以 409 拒绝——刷新预览再确认一次即可。
    """
    config = await backup_retention.load_retention(db)
    preview = backup_points.cleanup_preview(config)
    token = backup_points.cleanup_plan_token(preview)
    pending = sum(
        len((preview.get(section) or {}).get("delete") or [])
        for section in ("snapshot", "export", "cold")
    )
    supplied = (payload.plan_token if payload is not None else None) or ""
    if pending and supplied != token:
        raise HTTPException(
            status_code=409,
            detail=(
                "清理计划已变化或尚未确认：请先刷新「将删除」清单，"
                "再点一次「立即清理」"
            ),
        )
    # 清理同样会不可逆地删数据：与恢复共用一把锁，避免「恢复刚写到一半、
    # 清理把前置快照删了」。删除范围钉死为这次令牌对应的预览集合。
    confirmed_ids = [
        entry["id"]
        for section in ("snapshot", "export", "cold")
        for entry in (preview.get(section) or {}).get("delete") or []
    ]
    with _restore_exclusive("备份清理"):
        result = backup_points.apply_cleanup(
            config, preview=preview, confirmed_ids=confirmed_ids
        )
    backup_points.refresh_backup_health()
    return {"success": True, "plan_token": token, **result}
