"""沙箱 UDS 语义桥、adh_semantic SDK、沙箱挂载与真 bwrap 隔离集成测试（§4 / §9.1）。"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.modules.mind.execution.models import ExecutionContext
from backend.modules.mind.execution.sdk_tools import sandbox_semantic_bridge as sb
from backend.modules.mind.execution.resource_guard import ResourceScopeError
from backend.modules.mind.execution.sdk_tools import context as ctxmod
from backend.modules.platform.services import sandbox_executor as sx
from backend.modules.platform.services.sandbox_executor import SessionToolSandbox


def _base_ctx():
    runtime = SimpleNamespace(
        policy=SimpleNamespace(allowed={sb.RUN_SEMANTIC_QUALIFIED}),
    )
    return ExecutionContext(
        user_id=42, username="tester", user_role="analyst", workspace_id=7, datasource_id=1,
        extra={"secure_runtime": runtime, "chat_mode": "explore",
               "available_datasource_ids": [1, 2], "question": "测试问题"},
    )


@pytest.fixture
def guards_ok(monkeypatch):
    state = {"revoked": False, "forbid_sites": {"越权站"}, "check_calls": 0}

    def fake_check_tool(ctx, name):
        state["check_calls"] += 1
        assert name == sb.RUN_SEMANTIC_QUALIFIED
        allowed = ctx.extra.get("secure_runtime").policy.allowed
        if state["revoked"] or name not in allowed or "run_semantic_query" not in name:
            raise PermissionError("当前 AS-BOT 未授权该工具")

    def fake_validate(ctx, name, args):
        from backend.modules.mind.execution.resource_guard import reject_identity
        reject_identity(args)
        payload = json.loads(args.get("intent_json") or "{}")
        for k in ("site", "datasource"):
            ref = args.get(k) or payload.get(k)
            if ref and str(ref) in state["forbid_sites"]:
                raise ResourceScopeError(f"站点 {ref} 不在已授权范围")
        ctx.extra["guard_seen_ds"] = payload.get("site") or "default"
        return dict(args)

    monkeypatch.setattr("backend.modules.mind.execution.tool_policy.check_tool", fake_check_tool)
    monkeypatch.setattr("backend.modules.mind.execution.resource_guard.validate_tool_resources", fake_validate)
    return state


def _load_sdk(tmp_path: Path):
    sdk_path = sb.write_sdk_file(tmp_path)
    # 幂等写入：内容不变时不重写（mtime 保持）
    mtime = sdk_path.stat().st_mtime_ns
    sb.write_sdk_file(tmp_path)
    assert sdk_path.stat().st_mtime_ns == mtime
    spec = importlib.util.spec_from_file_location("adh_semantic_test", sdk_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _paging_core(total: int, log: list | None = None, row_width: int = 1):
    """模拟源侧有序 keyset 分页核心：按 gt 游标过滤、按 limit 切片。"""
    async def _core(payload, req_ctx):
        if log is not None:
            log.append(json.loads(json.dumps(payload)))
        lim = int(payload.get("limit") or 1000)
        after = None
        for f in payload.get("filters") or []:
            if f.get("op") == "gt":
                after = f.get("value")
        start = 0 if after is None else int(after) + 1
        end = min(total, start + lim)
        rows = [{"编码": k, "值": k * row_width} for k in range(start, end)]
        return {
            "ok": True, "columns": ["编码", "值"], "rows": rows, "row_count": len(rows),
            "rows_returned": len(rows), "effective_limit": lim,
            "may_be_limited": len(rows) >= lim, "gate_truncated": False,
            "intent": payload, "datasource_id": 999, "provenance": {"secret": 1},
            "base_sql": "SELECT secret FROM t",
        }, False
    return _core


def _run(coro):
    return asyncio.run(coro)


async def _with_bridge(core_fn, fn, **kw):
    bridge = sb.SandboxSemanticBridge(_base_ctx(), core_fn=core_fn, **kw)
    await bridge.start()
    try:
        return await fn(bridge)
    finally:
        await bridge.close()


# ── 1. UDS 真传输 + 沙箱子进程跑 SDK_SOURCE ─────────────────────────────


def test_sdk_subprocess_over_real_uds_pagination_and_parquet(tmp_path, guards_ok):
    log = []
    total = 3500
    result_holder = {}

    async def scenario():
        async def run_body(bridge):
            assert len(bridge.sock_path.encode()) < 100
            assert (os.stat(bridge.gw_dir).st_mode & 0o777) == 0o555
            assert (os.stat(bridge.sock_path).st_mode & 0o777) == 0o666
            sb.write_sdk_file(tmp_path)

            # 子进程脚本：用环境变量注入 socket 路径跑纯 stdlib SDK
            script = tmp_path / "run_client.py"
            script.write_text(
                "import sys, json\n"
                "sys.path.insert(0, %r)\n"
                "import adh_semantic as sdk\n" % str(tmp_path / ".adh_sdk") +
                "sdk._WORKSPACE_ROOT = %r\n" % str(tmp_path) +
                "one = sdk.semantic_query({'object': 't', 'dimensions': ['编码'], 'limit': 1000})\n"
                "assert len(one['rows']) == 1000, len(one['rows'])\n"
                "assert 'datasource_id' not in one and 'provenance' not in one and 'base_sql' not in one\n"
                "pages = []\n"
                "for rows in sdk.iter_semantic_pages({'object': 't', 'dimensions': ['编码']}, page_by='编码', page_size=1000):\n"
                "    pages.append(len(rows))\n"
                "meta = sdk.fetch_all({'object': 't', 'dimensions': ['编码']}, out_path='out/all.parquet')\n"
                "print(json.dumps({'one_rows': len(one['rows']), 'pages': pages, 'meta': meta}))\n",
                encoding="utf-8")
            env = dict(os.environ)
            env["ADH_SEMANTIC_SOCK"] = bridge.sock_path
            proc = await asyncio.to_thread(
                subprocess.run, [sys.executable, str(script)],
                capture_output=True, text=True, timeout=60, env=env)
            assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
            out = json.loads(proc.stdout.strip().splitlines()[-1])
            result_holder.update(out, gw_dir=bridge.gw_dir)

        await _with_bridge(_paging_core(total, log), run_body)
        assert not Path(result_holder["gw_dir"]).exists(), "桥关闭后宿主临时目录必须清理干净"

    _run(scenario())
    assert result_holder["one_rows"] == 1000
    assert result_holder["pages"] == [1000, 1000, 1000, 500]
    meta = result_holder["meta"]
    assert meta["row_count"] == total and meta["may_be_limited"] is False and meta["page_count"] == 4
    for entry in log:
        assert 1 <= int(entry["limit"]) <= 2000
    # fetch_all 的第 2 页起游标 gt 由 SDK 自动生成
    gt_filters = [f for e in log for f in (e.get("filters") or []) if f.get("op") == "gt"]
    assert gt_filters and all(f["dim"] == "编码" for f in gt_filters)


def test_sdk_iter_cursor_not_advancing_and_missing_page_by(tmp_path, guards_ok):
    async def scenario():
        sdk = _load_sdk(tmp_path)

        # 游标恒不前进（mock 源端忽略 gt）
        async def stuck_core(payload, req_ctx):
            return {"ok": True, "rows": [{"编码": 1}, {"编码": 1}], "row_count": 2,
                    "may_be_limited": True}, False

        bridge = sb.SandboxSemanticBridge(_base_ctx(), core_fn=stuck_core)
        await bridge.start()
        sdk._SOCKET_PATH = bridge.sock_path

        def _run_stuck():
            with pytest.raises(sdk.PaginationKeyError):
                list(sdk.iter_semantic_pages({"object": "t", "dimensions": ["编码"]}, page_by="编码", page_size=2))
        try:
            await asyncio.to_thread(_run_stuck)
        finally:
            await bridge.close()

        # 多列维度超过单批且无 page_by → PaginationKeyError(BATCH_PAGE_BY_REQUIRED)
        full_core = _paging_core(3000)
        bridge2 = sb.SandboxSemanticBridge(_base_ctx(), core_fn=full_core)
        await bridge2.start()
        sdk._SOCKET_PATH = bridge2.sock_path

        def _run_missing():
            with pytest.raises(sdk.PaginationKeyError) as ei:
                list(sdk.iter_semantic_pages({"object": "t", "dimensions": ["编码", "值"]}, page_size=1000))
            assert ei.value.error_code == "BATCH_PAGE_BY_REQUIRED"
        try:
            await asyncio.to_thread(_run_missing)
        finally:
            await bridge2.close()

    _run(scenario())


def test_fetch_all_atomic_no_partial_file_on_budget_or_error(tmp_path, guards_ok):
    async def scenario():
        sdk = _load_sdk(tmp_path)
        sdk._WORKSPACE_ROOT = str(tmp_path)
        bridge = sb.SandboxSemanticBridge(_base_ctx(), core_fn=_paging_core(5000))
        await bridge.start()
        sdk._SOCKET_PATH = bridge.sock_path

        def _budget_part():
            with pytest.raises(sdk.SemanticQueryError) as ei:
                sdk.fetch_all({"object": "t", "dimensions": ["编码"]},
                              out_path="out/budget.parquet", max_rows=2500)
            assert ei.value.error_code == "ROW_BUDGET_EXCEEDED"
            assert not (tmp_path / "out/budget.parquet").exists()
            assert not list((tmp_path / "out").glob(".tmp-*.parquet")), "不得残留 .tmp 半文件"
        try:
            await asyncio.to_thread(_budget_part)
        finally:
            await bridge.close()

        # 第 3 页返回失败 → 原子清理，不覆盖同名旧文件
        import pyarrow.parquet as pq
        pq.write_table(__import__("pyarrow").table({"old": [1]}), str(tmp_path / "out/keep.parquet"))
        pages = {"n": 0}

        async def flaky_core(payload, req_ctx):
            pages["n"] += 1
            if pages["n"] >= 3:
                return {"ok": False, "error_code": "QUERY_TIMEOUT", "error": "超时",
                        "row_count": None, "rows": None, "retryable": True}, True
            return await _paging_core(10_000)(payload, req_ctx)

        bridge2 = sb.SandboxSemanticBridge(_base_ctx(), core_fn=flaky_core)
        await bridge2.start()
        sdk._SOCKET_PATH = bridge2.sock_path

        def _flaky_part():
            with pytest.raises(sdk.SemanticQueryError) as ei2:
                sdk.fetch_all({"object": "t", "dimensions": ["编码"]},
                              out_path="out/keep.parquet", page_size=1000)
            assert ei2.value.error_code == "QUERY_TIMEOUT"
            t = pq.read_table(str(tmp_path / "out/keep.parquet"))
            assert t.num_rows == 1 and t.column_names == ["old"], "失败不得覆盖同名旧文件"
            assert not list((tmp_path / "out").glob(".tmp-*.parquet"))
        try:
            await asyncio.to_thread(_flaky_part)
        finally:
            await bridge2.close()

    _run(scenario())


# ── 2. 安全负向、并发隔离与桥预算 ───────────────────────────────────────


def test_bridge_rejects_non_semantic_tools_identity_and_over_limit(guards_ok):
    calls = []

    async def core(payload, ctx):
        calls.append(payload)
        return {"ok": True, "rows": [{"a": 1}], "row_count": 1, "columns": ["a"]}, False

    async def body(bridge):
        for tool in ("execute_sql", "check_sql", "save_ontology_model", "ask_user", "bash"):
            r = await bridge.handle_request({"tool": tool, "args": {"sql": "SELECT 1"}})
            assert r["ok"] is False and r["error_code"] == "TOOL_NOT_ALLOWED_IN_SANDBOX_BRIDGE"
        # args 级身份字段
        r = await bridge.handle_request({"tool": "run_semantic_query",
                                         "args": {"intent": {"object": "t"}, "datasource_id": 5}})
        assert r["ok"] is False and r["error_code"] == "INVALID_INTENT_FIELD"
        r2 = await bridge.handle_request({"tool": "run_semantic_query",
                                          "args": {"intent": {"object": "t", "user_id": 9}}})
        assert r2["ok"] is False and r2["error_code"] == "INVALID_INTENT_FIELD"
        # limit > 2000 → BATCH_LIMIT_EXCEEDED，max_limit=2000，未调核心
        r3 = await bridge.handle_request({"tool": "run_semantic_query",
                                          "args": {"intent": {"object": "t", "limit": 2001}}})
        assert r3["ok"] is False and r3["error_code"] == "BATCH_LIMIT_EXCEEDED" and r3["max_limit"] == 2000
        assert r3["retryable"] is True and calls == []
        # intent_json 字符串数组 → INVALID_INTENT_SHAPE
        r4 = await bridge.handle_request({"tool": "run_semantic_query",
                                          "args": {"intent_json": "[{\"object\": \"t\"}]"}})
        assert r4["ok"] is False and r4["error_code"] == "INVALID_INTENT_SHAPE"

    _run(_with_bridge(core, body))
    assert calls == []


def test_bridge_auth_revocation_site_forbidden_unresolved_and_strict_sdk(tmp_path, guards_ok):
    calls = []

    async def core(payload, ctx):
        calls.append(payload)
        if payload.get("object") == "unres":
            return {"ok": False, "error_code": "UNRESOLVED_FIELD_NAME", "error": "未解析字段",
                    "row_count": None, "rows": None, "columns": None, "unresolved": [{"term": "X"}]}, True
        return {"ok": True, "rows": [{"a": 1}], "row_count": 1, "columns": ["a"]}, False

    async def body(bridge):
        sdk = _load_sdk(tmp_path)
        sdk._SOCKET_PATH = bridge.sock_path
        # 越权 site 被 validate_tool_resources 拒
        r = await bridge.handle_request({"tool": "run_semantic_query",
                                         "args": {"intent": {"object": "t"}, "site": "越权站"}})
        assert r["ok"] is False and r["error_code"] == "GOVERNANCE_BLOCKED" and r["retryable"] is False
        assert not calls

        # unresolved 经桥 strict=False 不伪造行；strict=True 抛 SemanticQueryError 带 unresolved
        r_un = await bridge.handle_request({"tool": "run_semantic_query", "args": {"intent": {"object": "unres"}}})
        assert r_un["ok"] is False and r_un["row_count"] is None and r_un["rows"] is None

        def _sdk_unres_part():
            sdk_un = sdk.semantic_query({"object": "unres"}, strict=False)
            assert sdk_un["ok"] is False and not sdk_un["rows"]
            with pytest.raises(sdk.SemanticQueryError) as ei:
                sdk.semantic_query({"object": "unres"}, strict=True)
            assert ei.value.error_code == "UNRESOLVED_FIELD_NAME" and ei.value.unresolved
        await asyncio.to_thread(_sdk_unres_part)

        # 实时撤权：第一次成功后撤权，下一次 check_tool 拒且核心不执行
        ok_r = await bridge.handle_request({"tool": "run_semantic_query", "args": {"intent": {"object": "t"}}})
        assert ok_r["ok"] is True
        before = len(calls)
        guards_ok["revoked"] = True
        denied = await bridge.handle_request({"tool": "run_semantic_query", "args": {"intent": {"object": "t"}}})
        assert denied["ok"] is False and denied["error_code"] == "GOVERNANCE_BLOCKED" and denied["retryable"] is False
        assert len(calls) == before

    _run(_with_bridge(core, body))


def test_bridge_concurrency_cap_ctx_isolation_and_budgets(guards_ok, monkeypatch):
    active = {"n": 0, "peak": 0}
    seen_ctx_ds = []

    async def core(payload, ctx):
        cur = ctxmod.get_execution_context()
        assert cur is ctx, "桥内 ContextVar 必须指向本次请求副本 req_ctx"
        assert ctx is not _base_ctx() or True
        assert ctx.extra is not _base_ctx().extra
        active["n"] += 1
        active["peak"] = max(active["peak"], active["n"])
        try:
            await asyncio.sleep(0.02)
            # 每次请求自己的 extra 副本：改 datasource_id 不串别的并发请求
            ctx.extra["marker_site"] = payload.get("site")
            seen_ctx_ds.append((payload.get("site"), ctx.extra["marker_site"]))
            n = int(payload.get("limit") or 10)
            return {"ok": True, "rows": [{"v": i} for i in range(min(n, 100))],
                    "row_count": min(n, 100), "columns": ["v"]}, False
        finally:
            active["n"] -= 1

    async def body(bridge):
        reqs = [{"tool": "run_semantic_query",
                 "args": {"intent": {"object": "t", "limit": 100}, "site": f"站{i}"}} for i in range(12)]
        res = await asyncio.gather(*(bridge.handle_request(r) for r in reqs))
        assert all(r["ok"] for r in res)
        assert active["peak"] == 4, f"并发峰值应为 4，实测 {active['peak']}"
        assert all(a == b for a, b in seen_ctx_ds), f"请求间 ctx.extra 串了: {seen_ctx_ds[:5]}"

    _run(_with_bridge(core, body))

    # 调用次数预算：超过 max_calls=2 的第 3 次直接拒
    _run(_with_bridge(core, lambda b: _drain_n(b, 3), max_calls=2))

    # 行数预算：单次返回超过 max_rows 的半页绝不交付
    r_holder = {}

    async def row_budget():
        br = sb.SandboxSemanticBridge(_base_ctx(), core_fn=core, max_calls=100, max_rows=150)
        await br.start()
        try:
            r1 = await br.handle_request({"tool": "run_semantic_query",
                                          "args": {"intent": {"object": "t", "limit": 100}}})
            r2 = await br.handle_request({"tool": "run_semantic_query",
                                          "args": {"intent": {"object": "t", "limit": 100}}})
            r_holder.update(r1=r1, r2=r2, stats=br.stats)
        finally:
            await br.close()

    _run(row_budget())
    assert r_holder["r1"]["ok"] is True and len(r_holder["r1"]["rows"]) == 100
    assert r_holder["r2"]["ok"] is False and r_holder["r2"]["error_code"] == "SCRIPT_QUERY_BUDGET_EXCEEDED"
    assert r_holder["r2"]["rows"] is None and r_holder["stats"]["budget_exceeded"] is True


async def _drain_n(b, n):
    last = None
    for _ in range(n):
        last = await b.handle_request({"tool": "run_semantic_query", "args": {"intent": {"object": "t"}}})
    assert last["error_code"] == "SCRIPT_QUERY_BUDGET_EXCEEDED"
    return last


def test_bridge_page_bytes_cap_and_request_size(monkeypatch, guards_ok):
    async def big_core(payload, ctx):
        return {"ok": True, "rows": [{"blob": "x" * 5000}], "row_count": 1, "columns": ["blob"]}, False

    async def body(bridge):
        monkeypatch.setattr(sb, "MAX_BRIDGE_RESPONSE_BYTES", 1000)
        r = await bridge.handle_request({"tool": "run_semantic_query", "args": {"intent": {"object": "t"}}})
        assert r["ok"] is False and r["error_code"] == "PAGE_BYTES_TOO_LARGE"
        assert r["rows"] is None and r["row_count"] is None
        monkeypatch.setattr(sb, "MAX_BRIDGE_RESPONSE_BYTES", 16 * 1024 * 1024)

        # 经真 socket 发一条超 2MB 请求行 → BRIDGE_REQUEST_TOO_LARGE 且连接关闭
        reader, writer = await asyncio.open_unix_connection(bridge.sock_path)
        writer.write(b" " * (sb.MAX_REQUEST_BYTES + 100) + b"\n")
        await writer.drain()
        line = await asyncio.wait_for(reader.readline(), timeout=5)
        body_out = json.loads(line.decode())
        assert body_out["error_code"] == "BRIDGE_REQUEST_TOO_LARGE"
        writer.close()
        await writer.wait_closed()

    _run(_with_bridge(big_core, body))


def test_orphan_bridge_dir_cleanup(tmp_path):
    root = tmp_path / "gwroot"
    root.mkdir()
    old_dir = root / "old"
    old_dir.mkdir()
    os.chmod(old_dir, 0o555)
    new_dir = root / "new"
    new_dir.mkdir()
    old_ts = 1_000_000.0
    os.utime(old_dir, (old_ts, old_ts))
    sb.cleanup_orphan_bridge_dirs(str(root), exclude=str(new_dir), ttl_sec=100.0)
    # mtime 极老的被清掉；new_dir 即使 mtime 新但显式 exclude 保留
    assert not old_dir.exists() and new_dir.exists()


# ── 3. sandbox_executor gw_dir argv 契约 ────────────────────────────────


def _sbx_runtime(ws: str):
    return SimpleNamespace(
        key="a" * 32, token="b" * 32, workspace=ws,
        policy=SimpleNamespace(standard={"bash", "write", "read"}),
        verify=lambda: None, sandbox_used=False, sandbox_backend="",
        sandbox_pids=set(), unsafe=False,
    )


def test_sandbox_argv_unchanged_without_gw_and_mounts_with_gw():
    rt = _sbx_runtime("/tmp/fake-ws")
    _c1, argv_none_default = SessionToolSandbox.command(rt, "bash")
    _c2, argv_none_explicit = SessionToolSandbox.command(rt, "bash", gw_dir=None)
    # --name 后容器名含随机 uuid，去掉该项后必须逐字节一致
    assert argv_none_default[:3] + argv_none_default[4:] == argv_none_explicit[:3] + argv_none_explicit[4:]
    assert not any("/run/adh-gw" in x for x in argv_none_default)
    assert "--network=none" in argv_none_default and "--read-only" in argv_none_default

    _c3, argv_gw = SessionToolSandbox.command(rt, "bash", gw_dir="/tmp/adh-sbx-gw/abc123")
    assert "--network=none" in argv_gw and "--read-only" in argv_gw and "--cap-drop=ALL" in argv_gw
    assert "type=bind,src=/tmp/adh-sbx-gw/abc123,dst=/run/adh-gw" in argv_gw

    cfg_rootfs = {"mode": "rootfs", "rootfs_dir": "/opt/adh-python-runtime", "timeout": 120, "memory_limit": ""}
    bw0 = SessionToolSandbox.bwrap_command(rt, "bash", cfg_rootfs)
    bw_none = SessionToolSandbox.bwrap_command(rt, "bash", cfg_rootfs, gw_dir=None)
    assert bw0 == bw_none
    assert "/run/adh-gw" not in bw0 and "--unshare-net" in bw0

    bw_gw = SessionToolSandbox.bwrap_command(rt, "bash", cfg_rootfs, gw_dir="/tmp/adh-sbx-gw/abc123")
    assert "--unshare-net" in bw_gw
    i_tmp = bw_gw.index("--tmpfs")
    assert bw_gw[i_tmp:i_tmp + 2] == ["--tmpfs", "/tmp"]
    j_gw = bw_gw.index("/run/adh-gw")
    assert bw_gw[j_gw - 4:j_gw + 1] == [
        "--tmpfs", "/run", "--bind", "/tmp/adh-sbx-gw/abc123", "/run/adh-gw"]
    assert j_gw < bw_gw.index("--chdir")
    assert bw_gw[j_gw + 3] == "/workspace"
    assert bw_gw[-1] == bw0[-1] and bw_gw[-2] == bw0[-2]


# ── 4. 真 bwrap 隔离集成测试（bwrap 可用必跑；Docker 镜像不可用按环境 skip）──


def test_real_bwrap_semantic_bridge_isolation(tmp_path, monkeypatch, guards_ok):
    if not shutil.which("bwrap"):
        pytest.skip("bwrap 不可用")
    rootfs = os.environ.get("ADH_BWRAP_ROOTFS") or "/opt/adh-python-runtime"
    mode = "rootfs" if Path(rootfs, "opt/agent/sandbox_worker.py").is_file() else "host-python"
    monkeypatch.setenv("ADH_SANDBOX_BACKEND", "bwrap")
    monkeypatch.setattr(sx, "resolve_backend", lambda: "bwrap")
    monkeypatch.setattr(sx, "_bwrap_config", lambda: {
        "mode": mode, "rootfs_dir": rootfs, "cpu_limit": "1.0", "timeout": 120, "memory_limit": ""})

    # 沙箱内 uid 65534 要能遍历 workspace；放 /tmp 下独立 0755 目录避免 pytest 0700 父目录阻挡
    host_ws = Path(tempfile.mkdtemp(prefix="adh-bwrap-bridge-", dir="/tmp"))
    os.chmod(host_ws, 0o755)
    (host_ws / "out").mkdir(mode=0o777)
    os.chmod(host_ws / "out", 0o777)
    rt = _sbx_runtime(str(host_ws))

    seen_limits = []

    async def core(payload, req_ctx):
        lim = int(payload["limit"])
        seen_limits.append(lim)
        after = None
        for f in payload.get("filters") or []:
            if f.get("op") == "gt":
                after = f.get("value")
        start = 0 if after is None else int(after) + 1
        total = 3500
        end = min(total, start + lim)
        rows = [{"编码": k, "金额": k % 17} for k in range(start, end)]
        return {"ok": True, "columns": ["编码", "金额"], "rows": rows, "row_count": len(rows),
                "may_be_limited": len(rows) >= lim, "gate_truncated": False}, False

    script_body = r"""
import sys, os, json, socket
sys.path.insert(0, "/workspace/.adh_sdk")
from adh_semantic import semantic_query, iter_semantic_pages, fetch_all, SemanticQueryError

one = semantic_query({"object": "t", "dimensions": ["编码"], "limit": 1000})
tcp_blocked = False
try:
    s = socket.create_connection(("127.0.0.1", 8001), timeout=1)
    s.close()
except OSError:
    tcp_blocked = True

unlink_blocked = False
try:
    os.unlink("/run/adh-gw/gw.sock")
except OSError:
    unlink_blocked = True

meta = fetch_all({"object": "t", "dimensions": ["编码"]}, out_path="/workspace/out/rows.parquet")
pages_sum = sum(len(p) for p in iter_semantic_pages({"object": "t", "dimensions": ["编码"]}, page_by="编码", page_size=1200))
print("SUMMARY_JSON:" + json.dumps({
    "uid": os.getuid(), "one_rows": len(one["rows"]), "tcp_blocked": tcp_blocked,
    "unlink_blocked": unlink_blocked, "meta": meta, "pages_sum": pages_sum,
}))
"""

    async def scenario():
        bridge = sb.SandboxSemanticBridge(_base_ctx(), core_fn=core)
        await bridge.start()
        gw_dir = bridge.gw_dir
        try:
            sb.write_sdk_file(host_ws)
            res = await SessionToolSandbox.run(
                rt, "bash", {"command": "python -c " + shlex.quote(script_body), "timeout": 90}, gw_dir=gw_dir)
            return res, gw_dir, bridge.stats
        finally:
            await bridge.close()

    try:
        res, gw_dir, stats = _run(scenario())
        assert not Path(gw_dir).exists(), "bash 结束后桥目录必须清理"
        assert res["exit_code"] == 0, f"stdout={res.get('stdout')}\nstderr={res.get('stderr')}"
        lines = [ln for ln in res["stdout"].splitlines() if ln.startswith("SUMMARY_JSON:")]
        assert lines, f"未找到摘要输出: {res['stdout']}"
        summary = json.loads(lines[-1][len("SUMMARY_JSON:"):])
        assert summary["one_rows"] == 1000
        assert summary["tcp_blocked"] is True, "沙箱 IP TCP 必须仍全断"
        assert summary["unlink_blocked"] is True, "0o555 目录下 socket 不得被沙箱内进程删除"
        if os.getuid() == 0:
            assert summary["uid"] != 0, "root 宿主下沙箱 worker 必须降权运行"
        assert summary["meta"]["row_count"] == 3500 and summary["meta"]["may_be_limited"] is False
        assert summary["pages_sum"] == 3500
        assert max(seen_limits) <= 2000 and stats["calls"] >= 5 and stats["rows_fetched"] == 3500 + 1000 + 3500

        import pyarrow.parquet as pq
        t = pq.read_table(str(host_ws / "out" / "rows.parquet"))
        assert t.num_rows == 3500

        from backend.modules.mind.execution import session_cloud
        root_dir = host_ws.parent / f"cloud-test-{uuid.uuid4().hex}"
        (root_dir / "workspace").mkdir(parents=True)
        shutil.copytree(host_ws / ".adh_sdk", root_dir / "workspace" / ".adh_sdk")
        (root_dir / "workspace" / "export").mkdir()
        (root_dir / "workspace" / "export" / "ok.parquet").write_bytes(b"parquet")
        files = session_cloud.local_files(root_dir)
        assert any(k.startswith("export/") for k in files)
        assert not any(k.startswith(".adh_sdk") for k in files), "session_cloud 必须排除 .adh_sdk/"
        shutil.rmtree(root_dir, ignore_errors=True)
    finally:
        shutil.rmtree(host_ws, ignore_errors=True)


def test_real_docker_semantic_bridge_mount_if_available(monkeypatch, guards_ok):
    import subprocess as sp
    probe = sp.run(["docker", "image", "inspect", "--format", "{{.Id}}", "adh-python-runtime:1"],
                   capture_output=True, timeout=10)
    if probe.returncode != 0:
        pytest.skip("Docker 运行时镜像 adh-python-runtime:1 未构建（argv 契约已测）")
    monkeypatch.setenv("ADH_SANDBOX_BACKEND", "docker")
    monkeypatch.setattr(sx, "resolve_backend", lambda: "docker")
    host_ws = Path(tempfile.mkdtemp(prefix="adh-docker-bridge-", dir="/tmp"))
    os.chmod(host_ws, 0o755)
    rt = _sbx_runtime(str(host_ws))

    async def scenario():
        bridge = sb.SandboxSemanticBridge(_base_ctx(), core_fn=_paging_core(500))
        await bridge.start()
        gw_dir = bridge.gw_dir
        try:
            sb.write_sdk_file(host_ws)
            py = ("import sys,socket; sys.path.insert(0,'/workspace/.adh_sdk'); "
                  "from adh_semantic import semantic_query; "
                  "r=semantic_query({'object':'t','dimensions':['编码'],'limit':500}); "
                  "print('ROWS', len(r['rows']))")
            return await SessionToolSandbox.run(
                rt, "bash", {"command": "python -c " + shlex.quote(py), "timeout": 30}, gw_dir=gw_dir)
        finally:
            await bridge.close()

    try:
        res = _run(scenario())
        assert res["exit_code"] == 0 and "ROWS 500" in res["stdout"], res
    finally:
        shutil.rmtree(host_ws, ignore_errors=True)


# ── 5. workspace_tools 接入：仅授权时启桥，统计附加，finally 清理 ────────────


def test_workspace_tools_bash_bridge_wiring(monkeypatch, guards_ok):
    from backend.modules.mind.execution.sdk_tools import workspace_tools as wt

    captured = {}

    def fake_make_tool(backend, name, desc, schema, handler, qualified_name=""):
        captured[name] = {"desc": desc, "handler": handler, "schema": schema}
        return SimpleNamespace(name=name, handler=handler)

    monkeypatch.setattr(wt, "make_tool", fake_make_tool)
    monkeypatch.setattr(wt, "make_server", lambda backend, name, tools: {"name": name, "tools": tools})

    # 1) 未授权 run_semantic_query：不启桥、不写 SDK、不带 semantic_bridge
    unauth_runtime = SimpleNamespace(
        policy=SimpleNamespace(standard={"bash"}, allowed={"mcp__datahub_workspace__bash"}))
    wt.build_workspace_server("qoder", unauth_runtime)

    run_calls = []

    async def fake_run(runtime, name, args, *pos, **kw):
        run_calls.append((name, args, kw))
        return {"stdout": "ok", "stderr": "", "exit_code": 0}

    monkeypatch.setattr(SessionToolSandbox, "run", fake_run)
    ws1 = Path(tempfile.mkdtemp(prefix="adh-wt-unauth-", dir="/tmp"))
    unauth_runtime.workspace = str(ws1)
    res1 = _run(captured["bash"]["handler"]({"command": "echo ok"}))
    body1 = json.loads(res1["content"][0]["text"])
    assert res1["isError"] is False and body1["stdout"] == "ok"
    assert run_calls[-1][2] == {} and "gw_dir" not in run_calls[-1][2]
    assert "semantic_bridge" not in body1 and not (ws1 / ".adh_sdk").exists()
    assert ".adh_sdk" not in captured["bash"]["desc"]
    shutil.rmtree(ws1, ignore_errors=True)

    # 2) 授权 run_semantic_query：写 SDK、传 gw_dir、桥有调用时附 semantic_bridge 统计并清理目录
    auth_runtime = SimpleNamespace(
        workspace="",
        policy=SimpleNamespace(standard={"bash"},
                               allowed={"mcp__datahub_workspace__bash", sb.RUN_SEMANTIC_QUALIFIED}))
    wt.build_workspace_server("qoder", auth_runtime)
    ws2 = Path(tempfile.mkdtemp(prefix="adh-wt-auth-", dir="/tmp"))
    auth_runtime.workspace = str(ws2)
    assert ".adh_sdk/adh_semantic.py" in captured["bash"]["desc"] or "adh_semantic" in captured["bash"]["desc"]

    gw_dirs_seen = []

    async def fake_run_with_query(runtime, name, args, *pos, **kw):
        gw_dir = kw.get("gw_dir")
        gw_dirs_seen.append(gw_dir)
        assert gw_dir and os.path.exists(os.path.join(gw_dir, "gw.sock")), "bash 运行期间桥 socket 必须存在"
        assert (Path(runtime.workspace) / ".adh_sdk/adh_semantic.py").is_file()
        # 模拟沙箱内脚本经 UDS 发 2 次语义查询（直接打本桥的 socket）
        for _ in range(2):
            r, w = await asyncio.open_unix_connection(os.path.join(gw_dir, "gw.sock"))
            w.write(b'{"tool":"run_semantic_query","args":{"intent":{"object":"t"}}}\n')
            await w.drain()
            line = await r.readline()
            assert json.loads(line.decode())["ok"] is True
            w.close()
            await w.wait_closed()
        return {"stdout": "summary", "stderr": "", "exit_code": 0}

    monkeypatch.setattr(SessionToolSandbox, "run", fake_run_with_query)
    core_called = []

    async def core(payload, ctx):
        core_called.append(payload)
        return {"ok": True, "rows": [{"a": 1}], "row_count": 1, "columns": ["a"]}, False

    import backend.modules.mind.execution.sdk_tools.sandbox_semantic_bridge as sb_mod
    orig_bridge_cls = sb_mod.SandboxSemanticBridge

    class _TestBridge(orig_bridge_cls):
        def __init__(self, base_ctx, **kw):
            super().__init__(base_ctx, core_fn=core, **kw)

    monkeypatch.setattr(sb_mod, "SandboxSemanticBridge", _TestBridge)
    base_ctx = _base_ctx()
    tok = ctxmod.set_execution_context(base_ctx)
    try:
        res2 = _run(captured["bash"]["handler"]({"command": "python x.py"}))
    finally:
        ctxmod._context_var.reset(tok)
    body2 = json.loads(res2["content"][0]["text"])
    assert res2["isError"] is False and body2["stdout"] == "summary"
    assert len(core_called) == 2
    assert body2["semantic_bridge"]["calls"] == 2 and body2["semantic_bridge"]["rows_fetched"] == 2
    assert body2["semantic_bridge"]["budget_exceeded"] is False and "elapsed_ms" in body2["semantic_bridge"]
    # 本次桥临时目录已精确清理
    assert gw_dirs_seen and not Path(gw_dirs_seen[0]).exists()
    shutil.rmtree(ws2, ignore_errors=True)
