"""沙箱内置 DuckDB 免手工安装（自动解包 + bwrap 自动挂载）契约测试。"""
import json
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
VENDOR_BASE = ROOT / "docker" / "agent-sandbox" / "vendor" / "linux_x86_64"

# 已与 PyPI 官方 JSON digests 核对过的固定摘要（测试离线，不访问外网）
OFFICIAL_SHA256 = {
    "cp310": "9e3f5cd604e7c39527e6060f430769b72234345baaa0987f9500988b2814f5e4",
    "cp311": "9d0767ada9f06faa5afcf63eb7ba1befaccfbcfdac5ff86f0168c673dd1f47aa",
    "cp312": "4ebf5f60ddbd65c13e77cddb85fe4af671d31b851f125a4d002a313696af43f1",
}


def _vendor_dir(abi: str) -> Path:
    return VENDOR_BASE / abi


def test_vendor_wheels_for_all_abis_present_and_not_ignored():
    for abi in ("cp310", "cp311", "cp312"):
        d = _vendor_dir(abi)
        wheels = list(d.glob("duckdb-*.whl"))
        assert len(wheels) == 1, f"{abi} 应有唯一 duckdb wheel: {wheels}"
        proc = subprocess.run(["git", "check-ignore", "-q", str(wheels[0])], cwd=ROOT)
        assert proc.returncode == 1, f"内置 wheel 被 .gitignore 忽略，clone 后缺失: {wheels[0]}"


def test_vendor_wheels_checksum_and_abi_tags():
    import hashlib
    for abi in ("cp310", "cp311", "cp312"):
        wheel = next(_vendor_dir(abi).glob("*.whl"))
        digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
        assert digest == OFFICIAL_SHA256[abi]
        manifest = (_vendor_dir(abi) / "SHA256SUMS").read_text().strip().split()[0]
        assert manifest == digest
        with zipfile.ZipFile(wheel) as zf:
            names = zf.namelist()
            meta_name = [n for n in names if n.endswith(".dist-info/WHEEL")][0]
            assert f"Tag: {abi}-{abi}-" in zf.read(meta_name).decode()
            assert "duckdb/__init__.py" in names


def test_vendor_site_auto_unpack_idempotent_and_swap(tmp_path):
    from backend.modules.platform.services import sandbox_vendor

    cache_root = tmp_path / "cache"
    site = sandbox_vendor.vendor_site_for_abi("cp312", cache_root=cache_root)
    assert site is not None and (site / "duckdb" / "__init__.py").is_file()
    marker_mtime = (site / ".vendor_sha256").stat().st_mtime_ns

    # 二次调用直接命中缓存，不重解、不改 marker
    again = sandbox_vendor.vendor_site_for_abi("cp312", cache_root=cache_root)
    assert again == site
    assert (site / ".vendor_sha256").stat().st_mtime_ns == marker_mtime
    assert not list(cache_root.glob(".*-stage-*")), "不得残留解包暂存目录"

    # 未内置的 ABI 明确返回 None（调用方记 warning）
    assert sandbox_vendor.vendor_site_for_abi("cp399", cache_root=cache_root) is None


def test_vendor_site_tampered_wheel_rejected_before_unpack(tmp_path):
    from backend.modules.platform.services import sandbox_vendor

    fake_vendor = tmp_path / "vendor"
    abi_dir = fake_vendor / "cp311"
    abi_dir.mkdir(parents=True)
    real_whl = next(_vendor_dir("cp311").glob("*.whl"))
    shutil.copy2(real_whl, abi_dir / real_whl.name)
    (abi_dir / "SHA256SUMS").write_text(f"{'0' * 64}  {real_whl.name}\n")

    with pytest.raises(RuntimeError, match="SHA256"):
        sandbox_vendor.vendor_site_for_abi("cp311", vendor_root=fake_vendor, cache_root=tmp_path / "cache")
    assert not (tmp_path / "cache" / "cp311").exists(), "哈希失败不得留下已发布缓存"


def test_dockerfile_uses_offline_vendored_duckdb():
    text = (ROOT / "docker" / "agent-sandbox" / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY docker/agent-sandbox/vendor/ /tmp/vendor/" in text
    assert "/cp311/duckdb-*.whl" in text
    assert "pip install --no-cache-dir --no-index" in text


def _make_runtime(tmp_path, write: bool = True):
    from types import SimpleNamespace

    std = {"read", "bash"} | ({"write"} if write else set())
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    return SimpleNamespace(workspace=ws, policy=SimpleNamespace(standard=std))


def test_bwrap_command_auto_mounts_vendor_after_tmpfs(tmp_path):
    from backend.modules.mind.execution import sandbox_worker
    from backend.modules.platform.services.sandbox_executor import SessionToolSandbox

    for cfg in (
        {"mode": "rootfs", "rootfs_dir": "/opt/adh-python-runtime"},
        {"mode": "host-python"},
    ):
        cmd = SessionToolSandbox.bwrap_command(_make_runtime(tmp_path), "bash", cfg)
        found = [
            i for i in range(len(cmd) - 2)
            if cmd[i] == "--ro-bind" and cmd[i + 2] == "/tmp/adh-vendor-pylibs"
        ]
        assert found, f"{cfg['mode']} 未挂载内置包目录"
        # 必须排在 "--tmpfs", "/tmp" 这一对参数之后（只读 rootfs 下只有 tmpfs 能建挂载点）
        pair_idx = next(i for i in range(len(cmd) - 1) if cmd[i:i + 2] == ["--tmpfs", "/tmp"])
        assert found[0] > pair_idx
        # 两种模式 worker 都用仓库当前版本（保证 PYTHONPATH 注入逻辑在）
        worker_seq = ["--ro-bind", str(Path(sandbox_worker.__file__).resolve()), "/opt/agent/sandbox_worker.py"]
        assert any(cmd[i:i + 3] == worker_seq for i in range(len(cmd) - 2))


def _run_bwrap_bash(argv: list[str], command: str) -> dict:
    proc = subprocess.run(
        argv, input=json.dumps({"name": "bash", "args": {"command": command}}),
        capture_output=True, text=True, timeout=90,
    )
    assert proc.returncode == 0, f"bwrap 失败: {proc.stderr[-1000:]}"
    body = json.loads(proc.stdout)
    assert "result" in body, f"worker 报错: {body}"
    return body["result"]


@pytest.mark.skipif(shutil.which("bwrap") is None, reason="本机无 bwrap")
def test_bwrap_host_python_imports_duckdb_with_zero_manual_install(tmp_path):
    """不跑任何同步脚本、不改宿主环境，直接按 host-python 参数起沙箱即可 import duckdb。"""
    from backend.modules.platform.services.sandbox_executor import SessionToolSandbox

    cfg = {"mode": "host-python", "cpu_limit": "1.0", "timeout": 60, "memory_limit": ""}
    rt = _make_runtime(tmp_path)
    (tmp_path).chmod(0o755)
    rt.workspace.chmod(0o777)
    argv = SessionToolSandbox.bwrap_command(rt, "bash", cfg)
    res = _run_bwrap_bash(argv, "python3 -c 'import duckdb; print(duckdb.__version__)'")
    assert res["exit_code"] == 0, res["stderr"]
    assert "1.1.3" in res["stdout"].split()


@pytest.mark.skipif(shutil.which("bwrap") is None or not Path("/opt/adh-python-runtime").is_dir(),
                    reason="本机无 bwrap 或默认 rootfs")
def test_bwrap_rootfs_imports_duckdb_with_zero_manual_install(tmp_path):
    """rootfs 里即使删掉/没有 duckdb，也优先用仓库内置只读挂载版本，且 pandas 不受影响。"""
    from backend.modules.platform.services.sandbox_executor import SessionToolSandbox

    cfg = {"mode": "rootfs", "rootfs_dir": "/opt/adh-python-runtime", "cpu_limit": "1.0", "timeout": 60, "memory_limit": ""}
    rt = _make_runtime(tmp_path)
    tmp_path.chmod(0o755)
    rt.workspace.chmod(0o777)
    argv = SessionToolSandbox.bwrap_command(rt, "bash", cfg)
    res = _run_bwrap_bash(
        argv,
        "python3 -c 'import duckdb, pandas; assert duckdb.__version__ == \"1.1.3\"; print(duckdb.__file__, pandas.__version__)'",
    )
    assert res["exit_code"] == 0, res["stderr"]
    assert "/tmp/adh-vendor-pylibs/duckdb" in res["stdout"]
