#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Update Job runner: backup → fetch bundle → install → conditional deps → migrations → restart."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from typing import Callable, Optional, Protocol, Tuple

from database import CHINA_TZ
from services.release_update import (
    STAGE_APPLYING_MIGRATIONS,
    STAGE_BACKING_UP,
    STAGE_FAILED,
    STAGE_FETCHING_BUNDLE,
    STAGE_INSTALLING,
    STAGE_QUEUED,
    STAGE_RESTARTING,
    STAGE_SYNCING_DEPS,
    JobStateStorePort,
    UpdateJobState,
)


class JobCancelled(Exception):
    """Operator requested abort of the Update Job."""


@dataclass(frozen=True)
class BundleInstallResult:
    """Outcome of activating a verified Release Bundle (after atomic switch)."""

    requirements_fingerprint: Optional[str]
    previous_requirements_fingerprint: Optional[str]


@dataclass(frozen=True)
class MigrationApplyOutcome:
    """待执行迁移阶段的结果。

    ``applied`` 为空表示「本次没有待应用的东西」——那是正常的跳过，不是失败；作业
    继续走到重启。失败不在这里表达：适配器直接抛异常，走 ``job_runner`` 已有的失败
    + 回滚路径。
    """

    applied: Tuple[str, ...] = ()
    note: str = ""


class MandatoryBackupPort(Protocol):
    def run_backup(self) -> str: ...


class BundleInstallPort(Protocol):
    def fetch_bundle(self, tag: str) -> None:
        """Download the Release Bundle and hard-verify checksums. No live-tree mutation."""

    def activate_bundle(self, tag: str) -> BundleInstallResult:
        """Extract beside the live tree, atomically switch, retain previous tree."""

    def restore_previous_tree(self) -> None:
        """Switch the live application tree back to the retained previous tree."""


class DepsSyncPort(Protocol):
    def sync(self) -> None: ...


class DatabaseMigrationsPort(Protocol):
    def apply_pending(self) -> MigrationApplyOutcome:
        """应用**新树**里的待执行迁移；没有待应用项时返回空的 outcome。"""


class BrowserSyncPort(Protocol):
    def sync(self) -> None: ...


class MainServicePort(Protocol):
    def restart(self) -> None: ...


def _now_iso() -> str:
    return datetime.now(CHINA_TZ).isoformat()


def _fingerprint_changed(
    previous: Optional[str],
    new: Optional[str],
) -> bool:
    """True when pip sync is required (missing either side counts as changed)."""
    if not previous or not new:
        return True
    return previous != new


class UpdateJobRunner:
    """Executes one Apply Update outside the web process (oneshot entry)."""

    def __init__(
        self,
        *,
        job_store: JobStateStorePort,
        backup: MandatoryBackupPort,
        bundle: BundleInstallPort,
        deps: DepsSyncPort,
        service: MainServicePort,
        migrations: DatabaseMigrationsPort,
        browser: Optional[BrowserSyncPort] = None,
        is_cancelled: Optional[Callable[[], bool]] = None,
    ) -> None:
        self._store = job_store
        self._backup = backup
        self._bundle = bundle
        self._deps = deps
        self._service = service
        self._migrations = migrations
        self._browser = browser
        self._is_cancelled = is_cancelled or (lambda: False)

    def _raise_if_cancelled(self) -> None:
        if self._is_cancelled():
            raise JobCancelled("cancelled by operator")

    def run(self) -> UpdateJobState:
        intent = self._store.read()
        if intent.stage != STAGE_QUEUED or not intent.target_tag:
            return self._fail_before_leave(
                intent,
                error="Update Job has no queued intent",
            )

        previous_ref = intent.previous_ref
        base = replace(
            intent,
            previous_ref=previous_ref,
            started_at=intent.started_at or _now_iso(),
            error=None,
            finished_at=None,
            rollback_attempted=False,
            rollback_ok=None,
            cancel_requested=False,
        )
        left_previous = False

        try:
            self._raise_if_cancelled()
            self._set(base, STAGE_BACKING_UP, "Creating mandatory backup snapshot")
            snapshot_ts = self._backup.run_backup()
            base = replace(self._store.read(), snapshot_ts=snapshot_ts)

            self._raise_if_cancelled()
            fetch_message = (
                f"Verifying local Release Bundle for {base.target_tag}"
                if getattr(base, "source", "github") == "local"
                else f"Downloading and verifying Release Bundle for {base.target_tag}"
            )
            self._set(
                base,
                STAGE_FETCHING_BUNDLE,
                fetch_message,
            )
            self._bundle.fetch_bundle(base.target_tag or "")
            base = self._store.read()

            self._raise_if_cancelled()
            self._set(
                base,
                STAGE_INSTALLING,
                f"Extracting and activating Release Bundle for {base.target_tag}",
            )
            # activate_bundle must leave the live tree untouched on failure.
            # Only after it returns have we left the previous tree.
            install = self._bundle.activate_bundle(base.target_tag or "")
            left_previous = True
            base = self._store.read()

            self._raise_if_cancelled()
            if _fingerprint_changed(
                install.previous_requirements_fingerprint,
                install.requirements_fingerprint,
            ):
                self._set(base, STAGE_SYNCING_DEPS, "Syncing Python dependencies")
                self._deps.sync()
            else:
                self._set(
                    base,
                    STAGE_SYNCING_DEPS,
                    "Skipping Python dependency sync (requirements fingerprint unchanged)",
                )
            base = self._store.read()

            # 浏览器二进制必须与 venv 里的 playwright lib 一致，否则 scraper 报
            # Executable doesn't exist。幂等（build 已存在时秒退），且无论
            # requirements 指纹是否变化都要跑：手动删过浏览器/换过镜像同样要修。
            if self._browser is not None:
                self._browser.sync()

            self._raise_if_cancelled()
            # 待执行迁移必须在原子切换之后应用（ADR 0096）：迁移 SQL 随发行包下发，
            # 只有新树里才有这次要应用的文件。适配器用**新树自己的代码与解释器**跑，
            # 不在这里 import 作业进程那份 db_migrations（那是旧树）。
            base = self._store.read()
            self._set(base, STAGE_APPLYING_MIGRATIONS, "Applying pending database migrations")
            base = self._store.read()
            outcome = self._migrations.apply_pending()
            # 迁移可能跑几分钟：写下结果前重新读一次，别把期间写进状态文件的东西
            # （操作者请求取消）覆盖掉。
            base = self._store.read()
            if outcome.applied:
                message = "已应用数据库迁移：" + "、".join(outcome.applied)
            else:
                message = outcome.note or "无待应用数据库迁移，跳过"
            self._set(base, STAGE_APPLYING_MIGRATIONS, message)
            base = self._store.read()

            self._raise_if_cancelled()
            # The job only switches the Release Bundle and asks for a restart.
            # "Update succeeded" is a second fact confirmed by the Admin after the
            # restarted service proves ready (see ReleaseUpdate.confirm_health).
            # Persist this BEFORE restart: a Docker self-restart kills this process.
            switched = replace(
                self._store.read(),
                stage=STAGE_RESTARTING,
                message="已切换发行包，正在重启服务；等待健康确认",
                error=None,
                finished_at=None,
                cancel_requested=False,
                restart_requested_at=_now_iso(),
                download=None,
            )
            self._store.write(switched)
            try:
                self._service.restart()
            except Exception as exc:
                return self._fail_with_rollback(
                    self._store.read(),
                    error=f"restart failed: {exc}",
                )
            return switched
        except JobCancelled as exc:
            if not left_previous:
                return self._fail_before_leave(self._store.read(), error=str(exc))
            return self._fail_with_rollback(self._store.read(), error=str(exc))
        except Exception as exc:
            # Deps may raise RuntimeError("cancelled by operator"); treat like JobCancelled.
            if not left_previous:
                return self._fail_before_leave(self._store.read(), error=str(exc))
            return self._fail_with_rollback(self._store.read(), error=str(exc))

    def _set(self, base: UpdateJobState, stage: str, message: str) -> None:
        # 下载进度只属于 fetching_bundle 这一刻：进到安装/依赖/迁移/重启，或任何
        # 终止态，都必须清掉，否则页面会在新阶段继续显示一条停在 100% 的下载条。
        download = base.download if stage == STAGE_FETCHING_BUNDLE else None
        self._store.write(replace(base, stage=stage, message=message, download=download))

    def _fail_before_leave(self, state: UpdateJobState, *, error: str) -> UpdateJobState:
        """Abort without changing the live application tree (e.g. backup/checksum)."""
        reason = error
        if state.stage == STAGE_BACKING_UP and "backup" not in error.lower():
            reason = f"backup failed: {error}"
        final = replace(
            state,
            stage=STAGE_FAILED,
            message="Update Job failed before changing installed Release",
            error=reason,
            finished_at=_now_iso(),
            rollback_attempted=False,
            rollback_ok=None,
            download=None,
        )
        self._store.write(final)
        return final

    def _fail_with_rollback(self, state: UpdateJobState, *, error: str) -> UpdateJobState:
        """Restore the previous application tree and try to bring the main service up."""
        rollback_ok = False
        rollback_error: Optional[str] = None
        try:
            self._bundle.restore_previous_tree()
            rollback_ok = True
        except Exception as rb_exc:
            rollback_ok = False
            rollback_error = str(rb_exc)

        detail = error
        if rollback_error:
            detail = f"{error}; rollback: {rollback_error}"
        log_hint = state.log_path or "data/update_job.log"
        if log_hint and log_hint not in detail:
            detail = f"{detail}; log={log_hint}"
        cancelled = "cancelled by operator" in error.lower()
        final = replace(
            state,
            stage=STAGE_FAILED,
            message=(
                "Update Job cancelled; rollback attempted"
                if cancelled
                else "Update Job failed; rollback attempted"
            ),
            error=detail,
            finished_at=_now_iso(),
            rollback_attempted=True,
            rollback_ok=rollback_ok,
            cancel_requested=cancelled or state.cancel_requested,
            download=None,
        )
        # Write terminal failure before restart — same Docker self-kill hazard.
        self._store.write(final)
        try:
            self._service.restart()
        except Exception as restart_exc:
            detail = f"{detail}; restart: {restart_exc}"
            final = replace(final, error=detail, rollback_ok=False)
            self._store.write(final)
        return final
