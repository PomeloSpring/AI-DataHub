"""AS-BOT 会话历史回归：会话合并共用、无 __system_bot__ 哨兵（离线，假 DB 连接）。"""
import os
from types import SimpleNamespace

import pytest

from backend.modules.mind.api import chat
from backend.common.db import metadata_db


class _FakeCursor:
    def __init__(self, log):
        self.log = log
        self.lastrowid = 999

    def execute(self, sql, params=None):
        self.log.append((sql, tuple(params) if params else ()))

    def fetchall(self):
        return []

    def fetchone(self):
        return None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _FakeConn:
    def __init__(self, log):
        self.log = log

    def cursor(self):
        return _FakeCursor(self.log)

    def commit(self):
        pass

    def close(self):
        pass


@pytest.fixture
def capture(monkeypatch):
    log = []
    monkeypatch.setattr(metadata_db, "get_metadata_conn", lambda: _FakeConn(log))
    monkeypatch.setattr(chat, "authorize_workspace", lambda *a: 0)
    # 列表缓存是模块级单例：同用户同参数的用例会互相命中缓存（拿不到 SQL），
    # 每个用例开头清一次，锁的是「本次调用发出的 SQL」而不是缓存内容。
    chat.conversation_cache.invalidate_prefix("list:")
    return log


def _stub_policy(monkeypatch, as_bot_key, seen=None):
    """桩掉 resolve_policy：返回带 as_bot 的策略对象（可记录 ctx）。"""
    from backend.modules.mind.execution import tool_policy

    def fake_resolve(ctx, *a, **k):
        if seen is not None:
            seen["ctx_as_bot_key"] = ctx.extra.get("as_bot_key")
        return SimpleNamespace(as_bot={"as_bot_key": as_bot_key})

    monkeypatch.setattr(tool_policy, "resolve_policy", fake_resolve)


def test_list_scope_as_bot_filter(capture):
    chat.list_conversations(workspace_id=0, as_bot_key="ops-bot", user={"user_id": 7})
    sql, params = capture[-1]
    assert "as_bot_key = %s" in sql and "ops-bot" in params


def test_workspace_list_includes_global_conversations(capture):
    """合并共用：工作空间列表含全局(ws=0)会话（面板所建），双向互见不按入口区分。"""
    chat.list_conversations(workspace_id=3, as_bot_key="", user={"user_id": 7})
    sql, params = capture[-1]
    assert "workspace_id IN (%s, 0)" in sql
    assert params == (7, 3)  # 所有权仍按用户


def test_list_merged_no_sentinel_exclusion(capture):
    """会话历史合并共用：两入口会话互见，无 __system_bot__ 哨兵/入口区分。"""
    chat.list_conversations(workspace_id=0, as_bot_key="", user={"user_id": 7})
    sql, params = capture[-1]
    assert "__system_bot__" not in sql
    assert "__system_bot__" not in params
    assert "as_bot_key <>" not in sql
    assert "as_bot_key =" not in sql.split("WHERE", 1)[1]  # 不按入口/as_bot 过滤 → 互见
    assert "user_id = %s" in sql and 7 in params  # 所有权仍按用户


# ── 问数 / Studio 历史分开（作用域） ───────────────────────────────────


def _stub_studio_keys(monkeypatch, keys):
    """钉住「该角色可达的 Studio 表面 bot」。判据是 chat_surface，不是可达性。"""
    from backend.modules.mind.execution import as_bots as as_bot_resolver

    monkeypatch.setattr(as_bot_resolver, "surface_keys",
                        lambda user_id, workspace_id, surface="studio": list(keys))


def test_query_scope_excludes_studio_surface_conversations(capture, monkeypatch):
    """问数侧：排除 Studio 表面的 AS-BOT 的会话；
    未绑定 as_bot_key 的老会话（NULL）必须留在问数侧，不能因换过角色就凭空消失。"""
    _stub_studio_keys(monkeypatch, ["studio"])

    chat.list_conversations(workspace_id=3, as_bot_key="", exclude_studio_surface=True,
                            user={"user_id": 7})
    sql, params = capture[-1]
    assert "(as_bot_key IS NULL OR as_bot_key NOT IN (%s))" in sql
    assert params == (7, 3, "studio")


def test_query_scope_without_studio_surface_keeps_sql_unchanged(capture, monkeypatch):
    """够不到 Studio 表面 → 不加排除条件（不凭空造一个 NOT IN 假过滤）。"""
    _stub_studio_keys(monkeypatch, [])

    chat.list_conversations(workspace_id=3, as_bot_key="", exclude_studio_surface=True,
                            user={"user_id": 7})
    sql, params = capture[-1]
    assert "as_bot_key NOT IN" not in sql
    assert params == (7, 3)


def test_explicit_key_wins_over_exclusion(capture, monkeypatch):
    """两个作用域参数同时传：显式 key 优先（精确过滤），不再叠排除条件。"""
    _stub_studio_keys(monkeypatch, ["studio"])

    chat.list_conversations(workspace_id=3, as_bot_key="studio", exclude_studio_surface=True,
                            user={"user_id": 7})
    sql, params = capture[-1]
    assert "as_bot_key = %s" in sql and "studio" in params
    assert "as_bot_key NOT IN" not in sql


def test_default_call_never_resolves_studio_surface(capture, monkeypatch):
    """不传标志（AS-BOT 面板等旧客户端）：SQL 与结果零变化，且绝不解析表面。"""
    from backend.modules.mind.execution import as_bots as as_bot_resolver

    def _boom(*a, **k):
        raise AssertionError("默认路径不得解析 Studio 表面")

    monkeypatch.setattr(as_bot_resolver, "surface_keys", _boom)
    chat.list_conversations(workspace_id=0, as_bot_key="", user={"user_id": 7})
    sql, _ = capture[-1]
    assert "as_bot_key NOT IN" not in sql


def test_create_tags_resolved_as_bot_key(capture, monkeypatch):
    """会话归属取策略解析结果（服务端注入），客户端传值只进解析上下文。"""
    seen = {}
    _stub_policy(monkeypatch, "resolved-bot", seen)
    chat.create_conversation(
        chat.CreateConversationRequest(workspace_id=5, datasource_id=0, as_bot_key="ops-bot"),
        user={"user_id": 7})
    sql, params = capture[0]
    assert seen["ctx_as_bot_key"] == "ops-bot"  # 请求标识进入策略解析
    assert "as_bot_key" in sql and "resolved-bot" in params and 7 in params


def test_create_default_as_bot_empty_for_business(capture, monkeypatch):
    _stub_policy(monkeypatch, "")
    chat.create_conversation(chat.CreateConversationRequest(workspace_id=5), user={"user_id": 7})
    sql, params = capture[0]
    assert "INSERT INTO adh_conversations" in sql
    assert "" in params  # 未绑定 AS-BOT → 空串


def test_create_permission_denied_before_insert(capture, monkeypatch):
    from fastapi import HTTPException
    def deny(*args):
        raise HTTPException(403, "未授权")
    monkeypatch.setattr(chat, "authorize_workspace", deny)
    with pytest.raises(HTTPException):
        chat.create_conversation(chat.CreateConversationRequest(workspace_id=5), user={"user_id": 7})
    assert not capture


@pytest.fixture
def deletion_store(tmp_path, monkeypatch):
    """事务替身保留已提交状态；磁盘使用真实临时目录。"""
    import copy
    from backend.modules.mind.execution import session_workspace as sessions
    key = 'a' * 32
    monkeypatch.setattr('backend.common.config.ADH_WORKSPACES_DIR', str(tmp_path))
    node = sessions.storage_node(tmp_path)
    root = sessions.session_paths(tmp_path, key, 3, 7, create=True)
    (root / 'workspace' / 'result.txt').write_text('本会话文件')
    (root / 'runtime' / 'settings.json').write_text('{}')
    neighbor = sessions.session_paths(tmp_path, 'b' * 32, 3, 7, create=True)
    (neighbor / 'workspace' / 'keep.txt').write_text('其他会话文件')
    state = {'conversation': {'id': 10, 'user_id': 7, 'workspace_id': 3},
             'session': {'session_key': key, 'conversation_id': 10, 'user_id': 7, 'workspace_id': 3,
                         'status': 'idle', 'execution_token': None, 'storage_node': node,
                         'relative_dir': str(root.relative_to(tmp_path)),
                         # 执行权残留自愈只认证据：默认让宿主进程"存活"，
                         # 于是 running/token 残留一律保持阻断（409），不是回收失败。
                         'owner_pid': os.getpid(),
                         'owner_start': sessions.process_identity(os.getpid())},
             # 拆行消息表：会话存在时就有行，删除必须把它带走（哨兵值便于断言"真删了"）
             'conversation_messages': {'conversation_id': 10},
             # 交付文档（adh_render_documents）与会话同生命周期：报告正文外置在这里，
             # 不随会话删除清掉就是越权面（新会话拿不到 id，但存量行永远留着内容）
             'render_documents': {'conversation_id': 10},
             'log': [], 'commits': 0}

    class Connection:
        def __enter__(self):
            self.tx = copy.deepcopy(
                {k: state[k] for k in ('conversation', 'session', 'conversation_messages',
                                       'render_documents')})
            return self

        def __exit__(self, exc_type, *_):
            if exc_type is None:
                state.update(self.tx)
                state['commits'] += 1
            return False

        def begin(self):
            pass

        def cursor(self):
            return Cursor(self)

    class Cursor:
        def __init__(self, connection):
            self.conn = connection
            self.rowcount = 1

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def execute(self, sql, params=None):
            state['log'].append((sql, params))
            tx = self.conn.tx
            if sql.startswith('SELECT'):
                assert 'FOR UPDATE' in sql
                self.row = tx['conversation' if 'adh_conversations' in sql else 'session']
            elif sql.startswith('UPDATE adh_agent_sessions'):
                if "SET status='interrupted'" in sql:
                    # 僵尸 running 的自愈回收（执行证据已死）：状态回到 interrupted
                    tx['session'] = {**tx['session'], 'status': 'interrupted',
                                     'execution_token': None}
                else:
                    assert "status='deleting'" in sql
                    tx['session']['status'] = 'deleting'
            elif sql.startswith('DELETE FROM adh_agent_sessions'):
                tx['session'] = None
            elif sql.startswith('DELETE FROM adh_conversations'):
                tx['conversation'] = None
            elif sql.startswith('DELETE FROM adh_conversation_messages'):
                # 拆行消息表必须随会话一起清（只删会话行会留孤儿正文）
                tx['conversation_messages'] = None
            elif sql.startswith('DELETE FROM adh_render_documents'):
                # 交付文档同样按 conversation_id 带走（不带会话条件就是跨会话误删）
                assert params and int(params[0]) == 10
                tx['render_documents'] = None
            else:
                raise AssertionError(sql)

        def fetchone(self):
            return self.row

    monkeypatch.setattr(sessions, 'DBConnection', Connection)
    return sessions, state, root, neighbor


@pytest.mark.parametrize('status', ['idle', 'interrupted', 'closed', 'deleting'])
def test_delete_conversation_cleans_only_its_session(deletion_store, status):
    sessions, state, root, neighbor = deletion_store
    state['session']['status'] = status
    assert chat.delete_conversation(10, {'user_id': 7}) == {'success': True}
    assert not root.exists()
    assert (neighbor / 'workspace' / 'keep.txt').read_text() == '其他会话文件'
    assert root.parent.is_dir()
    assert (root.parents[4] / '.storage-node').exists()
    assert state['session'] is None and state['conversation'] is None
    assert state['conversation_messages'] is None, "拆行消息没随会话删除（会留孤儿正文）"
    assert state['render_documents'] is None, "交付文档没随会话删除（报告正文成为孤儿数据）"
    assert chat.delete_conversation(10, {'user_id': 7}) == {'success': True}


@pytest.mark.parametrize('field,value', [('status', 'running'), ('status', 'unknown'), ('execution_token', 'active')])
def test_running_or_unconfirmed_session_cannot_be_deleted(deletion_store, field, value):
    from fastapi import HTTPException
    _, state, root, _ = deletion_store
    state['session'][field] = value
    with pytest.raises(HTTPException) as error:
        chat.delete_conversation(10, {'user_id': 7})
    assert error.value.status_code == 409
    assert root.exists() and state['conversation'] and state['session']
    assert state['commits'] == 0


def test_zombie_running_empty_conversation_can_be_cleaned(deletion_store, monkeypatch):
    """执行权残留的僵尸 running + 证据已退出 → 自愈后允许清理，不再把空会话永久留在列表里。

    会话 1783069459150 的形态：断连回合跑完后前端回滚 DELETE，撞上"该回收的没人回收
    （外层闸门只认 execution_token 非空）、该删的删不掉（running 一律 409）"。
    自愈仍只认证据：下面把宿主/SDK 都判为已退出，才允许回收。
    """
    sessions, state, root, _ = deletion_store
    state['session'].update({'status': 'running', 'execution_token': 'b' * 32})
    monkeypatch.setattr(sessions, 'process_identity', lambda pid: '')      # 宿主/SDK 均已退出
    monkeypatch.setattr(sessions, '_remove_token_sandbox', lambda token: None)

    assert chat.delete_conversation(10, {'user_id': 7}) == {'success': True}
    assert any("SET status='interrupted'" in sql for sql, _ in state['log']), "自愈未触发"
    assert not root.exists() and state['conversation'] is None


def test_zombie_running_with_live_owner_still_blocked(deletion_store, monkeypatch):
    """同形态但仍有存活证据：保持 409（宁可不删，绝不误杀活执行/丢文件）。"""
    sessions, state, root, _ = deletion_store
    from fastapi import HTTPException
    state['session'].update({'status': 'running', 'execution_token': 'b' * 32})
    monkeypatch.setattr(sessions, '_remove_token_sandbox', lambda token: None)

    with pytest.raises(HTTPException) as error:
        chat.delete_conversation(10, {'user_id': 7})
    assert error.value.status_code == 409
    assert root.exists() and state['session']['status'] == 'running'
    assert not any("SET status='interrupted'" in sql for sql, _ in state['log'])


def test_delete_conversation_checks_owner_before_filesystem(deletion_store):
    from fastapi import HTTPException
    _, state, root, _ = deletion_store
    with pytest.raises(HTTPException) as error:
        chat.delete_conversation(10, {'user_id': 8})
    assert error.value.status_code == 404
    assert root.exists() and state['session']['status'] == 'idle'


def test_delete_without_agent_session_does_not_guess_paths(deletion_store):
    _, state, root, _ = deletion_store
    state['session'] = None
    assert chat.delete_conversation(10, {'user_id': 7})['success']
    assert root.exists() and state['conversation'] is None


def test_delete_owned_orphan_session_can_be_retried(deletion_store):
    _, state, root, _ = deletion_store
    state['conversation'] = None
    assert chat.delete_conversation(10, {'user_id': 7})['success']
    assert not root.exists() and state['session'] is None


def test_failed_cleanup_retains_deleting_state_for_retry(deletion_store, monkeypatch):
    from fastapi import HTTPException
    sessions, state, root, _ = deletion_store
    remove = sessions._remove_session_directory

    def fail(path):
        assert state['session']['status'] == 'deleting'
        raise OSError('private path and filesystem failure')

    monkeypatch.setattr(sessions, '_remove_session_directory', fail)
    with pytest.raises(HTTPException) as error:
        chat.delete_conversation(10, {'user_id': 7})
    assert error.value.status_code == 503 and '重试' in error.value.detail
    assert 'private' not in error.value.detail
    assert state['conversation'] and state['session']['status'] == 'deleting' and root.exists()
    monkeypatch.setattr(sessions, '_remove_session_directory', remove)
    assert chat.delete_conversation(10, {'user_id': 7})['success']
    assert not root.exists() and state['session'] is None


def test_cleanup_retry_after_files_removed_before_db_commit(deletion_store, monkeypatch):
    from fastapi import HTTPException
    sessions, state, root, _ = deletion_store
    remove = sessions._remove_session_directory

    def fail_after_files(path):
        remove(path)
        raise OSError('模拟文件清理后事务中断')

    monkeypatch.setattr(sessions, '_remove_session_directory', fail_after_files)
    with pytest.raises(HTTPException):
        chat.delete_conversation(10, {'user_id': 7})
    assert state['conversation'] and state['session']['status'] == 'deleting' and not root.exists()
    monkeypatch.setattr(sessions, '_remove_session_directory', remove)
    assert chat.delete_conversation(10, {'user_id': 7})['success']
    assert state['session'] is None


@pytest.mark.parametrize('field,value', [('relative_dir', '../../other'), ('session_key', '../escape'),
                                       ('workspace_id', 4), ('user_id', 8), ('storage_node', 'f' * 32)])
def test_cleanup_rejects_untrusted_mapping(deletion_store, field, value):
    from fastapi import HTTPException
    _, state, root, neighbor = deletion_store
    state['session'][field] = value
    with pytest.raises(HTTPException):
        chat.delete_conversation(10, {'user_id': 7})
    assert root.exists() and neighbor.exists() and state['conversation']


def test_cleanup_does_not_follow_internal_symlink(deletion_store, tmp_path):
    _, state, root, _ = deletion_store
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'keep.txt').write_text('保留')
    (root / 'workspace' / 'link').symlink_to(outside, target_is_directory=True)
    assert chat.delete_conversation(10, {'user_id': 7})['success']
    assert (outside / 'keep.txt').read_text() == '保留'


def test_cleanup_rejects_replaced_session_root(deletion_store):
    from fastapi import HTTPException
    _, state, root, neighbor = deletion_store
    original = root.with_name('saved-original')
    root.rename(original)
    root.symlink_to(neighbor, target_is_directory=True)
    with pytest.raises(HTTPException):
        chat.delete_conversation(10, {'user_id': 7})
    assert neighbor.exists() and original.exists() and state['conversation']


def test_cleanup_does_not_create_missing_mount(deletion_store, tmp_path, monkeypatch):
    # 挂载目录不存在 = 无残留可清理 → 放行删除(需求确认语义)；仍不创建挂载目录/标记。
    _, state, root, _ = deletion_store
    missing = tmp_path / 'unmounted'
    monkeypatch.setattr('backend.common.config.ADH_WORKSPACES_DIR', str(missing))
    assert chat.delete_conversation(10, {'user_id': 7}) == {'success': True}
    assert not missing.exists() and root.exists()  # 不重建挂载；原卷内文件不动
    assert state['session'] is None and state['conversation'] is None
    assert state['conversation_messages'] is None


def test_cleanup_does_not_create_missing_storage_marker(deletion_store):
    from fastapi import HTTPException
    _, state, root, _ = deletion_store
    marker = root.parents[4] / '.storage-node'
    marker.rename(marker.with_name('saved-marker'))
    with pytest.raises(HTTPException):
        chat.delete_conversation(10, {'user_id': 7})
    assert not marker.exists() and root.exists() and state['conversation']


def test_empty_workspace_does_not_block_delete(deletion_store):
    import shutil
    _, state, root, _ = deletion_store
    shutil.rmtree(root)  # 工作区已被清空，仅剩数据库映射
    assert chat.delete_conversation(10, {'user_id': 7}) == {'success': True}
    assert not root.exists()
    assert state['session'] is None and state['conversation'] is None
    assert state['conversation_messages'] is None
    assert (root.parents[4] / '.storage-node').exists()  # 不因清理而重建


def test_partial_layout_can_be_cleaned_on_retry(deletion_store):
    _, state, root, _ = deletion_store
    (root / 'runtime').rename(root / 'partial-runtime')
    state['session']['status'] = 'deleting'
    assert chat.delete_conversation(10, {'user_id': 7})['success']
    assert not root.exists()


def test_deleting_session_is_blocked_by_preflight(monkeypatch):
    from types import SimpleNamespace
    from fastapi import HTTPException
    from backend.modules.mind.execution import session_workspace as sessions
    monkeypatch.setattr('backend.common.auth.authorize_workspace', lambda *a: 3)
    monkeypatch.setattr(sessions, 'validate_conversation', lambda *a: None)
    monkeypatch.setattr(sessions, 'execute_query', lambda *a, **k: {'status': 'deleting'})
    req = SimpleNamespace(workspace_id=3, pipeline_mode='agent', attachments=[], conversation_id=10, as_bot_key='test')
    with pytest.raises(HTTPException) as error:
        sessions.preflight_request(req, {'user_id': 7, 'role': 'admin'})
    assert error.value.status_code == 409 and '删除' in error.value.detail


# ── 会话历史滚动加载（分页契约） ──────────────────────────────────────


class _PagedCursor(_FakeCursor):
    """按 SQL 文本分流：COUNT 回总数，其余回本页行。"""

    def __init__(self, log, rows, total):
        super().__init__(log)
        self._rows = rows
        self._total = total
        self._last_sql = ""

    def execute(self, sql, params=None):
        super().execute(sql, params)
        self._last_sql = sql

    def fetchall(self):
        return [] if "COUNT(" in self._last_sql else [dict(r) for r in self._rows]

    def fetchone(self):
        return {"cnt": self._total} if "COUNT(" in self._last_sql else None


@pytest.fixture
def paged(monkeypatch):
    log: list = []
    state = {"rows": [], "total": 0}

    class _Conn:
        def cursor(self):
            return _PagedCursor(log, state["rows"], state["total"])

        def close(self):
            pass

    from backend.core import conversation_store

    monkeypatch.setattr(metadata_db, "get_metadata_conn", lambda: _Conn())
    monkeypatch.setattr(chat, "authorize_workspace", lambda *a: 0)
    # 技能装载聚合走真库，离线用例里只验证分页契约，桩掉即可
    monkeypatch.setattr(conversation_store, "skill_usage_by_conversation", lambda ids: {})
    chat.conversation_cache.invalidate_prefix("list:")
    return log, state


def _rows(n, start=1):
    return [{"id": i, "title": f"会话{i}", "datasource_id": 0, "workspace_id": 3,
             "as_bot_key": "", "site_code": "", "created_at": "2026-01-01 00:00:00",
             "updated_at": "2026-01-01 00:00:00"} for i in range(start, start + n)]


def test_paged_list_returns_envelope(paged):
    """传 limit 就走信封：items/total/limit/offset/has_more，前端据此决定是否继续往下滚。"""
    log, state = paged
    state["rows"], state["total"] = _rows(2), 5

    result = chat.list_conversations(workspace_id=3, as_bot_key="", limit=2, offset=0,
                                     user={"user_id": 71})
    assert [r["id"] for r in result["items"]] == [1, 2]
    assert result["total"] == 5
    assert result["limit"] == 2 and result["offset"] == 0
    assert result["has_more"] is True
    count_sql, select_sql = log[0][0], log[1][0]
    assert "COUNT(" in count_sql
    assert "LIMIT %s OFFSET %s" in select_sql
    assert log[1][1] == (71, 3, 2, 0)  # 过滤条件在前，分页参数在后


def test_paged_last_page_reports_no_more(paged):
    log, state = paged
    state["rows"], state["total"] = _rows(1, start=5), 5

    result = chat.list_conversations(workspace_id=3, as_bot_key="", limit=2, offset=4,
                                     user={"user_id": 72})
    assert result["has_more"] is False


def test_paged_order_pins_id_tiebreaker(paged):
    """只按 updated_at 排时同秒并列行序由引擎自定，OFFSET 翻页会跨页重行/漏行。"""
    log, state = paged
    state["rows"], state["total"] = _rows(2), 9

    chat.list_conversations(workspace_id=3, as_bot_key="", limit=2, offset=2,
                            user={"user_id": 73})
    select_sql = log[1][0]
    assert "ORDER BY updated_at DESC, id DESC" in select_sql


def test_legacy_call_without_limit_stays_bare_array(paged):
    """AS-BOT 面板等旧客户端不传 limit：仍是裸数组 + LIMIT 50，行为零变化。"""
    log, state = paged
    state["rows"], state["total"] = _rows(3), 99

    result = chat.list_conversations(workspace_id=3, as_bot_key="", user={"user_id": 74})
    assert isinstance(result, list)
    assert len(log) == 1, "旧口径不该多打一次 COUNT"
    assert "LIMIT 50" in log[0][0]


def test_list_cache_key_separates_pages(paged):
    """缓存键必须带分页口径：否则第一页会被当整份缓存住，翻页永远读不到旧页。"""
    log, state = paged
    state["rows"], state["total"] = _rows(2), 6

    chat.list_conversations(workspace_id=3, as_bot_key="", limit=2, offset=0, user={"user_id": 75})
    first = len(log)
    chat.list_conversations(workspace_id=3, as_bot_key="", limit=2, offset=2, user={"user_id": 75})
    assert len(log) > first, "第二页命中了第一页的缓存（缓存键漏了 offset）"


def test_list_cache_key_separates_history_scopes(paged, monkeypatch):
    """缓存键也必须带历史作用域：问数与 Studio 不是同一份列表，不能互相命中缓存。"""
    log, state = paged
    state["rows"], state["total"] = _rows(2), 2
    _stub_studio_keys(monkeypatch, ["studio"])

    chat.list_conversations(workspace_id=3, as_bot_key="", limit=2, offset=0,
                            exclude_studio_surface=True, user={"user_id": 76})
    first = len(log)
    chat.list_conversations(workspace_id=3, as_bot_key="", limit=2, offset=0, user={"user_id": 76})
    assert len(log) > first, "问数作用域命中了 Studio 作用域的缓存（缓存键漏了历史作用域标志）"

