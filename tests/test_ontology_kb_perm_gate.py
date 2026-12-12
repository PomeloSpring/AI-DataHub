"""PUT /models/{id}/kb 的 kb:manage 第二道闸回归（防宽 pattern 越权回潮）。

为什么需要：按 ontology-modeling §9.2，「为模型选定目标知识库」归 ``kb:manage``；
但 ``ontology:save`` 的宽 pattern（``/api/catalog/ontology/models*`` + PUT）同样命中该路径，
而 ``api_permission`` 中间件的口径是「任一持码 pattern 命中即放行」，表达不了
「这条必须是 kb:manage」→ 持 save 不持 kb:manage 的角色（analyst）能改绑知识库。

修法：路由层补 ``role_has_perm_code(role, "kb:manage")``（与中间件同源读
``adh_roles ⋈ adh_role_perms``，admin 旁路口径一致）。**没有**用 ``require_write_perm``：
``kb:manage`` 的 ``ai_access='none'``，那是 AI 通道口径，会连 admin 一起挡死。

锁定：
1. 路由层确实调了第二道闸，且不持码 → 403、持码 → 放行（源码与行为双锁）；
2. 真库口径：analyst 持 ontology:save 但不持 kb:manage；admin 恒放行；空角色 fail-closed。
"""

from __future__ import annotations

import ast
import os

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_ROUTE_FILE = os.path.join(REPO_ROOT, "backend/modules/catalog/api/ontology.py")


def _db_conn():
    try:
        import pymysql

        env = {}
        for line in open(os.path.join(REPO_ROOT, "backend", ".env"), encoding="utf-8"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
        return pymysql.connect(
            host=env["METADATA_DB_HOST"], port=int(env["METADATA_DB_PORT"]),
            user=env["METADATA_DB_USER"], password=env["METADATA_DB_PASSWORD"],
            database=env["METADATA_DB_DATABASE"], charset="utf8mb4", autocommit=True)
    except Exception:  # noqa: BLE001
        return None


class TestRouteGate:
    def test_route_source_calls_kb_manage_gate(self):
        """源码级：set_model_kb 必须过 role_has_perm_code(..., "kb:manage")（防回潮）。"""
        tree = ast.parse(open(_ROUTE_FILE, encoding="utf-8").read())
        fn = next(
            n for n in ast.walk(tree)
            if isinstance(n, ast.FunctionDef) and n.name == "set_model_kb")
        calls = [
            c for c in ast.walk(fn)
            if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)
            and c.func.id == "role_has_perm_code"
        ]
        assert calls, "set_model_kb 丢了 kb:manage 第二道闸（save 宽 pattern 会越权放行）"
        assert any(
            any(isinstance(a, ast.Constant) and a.value == "kb:manage" for a in c.args)
            for c in calls), "第二道闸校验的码必须是 kb:manage"

    def test_rejects_role_without_kb_manage(self, monkeypatch):
        from fastapi import HTTPException

        from backend.modules.catalog.api import ontology as api

        monkeypatch.setattr("backend.common.api_permission.role_has_perm_code",
                            lambda role, code: False)
        called = {"svc": False}
        monkeypatch.setattr(api.ontology_service, "set_model_kb",
                            lambda *a, **k: called.__setitem__("svc", True))

        with pytest.raises(HTTPException) as ei:
            api.set_model_kb(1, {"kb_id": 2}, user={"user_id": 3, "role": "analyst"})
        assert ei.value.status_code == 403
        assert "kb:manage" in str(ei.value.detail)
        assert not called["svc"], "权限不足时不得调用服务层（必须在写库前中止）"

    def test_allows_role_with_kb_manage(self, monkeypatch):
        from backend.modules.catalog.api import ontology as api

        monkeypatch.setattr("backend.common.api_permission.role_has_perm_code",
                            lambda role, code: True)
        monkeypatch.setattr(api.ontology_service, "set_model_kb",
                            lambda mid, kb_id: {"success": True, "model_id": mid})
        assert api.set_model_kb(7, {"kb_id": 2}, user={"user_id": 1, "role": "admin"}) == {
            "success": True, "model_id": 7}


class TestRoleHasPermCode:
    def test_admin_bypass_and_empty_fail_closed(self):
        from backend.common.api_permission import role_has_perm_code

        assert role_has_perm_code("admin", "kb:manage") is True, "admin 旁路与中间件一致"
        assert role_has_perm_code("", "kb:manage") is False, "无角色必须 fail-closed"

    def test_live_roles(self):
        """真库：analyst 持 ontology:save 但不持 kb:manage —— 正是越权场景的主体。"""
        conn = _db_conn()
        if conn is None:
            pytest.skip("元数据库不可用，跳过真库角色断言")
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT name FROM adh_roles")
                roles = {r[0] for r in cur.fetchall()}
        finally:
            conn.close()
        if "analyst" not in roles:
            pytest.skip("当前库无 analyst 角色，跳过")

        from backend.common.api_permission import role_has_perm_code

        assert role_has_perm_code("analyst", "ontology:save") is True
        assert role_has_perm_code("analyst", "kb:manage") is False, (
            "analyst 不持 kb:manage 时，第二道闸必须拒（否则 save 宽 pattern 越权）")
