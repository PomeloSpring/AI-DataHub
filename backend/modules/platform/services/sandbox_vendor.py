"""会话沙箱内置 Python 包（DuckDB）自动解包与 bwrap 只读挂载参数。

为什么内置：
- 沙箱运行期断网 + 只读根 + worker 以 `python -I` 启动，沙箱内 pip 不可能生效；
- 目标服务器不应再手工 pip / 跑同步脚本 / 重导 rootfs：仓库 vendor/ 自带官方 wheel（含 SHA256SUMS），
  后端构造 bwrap 命令时自动解到项目 runtime/sandbox_vendor/（有网无关、零 pip），
  以只读 bind 挂到沙箱私有 tmpfs /tmp/adh-vendor-pylibs，由 sandbox_worker 给 bash 注入 PYTHONPATH。
"""
from __future__ import annotations

import hashlib
import logging
import os
import platform
import shutil
import subprocess
import tempfile
import threading
import zipfile
from pathlib import Path

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[4]
VENDOR_SITE_DST = "/tmp/adh-vendor-pylibs"
SANDBOX_PATH_ENV = "/usr/local/bin:/usr/bin:/bin"

_LOCK = threading.Lock()
_SITE_CACHE: dict[tuple[str, str, str], Path] = {}
_HOST_ABI_CACHE: str | None = None
_WARNED: set[str] = set()


def _arch() -> str:
    m = platform.machine().lower()
    return {"amd64": "x86_64", "arm64": "aarch64"}.get(m, m)


def _warn_once(key: str, msg: str, *args) -> None:
    if key not in _WARNED:
        _WARNED.add(key)
        logger.warning(msg, *args)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _expected_sha256(abi_dir: Path, whl_name: str) -> str | None:
    manifest = abi_dir / "SHA256SUMS"
    if not manifest.is_file():
        return None
    for raw in manifest.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line:
            continue
        digest, name = line.split(None, 1)
        name = name.strip().lstrip("*")
        if name == whl_name:
            return digest.lower()
    return None


def vendor_site_for_abi(abi: str, *, vendor_root: Path | None = None,
                        cache_root: Path | None = None) -> Path | None:
    """返回仓库内置 wheel 解包后的目录（含 duckdb/ 等顶层包），未内置该 ABI/架构时返回 None。

    缓存目录为 <cache_root>/<abi>，以 .vendor_sha256 标记对应 wheel 内容哈希；
    版本/哈希变化时原子换目录，运行中沙箱已挂载的旧 inode 不受影响。
    """
    arch = _arch()
    vendor_root = vendor_root or (ROOT / "docker" / "agent-sandbox" / "vendor" / f"linux_{arch}")
    cache_root = cache_root or (ROOT / "runtime" / "sandbox_vendor" / f"linux_{arch}")
    abi_dir = Path(vendor_root) / abi
    wheels = sorted(abi_dir.glob("duckdb-*.whl")) if abi_dir.is_dir() else []
    if not wheels:
        return None
    if len(wheels) != 1:
        raise RuntimeError(f"内置目录存在多个 duckdb wheel，无法确定唯一来源: {abi_dir}")

    cache_key = (arch, abi, str(abi_dir.resolve()))
    cached = _SITE_CACHE.get(cache_key)
    cache_dir = Path(cache_root) / abi

    with _LOCK:
        # 进程内同 wheel 只解一次；若磁盘缓存仍在直接复用（stat 校验）
        expected = _expected_sha256(abi_dir, wheels[0].name)
        if not expected:
            raise RuntimeError(f"内置 wheel 缺少 SHA256SUMS 登记: {wheels[0]}")

        def ready() -> bool:
            marker = cache_dir / ".vendor_sha256"
            return (cache_dir / "duckdb").is_dir() and marker.is_file() \
                and marker.read_text(encoding="utf-8").strip() == expected

        if cached is not None and cached == cache_dir and ready():
            return cache_dir
        if ready():
            _SITE_CACHE[cache_key] = cache_dir
            return cache_dir

        whl = wheels[0]
        actual = _sha256(whl)
        if actual != expected:
            raise RuntimeError(f"内置 wheel SHA256 校验失败（拒绝解包）: {whl.name}")

        cache_dir.parent.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=f".{abi}-stage-", dir=cache_dir.parent))
        try:
            with zipfile.ZipFile(whl) as zf:
                for member in zf.namelist():
                    mp = Path(member)
                    if mp.is_absolute() or ".." in mp.parts:
                        raise RuntimeError(f"wheel 内存在越界路径: {member}")
                zf.extractall(staging)
            for root_dir, dirs, files in os.walk(staging):
                os.chmod(root_dir, 0o755)
                for fn in files:
                    os.chmod(Path(root_dir) / fn, 0o644)
            (staging / ".vendor_sha256").write_text(actual, encoding="utf-8")

            old_dir = None
            if cache_dir.exists():
                old_dir = cache_dir.parent / f".{abi}-old-{os.getpid()}"
                if old_dir.exists():
                    shutil.rmtree(old_dir)
                os.rename(cache_dir, old_dir)
            try:
                os.rename(staging, cache_dir)
            except Exception:
                if old_dir is not None and old_dir.exists() and not cache_dir.exists():
                    os.rename(old_dir, cache_dir)
                raise
            if old_dir is not None:
                shutil.rmtree(old_dir, ignore_errors=True)
        finally:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)

        _SITE_CACHE[cache_key] = cache_dir
        return cache_dir


def _host_python_abi() -> str | None:
    """host-python 模式下 bash 的 python3（按沙箱 PATH 解析）对应的 ABI 标签，如 cp312。"""
    global _HOST_ABI_CACHE
    if _HOST_ABI_CACHE is not None:
        return _HOST_ABI_CACHE or None
    py_bin = shutil.which("python3", path=SANDBOX_PATH_ENV) or "/usr/bin/python3"
    try:
        out = subprocess.check_output(
            [py_bin, "-I", "-c", "import sys; print(f'cp{sys.version_info.major}{sys.version_info.minor}')"],
            text=True, timeout=10, stderr=subprocess.DEVNULL,
        ).strip()
    except Exception as exc:
        _warn_once("host_abi_probe_fail", "[sandbox-vendor] 探测宿主 python3 ABI 失败，跳过内置 duckdb 挂载: %s", exc)
        _HOST_ABI_CACHE = ""
        return None
    _HOST_ABI_CACHE = out
    return out or None


def bwrap_vendor_args(mode: str) -> list[str]:
    """bwrap 只读挂载内置包目录的参数；未覆盖的架构/宿主 Python ABI 显式记 warning 后不挂载。

    说明：只读 rootfs 上 bwrap 不能新建挂载点，但 --tmpfs /tmp 可写，故挂载点放 /tmp 下，
    且必须排在 `--tmpfs /tmp` 之后（bwrap 按 argv 顺序挂载）。
    """
    abi = "cp311" if mode == "rootfs" else _host_python_abi()
    site = vendor_site_for_abi(abi) if abi else None
    if site is None:
        _warn_once(
            f"no_vendor:{mode}:{abi}:{_arch()}",
            "[sandbox-vendor] %s 模式无匹配的内置 duckdb（abi=%s, arch=%s），本次不挂载；"
            "沙箱内 import duckdb 将报 ModuleNotFoundError（host-python 可改用 rootfs 模式）",
            mode, abi, _arch(),
        )
        return []
    return ["--ro-bind", str(site), VENDOR_SITE_DST]
