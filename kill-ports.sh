#!/bin/bash
# ═══════════════════════════════════════════════════════════════
# kill-ports.sh — 清理本项目服务占用的端口
#
# 用法:
#   ./kill-ports.sh              杀掉全部项目端口占用 (交互确认)
#   ./kill-ports.sh -y           跳过确认直接杀
#   ./kill-ports.sh --status     仅查看端口占用, 不杀
#   ./kill-ports.sh 8000 3000     只杀指定端口
# ═══════════════════════════════════════════════════════════════

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PID_DIR="$SCRIPT_DIR/pids"
# 前端端口唯一口径（读根 .env 的 FRONTEND_PORT）
# shellcheck source=backend/scripts/frontend_port.sh
source "$SCRIPT_DIR/backend/scripts/frontend_port.sh"

GREEN='\033[0;32m'; RED='\033[0;31m'; YELLOW='\033[1;33m'; NC='\033[0m'
log_info()  { echo -e "${GREEN}[INFO]${NC}  $1"; }
log_warn()  { echo -e "${YELLOW}[WARN]${NC}  $1"; }
log_error() { echo -e "${RED}[ERROR]${NC} $1"; }

# 端口 → 服务名: Python 服务读 services.conf（唯一权威清单），前端端口读根 .env
# （见 backend/scripts/frontend_port.sh），两边都不在本脚本里写死具体数字
# （旧 8001-8007/8012 多端口与 dataengine/8082 已退役，监听口收敛为单一 web:8000）
declare -A PORT_SERVICE=(
    ["$FRONTEND_PORT"]="frontend"
)
if [ -f "$SCRIPT_DIR/backend/scripts/services.conf" ]; then
    while IFS=: read -r _name _module _port; do
        PORT_SERVICE[$_port]="$_name"
    done < <(grep -vE '^\s*(#|$)' "$SCRIPT_DIR/backend/scripts/services.conf")
else
    log_error "缺少 services.conf，仅处理特殊端口"
fi

STATUS_ONLY=0
AUTO_YES=0
TARGET_PORTS=()

for arg in "$@"; do
    case "$arg" in
        --status) STATUS_ONLY=1 ;;
        -y|--yes) AUTO_YES=1 ;;
        -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
        [0-9]*)
            [ -z "${PORT_SERVICE[$arg]}" ] && log_warn "端口 $arg 不在项目清单中, 仍按用户指定处理"
            TARGET_PORTS+=("$arg") ;;
        *) log_error "未知参数: $arg (见 --help)"; exit 1 ;;
    esac
done
# 未指定端口时默认全部项目端口
[ ${#TARGET_PORTS[@]} -eq 0 ] && TARGET_PORTS=("${!PORT_SERVICE[@]}")

# 按端口号排序, 输出稳定
IFS=$'\n' TARGET_PORTS=($(sort -n <<<"${TARGET_PORTS[*]}")); unset IFS

# 查询监听某端口的 PID (优先 ss, 兜底 lsof)
pids_on_port() {
    local port="$1" pids=""
    pids=$(ss -ltnp 2>/dev/null | grep -E ":${port} " | grep -oE 'pid=[0-9]+' | cut -d= -f2 | sort -u)
    if [ -z "$pids" ] && command -v lsof >/dev/null 2>&1; then
        pids=$(lsof -i :"${port}" -sTCP:LISTEN -t 2>/dev/null | sort -u)
    fi
    echo "$pids"
}

# celery 组无端口, 只能按 cmdline 查找. kill-ports 的语义是"清理本项目服务", 若漏掉 celery:
# API 服务全停后 celery 幸存继续刷日志(造成"celery 日志在跑但 API 全 pending"的误关联),
# 且下次启动叠加成双 worker/双 beat 致定时任务双发.
celery_pids() {
    ps -eo pid,cmd | awk -v app="backend.modules.flow.tasks.celery_app" \
        '$2 != "awk" && index($0, "-m celery -A " app) > 0 {print $1}' | sort -u
}

# ── 收集占用 ──
FOUND=0
declare -A PORT_PIDS
for port in "${TARGET_PORTS[@]}"; do
    pids=$(pids_on_port "$port")
    [ -z "$pids" ] && continue
    FOUND=1
    PORT_PIDS[$port]="$pids"
    name="${PORT_SERVICE[$port]:-custom}"
    for pid in $pids; do
        cmd=$(tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null | cut -c1-80)
        echo "  :${port} (${name})  PID=${pid}  ${cmd}"
    done
done

# celery 组一并纳入清理范围
CELERY_PIDS=$(celery_pids)
if [ -n "$CELERY_PIDS" ]; then
    FOUND=1
    for pid in $CELERY_PIDS; do
        cmd=$(tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null | cut -c1-80)
        echo "  :-- (celery)  PID=${pid}  ${cmd}"
    done
fi

# 项目自管的 static/nginx master（FRONTEND_MODE=static）：端口上是 worker，
# 只杀 worker 会被 master 立即拉起（看着“杀了没死”）。只按本项目生成的配置锚定，
# 不碰系统 nginx。
FRONTEND_NGINX_CONF="$SCRIPT_DIR/runtime/nginx/frontend.conf"
FRONTEND_NGINX_PID="$SCRIPT_DIR/runtime/nginx/nginx.pid"
NGINX_MASTER=""
if [ -s "$FRONTEND_NGINX_PID" ]; then
    NGINX_MASTER=$(cat "$FRONTEND_NGINX_PID" 2>/dev/null)
fi
if [ -z "$NGINX_MASTER" ] && [ -f "$FRONTEND_NGINX_CONF" ]; then
    # 与 stop-all.sh 同口径：按完整 cmdline 前缀锚定（真实 ps 输出为
    # `nginx: master process nginx -c <conf> -p <dir>`），避免误杀系统 nginx。
    # 用 index() 而非 /正则/：配置路径含 `/`，会提前终止正则定界符。
    NGINX_MASTER=$(ps -eo pid,cmd | awk -v c="nginx: master process nginx -c $FRONTEND_NGINX_CONF" \
        'index($0, c) > 0 {print $1}' | head -1)
fi
if [ -n "$NGINX_MASTER" ] && kill -0 "$NGINX_MASTER" 2>/dev/null; then
    FOUND=1
    echo "  :-- (frontend-nginx master)  PID=${NGINX_MASTER}"
else
    NGINX_MASTER=""
fi

# 项目自管的 static/docker 容器（FRONTEND_STATIC_SERVER=docker）：
# 容器带 --restart 策略，杀容器主进程会被 docker 重新拉起，必须按容器收口。
# 名字由 frontend_port.sh 解析（与 start-all.sh 同源）；名字对不上时
# （手工 docker run / compose 起的 "<项目>-frontend-1"）按监听端口反查，不静默放过。
DOCKER_CONTAINER=""
if command -v docker >/dev/null 2>&1 && docker ps -q >/dev/null 2>&1; then
    if docker container inspect "$FRONTEND_DOCKER_CONTAINER" >/dev/null 2>&1; then
        DOCKER_CONTAINER="$FRONTEND_DOCKER_CONTAINER"
    else
        _cid=$(find_container_by_listening_port "$FRONTEND_PORT") || true
        if [ -n "$_cid" ]; then
            DOCKER_CONTAINER=$(docker inspect -f '{{.Name}}' "$_cid" 2>/dev/null | sed 's|^/||')
        fi
    fi
    if [ -n "$DOCKER_CONTAINER" ]; then
        FOUND=1
        echo "  :-- (frontend-docker)  container=${DOCKER_CONTAINER}  image=$(docker inspect -f '{{.Config.Image}}' "$DOCKER_CONTAINER" 2>/dev/null)"
    fi
fi

if [ $FOUND -eq 0 ]; then
    log_info "目标端口、celery 组与前端容器均空闲, 无需处理"
    exit 0
fi
[ $STATUS_ONLY -eq 1 ] && exit 0

# ── 确认 ──
if [ $AUTO_YES -eq 0 ]; then
    read -r -p "$(echo -e ${YELLOW}终止以上进程? [y/N]${NC} )" ans
    [[ "$ans" != "y" && "$ans" != "Y" ]] && { log_warn "已取消"; exit 0; }
fi

# ── 终止: 先 TERM 优雅退出, 超时再 KILL ──
SELF_PID=$$
# docker 容器先整体收口: 容器内 nginx 有自己的 master/worker，按端口杀 worker 只会被拉起；
# 删不掉必须显式失败（--restart 会把被杀的主进程拉回来，看着“杀了没死”）。
FAILED=0
if [ -n "$DOCKER_CONTAINER" ]; then
    if remove_frontend_container "$FRONTEND_PORT"; then
        DOCKER_CONTAINER=""
    else
        FAILED=1
    fi
fi
for port in "${!PORT_PIDS[@]}"; do
    name="${PORT_SERVICE[$port]:-custom}"
    for pid in ${PORT_PIDS[$port]}; do
        [ "$pid" = "$SELF_PID" ] && continue
        kill -TERM "$pid" 2>/dev/null
    done
done
for pid in $CELERY_PIDS; do
    [ "$pid" = "$SELF_PID" ] && continue
    kill -TERM "$pid" 2>/dev/null
done
# nginx master 必须先停：worker 被 TERM 后 master 会再拉起
if [ -n "$NGINX_MASTER" ]; then
    kill -TERM "$NGINX_MASTER" 2>/dev/null
fi
# 统一等待回退, 避免逐端口串行 sleep
for i in {1..8}; do
    LEFT=0
    for port in "${!PORT_PIDS[@]}"; do
        [ -n "$(pids_on_port "$port")" ] && LEFT=1 && break
    done
    [ -n "$CELERY_PIDS" ] && [ -n "$(celery_pids)" ] && LEFT=1
    [ -n "$NGINX_MASTER" ] && kill -0 "$NGINX_MASTER" 2>/dev/null && LEFT=1
    [ $LEFT -eq 0 ] && break
    sleep 1
done
for port in "${!PORT_PIDS[@]}"; do
    name="${PORT_SERVICE[$port]:-custom}"
    remain=$(pids_on_port "$port")
    if [ -n "$remain" ]; then
        log_warn "${name} (:${port}) 未响应 TERM, 强制终止: $remain"
        for pid in $remain; do kill -9 "$pid" 2>/dev/null; done
    else
        log_info "${name} (:${port}) 已释放"
    fi
    # 清理对应残留 pid 文件, 防止 start.sh 误判"已在运行"
    [ -n "$name" ] && rm -f "$PID_DIR/${name}.pid"
done

# celery 组收尾: 强杀残留 + 清 pid 文件(避免过期 pid 文件让 stop-all/start-all 误判)
if [ -n "$CELERY_PIDS" ]; then
    remain=$(celery_pids)
    if [ -n "$remain" ]; then
        log_warn "celery 未响应 TERM, 强制终止: $remain"
        for pid in $remain; do kill -9 "$pid" 2>/dev/null; done
    else
        log_info "celery 组已清理"
    fi
    rm -f "$PID_DIR/celery-worker.pid" "$PID_DIR/celery-beat.pid"
fi

# nginx master 收尾: 强杀残留 + 清 pid（否则下次启动会读到过期 pid）
if [ -n "$NGINX_MASTER" ]; then
    if kill -0 "$NGINX_MASTER" 2>/dev/null; then
        log_warn "frontend-nginx master 未响应 TERM, 强制终止: $NGINX_MASTER"
        kill -9 "$NGINX_MASTER" 2>/dev/null
    else
        log_info "frontend-nginx 已清理"
    fi
fi
rm -f "$FRONTEND_NGINX_PID"
# 容器收口后清 pid 登记（否则下次启会读到已死的 pid）
rm -f "$PID_DIR/frontend.pid"
if [ "$FAILED" = "1" ]; then
    log_warn "前端容器未能删除：docker ps 看实际容器名后重试，或把名字写进 .env 的 FRONTEND_DOCKER_CONTAINER"
    exit 1
fi
log_info "完成"
