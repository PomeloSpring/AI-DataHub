/**
 * 画布产物的 spec 契约 — 模型只写**拓扑与语义档位**，样式一律由字模库决定。
 *
 * 为什么不吃 mermaid 源码而另立一份 JSON spec：
 * ① mermaid 的样式旋钮（themeVariables）覆盖不到节点尺寸/字号阶梯/编号圆徽/图例排布，
 *    而这些才是「同一轮对话里三张图看着像一个人画的」的决定因素；
 * ② JSON spec 可服务端校验（悬空端点、超预算、混入色值当场拒收并把原因回给模型），
 *    围栏文本做不到（前端静默退代码块，用户干等）—— 与 render_chart 立项理由同源。
 *
 * 硬约束（`ui-vis-library-style.md` §1）：spec 里**不得出现任何颜色/尺寸字面值**。
 * 出现即拒并说明"配色由主题包决定"，否则同一份产物会有两套真值源、改字模不生效。
 */
import type { DiagramKind, DiagramStateKind } from './dashboardDesign';

export const DIAGRAM_KINDS: DiagramKind[] = ['flowchart', 'state_machine', 'architecture', 'sequence', 'mindmap'];
// pending = “进行中/等待”：系统色板里 chart-3 本就承担这个语义（看板状态列同一用法），
// 少了它模型只能把进行中写成 normal，图上一片中性色看不出流程走到哪。
export const DIAGRAM_NODE_KINDS: DiagramStateKind[] = ['start', 'normal', 'decision', 'pending', 'terminal', 'error'];

/** 预算上限：超限的图既看不清也渲染不动，且会把 tool 结果撑爆 —— 宁拒不放。 */
export const DIAGRAM_LIMITS = { nodes: 60, edges: 120, lanes: 8, groups: 12, legend: 24, notes: 8 };

export interface DiagramNode {
  key: string;
  label: string;
  /** 节点副标题（状态机里「创建未扫描」这类说明行） */
  sub?: string;
  /** 语义档位：颜色与形状由字模的 stateKinds 决定，模型不得指定色值 */
  kind?: DiagramStateKind;
  lane?: string;
  group?: string;
}

export interface DiagramEdge {
  from: string;
  to: string;
  label?: string;
  /** 转移编号（图上的 ①②③ 圆徽），与 legend 的序号说明配对 */
  num?: number;
  style?: 'solid' | 'dashed';
}

export interface DiagramSpec {
  kind: DiagramKind;
  title?: string;
  orientation?: 'TB' | 'LR';
  lanes?: { key: string; label: string }[];
  groups?: { key: string; label: string; lane?: string }[];
  nodes: DiagramNode[];
  edges: DiagramEdge[];
  /** 编号说明（「① 开始处理：本地端开始处理案例」）；不传时由带 num 的边自动汇总 */
  legend?: { num?: number; text: string }[];
  /** 图下补充说明（关系基数、口径边界） */
  notes?: string[];
  /** 挂载的 diagram_style 字模 code（由 render_diagram 的 style 参数解析而来，不是色值） */
  style_ref?: string;
}

export interface DiagramParseResult {
  spec?: DiagramSpec;
  errors: string[];
  warnings: string[];
}

/** 色值/尺寸字面量的判定：命中即拒（配色唯一真值源是字模库）。 */
const STYLE_LITERAL_RE = /#(?:[0-9a-fA-F]{3,8})\b|\brgba?\s*\(|\bhsla?\s*\(|\bvar\s*\(\s*--|\b(transparent|white|black|red|blue|green|gray|grey)\b/i;
/** spec 里出现这些键说明模型在试图指定样式，而不是在描述拓扑。 */
/** spec 里出现这些键 = 模型在试图指定样式，而不是在描述拓扑。
 *  刻意**不含 style**：连线的 `style: solid|dashed` 是线型（拓扑语义）；节点上的 style 单独拒。 */
const STYLE_KEY_RE = /^(color|fill|stroke|background|bgcolor|bg|font|fontSize|radius|borderColor|borderWidth|width|height|size)$/i;

const str = (v: unknown): string => typeof v === 'string' ? v.trim() : '';
const isObj = (v: unknown): v is Record<string, any> => !!v && typeof v === 'object' && !Array.isArray(v);

/** 递归找出"模型试图塞样式"的位置，报错要指到具体节点，否则它改不动。 */
function findStyleLiterals(value: unknown, path: string, hits: string[]) {
  if (hits.length >= 6) return;
  if (typeof value === 'string') {
    if (STYLE_LITERAL_RE.test(value)) hits.push(`${path} 含样式字面值「${value.slice(0, 40)}」`);
    return;
  }
  if (Array.isArray(value)) {
    value.forEach((item, i) => findStyleLiterals(item, `${path}[${i}]`, hits));
    return;
  }
  if (isObj(value)) {
    for (const [k, v] of Object.entries(value)) {
      if (STYLE_KEY_RE.test(k)) { hits.push(`${path}.${k} 是样式键（配色/尺寸由主题包决定，spec 不接受）`); continue; }
      findStyleLiterals(v, `${path}.${k}`, hits);
    }
  }
}

function normalizeKind(raw: unknown, errors: string[]): DiagramKind {
  const kind = str(raw);
  // 兼容模型常写的别名：写 stateDiagram / 时序 / 思维导图 都能落到同一档位
  const alias: Record<string, DiagramKind> = {
    flow: 'flowchart', flowchart: 'flowchart', graph: 'flowchart', process: 'flowchart',
    state: 'state_machine', statemachine: 'state_machine', state_machine: 'state_machine',
    statediagram: 'state_machine',
    architecture: 'architecture', arch: 'architecture', deploy: 'architecture',
    sequence: 'sequence', seq: 'sequence', timediagram: 'sequence',
    mindmap: 'mindmap', mind: 'mindmap', tree: 'mindmap',
  };
  const hit = alias[kind.toLowerCase().replace(/[-\s]/g, '_')] || alias[kind.toLowerCase()];
  if (!hit) {
    errors.push(`未知图型 kind="${kind || '(空)'}"，可选：${DIAGRAM_KINDS.join(' / ')}`);
    return 'flowchart';
  }
  return hit;
}

/**
 * 解析并校验画布 spec → `{spec, errors, warnings}`。
 *
 * 报错口径（给模型当场改，不给人看堆栈）：
 * - 结构性错误进 errors：缺 nodes、端点悬空、超预算、混入样式字面值 —— 调用方必须拒收；
 * - 可继续但需知道的事实进 warnings：无边的孤立节点、legend 与 num 不对齐。
 */
export function parseDiagramSpec(raw: unknown): DiagramParseResult {
  const errors: string[] = [];
  const warnings: string[] = [];
  if (!isObj(raw)) return { errors: ['spec 必须是 JSON 对象'], warnings };

  const styleHits: string[] = [];
  findStyleLiterals(raw, 'spec', styleHits);
  if (styleHits.length) {
    return {
      errors: ['画布 spec 不接受颜色/尺寸（唯一真值源是 UI 字模库主题包）：\n- ' + styleHits.join('\n- ')
        + '\n请只描述拓扑与语义档位（nodes/edges/lanes/kind），配色交给主题。'],
      warnings,
    };
  }

  const kind = normalizeKind(raw.kind, errors);
  const nodes: DiagramNode[] = [];
  const seen = new Set<string>();
  for (const item of Array.isArray(raw.nodes) ? raw.nodes : []) {
    if (!isObj(item)) { errors.push('nodes 里存在非对象项'); continue; }
    const key = str(item.key) || str(item.id);
    const label = str(item.label) || str(item.name);
    if (!key) { errors.push('存在缺少 key 的节点'); continue; }
    if (!label) { errors.push(`节点 ${key} 缺少 label（画布上显示的业务名）`); continue; }
    if (seen.has(key)) { errors.push(`节点 key 重复：${key}`); continue; }
    seen.add(key);
    if (item.style !== undefined) {
      errors.push(`节点 ${key} 不接受 style 键（线型只在连线上有意义，取值 solid / dashed）`);
      continue;
    }
    const nodeKind = str(item.kind) || str(item.state) || 'normal';
    if (!DIAGRAM_NODE_KINDS.includes(nodeKind as DiagramStateKind)) {
      errors.push(`节点 ${key} 的 kind="${nodeKind}" 非法，可选：${DIAGRAM_NODE_KINDS.join(' / ')}`);
      continue;
    }
    nodes.push({
      key, label,
      sub: str(item.sub) || str(item.desc) || undefined,
      kind: nodeKind as DiagramStateKind,
      lane: str(item.lane) || undefined,
      group: str(item.group) || undefined,
    });
  }
  if (!nodes.length) errors.push('spec 至少需要一个节点（nodes）');
  if (nodes.length > DIAGRAM_LIMITS.nodes) {
    errors.push(`节点数 ${nodes.length} 超出上限 ${DIAGRAM_LIMITS.nodes}：请拆分为多张图或减少状态档位`);
  }

  const edges: DiagramEdge[] = [];
  for (const item of Array.isArray(raw.edges) ? raw.edges : []) {
    if (!isObj(item)) { errors.push('edges 里存在非对象项'); continue; }
    const from = str(item.from) || str(item.source);
    const to = str(item.to) || str(item.target);
    if (!from || !to) { errors.push('存在缺少 from/to 的连线'); continue; }
    // 端点悬空必须硬拒：布局会把它画成指向空位，用户看到一条没有终点的箭头
    if (!seen.has(from)) { errors.push(`连线起点悬空：${from}`); continue; }
    if (!seen.has(to)) { errors.push(`连线终点悬空：${to}`); continue; }
    const style = str(item.style) || 'solid';
    if (style !== 'solid' && style !== 'dashed') { errors.push(`连线 ${from}→${to} 的 style="${style}" 非法（只支持 solid / dashed）`); continue; }
    const num = item.num === undefined || item.num === null ? undefined : Number(item.num);
    if (num !== undefined && !Number.isFinite(num)) { errors.push(`连线 ${from}→${to} 的 num 不是数字`); continue; }
    edges.push({ from, to, label: str(item.label) || undefined, num, style });
  }
  if (edges.length > DIAGRAM_LIMITS.edges) errors.push(`连线数 ${edges.length} 超出上限 ${DIAGRAM_LIMITS.edges}`);

  const lanes = (Array.isArray(raw.lanes) ? raw.lanes : []).filter(isObj)
    .map((l) => ({ key: str(l.key) || str(l.id), label: str(l.label) || str(l.name) }))
    .filter((l) => l.key);
  const groups = (Array.isArray(raw.groups) ? raw.groups : []).filter(isObj)
    .map((g) => ({ key: str(g.key) || str(g.id), label: str(g.label) || str(g.name), lane: str(g.lane) || undefined }))
    .filter((g) => g.key);
  if (lanes.length > DIAGRAM_LIMITS.lanes) errors.push(`泳道数 ${lanes.length} 超出上限 ${DIAGRAM_LIMITS.lanes}`);
  if (groups.length > DIAGRAM_LIMITS.groups) errors.push(`分组数 ${groups.length} 超出上限 ${DIAGRAM_LIMITS.groups}`);
  for (const n of nodes) {
    if (n.lane && !lanes.some((l) => l.key === n.lane)) errors.push(`节点 ${n.key} 引用了不存在的泳道 lane="${n.lane}"`);
    if (n.group && !groups.some((g) => g.key === n.group)) errors.push(`节点 ${n.key} 引用了不存在的分组 group="${n.group}"`);
  }

  const legend = (Array.isArray(raw.legend) ? raw.legend : []).filter(isObj)
    .map((l) => ({ num: l.num === undefined || l.num === null ? undefined : Number(l.num), text: str(l.text) || str(l.label) }))
    .filter((l) => l.text)
    .slice(0, DIAGRAM_LIMITS.legend);
  const numbered = edges.filter((e) => e.num !== undefined).map((e) => e.num as number);
  const legendNums = legend.filter((l) => Number.isFinite(l.num)).map((l) => l.num as number);
  const missingNums = numbered.filter((n) => !legendNums.includes(n));
  if (missingNums.length) {
    warnings.push(`连线编号 ${missingNums.join('、')} 没有对应的 legend 说明（图上会出现编号但图例查不到）`);
  }

  const notes = (Array.isArray(raw.notes) ? raw.notes : []).map(str).filter(Boolean).slice(0, DIAGRAM_LIMITS.notes);
  const orphan = nodes.filter((n) => !edges.some((e) => e.from === n.key || e.to === n.key));
  if (orphan.length && nodes.length > 1) {
    warnings.push(`节点 ${orphan.map((n) => n.key).join('、')} 没有任何连线（确认是否漏画边）`);
  }

  const orientation = str(raw.orientation) || str(raw.direction);
  const spec: DiagramSpec = {
    kind,
    title: str(raw.title) || undefined,
    orientation: orientation === 'LR' ? 'LR' : orientation === 'TB' ? 'TB' : (kind === 'mindmap' ? 'LR' : 'TB'),
    lanes: lanes.length ? lanes : undefined,
    groups: groups.length ? groups : undefined,
    nodes, edges,
    legend: legend.length ? legend : undefined,
    notes: notes.length ? notes : undefined,
    // style_ref 是字模引用（不是样式值），允许透传：它是"用户点名某套图形样式"的唯一落点
    style_ref: str(raw.style_ref) || undefined,
  };
  return errors.length ? { errors, warnings } : { spec, errors, warnings };
}

/** 未显式给 legend 时，按带编号的连线汇总（编号语义在边上，说明交给主题渲染层兜底）。 */
export function autoLegend(spec: DiagramSpec): { num?: number; text: string }[] {
  if (spec.legend?.length) return spec.legend;
  const byNum = new Map<number, string>();
  for (const e of spec.edges) {
    if (e.num === undefined || byNum.has(e.num)) continue;
    byNum.set(e.num, e.label || `${e.from} → ${e.to}`);
  }
  return [...byNum.entries()].sort((a, b) => a[0] - b[0]).map(([num, text]) => ({ num, text }));
}
