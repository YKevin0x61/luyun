"""本地发行包存储（离线更新）。

设计要点（见 ADR 0011 的离线补充）：
- 一个版本一个目录：data/release_bundles/<version>/，目录内只有发行包、
  SHA256SUMS、RELEASE_MANIFEST.json 和 import-meta.json。
- 版本列表靠扫描目录，不新增数据库表；import-meta.json 记录上传审计
  （上传人、时间、原始文件名、SHA256）。
- 上传只做校验与落盘，不代表安装；安装由管理员在「系统更新」页显式应用。
- 上传是原子提交：先写 .import-* 临时目录，校验全部通过后再 rename 成
  版本目录；失败不留下半个版本。

安全边界：只接受 .tar.gz；大小/解压总量/文件数有上限；拒绝绝对路径、
路径穿越、符号链接/硬链接/设备文件；强制 SHA256SUMS + RELEASE_MANIFEST.json。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tarfile
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple


CHINA_TZ = timezone(timedelta(hours=8))

VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")
BUNDLE_RE = re.compile(r"^luyun-release-bundle-(\d+\.\d+\.\d+)\.tar\.gz$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
REQUIREMENTS_FP_RE = re.compile(r"^sha256:[0-9a-f]{64}$")

BUNDLE_ASSET = "luyun-release-bundle.tar.gz"
CHECKSUMS_ASSET = "SHA256SUMS"
MANIFEST_NAME = "RELEASE_MANIFEST.json"
META_NAME = "import-meta.json"
MANIFEST_MAX_BYTES = 1024 * 1024
CHECKSUMS_MAX_BYTES = 64 * 1024
META_MAX_BYTES = 64 * 1024
HASH_CHUNK = 1024 * 1024


class LocalReleaseError(ValueError):
    """带 HTTP 语义的本地发行包错误。code 供前端/日志使用。"""

    def __init__(self, code: str, message: str, *, status_code: int = 400):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


@dataclass(frozen=True)
class LocalRelease:
    version: str
    tag: str
    app_version: str
    commit: str
    requirements_fingerprint: str
    sha256: str
    size: int
    filename: str
    uploaded_at: str
    uploaded_by: str
    original_filename: str
    original_checksums_filename: str
    valid: bool
    problem: str
    bundle_path: Path = field(repr=False, compare=False)
    checksums_path: Path = field(repr=False, compare=False)
    manifest_path: Path = field(repr=False, compare=False)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "version": self.version,
            "tag": self.tag,
            "app_version": self.app_version,
            "commit": self.commit,
            "requirements_fingerprint": self.requirements_fingerprint,
            "sha256": self.sha256,
            "size": self.size,
            "filename": self.filename,
            "uploaded_at": self.uploaded_at,
            "uploaded_by": self.uploaded_by,
            "original_filename": self.original_filename,
            "original_checksums_filename": self.original_checksums_filename,
            "valid": self.valid,
            "problem": self.problem,
        }


def _now_iso() -> str:
    return datetime.now(CHINA_TZ).isoformat(timespec="seconds")


def _version_key(version: str) -> Tuple[int, int, int]:
    parts = version.split(".")
    return (int(parts[0]), int(parts[1]), int(parts[2]))


def sha256_file(path: Path, *, max_bytes: Optional[int] = None) -> str:
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(HASH_CHUNK)
            if not chunk:
                break
            total += len(chunk)
            if max_bytes is not None and total > max_bytes:
                raise LocalReleaseError("too_large", "文件超过大小上限", status_code=413)
            digest.update(chunk)
    return digest.hexdigest()


def _read_checksums(path: Path) -> Dict[str, str]:
    """解析 `sha256sum` 格式：<64hex>  <filename>（也接受 *filename）。"""
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise LocalReleaseError("invalid_checksums", f"无法读取 SHA256SUMS：{exc}") from exc
    if size <= 0 or size > CHECKSUMS_MAX_BYTES:
        raise LocalReleaseError("invalid_checksums", "SHA256SUMS 为空或过大")
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise LocalReleaseError("invalid_checksums", f"SHA256SUMS 不是 UTF-8 文本：{exc}") from exc

    result: Dict[str, str] = {}
    for line_no, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            raise LocalReleaseError("invalid_checksums", f"SHA256SUMS 第 {line_no} 行格式不对")
        digest, name = parts[0].strip().lower(), parts[1].strip()
        if name.startswith("*"):
            name = name[1:]
        if not SHA256_RE.match(digest) or not name:
            raise LocalReleaseError("invalid_checksums", f"SHA256SUMS 第 {line_no} 行格式不对")
        if "\x00" in name:
            raise LocalReleaseError("invalid_checksums", "SHA256SUMS 含 NUL 字符")
        if name in result and result[name] != digest:
            raise LocalReleaseError("invalid_checksums", f"SHA256SUMS 中 {name} 重复且哈希不同")
        result[name] = digest
    if not result:
        raise LocalReleaseError("invalid_checksums", "SHA256SUMS 没有任何条目")
    return result


def verify_bundle_checksum(
    bundle_path: Path, checksums_path: Path, *, expected_name: Optional[str] = None
) -> str:
    """校验发行包与 SHA256SUMS；返回实际 SHA256。"""
    name = expected_name or bundle_path.name
    sums = _read_checksums(checksums_path)
    expected = sums.get(name)
    if expected is None:
        # 兼容只有无版本名条目的旧包；本地包必须显式带版本名。
        if expected_name is not None:
            raise LocalReleaseError(
                "checksum_mismatch",
                f"SHA256SUMS 里没有 {name} 的条目",
            )
        expected = sums.get(bundle_path.name)
    if expected is None:
        raise LocalReleaseError("checksum_mismatch", f"SHA256SUMS 里没有 {name} 的条目")
    actual = sha256_file(bundle_path)
    if actual != expected:
        raise LocalReleaseError(
            "checksum_mismatch",
            f"SHA256 校验失败：期望 {expected}，实际 {actual}",
        )
    return actual


def _normalise_member_name(name: str) -> str:
    """把 tar 成员名规范成相对路径；返回空串表示根目录（忽略）。

    只接受 POSIX 相对路径。反斜杠一律拒绝，避免 Windows 解压语义差异。
    """
    if "\\" in name:
        raise LocalReleaseError("path_escape", f"发行包含反斜杠路径：{name!r}")
    pure = PurePosixPath(name)
    if pure.is_absolute():
        raise LocalReleaseError("path_escape", f"发行包含绝对路径：{name}")
    parts = [p for p in pure.parts if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise LocalReleaseError("path_escape", f"发行包含路径穿越：{name}")
    return "/".join(parts)


def _manifest_member(tar: tarfile.TarFile, members: Sequence[tarfile.TarInfo]) -> tarfile.TarInfo:
    for member in members:
        if _normalise_member_name(member.name) == MANIFEST_NAME:
            if not member.isreg():
                raise LocalReleaseError("invalid_manifest", "RELEASE_MANIFEST.json 不是普通文件")
            return member
    raise LocalReleaseError("invalid_manifest", "发行包根目录缺少 RELEASE_MANIFEST.json")


def _validate_manifest(manifest: Any, *, version: str) -> Dict[str, Any]:
    if not isinstance(manifest, dict):
        raise LocalReleaseError("invalid_manifest", "RELEASE_MANIFEST.json 必须是 JSON 对象")
    if manifest.get("schema_version") != 1:
        raise LocalReleaseError("invalid_manifest", "RELEASE_MANIFEST.json schema_version 必须为 1")

    tag = str(manifest.get("tag") or "").strip()
    app_version = str(manifest.get("app_version") or "").strip()
    commit = str(manifest.get("commit") or "").strip().lower()
    fingerprint = str(manifest.get("requirements_fingerprint") or "").strip()

    if app_version != version:
        raise LocalReleaseError(
            "invalid_manifest",
            f"manifest app_version={app_version!r} 与文件名版本 {version!r} 不一致",
        )
    if tag != f"v{version}":
        raise LocalReleaseError(
            "invalid_manifest",
            f"manifest tag={tag!r} 必须为 v{version}",
        )
    if not COMMIT_RE.match(commit):
        raise LocalReleaseError("invalid_manifest", "manifest commit 必须是 40 位十六进制")
    if not REQUIREMENTS_FP_RE.match(fingerprint):
        raise LocalReleaseError("invalid_manifest", "manifest requirements_fingerprint 格式不对")

    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, dict):
        raise LocalReleaseError("invalid_manifest", "manifest artifacts 必须是对象")
    if artifacts.get("bundle") != BUNDLE_ASSET:
        raise LocalReleaseError("invalid_manifest", f"manifest artifacts.bundle 必须为 {BUNDLE_ASSET}")
    if artifacts.get("checksums") != CHECKSUMS_ASSET:
        raise LocalReleaseError("invalid_manifest", f"manifest artifacts.checksums 必须为 {CHECKSUMS_ASSET}")

    return manifest


def _inspect_archive(
    bundle_path: Path,
    *,
    expected_version: str,
    max_extract_bytes: int,
    max_files: int,
) -> Tuple[bytes, Dict[str, Any], int]:
    """不解压到磁盘，检查 tar 成员、解压上限和 manifest。"""
    try:
        tar = tarfile.open(bundle_path, mode="r:gz")
    except (tarfile.TarError, OSError) as exc:
        raise LocalReleaseError("invalid_archive", f"不是有效的 .tar.gz：{exc}") from exc

    with tar:
        try:
            members = tar.getmembers()
        except (tarfile.TarError, OSError) as exc:
            raise LocalReleaseError("invalid_archive", f"读取 tar 目录失败：{exc}") from exc
        if len(members) > max_files:
            raise LocalReleaseError(
                "too_many_files",
                f"发行包文件数 {len(members)} 超过上限 {max_files}",
                status_code=413,
            )

        names: Set[str] = set()
        total = 0
        for member in members:
            name = _normalise_member_name(member.name)
            if not name:
                continue
            if member.isdir():
                names.add(name.rstrip("/"))
                continue
            if member.issym() or member.islnk():
                raise LocalReleaseError("symlink", f"发行包含符号链接/硬链接：{name}")
            if member.ischr() or member.isblk() or member.isfifo() or member.isdev():
                raise LocalReleaseError("special_file", f"发行包含特殊文件：{name}")
            if not member.isreg():
                raise LocalReleaseError("special_file", f"发行包含不支持的成员类型：{name}")
            total += member.size
            if total > max_extract_bytes:
                raise LocalReleaseError(
                    "too_large",
                    f"发行包解压后超过上限 {max_extract_bytes // (1024 * 1024)} MiB",
                    status_code=413,
                )
            names.add(name)

        for required in (MANIFEST_NAME, "admin-web/dist/index.html", "public/kds/index.html", "requirements.txt"):
            if required not in names:
                raise LocalReleaseError("invalid_bundle_tree", f"发行包缺少必需文件：{required}")
        if not any(n == "public/kds/assets" or n.startswith("public/kds/assets/") for n in names):
            raise LocalReleaseError("invalid_bundle_tree", "发行包缺少 public/kds/assets/")

        member = _manifest_member(tar, members)
        extracted = tar.extractfile(member)
        if extracted is None:
            raise LocalReleaseError("invalid_manifest", "无法读取 RELEASE_MANIFEST.json")
        raw = extracted.read(MANIFEST_MAX_BYTES + 1)
        if len(raw) > MANIFEST_MAX_BYTES:
            raise LocalReleaseError("invalid_manifest", "RELEASE_MANIFEST.json 过大")

    try:
        manifest = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LocalReleaseError("invalid_manifest", f"RELEASE_MANIFEST.json 不是合法 JSON：{exc}") from exc
    manifest = _validate_manifest(manifest, version=expected_version)
    return raw, manifest, total


class LocalReleaseStore:
    """data/release_bundles 的读写边界。线程安全靠文件系统操作本身的原子性。"""

    def __init__(
        self,
        root: Path | str,
        *,
        keep_versions: int = 5,
        max_upload_bytes: int = 512 * 1024 * 1024,
        max_extract_bytes: int = 2048 * 1024 * 1024,
        max_files: int = 50000,
    ):
        if keep_versions < 1:
            raise ValueError("keep_versions 必须 >= 1")
        if max_upload_bytes <= 0 or max_extract_bytes <= 0 or max_files <= 0:
            raise ValueError("本地发行包上限必须为正数")
        self.root = Path(root).expanduser().resolve()
        self.keep_versions = int(keep_versions)
        self.max_upload_bytes = int(max_upload_bytes)
        self.max_extract_bytes = int(max_extract_bytes)
        self.max_files = int(max_files)

    # ── 目录 ──
    def ensure(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)

    def staging_dir(self) -> Path:
        self.ensure()
        return Path(tempfile.mkdtemp(prefix=".import-", dir=str(self.root)))

    def version_dir(self, version: str) -> Path:
        if not VERSION_RE.match(version):
            raise LocalReleaseError("invalid_version", f"非法版本号：{version!r}")
        return self.root / version

    # ── 读 ──
    def list_releases(self) -> List[LocalRelease]:
        if not self.root.is_dir():
            return []
        releases: List[LocalRelease] = []
        for entry in self.root.iterdir():
            if entry.name.startswith(".") or not entry.is_dir() or entry.is_symlink():
                continue
            if not VERSION_RE.match(entry.name):
                continue
            releases.append(self._load_release(entry))
        releases.sort(key=lambda r: _version_key(r.version), reverse=True)
        return releases

    def get_release(self, version: str, *, verify_hash: bool = False) -> LocalRelease:
        directory = self.version_dir(version)
        if not directory.is_dir() or directory.is_symlink():
            raise LocalReleaseError("not_found", f"本地没有版本 {version}", status_code=404)
        release = self._load_release(directory)
        if not release.valid:
            raise LocalReleaseError("invalid_local_release", release.problem or "本地版本目录不完整")
        if verify_hash:
            actual = verify_bundle_checksum(
                release.bundle_path,
                release.checksums_path,
                expected_name=release.filename,
            )
            if actual != release.sha256:
                raise LocalReleaseError("checksum_mismatch", f"版本 {version} 的包已被改动")
        return release

    def _load_release(self, directory: Path) -> LocalRelease:
        version = directory.name
        # 先给一份带问题的占位，任何一步失败都保留版本行，前端能显示“损坏”。
        def invalid(problem: str) -> LocalRelease:
            return LocalRelease(
                version=version,
                tag=f"v{version}",
                app_version=version,
                commit="",
                requirements_fingerprint="",
                sha256="",
                size=0,
                filename=f"luyun-release-bundle-{version}.tar.gz",
                uploaded_at="",
                uploaded_by="",
                original_filename="",
                original_checksums_filename="",
                valid=False,
                problem=problem,
                bundle_path=directory / f"luyun-release-bundle-{version}.tar.gz",
                checksums_path=directory / CHECKSUMS_ASSET,
                manifest_path=directory / MANIFEST_NAME,
            )

        try:
            meta_raw = (directory / META_NAME).read_bytes()
            if len(meta_raw) > META_MAX_BYTES:
                return invalid("import-meta.json 过大")
            meta = json.loads(meta_raw.decode("utf-8"))
        except FileNotFoundError:
            return invalid("缺少 import-meta.json")
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            return invalid(f"import-meta.json 无法解析：{exc}")

        if not isinstance(meta, dict):
            return invalid("import-meta.json 不是对象")
        if meta.get("version") != version:
            return invalid("import-meta.json 的 version 与目录名不一致")
        filename = str(meta.get("filename") or "")
        if filename != f"luyun-release-bundle-{version}.tar.gz":
            return invalid("import-meta.json 的 filename 不合法")
        sha256 = str(meta.get("sha256") or "").lower()
        if not SHA256_RE.match(sha256):
            return invalid("import-meta.json 的 sha256 不合法")
        try:
            size = int(meta.get("size"))
        except (TypeError, ValueError):
            return invalid("import-meta.json 的 size 不合法")
        if size <= 0:
            return invalid("import-meta.json 的 size 必须为正数")

        bundle_path = directory / filename
        checksums_path = directory / CHECKSUMS_ASSET
        manifest_path = directory / MANIFEST_NAME
        if bundle_path.is_symlink() or checksums_path.is_symlink() or manifest_path.is_symlink():
            return invalid("版本目录包含符号链接")
        if not bundle_path.is_file():
            return invalid("缺少发行包文件")
        if not checksums_path.is_file():
            return invalid("缺少 SHA256SUMS")
        if not manifest_path.is_file():
            return invalid("缺少 RELEASE_MANIFEST.json")
        try:
            actual_size = bundle_path.stat().st_size
        except OSError as exc:
            return invalid(f"无法读取发行包：{exc}")
        if actual_size != size:
            return invalid("发行包大小与 import-meta.json 记录不一致")

        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            _validate_manifest(manifest, version=version)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, LocalReleaseError) as exc:
            return invalid(f"RELEASE_MANIFEST.json 校验失败：{exc}")

        return LocalRelease(
            version=version,
            tag=str(manifest.get("tag") or ""),
            app_version=str(manifest.get("app_version") or version),
            commit=str(manifest.get("commit") or "").lower(),
            requirements_fingerprint=str(manifest.get("requirements_fingerprint") or ""),
            sha256=sha256,
            size=size,
            filename=filename,
            uploaded_at=str(meta.get("uploaded_at") or ""),
            uploaded_by=str(meta.get("uploaded_by") or ""),
            original_filename=str(meta.get("original_filename") or ""),
            original_checksums_filename=str(meta.get("original_checksums_filename") or ""),
            valid=True,
            problem="",
            bundle_path=bundle_path,
            checksums_path=checksums_path,
            manifest_path=manifest_path,
        )

    # ── 写 ──
    def import_bundle(
        self,
        *,
        bundle_path: Path,
        checksums_path: Path,
        bundle_filename: str,
        checksums_filename: str,
        uploaded_by: str,
        original_bundle_name: str = "",
    ) -> LocalRelease:
        if checksums_filename != CHECKSUMS_ASSET:
            raise LocalReleaseError(
                "invalid_checksums_name",
                f"校验文件名必须为 {CHECKSUMS_ASSET}（收到 {checksums_filename!r}）",
                status_code=415,
            )
        match = BUNDLE_RE.match(bundle_filename)
        if not match:
            raise LocalReleaseError(
                "invalid_filename",
                "发行包文件名必须为 luyun-release-bundle-<版本>.tar.gz",
                status_code=415,
            )
        version = match.group(1)

        try:
            size = bundle_path.stat().st_size
        except OSError as exc:
            raise LocalReleaseError("invalid_upload", f"读不到上传的发行包：{exc}") from exc
        if size <= 0:
            raise LocalReleaseError("invalid_upload", "发行包为空")
        if size > self.max_upload_bytes:
            raise LocalReleaseError(
                "too_large",
                f"发行包 {size} 字节超过上限 {self.max_upload_bytes} 字节",
                status_code=413,
            )

        sha256 = verify_bundle_checksum(bundle_path, checksums_path, expected_name=bundle_filename)
        manifest_bytes, manifest, extract_bytes = _inspect_archive(
            bundle_path,
            expected_version=version,
            max_extract_bytes=self.max_extract_bytes,
            max_files=self.max_files,
        )
        if manifest.get("app_version") != version:
            # _inspect_archive 已校验，这里保留显式防御。
            raise LocalReleaseError("invalid_manifest", "manifest 版本与文件名不一致")

        final_dir = self.version_dir(version)
        if final_dir.exists() or final_dir.is_symlink():
            raise LocalReleaseError(
                "version_exists",
                f"版本 {version} 已存在；如需替换请先在列表里删除旧版本",
                status_code=409,
            )

        self.ensure()
        stage = self.staging_dir()
        try:
            shutil.move(str(bundle_path), str(stage / bundle_filename))
            shutil.copyfile(checksums_path, stage / CHECKSUMS_ASSET)
            (stage / MANIFEST_NAME).write_bytes(manifest_bytes)
            meta = {
                "schema_version": 1,
                "version": version,
                "tag": f"v{version}",
                "app_version": version,
                "commit": str(manifest.get("commit") or "").lower(),
                "requirements_fingerprint": str(manifest.get("requirements_fingerprint") or ""),
                "filename": bundle_filename,
                "sha256": sha256,
                "size": size,
                "extract_bytes": extract_bytes,
                "original_filename": original_bundle_name or bundle_filename,
                "original_checksums_filename": checksums_filename,
                "uploaded_at": _now_iso(),
                "uploaded_by": uploaded_by,
            }
            (stage / META_NAME).write_text(
                json.dumps(meta, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            os.rename(stage, final_dir)
        except FileExistsError as exc:
            shutil.rmtree(stage, ignore_errors=True)
            raise LocalReleaseError(
                "version_exists",
                f"版本 {version} 已存在",
                status_code=409,
            ) from exc
        except LocalReleaseError:
            shutil.rmtree(stage, ignore_errors=True)
            raise
        except OSError as exc:
            shutil.rmtree(stage, ignore_errors=True)
            raise LocalReleaseError("store_error", f"写入本地版本目录失败：{exc}", status_code=500) from exc

        release = self._load_release(final_dir)
        if not release.valid:
            shutil.rmtree(final_dir, ignore_errors=True)
            raise LocalReleaseError("store_error", release.problem or "落盘后校验失败", status_code=500)
        self.prune(protect_versions={version})
        return release

    def delete_version(self, version: str, *, protect_versions: Optional[Iterable[str]] = None) -> None:
        directory = self.version_dir(version)
        if not directory.is_dir() or directory.is_symlink():
            raise LocalReleaseError("not_found", f"本地没有版本 {version}", status_code=404)
        protected = set(protect_versions or ())
        if version in protected:
            raise LocalReleaseError(
                "protected_version",
                f"版本 {version} 正在运行或正在更新，不能删除",
                status_code=409,
            )
        shutil.rmtree(directory)

    def prune(self, *, protect_versions: Optional[Iterable[str]] = None) -> List[str]:
        """只保留最近 keep_versions 个有效版本 + 受保护版本。返回被删除的版本。"""
        protected = set(protect_versions or ())
        releases = self.list_releases()
        keep: Set[str] = set(protected)
        non_protected_kept = 0
        for release in releases:
            if not release.valid:
                continue
            if release.version in keep:
                continue
            if non_protected_kept >= self.keep_versions:
                break
            keep.add(release.version)
            non_protected_kept += 1
        removed: List[str] = []
        for release in releases:
            if release.version in keep:
                continue
            if not release.valid:
                # 损坏目录不参与保留计数，但也不自动删：留给管理员/审计。
                continue
            try:
                shutil.rmtree(self.version_dir(release.version))
                removed.append(release.version)
            except OSError:
                # 保留策略是尽力而为；删不掉不阻断本次导入。
                continue
        return removed

    def cleanup_staging(self, *, max_age_seconds: int = 86400) -> List[str]:
        """清理超过 max_age 的 .import-* 临时目录（进程崩溃遗留）。"""
        if not self.root.is_dir():
            return []
        removed: List[str] = []
        now = time.time()
        for entry in self.root.iterdir():
            if not entry.name.startswith(".import-") or not entry.is_dir():
                continue
            try:
                age = now - entry.stat().st_mtime
            except OSError:
                continue
            if age >= max_age_seconds:
                shutil.rmtree(entry, ignore_errors=True)
                removed.append(entry.name)
        return removed
