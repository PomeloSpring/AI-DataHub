/**
 * 簇归属（唯一实现）——KnowledgeGraph 的骨架展开/收起与 layout.ts 的分簇布局共用同一口径。
 *
 * 为什么需要它：旧实现只把「与 hub **直接相邻**」的叶子收进簇，于是隔了两跳以上的语义节点
 * （TaskFlow 经 flowOf 挂在场景上、FlowStep 经 stepOfFlow 挂在任务流上）永远不进任何簇 ——
 * 骨架态下「全部展开 / 全部收起」和点 hub 都管不到它们，图上永远飘着一批收不起来的节点。
 *
 * 口径：多源 BFS，叶子归**最近**的锚点（跳数最少；同跳按 anchorIds 顺序取先到者），
 * 一个节点只属于一个簇；锚点之间互不归属；不可达任何锚点的节点留 stray（始终可见，
 * 如实呈现，不假装被收起）。
 *
 * 纯 TS、不 import React/DOM：layout.worker.ts 在 worker 里跑同一份算法，渲染侧与布局侧
 * 不会出现两套归属口径。
 */

export interface AnchorClusters {
  /** 叶子 id → 归属锚点 id（锚点自身不入表） */
  clusterOf: Map<string, string>;
  /** 锚点 id → 簇内成员数 */
  counts: Map<string, number>;
  /** 不属于任何簇的节点 id（保持 nodeIds 原顺序） */
  strayIds: string[];
  /**
   * BFS 树父指针（叶子 → 上一跳，锚点不入表）。
   * 「只看某一类型」时靠它补出连到锚点必需的中间节点：TaskFlow→场景→对象 里
   * 只画任务流会变成没有边的孤立点（历史缺陷：命中 135 个节点却连成 0 条边）。
   */
  parentOf: Map<string, string>;
}

export function buildAnchorClusters(
  nodeIds: readonly string[],
  edges: ReadonlyArray<{ source: string; target: string }>,
  anchorIds: readonly string[],
): AnchorClusters {
  const clusterOf = new Map<string, string>();
  const counts = new Map<string, number>();
  const strayIds: string[] = [];
  const parentOf = new Map<string, string>();

  const known = new Set(nodeIds);
  const anchors: string[] = [];
  const seenAnchor = new Set<string>();
  for (const id of anchorIds) {
    if (!known.has(id) || seenAnchor.has(id)) continue;
    seenAnchor.add(id);
    anchors.push(id);
  }
  // 无锚点（血缘图等没有 Object 的图）：全部留 stray，调用方自己决定怎么处理
  if (!anchors.length) {
    for (const id of nodeIds) strayIds.push(id);
    return { clusterOf, counts, strayIds, parentOf };
  }

  // 邻接按边的出现顺序入表 → BFS 同跳的先后确定，重复调用结果一致（布局要求可复现）
  const adjacency = new Map<string, string[]>();
  const link = (from: string, to: string) => {
    const list = adjacency.get(from);
    if (list) list.push(to);
    else adjacency.set(from, [to]);
  };
  for (const edge of edges) {
    if (edge.source === edge.target) continue;
    if (!known.has(edge.source) || !known.has(edge.target)) continue;
    link(edge.source, edge.target);
    link(edge.target, edge.source);
  }

  // 多源 BFS：锚点同层入队，先到先归属 → 跳数最少，同跳按 anchorIds 顺序
  const anchorOf = new Map<string, string>();
  const queue: string[] = [];
  for (const id of anchors) {
    anchorOf.set(id, id);
    queue.push(id);
  }
  for (let head = 0; head < queue.length; head += 1) {
    const current = queue[head];
    const anchor = anchorOf.get(current)!;
    for (const next of adjacency.get(current) ?? []) {
      if (anchorOf.has(next)) continue;
      anchorOf.set(next, anchor);
      parentOf.set(next, current);
      queue.push(next);
    }
  }

  for (const id of nodeIds) {
    const anchor = anchorOf.get(id);
    if (anchor === undefined) {
      strayIds.push(id);
      continue;
    }
    if (anchor === id) continue; // 锚点自身不是任何簇的成员
    clusterOf.set(id, anchor);
    counts.set(anchor, (counts.get(anchor) ?? 0) + 1);
  }
  return { clusterOf, counts, strayIds, parentOf };
}
