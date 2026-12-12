#!/bin/bash
# ═══════════════════════════════════════════════════════════════
# frontend_dist.sh — 前端预构建包：指纹 / 校验 / 原子安装
#
# 为什么需要：服务器上 `tsc && vite build` 会吃满内存（本仓实测默认 2G 堆 OOM）。
# dist/ 是纯静态产物、不内联任何环境变量（运行时 /api 走相对路径由 nginx 反代），
# 所以"本地构建 → 传包 → 服务器直接安装"与服务器本地构建的产物等价。
#
# 判据为什么是内容指纹而非文件时间：git clone / scp / cp -p 都会改 mtime，
# "包比源码新"不代表包里的代码与源码一致；反过来源码回退时时间判据会继续用新包。
# 两种错都表现为"改了代码仍在跑旧前端"，比构建失败难发现得多。
#
# 落点：本文件被 start-all.sh source（启动链文件，与 frontend_port.sh 同类），
# 不新增运维脚本；配置键在 frontend_port.sh 统一解析。
#
# 直接执行（供测试/排查）：
#   bash backend/scripts/frontend_dist.sh --fingerprint <frontend目录>
# ═══════════════════════════════════════════════════════════════

# 构建输入清单（相对 frontend/，LC_ALL=C 排序保证跨机器稳定）
# 口径：凡会进 dist 的东西都在这里。新增构建输入必须同批补清单，
# 漏项的后果是"改了源码仍命中旧包"（静默错版本），属缺陷而非优化。
frontend_build_input_files() {
    local dir="${1:?缺少 frontend 目录}"
    (
        cd "$dir" || return 1
        {
            # 顶层：配置/锁文件/入口 html（排除文档、容器配置、日志、环境文件）
            # .dist-* 是本机制自己的临时/留痕文件：异常退出可能残留，若被算进指纹
            # 会让指纹漂移、已上传的包永远命中不了。
            find . -maxdepth 1 -type f \
                ! -name '*.md' ! -name '*.log' ! -name '.env*' \
                ! -name 'Dockerfile' ! -name 'nginx.conf' \
                ! -name '.dist-*' -print0
            # 源码与静态资源：递归全量
            [ -d src ] && find src -type f -print0
            [ -d public ] && find public -type f -print0
        } | LC_ALL=C sort -z
    )
}

# 指纹 = sha256( 有序的 sha256sum 输出列表：每行 "<内容hash>  <相对路径>" )
# 与绝对路径、目录名、机器无关；node_modules/dist 不在清单内，装依赖不会伪造"源码变了"。
frontend_source_fingerprint() {
    local dir="${1:?缺少 frontend 目录}"
    local -a rels=()
    if [ ! -d "$dir" ]; then
        echo "[ERROR] 前端目录不存在: $dir" >&2
        return 1
    fi
    if [ ! -s "$dir/index.html" ]; then
        echo "[ERROR] 缺少 $dir/index.html：不是可用于构建的前端目录" >&2
        return 1
    fi
    mapfile -d '' rels < <(frontend_build_input_files "$dir")
    if [ "${#rels[@]}" -lt 5 ]; then
        echo "[ERROR] 构建输入清单异常（仅 ${#rels[@]} 个文件）: $dir" >&2
        return 1
    fi

    # 批量 sha256sum（xargs -0）：逐文件 fork 会让 600+ 文件的仓库算一次指纹十几秒，
    # 启动链路上不该付这个代价；xargs 顺序执行，输出仍与清单顺序一致。
    local tmp h
    # 临时文件落项目内（不依赖 /tmp：加固过的服务器常把 /tmp 挂成只读）
    tmp=$(mktemp "$dir/.dist-fp.XXXXXX") || return 1
    if ! ( cd "$dir" && printf '%s\0' "${rels[@]}" | xargs -0 sha256sum ) > "$tmp"; then
        rm -f "$tmp"
        echo "[ERROR] 计算构建输入指纹失败（存在不可读文件，或 xargs/sha256sum 不可用）: $dir" >&2
        return 1
    fi
    if [ ! -s "$tmp" ]; then
        rm -f "$tmp"
        echo "[ERROR] 构建输入指纹为空: $dir" >&2
        return 1
    fi
    h=$(sha256sum "$tmp") || { rm -f "$tmp"; return 1; }
    rm -f "$tmp"
    printf '%s' "${h%% *}"
}

# 启动横幅/状态展示用：产物来源 bundle(<fp8>) / build(<fp8>)
FRONTEND_DIST_LABEL=""

frontend_dist_manifest_get() {
    local manifest="$1" key="$2"
    [ -f "$manifest" ] || return 1
    sed -n "s/^${key}=//p" "$manifest" | head -1
}

# 校验包：可解 / 无路径穿越 / MANIFEST 指纹与当前源码一致 / 内含 dist/index.html
# 任何一项不过都返回非零——调用方不得拿手边旧 dist 顶上（那等于发一个不知道是什么的版本）
frontend_dist_bundle_verify() {
    local bundle="$1" expected_fp="$2" tmp_manifest fp

    if [ ! -s "$bundle" ]; then
        echo "[ERROR] 构建包不存在或为空: $bundle" >&2
        return 1
    fi
    if ! tar -tzf "$bundle" >/dev/null 2>&1; then
        echo "[ERROR] 构建包损坏（tar 无法列出内容）: $bundle" >&2
        return 1
    fi
    if tar -tzf "$bundle" | grep -qE '^/'; then
        echo "[ERROR] 构建包含绝对路径成员，拒绝解压: $bundle" >&2
        return 1
    fi
    if tar -tzf "$bundle" | grep -qE '(^|/)\.\.(/|$)'; then
        echo "[ERROR] 构建包含 .. 穿越成员，拒绝解压: $bundle" >&2
        return 1
    fi

    tmp_manifest=$(mktemp -d "${FRONTEND_DIR:-.}/.dist-verify.XXXXXX") || return 1
    if ! tar -xzf "$bundle" -C "$tmp_manifest" --no-same-owner --no-same-permissions MANIFEST >/dev/null 2>&1; then
        rm -rf "$tmp_manifest"
        echo "[ERROR] 构建包缺少 MANIFEST（不是 build-dist-bundle.sh 的产物）: $bundle" >&2
        return 1
    fi
    fp=$(frontend_dist_manifest_get "$tmp_manifest/MANIFEST" fingerprint)
    rm -rf "$tmp_manifest"

    if [ -z "$fp" ]; then
        echo "[ERROR] MANIFEST 缺 fingerprint 字段: $bundle" >&2
        return 1
    fi
    if [ "$fp" != "$expected_fp" ]; then
        echo "[ERROR] 包内指纹与当前源码不一致：包=$fp 源码=$expected_fp（$bundle）" >&2
        echo "        常见原因：本地构建时 frontend 工作区有未提交改动，或服务器源码未同步" >&2
        return 1
    fi
    if ! tar -tzf "$bundle" | grep -qx 'dist/index.html'; then
        echo "[ERROR] 构建包内缺 dist/index.html，拒绝安装: $bundle" >&2
        return 1
    fi
    return 0
}

# 原子安装：解压到同目录 staging → 校验 → rename 替换 → 失败回滚。
# 半态（新旧文件混在一个 dist）会让浏览器拿到不匹配的 index.html 与 assets → 白屏/404。
frontend_dist_install_bundle() {
    local bundle="$1" expected_fp="$2"
    local staging prev
    staging=$(mktemp -d "$FRONTEND_DIR/.dist-staging.XXXXXX") || {
        echo "[ERROR] 无法创建临时目录: $FRONTEND_DIR" >&2
        return 1
    }
    if ! tar -xzf "$bundle" -C "$staging" --no-same-owner --no-same-permissions; then
        rm -rf "$staging"
        echo "[ERROR] 解压失败: $bundle" >&2
        return 1
    fi
    if [ ! -s "$staging/dist/index.html" ]; then
        rm -rf "$staging"
        echo "[ERROR] 包内 dist/index.html 缺失或为空，拒绝安装: $bundle" >&2
        return 1
    fi

    prev="$FRONTEND_DIR/dist.prev.$$"
    if [ -d "$FRONTEND_DIST" ]; then
        if ! mv "$FRONTEND_DIST" "$prev"; then
            rm -rf "$staging"
            echo "[ERROR] 无法移走旧 dist（$FRONTEND_DIST）：先检查权限/占用" >&2
            return 1
        fi
    fi
    if ! mv "$staging/dist" "$FRONTEND_DIST"; then
        [ -d "$prev" ] && mv "$prev" "$FRONTEND_DIST"
        rm -rf "$staging"
        echo "[ERROR] 安装新 dist 失败（已回滚到原 dist）" >&2
        return 1
    fi
    rm -rf "$prev" "$staging"

    # 产物来源留痕：放 dist 之外，避免被 nginx 当静态文件下发
    {
        echo "source=bundle"
        echo "fingerprint=$expected_fp"
        echo "bundle=$(basename "$bundle")"
        echo "installed_at=$(date -Iseconds)"
    } > "$FRONTEND_DIR/.dist-provenance" || true
    return 0
}

# 本地编译并留痕（build 路径也要写 provenance：否则状态页显示的来源是上一次的）
frontend_dist_build_and_mark() {
    local fp="$1"
    if build_frontend; then
        printf 'source=build\nfingerprint=%s\nbuilt_at=%s\n' "$fp" "$(date -Iseconds)" \
            > "$FRONTEND_DIR/.dist-provenance" 2>/dev/null || true
        FRONTEND_DIST_LABEL="build(${fp:0:12})"
        # 记住已就绪的指纹：启动链会先预编译、再进 static 分支调用一次，
        # 没有这份登记就会编译两遍（既是耗时，也是内存峰值叠加的第二个来源）
        FRONTEND_DIST_READY_FP="$fp"
        FRONTEND_DIST_READY_LABEL="$FRONTEND_DIST_LABEL"
        return 0
    fi
    FRONTEND_DIST_LABEL=""
    return 1
}

# static 模式前置：确保 dist 与当前源码一致（预构建包优先，按配置决定是否允许回落编译）
#
# 幂等：同一源码指纹若已在本进程内确保过产物（且 dist/index.html 仍在），直接复用。
# 启动链的顺序是「先编译、后启动服务」，进入 static 分支时还会再调一次本函数——
# 重复编译会让 tsc/vite 的内存峰值叠加两次，且小机器上第二次很可能没余量可用。
ensure_frontend_dist() {
    local fp
    if ! fp=$(frontend_source_fingerprint "$FRONTEND_DIR"); then
        FRONTEND_DIST_LABEL=""
        return 1
    fi
    if [ -n "${FRONTEND_DIST_READY_FP:-}" ] && [ "$FRONTEND_DIST_READY_FP" = "$fp" ] \
        && [ -s "$FRONTEND_DIST/index.html" ]; then
        FRONTEND_DIST_LABEL="${FRONTEND_DIST_READY_LABEL:-build(${fp:0:12})}"
        return 0
    fi
    FRONTEND_DIST_LABEL=""

    if [ "$FRONTEND_DIST_SOURCE" = "build" ]; then
        log_info "FRONTEND_DIST_SOURCE=build：跳过预构建包，本地编译（源码指纹 ${fp:0:12}）"
        frontend_dist_build_and_mark "$fp"
        return $?
    fi

    local bundle="" have=""
    if [ -n "${FRONTEND_DIST_BUNDLE:-}" ]; then
        bundle="$FRONTEND_DIST_BUNDLE"
        # 显式指定的包缺失不回落：否则路径拼错会被静默掩盖成"没找到包 → 自动编译"
        if [ ! -f "$bundle" ]; then
            log_error "FRONTEND_DIST_BUNDLE 指定了不存在的路径：$bundle"
            return 1
        fi
    else
        bundle="$FRONTEND_DIST_BUNDLES_DIR/dist-${fp}.tar.gz"
    fi

    if [ -f "$bundle" ]; then
        log_info "命中预构建包 $(basename "$bundle")（源码指纹 ${fp:0:12}），跳过 tsc/vite build"
        frontend_dist_bundle_verify "$bundle" "$fp" || return 1
        frontend_dist_install_bundle "$bundle" "$fp" || return 1
        FRONTEND_DIST_LABEL="bundle(${fp:0:12})"
        FRONTEND_DIST_READY_FP="$fp"
        FRONTEND_DIST_READY_LABEL="$FRONTEND_DIST_LABEL"
        log_info "已安装预构建产物 → $FRONTEND_DIST（来源 ${FRONTEND_DIST_LABEL}）"
        return 0
    fi

    # 未命中：把"需要什么 / 手上有什么"一并打出来，否则只能靠猜
    if [ -d "$FRONTEND_DIST_BUNDLES_DIR" ]; then
        have=$(find "$FRONTEND_DIST_BUNDLES_DIR" -maxdepth 1 -type f -name 'dist-*.tar.gz' -printf '%f\n' 2>/dev/null \
            | LC_ALL=C sort | paste -sd, -)
    fi
    [ -n "$have" ] || have="（空）"

    if [ "$FRONTEND_DIST_SOURCE" = "bundle" ]; then
        log_error "FRONTEND_DIST_SOURCE=bundle，但没有与当前源码匹配的预构建包"
        log_error "  需要: dist-${fp}.tar.gz（放进 $FRONTEND_DIST_BUNDLES_DIR/）"
        log_error "  现有: $have"
        log_error "  本地生成: cd frontend && npm run build:bundle  然后上传到上面目录"
        return 1
    fi

    log_info "未找到匹配当前源码的预构建包（需要 dist-${fp}.tar.gz，现有: $have）"
    log_info "FRONTEND_DIST_SOURCE=auto：回落本地编译（该回落是配置行为，此处显式可见）"
    frontend_dist_build_and_mark "$fp"
}

if [ "${BASH_SOURCE[0]:-}" = "$0" ]; then
    case "${1:-}" in
        --fingerprint)
            frontend_source_fingerprint "${2:-$(cd "$(dirname "$0")/../../frontend" && pwd)}" ;;
        *)
            echo "用法: $0 --fingerprint [frontend目录]（本文件由 start-all.sh source 使用）" >&2
            exit 2 ;;
    esac
fi
