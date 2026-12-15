/**
 * 画布产物的几何布局 — 把 spec（拓扑）算成可绘制的坐标。
 *
 * 三条确定性路径（零 LLM、零随机，同一 spec 每次结果一致，评测与截图才可复现）：
 * 1. **带（band）布局**：有泳道或分层时，每条道一个横向条带，道内按拓扑深度左→右排。
 *    状态机（案例链 / 订单链两条道）与架构图（接入层/服务层/数据层）都落在这里 ——
 *    这也是参考图那种"两条泳道 + 跨道发送"的直观排法。
 * 2. **dagre**：无道时的分层有向图（复用项目既有直接依赖 dagre，不新增 elkjs）。
 * 3. **专属布局**：时序图（参与者列 × 消息行）、脑图（tidy tree 横向展开）。
 *
 * 尺寸来自图形令牌（nodePadding/nodeFontSize…），所以换主题包会重排 —— 这正是
 * 「样式在渲染时解析、不落库」想要的行为（ui-vis-library-style §3）。
 */
import dagre from 'dagre';
import type { DiagramSpec } from './diagramSpec';

export interface PlacedNode {
  key: string; label: string; sub?: string; kind: string;
  x: number; y: number; w: number; h: number;
  band?: string;
}

export interface PlacedEdge {
  from: string; to: string; label?: string; num?: number; style: 'solid' | 'dashed';
  path: string;
  labelPos?: { x: number; y: number };
  badgePos?: { x: number; y: number };
  /** 箭头朝向（用于旋转 marker-less 箭头三角形） */
  headAngle: number;
}

export interface PlacedBand { key: string; label: string; x: number; y: number; w: number; h: number }

export interface DiagramLayout {
  width: number; height: number;
  nodes: PlacedNode[]; edges: PlacedEdge[]; bands: PlacedBand[];
  /** 时序图生命线（参与者列中心的竖线）：不能用 bands 承载 —— 渲染层只在 w>0 时画矩形，
   *  拿 w:0 的 band 当生命线等于一条都没画（真机实测到的缺陷）。 */
  lifelines?: { key: string; x: number; y1: number; y2: number }[];
  /** 布局方式（诊断用：band / dagre / sequence / mindmap） */
  engine: 'band' | 'dagre' | 'sequence' | 'mindmap';
}

type Anchor = 'top' | 'right' | 'bottom' | 'left';

/** 文本宽度估算：CJK 按 1 em、其余按 0.55 em。宁可略宽也不能截字。 */
export function measureText(text: string, fontSize: number): number {
  let units = 0;
  for (const ch of String(text || '')) units += /[\u3000-\u9fff\uff00-\uffef]/.test(ch) ? 1 : 0.55;
  return Math.ceil(units * fontSize);
}

interface NodeSizeInput { nodeFontSize: number; nodePadding: number; nodeMinWidth: number; nodeMinHeight: number; labelFontSize: number }

export function nodeSize(node: { label: string; sub?: string }, s: NodeSizeInput): { w: number; h: number } {
  const pad = s.nodePadding ?? 12;
  const main = measureText(node.label, s.nodeFontSize ?? 13);
  const sub = node.sub ? measureText(node.sub, s.labelFontSize ?? 12) : 0;
  const w = Math.max(s.nodeMinWidth ?? 132, main + pad * 2, sub + pad * 2);
  const lines = (s.nodeFontSize ?? 13) * 1.35 + (node.sub ? (s.labelFontSize ?? 12) * 1.35 + 2 : 0);
  return { w: Math.round(w), h: Math.round(Math.max(s.nodeMinHeight ?? 52, lines + pad * 2)) };
}

/**
 * 拓扑深度（最长路径，从入度 0 的点起算）：决定道内/层内的左右次序。
 *
 * **必须先剔回边再排层**。状态机天然有环（真实用例：已上传 --发送订单--> 已下单
 * --释放案例--> 已上传）。旧版直接迭代松弛、靠“深度不超过节点数”兜底，结果是环
 * 及其全部下游被顶到同一个上限值 —— 实测 13 节点的图里 7 个节点挤进 2 列，这就是
 * 用户反馈“全部挤在一起了”的唯一根因（不是间距旋钮不够大）。
 *
 * 剔掉的回边**不参与排层但仍然画线**（走反向锚点绕行），所以拓扑语义不丢。
 */
function depthOf(keys: string[], edges: { from: string; to: string }[]): Map<string, number> {
  const live = new Set(keys);
  const valid = edges.filter((e) => e.from !== e.to && live.has(e.from) && live.has(e.to));
  const succ = new Map<string, string[]>();
  keys.forEach((k) => succ.set(k, []));
  valid.forEach((e) => succ.get(e.from)!.push(e.to));

  // DFS 三色标记：指向“仍在栈上”的节点即回边（0 未访问 / 1 在栈上 / 2 已完成）
  const state = new Map<string, number>();
  const back = new Set<string>();
  const walk = (start: string) => {
    const stack: { u: string; i: number }[] = [{ u: start, i: 0 }];
    state.set(start, 1);
    while (stack.length) {
      const top = stack[stack.length - 1];
      const next = (succ.get(top.u) || [])[top.i];
      top.i += 1;
      if (next === undefined) { state.set(top.u, 2); stack.pop(); continue; }
      const s = state.get(next) ?? 0;
      if (s === 1) { back.add(`${top.u}\u0000${next}`); continue; }
      if (s === 2) continue;
      state.set(next, 1);
      stack.push({ u: next, i: 0 });
    }
  };
  // 先从入度 0 的真根走（保证树边方向正确），全环图兜底从任意点走，确保无节点漏排
  const indeg = new Map<string, number>();
  keys.forEach((k) => indeg.set(k, 0));
  valid.forEach((e) => indeg.set(e.to, (indeg.get(e.to) || 0) + 1));
  keys.filter((k) => !(indeg.get(k) || 0)).forEach((k) => { if (!state.get(k)) walk(k); });
  keys.forEach((k) => { if (!state.get(k)) walk(k); });

  const incoming = new Map<string, string[]>();
  for (const e of valid) {
    if (back.has(`${e.from}\u0000${e.to}`)) continue;
    incoming.set(e.to, [...(incoming.get(e.to) || []), e.from]);
  }
  const depth = new Map<string, number>();
  keys.forEach((k) => depth.set(k, 0));
  // 剔完回边就是 DAG：松弛轮数上限 = 节点数，不会再被环顶到上限
  for (let pass = 0; pass < keys.length; pass += 1) {
    let changed = false;
    for (const k of keys) {
      const preds = incoming.get(k) || [];
      if (!preds.length) continue;
      const next = Math.max(...preds.map((p) => (depth.get(p) ?? 0) + 1));
      if (next > (depth.get(k) ?? 0)) { depth.set(k, next); changed = true; }
    }
    if (!changed) break;
  }
  return depth;
}

function anchorPoint(n: PlacedNode, a: Anchor): { x: number; y: number } {
  if (a === 'top') return { x: n.x + n.w / 2, y: n.y };
  if (a === 'bottom') return { x: n.x + n.w / 2, y: n.y + n.h };
  if (a === 'left') return { x: n.x, y: n.y + n.h / 2 };
  return { x: n.x + n.w, y: n.y + n.h / 2 };
}

/** 按相对位置挑进出锚点：同排走左右，跨排走上下；回退边（反向）走同侧绕行。 */
function pickAnchors(a: PlacedNode, b: PlacedNode): [Anchor, Anchor] {
  const ac = { x: a.x + a.w / 2, y: a.y + a.h / 2 };
  const bc = { x: b.x + b.w / 2, y: b.y + b.h / 2 };
  const dx = bc.x - ac.x;
  const dy = bc.y - ac.y;
  if (Math.abs(dy) > Math.abs(dx) * 0.6) return dy > 0 ? ['bottom', 'top'] : ['top', 'bottom'];
  return dx > 0 ? ['right', 'left'] : ['left', 'right'];
}

/** 三次贝塞尔：控制点沿出/入锚点的法线外推，曲率由令牌 edgeCurvature 控制。
 *  同时返回控制点：边标签必须落在**曲线上**（旧版取直线中点，跨泳道的长边正好压在
 *  中间节点上 —— 用户反馈的“拥挤/字叠字”主因之一），所以要能采样曲线上的点。 */
function curveFrom(from: { x: number; y: number }, to: { x: number; y: number }, a: Anchor, b: Anchor, curvature: number) {
  const dist = Math.hypot(to.x - from.x, to.y - from.y);
  const push = Math.max(18, dist * (curvature ?? 0.5) * 0.5);
  const vec = (anchor: Anchor): [number, number] =>
    anchor === 'top' ? [0, -push] : anchor === 'bottom' ? [0, push] : anchor === 'left' ? [-push, 0] : [push, 0];
  const [c1x, c1y] = vec(a);
  const [c2x, c2y] = vec(b);
  return { p0: from, c1: { x: from.x + c1x, y: from.y + c1y }, c2: { x: to.x + c2x, y: to.y + c2y }, p1: to };
}

function bezier(c: Curve): string {
  const f = (v: number) => v.toFixed(1);
  return `M ${f(c.p0.x)} ${f(c.p0.y)} C ${f(c.c1.x)} ${f(c.c1.y)}, ${f(c.c2.x)} ${f(c.c2.y)}, ${f(c.p1.x)} ${f(c.p1.y)}`;
}

type Curve = { p0: { x: number; y: number }; c1: { x: number; y: number }; c2: { x: number; y: number }; p1: { x: number; y: number } };

/** 曲线上的点（t∈[0,1]）：用于把标签放到真正贴着线的空白处。 */
function curveAt(c: Curve, t: number): { x: number; y: number } {
  const u = 1 - t;
  const a = u * u * u, b = 3 * u * u * t, d = 3 * u * t * t, e = t * t * t;
  return { x: a * c.p0.x + b * c.c1.x + d * c.c2.x + e * c.p1.x,
    y: a * c.p0.y + b * c.c1.y + d * c.c2.y + e * c.p1.y };
}

const angleOf = (from: { x: number; y: number }, to: { x: number; y: number }) =>
  (Math.atan2(to.y - from.y, to.x - from.x) * 180) / Math.PI;

export interface LayoutTokens {
  nodeFontSize: number; nodePadding: number; nodeMinWidth: number; nodeMinHeight: number;
  labelFontSize: number; titleFontSize: number; laneTitleFontSize: number; lanePadding: number;
  ranksep: number; nodesep: number; edgeCurvature: number; badgeSize: number;
  /** 边标签字号：标签盒要参与避让计算，几何层必须知道它多宽（不能只让渲染层估） */
  edgeLabelFontSize?: number;
}

/**
 * 主入口：spec + 图形令牌 → 坐标。
 *
 * 返回的 `bands` 与 `nodes` 都在同一坐标系，组件按 bands→edges→nodes→badges 顺序叠放。
 */
export function layoutDiagram(spec: DiagramSpec, tokens: LayoutTokens): DiagramLayout {
  const sizes = new Map(spec.nodes.map((n) => [n.key, nodeSize(n, tokens)]));
  const placed: PlacedNode[] = spec.nodes.map((n) => {
    const s = sizes.get(n.key)!;
    return { key: n.key, label: n.label, sub: n.sub, kind: n.kind || 'normal', x: 0, y: 0, w: s.w, h: s.h, band: n.lane || n.group };
  });
  const byKey = new Map(placed.map((n) => [n.key, n]));
  const t = (key: string) => byKey.get(key)!;
  if (spec.kind === 'sequence') return sequenceLayout(spec, placed, tokens);
  if (spec.kind === 'mindmap') return mindmapLayout(spec, placed, tokens, byKey);
  /* 泳道与分组走同一条 band 管线（参考件正是如此：组织与权限一条带、患者与牙医一条带）。
     旧版把分组交给 dagre + 事后套包围盒，实测 20 节点的关系图里三个分组框相互叠压
     （案例与订单 压在 患者与牙医 上），因为 dagre 不知道谁跟谁一层。 */
  const bandDefs = spec.lanes?.length ? spec.lanes : (spec.groups || []);
  if (bandDefs.length) {
    return bandLayout(spec, placed, tokens, bandDefs.map((d) => ({ key: d.key, label: d.label })), t);
  }
  return dagreLayout(spec, placed, tokens, t, []);
}

/** 标签盒与节点矩形是否叠字（留 3px 气口，贴着边也算挤）。 */
function overlapsNode(box: { x: number; y: number; w: number; h: number }, nodes: PlacedNode[]): boolean {
  return nodes.some((n) => box.x < n.x + n.w + 3 && box.x + box.w > n.x - 3 && box.y < n.y + n.h + 3 && box.y + box.h > n.y - 3);
}

type Rect = { x: number; y: number; w: number; h: number };
type Pt = { x: number; y: number };

/** 线段/曲线是否穿过障碍矩形（采样检测：节点是凸矩形，14 段足够）。 */
function segBlocked(p: Pt, q: Pt, rects: Rect[]): boolean {
  for (const r of rects) {
    for (let i = 1; i < 14; i += 1) {
      const t = i / 14;
      const x = p.x + (q.x - p.x) * t;
      const y = p.y + (q.y - p.y) * t;
      if (x >= r.x && x <= r.x + r.w && y >= r.y && y <= r.y + r.h) return true;
    }
  }
  return false;
}

function curveBlocked(c: Curve, rects: Rect[]): boolean {
  for (let i = 1; i < 16; i += 1) {
    const p = curveAt(c, i / 16);
    if (rects.some((r) => p.x >= r.x && p.x <= r.x + r.w && p.y >= r.y && p.y <= r.y + r.h)) return true;
  }
  return false;
}

function polyBlocked(pts: Pt[], rects: Rect[]): boolean {
  for (let i = 0; i + 1 < pts.length; i += 1) if (segBlocked(pts[i], pts[i + 1], rects)) return true;
  return false;
}

/** 沿锚点外推一个“出桩”点：正交路由必须先从节点边出去一段，才能拐进空白通道。 */
function stub(p: Pt, a: Anchor, d: number): Pt {
  if (a === 'top') return { x: p.x, y: p.y - d };
  if (a === 'bottom') return { x: p.x, y: p.y + d };
  if (a === 'left') return { x: p.x - d, y: p.y };
  return { x: p.x + d, y: p.y };
}

/**
 * 空白走廊候选：从障碍矩形的左右/上下边界之间取间隙中线，再加两端外侧与中点。
 *
 * 为什么要走廊而不是直接 L 形：分组关系图的节点列间距固定（ranksep ≥ 64），
 * 这些间隙就是天然走线通道 —— 把长边推进通道，而不是让它斜穿整张图（用户反馈的
 * “遮挡严重”就是因为旧版只画锚点直连贝塞尔，完全不看中间有没有节点）。
 */
function corridors(rects: Rect[], from: Pt, to: Pt, w: number, h: number): { xs: number[]; ys: number[] } {
  const pad = 8;
  const boxes = rects.map((r) => ({ l: r.x - pad, r: r.x + r.w + pad, t: r.y - pad, b: r.y + r.h + pad }));
  const freeX = (x: number) => !boxes.some((b) => x > b.l && x < b.r);
  const freeY = (y: number) => !boxes.some((b) => y > b.t && y < b.b);
  const gutter = 10;
  // 走廊候选一律落在画布**内**：旧版把 -14 / w+14 / h+14 也当通道，路由选中后线被画到
  // viewBox 外，屏幕上就是一根从节点伸出、凭空断掉的线（离屏截图实测到）。
  const xs = [from.x, to.x, (from.x + to.x) / 2, gutter, Math.max(gutter, w - gutter)];
  const sortedX = boxes.flatMap((b) => [b.l, b.r]).sort((a, b) => a - b);
  for (let i = 0; i + 1 < sortedX.length; i += 1) xs.push((sortedX[i] + sortedX[i + 1]) / 2);
  const ys = [from.y, to.y, (from.y + to.y) / 2, gutter, Math.max(gutter, h - gutter)];
  const sortedY = boxes.flatMap((b) => [b.t, b.b]).sort((a, b) => a - b);
  for (let i = 0; i + 1 < sortedY.length; i += 1) ys.push((sortedY[i] + sortedY[i + 1]) / 2);
  return {
    xs: [...new Set(xs.map((v) => Math.round(v)))].sort((a, b) => Math.abs(a - (from.x + to.x) / 2) - Math.abs(b - (from.x + to.x) / 2)).filter(freeX),
    ys: [...new Set(ys.map((v) => Math.round(v)))].sort((a, b) => Math.abs(a - (from.y + to.y) / 2) - Math.abs(b - (from.y + to.y) / 2)).filter(freeY),
  };
}

/** 折线转平滑路径（圆角拐点）：正交路由硬折角看着像 PCB，用短倒角回到“人画的”质感。 */
function roundedPath(pts: Pt[], radius = 8): string {
  if (pts.length < 2) return '';
  const f = (v: number) => v.toFixed(1);
  let d = `M ${f(pts[0].x)} ${f(pts[0].y)}`;
  for (let i = 1; i < pts.length - 1; i += 1) {
    const prev = pts[i - 1]; const cur = pts[i]; const next = pts[i + 1];
    const l1 = Math.hypot(cur.x - prev.x, cur.y - prev.y);
    const l2 = Math.hypot(next.x - cur.x, next.y - cur.y);
    const r = Math.min(radius, l1 / 2, l2 / 2);
    if (r < 2 || l1 === 0 || l2 === 0) { d += ` L ${f(cur.x)} ${f(cur.y)}`; continue; }
    const a = { x: cur.x - ((cur.x - prev.x) / l1) * r, y: cur.y - ((cur.y - prev.y) / l1) * r };
    const b = { x: cur.x + ((next.x - cur.x) / l2) * r, y: cur.y + ((next.y - cur.y) / l2) * r };
    d += ` L ${f(a.x)} ${f(a.y)} Q ${f(cur.x)} ${f(cur.y)}, ${f(b.x)} ${f(b.y)}`;
  }
  const last = pts[pts.length - 1];
  return `${d} L ${f(last.x)} ${f(last.y)}`;
}

/** 折线上的按比例位置（用于放编号圆徽与标签）。 */
function polyAt(pts: Pt[], ratio: number): Pt {
  const lens: number[] = [];
  let total = 0;
  for (let i = 0; i + 1 < pts.length; i += 1) { const l = Math.hypot(pts[i + 1].x - pts[i].x, pts[i + 1].y - pts[i].y); lens.push(l); total += l; }
  if (!total) return pts[0] || { x: 0, y: 0 };
  let want = total * ratio;
  for (let i = 0; i < lens.length; i += 1) {
    if (want <= lens[i]) {
      const t = lens[i] ? want / lens[i] : 0;
      return { x: pts[i].x + (pts[i + 1].x - pts[i].x) * t, y: pts[i].y + (pts[i + 1].y - pts[i].y) * t };
    }
    want -= lens[i];
  }
  return pts[pts.length - 1];
}

/**
 * 连线路径 + 标签/编号定位（避障路由）。
 *
 * 三道工序：
 * 1. **双向/多边错开**：同一对节点上的多条线按索引侧向偏移，否则 A→B 与 B→A 重成一条；
 * 2. **先试曲线**：不穿任何节点就用贝塞尔（好看）；穿了就改走正交绕行（走廊候选按离中点远近试）；
 * 3. **标签落在真实路径上**：曲线取 curveAt、折线取 polyAt，再按不叠字择优。
 *
 * 全部走廊都走不通时退回曲线并保留标签 —— 宁可看见一条穿模的线，也不能把关系弄丢
 * （不静默丢边），同批在 `routed` 里记下事实供诊断。
 */
function buildEdges(spec: DiagramSpec, t: (k: string) => PlacedNode, tokens: LayoutTokens,
  nodes: PlacedNode[], canvas: { w: number; h: number },
  waypoints?: (from: string, to: string) => Pt[] | null,
  extraObstacles: Rect[] = []): PlacedEdge[] {
  const lfs = tokens.edgeLabelFontSize ?? 11;
  const badgeDiam = tokens.badgeSize ?? 16;
  const legendNums = legendNumberSet(spec);
  /* 占用登记（“全部挤在一起”的直接根因）：
     旧版选标签位置时只看“有没有压节点”，没看其已放下的标签与编号圆徽，
     于是一条长边的标签、下一跳边的标签、两个编号会叠在同一处。 */
  const occupied: Rect[] = [];
  const free = (box: Rect, ignoreSelf = true) => !occupied.some((o) => !(box.x + box.w <= o.x || box.x >= o.x + o.w
    || box.y + box.h <= o.y || box.y >= o.y + o.h)) || !ignoreSelf;
  const claim = (box: Rect) => { occupied.push(box); };
  /* 走廊去重：多条边抢同一条“最近空白通道”会完全重合成一束（看起来像一条线
     分叉出很多标签）。按使用次数把走廊错开 14px，平行线就能分辨。 */
  const corridorUse = new Map<string, number>();
  const lane = (axis: 'x' | 'y', v: number): number => {
    const k = `${axis}:${Math.round(v)}`;
    const n = corridorUse.get(k) ?? 0;
    corridorUse.set(k, n + 1);
    return Math.round(v) + n * 14 * (n % 2 === 0 ? 1 : -1);
  };
  // 同一对节点（无序）上的线数 → 侧向偏移，避免双向边重合成一条
  const pairIndex = new Map<string, number>();
  const pairTotal = new Map<string, number>();
  for (const e of spec.edges) {
    const k = [e.from, e.to].sort().join('\u0000');
    pairTotal.set(k, (pairTotal.get(k) || 0) + 1);
  }
  return spec.edges.map((e) => {
    const a = t(e.from);
    const b = t(e.to);
    if (e.from === e.to) {
      // 自环（状态机“原地重试”）：从右侧出、回到右侧，不进入路由与避障计算
      const p = { x: a.x + a.w, y: a.y + a.h * 0.3 };
      const q = { x: a.x + a.w, y: a.y + a.h * 0.7 };
      return {
        from: e.from, to: e.to, label: e.label, num: e.num, style: e.style || 'solid',
        path: `M ${p.x} ${p.y} C ${p.x + 42} ${p.y - 10}, ${q.x + 42} ${q.y + 10}, ${q.x} ${q.y}`,
        labelPos: e.label ? { x: p.x + 46, y: (p.y + q.y) / 2 } : undefined,
        badgePos: e.num !== undefined ? { x: p.x + 20, y: p.y - 12 } : undefined,
        headAngle: 180,
      };
    }
    const [sa0, ta0] = pickAnchors(a, b);
    const pk = [e.from, e.to].sort().join('\u0000');
    const idx = pairIndex.get(pk) ?? 0;
    pairIndex.set(pk, idx + 1);
    const total = pairTotal.get(pk) || 1;
    // 方行偏移：总线上居左、回线上居右，双向边就分得开（每档 12px）
    const shift = total > 1 ? (idx - (total - 1) / 2) * 12 : 0;
    const off = (n: PlacedNode, anchor: Anchor, d: number): Pt => {
      const p = anchorPoint(n, anchor);
      return (anchor === 'left' || anchor === 'right') ? { x: p.x, y: p.y + d } : { x: p.x + d, y: p.y };
    };
    const p1 = off(a, sa0, shift);
    const p2 = off(b, ta0, -shift);
    const rects = nodes.filter((n) => n.key !== e.from && n.key !== e.to)
      .map((n) => ({ x: n.x, y: n.y, w: n.w, h: n.h })).concat(extraObstacles);
    const curve = curveFrom(p1, p2, sa0, ta0, tokens.edgeCurvature);
    /* 线上写字的规矩（参考件最要紧的一条画法）：编号已在图例里逐条说清的转移，
       线上只留圆徽。13 条转移全挂文字标签，就是上一版“挤成一团”的另一半成因
       —— 间距不是不够大，是被标签本身吃掉了。 */
    const inlineLabel = !!(e.label && (e.num === undefined || !legendNums.has(e.num)));
    let path: string;
    let at: (ratio: number) => Pt;
    // 同排相邻：一条直线。参考件里九成的线就是这个形状，绕出折角反而是退化
    const sameRow = (sa0 === 'right' || sa0 === 'left') && Math.abs(p1.y - p2.y) <= 1;
    // 优先用外部路由器（dagre）给的折点：它已考虑整张图的边间距与障碍
    const hint = waypoints ? waypoints(e.from, e.to) : null;
    if (sameRow && !segBlocked(p1, p2, rects)) {
      path = `M ${p1.x.toFixed(1)} ${p1.y.toFixed(1)} L ${p2.x.toFixed(1)} ${p2.y.toFixed(1)}`;
      at = (r) => ({ x: p1.x + (p2.x - p1.x) * r, y: p1.y });
    } else if (hint && hint.length && !polyBlocked([p1, ...hint, p2], rects)) {
      const pts = [p1, ...hint, p2];
      path = roundedPath(pts);
      at = (r) => polyAt(pts, r);
    } else if (!curveBlocked(curve, rects)) {
      path = bezier(curve);
      at = (r) => curveAt(curve, r);
    } else {
      const s1 = stub(p1, sa0, 16);
      const s2 = stub(p2, ta0, 16);
      const { xs, ys } = corridors(rects, s1, s2, canvas.w, canvas.h);
      const shapes: Pt[][] = [];
      for (const cx of xs) {
        const vx = lane('x', cx);
        shapes.push([p1, s1, { x: vx, y: s1.y }, { x: vx, y: s2.y }, s2, p2]);
      }
      for (const cy of ys) {
        const hy = lane('y', cy);
        shapes.push([p1, s1, { x: s1.x, y: hy }, { x: s2.x, y: hy }, s2, p2]);
      }
      /* 择优而不是“第一个能走通就拿”（用户反馈“线折得乱七八糟”的直接成因）：
         代价 = 长度 + 拐点×34 + 压到已放标签的重罚；拐点用向量叉积数，
         不计两端的短桩（那不算方）。 */
      const bends = (pts: Pt[]) => {
        let n = 0;
        for (let i = 1; i + 1 < pts.length; i += 1) {
          const a0 = pts[i - 1]; const b0 = pts[i]; const c0 = pts[i + 1];
          if (Math.abs((b0.x - a0.x) * (c0.y - b0.y) - (b0.y - a0.y) * (c0.x - b0.x)) > 1) n += 1;
        }
        return n;
      };
      const cost = (pts: Pt[]) => {
        let len = 0;
        for (let i = 0; i + 1 < pts.length; i += 1) len += Math.hypot(pts[i + 1].x - pts[i].x, pts[i + 1].y - pts[i].y);
        return len + bends(pts) * 34 + (polyBlocked(pts, occupied) ? 400 : 0);
      };
      const clear = shapes.filter((pts) => !polyBlocked(pts, rects));
      const best = (clear.length ? clear : shapes).reduce((a, b) => (cost(b) < cost(a) ? b : a));
      /* 只要有不穿模的方案就用它，不再拿拐点个数当否决条件：拐点多是“难看”，
         穿模是“错”。（上一版加了 bends≤2 的门槛，结果跨三个节点的捷径宁可退回
         一条直线压上去 —— 因为那条 U 形绕行有 4 个拐点，恰好把避障关掉了。）*/
      if (clear.length) {
        path = roundedPath(best);
        at = (r) => polyAt(best, r);
      } else {
        path = bezier(curve);
        at = (r) => curveAt(curve, r);
      }
    }
    let labelPos: Pt | undefined;
    let badge: Pt | undefined;
    if (inlineLabel) {
      // 编号与动作合成一枚胶囊（① 开始处理）：两个独立盒子挤在一条 90px 短边上必叠
      const lw = measureText(e.label!, lfs) + 12 + (e.num !== undefined ? badgeDiam + 8 : 0);
      const lh = Math.max(lfs * 1.6, e.num !== undefined ? badgeDiam + 6 : 0);
      const others = nodes.filter((n) => n.key !== e.from && n.key !== e.to);
      const boxOf = (p: Pt): Rect => ({ x: p.x - lw / 2, y: p.y - lh / 2, w: lw, h: lh });
      const spots = [0.5, 0.32, 0.68, 0.22, 0.78].map((c) => at(c));
      const picked = spots.find((p) => !overlapsNode(boxOf(p), others) && free(boxOf(p)))
        || spots.find((p) => !overlapsNode(boxOf(p), others))
        || spots[0];
      labelPos = picked;
      claim(boxOf(picked));
    } else if (e.num !== undefined) {
      // 无文字标签：圆徽放线段中点（参考件正是这个位置 = 两节点间隙正中）
      const bs = badgeDiam + 4;
      const cand = [0.5, 0.4, 0.6, 0.32, 0.68].map((r) => at(r));
      badge = cand.find((p) => free({ x: p.x - bs / 2, y: p.y - bs / 2, w: bs, h: bs })) || cand[0];
      claim({ x: badge.x - bs / 2, y: badge.y - bs / 2, w: bs, h: bs });
    }
    return {
      from: e.from, to: e.to, label: inlineLabel ? e.label : undefined, num: e.num, style: e.style || 'solid',
      path, labelPos,
      badgePos: badge ? { x: badge.x, y: badge.y } : undefined,
      headAngle: angleOf(at(0.82), p2),
    };
  });
}

/** 线上要不要写字：编号已在图例里逐条说明的转移，线上只留圆徽（见 buildEdges）。
 *  布局层也要知道这件事 —— 它直接决定列距能压多紧。 */
function legendNumberSet(spec: DiagramSpec): Set<number> {
  return new Set(((spec.legend || []) as { num?: unknown }[])
    .map((l) => l.num).filter((n): n is number => typeof n === 'number'));
}

function bandLayout(spec: DiagramSpec, placed: PlacedNode[], tokens: LayoutTokens,
  bands: { key: string; label: string }[], t: (k: string) => PlacedNode): DiagramLayout {
  const pad = tokens.lanePadding ?? 16;
  const laneTitle = tokens.laneTitleFontSize ?? 12;
  // 道名占一条独立标题带（旧值 laneTitleFontSize*2 = 24 比文字底边还高 3px → 节点压标题）
  const titleH = Math.round(laneTitle * 2 + 10);
  const groups = bands.map((b) => ({ ...b, items: placed.filter((n) => n.band === b.key), x: 0, y: 0, w: 0, h: 0, contentRight: 0 }));
  // 无归属节点单列一组（不丢图）：放在最后一带，标题留空
  const loose = placed.filter((n) => !n.band);
  if (loose.length) groups.push({ key: '__loose__', label: '', items: loose, x: 0, y: 0, w: 0, h: 0, contentRight: 0 });

  const legendNums = legendNumberSet(spec);
  /* 松紧由“线上有没有文字”决定，而不是无脑拉大 ranksep（参考件实测：无标签时
     节距 147 / 间隙 35 就够读，有标签才需要 240）。上一版把 ranksep 抬到 92 仍挤，
     就是因为每条线都挂文字标签 —— 空间全被标签吃掉，再大的间距也不够分。 */
  const anyInline = spec.edges.some((e) => e.label && (e.num === undefined || !legendNums.has(e.num)));
  const colGap = anyInline ? Math.max(tokens.ranksep, 72) : Math.max(tokens.nodesep + 4, 46);
  const rowGap = anyInline ? Math.max(tokens.nodesep, 56) : 34;
  const laneGap = Math.max(tokens.nodesep + 12, 40);

  /* 道内统一一个节点盒（参考件正是如此：同排六个框一模一样宽）。
     宽度取内容最大值但封顶 nodeMinWidth+24，避免一句长注释把整张图撑开。 */
  const uW = Math.min(Math.max(...placed.map((n) => n.w), tokens.nodeMinWidth), tokens.nodeMinWidth + 24);
  const uH = Math.max(...placed.map((n) => n.h), tokens.nodeMinHeight);
  placed.forEach((n) => { n.w = uW; n.h = uH; });

  const depths = depthOf(placed.map((n) => n.key), spec.edges);
  const seqOrder = new Map(placed.map((n, i) => [n.key, i]));
  const MAX_COLS = 9;   // 一条带最多几列，超了就换批（避免拖到 3000px 宽）
  let y = pad;

  for (const g of groups) {
    /* 一条带怎么分列，取决于带内有没有连线（两种形状不能一套规则扣）：
       · 有 → 按**道内**层号分列，并列分支叠成第二行。拿全局层号会把主链打断
         （已拒绝 被插到 已接受→处理中 中间），拿道内层号主链才读得直；
       · 无 → 这一带是并列对象（分组里的同层成员），一律一列一个排开，
         否则整带缩成一根竖窄条（实测 908×1922 那张）。
       列序统一按层号优先、给出顺序次之，链的先后不会被打乱。 */
    const keys = g.items.map((n) => n.key);
    const kset = new Set(keys);
    const intra = spec.edges.filter((e) => e.from !== e.to && kset.has(e.from) && kset.has(e.to));
    const dep = intra.length ? depthOf(keys, intra) : null;
    const ordered = [...g.items].sort((a, b) => ((dep?.get(a.key) ?? 0) - (dep?.get(b.key) ?? 0))
      || ((seqOrder.get(a.key) ?? 0) - (seqOrder.get(b.key) ?? 0))
      || ((depths.get(a.key) ?? 0) - (depths.get(b.key) ?? 0)));
    let stacks: PlacedNode[][];
    if (dep) {
      const m = new Map<number, PlacedNode[]>();
      ordered.forEach((n) => { const d = dep.get(n.key) ?? 0; m.set(d, [...(m.get(d) || []), n]); });
      stacks = [...m.keys()].sort((a, b) => a - b).map((d) => m.get(d)!);
    } else {
      stacks = ordered.map((n) => [n]);
    }
    const batches: PlacedNode[][][] = [];
    for (let i = 0; i < stacks.length; i += MAX_COLS) batches.push(stacks.slice(i, i + MAX_COLS));

    y += titleH;
    const bandTop = y;
    let by = y;
    for (const batch of batches) {
      const stackMax = Math.max(1, ...batch.map((s) => s.length));
      batch.forEach((items, ci) => {
        items.forEach((n, si) => {
          n.x = pad * 2 + ci * (uW + colGap);
          n.y = Math.round(by + si * (uH + rowGap));
        });
      });
      by += stackMax * uH + (stackMax - 1) * rowGap + rowGap;
    }
    g.x = pad; g.y = y - titleH;
    g.contentRight = pad * 2 + (Math.min(stacks.length, MAX_COLS) - 1) * (uW + colGap) + uW;
    g.h = Math.round(titleH + Math.max(uH, by - rowGap - bandTop) + pad * 2);
    y = g.y + g.h + laneGap;
  }
  /* 每带宽度只包自己的内容（参考件里两条带就是一宽一窄）。
     旧版把所有带强制拉到最宽那一列 → 节点少的带右边空一大块（用户反馈的“右边很空”）。*/
  for (const g of groups) g.w = Math.max((g.contentRight ?? g.x) - g.x + pad, 260);
  const placedBands = groups.map((g) => ({ key: g.key, label: g.label, x: g.x, y: g.y, w: g.w, h: g.h }));
  /* 道名标题带要参与走线障碍：否则跳道长边会从上一道直插下来，正好压在下一道的
     “组织与权限”这种标题文字上（用户反馈的“会和标题遮挡”）。*/
  const titleBoxes: Rect[] = groups
    .filter((g) => g.label)
    .map((g) => ({ x: g.x + 8, y: g.y + 6, w: Math.max(measureText(g.label, laneTitle) + 26, 150), h: titleH - 8 }));
  const width = Math.max(...placedBands.map((b) => b.x + b.w), ...placed.map((n) => n.x + n.w)) + pad;
  const height = y - laneGap + pad;
  const rounded = { w: Math.round(width), h: Math.round(height) };
  return {
    width: rounded.w, height: rounded.h, nodes: placed,
    edges: buildEdges(spec, t, tokens, placed, rounded, undefined, titleBoxes),
    bands: placedBands, engine: 'band',
  };
}

function dagreLayout(spec: DiagramSpec, placed: PlacedNode[], tokens: LayoutTokens, t: (k: string) => PlacedNode,
  groups: { key: string; label: string }[] = []): DiagramLayout {
  const g = new dagre.graphlib.Graph();
  g.setGraph({ rankdir: spec.orientation === 'LR' ? 'LR' : 'TB', nodesep: tokens.nodesep, ranksep: tokens.ranksep, marginx: 24, marginy: 24 });
  g.setDefaultEdgeLabel(() => ({}));
  placed.forEach((n) => g.setNode(n.key, { width: n.w, height: n.h }));
  spec.edges.forEach((e) => { if (e.from !== e.to) g.setEdge(e.from, e.to); });
  dagre.layout(g);
  placed.forEach((n) => {
    const p = g.node(n.key);
    if (!p) return;
    n.x = Math.round(p.x - p.width / 2);
    n.y = Math.round(p.y - p.height / 2);
  });
  const graph = g.graph();
  const canvas = { w: Math.round((graph as any)?.width || 0), h: Math.round((graph as any)?.height || 0) };
  /* 关键修正：dagre 已经算好了**避开节点的折点**（g.edge().points），旧版把它丢掉改用
     “起点-中点-终点”三点直线，等于白拿了一个带避障的路由器而不用 → 关系图必然穿模。
     现在取 dagre 的中间折点，两端换成我们的锚点（保证箭头朝向正确）。*/
  const routed = buildEdges(spec, t, tokens, placed, canvas, (from, to) => {
    const ep = g.edge(from, to) as { points?: { x: number; y: number }[] } | undefined;
    const pts = (ep?.points || []).slice(1, -1);
    return pts.length ? pts.map((p) => ({ x: Math.round(p.x), y: Math.round(p.y) })) : null;
  });
  /* 分组框：按成员节点的真实包围盒（而不是估算宽度），否则就是“右边空一大块” */
  const pad = Math.max(tokens.lanePadding ?? 16, 18);
  const titleH = (tokens.laneTitleFontSize ?? 12) * 2;
  const bands: PlacedBand[] = groups.map((grp) => {
    const items = placed.filter((n) => n.band === grp.key);
    if (!items.length) return { key: grp.key, label: grp.label, x: 0, y: 0, w: 0, h: 0 };
    const l = Math.min(...items.map((n) => n.x));
    const tp = Math.min(...items.map((n) => n.y));
    const r = Math.max(...items.map((n) => n.x + n.w));
    const bt = Math.max(...items.map((n) => n.y + n.h));
    return { key: grp.key, label: grp.label, x: l - pad, y: tp - pad - titleH,
      w: r - l + pad * 2, h: bt - tp + pad * 2 + titleH };
  });
  return {
    width: Math.max(canvas.w, ...placed.map((n) => n.x + n.w), ...bands.map((b) => b.x + b.w)) + 24,
    height: Math.max(canvas.h, ...placed.map((n) => n.y + n.h), ...bands.map((b) => b.y + b.h)) + 24,
    nodes: placed, edges: routed, bands, engine: 'dagre',
  };
}

/**
 * 时序图：参与者占一列、消息占一行，箭头**必须是水平的**（UML 语义）。
 *
 * 上一版三处硬缺陷（用户拿旧 mermaid 输出对比后指出“时序图出问题了”）：
 * 1. `centerOf` 把每条消息的起点都算成 `n.y + headerH`（表头下沿），于是所有箭头
 *    从参与者框同一点扇形射出，而不是各自待在自己那一行；
 * 2. 生命线放进 `bands` 但 `w: 0`，渲染层只在 `w > 0` 时画矩形 → 生命线一条没画；
 * 3. 行高按字号×3.2（≈38px），标签盒 + 箭头挤在一起，字压线。
 *
 * 现在：行高按“标签盒 + 箭头 + 气口”算，消息箭头水平落在自己那一行，文字居中在箭头
 * 上方，编号与文字合成一枚胶囊；生命线单独一份几何交给渲染层。
 */
function sequenceLayout(spec: DiagramSpec, placed: PlacedNode[], tokens: LayoutTokens): DiagramLayout {
  const lfs = tokens.edgeLabelFontSize ?? 11;
  const gap = Math.max(tokens.nodesep, 56);
  const headerH = Math.max(...placed.map((n) => n.h), 48);
  const rowH = Math.max(56, Math.round(lfs * 1.6) + 34);
  const top = 24;
  let x = 24;
  placed.forEach((n) => { n.x = Math.round(x); n.y = top; x += n.w + gap; });
  const width = Math.round(x - gap + 24);
  const bodyTop = top + headerH;
  const lanes = Math.max(1, spec.edges.length);
  const height = Math.round(bodyTop + lanes * rowH + 28);
  const byKey = new Map(placed.map((n) => [n.key, n]));
  const center = (key: string) => { const n = byKey.get(key); return n ? n.x + n.w / 2 : width / 2; };
  const edges: PlacedEdge[] = spec.edges.map((e, i) => {
    const y = Math.round(bodyTop + (i + 0.5) * rowH);
    const sx = Math.round(center(e.from));
    const tx = Math.round(center(e.to));
    if (e.from === e.to) {
      // 自环（自己处理/自己落库）：向右探出再回到同一列，仍只占自己那一行
      const d = 52;
      return {
        from: e.from, to: e.to, label: e.label, num: e.num, style: e.style || 'solid',
        path: `M ${sx} ${y} L ${sx + d} ${y} L ${sx + d} ${y + 18} L ${sx + 8} ${y + 18}`,
        labelPos: e.label ? { x: sx + d + 8 + measureText(e.label, lfs) / 2, y: y + 6 } : undefined,
        badgePos: e.num !== undefined && !e.label ? { x: sx + d / 2, y: y - 10 } : undefined,
        headAngle: 180,
      };
    }
    // 消息箭头沿**生命线中心**走（mermaid/UML 同口径）：上一版从框边缘到框边缘，
    // 三列参与者之间只剩 gap（40px）的线段，而标签胶囊宽近百 px —— 线比字短，读不出谁发给谁。
    const x1 = sx;
    const x2 = tx;
    return {
      from: e.from, to: e.to, label: e.label, num: e.num, style: e.style || 'solid',
      path: `M ${x1} ${y} L ${x2} ${y}`,
      labelPos: e.label ? { x: Math.round((x1 + x2) / 2), y: y - Math.round(lfs * 0.9) - 4 } : undefined,
      badgePos: e.num !== undefined && !e.label ? { x: Math.round((x1 + x2) / 2), y } : undefined,
      headAngle: tx >= sx ? 0 : 180,
    };
  });
  const lifelines = placed.map((n) => ({ key: n.key, x: Math.round(n.x + n.w / 2), y1: bodyTop, y2: height - 14 }));
  return { width, height, nodes: placed, edges, bands: [], lifelines, engine: 'sequence' };
}

/** 脑图：以首个 start/root 节点或入度 0 节点为根，tidy tree 横向展开（同层垂直居中于父节点）。 */
function mindmapLayout(spec: DiagramSpec, placed: PlacedNode[], tokens: LayoutTokens, byKey: Map<string, PlacedNode>): DiagramLayout {
  const children = new Map<string, string[]>();
  const hasParent = new Set(spec.edges.map((e) => e.to));
  spec.edges.forEach((e) => children.set(e.from, [...(children.get(e.from) || []), e.to]));
  const roots = placed.filter((n) => !hasParent.has(n.key)).map((n) => n.key);
  const root = spec.nodes.find((n) => n.kind === 'start')?.key || roots[0] || placed[0]?.key;
  const colW = Math.max(...placed.map((n) => n.w), 120) + tokens.ranksep;
  const rowH = Math.max(...placed.map((n) => n.h), 40) + tokens.nodesep / 2;
  const visited = new Set<string>();
  let cursor = 24;
  const walk = (key: string, depth: number): number => {
    const node = byKey.get(key);
    if (!node) return cursor;
    node.x = Math.round(24 + depth * colW);
    const kids = (children.get(key) || []).filter((k) => !visited.has(k));
    if (!kids.length) {
      visited.add(key);
      node.y = Math.round(cursor);
      cursor += rowH;
      return node.y + node.h / 2;
    }
    const centers = kids.map((k) => { visited.add(k); return walk(k, depth + 1); });
    node.y = Math.round(centers.reduce((a, b) => a + b, 0) / centers.length - node.h / 2);
    return node.y + node.h / 2;
  };
  if (root) walk(root, 0);
  // 森林（多根）继续排，不丢节点
  placed.filter((n) => !visited.has(n.key) && n.key !== root).forEach((n) => { visited.add(n.key); walk(n.key, 0); cursor += rowH / 2; });
  const t = (k: string) => byKey.get(k)!;
  const mmW = Math.round(Math.max(...placed.map((n) => n.x + n.w), 320) + 24);
  const mmH = Math.round(Math.max(cursor, ...placed.map((n) => n.y + n.h)) + 24);
  return {
    width: mmW,
    height: mmH,
    nodes: placed, edges: buildEdges(spec, t, tokens, placed, { w: mmW, h: mmH }), bands: [], engine: 'mindmap',
  };
}
