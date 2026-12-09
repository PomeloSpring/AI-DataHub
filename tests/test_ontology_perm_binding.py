"""本体域「接口 ↔ 权限码」绑定回归（漂移守卫）。

为什么需要：本体的每项能力都由权限码裁决，且**三处必须同码**——
前端显隐 `hasPerm('<码>')`、HTTP 中间件 `api_permission`（读 `adh_perm_registry.api_pattern`
+ `api_method`，按角色持码取**并集**放行，fnmatch 的 `*` 会跨 `/`）、AS-BOT 写动作
`require_write_perm('<码>')`。只要 pattern 退化成宽模式，就会出现"某个码单独就能干别的动作"
（历史漂移：`ontology:activate` 用 `POST /models*` 连带放行 publish 与 kb-sync；
`GET /kb-options`、`/kb-sync-options`、`/generate/tasks` 只被 `catalog:read` 兜住，
只持 `ontology:read` 的角色 403）。

锁定口径：
1. 本体/图谱路由除声明的例外外，必须被**本体域码**（ontology:* / graph:* / kb:*）覆盖；
   反向也锁——例外集合只能少不能多（新增未覆盖路由即红）。
2. `publish` 只归 `ontology:publish`（不得被 activate 的宽模式带过）。
3. `kb-sync` 归 `kb:manage`。
4. 本体前缀下全部 GET 归 `ontology:read`（含 kb 候选、生成任务等旁路读）。

迁移：`docker/mysql/ontology_perm_binding_migration.sql`（改绑定必须同批改它并应用）。
"""
from __future__ import annotations

import ast
import fnmatch
import os

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 路由文件 → 挂载前缀（backend/app/main.py 的 mount(...)）
ROUTER_FILES = {
    "backend/modules/catalog/api/ontology.py": "/api/catalog/ontology",
    "backend/modules/semhub/api/graph.py": "/api/graph",
}
DOMAIN_PREFIXES = ("ontology:", "graph:", "kb:")

# 已声明例外：不由本体域码把关（只能少不能多）。
#   * 两个图三元组写入：裸 SPARQL update 级接口（POST /graph/nodes、/relations），
#     面向管理员/内部脚本；面向用户的 SPARQL 视图走 POST /graph/query（已归 graph:manage）。
#   （历史例外已收敛：模型/草案 DELETE 曾只被 catalog:manage 宽模式兜住，2026-11-28 起
#    DELETE 并入 ontology:save 的 api_method（迁移 perm_wide_pattern_narrow_migration.sql），
#    前端删除按钮同码显隐——例外撤销，不再声明。）
DECLARED_UNOWNED_ROUTES = {
    ("POST", "/api/graph/nodes"),
    ("POST", "/api/graph/relations"),
}

#: ontology:save 唯一允许覆盖的 POST 路由：快照回滚（以快照内容落新草案，本就属写草案动作）。
#: 登记为方法限定 + 字面量后缀锚定条目（`POST /api/catalog/ontology/models/*/snapshots/*/rollback`），
#: 不会连带放行 publish / activate / archive / restore / kb-sync。
SAVE_OWNED_POST_ROUTES = {
    "/api/catalog/ontology/models/{model_id}/snapshots/{snapshot_id}/rollback",
}


def _db_conn():
    try:
        import pymysql

        env = {}
        path = os.path.join(REPO_ROOT, "backend", ".env")
        for line in open(path, encoding="utf-8"):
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


def _routes():
    """(method, full_path) —— 直接解析装饰器，不导入路由模块（避免拉起整套依赖）。"""
    out = set()
    for rel, prefix in ROUTER_FILES.items():
        tree = ast.parse(open(os.path.join(REPO_ROOT, rel), encoding="utf-8").read())
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for dec in node.decorator_list:
                if not (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute)):
                    continue
                if not (isinstance(dec.func.value, ast.Name) and dec.func.value.id == "router"):
                    continue
                if dec.func.attr not in ("get", "post", "put", "patch", "delete", "api_route"):
                    continue
                if not dec.args or not isinstance(dec.args[0], ast.Constant):
                    continue
                out.add((dec.func.attr.upper(), prefix + dec.args[0].value))
    return out


def _rules():
    conn = _db_conn()
    if conn is None:
        pytest.skip("元数据库不可用，跳过权限绑定断言")
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT perm_code, api_pattern, api_method FROM adh_perm_registry "
                        "WHERE is_active=1")
            rows = cur.fetchall()
    finally:
        conn.close()
    return _expand_rules(rows)


def _expand_rules(rows):
    """展开为 (code, pattern, method) —— 与 api_permission._load_role_apis 同源解析。

    含空格的 `METHOD path` 是**方法限定条目**：method 精确、不与本行 api_method 求笛卡尔积
    （api_permission.py §7）。这里必须同口径，否则方法限定形态的码会被当成普通 pattern，
    匹配不到任何路径 → 路由全变 unowned。
    """
    rules = []
    for code, pattern, method in rows:
        for p in str(pattern or "").split(","):
            p = p.strip()
            if not p:
                continue
            if " " in p:
                m, _, path_pattern = p.partition(" ")
                if m.strip() and path_pattern.strip():
                    rules.append((str(code), path_pattern.strip(), m.strip().upper()))
                continue
            for m in str(method or "*").split(","):
                if m.strip():
                    rules.append((str(code), p, m.strip().upper()))
    return rules


def _codes_for(rules, method, path, domain_only=True):
    return {code for code, pattern, m in rules
            if m in ("*", method) and fnmatch.fnmatch(path, pattern)
            and (not domain_only or code.startswith(DOMAIN_PREFIXES))}


def test_every_ontology_route_is_owned_by_a_domain_code():
    """未被本体域码覆盖的路由必须恰好等于已声明例外（双向锁，防宽模式与漏配）。"""
    rules, routes = _rules(), _routes()
    unowned = {(method, path) for method, path in routes if not _codes_for(rules, method, path)}
    assert unowned == DECLARED_UNOWNED_ROUTES, (
        f"本体域权限绑定漂移：新出现未被本体码覆盖的路由 {sorted(unowned - DECLARED_UNOWNED_ROUTES)}；"
        f"已声明的例外被覆盖（可从 DECLARED_UNOWNED_ROUTES 移除） "
        f"{sorted(DECLARED_UNOWNED_ROUTES - unowned)}")


def test_publish_and_kb_sync_keep_their_own_codes():
    """publish 只归 ontology:publish；kb-sync 归 kb:manage（不被 activate 宽模式带过）。"""
    rules = _rules()
    publish = "/api/catalog/ontology/models/{model_id}/publish"
    assert _codes_for(rules, "POST", publish) == {"ontology:publish"}, (
        "publish 被其它本体码带过（宽 pattern 复活？）："
        f"{sorted(_codes_for(rules, 'POST', publish))}")
    kb_sync = "/api/catalog/ontology/models/{model_id}/kb-sync"
    assert _codes_for(rules, "POST", kb_sync) == {"kb:manage"}, (
        f"kb-sync 应只归 kb:manage，实际 {sorted(_codes_for(rules, 'POST', kb_sync))}")


def test_ontology_reads_are_owned_by_ontology_read():
    """本体前缀下全部 GET 归 ontology:read（含 kb 候选、生成任务等旁路读）。"""
    rules = _rules()
    missing = sorted(
        path for method, path in _routes()
        if method == "GET" and path.startswith("/api/catalog/ontology/")
        and "ontology:read" not in _codes_for(rules, method, path))
    assert not missing, f"以下 GET 未被 ontology:read 覆盖（只持该码的角色会 403）: {missing}"


def _raw_patterns(perm_code: str) -> list[str]:
    conn = _db_conn()
    if conn is None:
        pytest.skip("元数据库不可用，跳过权限绑定断言")
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT api_pattern FROM adh_perm_registry "
                        "WHERE perm_code=%s AND is_active=1", (perm_code,))
            row = cur.fetchone()
    finally:
        conn.close()
    return [p.strip() for p in str((row or ("",))[0] or "").split(",") if p.strip()]


def test_ontology_save_patterns_are_method_qualified():
    """ontology:save 的每条 pattern 必须是方法限定条目（含空格），且不得再出现裸 `models*`。

    为什么：`api_method × api_pattern` 是笛卡尔积。只要 save 的 pattern 还是纯路径形态，
    将来为 P1/P2 的 PATCH/POST 往 api_method 里加一个方法，就会连带放行
    `POST /models/*/publish|activate|archive|restore|kb-sync`（持 save = 持 publish/activate/
    kb:manage）。方法限定条目不吃 api_method，加方法不再产生新放行。
    """
    patterns = _raw_patterns("ontology:save")
    assert patterns, "ontology:save 未登记任何 pattern"
    bare = [p for p in patterns if " " not in p]
    assert not bare, (
        f"ontology:save 出现纯路径 pattern {bare}：它会与 api_method 求笛卡尔积，"
        "给 api_method 加 PATCH/POST 即越权。请改写成 `METHOD path` 方法限定条目。")
    assert not any(p.endswith("models*") for p in patterns), "宽模式 `models*` 回潮"


def test_save_code_never_covers_a_post_route():
    """ontology:save 不得覆盖任何 POST 路由（笛卡尔积越权的直接回归）。

    唯一例外是快照回滚（`POST .../snapshots/{sid}/rollback`）：它以快照内容**落新草案**，
    本就属写草案动作，且登记为方法限定 + 字面量后缀锚定条目，不会连带放行其它 POST。
    """
    rules = _rules()
    leaked = sorted(
        path for method, path in _routes()
        if method == "POST" and "ontology:save" in _codes_for(rules, method, path)
        and path not in SAVE_OWNED_POST_ROUTES)
    assert not leaked, f"ontology:save 越权覆盖了 POST 路由: {leaked}"
    # 硬锁：发布/激活/归档/恢复/知识库同步/生成/导入 绝不能被 save 带过（宽 pattern 回潮即红）
    dangerous = sorted(
        path for method, path in _routes()
        if method == "POST" and "ontology:save" in _codes_for(rules, method, path)
        and any(seg in path for seg in ("/publish", "/activate", "/archive", "/restore",
                                       "/kb-sync", "/generate", "/import-yaml")))
    assert not dangerous, f"ontology:save 越权覆盖了其它码的 POST 动作: {dangerous}"
    # 例外不得是空洞：回滚路由确实归 save（否则它会变成 unowned，持码角色 403）
    rollback = "/api/catalog/ontology/models/{model_id}/snapshots/{snapshot_id}/rollback"
    assert "ontology:save" in _codes_for(rules, "POST", rollback), "快照回滚未归 ontology:save"


def test_save_code_keeps_its_capabilities():
    """收窄后既有 6 条 + P1 新增 2 条 PATCH + 1 条回滚 POST 一条不能丢（漏一条 = 角色页能勾、接口 403）。"""
    rules = _rules()
    base = "/api/catalog/ontology/models/{model_id}"
    expected = {
        ("PUT", base),
        ("PUT", f"{base}/draft"),
        ("PUT", f"{base}/objects/{{object_key}}/scalars"),
        ("PUT", f"{base}/sites"),
        ("DELETE", base),
        ("DELETE", f"{base}/draft"),
        # P1 变更点通道（方法限定条目；`*` 跨 `/`，一条 pattern 覆盖两条 PATCH 路由）
        ("PATCH", base),
        ("PATCH", f"{base}/objects/{{object_key}}"),
        # P1 快照回滚（以快照内容落草案）
        ("POST", f"{base}/snapshots/{{snapshot_id}}/rollback"),
    }
    missing = sorted(f"{m} {p}" for m, p in expected
                     if "ontology:save" not in _codes_for(rules, m, p))
    assert not missing, f"收窄后 ontology:save 丢了能力（持码角色会 403）: {missing}"


def test_save_code_never_covers_a_get_route():
    """ontology:save 不得覆盖任何 GET 路由（写码不得放行读；变更点读侧只归 ontology:read）。"""
    rules = _rules()
    leaked = sorted(
        path for method, path in _routes()
        if method == "GET" and "ontology:save" in _codes_for(rules, method, path))
    assert not leaked, f"ontology:save 越权覆盖了 GET 路由: {leaked}"