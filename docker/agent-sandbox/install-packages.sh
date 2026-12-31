#!/usr/bin/env bash
# 给会话沙箱安装/更新 numpy、pandas、pyarrow、duckdb（含其运行依赖）— 一次执行，原生 site-packages 可用。
# ─────────────────────────────────────────────────────────────
# 为什么需要它：
#   会话沙箱（SessionToolSandbox）运行期断网 + 只读根 + worker 以 python -I 启动（忽略 user-site 与
#   PYTHONPATH），沙箱内 pip install 永远无效；为装几个包重建 Docker 镜像、重导整个 rootfs 又太慢。
#   本脚本在有网的宿主机直接把包按正确 Python ABI 装进沙箱真正读取的 site-packages：
#     - bwrap rootfs 模式：装进 <rootfs>/usr/local/lib/python3.x/site-packages（用 pip --target 按
#       rootfs 的 python3 版本 + manylinux ABI 下载 wheel，不在宿主跑 rootfs python，避免宿主 glibc 过旧）；
#     - bwrap host-python 模式：装进沙箱 PATH 解析到的宿主 python3 的 /usr 下系统 site-packages（python -I 的 sys.path 内）。
# 用法：
#   bash docker/agent-sandbox/install-packages.sh                         # auto：宿主 python3 + 已存在的 rootfs 都装
#   bash docker/agent-sandbox/install-packages.sh host                    # 只装宿主 python3（host-python 模式）
#   bash docker/agent-sandbox/install-packages.sh rootfs [rootfs目录]     # 只装 rootfs（默认 /opt/adh-python-runtime）
#   bash docker/agent-sandbox/install-packages.sh --dry-run [同上目标]    # 只打印将执行的 pip/冒烟命令，不改动环境
#   环境变量：PIP_INDEX_URL 覆盖 PyPI 镜像（默认清华源）；ADH_SANDBOX_BWRAP_ROOTFS 指定默认 rootfs 目录；
#             PIP_PYTHON 指定下载 wheel 用的宿主带 pip 的 python（默认优先仓库 venv/bin/python，再退 python3）。
# 幂等与边界：
#   - 版本唯一真源 = docker/agent-sandbox/requirements.txt 中 numpy/pandas/pyarrow/duckdb 四行 == 锁定值，
#     纯 Python 依赖（python-dateutil/pytz/tzdata/six）由 pip 按平台自动补齐；
#   - 只装 manylinux 二进制 wheel（--only-binary=:all:），不触发 gcc 源码编译；
#   - 统一 pip `--isolated --target <系统 site-packages>` 安装（忽略 pip.conf/环境变量里的 target、user 配置），
#     绝不落入 ~/.local 用户目录——user-site 会被 python -I 忽略，且 bwrap host-python 只挂 /usr、/etc 不挂 /root /home；
#   - 装完先在宿主核验四个包的 __init__.py 已落到目标目录，再用生产同隔离参数的 `python -I` 冒烟；任何一步失败立即非零退出；
#     目录不可写时明确报错提示用 sudo 运行（pip 默认不会报这个错，而会偷偷退到 ~/.local 造成假成功）；
#   - 每次工具调用都会新建 bwrap 进程重新 exec python，装完下一次沙箱调用即生效，无需重启 web。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
REQ_FILE="$ROOT/docker/agent-sandbox/requirements.txt"
INDEX_URL="${PIP_INDEX_URL:-https://pypi.tuna.tsinghua.edu.cn/simple}"

TARGET="auto"
ROOTFS_DIR="${ADH_SANDBOX_BWRAP_ROOTFS:-/opt/adh-python-runtime}"
DRY_RUN=0

for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    auto|host|rootfs) TARGET="$arg" ;;
    --help|-h) sed -n '1,26p' "$0"; exit 0 ;;
    *) ROOTFS_DIR="$arg" ;;
  esac
done

PKGS=()
while IFS= read -r raw; do
  line="${raw%%#*}"
  line="${line#"${line%%[![:space:]]*}"}"
  line="${line%"${line##*[![:space:]]}"}"
  case "$line" in
    numpy==*|pandas==*|pyarrow==*|duckdb==*) PKGS+=("$line") ;;
  esac
done < "$REQ_FILE"
if [ "${#PKGS[@]}" -ne 4 ]; then
  echo "[install] 错误：$REQ_FILE 未找到全部 4 个锁定版本（numpy/pandas/pyarrow/duckdb）: ${PKGS[*]:-空}" >&2
  exit 1
fi

ARCH="$(uname -m)"
PLATS=()
case "$ARCH" in
  x86_64)  PLATS=(--platform manylinux2014_x86_64 --platform manylinux_2_17_x86_64 --platform manylinux_2_28_x86_64) ;;
  aarch64) PLATS=(--platform manylinux2014_aarch64 --platform manylinux_2_17_aarch64 --platform manylinux_2_28_aarch64) ;;
  *) echo "[install] 错误：暂不支持的 CPU 架构 $ARCH" >&2; exit 1 ;;
esac

PIP_PY="${PIP_PYTHON:-}"
if [ -z "$PIP_PY" ]; then
  if [ -x "$ROOT/venv/bin/python" ] && "$ROOT/venv/bin/python" -I -m pip --version >/dev/null 2>&1; then
    PIP_PY="$ROOT/venv/bin/python"
  else
    PIP_PY="python3"
  fi
fi

print_cmd() {
  printf '[install] %s' "$1"; shift
  for a in "$@"; do printf ' %q' "$a"; done
  printf '\n'
}

check_site_writable() {
  local site_dir="$1"
  if [ ! -d "$site_dir" ] || [ ! -w "$site_dir" ]; then
    echo "[install] 错误：当前用户 ($(id -un)) 对目标 site-packages 无写权限: $site_dir" >&2
    echo "[install] 请用 root 权限执行（如 sudo bash docker/agent-sandbox/install-packages.sh ...）；pip 在不可写时默认退到 ~/.local，沙箱内看不见。" >&2
    exit 1
  fi
}

verify_installed() {
  local site_dir="$1"
  local missing=0
  for pkg in numpy pandas pyarrow duckdb; do
    if [ ! -f "$site_dir/$pkg/__init__.py" ]; then
      echo "[install] 错误：pip 已返回成功，但目标目录缺 $site_dir/$pkg/__init__.py（包未落盘到预期目录）" >&2
      missing=1
    fi
  done
  if [ "$missing" -ne 0 ]; then
    echo "[install] 请检查上方 pip 输出中的实际安装路径（Defaulting to user/Target directory/WARNING），已中止未跑冒烟。" >&2
    exit 1
  fi
}

SMOKE_CODE='import sys, numpy, pandas, pyarrow, duckdb; print("[install] 冒烟通过", sys.executable, "numpy=" + numpy.__version__, "pandas=" + pandas.__version__, "pyarrow=" + pyarrow.__version__, "duckdb=" + duckdb.__version__)'

install_rootfs() {
  local rootfs="$1"
  if [ "$DRY_RUN" -eq 0 ] && [ ! -d "$rootfs" ]; then
    echo "[install] 错误：rootfs 目录不存在: $rootfs（如需 host-python 用参数 host；如需 rootfs 请先跑 export-rootfs.sh）" >&2
    exit 1
  fi
  shopt -s nullglob
  local site_candidates=("$rootfs"/usr/local/lib/python3.*/site-packages)
  shopt -u nullglob
  local site_dir="${site_candidates[0]:-$rootfs/usr/local/lib/python3.11/site-packages}"
  if [ "$DRY_RUN" -eq 0 ] && [ "${#site_candidates[@]}" -ne 1 ]; then
    echo "[install] 错误：rootfs 未找到唯一 python3.x site-packages（$rootfs/usr/local/lib/python3.*/site-packages 匹配 ${#site_candidates[@]} 个）" >&2
    exit 1
  fi
  local pydir pyver abi
  pydir="$(basename "$(dirname "$site_dir")")"
  pyver="${pydir#python}"
  abi="cp${pyver/./}"

  local cmd=("$PIP_PY" -I -m pip --isolated install --upgrade --target "$site_dir" --only-binary=:all: --no-compile
             --implementation cp --python-version "$pyver" --abi "$abi" "${PLATS[@]}"
             -i "$INDEX_URL" --timeout 120 --retries 5 "${PKGS[@]}")
  local smoke=(bwrap --unshare-net --unshare-pid --unshare-ipc --unshare-uts --unshare-cgroup
               --die-with-parent --new-session --ro-bind "$rootfs" / --proc /proc --dev /dev --tmpfs /tmp
               --chdir /tmp "/usr/local/bin/$pydir" -I -c "$SMOKE_CODE")

  echo "[install] 目标 rootfs: $rootfs (python=$pyver, abi=$abi, site=$site_dir)"
  print_cmd "pip" "${cmd[@]}"
  print_cmd "smoke" "${smoke[@]}"
  if [ "$DRY_RUN" -eq 1 ]; then return 0; fi

  check_site_writable "$site_dir"
  "$PIP_PY" -I -m pip --version >/dev/null 2>&1 || { echo "[install] 错误：$PIP_PY 无 pip 模块，请用 PIP_PYTHON 指定带 pip 的 python" >&2; exit 1; }
  command -v bwrap >/dev/null 2>&1 || { echo "[install] 错误：宿主机缺少 bwrap，无法做断网沙箱冒烟" >&2; exit 1; }
  "${cmd[@]}"
  verify_installed "$site_dir"
  "${smoke[@]}"
}

install_host() {
  local host_py
  host_py="$(PATH="/usr/local/bin:/usr/bin:/bin" command -v python3 || true)"
  [ -z "$host_py" ] && host_py="/usr/bin/python3"
  if [ "$DRY_RUN" -eq 0 ] && [ ! -x "$host_py" ]; then
    echo "[install] 错误：宿主未找到可执行 python3: $host_py" >&2
    exit 1
  fi

  # 只选 $host_py 在 python -I 的 sys.path 中、且位于 /usr/ 下的系统 site 目录
  # （bwrap host-python 只挂宿主 /usr 与 /etc；装到 ~/.local 或非 /usr 前缀沙箱内一律看不见）
  local site_dir pyver abi
  if ! site_dir="$("$host_py" -I -c '
import site, sys, sysconfig
cands = list(site.getsitepackages()) + [sysconfig.get_path("purelib")]
for p in cands:
    if p and p in sys.path and p.startswith("/usr/"):
        print(p)
        break
else:
    raise SystemExit(1)
')"; then
    echo "[install] 错误：无法为 $host_py 找到位于 /usr/ 且在 python -I sys.path 内的系统 site-packages；建议改用 rootfs 目标安装" >&2
    exit 1
  fi
  read -r pyver abi < <("$host_py" -I -c 'import sys; v=sys.version_info; print(f"{v.major}.{v.minor}", f"cp{v.major}{v.minor}")')

  local cmd=("$PIP_PY" -I -m pip --isolated install --upgrade --target "$site_dir" --only-binary=:all: --no-compile
             --implementation cp --python-version "$pyver" --abi "$abi" "${PLATS[@]}"
             -i "$INDEX_URL" --timeout 120 --retries 5 "${PKGS[@]}")
  local smoke=("$host_py" -I -c "$SMOKE_CODE")

  echo "[install] 目标宿主 python3: $host_py (python=$pyver, abi=$abi, site=$site_dir)"
  print_cmd "pip" "${cmd[@]}"
  print_cmd "smoke" "${smoke[@]}"
  if [ "$DRY_RUN" -eq 1 ]; then return 0; fi

  check_site_writable "$site_dir"
  "$PIP_PY" -I -m pip --version >/dev/null 2>&1 || { echo "[install] 错误：$PIP_PY 无 pip 模块，请用 PIP_PYTHON 指定带 pip 的 python（或用 rootfs 目标）" >&2; exit 1; }
  "${cmd[@]}"
  verify_installed "$site_dir"
  "${smoke[@]}"
}

case "$TARGET" in
  host)
    install_host
    ;;
  rootfs)
    install_rootfs "$ROOTFS_DIR"
    ;;
  auto)
    install_host
    if [ -d "$ROOTFS_DIR" ]; then
      install_rootfs "$ROOTFS_DIR"
    else
      echo "[install] 提示：rootfs 目录 $ROOTFS_DIR 不存在，已跳过 rootfs 安装（宿主 python3 已安装；若默认沙箱为 rootfs 模式，请先 export-rootfs.sh 后重跑本脚本）"
    fi
    ;;
esac
