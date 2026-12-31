"""AS-BOT 权限、目录、调用守卫与真实 MySQL 并发的回归门禁。"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import os
from types import SimpleNamespace
from unittest.mock import Mock
import uuid

import pytest
from fastapi import HTTPException

from backend.modules.mind.execution import tool_policy as policies
from backend.modules.mind.execution import session_workspace as sessions
from backend.modules.mind.execution.manager import _merge_allowed_tools
from backend.modules.mind.execution.models import ExecutionContext, ExecutionTask
from backend.modules.mind.execution.sdk_tools.ask_tools import ASK_QUALIFIED


@pytest.mark.parametrize("raw", [None, {}, [], "{}", "[]", "null", {"groups": ["semantic"], "mcp": {}},
                                 {"groups": [], "standard": [], "mcp": {}}])
def test_empty_as_bot_never_grants_tools(raw):
    assert not policies.compile_policy({"as_bot_key": "test", "tools": raw}).allowed


@pytest.mark.parametrize("raw", ["bad-json", True, {"standard": ["unknown"]}, {"standard": ["bash"]},
                                 {"mcp": {"semantic": ["nonexistent"]}}, {"groups": ["nonexistent"]},
                                 {"mcp": {"query": ["nonexistent_tool"]}}])
def test_invalid_tools_rejected(raw):
    with pytest.raises(ValueError):
        policies.compile_policy({"as_bot_key": "test", "tools": raw})


def test_query_group_is_as_bot_authorizable():
    """nl2sql 是独立路径：as_bot 显式勾选 query 组即授权受治理的 execute_sql（非裸连旁路）。"""
    p = policies.compile_policy({"as_bot_key": "test", "tools": {"groups": ["query"]}})
    # ask_user 是**机制组**（有工具面就自动接入），不属于本例的“逐工具授权”断言范围，
    # 所以从集合里摘掉它再比 —— 断言仍然锁住“除机制工具外不得多授权一个”。
    # export_query_file 同属 query 组，且 handler 内部仍强制校验 sql 分支需 execute_sql、
    # intent_json 分支需 run_semantic_query 子授权，不因组展开而放大权限。
    # convert_workspace_file 只转换会话工作区已有文件（不访问数据源），随导出文件同组授权。
    assert p.allowed - {ASK_QUALIFIED} == {"mcp__datahub_query__check_sql",
                                           "mcp__datahub_query__execute_sql",
                                           "mcp__datahub_query__export_query_file",
                                           "mcp__datahub_query__convert_workspace_file"}
    # 未勾选 query 组的 as_bot 不会拿到 execute_sql，二者由 as_bot 职责分离
    semantic_only = policies.compile_policy({"as_bot_key": "test", "tools": {"groups": ["semantic"]}})
    assert not any(n.endswith("execute_sql") for n in semantic_only.allowed)
    assert "mcp__datahub_query__export_query_file" not in semantic_only.allowed
    assert "mcp__datahub_query__convert_workspace_file" not in semantic_only.allowed


@pytest.mark.parametrize("a,b,expected", [(None, None, None), (None, [], []), ([], ["read"], []),
                                         (["read"], ["write"], []), (["read", "write"], None, ["read", "write"])])
def test_ceiling_intersection_never_widens(a, b, expected):
    assert _merge_allowed_tools(a, b) == expected


def test_explicit_ceiling_cannot_be_overridden_by_as_bot():
    as_bot = {"as_bot_key": "test", "tools": {"standard": ["read"], "mcp": {"semantic": ["get_metrics"]}}}
    assert not policies.compile_policy(as_bot, []).allowed
    assert policies.compile_policy(as_bot, ["read"]).allowed == {"mcp__datahub_workspace__read"}


def test_external_reference_without_tool_grant_is_not_all():
    with pytest.raises(ValueError, match="逐工具"):
        policies.compile_policy({"as_bot_key": "test", "mcp_server_ids": [7], "tools": {}})
    p = policies.compile_policy({"as_bot_key": "test", "mcp_server_ids": [7],
                                 "tools": {"external": {"7": ["custom_report"]}}})
    assert p.allowed - {ASK_QUALIFIED} == {"mcp__external_7__custom_report"}


def test_same_session_paths_stable_and_other_sessions_distinct(tmp_path):
    a = sessions.session_paths(tmp_path, "a" * 32, 1, 7, create=True)
    b = sessions.session_paths(tmp_path, "b" * 32, 1, 7, create=True)
    (a / "workspace" / "sentinel").write_text("A")
    assert sessions.session_paths(tmp_path, "a" * 32, 1, 7) == a
    assert a != b and not (b / "workspace" / "sentinel").exists()
    assert not (a / "workspace" / "runtime").exists()
    with pytest.raises(ValueError):
        sessions.session_paths(tmp_path, "../escape", 1, 7)
    with pytest.raises(RuntimeError, match="禁止自动新建"):
        sessions.session_paths(tmp_path, "c" * 32, 1, 7)


def test_parallel_storage_node_publication_is_atomic(tmp_path):
    with ThreadPoolExecutor(max_workers=8) as pool:
        result = list(pool.map(lambda _: sessions.storage_node(tmp_path), range(30)))
    assert len(set(result)) == 1


def _write_resume_transcript(root, sdk_session_id, directories):
    import json
    project = root / "runtime" / "qoder-cn" / "projects" / "-any-legacy-slug"
    project.mkdir(parents=True, exist_ok=True)
    (project / f"{sdk_session_id}.jsonl").write_text(
        json.dumps({"type": "workspace-directories", "sessionId": sdk_session_id,
                    "directories": directories}) + "\n", encoding="utf-8")
    return project


def test_stale_resume_dirs_are_detected_not_repaired(tmp_path):
    """存量会话路径迁移未完成时：只检出失效目录（提醒用），绝不偷改 CLI 状态。"""
    root = sessions.session_paths(tmp_path, "a" * 32, 301, 7, create=True)
    gone = str(tmp_path / "data/workspaces/ws_301/sessions" / ("a" * 32) / "workspace")
    project = _write_resume_transcript(root, "sdk-1", [gone])
    assert sessions.stale_resume_directories(root, "sdk-1") == [gone]
    assert (project / "sdk-1.jsonl").is_file()
    assert gone in (project / "sdk-1.jsonl").read_text(encoding="utf-8")

    # 改写为现存目录（迁移脚本阶段②的效果）后不再报，不会误拦正常续聊
    _write_resume_transcript(root, "sdk-2", [str(root / "workspace")])
    assert sessions.stale_resume_directories(root, "sdk-2") == []
    # 不 resume / 无状态文件 / 非法 session_id 一律不阻断主链路
    assert sessions.stale_resume_directories(root, "") == []
    assert sessions.stale_resume_directories(root, "../../etc/passwd") == []
    assert sessions.stale_resume_directories(root, "never-seen") == []
    assert sessions.stale_resume_directories(tmp_path / "no-such", "sdk-1") == []


def test_missing_session_dir_asks_for_new_conversation(tmp_path):
    """存量会话目录已丢：可操作 409，而不是 RuntimeError 伪装成“执行未完成”。"""
    row = {"session_key": "a" * 32, "workspace_id": 301, "user_id": 7}
    with pytest.raises(HTTPException) as denied:
        sessions.locate_existing_session(tmp_path, row)
    assert denied.value.status_code == 409 and "新建会话" in denied.value.detail
    sessions.session_paths(tmp_path, "a" * 32, 301, 7, create=True)
    assert sessions.locate_existing_session(tmp_path, row) == tmp_path / "7" / "workspace" / "301" / "sessions" / ("a" * 32)


@pytest.mark.parametrize("name,args", [("read", {"path": "link"}), ("glob", {"path": ".", "pattern": "*"}),
                                      ("grep", {"path": ".", "pattern": "SECRET"}),
                                      ("write", {"path": "../outside", "content": "bad"})])
def test_worker_rejects_escape_and_symlink(tmp_path, monkeypatch, name, args):
    from backend.modules.mind.execution import sandbox_worker
    root = tmp_path / "work"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.write_text("SECRET")
    (root / "link").symlink_to(outside)
    monkeypatch.setattr(sandbox_worker, "ROOT", root)
    with pytest.raises(PermissionError):
        sandbox_worker.execute(name, args)
    assert outside.read_text() == "SECRET"


def test_sandbox_command_mounts_only_session_and_has_no_network(tmp_path):
    from backend.modules.platform.services.sandbox_executor import SessionToolSandbox
    p = policies.compile_policy({"as_bot_key": "test", "tools": {"standard": ["read", "bash"]}})
    runtime = sessions.SessionWorkspace("a" * 32, "b" * 32, tmp_path, p, None)
    _, command = SessionToolSandbox.command(runtime, "bash")
    assert "--network=none" in command and "--cap-drop=ALL" in command
    assert "--read-only" in command and "--security-opt=no-new-privileges" in command
    assert command[command.index("--mount") + 1] == f"type=bind,src={tmp_path}/workspace,dst=/workspace,readonly"
    assert not any("docker.sock" in x or ".env" in x for x in command)
    assert "--user" in command


def _argv_has(argv, seq):
    return any(list(argv[i:i + len(seq)]) == seq for i in range(len(argv)))


def test_bwrap_command_mounts_only_session_and_no_leak(tmp_path):
    """bwrap 后端与 Docker 后端等价的租户边界：只挂本会话目录、只读、断网、无宿主泄漏。"""
    from backend.modules.platform.services.sandbox_executor import SessionToolSandbox
    p = policies.compile_policy({"as_bot_key": "t", "tools": {"standard": ["read", "bash"]}})
    runtime = sessions.SessionWorkspace("a" * 32, "b" * 32, tmp_path, p, None)
    cfg = {"rootfs_dir": "/opt/adh-python-runtime", "cpu_limit": "1.0", "timeout": 120, "memory_limit": ""}
    cmd = SessionToolSandbox.bwrap_command(runtime, "read", cfg)
    assert _argv_has(cmd, ["--unshare-net"]) and _argv_has(cmd, ["--unshare-pid"]) and _argv_has(cmd, ["--die-with-parent"])
    # 只挂本会话 workspace 且只读
    assert _argv_has(cmd, ["--ro-bind", str(tmp_path / "workspace"), "/workspace"])
    assert not _argv_has(cmd, ["--bind", str(tmp_path / "workspace"), "/workspace"])
    # rootfs 只读挂为 /，绝无宿主根可写绑定；内存未配置则不带 RLIMIT_AS
    assert _argv_has(cmd, ["--ro-bind", "/opt/adh-python-runtime", "/"])
    assert not _argv_has(cmd, ["--bind", "/", "/"])
    assert not _argv_has(cmd, ["--setenv", "ADH_RLIMIT_AS_MB", "2048"])
    # 断网由 --unshare-all 承载；命令不含 docker.sock/.env/宿主运行路径
    assert not any("docker.sock" in x or ".env" in x or "var/run" in x for x in cmd)


def test_bwrap_command_writable_only_when_write_authorized(tmp_path):
    from backend.modules.platform.services.sandbox_executor import SessionToolSandbox
    p = policies.compile_policy({"as_bot_key": "t", "tools": {"standard": ["read", "write", "bash"]}})
    runtime = sessions.SessionWorkspace("a" * 32, "b" * 32, tmp_path, p, None)
    cfg = {"rootfs_dir": "/opt/adh-python-runtime", "cpu_limit": "1.0", "timeout": 120, "memory_limit": "2g"}
    cmd = SessionToolSandbox.bwrap_command(runtime, "write", cfg)
    assert _argv_has(cmd, ["--bind", str(tmp_path / "workspace"), "/workspace"])
    assert _argv_has(cmd, ["--setenv", "ADH_RLIMIT_AS_MB", "2048"])


def test_bwrap_command_host_python_uses_minimal_root(tmp_path):
    """host-python：空根 + 只绑白名单 /usr /etc，绝不整盘可写/不暴露 /home(含 backend/.env)。"""
    from backend.modules.platform.services.sandbox_executor import SessionToolSandbox
    p = policies.compile_policy({"as_bot_key": "t", "tools": {"standard": ["read", "bash"]}})
    runtime = sessions.SessionWorkspace("a" * 32, "b" * 32, tmp_path, p, None)
    cfg = {"mode": "host-python", "cpu_limit": "1.0", "timeout": 120, "memory_limit": ""}
    cmd = SessionToolSandbox.bwrap_command(runtime, "read", cfg)
    assert _argv_has(cmd, ["--tmpfs", "/"])
    assert _argv_has(cmd, ["--ro-bind", "/usr", "/usr"])
    assert _argv_has(cmd, ["--ro-bind", "/etc", "/etc"])
    assert _argv_has(cmd, ["--ro-bind", str(tmp_path / "workspace"), "/workspace"])
    # 绝不把宿主根整盘绑进来（无论读写），也不绑 /home 目录
    assert not _argv_has(cmd, ["--bind", "/", "/"]) and not _argv_has(cmd, ["--ro-bind", "/", "/"])
    assert not _argv_has(cmd, ["--ro-bind", "/home", "/home"]) and not _argv_has(cmd, ["--bind", "/home", "/home"])
    assert not any(".env" in x for x in cmd)


def test_resolve_backend_prefers_env_and_default_sandbox(monkeypatch):
    """后端解析：env 覆盖 → 默认沙箱类型（仅 active 的 bwrap 生效）→ docker。"""
    from backend.modules.platform.services import sandbox_executor as sx
    monkeypatch.setenv("ADH_SANDBOX_BACKEND", "bwrap")
    assert sx.resolve_backend() == "bwrap"
    monkeypatch.setenv("ADH_SANDBOX_BACKEND", "docker")
    assert sx.resolve_backend() == "docker"
    monkeypatch.delenv("ADH_SANDBOX_BACKEND", raising=False)
    saved = dict(sx._DEFAULT_SANDBOX_CACHE)
    try:
        sx._DEFAULT_SANDBOX_CACHE.update({"row": {"sandbox_type": "bwrap", "is_active": True}, "expires": 1e18})
        assert sx.resolve_backend() == "bwrap"
        sx._DEFAULT_SANDBOX_CACHE.update({"row": {"sandbox_type": "local", "is_active": True}, "expires": 1e18})
        assert sx.resolve_backend() == "docker"
        sx._DEFAULT_SANDBOX_CACHE.update({"row": {"sandbox_type": "bwrap", "is_active": False}, "expires": 1e18})
        assert sx.resolve_backend() == "docker"   # 停用的 bwrap 不当默认
    finally:
        sx._DEFAULT_SANDBOX_CACHE.clear()
        sx._DEFAULT_SANDBOX_CACHE.update(saved)


def test_confirm_stopped_bwrap_detects_live_tool_pid(tmp_path):
    """bwrap 可核验停止：登记的工具 pid 仍存活则阻断执行权释放；干净则放行。"""
    p = policies.compile_policy({"as_bot_key": "t", "tools": {"standard": ["read"]}})
    live = sessions.SessionWorkspace("a" * 32, "b" * 32, tmp_path, p, None,
                                     sandbox_used=True, sandbox_backend="bwrap")
    live.sandbox_pids.add(os.getpid())
    with pytest.raises(RuntimeError, match="仍然存在"):
        live.confirm_stopped()
    assert live.unsafe
    clean = sessions.SessionWorkspace("a" * 32, "b" * 32, tmp_path, p, None,
                                      sandbox_used=True, sandbox_backend="bwrap")
    clean.confirm_stopped()
    assert not clean.unsafe


def test_permission_revocation_blocks_old_runtime(monkeypatch):
    first = policies.compile_policy({"as_bot_key": "test", "tools": {"standard": ["read"]}})
    revoked = policies.compile_policy({"as_bot_key": "test", "tools": {}})
    runtime = SimpleNamespace(policy=first, ceiling=None, layer_id=0, verify=Mock())
    ctx = ExecutionContext(extra={"secure_runtime": runtime})
    # 新契约：check_tool 会传 use_cache/live 关键词（配置事实走 live 短 TTL 档），
    # 但“撤权后 digest 不一致必须拦住旧 runtime”的语义不变。
    monkeypatch.setattr(policies, "resolve_policy", lambda *a, **kw: revoked)
    with pytest.raises(PermissionError, match="权限已变化"):
        policies.check_tool(ctx, "mcp__datahub_workspace__read")
    runtime.verify.assert_called_once()


def test_missing_runtime_cannot_execute():
    with pytest.raises(PermissionError):
        policies.check_tool(ExecutionContext(), "Read")


def test_tool_handler_rechecks_permissions_before_side_effect(monkeypatch):
    from backend.modules.mind.execution.sdk_tools import compat
    from backend.modules.mind.execution.sdk_tools.context import set_execution_context, ExecutionContextVar
    sdk = SimpleNamespace(tool=lambda *a, **k: lambda handler: handler)
    monkeypatch.setattr(compat, "load_sdk", lambda *a: sdk)
    monkeypatch.setattr(policies, "check_tool", Mock(side_effect=PermissionError("未授权")))
    calls = []
    async def operation(args):
        calls.append(args)
        return {"content": []}
    handler = compat.make_tool("qoder", "read", "读取", {"path": str}, operation,
                               qualified_name="mcp__datahub_workspace__read")
    token = set_execution_context(ExecutionContext(user_id=1))
    try:
        result = asyncio.run(handler({"path": "secret"}))
        assert result["isError"] and not calls
    finally:
        ExecutionContextVar.reset(token)


def test_external_tools_are_discovered_and_registered_exactly(monkeypatch):
    from backend.modules.mind.execution.sdk_tools import external_tools
    from contextlib import asynccontextmanager
    p = policies.compile_policy({"as_bot_key": "test", "mcp_server_ids": [9],
                                 "tools": {"external": {"9": ["report"]}}})
    runtime = SimpleNamespace(policy=p)
    ctx = ExecutionContext(user_id=1, workspace_id=2)
    catalog = {n: SimpleNamespace(name=n, description="自定义报表" if n == "report" else "未授权",
                                  inputSchema={"type": "object", "properties": {}}) for n in ("report", "secret")}
    @asynccontextmanager
    async def connection(*args):
        yield SimpleNamespace()
    async def discover(*args):
        return catalog
    monkeypatch.setattr(external_tools, "load_server", lambda *a: {"id": 9, "transport": "http", "url": "https://test.invalid"})
    monkeypatch.setattr(external_tools, "discover", discover)
    monkeypatch.setattr(external_tools, "make_tool", lambda backend, name, *a, **k: name)
    monkeypatch.setattr(external_tools, "make_server", lambda backend, name, tools: {"tools": tools})
    result = asyncio.run(external_tools.build_external_servers("qoder", ctx, runtime))
    assert result == {"external_9": {"tools": ["report"]}}
    # 按名字取而不是按下标：机制组 ask_user 会自动接入并排在前面；这条断言锁的是
    # “外部工具的描述来自 MCP 实际目录”，与清单顺序无关。
    descriptions = {t["name"]: t["description"] for t in p.manifest()["tools"]}
    assert descriptions["mcp__external_9__report"] == "自定义报表"
    catalog.pop("report")
    with pytest.raises(ValueError, match="不在 MCP 实际目录"):
        asyncio.run(external_tools.build_external_servers("qoder", ctx, runtime))


def test_failed_cleanup_cannot_release_claim(tmp_path, monkeypatch):
    policy = policies.compile_policy({"as_bot_key": "test"})
    runtime = sessions.SessionWorkspace("a" * 32, "b" * 32, tmp_path, policy, None, unsafe=True)
    write = Mock()
    monkeypatch.setattr(sessions, "execute_write", write)
    with pytest.raises(RuntimeError):
        runtime.finish("", True)
    write.assert_not_called()


@pytest.mark.parametrize("url", ["http://127.0.0.1/", "http://169.254.169.254/", "http://[::1]/", "file:///etc/passwd"])
def test_webfetch_denies_private_and_file_urls(url):
    from backend.modules.mind.execution.sdk_tools.workspace_tools import fetch_public_url
    with pytest.raises(PermissionError):
        asyncio.run(fetch_public_url(url))


@pytest.mark.skipif(os.getenv("ADH_TEST_AGENT_MYSQL") != "1", reason="需显式启用隔离测试记录的真实 MySQL 回归")
def test_mysql_claim_concurrency_ownership_and_resume(tmp_path, monkeypatch):
    from backend.common.db import execute_insert, execute_write, execute_query
    from backend.common import auth
    uid = 2**60 + uuid.uuid4().int % 10**10
    cid = execute_insert("INSERT INTO adh_conversations (user_id,title,workspace_id,as_bot_key,messages) "
                         "VALUES (%s,%s,0,%s,'[]')", (uid, "__agent_security_test__", "security-test"))
    p = policies.compile_policy({"as_bot_key": "security-test", "tools": {}})
    monkeypatch.setattr(sessions, "workspace_base", lambda: tmp_path)
    monkeypatch.setattr(policies, "resolve_policy", lambda *a, **k: p)
    monkeypatch.setattr(auth, "authorize_workspace", lambda *a: 0)

    def task(user=uid, supplied=""):
        return ExecutionTask(task_id=uuid.uuid4().hex, question="test", context=ExecutionContext(
            user_id=user, user_role="admin", workspace_id=0,
            extra={"conversation_id": cid, "as_bot_key": "security-test", "session_id": supplied}))

    def claim():
        try:
            return sessions.claim_session(task(), "qoder", {})
        except HTTPException as exc:
            return exc.status_code
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: claim(), range(2)))
        successful = [r for r in results if isinstance(r, sessions.SessionWorkspace)]
        assert len(successful) == 1 and 409 in results
        first = successful[0]
        first.finish("trusted-sdk", True)
        resumed = sessions.claim_session(task(), "qoder", {})
        assert resumed.key == first.key and resumed.root == first.root
        assert resumed.sdk_session_id == "trusted-sdk"
        resumed.finish("trusted-sdk", True)
        with pytest.raises(HTTPException) as denied:
            sessions.claim_session(task(user=uid + 1), "qoder", {})
        assert denied.value.status_code == 404
        with pytest.raises(HTTPException) as forged:
            sessions.claim_session(task(supplied="forged-sdk"), "qoder", {})
        assert forged.value.status_code == 403
        assert execute_query("SELECT status FROM adh_agent_sessions WHERE conversation_id=%s", (cid,), fetchone=True)["status"] == "idle"
    finally:
        execute_write("DELETE FROM adh_agent_sessions WHERE conversation_id=%s AND user_id=%s", (cid, uid))
        execute_write("DELETE FROM adh_conversations WHERE id=%s AND user_id=%s", (cid, uid))


@pytest.mark.skipif(os.getenv("ADH_TEST_AGENT_DOCKER") != "1", reason="需显式启用真实 Docker 沙箱实测")
def test_real_docker_session_isolation_and_readonly(tmp_path):
    from backend.modules.platform.services.sandbox_executor import SessionToolSandbox
    writable = policies.compile_policy({"as_bot_key": "test", "tools": {"standard": ["read", "write", "bash"]}})
    readonly = policies.compile_policy({"as_bot_key": "test", "tools": {"standard": ["read", "bash"]}})
    a = sessions.SessionWorkspace("a" * 32, uuid.uuid4().hex,
                                  sessions.session_paths(tmp_path, "a" * 32, 1, 7, create=True), writable, None)
    b = sessions.SessionWorkspace("b" * 32, uuid.uuid4().hex,
                                  sessions.session_paths(tmp_path, "b" * 32, 1, 7, create=True), readonly, None)
    a.verify = lambda: None
    b.verify = lambda: None
    host_secret = tmp_path / "host-secret"
    host_secret.write_text("DO_NOT_LEAK_HOST")

    async def run():
        result = await SessionToolSandbox.run(a, "write", {"path": "note.txt", "content": "SESSION_A"})
        assert result["written"]
        result = await SessionToolSandbox.run(a, "read", {"path": "note.txt"})
        assert result["text"] == "SESSION_A"
        with pytest.raises(ValueError):
            await SessionToolSandbox.run(b, "read", {"path": str(a.workspace / "note.txt")})
        forbidden = await SessionToolSandbox.run(a, "bash", {"command": f"cat {host_secret}"})
        assert forbidden["exit_code"] != 0 and "DO_NOT_LEAK_HOST" not in forbidden["stdout"]
        result = await SessionToolSandbox.run(b, "bash", {"command": "echo forbidden > note.txt"})
        assert result["exit_code"] != 0 and not (b.workspace / "note.txt").exists()
        result = await SessionToolSandbox.run(a, "bash", {"command": "id -u"})
        assert result["stdout"].strip() != "0"
        # 网络隔离：沙箱内不得反连宿主 web 监听口（:8000，端口收敛终态后的真实服务）
        result = await SessionToolSandbox.run(a, "bash", {"command": "python -c \"import socket; socket.create_connection(('127.0.0.1', 8000), timeout=1)\""})
        assert result["exit_code"] != 0
    asyncio.run(run())


@pytest.mark.skipif(os.getenv("ADH_TEST_AGENT_BWRAP") != "1", reason="需显式启用真实 bwrap 沙箱实测（设 ADH_BWRAP_ROOTFS）")
def test_real_bwrap_session_isolation_and_readonly(tmp_path, monkeypatch):
    from backend.modules.platform.services import sandbox_executor as sx
    monkeypatch.setenv("ADH_SANDBOX_BACKEND", "bwrap")
    mode = os.getenv("ADH_SANDBOX_BWRAP_MODE", "rootfs")
    rootfs = os.getenv("ADH_BWRAP_ROOTFS", "")
    if mode != "host-python" and not rootfs:
        pytest.skip("rootfs 模式需设 ADH_BWRAP_ROOTFS")
    monkeypatch.setattr(sx, "_bwrap_config", lambda: {"mode": mode, "rootfs_dir": rootfs, "cpu_limit": "1.0",
                                                       "timeout": 120, "memory_limit": ""})
    writable = policies.compile_policy({"as_bot_key": "t", "tools": {"standard": ["read", "write", "bash"]}})
    readonly = policies.compile_policy({"as_bot_key": "t", "tools": {"standard": ["read", "bash"]}})
    a = sessions.SessionWorkspace("a" * 32, uuid.uuid4().hex,
        sessions.session_paths(tmp_path, "a" * 32, 1, 7, create=True), writable, None)
    b = sessions.SessionWorkspace("b" * 32, uuid.uuid4().hex,
        sessions.session_paths(tmp_path, "b" * 32, 1, 7, create=True), readonly, None)
    a.verify = lambda: None
    b.verify = lambda: None
    host_secret = tmp_path / "host-secret"
    host_secret.write_text("DO_NOT_LEAK_HOST")

    async def run():
        assert (await sx.SessionToolSandbox.run(a, "write", {"path": "note.txt", "content": "SESSION_A"}))["written"]
        assert (await sx.SessionToolSandbox.run(a, "read", {"path": "note.txt"}))["text"] == "SESSION_A"
        # 只挂本会话目录：宿主机密文件在沙箱内不存在
        forbidden = await sx.SessionToolSandbox.run(a, "bash", {"command": f"cat {host_secret}"})
        assert forbidden["exit_code"] != 0 and "DO_NOT_LEAK_HOST" not in forbidden["stdout"]
        # 非写授权会话：/workspace 只读挂载，写不进
        ro = await sx.SessionToolSandbox.run(b, "bash", {"command": "echo x > note.txt"})
        assert ro["exit_code"] != 0 and not (b.workspace / "note.txt").exists()
        # 断网：沙箱内无法反连宿主 web 监听口
        net = await sx.SessionToolSandbox.run(a, "bash", {"command": "python -c \"import socket; socket.create_connection(('127.0.0.1', 8000), timeout=1)\""})
        assert net["exit_code"] != 0
    asyncio.run(run())


def test_unimplemented_tools_are_reported_but_never_registered():
    # query_by_tags 已落地本体资源域隔离(可注册执行); 仅 task(子代理)隔离尚未验证 → 不注册且显示不可用原因。
    policy = policies.compile_policy({"as_bot_key": "test", "tools": {
        "standard": ["task"], "mcp": {"semantic": ["query_by_tags"]}}})
    assert "mcp__datahub_semantic__query_by_tags" in policy.allowed
    assert "mcp__datahub_workspace__task" not in policy.allowed
    assert not policy.standard  # task 被摘除, 不注册
    manifest = policy.manifest()
    assert len(manifest["unavailable_tools"]) == 1
    assert manifest["unavailable_tools"][0]["name"].endswith("__task")
    assert all(item["reason"] for item in manifest["unavailable_tools"])


def test_tag_datasource_filter_failclosed_branches():
    from backend.modules.catalog.services import tags_service as ts
    rows = [{"entity_type": "table", "entity_id": "t_a"}, {"entity_type": "table", "entity_id": "t_b"}]
    assert ts._filter_by_datasource(rows, None) is rows   # 不传=旧 REST 行为, 不过滤
    assert ts._filter_by_datasource(rows, []) == []        # fail-closed: 空授权不返回
    assert ts._filter_by_datasource([], [1]) == []         # 无命中


def test_tag_datasource_filter_scopes_by_datasource(monkeypatch):
    # A 源 AS-BOT 查不到 B 源 tagged 实体: 仅 t_a 属于授权数据源。
    from backend.modules.catalog.services import tags_service as ts

    class _Cur:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql, params=None):
            self._res = [{"e": "t_a"}] if "adh_table_info" in sql else []
        def fetchall(self): return self._res

    class _Conn:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def cursor(self): return _Cur()

    monkeypatch.setattr(ts, "DBConnection", _Conn)
    rows = [{"entity_type": "table", "entity_id": "t_a"}, {"entity_type": "table", "entity_id": "t_b"}]
    out = ts._filter_by_datasource(rows, [1780478236183])
    assert [r["entity_id"] for r in out] == ["t_a"]


def test_scoped_get_metrics_business_includes_global_dicts_gated_by_model(monkeypatch):
    # 回归: 字典存为 datasource_id=0 时, 业务 get_metrics 必须能看到(与 run_semantic_query 同作用域),
    # 同时模型查询仍严格限定本数据源(不纳入系统模型)。
    import json
    from types import SimpleNamespace
    from backend.modules.mind.execution.sdk_tools import scoped_metadata as sm

    sqls = []
    def fake_exec(sql, params=None, fetchone=False):
        sqls.append(sql)
        if "adh_ontology_models" in sql:
            return [{"id": 1, "name": "m", "status": "active", "kind": "business",
                     "datasource_id": 5, "deploy_sites": None,
                     "json_content": json.dumps({"objects": [{"key": "case"}]})}]
        if "adh_metrics" in sql:
            return [{"bound_object_key": "case", "name": "案例数量", "name_en": "", "aliases": [], "description": "", "unit": ""}]
        if "adh_dimensions" in sql:
            return [{"bound_object_key": "case", "name": "创建日期", "name_en": "", "aliases": [], "description": "", "value_labels": "{}", "category": "时间"}]
        return []

    monkeypatch.setattr(sm, "execute_query", fake_exec)
    ctx = SimpleNamespace(datasource_id=5, extra={})  # 业务 AS-BOT, 业务域
    res = sm.execute("get_metrics", {"keyword": "案例"}, ctx)  # keyword 必填（空关键词已被显式拒）
    assert res["total"] == 1 and res["objects"][0]["object"] == "case"
    dict_sqls = [s for s in sqls if ("adh_metrics" in s or "adh_dimensions" in s)]
    assert dict_sqls and all("datasource_id = 0" in s for s in dict_sqls)   # 含全局字典
    model_sql = next(s for s in sqls if "adh_ontology_models" in s)
    # 口径（WS2 合并）：源本体已退役，模型可见域不再靠 SQL 里的 kind='source'/IN 收口，
    # 而改由 Python 按模型触达源(主源∪deploy_sites)判定；SQL 只取 active 模型并带回收口列。
    assert "kind = 'source'" not in model_sql
    assert "deploy_sites" in model_sql and "datasource_id" in model_sql
    assert "case" in json.dumps(res, ensure_ascii=False)   # 本触达源的业务本体已纳入


def test_broken_as_bot_is_visible_without_hiding_valid_candidates(monkeypatch):
    from backend.modules.mind.execution import as_bots
    rows = [{"id": 1, "as_bot_key": "bad", "tools": "broken"},
            {"id": 2, "as_bot_key": "good", "tools": {}}]
    monkeypatch.setattr(as_bots, "_query", lambda *a: rows)
    candidates = as_bots.resolve_as_bots(0, "admin", include_unavailable=True)
    assert candidates[0]["available"] is False and candidates[0]["unavailable_reason"]
    assert candidates[1]["as_bot_key"] == "good"
    assert as_bots.resolve_as_bots(0, "admin", as_bot_key="good")[0]["as_bot_key"] == "good"
    with pytest.raises(ValueError):
        as_bots.resolve_as_bots(0, "admin", as_bot_key="bad")


def test_screen_guard_drops_workspace_gate_and_keeps_owner_write(monkeypatch):
    """看板类工具不再按工作空间裁（看板已不按工作空间归属），写动作仍只认属主/管理员。

    历史缺陷：闸门用 `workspace_id != ctx.workspace_id` 退回，导致 Studio 面板列得出的看板
    在 AI 通道上「改不了」（面板 68 块、工具只认 1 块）。
    写链与人侧 REST 共用 `check_dashboard_editable`（唯一裁决点），角色授予的可见权
    不含改写/删除；`is_public` 也不含写。
    """
    import importlib
    from backend.modules.mind.execution import resource_guard
    dash_mod = importlib.import_module("backend.modules.viz.services.dashboard_service")
    policy = policies.compile_policy({"as_bot_key": "test"})
    ctx = ExecutionContext(user_id=1, user_role="admin", workspace_id=3, datasource_id=7,
                           extra={"secure_runtime": SimpleNamespace(policy=policy)})
    monkeypatch.setattr(resource_guard, "bind_resources", lambda *a: None)
    # 看板归属另一个工作空间：旧闸门会在这里退回
    board = {"id": 8, "name": "S", "owner_id": 2, "workspace_id": 4, "is_public": 1}

    def fake_query(sql, params=None, fetchone=False):
        if "FROM adh_charts" in sql:
            return []
        return dict(board) if fetchone else [dict(board)]

    monkeypatch.setattr(resource_guard, "execute_query", fake_query)
    # 读：admin 全可见（check_dashboard_visible 走 admin 短路，不打库），跨工作空间不再被拒
    out = resource_guard.validate_tool_resources(
        ctx, "mcp__datahub_screen__get_data_screen", {"dashboard_id": 8})
    assert out["dashboard_id"] == 8
    editable: list = [False]
    calls: list = []
    monkeypatch.setattr(dash_mod, "check_dashboard_editable",
                        lambda *a, **k: (calls.append(a), editable[0])[1])
    with pytest.raises(PermissionError, match="修改或删除"):
        resource_guard.validate_tool_resources(
            ctx, "mcp__datahub_screen__update_data_screen_chart", {"dashboard_id": 8})
    with pytest.raises(PermissionError, match="修改或删除"):
        resource_guard.validate_tool_resources(
            ctx, "mcp__datahub_screen__delete_data_screen", {"dashboard_id": 8, "confirmed": True})
    editable[0] = True
    # 业务名定位：候选范围 = admin 全量，handler 收到的是服务端解析出的 dashboard_id
    out = resource_guard.validate_tool_resources(
        ctx, "mcp__datahub_screen__update_data_screen", {"name": "S", "new_name": "S2"})
    assert out["dashboard_id"] == 8 and out["new_name"] == "S2"


def test_screen_guard_read_denied_without_visibility_or_ownership(monkeypatch):
    """读按「角色可见集或属主」裁决：既不可见也非属主 → 显式拒（fail-closed，is_public 不算）。"""
    import importlib
    from backend.modules.mind.execution import resource_guard
    dash_mod = importlib.import_module("backend.modules.viz.services.dashboard_service")
    policy = policies.compile_policy({"as_bot_key": "test"})
    ctx = ExecutionContext(user_id=1, user_role="analyst", workspace_id=3, datasource_id=7,
                           extra={"secure_runtime": SimpleNamespace(policy=policy)})
    monkeypatch.setattr(resource_guard, "bind_resources", lambda *a: None)
    board = {"id": 8, "name": "S", "owner_id": 2, "is_public": 1}

    def fake_query(sql, params=None, fetchone=False):
        if "FROM adh_charts" in sql:
            return []
        return dict(board) if fetchone else [dict(board)]

    monkeypatch.setattr(resource_guard, "execute_query", fake_query)
    monkeypatch.setattr(dash_mod, "check_dashboard_visible", lambda *a, **k: False)
    with pytest.raises(PermissionError, match="未授权访问"):
        resource_guard.validate_tool_resources(
            ctx, "mcp__datahub_screen__get_data_screen", {"dashboard_id": 8})


def test_screen_guard_name_lookup_scoped_to_operable_boards(monkeypatch):
    """按业务名定位的候选范围与该工具裁决同源：写类只列 admin 全量 / 本人属主。

    范围外的看板不得进候选文案（不向模型泄露他人看板名）；未命中要显式报错。
    """
    from backend.modules.mind.execution import resource_guard
    policy = policies.compile_policy({"as_bot_key": "test"})
    ctx = ExecutionContext(user_id=1, user_role="analyst", workspace_id=3, datasource_id=7,
                           extra={"secure_runtime": SimpleNamespace(policy=policy)})
    monkeypatch.setattr(resource_guard, "bind_resources", lambda *a: None)
    seen: list = []

    def fake_query(sql, params=None, fetchone=False):
        seen.append((sql, list(params or [])))
        return []                       # 范围内无命中

    monkeypatch.setattr(resource_guard, "execute_query", fake_query)
    with pytest.raises(resource_guard.ResourceScopeError, match="可修改"):
        resource_guard.validate_tool_resources(
            ctx, "mcp__datahub_screen__update_data_screen", {"name": "别人的板"})
    sql, params = seen[0]
    assert "owner_id=%s" in sql and "workspace_id" not in sql
    assert params[-1] == 1              # 属主谓词 = 服务端可信身份，不是请求体


def test_screen_board_tools_pre_resolve_add_chart_sites(monkeypatch):
    """改板新增图同样逐图预演解析源业务名：越权即拒、授权集内放行，会话未选源不拦。"""
    import importlib
    from backend.modules.mind.execution import resource_guard
    dash_mod = importlib.import_module("backend.modules.viz.services.dashboard_service")
    ctx = _screen_ctx()                      # 多源且会话无单一生效源（datasource_id=0）
    monkeypatch.setattr(resource_guard, "bind_resources", lambda *a: {7, 8})
    monkeypatch.setattr(dash_mod, "check_dashboard_editable", lambda *a, **k: True)
    seen: list = []
    chart_scope: list = []
    monkeypatch.setattr(resource_guard, "_resolve_site_arg",
                        lambda ref, avail, model_id=0: seen.append(ref) or 7)

    def fake_query(sql, params=None, fetchone=False):
        if "FROM adh_charts" in sql:
            chart_scope.append(params)
            return []
        row = {"id": 8, "name": "S", "owner_id": 1, "workspace_id": 3, "is_public": 0}
        return row if fetchone else [dict(row)]

    monkeypatch.setattr(resource_guard, "execute_query", fake_query)
    out = resource_guard.validate_tool_resources(
        ctx, "mcp__datahub_screen__update_data_screen",
        {"name": "S", "add_charts": [{"title": "t", "chart_type": "bar",
                                      "site": "prd-cn", "query": {"object": "case"}}]})
    assert out["dashboard_id"] == 8 and seen == ["prd-cn"]
    # 业务名解析出的看板 id 必须喂给板内图表范围校验（否则闸门查的是另一块板）
    assert chart_scope == [(8,)]


def _screen_ctx(datasource_id=0, site_code=""):
    policy = policies.compile_policy({"as_bot_key": "test"})
    return ExecutionContext(user_id=1, user_role="analyst", workspace_id=3,
                            datasource_id=datasource_id,
                            extra={"secure_runtime": SimpleNamespace(policy=policy),
                                   "site_code": site_code})


def test_screen_build_survives_multi_source_without_session_source(monkeypatch):
    """多源且会话未选定单一源时，建屏不得在闸门被一刀切拦死（历史缺陷 2026-11-17）。

    analyst 角色授权 2 个源、会话无站点 → ctx.datasource_id=0 且非聚合态，
    旧实现先于 handler 退回“请先在会话中选择”，Chat 里建屏永远做不成，
    而错误文案看着像权限问题。现在交 handler 逐图用 site/datasource 业务名定源。
    """
    from backend.modules.mind.execution import resource_guard
    ctx = _screen_ctx()
    monkeypatch.setattr(resource_guard, "bind_resources", lambda *a: {7, 8})
    seen = []
    monkeypatch.setattr(resource_guard, "_resolve_authorized_source",
                        lambda name, avail: seen.append(name) or 7)
    args = {"name": "S", "datasource": "prd-cn",
            "widgets": [{"title": "t", "chart_type": "bar", "query": {"object": "case"}}]}
    out = resource_guard.validate_tool_resources(
        ctx, "mcp__datahub_screen__create_data_screen", args)
    assert out["name"] == "S" and seen == ["prd-cn"]   # 显式源已在授权集内预演解析


def test_screen_build_fails_closed_on_unauthorized_widget_site(monkeypatch):
    """widget 级站点/源同样先过闸门：越权即拒（错因含候选名），不放宽。"""
    from backend.modules.mind.execution import resource_guard
    ctx = _screen_ctx()
    monkeypatch.setattr(resource_guard, "bind_resources", lambda *a: {7, 8})

    def boom(ref, available, model_id=0):
        raise resource_guard.ResourceScopeError(
            f"当前身份没有「{ref}」对应的已授权数据源；当前可查站点：中国站点。")

    monkeypatch.setattr(resource_guard, "_resolve_site_arg", boom)
    args = {"name": "S", "widgets": [{"title": "t", "chart_type": "bar",
                                      "site": "欧洲站点", "query": {"object": "case"}}]}
    with pytest.raises(resource_guard.ResourceScopeError, match="欧洲站点"):
        resource_guard.validate_tool_resources(ctx, "mcp__datahub_screen__create_data_screen", args)


def test_screen_visual_update_does_not_require_session_source(monkeypatch):
    """只改标题/样式（不重落数据集）不因“会话未选源”被拒；看板归属仍照样把关。"""
    import importlib
    from backend.modules.mind.execution import resource_guard
    dash_mod = importlib.import_module("backend.modules.viz.services.dashboard_service")
    ctx = _screen_ctx()
    monkeypatch.setattr(resource_guard, "bind_resources", lambda *a: {7, 8})

    state = {"owner_id": 1}

    def fake_query(sql, params=None, fetchone=False):
        if "FROM adh_charts" in sql:
            return []
        if "FROM adh_dashboards" in sql:
            return {"id": 9, "name": "S", "owner_id": state["owner_id"], "workspace_id": 3, "is_public": 0}
        return []

    monkeypatch.setattr(resource_guard, "execute_query", fake_query)
    # 写权按「属主或管理员」判定：桩掉服务层以避开真库，用例只验闸门接线与归属语义
    writes: list = []
    monkeypatch.setattr(dash_mod, "check_dashboard_editable",
                        lambda did, uid, role: writes.append((did, uid, role))
                        or state["owner_id"] == int(uid or 0))
    out = resource_guard.validate_tool_resources(
        ctx, "mcp__datahub_screen__update_data_screen_chart",
        {"dashboard_id": 9, "chart_id": 5, "title": "新标题"})
    assert out["title"] == "新标题"
    # 裁决入参必须是服务端解析出的看板 id + 可信身份（不从请求体取 user_id/role）
    assert writes == [(9, 1, "analyst")]

    # 越权改他人看板仍拒绝（归属判定不得因放行取数源而失效）
    state["owner_id"] = 2
    with pytest.raises(PermissionError, match="修改或删除"):
        resource_guard.validate_tool_resources(
            ctx, "mcp__datahub_screen__update_data_screen_chart",
            {"dashboard_id": 9, "chart_id": 5, "title": "新标题"})


def test_live_upper_limits_and_binding_revocation(monkeypatch):
    """执行层全局生效(不按工作空间绑定): 工具上限取执行层配置, 与绑定无关; 停用仍立即拒绝。"""
    from backend.modules.mind.execution import service
    row = {"id": 4, "status": "active", "config": {"mode": "sdk", "cli_name": "qoder", "allowed_tools": ["read"]}}
    monkeypatch.setattr(service, "get_layer", lambda _: row)
    monkeypatch.setattr(service, "get_workspace_layers", lambda _: [])
    runtime = SimpleNamespace(layer_id=4, layer_bound=True, backend="qoder")
    ctx = ExecutionContext(workspace_id=1)
    assert policies.live_ceiling(ctx, runtime) == ["read"]
    # 执行层停用 → 立即拒绝(有效性校验保留)
    row["status"] = "disabled"
    with pytest.raises(PermissionError, match="停用"):
        policies.live_ceiling(ctx, runtime)


def test_live_ceiling_allows_inherit_when_workspace_has_no_external_bindings(monkeypatch):
    """默认工作空间未绑定任何外部层时, Agent 模式应允许继承系统默认外部层, 不误报撤回。"""
    from backend.modules.mind.execution import service
    row = {"id": 6, "status": "active", "config": {"mode": "sdk", "cli_name": "qoder", "allowed_tools": ["read"]}}
    monkeypatch.setattr(service, "get_layer", lambda _: row)
    # 工作空间未绑定任何层
    monkeypatch.setattr(service, "get_workspace_layers",
                        lambda _: [])
    runtime = SimpleNamespace(layer_id=6, layer_bound=False, backend="qoder")
    # 不抛异常; bound=None → 仅用层自身 ceiling
    assert policies.live_ceiling(ExecutionContext(workspace_id=1), runtime) == ["read"]


def test_live_ceiling_still_revokes_when_other_external_layer_bound(monkeypatch):
    """执行层不按工作空间绑定: 无关绑定不影响本层生效(空间绑定概念已退役)。"""
    from backend.modules.mind.execution import service
    row = {"id": 6, "status": "active", "config": {"mode": "sdk", "cli_name": "qoder", "allowed_tools": ["read"]}}
    monkeypatch.setattr(service, "get_layer", lambda _: row)
    monkeypatch.setattr(service, "get_workspace_layers",
                        lambda _: [{"id": 9, "layer_type": "cli", "allowed_tools": []}])
    runtime = SimpleNamespace(layer_id=6, layer_bound=False, backend="qoder")
    assert policies.live_ceiling(ExecutionContext(workspace_id=1), runtime) == ["read"]


@pytest.mark.parametrize("transport", ["http", "sse", "streamable_http"])
def test_remote_mcp_without_trust_contract_cannot_connect(transport):
    from backend.modules.mind.execution.sdk_tools.external_tools import connection
    async def run():
        with pytest.raises(PermissionError, match="可信身份"):
            async with connection({"transport": transport, "url": "http://127.0.0.1"}, None, None):
                pytest.fail("禁止向未经治理的远端发起请求")
    asyncio.run(run())


def test_webfetch_reads_all_chunks_and_reports_truncation(monkeypatch):
    import aiohttp
    from backend.modules.mind.execution.sdk_tools.workspace_tools import fetch_public_url
    chunks = [b"first", b"second", b""]
    class Response:
        status = 200
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        def raise_for_status(self): pass
        @property
        def content(self): return self
        async def read(self, size): return chunks.pop(0)[:size]
    class Client:
        def __init__(self, *args, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        def get(self, *args, **kwargs): return Response()
    monkeypatch.setattr(aiohttp, "TCPConnector", lambda **kwargs: None)
    monkeypatch.setattr(aiohttp, "ClientSession", Client)
    assert asyncio.run(fetch_public_url("https://example.com")) == {"text": "firstsecond", "truncated": False}
    chunks[:] = [b"x" * 80_000, b"y" * 30_000]
    result = asyncio.run(fetch_public_url("https://example.com"))
    assert len(result["text"]) == 100_000 and result["truncated"]


def test_bash_nonzero_is_mcp_error(monkeypatch):
    from backend.modules.mind.execution.sdk_tools import workspace_tools
    from backend.modules.platform.services.sandbox_executor import SessionToolSandbox
    monkeypatch.setattr(workspace_tools, "make_tool", lambda b, n, d, s, h, **kw: h)
    monkeypatch.setattr(workspace_tools, "make_server", lambda b, n, tools: tools)
    async def run(*args):
        return {"exit_code": 7, "stderr": "failed", "stdout": ""}
    monkeypatch.setattr(SessionToolSandbox, "run", run)
    runtime = SimpleNamespace(policy=SimpleNamespace(standard=["bash"]))
    handler = workspace_tools.build_workspace_server("qoder", runtime)[0]
    assert asyncio.run(handler({"command": "exit 7"}))["isError"]


def test_live_sdk_process_cannot_be_released(tmp_path):
    runtime = sessions.SessionWorkspace("a" * 32, "b" * 32, tmp_path, None, None,
                                        sdk_pid=os.getpid(), sdk_start=sessions.process_identity(os.getpid()))
    with pytest.raises(RuntimeError, match="仍然存活"):
        runtime.confirm_stopped()
    assert runtime.unsafe


@pytest.mark.parametrize("system,binding_source", [(False, 2), (False, 0), (True, 2)])
def test_binding_cannot_escape_domain(monkeypatch, system, binding_source):
    from backend.modules.mind.execution import resource_guard
    # 域判定口径 = 工具授权（system 组），不再看 as_bot_key 哨兵
    tools = {"mcp": {"system": ["system_usage"]}} if system else {}
    policy = policies.compile_policy({"as_bot_key": "test", "tools": tools})
    ctx = ExecutionContext(datasource_id=0 if system else 1,
                           extra={"secure_runtime": SimpleNamespace(policy=policy)})
    monkeypatch.setattr(resource_guard, "execute_query", lambda *a, **kw: {"datasource_id": binding_source})
    with pytest.raises(PermissionError):
        resource_guard.validate_binding(ctx, SimpleNamespace(model_id=3, datasource_id=binding_source))


@pytest.fixture
def datasource_scope(monkeypatch):
    from backend.modules.mind.execution import resource_guard as guard
    from backend.core.role_service import role_service
    # 纯角色裁决: 数据源可用集 = 用户角色授权(state["user"]); 工作空间不再参与裁决。
    state = {"user": [7, 8], "queries": [], "kbs": []}

    def query(sql, params=(), **kwargs):
        state["queries"].append((sql, params))
        if "adh_knowledge_bases" in sql:
            assert "workspace_ids" not in sql and "workspace_id IN" not in sql
            assert params == (4,) and "status='active'" in sql
            # 行默认补齐 kb_type：绑定校验现在要按检索通道裁决（未登记类型 = 拒），
            # 这里模拟的是真实表（kb_type 是实列且有默认值），不得让每个用例各自重抄
            return [{"kb_type": "qmind", "name": f"kb-{r.get('id')}", **r} for r in state["kbs"]]
        if "FROM adh_datasources" in sql:
            # 供 _resolve_authorized_source / list_datasources 投影：按传入 id 返回业务名+方言。
            return [{"id": i, "name": f"ds-{i}", "db_type": "mysql"} for i in params]
        raise AssertionError(f"意外的查询: {sql}")

    monkeypatch.setattr(guard, "execute_query", query)
    monkeypatch.setattr(role_service, "get_user_allowed_datasources", lambda uid, ws: state["user"])

    def context(selected=7, role="admin", key="test", system=False):
        tools = {"mcp": {"system": ["system_usage"]}} if system else {}
        policy = policies.compile_policy({"as_bot_key": key,
                                          "knowledge_base_ids": [4], "tools": tools})
        ctx = ExecutionContext(user_id=1, user_role=role, workspace_id=3, datasource_id=selected,
                               extra={"as_bot_key": key, "secure_runtime": SimpleNamespace(policy=policy, tool_tasks=set())})
        return ctx, policy

    return guard, state, context


@pytest.mark.parametrize("selected", [7, 8])
def test_as_bot_source_within_role_grant_preserved(datasource_scope, selected):
    """AS-BOT 不持有数据源边界：会话源只要在用户角色授权集内即保留。"""
    guard, state, context = datasource_scope
    ctx, policy = context(selected)
    guard.bind_resources(ctx, policy)
    assert ctx.datasource_id == selected
    assert ctx.extra["bound_knowledge_base_ids"] == [4]


def test_source_outside_role_grant_rejected_without_switching(datasource_scope):
    """会话已选源不在用户角色授权集内 → 拒绝且不静默切换到其他源。"""
    guard, state, context = datasource_scope
    ctx, policy = context(9)
    with pytest.raises(PermissionError, match="当前用户"):
        guard.bind_resources(ctx, policy)
    assert ctx.datasource_id == 9


@pytest.mark.parametrize("user,role,expected", [
    ([7], "admin", 7),        # 角色授权唯一源 → 自动选定
    ([8], "analyst", 8),
    ([7, 8], "admin", 0),     # 多源不猜，等待会话选择
    ([], "admin", 0),         # admin 空授权 fail-closed（不 bypass）
    ([], "analyst", 0),
])
def test_auto_select_only_unique_authorized_source(datasource_scope, user, role, expected):
    guard, state, context = datasource_scope
    state.update(user=user)
    ctx, policy = context(0, role)
    guard.bind_resources(ctx, policy)
    assert ctx.datasource_id == expected


def test_user_grants_still_required_for_inherited_source(datasource_scope):
    guard, state, context = datasource_scope
    state["user"] = []
    ctx, policy = context(7, "analyst")
    with pytest.raises(PermissionError, match="当前用户"):
        guard.bind_resources(ctx, policy)


def test_admin_empty_grants_fail_closed(datasource_scope):
    """admin 不 bypass 纯角色裁决：角色授权为空时，已选源同样被拒（fail-closed）。"""
    guard, state, context = datasource_scope
    state["user"] = []
    ctx, policy = context(7, "admin")
    with pytest.raises(PermissionError, match="当前用户"):
        guard.bind_resources(ctx, policy)
    assert ctx.datasource_id == 7


def test_system_scope_still_inherits_business_sources(datasource_scope):
    """能力叠加（域规则更新）：system 能力不屏蔽业务数据源继承，只附加系统资源面。"""
    guard, state, context = datasource_scope
    ctx, policy = context(7, system=True)
    guard.bind_resources(ctx, policy)
    assert ctx.datasource_id == 7  # 角色授权内保留，不再切系统域独立


def test_business_scope_inherits_role_granted_sources(datasource_scope):
    """未授权 system 组即纯业务域：会话源在角色授权集内正常继承（域边界由工具授权承担）。"""
    guard, state, context = datasource_scope
    ctx, policy = context(8)
    guard.bind_resources(ctx, policy)
    assert ctx.datasource_id == 8


@pytest.mark.parametrize("tool", ["get_metrics", "run_semantic_query", "knowledge_search", "execute_sql", "check_sql"])
def test_ambiguous_scope_requires_session_selection(datasource_scope, tool):
    guard, state, context = datasource_scope
    ctx, _ = context(0)
    with pytest.raises(PermissionError, match="选择"):
        guard.validate_tool_resources(ctx, f"mcp__datahub_semantic__{tool}", {})


@pytest.mark.parametrize("tool", ["run_semantic_query", "get_metrics", "knowledge_search"])
def test_aggregate_global_site_allows_self_resolving_tools(datasource_scope, tool, monkeypatch):
    """全球（聚合态）会话：ctx.datasource_id 合法为 0，逐站编排工具不得被“请先在会话
    中选择”死胡同闸门先于 handler 拦掉（历史缺陷：明明赋了数据源权限却取不了数，
    带 site 的 run_semantic_query / get_metrics 在网关就被退回）。

    放行不等于放宽越权：生效源仍由 handler 内 _resolve_datasource_arg 仅在授权集
    内解析 + validate_binding fail-closed 兜底。
    """
    from backend.core import site_service
    guard, state, context = datasource_scope
    state["kbs"] = [{"id": 4}]   # knowledge_search 需绑定校验通过
    ctx, _ = context(0)
    ctx.extra["site_code"] = "global"
    monkeypatch.setattr(site_service, "is_aggregate_site", lambda ref: str(ref or "") == "global")
    guard.validate_tool_resources(ctx, f"mcp__datahub_semantic__{tool}", {})  # 不抛异常 = 放行


def test_aggregate_global_site_still_requires_source_for_raw_sql(datasource_scope, monkeypatch):
    """聚合态下 execute_sql/check_sql 仍需单一具体源：未带 site/datasource 时闸门保留，
    但文案引导用 site/datasource 逐站，而不是“去会话选”死胡同（裸 SQL 无法“全球”执行）。"""
    from backend.core import site_service
    guard, state, context = datasource_scope
    ctx, _ = context(0)
    ctx.extra["site_code"] = "global"
    monkeypatch.setattr(site_service, "is_aggregate_site", lambda ref: str(ref or "") == "global")
    with pytest.raises(PermissionError, match="site/datasource"):
        guard.validate_tool_resources(ctx, "mcp__datahub_query__execute_sql", {})


def test_role_grant_revocation_applies_to_existing_and_new_instances(datasource_scope):
    """角色授权撤回后：已存在与新建立的会话实例都重新裁决并拒绝（不缓存旧授权）。"""
    guard, state, context = datasource_scope
    first, p1 = context(7)
    second, p2 = context(7)
    guard.bind_resources(first, p1)
    guard.bind_resources(second, p2)
    state["user"] = [8]
    for ctx, policy in ((first, p1), (second, p2), context(7)):
        with pytest.raises(PermissionError, match="当前用户"):
            guard.bind_resources(ctx, policy)


def test_binding_resolution_rechecks_inherited_authorization(datasource_scope):
    guard, state, context = datasource_scope
    ctx, _ = context(7)
    guard.validate_binding(ctx, SimpleNamespace(model_id=3, datasource_id=7))
    state["user"] = []
    with pytest.raises(PermissionError, match="当前用户"):
        guard.validate_binding(ctx, SimpleNamespace(model_id=3, datasource_id=7))


def test_cross_site_effective_source_authorized_passes(datasource_scope):
    """跨站编排：会话绑在 7 站、本次生效源为授权集内的 8 站 → 不误拒（按生效源比对绑定）。"""
    guard, state, context = datasource_scope
    ctx, _ = context(7)
    guard.validate_binding(ctx, SimpleNamespace(model_id=3, datasource_id=8), 8)
    assert ctx.datasource_id == 7  # 不静默改会话生效源


def test_cross_site_effective_source_outside_grant_rejected(datasource_scope):
    """生效源不在角色授权集内 → fail-closed 拒绝，不因调用方声明了源就放行。"""
    guard, state, context = datasource_scope
    ctx, _ = context(7)
    with pytest.raises(PermissionError, match="已授权范围"):
        guard.validate_binding(ctx, SimpleNamespace(model_id=3, datasource_id=9), 9)


def test_effective_source_zero_falls_back_to_session_source(datasource_scope):
    """未传生效源（0）时行为与旧口径一致：仍按会话源裁决。"""
    guard, state, context = datasource_scope
    ctx, _ = context(7)
    with pytest.raises(PermissionError, match="不属于当前会话"):
        guard.validate_binding(ctx, SimpleNamespace(model_id=3, datasource_id=8), 0)


def test_aggregate_session_binding_in_grant_passes(datasource_scope):
    """聚合态会话（会话源=0，全部站点）不得把 0 当成“对象属于别的源”。

    历史缺陷（会话 1783069459339）：聚合态 `session_source_for_site('global')` 恒 0，
    旧判据 `if not source` 直接拒，连不归属任何站点的跨站聚合仓（云平台 ES）都查 不了；
    而同一请求上一步的 `resolve_binding(obj, 0)` 探针已经证明“绑定就在这里”。
    现在改按**绑定事实**裁决：绑定落角色授权集内即放行。
    """
    guard, state, context = datasource_scope
    ctx, _ = context(0)
    guard.validate_binding(ctx, SimpleNamespace(model_id=3, datasource_id=7))
    assert ctx.datasource_id == 0   # 不得静默把聚合态会话钉到某个源


def test_aggregate_session_binding_outside_grant_rejected(datasource_scope):
    """聚合态同样 fail-closed：绑定源不在授权集（或绑定源为 0）一律拒。"""
    guard, state, context = datasource_scope
    ctx, _ = context(0)
    with pytest.raises(PermissionError, match="不属于当前会话"):
        guard.validate_binding(ctx, SimpleNamespace(model_id=3, datasource_id=9))
    with pytest.raises(PermissionError, match="不属于当前会话"):
        guard.validate_binding(ctx, SimpleNamespace(model_id=3, datasource_id=0))


@pytest.mark.parametrize("args", [{}, {"datasource_id": None}, {"datasource_id": 7}])
def test_tool_source_optional_null_uses_confirmed_scope(datasource_scope, args):
    guard, state, context = datasource_scope
    state["user"] = [7]     # 角色授权唯一源 → 自动确认作用域
    ctx, _ = context(0)
    result = guard.validate_tool_resources(ctx, "mcp__datahub_query__execute_sql", args)
    assert ctx.datasource_id == 7 and result["datasource_id"] == 7
    assert args == {} or args["datasource_id"] in (None, 7)


def test_tool_selects_source_by_authorized_name(datasource_scope):
    # 多源场景：LLM 用业务名在角色授权集(=[7,8])内选源，服务端解析 name→id 作生效源
    guard, state, context = datasource_scope
    ctx, _ = context(7)
    result = guard.validate_tool_resources(ctx, "mcp__datahub_query__execute_sql", {"datasource": "ds-8"})
    assert ctx.datasource_id == 8 and result["datasource_id"] == 8
    assert "datasource" not in result  # 名字解析后不残留于参数


def test_tool_rejects_unknown_datasource_name(datasource_scope):
    # 未授权/不存在的源名 → 可操作错误含候选名，供 LLM 问用户；不改写会话源
    guard, state, context = datasource_scope
    ctx, _ = context(7)
    with pytest.raises(PermissionError, match="可用数据源"):
        guard.validate_tool_resources(ctx, "mcp__datahub_query__execute_sql", {"datasource": "nope"})
    assert ctx.datasource_id == 7


def test_tool_fanout_names_stay_within_role_grant(datasource_scope):
    """扇出（多站一次调用）：清单内每个源名都在角色授权集内解析，但不回写会话生效源。

    一次批量查询不应改变会话范围；越权源名必须显式拒（不静剔除），
    且聚合态/未选定会话源时不得再被"请先选择数据源"闸门拦死（那会让扇出形同虚设）。"""
    guard, state, context = datasource_scope
    ctx, _ = context(7)
    result = guard.validate_tool_resources(
        ctx, "mcp__datahub_query__execute_sql", {"sql": "SELECT 1", "datasources": ["ds-8", "ds-7"]})
    assert ctx.datasource_id == 7, "扇出不改会话生效源"
    assert result["datasources"] == ["ds-8", "ds-7"], "清单原样交给 handler 解析"
    assert "datasource" not in result


def test_tool_fanout_allowed_without_session_source_in_aggregate_site(datasource_scope):
    """全球聚合态会话（生效源 0 + 多授权源）带扇出清单 → 放行，由 handler 逐站在授权集内解析。"""
    guard, state, context = datasource_scope
    ctx, _ = context(0)
    ctx.extra["site_code"] = "global"
    result = guard.validate_tool_resources(
        ctx, "mcp__datahub_query__execute_sql", {"sql": "SELECT 1", "datasources": ["ds-7", "ds-8"]})
    assert result["datasources"] == ["ds-7", "ds-8"]


def test_tool_fanout_rejects_unauthorized_name(datasource_scope):
    """清单里混入未授权/不存在的源名 → 可操作错误（含候选名），不静默丢掉那一站。"""
    guard, state, context = datasource_scope
    ctx, _ = context(7)
    with pytest.raises(PermissionError, match="可用数据源"):
        guard.validate_tool_resources(
            ctx, "mcp__datahub_query__execute_sql", {"datasources": ["ds-8", "nope"]})
    assert ctx.datasource_id == 7


def test_tool_fanout_over_limit_is_rejected_not_truncated(datasource_scope):
    """扇出上限 8：超限直接拒（宁拒不截断），避免一调 20 站把回合墙钟与远端并发打满。"""
    guard, state, context = datasource_scope
    ctx, _ = context(7)
    with pytest.raises(PermissionError, match="8 个"):
        guard.validate_tool_resources(
            ctx, "mcp__datahub_query__execute_sql",
            {"datasources": [f"ds-{i}" for i in range(7, 16)]})


def test_tool_ignores_numeric_datasource_id_uses_session(datasource_scope):
    # LLM 不再持有 id：数字 datasource_id（含越权 9）被忽略，以会话源为准
    guard, state, context = datasource_scope
    ctx, _ = context(7)
    result = guard.validate_tool_resources(ctx, "mcp__datahub_query__execute_sql", {"datasource_id": 9})
    assert ctx.datasource_id == 7 and result["datasource_id"] == 7


@pytest.mark.parametrize("workspaces", [[], [3], [0], "[]", "[3]", [9], "bad-json", None])
def test_bound_knowledge_base_ignores_legacy_workspace_binding(datasource_scope, workspaces):
    guard, state, context = datasource_scope
    state["kbs"] = [{"id": 4, "workspace_ids": workspaces}]
    ctx, _ = context(7)
    guard.validate_tool_resources(ctx, "mcp__datahub_semantic__knowledge_search", {"datasource_id": None})


@pytest.mark.parametrize("kbs", [[], [{"id": 9}], [{"id": 4}, {"id": 9}]])
def test_knowledge_scope_still_fail_closed(datasource_scope, kbs):
    guard, state, context = datasource_scope
    state["kbs"] = kbs
    ctx, _ = context(7)
    with pytest.raises(PermissionError):
        guard.validate_tool_resources(ctx, "mcp__datahub_semantic__knowledge_search", {})


def test_empty_knowledge_binding_never_inherits_all_kbs(datasource_scope):
    guard, state, context = datasource_scope
    ctx, policy = context(7)
    policy.as_bot["knowledge_base_ids"] = []
    with pytest.raises(PermissionError, match="未绑定知识库"):
        guard.validate_tool_resources(ctx, "mcp__datahub_semantic__knowledge_search", {})
    assert all("adh_knowledge_bases" not in sql for sql, _ in state["queries"])


def test_resource_scope_failure_keeps_actionable_safe_message(datasource_scope, monkeypatch):
    from backend.modules.mind.execution.sdk_tools import compat
    from backend.modules.mind.execution.sdk_tools.context import set_execution_context, ExecutionContextVar
    guard, state, context = datasource_scope
    ctx, _ = context(0)
    monkeypatch.setattr(compat, "load_sdk", lambda *a: SimpleNamespace(tool=lambda *a, **k: lambda h: h))
    monkeypatch.setattr(policies, "check_tool", lambda *a: ctx.extra["secure_runtime"])
    handler_called = []
    async def handler(args):
        handler_called.append(args)
    tool = compat.make_tool("qoder", "get_metrics", "指标", {}, handler)
    token = set_execution_context(ctx)
    try:
        result = asyncio.run(tool({}))
    finally:
        ExecutionContextVar.reset(token)
    assert result["isError"] and not handler_called
    assert "选择" in result["content"][0]["text"]
    assert "datasource_id" not in result["content"][0]["text"]


@pytest.fixture
def mysql_cleanup_session(tmp_path, monkeypatch):
    if os.getenv("ADH_TEST_AGENT_MYSQL") != "1":
        pytest.skip("需显式启用隔离测试记录的真实 MySQL 回归")
    from backend.common.db import execute_insert, execute_write, execute_query
    from backend.common import auth
    uid = 2**60 + uuid.uuid4().int % 10**10
    key = uuid.uuid4().hex
    monkeypatch.setattr("backend.common.config.ADH_WORKSPACES_DIR", str(tmp_path))
    node = sessions.storage_node(tmp_path)
    root = sessions.session_paths(tmp_path, key, 0, uid, create=True)
    (root / "workspace" / "example.txt").write_text("仅清理本测试目录")
    policy = policies.compile_policy({"as_bot_key": "cleanup-test", "tools": {}})
    monkeypatch.setattr(policies, "resolve_policy", lambda *a, **k: policy)
    monkeypatch.setattr(auth, "authorize_workspace", lambda *a: 0)
    cid = execute_insert("INSERT INTO adh_conversations (user_id,title,workspace_id,as_bot_key,messages) "
                         "VALUES (%s,'__cleanup_test__',0,'cleanup-test','[]')", (uid,))
    try:
        execute_write("INSERT INTO adh_agent_sessions (session_key,conversation_id,user_id,workspace_id,as_bot_key,backend,"
                      "storage_node,relative_dir,policy_hash,status) VALUES (%s,%s,%s,0,'cleanup-test','qoder',%s,%s,%s,'idle')",
                      (key, cid, uid, node, str(root.relative_to(tmp_path)), policy.digest))
        yield {"user_id": uid, "id": cid, "key": key, "root": root, "query": execute_query}
    finally:
        execute_write("DELETE FROM adh_agent_sessions WHERE session_key=%s AND user_id=%s", (key, uid))
        execute_write("DELETE FROM adh_conversations WHERE id=%s AND user_id=%s", (cid, uid))


def test_mysql_parallel_delete_cleans_once(mysql_cleanup_session, monkeypatch):
    from backend.modules.mind.api.chat import delete_conversation
    f = mysql_cleanup_session
    removed = []
    remove = sessions._remove_session_directory

    def tracked(path):
        removed.append(path)
        remove(path)

    monkeypatch.setattr(sessions, "_remove_session_directory", tracked)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: delete_conversation(f['id'], {'user_id': f['user_id']}), range(2)))
    assert all(result['success'] for result in results)
    assert len(removed) == 1 and not f['root'].exists()
    assert not f['query']("SELECT session_key FROM adh_agent_sessions WHERE conversation_id=%s", (f['id'],))
    assert not f['query']("SELECT id FROM adh_conversations WHERE id=%s", (f['id'],))


def test_mysql_failed_cleanup_blocks_resume_but_allows_delete_retry(mysql_cleanup_session, monkeypatch):
    from backend.modules.mind.api.chat import delete_conversation
    f = mysql_cleanup_session
    remove = sessions._remove_session_directory
    monkeypatch.setattr(sessions, "_remove_session_directory", Mock(side_effect=OSError("清理故障")))
    with pytest.raises(HTTPException) as error:
        delete_conversation(f['id'], {'user_id': f['user_id']})
    assert error.value.status_code == 503
    row = f['query']("SELECT status FROM adh_agent_sessions WHERE conversation_id=%s", (f['id'],), fetchone=True)
    assert row['status'] == 'deleting' and f['root'].exists()
    task = ExecutionTask(task_id=uuid.uuid4().hex, question="不允许恢复待删除会话", context=ExecutionContext(
        user_id=f['user_id'], user_role="admin", workspace_id=0,
        extra={"conversation_id": f['id'], "as_bot_key": "cleanup-test"}))
    with pytest.raises(HTTPException) as blocked:
        sessions.claim_session(task, "qoder", {})
    assert blocked.value.status_code == 409 and '删除' in blocked.value.detail
    monkeypatch.setattr(sessions, "_remove_session_directory", remove)
    assert delete_conversation(f['id'], {'user_id': f['user_id']})['success']
    assert not f['root'].exists()


def test_mysql_delete_and_claim_cannot_race(mysql_cleanup_session, monkeypatch):
    from threading import Event
    from backend.modules.mind.api.chat import delete_conversation
    f = mysql_cleanup_session
    entered, release = Event(), Event()
    remove = sessions._remove_session_directory

    def paused(path):
        entered.set()
        assert release.wait(15)
        remove(path)

    monkeypatch.setattr(sessions, "_remove_session_directory", paused)
    task = ExecutionTask(task_id=uuid.uuid4().hex, question="并发续聊", context=ExecutionContext(
        user_id=f['user_id'], user_role="admin", workspace_id=0,
        extra={"conversation_id": f['id'], "as_bot_key": "cleanup-test"}))
    with ThreadPoolExecutor(max_workers=2) as pool:
        deleting = pool.submit(delete_conversation, f['id'], {'user_id': f['user_id']})
        try:
            assert entered.wait(15)
            claiming = pool.submit(sessions.claim_session, task, "qoder", {})
        finally:
            release.set()
        assert deleting.result(timeout=15)['success']
        with pytest.raises(HTTPException) as denied:
            claiming.result(timeout=15)
    assert denied.value.status_code in (404, 409) and not f['root'].exists()


def test_mysql_clear_messages_resets_context_and_keeps_conversation_usable(mysql_cleanup_session):
    """清空 = 清理历史并重置模型上下文；会话保持 idle 可继续聊，不再被 closed 409 阻断。"""
    from backend.common.db import execute_write
    from backend.modules.mind.api.chat import update_conversation, UpdateConversationRequest
    f = mysql_cleanup_session
    # 存量旧行处于被误判的 closed，且残留可 resume 的 sdk_session_id
    execute_write("UPDATE adh_agent_sessions SET status='closed', sdk_session_id='old-sdk' WHERE session_key=%s", (f['key'],))
    update_conversation(f['id'], UpdateConversationRequest(messages=[]), {"user_id": f["user_id"]})
    row = f['query']("SELECT status, sdk_session_id, execution_token FROM adh_agent_sessions WHERE conversation_id=%s",
                     (f['id'],), fetchone=True)
    assert row['status'] == 'idle' and not row['sdk_session_id'] and not row['execution_token']
    conv = f['query']("SELECT messages FROM adh_conversations WHERE id=%s", (f['id'],), fetchone=True)
    assert conv['messages'] in ('[]', [])


def test_mysql_clear_messages_blocked_while_running(mysql_cleanup_session):
    """执行中不得清空：拒绝且不把 running 会话重置成 idle。"""
    from backend.common.db import execute_write
    from backend.modules.mind.api.chat import update_conversation, UpdateConversationRequest
    f = mysql_cleanup_session
    execute_write("UPDATE adh_agent_sessions SET status='running', execution_token=%s WHERE session_key=%s",
                  (uuid.uuid4().hex, f['key']))
    with pytest.raises(HTTPException) as error:
        update_conversation(f['id'], UpdateConversationRequest(messages=[]), {"user_id": f["user_id"]})
    assert error.value.status_code == 409 and '尚未停止' in error.value.detail
    row = f['query']("SELECT status FROM adh_agent_sessions WHERE conversation_id=%s", (f['id'],), fetchone=True)
    assert row['status'] == 'running'


def test_metadata_projection_excludes_physical_structure(monkeypatch):
    import json
    from backend.modules.mind.execution.sdk_tools import scoped_metadata
    calls = []
    def query(sql, params=(), **kw):
        calls.append((sql, params))
        if "adh_ontology_models" in sql:
            return [{"id": 3, "name": "订单模型", "status": "active", "kind": "business",
                     "datasource_id": 7, "deploy_sites": None, "json_content": {"objects": [
                {"key": "订单", "display_name": "订单", "primary_table": "secret_table", "properties": [
                    {"display_name": "金额", "column": "secret_col"}, {"column": "hidden_col"}]}]}}]
        return []
    monkeypatch.setattr(scoped_metadata, "execute_query", query)
    # 发现面不再展开全量属性；显式下钻仍必须剥掉物理列并保留业务属性名。
    result = scoped_metadata.execute("search_metadata", {"object_key": "订单"},
                                     ExecutionContext(datasource_id=7))
    # 口径（WS2 合并）：源本体已退役，可见域不再靠 SQL 里的 kind='source' IN 收口，
    # 改由 Python 按会话生效源(7)∩模型触达源判定；本例模型主源=7 故纳入。
    model_sql = next(c[0] for c in calls if "adh_ontology_models" in c[0])
    assert "kind = 'source'" not in model_sql
    assert "deploy_sites" in model_sql and "datasource_id" in model_sql
    assert "金额" in json.dumps(result, ensure_ascii=False)
    assert "secret" not in json.dumps(result) and "hidden_col" not in json.dumps(result)


def test_list_datasources_projection_returns_authorized_names_no_id(monkeypatch):
    from backend.modules.mind.execution.sdk_tools import scoped_metadata
    seen = {}
    def query(sql, params=(), **kw):
        seen["sql"], seen["params"] = sql, params
        return [{"name": "ds-7", "db_type": "mysql"}, {"name": "ds-8", "db_type": "doris"}]
    monkeypatch.setattr(scoped_metadata, "execute_query", query)
    ctx = ExecutionContext(datasource_id=7, extra={"as_bot_key": "test", "available_datasource_ids": [7, 8]})
    result = scoped_metadata.execute("list_datasources", {}, ctx)
    assert seen["params"] == (7, 8) and "FROM adh_datasources" in seen["sql"]
    assert result["datasources"] == [{"name": "ds-7", "db_type": "mysql"}, {"name": "ds-8", "db_type": "doris"}]
    assert all("id" not in d for d in result["datasources"])  # 守 §7：不回传 id


def test_scoped_metadata_aggregate_global_not_blocked_and_includes_authorized_sites(monkeypatch):
    """聚合态（全球）会话下投影不得硬拒（与 resource_guard 闸门修复同一口径），
    业务本体纳入范围 = 授权集内具体站点（available_datasource_ids），不越权。"""
    from backend.core import site_service
    from backend.modules.mind.execution.sdk_tools import scoped_metadata
    monkeypatch.setattr(site_service, "is_aggregate_site", lambda ref: str(ref or "") == "global")
    calls = []
    def query(sql, params=(), **kw):
        calls.append((sql, tuple(params)))
        if "adh_ontology_models" in sql:
            # 业务本体主源=7（属于授权站 7/8 之一）→ 聚合态下应被纳入
            return [{"id": 9, "name": "ARMS RUM 观测本体", "status": "active", "kind": "business",
                     "datasource_id": 7, "deploy_sites": None, "json_content": {"objects": [
                {"key": "rum_event", "display_name": "事件"}]}}]
        if "adh_metrics" in sql:
            return [{"bound_object_key": "rum_event", "name": "事件数", "name_en": "",
                     "aliases": [], "description": "", "unit": ""}]
        if "adh_dimensions" in sql:
            return []
        return []
    monkeypatch.setattr(scoped_metadata, "execute_query", query)
    # 聚合态：datasource_id=0、site=global，授权集含两个具体站 7/8
    ctx = ExecutionContext(datasource_id=0, extra={"site_code": "global", "available_datasource_ids": [7, 8]})
    result = scoped_metadata.execute("get_metrics", {"keyword": "事件"}, ctx)  # keyword 必填
    # 不再抛 PermissionError；模型可见域改为 Python 按触达源∩授权集(7/8)判定，SQL 不再带 datasource IN 参
    model_sql, model_params = next(c for c in calls if "adh_ontology_models" in c[0])
    assert model_params == () and "kind = 'source'" not in model_sql
    # 授权站 7 的业务本体已纳入（rum_event 目录非空）
    assert any(o["object"] == "rum_event" for o in result["objects"])
    # 返体含聚合注记（未建模≠无数据、逐站取数）
    assert "聚合态" in (result.get("note") or "")


def test_scoped_metadata_unselected_source_sees_authorized_business_models(monkeypatch):
    """站点是**偏好**不是权限边界：非聚合、未选源但有角色授权集时，授权集内业务本体必须可见。

    回归（侧边 AS-BOT「对比两个本体」）：旧实现 src_ids=[datasource_id or 0]=[0]，角色已授权的
    业务本体被整体排除，只回系统本体并标 incomplete_scope；而“读本体模型定义”不是取数，
    不该由会话站点拦截（waker-datasource-domain §1：站点是授权集的派生视图，不是第二套裁决）。
    """
    from backend.core import site_service
    from backend.modules.mind.execution.sdk_tools import scoped_metadata
    monkeypatch.setattr(site_service, "is_aggregate_site", lambda ref: False)

    def query(sql, params=(), **kw):
        if "adh_ontology_models" in sql:
            return [{"id": 9, "name": "联耀业务本体", "status": "active", "kind": "business",
                     "datasource_id": 7, "deploy_sites": None, "json_content": {"objects": [
                {"key": "case_order", "display_name": "案例订单"}]}}]
        return []

    monkeypatch.setattr(scoped_metadata, "execute_query", query)
    ctx = ExecutionContext(datasource_id=0, extra={"site_code": "", "available_datasource_ids": [7, 8]})
    result = scoped_metadata.execute("search_metadata", {"query": "案例"}, ctx)
    assert any(o["object_key"] == "case_order" for o in result["objects"])
    # 目录按授权集是全的，不得再标「目录不完整」（留着等于继续教模型目录不全）
    assert "incomplete_scope" not in result


def test_scoped_metadata_source_outside_authorization_still_excluded(monkeypatch):
    """可见域放宽到角色授权集，但授权集**外**的源仍必须排除 —— 不放大任何权限。"""
    from backend.core import site_service
    from backend.modules.mind.execution.sdk_tools import scoped_metadata
    monkeypatch.setattr(site_service, "is_aggregate_site", lambda ref: False)

    def query(sql, params=(), **kw):
        if "adh_ontology_models" in sql:
            return [{"id": 9, "name": "别站本体", "status": "active", "kind": "business",
                     "datasource_id": 99, "deploy_sites": None, "json_content": {"objects": [
                {"key": "other", "display_name": "别站对象"}]}}]
        return []

    monkeypatch.setattr(scoped_metadata, "execute_query", query)
    ctx = ExecutionContext(datasource_id=0, extra={"site_code": "", "available_datasource_ids": [7, 8]})
    result = scoped_metadata.execute("search_metadata", {}, ctx)
    assert not any(o["object_key"] == "other" for o in result["objects"])


def test_scoped_metadata_empty_authorization_still_fail_closed(monkeypatch):
    """授权集为空必须硬拒（fail-closed），不得把「没有授权」当成「看得到全部」。"""
    from backend.core import site_service
    from backend.modules.mind.execution.sdk_tools import scoped_metadata
    monkeypatch.setattr(site_service, "is_aggregate_site", lambda ref: False)
    ctx = ExecutionContext(datasource_id=0, extra={"site_code": "", "available_datasource_ids": []})
    with pytest.raises(PermissionError, match="数据源"):
        scoped_metadata.execute("get_metrics", {"keyword": "事件"}, ctx)


def test_catalog_strip_physical_ids_keeps_modeling_columns():
    from backend.modules.mind.execution.sdk_tools.catalog_tools import _strip_physical_ids
    data = {"tables": [{"id": 1, "datasource_id": 7, "table_name": "t_case", "table_comment": "案件"}],
            "columns": [{"id": 2, "datasource_id": 7, "column_name": "amount", "data_type": "decimal"}]}
    out = _strip_physical_ids(data)
    assert "datasource_id" not in out["tables"][0] and "id" not in out["tables"][0]
    assert out["tables"][0]["table_name"] == "t_case"
    assert out["columns"][0]["column_name"] == "amount" and out["columns"][0]["data_type"] == "decimal"


def test_tool_error_branches_all_pass_outbound_guard():
    """工具错误下发 LLM 前必须出站收口（护栏 §7）。

    历史缺陷：compat.guarded 的 `isError` 归一化分支直接 `return {"isError": True, ...}`
    绕开 `assert_no_sensitive`，于是 handler 塞进 error 的数据库原始报错
    （`Unknown column 'metric_name' in 'field list'`）把物理列名直接暴露给了 LLM。
    本用例用 AST 锁住“任何 isError 返回都必须经守卫”，新增错误分支漏接即失败。
    """
    import ast
    from pathlib import Path

    src = (Path(__file__).resolve().parent.parent
           / "backend/modules/mind/execution/sdk_tools/compat.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    guarded = next(n for n in ast.walk(tree)
                   if isinstance(n, ast.AsyncFunctionDef) and n.name == "guarded")

    def _text_node(node: ast.Dict):
        vals = dict(zip([k.value for k in node.keys if isinstance(k, ast.Constant)], node.values))
        content = vals.get("content")
        if isinstance(content, ast.List) and content.elts and isinstance(content.elts[0], ast.Dict):
            block = content.elts[0]
            bvals = dict(zip([k.value for k in block.keys if isinstance(k, ast.Constant)],
                             block.values))
            return bvals.get("text")
        return None

    guarded_calls = [c for c in ast.walk(guarded)
                     if isinstance(c, ast.Call) and getattr(c.func, "id", "") == "assert_no_sensitive"]
    offenders = []
    for node in ast.walk(guarded):
        if not isinstance(node, ast.Return) or not isinstance(node.value, ast.Dict):
            continue
        keys = [k.value for k in node.value.keys if isinstance(k, ast.Constant)]
        if "isError" not in keys:
            continue
        text = _text_node(node.value)
        if isinstance(text, ast.Constant):
            continue  # 写死的文案无动态信息，不需守卫
        if not any(getattr(c, "lineno", 0) <= node.lineno <= getattr(c, "end_lineno", 0)
                   for c in guarded_calls):
            offenders.append(node.lineno)
    assert not offenders, (
        f"compat.guarded 第 {offenders} 行把动态错误文本未经 assert_no_sensitive 下发，会泄露物理结构")


def test_knowledge_proposal_errors_pass_outbound_guard(monkeypatch):
    """知识更新提议工具的错误分支必须能安全下发（护栏 §7）。

    提议工具是 LLM 唯一能主动“写企业知识”的入口，它的错误一旦原样回显
    （驱动报错里的物理列名/表名），模型就能借失败信息探 schema。本用例证明
    这个工具的结果确实经出站守卫：干净的错误原样通过，含结构信息的被拒。
    """
    from backend.common.auth import resolve_execution_owner  # noqa: F401
    from backend.core import perm_link
    from backend.modules.catalog.services import knowledge_update_service as kus
    from backend.modules.mind.execution import function_tools, outbound_guard
    from backend.modules.mind.execution.sdk_tools import context as sdk_context

    monkeypatch.setattr(
        sdk_context, "get_execution_context",
        lambda: SimpleNamespace(user_id=2, workspace_id=3, extra={}))
    monkeypatch.setattr(function_tools, "_identity", lambda: {"user_id": 2})
    monkeypatch.setattr(perm_link, "require_write_perm", lambda *a, **k: None)

    # 1) 干净的业务错误：原样下发（不把“能解释给用户”的建议也当成敏感信息 吞掉）
    monkeypatch.setattr(kus, "create_proposal", lambda **k: (_ for _ in ()).throw(
        ValueError("target_type 不合法，应为 ['kb_doc', 'scenario', 'ontology_object']")))
    clean = function_tools._create_knowledge_proposal({"target_type": "x", "title": "t"})
    assert clean.get("isError") is True
    assert outbound_guard.assert_no_sensitive(clean) is clean

    # 2) 驱动报错（含物理结构）：守卫必须拒发，不得把原文交给模型
    monkeypatch.setattr(kus, "create_proposal", lambda **k: (_ for _ in ()).throw(
        ValueError("Unknown column 'kw_title' in 'field list'")))
    leaky = function_tools._create_knowledge_proposal({"target_type": "kb_doc", "title": "t"})
    guarded = outbound_guard.assert_no_sensitive(leaky)
    assert guarded.get("isError") is True
    assert "raw_db_error" in guarded["content"][0]["text"]
    assert "kw_title" not in guarded["content"][0]["text"]


def test_vis_component_projection_strips_credential_keys():
    """字模下发视图必须剥掉凭据键（地图瓦片字模的 apiKey 曾让整条结果被出站守卫拒发）。

    历史缺陷（2026-11-17）：list_vis_components 全量把 style_config 原样下发，map_tile
    字模带 `apiKey` 配置位 → outbound_guard 命中 sensitive_field 拒**整条**结果（带
    category 过滤却通过），AI 侧表现为"字模列表时好时坏"。守卫黑名单不为此放水
    （security-guardrails §7），在投影处剥离。
    """
    import json

    from backend.modules.mind.execution.outbound_guard import find_sensitive_hits
    from backend.modules.mind.execution.sdk_tools.screen_tools import (
        _public_vis_component, _public_vis_value)

    raw = {"style_config": {"tileUrl": "https://t/{z}", "apiKey": "", "nested": [{"token": "x"}]}}
    # 先证明这条用例真能抓到原缺陷（否则下面的断言可能只是空过）
    assert find_sensitive_hits(json.dumps(raw, ensure_ascii=False)) == ["sensitive_field"]
    cleaned = _public_vis_value(raw)
    assert "apiKey" not in json.dumps(cleaned) and "token" not in json.dumps(cleaned)
    # 视觉配置照常下发（剥的是凭据键，不是把字模配置清空）
    assert cleaned["style_config"]["tileUrl"] == "https://t/{z}"
    assert find_sensitive_hits(json.dumps(cleaned, ensure_ascii=False)) == []
    assert "apiKey" not in json.dumps(_public_vis_component({"id": 95, **raw}), ensure_ascii=False)


def test_list_vis_components_result_passes_outbound_guard():
    """真实字模库全量结果必须能过出站守卫（含地图瓦片等所有在用字模）。"""
    import asyncio

    from backend.modules.mind.execution.outbound_guard import find_sensitive_hits
    from backend.modules.mind.execution.sdk_tools.screen_tools import list_vis_components

    try:
        res = asyncio.run(list_vis_components({}))
    except Exception as exc:  # noqa: BLE001 — 元数据库不可达（CI 无库）时跳过
        pytest.skip(f"字模库不可达: {exc}")
    txt = "".join(b.get("text", "") for b in res.get("content") or [])
    assert find_sensitive_hits(txt) == [], "字模全量下发含凭据/内部标识键，会被出站守卫整条拒发"
    # 凭据**键**不得出现：天地图的 tileUrl 模板里保留 `{apiKey}` 占位符（无值，不是凭据），
    # 用于告诉调用方该瓦片需要额外配置，不应被当成泄露
    assert '"apiKey"' not in txt


def test_as_bot_can_write_sql_detection():
    from backend.modules.mind.execution.sdk_tools.compat import _as_bot_can_write_sql
    sql = SimpleNamespace(policy=SimpleNamespace(allowed=frozenset({"mcp__datahub_query__execute_sql"})))
    sem = SimpleNamespace(policy=SimpleNamespace(allowed=frozenset({"mcp__datahub_semantic__get_metrics"})))
    assert _as_bot_can_write_sql(sql) is True
    assert _as_bot_can_write_sql(sem) is False
    assert _as_bot_can_write_sql(None) is False


def test_sql_capable_as_bot_metadata_tools_bypass_projection(monkeypatch):
    import asyncio
    import json
    from backend.modules.mind.execution.sdk_tools import compat, scoped_metadata
    from backend.modules.mind.execution.sdk_tools.context import set_execution_context, ExecutionContextVar, ExecutionContext
    called = {"handler": 0, "projection": 0}

    async def physical_handler(args):
        called["handler"] += 1
        return {"content": [{"type": "text", "text": json.dumps({"columns": [{"column_name": "amount"}]})}]}

    def fake_execute(name, args, ctx):
        called["projection"] += 1
        return {"objects": []}

    monkeypatch.setattr(scoped_metadata, "execute", fake_execute)
    monkeypatch.setattr(compat, "load_sdk", lambda *a: SimpleNamespace(tool=lambda *x, **k: (lambda h: h)))
    monkeypatch.setattr("backend.modules.mind.execution.tool_policy.check_tool", lambda *a: None)
    monkeypatch.setattr("backend.modules.mind.execution.resource_guard.validate_tool_resources", lambda *a: a[2])

    def run(allowed):
        runtime = SimpleNamespace(policy=SimpleNamespace(allowed=allowed), tool_tasks=set())
        ctx = ExecutionContext(user_id=1, user_role="admin", workspace_id=3, datasource_id=7,
                               extra={"as_bot_key": "test", "secure_runtime": runtime})
        tool = compat.make_tool("qoder", "get_table_schema", "desc", {}, physical_handler,
                                qualified_name="mcp__datahub_catalog__get_table_schema")
        tok = set_execution_context(ctx)
        try:
            asyncio.run(tool({"table_name": "t"}))
        finally:
            ExecutionContextVar.reset(tok)

    run(frozenset({"mcp__datahub_query__execute_sql"}))          # 可写 SQL → 物理 handler
    assert called["handler"] == 1 and called["projection"] == 0
    run(frozenset({"mcp__datahub_semantic__get_metrics"}))       # 语义层 → 本体投影
    assert called["projection"] == 1 and called["handler"] == 1


def test_system_scope_as_bot_metadata_tools_bypass_projection(monkeypatch):
    """系统能力面（授权 system 工具组）必须能读物理元数据 —— 读 catalog 不等于执行 SQL。

    历史缺陷（会话 1783069459411）：判据只看「能不能写 SQL」，admin（system 组已授权、
    query 组为空）被归成语义层，search_metadata / get_table_schema 全被换成业务本体投影，
    查物理表名在业务投影里查不到 → 元数据能力「凭空消失」，本体建模也做不了。
    """
    import asyncio
    import json
    from backend.modules.mind.execution.sdk_tools import compat, scoped_metadata
    from backend.modules.mind.execution.sdk_tools.context import set_execution_context, ExecutionContextVar, ExecutionContext
    called = {"handler": 0, "projection": 0}

    async def physical_handler(args):
        called["handler"] += 1
        return {"content": [{"type": "text", "text": json.dumps({"columns": [{"column_name": "amount"}]})}]}

    def fake_execute(name, args, ctx):
        called["projection"] += 1
        return {"objects": []}

    monkeypatch.setattr(scoped_metadata, "execute", fake_execute)
    monkeypatch.setattr(compat, "load_sdk", lambda *a: SimpleNamespace(tool=lambda *x, **k: (lambda h: h)))
    monkeypatch.setattr("backend.modules.mind.execution.tool_policy.check_tool", lambda *a: None)
    monkeypatch.setattr("backend.modules.mind.execution.resource_guard.validate_tool_resources", lambda *a: a[2])

    def run(allowed, selection):
        runtime = SimpleNamespace(policy=SimpleNamespace(allowed=allowed, selection=selection),
                                  tool_tasks=set())
        ctx = ExecutionContext(user_id=1, user_role="admin", workspace_id=3, datasource_id=7,
                               extra={"as_bot_key": "test", "secure_runtime": runtime})
        tool = compat.make_tool("qoder", "get_table_schema", "desc", {}, physical_handler,
                                qualified_name="mcp__datahub_catalog__get_table_schema")
        tok = set_execution_context(ctx)
        try:
            asyncio.run(tool({"table_name": "t"}))
        finally:
            ExecutionContextVar.reset(tok)

    # 系统能力面（无 execute_sql）→ 物理 handler
    run(frozenset({"mcp__datahub_system__system_overview"}), {"system": ["system_overview"]})
    assert called["handler"] == 1 and called["projection"] == 0
    # 纯语义层（无 system 组、无 execute_sql）→ 仍走投影，护栏 §6 防线不变
    run(frozenset({"mcp__datahub_semantic__get_metrics"}), {"semantic": ["get_metrics"]})
    assert called["projection"] == 1 and called["handler"] == 1
    # 无 selection 属性的替身按「无系统能力」处理（fail-closed）
    run(frozenset({"mcp__datahub_semantic__get_metrics"}), None)
    assert called["projection"] == 2 and called["handler"] == 1


def test_projection_channel_states_no_physical_schema(monkeypatch):
    """投影通道下 get_table_schema 必须显式说明「没有物理表结构」，不得静默回空对象列表。

    旧实现把 table_name 当关键词找本体对象，返回 {"objects":[], "view":"business_ontology"}
    —— 工具名与返回完全不匹配，模型据此认定元数据工具不可用。
    """
    from backend.core import site_service
    from backend.modules.mind.execution.sdk_tools import scoped_metadata
    monkeypatch.setattr(site_service, "is_aggregate_site", lambda ref: False)
    monkeypatch.setattr(scoped_metadata, "execute_query", lambda *a, **k: [])

    ctx = ExecutionContext(datasource_id=0, extra={"site_code": "", "available_datasource_ids": [7]})
    result = scoped_metadata.execute("get_table_schema", {"table_name": "t_design_case"}, ctx)
    assert result["physical_schema_available"] is False
    assert result["table_name"] == "t_design_case"
    assert "没有物理表/列结构可给" in result["error"]
    assert "不是「表不存在」" in result["error"]
    assert "search_ontology" in result["how_to"]


def test_as_bot_can_read_physical_metadata_detection():
    from backend.modules.mind.execution.sdk_tools.compat import _as_bot_can_read_physical_metadata
    sql = SimpleNamespace(policy=SimpleNamespace(allowed=frozenset({"mcp__datahub_query__execute_sql"})))
    system = SimpleNamespace(policy=SimpleNamespace(
        allowed=frozenset({"mcp__datahub_system__system_overview"}), selection={"system": ["system_overview"]}))
    sem = SimpleNamespace(policy=SimpleNamespace(
        allowed=frozenset({"mcp__datahub_semantic__get_metrics"}), selection={"semantic": ["get_metrics"]}))
    assert _as_bot_can_read_physical_metadata(sql) is True
    assert _as_bot_can_read_physical_metadata(system) is True
    assert _as_bot_can_read_physical_metadata(sem) is False
    assert _as_bot_can_read_physical_metadata(None) is False


@pytest.mark.skipif(os.getenv("ADH_TEST_AGENT_DOCKER") != "1", reason="需显式启用真实 Docker 沙箱实测")
def test_docker_cancellation_waits_for_container_removal(tmp_path):
    import subprocess
    from backend.modules.platform.services.sandbox_executor import SessionToolSandbox
    policy = policies.compile_policy({"as_bot_key": "test", "tools": {"standard": ["read", "bash"]}})
    runtime = sessions.SessionWorkspace("c" * 32, uuid.uuid4().hex,
        sessions.session_paths(tmp_path, "c" * 32, 1, 7, create=True), policy, None)
    runtime.verify = lambda: None
    async def run():
        operation = asyncio.create_task(SessionToolSandbox.run(runtime, "bash", {"command": "sleep 60"}))
        for _ in range(100):
            running = await asyncio.to_thread(subprocess.run,
                ["docker", "ps", "-q", "--filter", f"label=adh.agent.execution={runtime.token}"],
                capture_output=True, text=True, check=True)
            if running.stdout.strip():
                break
            await asyncio.sleep(0.05)
        else:
            operation.cancel()
            await asyncio.gather(operation, return_exceptions=True)
            pytest.fail("沙箱未启动")
        operation.cancel()
        with pytest.raises(asyncio.CancelledError):
            await operation
        runtime.confirm_stopped()
        assert not runtime.unsafe
    asyncio.run(run())


# ── 委派不扩权 / 越权委派被拒（子智能体接入的安全边界）──────────────────
def test_delegation_never_widens_the_tool_face():
    """子 agent 的工具面必须是主 policy.allowed 的**子集**（基线 4：只能收窄）。

    被委派的那个 AS-BOT 自己可能配了更多工具（甚至系统能力面），但 AgentDefinition.tools
    只从主授权派生 —— 否则"给角色授一个可协调助手"就等于把那个助手的能力面借过来，
    正是 resolve_as_bots 两路分离要防的权限放大。
    """
    from backend.modules.mind.execution import agent_skills_compat as asc
    from backend.modules.mind.execution.tool_policy import compile_policy

    main = compile_policy({"as_bot_key": "quest", "workspace_id": 1,
                           "tools": {"mcp": {"query": ["execute_sql"]}}})
    sub = compile_policy({"as_bot_key": "studio", "workspace_id": 1,
                          "tools": {"mcp": {"system": ["system_overview", "system_usage"],
                                            "query": ["execute_sql"]}}})
    sub_keys = {n for n in sub.allowed if str(n).startswith("mcp__")}
    assert any("system" in n for n in sub_keys), "前置条件：被委派方确实有更宽的工具面"
    definition, note = asc.build_agent_definition(
        _qoder_sdk(), {"as_bot_key": "studio", "display_name": "Studio"}, main, redline="红线")
    assert definition is not None, note
    assert set(definition.tools or []) <= set(main.allowed)
    assert not any("system" in t for t in (definition.tools or []))


def test_unreachable_delegate_is_neither_rendered_nor_authorized(monkeypatch):
    """越权委派被拒：声明了但角色不可达的 key 不进生效集，`Agent` 调它必被 PreToolUse 拒。

    提示词渲染与授权裁决共用**同一份**生效集（ctx.extra["_delegates"]），所以这条一次
    覆盖两处：不会出现"提示词里写着它、调它却被拒"的分裂口径。
    """
    from backend.modules.mind.execution import agent_skills_compat as asc
    from backend.modules.mind.execution import as_bots
    from backend.modules.mind.execution.models import ExecutionContext

    monkeypatch.setattr(as_bots, "resolve_selectable_as_bots",
                        lambda *a, **kw: [{"as_bot_key": "chatbi", "display_name": "ChatBI 问数"}])
    effective = as_bots.resolve_delegatable_as_bots(
        1, "analyst", user_id=7, declared_keys=["chatbi", "studio-insider"], main_key="quest")
    assert [r["as_bot_key"] for r in effective] == ["chatbi"]

    ctx = ExecutionContext(user_id=7, workspace_id=1, extra={
        "_delegates": {str(r["as_bot_key"]): {"display_name": r["display_name"]}
                       for r in effective},
        "_native_skills": {"visible": []}})
    assert asc.authorize_builtin(ctx, "Agent", {"subagent_type": "chatbi"})[0] is True
    allowed, reason = asc.authorize_builtin(ctx, "Agent", {"subagent_type": "studio-insider"})
    assert allowed is False and "不在本会话可协调的智能体清单里" in reason


def test_delegation_creates_no_new_execution_channel():
    """委派不得长出第二个取数口：子 agent 只能用受治理的 MCP 工具名（护栏 §1）。

    本用例锁的是装配层的形状：AgentDefinition.tools 只会出现 `mcp__` 前缀的名字，
    既不含 CLI 内置读写执行工具，也不含任何裸工具名（那会绕开 resource_guard 的
    全限定名判定）。
    """
    from backend.modules.mind.execution import agent_skills_compat as asc
    from backend.modules.mind.execution.tool_policy import compile_policy

    main = compile_policy({"as_bot_key": "quest", "workspace_id": 1,
                           "tools": {"standard": ["read", "bash"],
                                     "mcp": {"query": ["execute_sql"]}}})
    definition, note = asc.build_agent_definition(
        _qoder_sdk(), {"as_bot_key": "chatbi", "display_name": "ChatBI"}, main, redline="红线")
    assert definition is not None, note
    assert all(str(t).startswith("mcp__") for t in (definition.tools or [])), definition.tools
    assert "mcp__datahub_query__execute_sql" in (definition.tools or [])


def _qoder_sdk():
    import qodercn_agent_sdk as sdk
    return sdk


def test_guard_denial_keeps_the_three_causes_apart():
    """守卫拒因必须分层外发（不同病因的处置动作完全不同）。

    实测：ask_user 被拒时真实异常是「AS-BOT 权限已变化」（digest 假变更），但两处 deny
    共用一句“未授权该工具或权限已变化”，把用户引去翻一个根本没有配置项的面板（ask_user
    属机制组，面板不渲染）—— 缺陷被文案藏住了。
    """
    from backend.modules.mind.execution.secure_sdk import guard_denial_reason

    assert guard_denial_reason(PermissionError("当前 AS-BOT 未授权该工具")) == "当前 AS-BOT 未授权该工具"
    assert "权限已变化" in guard_denial_reason(PermissionError("AS-BOT 权限已变化，请重新发送消息"))
    assert "Harness" in guard_denial_reason(PermissionError("Harness 已停用或删除"))
    # 空原因也要给可操作文案，不得回空串（空串会被 CLI 渲染成“没理由就拒”）
    assert guard_denial_reason(PermissionError("   ")).strip()


def test_non_permission_error_never_leaks_internals_in_denial():
    """非 PermissionError（DB 异常等）原文可能带主机/连接串，一律只回通用文案。"""
    from backend.modules.mind.execution.secure_sdk import guard_denial_reason

    text = guard_denial_reason(RuntimeError("connect to 10.0.0.7:3306 for user 'adh' timed out"))
    for secret in ("10.0.0.7", "3306", "adh", "timed out"):
        assert secret not in text, text
    assert text.strip()


def test_merged_denial_sentence_is_not_reintroduced():
    """源码级护栏：那句把两种病因压成一句的文案不得回到 secure_sdk。"""
    from pathlib import Path

    src = (Path(__file__).resolve().parent.parent
           / "backend/modules/mind/execution/secure_sdk.py").read_text(encoding="utf-8")
    assert "当前会话未授权该工具或权限已变化" not in src
    assert src.count("guard_denial_reason(") >= 4, "两处 deny 都要走分层文案"
