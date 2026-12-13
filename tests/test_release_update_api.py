#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Admin API — Release Update Version Check / Apply Update / job status."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import tempfile
import tarfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.release_update import get_release_update, router as release_update_router
from api.security import require_session, verify_admin_token
from config import settings
from database import DatabaseManager
from services.app_runtime import AppRuntime, set_runtime
from services.release_update import (
    ApplyResult,
    CancelResult,
    FormalRelease,
    PreflightCheck,
    ReleaseUpdate,
    UpdateJobState,
    UpdatePreflight,
    VersionCheckResult,
)
from services.release_update.local_store import LocalReleaseError, LocalReleaseStore


def _run(coro):
    return asyncio.run(coro)


def _sample_preflight(**overrides) -> UpdatePreflight:
    base = dict(
        checks=[
            PreflightCheck(code="restart", ok=True, message="重启能力可用"),
            PreflightCheck(code="credentials", ok=True, message="可访问 GitHub Releases（公开仓无需 PAT）"),
            PreflightCheck(code="job_idle", ok=True, message="当前没有进行中的更新作业"),
            PreflightCheck(code="tree_clean", ok=True, message="部署目录干净"),
        ],
        healthy_runtime=True,
        apply_allowed=True,
        dirty_tree=False,
        discard_local_changes_allowed=False,
    )
    base.update(overrides)
    return UpdatePreflight(**base)


def _sample_result(**preflight_overrides) -> VersionCheckResult:
    return VersionCheckResult(
        installed_tag="v0.1.0",
        degraded=False,
        degraded_reason=None,
        app_version="0.1.0",
        releases=[
            FormalRelease(
                tag="v0.2.0",
                name="0.2.0",
                published_at="2026-08-01T00:00:00Z",
                prerelease=False,
            ),
            FormalRelease(
                tag="v0.1.0",
                name="0.1.0",
                published_at="2026-07-01T00:00:00Z",
                prerelease=False,
            ),
        ],
        latest_tag="v0.2.0",
        update_available=True,
        preflight=_sample_preflight(**preflight_overrides),
    )


LOCAL_VERSION = "0.10.1"
LOCAL_COMMIT = "b" * 40


def _local_bundle_bytes(version: str = LOCAL_VERSION) -> bytes:
    manifest = {
        "schema_version": 1,
        "tag": f"v{version}",
        "app_version": version,
        "commit": LOCAL_COMMIT,
        "requirements_fingerprint": "sha256:" + "d" * 64,
        "artifacts": {
            "bundle": "luyun-release-bundle.tar.gz",
            "checksums": "SHA256SUMS",
        },
    }
    files = {
        "RELEASE_MANIFEST.json": json.dumps(manifest).encode("utf-8"),
        "admin-web/dist/index.html": b"<html>admin</html>",
        "public/kds/index.html": b"<html>kds</html>",
        "public/kds/assets/app.js": b"console.log(1)",
        "requirements.txt": b"fastapi\n",
    }
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, payload in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            tar.addfile(info, io.BytesIO(payload))
    return buffer.getvalue()


class ReleaseUpdateApiTest(unittest.TestCase):
    def setUp(self):
        self._old_database_dir = settings.DATABASE_DIR
        self._tmpdir = tempfile.TemporaryDirectory()
        settings.DATABASE_DIR = self._tmpdir.name
        self.db = DatabaseManager()
        _run(self.db.connect())
        set_runtime(AppRuntime(db=self.db))

        self.app = FastAPI()
        self.app.include_router(release_update_router)
        self.app.dependency_overrides[verify_admin_token] = lambda: True
        self.app.dependency_overrides[require_session] = lambda: "test-session"

    def tearDown(self):
        self.app.dependency_overrides.clear()
        _run(self.db.close())
        set_runtime(None)
        settings.DATABASE_DIR = self._old_database_dir
        self._tmpdir.cleanup()

    def test_version_check_returns_payload_without_starting_job(self):
        fake = mock.Mock(spec=ReleaseUpdate)
        fake.version_check.return_value = _sample_result()
        fake.peak_hours_active.return_value = True
        self.app.dependency_overrides[get_release_update] = lambda: fake

        with TestClient(self.app) as client:
            resp = client.get("/api/release-update/version-check")

        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["success"])
        self.assertEqual(body["installed_tag"], "v0.1.0")
        self.assertFalse(body["degraded"])
        self.assertEqual(body["latest_tag"], "v0.2.0")
        self.assertTrue(body["update_available"])
        self.assertEqual(
            [r["tag"] for r in body["releases"]],
            ["v0.2.0", "v0.1.0"],
        )
        pf = body["preflight"]
        self.assertTrue(pf["healthy_runtime"])
        self.assertTrue(pf["apply_allowed"])
        self.assertFalse(pf["dirty_tree"])
        self.assertFalse(pf["discard_local_changes_allowed"])
        self.assertEqual(body["peak_hours"], {"active": True, "known": True})
        self.assertEqual(
            [c["code"] for c in pf["checks"]],
            ["restart", "credentials", "job_idle", "tree_clean"],
        )
        fake.version_check.assert_called_once_with()

    def test_version_check_exposes_dirty_preflight_for_admin_ui(self):
        fake = mock.Mock(spec=ReleaseUpdate)
        fake.version_check.return_value = _sample_result(
            apply_allowed=False,
            dirty_tree=True,
            discard_local_changes_allowed=True,
            checks=[
                PreflightCheck(code="restart", ok=True, message="重启能力可用"),
                PreflightCheck(code="credentials", ok=True, message="可访问 GitHub Releases（公开仓无需 PAT）"),
                PreflightCheck(code="job_idle", ok=True, message="当前没有进行中的更新作业"),
                PreflightCheck(
                    code="tree_clean",
                    ok=False,
                    message="部署目录有本地改动；默认禁止应用更新，需明确确认丢弃后才可继续",
                ),
            ],
        )
        self.app.dependency_overrides[get_release_update] = lambda: fake

        with TestClient(self.app) as client:
            resp = client.get("/api/release-update/version-check")

        self.assertEqual(resp.status_code, 200)
        pf = resp.json()["preflight"]
        self.assertFalse(pf["apply_allowed"])
        self.assertTrue(pf["dirty_tree"])
        self.assertTrue(pf["discard_local_changes_allowed"])
        self.assertFalse(pf["checks"][3]["ok"])

    def test_version_check_requires_admin_auth(self):
        self.app.dependency_overrides.clear()
        # Uninitialized auth + TestClient host → 401 (no localhost bypass).
        with TestClient(self.app) as client:
            resp = client.get("/api/release-update/version-check")
        self.assertEqual(resp.status_code, 401)

    def test_apply_accepts_target_and_returns_queued_job(self):
        job = UpdateJobState(
            stage="queued",
            target_tag="v0.2.0",
            previous_ref="v0.1.0",
            message="Update Job queued",
            log_path="data/update_job.log",
        )
        fake = mock.Mock(spec=ReleaseUpdate)
        fake.apply.return_value = ApplyResult(accepted=True, job=job)
        self.app.dependency_overrides[get_release_update] = lambda: fake

        with TestClient(self.app) as client:
            resp = client.post(
                "/api/release-update/apply",
                json={"target_tag": "v0.2.0", "peak_override": False},
            )

        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["success"])
        self.assertTrue(body["accepted"])
        self.assertEqual(body["job"]["stage"], "queued")
        self.assertEqual(body["job"]["target_tag"], "v0.2.0")
        fake.apply.assert_called_once_with(
            "v0.2.0",
            peak_override=False,
            discard_local_changes=False,
        )

    def test_apply_forwards_discard_local_changes(self):
        job = UpdateJobState(stage="queued", target_tag="v0.2.0")
        fake = mock.Mock(spec=ReleaseUpdate)
        fake.apply.return_value = ApplyResult(accepted=True, job=job)
        self.app.dependency_overrides[get_release_update] = lambda: fake

        with TestClient(self.app) as client:
            resp = client.post(
                "/api/release-update/apply",
                json={
                    "target_tag": "v0.2.0",
                    "peak_override": True,
                    "discard_local_changes": True,
                },
            )

        self.assertEqual(resp.status_code, 200)
        fake.apply.assert_called_once_with(
            "v0.2.0",
            peak_override=True,
            discard_local_changes=True,
        )

    def test_apply_preflight_failure_returns_409(self):
        fake = mock.Mock(spec=ReleaseUpdate)
        fake.apply.return_value = ApplyResult(accepted=False, reason="preflight")
        self.app.dependency_overrides[get_release_update] = lambda: fake

        with TestClient(self.app) as client:
            resp = client.post(
                "/api/release-update/apply",
                json={"target_tag": "v0.2.0", "peak_override": True},
            )

        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.json()["detail"]["reason"], "preflight")

    def test_apply_dirty_tree_returns_409(self):
        fake = mock.Mock(spec=ReleaseUpdate)
        fake.apply.return_value = ApplyResult(accepted=False, reason="dirty_tree")
        self.app.dependency_overrides[get_release_update] = lambda: fake

        with TestClient(self.app) as client:
            resp = client.post(
                "/api/release-update/apply",
                json={"target_tag": "v0.2.0", "peak_override": True},
            )

        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.json()["detail"]["reason"], "dirty_tree")

    def test_apply_busy_returns_409(self):
        busy = UpdateJobState(stage="fetching_bundle", target_tag="v0.2.0")
        fake = mock.Mock(spec=ReleaseUpdate)
        fake.apply.return_value = ApplyResult(
            accepted=False, reason="busy", job=busy
        )
        self.app.dependency_overrides[get_release_update] = lambda: fake

        with TestClient(self.app) as client:
            resp = client.post(
                "/api/release-update/apply",
                json={"target_tag": "v0.2.0", "peak_override": True},
            )

        self.assertEqual(resp.status_code, 409)
        self.assertIn("进行中", resp.json()["detail"])

    def test_apply_peak_hours_returns_409_with_reason(self):
        fake = mock.Mock(spec=ReleaseUpdate)
        fake.apply.return_value = ApplyResult(
            accepted=False, reason="peak_hours"
        )
        self.app.dependency_overrides[get_release_update] = lambda: fake

        with TestClient(self.app) as client:
            resp = client.post(
                "/api/release-update/apply",
                json={"target_tag": "v0.2.0", "peak_override": False},
            )

        self.assertEqual(resp.status_code, 409)
        body = resp.json()
        self.assertEqual(body["detail"]["reason"], "peak_hours")

    def test_apply_requires_session(self):
        self.app.dependency_overrides.pop(require_session, None)
        # Keep admin token override so we isolate session harden.
        fake = mock.Mock(spec=ReleaseUpdate)
        fake.apply.return_value = ApplyResult(accepted=True, job=UpdateJobState(stage="queued"))
        self.app.dependency_overrides[get_release_update] = lambda: fake

        with TestClient(self.app) as client:
            resp = client.post(
                "/api/release-update/apply",
                json={"target_tag": "v0.2.0", "peak_override": True},
            )
        self.assertEqual(resp.status_code, 401)

    def test_job_status_returns_state_and_log_pointer(self):
        fake = mock.Mock(spec=ReleaseUpdate)
        fake.job_status.return_value = UpdateJobState(
            stage="syncing_deps",
            target_tag="v0.2.0",
            previous_ref="v0.1.0",
            message="pip install",
            log_path="data/update_job.log",
        )
        self.app.dependency_overrides[get_release_update] = lambda: fake

        with TestClient(self.app) as client:
            resp = client.get("/api/release-update/job")

        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["success"])
        self.assertEqual(body["job"]["stage"], "syncing_deps")
        self.assertEqual(body["job"]["log_path"], "data/update_job.log")
        self.assertIn("log_tail", body)
        fake.job_status.assert_called_once_with()

    def test_job_status_includes_log_tail_from_file(self):
        log_file = Path(settings.DATABASE_DIR) / "update_job.log"
        log_file.write_text("line-a\nline-b\nCollecting foo\n", encoding="utf-8")
        fake = mock.Mock(spec=ReleaseUpdate)
        fake.job_status.return_value = UpdateJobState(
            stage="syncing_deps",
            target_tag="v0.2.0",
            log_path=str(log_file),
        )
        self.app.dependency_overrides[get_release_update] = lambda: fake

        with TestClient(self.app) as client:
            resp = client.get("/api/release-update/job")

        self.assertEqual(resp.status_code, 200)
        self.assertIn("Collecting foo", resp.json()["log_tail"])

    def test_job_log_endpoint_returns_plain_text(self):
        log_file = Path(settings.DATABASE_DIR) / "update_job.log"
        log_file.write_text("step one\nstep two\n", encoding="utf-8")
        fake = mock.Mock(spec=ReleaseUpdate)
        fake.job_status.return_value = UpdateJobState(
            stage="failed",
            target_tag="v0.2.0",
            log_path=str(log_file),
        )
        self.app.dependency_overrides[get_release_update] = lambda: fake

        with TestClient(self.app) as client:
            resp = client.get("/api/release-update/job/log")

        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/plain", resp.headers["content-type"])
        self.assertIn("step two", resp.text)

    def test_job_log_endpoint_404_when_missing(self):
        fake = mock.Mock(spec=ReleaseUpdate)
        fake.job_status.return_value = UpdateJobState(
            stage="idle",
            log_path=str(Path(settings.DATABASE_DIR) / "missing.log"),
        )
        self.app.dependency_overrides[get_release_update] = lambda: fake

        with TestClient(self.app) as client:
            resp = client.get("/api/release-update/job/log")

        self.assertEqual(resp.status_code, 404)

    def test_cancel_job_requires_session_and_returns_forced_state(self):
        fake = mock.Mock(spec=ReleaseUpdate)
        fake.cancel.return_value = CancelResult(
            accepted=True,
            forced=True,
            job=UpdateJobState(
                stage="failed",
                target_tag="v0.2.0",
                error="cancelled by operator (forced)",
                cancel_requested=True,
                log_path="data/update_job.log",
            ),
        )
        self.app.dependency_overrides[get_release_update] = lambda: fake

        with TestClient(self.app) as client:
            resp = client.post("/api/release-update/job/cancel")

        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["accepted"])
        self.assertTrue(body["forced"])
        self.assertEqual(body["job"]["stage"], "failed")
        fake.cancel.assert_called_once_with()

    def test_cancel_job_not_running_is_409(self):
        fake = mock.Mock(spec=ReleaseUpdate)
        fake.cancel.return_value = CancelResult(
            accepted=False,
            reason="not_running",
            job=UpdateJobState(stage="idle"),
        )
        self.app.dependency_overrides[get_release_update] = lambda: fake

        with TestClient(self.app) as client:
            resp = client.post("/api/release-update/job/cancel")

        self.assertEqual(resp.status_code, 409)

    def test_job_status_exposes_bundle_install_stage(self):
        fake = mock.Mock(spec=ReleaseUpdate)
        fake.job_status.return_value = UpdateJobState(
            stage="installing",
            target_tag="v0.1.0",
            previous_ref="v0.2.0",
            message="atomic switch",
            log_path="data/update_job.log",
        )
        self.app.dependency_overrides[get_release_update] = lambda: fake

        with TestClient(self.app) as client:
            resp = client.get("/api/release-update/job")

        self.assertEqual(resp.status_code, 200)
        job = resp.json()["job"]
        self.assertEqual(job["stage"], "installing")
        self.assertEqual(job["target_tag"], "v0.1.0")
        self.assertEqual(job["previous_ref"], "v0.2.0")
        self.assertEqual(job["log_path"], "data/update_job.log")

    def _local_store(self) -> LocalReleaseStore:
        root = Path(self._tmpdir.name) / "release_bundles"
        store = LocalReleaseStore(root, keep_versions=5)
        fake = mock.Mock()
        fake.local_store = store
        fake.local_versions.side_effect = lambda: [
            {
                **item.to_dict(),
                "is_current": False,
                "is_job_target": False,
                "is_applicable": item.valid,
            }
            for item in store.list_releases()
        ]
        self.app.dependency_overrides[get_release_update] = lambda: fake
        return store

    def test_local_list_reports_store_limits_and_empty_versions(self):
        self._local_store()
        with TestClient(self.app) as client:
            resp = client.get("/api/release-update/local/releases")

        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["success"])
        self.assertEqual(body["versions"], [])
        self.assertEqual(body["keep_versions"], 5)
        self.assertEqual(body["current_version"], "")
        self.assertTrue(body["store_dir"].endswith("release_bundles"))

    def test_local_import_then_list(self):
        self._local_store()
        payload = _local_bundle_bytes()
        filename = f"luyun-release-bundle-{LOCAL_VERSION}.tar.gz"
        sums = f"{hashlib.sha256(payload).hexdigest()}  {filename}\n"

        with TestClient(self.app) as client:
            resp = client.post(
                "/api/release-update/local/releases/import",
                files={
                    "bundle": (filename, payload, "application/gzip"),
                    "checksums": ("SHA256SUMS", sums.encode("utf-8"), "text/plain"),
                },
            )
            listed = client.get("/api/release-update/local/releases")

        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertTrue(body["success"])
        self.assertEqual(body["release"]["version"], LOCAL_VERSION)
        self.assertEqual(body["release"]["commit"], LOCAL_COMMIT)
        self.assertEqual(len(body["versions"]), 1)
        self.assertEqual(listed.json()["versions"][0]["version"], LOCAL_VERSION)
        self.assertTrue(listed.json()["versions"][0]["is_applicable"])

    def test_local_import_rejects_wrong_filename_and_checksum(self):
        self._local_store()
        payload = _local_bundle_bytes()
        filename = f"luyun-release-bundle-{LOCAL_VERSION}.tar.gz"
        with TestClient(self.app) as client:
            wrong_name = client.post(
                "/api/release-update/local/releases/import",
                files={
                    "bundle": ("bundle.tar.gz", payload, "application/gzip"),
                    "checksums": ("SHA256SUMS", b"x", "text/plain"),
                },
            )
            wrong_sum = client.post(
                "/api/release-update/local/releases/import",
                files={
                    "bundle": (filename, payload, "application/gzip"),
                    "checksums": ("SHA256SUMS", b"0" * 64 + b"  " + filename.encode() + b"\n", "text/plain"),
                },
            )

        self.assertEqual(wrong_name.status_code, 415)
        self.assertEqual(wrong_name.json()["detail"]["code"], "invalid_filename")
        self.assertEqual(wrong_sum.status_code, 400)
        self.assertEqual(wrong_sum.json()["detail"]["code"], "checksum_mismatch")

    def test_local_apply_maps_domain_error_to_http_status(self):
        fake = mock.Mock()
        fake.local_store = LocalReleaseStore(Path(self._tmpdir.name) / "release_bundles")
        fake.apply_local.side_effect = LocalReleaseError(
            "not_found", "本地没有版本 0.10.1", status_code=404
        )
        self.app.dependency_overrides[get_release_update] = lambda: fake

        with TestClient(self.app) as client:
            resp = client.post(
                "/api/release-update/local/releases/apply",
                json={"version": "0.10.1"},
            )

        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.json()["detail"]["code"], "not_found")
        fake.apply_local.assert_called_once_with(
            "0.10.1", peak_override=False, discard_local_changes=False
        )

    def test_local_delete_calls_store_and_returns_versions(self):
        fake = mock.Mock()
        fake.local_store = LocalReleaseStore(Path(self._tmpdir.name) / "release_bundles")
        fake.local_versions.return_value = []
        self.app.dependency_overrides[get_release_update] = lambda: fake

        with TestClient(self.app) as client:
            resp = client.delete("/api/release-update/local/releases/0.10.1")

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["version"], "0.10.1")
        fake.delete_local.assert_called_once_with("0.10.1")


class ReleaseUpdateNonBlockingApiTest(unittest.IsolatedAsyncioTestCase):
    """单 worker 部署下，同步阻塞的作业调用不能占住事件循环。"""

    async def asyncSetUp(self):
        import httpx

        self._httpx = httpx
        self._old_database_dir = settings.DATABASE_DIR
        self._tmpdir = tempfile.TemporaryDirectory()
        settings.DATABASE_DIR = self._tmpdir.name
        self.db = DatabaseManager()
        await self.db.connect()
        set_runtime(AppRuntime(db=self.db))

        self.app = FastAPI()
        self.app.include_router(release_update_router)
        self.app.dependency_overrides[verify_admin_token] = lambda: True
        self.app.dependency_overrides[require_session] = lambda: "test-session"

    async def asyncTearDown(self):
        self.app.dependency_overrides.clear()
        await self.db.close()
        set_runtime(None)
        settings.DATABASE_DIR = self._old_database_dir
        self._tmpdir.cleanup()

    async def test_cancel_does_not_block_other_requests(self):
        import time

        def slow_cancel():
            time.sleep(1.0)
            return CancelResult(accepted=True, job=UpdateJobState(stage="failed"))

        fake = mock.Mock(spec=ReleaseUpdate)
        fake.cancel.side_effect = slow_cancel
        fake.job_status.return_value = UpdateJobState(stage="idle")
        fake.confirm_health = mock.AsyncMock(return_value=UpdateJobState(stage="idle"))
        self.app.dependency_overrides[get_release_update] = lambda: fake

        transport = self._httpx.ASGITransport(app=self.app)
        async with self._httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            started = time.monotonic()
            cancel_task = asyncio.create_task(client.post("/api/release-update/job/cancel"))
            await asyncio.sleep(0.05)
            job_resp = await client.get("/api/release-update/job")
            elapsed = time.monotonic() - started
            cancel_resp = await cancel_task

        self.assertEqual(cancel_resp.status_code, 200)
        self.assertEqual(job_resp.status_code, 200)
        # 另一个请求在 cancel 的 1s 同步等待期间就该返回，而不是排在它后面
        self.assertLess(elapsed, 0.5, f"cancel blocked the event loop for {elapsed:.2f}s")

    async def test_version_check_does_not_block_other_requests(self):
        import time

        def slow_version_check():
            time.sleep(1.0)
            return _sample_result()

        fake = mock.Mock(spec=ReleaseUpdate)
        fake.version_check.side_effect = slow_version_check
        fake.job_status.return_value = UpdateJobState(stage="idle")
        fake.confirm_health = mock.AsyncMock(return_value=UpdateJobState(stage="idle"))
        self.app.dependency_overrides[get_release_update] = lambda: fake

        transport = self._httpx.ASGITransport(app=self.app)
        async with self._httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            started = time.monotonic()
            check_task = asyncio.create_task(client.get("/api/release-update/version-check"))
            await asyncio.sleep(0.05)
            job_resp = await client.get("/api/release-update/job")
            elapsed = time.monotonic() - started
            check_resp = await check_task

        self.assertEqual(check_resp.status_code, 200)
        self.assertEqual(job_resp.status_code, 200)
        self.assertLess(elapsed, 0.5, f"version-check blocked the event loop for {elapsed:.2f}s")
