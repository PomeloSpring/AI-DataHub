import { applyDagreLayout, applyForceLayout, type LayoutOptions } from './layout';

/**
 * 图布局 Worker：把力导向/分层布局从主线程挪走。
 *
 * 为什么需要：千级节点（业务统一大图默认 1200）时 `applyForceLayout` 的簇心力导
 * O(k²·120) + 80 轮碰撞松弛会阻塞主线程几百毫秒，表现为进页面白屏、点「重排」卡死。
 * 布局是纯计算（只读节点 id/type/width/height 与边端点，不碰 DOM），可整体搬进 Worker。
 *
 * 契约：主线程只发**最小节点形状**（不含 data，避免结构化克隆大对象），
 * Worker 只回**坐标与连接点方向**，由 layoutClient 在主线程合并回真实节点。
 * 算法本体仍只有 `layout.ts` 一份（worker 与主线程同步回退共用），不复制第二套。
 */

type LayoutRequest = {
  id: number;
  kind: 'force' | 'dagre';
  nodes: unknown[];
  edges: unknown[];
  options?: LayoutOptions;
};

// worker 上下文没有 DOM lib 类型，这里用 any 收口（tsconfig lib 只有 ES2020+DOM）。
const ctx = self as any;

ctx.onmessage = (event: { data: LayoutRequest }) => {
  const { id, kind, nodes, edges, options } = event.data;
  const result = kind === 'dagre'
    ? applyDagreLayout(nodes as any, edges as any, options)
    : applyForceLayout(nodes as any, edges as any);
  ctx.postMessage({
    id,
    nodes: result.nodes.map((node) => ({
      id: node.id,
      position: node.position,
      sourcePosition: node.sourcePosition,
      targetPosition: node.targetPosition,
    })),
  });
};
