"""语义层编译适配器：intent → binding → plan 的确定性编译评测。

**覆盖范围（引用结论前必读）**：本适配器只走 ``shared/semantics/{intent,planner}``
的离线确定性编译，用内存语义目录（``fixtures/demo_semantics``）打桩字典加载。
它**不经过** ``datamind/rag/strategies/graphrag.py``，
也不度量自然语言→intent 的生成准确率。

因此 ``sources`` 分桶是 **planner 的名字解析档位**（dict_exact / dict_alias /
phys_col / physical_desc / fuzzy_rejected），不是检索来源；两者语义不同，
报告里必须分开呈现，不得拿本适配器的通过率给检索层背书。
"""

from __future__ import annotations

import contextlib

from backend.eval.contract import Case
from backend.eval.fixtures import demo_semantics as demo


@contextlib.contextmanager
def _patched_resolver_catalog():
    """把 resolver 的字典/模板加载临时打桩到内存 demo 目录，退出时恢复。

    必须是上下文管理器而非永久替换：否则同进程后续 planner 测试会被污染。
    """
    from backend.semantics import planner
    from backend.semantics.planner import _ColumnResolver

    orig_phys = _ColumnResolver._load_phys
    orig_dims = _ColumnResolver._load_dims
    orig_metrics = _ColumnResolver._load_metrics
    orig_tpl = planner._load_dataset_row
    orig_scopes = planner._dataset_has_scopes
    orig_dsrows = planner._load_datasource_rows

    def _load_phys(self):
        return {c: dict(m) for c, m in demo.PHYS.get(self.binding.physical_table, {}).items()}

    # 注意：demo.DIMS / demo.METRICS 是**按物理表分组的 dict**（表名 → {列名: 元数据}），
    # 且 resolver 期望返回按列名索引的 dict，不是 list。
    def _load_dims(self):
        src = demo.DIMS.get(self.binding.physical_table, {})
        return {k: dict(v) for k, v in src.items()}

    def _load_metrics(self):
        src = demo.METRICS.get(self.binding.physical_table, {})
        return {k: dict(v) for k, v in src.items()}

    def _load_dataset_row(dataset_ref):
        return demo.DATASETS.get(str(dataset_ref or ""))

    def _dataset_has_scopes(_dataset_id):
        return False        # 评测集不依赖真实 scope 表

    _ColumnResolver._load_phys = _load_phys
    _ColumnResolver._load_dims = _load_dims
    _ColumnResolver._load_metrics = _load_metrics
    planner._load_dataset_row = _load_dataset_row
    planner._dataset_has_scopes = _dataset_has_scopes
    # 数据集「可用数据源范围」按业务名解析 → 内存清单（不碰元库）
    planner._load_datasource_rows = lambda names=None, exec_id=0: demo.datasource_rows_for(
        names, exec_id)
    # B2/B3: 跨对象 JOIN 素材打桩(links 邻接 + 跨对象 binding)
    orig_links = planner._load_object_links
    orig_fbind = planner._resolve_foreign_binding
    planner._load_object_links = lambda ds=0: demo.links_for(ds)
    planner._resolve_foreign_binding = lambda key, ds=0: demo.foreign_binding_for(key, ds)
    try:
        yield
    finally:
        _ColumnResolver._load_phys = orig_phys
        _ColumnResolver._load_dims = orig_dims
        _ColumnResolver._load_metrics = orig_metrics
        planner._load_dataset_row = orig_tpl
        planner._dataset_has_scopes = orig_scopes
        planner._load_datasource_rows = orig_dsrows
        planner._load_object_links = orig_links
        planner._resolve_foreign_binding = orig_fbind


def run_case(case: Case) -> dict:
    """跑一条编译用例，返回 ``observed`` 供 contract.check_compile 比对。"""
    from backend.semantics.intent import parse_intent
    from backend.semantics.planner import plan

    payload = case.payload or {}
    observed: dict = {"parsed": None, "bound": False, "planned": False,
                     "sql": "", "warnings": [], "sources": {}, "parse_error": "",
                     "error_code": "", "time_filter": {}}

    with _patched_resolver_catalog():
        # strict=True 由用例显式开启（LLM 主路同口径：未知键/残缺 filter 硬拒）；缺省 False 不影响存量用例。
        q, err, _notes = parse_intent(payload.get("intent") or {},
                                      strict=bool(payload.get("strict", False)))
        if err:
            observed["intent_rejected"] = True
            observed["parse_error"] = err
            return observed

        observed["parsed"] = q
        binding = demo.binding_for(int(payload.get("datasource_id") or 0), q.object)
        # bound 是**是否绑定到对象**（unbound 断言看它），与 parsed 不是一回事：
        # intent 能解析不代表对象在本数据源里存在。
        observed["bound"] = binding is not None
        if binding is None:
            return observed

        p = plan(q, binding)
        if p is None:
            return observed
        prov = p.provenance or {}
        observed["planned"] = True
        observed["sql"] = p.sql or ""
        observed["warnings"] = list(p.warnings or [])
        observed["sources"] = dict(prov.get("resolution_sources") or {})
        observed["error_code"] = str(prov.get("error_code") or "")
        observed["time_filter"] = dict(prov.get("time_filter") or {})
    return observed


SOURCES_LABEL = "解析命中档位（planner 名字解析，非检索来源）"
