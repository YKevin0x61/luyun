#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Update Job oneshot entry: run Apply Update outside the web process.

Invoked by deploy/luyun-update.service (Type=oneshot) or Docker detached starter.
Reads queued intent from data/update_job.json, runs backup → fetch bundle →
install (atomic switch) → conditional deps → apply pending migrations → restart,
and writes progress back for Admin polling.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from dataclasses import replace
from pathlib import Path

# Ensure project root is on sys.path when launched via systemd WorkingDirectory.
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from services.github_release_config import get_effective_config  # noqa: E402
from services.release_update import STAGE_FETCHING_BUNDLE  # noqa: E402
from services.release_update.factory import (  # noqa: E402
    build_local_release_store,
    default_deploy_dir,
)
from services.release_update.job_adapters import (  # noqa: E402
    DeployTreeMigrationsAdapter,
    LocalReleaseBundleInstallAdapter,
    PipDepsSyncAdapter,
    PlaywrightBrowserSyncAdapter,
    ReleaseBundleInstallAdapter,
    SnapshotBackupAdapter,
    build_main_service_adapter,
)
from services.release_update.job_runner import UpdateJobRunner  # noqa: E402
from services.release_update.job_state import (  # noqa: E402
    FileJobStateStore,
    clear_cancel,
    clear_job_pid,
    is_cancel_requested,
    job_log_path,
    job_state_path,
    write_job_pid,
)


def _configure_logging(log_file: Path) -> None:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    handlers: list[logging.Handler] = [
        logging.FileHandler(log_file, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ]
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=handlers,
        force=True,
    )


def build_runner(deploy_dir: Path) -> UpdateJobRunner:
    gh = get_effective_config()
    store = FileJobStateStore(job_state_path())
    intent = store.read()

    def report_download(info):
        """写出下载进度：读-改-写，别把同一时刻写进来的 cancel_requested 覆盖掉。

        `stage` 已经不是 fetching_bundle 时直接丢弃（迟到的回调不该把旧阶段的数据
        写回状态文件）。写失败只记日志 —— 进度是观测，不该让下载失败。
        """
        try:
            state = store.read()
            if state.stage != STAGE_FETCHING_BUNDLE:
                return
            store.write(replace(state, download=info))
        except Exception as exc:  # noqa: BLE001 - 进度上报绝不影响更新本身
            logging.getLogger("update_job").warning(
                "download progress report failed: %s", exc
            )

    if intent.source == "local":
        bundle_adapter = LocalReleaseBundleInstallAdapter(
            deploy_dir,
            store=build_local_release_store(deploy_dir=deploy_dir),
        )
    else:
        bundle_adapter = ReleaseBundleInstallAdapter(
            deploy_dir,
            github_repo=gh.repo or "",
            token=gh.token,
            on_download_progress=report_download,
        )

    return UpdateJobRunner(
        job_store=store,
        backup=SnapshotBackupAdapter(),
        bundle=bundle_adapter,
        deps=PipDepsSyncAdapter(
            deploy_dir,
            is_cancelled=is_cancel_requested,
            log_path=job_log_path(),
        ),
        browser=PlaywrightBrowserSyncAdapter(deploy_dir),
        # 待执行迁移用**新树**里的入口跑（作业进程是旧树的代码），见 ADR 0096。
        migrations=DeployTreeMigrationsAdapter(deploy_dir, log_path=job_log_path()),
        service=build_main_service_adapter(),
        is_cancelled=is_cancel_requested,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the luyun Update Job once.")
    parser.add_argument(
        "--dry-run-contract",
        action="store_true",
        help="Print stage contract / paths and exit (no destructive work).",
    )
    args = parser.parse_args(argv)

    log_file = job_log_path()
    state_file = job_state_path()
    deploy_dir = default_deploy_dir()

    if args.dry_run_contract:
        stages = [
            "queued",
            "backing_up",
            "fetching_bundle",
            "installing",
            "syncing_deps",
            "applying_migrations",
            "restarting",
            "succeeded|failed",
        ]
        print("UPDATE_JOB_CONTRACT")
        print(f"state_file={state_file}")
        print(f"log_file={log_file}")
        print(f"deploy_dir={deploy_dir}")
        print("stages=" + ",".join(stages))
        print("backup_before_swap=1")
        print("preserve_data=1")
        print("out_of_process=1")
        print("bundle=luyun-release-bundle.tar.gz")
        print("checksums=SHA256SUMS")
        return 0

    _configure_logging(log_file)
    logger = logging.getLogger("update_job")
    logger.info("Update Job starting deploy_dir=%s state=%s", deploy_dir, state_file)

    write_job_pid(os.getpid())
    final = None
    try:
        runner = build_runner(deploy_dir)
        final = runner.run()
    finally:
        clear_job_pid()
        clear_cancel()
    if final is None:
        logger.error("Update Job aborted before producing a final state")
        return 1
    logger.info(
        "Update Job finished stage=%s error=%s rollback_attempted=%s log=%s",
        final.stage,
        final.error,
        final.rollback_attempted,
        final.log_path or log_file,
    )
    return 0 if final.stage == "succeeded" else 1


if __name__ == "__main__":
    raise SystemExit(main())
