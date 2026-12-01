#!/bin/bash
# ═══════════════════════════════════════════════════════════════
# AI-DataHub 数据中台 — 全量停止脚本（非容器化）
# 用法: ./stop-all.sh [服务名]
#   ./stop-all.sh          # 停止所有服务
#   ./stop-all.sh authservice   # 只停止指定服务
# ═══════════════════════════════════════════════════════════════

PROJECT_ROOT="$(cd "$(dirname "$0")" && pwd)"
PID_DIR="$PROJECT_ROOT/pids"
# 前端端口唯一口径（读根 .env 的 FRONTEND_PORT）：不得在本脚本再写死 3000
# shellcheck source=backend/scripts/frontend_port.sh
source "$PROJECT_ROOT/backend/scripts/frontend_port.sh"

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m'

log_info()  { echo -e "${GREEN}[INFO]${NC}  $1"; }
log_warn()  { echo -e "${YELLOW}[WARN]${NC}  $1"; }

SERVICES=(
    "web"          # web 入口（单进程承载全部模块，监听口取 services.conf，Phase 4；dataengine 已退役）
    "celery-beat"    # 先停调度派发，再停 worker
    "dashboard-refresh-worker"
    "celery-worker"
    "frontend"
)

# 前端 static/nginx 形态（FRONTEND_MODE=static）的收尾：
# nginx master 不在“监听端口的进程”里（端口上是 worker），只按端口杀会杀到 worker，
# master 会立即重新拉起（表现为“停不掉”）。只按本项目生成的配置锚定，不碰系统 nginx。
cleanup_frontend_nginx() {
    local conf="$PROJECT_ROOT/runtime/nginx/frontend.conf"
    local pidf="$PROJECT_ROOT/runtime/nginx/nginx.pid"
    local master=""
    [ -s "$pidf" ] && master=$(cat "$pidf" 2>/dev/null)
    if [ -n "$master" ] && kill -0 "$master" 2>/dev/null; then
        kill "$master" 2>/dev/null
    fi
    pkill -f "nginx: master process nginx -c ${conf}" 2>/dev/null
    rm -f "$pidf"
    return 0
}

# frontend static/docker 形态（FRONTEND_STATIC_SERVER=docker）的收口：
# 容器用 --restart 启的，只 kill 主进程会被 docker 重新拉起；按名字 rm -f 一步到位。
# 容器名与镜像由 frontend_port.sh 解析，与本文件不另写一份名字；
# 名字对不上时由 remove_frontend_container 按监听端口反查（不静默跳过）。
cleanup_frontend_docker() {
    remove_frontend_container "$FRONTEND_PORT"
}

stop_service() {
    local name="$1"
    local pid_file="$PID_DIR/${name}.pid"
    local pid=""
    local docker_failed=0

    # frontend 非 dev 形态时，master 得按配置/容器名锚定（端口上拿到的是 worker）
    if [ "$name" = "frontend" ]; then
        cleanup_frontend_nginx
        cleanup_frontend_docker || docker_failed=1
    fi

    # 尝试从 PID 文件获取
    if [ -f "$pid_file" ]; then
        pid=$(cat "$pid_file")
        if ! kill -0 "$pid" 2>/dev/null; then
            pid=""
            rm -f "$pid_file"
        fi
    fi

    # PID 文件不存在时，尝试通过端口查找（含脚本外手工拉起的进程，停完下次由脚本重新纳管）
    if [ -z "$pid" ]; then
        local port=""
        case "$name" in
            celery-worker|celery-beat|dashboard-refresh-worker)
                # celery 无端口，按 cmdline + 队列兜底查找，避免把另一类 worker 一并停止。
                local kw="worker" queue="-Q scheduled,default"
                [ "$name" = "celery-beat" ] && { kw="beat"; queue=" beat"; }
                [ "$name" = "dashboard-refresh-worker" ] && queue="-Q dashboard_refresh"
                pid=$(ps -eo pid,cmd | awk -v app="backend.modules.flow.tasks.celery_app" \
                    -v kw=" $kw" -v queue="$queue" \
                    '$2 != "awk" && index($0, "-m celery -A " app) > 0 && index($0, kw) > 0 && index($0, queue) > 0 {print $1}' \
                    | sort -n | head -1)
                ;;
            frontend)   port="$FRONTEND_PORT" ;;
            backend)    port=$(grep -vE '^\s*(#|$)' "$PROJECT_ROOT/backend/scripts/services.conf" 2>/dev/null | head -1 | cut -d: -f3) ;;
            web)        port=$(grep -vE '^\s*(#|$)' "$PROJECT_ROOT/backend/scripts/services.conf" 2>/dev/null | head -1 | cut -d: -f3) ;;
            *)
                port=$(grep -E "^${name}:" "$PROJECT_ROOT/backend/scripts/services.conf" 2>/dev/null | head -1 | cut -d: -f3)
                ;;
        esac
        if [ -n "$port" ]; then
            pid=$(lsof -i :"$port" -sTCP:LISTEN -t 2>/dev/null | head -1)
        fi
    fi

    if [ -z "$pid" ]; then
        if [ "$docker_failed" = "1" ]; then
            echo -e "  ${YELLOW}${name} 容器未能删除，未真正停止${NC}"
            return 1
        fi
        # frontend 的容器已被收口删除时，原来登记的 PID 也不再存在；端口无监听就是已停掉
        if [ "$name" = "frontend" ] && ! lsof -i :"$FRONTEND_PORT" -sTCP:LISTEN -t >/dev/null 2>&1; then
            log_info "${name} 已停止（前端容器已收口，端口 ${FRONTEND_PORT} 无监听）"
            return 0
        fi
        log_warn "${name} 未在运行"
        return 0
    fi

    echo -e "  停止 ${name} (PID: $pid)..."
    kill "$pid" 2>/dev/null

    # 等待退出（最多10秒）
    for i in {1..10}; do
        if ! kill -0 "$pid" 2>/dev/null; then break; fi
        sleep 1
    done

    # 杀掉子进程
    pkill -P "$pid" 2>/dev/null

    # 强制终止
    if kill -0 "$pid" 2>/dev/null; then
        echo -e "  ${YELLOW}强制终止 ${name}...${NC}"
        kill -9 "$pid" 2>/dev/null
    fi

    rm -f "$pid_file"

    # 终止后核验：容器带 --restart，被 kill 的主进程会被 docker 重新拉起——
    # 只看 kill 是否成功，就会把“停不掉”误报成“已停止”。
    if [ "$name" = "frontend" ]; then
        if [ "$docker_failed" = "1" ]; then
            echo -e "  ${YELLOW}前端容器未能删除，frontend 未真正停止（见上方告警）${NC}"
            return 1
        fi
        if lsof -i :"$FRONTEND_PORT" -sTCP:LISTEN -t >/dev/null 2>&1; then
            local owner_cid=""
            owner_cid=$(find_container_by_listening_port "$FRONTEND_PORT") || true
            if [ -n "$owner_cid" ]; then
                echo -e "  ${YELLOW}端口 ${FRONTEND_PORT} 仍由容器 $(docker inspect -f '{{.Name}}' "$owner_cid" 2>/dev/null | sed 's|^/||') 监听，frontend 未真正停止${NC}"
            else
                echo -e "  ${YELLOW}端口 ${FRONTEND_PORT} 仍被监听，frontend 未真正停止${NC}"
            fi
            return 1
        fi
    fi
    echo -e "  ${GREEN}${name} 已停止${NC}"
}

# ═══════════════════════════════════════════════════════════════
# 主逻辑
# ═══════════════════════════════════════════════════════════════

case "${1:-all}" in
    all)
        echo -e "${BLUE}═══════════════════════════════════════════════════════════${NC}"
        echo -e "${BLUE}  AI-DataHub 数据中台 — 停止所有服务${NC}"
        echo -e "${BLUE}═══════════════════════════════════════════════════════════${NC}"
        echo ""

        for name in "${SERVICES[@]}"; do
            stop_service "$name" || stop_failed=1
        done

        # 兜底：开发单端口模式（start-service.sh / start-all.sh <name>）遗留的分服务进程
        if [ -f "$PROJECT_ROOT/backend/scripts/services.conf" ]; then
            while IFS=':' read -r name _module _port; do
                [ -f "$PID_DIR/${name}.pid" ] && { stop_service "$name" || stop_failed=1; }
            done < <(grep -vE '^\s*(#|$)' "$PROJECT_ROOT/backend/scripts/services.conf")
        fi

        echo ""
        if [ "${stop_failed:-0}" = "0" ]; then
            log_info "所有服务已停止"
        else
            log_warn "部分服务未能停止（见上方告警）：不要当成已停止，按提示处理后重跑"
            exit 1
        fi
        ;;
    *)
        # celery 别名 → 一次停 worker + beat
        targets=("$1")
        [ "$1" = "celery" ] && targets=("celery-beat" "dashboard-refresh-worker" "celery-worker")
        # 可停对象：常驻进程 + services.conf 分服务名（开发单端口模式）
        known_names=("${SERVICES[@]}")
        if [ -f "$PROJECT_ROOT/backend/scripts/services.conf" ]; then
            while IFS=':' read -r name _module _port; do
                known_names+=("$name")
            done < <(grep -vE '^\s*(#|$)' "$PROJECT_ROOT/backend/scripts/services.conf")
        fi
        found=false
        for name in "${targets[@]}"; do
            for known in "${known_names[@]}"; do
                if [ "$name" = "$known" ]; then
                    stop_service "$name" || stop_failed=1
                    found=true
                    break
                fi
            done
        done
        if [ "$found" = false ]; then
            echo -e "${RED}未知服务: $1${NC}"
            echo "可用服务: ${known_names[*]} celery"
            exit 1
        fi
        if [ "${stop_failed:-0}" != "0" ]; then
            log_warn "$1 未能真正停止（见上方告警）"
            exit 1
        fi
        ;;
esac
