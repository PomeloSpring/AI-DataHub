"""docker/agent-sandbox/install-packages.sh 离线契约测试（不访问网络、不装包）。"""
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "docker" / "agent-sandbox" / "install-packages.sh"
REQ = ROOT / "docker" / "agent-sandbox" / "requirements.txt"


def _expected_pins() -> set[str]:
    pins = set()
    for line in REQ.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        for name in ("numpy==", "pandas==", "pyarrow==", "duckdb=="):
            if line.startswith(name):
                pins.add(line)
    return pins


def test_script_syntax_ok():
    proc = subprocess.run(["bash", "-n", str(SCRIPT)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


def test_dry_run_host_uses_requirements_pins_and_isolated_smoke():
    proc = subprocess.run(["bash", str(SCRIPT), "--dry-run", "host"], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    for pin in _expected_pins():
        assert pin in proc.stdout
    assert "pip --isolated install --upgrade" in proc.stdout
    assert "--target /usr/" in proc.stdout
    assert "-I -c" in proc.stdout
    assert "--break-system-packages" not in proc.stdout


def test_dry_run_rootfs_uses_target_abi_and_real_bwrap_smoke(tmp_path):
    dest = tmp_path / "adh-python-runtime"
    proc = subprocess.run(["bash", str(SCRIPT), "--dry-run", "rootfs", str(dest)],
                          capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    for pin in _expected_pins():
        assert pin in proc.stdout
    assert "pip --isolated install --upgrade" in proc.stdout
    assert "--target" in proc.stdout and str(dest / "usr/local/lib/python3.11/site-packages") in proc.stdout
    assert "--only-binary=:all:" in proc.stdout and "--abi" in proc.stdout
    assert "--unshare-net" in proc.stdout  # 冒烟必须断网


def test_missing_rootfs_fails_loud_without_creating_dirs(tmp_path):
    missing = tmp_path / "missing_rootfs"
    proc = subprocess.run(["bash", str(SCRIPT), "rootfs", str(missing)], capture_output=True, text=True)
    assert proc.returncode != 0
    assert not missing.exists()
    assert "rootfs 目录不存在" in proc.stderr
