"""画布图（render_diagram）回归：只交拓扑、样式归字模库、非法 spec 当场拒收。

锁定口径：
- **spec 不接受颜色/尺寸**（唯一真值源是 UI 字模库主题包）：带色值必须拒，且**不落库**；
- 端点悬空 / 超预算 / 未登记的泳道引用 → 拒收并回可操作原因（不画半张图、不静默丢边）；
- 无可信身份 → 拒（与其余渲染机同口径）；
- `style` 只接受字模业务名，不可用回可用清单（不猜 id、不静默忽略）；
- 带原 doc_id 重调 = 修订同一份（不产生第二份正文）；
- 注册面一致：工具在 TOOL_SERVER_TOOLS / TOOL_SPECS / 提示词契约段三处同时存在，
  且 diagram_style（含此前漏登记的 widget_style / map_tile）都在服务端类别白名单里
  —— 否则表现为「管理页能选、保存必 400」或「契约承诺了模型却调不到」。

离线运行：文档表读写与字模库均用假实现接管，不连库。
"""
from __future__ import annotations

import asyncio
import json

import pytest

from backend.modules.mind.execution.models import ExecutionContext
from backend.modules.mind.execution.sdk_tools import render_tools as rt
from backend.modules.mind.execution.sdk_tools.context import (
    ExecutionContextVar, set_execution_context)
from backend.modules.viz.services import report_document_service as docs
from backend.modules.viz.services.diagram_spec import validate_diagram_spec


GOOD_SPEC = {
    "kind": "state_machine",
    "title": "案例订单状态流转",
    "lanes": [{"key": "case", "label": "案例 Case"}, {"key": "order", "label": "订单 Order"}],
    "nodes": [
        {"key": "draft", "label": "仅表单", "sub": "创建未扫描", "kind": "start", "lane": "case"},
        {"key": "todo", "label": "需处理", "sub": "扫描完未优化", "lane": "case"},
        {"key": "sent", "label": "已发送", "kind": "start", "lane": "order"},
    ],
    "edges": [
        {"from": "draft", "to": "todo", "num": 1, "label": "开始处理"},
        {"from": "todo", "to": "sent", "num": 4, "style": "dashed"},
    ],
    "legend": [{"num": 1, "text": "开始处理：本地端开始处理案例"}],
    "notes": ["案例与订单为 1:N"],
}


def _payload(result):
    return json.loads(result["content"][0]["text"])


class FakeStore:
    """内存文档表：只实现本用例集用到的语句（读写按子句路由）。"""

    def __init__(self):
        self.rows: dict[str, dict] = {}
        self.inserts = 0
        self.updates = 0

    def execute_write(self, sql, params=()):
        if sql.strip().upper().startswith("UPDATE"):
            self.updates += 1
            row = self.rows[str(params[-2])]
            row.update({"title": params[0], "theme": params[1], "template_key": params[2],
                        "body": params[3], "digest": params[4], "size_chars": params[5],
                        "warnings": params[6], "row_counts": params[7]})
            return 1
        self.inserts += 1
        self.rows.setdefault(str(params[0]), {
            "id": params[0], "conversation_id": params[1], "message_uuid": params[2],
            "user_id": params[3], "workspace_id": params[4], "kind": params[5],
            "body_kind": params[6], "title": params[7], "theme": params[8],
            "template_key": params[9], "body": params[10], "digest": params[11],
            "size_chars": params[12], "warnings": params[13], "row_counts": params[14],
        })
        return 1

    def execute_query(self, sql, params=(), fetchone=False):
        text = " ".join(sql.split())
        if text.startswith("SELECT id FROM adh_render_documents"):
            row = self.rows.get(str(params[0]))
            return ({"id": row["id"]} if row else None) if fetchone else \
                ([{"id": row["id"]}] if row else [])
        raise AssertionError(f"假实现未覆盖的语句: {text}")


@pytest.fixture
def store(monkeypatch):
    fake = FakeStore()
    monkeypatch.setattr(docs, "execute_query", fake.execute_query)
    monkeypatch.setattr(docs, "execute_write", fake.execute_write)
    return fake


@pytest.fixture
def spans(monkeypatch):
    from backend import observability
    captured = []
    monkeypatch.setattr(observability, "record_span", lambda **kw: captured.append(kw), raising=False)
    monkeypatch.setattr(observability, "message_uuid", lambda: "msg-uuid-1", raising=False)
    return captured


@pytest.fixture
def ctx():
    token = set_execution_context(ExecutionContext(
        user_id=7, workspace_id=3, user_role="analyst", extra={"conversation_id": 42}))
    yield ExecutionContextVar.get()
    ExecutionContextVar.reset(token)


def _render_diagram(args):
    return asyncio.run(rt.render_diagram(args))


# ── 校验层：形状与"不许带样式" ────────────────────────────────────────

def test_validate_accepts_topology_only():
    spec, errors, notes = validate_diagram_spec(GOOD_SPEC)
    assert errors == []
    assert spec and spec["kind"] == "state_machine"
    assert len(spec["nodes"]) == 3 and len(spec["edges"]) == 2
    # legend 只写了 1，边上有 4 → 不阻断但必须说出来（图上会出现查不到的编号）
    assert any("4" in n for n in notes)


def test_validate_rejects_colors_and_sizes():
    bad = json.loads(json.dumps(GOOD_SPEC))
    bad["nodes"][0]["color"] = "#0037CB"
    bad["edges"][0]["width"] = 3
    spec, errors, _ = validate_diagram_spec(bad)
    assert spec is None
    assert errors and "不接受颜色/尺寸" in errors[0]
    assert any("color" in e for e in errors)


def test_validate_rejects_hanging_endpoint():
    bad = json.loads(json.dumps(GOOD_SPEC))
    bad["edges"].append({"from": "todo", "to": "ghost"})
    spec, errors, _ = validate_diagram_spec(bad)
    assert spec is None
    assert any("终点悬空：ghost" in e for e in errors)


def test_validate_normalizes_kind_alias():
    raw = json.loads(json.dumps(GOOD_SPEC))
    raw["kind"] = "StateDiagram"
    spec, errors, _ = validate_diagram_spec(raw)
    assert errors == [] and spec["kind"] == "state_machine"


def test_validate_rejects_unknown_lane_reference():
    raw = json.loads(json.dumps(GOOD_SPEC))
    raw["nodes"][1]["lane"] = "notDeclared"
    spec, errors, _ = validate_diagram_spec(raw)
    assert spec is None
    assert any("不存在的泳道" in e for e in errors)


def test_validate_passes_through_style_ref():
    raw = json.loads(json.dumps(GOOD_SPEC))
    raw["style_ref"] = "ds_compact"
    spec, errors, _ = validate_diagram_spec(raw)
    # style_ref 是字模引用而不是样式值，必须原样透传（它是"用户点名样式"的唯一落点）
    assert errors == [] and spec["style_ref"] == "ds_compact"


def test_pending_state_kind_is_accepted():
    """pending（进行中/等待）必须是合法语义档。

    系统色板里 chart-3 本就承担“进行中”语义（看板状态列同一用法）；少了这一档，
    模型只能把进行中写成 normal，图上一片中性色看不出流程走到哪。
    与前端 DIAGRAM_NODE_KINDS 同一份清单，两边不得漂移。
    """
    from backend.modules.viz.services.diagram_spec import DIAGRAM_NODE_KINDS
    assert "pending" in DIAGRAM_NODE_KINDS
    raw = json.loads(json.dumps(GOOD_SPEC))
    raw["nodes"][1]["kind"] = "pending"
    spec, errors, _ = validate_diagram_spec(raw)
    assert errors == [] and spec["nodes"][1]["kind"] == "pending"


def test_unknown_state_kind_is_rejected():
    raw = json.loads(json.dumps(GOOD_SPEC))
    raw["nodes"][1]["kind"] = "warning"
    spec, errors, _ = validate_diagram_spec(raw)
    assert spec is None
    assert any("warning" in e for e in errors)


# ── 工具层：落对象 / 拒收 / 身份 ─────────────────────────────────────

def test_render_diagram_stores_spec_and_returns_ref(ctx, store, spans):
    out = _payload(_render_diagram({"title": "案例订单状态流转", "spec": GOOD_SPEC}))
    assert out["doc_id"] and out["body_kind"] == "diagram"
    assert out["node_count"] == 3 and out["edge_count"] == 2
    row = store.rows[out["doc_id"]]
    assert row["body_kind"] == "diagram"
    # 落库的是拓扑：不含任何色值，也不含主题快照（样式渲染时解析，改字模即时生效）
    assert "#" not in row["body"]
    assert row["theme"] is None
    # G5 记账：选道事实必须落下（含成功），否则"画布用得多不多"无从统计
    assert any(s.get("kind") == "delivery_channel" and s.get("name") == "render_diagram" for s in spans)


def test_render_diagram_rejects_styled_spec_without_persisting(ctx, store, spans):
    bad = json.loads(json.dumps(GOOD_SPEC))
    bad["nodes"][0]["fill"] = "#0037CB"
    result = _render_diagram({"title": "带色 spec", "spec": bad})
    out = _payload(result)
    assert result.get("isError")
    assert "不接受颜色/尺寸" in out["error"]
    assert store.rows == {}                       # 校验失败不得落库
    assert out["how_to_fix"]                      # 必须给出路，不只是"失败了"


def test_render_diagram_requires_trusted_identity(store, spans):
    token = set_execution_context(ExecutionContext(
        user_id=0, workspace_id=3, user_role="analyst", extra={"conversation_id": 1}))
    try:
        result = _render_diagram({"title": "无身份", "spec": GOOD_SPEC})
        assert result.get("isError")
        assert store.rows == {}
    finally:
        ExecutionContextVar.reset(token)


def test_render_diagram_repairs_same_doc_id(ctx, store, spans):
    first = _payload(_render_diagram({"title": "状态机", "spec": GOOD_SPEC}))
    second = _payload(_render_diagram({"title": "状态机", "doc_id": first["doc_id"], "spec": GOOD_SPEC}))
    assert second["doc_id"] == first["doc_id"]
    assert store.inserts == 1 and store.updates == 1     # 修订同一份，不产生第二份正文


def test_render_diagram_accepts_flat_args(ctx, store, spans):
    """模型把字段平铺到顶层（不套 spec）时也要能用：只搬运同名键，不猜内容。"""
    flat = {k: v for k, v in GOOD_SPEC.items() if k != "title"}
    out = _payload(_render_diagram({"title": GOOD_SPEC["title"], **flat}))
    assert out["doc_id"] and out["node_count"] == 3


# ── 样式字模：只接受业务名，不可用不静默 ──────────────────────────────

class FakeVisLibrary:
    def __init__(self, rows):
        self._rows = rows

    def list_components(self, category="", include_inactive=False, include_disabled=False):
        return [r for r in self._rows if r["category"] == category]

    def get_component_by_code(self, code):
        return next((r for r in self._rows if r["code"] == code), None)


@pytest.fixture
def vis(monkeypatch):
    from backend.modules.viz.services import vis_library_service as vls
    rows = [
        {"code": "ds_compact", "name": "图形·紧凑排版", "category": "diagram_style",
         "is_active": 1, "is_enabled": 1},
        {"code": "ds_off", "name": "图形·已禁用", "category": "diagram_style",
         "is_active": 1, "is_enabled": 0},
    ]
    service = FakeVisLibrary(rows)
    monkeypatch.setattr(vls, "vis_library_service", service)
    return rows


def test_render_diagram_resolves_style_by_business_name(ctx, store, spans, vis):
    out = _payload(_render_diagram({"title": "紧凑状态机", "spec": GOOD_SPEC, "style": "图形·紧凑排版"}))
    assert out["doc_id"] and out["style"] == "ds_compact"
    assert json.loads(store.rows[out["doc_id"]]["body"])["style_ref"] == "ds_compact"


def test_render_diagram_rejects_unusable_style(ctx, store, spans, vis):
    result = _render_diagram({"title": "禁用样式", "spec": GOOD_SPEC, "style": "图形·已禁用"})
    out = _payload(result)
    assert result.get("isError")
    assert "不可用" in out["error"] and "图形·紧凑排版" in out["error"]   # 回可用清单，不让人猜
    assert store.rows == {}


# ── 注册面一致性（防"代码写了、模型拿不到"或"契约承诺了、工具不存在"）──

def test_render_diagram_registered_everywhere():
    from backend.modules.mind.execution.sdk_tools import TOOL_SERVER_TOOLS
    from backend.modules.mind.execution import chart_contract as cc

    assert "render_diagram" in TOOL_SERVER_TOOLS["render"][1]
    assert any(s["name"] == "render_diagram" for s in rt.TOOL_SPECS)
    assert cc.RENDER_CONTRACT_SECTIONS["render_diagram"] in cc.RENDER_DIAGRAM_SECTION
    # 契约段落的注入由授权决定：没授权就不注入（否则模型会承诺一个调不到的入口）
    granted = cc.granted_render_tools({"tools": [{"name": "mcp__datahub_render__render_diagram"}]})
    assert granted == ["render_diagram"]
    assert cc.granted_render_tools({"tools": []}) == []


def test_vis_categories_include_diagram_and_previously_missing_ones():
    """管理页分类下拉取前端 VIS_CATEGORIES；后端白名单缺项 = 能选不能存（400）。"""
    from backend.modules.viz.services.vis_library_service import CATEGORIES

    for missing in ("diagram_style", "widget_style", "map_tile"):
        assert missing in CATEGORIES, f"字模类别 {missing} 未登记，新建该分类字模必然 400"


def test_sequence_kind_points_to_mermaid_channel():
    """kind=sequence 不拒但必须显式指路 mermaid。

    真机反馈：画布时序图比原来的 mermaid 输出简陋（没有参与者小人、没有挂在消息行的
    状态说明框、没有 alt 分支框）。根因是 spec 契约没有这些槽位，不是渲染 bug。
    刻意不拒收（存量 sequence 文档必须还能渲），但"静默接受"更糟——模型会以为两条
    通道等价，持续选错（no-silent-degradation：缺口要让用户和模型都看见）。
    """
    raw = json.loads(json.dumps(GOOD_SPEC))
    raw["kind"] = "sequence"
    spec, errors, warnings = validate_diagram_spec(raw)
    assert errors == [] and spec["kind"] == "sequence"      # 不阻断
    tips = [w for w in warnings if "mermaid" in w]
    assert tips, "sequence 必须回一条指路 mermaid 的 warning"
    for token in ("sequenceDiagram", "Note over", "activate", "actor"):
        assert token in tips[0], f"warning 要点名缺失的槽位 {token}，否则模型改不动"


def test_canvas_skill_declares_channel_split_in_resident_layer():
    """通道分诊必须同时落在「常驻的 description」与「正文」两处。

    送达机制决定了这一点：正文只在首次调用 render_diagram 时才随结果附带，而
    「时序图该不该调这个工具」是**调用之前**就要做的判断 —— 只写在正文里等于让模型
    先调错一次才知道自己该走 mermaid（白烧一轮工具调用）。
    """
    import pathlib

    root = pathlib.Path(__file__).resolve().parents[1]
    md = (root / "backend/modules/mind/config/skills/canvas-diagram/SKILL.md").read_text(encoding="utf-8")
    # 文件以 `---` 开头：split 出 ['', frontmatter, body]（maxsplit=2 不会被正文里的表格分隔线误切）
    parts = md.split("---", 2)
    assert len(parts) == 3, "SKILL.md 的 frontmatter 分隔符不完整"
    front, rest = parts[1], parts[2]
    # 常驻层（清单行）：图型 → 通道
    assert "sequenceDiagram" in front and "时序图" in front
    assert "actor" in front and "Note over" in front, "description 要说明画布缺哪些槽位"
    # 正文层：mermaid 通道的写法要求（缺了模型就退化成全用 participant、不写 Note）
    for token in ("sequenceDiagram", "Note over", "activate", "alt /", "autonumber"):
        assert token in rest, f"正文缺 {token!r}，mermaid 通道要求没送达"
    # 画布侧：legend 三段式是"过程状态说明"的归口（线上文字被抑制后只能靠它）
    assert "状态：" in rest
