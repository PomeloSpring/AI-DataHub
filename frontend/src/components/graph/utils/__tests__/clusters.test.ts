import { describe, expect, it } from 'vitest';
import { buildAnchorClusters } from '../clusters';

const ids = (...list: string[]) => list;
const edge = (source: string, target: string) => ({ source, target });

describe('簇归属（多源 BFS，最近锚点）', () => {
  it('隔多跳的叶子也归最近锚点：TaskFlow→场景→对象、FlowStep→任务流', () => {
    const nodeIds = ids('订单', '客户', '场景', '任务流', '步骤1', '步骤2');
    const edges = [
      edge('场景', '订单'),
      edge('任务流', '场景'),
      edge('步骤1', '任务流'),
      edge('步骤2', '任务流'),
    ];
    const { clusterOf, counts, strayIds, parentOf } = buildAnchorClusters(nodeIds, edges, ['订单', '客户']);

    expect(clusterOf.get('场景')).toBe('订单');
    expect(clusterOf.get('任务流')).toBe('订单');
    expect(clusterOf.get('步骤1')).toBe('订单');
    expect(clusterOf.get('步骤2')).toBe('订单');
    expect(counts.get('订单')).toBe(4);
    expect(counts.get('客户')).toBeUndefined();
    expect(strayIds).toEqual([]);
    // 锚点自身不是任何簇的成员（否则 hub 会被自己的收起状态藏掉）
    expect(clusterOf.has('订单')).toBe(false);
    expect(clusterOf.has('客户')).toBe(false);
    // 父链逐跳回溯到锚点即停（只看某一类时靠它补出必需的中间节点）
    expect(parentOf.get('场景')).toBe('订单');
    expect(parentOf.get('任务流')).toBe('场景');
    expect(parentOf.get('步骤1')).toBe('任务流');
    expect(parentOf.get('步骤2')).toBe('任务流');
  });

  it('parentOf 是回溯到锚点的 BFS 父链：只看某一类时靠它补出必需的中间节点', () => {
    const nodeIds = ids('订单', '场景', '任务流', '步骤1');
    const edges = [edge('场景', '订单'), edge('任务流', '场景'), edge('步骤1', '任务流')];
    const { parentOf } = buildAnchorClusters(nodeIds, edges, ['订单']);

    // 锚点不入表：回溯到锚点即停，不会把 hub 自己也当成「中间节点」重画一遍
    expect(parentOf.has('订单')).toBe(false);

    // 从最深一跳回溯必须收敛到锚点，不能成环或断链
    const chain: string[] = [];
    let cur = parentOf.get('步骤1');
    while (cur) {
      chain.push(cur);
      cur = parentOf.get(cur);
    }
    expect(chain).toEqual(['任务流', '场景', '订单']);
  });

  it('stray 节点与无锚点场景不产生父链（回溯不会凭空造出中间节点）', () => {
    const stray = buildAnchorClusters(ids('订单', '指标', '孤立术语'), [edge('订单', '指标')], ['订单']);
    expect(stray.parentOf.get('指标')).toBe('订单');
    expect(stray.parentOf.has('孤立术语')).toBe(false);

    const noAnchor = buildAnchorClusters(ids('表A', '表B'), [edge('表A', '表B')], []);
    expect(noAnchor.parentOf.size).toBe(0);
  });

  it('同跳冲突归 anchorIds 里先到的锚点，且一个节点只属于一个簇', () => {
    const nodeIds = ids('A', 'B', '共享');
    const { clusterOf } = buildAnchorClusters(nodeIds, [edge('A', '共享'), edge('B', '共享')], ['A', 'B']);
    expect(clusterOf.get('共享')).toBe('A');

    const reversed = buildAnchorClusters(nodeIds, [edge('A', '共享'), edge('B', '共享')], ['B', 'A']);
    expect(reversed.clusterOf.get('共享')).toBe('B');
  });

  it('跳数更少的锚点优先（哪怕它排在后面）', () => {
    // 远锚点 A 隔两跳、近锚点 B 隔一跳 → 归 B
    const nodeIds = ids('A', 'B', '中间', '叶子');
    const edges = [edge('A', '中间'), edge('中间', '叶子'), edge('B', '叶子')];
    const { clusterOf } = buildAnchorClusters(nodeIds, edges, ['A', 'B']);
    expect(clusterOf.get('中间')).toBe('A');
    expect(clusterOf.get('叶子')).toBe('B');
  });

  it('不可达任何锚点的节点留 stray，不假装被收起', () => {
    const nodeIds = ids('订单', '指标', '孤立术语');
    const { clusterOf, strayIds } = buildAnchorClusters(nodeIds, [edge('订单', '指标')], ['订单']);
    expect(clusterOf.get('指标')).toBe('订单');
    expect(strayIds).toEqual(['孤立术语']);
  });

  it('无锚点（血缘图等）时全部留 stray，不产生任何簇', () => {
    const nodeIds = ids('表A', '表B');
    const { clusterOf, counts, strayIds } = buildAnchorClusters(nodeIds, [edge('表A', '表B')], []);
    expect(clusterOf.size).toBe(0);
    expect(counts.size).toBe(0);
    expect(strayIds).toEqual(['表A', '表B']);
  });

  it('忽略端点不在节点集里的边与自环，且重复调用结果一致（布局要求可复现）', () => {
    const nodeIds = ids('订单', '指标');
    const edges = [edge('订单', '指标'), edge('订单', '订单'), edge('订单', '不存在的节点')];
    const first = buildAnchorClusters(nodeIds, edges, ['订单']);
    const second = buildAnchorClusters(nodeIds, edges, ['订单']);
    expect([...first.clusterOf]).toEqual([...second.clusterOf]);
    expect(first.clusterOf.get('指标')).toBe('订单');
    expect(first.strayIds).toEqual([]);
  });
});
