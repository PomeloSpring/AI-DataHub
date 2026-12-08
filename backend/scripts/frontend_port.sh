#!/bin/bash
# ═══════════════════════════════════════════════════════════════
# frontend_port.sh — 前端 dev 端口的唯一解析口径
#
# 配置源: 根目录 .env 的 FRONTEND_PORT（缺省 3000）。同一个键也被
# docker-compose.full.yml 的端口映射消费，因此 dev 与容器部署同源。
#
# 用法:
#   source "$PROJECT_ROOT/backend/scripts/frontend_port.sh"   # 得到 $FRONTEND_PORT
#   backend/scripts/frontend_port.sh                          # 直接打印端口
#
# 为什么单独抽一个文件: start-all.sh / stop-all.sh / kill-ports.sh 都要知道
# 前端端口，历史上各自硬编码 3000 —— 改一处漏三处时，脚本会在错的端口上找
# 进程（表现为"启动超时"或"停不掉"）。端口口径只允许存在这一份实现。
#
# 注意: 后端监听口不在此处 —— 它属于 backend/scripts/services.conf
# （web:backend.app.main:8000，由 serve.py/脚本共同解析），两者不要混用。
# ═══════════════════════════════════════════════════════════════

_fp_self="${BASH_SOURCE[0]:-$0}"
_fp_root="$(cd "$(dirname "$_fp_self")/../.." && pwd)"
_fp_env="$_fp_root/.env"

# 读根 .env 的键值: 取最后一次赋值, 去引号与首尾空白; 无 .env 或未配置时用缺省值
_fp_read_env() {
    local key="$1" default="$2" value=""
    if [ -f "$_fp_env" ]; then
        value=$(grep -E "^[[:space:]]*(export[[:space:]]+)?${key}=" "$_fp_env" | tail -1 \
            | cut -d= -f2- | tr -d "\"'" \
            | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')
    fi
    if [ -n "$value" ]; then printf '%s' "$value"; else printf '%s' "$default"; fi
}

# 环境变量优先（便于单次覆盖调试）: FRONTEND_PORT=4000 ./start-all.sh
FRONTEND_PORT="${FRONTEND_PORT:-$(_fp_read_env FRONTEND_PORT 3000)}"

if ! [[ "$FRONTEND_PORT" =~ ^[0-9]+$ ]]; then
    echo "[WARN] FRONTEND_PORT='$FRONTEND_PORT' 不是数字, 回退 3000" >&2
    FRONTEND_PORT=3000
fi

# ── 启动形态（与端口同源解析，start-all.sh / stop-all.sh / vite.config.ts 共用口径）──
# FRONTEND_MODE:
#   dev    Vite 开发服务器（HMR），只允许绑回环；服务器部署一律不得用它
#   static 构建产物（npm run build → dist/）+ 静态服务器，生产/服务器部署的唯一合法形态
#
# 为什么必须有这个开关：dev server 会按 URL 转换任意模块、直出源码，且历史上所有高危
# 漏洞（GHSA-p4f5-76q4-ffq7 的 __vite-browser-external 模块 id 未转义 → import.meta.glob
# 服务端 eval → RCE 等）都只打 dev server。把“对外提供前端”与“本地开发”分成两种模式，
# 是结构上消除这条攻击面的唯一办法；靠在 dev server 前面挂反代/改 allowedHosts 都不算。
FRONTEND_MODE="${FRONTEND_MODE:-$(_fp_read_env FRONTEND_MODE dev)}"
case "$FRONTEND_MODE" in
    dev|static) ;;
    *)
        echo "[ERROR] FRONTEND_MODE='$FRONTEND_MODE' 非法：只接受 dev | static" >&2
        echo "        服务器部署请设 FRONTEND_MODE=static（构建产物 + 静态服务器）" >&2
        exit 1
        ;;
esac

# ── 绑定地址 ─────────────────────────────────────────────────────
# dev 缺省只绑 127.0.0.1：dev server 一旦网络可达就被打（源码直出 + 按需转换任意模块）。
# static 缺省 0.0.0.0：静态产物没有服务端执行面，对外由前置 nginx/安全组管控。
FRONTEND_HOST="${FRONTEND_HOST:-$(_fp_read_env FRONTEND_HOST "")}"
if [ -z "$FRONTEND_HOST" ]; then
    if [ "$FRONTEND_MODE" = "dev" ]; then
        FRONTEND_HOST="127.0.0.1"
    else
        FRONTEND_HOST="0.0.0.0"
    fi
fi

# ── static 模式的静态服务器实现 ──────────────────────────────────
#   nginx   缺省；非 root 运行项目内生成的配置（不碰系统 /etc/nginx）
#   docker  用本机已有镜像（FRONTEND_DOCKER_IMAGE，缺省 nginx:1.27-alpine）托管同一份 dist：
#           host 网络 + 挂载产物与配置，宿主机无需安装 nginx。镜像不自动 pull（离线机器上
#           拉不动会表现为“启动超时”），缺失即显式失败。仅 Linux（依赖 --network host）
#   preview vite preview；仅为“本机没有 nginx”时的临时手段，并发/缓存/超时都不是生产口径
FRONTEND_STATIC_SERVER="${FRONTEND_STATIC_SERVER:-$(_fp_read_env FRONTEND_STATIC_SERVER nginx)}"
case "$FRONTEND_STATIC_SERVER" in
    nginx|docker|preview) ;;
    *)
        echo "[ERROR] FRONTEND_STATIC_SERVER='$FRONTEND_STATIC_SERVER' 非法：只接受 nginx | docker | preview" >&2
        exit 1
        ;;
esac

# ── docker 静态服务器（FRONTEND_STATIC_SERVER=docker）────────────────
# 容器名与镜像同源解析：start-all / stop-all / kill-ports 要按同一个名字收口，
# 三处各写一个名字就会出现“启得来、停不掉”。镜像不自动 pull（离线机器上拉不动
# 会被当成启动超时），缺镜像时由启动侧显式报错。
FRONTEND_DOCKER_CONTAINER="${FRONTEND_DOCKER_CONTAINER:-$(_fp_read_env FRONTEND_DOCKER_CONTAINER adh-frontend)}"
FRONTEND_DOCKER_IMAGE="${FRONTEND_DOCKER_IMAGE:-$(_fp_read_env FRONTEND_DOCKER_IMAGE nginx:1.27-alpine)}"

# ── 构建产物来源（预构建包 / 本地编译）────────────────────────────
# 服务器上 tsc+vite 会吃满内存；dist 不内联环境变量，本地构建的产物可直接用。
#   auto   缺省：有与当前源码指纹一致的包就安装，否则本地编译（回落显式打日志）
#   bundle 服务器推荐：必须命中，否则启动失败——永不在服务器上编译，也就不会 OOM，
#          漏传包的报错直接给出要上传的文件名
#   build  永远本地编译（原行为）
# 指纹与安装实现在 backend/scripts/frontend_dist.sh（由 start-all.sh source）。
FRONTEND_DIST_SOURCE="${FRONTEND_DIST_SOURCE:-$(_fp_read_env FRONTEND_DIST_SOURCE auto)}"
case "$FRONTEND_DIST_SOURCE" in
    auto|bundle|build) ;;
    *)
        echo "[ERROR] FRONTEND_DIST_SOURCE='$FRONTEND_DIST_SOURCE' 非法：只接受 auto | bundle | build" >&2
        exit 1
        ;;
esac

FRONTEND_DIST_BUNDLES_DIR="${FRONTEND_DIST_BUNDLES_DIR:-$(_fp_read_env FRONTEND_DIST_BUNDLES_DIR "$_fp_root/frontend/dist-bundles")}"
# 显式指定单个包（排查/回滚）；非空即必须存在，缺失不回落（防路径拼错被静默掩盖）
FRONTEND_DIST_BUNDLE="${FRONTEND_DIST_BUNDLE:-$(_fp_read_env FRONTEND_DIST_BUNDLE "")}"

# ── 容器收口（start/stop/kill 共用）────────────────────────────────
# 只按固定容器名 inspect 会出现「名字对不上就静默跳过」：手工 docker run 起的
# 另一个名字、docker compose 起的 "<项目>-frontend-1" 都会漏，随后按端口 kill
# 主进程又会被 --restart 拉回来 → 脚本打印「已停止」而容器仍在跑（假成功）。
# host 网络的容器在 docker ps 里不显示端口映射，只能按「谁在监听该端口」
# 反查进程的 cgroup 归属来识别。
find_container_by_listening_port() {
    local port="${1:-}"
    [ -n "$port" ] || return 1
    command -v lsof >/dev/null 2>&1 || return 1
    local pid cid
    for pid in $(lsof -i :"$port" -sTCP:LISTEN -t 2>/dev/null | sort -u); do
        [ -r "/proc/$pid/cgroup" ] || continue
        # systemd 驱动：/system.slice/docker-<id>.scope；cgroupfs 驱动：/docker/<id>
        cid=$(sed -n 's|.*docker-\([0-9a-f]\{12,\}\)\.scope.*|\1|p' "/proc/$pid/cgroup" 2>/dev/null | head -1)
        [ -z "$cid" ] && cid=$(sed -n 's|.*/docker/\([0-9a-f]\{12,\}\).*|\1|p' "/proc/$pid/cgroup" 2>/dev/null | head -1)
        [ -n "$cid" ] && { printf '%s\n' "$cid"; return 0; }
    done
    return 1
}

# 删除前端容器，删掉后必须核验真的不在了。
# 返回 0 = 已无该容器（或本机没有 docker，属非容器部署）；
# 返回 1 = 容器仍存在 / docker 无权限 —— 调用方必须显式失败，不得再打印“已停止”。
remove_frontend_container() {
    local port="${1:-$FRONTEND_PORT}"
    command -v docker >/dev/null 2>&1 || return 0
    if ! docker ps -q >/dev/null 2>&1; then
        echo "[WARN] docker 不可用或无权限（当前用户不在 docker 组？），无法停止前端容器 $FRONTEND_DOCKER_CONTAINER" >&2
        return 1
    fi
    local targets="" name found_id
    if docker container inspect "$FRONTEND_DOCKER_CONTAINER" >/dev/null 2>&1; then
        targets="$FRONTEND_DOCKER_CONTAINER"
    fi
    found_id=$(find_container_by_listening_port "$port") || true
    if [ -n "$found_id" ]; then
        name=$(docker inspect -f '{{.Name}}' "$found_id" 2>/dev/null | sed 's|^/||')
        if [ -z "$targets" ]; then
            echo "[WARN] 端口 $port 由容器 $name 监听，与 FRONTEND_DOCKER_CONTAINER=$FRONTEND_DOCKER_CONTAINER 不一致；按实际容器收口（想固定就改 .env 的 FRONTEND_DOCKER_CONTAINER）" >&2
            targets="$name"
        elif [ -n "$name" ] && [ "$name" != "$targets" ]; then
            targets="$targets $name"
        fi
    fi
    [ -z "$targets" ] && return 0
    local t
    for t in $targets; do
        docker rm -f "$t" >/dev/null 2>&1 || true
        if docker container inspect "$t" >/dev/null 2>&1; then
            echo "[WARN] 容器 $t 删除失败（仍存在）" >&2
            return 1
        fi
        echo "[INFO] 已删除前端容器 $t" >&2
    done
    return 0
}

# 直接执行时打印端口（其它键可用 --env 一并打印，供脚本/测试核对口径）
if [ "${BASH_SOURCE[0]:-}" = "$0" ]; then
    if [ "${1:-}" = "--env" ]; then
        printf 'FRONTEND_PORT=%s\nFRONTEND_MODE=%s\nFRONTEND_HOST=%s\nFRONTEND_STATIC_SERVER=%s\nFRONTEND_DOCKER_CONTAINER=%s\nFRONTEND_DOCKER_IMAGE=%s\nFRONTEND_DIST_SOURCE=%s\nFRONTEND_DIST_BUNDLES_DIR=%s\nFRONTEND_DIST_BUNDLE=%s\n' \
            "$FRONTEND_PORT" "$FRONTEND_MODE" "$FRONTEND_HOST" "$FRONTEND_STATIC_SERVER" \
            "$FRONTEND_DOCKER_CONTAINER" "$FRONTEND_DOCKER_IMAGE" \
            "$FRONTEND_DIST_SOURCE" "$FRONTEND_DIST_BUNDLES_DIR" "$FRONTEND_DIST_BUNDLE"
    else
        echo "$FRONTEND_PORT"
    fi
fi
