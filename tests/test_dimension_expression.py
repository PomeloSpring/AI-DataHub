"""表达式维度（JSON 对象维度扩展）：写入门禁 / planner 编译 / 消费方兜底回归。

背景（2026-11-28 拍板）：站点平铺索引已更新但历史数据无索引，JSON 对象列的可分析
维度先用 `json_extract_scalar(...)` 表达式计算，表达式直存 `target_column`。
两处硬阻断必须同批修，否则「写得进、编译不出」：
  1. 写入门禁 `_normalize_dim_physical_binding` 曾把表达式当列名 → 拒登；
  2. planner `_col` 的 SLS/ES 点号分支曾把表达式整体包反引号 → 非法标识符。
另钉住消费方兜底：`to_palantir` 的 `rsplit(".", 1)` 曾把表达式切成 `cpu')` 碎片。
门禁的失败方向全部 fail-loud/fail-closed（宁拒勿错），文案必须含可诊断原因。
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from backend.modules.catalog.services import metrics_service as ms  # noqa: E402
from backend.semantics.models import (  # noqa: E402
    ResolvedBinding, SemanticFilter, SemanticQuery,
)
from backend.semantics.planner import _ColumnResolver, plan  # noqa: E402

EXPR = "json_extract_scalar(osInfo,'$.cpu')"
GPU_EXPR = "json_extract_scalar(osInfo,'$.gpu[0]')"
# 事件名拼接：与 13 步漏斗数据集的事件名同口径（2026-12-15 拍板放开 concat）
CONCAT_EXPR = "concat(page,'/',action,'/',target)"
CONCAT_KNOWN = frozenset({"page", "action", "target"})
TABLE = "observability_rum"


# ═══════════════════════════════════════════════════════════════════
# 写入门禁（metrics_service._normalize_dim_physical_binding）
# ═══════════════════════════════════════════════════════════════════

def _patch_gate(monkeypatch, known=frozenset({"osInfo", "osInfo.cpu", "userCode"}),
                sensitive=(), policy_error=None):
    """隔离列元数据与敏感策略：门禁逻辑单测不依赖元数据库内容。"""
    monkeypatch.setattr(ms._physical_ref, "columns_of_table",
                        lambda ds, table: set(known))
    monkeypatch.setattr(ms, "_object_binding_by_key",
                        lambda key, ik="": (TABLE, 1))

    def _query(sql, params=None):
        if policy_error is not None:
            raise policy_error
        return [{"column_name": c} for c in sensitive]

    monkeypatch.setattr("backend.common.db.execute_query", _query)


def _normalize(monkeypatch, col, **kw):
    """走真实写入裁决（不开库）：payload 形状与 create/update_dimension 一致。"""
    _patch_gate(monkeypatch, **kw)
    payload = {"target_table": TABLE, "target_column": col,
               "bound_object_key": "app_usage_event"}
    ms._normalize_dim_physical_binding({}, payload)
    return payload


class TestExpressionWriteGate:
    """白名单表达式放行、其余一律带原因拒（防注入 / 防治理绕过 / 防幽灵列）。"""

    def test_whitelist_expression_passes_unchanged(self, monkeypatch):
        payload = _normalize(monkeypatch, EXPR)
        # 原样落库（不剥段、不改写）——planner 编译依赖完整表达式
        assert payload["target_column"] == EXPR
        assert payload["target_table"] == TABLE

    def test_gpu_array_path_passes_unchanged(self, monkeypatch):
        # gpu 是数组，必须 `$.gpu[0]`：方括号在字符白名单内，不得被拦
        payload = _normalize(monkeypatch, GPU_EXPR)
        assert payload["target_column"] == GPU_EXPR

    def test_metadata_missing_still_passes(self, monkeypatch):
        # 列元数据缺失沿用既有 unverified 口径：不拿「查不到」当「不存在」
        payload = _normalize(monkeypatch, EXPR, known=frozenset())
        assert payload["target_column"] == EXPR

    def test_non_whitelist_function_rejected(self, monkeypatch):
        with pytest.raises(ValueError) as e:
            _normalize(monkeypatch, "substr(osInfo,1,2)")
        assert "白名单" in str(e.value)
        assert "substr" in str(e.value)

    def test_semicolon_injection_rejected(self, monkeypatch):
        with pytest.raises(ValueError) as e:
            _normalize(monkeypatch, "json_extract_scalar(osInfo,'$.cpu'); DROP TABLE x")
        # `;` 不在字符白名单：多语句注入在字符层出不去
        assert "非法字符" in str(e.value)
        assert "拒绝" in str(e.value)

    def test_comment_injection_rejected(self, monkeypatch):
        with pytest.raises(ValueError) as e:
            _normalize(monkeypatch, "json_extract_scalar(osInfo,'$.cpu') -- x")
        assert "非法字符" in str(e.value)

    def test_ghost_base_column_rejected(self, monkeypatch):
        with pytest.raises(ValueError) as e:
            _normalize(monkeypatch, "json_extract_scalar(ghost_col,'$.x')")
        assert "ghost_col" in str(e.value)
        assert "实存列" in str(e.value)

    def test_sensitive_base_column_rejected(self, monkeypatch):
        # 表达式输出是派生值，按物理列名的列级脱敏匹配不到它 → fail-closed 拒
        with pytest.raises(ValueError) as e:
            _normalize(monkeypatch, EXPR, sensitive=("osInfo",))
        assert "敏感" in str(e.value)
        assert "拒绝" in str(e.value)

    def test_sensitive_policy_unavailable_fails_closed(self, monkeypatch):
        # 策略读不到 = 不知道哪些列被封 → 同样拒（与脱敏 enforcer 同口径）
        with pytest.raises(ValueError) as e:
            _normalize(monkeypatch, EXPR, policy_error=RuntimeError("db down"))
        assert "拒绝" in str(e.value)

    @pytest.mark.parametrize("bad,reason", [
        # 尾部拼接 / 括号不配对 / 字面量未闭合 → 结构校验必须挡下
        ("json_extract_scalar(osInfo,'$.cpu'))", "只允许单个函数调用"),
        ("json_extract_scalar(osInfo, concat('a','b')", "括号不配对"),
        ("json_extract_scalar(osInfo,'$.cpu') extra", "只允许单个函数调用"),
        ("json_extract_scalar(osInfo,'$.cpu", "字符串字面量未闭合"),
    ])
    def test_structural_violations_rejected(self, monkeypatch, bad, reason):
        with pytest.raises(ValueError) as e:
            _normalize(monkeypatch, bad)
        assert reason in str(e.value)

    def test_plain_dotted_column_still_normalizes(self, monkeypatch):
        # 表达式分支不得吞掉普通列：带点平铺列（列名本体）照旧 ok 放行
        payload = _normalize(monkeypatch, "osInfo.cpu")
        assert payload["target_column"] == "osInfo.cpu"

    def test_ghost_plain_column_still_rejected(self, monkeypatch):
        with pytest.raises(ValueError) as e:
            _normalize(monkeypatch, "ghost_col")
        assert "ghost_col" in str(e.value)
        assert "实存列" in str(e.value)


class TestConcatExpressionGate:
    """concat 放开 + 全列核验加固（2026-12-15）。

    表达式输出按物理列名的脱敏裁决匹配不到它，所以**每一个**列引用都要过实存与
    敏感核验；只核验首个基列会让 `concat(page, action, target)` 的 action/target
    成为「可查询却不脱敏」的治理缺口。
    """

    def test_concat_expression_passes_unchanged(self, monkeypatch):
        payload = _normalize(monkeypatch, CONCAT_EXPR, known=CONCAT_KNOWN)
        assert payload["target_column"] == CONCAT_EXPR
        assert payload["target_table"] == TABLE

    def test_literal_slash_and_dash_allowed(self, monkeypatch):
        # 分隔符 `/` 与带连字符的路径只允许出现在字符串字面量内（数据区）
        payload = _normalize(monkeypatch, "concat(page,'/a-b/',action)",
                             known=CONCAT_KNOWN)
        assert payload["target_column"] == "concat(page,'/a-b/',action)"

    def test_operator_outside_literal_rejected(self, monkeypatch):
        # 字面量外的 `/` 是运算符，不是分隔符：字符层就得出不去
        with pytest.raises(ValueError) as e:
            _normalize(monkeypatch, "concat(page, action/target)", known=CONCAT_KNOWN)
        assert "非法字符" in str(e.value)
        assert "拒绝" in str(e.value)

    def test_literal_escape_char_rejected(self, monkeypatch):
        # 反斜杠可逃逸引号（MySQL 口径）→ 字面量内同样禁
        with pytest.raises(ValueError) as e:
            _normalize(monkeypatch, "concat(page,'\\')", known=CONCAT_KNOWN)
        assert "非法字符" in str(e.value)

    def test_non_first_sensitive_column_rejected(self, monkeypatch):
        # 加固核心：敏感列出现在**非首位**参数也必须拒（旧实现只核验首个基列）
        with pytest.raises(ValueError) as e:
            _normalize(monkeypatch, CONCAT_EXPR, known=CONCAT_KNOWN,
                       sensitive=("target",))
        assert "target" in str(e.value)
        assert "敏感" in str(e.value)
        assert "拒绝" in str(e.value)

    def test_non_first_ghost_column_rejected(self, monkeypatch):
        with pytest.raises(ValueError) as e:
            _normalize(monkeypatch, "concat(page,'/',ghost_col)", known=CONCAT_KNOWN)
        assert "ghost_col" in str(e.value)
        assert "实存列" in str(e.value)

    def test_constant_only_concat_rejected(self, monkeypatch):
        # 纯常量表达式引用不到任何列 → 无基列可核验，拒（避免落一个无法治理的维度）
        with pytest.raises(ValueError) as e:
            _normalize(monkeypatch, "concat('a','b')", known=CONCAT_KNOWN)
        assert "缺少基列" in str(e.value)

    def test_json_path_literal_not_treated_as_column(self, monkeypatch):
        # JSON 路径在字面量里，不得被当成幽灵列拒
        payload = _normalize(monkeypatch, "json_extract_scalar(page,'$.gpu[0]')",
                             known=CONCAT_KNOWN)
        assert payload["target_column"] == "json_extract_scalar(page,'$.gpu[0]')"

    def test_sensitive_policy_unavailable_fails_closed_on_any_ref(self, monkeypatch):
        with pytest.raises(ValueError) as e:
            _normalize(monkeypatch, CONCAT_EXPR, known=CONCAT_KNOWN,
                       policy_error=RuntimeError("db down"))
        assert "拒绝" in str(e.value)


class TestExprColumnRefs:
    """列引用提取：剥字面量、排除函数名、保序去重。"""

    def test_concat_refs(self):
        assert ms._expr_column_refs(CONCAT_EXPR) == ["page", "action", "target"]

    def test_json_path_is_not_a_column(self):
        assert ms._expr_column_refs(EXPR) == ["osInfo"]
        assert ms._expr_column_refs(GPU_EXPR) == ["osInfo"]

    def test_function_name_excluded(self):
        assert ms._expr_column_refs("concat(page, action)") == ["page", "action"]
        assert "concat" not in ms._expr_column_refs(CONCAT_EXPR)

    def test_dotted_column_kept_whole(self):
        assert ms._expr_column_refs("json_extract_scalar(view.device,'$.cpu')") == [
            "view.device"]

    def test_duplicates_collapsed_keeping_first_order(self):
        assert ms._expr_column_refs("concat(page, action, page)") == ["page", "action"]


# ═══════════════════════════════════════════════════════════════════
# planner 编译透传（_ColumnResolver._col → plan）
# ═══════════════════════════════════════════════════════════════════

PHYS_EXPR = {
    "osInfo": {"data_type": "varchar", "business_desc": "终端环境信息"},
    "event_type": {"data_type": "varchar", "business_desc": "事件类型"},
    "view.url": {"data_type": "varchar", "business_desc": "页面URL"},
}
DIMS_EXPR = {
    "终端CPU": {"name": "终端CPU", "name_en": "app_cpu", "target_column": EXPR,
               "category": "属性", "aliases": [], "value_labels": {}},
    "终端档位": {"name": "终端档位", "name_en": "app_tier",
               "target_column": EXPR, "category": "属性", "aliases": [],
               "value_labels": {"1": "高配", "0": "低配"}},
    "页面URL": {"name": "页面URL", "name_en": "page_url", "target_column": "view.url",
               "category": "属性", "aliases": [], "value_labels": {}},
}
METRICS_EXPR = {
    "页面浏览量": {"name": "页面浏览量", "name_en": "m_pv",
                "formula": "SUM(CASE WHEN event_type='view' THEN 1 ELSE 0 END)",
                "formula_dialects": None, "agg_type": "SUM", "default_agg": "SUM",
                "unit": "次", "description": "", "aliases": [], "formula_dialects": None},
}


@pytest.fixture
def patched(monkeypatch):
    monkeypatch.setattr(_ColumnResolver, "_load_phys", lambda self: dict(PHYS_EXPR))
    monkeypatch.setattr(_ColumnResolver, "_load_dims", lambda self: dict(DIMS_EXPR))
    monkeypatch.setattr(_ColumnResolver, "_load_metrics",
                        lambda self: dict(METRICS_EXPR))


def _binding(db_type="sls"):
    return ResolvedBinding(object_key="app_usage_event", datasource_id=1,
                           physical_table=TABLE, db_type=db_type)


def _resolver(binding=None, dialect="postgres", prefix=""):
    return _ColumnResolver(binding or _binding(), dialect=dialect,
                           column_prefix=prefix)


class TestPlannerExpressionCompile:
    def test_col_passes_expression_through_unquoted(self, patched):
        r = _resolver()
        # 表达式不是标识符：不得包反引号/双引号（历史缺陷根因）
        assert r._col(EXPR) == EXPR

    def test_col_still_quotes_dotted_column(self, patched):
        # 表达式先判不等于放开点号列：`view.url` 照旧整体引号
        r = _resolver()
        assert r._col("view.url") == '"view.url"'

    def test_expression_not_prefixed_in_join_side(self, patched):
        # 表达式不是单个列引用，JOIN 侧前缀不得落在函数外
        r = _resolver(prefix="t1")
        assert r._col(EXPR) == EXPR
        assert r._col("view.url") == 't1."view.url"'

    def test_compiled_sql_contains_expression(self, patched):
        q = SemanticQuery(object="app_usage_event", metrics=["页面浏览量"],
                          dimensions=["终端CPU"], limit=10)
        p = plan(q, _binding())
        assert f"'{EXPR}'" not in p.sql  # 不是字符串字面量
        assert EXPR in p.sql
        # 不得被任何引号族整体包住
        assert '"json_extract_scalar' not in p.sql
        assert "`json_extract_scalar" not in p.sql
        # SELECT 与 GROUP BY 同一口径（各出现一次以上）
        assert p.sql.count(EXPR) >= 2
        gb = p.sql.split("GROUP BY", 1)[1]
        assert EXPR in gb

    def test_expression_with_value_labels_renders_case(self, patched):
        q = SemanticQuery(object="app_usage_event", metrics=["页面浏览量"],
                          dimensions=["终端档位"], limit=10)
        p = plan(q, _binding())
        # CASE 条件列就是表达式本身（SELECT/GROUP BY 同一 CASE），ELSE 转文本防混型
        assert f"CASE {EXPR} WHEN" in p.sql
        assert f"ELSE {EXPR}::text END" in p.sql
        assert "高配" in p.sql

    def test_expression_dimension_as_filter_renders_where(self, patched):
        q = SemanticQuery(
            object="app_usage_event", metrics=["页面浏览量"],
            filters=[SemanticFilter(dim="终端CPU", op="eq", value="i7-13620H")],
            limit=10)
        p = plan(q, _binding())
        where = p.sql.split("WHERE", 1)[1]
        assert EXPR in where
        assert "i7-13620H" in where


# ═══════════════════════════════════════════════════════════════════
# planner 编译透传：concat 事件名维度（SELECT / GROUP BY / WHERE 同口径）
# ═══════════════════════════════════════════════════════════════════

CONCAT_PHYS = {
    "page": {"data_type": "varchar", "business_desc": "界面路径"},
    "action": {"data_type": "varchar", "business_desc": "事件形态"},
    "target": {"data_type": "varchar", "business_desc": "操作目标"},
}
CONCAT_DIMS = {
    "事件名称": {"name": "事件名称", "name_en": "event_name",
               "target_column": CONCAT_EXPR, "category": "属性",
               "aliases": [], "value_labels": {}},
}


@pytest.fixture
def patched_concat(monkeypatch):
    monkeypatch.setattr(_ColumnResolver, "_load_phys", lambda self: dict(CONCAT_PHYS))
    monkeypatch.setattr(_ColumnResolver, "_load_dims", lambda self: dict(CONCAT_DIMS))
    monkeypatch.setattr(_ColumnResolver, "_load_metrics",
                        lambda self: dict(METRICS_EXPR))


class TestPlannerConcatCompile:
    def test_col_passes_concat_through_unquoted(self, patched_concat):
        # 表达式不是标识符：不得被引号族整体包住（否则 SLS 报非法标识符）
        assert _resolver()._col(CONCAT_EXPR) == CONCAT_EXPR

    def test_compiled_sql_groups_by_same_expression(self, patched_concat):
        q = SemanticQuery(object="app_usage_event", metrics=["页面浏览量"],
                          dimensions=["事件名称"], limit=10)
        p = plan(q, _binding())
        assert CONCAT_EXPR in p.sql
        assert p.sql.count(CONCAT_EXPR) >= 2
        gb = p.sql.split("GROUP BY", 1)[1]
        assert CONCAT_EXPR in gb
        assert '"concat' not in p.sql
        assert "`concat" not in p.sql

    def test_concat_dimension_as_filter_renders_where(self, patched_concat):
        q = SemanticQuery(
            object="app_usage_event", metrics=["页面浏览量"],
            filters=[SemanticFilter(dim="事件名称", op="eq", value="/scanEnd/")],
            limit=10)
        p = plan(q, _binding())
        where = p.sql.split("WHERE", 1)[1]
        assert CONCAT_EXPR in where
        assert "/scanEnd/" in where


# ═══════════════════════════════════════════════════════════════════
# 消费方兜底（to_palantir 不切表达式碎片）
# ═══════════════════════════════════════════════════════════════════

class TestToPalantirExpressionNames:
    def _pal(self, props, dims):
        from backend.modules.catalog.services import ontology_service as o
        doc = {"objects": [{
            "key": "app_usage_event", "display_name": "应用使用事件",
            "properties": props, "dimensions": dims,
            "metrics": [], "links": []}]}
        return o.to_palantir(doc)

    def test_expression_dimension_uses_business_name(self):
        pal = self._pal([], [
            {"name": "app_cpu", "display_name": "终端CPU", "target_column": EXPR}])
        names = [p["name"] for p in pal["object_types"][0]["properties"]]
        assert names == ["终端CPU"]
        assert "cpu')" not in names[0]

    def test_expression_property_uses_business_name(self):
        pal = self._pal(
            [{"name": "终端CPU", "column": EXPR}], [])
        names = [p["name"] for p in pal["object_types"][0]["properties"]]
        assert names == ["终端CPU"]

    def test_dotted_column_still_takes_last_segment(self):
        # 带点平铺列（非表达式）行为不变：取末段
        pal = self._pal(
            [{"name": "页面URL", "column": "view.url"}],
            [{"name": "page_url", "display_name": "页面URL",
              "target_column": "view.url"}])
        names = [p["name"] for p in pal["object_types"][0]["properties"]]
        assert names == ["url", "url"]

    def test_concat_expression_uses_business_name(self):
        pal = self._pal([], [
            {"name": "event_name", "display_name": "事件名称",
             "target_column": CONCAT_EXPR}])
        names = [p["name"] for p in pal["object_types"][0]["properties"]]
        assert names == ["事件名称"]
