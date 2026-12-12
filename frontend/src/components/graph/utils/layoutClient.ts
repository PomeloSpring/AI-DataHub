import type { Edge, Node } from '@xyflow/react';
import { applyDagreLayout, applyForceLayout, type LayoutOptions } from './layout';

/**
 * 布局调度：节点数超过阈值时把计算放进 Web Worker，否则主线程同步算。
 *
 * 口径说明（与 no-silent-degradation 对齐）：
 * - Worker 不可用（老浏览器 / 测试环境 jsdom 无 Worker / worker 加载失败）时**回退主线程同步布局**。
 *   这不是"功能降级"：两条路径跑的是同一份确定性算法（`layout.ts`），输出坐标逐位一致，
 *   差别只在"是否阻塞主线程"。回退会 console.warn 留痕，不静默。
 * - 布局失败本身不吞：调用方拿到 rejected promise 后必须显式报错（见 KnowledgeGraph 的 layoutError）。
 */

export type LayoutKind = 'force' | 'dagre';

export interface LayoutJob {
  kind: LayoutKind;
  nodes: Node[];
  edges: Edge[];
  options?: LayoutOptions;
}

export interface LaidNode {
  id: string;
  position: { x: number; y: number };
  sourcePosition?: Node['sourcePosition'];
  targetPosition?: Node['targetPosition'];
}

/** 低于该节点数时同步布局即可（几十个节点耗时 < 5ms，异步反而多一次闪烁）。 */
const WORKER_THRESHOLD = 300;

let worker: Worker | null = null;
let workerBroken = false;
let seq = 0;
const pending = new Map<number, { resolve: (nodes: LaidNode[]) => void; reject: (err: Error) => void }>();

function ensureWorker(): Worker | null {
  if (workerBroken) return null;
  if (worker) return worker;
  if (typeof Worker === 'undefined') return null;
  try {
    worker = new Worker(new URL('./layout.worker.ts', import.meta.url), { type: 'module' });
    worker.onmessage = (event: MessageEvent<{ id: number; nodes: LaidNode[] }>) => {
      const job = pending.get(event.data.id);
      if (!job) return;
      pending.delete(event.data.id);
      job.resolve(event.data.nodes);
    };
    worker.onerror = (event) => {
      // worker 整体不可用：标记后让所有在途请求走同步回退，避免每张图都重试一次加载失败。
      workerBroken = true;
      const reason = new Error(event?.message || 'layout worker error');
      pending.forEach((job) => job.reject(reason));
      pending.clear();
      worker?.terminate();
      worker = null;
    };
    return worker;
  } catch (err) {
    workerBroken = true;
    console.warn('[graph] 布局 Worker 创建失败，改用主线程同步布局（结果一致，仅阻塞主线程）', err);
    return null;
  }
}

function layoutSync(job: LayoutJob): LaidNode[] {
  const result = job.kind === 'dagre'
    ? applyDagreLayout(job.nodes, job.edges, job.options)
    : applyForceLayout(job.nodes, job.edges);
  return result.nodes.map((node) => ({
    id: node.id,
    position: node.position,
    sourcePosition: node.sourcePosition,
    targetPosition: node.targetPosition,
  }));
}

/** 把 Worker 回传的坐标合并回真实节点（保留 data/样式等主线程独有字段）。 */
export function mergePositions(nodes: Node[], laid: LaidNode[]): Node[] {
  const byId = new Map(laid.map((n) => [n.id, n]));
  return nodes.map((node) => {
    const hit = byId.get(node.id);
    if (!hit) return node;
    return {
      ...node,
      position: hit.position,
      sourcePosition: hit.sourcePosition,
      targetPosition: hit.targetPosition,
      // 自定义节点的 Handle 读取 data；只设置 Node 顶层方向不会改变其连接点。
      data: { ...node.data, sourcePosition: hit.sourcePosition, targetPosition: hit.targetPosition },
    };
  });
}

export async function runLayout(job: LayoutJob): Promise<LaidNode[]> {
  const w = job.nodes.length >= WORKER_THRESHOLD ? ensureWorker() : null;
  if (!w) return layoutSync(job);

  const id = ++seq;
  // 只发布局真正读取的字段：结构化克隆 data（含业务属性/数组）既慢又无意义。
  const minimalNodes = job.nodes.map((n) => ({
    id: n.id,
    type: n.type,
    width: n.width,
    height: n.height,
    measured: n.measured,
    position: { x: 0, y: 0 },
    data: {},
  }));
  const minimalEdges = job.edges.map((e) => ({ id: e.id, source: e.source, target: e.target }));

  try {
    return await new Promise<LaidNode[]>((resolve, reject) => {
      pending.set(id, { resolve, reject });
      w.postMessage({ id, kind: job.kind, nodes: minimalNodes, edges: minimalEdges, options: job.options });
    });
  } catch (err) {
    console.warn('[graph] 布局 Worker 不可用，回退主线程同步布局（结果一致，仅阻塞主线程）', err);
    return layoutSync(job);
  }
}
