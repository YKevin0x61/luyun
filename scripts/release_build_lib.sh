#!/usr/bin/env bash
# Shared Release Bundle build/package logic for local builds and the final
# GitHub Release. The shop-facing artifact is one bundle: tracked app tree +
# prebuilt Admin/KDS + RELEASE_MANIFEST.json + hard checksums.
#
# Callers set ROOT and TAG, then call release_build_all. This file deliberately
# never pushes, tags, or calls gh: local builds must stay local.
set -euo pipefail

RELEASE_BUNDLE_ASSET_NAME="luyun-release-bundle.tar.gz"
RELEASE_CHECKSUMS_ASSET_NAME="SHA256SUMS"
RELEASE_MANIFEST_NAME="RELEASE_MANIFEST.json"
RELEASE_ADMIN_DIST_PATH="admin-web/dist"
RELEASE_KDS_DIST_PATH="public/kds"

release_die() { echo "错误: $*" >&2; exit 1; }
release_log() { echo "==> $*"; }

release_read_app_version() {
  local config="$ROOT/config.py"
  [[ -f "$config" ]] || release_die "找不到 config.py: $config"
  local version
  version="$(
    sed -nE 's/^[[:space:]]*APP_VERSION:[[:space:]]*str[[:space:]]*=[[:space:]]*"([^"]+)".*/\1/p' "$config" \
      | head -n 1
  )"
  [[ -n "$version" ]] || release_die "无法从 config.py 解析 APP_VERSION"
  printf '%s' "$version"
}

release_normalize_tag_version() {
  local raw="$1"
  if [[ "$raw" =~ ^[vV](.+)$ ]]; then
    printf '%s' "${BASH_REMATCH[1]}"
  else
    printf '%s' "$raw"
  fi
}

release_require_version_aligned() {
  local tag="${TAG:?TAG must be set}"
  local app_version tag_version
  app_version="$(release_read_app_version)"
  tag_version="$(release_normalize_tag_version "$tag")"
  if [[ "$app_version" != "$tag_version" ]]; then
    release_die "APP_VERSION ($app_version) 与 tag ($tag) 不一致；请先对齐后再构建/发布"
  fi
  printf '%s' "$tag_version"
}

release_require_clean_worktree() {
  local status
  status="$(git -C "$ROOT" status --porcelain)"
  if [[ -n "$status" ]]; then
    release_die "工作区不干净（dirty worktree），请先提交或清理后再构建/发布"
  fi
}

release_sha256_file() {
  local path="$1"
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$path" | awk '{print $1}'
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$path" | awk '{print $1}'
  else
    release_die "需要 sha256sum 或 shasum（用于发行包硬校验）"
  fi
}

release_write_sha256sums() {
  local file_path="$1"
  local out_path="$2"
  local digest name
  digest="$(release_sha256_file "$file_path")"
  name="$(basename "$file_path")"
  # GNU coreutils / macOS shasum compatible two-space form.
  printf '%s  %s\n' "$digest" "$name" > "$out_path"
}

release_require_build_tools() {
  command -v npm >/dev/null 2>&1 || release_die "需要 npm（用于构建 Admin SPA）"
  command -v tar >/dev/null 2>&1 || release_die "需要 tar（用于打包发行包）"
  command -v git >/dev/null 2>&1 || release_die "需要 git"
  command -v python3 >/dev/null 2>&1 || release_die "需要 python3（用于写 RELEASE_MANIFEST.json）"
  [[ -x "$ROOT/scripts/build_kds.sh" ]] || release_die "缺少可执行的 scripts/build_kds.sh"
  [[ -f "$ROOT/requirements.txt" ]] || release_die "缺少 requirements.txt（用于 requirements fingerprint）"
}

release_build_admin() {
  release_log "build Admin SPA"
  (
    cd "$ROOT/admin-web"
    npm ci
    npm run build
  )
  [[ -f "$ROOT/$RELEASE_ADMIN_DIST_PATH/index.html" ]] || release_die "Admin SPA 构建失败：缺少 $RELEASE_ADMIN_DIST_PATH/index.html"
  [[ -f "$ROOT/$RELEASE_ADMIN_DIST_PATH/sw.js" ]] || release_die "Admin PWA 构建失败：缺少 sw.js"
  [[ -f "$ROOT/$RELEASE_ADMIN_DIST_PATH/pwa/manifests/admin.webmanifest" ]] || release_die "Admin PWA 构建失败：缺少 admin manifest"
  [[ -f "$ROOT/$RELEASE_ADMIN_DIST_PATH/pwa/icons/admin-192.png" ]] || release_die "Admin PWA 构建失败：缺少 admin 图标"
}

release_build_kds() {
  release_log "build KDS"
  "$ROOT/scripts/build_kds.sh"
  [[ -f "$ROOT/$RELEASE_KDS_DIST_PATH/index.html" ]] || release_die "KDS 构建失败：缺少 $RELEASE_KDS_DIST_PATH/index.html"
  [[ -d "$ROOT/$RELEASE_KDS_DIST_PATH/assets" ]] || release_die "KDS 构建失败：缺少 $RELEASE_KDS_DIST_PATH/assets/"
  [[ -f "$ROOT/$RELEASE_KDS_DIST_PATH/sw.js" ]] || release_die "KDS PWA 构建失败：缺少 sw.js"
  [[ -f "$ROOT/$RELEASE_KDS_DIST_PATH/manifest.webmanifest" ]] || release_die "KDS PWA 构建失败：缺少 manifest"
}

release_stage_tree() {
  local bundle_root="$1"
  release_log "stage Release Bundle tree → $bundle_root"
  mkdir -p "$bundle_root"
  # Tracked application tree only (never data/, secrets/, node_modules, browsers).
  git -C "$ROOT" archive --format=tar HEAD | tar -C "$bundle_root" -xf -

  # Overlay prebuilt frontends (gitignored build outputs).
  mkdir -p "$bundle_root/$RELEASE_ADMIN_DIST_PATH" "$bundle_root/$RELEASE_KDS_DIST_PATH"
  cp -R "$ROOT/$RELEASE_ADMIN_DIST_PATH/." "$bundle_root/$RELEASE_ADMIN_DIST_PATH/"
  cp -R "$ROOT/$RELEASE_KDS_DIST_PATH/." "$bundle_root/$RELEASE_KDS_DIST_PATH/"

  # Defense in depth: never ship writable shop state, credentials, or browsers.
  rm -rf \
    "$bundle_root/data" \
    "$bundle_root/secrets" \
    "$bundle_root/logs" \
    "$bundle_root/ms-playwright" \
    "$bundle_root/.playwright-mcp" \
    "$bundle_root/admin-web/node_modules" \
    "$bundle_root/kds/node_modules" \
    "$bundle_root/kds/unpackage" \
    "$bundle_root/.venv" \
    "$bundle_root/venv"
  rm -f \
    "$bundle_root/.env" \
    "$bundle_root/deploy/env.production" \
    "$bundle_root/data/credentials.enc" \
    "$bundle_root/data/.cred_key"
}

release_write_manifest() {
  local bundle_root="$1" tag="$2" app_version="$3" commit="$4" req_fp="$5"
  release_log "write $RELEASE_MANIFEST_NAME"
  python3 - "$bundle_root/$RELEASE_MANIFEST_NAME" "$tag" "$app_version" "$commit" "$req_fp" \
    "$RELEASE_BUNDLE_ASSET_NAME" "$RELEASE_CHECKSUMS_ASSET_NAME" <<'PY'
import json
import sys

out, tag, app_version, commit, req_fp, bundle, checksums = sys.argv[1:8]
payload = {
    "schema_version": 1,
    "tag": tag,
    "app_version": app_version,
    "commit": commit,
    "requirements_fingerprint": req_fp,
    "artifacts": {"bundle": bundle, "checksums": checksums},
}
with open(out, "w", encoding="utf-8") as fh:
    json.dump(payload, fh, indent=2, sort_keys=True)
    fh.write("\n")
PY
}

release_assert_bundle_tree() {
  local bundle_root="$1"
  [[ -f "$bundle_root/$RELEASE_ADMIN_DIST_PATH/index.html" ]] || release_die "发行包缺少 $RELEASE_ADMIN_DIST_PATH/index.html"
  [[ -f "$bundle_root/$RELEASE_ADMIN_DIST_PATH/sw.js" ]] || release_die "发行包缺少 Admin PWA Service Worker"
  [[ -f "$bundle_root/$RELEASE_ADMIN_DIST_PATH/pwa/manifests/admin.webmanifest" ]] || release_die "发行包缺少 Admin PWA manifest"
  [[ -f "$bundle_root/$RELEASE_ADMIN_DIST_PATH/pwa/icons/admin-192.png" ]] || release_die "发行包缺少 Admin PWA 图标"
  [[ -f "$bundle_root/$RELEASE_KDS_DIST_PATH/index.html" ]] || release_die "发行包缺少 $RELEASE_KDS_DIST_PATH/index.html"
  [[ -f "$bundle_root/$RELEASE_KDS_DIST_PATH/sw.js" ]] || release_die "发行包缺少 KDS PWA Service Worker"
  [[ -f "$bundle_root/$RELEASE_KDS_DIST_PATH/manifest.webmanifest" ]] || release_die "发行包缺少 KDS PWA manifest"
  [[ -f "$bundle_root/$RELEASE_MANIFEST_NAME" ]] || release_die "发行包缺少 $RELEASE_MANIFEST_NAME"
}

release_write_build_info() {
  local out_path="$1" tag="$2" version="$3" commit="$4" req_fp="$5" bundle_name="$6" digest="$7" size="$8"
  python3 - "$out_path" "$tag" "$version" "$commit" "$req_fp" "$bundle_name" "$digest" "$size" <<'PY'
import datetime
import json
import sys

out, tag, version, commit, req_fp, bundle, digest, size = sys.argv[1:9]
payload = {
    "schema_version": 1,
    "version": version,
    "tag": tag,
    "commit": commit,
    "app_version": version,
    "requirements_fingerprint": req_fp,
    "bundle": bundle,
    "sha256": digest,
    "size": int(size),
    "built_at": datetime.datetime.now(datetime.timezone.utc).astimezone().isoformat(timespec="seconds"),
    "github_assets": {
        "bundle": "github/" + "luyun-release-bundle.tar.gz",
        "checksums": "github/SHA256SUMS",
    },
    "note": "本地构建产物；GitHub 目录仅用于最后一次在线发布桥接，网页导入请选版本化包 + 根目录 SHA256SUMS",
}
with open(out, "w", encoding="utf-8") as fh:
    json.dump(payload, fh, indent=2, sort_keys=True)
    fh.write("\n")
PY
}

release_build_all() {
  local tag="${1:?用法: release_build_all <tag>}"
  local force="${RELEASE_BUILD_FORCE:-0}"
  TAG="$tag"
  release_require_clean_worktree
  local version
  version="$(release_require_version_aligned)"
  release_require_build_tools

  local out_dir="$ROOT/release/$version"
  if [[ -e "$out_dir" && "$force" != "1" ]]; then
    release_die "输出目录已存在：$out_dir；重跑请加 --force（会替换该版本目录）"
  fi

  local build_root="$ROOT/release/.build-$version-$$"
  rm -rf "$build_root"
  mkdir -p "$build_root/bundle_root" "$build_root/out/github"
  local bundle_root="$build_root/bundle_root"

  release_build_admin
  release_build_kds

  local head_sha req_fp app_version
  head_sha="$(git -C "$ROOT" rev-parse HEAD)"
  app_version="$(release_read_app_version)"
  req_fp="sha256:$(release_sha256_file "$ROOT/requirements.txt")"

  release_stage_tree "$bundle_root"
  release_write_manifest "$bundle_root" "$tag" "$app_version" "$head_sha" "$req_fp"
  release_assert_bundle_tree "$bundle_root"

  local versioned_bundle="luyun-release-bundle-$version.tar.gz"
  release_log "package $versioned_bundle"
  COPYFILE_DISABLE=1 tar -C "$bundle_root" --format=ustar -czf "$build_root/out/$versioned_bundle" .
  release_write_sha256sums "$build_root/out/$versioned_bundle" "$build_root/out/$RELEASE_CHECKSUMS_ASSET_NAME"
  local digest size
  digest="$(release_sha256_file "$build_root/out/$versioned_bundle")"
  size="$(wc -c < "$build_root/out/$versioned_bundle" | tr -d " ")"
  release_write_build_info "$build_root/out/build-info.json" "$tag" "$version" "$head_sha" "$req_fp" "$versioned_bundle" "$digest" "$size"

  # GitHub 旧更新通道只认无版本资产名；这一份仅用于最后一次在线发布桥接。
  cp "$build_root/out/$versioned_bundle" "$build_root/out/github/$RELEASE_BUNDLE_ASSET_NAME"
  release_write_sha256sums "$build_root/out/github/$RELEASE_BUNDLE_ASSET_NAME" "$build_root/out/github/$RELEASE_CHECKSUMS_ASSET_NAME"

  if [[ "$force" == "1" ]]; then
    rm -rf "$out_dir"
  fi
  mkdir -p "$ROOT/release"
  mv "$build_root/out" "$out_dir"
  rm -rf "$build_root"

  release_log "本地发行包已生成：$out_dir"
  release_log "  导入包：$out_dir/$versioned_bundle"
  release_log "  校验：$out_dir/$RELEASE_CHECKSUMS_ASSET_NAME"
  release_log "  构建信息：$out_dir/build-info.json"
  printf '%s\n' "$out_dir"
}
