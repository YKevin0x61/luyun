#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Release Bundle install adapter: checksum gate + preserve data + restore."""

from __future__ import annotations

import io
import json
import tarfile
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from services.release_update.job_adapters import (
    BUNDLE_ASSET,
    CHECKSUMS_ASSET,
    LocalReleaseBundleInstallAdapter,
    ReleaseBundleInstallAdapter,
    _safe_extract_bundle,
    sha256_file,
    verify_bundle_checksum,
)


def _write_manifest(root: Path, *, tag: str, fingerprint: str) -> None:
    payload = {
        "schema_version": 1,
        "tag": tag,
        "app_version": tag.lstrip("v"),
        "commit": "a" * 40,
        "requirements_fingerprint": fingerprint,
        "artifacts": {"bundle": BUNDLE_ASSET, "checksums": CHECKSUMS_ASSET},
    }
    (root / "RELEASE_MANIFEST.json").write_text(
        json.dumps(payload, indent=2) + "\n", encoding="utf-8"
    )


def _write_bundle_tree(root: Path, *, tag: str, fingerprint: str, marker: str) -> None:
    (root / "admin-web" / "dist").mkdir(parents=True)
    (root / "public" / "kds" / "assets").mkdir(parents=True)
    (root / "admin-web" / "dist" / "index.html").write_text("admin\n", encoding="utf-8")
    (root / "public" / "kds" / "index.html").write_text("kds\n", encoding="utf-8")
    # Empty dirs are omitted by tar; keep a placeholder so assets/ is packaged.
    (root / "public" / "kds" / "assets" / ".keep").write_text("", encoding="utf-8")
    (root / "requirements.txt").write_text("fastapi==0.1.0\n", encoding="utf-8")
    (root / "APP_MARKER").write_text(marker + "\n", encoding="utf-8")
    _write_manifest(root, tag=tag, fingerprint=fingerprint)


def _make_bundle_archive(tmp: Path, *, tag: str, fingerprint: str, marker: str) -> Path:
    tree = tmp / "tree"
    tree.mkdir()
    _write_bundle_tree(tree, tag=tag, fingerprint=fingerprint, marker=marker)
    archive = tmp / BUNDLE_ASSET
    with tarfile.open(archive, "w:gz") as tar:
        for path in tree.rglob("*"):
            if path.is_file():
                tar.add(path, arcname=str(path.relative_to(tree)))
    return archive


def _make_local_release(
    tmp: Path, *, tag: str, version: str, fingerprint: str, marker: str
) -> SimpleNamespace:
    """本地版本库里的一个版本：版本化文件名 + 对应 SHA256SUMS。"""
    archive = _make_bundle_archive(
        tmp, tag=tag, fingerprint=fingerprint, marker=marker
    )
    versioned = tmp / f"luyun-release-bundle-{version}.tar.gz"
    archive.replace(versioned)
    sums = tmp / CHECKSUMS_ASSET
    sums.write_text(
        f"{sha256_file(versioned)}  {versioned.name}\n", encoding="utf-8"
    )
    return SimpleNamespace(
        filename=versioned.name,
        bundle_path=versioned,
        checksums_path=sums,
    )


class _FakeLocalStore:
    def __init__(self, release) -> None:
        self.release = release
        self.requested = []

    def get_release(self, version: str, *, verify_hash: bool = False):
        self.requested.append((version, verify_hash))
        return self.release


class VerifyBundleChecksumTest(unittest.TestCase):
    def test_mismatch_hard_fails(self):
        import tempfile

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            bundle = root / BUNDLE_ASSET
            bundle.write_bytes(b"hello-bundle")
            sums = root / CHECKSUMS_ASSET
            sums.write_text(f"{'0' * 64}  {BUNDLE_ASSET}\n", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "checksum mismatch"):
                verify_bundle_checksum(bundle, sums)

    def test_missing_entry_hard_fails(self):
        import tempfile

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            bundle = root / BUNDLE_ASSET
            bundle.write_bytes(b"hello-bundle")
            sums = root / CHECKSUMS_ASSET
            sums.write_text(f"{'a' * 64}  other.tar.gz\n", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "missing digest"):
                verify_bundle_checksum(bundle, sums)

    def test_matching_digest_ok(self):
        import tempfile

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            bundle = root / BUNDLE_ASSET
            bundle.write_bytes(b"hello-bundle")
            digest = sha256_file(bundle)
            sums = root / CHECKSUMS_ASSET
            sums.write_text(f"{digest}  {BUNDLE_ASSET}\n", encoding="utf-8")
            verify_bundle_checksum(bundle, sums)  # does not raise


class ReleaseBundleInstallAdapterTest(unittest.TestCase):
    def test_local_adapter_verifies_versioned_name_and_activates(self):
        with tempfile.TemporaryDirectory() as raw:
            base = Path(raw)
            live = base / "luyun"
            live.mkdir()
            _write_bundle_tree(
                live, tag="v0.10.0", fingerprint="sha256:old", marker="old-app"
            )

            stage = base / "local"
            stage.mkdir()
            release = _make_local_release(
                stage,
                tag="v0.10.1",
                version="0.10.1",
                fingerprint="sha256:new",
                marker="new-app",
            )
            store = _FakeLocalStore(release)
            adapter = LocalReleaseBundleInstallAdapter(live, store=store)

            adapter.fetch_bundle("v0.10.1")

            self.assertEqual(store.requested, [("0.10.1", True)])
            self.assertEqual(adapter._verified_bundle.name, release.filename)
            self.assertEqual(
                sha256_file(adapter._verified_bundle),
                sha256_file(release.bundle_path),
            )

            result = adapter.activate_bundle("v0.10.1")
            self.assertEqual(result.requirements_fingerprint, "sha256:new")
            self.assertEqual((live / "APP_MARKER").read_text(encoding="utf-8"), "new-app\n")
            prev = live.with_name(live.name + ".prev")
            self.assertEqual((prev / "APP_MARKER").read_text(encoding="utf-8"), "old-app\n")

    def test_local_adapter_tampered_bundle_fails_before_activate(self):
        with tempfile.TemporaryDirectory() as raw:
            base = Path(raw)
            live = base / "luyun"
            live.mkdir()
            _write_bundle_tree(
                live, tag="v0.10.0", fingerprint="sha256:old", marker="old-app"
            )

            stage = base / "local"
            stage.mkdir()
            release = _make_local_release(
                stage,
                tag="v0.10.1",
                version="0.10.1",
                fingerprint="sha256:new",
                marker="new-app",
            )
            release.bundle_path.write_bytes(b"tampered-after-import")
            adapter = LocalReleaseBundleInstallAdapter(live, store=_FakeLocalStore(release))

            with self.assertRaisesRegex(RuntimeError, "checksum mismatch"):
                adapter.fetch_bundle("v0.10.1")

            self.assertIsNone(adapter._verified_bundle)
            self.assertEqual((live / "APP_MARKER").read_text(encoding="utf-8"), "old-app\n")
            self.assertFalse(live.with_name(live.name + ".prev").exists())

    def test_activate_failure_before_switch_leaves_live_data(self):
        import tempfile

        with tempfile.TemporaryDirectory() as raw:
            base = Path(raw)
            live = base / "luyun"
            live.mkdir()
            _write_bundle_tree(
                live, tag="v0.1.0", fingerprint="sha256:old", marker="old-app"
            )
            (live / "data").mkdir()
            (live / "data" / "shop.db").write_text("precious\n", encoding="utf-8")

            staging = base / "stage"
            staging.mkdir()
            # Incomplete archive: missing public/kds/assets → assert fails pre-switch.
            tree = staging / "tree"
            tree.mkdir()
            (tree / "admin-web" / "dist").mkdir(parents=True)
            (tree / "public" / "kds").mkdir(parents=True)
            (tree / "admin-web" / "dist" / "index.html").write_text("a\n", encoding="utf-8")
            (tree / "public" / "kds" / "index.html").write_text("k\n", encoding="utf-8")
            (tree / "requirements.txt").write_text("x\n", encoding="utf-8")
            _write_manifest(tree, tag="v0.2.0", fingerprint="sha256:new")
            archive = staging / BUNDLE_ASSET
            with tarfile.open(archive, "w:gz") as tar:
                for path in tree.rglob("*"):
                    if path.is_file():
                        tar.add(path, arcname=str(path.relative_to(tree)))

            adapter = ReleaseBundleInstallAdapter(
                live, github_repo="owner/repo", token=None
            )
            adapter._verified_bundle = archive
            with self.assertRaisesRegex(RuntimeError, "incomplete"):
                adapter.activate_bundle("v0.2.0")
            self.assertEqual(
                (live / "data" / "shop.db").read_text(encoding="utf-8"), "precious\n"
            )
            self.assertEqual((live / "APP_MARKER").read_text(encoding="utf-8"), "old-app\n")
            self.assertFalse(live.with_name(live.name + ".prev").exists())

    def test_activate_preserves_data_and_restore_brings_previous_tree(self):
        import tempfile

        with tempfile.TemporaryDirectory() as raw:
            base = Path(raw)
            live = base / "luyun"
            live.mkdir()
            _write_bundle_tree(
                live, tag="v0.1.0", fingerprint="sha256:old", marker="old-app"
            )
            (live / "data").mkdir()
            (live / "data" / "shop.db").write_text("precious\n", encoding="utf-8")
            (live / "deploy").mkdir()
            (live / "deploy" / "env.production").write_text("TOKEN=keep\n", encoding="utf-8")

            staging = base / "stage"
            staging.mkdir()
            archive = _make_bundle_archive(
                staging, tag="v0.2.0", fingerprint="sha256:new", marker="new-app"
            )

            adapter = ReleaseBundleInstallAdapter(
                live, github_repo="owner/repo", token=None
            )
            # Inject a verified bundle without hitting GitHub.
            adapter._verified_bundle = archive

            result = adapter.activate_bundle("v0.2.0")
            self.assertEqual(result.previous_requirements_fingerprint, "sha256:old")
            self.assertEqual(result.requirements_fingerprint, "sha256:new")
            self.assertEqual((live / "APP_MARKER").read_text(encoding="utf-8"), "new-app\n")
            self.assertEqual(
                (live / "data" / "shop.db").read_text(encoding="utf-8"), "precious\n"
            )
            self.assertEqual(
                (live / "deploy" / "env.production").read_text(encoding="utf-8"),
                "TOKEN=keep\n",
            )
            prev = live.with_name(live.name + ".prev")
            self.assertTrue(prev.is_dir())
            self.assertEqual((prev / "APP_MARKER").read_text(encoding="utf-8"), "old-app\n")
            # Shop data must not linger only on the previous tree after swap.
            self.assertFalse((prev / "data").exists())

            adapter.restore_previous_tree()
            self.assertEqual((live / "APP_MARKER").read_text(encoding="utf-8"), "old-app\n")
            self.assertEqual(
                (live / "data" / "shop.db").read_text(encoding="utf-8"), "precious\n"
            )
            self.assertFalse(prev.exists())

    def test_activate_preserves_cred_key_so_webhook_still_decrypts(self):
        import os
        import tempfile

        from cryptography.fernet import Fernet

        from services.wecom_push_service import (
            decrypt_webhook_url,
            encrypt_webhook_url,
        )

        valid = (
            "https://qyapi.weixin.qq.com/cgi-bin/webhook/send"
            "?key=693a91f6-7aoc-4bc4-97a0-0ec2sifa5aaa"
        )
        with tempfile.TemporaryDirectory() as raw:
            base = Path(raw)
            live = base / "luyun"
            live.mkdir()
            _write_bundle_tree(
                live, tag="v0.1.0", fingerprint="sha256:old", marker="old-app"
            )
            data = live / "data"
            data.mkdir()
            key = Fernet.generate_key()
            (data / ".cred_key").write_bytes(key)
            os.chmod(data / ".cred_key", 0o600)

            from unittest.mock import patch

            previous = os.environ.pop("LUYUN_CRED_KEY", None)
            try:
                with patch("services.credentials_store._DATA_DIR", data), \
                     patch("services.credentials_store._KEY_FILE", data / ".cred_key"):
                    encrypted = encrypt_webhook_url(valid)
            finally:
                if previous is not None:
                    os.environ["LUYUN_CRED_KEY"] = previous

            staging = base / "stage"
            staging.mkdir()
            archive = _make_bundle_archive(
                staging, tag="v0.2.0", fingerprint="sha256:new", marker="new-app"
            )
            adapter = ReleaseBundleInstallAdapter(
                live, github_repo="owner/repo", token=None
            )
            adapter._verified_bundle = archive
            adapter.activate_bundle("v0.2.0")

            new_key = live / "data" / ".cred_key"
            self.assertTrue(new_key.is_file())
            with patch("services.credentials_store._DATA_DIR", live / "data"), \
                 patch("services.credentials_store._KEY_FILE", new_key):
                self.assertEqual(decrypt_webhook_url(encrypted), valid)


def _bundle_with_extra_member(tmp: Path, mutate) -> Path:
    """正常发行包 + 一个由 mutate 追加的成员，用于安全解包测试。"""
    tree = tmp / "tree"
    tree.mkdir()
    _write_bundle_tree(tree, tag="v0.2.0", fingerprint="sha256:new", marker="new-app")
    archive = tmp / BUNDLE_ASSET
    with tarfile.open(archive, "w:gz") as tar:
        for path in tree.rglob("*"):
            if path.is_file():
                tar.add(path, arcname=str(path.relative_to(tree)))
        mutate(tar)
    return archive


class SafeExtractBundleTest(unittest.TestCase):
    def _extract(self, archive: Path, dest: Path):
        with tarfile.open(archive, "r:gz") as tar:
            _safe_extract_bundle(tar, dest)

    def test_rejects_parent_escape_member(self):
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            payload = b"pwned\n"

            def add(tar):
                info = tarfile.TarInfo("../pwned.txt")
                info.size = len(payload)
                tar.addfile(info, io.BytesIO(payload))

            dest = tmp / "out"
            dest.mkdir()
            with self.assertRaisesRegex(RuntimeError, "逃出安装目录"):
                self._extract(_bundle_with_extra_member(tmp, add), dest)
            self.assertFalse((tmp / "pwned.txt").exists())

    def test_rejects_absolute_member(self):
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            payload = b"pwned\n"

            def add(tar):
                info = tarfile.TarInfo("/tmp/luyun-pwned")
                info.size = len(payload)
                tar.addfile(info, io.BytesIO(payload))

            dest = tmp / "out"
            dest.mkdir()
            with self.assertRaisesRegex(RuntimeError, "非法成员路径"):
                self._extract(_bundle_with_extra_member(tmp, add), dest)

    def test_rejects_symlink_member(self):
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)

            def add(tar):
                info = tarfile.TarInfo("evil-link")
                info.type = tarfile.SYMTYPE
                info.linkname = "/etc/passwd"
                tar.addfile(info)

            dest = tmp / "out"
            dest.mkdir()
            with self.assertRaisesRegex(RuntimeError, "不支持的成员类型"):
                self._extract(_bundle_with_extra_member(tmp, add), dest)

    def test_extracts_a_normal_bundle(self):
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            archive = _bundle_with_extra_member(tmp, lambda tar: None)
            dest = tmp / "out"
            dest.mkdir()
            self._extract(archive, dest)
            self.assertEqual((dest / "APP_MARKER").read_text(encoding="utf-8"), "new-app\n")
            self.assertEqual(
                (dest / "RELEASE_MANIFEST.json").is_file(),
                True,
            )
