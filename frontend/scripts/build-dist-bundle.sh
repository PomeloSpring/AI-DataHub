#!/bin/bash
# ═══════════════════════════════════════════════════════════════
# build-dist-bundle.sh — 本地构建前端产物包（服务器跳过 tsc/vite 直接安装，避免 OOM）
#
# 用法: cd frontend && npm run build:bundle [-- --out-dir DIR]
# 产物: dist-bundles/dist-<源码指纹>.tar.gz（含 dist/ 与 MANIFEST）
#
# 指纹函数与服务器侧同源（source backend/scripts/frontend_dist.sh）：
# 两边各写一份算法的那天，这个机制就静默失效了，所以不允许分叉。
# 打包参数固定属主/时间戳，同一份源码产出同一 sha256，便于传输核对。
# ═══════════════════════════════════════════════════════════════
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
FRONTEND_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
PROJECT_ROOT="$(cd "$FRONTEND_DIR/.." && pwd)"
FRONTEND_DIST="$FRONTEND_DIR/dist"
# shellcheck source=../../backend/scripts/frontend_dist.sh
source "$PROJECT_ROOT/backend/scripts/frontend_dist.sh"

OUT_DIR="$FRONTEND_DIR/dist-bundles"
while [ $# -gt 0 ]; do
    case "$1" in
        --out-dir) OUT_DIR="${2:?--out-dir 需要参数}"; shift 2 ;;
        *) echo "[ERROR] 未知参数: $1" >&2; exit 1 ;;
    esac
done

if [ ! -d "$FRONTEND_DIR/node_modules" ]; then
    echo "[ERROR] node_modules 不存在：先 npm ci" >&2
    exit 1
fi

# 工作区脏仍允许打包（联调场景），但必须留痕：服务器指纹对不上时能指向这个原因
GIT_COMMIT="unknown"
GIT_DIRTY="unknown"
if git -C "$PROJECT_ROOT" rev-parse --git-dir >/dev/null 2>&1; then
    GIT_COMMIT=$(git -C "$PROJECT_ROOT" rev-parse --short HEAD)
    if [ -n "$(git -C "$PROJECT_ROOT" status --porcelain -- frontend)" ]; then
        GIT_DIRTY="1"
        echo "[WARN] frontend 有未提交改动：包的指纹只反映本机内容，服务器源码必须完全一致才能命中" >&2
    else
        GIT_DIRTY="0"
    fi
fi

echo "[INFO] 构建前指纹: $(frontend_source_fingerprint "$FRONTEND_DIR")"
echo "[INFO] npm run build ..."
(
    cd "$FRONTEND_DIR"
    [ -n "${NODE_OPTIONS:-}" ] || export NODE_OPTIONS="--max-old-space-size=4096"
    npm run build
)
if [ ! -s "$FRONTEND_DIST/index.html" ]; then
    echo "[ERROR] 构建结束但 dist/index.html 缺失或为空" >&2
    exit 1
fi

FP=$(frontend_source_fingerprint "$FRONTEND_DIR")
if [ -z "$FP" ]; then
    echo "[ERROR] 计算指纹失败" >&2
    exit 1
fi

mkdir -p "$OUT_DIR"
# 暂存目录落项目内（不依赖 /tmp：加固过的服务器/构建机常把 /tmp 挂成只读）
STAGE=$(mktemp -d "$FRONTEND_DIR/.bundle-stage.XXXXXX")
trap 'rm -rf "$STAGE"' EXIT
cp -a "$FRONTEND_DIST" "$STAGE/dist"
cat > "$STAGE/MANIFEST" <<EOF
fingerprint=$FP
built_at=$(date -Iseconds)
git_commit=$GIT_COMMIT
git_dirty=$GIT_DIRTY
node=$(node -v 2>/dev/null || echo unknown)
npm=$(npm -v 2>/dev/null || echo unknown)
EOF

BUNDLE="$OUT_DIR/dist-${FP}.tar.gz"
tar --sort=name --owner=0 --group=0 --numeric-owner --mtime='2020-01-01 00:00:00 UTC' \
    -czf "$BUNDLE.tmp" -C "$STAGE" MANIFEST dist
mv "$BUNDLE.tmp" "$BUNDLE"

echo ""
echo "[INFO] 产出: $BUNDLE"
echo "[INFO] sha256: $(sha256sum "$BUNDLE" | cut -d' ' -f1)"
echo "[INFO] 上传:  scp \"$BUNDLE\" <server>:$FRONTEND_DIR/dist-bundles/"
echo "[INFO] 启动:  ./stop-all.sh frontend && ./start-all.sh frontend -d"
