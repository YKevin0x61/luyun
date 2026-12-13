#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Build the default ReleaseUpdate wired to config + real adapters."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from config import settings
from services.app_runtime import get_runtime
from services.github_release_config import get_effective_config
from services.release_update import PeakHoursPort, ReleaseUpdate
from services.release_update.github_releases import GitHubReleasesAdapter
from services.release_update.history import FileUpdateHistory
from services.release_update.job_control import build_job_stopper
from services.release_update.job_state import FileJobStateStore
from services.release_update.local_store import LocalReleaseStore
from services.release_update.manifest_identity import ReleaseManifestAdapter
from services.release_update.oneshot import build_oneshot_starter
from services.release_update.peak_hours import BusinessHoursPeakAdapter
from services.release_update.preflight_env import DefaultPreflightEnvAdapter
from services.release_update.readiness import AppReadinessAdapter


def _live_db():
    runtime = get_runtime()
    return runtime.db if runtime is not None else None


def default_deploy_dir() -> Path:
    configured = (settings.RELEASE_UPDATE_REPO_DIR or "").strip()
    if configured:
        return Path(configured)
    # Project root (services/release_update/factory.py → ../../..)
    return Path(__file__).resolve().parents[2]


# Back-compat alias for callers that still import the old name.
default_repo_dir = default_deploy_dir


def local_store_dir(deploy_dir: Optional[Path] = None) -> Path:
    """本地发行包根目录：显式配置优先，相对路径相对部署目录。"""
    base = Path(deploy_dir) if deploy_dir is not None else default_deploy_dir()
    configured = (settings.RELEASE_LOCAL_STORE_DIR or "").strip()
    if configured:
        path = Path(configured).expanduser()
        if not path.is_absolute():
            path = base / path
        return path
    return base / "data" / "release_bundles"


def build_local_release_store(
    *, deploy_dir: Optional[Path] = None
) -> LocalReleaseStore:
    return LocalReleaseStore(
        local_store_dir(deploy_dir),
        keep_versions=settings.RELEASE_LOCAL_KEEP_VERSIONS,
        max_upload_bytes=settings.RELEASE_LOCAL_MAX_UPLOAD_MB * 1024 * 1024,
        max_extract_bytes=settings.RELEASE_LOCAL_MAX_EXTRACT_MB * 1024 * 1024,
        max_files=settings.RELEASE_LOCAL_MAX_FILES,
    )


def build_release_update(
    *,
    peak_hours: Optional[PeakHoursPort] = None,
) -> ReleaseUpdate:
    gh = get_effective_config()
    deploy_dir = default_deploy_dir()
    return ReleaseUpdate(
        installed=ReleaseManifestAdapter(deploy_dir),
        github=GitHubReleasesAdapter(
            repo=gh.repo or "",
            token=gh.token,
        ),
        app_version=settings.APP_VERSION,
        job_store=FileJobStateStore(),
        # systemd oneshot vs Docker detached — follows LUYUN_DEPLOY_MODE / runtime.
        oneshot=build_oneshot_starter(),
        job_stopper=build_job_stopper(),
        peak_hours=peak_hours or BusinessHoursPeakAdapter(),
        preflight_env=DefaultPreflightEnvAdapter(deploy_dir),
        readiness=AppReadinessAdapter(_live_db),
        history=FileUpdateHistory(),
        local_store=build_local_release_store(deploy_dir=deploy_dir),
    )
