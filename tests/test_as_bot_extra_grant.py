"""角色级额外 AS-BOT 授权（Studio / Quest 双模式）的授权口径门禁。

锁死的边界（缺一即视为未验证）：

1. **默认路径零变化**：不传 `as_bot_key` 时 `resolve_as_bots` **绝不读授权表** ——
   授权行不得挤进默认候选池。否则 `default_as_bot`（is_default 优先，否则 ORDER BY id 首个）
   可能让 Studio bot 顶掉默认问数 bot = 用户无操作即获系统能力（权限放大）。
2. **显式 key 三分支**：角色绑定命中 / 授权表命中 / 两者皆未命中（必须 PermissionError，
   绝不回退默认 bot）。
3. **撤权在 live 档内 fail-closed**：`check_tool` 走 live 短 TTL 档，撤权后不得等 60s 轮次缓存。
4. **清单分类正确**：`resolve_selectable_as_bots` 的 `grant_source` 分类正确，
   `extra` 项不参与默认选中；同一 key 既绑定又授权时只留 role 一份。
"""

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from backend.common import as_bot_config_cache as config_cache
from backend.modules.mind.execution import as_bots
from backend.modules.mind.execution import tool_policy as policies

BACKEND = Path(__file__).resolve().parent.parent / "backend"


# ── 测试替身 ──────────────────────────────────────────────────────────

def _row(id_=1, key="analyst", role_id=2, **overrides):
    row = {
        "id": id_, "as_bot_key": key, "name": key, "display_name": key,
        "description": "", "category": "custom", "system_prompt": "",
        "persona": {}, "tools": {}, "mcp_server_ids": [], "knowledge_base_ids": [],
        "skills": [], "models": [], "chart_enabled": 1, "permission_mode": "inherit",
        "workspace_id": 0, "is_default": 0, "role_id": role_id, "is_active": 1,
    }
    row.update(overrides)
    return row


class _SpyQuery:
    """按 SQL 路由的 as_bots._query 替身：记录**是否碰过授权表**。

    「默认路径不读授权表」这条边界只有靠「一次都没发出那条 SQL」才能证明，
    断言返回结果相同是不够的（授权表为空时两者恰好一致）。
    """

    def __init__(self, role_bound=(), granted=()):
        self.role_bound = [dict(r) for r in role_bound]
        self.granted = [dict(r) for r in granted]
        self.grant_table_reads = 0
        self.role_bound_reads = 0

    def __call__(self, sql, params=()):
        s = " ".join(sql.split())
        if "adh_role_as_bot_grants" in s:
            self.grant_table_reads += 1
            key = (params or ())[-1] if params else None
            if "AND b.as_bot_key = %s" in s:
                return [r for r in self.granted if r["as_bot_key"] == key]
            return list(self.granted)
        if "FROM adh_as_bots WHERE role_id IN" in s:
            self.role_bound_reads += 1
            return list(self.role_bound)
        if "FROM adh_roles WHERE name" in s:
            return [{"id": 2}]
        return []


@pytest.fixture
def spy(monkeypatch):
    def _install(role_bound=(), granted=()):
        q = _SpyQuery(role_bound, granted)
        monkeypatch.setattr(as_bots, "_query", q)
        return q
    return _install


# ── 1. 默认路径绝不读授权表 ──────────────────────────────────────────

def test_default_path_never_reads_grant_table(spy):
    """不传 as_bot_key → 只查角色绑定，授权表一次都不能碰（权限放大防线）。"""
    q = spy(role_bound=[_row(key="analyst", role_id=2)],
            granted=[_row(id_=99, key="studio", role_id=None)])

    result = as_bots.resolve_as_bots(5, "analyst")

    assert [w["as_bot_key"] for w in result] == ["analyst"]
    assert q.grant_table_reads == 0, "默认解析路径读了授权表 = Studio bot 可能顶掉默认问数 bot"
    assert all(w["grant_source"] == "role" for w in result)


def test_default_path_ignores_grant_rows_even_when_role_has_no_bot(spy):
    """角色没绑定 AS-BOT 时默认路径仍返回空 —— 不能因为有授权行就凭空多出候选。"""
    q = spy(role_bound=[], granted=[_row(id_=99, key="studio", role_id=None)])
    assert as_bots.resolve_as_bots(5, "analyst") == []
    assert q.grant_table_reads == 0


def test_default_as_bot_cannot_be_hijacked_by_granted_bot(spy):
    """授权表里有 Studio bot 时，default_as_bot 仍只能落到角色绑定那一项。"""
    spy(role_bound=[_row(key="analyst", role_id=2)],
         granted=[_row(id_=99, key="studio", role_id=None, is_default=1)])
    resolved = as_bots.resolve_as_bots(5, "analyst")
    assert as_bots.default_as_bot(resolved)["as_bot_key"] == "analyst"


# ── 2. 显式 key 的三分支 ─────────────────────────────────────────────

def test_explicit_key_hits_role_binding_first(spy):
    q = spy(role_bound=[_row(key="analyst", role_id=2)], granted=[])
    result = as_bots.resolve_as_bots(5, "analyst", as_bot_key="analyst")
    assert [w["as_bot_key"] for w in result] == ["analyst"]
    assert result[0]["grant_source"] == "role"
    # 角色绑定已命中就不该再查授权表（少一次往返，且语义清晰）
    assert q.grant_table_reads == 0


def test_explicit_key_falls_back_to_grant_table(spy):
    spy(role_bound=[_row(key="analyst", role_id=2)],
         granted=[_row(id_=99, key="studio", role_id=None)])
    result = as_bots.resolve_as_bots(5, "analyst", as_bot_key="studio")
    assert [w["as_bot_key"] for w in result] == ["studio"]
    assert result[0]["grant_source"] == "extra"


def test_explicit_key_unauthorized_raises_and_never_falls_back(spy):
    """既不在角色绑定、也不在授权表 → PermissionError，不得回退默认 bot。"""
    spy(role_bound=[_row(key="analyst", role_id=2)],
         granted=[_row(id_=99, key="studio", role_id=None)])
    with pytest.raises(PermissionError, match="未授权使用所选 AS-BOT"):
        as_bots.resolve_as_bots(5, "analyst", as_bot_key="other")


def test_explicit_key_without_any_bot_keeps_original_message(spy):
    """角色无任何 AS-BOT 且授权表也没有时，沿用改造前的错因（不改动既有语义）。"""
    spy(role_bound=[], granted=[])
    with pytest.raises(PermissionError, match="当前角色未配置 AS-BOT"):
        as_bots.resolve_as_bots(5, "analyst", as_bot_key="studio")


def test_inactive_granted_bot_is_not_reachable(spy):
    """停用的 AS-BOT 即便在授权表里也不可达（SQL 侧已带 is_active = 1，这里锁口径）。"""
    spy(role_bound=[_row(key="analyst", role_id=2)], granted=[])
    with pytest.raises(PermissionError):
        as_bots.resolve_as_bots(5, "analyst", as_bot_key="studio")


# ── 3. 清单接口分类 ──────────────────────────────────────────────────

def test_selectable_lists_both_sources_with_grant_source(spy):
    spy(role_bound=[_row(key="analyst", role_id=2)],
         granted=[_row(id_=99, key="studio", role_id=None)])
    listed = as_bots.resolve_selectable_as_bots(5, "analyst")
    by_key = {w["as_bot_key"]: w["grant_source"] for w in listed}
    assert by_key == {"analyst": "role", "studio": "extra"}


def test_selectable_dedupes_bot_reachable_both_ways(spy):
    """同一 key 既角色绑定又额外授权 → 只留 role 一份（两路都可达，展示两份会误导）。"""
    spy(role_bound=[_row(key="analyst", role_id=2)],
         granted=[_row(id_=99, key="analyst", role_id=2)])
    listed = as_bots.resolve_selectable_as_bots(5, "analyst")
    assert [w["as_bot_key"] for w in listed] == ["analyst"]
    assert listed[0]["grant_source"] == "role"


def test_selectable_empty_without_roles(spy):
    spy(role_bound=[_row(key="analyst", role_id=2)], granted=[])
    assert as_bots.resolve_selectable_as_bots(5, "", user_id=0) == []


# ── 4. 撤权在 live 档内 fail-closed ──────────────────────────────────

def test_revoked_grant_is_rejected_within_live_tier(monkeypatch):
    """撤权后下一次工具裁决（live 档）必须立刻拒，而不是等 60s 轮次缓存过期。"""
    calls = {"n": 0}

    def _q(sql, params=()):
        s = " ".join(sql.split())
        if "adh_role_as_bot_grants" in s:
            calls["n"] += 1
            # 第一次（授权仍在）命中，撤权后返回空
            return [_row(id_=99, key="studio", role_id=None)] if calls["n"] == 1 else []
        if "FROM adh_as_bots WHERE role_id IN" in s:
            return [_row(key="analyst", role_id=2)]
        if "FROM adh_roles WHERE name" in s:
            return [{"id": 2}]
        return []

    monkeypatch.setattr(as_bots, "_query", _q)
    # 缓存关闭 = 每次回源（等价于写入口已 invalidate 后的最坏情形：live 档必须立即拒）
    monkeypatch.setattr(config_cache, "_ENABLED", False)

    # 授权仍在：解析得到 Studio bot
    first = as_bots.resolve_as_bots(5, "analyst", as_bot_key="studio", use_cache=True, live=True)
    assert [w["as_bot_key"] for w in first] == ["studio"]
    # 撤权后：live 档重查即拒（不落缓存的异常语义由 config_cache 保证）
    with pytest.raises(PermissionError, match="未授权使用所选 AS-BOT"):
        as_bots.resolve_as_bots(5, "analyst", as_bot_key="studio", use_cache=True, live=True)


def test_check_tool_uses_live_tier_for_grant_resolution():
    """工具级裁决必须走 live 档（源码级接线断言），否则撤权检测窗口会被放大到 60s。"""
    import inspect
    src = inspect.getsource(policies.check_tool)
    assert "live=True" in src


# ── 5. 写入口纪律 ────────────────────────────────────────────────────

def test_grant_write_endpoints_invalidate_both_caches():
    """授权写入口必须同批失效：as_bot_config_cache（裁决事实）+ conversation_cache（切换器清单）。"""
    from backend.modules.platform.api import as_bots as api
    import inspect
    helper = inspect.getsource(api._invalidate_grant_caches)
    assert "invalidate" in helper
    assert "as_bots:" in helper, "切换器候选清单缓存未失效 → 撤权后仍展示已撤的 AS-BOT"
    for fn in (api.create_role_as_bot_grant, api.delete_role_as_bot_grant):
        assert "_invalidate_grant_caches" in inspect.getsource(fn)


def test_grant_routes_are_registered_before_dynamic_id_route():
    """`/role-grants` 必须先于 `/{as_bot_id}` 注册，否则会被动态路由抢先命中成 422。"""
    from backend.modules.platform.api import as_bots as api
    paths = [r.path for r in api.router.routes]
    assert paths.index("/role-grants") < paths.index("/{as_bot_id}")


def test_grant_table_is_covered_by_config_cache_drift_guard():
    """授权表必须进漂移守卫的表清单：写它却不失效缓存 = 测试必须红。"""
    guard = (BACKEND.parent / "tests" / "test_as_bot_config_cache.py").read_text(encoding="utf-8")
    assert "adh_role_as_bot_grants" in guard


def test_migration_registers_grant_endpoints_on_asbot_manage():
    """授权端点必须显式登记在 asbot:manage 的 api_pattern 上（字面量子路径，不靠宽前缀兜底）。"""
    sql = (BACKEND.parent / "docker" / "mysql" / "as_bot_extra_grant_migration.sql").read_text(encoding="utf-8")
    assert "asbot:manage" in sql
    for method in ("GET", "POST", "DELETE"):
        assert f"{method} /api/admin/as-bots/role-grants" in sql
    assert "USE " not in sql, "迁移不得写死库名（环境库是 adh2 时会静默打到另一套 schema）"


# ── 6. `/` 候选清单必须跟着会话已选 AS-BOT 走 ─────────────────────────

def _stub_slash_options_deps(monkeypatch):
    """把 slash-options 的外部依赖换成离线替身（不碰活库）。"""
    from backend.common import db as db_mod
    from backend.core import scenario_access
    from backend.modules.mind.api import chat as chat_api
    from backend.modules.mind.execution import as_bots as as_bot_service
    from backend.modules.mind.execution import quick_paths, tool_policy

    # authorize_workspace 是 chat 模块级 import 的名字 → 必须打 chat_api 上的绑定
    monkeypatch.setattr(chat_api, "authorize_workspace", lambda user, ws: None)
    monkeypatch.setattr(db_mod, "execute_query", lambda *a, **k: [])
    monkeypatch.setattr(as_bot_service, "collect_skill_names",
                        lambda resolved: [w["as_bot_key"] for w in resolved])
    monkeypatch.setattr(as_bot_service, "load_skills", lambda names: [
        {"name": n, "display_name": n, "description": "", "i18n": {}} for n in names])
    monkeypatch.setattr(scenario_access, "visible_subject_keys", lambda *a, **k: set())
    monkeypatch.setattr(scenario_access, "viewer_from_user", lambda *a, **k: None)
    monkeypatch.setattr(quick_paths, "list_visible_paths", lambda **k: ([], 0))
    monkeypatch.setattr(tool_policy, "resolve_policy", lambda ctx: None)
    monkeypatch.setattr(tool_policy, "is_system_scope", lambda policy: False)


def test_slash_options_follows_selected_as_bot_and_rejects_unauthorized(monkeypatch):
    """`/` 面板候选必须按**会话已选 AS-BOT** 解析（授权表参与）：

    - 不传 key → 仍走角色绑定（默认路径不读授权表）；
    - 传 Studio → 候选来自 Studio，而不是 Quest（否则列出「选了也不会展开」的假技能）;
    - 传未授权 key → 显式 403，**不得静默回退默认 bot**（降级会让人以为切过去了）。
    """
    from fastapi import HTTPException

    from backend.modules.mind.api import chat as chat_api
    from backend.modules.mind.execution import as_bots as as_bot_service

    _stub_slash_options_deps(monkeypatch)
    seen = {}

    def _resolve(workspace_id, user_role="", as_bot_key="", user_id=0, **kw):
        seen["key"] = as_bot_key
        if as_bot_key == "studio":
            return [{"as_bot_key": "studio"}]
        if as_bot_key:
            raise PermissionError("未授权使用所选 AS-BOT")
        return [{"as_bot_key": "analyst"}]

    monkeypatch.setattr(as_bot_service, "resolve_as_bots", _resolve)
    user = {"user_id": 7, "username": "u", "role": "analyst"}

    out = chat_api.list_chat_slash_options(
        workspace_id=5, datasource_id=0, site_code="", as_bot_key="", user=user)
    assert seen["key"] == "", "不传 key 时不得把授权表带进默认解析"
    assert [s["name"] for s in out["skills"]] == ["analyst"]

    out = chat_api.list_chat_slash_options(
        workspace_id=5, datasource_id=0, site_code="", as_bot_key="studio", user=user)
    assert seen["key"] == "studio"
    assert [s["name"] for s in out["skills"]] == ["studio"]

    with pytest.raises(HTTPException) as exc:
        chat_api.list_chat_slash_options(
            workspace_id=5, datasource_id=0, site_code="", as_bot_key="other", user=user)
    assert exc.value.status_code == 403


def test_slash_options_keeps_no_silent_fallback_branch():
    """源码级护栏：不得重新长出「未命中就回退默认候选」的降级分支。"""
    import inspect
    from backend.modules.mind.api import chat as chat_api
    src = inspect.getsource(chat_api.list_chat_slash_options)
    assert "or resolved" not in src, "未授权 key 不得静默回退到默认问数 bot 的候选"


# ── 7. 会话历史的作用域清单（surface_keys，取代旧 extra_only_keys）──────


def test_surface_keys_selects_by_explicit_column(monkeypatch):
    """问数历史要排除的 = 该角色可达且 `chat_surface` 命中的 key：判据落在显式列上。

    旧口径按「授权表命中 − 角色绑定命中」算，那是可达性：授第二个域助手就会把它的
    会话从问数历史里抽走（用户视角=会话凭空消失），所以整条链换成显式字段。
    """
    seen = {}

    def _q(sql, params=()):
        seen["sql"] = " ".join(sql.split())
        seen["params"] = tuple(params or ())
        return [{"as_bot_key": "studio"}]

    monkeypatch.setattr(as_bots, "_role_ids_of_user", lambda *a, **k: [2])
    monkeypatch.setattr(as_bots, "_query", _q)

    assert as_bots.surface_keys(7, 5, "studio") == ["studio"]
    assert "b.chat_surface = %s" in seen["sql"], seen["sql"]
    assert seen["params"][0] == "studio"


def test_surface_keys_empty_without_roles_never_queries(monkeypatch):
    """无角色 → 不查库也不凭空造 key（与旧 extra_only_keys 同一条防线）。"""
    reads = []
    monkeypatch.setattr(as_bots, "_role_ids_of_user", lambda *a, **k: [])
    monkeypatch.setattr(as_bots, "_query", lambda *a, **k: reads.append(a) or [])

    assert as_bots.surface_keys(7, 5) == []
    assert not reads, "无角色时仍查库 = 白烧一次连接"


def test_surface_keys_is_not_used_by_default_resolution():
    """源码级护栏：默认解析路径（不传 key）不得长出读表面/授权表的分支。"""
    import inspect
    src = inspect.getsource(as_bots._resolve_uncached)
    assert "surface_keys" not in src
    assert "extra_only_keys" not in src, "旧判据已退役，不得复活"


def test_extra_only_keys_is_retired():
    """旧可达性判据必须真的删掉：留着就会被下一个读者当 Studio 判据用。"""
    assert not hasattr(as_bots, "extra_only_keys")


# ── 8. 侧边 bot 的授权判据入口（workspace_id=0）──────────────────────


def test_as_bots_list_resolves_default_workspace_for_global_entry(monkeypatch):
    """侧边 bot 用 workspace_id=0 拉授权判据：必须先解析为默认工作空间。

    不解析的话 authorize_workspace 对非 admin 直接 403，侧边 bot 就拿不到
    「有没有 Studio 授权」这个判据 —— 入口显隐会退化成猜。
    """
    from types import SimpleNamespace

    from backend.modules.mind.api import chat as chat_api
    from backend.modules.mind.execution import as_bots as as_bot_service

    seen = {}
    monkeypatch.setattr(chat_api, "resolve_user_default_workspace_id", lambda uid: 42)
    monkeypatch.setattr(chat_api, "authorize_workspace", lambda user, ws: ws)
    monkeypatch.setattr(chat_api, "conversation_cache",
                        SimpleNamespace(get=lambda k: None, set=lambda k, v: None))

    def _resolve(workspace_id, user_role="", user_id=0, include_unavailable=True):
        seen["ws"] = workspace_id
        return [{"as_bot_key": "studio", "grant_source": "extra"}]

    monkeypatch.setattr(as_bot_service, "resolve_selectable_as_bots", _resolve)

    out = chat_api.list_chat_as_bots(workspace_id=0, user={"user_id": 7, "role": "analyst"})
    assert seen["ws"] == 42, "workspace_id=0 未解析为默认工作空间"
    assert [w["as_bot_key"] for w in out] == ["studio"]


def test_as_bots_list_keeps_explicit_workspace(monkeypatch):
    """显式传了工作空间就不得被默认解析覆盖（Chat 端行为零变化）。"""
    from types import SimpleNamespace

    from backend.modules.mind.api import chat as chat_api
    from backend.modules.mind.execution import as_bots as as_bot_service

    seen = {}
    monkeypatch.setattr(chat_api, "resolve_user_default_workspace_id", lambda uid: 42)
    monkeypatch.setattr(chat_api, "authorize_workspace", lambda user, ws: ws)
    monkeypatch.setattr(chat_api, "conversation_cache",
                        SimpleNamespace(get=lambda k: None, set=lambda k, v: None))

    def _resolve(workspace_id, user_role="", user_id=0, include_unavailable=True):
        seen["ws"] = workspace_id
        return []

    monkeypatch.setattr(as_bot_service, "resolve_selectable_as_bots", _resolve)
    chat_api.list_chat_as_bots(workspace_id=5, user={"user_id": 7, "role": "analyst"})
    assert seen["ws"] == 5
