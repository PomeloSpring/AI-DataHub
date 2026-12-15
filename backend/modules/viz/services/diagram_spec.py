"""画布图 spec 的服务端校验 — 与前端 `lib/diagramSpec.ts` 同一口径的第二道门。

为什么服务端也要判一遍（不是重复劳动）：
- 工具回执要**当场**把原因回给模型，让它改完重调；只靠前端校验等于把错图落库，
  用户打开卡片才看到"渲染失败"（与 render_chart 立项理由同源）。
- 落库后的文档对象会被报表复跑、导出、嵌入 SDK 等多处消费，形状必须在入口就合法。

硬约束（`.qoder/rules/ui-vis-library-style.md` §1/§2）：
spec 里**不接受任何颜色/尺寸字面值**。配色与排版的唯一真值源是 UI 字模库
（主题包 `tp_*.diagrams` 段 / `diagram_style` 字模）；一旦允许 spec 带色值，
改字模就不会让存量画布跟着变，等于开出第二套样式源。
"""

from __future__ import annotations

import re
from typing import Any

# 图型档位（与前端 DIAGRAM_KINDS 同一份清单，改一处必须改另一处并有用例钉住）
DIAGRAM_KINDS = ("flowchart", "state_machine", "architecture", "sequence", "mindmap")
# 节点语义档位：只描述"这是什么状态"，颜色与形状由字模的 stateKinds 决定
# pending = “进行中/等待”：与前端 DIAGRAM_NODE_KINDS 同一份口径（两份校验器必须同进同退）。
DIAGRAM_NODE_KINDS = ("start", "normal", "decision", "pending", "terminal", "error")
# 边线型：v1 只支持实线/虚线（回退边用虚线，与参考图一致）
DIAGRAM_EDGE_STYLES = ("solid", "dashed")

# 预算上限：超限的图既看不清也渲染不动，还会把工具结果撑爆 —— 宁拒不放
LIMITS = {"nodes": 60, "edges": 120, "lanes": 8, "groups": 12, "legend": 24, "notes": 8}

_KIND_ALIASES = {
    "flow": "flowchart", "flowchart": "flowchart", "graph": "flowchart", "process": "flowchart",
    "state": "state_machine", "statemachine": "state_machine", "state_machine": "state_machine",
    "statediagram": "state_machine",
    "architecture": "architecture", "arch": "architecture", "deploy": "architecture",
    "sequence": "sequence", "seq": "sequence", "timediagram": "sequence",
    "mindmap": "mindmap", "mind": "mindmap", "tree": "mindmap",
}

# 色值字面值：hex / rgb() / hsl() / CSS 变量引用
_STYLE_LITERAL_RE = re.compile(
    r"#(?:[0-9a-fA-F]{3,8})\b|\brgba?\s*\(|\bhsla?\s*\(|\bvar\s*\(\s*--", re.I)
# 颜色关键字单独判（避免误伤 "style": "dashed" 这类合法值）
_COLOR_WORD_RE = re.compile(r"^(transparent|white|black|red|blue|green|gray|grey|silver|navy)$", re.I)
# spec 里出现这些键 = 模型在试图指定样式而不是描述拓扑。
# 注意 **不含 style**：连线的 `style: solid|dashed` 是线型（拓扑语义），不是样式值；
# 节点上的 style 由下面的显式检查拒收（值写成 #hex 时也会被字面值规则抓到）。
_STYLE_KEY_RE = re.compile(
    r"^(color|fill|stroke|background|bgcolor|bg|font|fontsize|radius|bordercolor|"
    r"borderwidth|width|height|size)$", re.I)


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _is_map(value: Any) -> bool:
    return isinstance(value, dict)


def _find_style_literals(value: Any, path: str, hits: list, limit: int = 6) -> None:
    """递归找出模型塞进来的样式，报错指到具体位置（否则它改不动）。"""
    if len(hits) >= limit:
        return
    if isinstance(value, str):
        if _STYLE_LITERAL_RE.search(value) or _COLOR_WORD_RE.match(value.strip()):
            hits.append(f"{path} 含样式字面值「{value[:40]}」")
        return
    if isinstance(value, (list, tuple)):
        for i, item in enumerate(value):
            _find_style_literals(item, f"{path}[{i}]", hits, limit)
        return
    if _is_map(value):
        for key, sub in value.items():
            if _STYLE_KEY_RE.match(str(key)):
                hits.append(f"{path}.{key} 是样式键（配色/尺寸由主题包决定，spec 不接受）")
                continue
            _find_style_literals(sub, f"{path}.{key}", hits, limit)


def validate_diagram_spec(raw: Any) -> tuple[dict | None, list[str], list[str]]:
    """校验画布 spec → `(归一化 spec | None, errors, warnings)`。

    errors 非空即拒收（调用方必须把原因回给模型，不得落库、不得静默改形状）；
    warnings 不阻断，但要随回执返回，让模型与用户知道这份图有什么缺口。
    """
    errors: list[str] = []
    warnings: list[str] = []
    if not _is_map(raw):
        return None, ["spec 必须是 JSON 对象"], warnings

    hits: list[str] = []
    _find_style_literals(raw, "spec", hits)
    if hits:
        return None, [
            "画布 spec 不接受颜色/尺寸（唯一真值源是 UI 字模库主题包）：\n- " + "\n- ".join(hits)
            + "\n请只描述拓扑与语义档位（nodes/edges/lanes/kind），配色交给主题。",
        ], warnings

    kind_key = _text(raw.get("kind")).lower().replace("-", "_").replace(" ", "_")
    kind = _KIND_ALIASES.get(kind_key) or _KIND_ALIASES.get(_text(raw.get("kind")).lower())
    if not kind:
        errors.append(f"未知图型 kind=\"{raw.get('kind') or ''}\"，可选：{' / '.join(DIAGRAM_KINDS)}")
        kind = "flowchart"
    if kind == "sequence":
        # 不拒（存量 sequence 文档必须还能渲），但必须把缺口说破：spec 没有参与者类型、
        # Note over、激活条、alt/opt 这些槽位。不提醒的话，模型会以为两条通道等价，
        # 持续交出比 mermaid 简陋的时序图（真机反馈就是这么来的）。
        warnings.append(
            "时序图建议改走 mermaid sequenceDiagram 围栏：画布 spec 没有 actor（参与者小人）、"
            "Note over（挂在消息行的状态说明框）、activate（激活条）、alt/opt/loop（分支框）这些槽位，"
            "信息量必然低于 mermaid。mermaid 通道与画布共用同一份主题令牌，不会跳风格。"
        )

    nodes: list[dict] = []
    seen: set[str] = set()
    for item in raw.get("nodes") or []:
        if not _is_map(item):
            errors.append("nodes 里存在非对象项")
            continue
        key = _text(item.get("key")) or _text(item.get("id"))
        label = _text(item.get("label")) or _text(item.get("name"))
        if not key:
            errors.append("存在缺少 key 的节点")
            continue
        if not label:
            errors.append(f"节点 {key} 缺少 label（画布上显示的业务名）")
            continue
        if key in seen:
            errors.append(f"节点 key 重复：{key}")
            continue
        seen.add(key)
        if "style" in item:
            errors.append(f"节点 {key} 不接受 style 键（线型只在连线上有意义，取值 solid / dashed）")
            continue
        node_kind = _text(item.get("kind")) or _text(item.get("state")) or "normal"
        if node_kind not in DIAGRAM_NODE_KINDS:
            errors.append(f"节点 {key} 的 kind=\"{node_kind}\" 非法，可选：{' / '.join(DIAGRAM_NODE_KINDS)}")
            continue
        nodes.append({
            "key": key, "label": label,
            "sub": _text(item.get("sub")) or _text(item.get("desc")) or None,
            "kind": node_kind,
            "lane": _text(item.get("lane")) or None,
            "group": _text(item.get("group")) or None,
        })
    if not nodes:
        errors.append("spec 至少需要一个节点（nodes）")
    if len(nodes) > LIMITS["nodes"]:
        errors.append(f"节点数 {len(nodes)} 超出上限 {LIMITS['nodes']}：请拆分为多张图或减少状态档位")

    edges: list[dict] = []
    for item in raw.get("edges") or []:
        if not _is_map(item):
            errors.append("edges 里存在非对象项")
            continue
        src = _text(item.get("from")) or _text(item.get("source"))
        dst = _text(item.get("to")) or _text(item.get("target"))
        if not src or not dst:
            errors.append("存在缺少 from/to 的连线")
            continue
        # 端点悬空必须硬拒：布局会画出一条没有终点的箭头
        if src not in seen:
            errors.append(f"连线起点悬空：{src}")
            continue
        if dst not in seen:
            errors.append(f"连线终点悬空：{dst}")
            continue
        style = _text(item.get("style")) or "solid"
        if style not in DIAGRAM_EDGE_STYLES:
            errors.append(f"连线 {src}→{dst} 的 style=\"{style}\" 非法（只支持 solid / dashed）")
            continue
        num = item.get("num")
        if num is not None and not isinstance(num, (int, float)):
            errors.append(f"连线 {src}→{dst} 的 num 不是数字")
            num = None
        edges.append({"from": src, "to": dst, "label": _text(item.get("label")) or None,
                      "num": int(num) if num is not None else None, "style": style})
    if len(edges) > LIMITS["edges"]:
        errors.append(f"连线数 {len(edges)} 超出上限 {LIMITS['edges']}")

    lanes = [{"key": _text(l.get("key")) or _text(l.get("id")), "label": _text(l.get("label")) or _text(l.get("name"))}
             for l in (raw.get("lanes") or []) if _is_map(l)]
    lanes = [l for l in lanes if l["key"]]
    groups = [{"key": _text(g.get("key")) or _text(g.get("id")),
               "label": _text(g.get("label")) or _text(g.get("name")),
               "lane": _text(g.get("lane")) or None}
              for g in (raw.get("groups") or []) if _is_map(g)]
    groups = [g for g in groups if g["key"]]
    if len(lanes) > LIMITS["lanes"]:
        errors.append(f"泳道数 {len(lanes)} 超出上限 {LIMITS['lanes']}")
    if len(groups) > LIMITS["groups"]:
        errors.append(f"分组数 {len(groups)} 超出上限 {LIMITS['groups']}")
    lane_keys = {l["key"] for l in lanes}
    group_keys = {g["key"] for g in groups}
    for node in nodes:
        if node.get("lane") and node["lane"] not in lane_keys:
            errors.append(f"节点 {node['key']} 引用了不存在的泳道 lane=\"{node['lane']}\"")
        if node.get("group") and node["group"] not in group_keys:
            errors.append(f"节点 {node['key']} 引用了不存在的分组 group=\"{node['group']}\"")

    legend: list[dict] = []
    for item in (raw.get("legend") or [])[:LIMITS["legend"]]:
        if not _is_map(item):
            continue
        text = _text(item.get("text")) or _text(item.get("label"))
        if not text:
            continue
        num = item.get("num")
        legend.append({"num": int(num) if isinstance(num, (int, float)) else None, "text": text})
    numbered = [e["num"] for e in edges if e.get("num") is not None]
    legend_nums = {l["num"] for l in legend if l.get("num") is not None}
    missing = [n for n in numbered if n not in legend_nums]
    if missing:
        warnings.append(f"连线编号 {'、'.join(str(n) for n in missing)} 没有对应的 legend 说明（图上会出现编号但图例查不到）")

    notes = [_text(n) for n in (raw.get("notes") or []) if _text(n)][:LIMITS["notes"]]
    connected = {e["from"] for e in edges} | {e["to"] for e in edges}
    orphan = [n["key"] for n in nodes if n["key"] not in connected]
    if orphan and len(nodes) > 1:
        warnings.append(f"节点 {'、'.join(orphan)} 没有任何连线（确认是否漏画边）")

    orientation = _text(raw.get("orientation")) or _text(raw.get("direction"))
    spec = {
        "kind": kind,
        "title": _text(raw.get("title")) or None,
        "orientation": orientation if orientation in ("TB", "LR") else ("LR" if kind == "mindmap" else "TB"),
        "lanes": lanes or None,
        "groups": groups or None,
        "nodes": nodes,
        "edges": edges,
        "legend": legend or None,
        "notes": notes or None,
        # style_ref 是字模引用（不是样式值），允许透传：它是"用户点名某套图形样式"的唯一落点
        "style_ref": _text(raw.get("style_ref")) or None,
    }
    return (None if errors else spec), errors, warnings
