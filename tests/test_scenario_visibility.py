"""分析场景「归属可见性」（private / role / public）的契约（用户 2026-12-07 拍板）。

锁五件事：
  1. **fail-closed**：未知/空 visibility 一律按最严档 private；同角色档读不到角色就不放行
     —— 写错枚举值的后果必须是"少让人看见"，不是"把私有当公开"。
  2. **两道门 AND**：公开只放开"谁能看见/选用这条场景"，命中与取数仍受主体授权约束。
     只做归属门不做主体门 = 公开成了越权取数通道；只做主体门不做归属门 = 假私有
     （列表藏了，靠触发词仍能把别人的场景正文带进提示词）。
  3. **唯一裁决点**：`quick_paths` 三个消费函数（命中 / 显式选中 / 候选清单）都必须接
     viewer，且生产调用点必须显式传 —— 用源码级护栏钉住（与
     test_scenario_subject_access 锁 allowed_subjects 同一手法）。
  4. **列表过滤下推 SQL**：`visibility_sql_predicate` 与 `visibility_ok` 同口径；Python 侧
     二次过滤会让 total 与渲染行数错配，用户以为只有一页。
  5. **身份只信服务端**：viewer 由 `viewer_from_user` 从可信身份构造；`manage_all` 只给
     管理面，用户面与 AI 命中链路传 True 等于归属可见性形同虚设。
"""
from __future__ import annotations

from pathlib import Path

import pytest

from backend.core import scenario_access as sa
from backend.modules.mind.execution import quick_paths as qp

ROOT = Path(__file__).resolve().parents[1]


def _viewer(user_id=0, role_ids=frozenset(), *, is_admin=False, manage_all=False):
    return sa.ScenarioViewer(user_id=user_id, role_ids=frozenset(role_ids),
                             is_admin=is_admin, manage_all=manage_all)


def _row(id_, title, content, triggers, *, subjects=None, subject_all=False,
         owner_id=0, visibility="public", priority=0):
    """quick_paths 归一化后的形状（subjects / subject_all / owner_id / visibility 在顶层）。"""
    return {
        "id": id_, "title": title, "content": content, "scenario": "",
        "triggers": triggers, "related_tables": "", "priority": priority,
        "workspace_id": 0, "datasource_id": 0,
        "subjects": subjects or [], "subject_all": subject_all,
        "owner_id": owner_id, "visibility": visibility,
    }


def _patch_rows(monkeypatch, rows):
    monkeypatch.setattr(qp, "_load_rows", lambda: rows)
    qp.clear_cache()


# ── 1. fail-closed ────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw,expected", [
    ("private", "private"),
    ("role", "role"),
    ("public", "public"),
    ("PUBLIC", "public"),          # 大小写归一
    ("  role  ", "role"),
    ("", "private"),               # 空值 → 最严档
    (None, "private"),
    ("everyone", "private"),       # 未知枚举 → 最严档，绝不当 public
    (1, "private"),
])
def test_normalize_visibility_fails_closed(raw, expected):
    assert sa.normalize_visibility(raw) == expected


def test_private_is_owner_only():
    owner = _viewer(user_id=7)
    assert sa.visibility_ok(7, "private", owner)[0] is True
    ok, reason = sa.visibility_ok(8, "private", owner)
    assert ok is False and "私有" in reason


def test_role_requires_a_shared_role(monkeypatch):
    """同角色档只看「创建者与查看者是否有共同角色」，不猜、不按用户名放行。"""
    monkeypatch.setattr(sa, "user_role_ids", lambda uid: frozenset({3}) if int(uid) == 7 else frozenset())
    viewer = _viewer(user_id=9, role_ids={3})
    assert sa.visibility_ok(7, "role", viewer)[0] is True

    outsider = _viewer(user_id=10, role_ids={5})
    ok, reason = sa.visibility_ok(7, "role", outsider)
    assert ok is False and "同角色" in reason

    # 查看者自己读不到角色（空集）→ 不放行（不猜“应该同角色”）
    blind = _viewer(user_id=11, role_ids=frozenset())
    assert sa.visibility_ok(7, "role", blind)[0] is False


def test_role_without_owner_is_rejected_not_widened():
    """owner_id=0 的存量场景声明「同角色」时无从判定同角色：必须拒，不猜"应该同角色"。"""
    ok, reason = sa.visibility_ok(0, "role", _viewer(user_id=9, role_ids={3}))
    assert ok is False and "没有创建者" in reason


def test_role_read_failure_does_not_widen(monkeypatch):
    """读不到用户角色时回空集 → 同角色档本次不放行（fail-closed）。"""
    sa.clear_cache()

    def boom(*_a, **_kw):
        raise RuntimeError("db down")

    monkeypatch.setattr(sa, "execute_query", boom)
    assert sa.user_role_ids(42) == frozenset()
    assert sa.user_role_ids(0) == frozenset()      # 无身份直接空集，不查库
    sa.clear_cache()


def test_public_visible_to_anyone_and_admin_sees_all():
    assert sa.visibility_ok(7, "public", _viewer(user_id=9))[0] is True
    # admin / 管理面看全部（含别人的私有场景）
    assert sa.visibility_ok(7, "private", _viewer(user_id=9, is_admin=True))[0] is True
    assert sa.visibility_ok(7, "private", _viewer(user_id=9, manage_all=True))[0] is True
    # viewer=None = 调用方显式声明不做归属裁决（仅内部/管理面路径允许）
    assert sa.visibility_ok(7, "private", None)[0] is True


# ── 2. 两道门 AND ─────────────────────────────────────────────────────────

def test_two_gates_are_and_not_or():
    viewer = _viewer(user_id=9)
    # 公开但主体无权限 → 仍不可见（公开不是越权取数通道）
    ok, reason = sa.scenario_visible_to(
        {"owner_id": 7, "visibility": "public", "subjects": ["rum_event"]},
        viewer, {"case"})
    assert ok is False and "无权限" in reason

    # 主体有权限但归属不可见 → 仍不可见（否则就是假私有）
    ok2, reason2 = sa.scenario_visible_to(
        {"owner_id": 7, "visibility": "private", "subjects": ["rum_event"]},
        viewer, {"rum_event"})
    assert ok2 is False and "私有" in reason2

    # 两道门都过才可见
    assert sa.scenario_visible_to(
        {"owner_id": 7, "visibility": "public", "subjects": ["rum_event"]},
        viewer, {"rum_event"})[0] is True

    # 未绑主体又没勾「不限主体」→ 仍 fail-closed（归属门过了也救不回来）
    ok3, reason3 = sa.scenario_visible_to(
        {"owner_id": 7, "visibility": "public"}, viewer, {"rum_event"})
    assert ok3 is False and "未绑定主体" in reason3


def test_db_row_shape_with_metadata_json_is_supported():
    """DB 行（metadata 是 JSON 串）也要能判：主体门走 metadata，归属门走列。"""
    import json
    row = {"owner_id": 7, "visibility": "private",
           "metadata": json.dumps({"subjects": ["rum_event"], "subject_all": False})}
    assert sa.scenario_visible_to(row, _viewer(user_id=7), {"rum_event"})[0] is True
    assert sa.scenario_visible_to(row, _viewer(user_id=9), {"rum_event"})[0] is False


# ── 3. 唯一裁决点：三个消费函数都接 viewer ────────────────────────────────

def test_private_scene_never_reaches_prompt_via_trigger(monkeypatch):
    """别人的私有场景不能靠触发词进提示词（只过滤列表等于假私有）。"""
    rows = [
        _row(1, "别人的私有场景", "方案A", ["官网"], subjects=["rum_event"],
             owner_id=7, visibility="private"),
        _row(2, "公开场景", "方案B", ["官网"], subjects=["rum_event"],
             owner_id=7, visibility="public"),
    ]
    _patch_rows(monkeypatch, rows)
    viewer = _viewer(user_id=9)
    hits = qp.match_quick_paths("官网最近7天UV", allowed_subjects={"rum_event"}, viewer=viewer)
    assert [h["title"] for h in hits] == ["公开场景"]

    # 候选清单同源：私有那条被隐去且计入 hidden（不静默少返）
    items, hidden = qp.list_visible_paths(allowed_subjects={"rum_event"}, viewer=viewer)
    assert [i["name"] for i in items] == ["公开场景"]
    assert hidden == 1

    # 显式选中同源：被拒要带原因，不能静默丢
    accepted, rejected = qp.paths_by_ids(["1", "2"], allowed_subjects={"rum_event"}, viewer=viewer)
    assert [p["title"] for p in accepted] == ["公开场景"]
    assert rejected and "私有" in rejected[0]["reason"]


def test_owner_still_sees_own_private_scene(monkeypatch):
    _patch_rows(monkeypatch, [
        _row(1, "我的私有场景", "方案A", ["官网"], subjects=["rum_event"],
             owner_id=9, visibility="private"),
    ])
    viewer = _viewer(user_id=9)
    hits = qp.match_quick_paths("官网 UV", allowed_subjects={"rum_event"}, viewer=viewer)
    assert [h["title"] for h in hits] == ["我的私有场景"]


def test_same_role_scene_visible_only_to_role_peer(monkeypatch):
    _patch_rows(monkeypatch, [
        _row(1, "同角色场景", "方案A", ["官网"], subjects=["rum_event"],
             owner_id=7, visibility="role"),
    ])
    # 查看者与创建者同角色（role_id=3）
    monkeypatch.setattr(sa, "user_role_ids", lambda uid: frozenset({3}) if int(uid) == 7 else frozenset({3}))
    peer = _viewer(user_id=9, role_ids={3})
    assert len(qp.match_quick_paths("官网 UV", allowed_subjects={"rum_event"}, viewer=peer)) == 1

    # 不同角色 → 不可见
    outsider = _viewer(user_id=10, role_ids={5})
    assert qp.match_quick_paths("官网 UV", allowed_subjects={"rum_event"}, viewer=outsider) == []


@pytest.mark.parametrize("rel", [
    "backend/modules/mind/execution/secure_sdk.py",          # 交互会话注入
    "backend/modules/mind/execution/scheduled_analysis.py",  # 无人值守注入（按属主身份）
])
def test_production_call_sites_pass_viewer(rel):
    """生产调用点必须显式传 viewer，否则私有场景会被触发词带给别人。"""
    src = (ROOT / rel).read_text(encoding="utf-8")
    assert "viewer=" in src, f"{rel} 调场景相关函数没传 viewer = 归属可见性形同虚设"


def test_quick_paths_three_entry_points_all_take_viewer():
    src = (ROOT / "backend/modules/mind/execution/quick_paths.py").read_text(encoding="utf-8")
    for fn in ("def match_quick_paths(", "def paths_by_ids(", "def list_visible_paths("):
        head = src.split(fn)[1].split("):")[0]
        assert "viewer=None" in head, f"{fn} 缺 viewer 形参"
    # 唯一裁决点不得被绕过：三个函数都经 _visible_ok
    assert src.count("_visible_ok(") >= 3
    assert "scenario_visible_to" in src


def test_viewer_comes_from_server_side_identity_only():
    """身份只信服务端：viewer_from_user 只接 user_id/role/manage_all，不读请求体。"""
    src = (ROOT / "backend/core/scenario_access.py").read_text(encoding="utf-8")
    head = src.split("def viewer_from_user(")[1].split("):")[0]
    assert "user_id" in head and "manage_all" in head
    assert "body" not in head and "request" not in head
    # manage_all 只给管理面：用户面 API 不得传 True
    scenes = (ROOT / "backend/modules/mind/api/scenes.py").read_text(encoding="utf-8")
    assert "manage_all=True" not in scenes, "用户面端点传 manage_all=True = 归属可见性形同虚设"


# ── 4. 列表过滤下推 SQL ───────────────────────────────────────────────────

def test_visibility_sql_predicate_matches_python_verdict():
    sql, params = sa.visibility_sql_predicate(_viewer(user_id=9))
    assert "visibility = 'public'" in sql
    assert "owner_id = %s" in sql
    assert "adh_user_roles" in sql          # 同角色档走子查询，不在 Python 侧二次过滤
    assert params == [9, 9]
    # 未知 visibility 值不匹配任何分支 = 按 private（与 normalize_visibility 一致）
    assert "visibility IN" not in sql

    # admin / 管理面 / 显式不裁决 → 无条件放行
    assert sa.visibility_sql_predicate(_viewer(user_id=9, is_admin=True)) == ("1=1", [])
    assert sa.visibility_sql_predicate(_viewer(user_id=9, manage_all=True)) == ("1=1", [])
    assert sa.visibility_sql_predicate(None) == ("1=1", [])

    # 别名前缀（JOIN 场景必须带，否则列名歧义）
    aliased, _ = sa.visibility_sql_predicate(_viewer(user_id=9), alias="k")
    assert "k.visibility = 'public'" in aliased and "k.owner_id = %s" in aliased


def test_list_endpoint_pushes_visibility_into_sql():
    """用户面清单的 total 必须与渲染行数一致：可见性谓词要在 SQL 里，不能 Python 侧再滤。"""
    scenes = (ROOT / "backend/modules/mind/api/scenes.py").read_text(encoding="utf-8")
    assert "visibility_sql_predicate(" in scenes
