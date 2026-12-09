import { memo, startTransition, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { t } from '@/i18n/runtime';
import {
  ReactFlow,
  Background,
  BaseEdge,
  EdgeProps,
  useNodesState,
  useEdgesState,
  Edge,
  Node,
  MarkerType,
  Position,
  Handle,
  EdgeLabelRenderer,
  getBezierPath,
  getViewportForBounds,
  useReactFlow,
  ReactFlowProvider,
} from '@xyflow/react';
import '@xyflow/react/dist/style.css';
import { Button } from '@/components/ui/button';
import { Badge } from '@/components/ui/badge';
import { Loader2, ZoomIn, ZoomOut, Maximize2, RefreshCw, Tags } from 'lucide-react';
import { useGraphStore } from '@/stores/graphStore';
import type { LayoutOptions } from './utils/layout';
import { mergePositions, runLayout } from './utils/layoutClient';
import { buildAnchorClusters } from './utils/clusters';
import GraphMiniMap, { type GraphMiniMapHandle } from './GraphMiniMap';

// ── 图数据库风格基准：分类着色圆形节点 + 顶部图例 + 力导向布局 ──────────
// 参考图数据库可视化惯例：节点为实心圆、按类型着色、标签压在圆内；
// 图面只放关系主干，明细一律下钻侧栏（ui-resource-display/graph 规范）。
//
// 千级节点下的三条性能约定（改动本文件前先读）：
// 1) 派生层必须**引用稳定**：`visibleNodes/visibleEdges` 只为真正变化的节点生成新对象，
//    其余复用上一次引用 —— ReactFlow 靠引用相等跳过重渲染，全量重建对象 = 全量重渲染。
// 2) 节点/边组件一律 `memo`，且 `nodeTypes` 在模块级定稿（不在 render 里造新组件）。
// 3) 只挂载视口内元素（`onlyRenderVisibleElements`）+ 布局计算放 Web Worker。

const getLayoutOptions = (graphType: string): LayoutOptions => ({
  direction: graphType === 'data-lineage' ? 'LR' : 'TB',
  nodeWidth: 120,
  nodeHeight: 120,
  ranksep: 120,
  nodesep: 72,
  edgesep: 28,
});

// 骨架（默认收起）启用门槛：hub 太少 / 叶子太少 / 图太小 / 血缘图都不启用。
// 血缘图没有 Object hub，且方向语义优先，不能套「点对象展开明细」这套。
const SKELETON_MIN_HUBS = 3;
const SKELETON_LEAF_RATIO = 3;
const SKELETON_MIN_NODES = 150;

// ── 节点类型配置（全平台统一配色，图例同源） ─────────────────────────

export const NODE_CONFIG: Record<string, { color: string; label: string }> = {
  Object: { color: '#6366f1', label: '业务对象' },
  Table: { color: '#3b82f6', label: '表' },
  Column: { color: '#22c55e', label: '字段' },
  Term: { color: '#a855f7', label: '业务术语' },
  Metric: { color: '#f97316', label: '指标' },
  Dimension: { color: '#14b8a6', label: '维度' },
  DataSource: { color: '#06b6d4', label: '数据源' },
  ETLTask: { color: '#f59e0b', label: '同步任务' },
  // 行为用玫红：原 emerald(#10b981) 与属性/字段的 green(#22c55e)、维度的 teal(#14b8a6)
  // 挤在同一色域，图例里几乎分不开（2026-11-20 反馈「颜色太像」）；玫红与其余色系都拉得开。
  Action: { color: '#e11d48', label: '行为' },
  Property: { color: '#22c55e', label: '属性' },
  Rule: { color: '#f59e0b', label: '规则' },
  Scenario: { color: '#8b5cf6', label: '场景' },
  // 任务流 / 流程步骤（scenarios[].flow 投影）：与场景(紫)、行为(玫红)同图出现，
  // 用天蓝系与它们拉开，两级之间靠深浅区分（任务流深、步骤浅）。
  TaskFlow: { color: '#0284c7', label: '任务流' },
  FlowStep: { color: '#38bdf8', label: '流程步骤' },
  // 对象级动态语义：状态流转/状态/状态迁移走品红系，长尾边界用黄绿，口径说明用中性灰。
  StateMachine: { color: '#a21caf', label: '状态流转' },
  State: { color: '#e879f9', label: '状态' },
  Transition: { color: '#f472b6', label: '状态迁移' },
  EdgeCase: { color: '#84cc16', label: '长尾边界' },
  Note: { color: '#94a3b8', label: '口径说明' },
  // 资产血缘层（数据产品/数据集/图表/报表）：与上列色板同一事实源，
  // 血缘页的图例与节点颜色都从这里取，不另造一套配色（图可视化规范 §2）。
  Product: { color: '#0891b2', label: '数据产品' },
  Dataset: { color: '#a855f7', label: '数据集' },
  Chart: { color: '#e11d48', label: '图表' },
  Report: { color: '#64748b', label: '报表' },
};

/** 圆节点尺寸随标签长度收敛（参考图：圆的大小托住标签）。 */
export function circleSize(label: string): number {
  const chars = Array.from(String(label || '')).length;
  return Math.max(64, Math.min(150, 44 + chars * 13));
}

/** hub 节点（业务对象）直径：够放一个首字图标，名称放圆外胶囊（商用图观感）。 */
export const hubSizeOf = (label: string): number =>
  Math.max(56, Math.min(96, 42 + Array.from(String(label || '')).length * 2.2));

/**
 * 叶子节点（指标/维度/属性/字段…）圆点直径。
 * 千级节点图不能用 64~150px 的大圆：圆一大就互相挤压，缩略后变成一片色球。
 * 商用图谱（Palantir / Neo4j Bloom）用「小圆点 + 外侧标签」，密度和可读性都更好。
 */
export function leafDotSize(type?: string): number {
  switch (type) {
    case 'Table': return 24;
    case 'Metric': return 20;
    case 'Dimension': return 18;
    case 'Term': return 16;
    case 'Property': return 12;
    case 'Column': return 10;
    case 'DataSource': return 26;
    case 'ETLTask': return 22;
    case 'Product': return 20;
    case 'Dataset': return 20;
    case 'Chart': return 18;
    case 'Report': return 18;
    case 'TaskFlow': return 18;
    case 'FlowStep': return 14;
    case 'StateMachine': return 20;
    case 'State': return 16;
    case 'Transition': return 14;
    case 'EdgeCase': return 14;
    case 'Note': return 12;
    default: return 16;
  }
}

/** 图节点尺寸（compact 渲染口径，与 CompactCircleNode 同源，布局也读它）。 */
export function compactNodeSize(type: string, label: string): number {
  return type === 'Object' ? hubSizeOf(label) : leafDotSize(type);
}

// ── 圆形节点（统一渲染，类型只决定颜色） ─────────────────────────────

/**
 * 基准圆节点：图可视化规范 §2 的唯一实现，其他图页面（决策树编辑器等）直接复用，不得另画一套。
 * `memo` + 调用方保证 `data` 引用稳定 → 未变化的节点在拖拽/平移时零重渲染。
 */
export const CircleNode = memo(function CircleNode({ data, selected }: { data: any; selected?: boolean }) {
  // 大规模图谱（业务全景/知识图谱，数百~上千节点）走紧凑 LOD 渲染：
  // hub 用大圆 + 圆外名称胶囊，叶子用小圆点 + 右侧小字（缩远自动隐藏标签）。
  // 标签压圆内 + 64~150px 大圆在千级图上必然糊成一片色球（历史反馈「太难看」）；
  // 商用图谱（Palantir / Neo4j Bloom）同款做法是「小点 + 外置标签 + 缩放分级」。
  // 决策树等小图不传 compact，仍走基准圆节点。
  if (data?.compact) return <CompactCircleNode data={data} selected={selected} />;
  const cfg = NODE_CONFIG[data.nodeType] || { color: '#64748b', label: data.nodeType || '节点' };
  const label = String(data.label || cfg.label);
  const chars = Array.from(label).length;
  const size = data.size || circleSize(label);
  const fontSize = chars <= 3 ? 13 : chars <= 5 ? 12 : chars <= 8 ? 11 : 10;
  // 只读视图下不渲染连接点：每节点省 2 个 DOM（千级图上就是两千个元素）
  const connectable = data?.connectable !== false;
  return (
    <div
      className="relative flex items-center justify-center rounded-full text-white shadow-sm select-none"
      style={{
        width: size,
        height: size,
        background: cfg.color,
        outline: data.highlighted
          ? '3px solid rgb(245 158 11)'
          : selected || data.focused ? '2px solid hsl(var(--primary))' : 'none',
        outlineOffset: 2,
      }}
      title={data.comment || label}
    >
      {connectable && (
        <>
          <Handle type="target" position={data.targetPosition ?? Position.Top} className="!w-1.5 !h-1.5 !opacity-0" />
          <Handle type="source" position={data.sourcePosition ?? Position.Bottom} className="!w-1.5 !h-1.5 !opacity-0" />
        </>
      )}
      <span className="font-semibold text-center leading-tight px-1.5 line-clamp-2" style={{ fontSize }}>
        {label}
      </span>
      {data.statusDot && (
        <span
          className="absolute right-0 bottom-0 w-2.5 h-2.5 rounded-full border-2 border-background"
          style={{ background: data.statusDot }}
          title={data.statusText || ''}
        />
      )}
    </div>
  );
});

// ── 紧凑节点（大规模图谱 LOD） ─────────────────────

/**
 * 千级节点图的节点渲染：hub（业务对象）大圆 + 圆外名称胶囊；叶子小圆点 + 右侧小标签。
 * - 叶子标签带 `.kg-leaf-label`，缩远（zoom < 0.9）时由容器 `.kg-lod-far` 隐藏，避免文字糊成一片；
 * - 仍然复用 NODE_CONFIG 色板与 Handle 隐藏约定（图可视化规范 §2 同源配色）；
 * - `data.collapsedCount` > 0 时在圆上挂「+N」徽标：骨架态下明示"这里还有 N 项没展开"，
 *   不让收起变成静默少画（no-silent-degradation）。
 */
const CompactCircleNode = memo(function CompactCircleNode({ data, selected }: { data: any; selected?: boolean }) {
  const cfg = NODE_CONFIG[data.nodeType] || { color: '#64748b', label: data.nodeType || '节点' };
  const label = String(data.label || cfg.label);
  const hub = data.role === 'hub';
  const size = data.size || (hub ? hubSizeOf(label) : leafDotSize(data.nodeType));
  const active = Boolean(selected || data.focused);
  const connectable = data?.connectable !== false;
  const collapsedCount = Number(data.collapsedCount || 0);

  if (hub) {
    return (
      <div className="relative flex flex-col items-center" style={{ width: size }}>
        <div
          className="relative flex items-center justify-center rounded-full font-bold text-white select-none"
          style={{
            width: size,
            height: size,
            background: cfg.color,
            border: '2px solid hsl(var(--background))',
            boxShadow: data.highlighted
              ? '0 0 0 5px rgb(245 158 11 / 0.55), 0 4px 14px rgba(15,23,42,0.20)'
              : active
                ? '0 0 0 4px hsl(var(--primary) / 0.30), 0 4px 14px rgba(15,23,42,0.20)'
                : '0 3px 10px rgba(15,23,42,0.18)',
          }}
          title={label}
        >
          {connectable && (
            <>
              <Handle type="target" position={data.targetPosition ?? Position.Top} className="!w-1.5 !h-1.5 !opacity-0" />
              <Handle type="source" position={data.sourcePosition ?? Position.Bottom} className="!w-1.5 !h-1.5 !opacity-0" />
            </>
          )}
          <span style={{ fontSize: Math.max(14, Math.min(24, size * 0.30)) }}>{Array.from(label)[0]}</span>
          {collapsedCount > 0 && (
            <span
              className="absolute -right-1.5 -top-1.5 rounded-full border border-border/70 bg-card px-1 text-[9px] font-semibold leading-4 text-muted-foreground shadow-sm"
              title={`还有 ${collapsedCount} 项明细未展开`}
            >
              +{collapsedCount}
            </span>
          )}
        </div>
        <div
          className="kg-hub-label mt-1 max-w-[160px] truncate rounded-full border border-border/60 bg-card/90 px-2 py-[1px] text-[11px] font-semibold text-foreground shadow-sm"
          title={label}
        >
          {label}
        </div>
      </div>
    );
  }

  return (
    <div className="relative flex items-center" style={{ width: size, height: size }} title={label}>
      <div
        className="rounded-full"
        style={{
          width: size,
          height: size,
          background: cfg.color,
          border: '1.5px solid hsl(var(--background))',
          boxShadow: data.highlighted
            ? '0 0 0 4px rgb(245 158 11 / 0.60)'
            : active ? '0 0 0 3px hsl(var(--primary) / 0.32)' : 'none',
        }}
      >
        {connectable && (
          <>
            <Handle type="target" position={data.targetPosition ?? Position.Top} className="!w-1 !h-1 !opacity-0" />
            <Handle type="source" position={data.sourcePosition ?? Position.Bottom} className="!w-1 !h-1 !opacity-0" />
          </>
        )}
      </div>
      <span className="kg-leaf-label pointer-events-none absolute left-full ml-1.5 max-w-[120px] truncate whitespace-nowrap rounded border border-border/50 bg-card/85 px-1 py-[1px] text-[10px] leading-tight text-muted-foreground">
        {label}
      </span>
    </div>
  );
});

// ── Custom Edge Component（护栏：BaseEdge + 显式 fill:none） ─────────

/** 基准连线：BaseEdge + getBezierPath + 显式 fill:'none'（护栏），跨图页面复用（规范 §5）。 */
export const KnowledgeEdge = memo(function KnowledgeEdge({
  id,
  sourceX,
  sourceY,
  targetX,
  targetY,
  sourcePosition,
  targetPosition,
  data,
  markerEnd,
  style,
  selected,
}: EdgeProps) {
  const [edgePath, labelX, labelY] = getBezierPath({
    sourceX,
    sourceY,
    targetX,
    targetY,
    sourcePosition,
    targetPosition,
    curvature: 0.18,
  });

  const emphasized = Boolean(data?.emphasized || selected);
  // SPARQL 命中线路优先于聚焦态着色：否则「查到了」会被聚焦压暗成看不见
  const highlighted = Boolean(data?.highlighted);
  const edgeColor = highlighted ? 'rgb(245 158 11)' : emphasized ? 'hsl(var(--primary))' : String(data?.color || '#94a3b8');

  return (
    <>
      <BaseEdge
        id={id}
        path={edgePath}
        markerEnd={markerEnd}
        interactionWidth={16}
        style={{
          ...style,
          // SVG 开放曲线也会默认填充；必须显式禁用，避免出现黑色楔形块。
          fill: 'none',
          stroke: edgeColor,
          strokeWidth: highlighted ? 3 : emphasized ? 1.8 : 1.2,
          strokeLinecap: 'round',
          opacity: highlighted ? 1 : data?.muted ? 0.12 : emphasized ? 1 : 0.65,
        }}
      />
      {Boolean(data?.label) && (data?.showLabel || emphasized || highlighted) && (
        <EdgeLabelRenderer>
          <div
            className="absolute bg-card/95 border border-border/70 rounded-md px-2 py-1 shadow-sm pointer-events-none text-[11px] text-foreground whitespace-nowrap"
            style={{
              transform: `translate(-50%, -50%) translate(${labelX}px, ${labelY}px)`,
              zIndex: highlighted ? 25 : emphasized ? 20 : 1,
            }}
          >
            {String(data?.label)}
          </div>
        </EdgeLabelRenderer>
      )}
    </>
  );
});

// ── Node Type Map（全部映射到圆节点，类型即配色） ─────────────────────

/**
 * 每个类型一个**模块级定稿**的 memo 组件：`data.nodeType` 已由建图阶段写好时原样透传
 * （保住 data 引用，memo 才有效）；只有缺 nodeType 的调用方才补一次（其它图页面不受影响）。
 */
const circleOf = (type: string) => memo((props: any) => {
  const data = props.data?.nodeType ? props.data : { ...props.data, nodeType: type };
  return <CircleNode {...props} data={data} />;
});

const nodeTypes: Record<string, React.ComponentType<any>> = {
  Table: circleOf('Table'),
  Column: circleOf('Column'),
  Term: circleOf('Term'),
  Metric: circleOf('Metric'),
  Dimension: circleOf('Dimension'),
  DataSource: circleOf('DataSource'),
  ETLTask: circleOf('ETLTask'),
  Object: circleOf('Object'),
  Action: circleOf('Action'),
  Property: circleOf('Property'),
  Rule: circleOf('Rule'),
  Scenario: circleOf('Scenario'),
  // 未在 nodeTypes 登记的类型会被 ReactFlow 静默回退成内置 default 矩形节点（不是圆节点），
  // 图例也会退化成英文裸类型名 —— 新增语义类型必须两处同批登记。
  TaskFlow: circleOf('TaskFlow'),
  FlowStep: circleOf('FlowStep'),
  StateMachine: circleOf('StateMachine'),
  State: circleOf('State'),
  Transition: circleOf('Transition'),
  EdgeCase: circleOf('EdgeCase'),
  Note: circleOf('Note'),
};

const edgeTypes: Record<string, React.ComponentType<any>> = {
  knowledge: KnowledgeEdge,
};

// ── Edge Color Map ─────────────────────────────────────────────────────

const edgeColorMap: Record<string, string> = {
  HAS_COLUMN: '#22c55e',
  JOIN: '#3b82f6',
  MAPS_TO: '#a855f7',
  DEFINES: '#f97316',
  USES_DIMENSION: '#14b8a6',
  BELONGS_TO: '#14b8a6',
  DESCRIBES: '#6b7280',
  // Lineage relations
  PRODUCES: '#06b6d4',
  CONSUMES: '#06b6d4',
  FEEDS: '#06b6d4',
  TRANSFORMS: '#f59e0b',
  DEPENDS_ON: '#ef4444',
};

const EMPTY_SET: Set<string> = new Set();

// ── Props ──────────────────────────────────────────────────────────────

interface KnowledgeGraphViewProps {
  graphType: string;
  viewMode: 'view' | 'edit' | 'ask';
  isLoading: boolean;
  onNodeSelect?: (node: any) => void;
  onRefresh?: () => void;
  /**
   * 覆盖骨架默认收起策略：true = 默认只画对象骨架（点对象展开明细）；
   * false = 始终全展开；缺省 = 按图规模自动判定（见 SKELETON_* 门槛）。
   */
  defaultCollapsed?: boolean;
  /**
   * SPARQL 命中的节点 id 集合（`adh:` 前缀形态，与 node.id 同源）。
   * 命中节点**强制可见**（不被骨架收起/图例隐藏）—— 查到了就必须画出来；
   * 两端都命中的边加粗高亮成线路；不在图数据里的命中由调用方显式提示（不在此处静默丢）。
   */
  highlightIds?: Set<string>;
  /**
   * 「全部收起」时回调：命中节点也一并收起，页面需同步清掉高亮口径
   *（否则面板写「命中 N 个在画布上」而图上已经没有 —— 两处口径打架）。
   */
  onClearHighlight?: () => void;
}

// ── Inner Component ────────────────────────────────────────────────────

function KnowledgeGraphInner({
  graphType,
  viewMode,
  isLoading,
  onNodeSelect,
  defaultCollapsed,
  highlightIds,
  onClearHighlight,
}: KnowledgeGraphViewProps) {
  const [nodes, setNodes, onNodesChange] = useNodesState<Node>([]);
  const [edges, setEdges, onEdgesChange] = useEdgesState<Edge>([]);
  const reactFlow = useReactFlow();
  const [selectedNodeId, setSelectedNodeId] = useState<string | null>(null);
  const [hoveredNodeId, setHoveredNodeId] = useState<string | null>(null);
  const [hoveredEdgeId, setHoveredEdgeId] = useState<string | null>(null);
  const [showLabels, setShowLabels] = useState(false);
  // 缩放分级（LOD）：缩远时用 `.kg-lod-far` 隐叶子标签，避免上千个小字糊成一片；只在跨阈值时更新 state。
  const [lodFar, setLodFar] = useState(false);
  // hub 名称反向缩放用的容器（直接改 CSS 变量，不走 React state，拖动缩放不卡）。
  const containerRef = useRef<HTMLDivElement>(null);
  const minimapRef = useRef<GraphMiniMapHandle>(null);
  // 图例即筛选器: 被隐藏的类型(业务对象/维度/指标/属性…)从画布中节点与相关边剔除。
  const [hiddenTypes, setHiddenTypes] = useState<Set<string>>(new Set());
  // 骨架态：默认只画对象骨架，expanded 记录已展开明细的对象
  const [skeleton, setSkeleton] = useState(false);
  const [expanded, setExpanded] = useState<Set<string>>(new Set());
  // 「只看这一类」：点被骨架收起的图例标签时，只画该类型 + 连到对象必需的中间节点。
  // 不再整颗簇展开 —— 实测点「属性」会展开 29/29 个 hub、露出 1611 个节点（等于全图炸开）。
  const [soloType, setSoloType] = useState<string | null>(null);
  // 「全部收起」压过 SPARQL 高亮的强制可见：记下被收起的命中 id，避免面板与画布口径打架
  const [suppressedHits, setSuppressedHits] = useState<Set<string>>(EMPTY_SET);
  const [layouting, setLayouting] = useState(false);
  const [layoutError, setLayoutError] = useState<string | null>(null);

  const { graphData } = useGraphStore();
  const focusedId = hoveredNodeId ?? selectedNodeId;

  // ── 邻接表：悬停/聚焦从 O(E) 降到 O(度) ─────────────────────────────
  const adjacency = useMemo(() => {
    const map = new Map<string, Set<string>>();
    const add = (from: string, to: string) => {
      const set = map.get(from);
      if (set) set.add(to);
      else map.set(from, new Set([to]));
    };
    edges.forEach((edge) => {
      add(edge.source, edge.target);
      add(edge.target, edge.source);
    });
    return map;
  }, [edges]);

  const relatedIds = useMemo(() => {
    const ids = new Set<string>();
    if (!focusedId) return ids;
    ids.add(focusedId);
    adjacency.get(focusedId)?.forEach((id) => ids.add(id));
    return ids;
  }, [focusedId, adjacency]);

  // ── 簇归属：叶子 → 最近的对象 hub（多跳可达，与 layout.ts 的归属口径同源） ──
  // 口径统一在 utils/clusters.ts：隔两跳以上的语义节点（TaskFlow→场景、FlowStep→任务流）
  // 也必须归簇，否则骨架态的「全部展开 / 全部收起」和点 hub 都管不到它们。
  const clusters = useMemo(() => {
    const hubIds: string[] = [];
    for (const node of nodes) {
      if (node.type === 'Object') hubIds.push(node.id);
    }
    const built = buildAnchorClusters(nodes.map((node) => node.id), edges, hubIds);
    return { hubIds, clusterOf: built.clusterOf, counts: built.counts, parentOf: built.parentOf };
  }, [nodes, edges]);

  // 节点类型单一取值口径（可见性 / 图例 / 只看一类共用，避免三处各写一遍 nodeType 取法）
  const typeOf = useMemo(() => {
    const map = new Map<string, string>();
    for (const node of nodes) {
      map.set(node.id, String((node.data as any)?.nodeType || node.type || ''));
    }
    return map;
  }, [nodes]);

  // 「只看这一类」时补出连到 hub 必需的中间节点：沿 BFS 父指针回溯（TaskFlow→场景→对象）。
  // 不补的话隔跳节点会变成没有边的孤立点（用户反馈过「命中 135 个在画布上连成 0 条边」）。
  const soloConnectors = useMemo(() => {
    const set = new Set<string>();
    if (!skeleton || !soloType) return set;
    typeOf.forEach((type, id) => {
      if (type !== soloType) return;
      let cur = clusters.parentOf.get(id);
      while (cur && !set.has(cur)) {
        set.add(cur);
        cur = clusters.parentOf.get(cur);
      }
    });
    return set;
  }, [skeleton, soloType, typeOf, clusters]);

  const collapsedIds = useMemo(() => {
    if (!skeleton) return EMPTY_SET;
    const hidden = new Set<string>();
    clusters.clusterOf.forEach((hub, leaf) => {
      if (soloType) {
        // 只看这一类：只画该类型 + 连到 hub 必需的中间节点，簇里其余类型一律收起
        //（含用户手动展开过的 hub —— 否则「点一个标签」又会把整颗簇炸开）
        if (typeOf.get(leaf) === soloType || soloConnectors.has(leaf)) return;
        hidden.add(leaf);
        return;
      }
      if (!expanded.has(hub)) hidden.add(leaf);
    });
    return hidden;
  }, [skeleton, clusters, expanded, soloType, soloConnectors, typeOf]);

  // hub 上的「+N」= 这个簇里当前还有多少叶子没画出来（骨架收起 / 只看一类都算；
  // 图例手动隐藏的类型不计入 —— 它已被用户显式关掉，不算「还有没展开的」）
  const hiddenCountByHub = useMemo(() => {
    const map = new Map<string, number>();
    if (!skeleton) return map;
    collapsedIds.forEach((leaf) => {
      const hub = clusters.clusterOf.get(leaf);
      if (hub) map.set(hub, (map.get(hub) ?? 0) + 1);
    });
    return map;
  }, [skeleton, collapsedIds, clusters]);

  // 新一轮 SPARQL 命中到达 → 解除「全部收起」对上一轮命中的压制（查到了就必须画出来）
  useEffect(() => { setSuppressedHits(EMPTY_SET); }, [highlightIds]);

  // ── 派生节点/边：引用稳定化（只有真变化的节点才生成新对象） ────────────
  const nodeCacheRef = useRef(new Map<string, { base: Node; out: Node; sig: string }>());
  const visibleNodes = useMemo(() => {
    const cache = nodeCacheRef.current;
    const next = new Map<string, { base: Node; out: Node; sig: string }>();
    const out: Node[] = [];
    const connectable = viewMode === 'edit';
    for (const node of nodes) {
      const nodeType = typeOf.get(node.id) ?? '';
      // 命中节点默认强制可见（查到了就必须画出来）；「全部收起」后按用户显式意图压过这条
      const highlighted = Boolean(highlightIds?.has(node.id)) && !suppressedHits.has(node.id);
      // 命中节点强制可见：不因骨架收起/图例隐藏而静默不画（那会让“查到了”变成“没反应”）
      if (!highlighted) {
        if (hiddenTypes.has(nodeType)) continue;
        if (collapsedIds.has(node.id)) continue;
      }
      const focused = node.id === focusedId;
      const dimmed = Boolean(focusedId) && !relatedIds.has(node.id);
      const collapsedCount = skeleton && nodeType === 'Object'
        ? (hiddenCountByHub.get(node.id) ?? 0)
        : 0;
      // highlighted 必须进 sig：漏了会命中节点缓存、复用旧对象，高亮不生效
      const sig = `${focused}|${dimmed}|${connectable}|${collapsedCount}|${highlighted}`;
      const prev = cache.get(node.id);
      if (prev && prev.base === node && prev.sig === sig) {
        out.push(prev.out);
        next.set(node.id, prev);
        continue;
      }
      const fresh: Node = {
        ...node,
        data: { ...node.data, focused, connectable, collapsedCount, highlighted },
        // 注意：这里**不**写内联 transition —— 上千个元素同时起 CSS 过渡会打爆合成层。
        style: { ...node.style, opacity: dimmed ? 0.3 : 1 },
      };
      out.push(fresh);
      next.set(node.id, { base: node, out: fresh, sig });
    }
    nodeCacheRef.current = next;
    return out;
  }, [nodes, hiddenTypes, collapsedIds, focusedId, relatedIds, viewMode, skeleton, hiddenCountByHub, typeOf, highlightIds, suppressedHits]);

  const visibleNodesRef = useRef<Node[]>(visibleNodes);
  visibleNodesRef.current = visibleNodes;

  const edgeCacheRef = useRef(new Map<string, { base: Edge; out: Edge; sig: string }>());
  const visibleEdges = useMemo(() => {
    const visibleIds = new Set(visibleNodes.map((node) => node.id));
    const cache = edgeCacheRef.current;
    const next = new Map<string, { base: Edge; out: Edge; sig: string }>();
    const out: Edge[] = [];
    for (const edge of edges) {
      if (!visibleIds.has(edge.source) || !visibleIds.has(edge.target)) continue;
      const emphasized = edge.id === hoveredEdgeId || Boolean(edge.selected) ||
        Boolean(focusedId && (edge.source === focusedId || edge.target === focusedId));
      const muted = Boolean(focusedId) && !emphasized;
      // 线路 = 两端都命中的边（只按图上真实存在的边连，不凭空造边）
      const highlighted = !suppressedHits.has(edge.source) && !suppressedHits.has(edge.target)
        && Boolean(highlightIds?.has(edge.source) && highlightIds?.has(edge.target));
      const sig = `${emphasized}|${muted}|${showLabels}|${highlighted}`;
      const prev = cache.get(edge.id);
      if (prev && prev.base === edge && prev.sig === sig) {
        out.push(prev.out);
        next.set(edge.id, prev);
        continue;
      }
      const fresh: Edge = {
        ...edge,
        zIndex: emphasized || highlighted ? 1 : 0,
        // 箭头跟着线走同一色：线变琥珀而箭头还是灰的，线路看起来像「断头」
        markerEnd: highlighted
          ? { ...(edge.markerEnd as any), color: 'rgb(245 158 11)' }
          : edge.markerEnd,
        data: { ...edge.data, emphasized, muted, showLabel: showLabels, highlighted },
      };
      out.push(fresh);
      next.set(edge.id, { base: edge, out: fresh, sig });
    }
    edgeCacheRef.current = next;
    return out;
  }, [edges, visibleNodes, focusedId, hoveredEdgeId, showLabels, highlightIds, suppressedHits]);

  // 图例（参考图顶栏样式）：按节点类型取色，与 NODE_CONFIG 同源。
  // 依赖 graphData 而非 nodes：拖节点时 nodes 每帧换引用，图例不该跟着重算。
  const legendItems = useMemo(() => {
    const seen = new Map<string, string>();
    const raw = Array.isArray(graphData?.nodes) ? graphData.nodes : [];
    raw.forEach((node: any) => {
      const type = node.label || node.type || '';
      if (type && !seen.has(type)) seen.set(type, NODE_CONFIG[type]?.label || type);
    });
    return [...seen.entries()].map(([type, label]) => ({
      type, label, color: NODE_CONFIG[type]?.color || '#64748b',
    }));
  }, [graphData]);

  // 图例项的「当前是否在画布上」真值：用户显式隐藏 ∪ 骨架收起，两种都必须如实置灰
  //（不显示却看着是开的 = 静默少画，违反 no-silent-degradation）。
  const renderedTypes = useMemo(() => {
    const set = new Set<string>();
    for (const node of nodes) {
      const type = typeOf.get(node.id) ?? '';
      // 命中节点强制可见（见 visibleNodes）→ 图例不能仍把它标成「已隐藏/已收起」，
      // 否则用户看到图上有、图例说没有，两处口径打架
      if (highlightIds?.has(node.id) && !suppressedHits.has(node.id)) { set.add(type); continue; }
      if (hiddenTypes.has(type) || collapsedIds.has(node.id)) continue;
      set.add(type);
    }
    return set;
  }, [nodes, typeOf, hiddenTypes, collapsedIds, highlightIds, suppressedHits]);

  const toggleLegendType = useCallback((type: string) => {
    startTransition(() => {
      // 「只看这一类」再点一次 = 退出，恢复骨架收起
      if (skeleton && soloType === type) {
        setSoloType(null);
        return;
      }
      if (hiddenTypes.has(type)) {
        // 用户手动隐藏过 → 取消隐藏；骨架态下顺手进入「只看这一类」，否则取消后仍然看不到
        setHiddenTypes((prev) => {
          const next = new Set(prev);
          next.delete(type);
          return next;
        });
        if (skeleton) setSoloType(type);
        return;
      }
      if (skeleton && !renderedTypes.has(type)) {
        // 骨架收起导致当前不在画布上 → 只看这一类。
        // 不能整颗簇展开：实测联耀业务本体点「属性」会展开 29/29 个 hub、露出 1611 个节点（等于全图炸开）。
        setSoloType(type);
        return;
      }
      // 已在画布上 → 隐藏该类型（与原有图例筛选口径一致）
      setHiddenTypes((prev) => new Set(prev).add(type));
    });
  }, [hiddenTypes, skeleton, soloType, renderedTypes]);

  // ── 视口自适应：按布局坐标算包围盒（不依赖 measured） ─────────────────
  // 为什么不用 reactFlow.fitView：开启 onlyRenderVisibleElements 后，屏外节点不挂载 →
  // 没有 measured → 自带 fitView 只框得住已挂载的那几个（getFitViewNodes 要求 measured）。
  // 我们的节点在布局阶段就有显式 width/height，直接算包围盒既准又不依赖挂载。
  // 用 ref 持有实例：useReactFlow() 的返回值不保证跨渲染引用稳定（测试 mock 每次新对象），
  // 直接拿它当 useCallback 依赖会让 fitToNodes 每渲染都变 → 建图 effect 反复重跑（死循环）。
  const rfRef = useRef(reactFlow);
  rfRef.current = reactFlow;

  const fitToNodes = useCallback((list: Node[], padding = 0.12, minZoom = 0.35, maxZoom = 1) => {
    const el = containerRef.current;
    if (!el || !list.length) return;
    const { width, height } = el.getBoundingClientRect();
    if (!width || !height) return;
    let x0 = Infinity;
    let y0 = Infinity;
    let x1 = -Infinity;
    let y1 = -Infinity;
    for (const node of list) {
      const w = node.width ?? 72;
      const h = node.height ?? 72;
      x0 = Math.min(x0, node.position.x);
      y0 = Math.min(y0, node.position.y);
      x1 = Math.max(x1, node.position.x + w);
      y1 = Math.max(y1, node.position.y + h);
    }
    if (!Number.isFinite(x0)) return;
    const viewport = getViewportForBounds(
      { x: x0, y: y0, width: Math.max(x1 - x0, 1), height: Math.max(y1 - y0, 1) },
      width,
      height,
      minZoom,
      maxZoom,
      padding,
    );
    rfRef.current.setViewport?.(viewport);
  }, []);

  // ── 命中线路自动框选：查到了却落在视口外 = 看起来「没反应」 ──────────────
  // 布局未完成时跳过：那时坐标还是 0,0，框选会缩到原点（等 layouting 变 false 再跑）。
  useEffect(() => {
    if (!highlightIds?.size || layouting) return;
    const list = visibleNodesRef.current.filter((node) => highlightIds.has(node.id));
    if (!list.length) return;
    const raf = requestAnimationFrame(() => fitToNodes(list, 0.25, 0.15, 1.2));
    return () => cancelAnimationFrame(raf);
  }, [highlightIds, layouting, fitToNodes]);

  // ── Transform data to React Flow format ─────────────────────────────

  useEffect(() => {
    let cancelled = false;
    setSelectedNodeId(null);
    setHoveredNodeId(null);
    setHoveredEdgeId(null);
    setHiddenTypes(new Set());
    setExpanded(new Set());
    setSoloType(null);
    setSuppressedHits(EMPTY_SET);
    setLayoutError(null);
    if (!graphData) {
      setNodes([]);
      setEdges([]);
      setSkeleton(false);
      return;
    }

    const rawNodes = Array.isArray(graphData.nodes) ? graphData.nodes : [];
    const rawEdges = Array.isArray(graphData.edges) ? graphData.edges : [];

    const flowNodes: Node[] = rawNodes.map((node) => {
      // label 键位修复: 后端 properties.label 为主展示名(此前误读 name 导致显示裸 IRI)
      const label = node.properties.label || node.properties.name || node.properties.name_cn || node.id;
      // 紧凑尺寸：业务对象=hub 大圆，其余=小圆点（见 CompactCircleNode，千级图不再用 150px 大圆）
      const isHub = node.label === 'Object';
      const size = compactNodeSize(node.label, label);
      const status = String(node.properties.status || node.properties.binding?.sync_state || '').toLowerCase();
      const statusDot = ['active', 'bound', 'running'].includes(status) ? '#22c55e'
        : ['error', 'drifted', 'orphaned'].includes(status) ? '#f59e0b'
        : status ? '#94a3b8' : '';
      return {
        id: node.id,
        type: node.label,
        width: size,
        height: size,
        position: { x: 0, y: 0 }, // 布局阶段回填（Worker 或主线程同步）
        data: {
          ...node.properties,
          label,
          size,
          nodeType: node.label,
          compact: true,
          role: isHub ? 'hub' : 'leaf',
          statusDot,
          statusText: status,
        },
      };
    });

    const flowEdges: Edge[] = rawEdges.map((edge) => ({
      id: edge.id,
      source: edge.source,
      target: edge.target,
      type: 'knowledge',
      data: {
        // 总览视图: 边上标 Link 名字与基数(谓词字典即图例)
        label: edge.properties?.cardinality
          ? `${edge.type} · ${edge.properties.cardinality}`
          : edge.type,
        // 千级图上统一淡灰细线（彩色连线会压过节点），语义色仍留给血缘/表关系视图
        color: edgeColorMap[edge.type] || '#94a3b8',
      },
      markerEnd: {
        type: MarkerType.ArrowClosed,
        width: 12,
        height: 12,
        color: edgeColorMap[edge.type] || '#94a3b8',
      },
    }));

    const hubCount = flowNodes.filter((n) => n.type === 'Object').length;
    const leafCount = flowNodes.length - hubCount;
    const autoSkeleton = graphType !== 'data-lineage'
      && hubCount >= SKELETON_MIN_HUBS
      && leafCount >= hubCount * SKELETON_LEAF_RATIO
      && flowNodes.length >= SKELETON_MIN_NODES;
    // 骨架只在“真有叶子可收”时成立：按簇归属判定（多跳可达也算，与渲染期 collapsedIds 同口径）。
    // 搜索结果图（edges 为空）没有任何簇归属，此时全量渲染才是诚实口径
    //（否则会出现「已展开 0/N 个对象」却什么都没收的假状态）。
    const skeletonClusters = buildAnchorClusters(
      flowNodes.map((n) => n.id),
      flowEdges,
      flowNodes.filter((n) => n.type === 'Object').map((n) => n.id),
    );
    const hasClusterableLeaf = skeletonClusters.clusterOf.size > 0;
    const useSkeleton = (defaultCollapsed ?? autoSkeleton) && hasClusterableLeaf;
    setSkeleton(useSkeleton);

    // 布局: 血缘保留 LR 分层(方向语义); 其余图谱走力导向(图数据库观感)。
    // 节点数超阈值时在 Web Worker 里算，主线程不阻塞（见 layoutClient）。
    const kind = graphType === 'data-lineage' ? 'dagre' : 'force';
    setLayouting(true);
    runLayout({
      kind,
      nodes: flowNodes,
      edges: flowEdges,
      options: kind === 'dagre' ? getLayoutOptions(graphType) : undefined,
    })
      .then((laid) => {
        if (cancelled) return;
        const layoutedNodes = mergePositions(flowNodes, laid);
        setNodes(layoutedNodes);
        setEdges(flowEdges);
        setLayouting(false);
        // 骨架态初始视口只框对象骨架（叶子要展开才出现），全展开态框全图
        const targets = useSkeleton
          ? layoutedNodes.filter((n) => n.type === 'Object')
          : layoutedNodes;
        requestAnimationFrame(() => {
          if (!cancelled) fitToNodes(targets.length ? targets : layoutedNodes);
        });
      })
      .catch((err) => {
        if (cancelled) return;
        setLayouting(false);
        // 布局失败必须显式暴露，不静默留一张空图（no-silent-degradation）
        setLayoutError(err instanceof Error ? err.message : String(err));
      });

    return () => { cancelled = true; };
  }, [graphData, graphType, defaultCollapsed, fitToNodes, setNodes, setEdges]);

  // ── Handle node click ───────────────────────────────────────────────

  const onNodeClick = useCallback(
    (_: React.MouseEvent, node: Node) => {
      setSelectedNodeId(node.id);
      // 骨架态：点对象 = 展开/收起它的明细（看哪个选哪个）
      if (skeleton && node.type === 'Object') {
        startTransition(() => {
          // 「只看这一类」下点对象 = 退出聚焦，回到「点哪个展开哪个」
          setSoloType(null);
          setExpanded((prev) => {
            const next = new Set(prev);
            if (next.has(node.id)) next.delete(node.id);
            else next.add(node.id);
            return next;
          });
        });
      }
      onNodeSelect?.({
        id: node.id,
        label: (node.data as any)?.nodeType || node.type,
        properties: node.data,
      });
    },
    [onNodeSelect, skeleton]
  );

  // ── Handle pane click ───────────────────────────────────────────────

  const onPaneClick = useCallback(() => {
    setSelectedNodeId(null);
    setHoveredNodeId(null);
    setHoveredEdgeId(null);
    onNodeSelect?.(null);
  }, [onNodeSelect]);

  // ── Toolbar actions ─────────────────────────────────────────────────

  const handleZoomIn = () => reactFlow.zoomIn();
  const handleZoomOut = () => reactFlow.zoomOut();
  const handleFitView = () => {
    const list = visibleNodesRef.current.length ? visibleNodesRef.current : nodes;
    // 工具栏「适布」允许压到全景缩放（minZoom 0.05），与初始可读缩放区分
    fitToNodes(list, 0.2, 0.05, 1);
  };

  // 缩放分级：阈值只在跨 0.9 时重渲染（避免每次拖动都 setState）。
  // 0.9 而不是更小：叶子标签是 11px 流坐标文字、会随缩放一起缩，缩到 0.6 时标签比圆点还大，
  // 整图糊成一片字（历史反馈「太难看」）——点够大之后再出名字。
  const handleViewportMove = useCallback((_: unknown, viewport: { x: number; y: number; zoom: number }) => {
    const far = viewport.zoom < 0.9;
    setLodFar((prev) => (prev === far ? prev : far));
    // hub（业务对象）名称按 1/zoom 反向缩放 → 缩到全景时仍是 11px 屏幕字号，
    // 商用图谱（Palantir / Bloom）同做法：全图状态下也能读到对象名，而不是一排色点。
    containerRef.current?.style.setProperty(
      '--kg-inv-zoom',
      String(Math.min(8, 1 / Math.max(0.05, viewport.zoom))),
    );
    // 缩略图视口框：直接改 DOM，不走 state（平移时零 React 重渲染）
    const el = containerRef.current;
    if (el && viewport.zoom > 0) {
      const { width, height } = el.getBoundingClientRect();
      minimapRef.current?.setViewportRect({
        x: -viewport.x / viewport.zoom,
        y: -viewport.y / viewport.zoom,
        width: width / viewport.zoom,
        height: height / viewport.zoom,
      });
    }
  }, []);

  const handleReLayout = () => {
    const kind = graphType === 'data-lineage' ? 'dagre' : 'force';
    setLayouting(true);
    setLayoutError(null);
    runLayout({
      kind,
      nodes,
      edges,
      options: kind === 'dagre' ? getLayoutOptions(graphType) : undefined,
    })
      .then((laid) => {
        const layoutedNodes = mergePositions(nodes, laid);
        setNodes(layoutedNodes);
        setLayouting(false);
        requestAnimationFrame(() => {
          const list = visibleNodesRef.current.length ? visibleNodesRef.current : layoutedNodes;
          fitToNodes(list, 0.2, 0.05, 1);
        });
      })
      .catch((err) => {
        setLayouting(false);
        setLayoutError(err instanceof Error ? err.message : String(err));
      });
  };

  const colorOfNode = useCallback(
    (node: Node) => NODE_CONFIG[String((node.data as any)?.nodeType || node.type || '')]?.color || '#a5b4fc',
    [],
  );

  const handleMinimapNavigate = useCallback((flowX: number, flowY: number) => {
    const rf = rfRef.current;
    rf.setCenter?.(flowX, flowY, { zoom: rf.getZoom?.() ?? 1, duration: 0 });
  }, []);

  // 「全部展开 / 全部收起」是权威动作：压过图例手动隐藏与 SPARQL 高亮的强制可见，
  // 否则点了按钮却收不起 / 展不开后加入的类型（实测任务流/流程步骤会逃逸）。
  const expandAll = () => startTransition(() => {
    setSoloType(null);
    setSuppressedHits(EMPTY_SET);
    setHiddenTypes(new Set());
    setExpanded(new Set(clusters.hubIds));
  });
  const collapseAll = () => startTransition(() => {
    setSoloType(null);
    setExpanded(new Set());
    // 命中节点不再强制可见；并让页面同步清掉高亮口径
    //（否则面板写「命中 N 个在画布上」而图上已经没有了 —— 两处口径打架）
    setSuppressedHits(new Set(highlightIds ?? []));
    onClearHighlight?.();
  });

  // ── Render ──────────────────────────────────────────────────────────

  return (
    <div ref={containerRef} className={`w-full h-full relative bg-muted/10 ${lodFar ? 'kg-lod-far' : ''}`}>
      {/* Loading Overlay */}
      {(isLoading || layouting) && (
        <div className="absolute inset-0 bg-background/50 flex items-center justify-center z-50">
          <div className="flex items-center gap-2 bg-card px-4 py-2 rounded-lg shadow-lg">
            <Loader2 className="h-4 w-4 animate-spin" />
            <span className="text-sm">{layouting ? '布局计算中...' : '加载中...'}</span>
          </div>
        </div>
      )}

      {/* 布局失败：显式报错，不静默留空图 */}
      {layoutError && (
        <div className="absolute top-20 left-1/2 -translate-x-1/2 z-50 rounded-md border border-destructive/40 bg-destructive/5 px-3 py-1.5 text-xs text-destructive">
          布局失败：{layoutError}
        </div>
      )}

      {/* 顶栏：图例（左，可换行）+ 工具栏（右）同处一个 flex 行 —— 不再各占 absolute 互相遮挡。
          容器本身 pointer-events-none：它横跨整个顶部宽度，不能挡住画布的拖拽与悬停。 */}
      <div className="pointer-events-none absolute inset-x-3 top-3 z-40 flex items-start gap-2">
        {legendItems.length > 0 && (
          <div className="pointer-events-auto flex min-w-0 flex-1 items-center gap-2 px-3 py-1.5 rounded-full border bg-card/95 shadow-sm flex-wrap justify-center">
            {legendItems.map((item) => {
              const userHidden = hiddenTypes.has(item.type);
              // 骨架收起导致该类型当前不在画布上：同样置灰，但不加删除线
              //（删除线是「用户手动隐藏」的记号，两种关闭态要能分辨）
              const collapsed = !userHidden && !renderedTypes.has(item.type);
              const off = userHidden || collapsed;
              const solo = skeleton && soloType === item.type;
              return (
                <button key={item.type} type="button"
                  title={solo ? '再点一次恢复收起'
                    : userHidden ? '已隐藏，点击只看该类型'
                    : collapsed ? '当前已收起，点击只看该类型'
                    : '点击隐藏该类型'}
                  aria-pressed={!off}
                  data-off={userHidden ? 'hidden' : collapsed ? 'collapsed' : undefined}
                  data-solo={solo ? 'true' : undefined}
                  onClick={() => toggleLegendType(item.type)}
                  className={`flex items-center gap-1.5 text-[11px] whitespace-nowrap rounded-full px-1.5 py-0.5 transition-colors hover:bg-muted/60 ${solo ? 'bg-primary/10 text-foreground ring-1 ring-primary/40' : userHidden ? 'text-muted-foreground/50 line-through' : collapsed ? 'text-muted-foreground/50' : 'text-muted-foreground'}`}>
                  <span className="w-2.5 h-2.5 rounded-sm" style={{ background: item.color, opacity: off ? 0.3 : 1 }} />
                  {item.label}
                </button>
              );
            })}
          </div>
        )}

        {/* Toolbar */}
        <div className="pointer-events-auto ml-auto flex shrink-0 items-center gap-1 p-1 rounded-xl border bg-card/95 shadow-sm">
          {skeleton && (
            <>
              <Button variant="ghost" size="sm" className="h-8 text-xs" onClick={expandAll}>全部展开</Button>
              <Button variant="ghost" size="sm" className="h-8 text-xs" onClick={collapseAll}>全部收起</Button>
              <span className="h-4 border-l mx-1" />
            </>
          )}
          <Button variant={showLabels ? 'secondary' : 'ghost'} size="sm" className="h-8 text-xs"
            aria-label={t("k_460913e272")} aria-pressed={showLabels} onClick={() => setShowLabels((value) => !value)}>
            <Tags className="h-3.5 w-3.5 mr-1" />关系名称
          </Button>
          <span className="h-4 border-l mx-1" />
          <Button variant="ghost" size="sm" onClick={handleZoomIn} aria-label={t("k_04c68eeac4")} className="h-8 w-8 p-0">
            <ZoomIn className="h-4 w-4" />
          </Button>
          <Button variant="ghost" size="sm" onClick={handleZoomOut} aria-label={t("k_83b526abcc")} className="h-8 w-8 p-0">
            <ZoomOut className="h-4 w-4" />
          </Button>
          <Button variant="ghost" size="sm" onClick={handleFitView} aria-label={t("k_3bc70c8d9d")} className="h-8 w-8 p-0">
            <Maximize2 className="h-4 w-4" />
          </Button>
          <Button variant="ghost" size="sm" onClick={handleReLayout} aria-label={t("k_f4c7698c45")} className="h-8 w-8 p-0">
            <RefreshCw className="h-4 w-4" />
          </Button>
        </div>
      </div>

      {/* Empty State */}
      {!isLoading && !layouting && nodes.length === 0 && (
        <div className="absolute inset-0 flex items-center justify-center pointer-events-none">
          <div className="text-center text-muted-foreground">
            <div className="w-16 h-16 mx-auto mb-4 rounded-full bg-muted flex items-center justify-center">
              <svg
                className="w-8 h-8"
                fill="none"
                stroke="currentColor"
                viewBox="0 0 24 24"
              >
                <path
                  strokeLinecap="round"
                  strokeLinejoin="round"
                  strokeWidth={2}
                  d="M4 5a1 1 0 011-1h14a1 1 0 011 1v2a1 1 0 01-1 1H5a1 1 0 01-1-1V5zM4 13a1 1 0 011-1h6a1 1 0 011 1v6a1 1 0 01-1 1H5a1 1 0 01-1-1v-6zM16 13a1 1 0 011-1h2a1 1 0 011 1v6a1 1 0 01-1 1h-1a1 1 0 01-1-1v-6z"
                />
              </svg>
            </div>
            <p className="text-sm font-medium">{t("k_70ca30cd48")}</p>
            <p className="text-xs mt-1">{t("k_458efc2695")}</p>
          </div>
        </div>
      )}

      {/* React Flow */}
      <ReactFlow
        nodes={visibleNodes}
        edges={visibleEdges}
        onNodesChange={onNodesChange}
        onEdgesChange={onEdgesChange}
        onNodeClick={onNodeClick}
        onPaneClick={onPaneClick}
        onNodeMouseEnter={(_, node) => startTransition(() => setHoveredNodeId(node.id))}
        onNodeMouseLeave={() => startTransition(() => setHoveredNodeId(null))}
        onEdgeMouseEnter={(_, edge) => startTransition(() => setHoveredEdgeId(edge.id))}
        onEdgeMouseLeave={() => startTransition(() => setHoveredEdgeId(null))}
        onMove={handleViewportMove}
        nodeTypes={nodeTypes}
        edgeTypes={edgeTypes}
        minZoom={0.05}
        // 只挂载视口内的节点/边：DOM 量从上千降到几百，是拖画布不卡的关键。
        // 代价是屏外节点没有 measured，所以视口自适应改用 fitToNodes（按布局坐标算）。
        onlyRenderVisibleElements
        defaultEdgeOptions={{
          type: 'knowledge',
          markerEnd: { type: MarkerType.ArrowClosed, width: 12, height: 12, color: '#94a3b8' },
        }}
        connectionLineStyle={{ strokeWidth: 2, stroke: 'hsl(var(--primary))' }}
        nodesDraggable={viewMode === 'edit'}
        nodesConnectable={viewMode === 'edit'}
        elementsSelectable={true}
      >
        <Background gap={24} size={0.6} color="hsl(var(--muted-foreground) / 0.2)" />
      </ReactFlow>

      {/* 缩略图：canvas 版（节点一次绘制，视口框 imperative 更新），不随平移重渲染 */}
      <GraphMiniMap
        ref={minimapRef}
        nodes={visibleNodes}
        colorOf={colorOfNode}
        onNavigate={handleMinimapNavigate}
        className="absolute bottom-3 right-3 z-40 rounded-lg border border-border/60 bg-card/80 cursor-crosshair"
      />

      {/* Stats Badge */}
      <div className="absolute bottom-4 left-4 z-40">
        <Badge variant="outline" className="bg-card/80 backdrop-blur-sm">
          {skeleton
            ? `渲染 ${visibleNodes.length}/${nodes.length} 节点 · ${visibleEdges.length}/${edges.length} 关系 · 已展开 ${expanded.size}/${clusters.hubIds.length} 个对象`
            : `${nodes.length} 节点 · ${edges.length} 关系`}
          <span className="ml-2 font-normal text-muted-foreground">
            {focusedId
              ? '已聚焦关联 · 点击空白恢复'
              : skeleton ? '点击对象展开/收起它的明细' : '悬停或点击节点查看关系'}
          </span>
        </Badge>
      </div>
    </div>
  );
}

// ── Exported Wrapper ───────────────────────────────────────────────────

export default function KnowledgeGraphView(props: KnowledgeGraphViewProps) {
  return (
    <ReactFlowProvider>
      <KnowledgeGraphInner {...props} />
    </ReactFlowProvider>
  );
}
