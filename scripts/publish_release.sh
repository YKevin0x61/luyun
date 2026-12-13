#!/usr/bin/env bash
# Final GitHub Release publisher. This is the ONE bridge left for the 0.10.0
# online upgrade; local builds must use scripts/build_release.sh instead.
# Build/package logic is shared through release_build_lib.sh so the local
# artifact and the GitHub asset cannot drift.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT="${LUYUN_PUBLISH_ROOT:-$(cd "$SCRIPT_DIR/.." && pwd)}"
source "$SCRIPT_DIR/release_build_lib.sh"

usage() {
  cat <<'EOF'
用法: scripts/publish_release.sh [--dry-run] [--force] <tag>

为指定 tag 发布 GitHub Release，并附带单一发行包与校验材料。
这是 0.10.0 最后一次在线发布的桥接；后续本地构建请用
scripts/build_release.sh，不要在删掉 origin 后运行本脚本。

选项:
  -h, --help   显示此帮助
  --dry-run    只校验并打印计划（不构建、不打 tag、不调用 gh）
  --force      覆盖已存在的 release/<version>/ 输出目录

参数:
  tag          发行版 tag，须与 config.py 中 APP_VERSION 对齐
               （tag 可带或不带前导 v；APP_VERSION 为裸 semver，如 0.10.0）

环境变量:
  LUYUN_PUBLISH_ROOT   覆盖仓库根目录（测试用）
  LUYUN_PUBLISH_REPO   覆盖 owner/repo（默认 gh repo view 或 origin）
  LUYUN_PUBLISH_SKIP_PUSH=1  跳过 push（测试用；真实发布不要设）

Release 资产布局（Update Job / Bootstrap 契约）:
  luyun-release-bundle.tar.gz  → 应用树 + 预构建 Admin/KDS + RELEASE_MANIFEST.json
  SHA256SUMS                   → 发行包硬校验 sidecar
  install.sh                   → curl|bash 一键引导入口（同 scripts/curl_install.sh）

详见 docs/release-asset-layout.md / docs/RELEASE_AND_DEPLOY.md
EOF
}

die() { echo "错误: $*" >&2; exit 1; }
log() { echo "==> $*"; }

DRY_RUN=0
FORCE=0
TAG=""
for arg in "$@"; do
  case "$arg" in
    -h|--help) usage; exit 0 ;;
    --dry-run) DRY_RUN=1 ;;
    --force) FORCE=1 ;;
    -*) die "未知选项: $arg" ;;
    *)
      if [[ -n "$TAG" ]]; then
        die "多余参数: $arg"
      fi
      TAG="$arg"
      ;;
  esac
done

[[ -n "$TAG" ]] || { usage >&2; die "缺少 tag 参数"; }
[[ "$FORCE" == "1" ]] && export RELEASE_BUILD_FORCE=1

print_plan() {
  cat <<EOF
==> plan: build Admin SPA (cd admin-web && npm ci && npm run build)
==> plan: build KDS (./scripts/build_kds.sh)
==> plan: package luyun-release-bundle.tar.gz (app tree + admin-web/dist + public/kds + RELEASE_MANIFEST.json)
==> plan: also write local versioned copy: release/$VERSION/luyun-release-bundle-$VERSION.tar.gz
==> plan: exclude shop data/, secrets/, credentials, Playwright browsers from bundle
==> plan: write SHA256SUMS for hard verify-before-activate
==> plan: attach install.sh (curl|bash Bootstrap entry)
==> plan: git tag $TAG at HEAD (refuse if tag exists elsewhere)
==> plan: git push origin HEAD && git push origin refs/tags/$TAG
==> plan: gh release create $TAG --target HEAD luyun-release-bundle.tar.gz SHA256SUMS install.sh
EOF
}

release_require_clean_worktree
VERSION="$(release_require_version_aligned)"

if [[ "$DRY_RUN" -eq 1 ]]; then
  log "dry-run: checks passed for tag $TAG (worktree clean, APP_VERSION aligned)"
  print_plan
  exit 0
fi

command -v gh >/dev/null 2>&1 || die "需要 gh（GitHub CLI，用于创建 Release）"
[[ -f "$ROOT/scripts/curl_install.sh" ]] || die "缺少 scripts/curl_install.sh"

log "build local Release Bundle (shared logic)"
release_build_all "$TAG"
RELEASE_DIR="$ROOT/release/$VERSION"
HEAD_SHA="$(git -C "$ROOT" rev-parse HEAD)"

# install.sh is only used by the online Bootstrap path, not by the Admin
# import page. Keep it alongside the local artifact for the final Release.
PUBLISH_REPO="${LUYUN_PUBLISH_REPO:-}"
if [[ -z "$PUBLISH_REPO" ]]; then
  PUBLISH_REPO="$(gh repo view --json nameWithOwner -q .nameWithOwner 2>/dev/null || true)"
fi
if [[ -z "$PUBLISH_REPO" ]]; then
  PUBLISH_REPO="$(git -C "$ROOT" remote get-url origin 2>/dev/null | sed -E 's#^(git@github\.com:|https://github\.com/)##; s#\.git$##')"
fi
[[ -n "$PUBLISH_REPO" ]] || die "无法解析 GitHub 仓库名（设 LUYUN_PUBLISH_REPO，或配置 gh / origin）"
case "$PUBLISH_REPO$TAG" in
  *'#'*|*$'\n'*) die "REPO/TAG 含非法字符，无法写入 install.sh" ;;
esac
INSTALL_ASSET_NAME="install.sh"
sed -e "s#^LUYUN_EMBEDDED_REPO=\"\"\$#LUYUN_EMBEDDED_REPO=\"${PUBLISH_REPO}\"#" \
    -e "s#^LUYUN_EMBEDDED_TAG=\"\"\$#LUYUN_EMBEDDED_TAG=\"${TAG}\"#" \
    "$ROOT/scripts/curl_install.sh" > "$RELEASE_DIR/$INSTALL_ASSET_NAME"
grep -q "LUYUN_EMBEDDED_REPO=\"${PUBLISH_REPO}\"" "$RELEASE_DIR/$INSTALL_ASSET_NAME" \
  || die "install.sh 未能写入内嵌 REPO"
grep -q "LUYUN_EMBEDDED_TAG=\"${TAG}\"" "$RELEASE_DIR/$INSTALL_ASSET_NAME" \
  || die "install.sh 未能写入内嵌 TAG"
chmod 755 "$RELEASE_DIR/$INSTALL_ASSET_NAME"
log "install.sh embedded repo=${PUBLISH_REPO} tag=${TAG}"

if git -C "$ROOT" rev-parse -q --verify "refs/tags/$TAG" >/dev/null; then
  TAG_SHA="$(git -C "$ROOT" rev-list -n 1 "$TAG")"
  [[ "$TAG_SHA" == "$HEAD_SHA" ]] || die "tag $TAG 已存在但不指向当前 HEAD ($HEAD_SHA)"
else
  log "create git tag $TAG at $HEAD_SHA"
  git -C "$ROOT" tag -a "$TAG" -m "Release $TAG" "$HEAD_SHA"
fi

ensure_remote_commit_and_push_tag() {
  local commit="$1"
  if [[ "${LUYUN_PUBLISH_SKIP_PUSH:-}" == "1" ]]; then
    log "skip push (LUYUN_PUBLISH_SKIP_PUSH=1)"
    return 0
  fi
  log "ensure origin has commit $commit (push current branch if needed)"
  if ! git -C "$ROOT" push -u origin HEAD; then
    die "无法 push 当前分支到 origin；请先手动: git push -u origin HEAD"
  fi
  git -C "$ROOT" fetch origin --quiet || true
  if ! git -C "$ROOT" branch -r --contains "$commit" | grep -q .; then
    die "origin 仍看不到 $commit；请确认已 push 且远程为 origin"
  fi
  log "push tag $TAG to origin"
  git -C "$ROOT" push origin "refs/tags/$TAG" \
    || die "无法 push tag $TAG；若远端已有同名不同内容的 tag，请先处理冲突"
}

ensure_remote_commit_and_push_tag "$HEAD_SHA"

log "create GitHub Release $TAG (target $HEAD_SHA)"
gh release create "$TAG" \
  "$RELEASE_DIR/github/$RELEASE_BUNDLE_ASSET_NAME" \
  "$RELEASE_DIR/github/$RELEASE_CHECKSUMS_ASSET_NAME" \
  "$RELEASE_DIR/$INSTALL_ASSET_NAME" \
  --target "$HEAD_SHA" \
  --title "$TAG" \
  --generate-notes

log "published Release $TAG with $RELEASE_BUNDLE_ASSET_NAME + $RELEASE_CHECKSUMS_ASSET_NAME + $INSTALL_ASSET_NAME"