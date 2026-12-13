#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""本地发行包存储：校验、落盘、保留与删除边界。"""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
import tempfile
import unittest
from pathlib import Path

from services.release_update.local_store import (
    LocalReleaseError,
    LocalReleaseStore,
)


VERSION = "0.10.1"
COMMIT = "a" * 40


def _manifest(version=VERSION):
    return {
        "schema_version": 1,
        "tag": f"v{version}",
        "app_version": version,
        "commit": COMMIT,
        "requirements_fingerprint": "sha256:" + "c" * 64,
        "artifacts": {
            "bundle": "luyun-release-bundle.tar.gz",
            "checksums": "SHA256SUMS",
        },
    }


def _base_files(version=VERSION):
    return {
        "RELEASE_MANIFEST.json": json.dumps(_manifest(version)).encode("utf-8"),
        "admin-web/dist/index.html": b"<html>admin</html>",
        "public/kds/index.html": b"<html>kds</html>",
        "public/kds/assets/app.js": b"console.log(1)",
        "requirements.txt": b"fastapi\n",
    }


def _tar_bytes(files, *, extra=None):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, payload in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            tar.addfile(info, io.BytesIO(payload))
        for info in extra or []:
            tar.addfile(info)
    return buffer.getvalue()


def _write_bundle(tmp: Path, version=VERSION, *, payload=None, checksum=True):
    filename = f"luyun-release-bundle-{version}.tar.gz"
    data = payload if payload is not None else _tar_bytes(_base_files(version))
    bundle = tmp / filename
    bundle.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    sums = tmp / "SHA256SUMS"
    if checksum:
        sums.write_text(f"{digest}  {filename}\n", encoding="utf-8")
    else:
        sums.write_text(f"{'0' * 64}  {filename}\n", encoding="utf-8")
    return bundle, sums, filename


class LocalReleaseStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "release_bundles"
        self.staging = Path(self.tmp.name) / "staging"
        self.staging.mkdir()
        self.store = LocalReleaseStore(self.root, keep_versions=5)

    def tearDown(self):
        self.tmp.cleanup()

    def import_valid(self, version=VERSION):
        bundle, sums, filename = _write_bundle(self.staging, version)
        return self.store.import_bundle(
            bundle_path=bundle,
            checksums_path=sums,
            bundle_filename=filename,
            checksums_filename="SHA256SUMS",
            uploaded_by="tester",
        )

    def test_import_then_list_and_verify_hash(self):
        release = self.import_valid()
        self.assertTrue(release.valid)
        self.assertEqual(release.version, VERSION)
        self.assertEqual(release.commit, COMMIT)
        self.assertEqual(release.uploaded_by, "tester")
        self.assertTrue((self.root / VERSION / f"luyun-release-bundle-{VERSION}.tar.gz").is_file())
        self.assertTrue((self.root / VERSION / "import-meta.json").is_file())

        listed = self.store.list_releases()
        self.assertEqual([r.version for r in listed], [VERSION])
        verified = self.store.get_release(VERSION, verify_hash=True)
        self.assertEqual(verified.sha256, release.sha256)

    def test_checksum_mismatch_leaves_no_version_dir(self):
        bundle, sums, filename = _write_bundle(self.staging, checksum=False)
        with self.assertRaises(LocalReleaseError) as ctx:
            self.store.import_bundle(
                bundle_path=bundle,
                checksums_path=sums,
                bundle_filename=filename,
                checksums_filename="SHA256SUMS",
                uploaded_by="tester",
            )
        self.assertEqual(ctx.exception.code, "checksum_mismatch")
        self.assertFalse((self.root / VERSION).exists())

    def test_rejects_path_traversal_and_absolute_paths(self):
        files = _base_files()
        files["../evil.sh"] = b"evil"
        bundle, sums, filename = _write_bundle(
            self.staging, payload=_tar_bytes(files)
        )
        with self.assertRaises(LocalReleaseError) as ctx:
            self.store.import_bundle(
                bundle_path=bundle,
                checksums_path=sums,
                bundle_filename=filename,
                checksums_filename="SHA256SUMS",
                uploaded_by="tester",
            )
        self.assertEqual(ctx.exception.code, "path_escape")
        self.assertFalse((self.root / VERSION).exists())

    def test_rejects_symlink_members(self):
        info = tarfile.TarInfo("admin-web/link")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        bundle, sums, filename = _write_bundle(
            self.staging, payload=_tar_bytes(_base_files(), extra=[info])
        )
        with self.assertRaises(LocalReleaseError) as ctx:
            self.store.import_bundle(
                bundle_path=bundle,
                checksums_path=sums,
                bundle_filename=filename,
                checksums_filename="SHA256SUMS",
                uploaded_by="tester",
            )
        self.assertEqual(ctx.exception.code, "symlink")
        self.assertFalse((self.root / VERSION).exists())

    def test_rejects_manifest_version_mismatch(self):
        content = _manifest("0.10.0")
        files = _base_files()
        files["RELEASE_MANIFEST.json"] = json.dumps(content).encode("utf-8")
        bundle, sums, filename = _write_bundle(
            self.staging, payload=_tar_bytes(files)
        )
        with self.assertRaises(LocalReleaseError) as ctx:
            self.store.import_bundle(
                bundle_path=bundle,
                checksums_path=sums,
                bundle_filename=filename,
                checksums_filename="SHA256SUMS",
                uploaded_by="tester",
            )
        self.assertEqual(ctx.exception.code, "invalid_manifest")
        self.assertFalse((self.root / VERSION).exists())

    def test_version_exists_is_conflict(self):
        self.import_valid()
        bundle, sums, filename = _write_bundle(self.staging)
        with self.assertRaises(LocalReleaseError) as ctx:
            self.store.import_bundle(
                bundle_path=bundle,
                checksums_path=sums,
                bundle_filename=filename,
                checksums_filename="SHA256SUMS",
                uploaded_by="tester",
            )
        self.assertEqual(ctx.exception.status_code, 409)

    def test_delete_protects_running_version(self):
        self.import_valid()
        with self.assertRaises(LocalReleaseError) as ctx:
            self.store.delete_version(VERSION, protect_versions={VERSION})
        self.assertEqual(ctx.exception.code, "protected_version")
        self.assertTrue((self.root / VERSION).is_dir())

        self.store.delete_version(VERSION)
        self.assertFalse((self.root / VERSION).exists())

    def test_prune_keeps_most_recent_and_protected(self):
        released = []
        for patch in range(7):
            version = f"0.9.{patch}"
            bundle, sums, filename = _write_bundle(
                self.staging, version
            )
            released.append(version)
            self.store.import_bundle(
                bundle_path=bundle,
                checksums_path=sums,
                bundle_filename=filename,
                checksums_filename="SHA256SUMS",
                uploaded_by="tester",
            )
        remaining = {r.version for r in self.store.list_releases()}
        # keep_versions 只数非受保护版本；刚导入的 0.9.6 受保护，因此总数为 6。
        self.assertEqual(len(remaining), 6)
        self.assertIn("0.9.6", remaining)
        self.assertNotIn("0.9.0", remaining)
        # 受保护的老版本即使不在最近 5 个里也保留。
        bundle, sums, filename = _write_bundle(self.staging, "0.8.0")
        self.store.import_bundle(
            bundle_path=bundle,
            checksums_path=sums,
            bundle_filename=filename,
            checksums_filename="SHA256SUMS",
            uploaded_by="tester",
        )
        self.assertIn("0.8.0", {r.version for r in self.store.list_releases()})


if __name__ == "__main__":
    unittest.main()
