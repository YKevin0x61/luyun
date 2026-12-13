#!/usr/bin/env bash
# Build a Release Bundle locally and stop there. No remote, no push, no tag,
# no GitHub API. Upload the result through Admin → 系统设置 → 系统更新 →
# 导入本地发行包.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT="${LUYUN_BUILD_ROOT:-$(cd "$SCRIPT_DIR/.." && pwd)}"
source "$SCRIPT_DIR/release_build_lib.sh"

usage() {
  cat <<'EOF'
用法: scripts/build_release.sh [--force] [tag]

在本地构建发行包，输出到 release/<version>/。不访问任何远端，不创建 tag。
默认 tag 为 v + config.py 的 APP_VERSION；如需指定，tag 必须与 APP_VERSION 对齐。

选项:
  -h, --help   显示此帮助
  --force      覆盖已存在的 release/<version>/ 目录

产物:
  release/<version>/luyun-release-bundle-<version>.tar.gz  ← 网页导入选这个
  release/<version>/SHA256SUMS                             ← 网页导入选这个
  release/<version>/build-info.json
  release/<version>/github/…                               ← 仅最后一次 GitHub 发布用

环境变量:
  LUYUN_BUILD_ROOT  覆盖仓库根目录（测试用）
EOF
}

FORCE=0
TAG=""
for arg in "$@"; do
  case "$arg" in
    -h|--help) usage; exit 0 ;;
    --force) FORCE=1 ;;
    -*) echo "错误: 未知选项: $arg" >&2; usage >&2; exit 1 ;;
    *)
      if [[ -n "$TAG" ]]; then
        echo "错误: 多余参数: $arg" >&2
        exit 1
      fi
      TAG="$arg"
      ;;
  esac
done

if [[ -z "$TAG" ]]; then
  TAG="v$(release_read_app_version)"
fi
[[ "$FORCE" == "1" ]] && export RELEASE_BUILD_FORCE=1

release_build_all "$TAG"