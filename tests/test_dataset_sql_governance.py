"""查询数据集 = 平台内唯一"可信任预制 SQL"通道 —— 注册校验 / 方言正文 / 下钻 / 治理（离线单测）。

覆盖三处此前无人守的门：
1. **注册侧**（`viz/services/dataset_registry`）：正文只读校验（拒 DDL/DML/多语句）、
   `sql_bodies` 方言键合法性（拒永不命中的死键）、参数声明可试渲染、
   `field_config` 度量表达式只允许引用已声明列；
2. **编译侧**（`semantics/dataset_compiler`）：engine → family → generic 取正文且
   **不回退其他方言**；静态提表进 `resolved_tables` 使预制 SQL 同样受 RLS 改写；
   声明字段后 `dimensions/measures/filters/time_grain` 在结果上再编译一层聚合；
3. **语义层绑定**（`planner._plan_dataset`）：数据集配了行级 scope 时拒绝作为对象绑定
   （scope 只在 query_dataset 通道按身份施加，静默绕过 = 少一层过滤）；
   目标源必须落在数据集「可用数据源范围」内（一份预制 SQL 只在它声明过的源上可信）。
"""

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from backend.modules.viz.services import dataset_registry as reg
from backend.semantics import planner
from backend.semantics.dataset_compiler import (
    DatasetCompileError, _split_top_level_with, compile_dataset, hoist_top_level_with,
)
from backend.semantics.models import Guardrail, ResolvedBinding, SemanticQuery

# ── 夹具：跨引擎漏斗数据集 ──────────────────────────────────────
# 分工：正文只负责"按实体判序"（两级聚合的内层，输出 实体×已达步序 明细），
# "去重计数 + 维度下钻"交给外层编译 —— 一条数据集服务所有步骤/渠道/日期切片。

_PER_ENTITY = ("SELECT uid, "
               "MIN(CASE WHEN event_name = 'item' THEN event_time END) AS t_item, "
               "MIN(CASE WHEN event_name = 'pay' THEN event_time END) AS t_pay, "
               "MAX(channel) AS channel, MAX(stat_date) AS stat_date "
               "FROM t_rum WHERE stat_date >= ${start_date} GROUP BY uid")
_LEVELS = ("SELECT uid, CASE WHEN t_pay IS NOT NULL AND t_pay >= t_item "
           "AND t_pay <= t_item + INTERVAL ${window_sec} SECOND THEN 2 ELSE 1 END AS lvl, "
           "channel, stat_date FROM (" + _PER_ENTITY + ") e WHERE t_item IS NOT NULL")


def _funnel_body(table: str = "t_rum") -> str:
    """可移植漏斗正文（MySQL 8 / PG / Doris 同构，不依赖引擎专有函数）。"""
    return ("SELECT e.uid AS entity, s.step_order AS step_order, "
            "e.channel AS channel, e.stat_date AS stat_date FROM ("
            + _LEVELS.replace("t_rum", table) + ") e "
            "JOIN (SELECT 1 AS step_order UNION ALL SELECT 2) s "
            "ON s.step_order <= e.lvl")


BODIES = {
    # generic = 可移植写法（MySQL/Doris/PG 同构），引擎键只放真正不同的实现
    "generic": _funnel_body(),
    "sls": ('SELECT e."pcId" AS entity, s.step_order AS step_order, '
            'e.channel AS channel, e.stat_date AS stat_date FROM ('
            'SELECT "pcId", CASE WHEN max(ts) > min(ts) THEN 2 ELSE 1 END AS lvl, '
            'max("channel") AS channel, max("stat_date") AS stat_date '
            'FROM observability_rum GROUP BY "pcId") e '
            'JOIN (SELECT 1 AS step_order UNION ALL SELECT 2) s '
            'ON s.step_order <= e.lvl'),
}

FIELDS = [
    {"field": "stat_date", "label": "统计日期", "role": "dimension", "is_time": True},
    {"field": "channel", "label": "渠道", "role": "dimension"},
    {"field": "step_order", "label": "步骤序号", "role": "dimension"},
    {"field": "entity", "label": "到达实体数", "role": "measure",
     "expr": "COUNT(DISTINCT entity)", "unit": "个"},
    {"field": "session_cnt", "label": "会话数", "role": "measure", "agg": "COUNT"},
]

VARIABLES = {
    "start_date": {"type": "date"},
    "window_sec": {"type": "int", "default": 1800},
    "channel": {"type": "enum", "values": ["App", "Web"]},
}


def _ds(**over):
    row = {
        "id": 9001, "name": "路径漏斗", "source_type": "sql", "object_key": "",
        "datasource_id": 0, "sql_query": _funnel_body(),
        "available_datasources": json.dumps([SRC_NAME], ensure_ascii=False),
        "variables": json.dumps(VARIABLES),
        "sql_bodies": json.dumps(BODIES),
        "touched_tables": json.dumps(["t_rum"]),
        "field_config": json.dumps(FIELDS, ensure_ascii=False),
        "certified": 1,
    }
    row.update(over)
    return row


def _bind(db_type="mysql", **over):
    row = dict(object_key="path_funnel", datasource_id=7, physical_table="",
               db_name="stardb", db_type=db_type, bind_kind="dataset",
               dataset_ref="路径漏斗",
               guardrail=Guardrail(query_mode="raw_source", max_rows=5000))
    row.update(over)
    return ResolvedBinding(**row)


# 绑定目标源(id=7)的业务名：planner 的可用范围解析直读元库，测试里用内存清单替掉
SRC_NAME = "业务源A"


class _FakeCursor:
    def __init__(self, rows):
        self._rows = rows
        self._hit = []

    def execute(self, sql, params=None):
        norm = " ".join(str(sql).split()).lower()
        args = tuple(params or ())
        if "from adh_datasources" in norm and "name in" in norm:
            self._hit = [r for r in self._rows if r["name"] in set(args)]
        elif "from adh_datasources" in norm and "id = %s" in norm:
            self._hit = [r for r in self._rows if r["id"] == int(args[0])]
        else:
            self._hit = []

    def fetchall(self):
        return list(self._hit)

    def fetchone(self):
        return self._hit[0] if self._hit else None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeConn:
    """内存数据源清单（只喂 adh_datasources 的 name/id 解析）。"""

    def __init__(self, rows):
        self._rows = rows

    def cursor(self):
        return _FakeCursor(self._rows)

    def close(self):
        pass


@pytest.fixture
def stub_dataset(monkeypatch):
    """把数据集装载/源清单换成内存行（不碰元库），返回可改写的 holder。"""
    holder = {"row": _ds()}
    monkeypatch.setattr(planner, "_load_dataset_row",
                        lambda ref: dict(holder["row"]) if ref else None)
    monkeypatch.setattr(planner, "_dataset_has_scopes", lambda _id: False)
    monkeypatch.setattr(planner, "get_metadata_conn",
                        lambda: _FakeConn([{"id": 7, "name": SRC_NAME}]))
    return holder


# ── 1. 注册校验 ─────────────────────────────────────────────────

class TestDatasetRegistration:
    def _base(self, **over):
        data = {"name": "路径漏斗", "sql_query": _funnel_body(),
                "variables": VARIABLES, "dialect": "generic"}
        data.update(over)
        return data

    def test_valid_definition_passes_and_extracts_tables(self):
        errors, stored = reg.validate_definition(
            self._base(sql_bodies=BODIES, field_config=FIELDS))
        assert errors == [], errors
        assert json.loads(stored["touched_tables"]) == ["observability_rum", "t_rum"]

    def test_write_sql_is_rejected(self):
        errors, _ = reg.validate_definition(
            self._base(sql_query="DELETE FROM t_rum WHERE 1=1"))
        assert errors and "只读" in errors[0]

    def test_multi_statement_is_rejected(self):
        errors, _ = reg.validate_definition(
            self._base(sql_query="SELECT 1 FROM t; SELECT 2 FROM t"))
        assert errors

    def test_dead_dialect_key_is_rejected(self):
        """拼错/未知的引擎键永不命中编译 —— 注册即拒（同 Doris 死键那类缺陷）。"""
        errors, _ = reg.validate_definition(self._base(sql_bodies={"dories": "SELECT a FROM t"}))
        assert any("永不命中" in e for e in errors), errors

    def test_bodies_without_generic_conflict_with_sql_query(self):
        errors, _ = reg.validate_definition(self._base(sql_bodies={"doris": "SELECT a FROM t"}))
        assert any("generic" in e for e in errors), errors

    def test_enum_without_values_rejected(self):
        errors, _ = reg.validate_definition(
            self._base(variables={"channel": {"type": "enum"}}))
        assert any("values" in e for e in errors), errors

    def test_bad_default_is_rejected(self):
        errors, _ = reg.validate_definition(
            self._base(variables={"start_date": {"type": "date", "default": "2024/01/01"}}))
        assert any("default" in e for e in errors), errors

    def test_measure_expr_cannot_reference_undeclared_column(self):
        cols = [{"field": "entity", "label": "到达实体数", "role": "measure",
                 "expr": "SUM(secret_col)"}]
        errors, _ = reg.validate_definition(self._base(field_config=cols))
        assert any("未声明列" in e for e in errors), errors

    def test_bad_role_and_agg_rejected(self):
        errors, _ = reg.validate_definition(self._base(field_config=[
            {"field": "a", "role": "extra"}, {"field": "b", "role": "measure", "agg": "MEDIAN"}]))
        assert any("role=" in e for e in errors), errors
        assert any("agg=" in e for e in errors), errors

    def test_engine_native_curried_function_rejected_with_hint(self):
        """Doris 柯里式 window_funnel(W,'strict')(ts,...) 治理解析器读不动。

        执行前会过同一道只读门，所以注册时必须拦下并给出可移植写法，
        而不是存下来等上线静默报错（no-silent-degradation）。
        """
        errors, _ = reg.validate_definition(self._base(
            sql_query="SELECT uid, window_funnel(1800, 'strict')(event_time, "
                      "event_name = 'item') AS lvl FROM t_rum GROUP BY uid"))
        assert any("只读校验" in e for e in errors), errors
        assert any("MIN(CASE WHEN" in e for e in errors), errors

    def test_bad_dialect_label_rejected(self):
        errors, _ = reg.validate_definition(self._base(dialect="oracle"))
        assert any("dialect=" in e for e in errors), errors


# ── 2. 编译器：方言正文与参数 ───────────────────────────────────

class TestCompilerBodiesAndParams:
    def test_generic_body_used_for_mysql_engine(self):
        out = compile_dataset(_ds(), args={"start_date": "2024-01-01"}, db_type="mysql")
        assert "t_rum" in out.sql and "observability_rum" not in out.sql
        assert out.sql.endswith("LIMIT 200")

    def test_sls_engine_uses_its_own_body(self):
        out = compile_dataset(_ds(), args={"start_date": "2024-01-01"}, db_type="sls")
        assert '"pcId" AS entity' in out.sql
        assert "observability_rum" in out.sql

    def test_missing_engine_and_generic_body_is_refused(self):
        """只注册了 doris 实现时，普通 MySQL 必须拒执行而不是下发 Doris 正文。"""
        with pytest.raises(DatasetCompileError) as e:
            compile_dataset(_ds(sql_bodies=json.dumps({"doris": "SELECT 1 AS a FROM t"}),
                                sql_query=""),
                            args={"start_date": "2024-01-01"}, db_type="mysql")
        assert "未提供" in str(e.value) and "方言实现" in str(e.value)

    def test_explicit_null_marks_unsupported(self):
        with pytest.raises(DatasetCompileError) as e:
            compile_dataset(_ds(sql_bodies=json.dumps({"mysql": None}), sql_query=""),
                            args={"start_date": "2024-01-01"}, db_type="mysql")
        assert "显式声明不支持" in str(e.value)

    def test_undeclared_arg_is_refused(self):
        with pytest.raises(DatasetCompileError) as e:
            compile_dataset(_ds(), args={"start_date": "2024-01-01", "uid": "abc"},
                            db_type="mysql")
        assert "未在数据集声明" in str(e.value)

    def test_missing_required_arg_is_refused(self):
        with pytest.raises(DatasetCompileError) as e:
            compile_dataset(_ds(sql_bodies=None), args={}, db_type="mysql")
        assert "缺少参数" in str(e.value)

    def test_enum_value_out_of_whitelist_is_refused(self):
        with pytest.raises(DatasetCompileError) as e:
            compile_dataset(_ds(), args={"start_date": "2024-01-01", "channel": "Hack"},
                            db_type="mysql")
        assert "必须为" in str(e.value)

    def test_injection_fragment_in_value_is_refused(self):
        with pytest.raises(DatasetCompileError) as e:
            compile_dataset(_ds(), args={"start_date": "2024-01-01", "channel": "x'; DROP TABLE t"},
                            db_type="mysql")
        assert str(e.value)

    def test_default_value_used_when_arg_omitted(self):
        out = compile_dataset(_ds(), args={"start_date": "2024-01-01"}, db_type="mysql")
        assert "INTERVAL 1800 SECOND" in out.sql

    def test_inner_limit_backfill_applied(self):
        out = compile_dataset(_ds(), args={"start_date": "2024-01-01"}, db_type="mysql")
        assert "LIMIT 5000" in out.sql          # 内层保底
        assert "LIMIT 200" in out.sql           # 外层默认

    def test_resolved_tables_from_registered_column(self):
        out = compile_dataset(_ds(), args={"start_date": "2024-01-01"}, db_type="mysql")
        assert out.resolved_tables == ["t_rum"]

    def test_resolved_tables_backfilled_when_column_absent(self):
        """旧行无 touched_tables 时当场静态提表（不得当作"无表可治理"）。"""
        out = compile_dataset(_ds(touched_tables=None),
                              args={"start_date": "2024-01-01"}, db_type="mysql")
        assert "t_rum" in out.resolved_tables

    def test_missing_sql_is_refused(self):
        with pytest.raises(DatasetCompileError) as e:
            compile_dataset(_ds(sql_query="", sql_bodies=None), args={}, db_type="mysql")
        assert "缺少执行 SQL" in str(e.value)


# ── 3. 编译器：输出列下钻（可组合的 mini-MDL）──────────────────

class TestCompilerComposition:
    def test_dimensions_and_measures_compose(self):
        out = compile_dataset(_ds(), args={"start_date": "2024-01-01"},
                              dimensions=["渠道"], measures=["到达实体数"], db_type="mysql")
        assert "COUNT(DISTINCT entity) AS `到达实体数`" in out.sql
        assert "`channel` AS `渠道`" in out.sql
        assert "GROUP BY `channel`" in out.sql
        assert out.resolution_sources["到达实体数"] == "dataset_field"

    def test_agg_based_measure_wraps_column(self):
        out = compile_dataset(_ds(), args={"start_date": "2024-01-01"},
                              dimensions=["渠道"], measures=["会话数"], db_type="mysql")
        assert "COUNT(`session_cnt`) AS `会话数`" in out.sql

    def test_time_grain_compiles_on_declared_time_column(self):
        out = compile_dataset(_ds(), args={"start_date": "2024-01-01"},
                              dimensions=["统计日期"], measures=["到达实体数"],
                              time_grain="month", db_type="mysql")
        assert "DATE_FORMAT(`stat_date`, '%Y-%m')" in out.sql

    def test_pg_quoting_for_pg_family(self):
        out = compile_dataset(_ds(), args={"start_date": "2024-01-01"},
                              dimensions=["统计日期"], measures=["到达实体数"],
                              time_grain="month", db_type="postgres")
        assert 'to_char("stat_date", \'YYYY-MM\')' in out.sql
        assert 'COUNT(DISTINCT entity) AS "到达实体数"' in out.sql

    def test_filter_on_declared_field_pushed_to_outer_where(self):
        out = compile_dataset(_ds(), args={"start_date": "2024-01-01"},
                              dimensions=["渠道"], measures=["到达实体数"],
                              filters=[{"field": "步骤序号", "op": "gte", "value": 2}],
                              db_type="mysql")
        assert "WHERE `step_order` >= 2" in out.sql

    def test_like_filter_compiles(self):
        """回归: like 曾放在符号表判定之后 → 永远返回 None（报成"无法解析过滤字段"）。"""
        out = compile_dataset(_ds(), args={"start_date": "2024-01-01"},
                              dimensions=["渠道"], measures=["到达实体数"],
                              filters=[{"field": "渠道", "op": "like", "value": "Web"}],
                              db_type="mysql")
        assert "WHERE `channel` LIKE '%Web%'" in out.sql, (out.sql, out.warnings)
        assert not out.unresolved

    def test_like_keeps_caller_pattern_and_refuses_bad_op_with_true_reason(self):
        # 调用方已带通配符（如 URL 子串匹配）时不二次包裹
        out = compile_dataset(_ds(), args={"start_date": "2024-01-01"},
                              dimensions=["渠道"], measures=["到达实体数"],
                              filters=[{"field": "渠道", "op": "like", "value": "%di%ct%"}],
                              db_type="mysql")
        assert "LIKE '%di%ct%'" in out.sql, out.sql
        # 字段能解析而算子不合法时,错因说算子/取值,不得报成"字段未解析"
        out2 = compile_dataset(_ds(), args={"start_date": "2024-01-01"},
                               dimensions=["渠道"], measures=["到达实体数"],
                               filters=[{"field": "渠道", "op": "regex", "value": "x"}],
                               db_type="mysql")
        assert any("已识别，但过滤条件无法渲染" in w for w in out2.warnings), out2.warnings
        assert not any("无法解析过滤字段" in w for w in out2.warnings), out2.warnings

    def test_order_by_alias(self):
        out = compile_dataset(_ds(), args={"start_date": "2024-01-01"},
                              dimensions=["渠道"], measures=["到达实体数"],
                              order=[{"by": "到达实体数", "desc": True}], db_type="mysql")
        assert "ORDER BY `到达实体数` DESC" in out.sql

    def test_undeclared_name_returns_candidates_not_guessed_column(self):
        out = compile_dataset(_ds(), args={"start_date": "2024-01-01"},
                              measures=["转化率提升幅度"], dimensions=["渠道"], db_type="mysql")
        assert any("无法解析指标" in w for w in out.warnings), out.warnings
        assert "转化率提升幅度" not in out.sql
        assert out.unresolved and out.unresolved[0]["reason"] == "dataset_field_unresolved"

    def test_semantic_only_fields_are_ignored(self):
        """from=semantic 的项描述的是本体字段，不是 SQL 输出列 → 不参与解析。"""
        fields = FIELDS + [{"field": "obj_only", "label": "语义字段", "role": "dimension",
                            "from": "semantic"}]
        out = compile_dataset(_ds(field_config=json.dumps(fields, ensure_ascii=False)),
                              args={"start_date": "2024-01-01"},
                              dimensions=["语义字段"], measures=["到达实体数"], db_type="mysql")
        assert any("无法解析维度" in w for w in out.warnings), out.warnings

    def test_special_char_alias_is_always_quoted(self):
        """业务名含 ()/% 时 AS 与 ORDER BY 必须包引号（别名是名字不是表达式）。"""
        fields = [
            {"field": "step_name", "label": "步骤名", "role": "dimension"},
            {"field": "user_count", "label": "层间转化率(%)", "role": "measure", "agg": "SUM"},
        ]
        out = compile_dataset(_ds(field_config=json.dumps(fields, ensure_ascii=False)),
                              args={"start_date": "2024-01-01"},
                              dimensions=["步骤名"], measures=["层间转化率(%)"],
                              order=[{"by": "层间转化率(%)", "desc": True}], db_type="mysql")
        assert "AS `层间转化率(%)`" in out.sql
        assert "ORDER BY `层间转化率(%)` DESC" in out.sql
        out_pg = compile_dataset(_ds(field_config=json.dumps(fields, ensure_ascii=False)),
                                 args={"start_date": "2024-01-01"},
                                 dimensions=["步骤名"], measures=["层间转化率(%)"],
                                 order=[{"by": "层间转化率(%)", "desc": True}], db_type="postgres")
        assert 'AS "层间转化率(%)"' in out_pg.sql

    def test_no_field_config_with_dims_warns_explicitly(self):
        """未声明字段却要求聚合：显式告警并回落明细，绝不猜列。"""
        out = compile_dataset(_ds(field_config=None), args={"start_date": "2024-01-01"},
                              dimensions=["渠道"], measures=["到达实体数"], db_type="mysql")
        assert out.sql.startswith("SELECT * FROM (")
        assert any("field_config" in w for w in out.warnings), out.warnings


# ── 4. 语义层绑定（planner._plan_dataset）──────────────────────

class TestPlannerDatasetBinding:
    def _query(self, **over):
        base = dict(object="path_funnel", params={"start_date": "2024-01-01"})
        base.update(over)
        return SemanticQuery(**base)

    def test_plan_produces_sql_and_tables(self, stub_dataset):
        planned = planner.plan(self._query(), _bind(db_type="doris"))
        assert planned.sql and "t_rum" in planned.sql
        assert planned.resolved_tables == ["t_rum"]
        assert planned.provenance["dataset_ref"] == "路径漏斗"
        assert planned.provenance["dataset_certified"] is True

    def test_missing_dataset_ref_is_refused(self, stub_dataset):
        planned = planner.plan(self._query(), _bind(dataset_ref=""))
        assert planned.sql == ""
        assert any("dataset_ref" in w for w in planned.warnings), planned.warnings

    def test_unknown_dataset_is_refused(self, monkeypatch):
        monkeypatch.setattr(planner, "_load_dataset_row", lambda ref: None)
        monkeypatch.setattr(planner, "_dataset_has_scopes", lambda _id: False)
        planned = planner.plan(self._query(), _bind())
        assert planned.sql == ""
        assert any("不存在或已停用" in w for w in planned.warnings), planned.warnings

    def test_dataset_with_row_scopes_cannot_be_bound(self, monkeypatch):
        """scope 只在 query_dataset 通道按身份施加；作为对象绑定会静默少一层过滤 → 拒。"""
        monkeypatch.setattr(planner, "_load_dataset_row", lambda ref: _ds())
        monkeypatch.setattr(planner, "_dataset_has_scopes", lambda _id: True)
        planned = planner.plan(self._query(), _bind())
        assert planned.sql == ""
        assert any("行级范围" in w for w in planned.warnings), planned.warnings

    def test_es_execution_dataset_cannot_be_bound(self, monkeypatch):
        """ES 执行通道的数据集不得按目标源方言二次编译（ES SQL 无派生表）→ 显式拒。

        锁两点：① 判据是执行源 db_type（L0 `is_es_datasource`）而不是已退役的
        `source_type='es'`/`es_pattern` 行形状（拿它判会恒 false，这道门静默失效）；
        ② 拒绝文案不得再讲“不在数据权限治理域”——ES 数据源型数据集现在就在治理域内，
        不可做的是“归到关系源上二次编译”这件事（no-silent-degradation：原因要说对）。
        """
        from backend.common.db import datasource_db

        monkeypatch.setattr(planner, "_load_dataset_row",
                            lambda ref: dict(_ds(), source_type="sql", es_pattern="", datasource_id=17))
        monkeypatch.setattr(planner, "_dataset_has_scopes", lambda _id: False)
        monkeypatch.setattr(datasource_db, "is_es_datasource", lambda _id: True)
        planned = planner.plan(self._query(), _bind())
        assert planned.sql == ""
        text = " ".join(planned.warnings)
        assert "Elasticsearch 数据源" in text and "query_dataset" in text, planned.warnings
        assert "不在数据权限治理域" not in text, planned.warnings

    def test_window_mode_on_dataset_is_refused(self, stub_dataset):
        planned = planner.plan(
            self._query(window={"type": "rank", "metric": "到达实体数"}), _bind())
        assert planned.sql == ""
        assert any("window 不支持数据集对象" in w for w in planned.warnings), planned.warnings

    def test_time_window_is_visible_warning_not_silent(self, stub_dataset):
        """intent 带 time_window 而数据集不认：必须显式告警（否则用户以为窗口生效了）。"""
        planned = planner.plan(self._query(time_window="7d"), _bind())
        assert any("忽略 time_window" in w for w in planned.warnings), planned.warnings

    def test_param_named_filter_is_not_duplicated_as_where(self, stub_dataset):
        planned = planner.plan(
            self._query(metrics=["到达实体数"], dimensions=["步骤序号"],
                        filters=[{"dim": "window_sec", "op": "eq", "value": 3600}]),
            _bind(db_type="mysql"))
        assert "INTERVAL 3600 SECOND" in planned.sql     # 作为参数渲染进正文
        outer = planned.sql.split(") AS _ds_base")[-1]
        assert "WHERE" not in outer                       # 外层不重复下推


# ── 5. SLS/Presto 非 ASCII 标识符兼容（外层投影 ASCII 别名 + header 映回）─────────

class TestSlsAsciiAliasMapping:
    """SLS 端点拒绝非 ASCII 标识符：语义层外层投影必须用 ASCII 槽位并记录 ASCII->业务名映射，
    执行后映回；其他方言（MySQL/PG/Doris）必须保持中文别名不变（否则回归破坏既有取数）。"""

    def test_sls_outer_projection_uses_ascii_alias_and_header_map(self):
        out = compile_dataset(_ds(), args={"start_date": "2024-01-01"},
                              dimensions=["渠道"], measures=["到达实体数"],
                              order=[{"by": "到达实体数", "desc": True}], db_type="sls")
        # 全 SQL（含正文）不得出现中文标识符，改用稳定 ASCII 槽位
        assert "渠道" not in out.sql and "到达实体数" not in out.sql
        assert 'AS "o0"' in out.sql and 'AS "o1"' in out.sql
        assert 'ORDER BY "o1" DESC' in out.sql
        assert out.header_map == {"o0": "渠道", "o1": "到达实体数"}

    def test_mysql_and_pg_keep_business_alias_unchanged(self):
        """非 SLS 通道不得被改动：中文别名照旧，header_map 为空。"""
        for db in ("mysql", "postgres"):
            out = compile_dataset(_ds(), args={"start_date": "2024-01-01"},
                                  dimensions=["渠道"], measures=["到达实体数"], db_type=db)
            assert not out.header_map
            assert "到达实体数" in out.sql and "渠道" in out.sql

    def test_planner_propagates_header_map_for_sls_binding(self, stub_dataset):
        planned = planner.plan(
            self._query(metrics=["到达实体数"], dimensions=["渠道"],
                        params={"start_date": "2024-01-01"}), _bind(db_type="sls"))
        assert planned.output_header_map == {"o0": "渠道", "o1": "到达实体数"}

    def _query(self, **over):
        base = dict(object="path_funnel", params={"start_date": "2024-01-01"})
        base.update(over)
        return SemanticQuery(**base)


# ── 6. 数据集字段别名可解析（字典广告的别名与数据集对象一致）──

class TestDatasetFieldAliases:
    def test_alias_resolves_to_declared_measure(self):
        fields = [
            {"field": "channel", "label": "渠道", "role": "dimension", "aliases": ["地区"]},
            {"field": "entity", "label": "到达实体数", "role": "measure",
             "expr": "COUNT(DISTINCT entity)", "aliases": ["PV", "到达用户数"]},
        ]
        out = compile_dataset(_ds(field_config=json.dumps(fields, ensure_ascii=False)),
                              args={"start_date": "2024-01-01"},
                              dimensions=["地区"], measures=["PV"], db_type="mysql")
        assert "COUNT(DISTINCT entity)" in out.sql and "`channel`" in out.sql
        assert not out.unresolved

    def test_unknown_alias_still_returns_candidates(self):
        fields = [{"field": "entity", "label": "到达实体数", "role": "measure",
                   "expr": "COUNT(DISTINCT entity)", "aliases": ["PV"]}]
        out = compile_dataset(_ds(field_config=json.dumps(fields, ensure_ascii=False)),
                              args={"start_date": "2024-01-01"},
                              measures=["不存在的别名"], db_type="mysql")
        assert out.unresolved and out.unresolved[0]["reason"] == "dataset_field_unresolved"


# ── 7. SLS/Presto 拒子查询内的 WITH：flat 判据 + 顶层 WITH 上提（2026-12-15 现网缺陷）──
# 现网证据：数据集 #4（13 步漏斗，WITH 正文 + field_config）认证后仍 100% 报
# `logstore stage_counts does not exist`，而 #31（同正文、无 field_config）实测能跑 8 行。
# 两个原因：① `_where_from` 无过滤时返回空串而非 None → 带 field_config 就走包裹；
# ② 包裹形态把 WITH 塞进子查询 → SLS 拒。下钻（传维度）是 #4 的存在意义，必须能跑。

_SLS_CTE_BODY = (
    'WITH user_funnel AS (\n'
    '  SELECT "pcId", window_funnel(CAST(${window_sec} AS BIGINT), "timestamp", '
    "ARRAY[\"event_name\" = '/scanBegin/', \"event_name\" = '/scanEnd/']) AS level\n"
    '  FROM observability_rum\n'
    '), stage_counts AS (\n'
    '  SELECT level, count(*) AS user_count FROM user_funnel GROUP BY level\n'
    ')\n'
    'SELECT level AS step_name, user_count FROM stage_counts ORDER BY level LIMIT 1000'
)

_SLS_FIELDS = [
    {"field": "step_name", "label": "步骤名", "role": "dimension"},
    {"field": "user_count", "label": "到达用户数", "role": "measure", "agg": "SUM"},
]


def _sls_ds(**over):
    row = _ds(
        sql_query=_SLS_CTE_BODY,
        sql_bodies=json.dumps({"sls": _SLS_CTE_BODY}),
        variables=json.dumps({"window_sec": {"type": "int", "default": 1800}}),
        field_config=json.dumps(_SLS_FIELDS, ensure_ascii=False),
        touched_tables=json.dumps(["observability_rum"]),
    )
    row.update(over)
    return row


def _wrapped_region(sql: str) -> str:
    """`FROM (` 与 `) AS _ds_base` 之间的子查询正文。"""
    head = sql.split("FROM (", 1)
    assert len(head) == 2, f"没有包裹子查询: {sql[:120]}"
    return head[1].rsplit(") AS _ds_base", 1)[0]


class TestSlsTopLevelWith:
    def test_detail_shape_with_field_config_stays_flat(self):
        """带 field_config 但本次不传维度/过滤 → 明细形状直发（空 where 不等于“需要外层 WHERE”）。"""
        out = compile_dataset(_sls_ds(), args={"window_sec": 1800}, db_type="sls")
        assert out.sql.lstrip().upper().startswith("WITH ")
        assert "_ds_base" not in out.sql, "无外层投影/过滤/排序时不得包裹（WITH 会被 SLS 拒）"

    def test_projection_hoists_top_level_with(self):
        """带维度下钻 → CTE 前缀提到语句最前，外层只包裹主查询（子查询内无 WITH）。"""
        out = compile_dataset(_sls_ds(), args={"window_sec": 1800},
                              dimensions=["步骤名"], measures=["到达用户数"], db_type="sls")
        assert out.sql.lstrip().upper().startswith("WITH USER_FUNNEL")
        assert "_ds_base" in out.sql
        assert "WITH" not in _wrapped_region(out.sql).upper(), "子查询里仍有 WITH → SLS 必拒"
        assert "GROUP BY" in out.sql.upper()

    def test_filters_and_order_keep_outer_clauses_with_hoisted_cte(self):
        out = compile_dataset(_sls_ds(), args={"window_sec": 1800},
                              dimensions=["步骤名"],
                              filters=[{"field": "步骤名", "op": "eq", "value": "scanBegin"}],
                              order=[{"by": "步骤名", "desc": False}], db_type="sls")
        assert out.sql.lstrip().upper().startswith("WITH ")
        assert "WITH" not in _wrapped_region(out.sql).upper()
        assert "WHERE" in out.sql.upper() and "ORDER BY" in out.sql.upper()

    def test_non_sls_engines_keep_full_body_wrapped(self):
        """MySQL/Doris 不受该限制：整段正文照旧包裹，行为零变化（能跑通的通道不重接）。"""
        out = compile_dataset(_sls_ds(sql_bodies=json.dumps({"generic": _SLS_CTE_BODY})),
                              args={"window_sec": 1800}, dimensions=["步骤名"], db_type="mysql")
        assert out.sql.lstrip().upper().startswith("SELECT ")
        assert "WITH" in _wrapped_region(out.sql).upper()


class TestSplitTopLevelWith:
    def test_multiple_ctes_and_comments(self):
        body = ('WITH /* 注释 */ a AS (SELECT 1 AS x -- 行尾\n), '
                'b (y) AS (SELECT 2) SELECT * FROM a JOIN b ON 1=1')
        head, main = _split_top_level_with(body)
        assert head.rstrip().endswith("(SELECT 2)") and main.startswith("SELECT * FROM a")

    def test_quotes_and_parens_in_literals_do_not_break_scan(self):
        body = ("WITH a AS (SELECT '((' AS p, \") )\" AS q, 'it''s' AS r) "
                "SELECT * FROM a")
        head, main = _split_top_level_with(body)
        assert main == "SELECT * FROM a" and head.startswith("WITH a AS (")

    def test_unrecognized_shapes_return_none(self):
        assert _split_top_level_with("SELECT 'WITH a AS (1)' AS t") is None
        assert _split_top_level_with("WITH a AS (SELECT 1) DELETE FROM t") is None
        assert _split_top_level_with("WITH a AS SELECT 1") is None
        assert hoist_top_level_with("SELECT 1") == ("", "SELECT 1")


class TestScopedWrapHoistsCte:
    def test_scope_wrap_keeps_cte_out_of_subquery(self):
        from backend.modules.viz.services import dataset_service

        sql = dataset_service._scoped_sql(_SLS_CTE_BODY, " WHERE `step_name` = 'scanBegin'", 20)
        assert sql.startswith("WITH user_funnel AS (")
        assert "WITH" not in sql.split("FROM (", 1)[1].upper()

    def test_scope_wrap_unchanged_for_plain_select(self):
        from backend.modules.viz.services import dataset_service

        sql = dataset_service._scoped_sql("SELECT a FROM t LIMIT 5", "", 20)
        assert sql == "SELECT * FROM (SELECT a FROM t LIMIT 5) AS _ds_scoped LIMIT 20"
